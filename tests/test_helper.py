"""The browser helper looks things up; a person checks and submits, and nothing else can."""

from __future__ import annotations

import contextlib
import html
import multiprocessing
import re
import socket
import subprocess
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from test_manual_steps import ENTRIES, FEATURE, Site

from pilot import helper_client
from pilot.core.helper import digest, order_inputs, seal
from pilot.helper_client import (
    Helper,
    HelperError,
    choose_browser,
    only_one,
    parse_code,
    unexpected,
    why_not,
)

AGENT = "/api/helper/agent/"
HEADERS = ["模块名", "仓库", "提交"]
COLUMNS = {"module": "模块名", "repo": "仓库", "commit": "提交"}
ROWS = [
    {"模块名": "demo-core", "仓库": "demo-org/demo-core", "提交": "1" * 40},
    {"模块名": "demo-pay", "仓库": "demo-org/demo-pay", "提交": "2" * 40},
]
WRITE = "POST https://demo.example.com/api/list"


TITLE = {"input": "version", "at": "body > h1", "text": "发版单 {input.version}"}
TABLE = {
    "id": "t",
    "intent": "读取表格",
    "action": "read_table",
    "shows": TITLE,
    "columns": ["模块"],
}


def flow_text(**changes: Any) -> str:
    flow = {
        "name": "collect_plan",
        "version": 1,
        "level": "readonly",
        "sites": ["demo.example.com"],
        "inputs": {"version": "随发版单变化"},
        "steps": [
            {"id": "s1", "intent": "填写 版本", "action": "fill", "value": "{input.version}"},
            TABLE,
        ],
    }
    return yaml.safe_dump(flow | changes, allow_unicode=True)


class Desk(Site):
    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.services.auth.create_user(username="boss", password="DemoPassword123!", role="admin")
        self.boss = self.login("boss")
        self.oid = self.open_order()
        self.wait(self.oid, "COLLECT_PLAN", "MANUAL_STEP")
        self.agent = self.connect(self.opener)

    def connect(self, person: TestClient) -> TestClient:
        code = person.post("/api/helper/connect").json()["code"]
        return TestClient(self.app, headers={"Authorization": f"Bearer {code}"})

    def do(self, data: dict[str, Any], agent: TestClient | None = None) -> dict[str, Any]:
        """Claim the waiting job and hand in ``data``; the job as the helper got it."""
        agent = agent or self.agent
        job: dict[str, Any] = agent.post(AGENT + "claim").json()["job"]
        done = agent.post(f"{AGENT}jobs/{job['id']}/result", json={"ok": True, "data": data})
        assert done.status_code == 200, done.text
        return job

    def record(self, **changes: Any) -> int:
        body = {"step": "COLLECT_PLAN", "url": "https://demo.example.com/", "order_id": self.oid}
        made = self.opener.post("/api/helper/record", json=body)
        assert made.status_code == 201, made.text
        demo = {
            "flow": flow_text(),
            "headers": HEADERS,
            "seen": ROWS[:1],
            "writes": [WRITE],
        }
        self.do(demo | changes)
        return int(made.json()["job_id"])

    def check(self, recording: int, **changes: Any) -> httpx.Response:
        body = {"job_id": recording, "columns": COLUMNS} | changes
        return self.opener.post("/api/helper/check", json=body)

    def adopt(self, columns: dict[str, str] = COLUMNS) -> None:
        made = self.check(self.record(), columns=columns)
        assert made.status_code == 201, made.text
        self.do({"rows": ROWS})
        body = {
            "job_id": made.json()["job_id"],
            "recorded_by": "opener",
            "sha256": seal(flow_text(), columns),
        }
        assert self.opener.post("/api/helper/adopt", json=body).status_code == 403
        assert self.boss.post("/api/helper/adopt", json=body | {"sha256": "x"}).status_code == 409
        assert "等待启用" in self.boss.get("/helper").text
        assert self.boss.post("/api/helper/adopt", json=body).status_code == 200
        assert "等待启用" not in self.boss.get("/helper").text

    def query(self, person: TestClient | None = None) -> httpx.Response:
        return (person or self.opener).post(f"/api/orders/{self.oid}/helper-query")

    def typed(self, entries: str = ENTRIES, **data: Any) -> httpx.Response:
        return self.fill(self.opener, self.oid, "COLLECT_PLAN", entries=entries, **data)

    def state(self, job_id: int) -> dict[str, Any]:
        job: dict[str, Any] = self.opener.get(f"/api/helper/jobs/{job_id}").json()["job"]
        return job


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    return Desk(tmp_path)


def test_from_the_recording_to_the_submitted_list(desk: Desk) -> None:
    assert "让助手去查" not in desk.opener.get(f"/orders/{desk.oid}").text
    assert desk.query().status_code == 409  # nothing recorded yet
    desk.adopt()
    assert "让助手去查" in desk.opener.get(f"/orders/{desk.oid}").text

    asked = desk.query()
    assert asked.status_code == 201, asked.text
    payload = desk.do({"rows": ROWS})["payload"]
    assert payload["inputs"] == {"version": FEATURE} and payload["sha256"] == digest(
        payload["flow"]
    )

    # The order did not move: the result is a draft that names what the website did not show.
    order = desk.services.orders.get_order(desk.oid)
    assert order.failed_stage == "COLLECT_PLAN"
    page = desk.opener.get(f"/orders/{desk.oid}").text
    assert "2 行" in page and "分支、手册路径、含 SQL" in page and "逐行对照" in page
    assert f"demo-core\tdemo-org/demo-core\t\t{'1' * 40}\t\t" in page
    # Another person does not see it as theirs.
    assert "rp-use-draft" not in desk.filler.get(f"/orders/{desk.oid}").text

    job_id = str(asked.json()["job_id"])
    unchecked = desk.fill(desk.opener, desk.oid, "COLLECT_PLAN", entries=ENTRIES, helper_job=job_id)
    assert unchecked.status_code == 400 and "勾选" in unchecked.json()["detail"]
    done = desk.fill(
        desk.opener,
        desk.oid,
        "COLLECT_PLAN",
        entries=ENTRIES,
        helper_job=job_id,
        helper_checked=True,
    )
    assert done.status_code == 200, done.text
    # Filling in what the website did not show is no change of what it did show.
    [used] = [e for e in desk.services.audit.query(limit=200) if "helper_draft" in e.detail]
    assert (used.actor, used.action) == ("opener", "complete_by_hand")
    assert used.detail["helper_draft"] == {
        "job_id": int(job_id),
        "rows": 2,
        "changed": 0,
        "added": 0,
        "removed": 0,
    }


def test_the_code_of_a_helper_opens_nothing_else(desk: Desk) -> None:
    for method, path in (
        ("GET", "/api/orders"),
        ("GET", "/"),
        ("POST", f"/api/orders/{desk.oid}/start"),
        ("POST", "/api/helper/connect"),
        ("POST", f"{AGENT}../connect"),
        ("GET", "/api/audit"),
    ):
        reply = desk.agent.request(method, path, follow_redirects=False)
        assert reply.status_code in (401, 403) or "rp-login-form" in reply.text, (
            path,
            reply.status_code,
        )
    # A signed-in person is not a helper either, and a new code or a removal ends the old one.
    assert desk.opener.post(AGENT + "claim").status_code == 401
    old, desk.agent = desk.agent, desk.connect(desk.opener)
    assert old.post(AGENT + "claim").status_code == 401
    assert desk.agent.post(AGENT + "claim").json() == {"job": None}
    desk.services.helper.clock = lambda: datetime.now(UTC) + timedelta(days=91)
    assert desk.agent.post(AGENT + "claim").status_code == 401


def test_a_helper_gets_only_the_jobs_of_its_owner(desk: Desk) -> None:
    desk.adopt()
    job_id = desk.query().json()["job_id"]
    other = desk.connect(desk.filler)
    assert other.post(AGENT + "claim").json() == {"job": None}
    desk.agent.post(AGENT + "claim")
    assert (
        other.post(
            f"{AGENT}jobs/{job_id}/result", json={"ok": True, "data": {"rows": ROWS}}
        ).status_code
        == 400
    )
    assert desk.filler.get(f"/api/helper/jobs/{job_id}").status_code == 400
    assert desk.state(job_id)["state"] == "RUNNING"


@pytest.mark.parametrize(
    ("rows", "why"),
    [([], "没有读到"), ([{"模块名": "demo-core", "仓库": "x"}], "没有这些列"), ("x", "格式不对")],
)
def test_a_result_that_cannot_be_right_is_a_failure(desk: Desk, rows: Any, why: str) -> None:
    desk.adopt()
    job_id = desk.query().json()["job_id"]
    desk.do({"rows": rows})
    job = desk.state(job_id)
    assert job["state"] == "FAILED" and why in job["message"]
    page = desk.opener.get(f"/orders/{desk.oid}").text
    assert why in page and "rp-use-draft" not in page and 'data-field="entries"' in page


def test_late_cancelled_and_interrupted_jobs_leave_no_draft(desk: Desk) -> None:
    desk.adopt()

    def hand_in(job_id: int) -> int:
        return desk.agent.post(
            f"{AGENT}jobs/{job_id}/result", json={"ok": True, "data": {"rows": ROWS}}
        ).status_code

    cancelled = desk.query().json()["job_id"]
    assert desk.query().status_code == 409  # one at a time
    desk.agent.post(AGENT + "claim")
    desk.opener.post(f"/api/helper/jobs/{cancelled}/cancel")
    assert desk.agent.get(f"{AGENT}jobs/{cancelled}").json() == {"open": False}
    assert hand_in(cancelled) == 409

    restarted = desk.query().json()["job_id"]
    desk.agent.post(AGENT + "claim")
    desk.agent.post(AGENT + "claim")
    assert "重启" in desk.state(restarted)["message"] and hand_in(restarted) == 409

    late = desk.query().json()["job_id"]
    desk.agent.post(AGENT + "claim")
    desk.services.helper.clock = lambda: datetime.now(UTC) + timedelta(minutes=16)
    assert hand_in(late) == 409 and "没有按时" in desk.state(late)["message"]
    assert "rp-use-draft" not in desk.opener.get(f"/orders/{desk.oid}").text


def test_a_draft_from_before_the_order_went_back_is_not_offered(desk: Desk) -> None:
    desk.adopt()
    asked = desk.query().json()["job_id"]
    desk.do({"rows": ROWS})
    assert desk.typed(helper_checked=True).status_code == 200
    desk.wait(desk.oid, "CHECK_MATERIALS", "MANUAL_STEP")
    order = desk.services.orders.get_order(desk.oid)
    assert desk.services.helper.draft("opener", order) is None
    late = desk.fill(
        desk.opener,
        desk.oid,
        "CHECK_MATERIALS",
        confirmed=True,
        helper_job=asked,
        helper_checked=True,
    )
    assert late.status_code == 409
    back = desk.opener.post(
        f"/api/orders/{desk.oid}/send-back", json={"step": "COLLECT_PLAN", "reason": "清单填错"}
    )
    assert back.status_code in (200, 202), back.text
    desk.wait(desk.oid, "COLLECT_PLAN", "MANUAL_STEP")
    assert "rp-use-draft" not in desk.opener.get(f"/orders/{desk.oid}").text


def test_what_a_recording_must_have(desk: Desk) -> None:
    recording = desk.record()
    page = desk.opener.get("/helper").text
    assert "录好了，请核对" in page and WRITE in page
    for changes, why in (
        ({"columns": {"module": "模块名"}}, "提交号"),
        ({"columns": COLUMNS | {"branch": "提交"}}, "选两次"),
        ({"columns": COLUMNS | {"branch": "没有的列"}}, "对不上"),
    ):
        reply = desk.check(recording, **changes)
        assert reply.status_code == 400 and why in reply.json()["detail"], reply.text
    # Whatever a replay hands back, only the recording itself can be adopted.
    assert desk.check(recording).status_code == 201
    desk.do({"flow": flow_text(sites=["other.example.com"]), "rows": ROWS})
    page = desk.boss.get("/helper").text
    assert "等待启用" in page and "other.example.com" not in page


POST = {"url": "https://demo.example.com/list", "content_type": "application/json"}
LOOP: list[Any] = []
LOOP.append(LOOP)
PLACE = [{"strategy": "css", "value": "li:nth-child(1)"}]
STEP = {
    "id": "s1",
    "intent": "打开起始页",
    "action": "goto",
    "url": "https://demo.example.com/1001",
}
USED = STEP | {"url": "https://demo.example.com/{input.version}"}


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"level": "write"}, "只读"),
        ({"steps": [1]}, "格式"),
        ({"steps": [{"id": "a"}]}, "格式"),
        ({"steps": [STEP]}, "版本号"),
        # The page asked for this version by itself; the person never did.
        ({"steps": [STEP | {"loaded_by": {"answers": [{"url": "{input.version}"}]}}]}, "版本号"),
        ({"steps": [STEP | {"url": "https://demo.example.com/{input.batch}"}]}, "版本号"),
        # Named so in the description only, but found by its place.
        ({"steps": [STEP | {"intent": "点击 {input.version}", "target": PLACE}]}, "版本号"),
        ({"steps": [USED]}, "哪里写着版本号"),
        (
            {"steps": [USED, TABLE | {"shows": {"input": "batch", "column": "批次"}}]},
            "哪里写着版本号",
        ),
        ({"steps": [USED, TABLE | {"shows": "x"}]}, "哪里写着版本号"),
        ({"steps": [USED, TABLE | {"shows": TITLE | {"text": "发版单"}}]}, "哪里写着版本号"),
        ({"steps": [USED, TABLE | {"columns": []}]}, "列名"),
        ({"steps": [USED | {"shows": "x"}, TABLE]}, "格式"),
        ({"steps": [USED | {"shows": {"a": 1}}, TABLE]}, "格式"),
        ({"steps": [STEP | {"loaded_by": "x"}]}, "格式"),
        ({"steps": [STEP | {"loaded_by": ["x"]}]}, "格式"),
        ({"steps": [STEP | {"loaded_by": {"answers": ["x"]}}]}, "格式"),
        ({"query_posts": "x"}, "格式"),
        ({"query_posts": [{"url": "https://demo.example.com/list"}]}, "格式"),
        ({"query_posts": [POST | {"form": ["x"]}]}, "格式"),
        ({"query_posts": [POST | {"headers": [["a", 1]]}]}, "格式"),
        # YAML can say more than JSON; the page could not show it.
        ({"query_posts": [POST | {"json": {"day": date(2026, 1, 1)}}]}, "格式"),
        ({"query_posts": [POST | {"json": {"in": {"a"}}}]}, "格式"),
        ({"query_posts": [POST | {"json": {1: "a"}}]}, "格式"),
        ({"query_posts": [POST | {"json": LOOP}]}, "格式"),
        ({"steps": [USED | {"intent": "\ud800"}, TABLE]}, "格式"),
        # Nobody would see what it means.
        ({"query_posts": [POST | {"more": 1}]}, "格式"),
    ],
)
def test_a_flow_that_cannot_serve_every_order_is_never_kept(
    desk: Desk, changes: dict[str, Any], why: str
) -> None:
    job = desk.state(desk.record(flow=flow_text(**changes)))
    assert job["state"] == "FAILED" and why in job["message"]
    for person in (desk.boss, desk.opener, desk.filler):
        assert person.get("/helper").status_code == 200


@pytest.mark.parametrize("by_title", [True, False])
def test_a_version_beside_the_table_needs_a_closer_look(desk: Desk, by_title: bool) -> None:
    shows = TITLE if by_title else {"input": "version", "column": "版本"}
    steps = [*yaml.safe_load(flow_text())["steps"][:1], TABLE | {"shows": shows}]
    desk.check(desk.record(flow=flow_text(steps=steps)))
    desk.do({"rows": ROWS})
    page = desk.boss.get("/helper").text
    where = "发版单 {input.version}" if by_title else "列的每一格都是 {input.version}"
    assert where in page and ("版本号只写在表格外面" in page) is by_title


def test_an_administrator_sees_every_post_that_goes_out(desk: Desk) -> None:
    body = {"op": "list", "v": "{input.version}", "page": "{page:int}", "in": [{"id": 7}, "7"]}
    asks = POST | {"headers": [["x-token", "{any}"]], "query": [["_", "{time}"]], "json": body}
    form = POST | {
        "content_type": "",
        "form": [["a.b", "<b>"], ["e", "页\u200b\u3164 "], ["{page}", "{page}x"]],
    }
    desk.check(desk.record(flow=flow_text(query_posts=[asks, form])))
    desk.do({"rows": ROWS})
    page = html.unescape(desk.boss.get("/helper").text)
    for text in (
        'POST https://demo.example.com/list\n内容类型："application/json"\n网址参数 "_" = 〔时间〕\n'
        '请求头 "x-token" = 〔不核对，录制时像密钥或编号〕\n内容：\n',
        '"op": "list",\n  "page": 〔页码〕,\n  "v": "{input.version}"\n}',
        '"in": [\n    {\n      "id": 7\n    },\n    "7"\n  ]',
        '内容类型：""\n内容 "a.b" = "<b>"\n内容 "e" = "页\\u200b\\u3164 "\n内容 "{page}" = "{page}x"',
    ):
        assert text in page, text
    desk.adopt()  # one without any POST
    assert "用 POST 请求查询" not in desk.boss.get("/helper").text


def test_an_administrator_agrees_to_the_columns_too(desk: Desk) -> None:
    wrong = COLUMNS | {"branch": "仓库"}
    del wrong["repo"]
    desk.adopt(wrong)
    made = desk.check(desk.record())
    desk.do({"rows": ROWS})
    page = desk.boss.get("/helper").text
    waiting = page[page.index("等待启用") : page.index("登录要查的网站")]
    assert "<td>仓库</td><td>仓库</td>" in waiting and "<td>分支</td><td>网页没有" in waiting
    body = {"job_id": made.json()["job_id"], "recorded_by": "opener"}
    for seen, status in ((seal(flow_text(), wrong), 409), (seal(flow_text(), COLUMNS), 200)):
        reply = desk.boss.post("/api/helper/adopt", json=body | {"sha256": seen})
        assert reply.status_code == status
    flow = desk.services.helper.flow("COLLECT_PLAN")
    assert flow is not None and flow.columns == COLUMNS


def test_a_flow_without_proof_says_so(desk: Desk) -> None:
    steps = yaml.safe_load(flow_text())["steps"][:1]
    for answers, warned in (([], True), ([{"url": "https://demo.example.com/api"}], False)):
        table = TABLE | {"loaded_by": {"after": "s1", "answers": answers}}
        desk.check(desk.record(flow=flow_text(steps=[*steps, table])))
        desk.do({"rows": ROWS})
        assert ("判断不了表格有没有更新完" in desk.boss.get("/helper").text) is warned


def test_what_the_helper_found_is_never_submitted_unchecked(desk: Desk) -> None:
    """A browser may bring the filled-in text back without the tick and the number beside it."""
    desk.adopt()
    desk.query()
    desk.do({"rows": ROWS})
    refused = desk.typed()
    assert refused.status_code == 400 and "勾选" in refused.json()["detail"]
    # Somebody who types another list is not asked about a draft that they did not use.
    own = "demo-new\tdemo-org/demo-new\trelease/b44\t" + "3" * 40 + "\tdocs/a.md\t"
    assert desk.typed(own).status_code == 200
    assert not [e for e in desk.services.audit.query(limit=200) if "helper_draft" in e.detail]


@pytest.mark.parametrize("second", ["waiting", "failed", "cancelled", "other commits"])
def test_looking_again_does_not_drop_the_check_of_the_first_draft(desk: Desk, second: str) -> None:
    desk.adopt()
    desk.query()
    desk.do({"rows": ROWS})
    again = desk.query().json()["job_id"]
    if second == "failed":
        desk.do({"rows": []})
    elif second == "cancelled":
        desk.opener.post(f"/api/helper/jobs/{again}/cancel")
    elif second == "other commits":
        desk.do({"rows": [r | {"提交": "9" * 40} for r in ROWS]})
    assert 'data-field="helper_checked"' in desk.opener.get(f"/orders/{desk.oid}").text
    refused = desk.typed()
    assert refused.status_code == 400 and "勾选" in refused.json()["detail"]
    assert desk.typed(helper_checked=True).status_code == 200
    [used] = [e for e in desk.services.audit.query(limit=200) if "helper_draft" in e.detail]
    assert used.detail["helper_draft"]["changed"] == 0


@pytest.mark.parametrize("more", ["", "...", "…"])
def test_a_short_commit_that_was_completed_is_still_the_helpers(desk: Desk, more: str) -> None:
    desk.adopt()
    desk.query()
    desk.do({"rows": [r | {"提交": r["提交"][:8] + more} for r in ROWS]})
    refused = desk.typed()
    assert refused.status_code == 400 and "勾选" in refused.json()["detail"]


def test_a_column_the_website_lacks_is_not_taken_as_no(desk: Desk) -> None:
    desk.adopt()
    job_id = str(desk.query().json()["job_id"])
    desk.do({"rows": ROWS})
    blank = ENTRIES.replace("\t否", "\t")
    refused = desk.typed(blank, helper_job=job_id, helper_checked=True)
    assert refused.status_code == 400 and "含 SQL" in refused.json()["detail"]
    other = ENTRIES.replace("2" * 40, "4" * 40)
    assert desk.typed(other, helper_job=job_id, helper_checked=True).status_code == 200
    [used] = [e for e in desk.services.audit.query(limit=200) if "helper_draft" in e.detail]
    assert used.detail["helper_draft"]["changed"] == 1


def test_a_rollback_ends_drafts_and_queries(desk: Desk) -> None:
    desk.adopt()

    def there_and_back(**data: Any) -> None:
        assert desk.typed(**data).status_code == 200
        desk.wait(desk.oid, "CHECK_MATERIALS", "MANUAL_STEP")
        body = {"action": "rollback", "confirm": True}
        assert desk.opener.post(f"/api/orders/{desk.oid}/action", json=body).status_code == 200
        desk.wait(desk.oid, "COLLECT_PLAN", "MANUAL_STEP")

    desk.query()
    desk.do({"rows": ROWS})
    there_and_back(helper_checked=True)
    assert "rp-use-draft" not in desk.opener.get(f"/orders/{desk.oid}").text

    running = desk.query().json()["job_id"]
    desk.agent.post(AGENT + "claim")
    there_and_back()
    assert desk.agent.get(f"{AGENT}jobs/{running}").json() == {"open": False}
    late = {"ok": True, "data": {"rows": ROWS}}
    assert desk.agent.post(f"{AGENT}jobs/{running}/result", json=late).status_code == 409
    assert "rp-use-draft" not in desk.opener.get(f"/orders/{desk.oid}").text


def test_a_new_password_ends_the_helper(desk: Desk) -> None:
    desk.adopt()
    job_id = desk.query().json()["job_id"]
    auth = desk.services.auth
    auth.set_user(username="opener", password="DemoNewPass123!", role="operator", actor="boss")
    assert desk.agent.post(AGENT + "claim").status_code == 401
    assert "密码" in desk.services.helper.job(job_id, "opener").message


def test_disconnecting_and_cancelling_leave_nothing_behind(desk: Desk) -> None:
    desk.adopt()
    waiting = desk.query().json()["job_id"]
    desk.opener.post("/api/helper/disconnect")
    assert desk.state(waiting)["state"] == "FAILED"
    cancelled = desk.query().json()["job_id"]
    for _ in range(2):  # the second one changes nothing and is not noted
        desk.opener.post(f"/api/helper/jobs/{cancelled}/cancel")
    noted = [e for e in desk.services.audit.query(limit=200) if e.action == "cancel"]
    assert [(e.actor, e.detail) for e in noted] == [("opener", {"job_id": cancelled})]


def test_addresses_with_a_password_are_refused(desk: Desk) -> None:
    for url in ("https://demo:FAKE@demo.example.com/", "file:///etc/passwd", "javascript:1", ""):
        assert desk.opener.post("/api/helper/sign-in", json={"url": url}).status_code == 400


def test_the_inputs_are_named_after_the_order(desk: Desk) -> None:
    order = desk.services.orders.get_order(desk.oid)
    assert order_inputs(order) == {"version": FEATURE, "batch": "B44"}


# ---- the program on the desktop -----------------------------------------------------------------


def looks_up(kind: str, payload: dict[str, Any], state: Path) -> dict[str, Any]:
    if payload["inputs"]["version"] != FEATURE:
        raise HelperError("不对")
    return {"rows": ROWS}


def finds_nothing(kind: str, payload: dict[str, Any], state: Path) -> dict[str, Any]:
    raise HelperError("网页要求人来操作")


def is_told_why(kind: str, payload: dict[str, Any], state: Path) -> dict[str, Any]:
    raise HelperError(failed(("POST", f"{SITE}/api/v2/list2", UNASKED), ask="/api/v2/list2"))


def crashes(kind: str, payload: dict[str, Any], state: Path) -> dict[str, Any]:
    raise SystemExit(3)


def never_ends(kind: str, payload: dict[str, Any], state: Path) -> dict[str, Any]:
    import tempfile
    import time

    shot = Path(tempfile.mkdtemp()) / "shot.png"
    shot.write_bytes(b"a screenshot")
    (state / "started").write_text(str(shot), encoding="utf-8")

    time.sleep(600)
    return {}


def test_the_helper_does_a_job_and_reports_it(desk: Desk, tmp_path: Path) -> None:
    desk.adopt()
    assert Helper(desk.agent, tmp_path, looks_up).once() is False
    desk.query()
    assert Helper(desk.agent, tmp_path, looks_up).once() is True
    assert "2 行" in desk.opener.get(f"/orders/{desk.oid}").text
    for do, why in (
        (finds_nothing, "网页要求人来操作"),
        (is_told_why, "/api/v2/list2，它和录制时确认过的不一样。先重新登录再查"),
        (crashes, "意外结束"),
    ):
        job_id = desk.query().json()["job_id"]
        Helper(desk.agent, tmp_path, do).once()
        assert why in desk.state(job_id)["message"]


def test_a_cancelled_job_ends_on_the_desktop_too(desk: Desk, tmp_path: Path) -> None:
    desk.adopt()
    job_id = desk.query().json()["job_id"]
    helper = Helper(desk.agent, tmp_path, never_ends)
    wanted = helper._wanted

    def cancelled_meanwhile(job: int) -> bool:
        if not (tmp_path / "started").exists():
            return True
        desk.opener.post(f"/api/helper/jobs/{job_id}/cancel")
        return wanted(job)

    helper._wanted = cancelled_meanwhile  # type: ignore[method-assign]
    assert helper.once() is True
    assert desk.state(job_id)["message"] == "已取消"
    shot = Path((tmp_path / "started").read_text(encoding="utf-8"))
    assert not shot.exists() and not shot.parent.exists()


def opens_a_browser(kind: str, payload: dict[str, Any], state: Path) -> dict[str, Any]:
    """Something that would run on by itself, and tells the test for as long as it does."""
    code = (
        "import socket, sys, time; s = socket.create_connection(('127.0.0.1', int(sys.argv[1])));"
    )
    code += "s.sendall(b'here'); time.sleep(600)"
    subprocess.Popen([sys.executable, "-c", code, str(payload["port"])])
    if payload["ends"]:
        time.sleep(2)
        return {}
    time.sleep(600)
    return {}


def a_helper_window(state: Path, payload: dict[str, Any]) -> None:
    platform = httpx.MockTransport(lambda _: httpx.Response(200, json={"open": True}))
    with httpx.Client(transport=platform, base_url="http://192.0.2.1") as http:
        job = {"id": 1, "kind": "query", "payload": payload}
        Helper(http, state, opens_a_browser)._run(job, str(state))


@pytest.mark.skipif(sys.platform != "win32", reason="job objects exist on Windows only")
@pytest.mark.parametrize("ends", [True, False])
def test_no_browser_outlives_its_helper(tmp_path: Path, ends: bool) -> None:
    """Neither after a job nor when somebody ends the helper in the middle of one."""
    with socket.create_server(("127.0.0.1", 0)) as listening:
        listening.settimeout(30)
        payload = {"port": listening.getsockname()[1], "ends": ends}
        window = multiprocessing.get_context("spawn").Process(
            target=a_helper_window, args=(tmp_path, payload)
        )
        window.start()
        browser, _ = listening.accept()
        with browser:
            browser.settimeout(30)
            assert browser.recv(4) == b"here"
            if not ends:
                window.kill()
            with contextlib.suppress(ConnectionResetError):  # that is an end too
                assert browser.recv(1) == b""
        window.join(30)


SITE = "http://192.0.2.1"
UNASKED = "write request outside a login step"


def failed(*blocked: tuple[str, str, str], reason: str = "PAGE_CHANGED", ask: str = "/ask") -> str:
    requests = [SimpleNamespace(method=m, target=t, reason=r) for m, t, r in blocked]
    done = SimpleNamespace(
        reason=SimpleNamespace(value=reason), failed_step_id="rows", blocked_requests=requests
    )
    return why_not(done, [SITE + ask])


def test_a_failure_names_the_request_that_was_held_back() -> None:
    fonts = ("CONNECT", "https://fonts.example", "SITE_BLOCKED")
    plain = failed(fonts)
    assert plain == "网页上找不到要点的位置，可能是登录过期，也可能是网页改版（停在 rows）"
    reports = [("POST", f"{SITE}/usage/{i}", UNASKED) for i in range(4)]
    ask = ("POST", f"{SITE}/ask", UNASKED)
    # The query itself counts, however much else the page sends.
    text = failed(*reports, ask, ask)
    assert text.startswith(plain) and "重新录制" in text and "usage" not in text
    assert text.count(f"POST {SITE}/ask") == 1
    # Without it nobody is told to record again: it may just be the sign-in page.
    text = failed(*reports)
    assert "重新录制" not in text and "等 4 个" in text and "/usage/3" not in text
    text = failed(("POST", f"{SITE}/login", "a confirmed query was redirected"), ask)
    assert "登录过期，请重新登录" in text and "重新录制" not in text
    text = failed(fonts, ("CONNECT", "https://sso.example", "SITE_BLOCKED"), reason="SITE_BLOCKED")
    assert text.endswith("已拦下（停在 rows）：sso.example、fonts.example")


@pytest.mark.parametrize(
    "secret",
    [
        "eyJFAKE.FAKE9Xy2Zp8Qw4Mn7Vb3Rt6Kl1",
        "eyJhbGciOiJub25l.FAKE",
        "0f8fad5b-d9cb-469f-a165-70867728950e",
        "%46AKE%46AKE%46AKE",
        "list;jsessionid=FAKE",
    ],
)
def test_no_key_in_an_address_gets_into_a_message(secret: str) -> None:
    for reason in (UNASKED, "a confirmed query was redirected"):
        text = failed(("POST", f"http://a:b@192.0.2.1/hook/{secret}/x", reason))
        assert secret not in text and "a:b" not in text and "FAKE" not in text
        assert f"POST {SITE}/hook/" in text and "/x" in text


def test_an_unexpected_error_shows_no_ticket() -> None:
    error = RuntimeError(f"net::ERR_ABORTED at {SITE}/login?a=b|'c&ticket=FAKE\nCall log: FAKE")
    assert unexpected(error) == f"浏览器出错：RuntimeError: net::ERR_ABORTED at {SITE}/login"


@pytest.mark.parametrize(
    ("address", "shown"),
    [
        ("HTTPS://demo.example.com/login?ticket=FAKE", "https://demo.example.com/login"),
        ("http://[demo/login?ticket=FAKE", "…"),
        ("[https://demo.example.com]?ticket=FAKE", "[…"),
    ],
)
def test_odd_addresses_in_an_error(address: str, shown: str) -> None:
    assert unexpected(OSError(f"at {address} x")) == f"浏览器出错：OSError: at {shown} x"


def test_an_answer_of_something_else_is_a_lost_connection(tmp_path: Path) -> None:
    gateway = httpx.MockTransport(lambda _: httpx.Response(200, text="<html>请登录</html>"))
    http = httpx.Client(transport=gateway, base_url="http://192.0.2.1")
    with http, pytest.raises(httpx.HTTPError):
        Helper(http, tmp_path, looks_up).once()


def test_only_one_helper_runs_at_a_time(tmp_path: Path) -> None:
    first = only_one(tmp_path)
    assert first is not None and only_one(tmp_path) is None
    first.close()
    again = only_one(tmp_path)
    assert again is not None
    again.close()


def test_a_code_that_was_replaced_stops_the_helper(desk: Desk, tmp_path: Path) -> None:
    desk.opener.post("/api/helper/disconnect")
    with pytest.raises(HelperError, match="重新生成"):
        Helper(desk.agent, tmp_path, looks_up).once()


def test_the_connection_code() -> None:
    assert parse_code(" http://192.0.2.1:8088#abc\n") == ("http://192.0.2.1:8088", "abc")
    for text in ("abc", "http://192.0.2.1:8088", "http://192.0.2.1:8088#"):
        with pytest.raises(HelperError):
            parse_code(text)
    page = (Path(__file__).parents[1] / "pilot/web/static/helper.js").read_text(encoding="utf-8")
    assert re.search(r'origin \+ "#" \+ code', page)


@pytest.mark.parametrize(
    ("there", "forbidden", "chosen"),
    [
        (("Chrome", "Edge"), "", "Chrome"),
        (("Edge",), "", "Edge"),
        (("Edge",), "Chrome", "Edge"),
        (("Chrome", "Edge"), "Edge", "Chrome"),
        # Nobody said that Edge is allowed instead.
        (("Chrome", "Edge"), "Chrome", "不允许程序操作这台电脑的 Chrome"),
        (("Edge",), "Edge", "不允许程序操作这台电脑的 Edge"),
        ((), "", "没有找到"),
    ],
)
def test_the_browser_of_the_company_is_used_or_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    there: tuple[str, ...],
    forbidden: str,
    chosen: str,
) -> None:
    for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path))
    for name, program, _ in helper_client.BROWSERS:
        if name in there:
            (tmp_path / program).parent.mkdir(parents=True)
            (tmp_path / program).touch()
    monkeypatch.setattr(
        helper_client,
        "forbidden_by",
        lambda policy: ["DEMO"] if forbidden and policy.endswith(forbidden) else [],
    )
    if chosen in ("Chrome", "Edge"):
        assert choose_browser()[0] == chosen
    else:
        with pytest.raises(HelperError, match=chosen):
            choose_browser()
