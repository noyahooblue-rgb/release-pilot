"""RB1 / P1-RP3: a retry must not forget the external reference (build id, job id). Forgetting it
makes the pipeline trigger the same build twice."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from fakes.launcher import FakeCluster
from pilot.adapters.build_platform import BuildPlatformClient, load_build_labels
from pilot.core.audit import AuditLogger
from pilot.core.config import PilotConfig
from pilot.core.db import Database
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import InvalidTransitionError, OrderStore, Stage
from pilot.steps.run_build import run_build_step

LABELS = Path(__file__).resolve().parents[1] / "config" / "demo-build-labels.yaml"
VERSION = "DEMO-ABC-V1.2.3-20260101"


def _store(tmp_path: Path) -> tuple[OrderStore, Database]:
    cfg = PilotConfig(data_dir=tmp_path)
    redactor = SecretRedactor()
    db = Database(cfg.db_path)
    return OrderStore(db, cfg, redactor, AuditLogger(db, redactor)), db


def _order_at(store: OrderStore, stage: Stage, version: str = VERSION) -> str:
    order = store.create_order(version_name=version, actor="demo-op")
    path = [
        Stage.COLLECT_PLAN,
        Stage.CHECK_MATERIALS,
        Stage.BUILD,
        Stage.PACKAGE,
        Stage.INGEST,
        Stage.PENDING_APPROVAL,
        Stage.PUBLISHING,
    ]
    for nxt in path:
        store.transition(order.id, nxt, actor="demo-op")
        if nxt == stage:
            break
    return order.id


def _fail(store: OrderStore, order_id: str, ref: str) -> None:
    store.update_checkpoint(order_id, checkpoint="TRIGGERED", external_ref=ref)
    store.fail_to_needs_action(
        order_id, reason_code="TIMEOUT", reason_message="timed out", actor="demo-op"
    )


@pytest.mark.parametrize(
    ("stage", "ref"),
    [(Stage.BUILD, "DEMO-BUILD-0001"), (Stage.PUBLISHING, "DEMO-JOB-0001")],
)
def test_retry_keeps_the_external_reference(tmp_path: Path, stage: Stage, ref: str) -> None:
    store, _ = _store(tmp_path)
    oid = _order_at(store, stage)
    _fail(store, oid, ref)
    after = store.manual_action(oid, action="retry", actor="demo-op")
    assert after.stage == stage
    assert after.external_ref == ref


def test_retry_survives_a_restart(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    oid = _order_at(store, Stage.BUILD)
    _fail(store, oid, "DEMO-BUILD-0001")
    restarted, _ = _store(tmp_path)
    assert restarted.manual_action(oid, action="retry", actor="demo-op").external_ref == (
        "DEMO-BUILD-0001"
    )


@pytest.mark.parametrize("action", ["rollback", "cancel"])
def test_going_to_another_stage_still_clears_the_reference(tmp_path: Path, action: str) -> None:
    store, _ = _store(tmp_path)
    oid = _order_at(store, Stage.BUILD)
    _fail(store, oid, "DEMO-BUILD-0001")
    assert store.manual_action(oid, action=action, actor="demo-op").external_ref == ""


def test_rebuild_needs_an_explicit_confirmation(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    oid = _order_at(store, Stage.BUILD)
    _fail(store, oid, "DEMO-BUILD-0001")
    with pytest.raises(ValueError, match="confirm"):
        store.manual_action(oid, action="rebuild", actor="demo-op")
    assert store.get_order(oid).external_ref == "DEMO-BUILD-0001"


def test_rebuild_clears_the_reference_goes_back_to_build_and_is_audited(tmp_path: Path) -> None:
    store, db = _store(tmp_path)
    oid = _order_at(store, Stage.BUILD)
    _fail(store, oid, "DEMO-BUILD-0001")
    after = store.manual_action(oid, action="rebuild", actor="demo-op", confirm=True)
    assert after.stage == Stage.BUILD
    assert after.external_ref == ""
    with db.read() as conn:
        rows = conn.execute(
            "SELECT action, actor FROM audit_events WHERE order_id = ? AND action = 'rebuild'",
            (oid,),
        ).fetchall()
    assert [(r["action"], r["actor"]) for r in rows] == [("rebuild", "demo-op")]


def test_rebuild_is_only_for_a_failed_build(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    oid = _order_at(store, Stage.PUBLISHING)
    _fail(store, oid, "DEMO-JOB-0001")
    with pytest.raises(InvalidTransitionError):
        store.manual_action(oid, action="rebuild", actor="demo-op", confirm=True)


# --- the whole story against the fake build platform -------------------------------------------


@pytest.fixture(scope="module")
def cluster() -> Any:
    with FakeCluster() as c:
        yield c


def test_timeout_then_retry_triggers_the_build_exactly_once(
    cluster: FakeCluster, tmp_path: Path
) -> None:
    from test_batch4_build_and_failure import _make_store, _prepare_build_order, _reset_fakes

    _reset_fakes(cluster)
    httpx.Client(trust_env=False).post(
        f"{cluster.urls['build_platform']}/__control/faults", json={"slow_polls": 3}
    )
    store, redactor = _make_store(tmp_path)
    order_id = _prepare_build_order(store, VERSION)
    labels = load_build_labels(LABELS)
    client = BuildPlatformClient(base_url=cluster.urls["build_platform"])
    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        clock["t"] += 1.0
        return clock["t"]

    timed_out = run_build_step(
        store,
        order_id,
        client,
        label_config=labels,
        artifacts_dir=tmp_path / "artifacts",
        redactor=redactor,
        actor="demo-op",
        timeout_sec=1.5,
        sleep_fn=lambda _: None,
        monotonic_fn=fake_monotonic,
    )
    assert timed_out.reason_code == "BUILD_TIMEOUT"

    restarted, redactor2 = _make_store(tmp_path)
    restarted.manual_action(
        order_id, action="retry", actor="demo-op"
    )  # nothing re-attached by hand
    done = run_build_step(
        restarted,
        order_id,
        client,
        label_config=labels,
        artifacts_dir=tmp_path / "artifacts",
        redactor=redactor2,
        actor="demo-op",
        timeout_sec=30.0,
        sleep_fn=lambda _: None,
    )
    assert done.stage == Stage.PACKAGE
    stats = (
        httpx.Client(trust_env=False)
        .get(f"{cluster.urls['build_platform']}/__control/stats")
        .json()
    )
    assert stats["trigger_count"] == 1
