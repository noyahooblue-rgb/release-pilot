"""Build Platform adapter with external YAML label config and SHA-256 verification (P1-07)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import yaml


class BuildPlatformError(RuntimeError):
    """Base error for build platform operations."""


class BuildDisabledError(BuildPlatformError):
    """Raised when the build platform execute button is disabled (HTTP 409)."""


class BuildChecksumError(BuildPlatformError):
    """Raised when downloaded artifact SHA-256 does not match upstream metadata."""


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


class BuildPlatformClient:
    """Client for triggering, polling, fetching logs, and downloading verified artifacts."""

    def __init__(self, *, base_url: str, timeout_sec: float = 15.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_sec = timeout_sec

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
        with httpx.Client(trust_env=False, base_url=self._base_url, timeout=self._timeout_sec) as client:
            resp = client.post("/build/trigger", data=form_data)
        if resp.status_code == 409:
            raise BuildDisabledError("构建平台当前禁止执行构建（执行按钮不可用）")
        if resp.status_code >= 400:
            raise BuildPlatformError(f"触发构建失败（HTTP {resp.status_code}）")
        result: dict[str, Any] = resp.json()
        return result

    def get_build_status(self, build_id: str) -> dict[str, Any]:
        with httpx.Client(trust_env=False, base_url=self._base_url, timeout=self._timeout_sec) as client:
            resp = client.get(f"/build/{build_id}")
        if resp.status_code >= 400:
            raise BuildPlatformError(f"查询构建状态失败（HTTP {resp.status_code}）")
        result: dict[str, Any] = resp.json()
        return result

    def get_build_log(self, build_id: str) -> str:
        with httpx.Client(trust_env=False, base_url=self._base_url, timeout=self._timeout_sec) as client:
            resp = client.get(f"/build/{build_id}/log")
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
        with httpx.Client(trust_env=False, base_url=self._base_url, timeout=self._timeout_sec) as client:
            resp = client.get(f"/build/{build_id}/artifact")
        if resp.status_code >= 400:
            raise BuildPlatformError(f"下载构建产物失败（HTTP {resp.status_code}）")
        raw = resp.content
        actual_sha = hashlib.sha256(raw).hexdigest()
        header_sha = resp.headers.get("X-Artifact-Sha256", "").strip()
        if expected_sha256 and actual_sha != expected_sha256.strip():
            raise BuildChecksumError("下载产物 SHA-256 与构建状态声明不一致")
        if header_sha and actual_sha != header_sha:
            raise BuildChecksumError("下载产物 SHA-256 与响应头不一致")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(raw)
        return actual_sha
