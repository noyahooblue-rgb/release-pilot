"""A person's result for a step, checked by the same rules as the program's own."""

from __future__ import annotations

import contextlib
import hashlib
import re
import shutil
import uuid
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

from pilot.adapters.asset_platform import RawOrderEntry
from pilot.adapters.version_relay import RelayNotFoundError, VersionRelayClient, VersionRelayError
from pilot.core.credential_provider import CredentialUnavailableError
from pilot.core.disk import need_room
from pilot.core.effects import build_key
from pilot.core.human_steps import list_digest
from pilot.core.state_machine import InvalidTransitionError, Order, OrderStore, Stage
from pilot.steps.collect_plan import merge_and_check_entries
from pilot.steps.formal_version import (
    check_formal_name,
    functional_order,
    refuse_outdated,
    take_over,
    with_whole_batch,
)
from pilot.steps.package_release import (
    PackageTemplate,
    PathTraversalError,
    has_safe_names,
    is_safe_segment,
    sha256_stream,
    zip_names,
)
from pilot.steps.sub_versions import (
    ReleaseShape,
    SubVersion,
    order_versions,
    package_parts,
    wrong_archive_name,
)
from pilot.steps.summary_plan import (
    absent_from_archive,
    bare_names,
    listed_files,
    missing_documents,
    refuse_other_folders,
    refuse_wrong_sources,
    summary_result,
    tickets_of_kind,
)

COLUMNS = ("模块", "仓库", "分支", "提交号", "手册路径", "含 SQL")
_YES = {"是", "有", "y", "yes", "true", "1"}
_NO = {"否", "无", "n", "no", "false", "0", ""}
_COMMIT_RE = re.compile(r"[0-9a-fA-F]{7,64}")

#: ``folder.status_key`` of a version whose files are all in the artifact repository.
UPLOADED = "uploaded"

#: Instead of a file name: the archive that this order had in that place before it was sent back.
#: No uploaded file can have this name.
KEEP_LAST = "*last*"

RelayFactory = Callable[[], VersionRelayClient]


# ---- files people hand over -------------------------------------------------------------


class Inbox:
    """Files that people uploaded for one order; ``plan["files"]`` says who gave which."""

    def __init__(self, root: Path, order_id: str) -> None:
        self.dir = root / order_id

    def path(self, name: str) -> Path:
        if not is_safe_segment(name) or name.startswith(".") or name.endswith(".part"):
            raise ValueError("文件名含不支持的字符，请改名后再传")
        return self.dir / name

    def files(self, plan: dict[str, Any]) -> list[dict[str, Any]]:
        known = sorted(plan.get("files", {}).items())
        return [{"name": name, "size": f["size"]} for name, f in known if (self.dir / name).is_file()]

    def start(self, name: str) -> tuple[Path, Path]:
        """(temporary path to write, final path); a half-written file never gets the final name."""
        final = self.path(name)
        self.dir.mkdir(parents=True, exist_ok=True)
        return self.dir / f".{uuid.uuid4().hex}.part", final

    def existing(self, name: str, plan: dict[str, Any]) -> tuple[Path, str]:
        """(path, who uploaded it)."""
        path = self.path(name)
        info = plan.get("files", {}).get(name)
        if info is None or not path.is_file() or path.is_symlink():
            raise ValueError(f"没有收到文件 {name}，请先上传")
        return path, str(info["by"])

    def manual(self, entry: dict[str, Any], entries: list[dict[str, Any]]) -> Path | None:
        """The change manual of one module: "<module>_<file name>", or the bare name if unique."""
        base = Path(str(entry["manual_path"])).name
        names = [f"{entry['module']}_{base}"]
        if sum(Path(str(e["manual_path"])).name == base for e in entries) == 1:
            names.append(base)
        for name in names:
            path = self.path(name)
            if path.is_file() and not path.is_symlink():
                return path
        return None


# ---- one checker per step ---------------------------------------------------------------


def parse_entries(text: str, *, sql_stated: bool = False) -> list[dict[str, Any]]:
    """Rows pasted from a spreadsheet (tab-separated) or typed with "|" between the columns.

    An empty last column means no SQL, unless ``sql_stated`` asks for the word in every row.
    """
    rows: list[RawOrderEntry] = []
    for no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        cells = [c.strip() for c in re.split(r"\t|\|", line.strip(" |") if "|" in line else line.rstrip())]
        if cells[0] == COLUMNS[0]:
            continue  # the header row came along with the paste
        if len(cells) == len(COLUMNS) - 1:
            cells.append("")
        if len(cells) != len(COLUMNS) or not all(cells[:5]):
            raise ValueError(f"第 {no} 行要有 {len(COLUMNS)} 列：{'、'.join(COLUMNS)}")
        if not _COMMIT_RE.fullmatch(cells[3]):
            raise ValueError(f"第 {no} 行的提交号不对：{cells[3]}")
        sql = cells[5].lower()
        if sql_stated and not sql:
            raise ValueError(f"第 {no} 行的“含 SQL”还空着：助手没查到，请写明是或否")
        if sql not in _YES | _NO:
            raise ValueError(f"第 {no} 行的“含 SQL”只能填是或否")
        if not has_safe_names({"module": cells[0], "manual_path": cells[4]}):
            raise ValueError(f"第 {no} 行的模块名或手册文件名含不支持的字符")
        rows.append(
            RawOrderEntry(
                order_no="人工回填",
                version_name="",
                module=cells[0],
                repo=cells[1],
                branch=cells[2],
                commit=cells[3],
                manual_path=cells[4],
                sql_flag=sql in _YES,
            )
        )
    if not rows:
        raise ValueError("请填写模块清单")
    merged, conflicts = merge_and_check_entries(rows)
    if conflicts:
        modules = "、".join(sorted({str(c["module"]) for c in conflicts}))
        raise ValueError(f"模块 {modules} 出现多次，但提交号、分支或仓库不一样")
    return merged


def _same_commit(one: str, other: str) -> bool:
    """A short commit id, maybe with "..." after it, is the beginning of the full one."""
    short, full = sorted((re.split(r"[^0-9a-f]", c.lower())[0] for c in (one, other)), key=len)
    return len(short) >= 7 and full.startswith(short)


def _checked_draft(
    drafts: Sequence[dict[str, Any]], data: dict[str, Any], entries: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """How a draft of the helper was used, for the record; None when the person typed their own list.

    Judged by the content, because a browser may bring the text back without the tick beside it.
    """
    mine = {str(e["module"]): e for e in entries}

    def same(draft: dict[str, Any]) -> int:
        """Modules with the commit that the helper found; a website may show only its beginning."""
        return sum(
            r["module"] in mine and _same_commit(r["commit"], mine[r["module"]]["commit"])
            for r in draft["entries"]
        )

    draft = next((d for d in drafts if str(d["job_id"]) == str(data.get("helper_job"))), None)
    if draft is None:
        draft = max(drafts, key=same, default=None)
        if draft is None or not same(draft):
            return None
    found = {str(r["module"]): r for r in draft["entries"]}
    if data.get("helper_checked") is not True:
        raise ValueError("请对照网页核对助手查到的内容，再勾选确认")
    parse_entries(str(data.get("entries", "")), sql_stated=True)
    changed = sum(
        (value.lower() in _YES) != mine[m]["sql_flag"]
        if field == "sql_flag"
        else not _same_commit(value, mine[m][field])
        if field == "commit"
        else value != str(mine[m][field])
        for m, row in found.items()
        if m in mine
        for field, value in row.items()
        if value
    )
    return {
        "job_id": draft["job_id"],
        "rows": draft["rows"],
        "changed": changed,
        "added": len(mine.keys() - found.keys()),
        "removed": len(found.keys() - mine.keys()),
    }


def entries_text(entries: list[dict[str, Any]]) -> str:
    """Entries as rows that ``parse_entries`` reads, for a person to correct."""
    keys = ("module", "repo", "branch", "commit", "manual_path")
    return "\n".join(
        "\t".join([*(str(e.get(k, "")) for k in keys), "是" if e.get("sql_flag") else "否"]) for e in entries
    )


def version_digest(files: list[dict[str, Any]]) -> str:
    """The digest VersionRelay computes for one sealed version folder."""
    rows = sorted((str(f["rel"]).encode(), int(f["size"]), str(f["sha256"])) for f in files)
    return hashlib.sha256(b"\n".join(b"%s\0%d\0%s" % (r, n, h.encode()) for r, n, h in rows)).hexdigest()


class NotSealedError(ValueError):
    """The relay has the version but no digest: its layer is not sealed (any more)."""


def relay_has_version(
    relay: RelayFactory, target_path: str, expected: str, *, explain: bool = False
) -> tuple[bool, dict[str, Any]]:
    """(checked, answer) for a sealed version. Raises ValueError when the relay contradicts us.

    checked=False means that the relay could not be asked, not that anything is wrong. A caller
    that has to say why passes ``explain=True`` and gets the error itself.
    """
    try:
        answer = relay().get_version_status(target_path)
    except RelayNotFoundError as exc:
        raise ValueError(f"中转站里还没有这个版本：{target_path}") from exc
    except (CredentialUnavailableError, VersionRelayError, httpx.HTTPError):
        if explain:
            raise
        return False, {}
    except ValueError:  # not JSON
        return False, {}
    folder = answer.get("folder")
    if not isinstance(folder, dict):
        # A relay with API 1.x answers 200 without "folder" for a version that it does not have.
        if _tells_folders(relay):
            raise ValueError(f"中转站里还没有这个版本：{target_path}（没启用 JFrog 的中转站也查不到）")
        return False, {}
    digest = str(folder.get("digest", ""))
    if not digest:
        raise NotSealedError("这个版本在中转站还没有封版，请先封版")
    if digest != expected:
        raise ValueError("中转站里的文件和组包清单不一致，请核对是否漏传、多传或传错了包")
    return True, answer


def _tells_folders(relay: RelayFactory) -> bool:
    try:
        return str(relay().get_relay_status().get("api_version", "")).startswith("1.")
    except (CredentialUnavailableError, VersionRelayError, httpx.HTTPError, ValueError):
        return False


class ManualResults:
    """Takes the result of one step from a person and moves the order on."""

    def __init__(
        self,
        store: OrderStore,
        *,
        inbox_root: Path,
        artifacts_dir: Path,
        template: Callable[[], PackageTemplate],
        relay: RelayFactory,
    ) -> None:
        self._store = store
        self._inbox_root = inbox_root
        self._artifacts = artifacts_dir
        self._template = template
        self._relay = relay

    def inbox(self, order_id: str) -> Inbox:
        return Inbox(self._inbox_root, order_id)

    def drop_partials(self) -> None:
        """Remove uploads cut off by a stop of the service; only called while nothing runs."""
        for partial in self._inbox_root.glob("*/.*.part"):
            partial.unlink(missing_ok=True)

    def submit(
        self,
        order_id: str,
        *,
        step: str,
        actor: str,
        data: dict[str, Any],
        drafts: Sequence[dict[str, Any]] = (),
    ) -> Order:
        """``drafts`` is what the browser helper found for this person at this step."""
        order = self._store.get_order(order_id)
        handlers = {
            Stage.CHECK_MATERIALS.value: self._check,
            Stage.BUILD.value: self._build,
            Stage.INGEST.value: self._ingest,
            Stage.PUBLISHING.value: self._publish,
        }
        if step not in {Stage.COLLECT_PLAN.value, *handlers}:
            raise ValueError("这一步不能人工回填")
        if order.stage != Stage.NEEDS_ACTION or order.failed_stage != step:
            raise InvalidTransitionError("发版单已经不在这一步，请刷新页面")
        waiting = self._store.waiting_tasks(order.plan, step)
        if waiting:
            raise ValueError(f"请先完成“{waiting[0].name}”")
        if step == Stage.COLLECT_PLAN.value:
            return self._collect(order, actor, data, drafts)
        return handlers[step](order, actor, data)

    def _collect(
        self, order: Order, actor: str, data: dict[str, Any], drafts: Sequence[dict[str, Any]]
    ) -> Order:
        template = self._template()
        if template.documents is not None:
            sources = [p for p in template.shape.pipelines if p.kind] if template.shape else []
            kinds, apart = {p.kind for p in sources}, frozenset(p.kind for p in sources if p.formal_apart)
            if data.get("same_build") is True:
                plan = take_over(self._store, order, str(data.get("later_reason", "")), apart)
            else:
                plan = summary_result(str(data.get("summary", "")), kinds)
                formal = check_formal_name(order, str(data.get("formal_version", "")), template)
                plan |= {"formal_version": formal, "batch_added": {}, "same_build_as": ""}
                plan |= {"taken_list": "", "later_ignored": {}, "held_back": {}, "full_kinds": []}
                if formal:
                    plan = with_whole_batch(self._store, order, plan, str(data.get("left_out", "")), apart)
            plan["formal"] = template.is_formal(order.version_name)
            return self._store.complete_by_hand(
                order,
                Stage.COLLECT_PLAN,
                actor=actor,
                plan=plan,
                evidence={"ticket_count": len(plan["tickets"]), "entry_count": len(plan["entries"])},
            )
        entries = parse_entries(str(data.get("entries", "")))
        used = _checked_draft(drafts, data, entries)
        return self._store.complete_by_hand(
            order,
            Stage.COLLECT_PLAN,
            actor=actor,
            plan={"entries": entries, "source_orders": []},
            evidence={"entry_count": len(entries)} | ({"helper_draft": used} if used else {}),
        )

    def _documents(self, order: Order, actor: str, data: dict[str, Any]) -> Order:
        """One archive with the task documents and the manuals of the whole release."""
        template = self._template()
        assert template.documents is not None
        if order.plan.get("form") is None and not order.plan.get("tickets"):
            raise ValueError("这张单是按旧的模块清单开的，请退回“汇总模块清单”，粘贴汇总单后再继续")
        source, uploader = self.inbox(order.id).existing(str(data.get("file", "")).strip(), order.plan)
        self._artifacts.mkdir(parents=True, exist_ok=True)
        copy = self._artifacts / f"{order.id}_docs_{uuid.uuid4().hex[:8]}.zip"
        try:
            shutil.copyfile(source, copy)
            try:
                names = zip_names(copy)
            except (zipfile.BadZipFile, PathTraversalError) as exc:
                raise ValueError(f"文档要打成一个完整的 zip：{exc}") from exc
            tasks = [str(t) for t in order.plan.get("release_tasks", [])]
            refuse_other_folders(names, template.documents)
            lacking = missing_documents(
                names,
                tasks,
                template.documents,
                formal=template.is_formal(order.version_name),
                kinds=[k for k, _ in template.documents.manuals_when if tickets_of_kind(order.plan, k)],
            )
            reason = str(data.get("reason", "")).strip()[:500]
            if lacking and not reason:
                raise ValueError(
                    f"文档里没有认出：{'、'.join(lacking)}。请补齐后重新上传；确实不需要，就写明原因，放行人会看到"
                )
            return self._store.complete_by_hand(
                order,
                Stage.CHECK_MATERIALS,
                actor=actor,
                plan={
                    "material_check": {
                        "checked_count": len(tasks),
                        "filled_by": actor,
                        "documents": copy.name,
                        "documents_by": uploader,
                        "document_count": len(names),
                        "sha256": sha256_stream(copy)[1],
                        "lacking": lacking,
                        "reason": reason if lacking else "",
                        "warnings": [],
                    }
                },
                evidence={"document_count": len(names), "lacking": lacking},
            )
        except BaseException:
            copy.unlink(missing_ok=True)
            raise

    def _check(self, order: Order, actor: str, data: dict[str, Any]) -> Order:
        if self._template().documents is not None:
            return self._documents(order, actor, data)
        if data.get("confirmed") is not True:
            raise ValueError("请逐个模块核对后勾选确认")
        entries = order.plan.get("entries", [])
        inbox = self.inbox(order.id)
        found: dict[str, Path] = {}
        missing = []
        for e in entries:
            path = inbox.manual(e, entries)
            if path is None:
                missing.append(f"{e['module']}_{Path(str(e['manual_path'])).name}")
            else:
                found[str(e["module"])] = path
        if missing:
            raise ValueError(f"还缺变更手册，请上传：{'、'.join(missing)}")
        self._artifacts.mkdir(parents=True, exist_ok=True)
        # Packaging takes the platform's own copies: files in the inbox may come and go.
        manuals: dict[str, dict[str, str]] = {}
        try:
            for module, path in found.items():
                copy = self._artifacts / f"{order.id}_doc_{uuid.uuid4().hex[:8]}"
                manuals[module] = {"file": copy.name, "from": path.name}
                shutil.copyfile(path, copy)
                manuals[module]["sha256"] = sha256_stream(copy)[1]
            return self._store.complete_by_hand(
                order,
                Stage.CHECK_MATERIALS,
                actor=actor,
                plan={
                    "material_check": {
                        "checked_count": len(entries),
                        "filled_by": actor,
                        "manuals": manuals,
                        "warnings": [],
                    }
                },
                evidence={"checked_count": len(entries)},
            )
        except BaseException:
            for info in manuals.values():
                (self._artifacts / info["file"]).unlink(missing_ok=True)
            raise

    def _build(self, order: Order, actor: str, data: dict[str, Any]) -> Order:
        versions = order_versions(order.plan)
        if versions:
            return self._builds(order, actor, data, versions)
        build_id = str(data.get("build_id", "")).strip()
        file = str(data.get("file", "")).strip()
        source, uploader = self.inbox(order.id).existing(file, order.plan)
        if not zipfile.is_zipfile(source):
            raise ValueError("构建产物必须是完整的 zip 文件")
        self._artifacts.mkdir(parents=True, exist_ok=True)
        # Hash the platform's own copy: the file in the inbox can still be changed by others.
        name = f"{order.id}_manual_{uuid.uuid4().hex[:8]}.zip"
        artifact = self._artifacts / name
        try:
            need_room(self._artifacts, source.stat().st_size)
            shutil.copyfile(source, artifact)
            size, sha = sha256_stream(artifact)
            done = self._store.complete_by_hand(
                order,
                Stage.BUILD,
                actor=actor,
                build_id=build_id,
                plan={
                    "build": {
                        "build_id": build_id,
                        "artifact_file": name,
                        "artifact_sha256": sha,
                        "modules": [str(e["module"]) for e in order.plan.get("entries", [])],
                        "filled_by": actor,
                        "artifact_by": uploader,
                    },
                    "files": {k: v for k, v in order.plan["files"].items() if k != file},
                },
                evidence={"build_id": build_id, "artifact_size": size, "artifact_sha256": sha},
            )
        except BaseException:
            artifact.unlink(missing_ok=True)
            raise
        with contextlib.suppress(OSError):  # the platform's own copy is the one that counts
            source.unlink()
        return done

    def _builds(
        self, order: Order, actor: str, data: dict[str, Any], versions: list[SubVersion]
    ) -> Order:
        """The builds of every pipeline of this product, each with one archive or one per sub-version."""
        shape = self._template().shape
        if shape is None:
            raise ValueError("配置里没有写流水线（pipelines），请管理员补上")
        given = data.get("builds")
        if not isinstance(given, dict) or not set(given) <= {p.id for p in shape.pipelines}:
            raise ValueError("流水线和配置对不上，请刷新页面")
        inbox = self.inbox(order.id)
        ids: dict[str, str] = {}
        wanted: list[tuple[str, str, Path, str, str]] = []
        last = self.last_archives(order)
        kept: dict[tuple[str, str], dict[str, Any]] = {}
        without: list[dict[str, str]] = []
        for p in shape.pipelines:
            item = given.get(p.id) or {}
            build_id = str(item.get("build_id", "")).strip()
            files = {k: str(v).strip() for k, v in (item.get("files") or {}).items()}
            there = bool(build_id or any(files.values()))
            if p.kind:
                refuse_wrong_sources(order.plan, p.kind, p.name, there)
            if not there:
                if p.required:
                    raise ValueError(f"请填写{p.name}的构建编号和产物")
                continue
            if p.built:
                if not build_id:
                    raise ValueError(f"请填写{p.name}的构建编号")
                ids[p.id] = build_id
            # Files of one kind may concern only some of the versions; a person has to say so.
            unconcerned = {str(x) for x in item.get("without") or []} if shape.may_skip(p) else set()
            if not p.each:
                without += [
                    {"pipeline": p.id, "name": p.name, "letter": v.letter} for v in versions if v.letter in unconcerned
                ]
            for letter in [v.letter for v in versions] if p.each else [""]:
                label = f"{p.name}{f' {letter} ' if letter else ''}"
                if letter in unconcerned:
                    if files.get(letter):
                        raise ValueError(f"{label}选了产物，又勾了不涉及，请只留一个")
                    without.append({"pipeline": p.id, "name": p.name, "letter": letter})
                    continue
                if not files.get(letter):
                    hint = "；确实不涉及就勾上“不涉及”" if p.each and p.kind else ""
                    raise ValueError(f"还缺{label}的产物{hint}")
                if files[letter] == KEEP_LAST:
                    source, files[letter], uploader = self._last(last, p.id, letter, build_id, label)
                    kept[p.id, letter] = last[p.id, letter]
                else:
                    source, uploader = inbox.existing(files[letter], order.plan)
                if not zipfile.is_zipfile(source):
                    raise ValueError(f"{label}的产物必须是完整的 zip 文件")
                built_as = str(order.plan.get("same_build_as", ""))
                wrong = wrong_archive_name(shape, p.id, letter, files[letter], versions, order.version_name, built_as)
                if wrong:
                    raise ValueError(f"{label}的产物{wrong}")
                wanted.append((p.id, letter, source, files[letter], uploader))
            if unconcerned >= {v.letter for v in versions}:
                raise ValueError(f"{p.name}不能每个子版本都勾“不涉及”，请核对汇总单")
        refuse_outdated(self._store, order, ids)
        if not ids:
            raise ValueError("还没有填任何一条流水线的构建编号和产物")
        new = [w for w in wanted if (w[0], w[1]) not in kept]
        if len({name for *_, name, _ in new}) != len(new):
            raise ValueError("同一个文件选了两次，每个位置要各传各的产物")
        lacking = self._absent_files(order, wanted, shape, str(data.get("lacking_reason", "")))
        self._artifacts.mkdir(parents=True, exist_ok=True)
        theirs = self._functional_archives(order)
        copies: list[Path] = []
        parts: list[dict[str, Any]] = []
        need_room(self._artifacts, sum(source.stat().st_size for _, _, source, _, _ in new))
        try:
            for pipeline, letter, source, given_name, uploader in wanted:
                if (pipeline, letter) in kept:
                    name = shape.pipeline(pipeline).name
                    part = {**kept[pipeline, letter], "name": name, "kept": True}
                    if part.get("theirs") and part["theirs"] != theirs.get((pipeline, letter)):
                        part["theirs_changed"] = True
                    parts.append(part)
                    continue
                # Hash the platform's own copy: the file in the inbox can still be changed by others.
                copies.append(self._artifacts / f"{order.id}_manual_{uuid.uuid4().hex[:8]}.zip")
                shutil.copyfile(source, copies[-1])
                parts.append(
                    {
                        "pipeline": pipeline,
                        "name": shape.pipeline(pipeline).name,
                        "letter": letter,
                        "build_id": ids.get(pipeline, ""),
                        "artifact_file": copies[-1].name,
                        "artifact_sha256": sha256_stream(copies[-1])[1],
                        "artifact_by": uploader,
                        "given_name": given_name,
                        **({"theirs": theirs[pipeline, letter]} if (pipeline, letter) in theirs else {}),
                    }
                )
            self._refuse_old_artifact(order, parts, {p.id for p in shape.pipelines if p.required})
            used_archives = self._used_archives(order, parts, shape)
            used = {name for *_, name, _ in new}
            done = self._store.complete_by_hand(
                order,
                Stage.BUILD,
                actor=actor,
                builds={shape.pipeline(p).action: ref for p, ref in ids.items()},
                plan={
                    "build": {
                        "modules": [str(e["module"]) for e in order.plan.get("entries", [])],
                        "filled_by": actor,
                        "parts": parts,
                        "without": without,
                        **({"lacking": lacking} if lacking else {}),
                    },
                    "used_archives": used_archives,
                    "files": {k: v for k, v in order.plan["files"].items() if k not in used},
                },
                evidence={"builds": ids, "artifacts": [p["artifact_sha256"] for p in parts]},
            )
        except BaseException:
            for copy in copies:
                copy.unlink(missing_ok=True)
            raise
        for _, _, source, _, _ in new:
            with contextlib.suppress(OSError):  # the platform's own copies are the ones that count
                source.unlink()
        return done

    def last_archives(self, order: Order) -> dict[tuple[str, str], dict[str, Any]]:
        """(pipeline, letter) -> the archive that the order had there before, if it is still on the disk."""
        return {
            (str(p["pipeline"]), str(p["letter"])): {k: v for k, v in p.items() if k not in ("kept", "used_before", "theirs_changed")}
            for p in order.plan.get("last_build", [])
            if (self._artifacts / Path(str(p["artifact_file"])).name).is_file()
        }

    def archives_to_offer(self, order: Order, shape: ReleaseShape | None) -> dict[tuple[str, str], dict[str, Any]]:
        """``last_archives`` without those that would only be refused, because the list changed since."""
        if shape is None:
            return {}
        dropped = order.plan.get("dropped_builds", {})
        used = order.plan.get("used_archives", [])
        offer = {}
        for (pipeline, letter), part in self.last_archives(order).items():
            line = next((p for p in shape.pipelines if p.id == pipeline), None)
            if line is None:
                continue
            made_from = dropped.get(build_key(line.action, part["build_id"]))
            if made_from is not None and made_from != list_digest(order.plan):
                continue
            tickets = sorted(tickets_of_kind(order.plan, line.kind))
            if any(u["sha256"] == part["artifact_sha256"] and u["tickets"] != tickets for u in used):
                continue
            offer[pipeline, letter] = part
        return offer

    def _functional_archives(self, order: Order) -> dict[tuple[str, str], str]:
        """(pipeline, letter) -> hash of the archive in the functional version that a formal one goes with."""
        other = functional_order(self._store, order) if order.plan.get("same_build_as") else None
        parts = other.plan.get("build", {}).get("parts", []) if other else []
        return {(str(p["pipeline"]), str(p["letter"])): str(p["artifact_sha256"]) for p in parts}

    def _last(
        self, last: dict[tuple[str, str], dict[str, Any]], pipeline: str, letter: str, build_id: str, label: str
    ) -> tuple[Path, str, str]:
        """(file, its given name, who gave it). Whether it still fits the list is asked with all the others."""
        part = last.get((pipeline, letter))
        if part is None:
            raise ValueError(f"{label}上次的产物已经不在了，请重新上传")
        if part["build_id"] != build_id:
            raise ValueError(f"{label}沿用的是构建 {part['build_id']} 的产物，构建编号要填 {part['build_id']}；换了构建就上传新的产物")
        path = self._artifacts / Path(str(part["artifact_file"])).name
        if sha256_stream(path)[1] != part["artifact_sha256"]:
            raise ValueError(f"{label}上次的产物被改动过，请重新上传")
        return path, str(part.get("given_name", "")), str(part["artifact_by"])

    def _absent_files(
        self, order: Order, wanted: list[tuple[str, str, Path, str, str]], shape: ReleaseShape, reason: str
    ) -> dict[str, Any]:
        """A formal version runs in production, so a listed file may only be left out with a written reason."""
        if not self._template().is_formal(order.version_name):
            return {}
        what: list[str] = []
        for p in shape.pipelines:
            if not p.listed:
                continue
            wants = "、".join(p.listed)
            # Nothing handed over counts as an empty archive: perhaps the ticket was forgotten too.
            given = [source for pipeline, _, source, _, _ in wanted if pipeline == p.id]
            try:
                insides = [zip_names(source) for source in given] or [[]]
            except (zipfile.BadZipFile, PathTraversalError) as exc:
                raise ValueError(f"{p.name}的产物读不出来：{exc}") from exc
            absent = sorted({x for inside in insides for x in absent_from_archive(order.plan, p.listed, inside)})
            if absent and given:
                what.append(f"“{p.name}”里没有找到程序清单上的 {'、'.join(absent)}")
            elif absent:
                what.append(f"程序清单上有 {'、'.join(absent)}，却没有“{p.name}”，{p.kind}备单号可能漏填了")
            elif given and not bare_names(listed_files(order.plan), p.listed):
                what.append(f"程序清单里一个 {wants} 文件都没有写，没法核对“{p.name}”")
        if not what:
            return {}
        reason = reason.strip()[:500]
        if not reason:
            raise ValueError(
                f"正式版本要和程序清单对得上：{'；'.join(what)}。请核对汇总单，包要用整个批次的全量包，不是增量包或旧包；"
                "确实没有问题，就在“对不上的原因”那一格写清楚，放行人会看到"
            )
        return {"what": what, "reason": reason}

    @staticmethod
    def _refuse_old_artifact(order: Order, parts: list[dict[str, Any]], pipelines: set[str]) -> None:
        """Another build number with the very same archive: the old file was picked again."""
        # After going back to the list there is no build any more, only what is remembered of it.
        parts_before = order.plan.get("build", {}).get("parts") or order.plan.get("last_build", [])
        old = {(p["pipeline"], p["letter"]): p for p in parts_before}
        for part in parts:
            last = old.get((part["pipeline"], part["letter"]))
            if part["pipeline"] not in pipelines or not last or last["build_id"] == part["build_id"]:
                continue
            if last["artifact_sha256"] == part["artifact_sha256"]:
                raise ValueError(
                    f"{part['name']}的产物和构建 {last['build_id']} 的一模一样，请上传构建 {part['build_id']} 的产物"
                )

    def _used_archives(
        self, order: Order, parts: list[dict[str, Any]], shape: ReleaseShape
    ) -> list[dict[str, Any]]:
        """What this order remembers about archives whose name tells no version, with the new ones added.

        Such an archive stays in its directory until the next build replaces it, so an old one is easily
        taken again. The record outlives going back; ``plan["build"]`` does not.
        """
        fixed = {r.pipeline for r in shape.contents if r.keep and "{" not in r.keep}
        new: list[dict[str, Any]] = [
            {
                "pipeline": p["pipeline"],
                "sha256": p["artifact_sha256"],
                "tickets": sorted(tickets_of_kind(order.plan, shape.pipeline(p["pipeline"]).kind)),
            }
            for p in parts
            if p["pipeline"] in fixed
        ]
        old = list(order.plan.get("used_archives", []))
        for mine in new:
            name = shape.pipeline(mine["pipeline"]).name
            for other in [order, *(o for o in self._store.list_orders(limit=500) if o.id != order.id)]:
                for used in other.plan.get("used_archives", []):
                    if used["sha256"] != mine["sha256"]:
                        continue
                    self._refuse_used(order, other, name, used["tickets"] == mine["tickets"])
                    if other.id == order.id or other.stage == Stage.CANCELLED:
                        # Right when only the code changed, wrong when the SQL did: people are told.
                        for part in parts:
                            if part["pipeline"] == mine["pipeline"] and not part.get("kept"):
                                part["used_before"] = True
        return old + [x for x in new if x not in old]

    @staticmethod
    def _refuse_used(order: Order, other: Order, name: str, same_tickets: bool) -> None:
        """``other`` had this very archive. Only the same tickets of the same release may have it again."""
        if other.id == order.id:
            if not same_tickets:
                raise ValueError(f"{name}还是备单号改动之前的那个文件，请重跑流水线，上传新出的")
            return
        shared = order.version_name == other.plan.get("formal_version") or (
            other.version_name == order.plan.get("formal_version")
        )
        if order.plan.get("full_kinds") or (shared and other.plan.get("full_kinds")):
            raise ValueError(
                f"{name}和 {other.version_name} 用的是同一个文件。正式版本要整个批次的全量包，请单独组一个"
            )
        again = other.stage == Stage.CANCELLED or other.version_name == order.version_name
        if not (same_tickets and (shared or again)):
            raise ValueError(
                f"{name}和 {other.version_name} 用的是同一个文件。很可能是上一次留在目录里的，请核对这次有没有出新的"
            )

    def _checked_in_relay(
        self, order: Order, data: dict[str, Any], *, pushed: bool = False
    ) -> tuple[bool, str]:
        """(checked, layer digest): raises when the relay contradicts us on any version of this order."""
        layer_sha = ""
        for part in package_parts(order.plan.get("package", {})):
            path = str(part["target_path"])
            checked, answer = relay_has_version(self._relay, path, version_digest(part["files"]))
            if not checked:
                if self._template().is_formal(order.version_name):
                    raise ValueError("现在读不到中转站，正式版必须核对过内容才能继续，请先恢复中转站连接")
                if data.get("unverified_ok") is not True:
                    raise ValueError("现在读不到中转站，无法核对内容。确认仍要继续，请勾选“未核对也继续”")
                return False, ""
            layer_sha = str(answer.get("manifest_sha256", ""))
            if pushed and answer["folder"].get("status_key") != UPLOADED:
                raise ValueError(f"中转站显示 {part['folder']} 还没有推送完成，请推送完再来确认")
        return True, layer_sha

    def _ingest(self, order: Order, actor: str, data: dict[str, Any]) -> Order:
        refuse_outdated(self._store, order)
        package = order.plan.get("package", {})
        checked, layer_sha = self._checked_in_relay(order, data)
        return self._store.complete_by_hand(
            order,
            Stage.INGEST,
            actor=actor,
            plan={
                "ingest": {
                    "target_path": package["target_path"],
                    "layer_path": package["layer_path"],
                    "manifest_sha256": package["manifest_sha256"],
                    "layer_manifest_sha256": layer_sha,
                    "client_ref": order.id,
                    "attempt_no": int(order.plan.get("relay_attempt_no", 1) or 1),
                    "sealed": True,
                    "verified": checked,
                    "filled_by": actor,
                }
            },
            evidence={"target_path": package["target_path"], "verified": checked},
        )

    def _publish(self, order: Order, actor: str, data: dict[str, Any]) -> Order:
        if not order.plan.get("approval", {}).get("approved_by"):
            raise InvalidTransitionError("这张单还没有放行，不能标为已发布")
        if data.get("confirmed") is not True:
            raise ValueError("请先在中转站确认已推送完成，再勾选确认")
        checked, _ = self._checked_in_relay(order, data, pushed=True)
        return self._store.complete_by_hand(
            order,
            Stage.PUBLISHING,
            actor=actor,
            plan={"publish": {"filled_by": actor, "verified": checked}},
            evidence={"target_path": order.plan["package"]["target_path"], "verified": checked},
        )
