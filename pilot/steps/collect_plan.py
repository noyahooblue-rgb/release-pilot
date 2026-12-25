"""Step P1-05: Collect release plan from Asset Platform, deduplicate, and detect conflicts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pilot.adapters.asset_platform import (
    AssetAuthError,
    AssetPageChangedError,
    AssetPlatformClient,
    AssetPlatformError,
    AssetTimeoutError,
    RawOrderEntry,
)
from pilot.core.human_steps import SENT_BACK_MARKS
from pilot.core.state_machine import Order, OrderStore, Stage
from pilot.steps.package_release import has_safe_names


def merge_and_check_entries(
    raw_entries: list[RawOrderEntry],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deduplicate identical module entries and detect commit/branch conflicts.

    Returns (merged_entries, conflicts).
    """
    by_module: dict[str, dict[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []

    for item in raw_entries:
        existing = by_module.get(item.module)
        if existing is None:
            by_module[item.module] = {
                "module": item.module,
                "repo": item.repo,
                "branch": item.branch,
                "commit": item.commit,
                "manual_path": item.manual_path,
                "sql_flag": item.sql_flag,
                "source_orders": [item.order_no],
            }
            continue

        # Same module already seen: check for commit, branch, or repo conflict.
        if (
            existing["commit"] != item.commit
            or existing["branch"] != item.branch
            or existing["repo"] != item.repo
        ):
            conflicts.append(
                {
                    "module": item.module,
                    "first_order": existing["source_orders"][0],
                    "first_repo": existing["repo"],
                    "first_branch": existing["branch"],
                    "first_commit": existing["commit"],
                    "conflict_order": item.order_no,
                    "conflict_repo": item.repo,
                    "conflict_branch": item.branch,
                    "conflict_commit": item.commit,
                }
            )
            continue

        if item.order_no not in existing["source_orders"]:
            existing["source_orders"].append(item.order_no)
        # If any duplicate order marks sql_flag=True, preserve True.
        if item.sql_flag:
            existing["sql_flag"] = True

    merged = [by_module[k] for k in sorted(by_module.keys())]
    return merged, conflicts


def run_collect_plan(
    store: OrderStore,
    order_id: str,
    client: AssetPlatformClient,
    *,
    actor: str = "system",
    target_orders: list[str] | None = None,
    evidence_dir: Path | None = None,
) -> Order:
    """Execute COLLECT_PLAN stage and transition to CHECK_MATERIALS or NEEDS_ACTION."""
    order = store.get_order(order_id)
    if order.stage == Stage.DRAFT:
        order = store.transition(
            order_id,
            Stage.COLLECT_PLAN,
            actor=actor,
            checkpoint="COLLECT_START",
        )
    elif order.stage != Stage.COLLECT_PLAN:
        raise ValueError(f"expected order in DRAFT or COLLECT_PLAN, got {order.stage.value}")

    try:
        scraped_orders = client.collect_orders(
            target_orders=target_orders,
            evidence_dir=evidence_dir,
        )
    except AssetAuthError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="AUTH_FAILED",
            reason_message=str(exc),
            actor=actor,
            evidence={"source": "asset_platform"},
        )
    except AssetPageChangedError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="PAGE_CHANGED",
            reason_message=str(exc),
            actor=actor,
            evidence={
                "source": "asset_platform",
                "missing_selector": exc.missing_selector,
                "order_no": exc.order_no,
                "snapshot_file": exc.snapshot_file,
                "screenshot_file": exc.screenshot_file,
            },
        )
    except AssetTimeoutError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="UPSTREAM_TIMEOUT",
            reason_message=str(exc),
            actor=actor,
            evidence={"source": "asset_platform"},
        )
    except AssetPlatformError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="ASSET_PLATFORM_ERROR",
            reason_message=str(exc),
            actor=actor,
            evidence={"source": "asset_platform"},
        )

    raw_entries: list[RawOrderEntry] = []
    source_orders: list[str] = []
    for scraped in scraped_orders:
        source_orders.append(scraped.order_no)
        raw_entries.extend(scraped.entries)

    if not raw_entries:
        return store.fail_to_needs_action(
            order_id,
            reason_code="EMPTY_PLAN",
            reason_message="未采集到任何发版单模块条目，请确认资产平台是否存在目标发版单",
            actor=actor,
            evidence={"source_orders": source_orders},
        )

    merged, conflicts = merge_and_check_entries(raw_entries)
    if conflicts:
        modules = ", ".join(sorted({str(c["module"]) for c in conflicts}))
        return store.fail_to_needs_action(
            order_id,
            reason_code="CONFLICT_COMMIT",
            reason_message=f"模块 {modules} 在不同发版单中存在提交号或分支冲突，请人工核对后重试",
            actor=actor,
            evidence={"conflicts": conflicts, "source_orders": source_orders},
        )

    odd = sorted({str(e["module"]) for e in merged if not has_safe_names(e)})
    if odd:
        return store.fail_to_needs_action(
            order_id,
            reason_code="INVALID_MODULE_NAME",
            reason_message=f"模块名或手册文件名含不支持的字符：{'、'.join(odd)}，请在来源单里改正后重试",
            actor=actor,
            evidence={"modules": odd},
        )

    # What was set when the order was opened, and what people confirmed, outlives a new collection.
    kept: dict[str, Any] = {
        k: order.plan[k]
        for k in ("batch", "sub_versions", "target_orders", "tasks", "task_items", "files", *SENT_BACK_MARKS)
        if k in order.plan
    }
    plan: dict[str, Any] = {
        **kept,
        "version_name": order.version_name,
        "source_orders": source_orders,
        "raw_entry_count": len(raw_entries),
        "dedup_entry_count": len(merged),
        "dedup_removed": len(raw_entries) - len(merged),
        "entries": merged,
    }
    store.update_plan(order_id, plan=plan, actor=actor)
    return store.transition(
        order_id,
        Stage.CHECK_MATERIALS,
        actor=actor,
        checkpoint="PLAN_COLLECTED",
        evidence={
            "source_orders": source_orders,
            "raw_entry_count": len(raw_entries),
            "dedup_entry_count": len(merged),
            "dedup_removed": len(raw_entries) - len(merged),
        },
    )
