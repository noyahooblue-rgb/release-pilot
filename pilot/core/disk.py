"""Room on the disk: ask before a big write, and tell a full disk from any other error."""

from __future__ import annotations

import errno
import shutil
import sqlite3
from pathlib import Path

#: Big writes stop here, so that the database and running steps can still write.
KEEP_FREE_BYTES = 2 * 1024**3

DISK_FULL = "DISK_FULL"
DISK_FULL_TEXT = "服务器磁盘满了，这一步没有做成。请管理员腾出空间，再重试。已经保存的内容不受影响"


def is_disk_full(exc: BaseException) -> bool:
    if isinstance(exc, sqlite3.Error):
        return getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
    # Windows says it in two ways, and Python gives the second (39) no errno of its own.
    return isinstance(exc, OSError) and (
        exc.errno in (errno.ENOSPC, errno.EDQUOT) or getattr(exc, "winerror", None) == 39
    )


def need_room(folder: Path, size: int) -> None:
    """Refuse a write of ``size`` bytes that would leave too little, like a full disk does."""
    if shutil.disk_usage(folder).free - size < KEEP_FREE_BYTES:
        raise OSError(errno.ENOSPC, "not enough free space")
