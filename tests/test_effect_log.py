"""A build must be triggered at most once, wherever the process dies or the network fails."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from pilot.adapters.build_platform import BuildPlatformClient, load_build_labels
from pilot.core.audit import AuditLogger
from pilot.core.config import PilotConfig
from pilot.core.db import Database
from pilot.core.effects import TRIGGER_BUILD, EffectState
from pilot.core.executor import host_owner_prefix
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import InvalidTransitionError, Order, OrderStore, Stage
from pilot.steps.run_build import run_build_step
from pilot.web.app import create_app

LABELS = Path(__file__).resolve().parents[1] / "config" / "demo-build-labels.yaml"
VERSION = "DEMO-ABC-V1.2.3-20260101"


class Killed(BaseException):
    """Stands for the process dying: nothing after it runs."""


class Platform:
    """In-memory build platform; ``respond`` decides what the caller sees of an accepted trigger."""

    def __init__(self) -> None:
        self.triggers = 0
        self.version = VERSION
        self.respond: Callable[[httpx.Request], httpx.Response] | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/build/trigger":
            self.triggers += 1
            if self.respond is not None:
                return self.respond(request)
            return httpx.Response(200, json={"build_id": f"DEMO-BUILD-{self.triggers:04d}"})
        # Still running: the step then stops on its own timeout, after the trigger question.
        return httpx.Response(200, json={"status": "running", "labels": {"version": self.version}})


def _open(tmp_path: Path) -> OrderStore:
    cfg = PilotConfig(data_dir=tmp_path)
    redactor = SecretRedactor()
    db = Database(cfg.db_path)
    return OrderStore(db, cfg, redactor, AuditLogger(db, redactor))


def _order(store: OrderStore, version: str = VERSION) -> str:
    order = store.create_order(version_name=version, actor="demo-op")
    store.update_plan(order.id, plan={"entries": [{"module": "demo-core"}]}, actor="demo-op")
    for stage in (Stage.COLLECT_PLAN, Stage.CHECK_MATERIALS, Stage.BUILD):
        store.transition(order.id, stage, actor="demo-op")
    return order.id


def _run(store: OrderStore, order_id: str, platform: Platform, tmp_path: Path) -> Order:
    client = BuildPlatformClient(base_url="http://127.0.0.1:9")
    client._client = httpx.Client(transport=httpx.MockTransport(platform.handle))
    return run_build_step(
        store,
        order_id,
        client,
        label_config=load_build_labels(LABELS),
        artifacts_dir=tmp_path / "artifacts",
        redactor=SecretRedactor(),
        actor="demo-op",
        sleep_fn=lambda _: None,
        timeout_sec=0,
    )


@pytest.mark.parametrize("dies_in", ["send", "confirm", "checkpoint"])
def test_killed_at_any_point_never_triggers_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dies_in: str
) -> None:
    store, platform = _open(tmp_path), Platform()
    oid = _order(store)

    def die(*_a: Any, **_k: Any) -> Any:
        raise Killed

    if dies_in == "send":
        platform.respond = die
    elif dies_in == "confirm":
        monkeypatch.setattr(store.effects, "confirm", die)
    else:
        monkeypatch.setattr(store, "update_checkpoint", die)
    with pytest.raises(Killed):
        _run(store, oid, platform, tmp_path)
    platform.respond = None

    restarted = _open(tmp_path)
    after = _run(restarted, oid, platform, tmp_path)
    assert platform.triggers == 1
    if dies_in == "checkpoint":  # the id was stored in the effect log: carry on by itself
        assert after.reason_code == "BUILD_TIMEOUT"
        assert after.external_ref == "DEMO-BUILD-0001"
    else:
        assert after.reason_code == "BUILD_TRIGGER_UNCERTAIN"
        restarted.manual_action(oid, action="retry", actor="demo-op")
        assert _run(restarted, oid, platform, tmp_path).reason_code == "BUILD_TRIGGER_UNCERTAIN"
        assert platform.triggers == 1


def _raise(exc: Exception) -> Callable[[httpx.Request], httpx.Response]:
    def respond(_request: httpx.Request) -> httpx.Response:
        raise exc

    return respond


@pytest.mark.parametrize(
    "respond",
    [
        _raise(httpx.ReadTimeout("slow")),
        _raise(httpx.RemoteProtocolError("cut")),
        lambda _r: httpx.Response(502),
        lambda _r: httpx.Response(302, headers={"location": "/login"}),
        lambda _r: httpx.Response(200, text="<html>ok</html>"),
        lambda _r: httpx.Response(200, json={"status": "queued"}),
        lambda _r: httpx.Response(200, json={"build_id": None}),
        lambda _r: httpx.Response(200, json={"build_id": "../1"}),
    ],
)
def test_unclear_answer_waits_for_a_person(
    tmp_path: Path, respond: Callable[[httpx.Request], httpx.Response]
) -> None:
    store, platform = _open(tmp_path), Platform()
    oid = _order(store)
    platform.respond = respond
    assert _run(store, oid, platform, tmp_path).reason_code == "BUILD_TRIGGER_UNCERTAIN"
    platform.respond = None
    store.manual_action(oid, action="retry", actor="demo-op")
    assert _run(store, oid, platform, tmp_path).reason_code == "BUILD_TRIGGER_UNCERTAIN"
    assert platform.triggers == 1


@pytest.mark.parametrize(
    ("respond", "reason"),
    [
        (_raise(httpx.ConnectError("refused")), "BUILD_TRIGGER_FAILED"),
        (lambda _r: httpx.Response(400), "BUILD_TRIGGER_FAILED"),
        (lambda _r: httpx.Response(401), "BUILD_CREDENTIAL"),
        (lambda _r: httpx.Response(409), "BUILD_DISABLED"),
    ],
)
def test_clear_refusal_may_be_retried(
    tmp_path: Path, respond: Callable[[httpx.Request], httpx.Response], reason: str
) -> None:
    store, platform = _open(tmp_path), Platform()
    oid = _order(store)
    platform.respond = respond
    assert _run(store, oid, platform, tmp_path).reason_code == reason
    platform.respond = None
    store.manual_action(oid, action="retry", actor="demo-op")
    assert _run(store, oid, platform, tmp_path).external_ref == "DEMO-BUILD-0002"


def _uncertain(tmp_path: Path) -> tuple[OrderStore, Platform, str]:
    store, platform = _open(tmp_path), Platform()
    oid = _order(store)
    platform.respond = lambda _r: httpx.Response(504)
    _run(store, oid, platform, tmp_path)
    platform.respond = None
    return store, platform, oid


def test_person_attaches_the_build_they_found(tmp_path: Path) -> None:
    store, platform, oid = _uncertain(tmp_path)
    assert store.attach_build(oid, build_id=" DEMO-BUILD-0001 ", actor="demo-op").stage == Stage.BUILD
    after = _run(store, oid, platform, tmp_path)
    assert (after.reason_code, after.external_ref) == ("BUILD_TIMEOUT", "DEMO-BUILD-0001")
    assert platform.triggers == 1
    with pytest.raises(InvalidTransitionError):
        store.attach_build(oid, build_id="DEMO-BUILD-0002", actor="demo-op")


def test_attached_build_of_another_version_is_stopped(tmp_path: Path) -> None:
    store, platform, oid = _uncertain(tmp_path)
    platform.version = "DEMO-ABC-V9.9.9-20260101"
    store.attach_build(oid, build_id="DEMO-BUILD-0001", actor="demo-op")
    assert _run(store, oid, platform, tmp_path).reason_code == "BUILD_VERSION_MISMATCH"


def test_a_build_belongs_to_one_order(tmp_path: Path) -> None:
    store, _platform, oid = _uncertain(tmp_path)
    store.attach_build(oid, build_id="DEMO-BUILD-0001", actor="demo-op")
    other = _order(store, "DEMO-ABC-V1.2.4-20260101")
    store.effects.mark_unknown(store.effects.begin(other, TRIGGER_BUILD))
    store.fail_to_needs_action(other, reason_code="X", reason_message="x")
    with pytest.raises(ValueError, match="另一张发版单"):
        store.attach_build(other, build_id="DEMO-BUILD-0001", actor="demo-op")


def test_only_a_confirmed_rebuild_settles_an_unknown_trigger(tmp_path: Path) -> None:
    store, platform, oid = _uncertain(tmp_path)
    store.manual_action(oid, action="rollback", actor="demo-op")
    store.transition(oid, Stage.BUILD, actor="demo-op")
    assert _run(store, oid, platform, tmp_path).reason_code == "BUILD_TRIGGER_UNCERTAIN"
    assert platform.triggers == 1
    store.manual_action(oid, action="rebuild", actor="demo-op", confirm=True)
    assert _run(store, oid, platform, tmp_path).external_ref == "DEMO-BUILD-0002"


def test_rollback_after_a_known_build_starts_a_new_one(tmp_path: Path) -> None:
    store, platform = _open(tmp_path), Platform()
    oid = _order(store)
    _run(store, oid, platform, tmp_path)
    with pytest.raises(ValueError, match="DEMO-BUILD-0001"):
        store.manual_action(oid, action="rollback", actor="demo-op")
    store.manual_action(oid, action="rollback", actor="demo-op", confirm=True)
    store.transition(oid, Stage.BUILD, actor="demo-op")
    assert _run(store, oid, platform, tmp_path).external_ref == "DEMO-BUILD-0002"


def test_page_offers_the_two_ways_out_and_the_api_attaches(tmp_path: Path) -> None:
    app = create_app(PilotConfig(data_dir=tmp_path))
    services = app.state.services
    client = TestClient(app)
    login = client.post(
        "/api/login", json={"username": "admin", "password": services.initial_admin_password}
    ).json()
    headers = {"X-CSRF-Token": login["csrf_token"]}
    oid = _order(services.orders)
    effect = services.orders.effects.begin(oid, TRIGGER_BUILD)
    services.orders.effects.mark_unknown(effect)
    services.orders.fail_to_needs_action(
        oid, reason_code="BUILD_TRIGGER_UNCERTAIN", reason_message="demo"
    )
    page = client.get(f"/orders/{oid}").text
    assert "rp-attach-build-btn" in page
    assert 'data-action="rebuild"' in page
    assert 'data-action="retry"' not in page

    url = f"/api/orders/{oid}/attach-build"
    assert client.post(url, json={"build_id": "DEMO-BUILD-0001"}).status_code == 403
    assert client.post(url, json={"build_id": "../x"}, headers=headers).status_code == 400
    assert client.post(url, json={"build_id": "DEMO-BUILD-0001"}, headers=headers).status_code == 200
    latest = services.orders.effects.latest(oid, TRIGGER_BUILD)
    assert (latest.state, latest.external_ref) == (EffectState.CONFIRMED, "DEMO-BUILD-0001")
    assert client.post(url, json={"build_id": "DEMO-BUILD-0001"}, headers=headers).status_code == 409


def test_attaching_is_all_or_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, _platform, oid = _uncertain(tmp_path)

    def die(*_a: Any, **_k: Any) -> None:
        raise Killed

    monkeypatch.setattr(store, "_transition_in_tx", die)
    with pytest.raises(Killed):
        store.attach_build(oid, build_id="DEMO-BUILD-0001", actor="demo-op")
    monkeypatch.undo()
    latest = store.effects.latest(oid, TRIGGER_BUILD)
    assert latest is not None and latest.state == EffectState.UNKNOWN
    assert store.attach_build(oid, build_id="DEMO-BUILD-0001", actor="demo-op").stage == Stage.BUILD


def test_a_new_order_for_the_same_version_does_not_build_again_by_itself(tmp_path: Path) -> None:
    store, platform, first = _uncertain(tmp_path)
    store.manual_action(first, action="cancel", actor="demo-op")
    second = _order(store)
    stopped = _run(store, second, platform, tmp_path)
    assert stopped.reason_code == "BUILD_EXISTS_ELSEWHERE" and first in stopped.reason_message
    store.manual_action(second, action="retry", actor="demo-op")
    assert _run(store, second, platform, tmp_path).reason_code == "BUILD_EXISTS_ELSEWHERE"
    assert platform.triggers == 1

    store.attach_build(second, build_id="DEMO-BUILD-0001", actor="demo-op")
    assert _run(store, second, platform, tmp_path).external_ref == "DEMO-BUILD-0001"
    assert platform.triggers == 1
    store.manual_action(second, action="cancel", actor="demo-op")
    third = _order(store)
    assert _run(store, third, platform, tmp_path).evidence["build_id"] == "DEMO-BUILD-0001"
    # Handed on once more: the first order's settled record must not claim the id.
    store.attach_build(third, build_id="DEMO-BUILD-0001", actor="demo-op")
    assert _run(store, third, platform, tmp_path).external_ref == "DEMO-BUILD-0001"
    assert platform.triggers == 1
    store.manual_action(third, action="rebuild", actor="demo-op", confirm=True)
    assert _run(store, third, platform, tmp_path).external_ref == "DEMO-BUILD-0002"


def test_an_old_page_cannot_build_again(tmp_path: Path) -> None:
    store, platform = _open(tmp_path), Platform()
    oid = _order(store)
    _run(store, oid, platform, tmp_path)
    store.manual_action(oid, action="rebuild", actor="demo-a", confirm=True, seen_attempt=1)
    _run(store, oid, platform, tmp_path)
    with pytest.raises(InvalidTransitionError, match="刷新"):
        store.manual_action(oid, action="rebuild", actor="demo-b", confirm=True, seen_attempt=1)
    latest = store.effects.latest(oid, TRIGGER_BUILD)
    assert latest is not None and latest.state == EffectState.CONFIRMED
    assert platform.triggers == 2


def test_a_late_answer_does_not_undo_a_persons_decision(tmp_path: Path) -> None:
    store = _open(tmp_path)
    oid = _order(store)
    sending = store.effects.begin(oid, TRIGGER_BUILD)
    store.fail_to_needs_action(oid, reason_code="BUILD_TRIGGER_UNCERTAIN", reason_message="x")
    store.manual_action(oid, action="rebuild", actor="demo-op", confirm=True)
    assert store.effects.confirm(sending, "DEMO-BUILD-0001") is False
    store.record_unused_build(oid, build_id="DEMO-BUILD-0001", attempt=sending.attempt)
    assert "build_started_but_unused" in [e.action for e in store._audit.query(order_id=oid)]
    latest = store.effects.latest(oid, TRIGGER_BUILD)
    assert latest is not None and latest.state == EffectState.ABANDONED


def test_page_offers_to_carry_on_with_a_known_build(tmp_path: Path) -> None:
    app = create_app(PilotConfig(data_dir=tmp_path))
    services = app.state.services
    client = TestClient(app)
    client.post("/api/login", json={"username": "admin", "password": services.initial_admin_password})
    oid = _order(services.orders)
    # The sender stored the id, but the order had already been stopped as "unknown outcome".
    services.orders.effects.confirm(services.orders.effects.begin(oid, TRIGGER_BUILD), "DEMO-BUILD-0007")
    services.orders.fail_to_needs_action(oid, reason_code="BUILD_TRIGGER_UNCERTAIN", reason_message="x")
    page = client.get(f"/orders/{oid}").text
    assert "继续查构建 DEMO-BUILD-0007" in page and 'data-action="retry"' in page
    assert "会丢弃构建 DEMO-BUILD-0007" in page
    assert "rp-attach-build-btn" not in page


def _second_is_refused(data_dir: Path) -> bool:
    """Start the real program next to this process; the bad port ends it if it gets that far."""
    done = subprocess.run(
        [sys.executable, "-m", "pilot", "--data-dir", str(data_dir), "--port", "-1"],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert done.returncode != 0
    return "已有一个发版平台在运行" in done.stderr.decode("utf-8")


def test_a_second_copy_stops_before_touching_the_running_one(tmp_path: Path) -> None:
    services = create_app(PilotConfig(data_dir=tmp_path)).state.services
    store = services.orders
    oid = _order(store)
    assert store.try_lease(oid, owner=host_owner_prefix() + "first", seconds=300)
    assert _second_is_refused(tmp_path)
    assert (tmp_path / "instance.lock").read_bytes() == b""  # readable while held
    assert store.get_order(oid).stage == Stage.BUILD
    assert not store.try_lease(oid, owner="other", seconds=300)  # still held by the first
    services.shutdown()


def test_the_directory_is_free_after_a_stop_only_when_no_step_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    services = create_app(PilotConfig(data_dir=tmp_path / "idle")).state.services
    services.shutdown()
    assert not _second_is_refused(tmp_path / "idle")

    busy = create_app(PilotConfig(data_dir=tmp_path / "busy")).state.services
    running, finish = threading.Event(), threading.Event()

    def step(order: Order, _actor: str) -> Order:
        running.set()
        finish.wait(60)
        return order

    # Closing the database under a step that is writing crashes the whole process.
    monkeypatch.setattr(busy.db, "close", lambda: pytest.fail("closed under a running step"))
    monkeypatch.setattr(busy.pipeline, "run", step)
    busy.executor.submit(_order(busy.orders))
    assert running.wait(10)
    busy.shutdown()
    try:
        assert _second_is_refused(tmp_path / "busy")
    finally:
        finish.set()


@pytest.mark.parametrize(("filled_in", "logged"), [("DEMO-BUILD-0001", 0), ("DEMO-BUILD-0099", 1)])
def test_only_a_build_nobody_uses_is_logged_as_unused(
    tmp_path: Path, filled_in: str, logged: int
) -> None:
    store = _open(tmp_path)
    oid = _order(store)

    platform = Platform()

    def slow(_request: httpx.Request) -> httpx.Response:
        store.fail_to_needs_action(oid, reason_code="BUILD_TRIGGER_UNCERTAIN", reason_message="x")
        store.attach_build(oid, build_id=filled_in, actor="demo-op")
        return httpx.Response(200, json={"build_id": "DEMO-BUILD-0001"})

    platform.respond = slow
    _run(store, oid, platform, tmp_path)
    actions = [e.action for e in store._audit.query(order_id=oid)]
    assert actions.count("build_started_but_unused") == logged
