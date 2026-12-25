"""A release described by its summary: tickets, tasks and documents instead of one row a module.

The administrator copies the summary from the ticket platform. It names tickets, modules and files, not
commits or manuals, so the checks here are about what the tickets promise and what was handed over.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import takewhile
from typing import Any

from pilot.precheck.inputs import FORM_LABELS, Ticket, read_summary
from pilot.steps.sub_versions import TOKEN_RE, ReleaseShape

#: Tickets of this kind only have code, which the builds always bring.
CODE_KIND = "普通"


_FOLDER_RE = re.compile(r"[^/\\:*?\"<>|]+")


@dataclass(frozen=True)
class DocumentRules:
    """Words that must appear in the path of a document. ``formal`` ones only count for formal versions."""

    manuals: tuple[str, ...] = ()
    task: tuple[str, ...] = ()
    task_formal: tuple[str, ...] = ()
    #: Kind of ticket -> manuals that a release with such a ticket needs besides.
    manuals_when: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: Directories of the archive for the manuals and for the documents of the tasks; "": anywhere.
    manuals_dir: str = ""
    task_dir: str = ""


def load_document_rules(raw: Any) -> DocumentRules | None:
    """``documents`` of the packaging template; without it a release is a list of modules, as before."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - {"folders", "manuals", "manuals_when", "task", "task_formal"}:
        raise ValueError("documents 里只能写 folders、manuals、manuals_when、task、task_formal")

    def words(value: Any, key: str) -> tuple[str, ...]:
        if not isinstance(value or [], list) or not all(isinstance(x, str) and x.strip() for x in value or []):
            raise ValueError(f"documents.{key} 要写成列表")
        return tuple(x.strip() for x in value or [])

    more, folders = raw.get("manuals_when") or {}, raw.get("folders") or {}
    if not isinstance(more, dict):
        raise ValueError("documents.manuals_when 要写成“备单类型: 列表”")
    if folders and (
        not isinstance(folders, dict)
        or set(folders) != {"manuals", "task"}
        or not all(isinstance(x, str) and _FOLDER_RE.fullmatch(x) for x in folders.values())
        or folders["manuals"] == folders["task"]
    ):
        raise ValueError("documents.folders 要写 manuals 和 task 两个目录名，不能一样")
    return DocumentRules(
        manuals=words(raw.get("manuals"), "manuals"),
        task=words(raw.get("task"), "task"),
        task_formal=words(raw.get("task_formal"), "task_formal"),
        manuals_when=tuple((str(k), words(v, f"manuals_when.{k}")) for k, v in more.items()),
        manuals_dir=folders.get("manuals", ""),
        task_dir=folders.get("task", ""),
    )


def summary_result(text: str, kinds: set[str]) -> dict[str, Any]:
    """What the plan keeps of the pasted summary. Raises ValueError with what to correct.

    ``kinds``: those that have a source of their own. A kind that no source knows would lose its files.
    """
    summary = read_summary(text)
    tickets = summary.tickets
    for t in tickets.values():
        t.kinds = {k.removesuffix("备单") or k for k in t.kinds}
        unknown = sorted(t.kinds - kinds - {CODE_KIND})
        if unknown:
            known = "、".join([CODE_KIND, *sorted(kinds)])
            raise ValueError(f"备单 {t.number} 的类型“{'、'.join(unknown)}”没有对应的规则，认识的有：{known}")
    untold = sorted(t.number for t in tickets.values() if not t.kinds)
    if untold:
        raise ValueError(f"备单 {'、'.join(untold)} 没有写类型，分不清有没有 SQL 和配置文件")
    without = sorted(t.number for t in tickets.values() if CODE_KIND in t.kinds and not t.modules)
    if without:
        raise ValueError(f"{CODE_KIND}备单 {'、'.join(without)} 没有填模块")
    if not summary.modules:
        raise ValueError("整张汇总单没有一个模块。只改 SQL 或配置文件时要不要出模块还没有确认，请先手工发版")
    if not summary.tasks:
        raise ValueError("请填写本次的任务编号；贴表格时，在表头上面加一行“任务编号：”")
    if not summary.by_ticket and not summary.branch:
        raise ValueError("请填写分支，流水线要用")
    return {
        "entries": [{"module": m} for m in sorted(summary.modules)],
        "tickets": [
            {"number": t.number, "kinds": sorted(t.kinds), "modules": sorted(t.modules), "files": sorted(t.files)}
            for t in tickets.values()
        ],
        "release_tasks": summary.tasks,
        # As typed: what the platform adds later must not look like something the person wrote.
        "summary_input": text,
        "form": None if summary.by_ticket else {"branch": summary.branch, "files": sorted(summary.files)},
        "source_orders": [],
    }


#: What the page shows before anybody has filled it in.
EMPTY_FORM = "\n".join(f"{label}：" for label in FORM_LABELS.values())


def _tickets(plan: dict[str, Any]) -> list[Ticket]:
    return [
        Ticket(t["number"], set(t["kinds"]), set(t["modules"]), set(t["files"])) for t in plan.get("tickets", [])
    ]


def tickets_of_kind(plan: dict[str, Any], kind: str) -> list[str]:
    """Those of this order: what an earlier version of the batch already brought is not built again."""
    earlier = plan.get("held_back", {}).get("tickets", {}).get(kind, [])
    return [t.number for t in _tickets(plan) if kind in t.kinds and t.number not in earlier]


def listed_files(plan: dict[str, Any]) -> list[str]:
    """The files that the summary names for this order, without those of earlier versions."""
    files = [*(plan.get("form") or {}).get("files", []), *(f for t in _tickets(plan) for f in t.files)]
    earlier = plan.get("held_back", {}).get("files", [])
    return sorted({*files} - {*earlier})


def bare_names(paths: list[str], endings: tuple[str, ...]) -> set[str]:
    return {p.rsplit("/", 1)[-1] for p in paths if p.lower().endswith(tuple(e.lower() for e in endings))}


def absent_from_archive(plan: dict[str, Any], endings: tuple[str, ...], inside: list[str]) -> list[str]:
    """Files of the summary that the archive lacks, as the summary writes them.

    How the build arranges its files is not known for certain, so only names count, each as often as it
    is listed: two modules may well both have an "init.sql".
    """

    def by_name(paths: list[str]) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for p in paths:
            if p.lower().endswith(tuple(e.lower() for e in endings)):
                found.setdefault(p.rsplit("/", 1)[-1], []).append(p)
        return found

    def common_end(one: str, other: str) -> int:
        parts = zip(reversed(one.split("/")), reversed(other.split("/")), strict=False)
        return sum(1 for _ in takewhile(lambda pair: pair[0] == pair[1], parts))

    there = by_name(inside)
    absent: list[str] = []
    for name, listed in by_name(listed_files(plan)).items():
        left = list(listed)
        for path in there.get(name, []):  # each one stands for the listed file that it looks most like
            if left:
                left.remove(max(left, key=lambda x: common_end(x, path)))
        absent += left
    return sorted(absent)


def full_parameters(plan: dict[str, Any], shape: ReleaseShape | None) -> list[tuple[str, list[tuple[str, str]]]]:
    """For a formal version from the build of a functional one: what still has to be built by itself."""
    kinds = plan.get("full_kinds", [])
    apart = [p for p in shape.pipelines if p.formal_apart and p.kind in kinds] if shape is not None else []
    return [
        (f"{p.name}，单独组一个整个批次的全量包", [(f"全部{p.kind}备单号", "\n".join(tickets_of_kind(plan, p.kind)))])
        for p in apart
    ]


def build_parameters(
    version_name: str, plan: dict[str, Any], shape: ReleaseShape | None, *, formal: bool
) -> list[tuple[str, list[tuple[str, str]]]]:
    """What a person types into the build platform, ready to copy: (pipeline, [(field, value)]).

    A field about a version that this release does not make is empty. ``formal``: this order is itself the
    formal version, so the numbers of the functional version are unknown here.
    """
    tickets = _tickets(plan)
    if not tickets and not plan.get("form"):
        return []
    # The build pages take one value in each line.
    modules = "\n".join(str(e["module"]) for e in plan.get("entries", []))
    pipelines = [p for p in shape.pipelines if p.parameters] if shape is not None else []
    if not pipelines or shape is None:
        kinds = list(dict.fromkeys(k for t in tickets for k in sorted(t.kinds)))
        numbers = [(f"{kind}备单号", "\n".join(tickets_of_kind(plan, kind))) for kind in kinds]
        return [("流水线参数", [("涉及模块", modules), *numbers])]

    letters = [str(v["letter"]) for v in plan.get("sub_versions", [])]
    functional = "" if formal else version_name
    also = version_name if formal else str(plan.get("formal_version", ""))
    words = {
        "version": functional,
        "formal": also,
        "modules": modules,
        "branch": str((plan.get("form") or {}).get("branch", "")),
        "is_formal": "true" if also else "false",
    }
    for prefix, base in (("", functional), ("formal_", also)):
        if base:
            words |= {prefix + v.letter: v.name for v in shape.names(base, letters)}

    def value(text: str) -> str:
        found = {}
        for word in TOKEN_RE.findall(text):
            what, _, kind = word.partition(":")
            if kind:
                numbers = "\n".join(tickets_of_kind(plan, kind))
                found[word] = numbers if what == "tickets" else "true" if numbers else "false"
            else:
                found[word] = words.get(word, "")
        # A prefix alone is not a version number.
        return "" if "" in found.values() else TOKEN_RE.sub(lambda m: found[m.group(1)], text)

    return [(p.name, [(name, value(text)) for name, text in p.parameters]) for p in pipelines]


def _named(word: str, name: str) -> bool:
    """``word`` is in the path; "A 不含 B" is for a name that another document has as its beginning."""
    wanted, _, unwanted = word.translate(_BRACKETS).partition(" 不含 ")
    plain = name.translate(_BRACKETS)
    return wanted.strip() in plain and not (unwanted.strip() and unwanted.strip() in plain)


_BRACKETS = str.maketrans("（）", "()")


def refuse_other_folders(names: list[str], rules: DocumentRules) -> None:
    """The directories of the archive become directories of the version, so nothing else may be in it."""
    folders = [f for f in (rules.task_dir, rules.manuals_dir) if f]
    strange = sorted(n for n in names if folders and n.split("/", 1)[0] not in folders)
    if strange:
        raise ValueError(
            f"zip 打开后第一层只能有 {'、'.join(folders)} 这两个文件夹，名字的大小写也要一样。"
            f"现在有 {len(strange)} 个文件不在里面，例如 {strange[0]}"
        )


def missing_documents(
    names: list[str],
    tasks: list[str],
    rules: DocumentRules,
    *,
    formal: bool,
    kinds: tuple[str, ...] | list[str] = (),
) -> list[str]:
    """What the documents lack, in words. A task is known by its first word, normally its number.

    ``kinds``: those of the tickets of this release.
    """
    # DEMO-T10 is not DEMO-T1.
    keys = {task.split()[0]: None for task in tasks}
    inputs = [n for n in names if not rules.task_dir or n.startswith(f"{rules.task_dir}/")]
    of_task = {
        key: [n for n in inputs if re.search(rf"(?<![A-Za-z0-9]){re.escape(key)}(?![A-Za-z0-9])", n)]
        for key in keys
    }
    # The notes of a task about its installation are not the manual of the release.
    taken = {n for mine in of_task.values() for n in mine}
    general = [n for n in names if n not in taken]
    shared: list[str] = []
    if rules.task_dir:
        general = [n for n in names if n.startswith(f"{rules.manuals_dir}/")]
        # Documents without the number of a task: of the only task, or perhaps of every one.
        shared = [n for n in inputs if n not in taken]
        if len(of_task) == 1:
            of_task = {key: inputs for key in of_task}
    manuals = rules.manuals + tuple(w for kind, words in rules.manuals_when if kind in kinds for w in words)
    lacking = [word for word in manuals if not any(_named(word, n) for n in general)]
    for key, mine in of_task.items():
        if not mine:
            lacking.append(f"{key} 的任务文档")
            continue
        wanted = rules.task + (rules.task_formal if formal else ())
        lacking += [f"{key} 的{word}" for word in wanted if not any(_named(word, n) for n in mine + shared)]
    return lacking


def refuse_wrong_sources(plan: dict[str, Any], kind: str, name: str, given: bool) -> None:
    """A source that belongs to one kind of ticket comes exactly when there is such a ticket."""
    numbers = tickets_of_kind(plan, kind)
    if numbers and not given:
        raise ValueError(f"汇总单里有{kind}备单 {'、'.join(numbers)}，还缺{name}的产物")
    if given and not numbers:
        raise ValueError(f"汇总单里没有{kind}备单，不应该有{name}的产物，请核对汇总单")

