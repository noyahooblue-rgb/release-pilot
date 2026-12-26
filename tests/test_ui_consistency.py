"""Every page in every state, measured in a real browser. The rules are in docs/design-system.md.

Each check stands for something that went wrong on the pages of the relay before: boxes drawn by the
browser, a box in a box, see-through dialogs, headings at different heights, table headings beside
their columns, names cut off, pages wider than the window.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import Browser, Page, Route, sync_playwright
from test_helper import AGENT, COLUMNS, HEADERS, POST, ROWS, WRITE, Desk, flow_text
from test_judge import INSIDE, LOG, J
from test_manual_steps import ENTRIES, FEATURE, TASKS, Site, a_zip
from test_precheck import Repo
from test_summary_release import BASE, OnSite, SummaryRelease, form

from pilot.core.config import PilotConfig
from pilot.core.effects import TRIGGER_BUILD
from pilot.core.helper import seal
from pilot.core.human_steps import HumanTask
from pilot.core.judge import JudgeSetting
from pilot.core.state_machine import Stage
from pilot.precheck.report import html_report
from pilot.web.app import CSRF_HEADER_NAME, create_app

WEB = Path(__file__).resolve().parents[1] / "pilot" / "web"
HOST = "http://pilot.test"
LONG = "DEMO-ABC-APP-WITH-A-VERY-LONG-NAME_V01.1_B44.12"
WIDTHS = (1024, 1280, 1920)

MEASURE = """() => {
  const bad = [];
  const css = (e) => getComputedStyle(e);
  const seen = (e) => e.checkVisibility({ opacityProperty: true, visibilityProperty: true }) && e.getClientRects().length > 0;
  const name = (e) => e.tagName.toLowerCase() + (e.id ? "#" + e.id : e.className ? "." + String(e.className).split(" ")[0] : "") + " " + (e.textContent || "").trim().slice(0, 30);
  for (const e of document.querySelectorAll("input, textarea, select, button")) {
    if (e.type === "hidden" || e.closest("[hidden]")) continue;
    const c = css(e);
    if (/inset|outset/.test(c.borderTopStyle) && parseFloat(c.borderTopWidth) > 0) bad.push("a box of the browser: " + name(e));
    if (c.appearance !== "none" && e.matches("input:not([type=file]), textarea, select") ) bad.push("a control of the browser: " + name(e));
    if (e.type === "file" && e.getBoundingClientRect().width > 2) bad.push("a file button of the browser: " + name(e));
    if (!seen(e)) continue;
    if (e.closest(".field") && (parseFloat(c.borderTopWidth) > 0 || c.boxShadow !== "none")) bad.push("a box in a box: " + name(e));
    if (e.matches("input:not([type=checkbox]):not([type=file]), textarea, select") && !e.closest(".field, .kv")) bad.push("a field without its frame: " + name(e));
    if (!e.labels?.length && !e.getAttribute("aria-label") && !e.textContent.trim()) bad.push("a control without a name: " + name(e));
  }
  for (const e of document.querySelectorAll("body *")) {
    if (css(e).backdropFilter !== "none") bad.push("a blurred background: " + name(e));
    if (!seen(e) || !e.firstChild || e.scrollWidth <= e.clientWidth + 1 || css(e).textOverflow !== "ellipsis" || e.tagName === "SELECT") continue;
    bad.push("a name cut off: " + name(e));
  }
  for (const t of document.querySelectorAll("table")) {
    const row = t.querySelector("tbody tr");
    if (!row || !seen(t)) continue;
    [...t.querySelectorAll("thead th")].forEach((th, i) => {
      const left = (e) => e.getBoundingClientRect().left + parseFloat(css(e).paddingLeft);
      if (Math.abs(left(th) - left(row.children[i])) > 1) bad.push("a heading beside its column: " + name(th));
    });
    for (const td of t.querySelectorAll("td")) if (/^[-—]$/.test(td.textContent.trim())) bad.push("a dash for nothing: " + name(td));
  }
  const heads = [...document.querySelectorAll("main .section-head h2")].filter((h) => seen(h) && !h.closest(".rail"));
  const lefts = new Set(heads.map((h) => Math.round(h.getBoundingClientRect().left)));
  if (lefts.size > 1) bad.push("sections that do not start on one line: " + [...lefts]);
  for (const e of document.querySelectorAll("main .btn, main .cap, main h2, main p, main .field")) {
    if (!seen(e)) continue;
    const box = e.getBoundingClientRect();
    if (box.right > innerWidth + 1 || box.left < 0) bad.push("outside the window: " + name(e));
  }
  if (document.querySelectorAll("h1").length !== 1) bad.push("not one main heading");
  if (document.documentElement.scrollWidth > innerWidth) bad.push("wider than the window: " + document.documentElement.scrollWidth);
  if (new Set([...document.querySelectorAll("[id]")].map((e) => e.id)).size !== document.querySelectorAll("[id]").length) bad.push("an id used twice");
  // Contrast of the words with what is behind them (WCAG AA).
  const canvas = document.createElement("canvas").getContext("2d", { willReadFrequently: true });
  const rgba = (color) => { canvas.clearRect(0, 0, 1, 1); canvas.fillStyle = color; canvas.fillRect(0, 0, 1, 1); return [...canvas.getImageData(0, 0, 1, 1).data]; };
  const light = (c) => { const [r, g, b] = c.map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }); return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  const behind = (e) => {
    const layers = [];
    for (let n = e; n; n = n.parentElement) { const c = rgba(css(n).backgroundColor); layers.push(c); if (c[3] === 255) break; }
    return layers.reverse().reduce((under, c) => c.slice(0, 3).map((v, i) => (v * c[3] + under[i] * (255 - c[3])) / 255), [255, 255, 255]);
  };
  for (const e of document.querySelectorAll("body *")) {
    if (e.closest("svg, [disabled], option, .avatar, .brand-mark") || !seen(e) || ![...e.childNodes].some((n) => n.nodeType === 3 && n.data.trim())) continue;
    const [a, b] = [light(rgba(css(e).color).slice(0, 3)), light(behind(e))].sort((x, y) => y - x);
    const ratio = (a + 0.05) / (b + 0.05);
    if (ratio < 4.5 && !(ratio >= 3 && parseFloat(css(e).fontSize) >= 24)) bad.push("hard to read (" + ratio.toFixed(1) + "): " + name(e));
  }
  return [...new Set(bad)];
}"""

DIALOG = """async () => {
  await Promise.all(document.getAnimations().map((a) => a.finished));
  const m = document.querySelector(".modal"), c = getComputedStyle(m), bad = [];
  if (!/^rgb\\(/.test(c.backgroundColor)) bad.push("see-through: " + c.backgroundColor);
  if (c.backdropFilter !== "none" || getComputedStyle(document.querySelector(".modal-scrim")).backdropFilter !== "none") bad.push("blurred");
  if (!m.contains(document.activeElement)) bad.push("focus is not in the dialog");
  if (document.activeElement.matches(".btn-danger")) bad.push("focus starts on the dangerous button");
  // A transform that stays puts the words on part of a pixel at 125%, which looks blurred.
  if (c.transform !== "none") bad.push("still transformed: " + c.transform);
  if (getComputedStyle(m.querySelector("h2")).fontWeight !== "600") bad.push("another weight of the heading");
  return bad;
}"""


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as p:
        chromium = p.chromium.launch()
        yield chromium
        chromium.close()


class Eyes:
    """Opens pages of the application as one person; nothing listens on a port."""

    def __init__(self, browser: Browser, client: TestClient, **context: Any) -> None:
        self.client, self.errors = client, []  # type: ignore[var-annotated]
        self.context = browser.new_context(viewport={"width": 1280, "height": 860}, reduced_motion="reduce", **context)
        self.page: Page = self.context.new_page()
        self.page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" else None)
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.route("**/*", self._serve)

    def _serve(self, route: Route) -> None:
        r = route.request
        keep = {k: v for k, v in r.headers.items() if k in ("accept", "content-type")}
        answer = self.client.request(
            r.method, r.url.removeprefix(HOST), headers=keep, content=r.post_data_buffer, follow_redirects=False
        )
        route.fulfill(status=answer.status_code, headers={"content-type": answer.headers.get("content-type", "")}, body=answer.content)

    def look(self, what: str, path: str, says: str) -> None:
        """Every width, light and dark, everything folded open."""
        assert self.page.goto(HOST + path) is not None
        assert says in self.page.content(), what
        self.page.evaluate("document.querySelectorAll('details').forEach((d) => (d.open = true))")
        top = self.page.evaluate("document.querySelector('h1').getBoundingClientRect().top")
        if self.page.locator(".page-head").count() and self.page.locator(".topbar").count():
            assert 100 <= top <= 124, (what, "the main heading is not where it is on the other pages", top)
        for scheme in ("light", "dark"):
            self.page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
            for width in WIDTHS if scheme == "light" else (1280,):
                self.page.set_viewport_size({"width": width, "height": 860})
                assert self.page.evaluate(MEASURE) == [], (what, scheme, width)
        assert self.errors == [] or all("status of 404" in e or "status of 500" in e for e in self.errors), (what, self.errors)
        self.errors.clear()

    def close(self) -> None:
        self.context.close()


@pytest.fixture
def eyes(browser: Browser) -> Iterator[Callable[[TestClient], Eyes]]:
    opened: list[Eyes] = []

    def open_as(client: TestClient) -> Eyes:
        opened.append(Eyes(browser, client))
        return opened[-1]

    yield open_as
    for e in opened:
        e.close()


def test_pages_of_the_list_the_settings_and_the_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, eyes: Callable[[TestClient], Eyes]
) -> None:
    desk = Desk(tmp_path)
    opener, boss = eyes(desk.opener), eyes(desk.boss)
    order = f"/orders/{desk.oid}"
    eyes(TestClient(desk.app)).look("login", "/", "rp-login-form")
    opener.look("not found", "/orders/none", "没有这个页面")
    opener.look("settings without the right", "/settings", "仅管理员")
    boss.look("settings", "/settings", "审计日志")
    boss.look("helper not connected", "/helper", "还没连接")
    opener.look("helper not running", "/helper", "没有运行")
    desk.agent.post(AGENT + "claim")
    opener.look("helper connected", "/helper", "助手已经连上")

    ask = {"op": "list", "v": "{input.version}", "long": "a-long-value-" * 20}
    flow = flow_text(query_posts=[POST | {"json": ask}])
    recording = desk.record(flow=flow, seen=ROWS, headers=[*HEADERS, "一个名字特别长的列" * 3], writes=[WRITE])
    opener.look("recorded", "/helper", "录好了，请核对")
    made = desk.check(recording)
    opener.look("the helper is busy", "/helper", "请不要动那个窗口")
    desk.do({"rows": ROWS})
    boss.look("waiting for the administrator", "/helper", "用 POST 请求查询")
    desk.boss.post(
        "/api/helper/adopt",
        json={"job_id": made.json()["job_id"], "recorded_by": "opener", "sha256": seal(flow, COLUMNS)},
    )
    opener.look("a flow in use", "/helper", "正在使用")
    opener.look("modules by hand", order, "让助手去查")
    desk.query()
    desk.do({"rows": ROWS})
    opener.look("a draft of the helper", order, "rp-use-draft")
    assert desk.typed(helper_checked=True).status_code in (200, 400)
    desk.wait(desk.oid, "CHECK_MATERIALS", "MANUAL_STEP")  # until then the list says that it is running
    opener.look("the list", "/", "要处理的")


def test_an_order_from_the_draft_to_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, eyes: Callable[[TestClient], Eyes]
) -> None:
    site = OnSite(SummaryRelease(tmp_path, monkeypatch))
    web, release = site.site, site.release
    opener, approver = eyes(web.opener), eyes(web.approver)
    opener.look("an empty list", "/", "还没有发版单")
    draft = web.opener.post("/api/orders", json={"version_name": LONG, "plan": {"batch": "B44"}, "letters": list("YOM")})
    opener.look("a draft", f"/orders/{draft.json()['id']}", "开始执行")

    started = release.open("DEMO-ABC-APP_V01.1_B44.07", letters=list("YOM"))
    opener.look("the summary", f"/orders/{started}", "汇总单")
    oid = site.to_build(BASE, summary=form(sql="DEMO-2", config="DEMO-3", files="db/a.sql"))
    page = f"/orders/{oid}"
    opener.look("the parameters and the archives", page, "O 版产物 zip")
    config = {f"{BASE}/{r}/应用级配置/a.yml": b"x" for r in ("亚太", "欧非", "美洲")}
    release.fill(oid, "BUILD", builds=site.builds(oid, "10", {"db/a.sql": b"1"}, config))
    web.wait(oid, "INGEST", "HUMAN_TASK")
    opener.look("the checks before the seal", page, "请开发核对")
    site.seal(oid)
    opener.look("waiting for the approver", page, "等放行人放行")
    approver.look("the approval", page, "双人放行已开启")
    # The words that ask for the approval are open for the opener, folded for the approver.
    # Who filled in a result may not approve this order either, whatever the role, and has to ask.
    for person, shown in ((opener, True), (approver, False), (eyes(web.filler), True)):
        person.page.goto(HOST + page)
        assert person.page.locator("#rp-notice").is_visible() is shown
    approver.look("the list of the approver", "/", "打开核对")
    web.approver.post(f"/api/orders/{oid}/approve", json={"confirm_version_name": BASE})
    web.wait(oid, "PUBLISHING", "MANUAL_STEP")
    opener.look("publishing by hand", page, "人工完成这一步")

    # Nothing is lost by looking at the dialog and leaving it.
    opener.page.goto(HOST + page)
    opener.page.locator('.rp-manual-action-btn[data-action="cancel"]').click()
    opener.page.locator(".modal").wait_for()
    assert opener.page.evaluate(DIALOG) == []
    opener.page.keyboard.press("Escape")
    opener.page.locator(".modal").wait_for(state="detached")
    assert web.services.orders.get_order(oid).stage.value == "NEEDS_ACTION"

    release.relay.uploaded |= {v["name"] for v in web.services.orders.get_order(oid).plan["sub_versions"]}
    done = web.fill(web.opener, oid, "PUBLISHING", unverified_ok=True, confirmed=True)
    assert done.status_code == 200, done.text
    opener.look("finished", page, "全部完成")
    web.opener.post(f"/api/orders/{started}/action", json={"action": "cancel"})
    opener.look("cancelled", f"/orders/{started}", "已中止")
    assert "中止前停在“汇总模块清单”" in opener.page.content()
    assert opener.page.locator('.step[data-state="fault"]').count() == 1
    opener.look("a list with everything", "/", "已结束")


def test_builds_that_did_not_end_as_planned(tmp_path: Path, eyes: Callable[[TestClient], Eyes]) -> None:
    config = PilotConfig(data_dir=tmp_path, models=[INSIDE], judges={J: JudgeSetting(models=("inside",))})
    app = create_app(config)
    services = app.state.services
    store = services.orders
    client = TestClient(app, raise_server_exceptions=False)
    login = {"username": "admin", "password": services.initial_admin_password}
    client.headers[CSRF_HEADER_NAME] = client.post("/api/login", json=login).json()["csrf_token"]
    admin = eyes(client)

    def order(version: str) -> str:
        oid: str = store.create_order(version_name=version, actor="admin", plan={}).id
        for stage in (Stage.COLLECT_PLAN, Stage.CHECK_MATERIALS, Stage.BUILD):
            store.transition(oid, stage, actor="admin")
        return oid

    running = order("DEMO-ABC-V1.2.50-20260101")
    admin.look("running", f"/orders/{running}", "这一页会自己更新")

    unknown = order("DEMO-ABC-V1.2.51-20260101")
    store.effects.mark_unknown(store.effects.begin(unknown, TRIGGER_BUILD))
    store.fail_to_needs_action(unknown, reason_code="BUILD_TRIGGER_UNCERTAIN", reason_message="没有收到构建平台的回答，" * 12)
    admin.look("nobody knows whether it was built", f"/orders/{unknown}", "回填并继续")

    failed = order("DEMO-ABC-V1.2.52-20260101")
    verdict = services.judge.decide(J, LOG, order_id=failed)
    store.fail_to_needs_action(
        failed,
        reason_code="BUILD_FAILED_UNKNOWN",
        reason_message="构建失败",
        actor="system",
        evidence={"decision_id": verdict.decision_id},
    )
    admin.look("a failure to judge", f"/orders/{failed}", "rp-decision-btn")
    admin.look("a list with a failure", "/", "看看哪里错了")
    admin.look("settings with a model", "/settings", "判断方式")

    # The seventh order to deal with is only a line, and still says why it stopped.
    for n in range(60, 66):
        store.fail_to_needs_action(order(f"DEMO-ABC-V1.2.{n}-20260101"), reason_code="X", reason_message=f"原因{n}")
    admin.look("many to deal with", "/", "原因65")
    assert admin.page.locator(".lrow", has_text="没有收到构建平台的回答").count() == 1

    app.state.services.orders.get_order = None  # whatever breaks inside
    admin.look("the platform fails", f"/orders/{failed}", "平台出错了")

    def broken(_token: object) -> None:
        raise OSError("disk I/O error")

    services.auth.get_session = broken
    admin.look("the database fails", "/", "平台出错了")


def test_every_step_done_by_hand(tmp_path: Path, eyes: Callable[[TestClient], Eyes]) -> None:
    site = Site(tmp_path, human_tasks=TASKS)
    opener, page = eyes(site.opener), eyes(site.opener).page
    oid = site.open_order()
    order = f"/orders/{oid}"
    site.wait(oid, "COLLECT_PLAN", "MANUAL_STEP")
    assert site.fill(site.opener, oid, "COLLECT_PLAN", entries=ENTRIES).status_code == 200
    site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
    opener.look("materials by hand", order, "变更手册")
    for name in ("demo-core_变更手册.md", "demo-pay_pay.md"):
        assert site.upload(site.opener, oid, name, b"x").status_code == 201
    assert site.fill(site.opener, oid, "CHECK_MATERIALS", confirmed=True).status_code == 200
    site.wait(oid, "BUILD", "HUMAN_TASK")
    opener.look("a task before the build", order, "在备单平台确认版本")
    site.opener.post(f"/api/orders/{oid}/tasks/confirm_version", json={"result": "已确认"})
    site.wait(oid, "BUILD", "MANUAL_STEP")
    opener.look("a build by hand", order, "构建编号")

    # The field to be filled in is brought into view, and not behind the bar at the top.
    page.set_viewport_size({"width": 1280, "height": 500})
    page.goto(HOST + order)
    field = page.locator(":invalid:not(form):not(fieldset)").first
    page.get_by_role("button", name="核对并继续").click()
    under = "(e) => e.getBoundingClientRect().top - document.querySelector('.topbar').offsetHeight"
    assert field.evaluate(under) >= 0
    assert field.locator("xpath=ancestor::label").evaluate(under) >= 0, "nor its name"

    site.upload(site.filler, oid, "out.zip", a_zip())
    assert site.fill(site.filler, oid, "BUILD", build_id="DEMO-9", file="out.zip").status_code == 200
    site.wait(oid, "INGEST", "MANUAL_STEP")
    opener.look("into the relay by hand", order, "入库并封版")
    assert site.fill(site.opener, oid, "INGEST", unverified_ok=True).status_code == 200
    site.wait(oid, "PENDING_APPROVAL", "")
    site.approver.post(f"/api/orders/{oid}/approve", json={"confirm_version_name": FEATURE})
    site.wait(oid, "PUBLISHING", "MANUAL_STEP")
    assert site.fill(site.opener, oid, "PUBLISHING", unverified_ok=True, confirmed=True).status_code == 200
    opener.look("tasks after publishing", order, "已推送，还有事要记录")


def test_every_task_is_checked_by_somebody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, eyes: Callable[[TestClient], Eyes]
) -> None:
    release = SummaryRelease(tmp_path, monkeypatch)
    task = HumanTask("developer_check", "开发核对", "SEAL", by_task=True)
    monkeypatch.setattr(release.store, "human_tasks", (task,))
    oid = release.to_uploaded()
    tick = {"item": "DEMO-T1", "who": "甲", "round": 0}
    assert release.site.opener.post(f"/api/orders/{oid}/tasks/developer_check/items", json=tick).status_code == 200
    eyes(release.site.opener).look("one of two checked", f"/orders/{oid}", "还差 1 个任务")


def test_what_is_folded_open_stays_open_while_the_page_follows(tmp_path: Path, eyes: Callable[[TestClient], Eyes]) -> None:
    desk = Desk(tmp_path)
    store = desk.services.orders
    oid = store.create_order(version_name="DEMO-ABC-V1.2.61-20260101", actor="opener", plan={}).id
    store.transition(oid, Stage.COLLECT_PLAN, actor="opener")
    page = eyes(desk.opener).page
    page.clock.install()
    page.goto(f"{HOST}/orders/{oid}")
    fold = page.locator("details", has_text="状态流转")
    assert fold.get_attribute("open") is None
    fold.locator("summary").click()
    for _ in range(2):
        with page.expect_navigation():
            page.clock.run_for(5100)
        assert fold.get_attribute("open") is not None
    fold.locator("summary").click()
    with page.expect_navigation():
        page.clock.run_for(5100)
    assert fold.get_attribute("open") is None


def test_approving_from_the_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, eyes: Callable[[TestClient], Eyes]) -> None:
    release = SummaryRelease(tmp_path, monkeypatch)
    site = OnSite(release)
    oid = site.to_build(BASE, summary=form())
    release.fill(oid, "BUILD", builds=site.builds(oid, "10"))
    site.site.wait(oid, "INGEST", "HUMAN_TASK")
    site.seal(oid)
    person = eyes(site.site.approver)
    page = person.page
    page.goto(HOST + "/")
    page.locator(".rp-approve-btn").click()
    box = page.locator(".modal input")
    # The version is read and typed. Words from elsewhere on the page cannot be dragged into it.
    drop = """(e, type) => { const d = new DataTransfer(); d.setData("text/plain", "x");
      if (type === "Files") d.items.add(new File(["x"], "x.zip"));
      return !e.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: d })); }"""
    assert box.evaluate(drop, "text")
    page.keyboard.press("Escape")
    page.locator(".modal").wait_for(state="detached")
    # Beside the dialog: words may be dragged, a file must not replace the page.
    assert not page.locator("body").evaluate(drop, "text")
    assert page.locator("body").evaluate(drop, "Files")

    # An order of one's own needs a reason, so the list only opens it.
    store = site.site.services.orders
    monkeypatch.setattr(store, "two_person_required", lambda: False)
    page.reload()
    assert page.locator(".rp-approve-btn").count() == 1
    with store._db.transaction() as conn:
        conn.execute("UPDATE orders SET created_by = 'approver' WHERE id = ?", (oid,))
    page.reload()
    assert page.locator(".rp-approve-btn").count() == 0
    assert page.get_by_role("link", name="打开核对").count() == 1


def test_a_login_that_ended(tmp_path: Path) -> None:
    client = TestClient(create_app(PilotConfig(data_dir=tmp_path)), raise_server_exceptions=False)
    person = {"accept": "text/html"}
    guide = client.get("/api/orders/x/guide", headers=person, follow_redirects=False)
    assert (guide.status_code, guide.headers["location"]) == (303, "/"), "a person who opens a download"
    assert client.get("/api/orders/x/guide").status_code == 401, "a program"
    assert client.get("/docs", headers=person, follow_redirects=False).status_code == 303


def test_the_report_of_the_check(tmp_path: Path, browser: Browser) -> None:
    repo = Repo(tmp_path / "repo")
    good = html_report(repo.check("DEMO-11\t普通\tdemo-pay\t"), "x.csv")
    repo.commit("DEMO-12 " + "很长的说明" * 30, {"demo-core/" + "long-directory-name/" * 6 + "A.java": "1"})
    page = browser.new_page()
    for text in (good, html_report(repo.check("DEMO-11\t普通\tdemo-pay\t"), "x.csv")):
        page.set_content(text)
        assert page.evaluate(MEASURE) == []
        assert not re.search(r'(?:src|href)="(?!#|data:)', text), "it opens without the platform"
    page.close()


def test_what_no_page_may_contain() -> None:
    for file in [*WEB.glob("templates/*.html"), *WEB.glob("static/*.js")]:
        text = file.read_text(encoding="utf-8")
        assert not re.search(r"window\.(?:confirm|prompt|alert)\(", text), (file.name, "a dialog of the browser")
        assert not re.search(r"navigator\.clipboard\b[.?]", text), (file.name, "does not exist over plain http")
        if file.suffix == ".html" and file.name not in ("_ui.html", "_page.html"):
            assert text.startswith('{% extends "_page.html" %}'), (file.name, "a page of its own")
            assert not re.search(r"#[0-9a-fA-F]{3,8}\b(?=[;\"'])|rgba?\(", text), (file.name, "a colour of its own")
    style = (WEB / "static" / "app.css").read_text(encoding="utf-8")
    used = set(re.findall(r"var\((--[a-z0-9-]+)\)", style))
    tokens = (WEB / "static" / "tokens.css").read_text(encoding="utf-8")
    known = set(re.findall(r"(--[a-z0-9_-]+):", tokens + style))
    assert used <= known, sorted(used - known)
    icons = set(re.findall(r'<symbol id="([a-z-]+)"', (WEB / "static" / "icons.svg").read_text(encoding="utf-8")))
    asked = {i for f in WEB.glob("templates/*.html") for i in re.findall(r'\bicon\("([a-z-]+)"', f.read_text(encoding="utf-8"))}
    assert asked <= icons, sorted(asked - icons)
