"""Same-machine handoff to VersionRelay (RB6, RP-O6; relay API 1.1 POST /ingest/{id}/claim).

When the relay runs on this machine and its handoff root is configured, a packaged file is
copied into ``<handoff>/<client_ref>/<attempt_no>/<rel>``, flushed to disk, made read-only and
then *claimed*: the relay renames it into its staging area (same volume, one hard link, no
links or reparse points on the way) and re-hashes it on complete. After a successful claim the
platform never touches that path again.

Any reason the fast path cannot be used falls back to the normal HTTP upload of that file,
so the result is identical either way:
- 409 handoff_disabled (relay not configured, other volume): HTTP for this and every later
  file of the order;
- 422 handoff_rejected / size_mismatch, 404 handoff_not_found, or a local copy error: our
  copy is removed and that one file goes over HTTP; the reason is kept as evidence.
Session errors (superseded, closed, not found) are not swallowed: they propagate.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pilot.adapters.version_relay import (
    RelayChecksumError,
    RelayConflictError,
    RelayNotFoundError,
    VersionRelayClient,
)
from pilot.steps.package_release import windows_unsafe_segment

_COPY_CHUNK = 4 * 1024 * 1024
_FALLBACK_404 = frozenset({"handoff_not_found"})
_FALLBACK_422 = frozenset({"handoff_rejected", "size_mismatch"})


class HandoffPathError(ValueError):
    """A handoff destination would leave the handoff root."""


@dataclass
class HandoffSender:
    root: Path
    disabled: bool = False
    claimed: int = 0
    fallbacks: list[dict[str, Any]] = field(default_factory=list)

    def evidence(self) -> dict[str, Any]:
        return {"claimed": self.claimed, "disabled": self.disabled, "fallbacks": self.fallbacks[:20]}

    def destination(self, client_ref: str, attempt_no: int, rel: str) -> tuple[Path, str]:
        """Lexical path under the root; no segment may be a link or reparse point.

        Not resolve(): a link inside the root that points elsewhere in the root would pass a
        resolved containment check and let a write (or the cleanup) land on another order's file.
        """
        handoff_rel = f"{client_ref}/{int(attempt_no)}/{rel.strip('/')}"
        parts = [p for p in handoff_rel.replace("\\", "/").split("/") if p]
        if not parts or any(p in (".", "..") or ":" in p or windows_unsafe_segment(p) for p in parts):
            raise HandoffPathError(f"交接路径不合法：{handoff_rel}")
        root = self.root.resolve()
        dest = root.joinpath(*parts)
        _reject_links(root, parts[:-1])
        return dest, "/".join(parts)

    def send(
        self,
        relay: VersionRelayClient,
        *,
        session_id: str,
        client_ref: str,
        attempt_no: int,
        rel: str,
        source: Path,
    ) -> bool:
        """Claim one file through the handoff root. False = caller must upload it over HTTP."""
        if self.disabled or not client_ref:
            return False
        dest, handoff_rel = self.destination(client_ref, attempt_no, rel)
        try:
            return self._send(relay, session_id=session_id, rel=rel, source=source, dest=dest, handoff_rel=handoff_rel)
        finally:
            _prune_empty_dirs(self.root.resolve(), dest.parent)

    def _send(
        self,
        relay: VersionRelayClient,
        *,
        session_id: str,
        rel: str,
        source: Path,
        dest: Path,
        handoff_rel: str,
    ) -> bool:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            # Re-check after mkdir: a link could have been put in place in between.
            _reject_links(self.root.resolve(), handoff_rel.split("/")[:-1])
            _copy_durable_readonly(source, dest)
        except HandoffPathError:
            raise
        except OSError as exc:
            self._fallback(rel, "local_copy_failed", type(exc).__name__)
            _remove(dest)
            return False
        try:
            relay.claim_ingest_file(session_id=session_id, file_rel=rel, handoff_rel=handoff_rel)
        except RelayConflictError as exc:
            _remove(dest)
            if exc.code == "handoff_disabled":
                self.disabled = True
                self._fallback(rel, exc.code, "")
                return False
            raise
        except RelayChecksumError as exc:  # 422
            _remove(dest)
            if exc.code in _FALLBACK_422:
                self._fallback(rel, exc.code, "")
                return False
            raise
        except RelayNotFoundError as exc:
            _remove(dest)
            if exc.code in _FALLBACK_404:
                self._fallback(rel, exc.code, "")
                return False
            raise
        except BaseException:
            _remove(dest)
            raise
        self.claimed += 1
        return True

    def _fallback(self, rel: str, code: str, detail: str) -> None:
        self.fallbacks.append({"file": rel, "code": code, **({"detail": detail} if detail else {})})


def _copy_durable_readonly(source: Path, dest: Path) -> None:
    """Copy into a fresh file (never through an existing one), fsync, then mark read-only."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    _remove(dest)  # a leftover from an interrupted earlier run of this same attempt
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(dest, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as src:
            while True:
                chunk = src.read(_COPY_CHUNK)
                if not chunk:
                    break
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        _remove(dest)
        raise
    os.chmod(dest, stat.S_IREAD)


_REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT (junctions, symlinks on NTFS)


def _is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)


def _reject_links(root: Path, dir_parts: list[str]) -> None:
    """Every existing directory segment below root must be a real directory, not a link."""
    cur = root
    for part in dir_parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return  # not created yet: nothing below it exists either
        if _is_link(st) or not stat.S_ISDIR(st.st_mode):
            raise HandoffPathError(f"交接路径含链接或非目录：{part}")


def _prune_empty_dirs(root: Path, start: Path) -> None:
    """Remove now-empty <client_ref>/<attempt_no>/... directories, never the root itself."""
    cur = start
    while cur != root and root in cur.parents:
        try:
            cur.rmdir()
        except OSError:
            return  # not empty (other files of this attempt) or already gone
        cur = cur.parent


def _remove(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass
