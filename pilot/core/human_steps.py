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

#: Why an order waits although nothing went wrong.
MANUAL_STEP = "MANUAL_STEP"
HUMAN_TASK = "HUMAN_TASK"
SENT_BACK = "SENT_BACK"

#: What an order remembers about having been sent back; collecting the list again must not lose it.
SENT_BACK_MARKS = ("relay_attempt_no", "sent_back", "stale_build", "dropped_builds")

#: What each step writes into the plan; a later step's result is void once an earlier one changes.
_RESULTS = {
    "COLLECT_PLAN": ("entries",),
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

    def __post_init__(self) -> None:
        if not _TASK_ID_RE.fullmatch(self.id):
            raise ValueError(f"人工事项编号只能用小写字母、数字和下划线：{self.id}")
        if not self.name.strip():
            raise ValueError(f"人工事项 {self.id} 没有名称")
        if self.before not in (*STEP_ORDER, AFTER_PUBLISH):
            raise ValueError(f"人工事项 {self.id} 的 before 写错了：{self.before}")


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
        )
        for item in raw or []
    )
    if len({t.id for t in tasks}) != len(tasks):
        raise ValueError("human_tasks 里有重复的编号")
    return tasks


def open_tasks(tasks: tuple[HumanTask, ...], plan: dict[str, Any], before: str) -> list[HumanTask]:
    done = plan.get("tasks", {})
    return [t for t in tasks if t.before == before and t.id not in done]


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


def plan_sent_back(tasks: tuple[HumanTask, ...], plan: dict[str, Any], step: str) -> dict[str, Any]:
    """The plan without anything that was decided after ``step``."""
    later = list(_RESULTS)[list(_RESULTS).index(step) + 1 :]
    void = {key for s in later for key in _RESULTS[s]}
    kept = {k: v for k, v in plan.items() if k not in void}
    # The relay answers a repeated attempt with the finished session of the old content.
    kept["relay_attempt_no"] = int(plan.get("relay_attempt_no", 1) or 1) + 1
    kept["sent_back"] = int(plan.get("sent_back", 0)) + 1
    if "tasks" in kept:
        valid = tasks_before(tasks, step)
        kept["tasks"] = {k: v for k, v in kept["tasks"].items() if k in valid}
    return kept


def list_digest(plan: dict[str, Any]) -> str:
    """Identifies the module list that a build was made from."""
    return hashlib.sha256(json.dumps(plan.get("entries", []), sort_keys=True).encode()).hexdigest()


def review_digest(plan: dict[str, Any]) -> str:
    """Identifies what an approver was shown, so that a page opened earlier cannot approve something else."""
    return hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def result_fillers(plan: dict[str, Any]) -> set[str]:
    """People whose own word is part of what is being released: they may not approve it."""
    build, ingest = plan.get("build", {}), plan.get("ingest", {})
    fillers = {str(build.get("filled_by", ""))}
    fillers |= {str(part.get("artifact_by", "")) for part in build.get("parts") or [build]}
    if not ingest.get("verified", True):
        fillers.add(str(ingest.get("filled_by", "")))
    return fillers - {""}
