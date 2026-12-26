"""One copy of what cannot be made again, every day; the last seven stay.

A copy holds the database, the encrypted credentials and the site's configuration, laid out like the
copies that the upgrade script makes. The files of the releases are not in it: they are big, and
their versions are in the relay. A copy only gets its name once it is on the disk and was read back.
It carries a mark, so that a service started from it lets no order go on by itself, and no sign-in.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from pilot.core.audit import utc_now_iso
from pilot.core.disk import DISK_FULL_TEXT, is_disk_full, need_room
from pilot.core.state_machine import RESTORED_KEY

log = logging.getLogger("pilot.backup")

FOLDER = "daily-backups"
KEEP = 7
#: The first look comes a little after the start, so that a service that keeps failing makes no copies.
FIRST_LOOK_SEC = 60.0
LOOK_AGAIN_SEC = 3600.0

_DAY_RE = re.compile(r"\d{8}")
_PART_RE = re.compile(r"\.\d{8}\.part")


def _copy_file(source: Path, target: Path) -> None:
    """Small files only. On the disk and read back, or an error."""
    content = source.read_bytes()
    with target.open("wb") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    if target.read_bytes() != content:
        raise OSError(f"{target.name} was not copied correctly")


def _copy_tree(source: Path, target: Path) -> None:
    target.mkdir()
    for path in source.iterdir():
        if path.is_dir():
            _copy_tree(path, target / path.name)
        # The lock is held by whoever writes; a .tmp is a write that is not finished.
        elif path.is_file() and path.suffix not in (".lock", ".tmp"):
            _copy_file(path, target / path.name)


class DailyBackup:
    def __init__(
        self,
        data_dir: Path,
        *,
        db_path: Path,
        credentials_dir: Path,
        site_dir: Path | None = None,
        now: Callable[[], datetime] = datetime.now,
    ) -> None:
        self.folder = data_dir / FOLDER
        self._db_path = db_path
        self._credentials_dir = credentials_dir
        self._site_dir = site_dir
        self._now = now
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        #: Why the last try failed, for people; empty after a good one.
        self.problem = ""

    def start(self) -> None:
        self._thread = threading.Thread(target=self._keep_looking, name="rp-backup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)

    def _keep_looking(self) -> None:
        wait = FIRST_LOOK_SEC
        while not self._stop.wait(wait):
            self.run_if_due()
            wait = LOOK_AGAIN_SEC

    def _copies(self) -> list[Path]:
        """Complete copies, newest first. Nothing else in the folder is ever touched."""
        if not self.folder.is_dir():
            return []
        found = [p for p in self.folder.iterdir() if _DAY_RE.fullmatch(p.name) and p.is_dir() and not p.is_symlink()]
        return sorted(found, key=lambda p: p.name, reverse=True)

    def _until_today(self) -> list[Path]:
        """Without copies dated later: the clock was wrong once. They are neither counted nor removed."""
        today = self._now().strftime("%Y%m%d")
        return [p for p in self._copies() if p.name <= today]

    def latest(self) -> str:
        """The day of the newest copy, like 2026-01-31; empty when there is none."""
        copies = self._until_today()
        return f"{copies[0].name[:4]}-{copies[0].name[4:6]}-{copies[0].name[6:]}" if copies else ""

    def run_if_due(self) -> bool:
        """Make today's copy unless there is one, then let go of the oldest. Trouble stays for the page."""
        today = self._now().strftime("%Y%m%d")
        made, problem = False, ""
        if not (self.folder / today).is_dir():
            try:
                self._copy(today)
                made = True
            except (OSError, sqlite3.Error) as exc:
                problem = DISK_FULL_TEXT if is_disk_full(exc) else f"今天没有备份成（{type(exc).__name__}）"
                log.error("daily backup failed: %s", type(exc).__name__)
        if not problem:
            stuck = []
            for old in self._until_today()[KEEP:]:
                try:
                    shutil.rmtree(old)
                except OSError as exc:
                    stuck.append(old.name)
                    log.error("an old backup cannot be removed: %s", type(exc).__name__)
            if stuck:
                problem = f"今天的备份已经做好，但旧备份 {'、'.join(sorted(stuck))} 删不掉，可能有人正开着这个文件夹"
        self.problem = problem
        return made

    def _copy(self, name: str) -> None:
        if self.folder.is_dir():
            for left in self.folder.iterdir():  # cut off by a stop of the service, on whatever day
                if _PART_RE.fullmatch(left.name) and left.is_dir() and not left.is_symlink():
                    shutil.rmtree(left)
        part = self.folder / f".{name}.part"
        part.mkdir(parents=True)
        try:
            need_room(part, self._db_path.stat().st_size)
            self._copy_db(part / "pilot.db", f"{name[:4]}-{name[4:6]}-{name[6:]}")
            if self._credentials_dir.is_dir():
                _copy_tree(self._credentials_dir, part / "credentials")
            if self._site_dir is not None and self._site_dir.is_dir():
                _copy_tree(self._site_dir, part / "site")
            part.rename(self.folder / name)
        except BaseException:
            shutil.rmtree(part, ignore_errors=True)
            raise

    def _copy_db(self, target: Path, day: str) -> None:
        source, copy = sqlite3.connect(self._db_path, timeout=10.0), sqlite3.connect(target)
        try:
            source.backup(copy)
            # One file without a -wal beside it, so that nobody can forget the other half.
            copy.execute("PRAGMA journal_mode=DELETE")
            copy.execute("PRAGMA synchronous=FULL")
            with copy:
                copy.execute(
                    "INSERT OR REPLACE INTO settings (key, value, updated_by, updated_at) VALUES (?, ?, 'system', ?)",
                    (RESTORED_KEY, day, utc_now_iso()),
                )
                copy.execute("DELETE FROM sessions")
            answer = copy.execute("PRAGMA quick_check").fetchone()
            if answer is None or answer[0] != "ok":
                raise sqlite3.DatabaseError("the copy cannot be read")
        finally:
            source.close()
            copy.close()
        with target.open("rb+") as fh:
            os.fsync(fh.fileno())
