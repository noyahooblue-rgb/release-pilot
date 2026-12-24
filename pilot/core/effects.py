"""Write-ahead log for calls that change an external system (effect log).

A crash or a timeout between "the request was sent" and "the external id was stored" must never
lead to a second request. So every such call is recorded first:

    PREPARED  -> CONFIRMED   the other system answered with its id
              -> REJECTED    it certainly did nothing (refused, or the request never left)
              -> UNKNOWN     nobody can tell; only a person or a read-only lookup may resolve it
    CONFIRMED / REJECTED / UNKNOWN -> ABANDONED   a person decided to start over

``begin`` is the only way to obtain permission to send, and it refuses while an earlier attempt is
PREPARED or UNKNOWN, or while another order of the same version already holds one that was not
settled by a person: cancelling an order does not stop the build it started. A PREPARED row found by ``begin`` means its sender died or is still running;
either way sending again is not safe.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from enum import StrEnum

from pilot.core.audit import utc_now_iso
from pilot.core.db import Database

TRIGGER_BUILD = "trigger_build"

#: What an id given by another system (or typed in by a person) may look like.
EXTERNAL_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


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


class EffectElsewhereError(RuntimeError):
    """Another order of the same version did, or may have done, this action already."""

    def __init__(self, effect: Effect) -> None:
        super().__init__(f"{effect.action} was already attempted by order {effect.order_id}")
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


def builds_in_tx(conn: sqlite3.Connection, order_id: str) -> list[Effect]:
    """The latest build of each pipeline; a release of one build has the plain action only."""
    rows = conn.execute(
        "SELECT DISTINCT action FROM effects WHERE order_id = ? AND (action = ? OR action LIKE ?) "
        "ORDER BY action",
        (order_id, TRIGGER_BUILD, f"{TRIGGER_BUILD}:%"),
    ).fetchall()
    return [e for r in rows if (e := latest_in_tx(conn, order_id, str(r["action"]))) is not None]


def build_key(action: str, external_ref: str) -> str:
    """Names one build across pipelines, which may use the same numbers."""
    return external_ref if action == TRIGGER_BUILD else f"{action.removeprefix(f'{TRIGGER_BUILD}:')}:{external_ref}"


def elsewhere_in_tx(conn: sqlite3.Connection, order_id: str, action: str) -> list[Effect]:
    """Unsettled or successful attempts of other orders for the same version, newest first."""
    rows = conn.execute(
        "SELECT e.* FROM effects e JOIN orders o ON o.id = e.order_id "
        "WHERE e.action = ? AND e.order_id != ? AND e.state IN (?, ?, ?) "
        "AND o.version_name = (SELECT version_name FROM orders WHERE id = ?) ORDER BY e.id DESC",
        (
            action,
            order_id,
            EffectState.PREPARED.value,
            EffectState.UNKNOWN.value,
            EffectState.CONFIRMED.value,
            order_id,
        ),
    ).fetchall()
    return [_row(r) for r in rows]


def insert_in_tx(
    conn: sqlite3.Connection, order_id: str, action: str, state: EffectState, external_ref: str = ""
) -> Effect:
    last = latest_in_tx(conn, order_id, action)
    now = utc_now_iso()
    conn.execute(
        "INSERT INTO effects (order_id, action, attempt, state, external_ref, created_at, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (order_id, action, 1 if last is None else last.attempt + 1, state.value, external_ref, now, now),
    )
    created = latest_in_tx(conn, order_id, action)
    assert created is not None
    return created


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

        Raises EffectUncertainError while an earlier attempt is unresolved and EffectElsewhereError
        when another order of this version has one. The row is committed with synchronous=FULL
        before this returns, so it survives a power cut.
        """
        with self._db.transaction() as conn:
            last = latest_in_tx(conn, order_id, action)
            if last is not None and last.state in UNRESOLVED:
                raise EffectUncertainError(last)
            if last is not None and last.state == EffectState.CONFIRMED:
                return last
            others = elsewhere_in_tx(conn, order_id, action)
            if others:
                raise EffectElsewhereError(others[0])
            return insert_in_tx(conn, order_id, action, EffectState.PREPARED)

    def confirm(self, effect: Effect, external_ref: str) -> bool:
        """False when a person settled this attempt meanwhile: the caller must leave the order alone."""
        return self._finish(effect, EffectState.CONFIRMED, external_ref)

    def reject(self, effect: Effect) -> bool:
        return self._finish(effect, EffectState.REJECTED, None)

    def mark_unknown(self, effect: Effect) -> bool:
        return self._finish(effect, EffectState.UNKNOWN, None)

    def _finish(self, effect: Effect, state: EffectState, external_ref: str | None) -> bool:
        with self._db.transaction() as conn:
            row = conn.execute("SELECT state FROM effects WHERE id = ?", (effect.id,)).fetchone()
            if row is None or str(row["state"]) != EffectState.PREPARED.value:
                return False
            set_state_in_tx(conn, effect.id, state, external_ref)
            return True
