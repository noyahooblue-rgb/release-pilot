"""Unified secret redaction (R4) and server absolute path scrubbing (R6)."""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterable
from pathlib import Path

SESSION_TOKEN_PREFIX = "rps_"
REDACTED_SECRET = "[REDACTED]"
REDACTED_PATH = "[服务端路径]"

# Patterns for HTTP headers, cookies, query tokens, and common key formats.
_SECRET_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)(Authorization\s*:\s*(?:Bearer|Basic|Token)\s+)([^\s,;\"']+)"),
    re.compile(r"(?i)((?:Set-)?Cookie\s*:\s*)([^\r\n]+)"),
    re.compile(r"(?i)((?:password|passwd|secret|token|api_key|apikey)\s*[=:]\s*['\"]?)([^\s,'\"&;]+)"),
    re.compile(r"\b(?:github_" r"pat_[A-Za-z0-9_]{12,}|ghp_[A-Za-z0-9]{12,}|sk-[A-Za-z0-9]{12,})\b"),
]

# Server absolute path patterns (Windows drive, UNC, and OS-level Unix roots).
_WIN_DRIVE_RE = re.compile(r"(^|[^\w])([A-Za-z]:[\\/][^\s\"'<>|:,;)\]}]*)")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|:,;)\]}]+\\[^\s\"'<>|:,;)\]}]+(?:[\\/][^\s\"'<>|:,;)\]}]*)?")
_UNIX_OS_PATH_RE = re.compile(
    r"(^|[^\w./:])(/(?:tmp|var|home|root|opt|etc|usr|Users|private|mnt|srv|working_dir)/[^\s\"'<>|:,;)\]}]*)"
)


class SecretRedactor:
    """Thread-safe registry of runtime secret values to redact from all logs/outputs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._secrets: set[str] = set()
        self._extra_paths: list[str] = []

    @property
    def secret_count(self) -> int:
        with self._lock:
            return len(self._secrets)

    @property
    def pattern_rebuilds(self) -> int:
        return 0

    def register_secret(self, value: str) -> None:
        cleaned = value.strip()
        if len(cleaned) >= 4:
            with self._lock:
                self._secrets.add(cleaned)

    def register_secrets(self, values: Iterable[str]) -> None:
        for val in values:
            self.register_secret(val)

    def register_server_dir(self, path: Path) -> None:
        variants = {
            str(path.resolve()),
            str(path),
            str(path.resolve()).replace("\\", "/"),
            str(path.resolve()).replace("/", "\\"),
        }
        with self._lock:
            for v in variants:
                if len(v) > 2 and v not in self._extra_paths:
                    self._extra_paths.append(v)
            self._extra_paths.sort(key=len, reverse=True)

    def redact(self, text: str, *, scrub_paths: bool = False) -> str:
        if not text:
            return text
        out = text
        with self._lock:
            secrets_snapshot = sorted(self._secrets, key=len, reverse=True)
            paths_snapshot = list(self._extra_paths)

        for secret in secrets_snapshot:
            if secret in out:
                out = out.replace(secret, REDACTED_SECRET)

        for pat in _SECRET_PATTERNS:
            if pat.groups >= 2:
                out = pat.sub(rf"\1{REDACTED_SECRET}", out)
            else:
                out = pat.sub(REDACTED_SECRET, out)

        if scrub_paths:
            out = scrub_server_paths(out, extra_prefixes=paths_snapshot)
        return out


def scrub_server_paths(text: str, *, extra_prefixes: Iterable[str] = ()) -> str:
    """Remove configured server prefixes and OS absolute paths from public error text (R6)."""
    if not text:
        return text
    out = text
    for prefix in sorted((p for p in extra_prefixes if len(p) > 2), key=len, reverse=True):
        if prefix in out:
            out = out.replace(prefix, REDACTED_PATH)
    out = _UNC_PATH_RE.sub(REDACTED_PATH, out)
    out = _WIN_DRIVE_RE.sub(rf"\1{REDACTED_PATH}", out)
    out = _UNIX_OS_PATH_RE.sub(rf"\1{REDACTED_PATH}", out)
    return out


class RedactingLogFilter(logging.Filter):
    """Logging filter ensuring no registered secrets or header tokens enter log sinks."""

    def __init__(self, redactor: SecretRedactor) -> None:
        super().__init__()
        self._redactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        rendered = record.getMessage()
        record.msg = self._redactor.redact(rendered)
        record.args = None
        return True
