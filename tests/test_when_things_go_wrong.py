"""What a person sees, and what stays safe, when the relay, a token or the disk gives out.

Found on 2026-12-26 by running the platform against the real relay:
an expired token was reported as changed content, a stopped relay and a full disk as raw English
errors, and the second of two orders pushing into one layer stopped instead of queueing.
"""

from __future__ import annotations

import errno
import socket
import sqlite3
from collections import namedtuple
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from fakes.version_relay import create_version_relay_app
from pilot.adapters.version_relay import RelayAuthError, RelayConflictError
from pilot.core.executor import StepExecutor
from pilot.core.state_machine import Order, OrderStore, Stage
from pilot.steps.ingest_and_publish import run_ingest_and_seal, run_publish_step
from tests.rb_acceptance_helpers import (
    ACTOR,
    RELAY_FULL,
    CountingRelay,
    ingest_order,
    make_store,
    reset_relay,
    serve,
)
from tests.test_manual_steps import Site, a_zip

FILES = {"exe/app.zip": b"DEMO bytes" * 64}
VERSION = "DEMO-ABC-V7.0"


@pytest.fixture(scope="module")
def relay_url() -> Iterator[str]:
    with serve(create_version_relay_app()) as url:
        yield url


def _approved(relay_url: str, tmp_path: Path) -> tuple[OrderStore, str]:
    """An order that is sealed in the relay and approved: the push is next."""
    reset_relay(relay_url)
    store, audit = make_store(tmp_path)
    oid = ingest_order(store, tmp_path / "work", VERSION, FILES)
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    sealed = run_ingest_and_seal(store, oid, relay, work_root=tmp_path / "work", actor=ACTOR, audit=audit)
    assert sealed.stage == Stage.PENDING_APPROVAL, sealed.reason_message
    store.approve(oid, approver="demo-approver", confirm_version_name=VERSION, reason="")
    return store, oid


def _push(store: OrderStore, oid: str, relay: CountingRelay, **limits: Any) -> Order:
    return run_publish_step(store, oid, relay, actor=ACTOR, sleep_fn=lambda _: None, **limits)


def _nobody_listens() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


class _ExpiredToken(CountingRelay):
    def get_version_status(self, path: str) -> dict[str, Any]:
        raise RelayAuthError("中转站认证失败：API 令牌已过期", status_code=401, code="token_expired")


class _BusyLayer(CountingRelay):
    """The real relay's answer while it pushes another order's versions of the same layer."""

    busy = 3

    def seal(self, **kwargs: Any) -> dict[str, Any]:
        if self.busy > 0:
            self.busy -= 1
            self.seal_calls.append(dict(kwargs))
            raise RelayConflictError("中转站状态冲突：正在发布", status_code=409, code="publishing")
        return super().seal(**kwargs)


def test_a_token_that_expires_after_the_approval_is_named(relay_url: str, tmp_path: Path) -> None:
    store, oid = _approved(relay_url, tmp_path)
    expired = _ExpiredToken(base_url=relay_url, token=RELAY_FULL)
    stopped = _push(store, oid, expired)
    assert (stopped.stage, stopped.reason_code) == (Stage.NEEDS_ACTION, "RELAY_AUTH_FAILED")
    assert "令牌已过期" in stopped.reason_message
    assert not expired.seal_calls


def test_the_second_order_of_a_layer_queues_behind_the_first(relay_url: str, tmp_path: Path) -> None:
    store, oid = _approved(relay_url, tmp_path)
    relay = _BusyLayer(base_url=relay_url, token=RELAY_FULL)
    done = _push(store, oid, relay)
    assert done.stage == Stage.PUBLISHED, f"{done.reason_code}: {done.reason_message}"
    assert len(relay.seal_calls) == 4, "three refusals and one push"


def test_queueing_ends_at_the_time_limit(relay_url: str, tmp_path: Path) -> None:
    store, oid = _approved(relay_url, tmp_path)
    relay = _BusyLayer(base_url=relay_url, token=RELAY_FULL)
    relay.busy = 1 << 30
    clock = iter(range(1 << 30))
    stopped = _push(store, oid, relay, timeout_sec=5, monotonic_fn=lambda: float(next(clock)))
    assert stopped.reason_code == "PUBLISH_WAITING" and "还没有开始推" in stopped.reason_message


@pytest.mark.parametrize("at_push", [False, True])
def test_a_stopped_relay_is_told_in_plain_words(relay_url: str, tmp_path: Path, at_push: bool) -> None:
    gone = CountingRelay(base_url=_nobody_listens(), token=RELAY_FULL)
    if at_push:
        store, oid = _approved(relay_url, tmp_path)
        stopped = _push(store, oid, gone)
    else:
        store, _ = make_store(tmp_path)
        oid = ingest_order(store, tmp_path / "work", VERSION, FILES)
        stopped = run_ingest_and_seal(store, oid, gone, work_root=tmp_path / "work", actor=ACTOR)
    assert (stopped.stage, stopped.reason_code) == (Stage.NEEDS_ACTION, "RELAY_UNREACHABLE")
    assert "连不上中转站" in stopped.reason_message and "Errno" not in stopped.reason_message


class _LostAnswer(CountingRelay):
    """The push starts, but its answer never arrives."""

    lose = True

    def seal(self, **kwargs: Any) -> dict[str, Any]:
        answer = super().seal(**kwargs)
        if self.lose:
            self.lose = False
            raise httpx.ReadTimeout("timed out")
        return answer


def test_a_push_whose_answer_is_lost_is_not_called_unsent(relay_url: str, tmp_path: Path) -> None:
    store, oid = _approved(relay_url, tmp_path)
    relay = _LostAnswer(base_url=relay_url, token=RELAY_FULL)
    stopped = _push(store, oid, relay)
    assert stopped.reason_code == "RELAY_UNREACHABLE"
    assert "可能已经开始推了" in stopped.reason_message and "不要直接中止" in stopped.reason_message


def test_an_order_that_was_stopped_meanwhile_is_left_alone_when_the_disk_is_full(tmp_path: Path) -> None:
    store, _ = make_store(tmp_path)
    oid = ingest_order(store, tmp_path / "work", VERSION, FILES)

    class Runner:
        def run(self, order: Order, actor: str) -> Order:
            store.transition(order.id, Stage.CANCELLED, actor=actor)
            _no_space()
            raise AssertionError

    executor = StepExecutor(store, Runner())
    future = executor.submit(oid)
    assert future is not None
    future.result(timeout=30)
    executor.shutdown()
    assert store.get_order(oid).stage == Stage.CANCELLED


def _no_space(*_: Any, **__: Any) -> Any:
    raise OSError(errno.ENOSPC, "No space left on device")


def _artifacts(site: Site) -> list[str]:
    return sorted(p.name for p in (site.services.config.work_dir / "artifacts").glob("*_manual_*"))


def test_too_little_room_is_refused_before_anything_is_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path)
    oid = site.to_build()
    site.wait(oid, "BUILD", "MANUAL_STEP")
    site.upload(site.opener, oid, "out.zip", a_zip())
    usage = namedtuple("usage", "total used free")(1, 1, 1024)
    with monkeypatch.context() as full:
        full.setattr("pilot.core.disk.shutil.disk_usage", lambda _: usage)
        full.setattr("pilot.steps.manual_results.shutil.copyfile", lambda *_: pytest.fail("copied"))
        refused = site.fill(site.opener, oid, "BUILD", build_id="DEMO-9", file="out.zip")
    assert refused.status_code == 507 and "磁盘满了" in refused.json()["message"]
    assert not _artifacts(site)
    assert site.fill(site.opener, oid, "BUILD", build_id="DEMO-9", file="out.zip").status_code == 200


def test_a_disk_that_fills_up_while_packaging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site = Site(tmp_path)
    oid = site.to_build()
    site.wait(oid, "BUILD", "MANUAL_STEP")
    site.upload(site.opener, oid, "out.zip", a_zip())
    with monkeypatch.context() as full:
        full.setattr("pilot.steps.package_release._inventory", _no_space)
        assert site.fill(site.opener, oid, "BUILD", build_id="DEMO-9", file="out.zip").status_code == 200
        site.wait(oid, "PACKAGE", "DISK_FULL")
    order = site.services.orders.get_order(oid)
    assert "磁盘满了" in order.reason_message and "Errno" not in order.reason_message
    assert not (site.services.config.work_dir / "packages" / f"pkg_{oid}").exists(), "half a package stays"
    assert site.opener.post(f"/api/orders/{oid}/action", json={"action": "retry"}).status_code < 300
    site.wait(oid, "INGEST", "MANUAL_STEP")


def test_a_database_without_room_answers_in_plain_words(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site = Site(tmp_path)
    small = sqlite3.connect(":memory:")
    small.execute("pragma max_page_count = 2")
    small.execute("create table t (x)")
    with pytest.raises(sqlite3.OperationalError) as real:
        small.execute("insert into t values (zeroblob(100000))")
    small.close()

    def full(*_: Any, **__: Any) -> Any:
        raise real.value

    monkeypatch.setattr(site.services.orders, "create_order", full)
    made = site.opener.post("/api/orders", json={"version_name": "DEMO-ABC-V1", "plan": {"batch": "B44"}})
    assert made.status_code == 507 and "磁盘满了" in made.json()["message"]


def test_a_page_opened_on_a_full_disk_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site = Site(tmp_path)
    monkeypatch.setattr(site.services.orders, "list_orders", _no_space)
    page = site.opener.get("/", headers={"accept": "text/html"})
    assert page.status_code == 507 and "服务器磁盘满了" in page.text and "Errno" not in page.text
