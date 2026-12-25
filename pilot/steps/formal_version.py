"""A formal version comes out of the same build as the last functional version of its batch.

So the functional order carries the name of the formal version and has to cover the whole batch, and
the formal order takes over the summary and the build number instead of asking for them again.
"""

from __future__ import annotations

import re
from typing import Any

from pilot.core.state_machine import Order, OrderStore, Stage
from pilot.steps.package_release import PackageTemplate

_SPLIT_RE = re.compile(r"[\s,，、;；]+")

#: What a formal order takes over from the functional one.
_LIST_KEYS = ("entries", "tickets", "release_tasks", "form")


def _batch_orders(store: OrderStore, order: Order) -> list[Order]:
    """Other orders of this batch that know what they release, newest first."""
    batch = str(order.plan.get("batch", "")).strip()
    return [
        o
        for o in store.list_orders(limit=500)
        if o.id != order.id
        and o.stage != Stage.CANCELLED
        and batch
        and str(o.plan.get("batch", "")).strip() == batch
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


def take_over(store: OrderStore, order: Order) -> dict[str, Any]:
    """The plan of a formal order, from the functional order of the same build."""
    other = functional_order(store, order)
    if other is None:
        raise ValueError("没有找到同时出这个正式版本的功能版本单，请刷新页面")
    lacking = _letters(order) - _letters(other)
    if lacking:
        raise ValueError(f"{other.version_name} 那次构建没有出 {'、'.join(sorted(lacking))}，正式版本不能多出来")
    return {
        **{key: other.plan[key] for key in _LIST_KEYS if key in other.plan},
        "source_orders": [],
        "formal_version": "",
        "batch_added": {},
        "same_build_as": other.version_name,
    }


def build_numbers(order: Order) -> dict[str, str]:
    """Pipeline -> the build number that its archive came from."""
    parts = order.plan.get("build", {}).get("parts", [])
    return {str(p["pipeline"]): str(p["build_id"]) for p in parts if p.get("build_id")}


def refuse_other_build(store: OrderStore, order: Order, ids: dict[str, str]) -> None:
    """The formal version has to be the very build that people tested as the functional version."""
    name = str(order.plan.get("same_build_as", ""))
    if not name:
        return
    other = functional_order(store, order)
    theirs = build_numbers(other) if other is not None and other.version_name == name else {}
    if not theirs:
        raise ValueError(f"功能版本 {name} 现在没有构建结果，请先在它那张单里填好，再继续正式版本")
    wrong = {ref for pipeline, ref in ids.items() if theirs.get(pipeline) != ref}
    if wrong or set(ids) != set(theirs):
        raise ValueError(
            f"正式版本要和功能版本 {name} 用同一次构建，那张单里的构建编号是 {'、'.join(theirs.values())}"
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



def with_whole_batch(store: OrderStore, order: Order, plan: dict[str, Any], left_out: str) -> dict[str, Any]:
    """``plan`` with everything that earlier orders of the batch released and this summary lacks.

    ``left_out``: tickets, modules and tasks that were withdrawn since, so they stay out.
    """
    others = _batch_orders(store, order)
    unwanted = {w for w in _SPLIT_RE.split(left_out) if w}
    tickets = {t["number"]: {**t} for t in plan["tickets"]}
    modules = [e["module"] for e in plan["entries"]]
    tasks = {str(t).split()[0]: str(t) for t in plan["release_tasks"]}
    had = {"tickets": set(tickets), "modules": set(modules), "tasks": set(tasks)}
    stayed_out: set[str] = set()

    def wanted(word: str) -> bool:
        if word in unwanted:
            stayed_out.add(word)
        return word not in unwanted

    for other in others:
        for t in other.plan["tickets"]:
            if t["number"] in tickets:
                # The same ticket may have been about fewer modules or files this time.
                mine = tickets[t["number"]]
                for key in ("kinds", "modules", "files"):
                    mine[key] = sorted({*mine[key], *t[key]})
            elif wanted(t["number"]):
                tickets[t["number"]] = {**t}
        modules += [e["module"] for e in other.plan["entries"] if wanted(str(e["module"]))]
        for task in other.plan.get("release_tasks", []):
            if wanted(str(task).split()[0]):
                tasks.setdefault(str(task).split()[0], str(task))
    form = plan.get("form")
    if form:
        files = {f for o in others for f in o.plan.get("form", {}).get("files", [])}
        form = {**form, "files": sorted({*form["files"], *files})}
    return {
        **plan,
        "tickets": list(tickets.values()),
        "entries": [{"module": m} for m in sorted(set(modules))],
        "release_tasks": list(tasks.values()),
        "form": form,
        "batch_added": {
            "orders": [o.version_name for o in others],
            "tickets": [n for n in tickets if n not in had["tickets"]],
            "modules": sorted(set(modules) - had["modules"]),
            "tasks": [t for t in tasks if t not in had["tasks"]],
            "left_out": sorted(stayed_out),
        },
    }
