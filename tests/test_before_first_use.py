"""What goes wrong in daily use: a wrong batch, a lacking file, a second round, a check nobody did."""

from __future__ import annotations

from typing import Any

import pytest
from test_manual_steps import Site
from test_sub_versions import BASE, zipped
from test_summary_release import CODE_ONLY, FORMAL, SITE_DOCS, OnSite, SummaryRelease, form

from pilot.core.human_steps import HumanTask, load_human_tasks
from pilot.steps.batches import batch_doubt, batch_question
from pilot.steps.manual_results import KEEP_LAST
from pilot.steps.notices import reachable
from pilot.steps.summary_plan import absent_from_archive


@pytest.fixture
def on_site(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> OnSite:
    return OnSite(SummaryRelease(tmp_path, monkeypatch))


def back(on_site: OnSite, oid: str, step: str) -> None:
    answer = on_site.site.opener.post(f"/api/orders/{oid}/send-back", json={"step": step})
    assert answer.status_code == 200, answer.text
    on_site.site.wait(oid, step, "MANUAL_STEP")


# ---- a formal version without a listed file ----------------------------------------


def test_a_formal_version_lacks_a_listed_file_only_with_a_reason(on_site: OnSite) -> None:
    release, site = on_site.release, on_site.site
    oid = to_formal_build(on_site)
    assert 'data-field="lacking_reason"' in site.opener.get(f"/orders/{oid}").text
    builds = on_site.builds(oid, "10", {"b.sql": b"1"})
    refused = release.refused(oid, "BUILD", builds=builds)
    assert "a.sql" in refused and "b.sql" not in refused and "放行人会看到" in refused
    assert "a.sql" in release.refused(oid, "BUILD", builds=builds, lacking_reason="  ")
    release.fill(oid, "BUILD", builds=builds, lacking_reason="已经撤掉")
    assert "LACKING_EXPLAINED" in on_site.package(oid)[1]
    told = [w["message"] for w in on_site.store.get_order(oid).plan["package"]["warnings"]]
    assert any("a.sql" in t and "已经撤掉" in t for t in told)


def test_a_functional_version_is_only_warned(on_site: OnSite) -> None:
    oid = on_site.to_build(BASE, summary=form(sql="DEMO-2", files="db/a.sql\ndb/b.sql"))
    assert 'data-field="lacking_reason"' not in on_site.site.opener.get(f"/orders/{oid}").text
    on_site.release.fill(oid, "BUILD", builds=on_site.builds(oid, "10", {"b.sql": b"1"}))
    assert on_site.package(oid)[1] == ["LISTED_FILE_ABSENT"]


def test_listed_sql_without_a_database_ticket_is_noticed(on_site: OnSite) -> None:
    release = on_site.release
    formal = to_formal_build(on_site, form(files="db/a.sql"))
    builds = on_site.builds(formal, "10")
    assert "数据库备单号可能漏填了" in release.refused(formal, "BUILD", builds=builds)
    release.fill(formal, "BUILD", builds=builds, lacking_reason="这个脚本不用执行")
    assert "LACKING_EXPLAINED" in on_site.package(formal)[1]
    functional = on_site.to_build(BASE, summary=form(files="db/a.sql"))
    release.fill(functional, "BUILD", builds=on_site.builds(functional, "20"))
    assert on_site.package(functional)[1] == ["LISTED_WITHOUT_ARCHIVE"]


def test_a_formal_version_whose_list_names_no_sql_needs_a_reason(on_site: OnSite) -> None:
    oid = to_formal_build(on_site, form(sql="DEMO-2"))
    builds = on_site.builds(oid, "10", {"b.sql": b"1"})
    assert "没法核对" in on_site.release.refused(oid, "BUILD", builds=builds)
    on_site.release.fill(oid, "BUILD", builds=builds, lacking_reason="打开看过")
    assert "LACKING_EXPLAINED" in on_site.package(oid)[1]


@pytest.mark.parametrize(
    ("inside", "absent"),
    [
        (["x/init.sql"], ["db/y/init.sql"]),
        (["y/init.sql"], ["db/x/init.sql"]),
        (["out/db/x/init.sql", "out/db/y/init.sql"], []),
        (["1/init.sql", "2/init.sql"], []),  # arranged in another way
        ([], ["db/x/init.sql", "db/y/init.sql"]),
    ],
)
def test_files_of_the_same_name_are_counted(inside: list[str], absent: list[str]) -> None:
    plan = {"form": {"files": ["db/x/init.sql", "db/y/init.sql", "web/a.js"]}}
    assert absent_from_archive(plan, (".sql",), inside) == absent


def to_formal_build(on_site: OnSite, summary: str = form(sql="DEMO-2", files="db/a.sql\ndb/b.sql")) -> str:
    site, release = on_site.site, on_site.release
    oid = release.open(FORMAL)
    release.fill(oid, "COLLECT_PLAN", summary=summary)
    site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
    site.upload(site.opener, oid, "docs.zip", zipped(SITE_DOCS))
    release.fill(oid, "CHECK_MATERIALS", file="docs.zip", reason="示例")
    site.wait(oid, "BUILD", "MANUAL_STEP")
    return oid


# ---- the batch ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("version", "batch", "fits"),
    [
        ("DEMO-ABC-APP_V01.1_B44.01", "B44", True),
        ("DEMO-ABC-APP_V01.1_B44", "b44", True),
        ("DEMO-ABC-APP_V01.1_B44", "B45", False),
        ("DEMO-ABC-APP_V01.1_B44", "B4", False),
        ("DEMO-ABC-APP_V01.1_B44", "演练-B44", True),
        ("DEMO-ABC-APP_V01.1_B44", "44", True),  # another way of writing: nothing to compare
        ("DEMO-G-APP_V01.1_SP", "B44", True),  # a formal number does not name its batch
    ],
)
def test_the_batch_is_compared_with_the_version_number(version: str, batch: str, fits: bool) -> None:
    assert (batch_doubt(version, batch) == "") is fits


def test_an_unusual_batch_is_asked_about() -> None:
    formal = "DEMO-G-APP_V01.1_SP"
    assert batch_question(formal, "B44", []) == "" == batch_question(formal, "B44", ["B44"])
    assert "新批次" in batch_question(formal, "B45", ["B44"])
    assert "大小写" in batch_question(formal, "b44", ["B44"])


def test_a_wrong_batch_is_asked_about_and_then_shown(on_site: OnSite) -> None:
    opener = on_site.site.opener
    wanted = {"version_name": BASE, "plan": {"batch": "B45"}}
    asked = opener.post("/api/orders", json={**wanted, "ask": True})
    assert asked.status_code == 409 and "B44" in asked.json()["question"]
    assert not on_site.store.list_orders()
    made = opener.post("/api/orders", json=wanted)
    assert made.status_code == 201
    assert "版本号里写的是 B44，批次填的是 B45" in opener.get(f"/orders/{made.json()['id']}").text
    assert opener.post("/api/orders", json={**wanted, "plan": {"batch_doubt": ""}}).status_code == 400


# ---- a second round ----------------------------------------------------------------


def test_unchanged_archives_are_used_once_more(on_site: OnSite) -> None:
    release, site, store = on_site.release, on_site.site, on_site.store
    oid = on_site.to_build(BASE, summary=form(sql="DEMO-2", files="db/a.sql"))
    release.fill(oid, "BUILD", builds=on_site.builds(oid, "10", {"a.sql": b"1"}))
    on_site.package(oid)
    first = store.get_order(oid).plan["build"]["parts"]
    back(on_site, oid, "BUILD")
    release.relay.stored = {}  # as if the administrator had removed the unsealed files
    page = site.opener.get(f"/orders/{oid}").text
    assert page.count(f'value="{KEEP_LAST}"') == 4 and "上次填的是 10" in page

    again = {"app": {"build_id": "11", "files": dict.fromkeys("YOM", KEEP_LAST)}, "sql": {"files": {"": KEEP_LAST}}}
    assert "构建编号要填 10" in release.refused(oid, "BUILD", builds=again)
    again["app"]["build_id"] = "10"
    # Only the database archive is new; who gave the others stays on record.
    site.upload(site.approver, oid, "database-DEMO.zip", zipped({"a.sql": b"2"}))
    again["sql"] = {"files": {"": "database-DEMO.zip"}}
    release.fill(oid, "BUILD", builds=again)
    assert "KEPT_FROM_LAST" in on_site.package(oid)[1]
    parts = store.get_order(oid).plan["build"]["parts"]
    assert [p["artifact_file"] for p in parts[:3]] == [p["artifact_file"] for p in first[:3]]
    assert [p["artifact_by"] for p in parts] == ["filler"] * 3 + ["approver"]


def test_archives_of_an_old_list_are_not_kept(on_site: OnSite) -> None:
    release, site = on_site.release, on_site.site
    oid = on_site.to_build(BASE, summary=form(sql="DEMO-2", files="db/a.sql"))
    release.fill(oid, "BUILD", builds=on_site.builds(oid, "10", {"a.sql": b"1"}))
    on_site.package(oid)
    back(on_site, oid, "COLLECT_PLAN")
    release.fill(oid, "COLLECT_PLAN", summary=form(sql="DEMO-2", modules="demo-core,demo-pay", files="db/a.sql"))
    site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
    release.fill(oid, "CHECK_MATERIALS", file="docs.zip")
    site.wait(oid, "BUILD", "MANUAL_STEP")
    kept = {"app": {"build_id": "10", "files": dict.fromkeys("YOM", KEEP_LAST)}, "sql": {"files": {"": KEEP_LAST}}}
    # The page offers only what can be handed in again; a request that asks for more is told why not.
    page = site.opener.get(f"/orders/{oid}").text
    assert page.count(f'value="{KEEP_LAST}"') == 1 and "上次填的是" not in page
    assert "旧清单" in release.refused(oid, "BUILD", builds=kept)
    # A new number with the archives of the old build.
    stale = on_site.builds(oid, "10") | {"sql": kept["sql"]}
    stale["app"]["build_id"] = "11"
    assert "一模一样" in release.refused(oid, "BUILD", builds=stale)
    # The SQL did not change, so that archive may stay.
    release.relay.stored = {}  # as if the administrator had removed the unsealed files
    new = on_site.builds(oid, "11")
    release.fill(oid, "BUILD", builds={**new, "sql": kept["sql"]})
    on_site.package(oid)


def test_the_database_archive_of_other_tickets_is_not_offered(on_site: OnSite) -> None:
    release, site = on_site.release, on_site.site
    oid = on_site.to_build(BASE, summary=form(sql="DEMO-2", files="db/a.sql"))
    release.fill(oid, "BUILD", builds=on_site.builds(oid, "10", {"a.sql": b"1"}))
    on_site.package(oid)
    back(on_site, oid, "COLLECT_PLAN")
    release.fill(oid, "COLLECT_PLAN", summary=form(sql="DEMO-2,DEMO-3", files="db/a.sql"))
    site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
    release.fill(oid, "CHECK_MATERIALS", file="docs.zip")
    site.wait(oid, "BUILD", "MANUAL_STEP")
    assert f'value="{KEEP_LAST}"' not in site.opener.get(f"/orders/{oid}").text
    kept = {"sql": {"files": {"": KEEP_LAST}}}
    assert "备单号改动之前" in release.refused(oid, "BUILD", builds=on_site.builds(oid, "11") | kept)


def test_a_kept_archive_that_the_functional_version_replaced_is_mentioned(on_site: OnSite) -> None:
    release = on_site.release
    functional = on_site.to_build(BASE, summary=form(sql="DEMO-2", files="db/a.sql"), formal_version=FORMAL)
    release.fill(functional, "BUILD", builds=on_site.builds(functional, "10", {"a.sql": b"1"}))
    on_site.package(functional)
    formal = on_site.to_build(FORMAL, same_build=True, summary="")
    release.fill(formal, "BUILD", builds=on_site.builds(formal, "10", {"a.sql": b"1"}))
    on_site.package(formal)
    for oid in (functional, formal):
        back(on_site, oid, "BUILD")
    release.relay.stored = {}
    kept: dict[str, Any] = {"app": {"build_id": "10", "files": dict.fromkeys("YOM", KEEP_LAST)}}
    new = on_site.upload(functional, "database-DEMO.zip", {"a.sql": b"2"})
    release.fill(functional, "BUILD", builds={**kept, "sql": {"files": {"": new}}})
    on_site.package(functional)
    release.fill(formal, "BUILD", builds={**kept, "sql": {"files": {"": KEEP_LAST}}})
    assert "KEPT_BUT_CHANGED_THERE" in on_site.package(formal)[1]


def test_a_kept_archive_must_still_be_the_same_file(on_site: OnSite) -> None:
    release = on_site.release
    oid = on_site.to_build(BASE, summary=form())
    kept = {"app": {"build_id": "10", "files": dict.fromkeys("YOM", KEEP_LAST)}}
    assert "已经不在了" in release.refused(oid, "BUILD", builds=kept)
    release.fill(oid, "BUILD", builds=on_site.builds(oid, "10"))
    on_site.package(oid)
    back(on_site, oid, "BUILD")
    part = on_site.store.get_order(oid).plan["last_build"][0]
    file = on_site.site.services.pipeline.manual._artifacts / part["artifact_file"]
    file.write_bytes(zipped({"x": b"other"}))
    assert "被改动过" in release.refused(oid, "BUILD", builds=kept)
    file.unlink()
    assert "已经不在了" in release.refused(oid, "BUILD", builds=kept)


# ---- every task checked by somebody ------------------------------------------------


def test_every_task_needs_somebody_who_checked_it(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    release = SummaryRelease(tmp_path, monkeypatch)
    site, store = release.site, release.store
    task = HumanTask("developer_check", "开发核对", "SEAL", by_task=True)
    monkeypatch.setattr(store, "human_tasks", (task,))
    oid = release.open()
    release.to_build(oid, CODE_ONLY)
    release.fill(oid, "BUILD", builds={"source": release.builds(oid)["source"]})
    site.wait(oid, "INGEST", "HUMAN_TASK")
    url = f"/api/orders/{oid}/tasks/developer_check"

    def tick(item: str, who: str) -> int:
        return int(site.opener.post(f"{url}/items", json={"item": item, "who": who, "round": 0}).status_code)

    done = site.opener.post(url, json={"result": "都好了"})
    assert done.status_code == 400 and "DEMO-T1、DEMO-T2" in done.json()["detail"]
    assert tick("DEMO-T9", "甲") == 409
    assert [tick("DEMO-T1", "甲"), tick("DEMO-T2", "乙"), tick("DEMO-T2", "")] == [200] * 3
    done = site.opener.post(url, json={"result": ""})
    assert done.status_code == 400 and "还有 1 个任务没有核对：DEMO-T2" in done.json()["detail"]
    assert "还差 1 个任务" in site.opener.get(f"/orders/{oid}").text
    assert tick("DEMO-T2", "丙") == 200
    assert site.opener.post(url, json={"result": ""}).status_code == 200
    release.approve_ready(oid)
    assert store.get_order(oid).plan["tasks"]["developer_check"]["result"] == "DEMO-T1：甲；DEMO-T2：丙"
    assert tick("DEMO-T1", "丁") == 409, "it is sealed: the record stays"


def test_a_page_about_the_old_package_records_nothing(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    release = SummaryRelease(tmp_path, monkeypatch)
    site, store = release.site, release.store
    task = HumanTask("developer_check", "开发核对", "SEAL", by_task=True)
    monkeypatch.setattr(store, "human_tasks", (task,))
    oid = release.to_uploaded()
    url = f"/api/orders/{oid}/tasks/developer_check"
    tick = {"item": "DEMO-T1", "who": "甲", "round": 0}
    assert site.opener.post(f"{url}/items", json=tick).status_code == 200
    assert site.opener.post(f"/api/orders/{oid}/send-back", json={"step": "BUILD"}).status_code == 200
    assert store.get_order(oid).plan["task_items"] == {}
    release.relay.stored = {}  # as if the administrator had removed the unsealed files
    release.fill(oid, "BUILD", builds=release.builds(oid))
    site.wait(oid, "INGEST", "HUMAN_TASK")
    old = site.opener.post(f"{url}/items", json=tick)
    assert old.status_code == 409 and "刷新页面重新核对" in old.json()["detail"]
    assert site.opener.post(url, json={"result": "", "round": 0}).status_code == 409
    assert site.opener.post(f"{url}/items", json={**tick, "round": 1}).status_code == 200


def test_by_task_is_read_from_the_configuration() -> None:
    raw = {"id": "a", "name": "核对", "before": "SEAL", "by_task": True}
    assert load_human_tasks([raw])[0].by_task
    with pytest.raises(ValueError, match="by_task"):
        load_human_tasks([{**raw, "before": "COLLECT_PLAN"}])


# ---- what people read --------------------------------------------------------------


def test_the_text_for_the_developers(release_page: tuple[SummaryRelease, str]) -> None:
    release, oid = release_page
    page = release.site.opener.get(f"/orders/{oid}").text
    assert "【请核对】" in page and "DEMO-T1、DEMO-T2" in page and "请自己补上" in page
    assert "发版单：http" not in page, "developers have no account here"
    for task in ("start_check", "developer_check"):
        assert release.record(oid, task) == 200
    release.approve_ready(oid)
    page = release.site.approver.get(f"/orders/{oid}", headers={"host": "192.0.2.8:8088"}).text
    assert "【请放行】" in page and f"发版单：http://192.0.2.8:8088/orders/{oid}" in page
    local = release.site.approver.get(f"/orders/{oid}", headers={"host": "127.0.0.1:8088"}).text
    assert "发版单：http" not in local and "本机地址" in local


@pytest.fixture
def release_page(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[SummaryRelease, str]:
    release = SummaryRelease(tmp_path, monkeypatch)
    return release, release.to_uploaded()


def test_addresses_only_others_can_open_are_shared() -> None:
    assert reachable("http://user:secret@192.0.2.7:8080/api/v1") == "http://192.0.2.7:8080"
    assert reachable("http://relay.example:8080/x") == "http://relay.example:8080"
    for local in ("http://127.0.1.1:80", "http://0.0.0.0:80", "http://[::1]:80", "http://192.0.2.7:80 80", "http://[x"):
        assert reachable(local) == ""
    assert reachable("http://localhost:8080") == reachable("http://127.0.0.1") == reachable("") == ""


def test_waiting_for_a_person_does_not_look_like_a_fault(tmp_path: Any) -> None:
    site = Site(tmp_path)
    oid = site.open_order()
    site.wait(oid, "COLLECT_PLAN", "MANUAL_STEP")
    for page in (site.opener.get("/").text, site.opener.get(f"/orders/{oid}").text):
        assert "等你操作" in page and "badge-danger" not in page
        assert not [code for code in ("NEEDS_ACTION<", "MANUAL_STEP", "HUMAN_TASK", "+00:00<") if code in page]
    site.services.orders.manual_action(oid, action="retry", actor="opener")
    site.services.orders.fail_to_needs_action(oid, reason_code="RELAY_FORBIDDEN", reason_message="没有权限")
    page = site.opener.get(f"/orders/{oid}").text
    assert "这一步出错了" in page and "badge-danger" in page and "错误代码：RELAY_FORBIDDEN" in page


def test_a_broken_template_does_not_take_the_page_down(on_site: OnSite) -> None:
    oid = on_site.to_build(BASE, summary=form(sql="DEMO-2", files="db/a.sql"))
    on_site.release.template.write_text("contents: [", encoding="utf-8")
    assert on_site.site.opener.get(f"/orders/{oid}").status_code == 200
