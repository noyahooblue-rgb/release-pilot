"""What only shows once whole batches follow each other: found by rehearsing two of them at full size."""

from __future__ import annotations

from typing import Any

import pytest
from test_sub_versions import BASE, LAYER, VM, VO, VY
from test_summary_release import FORMAL, Pair, SummaryRelease, form

from pilot.adapters.version_relay import VersionRelayError
from pilot.core.sanitize import SecretRedactor

__all__ = ["pair", "release"]
from test_summary_release import pair, release

#: Opened under batch B45; the archives of these tests are made for names that end like this.
OTHER = "DEMO-ABC-APP_V01.3_B44"


def cancel(release: SummaryRelease, oid: str) -> None:
    answer = release.site.opener.post(f"/api/orders/{oid}/action", json={"action": "cancel", "confirm": True})
    assert answer.status_code == 200, answer.text


def reopened(release: SummaryRelease, version: str = BASE) -> str:
    """The order of a version that was cancelled before, with a new build, up to the relay."""
    oid = release.open(version)
    release.to_build(oid)
    release.fill(oid, "BUILD", builds=release.builds(oid))
    return oid


# ---- build numbers -----------------------------------------------------------------


def test_the_pipelines_of_a_new_batch_count_from_one_again(release: SummaryRelease) -> None:
    first = release.open()
    release.to_build(first)
    used = release.builds(first)
    release.fill(first, "BUILD", builds=used)
    release.site.wait(first, "INGEST", "HUMAN_TASK")

    def with_the_same_numbers(version: str, batch: str) -> tuple[str, dict[str, Any]]:
        oid = release.open(version, plan={"batch": batch})
        release.to_build(oid)
        builds = release.builds(oid)
        for pipeline in ("source", "script"):
            builds[pipeline]["build_id"] = used[pipeline]["build_id"]
        return oid, builds

    same_batch, builds = with_the_same_numbers("DEMO-ABC-APP_V01.2_B44", "b44 ")
    assert "另一张发版单" in release.refused(same_batch, "BUILD", builds=builds)
    next_batch, builds = with_the_same_numbers(OTHER, "B45")
    release.fill(next_batch, "BUILD", builds=builds)
    release.site.wait(next_batch, "INGEST", "HUMAN_TASK")
    for oid in (first, next_batch):
        kept = release.store.effects.latest(oid, "trigger_build:source")
        assert kept is not None and (kept.state.value, kept.external_ref) == ("CONFIRMED", used["source"]["build_id"])


# ---- cancelled after the upload ----------------------------------------------------


def test_a_cancelled_version_opened_again_asks_to_remove_its_old_files_and_goes_on(release: SummaryRelease) -> None:
    cancel(release, release.to_uploaded())
    oid = reopened(release)
    release.site.wait(oid, "INGEST", "RELAY_OLD_CONTENT")
    message = release.store.get_order(oid).reason_message
    assert all(v in message for v in (VY, VO, VM)) and not release.relay.sealed

    release.relay.stored.clear()  # a person removed the three directories
    release.retry(oid)
    release.site.wait(oid, "INGEST", "HUMAN_TASK")
    for task in ("developer_check", "start_check"):
        assert release.record(oid, task) == 200
    release.approve_ready(oid)
    assert len(release.relay.sealed) == 3


def test_what_a_cancelled_order_left_behind_is_remembered_however_often(release: SummaryRelease) -> None:
    cancel(release, release.to_uploaded())
    second = release.open()  # cancelled before it had a package of its own
    cancel(release, second)
    left = release.store.get_order(release.open()).plan["relay_leftover"]
    assert left == sorted(f"{LAYER}/{v}" for v in (VY, VO, VM))


def test_files_of_a_cancelled_version_are_not_sealed_with_another(release: SummaryRelease) -> None:
    cancel(release, release.to_uploaded())
    other = release.to_uploaded("DEMO-ABC-APP_V01.2_B44")
    for task in ("developer_check", "start_check"):
        assert release.record(other, task) == 200
    release.site.wait(other, "INGEST", "LAYER_BEING_CHECKED")
    message = release.store.get_order(other).reason_message
    assert "已经中止" in message and "删掉" in message and not release.relay.sealed


def test_reopened_with_fewer_letters_does_not_ask_to_remove_its_own_upload(release: SummaryRelease) -> None:
    cancel(release, release.to_uploaded())
    oid = release.open(BASE, letters=["Y"])
    release.to_build(oid)
    builds = release.builds(oid)
    builds["config"]["files"] = {"Y": "conf_Y.zip"}
    release.fill(oid, "BUILD", builds=builds)
    release.site.wait(oid, "INGEST", "RELAY_OLD_CONTENT")
    del release.relay.stored[f"{LAYER}/{VY}"]
    release.retry(oid)
    release.site.wait(oid, "INGEST", "HUMAN_TASK")
    for task in ("developer_check", "start_check"):
        assert release.record(oid, task) == 200
    # O and M of the cancelled order are still there, so it has to be about those.
    release.site.wait(oid, "INGEST", "LAYER_BEING_CHECKED")
    for v in (VO, VM):
        del release.relay.stored[f"{LAYER}/{v}"]
    release.retry(oid)
    release.approve_ready(oid)


def test_a_cancelled_order_that_was_checked_is_not_sealed_along(
    release: SummaryRelease, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, seal = release.to_uploaded(), release.relay.seal

    def away(**_: Any) -> None:
        raise VersionRelayError("网络中断")

    monkeypatch.setattr(release.relay, "seal", away)
    for task in ("developer_check", "start_check"):
        assert release.record(first, task) == 200
    release.site.wait(first, "INGEST", "RELAY_ERROR")
    monkeypatch.setattr(release.relay, "seal", seal)
    cancel(release, first)
    other = release.to_uploaded("DEMO-ABC-APP_V01.2_B44")
    for task in ("developer_check", "start_check"):
        assert release.record(other, task) == 200
    release.site.wait(other, "INGEST", "LAYER_BEING_CHECKED")


def test_an_old_directory_written_in_another_case_is_the_same(release: SummaryRelease) -> None:
    cancel(release, release.to_uploaded())
    oid = reopened(release)
    release.site.wait(oid, "INGEST", "RELAY_OLD_CONTENT")
    order = release.store.get_order(oid)
    left = [p.casefold() for p in order.plan["relay_leftover"]]  # as if the batch had been typed as b44
    release.store.update_plan(oid, plan={**order.plan, "relay_leftover": left})
    release.retry(oid)
    release.site.wait(oid, "INGEST", "RELAY_OLD_CONTENT")
    release.relay.stored.clear()
    release.retry(oid)
    release.site.wait(oid, "INGEST", "HUMAN_TASK")
    assert release.store.get_order(oid).plan["relay_leftover"] == []


def test_a_version_that_was_opened_again_and_checked_does_not_hold_up_others(release: SummaryRelease) -> None:
    cancel(release, release.to_uploaded())
    again = reopened(release)
    release.site.wait(again, "INGEST", "RELAY_OLD_CONTENT")
    release.relay.stored.clear()
    release.retry(again)
    release.site.wait(again, "INGEST", "HUMAN_TASK")
    other = release.to_uploaded("DEMO-ABC-APP_V01.2_B44")
    for oid in (again, other):
        for task in ("developer_check", "start_check"):
            assert release.record(oid, task) == 200
        if oid == again:
            release.site.wait(oid, "INGEST", "LAYER_BEING_CHECKED")
    release.approve_ready(other)


def test_a_batch_written_in_another_case_is_the_same_directory(release: SummaryRelease) -> None:
    release.to_uploaded()  # not checked yet
    other = release.open("DEMO-ABC-APP_V01.2_B44", plan={"batch": "b44"})
    release.to_build(other)
    release.fill(other, "BUILD", builds=release.builds(other))
    release.site.wait(other, "INGEST", "HUMAN_TASK")
    for task in ("developer_check", "start_check"):
        assert release.record(other, task) == 200
    release.site.wait(other, "INGEST", "LAYER_BEING_CHECKED")
    assert not release.relay.sealed


# ---- the relay lost what was uploaded ----------------------------------------------


def test_a_directory_removed_after_the_upload_is_uploaded_again(release: SummaryRelease) -> None:
    oid = release.to_uploaded()
    del release.relay.stored[f"{LAYER}/{VO}"]
    release.relay.sent.clear()
    for task in ("developer_check", "start_check"):
        assert release.record(oid, task) == 200
    release.approve_ready(oid)
    assert VO in release.relay.sent and f"{LAYER}/{VO}" in release.relay.sealed


# ---- the checks before sealing -----------------------------------------------------


def test_two_checks_can_be_recorded_right_after_each_other(release: SummaryRelease) -> None:
    oid = release.to_uploaded()
    before = len(release.store.list_transitions(oid))
    assert release.record(oid, "developer_check") == 200
    order = release.store.get_order(oid)  # at once: nothing runs in between
    assert (order.failed_stage, order.reason_code) == ("INGEST", "HUMAN_TASK")
    assert "启动验证" in order.reason_message and "开发核对" not in order.reason_message
    assert len(release.store.list_transitions(oid)) == before
    assert release.record(oid, "start_check") == 200
    release.approve_ready(oid)


# ---- what was typed is kept as it was ----------------------------------------------


@pytest.mark.parametrize("name", [r"db\b44\demo-core\a.sql", r"\\demo-share\db\b44\a.sql", r"D:\work\a.sql", r'db\b44\a "1".sql'])
def test_paths_and_quotes_in_the_summary_come_back_as_they_were(release: SummaryRelease, name: str) -> None:
    oid = release.open()
    summary = form(sql="DEMO-2", modules="demo-core", files=f"{name},conf/a.yml")
    release.fill(oid, "COLLECT_PLAN", summary=summary)
    release.site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
    plan = release.store.get_order(oid).plan
    assert plan["summary_input"] == summary
    assert name.replace("\\", "/").lstrip("/") in plan["form"]["files"] and "conf/a.yml" in plan["form"]["files"]


def test_secrets_are_still_hidden_in_every_text_of_a_structure(tmp_path: Any) -> None:
    redactor = SecretRedactor()
    redactor.register_secret('demo"quoted\\secret')
    redactor.register_server_dir(tmp_path)
    value = {
        "a": ['x demo"quoted\\secret y', 'token="abc" and password=demo1', 7, None, True],
        "b": {"c": f"{tmp_path}/x and D:\\data\\y"},
    }
    hidden = redactor.redact_all(value, scrub_paths=True)
    assert hidden["a"][0] == "x [REDACTED] y" and hidden["a"][2:] == [7, None, True]
    assert "abc" not in hidden["a"][1] and "demo1" not in hidden["a"][1]
    assert str(tmp_path) not in hidden["b"]["c"] and "D:" not in hidden["b"]["c"]
    kept = redactor.redact_all(value)
    assert "D:\\data\\y" in kept["b"]["c"] and "demo1" not in str(kept) and "quoted" not in str(kept)


# ---- the last functional version ---------------------------------------------------


def test_the_last_functional_version_must_have_every_letter_of_the_batch(pair: Pair) -> None:
    release = pair.release
    release.fill(release.open(BASE), "COLLECT_PLAN", summary=form())
    last = release.open(BASE + ".01", letters=["M"])
    why = release.refused(last, "COLLECT_PLAN", summary=form(), formal_version=FORMAL)
    assert "O、Y" in why and "中止" in why and "不要补" in why
    release.fill(last, "COLLECT_PLAN", summary=form(), formal_version=FORMAL, left_out="Y,O")
    whole = release.open(BASE + ".02")
    assert "又写了不要补" in release.refused(whole, "COLLECT_PLAN", summary=form(), formal_version=FORMAL, left_out="Y")
    assert pair.store.get_order(last).plan["batch_added"]["left_out"] == ["O", "Y"]


def test_a_ticket_of_a_cancelled_order_is_not_lost_in_silence(pair: Pair) -> None:
    release = pair.release
    gone = release.open(BASE)
    release.fill(gone, "COLLECT_PLAN", summary=form(sql="DEMO-2", config="DEMO-9", modules="demo-core,demo-gone", files="sql/a.sql,sql/gone.sql"))
    release.site.wait(gone, "CHECK_MATERIALS", "MANUAL_STEP")
    cancel(release, gone)
    last = release.open(BASE + ".01")
    release.fill(last, "COLLECT_PLAN", summary=form(sql="DEMO-2", files="sql/a.sql"), formal_version=FORMAL)
    assert pair.store.get_order(last).plan["batch_added"]["cancelled"] == ["DEMO-9", "demo-gone"]
    page = pair.site.opener.get(f"/orders/{last}").text
    assert "已中止的单里还有 DEMO-9、demo-gone、sql/gone.sql，" in page
    release.site.wait(last, "CHECK_MATERIALS", "MANUAL_STEP")
    pair.back(last, "COLLECT_PLAN")
    summary = form(sql="DEMO-2", files="sql/a.sql")
    release.fill(last, "COLLECT_PLAN", summary=summary, formal_version=FORMAL, left_out="DEMO-9,demo-gone,sql/gone.sql")
    added = pair.store.get_order(last).plan["batch_added"]
    assert added["cancelled"] == added["cancelled_files"] == []


def test_a_long_list_of_files_is_folded(release: SummaryRelease) -> None:
    for count, folded in ((20, False), (21, True)):
        oid = release.open(f"{BASE}.{count}")
        files = ",".join(f"sql/a{n}.sql" for n in range(count))
        release.fill(oid, "COLLECT_PLAN", summary=form(sql="DEMO-2", modules="demo-core", files=files))
        page = release.site.opener.get(f"/orders/{oid}").text
        assert (f"程序清单<span class=\"muted\">{count} 个文件" in page) is folded
        assert "sql/a19.sql" in page
