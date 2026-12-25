"""Step P1-09: Release packaging from external YAML template with manifest SHA-256 and safe cleanup."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from pilot.adapters.code_repo import CodeRepoClient, CodeRepoError
from pilot.core.disk import is_disk_full, need_room
from pilot.core.state_machine import Order, OrderStore, Stage
from pilot.steps.sub_versions import (
    LayoutError,
    ReleaseShape,
    SubVersion,
    choose_versions,
    kept_name,
    load_shape,
    order_versions,
    place_files,
    wrong_archive_name,
)
from pilot.steps.summary_plan import (
    DocumentRules,
    absent_from_archive,
    bare_names,
    listed_files,
    load_document_rules,
)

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
    #: How a release of several sub-versions is made up; None: one version, one build.
    shape: ReleaseShape | None = None
    #: Set: the release comes from the summary of its tickets, with one archive of documents.
    documents: DocumentRules | None = None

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
    shape, documents = load_shape(section), load_document_rules(section.get("documents"))
    if documents is None and shape is not None and any(p.kind for p in shape.pipelines):
        raise ValueError("pipelines 里写了 when，就必须写 documents：要有汇总单才知道有哪类备单")
    return PackageTemplate(
        default_bucket=str(section.get("default_bucket", "DEMO-DEFAULT")),
        version_buckets=rules,
        app_subdir=str(subdirs.get("app", "01_app")),
        sql_subdir=str(subdirs.get("sql", "02_sql")),
        doc_subdir=str(subdirs.get("doc", "03_doc")),
        shape=shape,
        documents=documents,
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


def _member_name(info: zipfile.ZipInfo) -> str:
    """The name as its author saw it. Windows tools write Chinese names in the local code page, without
    a mark; Python then reads them as cp437, which gives garbage for every such name."""
    if info.flag_bits & 0x800 or info.filename.isascii():
        return info.filename
    raw = info.orig_filename.encode("cp437")
    for codec in ("utf-8", "gb18030"):
        try:
            return raw.decode(codec).split("\0", 1)[0]
        except UnicodeDecodeError:
            continue
    raise PathTraversalError(f"zip member name in an unknown encoding: {info.filename}")


def _refuse_locked(infos: list[zipfile.ZipInfo]) -> None:
    if any(i.flag_bits & 0x1 for i in infos):
        raise PathTraversalError("压缩包加了密码，请换成不加密码的")


def zip_names(zip_path: Path) -> list[str]:
    """The files of an archive under the names they get when it is unpacked."""
    with zipfile.ZipFile(zip_path) as zf:
        _refuse_locked(zf.infolist())
        names = [_member_name(i) for i in zf.infolist() if not i.is_dir()]
    return [_member_rel(n) for n in names if not n.endswith("\\")]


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
        _refuse_locked(members)
        if len(members) > limits.max_entries:
            raise ZipBombError(f"archive has {len(members)} entries (limit {limits.max_entries})")
        declared_total = 0
        rels: dict[int, str] = {}
        seen: dict[str, str] = {}
        for idx, info in enumerate(members):
            rel = _member_rel(_member_name(info))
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


class _PackagingError(Exception):
    """Packaging cannot go on; carries what the order shows to the person."""

    def __init__(self, reason_code: str, message: str, evidence: dict[str, Any]) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.evidence = evidence


def run_package_step(
    store: OrderStore,
    order_id: str,
    *,
    template: PackageTemplate,
    artifacts_dir: Path,
    work_root: Path,
    code_repo: CodeRepoClient | None,
    actor: str = "system",
    relay_project: str = "",
    batch: str = "",
) -> Order:
    """Package the verified build output and the manuals into one 3-directory layout per version.

    Without ``code_repo`` the change manuals are the copies made when a person checked them.
    """
    order = store.get_order(order_id)
    if order.stage != Stage.PACKAGE:
        raise ValueError(f"expected order in PACKAGE, got {order.stage.value}")
    try:
        package = _make_package(
            order,
            template=template,
            artifacts_dir=artifacts_dir,
            work_root=work_root,
            code_repo=code_repo,
            relay_project=relay_project.strip(),
            batch=(batch or str(order.plan.get("batch", ""))).strip(),
        )
    except _PackagingError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code=exc.reason_code,
            reason_message=str(exc),
            actor=actor,
            evidence=exc.evidence,
        )
    except OSError as exc:
        if is_disk_full(exc):  # half a package is of no use, and the database needs the room
            safe_cleanup_workdir(work_root, f"pkg_{order.id}")
        raise
    store.update_plan(order_id, plan={**order.plan, "package": package}, actor=actor)
    return store.transition(
        order_id,
        Stage.INGEST,
        actor=actor,
        checkpoint="PACKAGE_READY",
        evidence={
            k: package[k] for k in ("bucket", "target_path", "file_count", "manifest_sha256", "warnings")
        },
    )


def _make_package(
    order: Order,
    *,
    template: PackageTemplate,
    artifacts_dir: Path,
    work_root: Path,
    code_repo: CodeRepoClient | None,
    relay_project: str,
    batch: str,
) -> dict[str, Any]:
    if (template.documents is None) != (order.plan.get("form") is None and not order.plan.get("tickets")):
        raise _PackagingError(
            "CONFIG_CHANGED",
            "开单之后配置里的 documents 改过，这张单的清单对不上了，请退回第一步重新填",
            {"stage": Stage.PACKAGE.value},
        )
    archives = _archives(order, artifacts_dir)
    bucket, matched_prefix = template.resolve_bucket(order.version_name)
    versions = order_versions(order.plan)
    names = [v.name for v in versions] or [order.version_name]
    layer_path = _layer_path(relay_project, batch, bucket, names)
    if versions and not relay_project:
        raise _PackagingError(
            "INVALID_TARGET_PATH",
            "几个子版本合成一张单时，配置里必须写中转站的项目目录名（relay_project）",
            {"stage": Stage.PACKAGE.value},
        )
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
    safe_cleanup_workdir(work_root, order_rel_dir)
    work_root.mkdir(parents=True, exist_ok=True)
    need_room(work_root, sum(_unpacked_size(archive) for _, archive in archives))
    roots = {name: pkg_dir / name if versions else pkg_dir for name in names}
    for root in roots.values():
        for sub in (template.app_subdir, template.sql_subdir, template.doc_subdir):
            (root / sub).mkdir(parents=True, exist_ok=True)

    known: dict[Path, tuple[int, str]] = {}
    for build, archive in archives:
        try:
            if versions:
                warnings += _spread(
                    order, build, archive, template, versions, roots, pkg_dir / ".unpacked", known
                )
            else:
                app_dir = pkg_dir / template.app_subdir
                known.update(
                    {(app_dir / rel).resolve(): h for rel, h in safe_extract_zip(archive, app_dir).items()}
                )
        except LayoutError as exc:
            raise _PackagingError(
                "ARTIFACT_LAYOUT_MISMATCH",
                f"{_archive_label(template, build)}的产物和配置里的对应规则对不上：{exc}。请核对产物，或请管理员改 contents 规则后重试",
                {"build_id": build["build_id"]},
            ) from exc
        except (zipfile.BadZipFile, PathTraversalError) as exc:
            raise _PackagingError(
                "PACKAGE_EXTRACT_FAILED", f"解包构建产物失败：{exc}", {"artifact_file": archive.name}
            ) from exc

    if versions and template.shape is not None:
        used = {build["pipeline"] for build, _ in archives}
        warnings += [
            {"code": "PIPELINE_NOT_USED", "message": f"这次没有“{p.name}”的产物，请确认确实不需要"}
            for p in template.shape.pipelines
            if p.id not in used and not p.kind  # with a kind, the tickets decided it already
        ]
        build = order.plan.get("build", {})
        warnings += [
            {
                "code": "VERSION_NOT_CONCERNED",
                "message": f"{build.get('filled_by', '')} 写明 {x['letter']} 不涉及“{x['name']}”，包里没有这部分文件",
            }
            for x in build.get("without", [])
        ]
        kept = [f"“{p['name']}”{p['letter']}" for p in build.get("parts", []) if p.get("kept")]
        if kept:
            text = f"退回后沿用了上次的产物：{'、'.join(kept)}。这几个里面要是有改动，请退回换成新的"
            warnings.append({"code": "KEPT_FROM_LAST", "message": text})
        changed = [f"“{p['name']}”{p['letter']}" for p in build.get("parts", []) if p.get("theirs_changed")]
        if changed:
            text = f"功能版本后来换过 {'、'.join(changed)}，这个正式版本沿用的还是换之前配套的那个，请核对要不要一起换"
            warnings.append({"code": "KEPT_BUT_CHANGED_THERE", "message": text})
        lacking = build.get("lacking")
        if lacking:
            text = f"{'；'.join(lacking['what'])}。{build['filled_by']} 的说明：{lacking['reason']}"
            warnings.append({"code": "LACKING_EXPLAINED", "message": text})
        else:
            for p in template.shape.pipelines:
                absent = absent_from_archive(order.plan, p.listed, []) if p.listed and p.id not in used else []
                if absent:
                    text = f"程序清单上有 {_some(absent)}，但这次没有“{p.name}”，请核对{p.kind}备单号有没有漏填"
                    warnings.append({"code": "LISTED_WITHOUT_ARCHIVE", "message": text})
    taken = {str(path).casefold() for path in known}
    for root in roots.values():
        _refuse_taken(root / "manifest.json", root, taken)
        if template.documents is None:
            _add_documents(order, root, template, artifacts_dir, code_repo, taken)
    if template.documents is not None:
        _unpack_documents(order, list(roots.values()), pkg_dir / ".documents", template, artifacts_dir, taken)
        warnings += _document_warnings(order)

    def part(name: str) -> dict[str, Any]:
        target = f"{layer_path}/{name}"
        files, manifest_sha256 = _inventory(roots[name], known)
        doc = {
            "order_id": order.id,
            "version_name": name,
            "bucket": bucket,
            "target_path": target,
            "manifest_sha256": manifest_sha256,
            "files": files,
            "warnings": warnings,
        }
        (roots[name] / "manifest.json").write_text(
            json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
        )
        return {
            "order_rel_dir": f"{order_rel_dir}/{name}" if versions else order_rel_dir,
            "bucket": bucket,
            "target_path": target,
            # Without a project the version is its own layer (offline demo only).
            "layer_path": layer_path if relay_project else target,
            "folder": name,
            "file_count": len(files),
            "files": files,
            "manifest_sha256": manifest_sha256,
        }

    parts = [part(name) for name in names]
    if not versions:
        return {**parts[0], "warnings": warnings}
    warnings += _same_content(parts, template) + _same_archives(order, template)
    return {
        "order_rel_dir": order_rel_dir,
        "bucket": bucket,
        "target_path": layer_path,
        "layer_path": layer_path,
        "file_count": sum(p["file_count"] for p in parts),
        "manifest_sha256": compute_manifest_sha256({p["folder"]: p["manifest_sha256"] for p in parts}),
        "warnings": warnings,
        "versions": parts,
    }


def _refuse_taken(path: Path, root: Path, taken: set[str]) -> None:
    """The platform writes this file itself; the build output must not have brought one like it."""
    if str(path.resolve()).casefold() in taken:
        raise _PackagingError(
            "ARTIFACT_LAYOUT_MISMATCH",
            f"产物里的 {path.relative_to(root).as_posix()} 和平台要写的文件重名，请核对产物，或请管理员改 contents 规则后重试",
            {"file": path.relative_to(root).as_posix()},
        )


def _archives(order: Order, artifacts_dir: Path) -> list[tuple[dict[str, Any], Path]]:
    """Every archive of the build with the record that names its pipeline and sub-version."""
    build = order.plan.get("build", {})
    found = []
    for item in build.get("parts") or [build]:
        name = Path(str(item.get("artifact_file", "")).strip()).name
        if not name:
            raise _PackagingError(
                "MISSING_BUILD_ARTIFACT",
                "缺少构建产物记录，请先完成构建步骤",
                {"stage": Stage.PACKAGE.value},
            )
        if not (artifacts_dir / name).is_file():
            raise _PackagingError(
                "MISSING_BUILD_ARTIFACT",
                "构建产物文件不存在，请重新下载或重试构建",
                {"artifact_file": name},
            )
        found.append((item, artifacts_dir / name))
    return found


def _unpacked_size(archive: Path) -> int:
    try:
        with zipfile.ZipFile(archive) as zf:
            return sum(info.file_size for info in zf.infolist())
    except zipfile.BadZipFile:  # reported when it is unpacked
        return 0


def _layer_path(project: str, batch: str, bucket: str, names: list[str]) -> str:
    """RB4: project / batch / type layer. Project from the site, batch from the order, layer from the template.

    Without a project the legacy 2-level path is kept (offline demo only).
    """
    if not project:
        return bucket
    checked = [("项目", project), ("批次", batch), *(("版本", name) for name in names)]
    bad = dict.fromkeys(what for what, value in checked if not is_safe_segment(value))
    if not batch or bad:
        raise _PackagingError(
            "INVALID_TARGET_PATH",
            "发版单缺少批次，无法确定中转站目标路径（项目/批次/类型层/版本）"
            if not batch
            else f"中转站目标路径的{'、'.join(bad)}含非法字符",
            {"stage": Stage.PACKAGE.value},
        )
    return f"{project}/{batch}/{bucket}"


def _archive_label(template: PackageTemplate, build: dict[str, Any]) -> str:
    assert template.shape is not None
    return template.shape.pipeline(build["pipeline"]).name + (f" {build['letter']} " if build["letter"] else "")


def _spread(
    order: Order,
    build: dict[str, Any],
    archive: Path,
    template: PackageTemplate,
    versions: list[SubVersion],
    roots: dict[str, Path],
    scratch: Path,
    known: dict[Path, tuple[int, str]],
) -> list[dict[str, Any]]:
    """Unpack one archive and give every file to the sub-versions that it belongs to.

    Returns what the approver should know: files of sub-versions that this order leaves out.
    """
    try:
        if template.shape is None or build["pipeline"] not in {p.id for p in template.shape.pipelines}:
            raise ValueError
        every = template.shape.names(order.version_name)
    except ValueError:
        raise _PackagingError(
            "CONFIG_CHANGED",
            "开单之后配置里的子版本或流水线改过，这张单的构建对不上了，请退回构建重新回填",
            {"stage": Stage.PACKAGE.value},
        ) from None
    shape = template.shape
    pipeline = shape.pipeline(build["pipeline"])
    if bool(build["letter"]) != pipeline.each:
        raise _PackagingError(
            "CONFIG_CHANGED",
            f"回填之后配置改过，{pipeline.name}的产物现在要{'每个子版本各传一个' if pipeline.each else '只传一个'}，请退回构建重新回填",
            {"stage": Stage.PACKAGE.value},
        )
    regions = dict(shape.regions)
    # The configuration of a formal version lies under the functional version that was built.
    built_as = str(order.plan.get("same_build_as", "")) or order.version_name
    skipped = {
        x["letter"] for x in order.plan.get("build", {}).get("without", []) if x.get("pipeline") == pipeline.id
    }
    mine = [v for v in versions if build["letter"] in ("", v.letter) and v.letter not in skipped]
    others = [v for v in every if v not in mine]
    rules = choose_versions(shape.rules(pipeline.id), mine)
    moved = [
        {
            "code": "PLACED_ELSEWHERE",
            "message": f"这张单没有 {was.first_of[0]} 版，{pipeline.name}放在了 {now.only[0]} 版里。请在安装手册里写明，并告诉运维",
        }
        for was, now in zip(shape.rules(pipeline.id), rules, strict=True)
        if was.first_of and was.first_of[0] != now.only[0]
    ]
    if rules[0].keep:
        rule = rules[0]
        given = str(build.get("given_name", ""))
        wrong = wrong_archive_name(shape, pipeline.id, build["letter"], given, mine, order.version_name, built_as)
        if wrong:  # the name was checked when it came, but by the rules of that time
            raise _PackagingError(
                "CONFIG_CHANGED",
                f"{pipeline.name}的产物{wrong if given else '是按以前的配置传的，没有核对过文件名'}。请退回构建重新回填",
                {"stage": Stage.PACKAGE.value},
            )
        inside = zip_names(archive)
        with zipfile.ZipFile(archive) as zf:
            try:
                broken = zf.testzip()
            except (zlib.error, EOFError, NotImplementedError) as exc:
                raise LayoutError("压缩包读不出来，请重新下载") from exc
        if broken or not inside:
            raise LayoutError(f"压缩包{f'里的 {broken} 是坏的' if broken else '是空的'}，请重新下载")
        takers = [v for v in mine if not rule.only or v.letter in rule.only]
        if not takers:
            raise LayoutError("没有一个子版本可以放它，请核对 contents")
        for v in takers:
            target = kept_name(rule, v, order.version_name, built_as, regions)
            dest = _ensure_within(roots[v.name], roots[v.name] / target)
            if str(dest).casefold() in {str(p).casefold() for p in known}:
                raise LayoutError(f"{v.name} 里有两个文件要放到同一个位置：{target}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(archive, dest)
            known[dest] = (dest.stat().st_size, build["artifact_sha256"])
        if build.get("used_before"):
            text = f"“{pipeline.name}”和上一次上传的是同一个文件。这次改过它里面的内容，就请换成新出的"
            moved.append({"code": "USED_BEFORE", "message": text})
        return moved + _compare_with_list(order, pipeline.name, pipeline.listed, inside)
    try:
        unpacked = safe_extract_zip(archive, scratch)
        placed, left_out = place_files(sorted(unpacked), rules, order.version_name, mine, others, built_as=built_as, regions=regions)
        unasked = [v.name for v in versions if v.letter in skipped and left_out.pop(v.name, 0)]
        if unasked:
            raise LayoutError(f"填写时勾了 {'、'.join(unasked)} 不涉及，压缩包里却有它的文件")
        if build["letter"]:
            foreign = sorted(name for name, n in left_out.items() if n)
            if foreign:
                raise LayoutError(f"{build['letter']} 的压缩包里有 {'、'.join(foreign)} 的文件")
            left_out = {}  # an archive of one sub-version has no files of the others
        taken = {str(p).casefold() for p in known}
        for rel, homes in placed.items():
            for v, target in homes:
                dest = _ensure_within(roots[v.name], roots[v.name] / target)
                if str(dest).casefold() in taken:
                    raise LayoutError(f"{v.name} 里有两个文件要放到同一个位置：{target}")
                taken.add(str(dest).casefold())
                dest.parent.mkdir(parents=True, exist_ok=True)
                if len(homes) == 1:
                    (scratch / rel).replace(dest)
                else:
                    shutil.copyfile(scratch / rel, dest)
                known[dest] = unpacked[rel]
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    got = {v.name: [t.lower() for homes in placed.values() for w, t in homes if w == v] for v in mine}
    lacking = [
        {"code": "FILES_EXPECTED", "message": f"{name} 的“{pipeline.name}”里没有 {ending} 文件，请核对有没有漏"}
        for name, targets in got.items()
        for ending in pipeline.expect
        if not any(t.endswith(ending.lower()) for t in targets)
    ]
    twins = _same_for_all(pipeline.name, mine, placed, unpacked) if pipeline.kind and rules[0].own else []
    return moved + lacking + twins + _compare_with_list(order, pipeline.name, pipeline.listed, list(placed)) + [
        {
            "code": "NOT_SELECTED",
            "message": f"这张单没有勾选 {name}，产物里它的 {n} 个文件没有带上"
            if n
            else f"这张单没有勾选 {name}，产物里也没认出它的文件，请核对它的文件有没有混进共用目录",
        }
        for name, n in sorted(left_out.items())
    ]


def _same_for_all(
    name: str,
    versions: list[SubVersion],
    placed: dict[str, list[tuple[SubVersion, str]]],
    unpacked: dict[str, tuple[int, str]],
) -> list[dict[str, Any]]:
    """Every version got the very same files, although each has a directory of its own."""
    got = [
        sorted((target, unpacked[rel][1]) for rel, homes in placed.items() for w, target in homes if w == v)
        for v in versions
    ]
    if len(got) < 2 or any(x != got[0] for x in got):
        return []
    text = f"几个子版本的“{name}”完全一样，请核对导出的文件有没有放错实例"
    return [{"code": "SAME_CONTENT", "message": text}]


def _some(names: list[str]) -> str:
    return "、".join(names[:10]) + (f" 等 {len(names)} 个" if len(names) > 10 else "")


def _compare_with_list(
    order: Order, name: str, endings: tuple[str, ...], inside: list[str]
) -> list[dict[str, Any]]:
    """Files of the summary that the archive lacks and the other way round, by their bare names.

    The database archive has the same name in every version, so an old one is easily taken again. How the
    build arranges its files is not known for certain, so this only tells people to look.
    """

    if not endings:
        return []
    listed = bare_names(listed_files(order.plan), endings)
    if not listed:
        text = f"程序清单里没有 {'、'.join(endings)} 文件，没法核对“{name}”，请打开看一下是不是这次的"
        return [{"code": "NOT_COMPARED", "message": text}]
    there = bare_names(inside, endings)
    found = []
    for code, some, text in (
        ("LISTED_FILE_ABSENT", absent_from_archive(order.plan, endings, inside), "里没有找到程序清单上的"),
        ("FILE_NOT_LISTED", there - listed, "里有程序清单上没写的"),
    ):
        if some:
            found.append({"code": code, "message": f"“{name}”{text} {_some(sorted(some))}，请核对是不是拿了旧的包"})
    return found


def _document_warnings(order: Order) -> list[dict[str, Any]]:
    check = order.plan.get("material_check", {})
    if not check.get("lacking"):
        return []
    text = f"文档里没有认出：{'、'.join(check['lacking'])}。{check['filled_by']} 的说明：{check['reason']}"
    return [{"code": "DOCUMENTS_LACKING", "message": text}]


def _unpack_documents(
    order: Order,
    roots: list[Path],
    scratch: Path,
    template: PackageTemplate,
    artifacts_dir: Path,
    taken: set[str],
) -> None:
    """The checked archive of documents goes into every version, with its directories as they are."""
    check = order.plan.get("material_check", {})
    archive = artifacts_dir / Path(str(check.get("documents", ""))).name
    if not archive.is_file() or sha256_stream(archive)[1] != check.get("sha256"):
        raise _PackagingError(
            "DOCUMENTS_MISSING", "核对过的文档不在了，或被改动过，请退回“核对材料”重新上传", {"stage": Stage.PACKAGE.value}
        )
    try:
        rels = safe_extract_zip(archive, scratch)
        for root in roots:
            for rel in rels:
                dest = root / template.doc_subdir / rel
                _refuse_taken(dest, root, taken)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(scratch / rel, dest)
    except (zipfile.BadZipFile, PathTraversalError) as exc:
        raise _PackagingError("PACKAGE_EXTRACT_FAILED", f"解包文档失败：{exc}", {}) from exc
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _add_documents(
    order: Order,
    root: Path,
    template: PackageTemplate,
    artifacts_dir: Path,
    code_repo: CodeRepoClient | None,
    taken: set[str],
) -> None:
    """The change manual of every module, and a marker for each one with SQL."""
    entries = order.plan.get("entries", [])
    odd = [str(e["module"]) for e in entries if not has_safe_names(e)]
    if odd:
        raise _PackagingError(
            "INVALID_MODULE_NAME",
            f"模块名或手册文件名含不支持的字符：{'、'.join(odd)}，请改正模块清单",
            {"modules": odd},
        )
    doc_dir, sql_dir = root / template.doc_subdir, root / template.sql_subdir
    handed_over = order.plan.get("material_check", {}).get("manuals", {})
    for entry in entries:
        module = str(entry["module"])
        repo = str(entry["repo"])
        manual_path = str(entry["manual_path"])
        manual_name = f"{module}_{Path(manual_path).name}"
        _refuse_taken(doc_dir / manual_name, root, taken)
        copy = artifacts_dir / Path(str(handed_over.get(module, {}).get("file", ""))).name
        try:
            manual_text = code_repo.get_file_text(repo, manual_path) if code_repo is not None else None
        except CodeRepoError as exc:
            raise _PackagingError("MANUAL_FETCH_FAILED", str(exc), {"source": "code_repo"}) from exc
        if code_repo is None and copy.is_file():
            shutil.copyfile(copy, doc_dir / manual_name)
        elif manual_text is not None:
            (doc_dir / manual_name).write_text(manual_text, encoding="utf-8")
        else:
            raise _PackagingError(
                "MANUAL_FETCH_FAILED",
                f"拉取模块 {module} 变更手册失败：{manual_path}"
                if code_repo is not None
                else f"模块 {module} 核对过的变更手册不在了，请中止后重新开单",
                {"module": module, "manual_path": manual_path},
            )
        if bool(entry.get("sql_flag", False)):
            # Record SQL manifest marker (read-only metadata; actual scripts stay in repo/zip).
            marker = f"-- module: {module}\n-- repo: {repo}\n-- commit: {entry['commit']}\n"
            _refuse_taken(sql_dir / f"{module}_sql_manifest.txt", root, taken)
            (sql_dir / f"{module}_sql_manifest.txt").write_text(marker, encoding="utf-8")


def _inventory(root: Path, known: dict[Path, tuple[int, str]]) -> tuple[list[dict[str, Any]], str]:
    """Every file of one version with size and SHA-256 (manifest.json is not part of it yet)."""
    files: list[dict[str, Any]] = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        hashed = known.get(path.resolve())
        if hashed is None or hashed[0] != path.stat().st_size:  # else hashed while it was extracted
            hashed = sha256_stream(path)
        files.append({"rel": path.relative_to(root).as_posix(), "size": hashed[0], "sha256": hashed[1]})
    return files, compute_manifest_sha256({f["rel"]: f["sha256"] for f in files})


def _same_archives(order: Order, template: PackageTemplate) -> list[dict[str, Any]]:
    """The same for archives that stay packed: their names differ even when they are one file."""
    seen: dict[tuple[str, str], str] = {}
    warnings = []
    for p in order.plan.get("build", {}).get("parts", []):
        if template.shape is None or not template.shape.rules(p["pipeline"])[0].keep:
            continue
        twin = seen.setdefault((p["pipeline"], p["artifact_sha256"]), p["letter"])
        if twin != p["letter"]:
            text = f"{p['letter']} 和 {twin} 的“{p['name']}”产物完全一样，请确认没有传错"
            warnings.append({"code": "SAME_CONTENT", "message": text})
    return warnings


def _same_content(parts: list[dict[str, Any]], template: PackageTemplate) -> list[dict[str, Any]]:
    """Two sub-versions with the same application files: most likely one archive was given twice."""
    seen: dict[str, str] = {}
    warnings = []
    for p in parts:
        app = {f["rel"]: f["sha256"] for f in p["files"] if f["rel"].startswith(f"{template.app_subdir}/")}
        twin = seen.setdefault(compute_manifest_sha256(app), p["folder"])
        if app and twin != p["folder"]:
            warnings.append(
                {
                    "code": "SAME_CONTENT",
                    "message": f"{p['folder']} 和 {twin} 的应用文件完全一样，请确认没有传错产物",
                }
            )
    return warnings
