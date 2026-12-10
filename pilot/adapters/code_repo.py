"""Strictly read-only Code Repository REST API client (P1-06, R1).

This client ONLY issues HTTP GET requests. Zero write endpoints or mutating
HTTP methods are ever called against the code repository.
"""

from __future__ import annotations

import base64
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx


class CodeRepoError(RuntimeError):
    """Base error for code repository checks."""


class RepoAuthError(CodeRepoError):
    """Raised on HTTP 401 from the code repository."""


class RepoRateLimitError(CodeRepoError):
    """Raised when HTTP 429 persists after exhausting retries."""

    def __init__(self, message: str, *, attempts: int, last_retry_after_sec: int) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.last_retry_after_sec = last_retry_after_sec


def _is_write_scope(scope: str) -> bool:
    s = scope.strip().lower()
    return s.startswith("write:") or s in {"admin", "repo", "all"}


class CodeRepoClient:
    """GET-only Gitea-style REST client with 429 Retry-After backoff and scope self-check."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        timeout_sec: float = 10.0,
        max_retries: int = 3,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._timeout_sec = timeout_sec
        self._max_retries = max(0, max_retries)
        self._sleep = sleep_fn
        self.rate_limit_waits: list[int] = []
        # RP-O4: one keep-alive client shared by all calls (and by the material-check threads).
        self._client: httpx.Client | None = None
        self._client_lock = threading.Lock()

    def _http(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.Client(
                    trust_env=False, base_url=self._base_url, timeout=self._timeout_sec
                )
            return self._client

    def close(self) -> None:
        with self._client_lock:
            client, self._client = self._client, None
        if client is not None:
            client.close()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"token {self._token}"}

    def _get(self, path: str, *, params: dict[str, Any] | None = None) -> httpx.Response:
        attempts = 0
        last_retry_after = 0
        client = self._http()
        while True:
            attempts += 1
            resp = client.get(path, headers=self._headers(), params=params)
            if resp.status_code == 401:
                raise RepoAuthError("代码库只读令牌无效或已过期（HTTP 401）")
            if resp.status_code == 429:
                raw_ra = resp.headers.get("Retry-After", "1")
                try:
                    wait_sec = max(0, int(raw_ra))
                except ValueError:
                    wait_sec = 1
                last_retry_after = wait_sec
                if attempts > self._max_retries:
                    raise RepoRateLimitError(
                        f"代码库接口触发限流（HTTP 429），已重试 {self._max_retries} 次仍失败",
                        attempts=attempts,
                        last_retry_after_sec=last_retry_after,
                    )
                self.rate_limit_waits.append(wait_sec)
                self._sleep(float(wait_sec))
                continue
            return resp

    def check_token_scope(self) -> tuple[list[str], dict[str, Any] | None]:
        """Query /api/v1/user and return (scopes, non_blocking_warning_or_none)."""
        resp = self._get("/api/v1/user")
        if resp.status_code >= 400:
            raise CodeRepoError(f"代码库令牌权限自检失败（HTTP {resp.status_code}）")
        data = resp.json()
        scopes = [str(s) for s in data.get("scopes", [])]
        write_scopes = [s for s in scopes if _is_write_scope(s)]
        if write_scopes:
            warning = {
                "code": "TOKEN_WRITE_SCOPE_WARNING",
                "message": "当前代码库只读令牌包含写权限，建议更换为仅含 read 权限的令牌",
                "write_scopes": write_scopes,
            }
            return scopes, warning
        return scopes, None

    def repo_exists(self, repo: str) -> bool:
        resp = self._get(f"/api/v1/repos/{repo}")
        if resp.status_code == 404:
            return False
        if resp.status_code >= 400:
            raise CodeRepoError(f"查询仓库 {repo} 失败（HTTP {resp.status_code}）")
        return True

    def branch_exists(self, repo: str, branch: str) -> bool:
        resp = self._get(f"/api/v1/repos/{repo}/branches/{branch}")
        if resp.status_code == 404:
            return False
        if resp.status_code >= 400:
            raise CodeRepoError(f"查询分支 {repo}@{branch} 失败（HTTP {resp.status_code}）")
        return True

    def get_commit(self, repo: str, commit: str) -> dict[str, Any] | None:
        resp = self._get(f"/api/v1/repos/{repo}/git/commits/{commit}")
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise CodeRepoError(f"查询提交 {repo}@{commit[:8]} 失败（HTTP {resp.status_code}）")
        result: dict[str, Any] = resp.json()
        return result

    def file_exists(self, repo: str, file_path: str) -> bool:
        clean = file_path.strip("/")
        resp = self._get(f"/api/v1/repos/{repo}/contents/{clean}")
        if resp.status_code == 404:
            return False
        if resp.status_code >= 400:
            raise CodeRepoError(f"查询文件 {repo}:{clean} 失败（HTTP {resp.status_code}）")
        data = resp.json()
        return isinstance(data, dict) and data.get("type") == "file"

    def dir_non_empty(self, repo: str, dir_path: str = "sql") -> bool:
        clean = dir_path.strip("/")
        resp = self._get(f"/api/v1/repos/{repo}/contents/{clean}")
        if resp.status_code == 404:
            return False
        if resp.status_code >= 400:
            raise CodeRepoError(f"查询目录 {repo}:{clean} 失败（HTTP {resp.status_code}）")
        data = resp.json()
        return isinstance(data, list) and len(data) > 0

    def get_file_text(self, repo: str, file_path: str) -> str | None:
        """Read a text file's decoded contents via GET (used by packaging/manual fetch)."""
        clean = file_path.strip("/")
        resp = self._get(f"/api/v1/repos/{repo}/contents/{clean}")
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise CodeRepoError(f"读取文件 {repo}:{clean} 失败（HTTP {resp.status_code}）")
        data = resp.json()
        if not isinstance(data, dict) or data.get("type") != "file":
            return None
        content = str(data.get("content", ""))
        if data.get("encoding") == "base64":
            return base64.b64decode(content.encode("ascii")).decode("utf-8", errors="replace")
        return content

    def get_blame(self, repo: str, file_path: str, line: int) -> dict[str, Any] | None:
        """Read line blame metadata via GET (used by failure attribution)."""
        clean = file_path.strip("/")
        resp = self._get(f"/api/v1/repos/{repo}/blame/{clean}", params={"line": line})
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise CodeRepoError(f"查询 blame {repo}:{clean}:{line} 失败（HTTP {resp.status_code}）")
        result: dict[str, Any] = resp.json()
        return result
