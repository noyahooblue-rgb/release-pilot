"""Atlas acceptance tests for RB2a/RB2b/RB3 (PR #12/#13/#15), written against the PR criteria.

Existing suites already cover most of RB2a/RB2b (tests/test_rb2a_auth.py,
tests/test_rb2b_vault_db.py); this file adds only the uncovered / emphasised items there and
the RB3 eight criteria end to end: real app + FakeCluster, double approval, lease CAS across
processes, hard-kill restart during BUILD and during PUBLISHING, credential failures without
plaintext leakage, artifact hash mismatch, and step-exception redaction.

Restart-during-publish note: the fake relay finishes a publish job instantly, so the child
process used for that one test wraps get_job_status with a sleep to hold the publish poll open
long enough to kill the process after seal(publish=true) was sent and the job id persisted.
Everything else (seal, job, resume, poll) is the real code path against the real fake.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import pilot.core.credentials as credmod
from e2e.scenarios import DEMO_RELAY_TOKEN
from fakes.code_repo import VALID_DEMO_TOKEN
from fakes.launcher import FakeCluster
from pilot.__main__ import main
from pilot.adapters.build_platform import (
    BuildChecksumError,
    BuildLabelConfig,
    BuildPlatformClient,
)
from pilot.core.audit import AuditLogger
from pilot.core.config import PilotConfig
from pilot.core.credentials import CredentialStore, FernetFileBackend, current_account
from pilot.core.db import Database
from pilot.core.executor import StepExecutor
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import Order, OrderStore, Stage
from pilot.web.app import CSRF_COOKIE_NAME, CSRF_HEADER_NAME, SESSION_COOKIE_NAME, create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
SYSTEMS = ("asset_platform", "code_repo", "build_platform", "version_relay")
ENTRIES = [
    {
        "module": "demo-core",
        "repo": "demo-org/demo-core",
        "branch": "release/b44",
        "commit": "1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "manual_path": "docs/manual-core.md",
        "sql_flag": True,
    },
    {
        "module": "demo-pay",
        "repo": "demo-org/demo-pay",
        "branch": "release/b44",
        "commit": "2222222bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        "manual_path": "docs/manual-pay.md",
        "sql_flag": False,
    },
]


@pytest.fixture(scope="module")
def cluster() -> Any:
    with FakeCluster(dynamic_ports=True) as c:
        yield c


def _reset_all(cluster: FakeCluster) -> None:
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        for url in cluster.urls.values():
            client.post(f"{url}/__control/reset")


def _seal_counts(cluster: FakeCluster) -> tuple[int, int]:
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        log = client.get(f"{cluster.urls['version_relay']}/__control/audit").json()["audit_log"]
    seals = [e for e in log if e.get("endpoint") == "POST /api/v1/seal"]
    return (
        sum(1 for e in seals if e.get("publish") is False),
        sum(1 for e in seals if e.get("publish") is True),
    )


def _build_trigger_count(cluster: FakeCluster) -> int:
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        state = client.get(f"{cluster.urls['build_platform']}/__control/stats").json()
    return int(state["trigger_count"])


def _make_app(tmp_path: Path, name: str = "data") -> Any:
    cfg = PilotConfig(data_dir=tmp_path / name, poll_interval_sec=0.02)
    return create_app(cfg)


def _login(app: Any, username: str, password: str) -> TestClient:
    client = TestClient(app)
    resp = client.post("/api/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    client.headers[CSRF_HEADER_NAME] = resp.json()["csrf_token"]
    return client


def _users(app: Any) -> dict[str, TestClient]:
    services = app.state.services
    services.auth.create_user(username="op-user", password="OpPassword123!", role="operator")
    services.auth.create_user(username="ap-one", password="ApPassword123!", role="approver")
    services.auth.create_user(username="ap-two", password="ApPassword456!", role="approver")
    return {
        "admin": _login(app, "admin", services.initial_admin_password),
        "op": _login(app, "op-user", "OpPassword123!"),
        "ap1": _login(app, "ap-one", "ApPassword123!"),
        "ap2": _login(app, "ap-two", "ApPassword456!"),
    }


def _seed_credentials(
    admin: TestClient, cluster: FakeCluster, *, relay_secret: str = DEMO_RELAY_TOKEN
) -> None:
    creds = {
        "asset_platform": ("op-user", "demo-asset-pass"),
        "code_repo": ("bot", VALID_DEMO_TOKEN),
        "build_platform": ("bot", "FAKE-BUILD-SECRET"),
        "version_relay": ("", relay_secret),
    }
    for system, (username, secret) in creds.items():
        resp = admin.post(
            "/api/settings/credentials",
            json={
                "system": system,
                "username": username,
                "secret": secret,
                "endpoint": cluster.urls[system],
            },
        )
        assert resp.status_code == 200, (system, resp.text)
        assert secret not in resp.text


def _wait_stage(
    services: Any, order_id: str, stages: set[Stage], *, timeout: float = 90.0
) -> Order:
    deadline = time.monotonic() + timeout
    order = services.orders.get_order(order_id)
    while order.stage not in stages:
        if time.monotonic() > deadline:
            raise AssertionError(
                f"order {order_id} stuck in {order.stage.value} "
                f"({order.reason_code}: {order.reason_message}), wanted {stages}"
            )
        time.sleep(0.1)
        order = services.orders.get_order(order_id)
    return order


def _seed_sealed_relay_version(cluster: FakeCluster, target_path: str) -> None:
    """Ingest one file into the fake relay and seal(publish=false), as INGEST would leave it."""
    raw = b"demo sealed payload\n"
    sha = hashlib.sha256(raw).hexdigest()
    headers = {"Authorization": f"Bearer {DEMO_RELAY_TOKEN}"}
    base = cluster.urls["version_relay"]
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        created = client.post(
            f"{base}/api/v1/ingest",
            json={
                "target_path": target_path,
                "idempotency_key": f"atlas-acc-{target_path}",
                "files": [{"rel": "app/demo.jar", "size": len(raw), "sha256": sha}],
            },
            headers=headers,
        )
        assert created.status_code in (200, 201), created.text
        session_id = created.json()["session_id"]
        put = client.put(
            f"{base}/api/v1/ingest/{session_id}/files/app/demo.jar",
            params={"offset": 0},
            content=raw,
            headers=headers,
        )
        assert put.status_code == 200, put.text
        done = client.post(f"{base}/api/v1/ingest/{session_id}/complete", headers=headers)
        assert done.status_code == 200, done.text
        sealed = client.post(
            f"{base}/api/v1/seal",
            json={"path": target_path, "publish": False},
            headers=headers,
        )
        assert sealed.status_code == 200, sealed.text


def _pending_order(services: Any, version_name: str, target_path: str) -> str:
    order = services.orders.create_order(
        version_name=version_name,
        actor="op-user",
        plan={"ingest": {"target_path": target_path, "sealed": True}},
    )
    for stage in (
        Stage.COLLECT_PLAN,
        Stage.CHECK_MATERIALS,
        Stage.BUILD,
        Stage.PACKAGE,
        Stage.INGEST,
        Stage.PENDING_APPROVAL,
    ):
        services.orders.transition(order.id, stage, actor="system")
    return order.id


def _order_dump(services: Any, order_id: str) -> str:
    order = services.orders.get_order(order_id)
    transitions = services.orders.list_transitions(order_id)
    audit = services.audit.query(order_id=order_id)
    return json.dumps(
        {
            "reason_code": order.reason_code,
            "reason_message": order.reason_message,
            "evidence": order.evidence,
            "plan": order.plan,
            "transitions": [t.__dict__ | {"evidence": t.evidence} for t in transitions],
            "audit": [e.__dict__ for e in audit],
        },
        ensure_ascii=False,
        default=str,
    )


# --- RB2a supplements ------------------------------------------------------------------------


def test_rb2a_only_hashes_in_db_and_unknown_routes_still_guarded(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    services = app.state.services
    try:
        password = services.initial_admin_password
        client = TestClient(app)
        resp = client.post("/api/login", json={"username": "admin", "password": password})
        assert resp.status_code == 200
        raw_session = client.cookies.get(SESSION_COOKIE_NAME)
        raw_csrf = client.cookies.get(CSRF_COOKIE_NAME)
        assert raw_session and raw_csrf

        conn = sqlite3.connect(services.config.db_path)
        conn.row_factory = sqlite3.Row
        try:
            sessions = [dict(r) for r in conn.execute("SELECT * FROM sessions")]
            users = [dict(r) for r in conn.execute("SELECT * FROM users")]
        finally:
            conn.close()
        dump = repr(sessions) + repr(users)
        assert raw_session not in dump and raw_csrf not in dump and password not in dump
        assert sessions[0]["token_hash"] == hashlib.sha256(raw_session.encode()).hexdigest()
        assert sessions[0]["csrf_hash"] == hashlib.sha256(raw_csrf.encode()).hexdigest()

        anon = TestClient(app, follow_redirects=False)
        assert anon.get("/health").status_code == 200
        assert anon.get("/static/tokens.css").status_code == 200
        # Routes that do not exist are guarded too: the check sits in front of the router.
        assert anon.get("/api/definitely-not-a-route").status_code == 401
        page = anon.get("/no-such-page")
        assert page.status_code == 303 and page.headers["location"] == "/"
    finally:
        services.shutdown()


# --- RB2b supplements ------------------------------------------------------------------------


def test_rb2b_vault_eight_writers_with_concurrent_readers_lose_nothing(tmp_path: Path) -> None:
    path = tmp_path / "creds"
    store = CredentialStore(path, SecretRedactor(), backend=FernetFileBackend(path / ".master.key"))
    written: dict[str, set[str]] = {s: set() for s in SYSTEMS}
    for system in SYSTEMS:
        for n in range(2):
            for round_no in range(20):
                written[system].add(f"FAKE-{system}-{n}-{round_no}")
    errors: list[BaseException] = []
    stop = threading.Event()

    def put(system: str, n: int) -> None:
        try:
            for round_no in range(20):
                store.set_credential(
                    system, secret=f"FAKE-{system}-{n}-{round_no}", actor="atlas-acc"
                )
        except BaseException as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)

    def read() -> None:
        try:
            while not stop.is_set():
                for system in SYSTEMS:
                    cred = store.get_secret(system)
                    if cred is not None:
                        assert cred.secret in written[system]
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    readers = [threading.Thread(target=read) for _ in range(2)]
    writers = [
        threading.Thread(target=put, args=(s, n)) for s in SYSTEMS for n in range(2)
    ]
    assert len(writers) == 8
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join(timeout=60)
    stop.set()
    for t in readers:
        t.join(timeout=60)
    assert errors == []
    configured = {m.system for m in store.list_meta() if m.configured}
    assert configured == set(SYSTEMS)
    for system in SYSTEMS:
        cred = store.get_secret(system)
        assert cred is not None and cred.secret in written[system]


def test_rb2b_set_credential_refuses_a_secret_on_argv(tmp_path: Path) -> None:
    data = tmp_path / "data"
    with pytest.raises(SystemExit) as err:
        main(
            [
                "set-credential",
                "--data-dir",
                str(data),
                "--system",
                "build_platform",
                "--secret",
                "FAKE-ARGV-SECRET",
            ]
        )
    assert err.value.code == 2
    assert not (data / "credentials" / "vault.enc.json").exists()


def test_rb2b_persistent_connection_throughput_vs_new_connection_each_time(
    tmp_path: Path,
) -> None:
    """Before/after style measurement: a fresh SQLite connection per read vs the pooled one."""
    db = Database(tmp_path / "bench.db")
    rounds = 300
    try:
        start = time.perf_counter()
        for _ in range(rounds):
            with db.read() as conn:
                assert conn.execute("SELECT COUNT(1) FROM orders").fetchone()[0] == 0
        persistent = time.perf_counter() - start

        start = time.perf_counter()
        for _ in range(rounds):
            conn = sqlite3.connect(tmp_path / "bench.db")
            try:
                assert conn.execute("SELECT COUNT(1) FROM orders").fetchone()[0] == 0
            finally:
                conn.close()
        fresh = time.perf_counter() - start
    finally:
        db.close()
    print(
        f"persistent_read={rounds / persistent:.0f} ops/s "
        f"new_connection_read={rounds / fresh:.0f} ops/s "
        f"ratio={fresh / persistent:.2f}x rounds={rounds}"
    )


# --- RB3-1 + RB3-2: happy path and double approval --------------------------------------------


def test_rb3_1_2_real_app_to_published_and_double_approval_publishes_once(
    cluster: FakeCluster, tmp_path: Path
) -> None:
    _reset_all(cluster)
    app = _make_app(tmp_path)
    services = app.state.services
    try:
        clients = _users(app)
        _seed_credentials(clients["admin"], cluster)
        version = "DEMO-ABC-V1.2.50-20260101"

        # Opened by an approver, so the two-person rule can be exercised against ap-one.
        created = clients["ap1"].post("/api/orders", json={"version_name": version})
        assert created.status_code == 201, created.text
        oid = created.json()["id"]
        started = clients["op"].post(f"/api/orders/{oid}/start")
        assert started.status_code == 202, started.text

        order = _wait_stage(services, oid, {Stage.PENDING_APPROVAL, Stage.NEEDS_ACTION})
        assert order.stage == Stage.PENDING_APPROVAL, (order.reason_code, order.reason_message)
        assert _seal_counts(cluster) == (1, 0), "INGEST seals publish=false exactly once"
        assert _build_trigger_count(cluster) == 1

        # Operator (no approve role) and the opener (self-approval): both 403 + audit.
        denied_op = clients["op"].post(
            f"/api/orders/{oid}/approve", json={"confirm_version_name": version}
        )
        assert denied_op.status_code == 403
        denied_self = clients["ap1"].post(
            f"/api/orders/{oid}/approve", json={"confirm_version_name": version}
        )
        assert denied_self.status_code == 403
        denied = [
            e
            for e in services.audit.query(order_id=oid)
            if e.action == "approve_denied" and e.status_code == 403
        ]
        assert {e.actor for e in denied} == {"op-user", "ap-one"}
        assert services.orders.get_order(oid).stage == Stage.PENDING_APPROVAL

        # Wrong confirmation name: 400, stage unchanged, nothing published.
        wrong = clients["ap2"].post(
            f"/api/orders/{oid}/approve", json={"confirm_version_name": version + "-X"}
        )
        assert wrong.status_code == 400
        assert services.orders.get_order(oid).stage == Stage.PENDING_APPROVAL
        assert _seal_counts(cluster) == (1, 0)

        # Double click, concurrently, by two different approvers: one 200, one 409, one publish.
        barrier = threading.Barrier(2)
        codes: list[int] = []

        def approve(client: TestClient) -> None:
            barrier.wait(timeout=10)
            codes.append(
                client.post(
                    f"/api/orders/{oid}/approve", json={"confirm_version_name": version}
                ).status_code
            )

        threads = [
            threading.Thread(target=approve, args=(clients["ap2"],)),
            threading.Thread(target=approve, args=(clients["admin"],)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert sorted(codes) == [200, 409], codes

        order = _wait_stage(services, oid, {Stage.PUBLISHED, Stage.NEEDS_ACTION})
        assert order.stage == Stage.PUBLISHED, (order.reason_code, order.reason_message)
        assert _seal_counts(cluster) == (1, 1), "seal(publish=true) exactly once"
        # A late extra click is refused and still publishes nothing more.
        late = clients["ap2"].post(
            f"/api/orders/{oid}/approve", json={"confirm_version_name": version}
        )
        assert late.status_code == 409
        assert _seal_counts(cluster) == (1, 1)

        # Approving a NEEDS_ACTION order: 409.
        blocked = services.orders.create_order(
            version_name="DEMO-ABC-V1.2.51-20260101", actor="op-user"
        )
        services.orders.transition(blocked.id, Stage.COLLECT_PLAN, actor="op-user")
        services.orders.fail_to_needs_action(
            blocked.id, reason_code="X", reason_message="blocked", actor="system"
        )
        resp = clients["ap2"].post(
            f"/api/orders/{blocked.id}/approve",
            json={"confirm_version_name": "DEMO-ABC-V1.2.51-20260101"},
        )
        assert resp.status_code == 409
    finally:
        services.shutdown()


# --- RB3-3: lease CAS, in-process double submit and two processes ------------------------------


class _CountingRunner:
    def __init__(self, *, delay: float = 0.0) -> None:
        self.calls = 0
        self.delay = delay
        self._lock = threading.Lock()

    def run(self, order: Order, actor: str) -> Order:
        with self._lock:
            self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        return order


def _store_with_collect_order(tmp_path: Path) -> tuple[Database, OrderStore, str]:
    cfg = PilotConfig(data_dir=tmp_path / "data")
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    redactor = SecretRedactor()
    db = Database(cfg.db_path)
    store = OrderStore(db, cfg, redactor, AuditLogger(db, redactor))
    order = store.create_order(version_name="DEMO-ABC-V1.2.52-20260101", actor="op-user")
    store.transition(order.id, Stage.COLLECT_PLAN, actor="op-user")
    return db, store, order.id


def test_rb3_3_concurrent_submit_same_order_runs_step_once(tmp_path: Path) -> None:
    db, store, oid = _store_with_collect_order(tmp_path)
    runner = _CountingRunner(delay=1.0)
    executor = StepExecutor(store, runner, workers=4)
    try:
        barrier = threading.Barrier(3)
        futures: list[Any] = []

        def submit() -> None:
            barrier.wait(timeout=10)
            futures.append(executor.submit(oid))

        threads = [threading.Thread(target=submit) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert sum(1 for f in futures if f is not None) == 1
        for f in futures:
            if f is not None:
                f.result(timeout=30)
        assert runner.calls == 1
    finally:
        executor.shutdown()
        db.close()


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    return env


def test_rb3_3_two_processes_same_db_run_step_once(tmp_path: Path) -> None:
    db, store, oid = _store_with_collect_order(tmp_path)
    data_dir = tmp_path / "data"
    db.close()
    marker = tmp_path / "marker.txt"
    script = tmp_path / "lease_child.py"
    script.write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        "from pilot.core.audit import AuditLogger\n"
        "from pilot.core.config import PilotConfig\n"
        "from pilot.core.db import Database\n"
        "from pilot.core.executor import StepExecutor\n"
        "from pilot.core.sanitize import SecretRedactor\n"
        "from pilot.core.state_machine import OrderStore\n"
        "data_dir, oid, marker = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])\n"
        "cfg = PilotConfig(data_dir=data_dir)\n"
        "redactor = SecretRedactor()\n"
        "db = Database(cfg.db_path)\n"
        "store = OrderStore(db, cfg, redactor, AuditLogger(db, redactor))\n"
        "class Runner:\n"
        "    def run(self, order, actor):\n"
        "        with marker.open('a', encoding='utf-8') as fh:\n"
        "            fh.write('ran\\n')\n"
        "        time.sleep(4)\n"
        "        return order\n"
        "executor = StepExecutor(store, Runner(), workers=1)\n"
        "future = executor.submit(oid)\n"
        "if future is not None:\n"
        "    future.result(timeout=60)\n"
        "executor.shutdown()\n"
        "db.close()\n",
        encoding="utf-8",
    )
    procs = [
        subprocess.Popen(
            [sys.executable, str(script), str(data_dir), oid, str(marker)],
            cwd=REPO_ROOT,
            env=_child_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for _ in range(2)
    ]
    outputs = [p.communicate(timeout=90)[0] for p in procs]
    assert [p.returncode for p in procs] == [0, 0], outputs
    lines = marker.read_text(encoding="utf-8").splitlines() if marker.exists() else []
    assert lines == ["ran"], f"step must run exactly once across processes, got {lines}"


# --- RB3-4: hard-kill restart during BUILD and during PUBLISHING -------------------------------


def _write_app_child(tmp_path: Path) -> Path:
    script = tmp_path / "app_child.py"
    script.write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        "data_dir = Path(sys.argv[1])\n"
        "delay_job_poll = sys.argv[2] == '1'\n"
        "poll = float(sys.argv[3])\n"
        "if delay_job_poll:\n"
        "    from pilot.adapters.version_relay import VersionRelayClient\n"
        "    _orig = VersionRelayClient.get_job_status\n"
        "    def _slow(self, job_id):\n"
        "        time.sleep(30)\n"
        "        return _orig(self, job_id)\n"
        "    VersionRelayClient.get_job_status = _slow\n"
        "from pilot.core.config import PilotConfig\n"
        "from pilot.web.app import create_app\n"
        "app = create_app(PilotConfig(data_dir=data_dir, poll_interval_sec=poll))\n"
        "print('ready', flush=True)\n"
        "time.sleep(180)\n",
        encoding="utf-8",
    )
    return script


def _spawn_app_child(script: Path, data_dir: Path, *, delay_job: bool, poll: float) -> Any:
    return subprocess.Popen(
        [sys.executable, str(script), str(data_dir), "1" if delay_job else "0", str(poll)],
        cwd=REPO_ROOT,
        env=_child_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _sqlite_order(db_path: Path, order_id: str) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def _wait_sqlite(
    db_path: Path, order_id: str, predicate: Any, *, timeout: float = 90.0, what: str = ""
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    row: dict[str, Any] = {}
    while time.monotonic() < deadline:
        row = _sqlite_order(db_path, order_id)
        if row and predicate(row):
            return row
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what or predicate}; last row={row}")


def test_rb3_4_kill_during_build_restart_never_retriggers(
    cluster: FakeCluster, tmp_path: Path
) -> None:
    _reset_all(cluster)
    app = _make_app(tmp_path)
    services = app.state.services
    data_dir = services.config.data_dir
    db_path = services.config.db_path
    clients = _users(app)
    _seed_credentials(clients["admin"], cluster)
    order = services.orders.create_order(
        version_name="DEMO-ABC-V1.2.53-20260101", actor="op-user", plan={"entries": ENTRIES}
    )
    for stage in (Stage.COLLECT_PLAN, Stage.CHECK_MATERIALS, Stage.BUILD):
        services.orders.transition(order.id, stage, actor="system")
    services.shutdown()

    with httpx.Client(trust_env=False, timeout=5.0) as client:
        client.post(
            f"{cluster.urls['build_platform']}/__control/faults", json={"slow_polls": 60}
        )

    script = _write_app_child(tmp_path)
    child = _spawn_app_child(script, data_dir, delay_job=False, poll=0.2)
    try:
        row = _wait_sqlite(
            db_path,
            order.id,
            lambda r: r["stage"] == "BUILD" and bool(r["external_ref"]),
            what="build triggered and external_ref persisted",
        )
        build_id = row["external_ref"]
        assert _build_trigger_count(cluster) == 1
        child.kill()  # hard kill mid-BUILD, while it is polling the build
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()

    # Let the already-triggered build finish on the fake; restarting must poll, not retrigger.
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        for _ in range(200):
            status = client.get(f"{cluster.urls['build_platform']}/build/{build_id}").json()
            if status["status"] == "success":
                break
        assert status["status"] == "success"

    child2 = _spawn_app_child(script, data_dir, delay_job=False, poll=0.02)
    try:
        row = _wait_sqlite(
            db_path,
            order.id,
            lambda r: r["stage"] in ("PENDING_APPROVAL", "NEEDS_ACTION"),
            what="resumed order reaching PENDING_APPROVAL",
        )
        assert row["stage"] == "PENDING_APPROVAL", row
        assert _build_trigger_count(cluster) == 1, "build trigger count must stay 1"
        assert _seal_counts(cluster) == (1, 0)
    finally:
        child2.kill()
        child2.wait(timeout=30)


def test_rb3_4_kill_during_publishing_restart_never_republishes(
    cluster: FakeCluster, tmp_path: Path
) -> None:
    _reset_all(cluster)
    version = "DEMO-ABC-V1.2.54-20260101"
    target = f"demo/{version}"
    _seed_sealed_relay_version(cluster, target)
    assert _seal_counts(cluster) == (1, 0)

    app = _make_app(tmp_path)
    services = app.state.services
    data_dir = services.config.data_dir
    db_path = services.config.db_path
    clients = _users(app)
    _seed_credentials(clients["admin"], cluster)
    oid = _pending_order(services, version, target)
    approved = services.orders.approve(oid, approver="ap-one", confirm_version_name=version)
    assert approved.stage == Stage.PUBLISHING
    services.shutdown()

    script = _write_app_child(tmp_path)
    child = _spawn_app_child(script, data_dir, delay_job=True, poll=0.02)
    try:
        row = _wait_sqlite(
            db_path,
            oid,
            lambda r: r["stage"] == "PUBLISHING" and bool(r["external_ref"]),
            what="publish job id persisted",
        )
        assert row["checkpoint"] == "PUBLISH_TRIGGERED"
        assert _seal_counts(cluster) == (1, 1), "seal(publish=true) sent once before the kill"
        child.kill()  # hard kill mid-PUBLISHING, while polling the publish job
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()

    child2 = _spawn_app_child(script, data_dir, delay_job=False, poll=0.02)
    try:
        row = _wait_sqlite(
            db_path,
            oid,
            lambda r: r["stage"] in ("PUBLISHED", "NEEDS_ACTION"),
            what="resumed order reaching PUBLISHED",
        )
        assert row["stage"] == "PUBLISHED", row
        assert _seal_counts(cluster) == (1, 1), "publish must not be sent a second time"
    finally:
        child2.kill()
        child2.wait(timeout=30)


# --- RB3-5: credentials -----------------------------------------------------------------------


def test_rb3_5_missing_credential_needs_action_without_plaintext(
    cluster: FakeCluster, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _reset_all(cluster)
    app = _make_app(tmp_path, "missing")
    services = app.state.services
    try:
        clients = _users(app)  # no credentials seeded at all
        created = clients["op"].post(
            "/api/orders", json={"version_name": "DEMO-ABC-V1.2.55-20260101"}
        )
        oid = created.json()["id"]
        assert clients["op"].post(f"/api/orders/{oid}/start").status_code == 202
        with caplog.at_level(logging.DEBUG, logger="pilot"):
            order = _wait_stage(services, oid, {Stage.NEEDS_ACTION}, timeout=30)
        assert order.reason_code == "CREDENTIAL_UNAVAILABLE"
        assert order.failed_stage == Stage.COLLECT_PLAN.value
        assert "asset_platform" in order.reason_message
    finally:
        services.shutdown()


def test_rb3_5_other_account_build_credential_needs_action_without_plaintext(
    cluster: FakeCluster,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _reset_all(cluster)
    app = _make_app(tmp_path, "other-account")
    services = app.state.services
    secret = "FAKE-OTHER-ACCOUNT-BUILD-SECRET"
    try:
        monkeypatch.setattr(credmod, "current_account", lambda: "DEMO\\other-acct")
        services.credentials.set_credential(
            "build_platform",
            secret=secret,
            actor="admin",
            username="bot",
            endpoint=cluster.urls["build_platform"],
        )
        monkeypatch.undo()
        # BUILD also builds a code-repo client up front; seed it so the build credential
        # mismatch is the failure under test.
        services.credentials.set_credential(
            "code_repo",
            secret=VALID_DEMO_TOKEN,
            actor="admin",
            username="bot",
            endpoint=cluster.urls["code_repo"],
        )

        order = services.orders.create_order(
            version_name="DEMO-ABC-V1.2.56-20260101",
            actor="op-user",
            plan={"entries": ENTRIES},
        )
        for stage in (Stage.COLLECT_PLAN, Stage.CHECK_MATERIALS, Stage.BUILD):
            services.orders.transition(order.id, stage, actor="system")
        with caplog.at_level(logging.DEBUG, logger="pilot"):
            future = services.executor.submit(order.id)
            assert future is not None
            future.result(timeout=60)
        order = services.orders.get_order(order.id)
        assert order.stage == Stage.NEEDS_ACTION
        assert order.reason_code == "BUILD_CREDENTIAL", order.reason_message
        assert "DEMO\\other-acct" in order.reason_message
        assert current_account() in order.reason_message
        assert secret not in order.reason_message
        assert secret not in _order_dump(services, order.id)
        assert secret not in caplog.text
        assert _build_trigger_count(cluster) == 0
    finally:
        services.shutdown()


def test_rb3_5_settings_credential_change_applies_to_next_request_without_restart(
    cluster: FakeCluster, tmp_path: Path
) -> None:
    _reset_all(cluster)
    version = "DEMO-ABC-V1.2.57-20260101"
    target = f"demo/{version}"
    _seed_sealed_relay_version(cluster, target)

    app = _make_app(tmp_path)
    services = app.state.services
    try:
        clients = _users(app)
        # Read-only relay token: seal(publish=true) will be refused by the fake (403).
        _seed_credentials(clients["admin"], cluster, relay_secret="demo-relay-read-only")
        oid = _pending_order(services, version, target)
        resp = clients["ap1"].post(
            f"/api/orders/{oid}/approve", json={"confirm_version_name": version}
        )
        assert resp.status_code == 200, resp.text
        order = _wait_stage(services, oid, {Stage.NEEDS_ACTION, Stage.PUBLISHED}, timeout=30)
        assert order.stage == Stage.NEEDS_ACTION, order
        assert order.reason_code == "RELAY_FORBIDDEN", order.reason_message

        relay_client_before = services.pipeline.relay_client()
        fixed = clients["admin"].post(
            "/api/settings/credentials",
            json={
                "system": "version_relay",
                "username": "",
                "secret": DEMO_RELAY_TOKEN,
                "endpoint": cluster.urls["version_relay"],
            },
        )
        assert fixed.status_code == 200, fixed.text
        assert DEMO_RELAY_TOKEN not in fixed.text
        # Same process, same cached relay client object: the next request re-reads the vault.
        assert services.pipeline.relay_client() is relay_client_before

        retry = clients["op"].post(
            f"/api/orders/{oid}/action", json={"action": "retry", "confirm": False}
        )
        assert retry.status_code == 200, retry.text
        order = _wait_stage(services, oid, {Stage.PUBLISHED, Stage.NEEDS_ACTION}, timeout=30)
        assert order.stage == Stage.PUBLISHED, (order.reason_code, order.reason_message)
        assert _seal_counts(cluster) == (1, 1)
        assert "demo-relay-read-only" not in _order_dump(services, oid)
    finally:
        services.shutdown()


# --- RB3-6: artifact hash mismatch -------------------------------------------------------------


def test_rb3_6_artifact_hash_mismatch_leaves_no_target_or_part(
    cluster: FakeCluster, tmp_path: Path
) -> None:
    _reset_all(cluster)
    client = BuildPlatformClient(base_url=cluster.urls["build_platform"])
    try:
        triggered = client.trigger_build(
            version="DEMO-ABC-V1.2.58-20260101",
            batch="B44",
            region="DEMO-REGION",
            build_type="FULL",
            modules=["demo-core"],
            label_config=BuildLabelConfig(),
        )
        build_id = triggered["build_id"]
        assert client.get_build_status(build_id)["status"] == "success"
        dest = tmp_path / "artifacts" / f"{build_id}.zip"
        with pytest.raises(BuildChecksumError):
            client.download_artifact(
                build_id, dest_path=dest, expected_sha256="0" * 64
            )
        assert not dest.exists()
        assert not dest.with_name(dest.name + ".part").exists()
        assert list(dest.parent.iterdir()) == []
    finally:
        client.close()


# --- RB3-7: step exception ---------------------------------------------------------------------


def test_rb3_7_step_exception_needs_action_with_redacted_reason(tmp_path: Path) -> None:
    db, store, oid = _store_with_collect_order(tmp_path)
    secret = "FAKE-STEP-EXCEPTION-SECRET"
    store._redactor.register_secret(secret)  # noqa: SLF001 - same redactor the app registers into

    class Boom:
        def run(self, order: Order, actor: str) -> Order:
            raise RuntimeError(f"boom token={secret} at {tmp_path}/work/file.txt")

    executor = StepExecutor(store, Boom(), workers=1)
    try:
        future = executor.submit(oid)
        assert future is not None
        future.result(timeout=30)
        order = store.get_order(oid)
        assert order.stage == Stage.NEEDS_ACTION
        assert order.reason_code == "STEP_EXCEPTION"
        assert "RuntimeError" in order.reason_message
        assert secret not in order.reason_message
        assert secret not in json.dumps(order.evidence)
        transitions = store.list_transitions(oid)
        assert secret not in json.dumps([t.evidence for t in transitions])
        audit = AuditLogger(db, store._redactor).query(order_id=oid)  # noqa: SLF001
        assert secret not in json.dumps([e.detail for e in audit])
    finally:
        executor.shutdown()
        db.close()
