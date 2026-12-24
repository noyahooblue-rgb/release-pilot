"""The browser helper looks things up; a person checks and submits, and nothing else can."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from test_manual_steps import ENTRIES, FEATURE, Site

from pilot.core.helper import digest, order_inputs
from pilot.helper_client import Helper, HelperError, parse_code

AGENT = "/api/helper/agent/"
HEADERS = ["模块名", "仓库", "提交"]
COLUMNS = {"module": "模块名", "repo": "仓库", "commit": "提交"}
ROWS = [
    {"模块名": "demo-core", "仓库": "demo-org/demo-core", "提交": "1" * 40},
    {"模块名": "demo-pay", "仓库": "demo-org/demo-pay", "提交": "2" * 40},
]
WRITE = "POST https://demo.example.com/api/list"


def flow_text(**changes: Any) -> str:
    flow = {
        "name": "collect_plan",
        "version": 1,
        "level": "readonly",
        "sites": ["demo.example.com"],
        "inputs": {"version": "随发版单变化"},
        "steps": [
            {"id": "s1", "intent": "填写 版本", "action": "fill", "value": "{input.version}"}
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
            "writes": [WRITE, "PUT https://demo.example.com/x"],
        }
        demo |= {"queries": {WRITE: {"url": "https://demo.example.com/api/list"}}}
        self.do(demo | changes)
        return int(made.json()["job_id"])

    def check(self, recording: int, **changes: Any) -> httpx.Response:
        body = {"job_id": recording, "columns": COLUMNS, "confirmed": []} | changes
        return self.opener.post("/api/helper/check", json=body)

    def adopt(self) -> None:
        made = self.check(self.record())
        assert made.status_code == 201, made.text
        self.do({"flow": flow_text(), "rows": ROWS})
        body = {
            "job_id": made.json()["job_id"],
            "recorded_by": "opener",
            "sha256": digest(flow_text()),
        }
        assert self.opener.post("/api/helper/adopt", json=body).status_code == 403
        assert self.boss.post("/api/helper/adopt", json=body | {"sha256": "x"}).status_code == 409
        assert "等待启用" in self.boss.get("/helper").text
        assert self.boss.post("/api/helper/adopt", json=body).status_code == 200
        assert "等待启用" not in self.boss.get("/helper").text

    def query(self, person: TestClient | None = None) -> httpx.Response:
        return (person or self.opener).post(f"/api/orders/{self.oid}/helper-query")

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
    assert "2 行" in page and "分支、手册路径、含 SQL" in page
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
    used = [e for e in desk.services.audit.query(limit=200) if e.action == "draft_used"]
    assert [(e.actor, e.detail["rows"], e.detail["changed"]) for e in used] == [("opener", 2, True)]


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
    assert desk.fill(desk.opener, desk.oid, "COLLECT_PLAN", entries=ENTRIES).status_code == 200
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
        ({"confirmed": ["PUT https://demo.example.com/x"]}, "不能确认"),
    ):
        reply = desk.check(recording, **changes)
        assert reply.status_code == 400 and why in reply.json()["detail"], reply.text
    assert desk.check(recording, confirmed=[WRITE]).status_code == 201
    payload = desk.do({"flow": flow_text(level="write"), "rows": ROWS})["payload"]
    assert payload["confirmed"] == [WRITE]
    # A flow that may write is never taken, whoever hands it in.
    assert "只读" in desk.opener.get("/helper").text
    assert "等待启用" not in desk.boss.get("/helper").text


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


def crashes(kind: str, payload: dict[str, Any], state: Path) -> dict[str, Any]:
    raise SystemExit(3)


def never_ends(kind: str, payload: dict[str, Any], state: Path) -> dict[str, Any]:
    import time

    time.sleep(600)
    return {}


def test_the_helper_does_a_job_and_reports_it(desk: Desk, tmp_path: Path) -> None:
    desk.adopt()
    assert Helper(desk.agent, tmp_path, looks_up).once() is False
    desk.query()
    assert Helper(desk.agent, tmp_path, looks_up).once() is True
    assert "2 行" in desk.opener.get(f"/orders/{desk.oid}").text
    for do, why in ((finds_nothing, "网页要求人来操作"), (crashes, "意外结束")):
        job_id = desk.query().json()["job_id"]
        Helper(desk.agent, tmp_path, do).once()
        assert why in desk.state(job_id)["message"]


def test_a_cancelled_job_ends_on_the_desktop_too(desk: Desk, tmp_path: Path) -> None:
    desk.adopt()
    job_id = desk.query().json()["job_id"]
    helper = Helper(desk.agent, tmp_path, never_ends)
    wanted = helper._wanted

    def cancelled_meanwhile(job: int) -> bool:
        desk.opener.post(f"/api/helper/jobs/{job_id}/cancel")
        return wanted(job)

    helper._wanted = cancelled_meanwhile  # type: ignore[method-assign]
    assert helper.once() is True
    assert desk.state(job_id)["message"] == "已取消"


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
