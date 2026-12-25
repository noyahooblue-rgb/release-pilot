"""A release described by its summary: tickets, tasks and documents instead of one row a module.

The administrator copies the summary from the ticket platform. It names tickets, modules and files, not
commits or manuals, so the checks here are about what the tickets promise and what was handed over.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from pilot.precheck.inputs import CONFIG_KIND, FORM_LABELS, SQL_KIND, Ticket, read_summary
from pilot.steps.sub_versions import TOKEN_RE, ReleaseShape

#: Tickets of this kind only have code, which the builds always bring.
CODE_KIND = "普通"

#: Heading of the summary, in the order the page asks for it.
SUMMARY_COLUMNS = ("备单号", "类型", "模块", "文件")


@dataclass(frozen=True)
class DocumentRules:
    """Words that must appear in the path of a document. ``formal`` ones only count for formal versions."""

    manuals: tuple[str, ...] = ()
    task: tuple[str, ...] = ()
    task_formal: tuple[str, ...] = ()


def load_document_rules(raw: Any) -> DocumentRules | None:
    """``documents`` of the packaging template; without it a release is a list of modules, as before."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - {"manuals", "task", "task_formal"}:
        raise ValueError("documents 里只能写 manuals、task、task_formal")
    words = {}
    for key, value in raw.items():
        if not isinstance(value or [], list) or not all(isinstance(x, str) and x.strip() for x in value or []):
            raise ValueError(f"documents.{key} 要写成列表")
        words[key] = tuple(x.strip() for x in value or [])
    return DocumentRules(**words)


def summary_result(text: str, tasks_text: str, kinds: set[str]) -> dict[str, Any]:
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
    tasks = list(dict.fromkeys(line.strip() for line in tasks_text.splitlines() if line.strip()))
    named = {task.split()[0] for task in tasks}
    tasks += [t for t in summary.tasks if t not in named]
    if not tasks:
        raise ValueError("请填写本次的任务，每行一个")
    return {
        "entries": [{"module": m} for m in sorted(summary.modules)],
        "tickets": [
            {"number": t.number, "kinds": sorted(t.kinds), "modules": sorted(t.modules), "files": sorted(t.files)}
            for t in tickets.values()
        ],
        "release_tasks": tasks,
        "form": None if summary.by_ticket else {"branch": summary.branch, "files": sorted(summary.files)},
        "source_orders": [],
    }


def summary_text(plan: dict[str, Any]) -> str:
    """The kept summary as ``summary_result`` reads it, for a person to correct; empty fields to fill in at first."""
    tickets, form = plan.get("tickets", []), plan.get("form") or {}
    if form or not tickets:
        values = {
            "branch": form.get("branch", ""),
            "tasks": ",".join(str(t).split()[0] for t in plan.get("release_tasks", [])),
            "sql": ",".join(tickets_of_kind(plan, SQL_KIND)),
            "config": ",".join(tickets_of_kind(plan, CONFIG_KIND)),
            "modules": ",".join(str(e["module"]) for e in plan.get("entries", [])),
            "files": "\n".join(form.get("files", [])),
        }
        return "\n".join(f"{label}：{values[key]}" for key, label in FORM_LABELS.items())
    rows = [
        "\t".join([t["number"], *("、".join(t[key]) for key in ("kinds", "modules", "files"))]) for t in tickets
    ]
    return "\n".join(["\t".join(SUMMARY_COLUMNS), *rows])


def _tickets(plan: dict[str, Any]) -> list[Ticket]:
    return [
        Ticket(t["number"], set(t["kinds"]), set(t["modules"]), set(t["files"])) for t in plan.get("tickets", [])
    ]


def tickets_of_kind(plan: dict[str, Any], kind: str) -> list[str]:
    return [t.number for t in _tickets(plan) if kind in t.kinds]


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
    modules = ",".join(str(e["module"]) for e in plan.get("entries", []))
    pipelines = [p for p in shape.pipelines if p.parameters] if shape is not None else []
    if not pipelines or shape is None:
        kinds = list(dict.fromkeys(k for t in tickets for k in sorted(t.kinds)))
        numbers = [(f"{kind}备单号", ",".join(tickets_of_kind(plan, kind))) for kind in kinds]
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
                numbers = ",".join(tickets_of_kind(plan, kind))
                found[word] = numbers if what == "tickets" else "true" if numbers else "false"
            else:
                found[word] = words.get(word, "")
        # A prefix alone is not a version number.
        return "" if "" in found.values() else TOKEN_RE.sub(lambda m: found[m.group(1)], text)

    return [(p.name, [(name, value(text)) for name, text in p.parameters]) for p in pipelines]


def missing_documents(names: list[str], tasks: list[str], rules: DocumentRules, *, formal: bool) -> list[str]:
    """What the documents lack, in words. A task is known by its first word, normally its number."""
    # DEMO-T10 is not DEMO-T1.
    keys = {task.split()[0]: None for task in tasks}
    of_task = {
        key: [n for n in names if re.search(rf"(?<![A-Za-z0-9]){re.escape(key)}(?![A-Za-z0-9])", n)]
        for key in keys
    }
    # The notes of a task about its installation are not the manual of the release.
    general = [n for n in names if not any(n in mine for mine in of_task.values())]
    lacking = [word for word in rules.manuals if not any(word in n for n in general)]
    for key, mine in of_task.items():
        if not mine:
            lacking.append(f"{key} 的任务文档")
            continue
        wanted = rules.task + (rules.task_formal if formal else ())
        lacking += [f"{key} 的{word}" for word in wanted if not any(word in n for n in mine)]
    return lacking


def refuse_wrong_sources(plan: dict[str, Any], kind: str, name: str, given: bool) -> None:
    """A source that belongs to one kind of ticket comes exactly when there is such a ticket."""
    numbers = tickets_of_kind(plan, kind)
    if numbers and not given:
        raise ValueError(f"汇总单里有{kind}备单 {'、'.join(numbers)}，还缺{name}的产物")
    if given and not numbers:
        raise ValueError(f"汇总单里没有{kind}备单，不应该有{name}的产物，请核对汇总单")

