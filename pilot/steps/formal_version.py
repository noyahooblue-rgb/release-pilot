"""A formal version comes out of the same build as the last functional version of its batch.

So the functional order carries the name of the formal version and has to cover the whole batch, and
the formal order takes over the summary and the build number instead of asking for them again.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from pilot.core.human_steps import batch_key, sealed_content
from pilot.core.state_machine import Order, OrderStore, Stage
from pilot.steps.package_release import PackageTemplate

_SPLIT_RE = re.compile(r"[\s,，、;；]+")

#: What a formal order takes over from the functional one.
_LIST_KEYS = ("entries", "tickets", "release_tasks", "form", "summary_input")


def _list_digest(plan: dict[str, Any]) -> str:
    """Everything a formal order takes over; the tasks decide which reports it must have."""
    taken = [plan.get(key) for key in _LIST_KEYS if key != "summary_input"]
    taken += [plan["held_back"]] if plan.get("held_back") else []
    return hashlib.sha256(json.dumps(taken, sort_keys=True).encode()).hexdigest()


def _batch_orders(store: OrderStore, order: Order, *, cancelled: bool = False) -> list[Order]:
    """Other orders of this batch that know what they release, newest first; or those that were cancelled."""
    batch = batch_key(order.plan)
    return [
        o
        for o in store.list_orders(limit=500)
        if o.id != order.id
        and (o.stage == Stage.CANCELLED) is cancelled
        and batch
        and batch_key(o.plan) == batch
        and "tickets" in o.plan
        and o.plan.get("entries")
    ]


def _letters(order: Order) -> set[str]:
    return {str(v["letter"]) for v in order.plan.get("sub_versions", [])}


def functional_order(store: OrderStore, order: Order) -> Order | None:
    """The newest order whose build also makes ``order``'s formal version."""
    return next(
        (o for o in _batch_orders(store, order) if o.plan.get("formal_version") == order.version_name), None
    )


def _sealed(order: Order) -> tuple[set[tuple[str, str]], set[str]]:
    content = sealed_content(order.plan)
    return {(k, n) for k, n in content["tickets"]}, set(content["files"])


def _kinds_apart(store: OrderStore, order: Order, other: Order, apart: frozenset[str]) -> list[str]:
    """Kinds of which ``other`` may not have everything, because an earlier order was sealed with some.

    Asked again here: such an order may have been sealed after the list of ``other`` was made.
    """
    kinds = set(other.plan.get("held_back", {}).get("kinds", []))
    wanted = {str(t["number"]) for t in other.plan.get("tickets", [])}
    batch = _batch_orders(store, order)
    for earlier in batch[next(n for n, o in enumerate(batch) if o.id == other.id) + 1 :]:
        kinds |= {k for k, number in _sealed(earlier)[0] if k in apart and number in wanted}
    return sorted(kinds)


def take_over(
    store: OrderStore, order: Order, later_reason: str = "", apart: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """The plan of a formal order, from the functional order of the same build.

    ``apart``: as for ``with_whole_batch``.
    """
    other = functional_order(store, order)
    if other is None:
        raise ValueError("没有找到同时出这个正式版本的功能版本单，请刷新页面")
    lacking = _letters(order) - _letters(other)
    if lacking:
        raise ValueError(
            f"{other.version_name} 那次构建没有出 {'、'.join(sorted(lacking))}，正式版本不能多出来。"
            f"正式版本也不出，就中止这张单，重新开单时只勾 {'、'.join(sorted(_letters(other)))}；"
            f"要出，就再开一个包含 {'、'.join(sorted(_letters(order)))} 的功能版本，在那张单里填这个正式版本号"
        )
    later = later_versions(store, order, other)
    if later and not later_reason.strip():
        raise ValueError(
            f"{other.version_name} 之后，这个批次又开了 {'、'.join(later)}，但没有填这个正式版本号。"
            "正式版本应该和最后一个功能版本同一次构建，请到那张单里补填；确实不算，就写明原因，放行人会看到"
        )
    return {
        **{key: other.plan[key] for key in _LIST_KEYS if key in other.plan},
        "source_orders": [],
        # The formal version has everything of the batch, also what the functional one left to earlier ones.
        "held_back": {},
        "full_kinds": _kinds_apart(store, order, other, apart),
        "formal_version": "",
        "batch_added": {},
        "same_build_as": other.version_name,
        "taken_list": _list_digest(other.plan),
        "later_ignored": {"versions": later, "reason": later_reason.strip()[:500]} if later else {},
    }


def later_versions(store: OrderStore, order: Order, than: Order) -> list[str]:
    """Functional versions of the batch that were opened after ``than``."""
    batch = _batch_orders(store, order)
    newer = batch[: next((n for n, o in enumerate(batch) if o.id == than.id), 0)]
    return [o.version_name for o in newer if not o.plan.get("formal")]


def build_numbers(order: Order) -> dict[str, str]:
    """Pipeline -> the build number that its archive came from; nothing while it is to be built again."""
    if Stage.BUILD.value in (order.stage.value, order.failed_stage):
        return {}
    parts = order.plan.get("build", {}).get("parts", [])
    return {str(p["pipeline"]): str(p["build_id"]) for p in parts if p.get("build_id")}


def refuse_outdated(store: OrderStore, order: Order, ids: dict[str, str] | None = None) -> None:
    """The formal version has to be the very build that people tested as the last functional version.

    That order lives on by itself, so this is asked again before everything that cannot be undone. Once the
    formal version is approved, a functional version opened later does not take that back.
    ``ids``: the numbers a person just typed; otherwise those the order has.
    """
    name = str(order.plan.get("same_build_as", ""))
    if not name:
        return
    other = functional_order(store, order)
    if other is None:
        raise ValueError(f"功能版本 {name} 已经中止，或者不再出这个正式版本。请把这张单退回第一步，重新确认清单")
    if other.version_name != name:
        raise ValueError(f"这个正式版本现在由 {other.version_name} 出，不是 {name}。请把这张单退回第一步，重新沿用")
    if _list_digest(other.plan) != order.plan.get("taken_list"):
        raise ValueError(f"功能版本 {name} 的清单后来改过，正式版本还是旧的。请把这张单退回第一步，重新沿用")
    known = set(order.plan.get("later_ignored", {}).get("versions", []))
    later = [v for v in later_versions(store, order, other) if v not in known]
    if later and not order.plan.get("approval"):
        raise ValueError(f"{name} 之后，这个批次又出了 {'、'.join(later)}。请退回第一步，确认正式版本用哪一次构建")
    theirs = build_numbers(other)
    if not theirs:
        raise ValueError(f"功能版本 {name} 现在没有构建结果，请先在它那张单里填好，再继续正式版本")
    if (build_numbers(order) if ids is None else ids) != theirs:
        raise ValueError(
            f"正式版本要和功能版本 {name} 用同一次构建，那张单里的构建编号是 {'、'.join(theirs.values())}。"
            "已经填过的，请退回“构建出包”，换成那次构建的产物"
        )


def check_formal_name(order: Order, name: str, template: PackageTemplate) -> str:
    """The name of the formal version that a functional build makes too; "" when it makes none."""
    name = name.strip()
    if not name:
        return ""
    if template.is_formal(order.version_name):
        raise ValueError("这张单本身就是正式版本，不用再填正式版本号")
    if name == order.version_name or not template.is_formal(name):
        raise ValueError(f"{name} 不是正式版本的版本号，请核对开头")
    if template.shape is not None:
        template.shape.names(name, sorted(_letters(order)))
    return name



def with_whole_batch(
    store: OrderStore, order: Order, plan: dict[str, Any], left_out: str, apart: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """``plan`` with everything that earlier orders of the batch released and this summary lacks.

    ``left_out``: tickets, modules and tasks that were withdrawn since, so they stay out.
    ``apart``: kinds of tickets that a functional version never repeats, not even the last one.
    """
    others = _batch_orders(store, order)
    unwanted = {w for w in _SPLIT_RE.split(left_out) if w}
    tickets = {t["number"]: {**t} for t in plan["tickets"]}
    modules = {e["module"] for e in plan["entries"]}
    tasks = list(plan["release_tasks"])
    had = {*tickets, *modules, *tasks}
    letters = {letter for o in others for letter in _letters(o)}
    absent = letters - _letters(order) - unwanted
    if absent:
        raise ValueError(
            f"这个批次以前的单出过 {'、'.join(sorted(absent))}，这张单没有出，正式版本也就出不了。"
            f"要出，请中止这张单，重新开单时把 {'、'.join(sorted(absent))} 也勾上；"
            "正式版本确实不出，就把它写进“不要补进来的”那一格"
        )
    if unwanted & _letters(order):
        raise ValueError(
            f"这张单勾了 {'、'.join(sorted(unwanted & _letters(order)))}，又写了不要补。"
            "确实不出，请中止这张单，重新开单时不要勾它"
        )
    if unwanted & had:
        raise ValueError(
            f"{'、'.join(sorted(unwanted & had))} 写在这次的汇总单里，又写了不要补。确实撤掉了，请从汇总单里删掉"
        )
    seen: set[str] = set(letters)
    before: set[tuple[str, str]] = set()
    waiting: set[tuple[str, str]] = set()
    files_before: set[str] = set()
    for other in others:
        # Sealed, so people had it: that is not executed again. The rest may never come.
        released, released_files = _sealed(other)
        for t in other.plan["tickets"]:
            seen |= {t["number"], *t["modules"]}
            if t["number"] in unwanted:
                continue
            # The same ticket may have been about fewer modules or files this time.
            mine = tickets.setdefault(t["number"], {**t, "kinds": [], "modules": [], "files": []})
            theirs_of_kind = {(str(k), str(t["number"])) for k in t["kinds"]}
            before |= theirs_of_kind & released
            waiting |= theirs_of_kind - released
            files_before |= ({*t["files"]} & released_files) - unwanted
            for key in ("kinds", "modules", "files"):
                mine[key] = sorted({*mine[key], *t[key]} - unwanted)
        theirs = {str(e["module"]) for e in other.plan["entries"]}
        modules |= theirs - unwanted
        jobs = [str(t) for t in other.plan.get("release_tasks", [])]
        tasks += [t for t in jobs if t not in tasks and t not in unwanted]
        files = {*(other.plan.get("form") or {}).get("files", [])}
        seen |= {*theirs, *jobs, *files}
        files_before |= (files & released_files) - unwanted
    dropped: set[str] = set()
    dropped_files: set[str] = set()
    for other in _batch_orders(store, order, cancelled=True):
        dropped |= {*(str(t["number"]) for t in other.plan["tickets"]), *map(str, other.plan.get("release_tasks", []))}
        dropped |= {str(e["module"]) for e in other.plan["entries"]}
        dropped_files |= {*(other.plan.get("form") or {}).get("files", [])}
        dropped_files |= {f for t in other.plan["tickets"] for f in t["files"]}
    seen |= dropped | dropped_files
    if unwanted - seen:
        raise ValueError(
            f"不要补的 {'、'.join(sorted(unwanted - seen))}，在这个批次以前的单里没有找到，请核对有没有写错"
        )
    form = plan.get("form")
    if form:
        files = {f for o in others for f in (o.plan.get("form") or {}).get("files", [])}
        form = {**form, "files": sorted({*form["files"], *(files - unwanted)})}
    this_time = {(k, t["number"]) for t in plan["tickets"] for k in t["kinds"]}
    own_files = {*(plan.get("form") or {}).get("files", []), *(f for t in plan["tickets"] for f in t["files"])}

    def by_kind(pairs: set[tuple[str, str]]) -> dict[str, list[str]]:
        found = {kind: sorted(n for k, n in pairs - this_time if k == kind) for kind in sorted(apart)}
        return {kind: numbers for kind, numbers in found.items() if numbers}

    all_files = {*(form or {}).get("files", []), *(f for t in tickets.values() for f in t["files"])}
    held = {
        "tickets": by_kind(before),
        "files": sorted(files_before - own_files),
        # Released before, so what this version brings is not all of it, even under the same number.
        "kinds": sorted({k for k, _ in before} & apart),
        "waiting": by_kind(waiting - before),
    }
    return {
        **plan,
        "tickets": list(tickets.values()),
        "entries": [{"module": m} for m in sorted(modules)],
        "release_tasks": tasks,
        "form": form,
        "held_back": held if held["kinds"] or held["waiting"] else {},
        "batch_added": {
            "orders": [o.version_name for o in others],
            "tickets": [n for n in tickets if n not in had],
            "modules": sorted(modules - had),
            "tasks": [t for t in tasks if t not in had],
            "left_out": sorted(unwanted),
            # Perhaps withdrawn, perhaps only the order was: a person has to know.
            "cancelled": sorted(dropped - unwanted - {*tickets, *tasks, *modules}),
            "cancelled_files": sorted(dropped_files - unwanted - all_files),
        },
    }
