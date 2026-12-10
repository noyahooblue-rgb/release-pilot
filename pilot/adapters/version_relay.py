"""VersionRelay Open API v1 client with R8 concurrency semaphore (<= 2 sessions) and resumable upload (P1-10)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO

import httpx

from pilot.core.credential_provider import CredentialProvider, CredentialUnavailableError

#: Upload chunk size. Large enough to keep per-request overhead small, small enough to bound memory.
DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024

#: R8: at most two connections to the relay, whatever the number of orders.
MAX_CONNECTIONS = 2

#: Size of the pieces a chunk body is streamed in.
_PIECE = 64 * 1024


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


class RelayNotFoundError(VersionRelayError):
    """Raised on HTTP 404 (session_not_found after a relay restart, job or version unknown)."""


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
        if code == "scope_denied":
            msg = f"{msg}（中转站令牌缺少所需权限范围：入库需 ingest，封版需 seal，发布需 seal+publish）"
        raise RelayForbiddenError(f"中转站权限不足：{msg}", status_code=sc, code=code or "FORBIDDEN")
    if sc == 404:
        raise RelayNotFoundError(f"中转站找不到对象：{msg}", status_code=sc, code=code or "NOT_FOUND")
    if sc == 409:
        raise RelayConflictError(f"中转站状态冲突：{msg}", status_code=sc, code=code or "CONFLICT")
    if sc == 422:
        raise RelayChecksumError(f"中转站文件校验不通过：{msg}", status_code=sc, code=code or "HASH_MISMATCH")
    if sc == 429:
        raise RelayConcurrencyError(f"中转站并发限流：{msg}", status_code=sc, code=code or "CONCURRENCY_LIMIT")
    raise VersionRelayError(f"中转站接口异常（HTTP {sc}）：{msg}", status_code=sc, code=code)


class VersionRelayClient:
    """Client exclusively for the 6 VersionRelay Open API v1 routes (R1 / R8).

    One ``httpx.Client`` is kept for the life of this object (connection reuse, at most two
    connections). Use it as a context manager, or call :meth:`close`.
    """

    def __init__(
        self,
        *,
        base_url: str,
        token: str = "",
        timeout_sec: float = 30.0,
        max_concurrent_sessions: int = 2,
        credentials: CredentialProvider | None = None,
        system: str = "version_relay",
        session_semaphore: threading.BoundedSemaphore | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        # RB3: with a provider the token is read right before every request, so the one
        # process-wide client (and its R8 semaphore) survives a credential change.
        self._credentials = credentials
        self._system = system
        self._timeout_sec = timeout_sec
        # R8 hard cap: never exceed 2 concurrent ingest sessions.
        self.max_concurrent_sessions = max(1, min(int(max_concurrent_sessions), 2))
        self._semaphore = session_semaphore or threading.BoundedSemaphore(self.max_concurrent_sessions)
        self._lock = threading.Lock()
        self._http_client: httpx.Client | None = None
        self.active_sessions = 0
        self.peak_concurrent_sessions = 0

    def _http(self) -> httpx.Client:
        with self._lock:
            if self._http_client is None or self._http_client.is_closed:
                self._http_client = httpx.Client(
                    trust_env=False,
                    base_url=self._base_url,
                    timeout=self._timeout_sec,
                    limits=httpx.Limits(
                        max_connections=MAX_CONNECTIONS,
                        max_keepalive_connections=MAX_CONNECTIONS,
                    ),
                )
            return self._http_client

    def close(self) -> None:
        with self._lock:
            client, self._http_client = self._http_client, None
        if client is not None:
            client.close()

    def __enter__(self) -> VersionRelayClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _headers(self) -> dict[str, str]:
        token = self._token
        if self._credentials is not None:
            try:
                token = self._credentials.get(self._system).secret
            except CredentialUnavailableError as exc:
                raise RelayAuthError(str(exc), status_code=0, code="credential_unavailable") from exc
        return {"Authorization": f"Bearer {token}"}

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

    def _json(self, resp: httpx.Response) -> dict[str, Any]:
        _raise_for_relay_error(resp)
        result: dict[str, Any] = resp.json()
        return result

    def create_ingest(
        self,
        *,
        target_path: str,
        files: list[dict[str, Any]],
        idempotency_key: str = "",
        client_ref: str = "",
        attempt_no: int = 0,
    ) -> dict[str, Any]:
        """API 1.1: client_ref + target_path + attempt_no is the idempotency key (not token-bound)."""
        payload: dict[str, Any] = {"target_path": target_path, "files": files}
        if client_ref:
            payload["client_ref"] = client_ref
            payload["attempt_no"] = max(1, int(attempt_no))
        elif idempotency_key:
            payload["idempotency_key"] = idempotency_key
        return self._json(self._http().post("/api/v1/ingest", json=payload, headers=self._headers()))

    def upload_file_chunk(
        self,
        *,
        session_id: str,
        rel_path: str,
        chunk: bytes,
        offset: int = 0,
    ) -> dict[str, Any]:
        clean = rel_path.strip("/")
        resp = self._http().put(
            f"/api/v1/ingest/{session_id}/files/{clean}",
            params={"offset": offset},
            content=chunk,
            headers=self._headers(),
        )
        return self._json(resp)

    def upload_file_range(
        self,
        *,
        session_id: str,
        rel_path: str,
        fh: BinaryIO,
        offset: int,
        length: int,
    ) -> dict[str, Any]:
        """PUT ``length`` bytes read from ``fh`` (already positioned at ``offset``).

        The body is sent from an iterator in small pieces, so memory stays flat however large
        ``length`` is. (A ``bytes`` body is kept alive by httpx until the garbage collector
        breaks a reference cycle: four MiB per chunk piling up.)
        """

        def body() -> Iterator[bytes]:
            remaining = length
            while remaining > 0:
                piece = fh.read(min(_PIECE, remaining))
                if not piece:
                    raise VersionRelayError("file ended before the announced chunk length")
                remaining -= len(piece)
                yield piece

        clean = rel_path.strip("/")
        resp = self._http().put(
            f"/api/v1/ingest/{session_id}/files/{clean}",
            params={"offset": offset},
            content=body(),
            headers={**self._headers(), "Content-Length": str(length)},
        )
        return self._json(resp)

    def upload_file_resumable(
        self,
        *,
        session_id: str,
        rel_path: str,
        file_path: Path,
        start_offset: int = 0,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> int:
        """Upload a file in chunks starting at start_offset using ?offset= resume.

        The file is never read as a whole: each chunk is streamed from disk.
        """
        step = max(1, chunk_size)
        offset = max(0, start_offset)
        size = file_path.stat().st_size
        if size == 0 and offset == 0:
            self.upload_file_chunk(session_id=session_id, rel_path=rel_path, chunk=b"", offset=0)
            return 0
        with file_path.open("rb") as fh:
            fh.seek(offset)
            while offset < size:
                length = min(step, size - offset)
                self.upload_file_range(
                    session_id=session_id,
                    rel_path=rel_path,
                    fh=fh,
                    offset=offset,
                    length=length,
                )
                offset += length
        return offset

    def complete_ingest(self, session_id: str) -> dict[str, Any]:
        return self._json(
            self._http().post(f"/api/v1/ingest/{session_id}/complete", headers=self._headers())
        )

    def seal(
        self,
        *,
        path: str,
        publish: bool = False,
        folders: list[str] | None = None,
        client_ref: str = "",
        attempt_no: int = 0,
    ) -> dict[str, Any]:
        """Seal a 3-level type layer (or 4-level version); publish=true needs seal+publish scopes.

        ``folders`` is only meaningful with a 3-level layer path and publish=true: the version
        folders this publish pushes (the whole layer is sealed either way).
        """
        payload: dict[str, Any] = {"path": path, "publish": publish}
        if folders:
            payload["folders"] = list(folders)
        if client_ref:
            payload["client_ref"] = client_ref
            payload["attempt_no"] = max(1, int(attempt_no))
        return self._json(self._http().post("/api/v1/seal", json=payload, headers=self._headers()))

    def claim_ingest_file(self, *, session_id: str, file_rel: str, handoff_rel: str) -> dict[str, Any]:
        """API 1.1 same-machine handoff: the relay renames handoff_rel into the session.

        409 handoff_disabled means the fast path is off; callers fall back to PUT.
        """
        return self._json(
            self._http().post(
                f"/api/v1/ingest/{session_id}/claim",
                json={"file": file_rel.strip("/"), "handoff_rel": handoff_rel},
                headers=self._headers(),
            )
        )

    def get_relay_status(self) -> dict[str, Any]:
        """GET /api/v1/status: version, api_version, active_downloads, max_streams (no scopes)."""
        return self._json(self._http().get("/api/v1/status", headers=self._headers()))

    def get_version_status(self, path: str) -> dict[str, Any]:
        clean = path.strip("/")
        return self._json(self._http().get(f"/api/v1/versions/{clean}", headers=self._headers()))

    def get_job_status(self, job_id: str) -> dict[str, Any]:
        return self._json(self._http().get(f"/api/v1/jobs/{job_id}", headers=self._headers()))
