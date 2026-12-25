"""What keeps the platform usable over months: the queue, the token, the daily copy and the room on the disk."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Browser
from test_manual_steps import FEATURE, Site
from test_ui_consistency import DIALOG, HOST, Eyes, browser  # noqa: F401  (a fixture)
from test_when_things_go_wrong import (
    VERSION,
    _approved,
    _BusyLayer,
    _push,
    relay_url,  # noqa: F401  (a fixture)
)

from pilot.adapters.version_relay import VersionRelayError
from pilot.core.backup import KEEP, DailyBackup
from pilot.core.config import PilotConfig
from pilot.core.disk import is_disk_full
from pilot.core.executor import StepExecutor
from pilot.core.human_steps import HumanTask
from pilot.core.state_machine import (
    PUSH_ASKING,
    PUSH_QUEUED,
    PUSH_STOPPED,
    InvalidTransitionError,
    Order,
    OrderStore,
    Stage,
)
from pilot.steps.ingest_and_publish import run_publish_step
from tests.rb_acceptance_helpers import ACTOR, RELAY_FULL

# ---- waiting for the turn ----------------------------------------------------------------


def _endless(relay_url: str) -> _BusyLayer:  # noqa: F811
    relay = _BusyLayer(base_url=relay_url, token=RELAY_FULL)
    relay.busy = 1 << 30
    return relay


def test_a_person_can_end_the_waiting_and_go_on_later(relay_url: str, tmp_path: Path) -> None:  # noqa: F811
    store, oid = _approved(relay_url, tmp_path)
    relay = _endless(relay_url)
    asked: list[int] = []

    def stop_after_two(_seconds: float) -> None:
        asked.append(len(relay.seal_calls))
        assert store.get_order(oid).checkpoint == PUSH_QUEUED
        if len(asked) == 2:
            store.stop_waiting(oid, actor="demo-approver")

    stopped = run_publish_step(store, oid, relay, actor=ACTOR, sleep_fn=stop_after_two)
    assert (stopped.stage, stopped.reason_code, stopped.failed_stage) == (Stage.NEEDS_ACTION, PUSH_STOPPED, "PUBLISHING")
    assert "demo-approver" in stopped.reason_message
    assert len(relay.seal_calls) == 2, "asked again after the person said stop"
    assert sum(t.checkpoint == PUSH_QUEUED for t in store.list_transitions(oid)) == 1, "one line, not one for each look"

    relay.busy = 0
    store.manual_action(oid, action="retry", actor=ACTOR)
    assert _push(store, oid, relay).stage == Stage.PUBLISHED


def test_the_waiting_cannot_be_ended_once_the_push_is_asked_for(relay_url: str, tmp_path: Path) -> None:  # noqa: F811
    store, oid = _approved(relay_url, tmp_path)
    with pytest.raises(InvalidTransitionError):
        store.stop_waiting(oid, actor=ACTOR)  # approved, and not waiting for anybody
    refused: list[str] = []

    class Slow(_BusyLayer):
        def seal(self, **kwargs: Any) -> dict[str, Any]:
            if self.busy:
                return super().seal(**kwargs)
            # The person presses the button while the relay is taking the push in.
            person = threading.Thread(target=press)
            person.start()
            time.sleep(0.2)
            answer = super().seal(**kwargs)
            threads.append(person)
            return answer

    def press() -> None:
        try:
            store.stop_waiting(oid, actor=ACTOR)
        except InvalidTransitionError as exc:
            refused.append(str(exc))

    threads: list[threading.Thread] = []
    relay = Slow(base_url=relay_url, token=RELAY_FULL)
    relay.busy = 1
    done = _push(store, oid, relay)
    threads[0].join()
    assert done.stage == Stage.PUBLISHED and len(refused) == 1 and "不在排队" in refused[0]


def _ask_stop(store: OrderStore, oid: str, said: list[str]) -> None:
    try:
        said.append(store.stop_waiting(oid, actor="demo-approver").reason_message)
    except InvalidTransitionError as exc:
        said.append(str(exc))


class _NoAnswer(_BusyLayer):
    """First busy; then it takes the push in, and the answer is lost."""

    busy = 1

    def __init__(self, during: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.during = during

    def seal(self, **kwargs: Any) -> dict[str, Any]:
        if self.busy > 0:
            return super().seal(**kwargs)
        super().seal(**kwargs)
        self.during()
        raise httpx.ReadTimeout("no answer")


def test_the_waiting_cannot_be_ended_when_the_answer_is_lost(  # noqa: F811
    relay_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The person's click gets in between the lost answer and what is written about it."""
    store, oid = _approved(relay_url, tmp_path)
    said: list[str] = []
    relay = _NoAnswer(lambda: None, base_url=relay_url, token=RELAY_FULL)
    seen: list[str] = []

    def look(_store: OrderStore, order_id: str) -> threading.Lock:
        # Whoever comes to the gate after the request has left finds "asking", not "queued".
        if len(relay.seal_calls) == 2:
            seen.append(store.get_order(order_id).checkpoint)
        return gate(_store, order_id)

    gate = OrderStore.push_gate
    monkeypatch.setattr(OrderStore, "push_gate", look)
    stopped = _push(store, oid, relay)
    assert seen and set(seen) == {PUSH_ASKING}
    _ask_stop(store, oid, said)
    assert "不在排队" in said[0]
    assert "可能已经开始推了" in stopped.reason_message

    # Queued again after a retry: it is still not said that nothing was pushed.
    relay.busy = 1 << 30
    store.manual_action(oid, action="retry", actor=ACTOR)
    with monkeypatch.context() as nothing_out:
        nothing_out.setattr("pilot.steps.ingest_and_publish._missing", lambda *_: ([VERSION], False))
        again = run_publish_step(store, oid, relay, actor=ACTOR, sleep_fn=lambda _: _ask_stop(store, oid, said))
    assert "不要直接中止" in again.reason_message and "还没有开始推" not in again.reason_message


def test_a_cut_in_the_middle_of_asking_is_remembered(relay_url: str, tmp_path: Path) -> None:  # noqa: F811
    store, oid = _approved(relay_url, tmp_path)

    class PowerCut(BaseException):
        pass

    def cut() -> None:
        raise PowerCut

    relay = _NoAnswer(cut, base_url=relay_url, token=RELAY_FULL)
    with pytest.raises(PowerCut):
        _push(store, oid, relay)
    with pytest.raises(InvalidTransitionError):
        store.stop_waiting(oid, actor=ACTOR)
    store.update_checkpoint(oid, checkpoint=f"RESUMED_{PUSH_ASKING}")
    assert store.push_was_asked(oid)


@pytest.mark.parametrize("wrong", ["database", "no job", "not json"])
def test_a_push_taken_in_but_not_written_down_is_remembered(  # noqa: F811
    relay_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrong: str  # noqa: F811
) -> None:
    store, oid = _approved(relay_url, tmp_path)

    class Odd(_BusyLayer):
        busy = 0

        def seal(self, **kwargs: Any) -> dict[str, Any]:
            answer = super().seal(**kwargs)
            if wrong == "not json":
                raise ValueError("Expecting value")
            return {} if wrong == "no job" else answer

    class Runner:
        def run(self, order: Order, actor: str) -> Order:
            return run_publish_step(store, order.id, Odd(base_url=relay_url, token=RELAY_FULL), actor=actor)

    real = OrderStore.update_checkpoint

    def broken(self: OrderStore, order_id: str, **kwargs: Any) -> Order:
        if kwargs["checkpoint"] == "PUBLISH_TRIGGERED" and wrong == "database":
            raise sqlite3.OperationalError("database is locked")
        return real(self, order_id, **kwargs)

    monkeypatch.setattr(OrderStore, "update_checkpoint", broken)
    executor = StepExecutor(store, Runner())
    future = executor.submit(oid)
    assert future is not None
    future.result(timeout=30)
    executor.shutdown()
    assert store.get_order(oid).stage == Stage.NEEDS_ACTION and store.push_was_asked(oid)


def test_a_copy_made_while_asking_remembers_it(admin_site: Site, tmp_path: Path) -> None:
    from pilot.web.app import create_app

    store: OrderStore = admin_site.services.orders
    oid = store.create_order(version_name=VERSION, actor="opener", plan={}).id
    with admin_site.services.db.transaction() as conn:
        conn.execute("UPDATE orders SET stage = 'PUBLISHING', checkpoint = ? WHERE id = ?", (PUSH_ASKING, oid))
    backup = _backup(admin_site, Days())
    assert backup.run_if_due()
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    os.rename(backup.folder / "20260101" / "pilot.db", fresh / "pilot.db")
    services = create_app(PilotConfig(data_dir=fresh)).state.services
    assert services.orders.get_order(oid).reason_code == "RESTORED" and services.orders.push_was_asked(oid)
    services.shutdown()


def test_a_plain_no_is_not_taken_for_a_push(relay_url: str, tmp_path: Path) -> None:  # noqa: F811
    store, oid = _approved(relay_url, tmp_path)

    class Refuses(_BusyLayer):
        def seal(self, **kwargs: Any) -> dict[str, Any]:
            raise VersionRelayError("no", status_code=403, code="scope_denied")

    stopped = _push(store, oid, Refuses(base_url=relay_url, token=RELAY_FULL))
    assert stopped.stage == Stage.NEEDS_ACTION and not store.push_was_asked(oid)


def test_what_is_out_already_is_said_when_the_waiting_ends(  # noqa: F811
    relay_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    store, oid = _approved(relay_url, tmp_path)
    part = store.get_order(oid).plan["ingest"]
    parts = [{**part, "folder": f"V{x}", "files": []} for x in "YOM"]
    monkeypatch.setattr("pilot.steps.ingest_and_publish.package_parts", lambda _: parts)
    monkeypatch.setattr("pilot.steps.ingest_and_publish._missing", lambda *_: (["VM"], True))
    said: list[str] = []
    stopped = run_publish_step(
        store, oid, _endless(relay_url), actor=ACTOR, sleep_fn=lambda _: _ask_stop(store, oid, said)
    )
    assert stopped.reason_code == PUSH_STOPPED
    assert "已推送：VY、VO；没推送：VM" in stopped.reason_message
    assert "中止" not in stopped.reason_message and "还没有开始推" not in stopped.reason_message


def test_a_relay_that_starts_later_than_we_do(relay_url: str, tmp_path: Path) -> None:  # noqa: F811
    store, oid = _approved(relay_url, tmp_path)
    store.update_checkpoint(oid, checkpoint=f"RESUMED_{PUSH_QUEUED}")

    class Late(_BusyLayer):
        away = 3
        busy = 0

        def get_version_status(self, path: str) -> dict[str, Any]:
            if self.away:
                self.away -= 1
                raise httpx.ConnectError("not up yet")
            return super().get_version_status(path)

    assert _push(store, oid, Late(base_url=relay_url, token=RELAY_FULL)).stage == Stage.PUBLISHED


def test_the_relay_may_be_away_for_a_moment_while_an_order_waits(relay_url: str, tmp_path: Path) -> None:  # noqa: F811
    store, oid = _approved(relay_url, tmp_path)

    class Shaky(_BusyLayer):
        failures: list[Exception] = [httpx.ReadTimeout("slow"), VersionRelayError("x", status_code=502)]
        no_connection = 1

        def get_version_status(self, path: str) -> dict[str, Any]:
            if self.seal_calls and self.failures:
                raise self.failures.pop()
            return super().get_version_status(path)

        def seal(self, **kwargs: Any) -> dict[str, Any]:
            if self.seal_calls and self.no_connection:
                self.no_connection -= 1
                raise httpx.ConnectError("away")
            return super().seal(**kwargs)

    relay = Shaky(base_url=relay_url, token=RELAY_FULL)
    done = _push(store, oid, relay)
    assert done.stage == Stage.PUBLISHED, f"{done.reason_code}: {done.reason_message}"
    assert not relay.failures and not relay.no_connection


def test_a_relay_that_stays_away_ends_the_waiting(relay_url: str, tmp_path: Path) -> None:  # noqa: F811
    store, oid = _approved(relay_url, tmp_path)

    class Gone(_BusyLayer):
        def get_version_status(self, path: str) -> dict[str, Any]:
            if self.seal_calls:
                raise httpx.ConnectError("away")
            return super().get_version_status(path)

    stopped = _push(store, oid, Gone(base_url=relay_url, token=RELAY_FULL))
    assert (stopped.stage, stopped.reason_code) == (Stage.NEEDS_ACTION, "RELAY_UNREACHABLE")


def test_no_push_is_begun_while_the_service_stops(relay_url: str, tmp_path: Path) -> None:  # noqa: F811
    store, oid = _approved(relay_url, tmp_path)
    relay = _BusyLayer(base_url=relay_url, token=RELAY_FULL)
    relay.busy = 1
    going = threading.Event()
    left = run_publish_step(
        store, oid, relay, actor=ACTOR, sleep_fn=lambda _: going.set(), stopping=going.is_set
    )
    assert left.stage == Stage.PUBLISHING and len(relay.seal_calls) == 1, "pushed although the service stops"
    assert _push(store, oid, relay).stage == Stage.PUBLISHED, "and it goes on after the start"


def test_a_stopping_service_does_not_wait_for_a_push(tmp_path: Path) -> None:
    site = Site(tmp_path)
    pause = threading.Thread(target=site.services.pipeline._pause, args=(60,))
    pause.start()
    site.services.shutdown()
    pause.join(timeout=5)
    assert not pause.is_alive()


# ---- the day the token ends --------------------------------------------------------------


@pytest.fixture
def admin_site(tmp_path: Path) -> Site:
    site = Site(tmp_path, human_tasks=(HumanTask("report", "提交报单", "DONE"),))
    site.services.auth.create_user(username="boss", password="DemoPassword123!", role="admin")
    site.boss = site.login("boss")  # type: ignore[attr-defined]
    return site


def _token(site: Site, day: str) -> httpx.Response:
    body = {"system": "version_relay", "secret": "demo-token", "endpoint": "http://127.0.0.1:1", "expires_on": day}
    return site.boss.post("/api/settings/credentials", json=body)  # type: ignore[attr-defined,no-any-return]


def _in_days(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


def test_everybody_is_told_before_the_token_ends(admin_site: Site) -> None:
    said = "中转站的令牌"
    assert said not in admin_site.opener.get("/").text
    assert _token(admin_site, _in_days(15)).status_code == 200
    assert said not in admin_site.opener.get("/").text
    assert _token(admin_site, _in_days(14)).status_code == 200
    page = admin_site.opener.get("/").text
    assert said in page and "还有 14 天" in page
    assert said not in _login_page(admin_site)
    assert "还有 14 天" in admin_site.boss.get("/settings").text  # type: ignore[attr-defined]


def _login_page(site: Site) -> str:
    from fastapi.testclient import TestClient

    return TestClient(site.app).get("/").text


def test_a_token_without_a_day_counts_as_ninety_days(admin_site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pilot.core.credentials.utc_now_iso", lambda: (datetime.now().astimezone() - timedelta(days=80)).isoformat())
    answer = _token(admin_site, "")
    assert answer.json()["expires_on"] == _in_days(10) and answer.json()["expiry_guessed"]
    page = admin_site.opener.get("/").text
    assert "还有 10 天" in page and "按 90 天算" in page


@pytest.mark.parametrize("day", ["2026/1/1", "明年", _in_days(-1), _in_days(400)])
def test_a_wrong_day_is_refused_and_nothing_is_stored(admin_site: Site, day: str) -> None:
    refused = _token(admin_site, day)
    assert refused.status_code == 400 and ("到期日" in refused.json()["detail"])
    assert admin_site.services.credentials.get_secret("version_relay") is None


# ---- the daily copy ----------------------------------------------------------------------


class Days:
    def __init__(self) -> None:
        self.today = datetime(2026, 1, 1, 9, 0)

    def __call__(self) -> datetime:
        return self.today


def _backup(site: Site, days: Days) -> DailyBackup:
    cfg: PilotConfig = site.services.config
    return DailyBackup(
        cfg.data_dir, db_path=cfg.db_path, credentials_dir=cfg.credentials_dir, site_dir=cfg.site_config_dir, now=days
    )


def test_a_copy_a_day_that_the_service_can_start_from(admin_site: Site, tmp_path: Path) -> None:
    _token(admin_site, _in_days(60))
    oid = admin_site.open_order()
    days = Days()
    backup = _backup(admin_site, days)
    assert backup.latest() == ""
    assert backup.run_if_due() and not backup.run_if_due(), "once a day"
    assert backup.latest() == "2026-01-01" and not backup.problem
    copy = backup.folder / "20260101"
    assert sorted(p.name for p in copy.iterdir()) == ["credentials", "pilot.db", "site"]
    assert (copy / "site" / "package-template.yaml").is_file()

    # Put it where a new data directory is, as the manual says.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    for part in ("pilot.db", "credentials"):
        os.rename(copy / part, fresh / part)
    from pilot.web.app import create_app

    services = create_app(PilotConfig(data_dir=fresh)).state.services
    with services.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0, "somebody is still signed in"
    assert services.orders.get_order(oid).id == oid
    assert services.credentials.get_secret("version_relay").secret == "demo-token"
    services.shutdown()


def test_nothing_goes_on_by_itself_after_a_restore(admin_site: Site, tmp_path: Path) -> None:
    """The order may have been cancelled after the copy was made; a push cannot be taken back."""
    from pilot.web.app import create_app

    store: OrderStore = admin_site.services.orders
    plan = {"approval": {"approved_by": "approver"}, "ingest": {"layer_path": "D/B/T", "target_path": "D/B/T/x"}}
    ids = {}
    for stage in (Stage.PUBLISHING, Stage.BUILD, Stage.PENDING_APPROVAL):
        oid = store.create_order(version_name=f"DEMO-ABC-{stage}", actor="opener", plan=plan).id
        with admin_site.services.db.transaction() as conn:
            conn.execute("UPDATE orders SET stage = ? WHERE id = ?", (stage.value, oid))
        ids[stage] = oid
    backup = _backup(admin_site, Days())
    assert backup.run_if_due()
    assert store.hold_restored() == 0, "the running service is not marked, only the copy"

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    os.rename(backup.folder / "20260101" / "pilot.db", fresh / "pilot.db")
    for start in range(2):
        services = create_app(PilotConfig(data_dir=fresh)).state.services
        for stage in (Stage.PUBLISHING, Stage.BUILD):
            order = services.orders.get_order(ids[stage])
            assert (order.stage, order.reason_code, order.failed_stage) == (Stage.NEEDS_ACTION, "RESTORED", stage.value)
            assert "2026-01-01" in order.reason_message
        assert services.orders.get_order(ids[Stage.PENDING_APPROVAL]).stage == Stage.PENDING_APPROVAL
        held = [e for e in services.audit.query() if e.action == "restored"]
        assert len(held) == 1, f"once, not at start {start + 1}"
        services.shutdown()


def test_an_old_copy_that_cannot_go_is_named_and_tried_again(
    admin_site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = Days()
    backup = _backup(admin_site, days)
    backup.folder.mkdir()
    for n in range(20, 20 + KEEP):
        (backup.folder / f"202512{n}").mkdir()

    def in_use(_path: Path) -> None:
        raise PermissionError(13, "in use")

    with monkeypatch.context() as busy:
        busy.setattr("pilot.core.backup.shutil.rmtree", in_use)
        assert backup.run_if_due()
    assert "已经做好" in backup.problem and "没有备份成" not in backup.problem
    assert not backup.run_if_due() and not backup.problem, "an hour later, with today's copy there"
    assert not (backup.folder / "20251220").exists() and (backup.folder / "20260101").is_dir()


def test_copies_from_a_wrong_clock_do_not_push_out_the_new_ones(admin_site: Site) -> None:
    days = Days()
    backup = _backup(admin_site, days)
    backup.folder.mkdir()
    for n in range(1, KEEP + 1):
        (backup.folder / f"2027030{n}").mkdir()
    (backup.folder / ".20251230.part").mkdir()
    assert backup.run_if_due() and not backup.run_if_due()
    assert backup.latest() == "2026-01-01"
    names = sorted(p.name for p in backup.folder.iterdir())
    assert names == ["20260101", *(f"2027030{n}" for n in range(1, KEEP + 1))]


def test_a_file_that_was_not_copied_well_is_no_backup(admin_site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    _token(admin_site, _in_days(60))
    backup = _backup(admin_site, Days())
    real = Path.read_bytes

    def empty_copy(path: Path) -> bytes:
        return b"" if ".part" in str(path) else real(path)

    with monkeypatch.context() as cut:
        cut.setattr(Path, "read_bytes", empty_copy)
        assert not backup.run_if_due()
    assert backup.latest() == "" and backup.problem and not list(backup.folder.iterdir())


def test_seven_copies_stay_and_nothing_else_is_touched(admin_site: Site) -> None:
    days = Days()
    backup = _backup(admin_site, days)
    backup.folder.mkdir()
    for other in ("20260101-mine", "keep me"):
        (backup.folder / other).mkdir()
    for _ in range(KEEP + 3):
        assert backup.run_if_due()
        days.today += timedelta(days=1)
    names = sorted(p.name for p in backup.folder.iterdir())
    assert names == ["20260101-mine", *(f"202601{n:02}" for n in range(4, 11)), "keep me"]


def test_a_copy_that_fails_leaves_the_old_ones_and_says_so(admin_site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    days = Days()
    backup = _backup(admin_site, days)
    assert backup.run_if_due()
    days.today += timedelta(days=1)

    def broken(_self: DailyBackup, target: Path, _day: str) -> None:
        target.write_bytes(b"half")
        raise sqlite3.DatabaseError("malformed")

    with monkeypatch.context() as bad:
        bad.setattr(DailyBackup, "_copy_db", broken)
        assert not backup.run_if_due()
    assert [p.name for p in backup.folder.iterdir()] == ["20260101"] and "没有备份成" in backup.problem

    admin_site.services.backup = backup
    assert "自动备份有问题" in admin_site.boss.get("/").text  # type: ignore[attr-defined]
    assert "自动备份有问题" not in admin_site.opener.get("/").text, "only an administrator can do something"
    (backup.folder / ".20260102.part").mkdir()  # and one that was cut off
    assert backup.run_if_due() and not backup.problem
    assert sorted(p.name for p in backup.folder.iterdir()) == ["20260101", "20260102"]


# ---- room on the disk --------------------------------------------------------------------


def _finished(site: Site, version: str, days_ago: int, *, reported: bool = True, stage: Stage = Stage.PUBLISHED) -> Order:
    store: OrderStore = site.services.orders
    oid = store.create_order(version_name=version, actor="opener", plan={}).id
    plan = {"tasks": {"report": {"by": "opener", "result": "DEMO-1"}}} if reported else {}
    store.update_plan(oid, plan=plan, actor="opener")
    work = site.services.config.work_dir
    for place in (f"inbox/{oid}/a.zip", f"artifacts/{oid}_manual_1.zip", f"packages/pkg_{oid}/v/b.jar", f"evidence/{oid}/c.png"):
        (work / place).parent.mkdir(parents=True, exist_ok=True)
        (work / place).write_bytes(b"x" * 1000)
    then = (datetime.now().astimezone() - timedelta(days=days_ago)).astimezone(tz=None)
    from datetime import UTC

    with site.services.db.transaction() as conn:
        conn.execute("UPDATE orders SET stage = ?, updated_at = ? WHERE id = ?", (stage.value, then.astimezone(UTC).isoformat(), oid))
    return store.get_order(oid)


def _files(site: Site, order: Order) -> int:
    return sum(order.id in str(p) for p in site.services.config.work_dir.rglob("*") if p.is_file())


def _clean(client: Any, *orders: tuple[str, int]) -> httpx.Response:
    return client.post("/api/settings/cleanup", json={"orders": [{"order_id": o, "size": s} for o, s in orders]})  # type: ignore[no-any-return]


def test_only_what_ended_long_ago_is_offered_and_only_what_is_chosen_goes(admin_site: Site) -> None:
    boss = admin_site.boss  # type: ignore[attr-defined]
    old = _finished(admin_site, "DEMO-ABC-V1", 91)
    other = _finished(admin_site, "DEMO-ABC-V2", 200)
    keep = [
        _finished(admin_site, "DEMO-ABC-V3", 89),
        _finished(admin_site, "DEMO-ABC-V4", 200, reported=False),
        _finished(admin_site, "DEMO-ABC-V5", 200, stage=Stage.CANCELLED),
        _finished(admin_site, "DEMO-ABC-V6", 200, stage=Stage.NEEDS_ACTION),
        _finished(admin_site, "DEMO-ABC-V7", 200, stage=Stage.PENDING_APPROVAL),
    ]
    offered = {x.order_id for x in admin_site.services.cleaner.leftovers()}
    assert offered == {old.id, other.id}
    assert "rp-cleanup-form" in boss.get("/settings").text
    assert _files(admin_site, old) == 4, "looking removes nothing"

    for person in (admin_site.opener, admin_site.approver):
        assert "rp-cleanup-card" not in person.get("/settings").text
        assert _clean(person, (old.id, 4000)).status_code == 403
    for wrong in ((keep[1].id, 4000), ("../../x", 0), (old.id, 3999)):
        assert _clean(boss, (old.id, 4000), wrong).status_code == 409, wrong
    assert _clean(boss).status_code == 400
    assert _files(admin_site, old) == 4, "one wrong order and nothing at all is removed"

    assert _clean(boss, (old.id, 4000)).json() == {"stayed": []}
    assert _files(admin_site, old) == 0
    assert all(_files(admin_site, o) == 4 for o in (other, *keep))
    assert admin_site.services.orders.get_order(old.id) == old, "the order stays as it was"
    record = [e for e in admin_site.services.audit.query(order_id=old.id) if e.action == "cleanup_files"]
    assert [(e.actor, e.detail) for e in record] == [("boss", {"files": 4, "bytes": 4000})]
    assert "清理" in admin_site.opener.get(f"/orders/{old.id}").text
    assert _clean(boss, (old.id, 4000)).status_code == 409, "a second click from an old page"


def test_a_link_in_the_work_directory_is_not_followed(admin_site: Site, tmp_path: Path) -> None:
    order = _finished(admin_site, "DEMO-ABC-V1", 100)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_bytes(b"x")
    work = admin_site.services.config.work_dir
    try:
        (work / "packages" / f"pkg_{order.id}" / "link").symlink_to(outside, target_is_directory=True)
        (work / "artifacts" / f"{order.id}_link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this account may not make links")
    assert _clean(admin_site.boss, (order.id, 4000)).status_code == 200  # type: ignore[attr-defined]
    assert (outside / "precious").is_file()


def test_a_file_in_use_is_reported_and_offered_again(admin_site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    order = _finished(admin_site, "DEMO-ABC-V1", 100)
    with monkeypatch.context() as busy:

        def in_use(_path: Path) -> None:
            raise PermissionError(13, "in use")

        busy.setattr(Path, "unlink", in_use)
        busy.setattr("pilot.core.cleanup.shutil.rmtree", in_use)
        assert _clean(admin_site.boss, (order.id, 4000)).json() == {"stayed": ["DEMO-ABC-V1"]}  # type: ignore[attr-defined]
    assert [x.order_id for x in admin_site.services.cleaner.leftovers()] == [order.id]


def test_both_errors_of_windows_mean_a_full_disk() -> None:
    odd = OSError(22, "The disk is full")
    assert not is_disk_full(odd)
    odd.winerror = 39  # type: ignore[attr-defined]
    assert is_disk_full(odd)


# ---- how it looks ------------------------------------------------------------------------


@pytest.fixture
def looking(admin_site: Site, browser: Browser) -> Iterator[tuple[Site, Eyes, Eyes]]:  # noqa: F811
    eyes = [Eyes(browser, c) for c in (admin_site.boss, admin_site.opener)]  # type: ignore[attr-defined]
    yield admin_site, eyes[0], eyes[1]
    for e in eyes:
        e.close()


def test_the_pages_with_all_of_it(looking: tuple[Site, Eyes, Eyes]) -> None:
    site, boss, opener = looking
    boss.look("nothing to clean", "/settings", "现在没有可以清理的")
    _token(site, _in_days(3))
    site.services.backup.problem = "没有备份成（OSError）"
    old = _finished(site, "DEMO-ABC-APP-WITH-A-VERY-LONG-NAME_V01.1_B44.12", 120)
    _finished(site, "DEMO-ABC-V2", 120)
    boss.look("everything at once", "/settings", "还有 3 天")
    boss.look("the reminders of the list", "/", "自动备份有问题")
    opener.look("the reminder of the token", "/", "还有 3 天")

    page = boss.page
    page.goto(HOST + "/settings")
    assert page.locator("#rp-cleanup-sum").inner_text() == "选了 2 张单，共 8 KB"
    page.locator(f'input[value="{old.id}"]').uncheck()
    assert page.locator("#rp-cleanup-sum").inner_text() == "选了 1 张单，共 4 KB"
    page.locator(f'input[value="{old.id}"]').check()
    page.locator('input[name="order"]').last.uncheck()
    page.get_by_role("button", name="清理选中的").click()
    page.locator(".modal").wait_for()
    assert page.evaluate(DIALOG) == []
    page.keyboard.press("Escape")
    page.locator(".modal").wait_for(state="detached")
    assert _files(site, old) == 4, "leaving the dialog removes nothing"
    page.get_by_role("button", name="清理选中的").click()
    with page.expect_navigation():
        page.locator(".modal .btn-danger").click()
    assert sum(1 for _ in site.services.cleaner.leftovers()) == 1


def test_the_page_of_an_order_in_the_queue(looking: tuple[Site, Eyes, Eyes]) -> None:
    site, _, opener = looking
    store: OrderStore = site.services.orders
    layer = {"ingest": {"layer_path": "DEMO/B44/DEMO-ABC", "target_path": "DEMO/B44/DEMO-ABC/x"}}

    def pushing(version: str, checkpoint: str) -> str:
        oid = store.create_order(version_name=version, actor="opener", plan=layer).id
        with site.services.db.transaction() as conn:
            conn.execute("UPDATE orders SET stage = 'PUBLISHING', checkpoint = ? WHERE id = ?", (checkpoint, oid))
        return oid

    waits = pushing(FEATURE, PUSH_QUEUED)
    opener.look("nobody of ours pushes", f"/orders/{waits}", "同一个目录里别的版本")
    pushing(VERSION, "PUBLISH_TRIGGERED")
    opener.look("in the queue", f"/orders/{waits}", f"正在等 {VERSION} 推完")
    opener.look("the list with a queue", "/", "排队等推送")
    opener.page.goto(f"{HOST}/orders/{waits}")
    with opener.page.expect_navigation():
        opener.page.get_by_role("button", name="停止排队").click()
    assert store.get_order(waits).reason_code == PUSH_STOPPED
    opener.look("taken out of the queue", f"/orders/{waits}", "继续推送")
    assert opener.page.locator("#rp-stop-waiting").count() == 0
