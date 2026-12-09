"""VersionRelay Open API v1 client with R8 concurrency semaphore (<= 2 sessions) and resumable upload (P1-10)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx

DEFAULT_CHUNK_SIZE = 65536


class VersionRelayError(RuntimeError):
    """Base error for VersionRelay API v1 operations."""

    def __init__(self, message: str, *, status_code: int = 0, code: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class RelayAuthError(VersionRelayError):
    """Raised on HTTP 401 from VersionRelay."""


class RelayForbiddenError(VersionRelayError):
    """Raised on HTTP 403 from VersionRelay."""


class RelayConflictError(VersionRelayError):
    """Raised on HTTP 409 (ALREADY_SEALED / CONTENT_CONFLICT) from VersionRelay."""


class RelayChecksumError(VersionRelayError):
    """Raised on HTTP 422 (HASH_MISMATCH) from VersionRelay."""


class RelayConcurrencyError(VersionRelayError):
    """Raised on HTTP 429 (CONCURRENCY_LIMIT) from VersionRelay."""


def _parse_err(resp: httpx.Response) -> tuple[str, str]:
    try:
        data = resp.json()
        if isinstance(data, dict):
            return str(data.get("code", "")), str(data.get("message", resp.text))
    except ValueError:
        pass
    return "", resp.text


def _raise_for_relay_error(resp: httpx.Response) -> None:
    if resp.status_code < 400:
        return
    code, msg = _parse_err(resp)
    sc = resp.status_code
    if sc == 401:
        raise RelayAuthError(f"中转站认证失败：{msg}", status_code=sc, code=code or "UNAUTHORIZED")
    if sc == 403:
        raise RelayForbiddenError(f"中转站权限不足：{msg}", status_code=sc, code=code or "FORBIDDEN")
    if sc == 409:
        raise RelayConflictError(f"中转站状态冲突：{msg}", status_code=sc, code=code or "CONFLICT")
    if sc == 422:
        raise RelayChecksumError(f"中转站文件校验不通过：{msg}", status_code=sc, code=code or "HASH_MISMATCH")
    if sc == 429:
        raise RelayConcurrencyError(f"中转站并发限流：{msg}", status_code=sc, code=code or "CONCURRENCY_LIMIT")
    raise VersionRelayError(f"中转站接口异常（HTTP {sc}）：{msg}", status_code=sc, code=code)


class VersionRelayClient:
    """Client exclusively for the 6 VersionRelay Open API v1 routes (R1 / R8)."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        timeout_sec: float = 30.0,
        max_concurrent_sessions: int = 2,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._timeout_sec = timeout_sec
        # R8 hard cap: never exceed 2 concurrent ingest sessions.
        self.max_concurrent_sessions = max(1, min(int(max_concurrent_sessions), 2))
        self._semaphore = threading.BoundedSemaphore(self.max_concurrent_sessions)
        self._lock = threading.Lock()
        self.active_sessions = 0
        self.peak_concurrent_sessions = 0

    def close(self) -> None:
        return None

    def __enter__(self) -> VersionRelayClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    @contextmanager
    def ingest_slot(self) -> Iterator[None]:
        """Acquire one of at most 2 concurrent ingest slots (R8)."""
        self._semaphore.acquire()
        with self._lock:
            self.active_sessions += 1
            if self.active_sessions > self.peak_concurrent_sessions:
                self.peak_concurrent_sessions = self.active_sessions
        try:
            yield
        finally:
            with self._lock:
                self.active_sessions -= 1
            self._semaphore.release()

    def create_ingest(
        self,
        *,
        target_path: str,
        idempotency_key: str,
        files: list[dict[str, Any]],
    ) -> dict[str, Any]:
        payload = {
            "target_path": target_path,
            "idempotency_key": idempotency_key,
            "files": files,
        }
        with httpx.Client(trust_env=False, base_url=self._base_url, timeout=self._timeout_sec) as client:
            resp = client.post("/api/v1/ingest", json=payload, headers=self._headers())
        _raise_for_relay_error(resp)
        result: dict[str, Any] = resp.json()
        return result

    def upload_file_chunk(
        self,
        *,
        session_id: str,
        rel_path: str,
        chunk: bytes,
        offset: int = 0,
    ) -> dict[str, Any]:
        clean = rel_path.strip("/")
        with httpx.Client(trust_env=False, base_url=self._base_url, timeout=self._timeout_sec) as client:
            resp = client.put(
                f"/api/v1/ingest/{session_id}/files/{clean}",
                params={"offset": offset},
                content=chunk,
                headers=self._headers(),
            )
        _raise_for_relay_error(resp)
        result: dict[str, Any] = resp.json()
        return result

    def upload_file_resumable(
        self,
        *,
        session_id: str,
        rel_path: str,
        file_path: Path,
        start_offset: int = 0,
        chunk_size: int = 65536,
    ) -> int:
        """Upload a file in chunks starting at start_offset using ?offset= resume."""
        raw = file_path.read_bytes()
        step = max(1, chunk_size)
        offset = max(0, start_offset)
        if not raw and offset == 0:
            self.upload_file_chunk(session_id=session_id, rel_path=rel_path, chunk=b"", offset=0)
            return 0
        while offset < len(raw):
            chunk = raw[offset : offset + step]
            self.upload_file_chunk(
                session_id=session_id,
                rel_path=rel_path,
                chunk=chunk,
                offset=offset,
            )
            offset += len(chunk)
        return offset

    def complete_ingest(self, session_id: str) -> dict[str, Any]:
        with httpx.Client(trust_env=False, base_url=self._base_url, timeout=self._timeout_sec) as client:
            resp = client.post(
                f"/api/v1/ingest/{session_id}/complete",
                headers=self._headers(),
            )
        _raise_for_relay_error(resp)
        result: dict[str, Any] = resp.json()
        return result

    def seal(self, *, path: str, publish: bool = False) -> dict[str, Any]:
        with httpx.Client(trust_env=False, base_url=self._base_url, timeout=self._timeout_sec) as client:
            resp = client.post(
                "/api/v1/seal",
                json={"path": path, "publish": publish},
                headers=self._headers(),
            )
        _raise_for_relay_error(resp)
        result: dict[str, Any] = resp.json()
        return result

    def get_version_status(self, path: str) -> dict[str, Any]:
        clean = path.strip("/")
        with httpx.Client(trust_env=False, base_url=self._base_url, timeout=self._timeout_sec) as client:
            resp = client.get(f"/api/v1/versions/{clean}", headers=self._headers())
        _raise_for_relay_error(resp)
        result: dict[str, Any] = resp.json()
        return result

    def get_job_status(self, job_id: str) -> dict[str, Any]:
        with httpx.Client(trust_env=False, base_url=self._base_url, timeout=self._timeout_sec) as client:
            resp = client.get(f"/api/v1/jobs/{job_id}", headers=self._headers())
        _raise_for_relay_error(resp)
        result: dict[str, Any] = resp.json()
        return result
