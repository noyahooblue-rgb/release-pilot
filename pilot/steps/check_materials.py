"""Step P1-06: Verify repository, branch, commit-on-branch, manual file, and SQL directory."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

from pilot.adapters.code_repo import (
    CodeRepoClient,
    CodeRepoError,
    RepoAuthError,
    RepoRateLimitError,
)
from pilot.core.audit import AuditLogger
from pilot.core.state_machine import Order, OrderStore, Stage


def run_check_materials(
    store: OrderStore,
    order_id: str,
    client: CodeRepoClient,
    *,
    actor: str = "system",
    audit: AuditLogger | None = None,
    sql_dir: str = "sql",
    max_workers: int = 4,
) -> Order:
    """Execute CHECK_MATERIALS stage and transition to BUILD or NEEDS_ACTION."""
    order = store.get_order(order_id)
    if order.stage != Stage.CHECK_MATERIALS:
        raise ValueError(f"expected order in CHECK_MATERIALS, got {order.stage.value}")

    entries = order.plan.get("entries", [])
    if not isinstance(entries, list) or not entries:
        return store.fail_to_needs_action(
            order_id,
            reason_code="EMPTY_PLAN",
            reason_message="发版计划中缺少模块清单，请先完成备单汇总",
            actor=actor,
            evidence={"stage": Stage.CHECK_MATERIALS.value},
        )

    warnings: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []

    try:
        scopes, scope_warning = client.check_token_scope()
        if scope_warning is not None:
            warnings.append(scope_warning)
            if audit is not None:
                audit.record(
                    "external_call",
                    actor=actor,
                    order_id=order_id,
                    target_system="code_repo",
                    action="token_scope_warning",
                    status_code=200,
                    detail=scope_warning,
                )

        # RP-O4: entries are checked concurrently (read-only GETs over one keep-alive client);
        # issues are reported in plan order, and the first error in plan order wins.
        workers = max(1, min(max_workers, len(entries)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="rp-material") as pool:
            futures = [pool.submit(_check_entry, client, entry, sql_dir) for entry in entries]
            for fut in futures:
                issues.extend(fut.result())

    except RepoAuthError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="AUTH_FAILED",
            reason_message=str(exc),
            actor=actor,
            evidence={"source": "code_repo"},
        )
    except RepoRateLimitError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="RATE_LIMITED",
            reason_message=str(exc),
            actor=actor,
            evidence={
                "source": "code_repo",
                "attempts": exc.attempts,
                "last_retry_after_sec": exc.last_retry_after_sec,
            },
        )
    except CodeRepoError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="CODE_REPO_ERROR",
            reason_message=str(exc),
            actor=actor,
            evidence={"source": "code_repo"},
        )

    if issues:
        codes = {str(i["code"]) for i in issues}
        reason_code = (
            "COMMIT_BRANCH_MISMATCH" if codes == {"COMMIT_BRANCH_MISMATCH"} else "MATERIAL_MISSING"
        )
        summary_modules = ", ".join(sorted({str(i["module"]) for i in issues}))
        return store.fail_to_needs_action(
            order_id,
            reason_code=reason_code,
            reason_message=f"物料检查未通过（涉及模块：{summary_modules}），请补齐物料或核对提交号后重试",
            actor=actor,
            evidence={"issues": issues, "warnings": warnings},
        )

    updated_plan = dict(order.plan)
    updated_plan["material_check"] = {
        "checked_count": len(entries),
        "token_scopes": scopes,
        "warnings": warnings,
    }
    store.update_plan(order_id, plan=updated_plan, actor=actor)
    return store.transition(
        order_id,
        Stage.BUILD,
        actor=actor,
        checkpoint="MATERIALS_VERIFIED",
        evidence={
            "checked_count": len(entries),
            "warnings": warnings,
        },
    )


def _check_entry(client: CodeRepoClient, entry: dict[str, Any], sql_dir: str) -> list[dict[str, Any]]:
    """All read-only checks of one plan entry; returns its issues (empty = fine)."""
    issues: list[dict[str, Any]] = []
    module = str(entry["module"])
    repo = str(entry["repo"])
    branch = str(entry["branch"])
    commit = str(entry["commit"])
    manual_path = str(entry["manual_path"])
    sql_flag = bool(entry.get("sql_flag", False))

    if not client.repo_exists(repo):
        issues.append({"module": module, "repo": repo, "code": "REPO_NOT_FOUND"})
        return issues

    if not client.branch_exists(repo, branch):
        issues.append(
            {"module": module, "repo": repo, "branch": branch, "code": "BRANCH_NOT_FOUND"}
        )

    commit_info = client.get_commit(repo, commit)
    if commit_info is None:
        issues.append(
            {"module": module, "repo": repo, "commit": commit, "code": "COMMIT_NOT_FOUND"}
        )
    elif str(commit_info.get("branch", "")) and str(commit_info.get("branch", "")) != branch:
        issues.append(
            {
                "module": module,
                "repo": repo,
                "expected_branch": branch,
                "actual_branch": str(commit_info.get("branch", "")),
                "commit": commit,
                "code": "COMMIT_BRANCH_MISMATCH",
            }
        )

    if not client.file_exists(repo, manual_path):
        issues.append(
            {
                "module": module,
                "repo": repo,
                "manual_path": manual_path,
                "code": "MANUAL_NOT_FOUND",
            }
        )

    if sql_flag and not client.dir_non_empty(repo, sql_dir):
        issues.append(
            {
                "module": module,
                "repo": repo,
                "sql_dir": sql_dir,
                "code": "SQL_DIR_EMPTY_OR_MISSING",
            }
        )
    return issues
