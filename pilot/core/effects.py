"""Write-ahead log for calls that change an external system (effect log).

A crash or a timeout between "the request was sent" and "the external id was stored" must never
lead to a second request. So every such call is recorded first:

    PREPARED  -> CONFIRMED   the other system answered with its id
              -> REJECTED    it certainly did nothing (refused, or the request never left)
              -> UNKNOWN     nobody can tell; only a person or a read-only lookup may resolve it
    CONFIRMED / REJECTED / UNKNOWN -> ABANDONED   a person decided to start over

``begin`` is the only way to obtain permission to send, and it refuses while an earlier attempt is
PREPARED or UNKNOWN. A PREPARED row found by ``begin`` means its sender died or is still running;
either way sending again is not safe.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from enum import StrEnum

from pilot.core.audit import utc_now_iso
from pilot.core.db import Database

TRIGGER_BUILD = "trigger_build"


class EffectState(StrEnum):
    PREPARED = "PREPARED"
    CONFIRMED = "CONFIRMED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    ABANDONED = "ABANDONED"


UNRESOLVED: frozenset[EffectState] = frozenset({EffectState.PREPARED, EffectState.UNKNOWN})


@dataclass(frozen=True)
class Effect:
    id: int
    order_id: str
    action: str
    attempt: int
    state: EffectState
    external_ref: str
    created_at: str


class EffectUncertainError(RuntimeError):
    """An earlier attempt has no known outcome, so the action must not be sent again."""

    def __init__(self, effect: Effect) -> None:
        super().__init__(f"{effect.action} attempt {effect.attempt} has no known outcome")
        self.effect = effect


def _row(row: sqlite3.Row) -> Effect:
    return Effect(
        id=int(row["id"]),
        order_id=str(row["order_id"]),
        action=str(row["action"]),
        attempt=int(row["attempt"]),
        state=EffectState(str(row["state"])),
        external_ref=str(row["external_ref"]),
        created_at=str(row["created_at"]),
    )


def latest_in_tx(conn: sqlite3.Connection, order_id: str, action: str) -> Effect | None:
    row = conn.execute(
        "SELECT * FROM effects WHERE order_id = ? AND action = ? ORDER BY attempt DESC LIMIT 1",
        (order_id, action),
    ).fetchone()
    return None if row is None else _row(row)


def set_state_in_tx(
    conn: sqlite3.Connection, effect_id: int, state: EffectState, external_ref: str | None = None
) -> None:
    conn.execute(
        "UPDATE effects SET state = ?, external_ref = COALESCE(?, external_ref), updated_at = ? "
        "WHERE id = ?",
        (state.value, external_ref, utc_now_iso(), effect_id),
    )


class EffectLog:
    def __init__(self, db: Database) -> None:
        self._db = db

    def latest(self, order_id: str, action: str) -> Effect | None:
        with self._db.read() as conn:
            return latest_in_tx(conn, order_id, action)

    def begin(self, order_id: str, action: str) -> Effect:
        """Return a fresh PREPARED effect (send now) or the CONFIRMED one (reuse its id).

        Raises EffectUncertainError while an earlier attempt is unresolved. The row is committed
        with synchronous=FULL before this returns, so it survives a power cut.
        """
        now = utc_now_iso()
        with self._db.transaction() as conn:
            last = latest_in_tx(conn, order_id, action)
            if last is not None and last.state in UNRESOLVED:
                raise EffectUncertainError(last)
            if last is not None and last.state == EffectState.CONFIRMED:
                return last
            attempt = 1 if last is None else last.attempt + 1
            conn.execute(
                "INSERT INTO effects (order_id, action, attempt, state, external_ref, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, '', ?, ?)",
                (order_id, action, attempt, EffectState.PREPARED.value, now, now),
            )
            created = latest_in_tx(conn, order_id, action)
        assert created is not None
        return created

    def confirm(self, effect: Effect, external_ref: str) -> None:
        self._finish(effect, EffectState.CONFIRMED, external_ref)

    def reject(self, effect: Effect) -> None:
        self._finish(effect, EffectState.REJECTED, None)

    def mark_unknown(self, effect: Effect) -> None:
        self._finish(effect, EffectState.UNKNOWN, None)

    def _finish(self, effect: Effect, state: EffectState, external_ref: str | None) -> None:
        with self._db.transaction() as conn:
            set_state_in_tx(conn, effect.id, state, external_ref)
