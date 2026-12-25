"""One copy of what cannot be made again, every day; the last seven stay.

A copy holds the database, the encrypted credentials and the site's configuration, laid out like the
copies that the upgrade script makes. The files of the releases are not in it: they are big, and
their versions are in the relay. A copy only gets its name once it is complete and was read back.
"""

from __future__ import annotations

import logging
import re
import shutil
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from pilot.core.disk import DISK_FULL_TEXT, is_disk_full, need_room

log = logging.getLogger("pilot.backup")

FOLDER = "daily-backups"
KEEP = 7
#: The first look comes a little after the start, so that a service that keeps failing makes no copies.
FIRST_LOOK_SEC = 60.0
LOOK_AGAIN_SEC = 3600.0

_DAY_RE = re.compile(r"\d{8}")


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

    def latest(self) -> str:
        """The day of the newest copy, like 2026-01-31; empty when there is none."""
        copies = self._copies()
        return f"{copies[0].name[:4]}-{copies[0].name[4:6]}-{copies[0].name[6:]}" if copies else ""

    def run_if_due(self) -> bool:
        """Make today's copy unless there is one. A failure is kept for the page and tried again later."""
        today = self._now().strftime("%Y%m%d")
        if (self.folder / today).is_dir():
            return False
        try:
            self._copy(today)
            for old in self._copies()[KEEP:]:
                shutil.rmtree(old)
        except (OSError, sqlite3.Error) as exc:
            self.problem = DISK_FULL_TEXT if is_disk_full(exc) else f"没有备份成（{type(exc).__name__}）"
            log.error("daily backup failed: %s", type(exc).__name__)
            return False
        self.problem = ""
        return True

    def _copy(self, name: str) -> None:
        part = self.folder / f".{name}.part"
        if part.exists():  # cut off by a stop of the service
            shutil.rmtree(part)
        part.mkdir(parents=True)
        try:
            need_room(part, self._db_path.stat().st_size)
            self._copy_db(part / "pilot.db")
            if self._credentials_dir.is_dir():
                (part / "credentials").mkdir()
                for source in self._credentials_dir.iterdir():
                    # The lock is held by whoever writes; a .tmp is a write that is not finished.
                    if source.is_file() and source.suffix not in (".lock", ".tmp"):
                        shutil.copy2(source, part / "credentials" / source.name)
            if self._site_dir is not None and self._site_dir.is_dir():
                shutil.copytree(self._site_dir, part / "site")
            part.rename(self.folder / name)
        except BaseException:
            shutil.rmtree(part, ignore_errors=True)
            raise

    def _copy_db(self, target: Path) -> None:
        source, copy = sqlite3.connect(self._db_path, timeout=10.0), sqlite3.connect(target)
        try:
            source.backup(copy)
            # One file without a -wal beside it, so that nobody can forget the other half.
            copy.execute("PRAGMA journal_mode=DELETE")
            answer = copy.execute("PRAGMA quick_check").fetchone()
            if answer is None or answer[0] != "ok":
                raise sqlite3.DatabaseError("the copy cannot be read")
        finally:
            source.close()
            copy.close()
