"""Step P1-10: Ingest into VersionRelay, seal (publish=false), and approver-only 2nd-confirm publish."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from pilot.adapters.version_relay import (
    DEFAULT_CHUNK_SIZE,
    RelayAuthError,
    RelayChecksumError,
    RelayConcurrencyError,
    RelayConflictError,
    RelayForbiddenError,
    VersionRelayClient,
    VersionRelayError,
)
from pilot.core.audit import AuditLogger
from pilot.core.auth import AuthManager, UserSession
from pilot.core.state_machine import Order, OrderStore, Stage


def run_ingest_and_seal(
    store: OrderStore,
    order_id: str,
    relay_client: VersionRelayClient,
    *,
    work_root: Path,
    actor: str = "system",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    audit: AuditLogger | None = None,
) -> Order:
    """Ingest packaged files into VersionRelay and seal with publish=False ONLY -> PENDING_APPROVAL."""
    order = store.get_order(order_id)
    if order.stage != Stage.INGEST:
        raise ValueError(f"expected order in INGEST, got {order.stage.value}")

    pkg = order.plan.get("package", {})
    target_path = str(pkg.get("target_path", "")).strip()
    order_rel_dir = str(pkg.get("order_rel_dir", "")).strip()
    files_spec = pkg.get("files", [])
    local_manifest_sha = str(pkg.get("manifest_sha256", "")).strip()
    if not target_path or not order_rel_dir or not files_spec or not local_manifest_sha:
        return store.fail_to_needs_action(
            order_id,
            reason_code="MISSING_PACKAGE",
            reason_message="缺少组包结果或清单摘要，请先完成组包步骤",
            actor=actor,
            evidence={"stage": Stage.INGEST.value},
        )

    pkg_dir = (work_root / order_rel_dir).resolve()
    idempotency_key = f"{order.id}:{local_manifest_sha[:16]}"

    try:
        with relay_client.ingest_slot():
            created = relay_client.create_ingest(
                target_path=target_path,
                idempotency_key=idempotency_key,
                files=files_spec,
            )
            session_id = str(created["session_id"])
            store.update_checkpoint(
                order_id,
                checkpoint="INGEST_SESSION_OPENED",
                actor=actor,
                external_ref=session_id,
                evidence={"session_id": session_id, "target_path": target_path},
            )

            for fspec in files_spec:
                rel = str(fspec["rel"])
                relay_client.upload_file_resumable(
                    session_id=session_id,
                    rel_path=rel,
                    file_path=pkg_dir / rel,
                    start_offset=0,
                    chunk_size=chunk_size,
                )

            completed = relay_client.complete_ingest(session_id)
            remote_sha = str(completed.get("manifest_sha256", "")).strip()
            if remote_sha != local_manifest_sha:
                return store.fail_to_needs_action(
                    order_id,
                    reason_code="MANIFEST_MISMATCH",
                    reason_message="中转站入库清单 SHA-256 与本地组包清单不一致，已暂停等待人工核对",
                    actor=actor,
                    evidence={
                        "local_manifest_sha256": local_manifest_sha,
                        "remote_manifest_sha256": remote_sha,
                    },
                )

            # Hard rule: INGEST stage NEVER calls publish=True. Always seal(publish=False).
            sealed = relay_client.seal(path=target_path, publish=False)
            seal_sha = str(sealed.get("manifest_sha256", "")).strip()
            if not sealed.get("sealed") or seal_sha != local_manifest_sha:
                return store.fail_to_needs_action(
                    order_id,
                    reason_code="SEAL_MANIFEST_MISMATCH",
                    reason_message="封版返回清单摘要与本地不一致，已暂停等待人工核对",
                    actor=actor,
                    evidence={
                        "local_manifest_sha256": local_manifest_sha,
                        "seal_manifest_sha256": seal_sha,
                    },
                )

    except RelayAuthError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="RELAY_AUTH_FAILED",
            reason_message=str(exc),
            actor=actor,
            evidence={"status_code": 401, "code": exc.code},
        )
    except RelayForbiddenError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="RELAY_FORBIDDEN",
            reason_message=str(exc),
            actor=actor,
            evidence={"status_code": 403, "code": exc.code},
        )
    except RelayConflictError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code=exc.code or "RELAY_CONFLICT",
            reason_message=str(exc),
            actor=actor,
            evidence={"status_code": 409, "code": exc.code},
        )
    except RelayChecksumError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="HASH_MISMATCH",
            reason_message=str(exc),
            actor=actor,
            evidence={"status_code": 422, "code": exc.code},
        )
    except RelayConcurrencyError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="RELAY_CONCURRENCY_LIMIT",
            reason_message=str(exc),
            actor=actor,
            evidence={"status_code": 429, "code": exc.code},
        )
    except VersionRelayError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code="RELAY_ERROR",
            reason_message=str(exc),
            actor=actor,
            evidence={"status_code": exc.status_code, "code": exc.code},
        )

    if audit is not None:
        audit.record(
            "external_call",
            actor=actor,
            order_id=order_id,
            target_system="version_relay",
            action="ingest_and_seal",
            status_code=200,
            detail={
                "target_path": target_path,
                "session_id": session_id,
                "manifest_sha256": local_manifest_sha,
                "publish": False,
            },
        )

    updated_plan = dict(order.plan)
    updated_plan["ingest"] = {
        "session_id": session_id,
        "idempotency_key": idempotency_key,
        "target_path": target_path,
        "manifest_sha256": local_manifest_sha,
        "sealed": True,
    }
    store.update_plan(order_id, plan=updated_plan, actor=actor)
    return store.transition(
        order_id,
        Stage.PENDING_APPROVAL,
        actor=actor,
        checkpoint="SEALED_AWAITING_APPROVAL",
        evidence={
            "target_path": target_path,
            "manifest_sha256": local_manifest_sha,
            "sealed": True,
        },
    )


def approve_and_publish(
    store: OrderStore,
    order_id: str,
    relay_client: VersionRelayClient,
    *,
    user: UserSession,
    confirm_version_name: str,
    audit: AuditLogger,
    reason: str = "",
    poll_interval_sec: float = 0.05,
    timeout_sec: float = 30.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> Order:
    """Approve, then publish in-process (library / e2e entry point).

    Approval goes through :meth:`OrderStore.approve`, the same single transaction as the
    /approve route: name confirmation, the two-person switch (opener vs approver, reason when
    the switch is off), the plan.approval record, and the PENDING_APPROVAL -> PUBLISHING
    compare-and-set. An order that is already PUBLISHING is refused (InvalidTransitionError),
    so a second call can never send a second publish; resuming a PUBLISHING order is the
    executor's job.
    """
    # RBAC gate: operator is rejected BEFORE any state change or relay call.
    if not AuthManager.can_approve(user.role):
        raise PermissionError("仅审批人或管理员可执行放行操作")

    order = store.get_order(order_id)
    target_path = str(order.plan.get("ingest", {}).get("target_path", "")).strip()
    if order.stage == Stage.PENDING_APPROVAL and not target_path:
        raise ValueError("发版单缺少已封版目标路径，无法放行")

    # Raises ValueError (name mismatch / missing reason), SelfApprovalError (PermissionError),
    # or InvalidTransitionError (not PENDING_APPROVAL, including a repeated call).
    store.approve(
        order_id,
        approver=user.username,
        confirm_version_name=confirm_version_name,
        reason=reason,
    )
    audit.record(
        "manual_action",
        actor=user.username,
        order_id=order_id,
        target_system="version_relay",
        action="approve_and_publish",
        status_code=200,
        detail={"version_name": order.version_name, "target_path": target_path},
    )

    return run_publish_step(
        store,
        order_id,
        relay_client,
        actor=user.username,
        poll_interval_sec=poll_interval_sec,
        timeout_sec=timeout_sec,
        sleep_fn=sleep_fn,
        monotonic_fn=monotonic_fn,
    )


def run_publish_step(
    store: OrderStore,
    order_id: str,
    relay_client: VersionRelayClient,
    *,
    actor: str,
    poll_interval_sec: float = 0.05,
    timeout_sec: float = 30.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> Order:
    """PUBLISHING stage body (RB3): run by the executor after a person approved.

    It never decides approval itself: the order must already be in PUBLISHING, which only the
    /approve route (role + name confirmation + second person) or approve_and_publish reaches.
    A persisted job id is polled, never re-requested.
    """
    order = store.get_order(order_id)
    if order.stage != Stage.PUBLISHING:
        raise ValueError(f"expected order in PUBLISHING, got {order.stage.value}")
    target_path = str(order.plan.get("ingest", {}).get("target_path", "")).strip()
    if not target_path:
        return store.fail_to_needs_action(
            order_id,
            reason_code="MISSING_SEALED_PATH",
            reason_message="发版单缺少已封版目标路径，无法发布",
            actor=actor,
            evidence={"stage": Stage.PUBLISHING.value},
        )
    job_id = order.external_ref.strip()
    if not job_id:
        try:
            pub_resp = relay_client.seal(path=target_path, publish=True)
        except RelayAuthError as exc:
            return store.fail_to_needs_action(
                order_id,
                reason_code="RELAY_AUTH_FAILED",
                reason_message=str(exc),
                actor=actor,
                evidence={"status_code": 401, "code": exc.code},
            )
        except RelayForbiddenError as exc:
            return store.fail_to_needs_action(
                order_id,
                reason_code="RELAY_FORBIDDEN",
                reason_message=str(exc),
                actor=actor,
                evidence={"status_code": 403, "code": exc.code},
            )
        except VersionRelayError as exc:
            return store.fail_to_needs_action(
                order_id,
                reason_code=exc.code or "PUBLISH_TRIGGER_FAILED",
                reason_message=str(exc),
                actor=actor,
                evidence={"status_code": exc.status_code, "code": exc.code},
            )

        job_id = str(pub_resp.get("job_id", "")).strip()
        if not job_id:
            return store.fail_to_needs_action(
                order_id,
                reason_code="PUBLISH_TRIGGER_FAILED",
                reason_message="中转站未返回发布任务号",
                actor=actor,
                evidence={"target_path": target_path},
            )
        order = store.update_checkpoint(
            order_id,
            checkpoint="PUBLISH_TRIGGERED",
            actor=actor,
            external_ref=job_id,
            evidence={"job_id": job_id, "target_path": target_path},
        )

    deadline = monotonic_fn() + max(0.0, timeout_sec)
    while True:
        try:
            job = relay_client.get_job_status(job_id)
        except VersionRelayError as exc:
            return store.fail_to_needs_action(
                order_id,
                reason_code="PUBLISH_POLL_FAILED",
                reason_message=str(exc),
                actor=actor,
                evidence={"job_id": job_id},
            )

        state = str(job.get("state", "")).lower()
        if state == "published":
            return store.transition(
                order_id,
                Stage.PUBLISHED,
                actor=actor,
                checkpoint="PUBLISHED",
                external_ref=job_id,
                evidence={
                    "job_id": job_id,
                    "target_path": target_path,
                    "approved_by": str(order.plan.get("approval", {}).get("approved_by", actor)),
                },
            )
        if state == "needs_action":
            return store.fail_to_needs_action(
                order_id,
                reason_code=str(job.get("reason_code", "PUBLISH_NEEDS_ACTION")),
                reason_message=str(job.get("reason_message", "远端发布前检失败，需人工处理")),
                actor=actor,
                evidence={"job_id": job_id, "target_path": target_path, "job": job},
            )
        if monotonic_fn() >= deadline:
            return store.fail_to_needs_action(
                order_id,
                reason_code="PUBLISH_TIMEOUT",
                reason_message=f"发布任务 {job_id} 轮询超时，请核对中转站状态",
                actor=actor,
                evidence={"job_id": job_id, "last_state": state},
            )
        sleep_fn(poll_interval_sec)
