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
        handoff_rel = f"{client_ref}/{int(attempt_no)}/{rel.strip('/')}"
        root = self.root.resolve()
        dest = (root / handoff_rel).resolve()
        if root not in dest.parents:
            raise HandoffPathError(f"交接路径越界：{handoff_rel}")
        return dest, handoff_rel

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
            _copy_durable_readonly(source, dest)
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


def _remove(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass
