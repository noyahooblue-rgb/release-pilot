"""An order never stays in a running stage with nobody working on it (database errors, fast retries)."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_sub_versions import SOURCE, Release

from pilot.core import executor as executor_module
from pilot.core.state_machine import Order


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Release:
    monkeypatch.setattr(executor_module, "RETRY_WAITS_SEC", (0.02,), raising=False)
    return Release(tmp_path, monkeypatch)


def _fails(real: Callable[..., Any], times: int, calls: list[int]) -> Callable[..., Any]:
    def call(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) <= times:
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    return call


def _idle(release: Release) -> None:
    end = time.monotonic() + 30
    while not release.site.services.executor.is_idle():
        assert time.monotonic() < end, "the executor is still busy"
        time.sleep(0.01)


@pytest.mark.parametrize("name", ["try_lease", "get_order", "release_lease", "times_reopened"])
def test_a_database_error_does_not_leave_the_order_behind(
    release: Release, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    oid = release.to_build()
    _idle(release)
    executor, store = release.site.services.executor, release.store
    calls: list[int] = []

    class Flaky:
        """Only the executor sees the errors; the page has to keep working in this test."""

        def __getattr__(self, attr: str) -> Any:
            return broken if attr == name else getattr(store, attr)

    broken = _fails(getattr(store, name), 3, calls)
    monkeypatch.setattr(executor, "_store", Flaky())
    assert release.build(oid, SOURCE).status_code == 200
    _idle(release)
    assert len(calls) > 3
    assert store.get_order(oid).stage.value in ("NEEDS_ACTION", "PENDING_APPROVAL")


def test_a_failed_step_is_recorded_once_the_database_is_back_and_not_run_again(
    release: Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    oid = release.to_build()
    _idle(release)
    ran: list[str] = []

    def boom(order: Order, _actor: str) -> Order:
        ran.append(order.stage.value)
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(release.site.services.pipeline, "run", boom)
    calls: list[int] = []
    monkeypatch.setattr(
        release.store, "fail_to_needs_action", _fails(release.store.fail_to_needs_action, 3, calls)
    )
    assert release.build(oid, SOURCE).status_code == 200
    release.site.wait(oid, ran[0] if ran else "PACKAGE", "STEP_EXCEPTION")
    _idle(release)
    assert ran == ["PACKAGE"] and len(calls) == 4


def test_a_retry_that_lands_before_the_failure_is_read_back_still_runs(
    release: Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    oid = release.to_build()
    _idle(release)
    store, executor = release.store, release.site.services.executor
    retry = lambda: release.site.opener.post(f"/api/orders/{oid}/action", json={"action": "retry"})  # noqa: E731
    assert retry().status_code == 200
    _idle(release)
    real, runs = store.fail_to_needs_action, []

    def failing(*args: Any, **kwargs: Any) -> Order:
        stopped = real(*args, **kwargs)
        runs.append(1)
        if len(runs) > 1:
            return stopped
        store.manual_action(oid, action="retry", actor="opener")
        executor.submit(oid, actor="opener")
        return store.get_order(oid)

    monkeypatch.setattr(store, "fail_to_needs_action", failing)
    assert retry().status_code == 200
    _idle(release)
    assert len(runs) == 2 and store.get_order(oid).stage.value == "NEEDS_ACTION"


def test_stopping_the_service_ends_the_waiting(release: Release, monkeypatch: pytest.MonkeyPatch) -> None:
    oid = release.to_build()
    _idle(release)
    monkeypatch.setattr(executor_module, "RETRY_WAITS_SEC", (3600,), raising=False)
    executor = release.site.services.executor
    monkeypatch.setattr(release.store, "try_lease", _fails(release.store.try_lease, 99, []))
    assert release.build(oid, SOURCE).status_code == 200
    started = time.monotonic()
    executor.shutdown(wait=True)
    assert time.monotonic() - started < 30 and executor.is_idle()


def test_going_back_to_the_build_says_that_every_file_is_needed_again(release: Release) -> None:
    oid = release.to_ingest()
    page = release.site.opener.get(f"/orders/{oid}").text
    assert page.count("构建产物要全部重新上传，没改的也要。") == 3
    back = release.site.opener.post(f"/api/orders/{oid}/send-back", json={"step": "BUILD"})
    assert back.status_code == 200, back.text
    assert "没改的也要重新上传" in release.store.get_order(oid).reason_message
