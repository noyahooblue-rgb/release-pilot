"""Step P1-10: Ingest into VersionRelay, seal (publish=false), and approver-only 2nd-confirm publish."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import httpx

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
from pilot.core.human_steps import (
    BEFORE_SEAL,
    HUMAN_TASK,
    open_tasks,
    uploaded_message,
    uploaded_paths,
)
from pilot.core.state_machine import PUSH_ASKING, PUSH_QUEUED, Order, OrderStore, Stage
from pilot.steps.formal_version import refuse_outdated
from pilot.steps.handoff import HandoffSender
from pilot.steps.manual_results import UPLOADED, NotSealedError, relay_has_version, version_digest
from pilot.steps.sub_versions import package_parts

#: The relay refuses to write into a sealed version (the second one is the offline fake's).
_SEALED_CODES = frozenset({"version_sealed", "ALREADY_SEALED"})

#: The relay's 409 while the layer is being pushed for other versions than ours.
_LAYER_BUSY = "publishing"

RELAY_UNREACHABLE = "RELAY_UNREACHABLE"


class _StopError(Exception):
    """The step cannot go on; carries what the order shows to the person."""

    def __init__(self, reason_code: str, message: str, evidence: dict[str, Any]) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.evidence = evidence


def _relay_failure(exc: VersionRelayError, other: str = "") -> tuple[str, int]:
    """(reason code, HTTP status) for an answer of the relay that a person has to look at."""
    match exc:
        case RelayAuthError():
            return "RELAY_AUTH_FAILED", 401
        case RelayForbiddenError():
            return "RELAY_FORBIDDEN", 403
        case _ if other:
            return other, exc.status_code
        case RelayConflictError():
            return exc.code or "RELAY_CONFLICT", 409
        case RelayChecksumError():
            return "HASH_MISMATCH", 422
        case RelayConcurrencyError():
            return "RELAY_CONCURRENCY_LIMIT", 429
    return "RELAY_ERROR", exc.status_code


def _unreachable(exc: httpx.HTTPError) -> str:
    what = "中转站太久没有回应" if isinstance(exc, httpx.TimeoutException) else "连不上中转站"
    return f"{what}，可能没有启动、正在重启或网络不通。请先确认中转站的页面能打开，再点重试，会从断开的地方接着做"


def _by_digest(part: dict[str, Any]) -> bool:
    """Whether the relay can tell the digest of this version: only below a type layer (4 levels)."""
    return bool(part.get("layer_path")) and part["layer_path"] != part["target_path"]


def _checked(relay: VersionRelayClient, part: dict[str, Any], reason_code: str) -> dict[str, Any]:
    """The relay's ``folder`` of one version whose sealed content is exactly what was packaged."""
    try:
        checked, answer = relay_has_version(lambda: relay, part["target_path"], version_digest(part["files"]), explain=True)
        problem = "" if checked else "现在读不到中转站里这个版本的内容"
    except NotSealedError as exc:
        problem = str(exc)
        if reason_code.startswith("VERSION_"):  # it was sealed before the approval
            reason_code = "VERSION_NOT_SEALED"
            problem = "它所在的目录现在没有封版，可能有别的单正在入库。等那张单封版后点重试"
    except ValueError as exc:
        problem = str(exc)
    if problem:
        raise _StopError(reason_code, f"{part['folder']}：{problem}", {"target_path": part["target_path"]})
    folder: dict[str, Any] = answer["folder"]
    return folder


def _folder(relay: VersionRelayClient, path: str) -> dict[str, Any] | None:
    """What the relay has under this name, or None."""
    try:
        folder = relay.get_version_status(path).get("folder")
    except RelayNotFoundError:
        return None
    return folder if isinstance(folder, dict) else None


def _is_unsealed(relay: VersionRelayClient, path: str) -> bool:
    """The relay has this version, and it can still be changed."""
    folder = _folder(relay, path)
    return folder is not None and not folder.get("digest")


def _same_on_windows(paths: Iterable[str]) -> set[str]:
    return {path.casefold() for path in paths}


def _refuse_leftovers(relay: VersionRelayClient, parts: list[dict[str, Any]], leftover: list[str]) -> None:
    """After going back, the files of the rejected round (``leftover``) are still in the relay, not sealed.

    The relay refuses a changed file but keeps one that the new package no longer has, and sealing
    would take it in. This platform never removes anything there, so a person has to.
    """
    known = _same_on_windows(leftover)
    old = [p for p in parts if p["target_path"].casefold() in known and _is_unsealed(relay, p["target_path"])]
    if old:
        names = "、".join(str(part["folder"]) for part in old)
        raise _StopError(
            "RELAY_OLD_CONTENT",
            f"中转站里还是上一次的 {names}，还没有封版。"
            f"请中转站的系统管理员先在页面上删掉{'这个版本目录' if len(old) == 1 else f'这 {len(old)} 个版本目录'}，再点重试",
            {"target_path": [part["target_path"] for part in old]},
        )


def _refuse_sealing_others(
    store: OrderStore, relay: VersionRelayClient, order: Order, layer_path: str
) -> None:
    """Sealing covers the whole layer: it would also seal what another order has not had checked.

    Paths of ``order`` itself are its own by now, also when a cancelled order of this version was there first.
    """
    own = _same_on_windows(uploaded_paths(order.plan))
    others = [o for o in store.list_orders(limit=1000) if o.id != order.id]
    # What a cancelled order left there belongs to the order that was opened for the version since.
    taken_on = _same_on_windows(p for o in others if o.stage != Stage.CANCELLED for p in uploaded_paths(o.plan))
    for other in others:
        gone = other.stage == Stage.CANCELLED
        paths = set(other.plan.get("relay_leftover", []))
        if gone or open_tasks(store.human_tasks, other.plan, BEFORE_SEAL):
            paths |= set(uploaded_paths(other.plan))
        for path in sorted(paths):
            if path.casefold() in own or (gone and path.casefold() in taken_on):
                continue
            if path.rpartition("/")[0].casefold() == layer_path.casefold() and _is_unsealed(relay, path):
                raise _StopError(
                    "LAYER_BEING_CHECKED",
                    f"同一个目录里的 {path.rpartition('/')[2]} "
                    + ("是已经中止的单留下的" if gone else "还没有验证通过")
                    + "，现在封版会把它一起封掉。"
                    + ("" if gone else "等它验证完再点重试；它已经不要了，就")
                    + "请中转站的系统管理员先删掉"
                    + ("，再点重试" if gone else ""),
                    {"order_id": other.id, "target_path": path},
                )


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
    """Ingest every packaged version and seal the layer with publish=False ONLY -> PENDING_APPROVAL.

    Safe to run again: a version that the relay took in already is not sent twice, and one that is
    sealed already counts as done if its content is exactly what was packaged.
    """
    order = store.get_order(order_id)
    if order.stage != Stage.INGEST:
        raise ValueError(f"expected order in INGEST, got {order.stage.value}")

    pkg = order.plan.get("package", {})
    parts = package_parts(pkg)
    needed = ("target_path", "order_rel_dir", "files", "manifest_sha256")
    if not parts or not all(part.get(key) for part in parts for key in needed):
        return store.fail_to_needs_action(
            order_id,
            reason_code="MISSING_PACKAGE",
            reason_message="缺少组包结果或清单摘要，请先完成组包步骤",
            actor=actor,
            evidence={"stage": Stage.INGEST.value},
        )

    target_path = str(pkg["target_path"])
    layer_path = str(pkg.get("layer_path", "")).strip() or target_path
    manifest_sha = str(pkg["manifest_sha256"])
    attempt_no = max(1, int(order.plan.get("relay_attempt_no", 1) or 1))
    client_ref = order.id
    idempotency_key = ""
    handoff = HandoffSender(root=handoff_dir) if handoff_dir is not None else None
    session_ids: list[str] = []

    try:
        # API 1.1 compatibility (GET /api/v1/status). An older relay without it answers 404:
        # then the legacy token-bound idempotency key is used instead of client_ref/attempt_no.
        try:
            st = relay_client.get_relay_status()
            major = str(st.get("api_version", "")).split(".", 1)[0]
            if major != "1":
                raise _StopError(
                    "RELAY_INCOMPATIBLE",
                    f"中转站接口版本 {st.get('api_version', '')} 与本平台（1.x）不兼容",
                    {"relay_version": str(st.get("version", ""))},
                )
        except RelayNotFoundError:
            client_ref = ""
        if order.plan.get("relay_leftover"):
            _refuse_leftovers(relay_client, parts, order.plan["relay_leftover"])
            # A name that is free now only gets what this round sends. A sealed one stays marked:
            # an administrator may open it again, with the old files still in it.
            plan = dict(store.get_order(order_id).plan)
            free = _same_on_windows(
                p["target_path"] for p in parts if _folder(relay_client, p["target_path"]) is None
            )
            plan["relay_leftover"] = [p for p in plan["relay_leftover"] if p.casefold() not in free]
            store.update_plan(order_id, plan=plan, actor=actor)

        with relay_client.ingest_slot():
            for part in parts:
                for round_no in range(2):
                    if not client_ref:
                        idempotency_key = f"{order.id}:{part['manifest_sha256'][:16]}"
                    try:
                        session_ids.append(
                            _ingest_once(
                                store,
                                order_id,
                                relay_client,
                                actor=actor,
                                target_path=part["target_path"],
                                files_spec=part["files"],
                                pkg_dir=(work_root / part["order_rel_dir"]).resolve(),
                                chunk_size=chunk_size,
                                client_ref=client_ref,
                                attempt_no=attempt_no,
                                idempotency_key=idempotency_key,
                                handoff=handoff,
                                may_be_gone=_by_digest(part),
                            )
                        )
                        break
                    except RelayNotFoundError as exc:
                        # Sessions do not survive a relay restart, and one whose files were removed is of
                        # no use: rebuild once with attempt_no + 1.
                        if not client_ref or round_no == 1 or exc.code != "session_not_found":
                            raise
                        attempt_no += 1
                        plan = dict(store.get_order(order_id).plan)
                        plan["relay_attempt_no"] = attempt_no
                        store.update_plan(order_id, plan=plan, actor=actor)
                    except RelayConflictError as exc:
                        # Sealed before we were interrupted. Anything but our own content stops here.
                        if exc.code not in _SEALED_CODES or not _by_digest(part):
                            raise
                        _checked(relay_client, part, exc.code)
                        break

            waiting = open_tasks(store.human_tasks, order.plan, BEFORE_SEAL)
            if waiting:
                plan = dict(store.get_order(order_id).plan)
                plan["ingest"] = {"uploaded": True, "target_path": target_path, "layer_path": layer_path}
                store.update_plan(order_id, plan=plan, actor=actor)
                return store.fail_to_needs_action(
                    order_id,
                    reason_code=HUMAN_TASK,
                    reason_message=uploaded_message(waiting[0]),
                    actor=actor,
                    evidence={"task": waiting[0].id, "target_path": target_path},
                )
            _refuse_sealing_others(store, relay_client, order, layer_path)
            try:
                refuse_outdated(store, order)
            except ValueError as exc:
                raise _StopError("BUILD_NOT_SHARED", str(exc), {}) from exc

            # Hard rule: INGEST never calls publish=True. The whole type layer is sealed once.
            sealed = relay_client.seal(
                path=layer_path,
                publish=False,
                client_ref=client_ref,
                attempt_no=attempt_no,
            )
        seal_status = str(sealed.get("status", "")).lower()
        if _by_digest(parts[0]):
            # Not the status: a layer sealed earlier answers with that of its last push.
            for part in parts:
                _checked(relay_client, part, "SEAL_NOT_CONFIRMED")
        elif not (seal_status == "sealed" or sealed.get("sealed") is True):
            raise _StopError(
                "SEAL_NOT_CONFIRMED",
                f"中转站封版未确认（状态 {seal_status or '未知'}），已暂停等待人工核对",
                {"layer_path": layer_path, "seal_status": seal_status},
            )
        layer_sha = str(sealed.get("manifest_sha256", "")).strip()
        layer_files = int(sealed.get("file_count", 0) or 0)

    except _StopError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code=exc.reason_code,
            reason_message=str(exc),
            actor=actor,
            evidence=exc.evidence,
        )
    except VersionRelayError as exc:
        reason_code, status = _relay_failure(exc)
        return store.fail_to_needs_action(
            order_id,
            reason_code=reason_code,
            reason_message=str(exc),
            actor=actor,
            evidence={"status_code": status, "code": exc.code},
        )
    except httpx.HTTPError as exc:
        return store.fail_to_needs_action(
            order_id,
            reason_code=RELAY_UNREACHABLE,
            reason_message=_unreachable(exc),
            actor=actor,
            evidence={"error_type": type(exc).__name__},
        )

    session_id = session_ids[-1] if session_ids else ""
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
                "versions": [part["target_path"] for part in parts],
                "session_id": "、".join(session_ids),
                "attempt_no": attempt_no,
                "local_manifest_sha256": manifest_sha,
                "layer_manifest_sha256": layer_sha,
                "publish": False,
                **({"handoff": handoff.evidence()} if handoff is not None else {}),
            },
        )

    updated_plan = dict(store.get_order(order_id).plan)
    updated_plan["ingest"] = {
        "session_id": session_id,
        "client_ref": client_ref,
        "attempt_no": attempt_no,
        "idempotency_key": idempotency_key,
        "target_path": target_path,
        "layer_path": layer_path,
        "manifest_sha256": manifest_sha,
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
    may_be_gone: bool,
) -> str:
    """Open (or replay) the session, send every file, complete. Returns the session id.

    ``may_be_gone``: the relay can tell whether it still has this version. An administrator may have
    removed the directory since, while its session still says that everything arrived.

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
    if created.get("status") == "ingested":  # taken in by an earlier run; the relay closed this session
        if client_ref and may_be_gone and _folder(relay_client, target_path) is None:
            raise RelayNotFoundError(
                "上传过的版本目录已经不在中转站里", status_code=404, code="session_not_found"
            )
        return session_id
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
    refuse_outdated(store, order)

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


#: A push takes minutes; the relay may be away for a moment (each wait is twice the one before).
_POLL_FAILURES = 5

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
    stopping: Callable[[], bool] = lambda: False,
) -> Order:
    """PUBLISHING stage body (RB3): run by the executor after a person approved.

    It never decides approval itself: the order must already be in PUBLISHING, which only the
    /approve route (role + name confirmation + second person) or approve_and_publish reaches.

    An order is published when the relay says so for each of its versions, with the content that was
    packaged. A finished job alone proves nothing: while the layer is being pushed the relay answers
    with that job, whoever started it. A stored job is polled first; another push is requested only
    for versions that are still missing, after somebody else's job or when a person retries.

    ``stopping``: whether the service is about to stop. Then no push is begun and nothing is waited
    for; the order stays in PUBLISHING and goes on at the next start.
    """
    order = store.get_order(order_id)
    if order.stage != Stage.PUBLISHING:
        raise ValueError(f"expected order in PUBLISHING, got {order.stage.value}")
    try:
        evidence = _publish(
            store,
            order,
            relay_client,
            actor=actor,
            poll_interval_sec=poll_interval_sec,
            deadline=monotonic_fn() + max(0.0, timeout_sec),
            sleep_fn=sleep_fn,
            monotonic_fn=monotonic_fn,
            stopping=stopping,
        )
    except _LeaveError:
        return store.get_order(order_id)
    except _StopError as exc:
        return _stop(store, order_id, actor, exc.reason_code, str(exc), exc.evidence)
    except VersionRelayError as exc:
        code, status = _relay_failure(exc, exc.code or "PUBLISH_TRIGGER_FAILED")
        return _stop(store, order_id, actor, code, str(exc), {"status_code": status, "code": exc.code})
    except httpx.HTTPError as exc:
        return _stop(store, order_id, actor, RELAY_UNREACHABLE, _unreachable(exc), {"error_type": type(exc).__name__})
    with store.push_gate(order_id):
        if not _still_pushing(store, order_id):
            return store.get_order(order_id)
        return store.transition(
            order_id,
            Stage.PUBLISHED,
            actor=actor,
            checkpoint="PUBLISHED",
            external_ref=evidence["job_id"],
            evidence={
                **evidence,
                "approved_by": str(order.plan.get("approval", {}).get("approved_by", actor)),
            },
        )


class _LeaveError(Exception):
    """Leave the order as it is: a person stopped its waiting, or the service is stopping."""


def _still_pushing(store: OrderStore, order_id: str) -> bool:
    """Whether the order is still ours; a person may have taken it out of the queue. Ask under the gate."""
    return store.get_order(order_id).stage == Stage.PUBLISHING


def _stop(
    store: OrderStore, order_id: str, actor: str, code: str, message: str, evidence: dict[str, Any]
) -> Order:
    with store.push_gate(order_id):
        if not _still_pushing(store, order_id):
            return store.get_order(order_id)
        return store.fail_to_needs_action(
            order_id, reason_code=code, reason_message=message, actor=actor, evidence=evidence
        )


def _missing(relay: VersionRelayClient, order: Order, parts: list[dict[str, Any]]) -> tuple[list[str], bool]:
    """(versions not pushed yet, whether the relay can tell). Stops when any content has changed."""
    ingest = order.plan.get("ingest", {})
    if not _by_digest(parts[0]):
        # A version that is its own layer (offline demo): compare what was recorded at seal time.
        recorded = str(ingest.get("layer_manifest_sha256", "")).strip()
        now_sha = str(relay.get_version_status(parts[0]["target_path"]).get("manifest_sha256", "")).strip()
        if recorded and now_sha != recorded:
            raise _StopError(
                "VERSION_DIGEST_CHANGED",
                "封版后中转站里的内容变了，没有推送，请核对",
                {"target_path": parts[0]["target_path"]},
            )
        return [parts[0]["folder"]], False
    # Taken in by hand while the relay could not be read: this is the first comparison.
    code = "VERSION_NOT_VERIFIED" if ingest.get("verified") is False else "VERSION_DIGEST_CHANGED"
    states = {part["folder"]: _checked(relay, part, code) for part in parts}
    told = all("status_key" in folder for folder in states.values())
    return [name for name, folder in states.items() if folder.get("status_key") != UPLOADED], told


def _publish(
    store: OrderStore,
    order: Order,
    relay: VersionRelayClient,
    *,
    actor: str,
    poll_interval_sec: float,
    deadline: float,
    sleep_fn: Callable[[float], None],
    monotonic_fn: Callable[[], float],
    stopping: Callable[[], bool],
) -> dict[str, Any]:
    """Push what is missing and wait; returns the evidence once every version is there."""
    ingest = order.plan.get("ingest", {})
    target_path = str(ingest.get("target_path", "")).strip()
    # Without a package there is nothing to compare with; only a version without a layer may go on.
    parts = package_parts(order.plan.get("package", {})) or [{**ingest, "folder": "", "files": []}]
    if not target_path:
        raise _StopError(
            "MISSING_SEALED_PATH",
            "发版单缺少已封版目标路径，无法发布",
            {"stage": Stage.PUBLISHING.value},
        )
    layer_path = str(ingest.get("layer_path", "")).strip() or target_path
    ours = [str(part.get("folder", "")) for part in parts]
    job_id = order.external_ref.strip()
    ask_again = "MANUAL_RETRY" in order.checkpoint
    queued_at: float | None = None
    # When the whole machine starts, the relay may take longer than we do.
    resumed = order.checkpoint.startswith("RESUMED_")
    lost = 0  # answers of the relay missed in a row while nobody is waiting at the page

    def progress(missing: list[str]) -> str:
        if len(ours) == 1:
            return ""
        pushed = [name for name in ours if name not in missing]
        return f"。已推送：{'、'.join(pushed) or '无'}；没推送：{'、'.join(missing) or '无'}"

    while True:
        if stopping():
            raise _LeaveError
        try:
            missing, told = _missing(relay, order, parts)
        except (VersionRelayError, httpx.TransportError) as exc:
            lost += 1
            if not (queued_at is not None or resumed) or not _is_passing(exc) or lost >= _POLL_FAILURES:
                raise
            sleep_fn(poll_interval_sec * 2**lost)
            continue
        if not missing:
            return {"job_id": job_id, "target_path": target_path, "versions": ours}

        if not job_id:
            if len(missing) == len(ours):  # nothing is out yet
                try:
                    refuse_outdated(store, order)
                except ValueError as exc:
                    raise _StopError(
                        "BUILD_NOT_SHARED", f"还没有推送。{exc}。已经放行的单退不回去，请中止它，再重新开单", {}
                    ) from exc
            try:
                with store.push_gate(order.id):
                    if stopping() or not _still_pushing(store, order.id):
                        raise _LeaveError
                    job_id = _ask_under_gate(
                        store, relay, order.id, actor, layer_path, missing if _by_digest(parts[0]) else [],
                        {
                            "layer_path": layer_path,
                            "target_path": target_path,
                            "pushed": [name for name in ours if name not in missing],
                            "missing": missing,
                        },
                    )
            except (httpx.ConnectError, httpx.ConnectTimeout):  # nothing was asked for
                lost += 1
                if not (queued_at is not None or resumed) or lost >= _POLL_FAILURES:
                    raise
                sleep_fn(poll_interval_sec * 2**lost)
                continue
            except RelayConflictError as exc:
                if exc.code != _LAYER_BUSY:
                    raise
                # The relay pushes one order of a layer at a time: queue behind the other one.
                now = monotonic_fn()
                if now >= deadline:
                    begun = len(missing) < len(ours) or store.push_was_asked(order.id)
                    state = "还没有轮到这张单" if begun else "这张单还没有开始推"
                    raise _StopError(
                        "PUBLISH_WAITING",
                        f"同一个目录里别的版本还在推送，{state}。点重试继续等{progress(missing)}",
                        {"layer_path": layer_path},
                    ) from exc
                queued_at = now if queued_at is None else queued_at
                lost = 0
                sleep_fn(poll_interval_sec)
                continue
            if queued_at is not None:  # our own push gets its full time
                deadline += monotonic_fn() - queued_at
                queued_at = None

        failures = 0
        while True:
            if stopping():
                raise _LeaveError
            try:
                job = relay.get_job_status(job_id)
            except (VersionRelayError, httpx.TransportError) as exc:
                if isinstance(exc, RelayNotFoundError) and ask_again:
                    job, state = {}, "forgotten"
                    break
                failures += 1
                if _is_passing(exc) and failures < _POLL_FAILURES and monotonic_fn() < deadline:
                    sleep_fn(poll_interval_sec * 2**failures)
                    continue
                text = _unreachable(exc) if isinstance(exc, httpx.HTTPError) else str(exc)
                raise _StopError("PUBLISH_POLL_FAILED", text, {"job_id": job_id}) from exc
            failures = 0
            state = str(job.get("status", job.get("state", ""))).lower()  # older fakes said "state"
            if state not in _PUBLISH_RUNNING:
                break
            ask_again = False  # the job goes on: that is what the person is waiting for
            if monotonic_fn() >= deadline:
                raise _StopError(
                    "PUBLISH_TIMEOUT",
                    f"发布任务 {job_id} 还没有结束，点重试继续等{progress(missing)}",
                    {"job_id": job_id, "last_state": state},
                )
            sleep_fn(poll_interval_sec)

        evidence = {"job_id": job_id, "target_path": target_path, "job": job}
        # The versions named by the job; a job of the whole layer names none.
        info = job.get("jfrog")
        named = {str(name) for name in info.get("folders") or []} if isinstance(info, dict) else set(ours)
        if state == "published" and not told and set(ours) <= named:
            return {"job_id": job_id, "target_path": target_path, "versions": ours}
        missing, told = _missing(relay, order, parts)
        if not missing:
            continue
        # Somebody else's push, an earlier one of only some of our versions, or a person asked for
        # another one: ours is still to be made.
        others = not named or not named <= set(ours) or (state == "published" and not set(missing) <= named)
        if (others or ask_again) and monotonic_fn() < deadline:
            ask_again = False
            sleep_fn(poll_interval_sec)
            last, job_id = job_id, ""
            store.update_checkpoint(
                order.id,
                checkpoint="PUSH_AGAIN",
                actor=actor,
                external_ref="",
                evidence={"finished_job": last, "state": state, "missing": missing},
            )
            continue
        if state == "published":
            raise _StopError(
                "PUBLISH_NOT_CONFIRMED",
                f"发布任务 {job_id} 已结束，但中转站没有显示全部推送完成，请到中转站核对{progress(missing)}",
                evidence,
            )
        if state == "needs_action":
            # The real relay puts a sentence for people into reason_code.
            code = str(job.get("reason_code") or "")
            text = str(job.get("reason_message") or ("" if code.isascii() else code))
            raise _StopError(
                code if code and code.isascii() else "PUBLISH_NEEDS_ACTION",
                (text or "远端发布前检失败，需人工处理") + progress(missing),
                evidence,
            )
        # failed / blocked / sealed-after-publish / anything unknown: a person decides.
        raise _StopError(
            "PUBLISH_" + (state.upper() or "UNKNOWN_STATUS"),
            f"发布任务 {job_id} 状态为 {state or '未知'}，需人工核对中转站{progress(missing)}",
            evidence,
        )


def _is_passing(exc: VersionRelayError | httpx.TransportError) -> bool:
    """Whether asking again may help: the relay is away or fails inside, it did not say no."""
    return isinstance(exc, httpx.TransportError) or exc.status_code >= 500


def _ask_under_gate(
    store: OrderStore,
    relay: VersionRelayClient,
    order_id: str,
    actor: str,
    layer_path: str,
    folders: list[str],
    facts: dict[str, Any],
) -> str:
    """Ask for the push and write down what came of it, all under the gate; returns the job.

    The checkpoint says "asking" before the request leaves. Only a plain no, or no connection at all,
    turns that back. After anything else (no answer, a stop in between) nobody may say "not begun".
    """
    before = store.get_order(order_id)
    store.mark_checkpoint(order_id, PUSH_ASKING)
    try:
        job_id = _request_push(relay, before.plan.get("ingest", {}), layer_path, folders)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        store.mark_checkpoint(order_id, before.checkpoint)
        raise
    except RelayConflictError as exc:
        if exc.code == _LAYER_BUSY:
            same = before.checkpoint == PUSH_QUEUED and before.evidence.get("missing") == facts["missing"]
            if same:
                store.mark_checkpoint(order_id, PUSH_QUEUED)
            else:  # one line in the history, not one for each look
                known = {**facts, "asked_before": store.push_was_asked(order_id)}
                store.update_checkpoint(order_id, checkpoint=PUSH_QUEUED, actor=actor, evidence=known)
        else:
            store.mark_checkpoint(order_id, before.checkpoint)
        raise
    except VersionRelayError:  # a plain no; without a clear answer it is a _StopError
        store.mark_checkpoint(order_id, before.checkpoint)
        raise
    store.update_checkpoint(
        order_id, checkpoint="PUBLISH_TRIGGERED", actor=actor, external_ref=job_id, evidence={"job_id": job_id, **facts}
    )
    return job_id


def _request_push(relay: VersionRelayClient, ingest: dict[str, Any], layer_path: str, folders: list[str]) -> str:
    try:
        answer = relay.seal(
            path=layer_path,
            publish=True,
            folders=folders or None,
            client_ref=str(ingest.get("client_ref", "")).strip(),
            attempt_no=int(ingest.get("attempt_no", 1) or 1),
        )
    except (httpx.ConnectError, httpx.ConnectTimeout):  # nothing was asked for
        raise
    except httpx.HTTPError as exc:
        raise _StopError(
            RELAY_UNREACHABLE,
            "已经请中转站推送，但没有收到回答，它可能已经开始推了。请先点重试确认结果，不要直接中止",
            {"error_type": type(exc).__name__, "asked": True},
        ) from exc
    except VersionRelayError as exc:
        if exc.status_code < 500:
            raise
        code, status = _relay_failure(exc, exc.code or "PUBLISH_TRIGGER_FAILED")
        raise _StopError(code, str(exc), {"status_code": status, "code": exc.code, "asked": True}) from exc
    job_id = str(answer.get("job_id", "")).strip()
    if not job_id:
        raise _StopError("PUBLISH_TRIGGER_FAILED", "中转站未返回发布任务号", {"layer_path": layer_path})
    return job_id
