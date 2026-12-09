"""P1-02 release order state machine, SQLite WAL persistence, and crash-resume tests."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pilot.core.audit import AuditLogger
from pilot.core.config import PilotConfig
from pilot.core.db import Database
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import (
    DuplicateActiveOrderError,
    InvalidTransitionError,
    Order,
    OrderStore,
    Stage,
)


def _make_store(tmp_path: Path, **cfg_kwargs: Any) -> tuple[OrderStore, AuditLogger, PilotConfig]:
    cfg = PilotConfig(data_dir=tmp_path / "data", **cfg_kwargs)
    redactor = SecretRedactor()
    db = Database(cfg.db_path)
    audit = AuditLogger(db, redactor)
    store = OrderStore(db, cfg, redactor, audit)
    return store, audit, cfg


def test_full_valid_lifecycle_and_illegal_transitions_rejected(tmp_path: Path) -> None:
    store, _, _ = _make_store(tmp_path)
    order = store.create_order(version_name="DEMO-ABC-V1.2.3-20260101", actor="dev-a")
    assert order.stage == Stage.DRAFT

    # Illegal skip directly from DRAFT to BUILD must fail.
    with pytest.raises(InvalidTransitionError):
        store.transition(order.id, Stage.BUILD, actor="system")

    happy_path = [
        Stage.COLLECT_PLAN,
        Stage.CHECK_MATERIALS,
        Stage.BUILD,
        Stage.PACKAGE,
        Stage.INGEST,
        Stage.PENDING_APPROVAL,
        Stage.PUBLISHING,
        Stage.PUBLISHED,
    ]
    for nxt in happy_path:
        order = store.transition(order.id, nxt, actor="system", checkpoint=f"ENTER_{nxt.value}")
        assert order.stage == nxt

    # Terminal stage PUBLISHED cannot transition anywhere.
    with pytest.raises(InvalidTransitionError):
        store.transition(order.id, Stage.CANCELLED, actor="dev-a")

    transitions = store.list_transitions(order.id)
    assert len(transitions) == len(happy_path) + 1  # CREATED + 8 stage transitions


def test_duplicate_active_version_rejected_and_allowed_after_terminal(tmp_path: Path) -> None:
    store, _, _ = _make_store(tmp_path)
    first = store.create_order(version_name="DEMO-ABC-V1.2.3-20260101", actor="dev-a")

    with pytest.raises(DuplicateActiveOrderError):
        store.create_order(version_name="DEMO-ABC-V1.2.3-20260101", actor="dev-b")

    store.transition(first.id, Stage.CANCELLED, actor="dev-a")
    second = store.create_order(version_name="DEMO-ABC-V1.2.3-20260101", actor="dev-b")
    assert second.id != first.id
    assert second.stage == Stage.DRAFT


def test_manual_actions_retry_rollback_skip_and_cancel(tmp_path: Path) -> None:
    # Default config has empty skippable_stages -> skip must be rejected.
    store, _, _ = _make_store(tmp_path)
    o = store.create_order(version_name="DEMO-ABC-V1.2.4-20260101", actor="dev-a")
    store.transition(o.id, Stage.COLLECT_PLAN, actor="system")
    store.transition(o.id, Stage.CHECK_MATERIALS, actor="system")
    store.fail_to_needs_action(
        o.id,
        reason_code="MISSING_MANUAL",
        reason_message="缺少手册文件",
        evidence={"file": "docs/manual.md"},
    )

    with pytest.raises(InvalidTransitionError):
        store.manual_action(o.id, action="skip", actor="dev-a")

    # Retry returns to failed stage CHECK_MATERIALS.
    o = store.manual_action(o.id, action="retry", actor="dev-a")
    assert o.stage == Stage.CHECK_MATERIALS

    # Fail again and rollback to COLLECT_PLAN.
    store.fail_to_needs_action(o.id, reason_code="MISSING_MANUAL", reason_message="仍缺手册")
    o = store.manual_action(o.id, action="rollback", actor="dev-a")
    assert o.stage == Stage.COLLECT_PLAN

    # Explicit skippable_stages allows skip.
    store2, _, _ = _make_store(tmp_path / "skip_ok", skippable_stages=["CHECK_MATERIALS"])
    o2 = store2.create_order(version_name="DEMO-ABC-V1.2.5-20260101", actor="dev-a")
    store2.transition(o2.id, Stage.COLLECT_PLAN, actor="system")
    store2.transition(o2.id, Stage.CHECK_MATERIALS, actor="system")
    store2.fail_to_needs_action(o2.id, reason_code="NON_CRITICAL", reason_message="可跳过项")
    o2 = store2.manual_action(o2.id, action="skip", actor="dev-a")
    assert o2.stage == Stage.BUILD


def test_step_timeout_transitions_to_needs_action(tmp_path: Path) -> None:
    store, _, _ = _make_store(tmp_path, step_timeouts={"BUILD": 30})
    o = store.create_order(version_name="DEMO-ABC-V1.2.6-20260101", actor="dev-a")
    for st in (Stage.COLLECT_PLAN, Stage.CHECK_MATERIALS, Stage.BUILD):
        o = store.transition(o.id, st, actor="system")

    future_now = datetime.now(UTC) + timedelta(seconds=60)
    timed_out = store.check_timeouts(now=future_now)
    assert len(timed_out) == 1
    assert timed_out[0].stage == Stage.NEEDS_ACTION
    assert timed_out[0].reason_code == "STEP_TIMEOUT"
    assert timed_out[0].evidence["timeout_seconds"] == 30


def test_hard_kill_crash_resume_never_retriggers_external_build(tmp_path: Path) -> None:
    """Spawn a real worker subprocess, hard-kill it mid-BUILD after TRIGGERED, then resume."""
    data_dir = tmp_path / "crash_data"
    counter_file = tmp_path / "fake_build_triggers.json"
    ready_file = tmp_path / "triggered.flag"
    repo_root = Path(__file__).resolve().parent.parent

    worker_code = f"""
import json, time
from pathlib import Path
from pilot.core.audit import AuditLogger
from pilot.core.config import PilotConfig
from pilot.core.db import Database
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import OrderStore, Stage

cfg = PilotConfig(data_dir=Path({str(data_dir)!r}))
db = Database(cfg.db_path)
redactor = SecretRedactor()
audit = AuditLogger(db, redactor)
store = OrderStore(db, cfg, redactor, audit)

o = store.create_order(version_name="DEMO-ABC-V1.2.7-20260101", actor="dev-a")
store.transition(o.id, Stage.COLLECT_PLAN, actor="system")
store.transition(o.id, Stage.CHECK_MATERIALS, actor="system")
store.transition(o.id, Stage.BUILD, actor="system", checkpoint="PARAMS_FILLED")

# Trigger fake external build once and persist external_ref in WAL transaction.
Path({str(counter_file)!r}).write_text(json.dumps({{"trigger_count": 1, "build_id": "DEMO-BUILD-1001"}}))
store.update_checkpoint(o.id, checkpoint="TRIGGERED", external_ref="DEMO-BUILD-1001")
Path({str(ready_file)!r}).write_text(o.id)
time.sleep(30)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", worker_code],
        cwd=str(repo_root),
    )
    try:
        deadline = time.monotonic() + 15.0
        while not ready_file.exists():
            assert time.monotonic() < deadline, "worker did not reach TRIGGERED checkpoint"
            assert proc.poll() is None, "worker exited prematurely"
            time.sleep(0.05)
        # Hard-kill the worker right after external build was triggered.
        proc.kill()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    order_id = ready_file.read_text(encoding="utf-8").strip()

    # Restart store on the same WAL database and run startup recovery.
    cfg = PilotConfig(data_dir=data_dir)
    db = Database(cfg.db_path)
    redactor = SecretRedactor()
    audit = AuditLogger(db, redactor)
    restarted_store = OrderStore(db, cfg, redactor, audit)

    class _ReattachBuildHandler:
        def __init__(self) -> None:
            self.polled_refs: list[str] = []

        def resume_order(self, order: Order) -> tuple[Stage, str, dict[str, Any]] | None:
            if order.stage == Stage.BUILD and order.external_ref:
                # Re-attach to existing external build without triggering a new build.
                self.polled_refs.append(order.external_ref)
                return Stage.PACKAGE, "RESULT_FETCHED", {"reattached_build": order.external_ref}
            return None

    handler = _ReattachBuildHandler()
    resumed = restarted_store.resume_incomplete_orders(handler)
    assert len(resumed) == 1
    assert resumed[0].id == order_id
    assert resumed[0].stage == Stage.PACKAGE
    assert handler.polled_refs == ["DEMO-BUILD-1001"]

    # Fake build trigger counter MUST remain 1 (zero duplicate triggers).
    counter = json.loads(counter_file.read_text(encoding="utf-8"))
    assert counter["trigger_count"] == 1


def test_uncertain_resume_becomes_needs_action_zero_zombies(tmp_path: Path) -> None:
    store, _, _ = _make_store(tmp_path)
    o = store.create_order(version_name="DEMO-ABC-V1.2.8-20260101", actor="dev-a")
    store.transition(o.id, Stage.COLLECT_PLAN, actor="system", checkpoint="MID_SCRAPE")

    # Without a safe recovery handler, startup recovery MUST mark RESUME_UNCERTAIN.
    resumed = store.resume_incomplete_orders(handler=None)
    assert len(resumed) == 1
    assert resumed[0].stage == Stage.NEEDS_ACTION
    assert resumed[0].reason_code == "RESUME_UNCERTAIN"
