"""Room on this machine: the files of releases that ended long ago, removed when an administrator says so.

Nothing is removed by itself, and nothing outside this platform's own ``work`` directory. The order,
its history and the record of the clean-up stay. The relay and the artifact repository are not asked
and not touched.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pilot.core.audit import AuditLogger
from pilot.core.human_steps import AFTER_PUBLISH, open_tasks
from pilot.core.state_machine import OrderStore

KEEP_DAYS = 90
CLEANED = "cleanup_files"
CLEANUP_INCOMPLETE = "cleanup_incomplete"

_ORDER_ID_RE = re.compile(r"rp-[0-9a-f]{12}")


class CleanupChangedError(ValueError):
    """What would be removed is not what the administrator was shown."""


@dataclass(frozen=True)
class Leftover:
    order_id: str
    version_name: str
    finished_at: str
    files: int
    size: int


def _size(path: Path) -> tuple[int, int]:
    """(files, bytes) of a file or of everything below a directory; links are not followed."""
    found = [path] if path.is_file() and not path.is_symlink() else []
    if path.is_dir() and not path.is_symlink():
        found = [p for p in path.rglob("*") if p.is_file() and not p.is_symlink()]
    return len(found), sum(p.stat().st_size for p in found)


class Cleaner:
    def __init__(self, store: OrderStore, work_dir: Path, audit: AuditLogger) -> None:
        self._store = store
        self._work = work_dir
        self._audit = audit

    def _places(self, order_id: str) -> list[Path]:
        """Where the files of one order are: every name begins with, or is, the number of the order."""
        if not _ORDER_ID_RE.fullmatch(order_id):
            raise ValueError("单号不对")
        artifacts = self._work / "artifacts"
        places = [
            self._work / "inbox" / order_id,
            self._work / "evidence" / order_id,
            self._work / "packages" / f"pkg_{order_id}",
            *(sorted(artifacts.glob(f"{order_id}_*")) if artifacts.is_dir() else []),
        ]
        return [p for p in places if p.exists() and not p.is_symlink()]

    def leftovers(self, now: datetime | None = None) -> list[Leftover]:
        """Released, every task after it recorded, untouched for 90 days, and with files still here."""
        limit = (now or datetime.now(UTC)) - timedelta(days=KEEP_DAYS)
        found = []
        for order in self._store.finished_before(limit.isoformat()):
            if open_tasks(self._store.human_tasks, order.plan, AFTER_PUBLISH):
                continue
            counted = [_size(p) for p in self._places(order.id)]
            files, size = sum(c[0] for c in counted), sum(c[1] for c in counted)
            if files:
                found.append(Leftover(order.id, order.version_name, order.updated_at, files, size))
        return found

    def clean(self, seen: Sequence[tuple[str, int]], *, actor: str) -> list[str]:
        """Remove the files of these orders; ``seen``: (order, bytes) as the administrator saw them.

        All of them are checked before the first is touched. Returns the versions of which something
        stayed, because a file was in use; they are offered again.
        """
        known = {left.order_id: left for left in self.leftovers()}
        if not seen:
            raise ValueError("请先选要清理的单")
        if any(oid not in known or known[oid].size != size for oid, size in seen):
            raise CleanupChangedError("要清理的内容和页面上的不一样了，没有清理。请刷新页面再选")
        stayed = []
        for oid in dict.fromkeys(oid for oid, _ in seen):
            left = known[oid]
            detail = {"files": left.files, "bytes": left.size}
            # On record first: files must not disappear without a word about who wanted it.
            self._audit.record(
                "manual_action", actor=actor, order_id=oid, action=CLEANED, status_code=200, detail=detail
            )
            if not self._remove(oid):
                stayed.append(left.version_name)
                self._audit.record("manual_action", actor=actor, order_id=oid, action=CLEANUP_INCOMPLETE)
        return stayed

    def _remove(self, order_id: str) -> bool:
        done = True
        for place in self._places(order_id):
            try:
                if place.is_dir():
                    shutil.rmtree(place)
                else:
                    place.unlink()
            except OSError:  # Windows: somebody has the file open
                done = False
        return done
