"""Step P1-09: Release packaging from external YAML template with manifest SHA-256 and safe cleanup."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from pilot.adapters.code_repo import CodeRepoClient, CodeRepoError
from pilot.core.state_machine import Order, OrderStore, Stage

#: One relay path segment: no separators, no dot-segments, no control characters.
_SEGMENT_RE = re.compile(r"[^/\\\x00-\x1f:*?\"<>|]{1,128}")


class PathTraversalError(ValueError):
    """Raised when a path attempts to escape its permitted root directory."""


@dataclass(frozen=True)
class VersionBucketRule:
    prefix: str
    bucket: str
    formal: bool = True


@dataclass(frozen=True)
class PackageTemplate:
    default_bucket: str
    version_buckets: tuple[VersionBucketRule, ...]
    app_subdir: str = "01_app"
    sql_subdir: str = "02_sql"
    doc_subdir: str = "03_doc"

    def resolve_bucket(self, version_name: str) -> tuple[str, bool]:
        """Return (bucket_name, matched_known_prefix)."""
        for rule in self.version_buckets:
            if version_name.startswith(rule.prefix):
                return rule.bucket, True
        return self.default_bucket, False

    def is_formal(self, version_name: str) -> bool:
        """Formal unless the matching rule says ``formal: false``: unknown versions get the strict rules."""
        for rule in self.version_buckets:
            if version_name.startswith(rule.prefix):
                return rule.formal
        return True


def load_package_template(path: Path | str) -> PackageTemplate:
    """Load external YAML packaging layout configuration."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("packaging template must be a YAML mapping")
    section = raw.get("packaging", raw)
    if not isinstance(section, dict):
        raise ValueError("packaging section must be a mapping")
    rules_raw = section.get("version_buckets", [])
    rules = tuple(
        VersionBucketRule(
            prefix=str(r["prefix"]), bucket=str(r["bucket"]), formal=r.get("formal") is not False
        )
        for r in rules_raw
        if isinstance(r, dict) and r.get("prefix") and r.get("bucket")
    )
    subdirs = section.get("subdirs", {})
    if not isinstance(subdirs, dict):
        subdirs = {}
    return PackageTemplate(
        default_bucket=str(section.get("default_bucket", "DEMO-DEFAULT")),
        version_buckets=rules,
        app_subdir=str(subdirs.get("app", "01_app")),
        sql_subdir=str(subdirs.get("sql", "02_sql")),
        doc_subdir=str(subdirs.get("doc", "03_doc")),
    )


def compute_manifest_sha256(file_hashes: dict[str, str]) -> str:
    """Canonical manifest SHA-256 matching VersionRelay API v1."""
    payload = json.dumps(sorted(file_hashes.items()), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _ensure_within(root: Path, candidate: Path) -> Path:
    root_resolved = root.resolve()
    cand_resolved = candidate.resolve()
    if cand_resolved == root_resolved:
        raise PathTraversalError("target path must be a strict child of work root")
    try:
        cand_resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise PathTraversalError("target path escapes permitted work root") from exc
    return cand_resolved


def safe_cleanup_workdir(work_root: Path, order_subdir: str | Path) -> bool:
    """Safely remove a single local per-order scratch directory inside work_root.

    Strictly rejects '..' path traversal, absolute escapes, or work_root itself.
    """
    raw_str = str(order_subdir)
    if not raw_str.strip() or ".." in Path(raw_str).parts or Path(raw_str).is_absolute():
        raise PathTraversalError("unsafe workdir path rejected")
    target = _ensure_within(work_root, work_root / order_subdir)
    if not target.exists():
        return False
    if not target.is_dir() or target.is_symlink():
        raise PathTraversalError("target workdir must be a real directory")
    shutil.rmtree(target)
    return True


@dataclass(frozen=True)
class ZipLimits:
    max_entries: int = 20000
    max_total_bytes: int = 16 * 1024**3
    max_ratio: float = 1000.0
    ratio_min_size: int = 1024 * 1024


class ZipBombError(PathTraversalError):
    """The archive exceeds the configured entry, size or compression-ratio limits."""


_CHUNK = 1024 * 1024


def sha256_stream(path: Path) -> tuple[int, str]:
    """(size, sha256 hex) of a file, read one chunk at a time."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while True:
            block = fh.read(_CHUNK)
            if not block:
                break
            size += len(block)
            digest.update(block)
    return size, digest.hexdigest()


_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
)


def windows_unsafe_segment(seg: str) -> bool:
    """True for a path segment Windows cannot store as named.

    Reserved device names (CON, PRN, AUX, NUL, COM1-9, LPT1-9), with or without an extension
    and in any case ("nul.txt", "Com1.log"), open the device instead of a file. A trailing dot
    or space is silently dropped by Windows, so "a." and "a" would become the same file.
    """
    if seg.endswith((".", " ")):
        return True
    stem = seg.split(".", 1)[0].rstrip(" ").upper()
    return stem in _WINDOWS_RESERVED


def is_safe_segment(name: str) -> bool:
    """One file or directory name that every platform stores as written."""
    return bool(_SEGMENT_RE.fullmatch(name)) and name.strip(".") != "" and not windows_unsafe_segment(name)


def has_safe_names(entry: dict[str, Any]) -> bool:
    """Whether a module and its manual may give their names to files of the package."""
    return is_safe_segment(str(entry["module"])) and is_safe_segment(Path(str(entry["manual_path"])).name)


def _member_rel(raw_name: str) -> str:
    """Normalised relative path of a zip member, the same on every platform.

    Backslashes count as separators (archives built on Windows use them, and on Windows they ARE
    separators, so a check that ignores them is a check that does not run there). Empty and "."
    segments are dropped. Anything absolute, with a drive, a UNC prefix, ".." or a colon (NTFS
    alternate stream) is refused.
    """
    name = raw_name.replace("\\", "/")
    if name.startswith("/") or (len(name) >= 2 and name[1] == ":"):
        raise PathTraversalError(f"unsafe zip member rejected: {raw_name}")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." or ":" in p for p in parts):
        raise PathTraversalError(f"unsafe zip member rejected: {raw_name}")
    if any(windows_unsafe_segment(p) for p in parts):
        raise PathTraversalError(f"zip member name not storable on Windows: {raw_name}")
    return "/".join(parts)


def safe_extract_zip(
    zip_path: Path, dest_dir: Path, *, limits: ZipLimits = ZipLimits()
) -> dict[str, tuple[int, str]]:
    """Extract a zip without ever holding a member in memory; return rel -> (size, sha256).

    Everything that can be judged from the archive's directory is judged BEFORE the first byte is
    written: path tricks, entry count, declared total size, compression ratio. While writing, the
    bytes actually produced are counted again, so a header that lies cannot get past the limits.
    """
    result: dict[str, tuple[int, str]] = {}
    with zipfile.ZipFile(zip_path, "r") as zf:
        members = [
            i for i in zf.infolist() if not (i.is_dir() or i.filename.endswith("\\"))
        ]
        if len(members) > limits.max_entries:
            raise ZipBombError(f"archive has {len(members)} entries (limit {limits.max_entries})")
        declared_total = 0
        rels: dict[int, str] = {}
        seen: dict[str, str] = {}
        for idx, info in enumerate(members):
            rel = _member_rel(info.filename)
            # Case-insensitive: the target is a Windows file system, where A.TXT overwrites a.txt.
            key = rel.casefold()
            if key in seen:
                raise PathTraversalError(
                    f"duplicate zip member rejected: {info.filename} (same file as {seen[key]})"
                )
            seen[key] = info.filename
            rels[idx] = rel
            _ensure_within(dest_dir, dest_dir / rel)
            declared_total += info.file_size
            if declared_total > limits.max_total_bytes:
                raise ZipBombError(
                    f"archive expands beyond {limits.max_total_bytes} bytes (declared)"
                )
            if info.file_size >= limits.ratio_min_size and (
                info.compress_size == 0 or info.file_size / info.compress_size > limits.max_ratio
            ):
                raise ZipBombError(f"compression ratio of {info.filename} exceeds the limit")

        dest_dir.mkdir(parents=True, exist_ok=True)
        written_total = 0
        for idx, info in enumerate(members):
            rel = rels[idx]
            target = _ensure_within(dest_dir, dest_dir / rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(target.name + ".part")
            digest = hashlib.sha256()
            size = 0
            try:
                with zf.open(info) as src, partial.open("wb") as dst:
                    while True:
                        block = src.read(_CHUNK)
                        if not block:
                            break
                        size += len(block)
                        written_total += len(block)
                        if size > info.file_size or written_total > limits.max_total_bytes:
                            raise ZipBombError(f"{info.filename} expands beyond its declared size")
                        digest.update(block)
                        dst.write(block)
                partial.replace(target)
            except BaseException:
                partial.unlink(missing_ok=True)
                raise
            result[rel] = (size, digest.hexdigest())
    return result


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> list[Path]:
    """Compatibility wrapper: the extracted paths only."""
    return [dest_dir / rel for rel in safe_extract_zip(zip_path, dest_dir)]


def run_package_step(
    store: OrderStore,
    order_id: str,
    *,
    template: PackageTemplate,
    artifacts_dir: Path,
    work_root: Path,
    code_repo: CodeRepoClient | None,
    manual_file: Callable[[dict[str, Any]], Path | None] | None = None,
    actor: str = "system",
    relay_project: str = "",
    batch: str = "",
) -> Order:
    """Package verified build artifact + read-only manuals into 3-directory layout with manifest SHA-256.

    ``manual_file`` finds a change manual that a person handed over; without it the manuals are
    read from the code repository.
    """
    order = store.get_order(order_id)
    if order.stage != Stage.PACKAGE:
        raise ValueError(f"expected order in PACKAGE, got {order.stage.value}")

    build_info = order.plan.get("build", {})
    artifact_file = str(build_info.get("artifact_file", "")).strip()
    if not artifact_file:
        return store.fail_to_needs_action(
            order_id,
            reason_code="MISSING_BUILD_ARTIFACT",
            reason_message="缺少构建产物记录，请先完成构建步骤",
            actor=actor,
            evidence={"stage": Stage.PACKAGE.value},
        )

    artifact_path = artifacts_dir / Path(artifact_file).name
    if not artifact_path.is_file():
        return store.fail_to_needs_action(
            order_id,
            reason_code="MISSING_BUILD_ARTIFACT",
            reason_message="构建产物文件不存在，请重新下载或重试构建",
            actor=actor,
            evidence={"artifact_file": Path(artifact_file).name},
        )

    bucket, matched_prefix = template.resolve_bucket(order.version_name)
    # RB4 (overall design: project / batch / type layer / sub-version). The project comes from
    # site config, the batch from the order, the type layer from the template. Without a
    # project configured the legacy 2-level path is kept (offline demo only).
    if relay_project.strip():
        batch_name = (batch or str(order.plan.get("batch", ""))).strip()
        bad = [
            n
            for n, v in (("项目", relay_project.strip()), ("批次", batch_name), ("版本", order.version_name))
            if not is_safe_segment(v)
        ]
        if not batch_name or bad:
            return store.fail_to_needs_action(
                order_id,
                reason_code="INVALID_TARGET_PATH",
                reason_message=(
                    "发版单缺少批次，无法确定中转站目标路径（项目/批次/类型层/版本）"
                    if not batch_name
                    else f"中转站目标路径的{'、'.join(bad)}含非法字符"
                ),
                actor=actor,
                evidence={"stage": Stage.PACKAGE.value},
            )
        layer_path = f"{relay_project.strip()}/{batch_name}/{bucket}"
        target_path = f"{layer_path}/{order.version_name}"
    else:
        target_path = f"{bucket}/{order.version_name}"
        layer_path = target_path
    warnings: list[dict[str, Any]] = []
    if not matched_prefix:
        warnings.append(
            {
                "code": "UNRECOGNIZED_VERSION_PREFIX",
                "message": f"版本号 {order.version_name} 未命中预设前缀规则，已自动归入默认目录 {bucket}",
                "bucket": bucket,
            }
        )

    order_rel_dir = f"pkg_{order.id}"
    pkg_dir = _ensure_within(work_root, work_root / order_rel_dir)
    if pkg_dir.exists():
        safe_cleanup_workdir(work_root, order_rel_dir)

    app_dir = pkg_dir / template.app_subdir
    sql_dir = pkg_dir / template.sql_subdir
    doc_dir = pkg_dir / template.doc_subdir
    app_dir.mkdir(parents=True, exist_ok=True)
    sql_dir.mkdir(parents=True, exist_ok=True)
    doc_dir.mkdir(parents=True, exist_ok=True)

    try:
        extracted = safe_extract_zip(artifact_path, app_dir)
    except (zipfile.BadZipFile, PathTraversalError) as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="PACKAGE_EXTRACT_FAILED",
            reason_message=f"解包构建产物失败：{exc}",
            actor=actor,
            evidence={"artifact_file": Path(artifact_file).name},
        )

    entries = order.plan.get("entries", [])
    odd = [str(e["module"]) for e in entries if not has_safe_names(e)]
    if odd:
        return store.fail_to_needs_action(
            order_id,
            reason_code="INVALID_MODULE_NAME",
            reason_message=f"模块名或手册文件名含不支持的字符：{'、'.join(odd)}，请改正模块清单",
            actor=actor,
            evidence={"modules": odd},
        )
    checked_manuals = order.plan.get("material_check", {}).get("manuals", {})
    try:
        for entry in entries:
            module = str(entry["module"])
            repo = str(entry["repo"])
            manual_path = str(entry["manual_path"])
            manual_name = f"{module}_{Path(manual_path).name}"
            handed_over = manual_file(entry) if manual_file is not None else None
            manual_text = code_repo.get_file_text(repo, manual_path) if code_repo is not None else None
            if handed_over is not None:
                shutil.copyfile(handed_over, doc_dir / manual_name)
                if sha256_stream(doc_dir / manual_name)[1] != checked_manuals.get(module):
                    return store.fail_to_needs_action(
                        order_id,
                        reason_code="MANUAL_CHANGED",
                        reason_message=f"模块 {module} 的变更手册在核对之后换过，请退回“核对材料”重新核对",
                        actor=actor,
                        evidence={"module": module, "file": handed_over.name},
                    )
            elif manual_text is not None:
                (doc_dir / manual_name).write_text(manual_text, encoding="utf-8")
            else:
                return store.fail_to_needs_action(
                    order_id,
                    reason_code="MANUAL_FETCH_FAILED",
                    reason_message=(
                        f"拉取模块 {module} 变更手册失败：{manual_path}"
                        if code_repo is not None
                        else f"缺少模块 {module} 的变更手册，请上传 {manual_name} 后重试"
                    ),
                    actor=actor,
                    evidence={"module": module, "manual_path": manual_path},
                )
            if bool(entry.get("sql_flag", False)):
                # Record SQL manifest marker (read-only metadata; actual scripts stay in repo/zip).
                marker = (
                    f"-- module: {module}\n"
                    f"-- repo: {repo}\n"
                    f"-- commit: {entry['commit']}\n"
                )
                (sql_dir / f"{module}_sql_manifest.txt").write_text(marker, encoding="utf-8")
    except CodeRepoError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="MANUAL_FETCH_FAILED",
            reason_message=str(exc),
            actor=actor,
            evidence={"source": "code_repo"},
        )

    # Collect deterministic file inventory (excluding manifest.json itself from the relay file hash map).
    known_hashes = {(app_dir / rel).resolve(): sh for rel, sh in extracted.items()}
    files_spec: list[dict[str, Any]] = []
    file_hashes: dict[str, str] = {}
    for file_path in sorted(p for p in pkg_dir.rglob("*") if p.is_file()):
        rel_posix = file_path.relative_to(pkg_dir).as_posix()
        known = known_hashes.get(file_path.resolve())
        if known is not None and known[0] == file_path.stat().st_size:
            size, sha = known  # hashed while it was extracted
        else:
            size, sha = sha256_stream(file_path)
        file_hashes[rel_posix] = sha
        files_spec.append({"rel": rel_posix, "size": size, "sha256": sha})

    manifest_sha256 = compute_manifest_sha256(file_hashes)
    manifest_doc = {
        "order_id": order.id,
        "version_name": order.version_name,
        "bucket": bucket,
        "target_path": target_path,
        "manifest_sha256": manifest_sha256,
        "files": files_spec,
        "warnings": warnings,
    }
    (pkg_dir / "manifest.json").write_text(
        json.dumps(manifest_doc, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    updated_plan = dict(order.plan)
    updated_plan["package"] = {
        "order_rel_dir": order_rel_dir,
        "bucket": bucket,
        "target_path": target_path,
        "layer_path": layer_path,
        "folder": order.version_name,
        "file_count": len(files_spec),
        "files": files_spec,
        "manifest_sha256": manifest_sha256,
        "warnings": warnings,
    }
    store.update_plan(order_id, plan=updated_plan, actor=actor)
    return store.transition(
        order_id,
        Stage.INGEST,
        actor=actor,
        checkpoint="PACKAGE_READY",
        evidence={
            "bucket": bucket,
            "target_path": target_path,
            "file_count": len(files_spec),
            "manifest_sha256": manifest_sha256,
            "warnings": warnings,
        },
    )
