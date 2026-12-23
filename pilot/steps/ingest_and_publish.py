"""Step P1-10: Ingest into VersionRelay, seal (publish=false), and approver-only 2nd-confirm publish."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pilot.adapters.version_relay import (
    DEFAULT_CHUNK_SIZE,
    RelayAuthError,
    RelayChecksumError,
    RelayConcurrencyError,
    RelayConflictError,
    RelayForbiddenError,
    RelayNotFoundError,
    VersionRelayClient,
    VersionRelayError,
)
from pilot.core.audit import AuditLogger
from pilot.core.auth import AuthManager, UserSession
from pilot.core.state_machine import Order, OrderStore, Stage
from pilot.steps.handoff import HandoffSender
from pilot.steps.manual_results import relay_has_version, version_digest


def run_ingest_and_seal(
    store: OrderStore,
    order_id: str,
    relay_client: VersionRelayClient,
    *,
    work_root: Path,
    actor: str = "system",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    audit: AuditLogger | None = None,
    handoff_dir: Path | None = None,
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
    layer_path = str(pkg.get("layer_path", "")).strip() or target_path
    folder = str(pkg.get("folder", "")).strip()
    attempt_no = max(1, int(order.plan.get("relay_attempt_no", 1) or 1))
    client_ref = order.id
    idempotency_key = f"{order.id}:{local_manifest_sha[:16]}"
    handoff = HandoffSender(root=handoff_dir) if handoff_dir is not None else None

    try:
        # API 1.1 compatibility (GET /api/v1/status). An older relay without it answers 404:
        # then the legacy token-bound idempotency key is used instead of client_ref/attempt_no.
        legacy = False
        try:
            st = relay_client.get_relay_status()
            major = str(st.get("api_version", "")).split(".", 1)[0]
            if major != "1":
                return store.fail_to_needs_action(
                    order_id,
                    reason_code="RELAY_INCOMPATIBLE",
                    reason_message=f"中转站接口版本 {st.get('api_version', '')} 与本平台（1.x）不兼容",
                    actor=actor,
                    evidence={"relay_version": str(st.get("version", ""))},
                )
        except RelayNotFoundError:
            legacy = True

        with relay_client.ingest_slot():
            session_id = ""
            for round_no in range(2):
                try:
                    session_id = _ingest_once(
                        store,
                        order_id,
                        relay_client,
                        actor=actor,
                        target_path=target_path,
                        files_spec=files_spec,
                        pkg_dir=pkg_dir,
                        chunk_size=chunk_size,
                        client_ref="" if legacy else client_ref,
                        attempt_no=attempt_no,
                        idempotency_key=idempotency_key if legacy else "",
                        handoff=handoff,
                    )
                    break
                except RelayNotFoundError as exc:
                    # Sessions do not survive a relay restart: rebuild once with attempt_no + 1.
                    if legacy or round_no == 1 or exc.code != "session_not_found":
                        raise
                    attempt_no += 1
                    plan = dict(store.get_order(order_id).plan)
                    plan["relay_attempt_no"] = attempt_no
                    store.update_plan(order_id, plan=plan, actor=actor)

            # Hard rule: INGEST never calls publish=True. The whole type layer is sealed once.
            sealed = relay_client.seal(
                path=layer_path,
                publish=False,
                client_ref="" if legacy else client_ref,
                attempt_no=attempt_no,
            )
            seal_status = str(sealed.get("status", "")).lower()
            if not (seal_status == "sealed" or sealed.get("sealed") is True):
                return store.fail_to_needs_action(
                    order_id,
                    reason_code="SEAL_NOT_CONFIRMED",
                    reason_message=f"中转站封版未确认（状态 {seal_status or '未知'}），已暂停等待人工核对",
                    actor=actor,
                    evidence={"layer_path": layer_path, "seal_status": seal_status},
                )
            layer_sha = str(sealed.get("manifest_sha256", "")).strip()
            layer_files = int(sealed.get("file_count", 0) or 0)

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
                "layer_path": layer_path,
                "session_id": session_id,
                "attempt_no": attempt_no,
                "local_manifest_sha256": local_manifest_sha,
                "layer_manifest_sha256": layer_sha,
                "publish": False,
                **({"handoff": handoff.evidence()} if handoff is not None else {}),
            },
        )

    updated_plan = dict(store.get_order(order_id).plan)
    updated_plan["ingest"] = {
        "session_id": session_id,
        "client_ref": "" if legacy else client_ref,
        "attempt_no": attempt_no,
        "idempotency_key": idempotency_key if legacy else "",
        "target_path": target_path,
        "layer_path": layer_path,
        "folder": folder,
        "manifest_sha256": local_manifest_sha,
        "layer_manifest_sha256": layer_sha,
        "layer_file_count": layer_files,
        "sealed": True,
        **({"handoff": handoff.evidence()} if handoff is not None else {}),
    }
    store.update_plan(order_id, plan=updated_plan, actor=actor)
    return store.transition(
        order_id,
        Stage.PENDING_APPROVAL,
        actor=actor,
        checkpoint="SEALED_AWAITING_APPROVAL",
        evidence={
            "target_path": target_path,
            "layer_path": layer_path,
            "layer_manifest_sha256": layer_sha,
            "sealed": True,
        },
    )


def _ingest_once(
    store: OrderStore,
    order_id: str,
    relay_client: VersionRelayClient,
    *,
    actor: str,
    target_path: str,
    files_spec: list[dict[str, Any]],
    pkg_dir: Path,
    chunk_size: int,
    client_ref: str,
    attempt_no: int,
    idempotency_key: str,
    handoff: HandoffSender | None,
) -> str:
    """Open (or replay) the session, send every file, complete. Returns the session id.

    The relay re-hashes every file on complete (422 on any mismatch), so the local manifest
    is not compared against a relay value here.
    """
    created = relay_client.create_ingest(
        target_path=target_path,
        files=files_spec,
        idempotency_key=idempotency_key,
        client_ref=client_ref,
        attempt_no=attempt_no,
    )
    session_id = str(created["session_id"])
    store.update_checkpoint(
        order_id,
        checkpoint="INGEST_SESSION_OPENED",
        actor=actor,
        external_ref=session_id,
        evidence={"session_id": session_id, "target_path": target_path, "attempt_no": attempt_no},
    )
    for fspec in files_spec:
        rel = str(fspec["rel"])
        if handoff is not None and handoff.send(
            relay_client,
            session_id=session_id,
            client_ref=client_ref,
            attempt_no=attempt_no,
            rel=rel,
            source=pkg_dir / rel,
        ):
            continue
        relay_client.upload_file_resumable(
            session_id=session_id,
            rel_path=rel,
            file_path=pkg_dir / rel,
            start_offset=0,
            chunk_size=chunk_size,
        )
    relay_client.complete_ingest(session_id)
    return session_id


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


#: Job statuses that mean "still going": keep polling.
_PUBLISH_RUNNING = frozenset({"sealing", "publishing", "queued", "running", "pending"})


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
    ingest = order.plan.get("ingest", {})
    layer_path = str(ingest.get("layer_path", "")).strip() or target_path
    folder = str(ingest.get("folder", "")).strip()
    recorded_layer_sha = str(ingest.get("layer_manifest_sha256", "")).strip()
    client_ref = str(ingest.get("client_ref", "")).strip()
    attempt_no = int(ingest.get("attempt_no", 1) or 1)
    job_id = order.external_ref.strip()
    if not job_id:
        if ingest.get("verified") is False:
            # Taken in by hand while the relay could not be read: compare now, before the push.
            files = order.plan.get("package", {}).get("files", [])
            problem = "现在读不到中转站里这个版本的内容"
            try:
                verified, _ = relay_has_version(lambda: relay_client, target_path, version_digest(files))
            except ValueError as exc:
                verified, problem = False, str(exc)
            if not verified:
                return store.fail_to_needs_action(
                    order_id,
                    reason_code="VERSION_NOT_VERIFIED",
                    reason_message=f"人工入库的内容还没有核对过，没有推送：{problem}",
                    actor=actor,
                    evidence={"target_path": target_path},
                )
        try:
            # The layer digest recorded at seal time must still hold: anything sealed into the
            # layer since then (another sub-version, a re-seal) needs a person to look first.
            if recorded_layer_sha:
                ver = relay_client.get_version_status(layer_path)
                now_sha = str(ver.get("manifest_sha256", "")).strip()
                if now_sha != recorded_layer_sha:
                    return store.fail_to_needs_action(
                        order_id,
                        reason_code="LAYER_MANIFEST_CHANGED",
                        reason_message="封版后类型层清单摘要已变化，放行已暂停，请核对后重新封版",
                        actor=actor,
                        evidence={
                            "layer_path": layer_path,
                            "recorded_manifest_sha256": recorded_layer_sha,
                            "current_manifest_sha256": now_sha,
                        },
                    )
            pub_resp = relay_client.seal(
                path=layer_path,
                publish=True,
                folders=[folder] if folder and layer_path != target_path else None,
                client_ref=client_ref,
                attempt_no=attempt_no,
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

        # API: the job field is "status" (older fakes said "state").
        state = str(job.get("status", job.get("state", ""))).lower()
        if state in _PUBLISH_RUNNING:
            pass
        elif state != "published" and state != "needs_action":
            # failed / blocked / sealed-after-publish / anything unknown: a person decides.
            return store.fail_to_needs_action(
                order_id,
                reason_code="PUBLISH_" + (state.upper() or "UNKNOWN_STATUS"),
                reason_message=f"发布任务 {job_id} 状态为 {state or '未知'}，需人工核对中转站",
                actor=actor,
                evidence={"job_id": job_id, "target_path": target_path, "job": job},
            )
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
