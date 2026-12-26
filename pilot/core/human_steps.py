"""Which steps people do, and the site's own tasks between the steps.

A step in ``manual`` mode is not run by the program: the order stops and waits for a person's
result, which passes the same checks as the program's. A human task is work outside this platform
(confirm a version, file a report) that must be recorded before a step may start, or after publishing.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

#: Steps that may be switched to manual. Packaging always runs here: only files hashed by the
#: program may go into a release.
MANUAL_STEPS = ("COLLECT_PLAN", "CHECK_MATERIALS", "BUILD", "INGEST", "PUBLISHING")
STEP_ORDER = ("COLLECT_PLAN", "CHECK_MATERIALS", "BUILD", "PACKAGE", "INGEST", "PUBLISHING")
AFTER_PUBLISH = "DONE"
#: Between the two halves of INGEST: the files are in the relay for everybody to check, nothing is sealed.
BEFORE_SEAL = "SEAL"

#: Why an order waits although nothing went wrong.
MANUAL_STEP = "MANUAL_STEP"
HUMAN_TASK = "HUMAN_TASK"
SENT_BACK = "SENT_BACK"

#: What an order remembers about having been sent back; collecting the list again must not lose it.
SENT_BACK_MARKS = (
    *("relay_attempt_no", "sent_back", "stale_build", "dropped_builds", "relay_leftover"),
    *("used_archives", "sealed_before", "last_build", "batch_doubt"),
)

#: What each step writes into the plan; a later step's result is void once an earlier one changes.
_RESULTS = {
    "COLLECT_PLAN": (
        *("entries", "tickets", "release_tasks", "form", "summary_input"),
        *("formal", "formal_version", "batch_added", "same_build_as", "taken_list", "later_ignored"),
        *("held_back", "full_kinds"),
    ),
    "CHECK_MATERIALS": ("material_check",),
    "BUILD": ("build",),
    "PACKAGE": ("package",),
    "INGEST": ("ingest",),
    "PENDING_APPROVAL": ("approval",),
    "PUBLISHING": ("publish",),
}

_TASK_ID_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")


@dataclass(frozen=True)
class HumanTask:
    id: str
    name: str
    before: str
    how: str = ""
    #: Recorded once for every task of the release (a requirement), not once for all of them.
    by_task: bool = False

    def __post_init__(self) -> None:
        if not _TASK_ID_RE.fullmatch(self.id):
            raise ValueError(f"人工事项编号只能用小写字母、数字和下划线：{self.id}")
        if not self.name.strip():
            raise ValueError(f"人工事项 {self.id} 没有名称")
        if self.before not in (*STEP_ORDER, BEFORE_SEAL, AFTER_PUBLISH):
            raise ValueError(f"人工事项 {self.id} 的 before 写错了：{self.before}")
        if self.by_task and self.before == "COLLECT_PLAN":
            raise ValueError(f"人工事项 {self.id} 不能写 by_task：汇总清单之前还不知道有哪些任务")


def load_manual_steps(raw: Any) -> frozenset[str]:
    """``step_modes`` in the site configuration: step name -> auto | manual."""
    manual = set()
    for step, mode in (raw or {}).items():
        if mode not in ("auto", "manual"):
            raise ValueError(f"step_modes 里 {step} 只能写 auto 或 manual")
        if step not in STEP_ORDER or (mode == "manual" and step not in MANUAL_STEPS):
            raise ValueError(f"step_modes 里的 {step} 不能设为 {mode}")
        if mode == "manual":
            manual.add(str(step))
    return frozenset(manual)


def load_human_tasks(raw: Any) -> tuple[HumanTask, ...]:
    tasks = tuple(
        HumanTask(
            id=str(item.get("id", "")),
            name=str(item.get("name", "")),
            before=str(item.get("before", "")),
            how=str(item.get("how", "")).strip(),
            by_task=item.get("by_task") is True,
        )
        for item in raw or []
    )
    if len({t.id for t in tasks}) != len(tasks):
        raise ValueError("human_tasks 里有重复的编号")
    return tasks


def open_tasks(tasks: tuple[HumanTask, ...], plan: dict[str, Any], before: str) -> list[HumanTask]:
    done = plan.get("tasks", {})
    return [t for t in tasks if t.before == before and t.id not in done]


def items_of(task: HumanTask, plan: dict[str, Any]) -> list[str]:
    """What has to be ticked one by one before ``task`` is done; nothing for an ordinary task."""
    return list(dict.fromkeys(str(t) for t in plan.get("release_tasks", []))) if task.by_task else []


def is_uploaded(plan: dict[str, Any]) -> bool:
    """The files are in the relay and wait for the checks before sealing."""
    ingest = plan.get("ingest", {})
    return bool(ingest.get("uploaded")) and not ingest.get("sealed")


def uploaded_message(task: HumanTask) -> str:
    return f"已上传到中转站，还没有封版。请先完成“{task.name}”，然后在这里记录结果"


def uploaded_paths(plan: dict[str, Any]) -> list[str]:
    """Where the package of this order goes in the relay, one path for each version."""
    package = plan.get("package") or {}
    return [str(p["target_path"]) for p in package.get("versions") or [package] if p.get("target_path")]


def tasks_at(
    tasks: tuple[HumanTask, ...], plan: dict[str, Any], step: str, *, by_hand: bool = False
) -> list[HumanTask]:
    """Open tasks of an order that stands at ``step``. By hand, sealing is part of the person's step."""
    waiting = open_tasks(tasks, plan, step)
    if step == "INGEST" and (by_hand or is_uploaded(plan)):
        waiting += open_tasks(tasks, plan, BEFORE_SEAL)
    return waiting


def next_tasks(waiting: list[HumanTask]) -> list[HumanTask]:
    """Those a person may record now: one after the other, only the checks before sealing in any order."""
    together = [t for t in waiting if t.before == BEFORE_SEAL]
    return together if waiting and waiting[0].before == BEFORE_SEAL else waiting[:1]


def tasks_before(tasks: tuple[HumanTask, ...], step: str) -> set[str]:
    """Ids of the tasks that stay valid when an order goes back to ``step``."""
    upto = STEP_ORDER[: STEP_ORDER.index(step) + 1] if step in STEP_ORDER else STEP_ORDER[:-1]
    return {t.id for t in tasks if t.before in upto}


def steps_before(at: str) -> tuple[str, ...]:
    """Steps an order waiting at ``at`` may be sent back to: those a person can redo.

    None once publishing began: the content may already be on its way.
    """
    order = (*STEP_ORDER[:-1], "PENDING_APPROVAL")
    return tuple(s for s in order[: order.index(at)] if s in MANUAL_STEPS) if at in order else ()


def sealed_content(plan: dict[str, Any]) -> dict[str, list[Any]]:
    """Tickets as [kind, number] and files that this order ever sealed: people had those.

    Going back does not undo that, but what the order lists afterwards is new.
    """
    earlier = plan.get("sealed_before", {})
    tickets = {(str(k), str(n)) for k, n in earlier.get("tickets", [])}
    files = {str(f) for f in earlier.get("files", [])}
    if plan.get("ingest", {}).get("sealed"):
        for t in plan.get("tickets", []):
            tickets |= {(str(k), str(t["number"])) for k in t.get("kinds", [])}
            files |= {str(f) for f in t.get("files", [])}
        files |= {str(f) for f in (plan.get("form") or {}).get("files", [])}
    return {"tickets": [list(pair) for pair in sorted(tickets)], "files": sorted(files)}


def plan_sent_back(tasks: tuple[HumanTask, ...], plan: dict[str, Any], step: str) -> dict[str, Any]:
    """The plan without anything that was decided after ``step``."""
    later = list(_RESULTS)[list(_RESULTS).index(step) + 1 :]
    void = {key for s in later for key in _RESULTS[s]}
    kept = {k: v for k, v in plan.items() if k not in void}
    # The relay answers a repeated attempt with the finished session of the old content.
    kept["relay_attempt_no"] = int(plan.get("relay_attempt_no", 1) or 1) + 1
    kept["sent_back"] = int(plan.get("sent_back", 0)) + 1
    # Perhaps nothing arrived there, or all of it was sealed: the relay is asked before it matters.
    leftover = {*plan.get("relay_leftover", []), *uploaded_paths(plan)}
    if leftover:
        kept["relay_leftover"] = sorted(leftover)
    sealed = sealed_content(plan)
    if sealed["tickets"] or sealed["files"]:
        kept["sealed_before"] = sealed
    valid = tasks_before(tasks, step)
    for key in ("tasks", "task_items"):
        if key in kept:
            kept[key] = {k: v for k, v in kept[key].items() if k in valid}
    if plan.get("build", {}).get("parts"):  # those that did not change may be used once more
        kept["last_build"] = plan["build"]["parts"]
    return kept


def batch_key(plan: dict[str, Any]) -> str:
    """The batch is a directory of the relay on Windows, where case does not count."""
    return str(plan.get("batch", "")).strip().casefold()


def list_digest(plan: dict[str, Any]) -> str:
    """Identifies the module list that a build was made from."""
    listed = plan.get("entries", [])
    if plan.get("tickets") or plan.get("form"):  # the numbers decide which SQL and configuration files are built
        listed = [listed, plan.get("tickets", [])]
        if plan.get("formal_version"):  # another switch and more numbers on the build page
            listed.append(plan["formal_version"])
    return hashlib.sha256(json.dumps(listed, sort_keys=True).encode()).hexdigest()


def review_digest(plan: dict[str, Any]) -> str:
    """Identifies what an approver was shown, so that a page opened earlier cannot approve something else."""
    return hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def result_fillers(plan: dict[str, Any]) -> set[str]:
    """People whose own word is part of what is being released: they may not approve it."""
    build, ingest = plan.get("build", {}), plan.get("ingest", {})
    fillers = {str(build.get("filled_by", ""))}
    fillers |= {str(part.get("artifact_by", "")) for part in build.get("parts") or [build]}
    documents = plan.get("material_check", {})
    fillers.add(str(documents.get("documents_by", "")))
    if documents.get("reason"):
        fillers.add(str(documents.get("filled_by", "")))
    if not ingest.get("verified", True):
        fillers.add(str(ingest.get("filled_by", "")))
    return fillers - {""}
