"""One running service per data directory.

Start-up voids this host's leases and carries on interrupted orders. A second copy doing that while
the first is working would run the same steps twice, so it must stop before touching anything.
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import IO

LOCK_NAME = "instance.lock"
LOCKED_BYTE = 1 << 30


class DataDirBusyError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("这个数据目录已有一个发版平台在运行，本次启动已停止，没有改动任何发版单")


# The lock guards against other processes; within one process it is shared and counted.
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


class InstanceLock:
    """Held until release(); the system drops it when the process ends, however it ends."""

    def __init__(self, data_dir: Path) -> None:
        self._key = data_dir.resolve()
        self._released = False
        with _guard:
            if self._key in _held:
                handle, count = _held[self._key]
                _held[self._key] = (handle, count + 1)
                return
            handle = open(self._key / LOCK_NAME, "ab+")  # noqa: SIM115 - kept open while locked
            try:
                _lock(handle)
            except OSError as exc:
                handle.close()
                raise DataDirBusyError from exc
            os.set_inheritable(handle.fileno(), False)
            _held[self._key] = (handle, 1)

    def release(self) -> None:
        with _guard:
            if self._released:
                return
            self._released = True
            handle, count = _held[self._key]
            if count > 1:
                _held[self._key] = (handle, count - 1)
                return
            del _held[self._key]
            handle.close()
