"""One running service per data directory.

Start-up voids this host's leases and carries on interrupted orders. A second copy doing that while
the first is working would run the same steps twice, so it must stop before touching anything.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import IO

LOCK_NAME = "instance.lock"
LOCKED_BYTE = 1 << 30


class DataDirBusyError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("这个数据目录已有一个发版平台在运行，本次启动已停止，没有改动任何发版单")


# Several apps in one process share the lock; the last one to release it lets go.
_guard = threading.Lock()
_held: dict[Path, tuple[IO[bytes], int]] = {}


def _lock(handle: IO[bytes]) -> None:
    if sys.platform == "win32":
        import msvcrt

        # Windows refuses reads of a locked byte. This one lies past the end of the empty file, so
        # backups and scans of the data directory can still read it.
        handle.seek(LOCKED_BYTE)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def hold_data_dir(data_dir: Path) -> None:
    """Claim the directory for this process or raise DataDirBusyError."""
    key = data_dir.resolve()
    with _guard:
        if key in _held:
            handle, users = _held[key]
            _held[key] = (handle, users + 1)
            return
        handle = open(key / LOCK_NAME, "ab+")  # noqa: SIM115 - stays open while locked
        try:
            _lock(handle)
        except OSError as exc:
            handle.close()
            raise DataDirBusyError from exc
        _held[key] = (handle, 1)


def release_data_dir(data_dir: Path) -> None:
    """Only once nothing of this app can write any more; otherwise leave it to the process exit."""
    key = data_dir.resolve()
    with _guard:
        handle, users = _held[key]
        if users > 1:
            _held[key] = (handle, users - 1)
            return
        del _held[key]
        handle.close()
