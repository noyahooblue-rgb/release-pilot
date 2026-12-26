"""Release order state machine, SQLite WAL persistence, and crash-safe resume (P1-02)."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

from pilot.core.audit import AuditLogger, utc_now_iso
from pilot.core.config import PilotConfig
from pilot.core.db import Database
from pilot.core.effects import (
    EXTERNAL_REF_RE,
    TRIGGER_BUILD,
    UNRESOLVED,
    Effect,
    EffectLog,
    EffectState,
    build_key,
    builds_in_tx,
    elsewhere_in_tx,
    insert_in_tx,
    latest_in_tx,
    set_state_in_tx,
)
from pilot.core.human_steps import (
    AFTER_PUBLISH,
    HUMAN_TASK,
    MANUAL_STEP,
    SENT_BACK,
    HumanTask,
    batch_key,
    is_uploaded,
    items_of,
    list_digest,
    next_tasks,
    open_tasks,
    plan_sent_back,
    result_fillers,
    review_digest,
    steps_before,
    tasks_at,
    tasks_before,
    uploaded_message,
    uploaded_paths,
)
from pilot.core.sanitize import SecretRedactor


class Stage(StrEnum):
    DRAFT = "DRAFT"
    COLLECT_PLAN = "COLLECT_PLAN"
    CHECK_MATERIALS = "CHECK_MATERIALS"
    BUILD = "BUILD"
    PACKAGE = "PACKAGE"
    INGEST = "INGEST"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    PUBLISHING = "PUBLISHING"
    PUBLISHED = "PUBLISHED"
    NEEDS_ACTION = "NEEDS_ACTION"
    CANCELLED = "CANCELLED"


TERMINAL_STAGES: frozenset[Stage] = frozenset({Stage.PUBLISHED, Stage.CANCELLED})

ACTIVE_EXECUTION_STAGES: frozenset[Stage] = frozenset(
    {
        Stage.COLLECT_PLAN,
        Stage.CHECK_MATERIALS,
        Stage.BUILD,
        Stage.PACKAGE,
        Stage.INGEST,
        Stage.PUBLISHING,
    }
)

# Legal directed state transitions.
ALLOWED_TRANSITIONS: dict[Stage, frozenset[Stage]] = {
    Stage.DRAFT: frozenset({Stage.COLLECT_PLAN, Stage.CANCELLED}),
    Stage.COLLECT_PLAN: frozenset({Stage.CHECK_MATERIALS, Stage.NEEDS_ACTION, Stage.CANCELLED}),
    Stage.CHECK_MATERIALS: frozenset({Stage.BUILD, Stage.NEEDS_ACTION, Stage.CANCELLED}),
    Stage.BUILD: frozenset({Stage.PACKAGE, Stage.NEEDS_ACTION, Stage.CANCELLED}),
    Stage.PACKAGE: frozenset({Stage.INGEST, Stage.NEEDS_ACTION, Stage.CANCELLED}),
    Stage.INGEST: frozenset({Stage.PENDING_APPROVAL, Stage.NEEDS_ACTION, Stage.CANCELLED}),
    Stage.PENDING_APPROVAL: frozenset({Stage.PUBLISHING, Stage.NEEDS_ACTION, Stage.CANCELLED}),
    Stage.PUBLISHING: frozenset({Stage.PUBLISHED, Stage.NEEDS_ACTION}),
    Stage.NEEDS_ACTION: frozenset(
        {
            Stage.COLLECT_PLAN,
            Stage.CHECK_MATERIALS,
            Stage.BUILD,
            Stage.PACKAGE,
            Stage.INGEST,
            Stage.PENDING_APPROVAL,
            Stage.PUBLISHING,
            Stage.PUBLISHED,  # only complete_by_hand, for an approved order
            Stage.CANCELLED,
        }
    ),
    Stage.PUBLISHED: frozenset(),
    Stage.CANCELLED: frozenset(),
}

PREVIOUS_STAGE: dict[Stage, Stage] = {
    Stage.CHECK_MATERIALS: Stage.COLLECT_PLAN,
    Stage.BUILD: Stage.CHECK_MATERIALS,
    Stage.PACKAGE: Stage.BUILD,
    Stage.INGEST: Stage.PACKAGE,
    Stage.PENDING_APPROVAL: Stage.INGEST,
    Stage.PUBLISHING: Stage.PENDING_APPROVAL,
}

NEXT_STAGE: dict[Stage, Stage] = {
    Stage.COLLECT_PLAN: Stage.CHECK_MATERIALS,
    Stage.CHECK_MATERIALS: Stage.BUILD,
    Stage.BUILD: Stage.PACKAGE,
    Stage.PACKAGE: Stage.INGEST,
    Stage.INGEST: Stage.PENDING_APPROVAL,
}


def _build_marks(plan: dict[str, Any], builds: list[Effect], target: Stage) -> dict[str, Any]:
    """Going back before the build: remember which build belongs to the list that may now change.

    A build of unknown outcome cannot be named, so its attempt is not taken at all. A known one may
    be taken again only while the list is still the one it was made from.
    """
    marks: dict[str, Any] = {}
    if target not in (Stage.COLLECT_PLAN, Stage.CHECK_MATERIALS):
        return marks
    for effect in builds:
        if effect.state in UNRESOLVED:  # only the program leaves one, and it knows a single pipeline
            marks["stale_build"] = effect.attempt
        elif effect.state == EffectState.CONFIRMED:
            dropped = marks.get("dropped_builds", plan.get("dropped_builds", {}))
            key = build_key(effect.action, effect.external_ref)
            marks["dropped_builds"] = {key: list_digest(plan), **dropped}
    return marks


def is_stale_build(order: Order, effect: Effect | None) -> bool:
    """Whether this attempt was started from a module list that was sent back since."""
    return effect is not None and order.plan.get("stale_build") == effect.attempt


class InvalidTransitionError(ValueError):
    """Raised when a requested stage transition is forbidden by the state machine."""


class DuplicateActiveOrderError(ValueError):
    """Raised when an active (non-terminal) order already exists for the same version_name."""


class SelfApprovalError(PermissionError):
    """The opener of an order tried to approve it (two-person rule)."""


class OrderNotFoundError(KeyError):
    """Raised when an order ID does not exist."""


@dataclass(frozen=True)
class Order:
    id: str
    version_name: str
    stage: Stage
    checkpoint: str
    external_ref: str
    failed_stage: str
    reason_code: str
    reason_message: str
    evidence: dict[str, Any]
    plan: dict[str, Any]
    step_started_at: str
    created_by: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class TransitionRecord:
    id: int
    order_id: str
    from_stage: str
    to_stage: str
    checkpoint: str
    actor: str
    reason_code: str
    evidence: dict[str, Any]
    created_at: str


class ResumeHandler(Protocol):
    """Pluggable recovery hook invoked on startup for interrupted active orders."""

    def resume_order(self, order: Order) -> tuple[Stage, str, dict[str, Any]] | None:
        """Return (next_stage, checkpoint, evidence) if recovered cleanly, or None if uncertain."""
        ...


def _row_to_order(row: sqlite3.Row) -> Order:
    return Order(
        id=str(row["id"]),
        version_name=str(row["version_name"]),
        stage=Stage(str(row["stage"])),
        checkpoint=str(row["checkpoint"]),
        external_ref=str(row["external_ref"]),
        failed_stage=str(row["failed_stage"]),
        reason_code=str(row["reason_code"]),
        reason_message=str(row["reason_message"]),
        evidence=json.loads(str(row["evidence_json"]) or "{}"),
        plan=json.loads(str(row["plan_json"]) or "{}"),
        step_started_at=str(row["step_started_at"]),
        created_by=str(row["created_by"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


#: Checkpoint of an approved order while the relay still pushes another one of the same layer.
PUSH_QUEUED = "PUSH_QUEUED"
#: Written before a push is asked for: from here on it may be on its way, whatever we hear.
PUSH_ASKING = "PUSH_ASKING"
#: Reason of an order whose waiting a person ended.
PUSH_STOPPED = "PUSH_STOPPED"


#: In the settings of a daily copy: the day it was made. The running database never has it.
RESTORED_KEY = "restored_from"


def _how_far(evidence: dict[str, Any]) -> str:
    """What is known about the push of an order that stops waiting. A push cannot be taken back."""
    pushed, missing = evidence.get("pushed") or [], evidence.get("missing") or []
    if pushed:
        return (
            f"但有版本已经推出去了，撤不回来。已推送：{'、'.join(pushed)}；没推送：{'、'.join(missing)}。"
            "请点“继续推送”把剩下的推完"
        )
    if evidence.get("asked_before"):
        return "但之前已经请中转站推过一次，可能已经推出去一部分。请点“继续推送”，或先到中转站核对，不要直接中止"
    return "这张单还没有开始推。要发就点“继续推送”，不发了就中止"


class OrderStore:
    """Transactional SQLite WAL state machine for ReleasePilot orders."""

    def __init__(
        self,
        db: Database,
        config: PilotConfig,
        redactor: SecretRedactor,
        audit: AuditLogger,
    ) -> None:
        self._db = db
        self._config = config
        self._redactor = redactor
        self._audit = audit
        self.effects = EffectLog(db)
        self.human_tasks = config.human_tasks
        self._gates: dict[str, threading.Lock] = {}

    def push_gate(self, order_id: str) -> threading.Lock:
        """Held while a push is asked for, and while a person stops the waiting: never both at once.

        One process owns the data directory (``instance_lock``), so a lock in memory is enough.
        """
        return self._gates.setdefault(order_id, threading.Lock())

    def stop_waiting(self, order_id: str, *, actor: str) -> Order:
        """A person no longer wants an approved order to wait for its turn."""
        with self.push_gate(order_id):
            with self._db.transaction() as conn:
                cur = self._order_in_tx(conn, order_id)
                if cur.stage != Stage.PUBLISHING or cur.checkpoint != PUSH_QUEUED:
                    raise InvalidTransitionError("这张单已经不在排队，刷新页面看它现在的状态")
                self._audit.record(
                    "manual_action", actor=actor, order_id=order_id, action="stop_waiting", status_code=200, conn=conn
                )
                self._transition_in_tx(
                    conn,
                    order_id,
                    Stage.NEEDS_ACTION,
                    actor=actor,
                    checkpoint="BLOCKED",
                    reason_code=PUSH_STOPPED,
                    reason_message=f"{actor} 停止了排队，{_how_far(cur.evidence)}",
                    evidence=cur.evidence,
                )
            return self.get_order(order_id)

    def mark_checkpoint(self, order_id: str, checkpoint: str) -> None:
        """Change only the checkpoint, without a line in the history: it is asked every few seconds."""
        with self._db.transaction() as conn:
            conn.execute("UPDATE orders SET checkpoint = ? WHERE id = ?", (checkpoint, order_id))

    def push_was_asked(self, order_id: str) -> bool:
        """Whether the relay took a push of this order before, or may have without our knowing."""
        return any(
            t.checkpoint in ("PUBLISH_TRIGGERED", f"RESUMED_{PUSH_ASKING}")
            or t.evidence.get("asked")
            for t in self.list_transitions(order_id)
        )

    def hold_restored(self) -> int:
        """After a start from a daily copy nothing goes on by itself: the world moved on since then.

        An order that was being pushed when the copy was made may have been cancelled afterwards.
        """
        with self._db.read() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (RESTORED_KEY,)).fetchone()
            if row is None:
                return 0
            active = [s.value for s in ACTIVE_EXECUTION_STAGES]
            found = conn.execute(
                f"SELECT id FROM orders WHERE stage IN ({','.join('?' for _ in active)})", active
            ).fetchall()
        day = str(row["value"])
        for order in found:
            self.fail_to_needs_action(
                str(order["id"]),
                reason_code="RESTORED",
                reason_message=f"数据是从 {day} 的备份恢复的，这张单那时正在进行，后来的变化这里没有。"
                "请先问开单的人，再到中转站和构建平台看它实际走到哪里，然后决定重试还是中止",
            )
        self._audit.record(
            "manual_action", actor="system", action="restored", status_code=200, detail={"day": day, "held": len(found)}
        )
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key = ?", (RESTORED_KEY,))
        return len(found)

    def finished_before(self, moment: str) -> list[Order]:
        """Orders that were published and not touched since ``moment``, oldest first."""
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE stage = ? AND updated_at < ? ORDER BY updated_at",
                (Stage.PUBLISHED.value, moment),
            ).fetchall()
        return [_row_to_order(r) for r in rows]

    def pushing_in_layer(self, order: Order) -> list[Order]:
        """Other orders of the same layer that are at their push, but not themselves waiting."""
        layer = order.plan.get("ingest", {}).get("layer_path")
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE stage = ? AND id != ? AND checkpoint NOT IN (?, ?)",
                (Stage.PUBLISHING.value, order.id, PUSH_QUEUED, PUSH_ASKING),
            ).fetchall()
        return [o for o in map(_row_to_order, rows) if layer and o.plan.get("ingest", {}).get("layer_path") == layer]

    def _clean_text(self, text: str) -> str:
        return self._redactor.redact(text, scrub_paths=True)

    def _clean_evidence(self, evidence: dict[str, Any] | None) -> str:
        clean = self._redactor.redact_all(evidence or {}, scrub_paths=True)
        return json.dumps(clean, ensure_ascii=False, sort_keys=True)

    def _clean_plan(self, plan: dict[str, Any]) -> str:
        """Paths stay: they are those of the summary, and a step reads them again."""
        return json.dumps(self._redactor.redact_all(plan), ensure_ascii=False, sort_keys=True)

    def create_order(
        self,
        *,
        version_name: str,
        actor: str,
        plan: dict[str, Any] | None = None,
    ) -> Order:
        vname = version_name.strip()
        if not vname:
            raise ValueError("version_name must not be empty")
        order_id = f"rp-{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        try:
            with self._db.transaction() as conn:
                plan = self._with_leftover_in_tx(conn, vname, plan or {})
                plan_json = json.dumps(plan, ensure_ascii=False, sort_keys=True)
                conn.execute(
                    "INSERT INTO orders "
                    "(id, version_name, stage, checkpoint, external_ref, failed_stage, "
                    "reason_code, reason_message, evidence_json, plan_json, step_started_at, "
                    "created_by, created_at, updated_at) "
                    "VALUES (?, ?, ?, '', '', '', '', '', '{}', ?, ?, ?, ?, ?)",
                    (order_id, vname, Stage.DRAFT.value, plan_json, now, actor, now, now),
                )
                conn.execute(
                    "INSERT INTO order_transitions "
                    "(order_id, from_stage, to_stage, checkpoint, actor, reason_code, evidence_json, created_at) "
                    "VALUES (?, '', ?, 'CREATED', ?, '', '{}', ?)",
                    (order_id, Stage.DRAFT.value, actor, now),
                )
                self._audit.record(
                    "order_create",
                    actor=actor,
                    order_id=order_id,
                    action="create_order",
                    status_code=201,
                    detail={"version_name": vname},
                    conn=conn,
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateActiveOrderError(
                f"active release order already exists for version {vname}"
            ) from exc
        return self.get_order(order_id)

    @staticmethod
    def _with_leftover_in_tx(conn: sqlite3.Connection, version_name: str, plan: dict[str, Any]) -> dict[str, Any]:
        """A cancelled order of this very version may have left its files in the relay, not sealed.

        They are in the way exactly like those of a rejected round, so the new order has to know them.
        """
        rows = conn.execute(
            "SELECT plan_json FROM orders WHERE version_name = ? AND stage = ?",
            (version_name, Stage.CANCELLED.value),
        ).fetchall()
        left = set(plan.get("relay_leftover", []))
        for row in rows:
            old = json.loads(str(row["plan_json"]) or "{}")
            if batch_key(old) == batch_key(plan):
                left |= {*old.get("relay_leftover", []), *uploaded_paths(old)}
        return {**plan, "relay_leftover": sorted(left)} if left else plan

    def get_order(self, order_id: str) -> Order:
        with self._db.read() as conn:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise OrderNotFoundError(order_id)
        return _row_to_order(row)

    def list_orders(self, *, limit: int = 100) -> list[Order]:
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM orders ORDER BY created_at DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [_row_to_order(r) for r in rows]

    def list_transitions(self, order_id: str) -> list[TransitionRecord]:
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM order_transitions WHERE order_id = ? ORDER BY id ASC",
                (order_id,),
            ).fetchall()
        return [
            TransitionRecord(
                id=int(r["id"]),
                order_id=str(r["order_id"]),
                from_stage=str(r["from_stage"]),
                to_stage=str(r["to_stage"]),
                checkpoint=str(r["checkpoint"]),
                actor=str(r["actor"]),
                reason_code=str(r["reason_code"]),
                evidence=json.loads(str(r["evidence_json"]) or "{}"),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    def times_reopened(self, order_id: str) -> int:
        """How often the order has left NEEDS_ACTION."""
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM order_transitions WHERE order_id = ? AND from_stage = ?",
                (order_id, Stage.NEEDS_ACTION.value),
            ).fetchone()
        return int(row[0])

    def transition(
        self,
        order_id: str,
        to_stage: Stage,
        *,
        actor: str,
        checkpoint: str = "",
        external_ref: str | None = None,
        reason_code: str = "",
        reason_message: str = "",
        evidence: dict[str, Any] | None = None,
    ) -> Order:
        with self._db.transaction() as conn:
            self._transition_in_tx(
                conn,
                order_id,
                to_stage,
                actor=actor,
                checkpoint=checkpoint,
                external_ref=external_ref,
                reason_code=reason_code,
                reason_message=reason_message,
                evidence=evidence,
            )
        return self.get_order(order_id)

    def _transition_in_tx(
        self,
        conn: sqlite3.Connection,
        order_id: str,
        to_stage: Stage,
        *,
        actor: str,
        checkpoint: str = "",
        external_ref: str | None = None,
        reason_code: str = "",
        reason_message: str = "",
        evidence: dict[str, Any] | None = None,
    ) -> None:
        now = utc_now_iso()
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise OrderNotFoundError(order_id)
        cur = _row_to_order(row)
        allowed = ALLOWED_TRANSITIONS.get(cur.stage, frozenset())
        if to_stage not in allowed:
            raise InvalidTransitionError(
                f"illegal transition {cur.stage.value} -> {to_stage.value}"
            )

        new_failed_stage = cur.stage.value if to_stage == Stage.NEEDS_ACTION else ""
        new_ext_ref = cur.external_ref if external_ref is None else external_ref
        if to_stage != cur.stage and to_stage != Stage.NEEDS_ACTION and external_ref is None:
            # Moving to a new stage clears stale external_ref unless explicitly passed.
            new_ext_ref = ""
        clean_msg = self._clean_text(reason_message)
        ev_json = self._clean_evidence(evidence)
        step_started = now if to_stage in ACTIVE_EXECUTION_STAGES else cur.step_started_at

        conn.execute(
            "UPDATE orders SET stage = ?, checkpoint = ?, external_ref = ?, "
            "failed_stage = ?, reason_code = ?, reason_message = ?, evidence_json = ?, "
            "step_started_at = ?, updated_at = ? WHERE id = ?",
            (
                to_stage.value,
                checkpoint,
                new_ext_ref,
                new_failed_stage,
                reason_code,
                clean_msg,
                ev_json,
                step_started,
                now,
                order_id,
            ),
        )
        conn.execute(
            "INSERT INTO order_transitions "
            "(order_id, from_stage, to_stage, checkpoint, actor, reason_code, evidence_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                order_id,
                cur.stage.value,
                to_stage.value,
                checkpoint,
                actor,
                reason_code,
                ev_json,
                now,
            ),
        )
        self._audit.record(
            "state_transition",
            actor=actor,
            order_id=order_id,
            action=f"{cur.stage.value}->{to_stage.value}",
            status_code=200,
            detail={
                "from": cur.stage.value,
                "to": to_stage.value,
                "checkpoint": checkpoint,
                "reason_code": reason_code,
            },
            conn=conn,
        )

    def update_plan(
        self,
        order_id: str,
        *,
        plan: dict[str, Any],
        actor: str = "system",
    ) -> Order:
        now = utc_now_iso()
        plan_json = self._clean_plan(plan)
        with self._db.transaction() as conn:
            row = conn.execute("SELECT id FROM orders WHERE id = ?", (order_id,)).fetchone()
            if row is None:
                raise OrderNotFoundError(order_id)
            conn.execute(
                "UPDATE orders SET plan_json = ?, updated_at = ? WHERE id = ?",
                (plan_json, now, order_id),
            )
            self._audit.record(
                "state_transition",
                actor=actor,
                order_id=order_id,
                action="update_plan",
                status_code=200,
                detail={"keys": sorted(plan.keys())},
                conn=conn,
            )
        return self.get_order(order_id)

    def update_checkpoint(
        self,
        order_id: str,
        *,
        checkpoint: str,
        actor: str = "system",
        external_ref: str | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> Order:
        now = utc_now_iso()
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            if row is None:
                raise OrderNotFoundError(order_id)
            cur = _row_to_order(row)
            if cur.stage in TERMINAL_STAGES or cur.stage == Stage.NEEDS_ACTION:
                raise InvalidTransitionError(
                    f"cannot update checkpoint in stage {cur.stage.value}"
                )
            new_ext = cur.external_ref if external_ref is None else external_ref
            ev_json = (
                self._clean_evidence(evidence)
                if evidence is not None
                else str(row["evidence_json"])
            )
            conn.execute(
                "UPDATE orders SET checkpoint = ?, external_ref = ?, evidence_json = ?, updated_at = ? "
                "WHERE id = ?",
                (checkpoint, new_ext, ev_json, now, order_id),
            )
            conn.execute(
                "INSERT INTO order_transitions "
                "(order_id, from_stage, to_stage, checkpoint, actor, reason_code, evidence_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, '', ?, ?)",
                (order_id, cur.stage.value, cur.stage.value, checkpoint, actor, ev_json, now),
            )
        return self.get_order(order_id)

    def fail_to_needs_action(
        self,
        order_id: str,
        *,
        reason_code: str,
        reason_message: str,
        actor: str = "system",
        evidence: dict[str, Any] | None = None,
    ) -> Order:
        if self.get_order(order_id).checkpoint in (PUSH_ASKING, f"RESUMED_{PUSH_ASKING}"):
            # Whatever went wrong, the request may have arrived; ``push_was_asked`` has to know later.
            evidence = {**(evidence or {}), "asked": True}
        return self.transition(
            order_id,
            Stage.NEEDS_ACTION,
            actor=actor,
            checkpoint="BLOCKED",
            reason_code=reason_code,
            reason_message=reason_message,
            evidence=evidence,
        )

    def attach_build(self, order_id: str, *, build_id: str, actor: str) -> Order:
        """A person found the build that belongs to this order: poll that one, trigger none.

        Allowed after a trigger with no known outcome, and to take over the build that an earlier,
        finished order of the same version started.
        """
        ref = build_id.strip()
        with self._db.transaction() as conn:
            cur = self._order_in_tx(conn, order_id)
            effect = latest_in_tx(conn, order_id, TRIGGER_BUILD)
            others = elsewhere_in_tx(conn, order_id, TRIGGER_BUILD)
            unresolved = effect is not None and effect.state in UNRESOLVED
            taking_over = bool(others) and (effect is None or effect.state != EffectState.CONFIRMED)
            if (
                cur.stage != Stage.NEEDS_ACTION
                or cur.failed_stage != Stage.BUILD.value
                or not (unresolved or taking_over)
            ):
                raise InvalidTransitionError("只有触发结果不明的构建可以回填构建编号")
            if unresolved and is_stale_build(cur, effect):
                raise InvalidTransitionError("退回之前触发的构建用的是旧清单，不能沿用，请重新构建")
            self._adopt_build_in_tx(conn, cur, ref)
            self._audit.record(
                "manual_action",
                actor=actor,
                order_id=order_id,
                target_system="build_platform",
                action="attach_build",
                status_code=200,
                detail={"build_id": ref, "taken_from": [o.order_id for o in others]},
                conn=conn,
            )
            self._transition_in_tx(
                conn,
                order_id,
                Stage.BUILD,
                actor=actor,
                checkpoint="MANUAL_ATTACH_BUILD",
                external_ref=ref,
                evidence={"manual_action": "attach_build", "actor": actor},
            )
        return self.get_order(order_id)

    @staticmethod
    def _adopt_build_in_tx(
        conn: sqlite3.Connection, order: Order, ref: str, action: str = TRIGGER_BUILD
    ) -> None:
        """Make ``ref`` this order's one confirmed build of that pipeline."""
        if not EXTERNAL_REF_RE.fullmatch(ref):
            raise ValueError("构建编号只能包含字母、数字、点、下划线和短横线，最长 128 位")
        made_from = order.plan.get("dropped_builds", {}).get(build_key(action, ref))
        if made_from is not None and made_from != list_digest(order.plan):
            raise ValueError(f"构建 {ref} 是按旧清单出的，清单改过以后不能再用，请按新清单重新构建")
        # Orders of this very version may hand the build on, however often it changed hands. A functional
        # version and the formal version made with it share one build, within their batch. Every batch copies
        # the pipelines of the one before, and a copy counts from 1 again.
        family = {order.version_name, order.plan.get("formal_version"), order.plan.get("same_build_as")}
        owners = conn.execute(
            "SELECT o.version_name, o.plan_json FROM effects e JOIN orders o ON o.id = e.order_id "
            "WHERE e.action = ? AND e.external_ref = ?",
            (action, ref),
        ).fetchall()
        mine = batch_key(order.plan)

        def is_taken(version_name: str, batch: str) -> bool:
            if version_name == order.version_name:
                return False
            if batch != mine:
                return action == TRIGGER_BUILD or not (batch and mine)
            return version_name not in family

        if any(is_taken(str(row["version_name"]), batch_key(json.loads(row["plan_json"]))) for row in owners):
            raise ValueError(f"构建编号 {ref} 已属于另一张发版单，请重新核对")
        for other in elsewhere_in_tx(conn, order.id, action):
            set_state_in_tx(conn, other.id, EffectState.ABANDONED)
        effect = latest_in_tx(conn, order.id, action)
        stale = is_stale_build(order, effect)
        if effect is not None and effect.state in UNRESOLVED and not stale:
            set_state_in_tx(conn, effect.id, EffectState.CONFIRMED, ref)
            return
        if effect is not None and (stale or effect.state == EffectState.CONFIRMED):
            if effect.external_ref == ref:
                return
            set_state_in_tx(conn, effect.id, EffectState.ABANDONED)
        insert_in_tx(conn, order.id, action, EffectState.CONFIRMED, ref)

    # ---- work done by people -----------------------------------------------------------

    def stop_for_person(self, order: Order) -> Order | None:
        """Before a step runs: wait if a person has to do something first, or the step itself."""
        waiting = self.waiting_tasks(order.plan, order.stage.value)
        if waiting:
            return self.fail_to_needs_action(
                order.id,
                reason_code=HUMAN_TASK,
                reason_message=f"请先完成“{waiting[0].name}”，然后在这里记录结果",
                evidence={"task": waiting[0].id},
            )
        # A build or job that already started is followed to its end, whoever started it.
        if self._by_hand(order.plan, order.stage.value) and not order.external_ref:
            return self.fail_to_needs_action(
                order.id,
                reason_code=MANUAL_STEP,
                reason_message="这一步设为人工完成，做完后在这里回填结果",
            )
        return None

    def waiting_tasks(self, plan: dict[str, Any], step: str) -> list[HumanTask]:
        if step == AFTER_PUBLISH:
            return open_tasks(self.human_tasks, plan, step)
        return tasks_at(self.human_tasks, plan, step, by_hand=self._by_hand(plan, step))

    def _by_hand(self, plan: dict[str, Any], step: str) -> bool:
        """The program can drive one pipeline; the builds of several sub-versions come from people."""
        return step in self._config.manual_steps or (step == Stage.BUILD.value and bool(plan.get("sub_versions")))

    def complete_by_hand(
        self,
        seen: Order,
        step: Stage,
        *,
        actor: str,
        plan: dict[str, Any],
        evidence: dict[str, Any],
        build_id: str = "",
        builds: dict[str, str] | None = None,
    ) -> Order:
        """Store a checked result from a person and move on, in one transaction.

        ``seen`` is the order that the result was checked against. Checking takes time (a big file,
        another system), and a result must not land on content that changed meanwhile.
        ``builds`` (effect action -> build id) replaces ``build_id`` when there are several pipelines.
        """
        order_id = seen.id
        with self._db.transaction() as conn:
            cur = self._order_in_tx(conn, order_id)
            if cur.stage != Stage.NEEDS_ACTION or cur.failed_stage != step.value:
                raise InvalidTransitionError("发版单已经不在这一步，请刷新页面")
            if cur != seen:
                raise InvalidTransitionError("核对期间发版单有变化，请刷新页面后重新提交")
            if step == Stage.PUBLISHING and not cur.plan.get("approval", {}).get("approved_by"):
                raise InvalidTransitionError("这张单还没有放行，不能标为已发布")
            if step == Stage.BUILD:
                for action, ref in (builds or {TRIGGER_BUILD: build_id}).items():
                    self._adopt_build_in_tx(conn, cur, ref, action)
            self._save_plan_in_tx(conn, order_id, {**cur.plan, **plan})
            self._audit.record(
                "manual_action",
                actor=actor,
                order_id=order_id,
                action="complete_by_hand",
                status_code=200,
                detail={"step": step.value, **evidence},
                conn=conn,
            )
            self._transition_in_tx(
                conn,
                order_id,
                NEXT_STAGE.get(step, Stage.PUBLISHED),
                actor=actor,
                checkpoint="SEALED_AWAITING_APPROVAL" if step == Stage.INGEST else "DONE_BY_HAND",
                external_ref=cur.external_ref if step == Stage.PUBLISHING else build_id or None,
                evidence={**evidence, "filled_by": actor},
            )
        return self.get_order(order_id)

    def send_back(self, order_id: str, step: str, *, actor: str) -> Order:
        """Return a waiting order to an earlier step and stop there, so that a person can correct it.

        Nothing runs by itself afterwards. Later results and confirmations are void. Going back past
        the build gives up that build, because it was made from the old module list.
        """
        with self._db.transaction() as conn:
            cur = self._order_in_tx(conn, order_id)
            at = cur.failed_stage if cur.stage == Stage.NEEDS_ACTION else cur.stage.value
            waiting = cur.stage in (Stage.NEEDS_ACTION, Stage.PENDING_APPROVAL)
            if not waiting or step not in steps_before(at):
                raise InvalidTransitionError("现在不能退回到这一步，请刷新页面")
            builds = builds_in_tx(conn, order_id)
            kept = [b.external_ref for b in builds if b.state == EffectState.CONFIRMED]
            dropped = ""
            if step in (Stage.COLLECT_PLAN.value, Stage.CHECK_MATERIALS.value):
                self._abandon_in_tx(conn, builds)
                kept, dropped = [], "、".join(kept)
            plan = {**plan_sent_back(self.human_tasks, cur.plan, step), **_build_marks(cur.plan, builds, Stage(step))}
            self._save_plan_in_tx(conn, order_id, plan)
            self._audit.record(
                "manual_action",
                actor=actor,
                order_id=order_id,
                action="send_back",
                status_code=200,
                detail={"from": at, "to": step, "dropped_build": dropped},
                conn=conn,
            )
            by_hand = self._by_hand(cur.plan, step)
            advice = "可以重试，让程序再做一遍；也可以改成人工完成"
            if step == Stage.BUILD.value and kept:
                advice = f"现在用的是构建 {'、'.join(kept)}；要换一次构建，点“重新构建”"
            by_hand_message = "已退回到这一步，请改正后重新提交"
            if step == Stage.BUILD.value and cur.plan.get("build", {}).get("filled_by"):
                by_hand_message += (
                    "。没有变的产物可以选“沿用上次的”，不用重新上传"
                    if cur.plan["build"].get("parts")
                    else "。上次交的产物不再保留，没改的也要重新上传"
                )
            moves: list[tuple[Stage, str, str]] = [
                (Stage(step), "", ""),
                (
                    Stage.NEEDS_ACTION,
                    MANUAL_STEP if by_hand else SENT_BACK,
                    by_hand_message
                    if by_hand
                    else f"已退回到这一步。{advice}",
                ),
            ]
            if cur.stage == Stage.PENDING_APPROVAL:
                moves.insert(0, (Stage.NEEDS_ACTION, "", ""))
            for to_stage, code, message in moves:
                self._transition_in_tx(
                    conn,
                    order_id,
                    to_stage,
                    actor=actor,
                    checkpoint="SENT_BACK",
                    external_ref="",
                    reason_code=code,
                    reason_message=message,
                    evidence={"from": at},
                )
        return self.get_order(order_id)

    @staticmethod
    def _abandon_in_tx(conn: sqlite3.Connection, builds: list[Effect]) -> None:
        """Give up the known builds. One of unknown outcome stays: only "rebuild" settles that."""
        for build in builds:
            if build.state == EffectState.CONFIRMED:
                set_state_in_tx(conn, build.id, EffectState.ABANDONED)

    def check_file_name(self, order: Order, name: str, *, actor: str) -> None:
        """Whether ``actor`` may hand over a file of this name now.

        Nobody can replace a file that somebody else handed over: who gave a file to the order
        decides who may approve it.
        """
        if order.stage != Stage.NEEDS_ACTION:
            raise InvalidTransitionError("只有等待人工处理的发版单可以上传文件")
        entry = json.dumps({name: ""}, ensure_ascii=False)
        if self._redactor.redact(entry, scrub_paths=True) != entry:
            raise ValueError("文件名里像是有密码或路径，请改名后再传")
        for known, info in order.plan.get("files", {}).items():
            # Windows keeps "A.zip" and "a.zip" in one file.
            if known.casefold() == name.casefold() and (known != name or info["by"] != actor):
                raise ValueError(f"{info['by']} 已经传过 {known}，请改个文件名再传")

    def record_file(
        self, order_id: str, name: str, *, actor: str, size: int, place: Callable[[], None]
    ) -> None:
        """Register a handed-over file; ``place`` gives it its final name inside the transaction."""
        with self._db.transaction() as conn:
            cur = self._order_in_tx(conn, order_id)
            self.check_file_name(cur, name, actor=actor)
            files = {**cur.plan.get("files", {}), name: {"by": actor, "size": size}}
            self._save_plan_in_tx(conn, order_id, {**cur.plan, "files": files})
            self._audit.record(
                "manual_action",
                actor=actor,
                order_id=order_id,
                action="hand_over_file",
                status_code=201,
                detail={"file": name, "size": size},
                conn=conn,
            )
            place()

    def finish_task(
        self, order_id: str, task_id: str, *, actor: str, result: str, seen_round: int | None = None
    ) -> Order:
        """Record a human task; the order goes on once the last one before its step is done.

        ``seen_round``: how often the order had been sent back when the person opened the page.
        """
        note = self._clean_text(result.strip())
        if len(note) > 500:
            raise ValueError("请填写结果，最多 500 字")
        with self._db.transaction() as conn:
            cur = self._order_in_tx(conn, order_id)
            task = self._open_task(cur, task_id, seen_round)
            at_step = cur.stage == Stage.NEEDS_ACTION
            items = items_of(task, cur.plan)
            ticked = cur.plan.get("task_items", {}).get(task_id, {})
            left = [i for i in items if i not in ticked]
            if left:
                raise ValueError(f"还有 {len(left)} 个任务没有核对：{'、'.join(left)}")
            if items:
                note = "；".join([*(f"{i}：{ticked[i]['who']}" for i in items), *filter(None, [note])])
            if not note:
                raise ValueError("请填写结果，最多 500 字")
            done = {"by": actor, "at": utc_now_iso(), "result": note}
            tasks = {**cur.plan.get("tasks", {}), task_id: done}
            plan = {**cur.plan, "tasks": tasks}
            self._save_plan_in_tx(conn, order_id, plan)
            self._audit.record(
                "manual_action",
                actor=actor,
                order_id=order_id,
                action="finish_task",
                status_code=200,
                detail={"task": task_id, "result": note},
                conn=conn,
            )
            left_here = self.waiting_tasks(plan, cur.failed_stage) if at_step else []
            if left_here and is_uploaded(plan):
                # Nothing for the program to do yet, and people record these checks one right after the other.
                conn.execute(
                    "UPDATE orders SET reason_message = ?, evidence_json = ?, updated_at = ? WHERE id = ?",
                    (
                        uploaded_message(left_here[0]),
                        self._clean_evidence({**cur.evidence, "task": left_here[0].id}),
                        utc_now_iso(),
                        order_id,
                    ),
                )
            elif at_step:
                self._transition_in_tx(
                    conn,
                    order_id,
                    Stage(cur.failed_stage),
                    actor=actor,
                    checkpoint="TASK_DONE",
                    external_ref=cur.external_ref,
                    evidence={"task": task_id, "actor": actor},
                )
        return self.get_order(order_id)

    def _open_task(self, cur: Order, task_id: str, seen_round: int | None) -> HumanTask:
        """The task, if a person may record it now, for the content that they had in front of them."""
        if seen_round is not None and seen_round != int(cur.plan.get("sent_back", 0)):
            raise InvalidTransitionError("你打开页面后这张单退回过，包已经换了，请刷新页面重新核对")
        at_step = cur.stage == Stage.NEEDS_ACTION and cur.reason_code == HUMAN_TASK
        if not at_step and cur.stage != Stage.PUBLISHED:
            raise InvalidTransitionError("现在没有等待人工完成的事项，请刷新页面")
        waiting = self.waiting_tasks(cur.plan, cur.failed_stage if at_step else AFTER_PUBLISH)
        task = next((t for t in next_tasks(waiting) if t.id == task_id), None)
        if task is None:
            raise InvalidTransitionError("这个事项已经记录过，或还没轮到，请刷新页面")
        return task

    def tick_item(self, order_id: str, task_id: str, item: str, *, actor: str, who: str, seen_round: int) -> Order:
        """Record who checked one item of a task; an empty ``who`` takes the record back."""
        name = self._clean_text(who.strip())
        if len(name) > 100:
            raise ValueError("核对人最多 100 字")
        with self._db.transaction() as conn:
            cur = self._order_in_tx(conn, order_id)
            if item not in items_of(self._open_task(cur, task_id, seen_round), cur.plan):
                raise InvalidTransitionError("这张单里没有这个任务，请刷新页面")
            every = cur.plan.get("task_items", {})
            ticked = {k: v for k, v in every.get(task_id, {}).items() if k != item}
            if name:
                ticked[item] = {"who": name, "by": actor, "at": utc_now_iso()}
            self._save_plan_in_tx(conn, order_id, {**cur.plan, "task_items": {**every, task_id: ticked}})
            self._audit.record(
                "manual_action",
                actor=actor,
                order_id=order_id,
                action="tick_item" if name else "untick_item",
                status_code=200,
                detail={"task": task_id, "item": item, "who": name},
                conn=conn,
            )
        return self.get_order(order_id)

    def _save_plan_in_tx(self, conn: sqlite3.Connection, order_id: str, plan: dict[str, Any]) -> None:
        conn.execute(
            "UPDATE orders SET plan_json = ?, updated_at = ? WHERE id = ?",
            (self._clean_plan(plan), utc_now_iso(), order_id),
        )

    def record_unused_build(self, order_id: str, *, build_id: str, attempt: int) -> None:
        self._audit.record(
            "external_call",
            actor="system",
            order_id=order_id,
            target_system="build_platform",
            action="build_started_but_unused",
            status_code=200,
            detail={"build_id": build_id, "attempt": attempt},
        )

    @staticmethod
    def _order_in_tx(conn: sqlite3.Connection, order_id: str) -> Order:
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise OrderNotFoundError(order_id)
        return _row_to_order(row)

    def manual_action(
        self,
        order_id: str,
        *,
        action: str,
        actor: str,
        confirm: bool = False,
        seen_attempt: int | None = None,
    ) -> Order:
        """A person's decision about a stopped order; checked and applied in one transaction.

        ``seen_attempt`` is the build attempt the person was looking at. A page opened before
        somebody else built again must not start yet another build.
        """
        with self._db.transaction() as conn:
            self._manual_action_in_tx(
                conn, order_id, action=action, actor=actor, confirm=confirm, seen_attempt=seen_attempt
            )
        return self.get_order(order_id)

    def _manual_action_in_tx(
        self,
        conn: sqlite3.Connection,
        order_id: str,
        *,
        action: str,
        actor: str,
        confirm: bool,
        seen_attempt: int | None,
    ) -> None:
        cur = self._order_in_tx(conn, order_id)
        if cur.stage != Stage.NEEDS_ACTION:
            raise InvalidTransitionError(
                f"manual action '{action}' requires stage NEEDS_ACTION, got {cur.stage.value}"
            )
        failed = Stage(cur.failed_stage) if cur.failed_stage else Stage.COLLECT_PLAN
        keep_ref: str | None = None
        if action == "retry":
            # Back to the same stage with the same external reference: a build or job that was
            # already started must be resumed, never started a second time.
            target = failed
            keep_ref = cur.external_ref
        elif action == "rebuild":
            if not confirm:
                raise ValueError("rebuild requires explicit confirm=True")
            if failed != Stage.BUILD:
                raise InvalidTransitionError("rebuild is only possible for a failed BUILD stage")
            target = Stage.BUILD
            keep_ref = ""  # forget the old build id on purpose; the audit record says so
        elif action == "rollback":
            if failed == Stage.PUBLISHING:
                raise InvalidTransitionError("已经开始推送，不能退回")
            if failed not in PREVIOUS_STAGE:
                raise InvalidTransitionError(f"cannot rollback from stage {failed.value}")
            target = PREVIOUS_STAGE[failed]
        elif action == "cancel":
            target = Stage.CANCELLED
        elif action == "skip":
            if failed.value not in self._config.skippable_stages:
                raise InvalidTransitionError(
                    f"stage {failed.value} is not configured as skippable"
                )
            if failed not in NEXT_STAGE:
                raise InvalidTransitionError(f"stage {failed.value} has no skippable next stage")
            target = NEXT_STAGE[failed]
        else:
            raise ValueError(f"unknown manual action: {action}")

        effect = latest_in_tx(conn, order_id, TRIGGER_BUILD)
        builds = builds_in_tx(conn, order_id)
        known = [b.external_ref for b in builds if b.state == EffectState.CONFIRMED]
        if action == "rebuild":
            attempt = effect.attempt if effect is not None else 0
            if seen_attempt is not None and seen_attempt != attempt:
                raise InvalidTransitionError("这张单在你打开页面后又构建过，请刷新页面再决定")
            for build in builds:
                set_state_in_tx(conn, build.id, EffectState.ABANDONED)
            for other in elsewhere_in_tx(conn, order_id, TRIGGER_BUILD):
                set_state_in_tx(conn, other.id, EffectState.ABANDONED)
        elif (
            action == "rollback"
            and failed in {Stage.BUILD, Stage.CHECK_MATERIALS, Stage.PACKAGE}
            and known
        ):
            # Going back past BUILD means a new build. An unknown outcome is left as it is: only
            # "rebuild" settles that.
            if not confirm:
                raise ValueError(
                    f"退回后会重新触发一次构建（现有构建 {'、'.join(known)}），需要确认（confirm=true）"
                )
            self._abandon_in_tx(conn, builds)

        if action == "rollback":
            plan = {**cur.plan, **_build_marks(cur.plan, builds, target)}
            if plan.get("package"):
                # The relay answers a repeated attempt with the finished session of the old content.
                plan["relay_attempt_no"] = int(plan.get("relay_attempt_no", 1) or 1) + 1
                plan["relay_leftover"] = sorted({*plan.get("relay_leftover", []), *uploaded_paths(plan)})
                if is_uploaded(plan):
                    plan = {k: v for k, v in plan.items() if k != "ingest"}
            if plan.get("tasks"):
                # What people confirmed for the later steps was about content that may now change.
                keep = tasks_before(self.human_tasks, target.value)
                plan["tasks"] = {k: v for k, v in plan["tasks"].items() if k in keep}
            if plan != cur.plan:
                self._save_plan_in_tx(conn, order_id, plan)

        self._audit.record(
            "manual_action",
            actor=actor,
            order_id=order_id,
            action=action,
            status_code=200,
            detail={
                "failed_stage": failed.value,
                "target_stage": target.value,
                **({"dropped_external_ref": cur.external_ref} if action == "rebuild" else {}),
            },
            conn=conn,
        )
        self._transition_in_tx(
            conn,
            order_id,
            target,
            actor=actor,
            checkpoint=f"MANUAL_{action.upper()}",
            external_ref=keep_ref,
            reason_code="",
            reason_message="",
            evidence={"manual_action": action, "actor": actor},
        )

    # ---- RB3: approval and execution lease ---------------------------------------------

    TWO_PERSON_KEY = "approval.two_person_required"

    def two_person_required(self) -> bool:
        """Two-person approval switch; ON unless a system administrator turned it off."""
        with self._db.read() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (self.TWO_PERSON_KEY,)).fetchone()
        return row is None or str(row["value"]) != "0"

    def set_two_person_required(self, enabled: bool, *, actor: str, reason: str = "") -> bool:
        """Change the switch (the caller has checked the admin role); audited in the same transaction."""
        now = utc_now_iso()
        with self._db.transaction() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (self.TWO_PERSON_KEY,)).fetchone()
            before = row is None or str(row["value"]) != "0"
            conn.execute(
                "INSERT INTO settings (key, value, updated_by, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_by = excluded.updated_by, updated_at = excluded.updated_at",
                (self.TWO_PERSON_KEY, "1" if enabled else "0", actor, now),
            )
            self._audit.record(
                "settings_change",
                actor=actor,
                action="two_person_approval_on" if enabled else "two_person_approval_off",
                status_code=200,
                detail={"before": before, "after": enabled, "reason": self._clean_text(reason)},
                conn=conn,
            )
        return enabled

    def approve(
        self,
        order_id: str,
        *,
        approver: str,
        confirm_version_name: str,
        reason: str = "",
        seen: str = "",
    ) -> Order:
        """PENDING_APPROVAL -> PUBLISHING in ONE transaction (compare-and-set).

        Refuses: another stage (a second click while PUBLISHING, or a NEEDS_ACTION order);
        a mismatched confirmation name; content other than what the approver saw (``seen`` is the
        page's review_digest, required once an order was sent back); and, while the two-person switch is on, the person who
        opened the order. With the switch off the opener may approve, but only with a reason;
        the reason and "self_approved" go into plan.approval and the audit record.
        The switch is read inside the same transaction as the stage change.
        """
        now = utc_now_iso()
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            if row is None:
                raise OrderNotFoundError(order_id)
            cur = _row_to_order(row)
            if cur.stage != Stage.PENDING_APPROVAL:
                raise InvalidTransitionError(
                    f"只有待放行的发版单可以放行，当前阶段 {cur.stage.value}"
                )
            if confirm_version_name.strip() != cur.version_name:
                raise ValueError("确认版本号与当前发版单不一致")
            if (seen or cur.plan.get("sent_back")) and seen != review_digest(cur.plan):
                raise InvalidTransitionError("你打开页面后内容有变化，请刷新页面重新核对再放行")
            filled = approver in result_fillers(cur.plan)
            self_approved = approver == cur.created_by or filled
            clean_reason = self._clean_text(reason.strip())
            if self_approved:
                sw = conn.execute(
                    "SELECT value FROM settings WHERE key = ?", (self.TWO_PERSON_KEY,)
                ).fetchone()
                if sw is None or str(sw["value"]) != "0":
                    raise SelfApprovalError(
                        "放行人不能是上传、回填构建产物或回填入库结果的人（双人放行已开启）"
                        if filled
                        else "放行人不能是开单人（双人放行已开启）"
                    )
                if not clean_reason:
                    raise ValueError("双人放行已关闭：开单人或回填结果的人自己放行，必须填写原因")
                if len(clean_reason) > 500:
                    raise ValueError("原因不能超过 500 字")
            plan = dict(cur.plan)
            plan["approval"] = {
                "approved_by": approver,
                "approved_at": now,
                "self_approved": self_approved,
                **({"reason": clean_reason} if self_approved else {}),
            }
            ev = {"approved_by": approver, "self_approved": self_approved}
            conn.execute(
                "UPDATE orders SET stage = ?, checkpoint = 'APPROVED', external_ref = '', "
                "failed_stage = '', reason_code = '', reason_message = '', evidence_json = ?, "
                "plan_json = ?, step_started_at = ?, updated_at = ? WHERE id = ? AND stage = ?",
                (
                    Stage.PUBLISHING.value,
                    self._clean_evidence(ev),
                    json.dumps(plan, ensure_ascii=False, sort_keys=True),
                    now,
                    now,
                    order_id,
                    Stage.PENDING_APPROVAL.value,
                ),
            )
            conn.execute(
                "INSERT INTO order_transitions "
                "(order_id, from_stage, to_stage, checkpoint, actor, reason_code, evidence_json, created_at) "
                "VALUES (?, ?, ?, 'APPROVED', ?, '', ?, ?)",
                (
                    order_id,
                    Stage.PENDING_APPROVAL.value,
                    Stage.PUBLISHING.value,
                    approver,
                    self._clean_evidence(ev),
                    now,
                ),
            )
            self._audit.record(
                "manual_action",
                actor=approver,
                order_id=order_id,
                target_system="version_relay",
                action="approve",
                status_code=200,
                detail={
                    "version_name": cur.version_name,
                    "created_by": cur.created_by,
                    "self_approved": self_approved,
                    **({"reason": clean_reason} if self_approved else {}),
                },
                conn=conn,
            )
        return self.get_order(order_id)

    def try_lease(self, order_id: str, *, owner: str, seconds: int) -> bool:
        """Take the execution lease if it is free, expired, or already ours (CAS)."""
        now = datetime.now(UTC)
        until = (now + timedelta(seconds=max(1, seconds))).isoformat()
        with self._db.transaction(durable=False) as conn:
            cur = conn.execute(
                "UPDATE orders SET lease_owner = ?, lease_until = ? WHERE id = ? AND "
                "(lease_owner = '' OR lease_owner = ? OR lease_until < ?)",
                (owner, until, order_id, owner, now.isoformat()),
            )
            return cur.rowcount == 1

    def release_lease(self, order_id: str, *, owner: str) -> None:
        with self._db.transaction(durable=False) as conn:
            conn.execute(
                "UPDATE orders SET lease_owner = '', lease_until = '' WHERE id = ? AND lease_owner = ?",
                (order_id, owner),
            )

    def clear_all_leases(self, *, owner_prefix: str) -> None:
        """Startup: leases held by an earlier run of this host are void (its threads are gone)."""
        with self._db.transaction(durable=False) as conn:
            conn.execute(
                "UPDATE orders SET lease_owner = '', lease_until = '' WHERE lease_owner LIKE ?",
                (owner_prefix.replace("%", "") + "%",),
            )

    def list_runnable(self) -> list[Order]:
        """Active-stage orders an executor may pick up (no lease held, or lease expired)."""
        now = datetime.now(UTC).isoformat()
        placeholders = ",".join("?" for _ in ACTIVE_EXECUTION_STAGES)
        with self._db.read() as conn:
            rows = conn.execute(
                f"SELECT * FROM orders WHERE stage IN ({placeholders}) "
                "AND (lease_owner = '' OR lease_until < ?) ORDER BY created_at ASC",
                (*(s.value for s in ACTIVE_EXECUTION_STAGES), now),
            ).fetchall()
        return [_row_to_order(r) for r in rows]

    def check_timeouts(self, *, now: datetime | None = None) -> list[Order]:
        """Transition any active execution order exceeding its configured step timeout."""
        ref_now = now or datetime.now(UTC)
        timed_out: list[Order] = []
        with self._db.read() as conn:
            placeholders = ",".join("?" for _ in ACTIVE_EXECUTION_STAGES)
            rows = conn.execute(
                f"SELECT * FROM orders WHERE stage IN ({placeholders})",
                tuple(s.value for s in ACTIVE_EXECUTION_STAGES),
            ).fetchall()
        for row in rows:
            order = _row_to_order(row)
            if not order.step_started_at:
                continue
            started = datetime.fromisoformat(order.step_started_at)
            limit_sec = self._config.timeout_for(order.stage.value)
            elapsed = (ref_now - started).total_seconds()
            if elapsed > limit_sec:
                updated = self.fail_to_needs_action(
                    order.id,
                    reason_code="STEP_TIMEOUT",
                    reason_message=f"步骤 {order.stage.value} 执行超时（已耗时 {int(elapsed)} 秒，上限 {limit_sec} 秒）",
                    actor="system",
                    evidence={
                        "stage": order.stage.value,
                        "elapsed_seconds": int(elapsed),
                        "timeout_seconds": limit_sec,
                    },
                )
                timed_out.append(updated)
        return timed_out

    def resume_incomplete_orders(
        self,
        handler: ResumeHandler | None = None,
    ) -> list[Order]:
        """Scan interrupted active orders on startup and resume safely or flag RESUME_UNCERTAIN."""
        resumed: list[Order] = []
        with self._db.read() as conn:
            placeholders = ",".join("?" for _ in ACTIVE_EXECUTION_STAGES)
            rows = conn.execute(
                f"SELECT * FROM orders WHERE stage IN ({placeholders}) ORDER BY created_at ASC",
                tuple(s.value for s in ACTIVE_EXECUTION_STAGES),
            ).fetchall()

        for row in rows:
            order = _row_to_order(row)
            outcome = handler.resume_order(order) if handler is not None else None
            if outcome is not None:
                next_stage, next_cp, ev = outcome
                if next_stage == order.stage:
                    updated = self.update_checkpoint(
                        order.id,
                        checkpoint=next_cp,
                        actor="system",
                        evidence=ev,
                    )
                else:
                    updated = self.transition(
                        order.id,
                        next_stage,
                        actor="system",
                        checkpoint=next_cp,
                        evidence=ev,
                    )
                resumed.append(updated)
            else:
                updated = self.fail_to_needs_action(
                    order.id,
                    reason_code="RESUME_UNCERTAIN",
                    reason_message="服务重启后无法自动确认中断步骤状态，请人工核对后重试或退回",
                    actor="system",
                    evidence={
                        "interrupted_stage": order.stage.value,
                        "last_checkpoint": order.checkpoint,
                        "external_ref": order.external_ref,
                    },
                )
                resumed.append(updated)
        return resumed
