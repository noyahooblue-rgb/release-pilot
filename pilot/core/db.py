"""SQLite WAL database initialization and transaction helper."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    version_name TEXT NOT NULL,
    stage TEXT NOT NULL,
    checkpoint TEXT NOT NULL DEFAULT '',
    external_ref TEXT NOT NULL DEFAULT '',
    failed_stage TEXT NOT NULL DEFAULT '',
    reason_code TEXT NOT NULL DEFAULT '',
    reason_message TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    plan_json TEXT NOT NULL DEFAULT '{}',
    step_started_at TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_active_version
ON orders(version_name)
WHERE stage NOT IN ('PUBLISHED', 'CANCELLED');

CREATE TABLE IF NOT EXISTS order_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    from_stage TEXT NOT NULL,
    to_stage TEXT NOT NULL,
    checkpoint TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL,
    reason_code TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY(order_id) REFERENCES orders(id)
);

CREATE INDEX IF NOT EXISTS idx_transitions_order_id ON order_transitions(order_id);

CREATE TABLE IF NOT EXISTS effects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    action TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    state TEXT NOT NULL,
    external_ref TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(order_id, action, attempt),
    FOREIGN KEY(order_id) REFERENCES orders(id)
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL DEFAULT '',
    judge_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    choice TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    reason_code TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    case_key TEXT NOT NULL DEFAULT '',
    input_text TEXT NOT NULL DEFAULT '',
    model_choice TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    model_key TEXT NOT NULL DEFAULT '',
    served_model TEXT NOT NULL DEFAULT '',
    quotes_json TEXT NOT NULL DEFAULT '[]',
    calls_json TEXT NOT NULL DEFAULT '[]',
    human_choice TEXT NOT NULL DEFAULT '',
    human_actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    answered_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_decisions_order ON decisions(order_id);
CREATE INDEX IF NOT EXISTS idx_decisions_score ON decisions(judge_id, model_key);

CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK(role IN ('operator', 'approver', 'admin')),
    password_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    role TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    csrf_hash TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(username) REFERENCES users(username)
);

CREATE TABLE IF NOT EXISTS login_failures (
    username TEXT NOT NULL,
    source TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    first_failed_at TEXT NOT NULL,
    locked_until TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (username, source)
);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL,
    order_id TEXT NOT NULL DEFAULT '',
    target_system TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    status_code INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS helpers (
    username TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    seen_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS helper_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    username TEXT NOT NULL,
    order_id TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}',
    message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    deadline TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_helper_jobs_open ON helper_jobs(username)
WHERE state IN ('QUEUED', 'RUNNING');

CREATE TABLE IF NOT EXISTS helper_flows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    step TEXT NOT NULL,
    text TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    columns_json TEXT NOT NULL,
    recorded_by TEXT NOT NULL,
    adopted_by TEXT NOT NULL,
    adopted_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_order_id ON audit_events(order_id);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_events(actor);
CREATE INDEX IF NOT EXISTS idx_audit_event_type ON audit_events(event_type);
"""


class Database:
    """SQLite WAL store with one persistent connection per thread.

    Opening a connection costs more than most queries it runs, so each thread keeps its own
    (sqlite3 connections must not be shared between threads). Durability is chosen per
    transaction: state transitions and anything carrying an ``external_ref`` commit with
    ``synchronous=FULL`` (a power cut must not lose the build id and re-trigger a build);
    reads and standalone audit lines use ``NORMAL``.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._all_lock = threading.Lock()
        self._all: list[sqlite3.Connection] = []
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        """A new, unshared connection (schema setup, tools). Prefer read()/transaction()."""
        conn = sqlite3.connect(
            str(self.db_path), timeout=10.0, isolation_level=None, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _thread_conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = self.connect()
            self._local.conn = conn
            with self._all_lock:
                self._all.append(conn)
        return conn

    def _init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA_SQL)
            # Databases created before RB2a have a sessions table without the CSRF column.
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(sessions)")}
            if "csrf_hash" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN csrf_hash TEXT NOT NULL DEFAULT ''")
            # RB3: execution lease (one running step per order, across processes and restarts).
            ocols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(orders)")}
            if "lease_owner" not in ocols:
                conn.execute("ALTER TABLE orders ADD COLUMN lease_owner TEXT NOT NULL DEFAULT ''")
            if "lease_until" not in ocols:
                conn.execute("ALTER TABLE orders ADD COLUMN lease_until TEXT NOT NULL DEFAULT ''")
        finally:
            conn.close()

    @contextmanager
    def transaction(self, durable: bool = True) -> Iterator[sqlite3.Connection]:
        conn = self._thread_conn()
        if conn.in_transaction:
            # With one connection per thread a nested BEGIN cannot work; before RB2b it opened a
            # second connection and waited on its own lock until busy_timeout.
            raise RuntimeError("nested transaction on the same thread; pass conn= instead")
        conn.execute("PRAGMA synchronous=FULL;" if durable else "PRAGMA synchronous=NORMAL;")
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            if durable:
                conn.execute("PRAGMA synchronous=NORMAL;")

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        yield self._thread_conn()

    def close(self) -> None:
        """Close every connection this object opened (shutdown, tests)."""
        with self._all_lock:
            conns, self._all = self._all, []
        for conn in conns:
            with suppress(sqlite3.Error):
                conn.close()
        self._local = threading.local()
