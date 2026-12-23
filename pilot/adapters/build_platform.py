"""Build Platform adapter with external YAML label config and SHA-256 verification (P1-07)."""

from __future__ import annotations

import hashlib
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import yaml

from pilot.core.credential_provider import (
    CredentialProvider,
    CredentialUnavailableError,
    auth_headers,
)
from pilot.core.effects import EXTERNAL_REF_RE


class BuildPlatformError(RuntimeError):
    """Base error for build platform operations."""


class BuildNotSentError(BuildPlatformError):
    """No connection was made, so the request certainly did not reach the build platform."""


class BuildOutcomeUnknownError(BuildPlatformError):
    """The trigger request may have reached the build platform; it must not be sent again."""


class BuildDisabledError(BuildPlatformError):
    """Raised when the build platform execute button is disabled (HTTP 409)."""


class BuildChecksumError(BuildPlatformError):
    """Raised when downloaded artifact SHA-256 does not match upstream metadata."""


class BuildCredentialError(BuildPlatformError):
    """Credential missing, undecryptable by this account, or refused by the build platform."""


DOWNLOAD_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class BuildLabelConfig:
    default_batch: str = "B44"
    default_region: str = "DEMO-REGION"
    default_type: str = "FULL"
    field_version: str = "label_version"
    field_batch: str = "label_batch"
    field_region: str = "label_region"
    field_type: str = "label_type"
    field_joblist: str = "joblist"


def load_build_labels(path: Path | str) -> BuildLabelConfig:
    """Load external YAML build label configuration."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("build label config must be a YAML mapping")
    section = raw.get("build_labels", raw)
    if not isinstance(section, dict):
        raise ValueError("build_labels section must be a mapping")
    fields = section.get("field_names", {})
    if not isinstance(fields, dict):
        fields = {}
    return BuildLabelConfig(
        default_batch=str(section.get("default_batch", "B44")),
        default_region=str(section.get("default_region", "DEMO-REGION")),
        default_type=str(section.get("default_type", "FULL")),
        field_version=str(fields.get("version", "label_version")),
        field_batch=str(fields.get("batch", "label_batch")),
        field_region=str(fields.get("region", "label_region")),
        field_type=str(fields.get("type", "label_type")),
        field_joblist=str(fields.get("joblist", "joblist")),
    )


def normalize_joblist(items: list[str] | str) -> str:
    """Convert module list or comma/newline string to strictly newline-separated joblist."""
    raw_tokens: list[str] = []
    if isinstance(items, str):
        for chunk in items.replace(",", "\n").splitlines():
            raw_tokens.append(chunk)
    else:
        for item in items:
            for chunk in str(item).replace(",", "\n").splitlines():
                raw_tokens.append(chunk)

    seen: set[str] = set()
    cleaned: list[str] = []
    for tok in raw_tokens:
        val = tok.strip()
        if val and val not in seen:
            seen.add(val)
            cleaned.append(val)
    if not cleaned:
        raise ValueError("joblist must contain at least one module")
    return "\n".join(cleaned)


BUILD_PLATFORM_SYSTEM = "build_platform"


class BuildPlatformClient:
    """Client for triggering, polling, fetching logs, and downloading verified artifacts.

    RB3: credentials come from a CredentialProvider, asked right before every request (never
    stored on the client, never logged). One keep-alive httpx.Client is shared by all calls.
    ``base_url`` may be omitted when the credential carries the endpoint.
    """

    def __init__(
        self,
        *,
        base_url: str = "",
        timeout_sec: float = 15.0,
        credentials: CredentialProvider | None = None,
        system: str = BUILD_PLATFORM_SYSTEM,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_sec = timeout_sec
        self._credentials = credentials
        self._system = system
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()

    def _resolve(self) -> tuple[str, dict[str, str]]:
        headers: dict[str, str] = {}
        base = self._base_url
        if self._credentials is not None:
            try:
                cred = self._credentials.get(self._system)
            except CredentialUnavailableError as exc:
                raise BuildCredentialError(str(exc)) from exc
            headers = auth_headers(cred)
            if not base:
                base = cred.endpoint.rstrip("/")
        if not base:
            raise BuildPlatformError("构建平台地址未配置（凭据里的 endpoint 为空）")
        return base, headers

    def _http(self) -> httpx.Client:
        with self._lock:
            if self._client is None:
                self._client = httpx.Client(trust_env=False, timeout=self._timeout_sec)
            return self._client

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        base, headers = self._resolve()
        try:
            return self._http().request(method, base + path, headers=headers, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise BuildNotSentError(f"连不上构建平台：{type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            raise BuildPlatformError(f"构建平台请求失败：{type(exc).__name__}") from exc

    def trigger_build(
        self,
        *,
        version: str,
        batch: str,
        region: str,
        build_type: str,
        modules: list[str] | str,
        label_config: BuildLabelConfig,
    ) -> dict[str, Any]:
        joblist_text = normalize_joblist(modules)
        form_data = {
            label_config.field_version: version.strip(),
            label_config.field_batch: batch.strip(),
            label_config.field_region: region.strip(),
            label_config.field_type: build_type.strip(),
            label_config.field_joblist: joblist_text,
        }
        try:
            resp = self._request("POST", "/build/trigger", data=form_data)
        except (BuildCredentialError, BuildNotSentError):
            raise
        except BuildPlatformError as exc:
            raise BuildOutcomeUnknownError(str(exc)) from exc
        if resp.status_code in (401, 403):
            raise BuildCredentialError(f"构建平台拒绝凭据（HTTP {resp.status_code}），请核对凭据")
        if resp.status_code == 409:
            raise BuildDisabledError("构建平台当前禁止执行构建（执行按钮不可用）")
        # 408 and 5xx may come from a proxy after the platform already accepted the request.
        if resp.status_code == 408 or resp.status_code >= 500 or 300 <= resp.status_code < 400:
            raise BuildOutcomeUnknownError(f"触发构建没有得到明确结果（HTTP {resp.status_code}）")
        if resp.status_code >= 400:
            raise BuildPlatformError(f"触发构建失败（HTTP {resp.status_code}）")
        try:
            result = resp.json()
        except ValueError as exc:
            raise BuildOutcomeUnknownError("构建平台的应答无法识别") from exc
        build_id = result.get("build_id") if isinstance(result, dict) else None
        if isinstance(build_id, bool) or not isinstance(build_id, (str, int)):
            raise BuildOutcomeUnknownError("构建平台未返回有效构建编号")
        if not EXTERNAL_REF_RE.fullmatch(str(build_id).strip()):
            raise BuildOutcomeUnknownError("构建平台未返回有效构建编号")
        return {**result, "build_id": str(build_id).strip()}

    def get_build_status(self, build_id: str) -> dict[str, Any]:
        resp = self._request("GET", f"/build/{build_id}")
        if resp.status_code in (401, 403):
            raise BuildCredentialError(f"构建平台拒绝凭据（HTTP {resp.status_code}），请核对凭据")
        if resp.status_code >= 400:
            raise BuildPlatformError(f"查询构建状态失败（HTTP {resp.status_code}）")
        result: dict[str, Any] = resp.json()
        return result

    def get_build_log(self, build_id: str) -> str:
        resp = self._request("GET", f"/build/{build_id}/log")
        if resp.status_code in (401, 403):
            raise BuildCredentialError(f"构建平台拒绝凭据（HTTP {resp.status_code}），请核对凭据")
        if resp.status_code >= 400:
            raise BuildPlatformError(f"获取构建日志失败（HTTP {resp.status_code}）")
        return resp.text

    def download_artifact(
        self,
        build_id: str,
        *,
        dest_path: Path,
        expected_sha256: str | None = None,
    ) -> str:
        """Stream the artifact to a temp file, hashing as it goes; rename only when verified."""
        base, headers = self._resolve()
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest_path.with_name(dest_path.name + ".part")
        digest = hashlib.sha256()
        try:
            with self._http().stream("GET", f"{base}/build/{build_id}/artifact", headers=headers) as resp:
                if resp.status_code in (401, 403):
                    raise BuildCredentialError(f"构建平台拒绝凭据（HTTP {resp.status_code}），请核对凭据")
                if resp.status_code >= 400:
                    raise BuildPlatformError(f"下载构建产物失败（HTTP {resp.status_code}）")
                header_sha = resp.headers.get("X-Artifact-Sha256", "").strip()
                with tmp.open("wb") as fh:
                    for chunk in resp.iter_bytes(DOWNLOAD_CHUNK):
                        digest.update(chunk)
                        fh.write(chunk)
                    fh.flush()
                    os.fsync(fh.fileno())
        except httpx.HTTPError as exc:
            tmp.unlink(missing_ok=True)
            raise BuildPlatformError(f"下载构建产物失败：{type(exc).__name__}") from exc
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        actual_sha = digest.hexdigest()
        if (expected_sha256 and actual_sha != expected_sha256.strip()) or (
            header_sha and actual_sha != header_sha
        ):
            tmp.unlink(missing_ok=True)
            which = "构建状态声明" if expected_sha256 and actual_sha != expected_sha256.strip() else "响应头"
            raise BuildChecksumError(f"下载产物 SHA-256 与{which}不一致")
        os.replace(tmp, dest_path)
        return actual_sha
