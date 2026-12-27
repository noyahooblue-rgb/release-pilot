"""Structured, redacted audit logging persisted in SQLite WAL (P1-03)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pilot.core.db import Database
from pilot.core.sanitize import SecretRedactor

AUDIT_EVENT_TYPES = frozenset(
    {
        "login",
        "order_create",
        "state_transition",
        "manual_action",
        "credential_change",
        "external_call",
        "settings_change",
        "helper",
    }
)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class AuditEvent:
    id: int
    event_type: str
    actor: str
    order_id: str
    target_system: str
    action: str
    status_code: int
    duration_ms: int
    detail: dict[str, Any]
    created_at: str


class AuditLogger:
    """Append-only audit trail with mandatory R4 secret redaction."""

    def __init__(self, db: Database, redactor: SecretRedactor) -> None:
        self._db = db
        self._redactor = redactor

    def _sanitize_detail(self, detail: dict[str, Any] | None) -> str:
        clean = self._redactor.redact_all(detail or {}, scrub_paths=True)
        return json.dumps(clean, ensure_ascii=False, sort_keys=True)

    def record(
        self,
        event_type: str,
        *,
        actor: str,
        order_id: str = "",
        target_system: str = "",
        action: str = "",
        status_code: int = 0,
        duration_ms: int = 0,
        detail: dict[str, Any] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        if event_type not in AUDIT_EVENT_TYPES:
            raise ValueError(f"unsupported audit event_type: {event_type}")
        detail_json = self._sanitize_detail(detail)
        created_at = utc_now_iso()
        params = (
            event_type,
            actor,
            order_id,
            target_system,
            action,
            int(status_code),
            int(duration_ms),
            detail_json,
            created_at,
        )
        sql = (
            "INSERT INTO audit_events "
            "(event_type, actor, order_id, target_system, action, status_code, duration_ms, detail_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        if conn is not None:
            conn.execute(sql, params)
            return
        # A standalone audit line is not state: NORMAL sync is enough.
        with self._db.transaction(durable=False) as tx:
            tx.execute(sql, params)

    def query(
        self,
        *,
        order_id: str = "",
        actor: str = "",
        event_type: str = "",
        limit: int = 200,
    ) -> list[AuditEvent]:
        clauses: list[str] = []
        args: list[Any] = []
        if order_id:
            clauses.append("order_id = ?")
            args.append(order_id)
        if actor:
            clauses.append("actor = ?")
            args.append(actor)
        if event_type:
            clauses.append("event_type = ?")
            args.append(event_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT id, event_type, actor, order_id, target_system, action, "
            f"status_code, duration_ms, detail_json, created_at "
            f"FROM audit_events {where} ORDER BY id DESC LIMIT ?"
        )
        args.append(max(1, min(limit, 1000)))
        with self._db.read() as conn:
            rows = conn.execute(sql, tuple(args)).fetchall()
        events: list[AuditEvent] = []
        for r in rows:
            parsed: dict[str, Any] = json.loads(str(r["detail_json"]) or "{}")
            events.append(
                AuditEvent(
                    id=int(r["id"]),
                    event_type=str(r["event_type"]),
                    actor=str(r["actor"]),
                    order_id=str(r["order_id"]),
                    target_system=str(r["target_system"]),
                    action=str(r["action"]),
                    status_code=int(r["status_code"]),
                    duration_ms=int(r["duration_ms"]),
                    detail=parsed,
                    created_at=str(r["created_at"]),
                )
            )
        return events
