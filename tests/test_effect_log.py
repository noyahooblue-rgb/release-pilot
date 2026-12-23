"""A build must be triggered at most once, wherever the process dies or the network fails."""

from __future__ import annotations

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
    store.manual_action(oid, action="rollback", actor="demo-op")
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
