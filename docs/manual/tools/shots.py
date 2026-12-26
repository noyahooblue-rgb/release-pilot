"""Take every picture of the manuals from a demonstration that this script starts itself.

    python docs/manual/tools/shots.py OUT            # everything
    python docs/manual/tools/shots.py OUT helper     # only the parts named: pilot, precheck, helper

All data is made up and nothing leaves this computer. The red numbers in a picture come from
``marks`` and must follow the numbered steps of the text. Any step that fails ends the run, so that
a manual never gets an old picture. The part "helper" needs web-pilot (pip install PATH-TO-WEB-PILOT).
"""

from __future__ import annotations

import io
import json
import multiprocessing
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import yaml
from playwright.sync_api import Browser, Locator, Page, TimeoutError, sync_playwright

REPO = Path(__file__).resolve().parents[3]
PASSWORD = "Demo-only-123"
RELAY_TOKEN = "demo-relay-full-token"  # of fakes/version_relay.py
OPENER, APPROVER, ADMIN = "demo-kaidan", "demo-fangxing", "admin"
BATCH = "B44"
FIRST, LAST = "DEMO-ABC-APP_V01.1_B44", "DEMO-ABC-APP_V01.1_B44.01"
FORMAL = "DEMO-G-APP_V01.1_B44"
DATABASE_ZIP = "database-DEMO.zip"  # the name in packaging/site/package-template.yaml
SUMMARY = """分支：DEMO_P20260101_dev
任务编号：DEMO-T1,DEMO-T2
数据库备单号：{sql}
配置文件或脚本备单号：{config}
涉及jar包：demo-gate,demo-pay
程序清单：{files}
"""

MARK = """([boxes, after]) => boxes.forEach(([x, y, w, h], i) => {
  const box = document.createElement('div'), no = document.createElement('div');
  box.className = 'manual-mark'; box.popover = 'manual';
  box.style.cssText = `all:initial;position:fixed;left:${x - 5}px;top:${y - 5}px;width:${w + 10}px;height:${h + 10}px;`
    + 'box-sizing:border-box;border:3px solid #d92d20;border-radius:12px;pointer-events:none;background:none;overflow:visible';
  no.textContent = i + 1;
  no.style.cssText = `position:absolute;${after ? (x + w + 44 < innerWidth ? `left:${w + 8}px` : `left:${w - 34}px`) : `left:${x < 60 ? -3 : -34}px`};top:${(h + 4) / 2 - 13}px;width:26px;height:26px;`
    + 'border-radius:50%;background:#d92d20;color:#fff;font:700 15px/26px sans-serif;text-align:center';
  box.append(no); document.body.append(box); box.showPopover();
})"""


class Camera:
    def __init__(self, out: Path) -> None:
        self.out = out
        out.mkdir(parents=True, exist_ok=True)

    def shot(
        self,
        page: Page,
        name: str,
        marks: Sequence[Locator] = (),
        *,
        at: Locator | None = None,
        height: int = 860,
        after: bool = False,
    ) -> None:
        """One window, scrolled so that ``at`` is at its top. Everything marked must be inside.

        The numbers stand in front of what they mark, or behind it with ``after``.
        """
        page.set_viewport_size({"width": 1280, "height": height})
        page.add_style_tag(content=".toasts{display:none!important}")
        page.mouse.move(2, height - 2)
        if at is not None:
            at.evaluate(
                "(e) => scrollTo(0, e.getBoundingClientRect().top + scrollY - (document.querySelector('nav') ? 96 : 24))"
            )
        elif not page.locator(".modal").count():
            page.evaluate("scrollTo(0, 0)")
        page.wait_for_timeout(300)
        boxes = []
        for mark in marks:
            frame = mark.locator("xpath=ancestor::*[contains(concat(' ', @class, ' '), ' field ')]")
            box = (frame if frame.count() else mark).bounding_box()
            if box is None or box["y"] < 0 or box["y"] + box["height"] > height:
                raise SystemExit(f"{name}：第 {len(boxes) + 1} 个标记不在画面里 {box}")
            boxes.append([box["x"], box["y"], box["width"], box["height"]])
        page.evaluate(MARK, [boxes, after])
        page.screenshot(path=self.out / f"{name}.png", caret="hide")
        (self.out / f"{name}.marks").write_text(str(len(boxes)), encoding="utf-8")
        page.evaluate("document.querySelectorAll('.manual-mark').forEach((e) => e.remove())")
        print("ok  ", name, flush=True)


# ---- the demonstration ----------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def running(command: list[str], health: str) -> Iterator[None]:
    process = subprocess.Popen(
        [sys.executable, "-m", *command],
        cwd=REPO,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise SystemExit(f"没有起来：{' '.join(command)}")
            try:
                if httpx.get(health, trust_env=False).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        else:
            raise SystemExit(f"20 秒还没有起来：{' '.join(command)}")
        yield
    finally:
        process.terminate()
        process.wait()


@contextmanager
def platform(work: Path, *, by_summary: bool) -> Iterator[str]:
    """The platform as installed on site, next to a relay that only pretends."""
    site = work / "site"
    site.mkdir(parents=True)
    packaging = REPO / "packaging" / "site"
    config = yaml.safe_load((packaging / "pilot.yaml").read_text(encoding="utf-8"))
    template = yaml.safe_load((packaging / "package-template.yaml").read_text(encoding="utf-8"))
    if not by_summary:  # the helper only looks up lists of modules
        del template["packaging"]["documents"]
        for pipeline in template["packaging"]["pipelines"]:
            for rule in ("when", "formal_apart", "listed", "parameters"):
                pipeline.pop(rule, None)
    port, relay = free_port(), free_port()
    config |= {
        "relay_project": "示例网银",
        "port": port,
        "site_config_dir": str(site),
        "data_dir": str(work / "data"),
    }
    for name, content in (("pilot.yaml", config), ("package-template.yaml", template)):
        (site / name).write_text(
            yaml.safe_dump(content, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
    url = f"http://127.0.0.1:{port}"
    pretend = [
        "uvicorn",
        "fakes.version_relay:create_version_relay_app",
        "--factory",
        "--port",
        str(relay),
    ]
    with (
        running(pretend, f"http://127.0.0.1:{relay}/health"),
        running(["pilot", "--config", str(site / "pilot.yaml")], f"{url}/health"),
    ):
        for user, role in ((OPENER, "operator"), (APPROVER, "approver"), (ADMIN, "admin")):
            command = [
                "pilot",
                "set-user",
                "--data-dir",
                str(work / "data"),
                "--username",
                user,
                "--role",
                role,
            ]
            subprocess.run(
                [sys.executable, "-m", *command],
                cwd=REPO,
                input=PASSWORD + "\n",
                text=True,
                check=True,
                stdout=subprocess.DEVNULL,
            )
        with httpx.Client(base_url=url, trust_env=False) as http:
            token = http.post("/api/login", json={"username": ADMIN, "password": PASSWORD}).json()[
                "csrf_token"
            ]
            body = {
                "system": "version_relay",
                "endpoint": f"http://127.0.0.1:{relay}",
                "secret": RELAY_TOKEN,
            }
            http.post(
                "/api/settings/credentials", json=body, headers={"X-CSRF-Token": token}
            ).raise_for_status()
        yield url


def sign_in(browser: Browser, url: str, user: str) -> Page:
    context = browser.new_context(
        viewport={"width": 1280, "height": 860}, device_scale_factor=2, locale="zh-CN",
        timezone_id="Asia/Shanghai", color_scheme="light", reduced_motion="reduce",
    )  # fmt: skip
    page = context.new_page()
    page.set_default_timeout(15000)
    page.goto(url)
    page.fill("#rp-login-user", user)
    page.fill("#rp-login-pass", PASSWORD)
    page.get_by_role("button", name="登录").click()
    page.get_by_role("heading", name="发版单", exact=True).wait_for()
    return page


def zipped(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def as_file(name: str, content: bytes) -> Any:
    return {"name": name, "mimeType": "application/zip", "buffer": content}


# ---- the platform ---------------------------------------------------------------------


def documents() -> bytes:
    words = [
        "ProductBacklog",
        "代码复查记录单",
        "需求说明书",
        "细化设计说明书",
        "总体设计说明书",
        "应用分析说明书",
        "测试报告",
        "验收报告",
    ]
    files = {f"indoc/DEMO-T{n}/DEMO-T{n}_{w}.docx": w for n in (1, 2) for w in words}
    manuals = ("安装手册_增量", "维护手册_全量", "应急预案", "数据库手册")
    return zipped(files | {f"reldoc/{w}.docx": w for w in manuals})


def button(page: Page, name: str, *, exact: bool = True) -> Locator:
    return page.get_by_role("button", name=name, exact=exact).first


def heading(page: Page, text: str) -> Locator:
    return page.locator("h2", has_text=text).first


def says(page: Page, text: str) -> None:
    """Wait for the heading of the dark strip; the page follows the program by itself."""
    try:
        page.locator(".pub-strip h2", has_text=text).wait_for(timeout=30000)
    except TimeoutError:
        raise SystemExit(
            f"没有等到“{text}”，页面上写的是：{page.locator('main').inner_text()[:600]}"
        ) from None


def until_pushed(page: Page) -> None:
    """While it waits for the approver the page does not follow by itself."""
    for _ in range(60):
        page.reload()
        if (title := page.locator(".pub-strip h2").inner_text()).startswith("已推送"):
            return
        page.wait_for_timeout(500)
    raise SystemExit(
        f"30 秒没有推完，页面上写的是：{title}，{page.locator('.pub-strip').inner_text()[:400]}"
    )


def finish_task(page: Page, title: str, result: str) -> None:
    section = page.locator("section.section", has=heading(page, title))
    section.locator(".rp-task-form input").fill(result)
    section.locator(".rp-task-form button").click()
    heading(page, title).wait_for(state="detached")


def open_order(page: Page, url: str, version: str, cam: Camera | None = None) -> None:
    page.goto(url)
    if page.locator("#rp-create-section").is_hidden():
        button(page, "新建发版单").click()
    page.fill("#rp-version-name", version)
    page.fill("#rp-batch", BATCH)
    create = button(page, "创建发版单")
    if cam:
        cam.shot(
            page,
            "pilot-new",
            [
                page.locator("#rp-version-name"),
                page.locator("#rp-batch"),
                page.locator(".letters"),
                create,
            ],
            height=560,
        )
    create.click()
    says(page, "还没有开始")
    if cam:
        cam.shot(page, "pilot-start", [button(page, "开始执行")])
    button(page, "开始执行").click()
    says(page, "汇总模块清单")


def hand_in(page: Page) -> None:
    button(page, "核对并继续").click()


def to_build(page: Page, cam: Camera | None = None) -> None:
    says(page, "核对材料")
    if cam:
        title = heading(page, "在备单平台确认版本")
        section = page.locator("section.section", has=title)
        cam.shot(
            page,
            "pilot-task",
            [section.locator("input"), section.get_by_role("button", name="已完成")],
            height=820,
        )
    finish_task(page, "在备单平台确认版本", "已确认")
    picker = page.locator("#rp-manual-form input[type=file]")
    picker.set_input_files(as_file("文档.zip", documents()))
    if cam:
        cam.shot(
            page,
            "pilot-docs",
            [page.locator("#rp-manual-form .file-pick"), button(page, "核对并继续")],
            at=page.locator("#rp-manual-card"),
        )
    hand_in(page)
    says(page, "构建出包")
    if heading(page, "拷贝上一批次的流水线").count():
        finish_task(page, "拷贝上一批次的流水线", "已有")
    heading(page, "人工完成这一步").wait_for()


def fill_build(page: Page, base: str, number: str, sql: dict[str, str], *, config: bool) -> None:
    letters = {x: base.replace("V01.1", f"V01.1{x}") for x in "YOM"}
    app = page.locator("[data-pipeline=app]")
    app.locator("[data-build-id]").fill(number)
    for x, name in letters.items():
        app.locator(f"input[type=file][data-letter={x}]").set_input_files(
            as_file(f"tsf_{name}.zip", zipped({"demo-gate/demo-gate.jar": name + number}))
        )
    if sql:
        page.locator("[data-pipeline=sql] input[type=file]").set_input_files(
            as_file(DATABASE_ZIP, zipped(sql))
        )
    if config:
        part = page.locator("[data-pipeline=config]")
        part.locator("[data-build-id]").fill(number)
        regions = {
            f"{base}/{r}/应用级配置/demo.{e}": r + e
            for r in ("亚太", "欧非", "美洲")
            for e in ("yml", "xlsx")
        }
        part.locator("input[type=file]").set_input_files(as_file(f"{base}.zip", zipped(regions)))


def approve(page: Page, order: str, version: str, cam: Camera | None = None) -> None:
    page.goto(order)
    field = page.locator("#rp-confirm-version")
    field.press_sequentially(version)
    if cam:
        cards = page.locator("#rp-approval-card article.big")
        cam.shot(
            page,
            "pilot-approve",
            [cards.first, field, button(page, "放行发布")],
            at=page.locator("#rp-approval-card"),
        )
    button(page, "放行发布").click()


def shoot_platform(browser: Browser, work: Path, cam: Camera) -> None:
    with platform(work, by_summary=True) as url:
        anonymous = browser.new_page(viewport={"width": 1280, "height": 700}, device_scale_factor=2)
        anonymous.goto(url)
        cam.shot(anonymous, "pilot-login", height=640)
        opener, approver, admin = (sign_in(browser, url, u) for u in (OPENER, APPROVER, ADMIN))

        # The first version of the batch, step by step.
        open_order(opener, url, FIRST, cam)
        order = opener.url
        summary = opener.locator("[data-field=summary]")
        summary.fill(SUMMARY.format(sql="DEMO-1002", config="DEMO-1003", files="sql/demo.sql"))
        cam.shot(
            opener,
            "pilot-summary",
            [summary, opener.locator("[data-field=formal_version]"), button(opener, "核对并继续")],
            at=opener.locator("#rp-manual-card"),
            height=960,
        )
        hand_in(opener)
        to_build(opener, cam)
        first, second = (
            opener.locator("fieldset.part").nth(0),
            opener.locator("fieldset.part").nth(1),
        )
        cam.shot(
            opener,
            "pilot-params",
            [first, second.locator("[data-copy-for]").first],
            at=first,
            height=1000,
        )
        fill_build(opener, FIRST, "101", {"sql/demo.sql": "1"}, config=True)
        part = opener.locator("[data-pipeline=config]")
        cam.shot(
            opener,
            "pilot-config",
            [part.locator("[data-build-id]"), part.locator(".file-pick")],
            at=part,
            height=560,
        )
        app = opener.locator("[data-pipeline=app]")
        archives = [
            app.locator(".file-pick").first,
            opener.locator("[data-pipeline=sql] .file-pick"),
        ]
        cam.shot(
            opener,
            "pilot-build",
            [app.locator("[data-build-id]"), *archives, button(opener, "核对并继续")],
            at=app,
            height=900,
        )
        wrong = f"tsf_{FIRST.replace('V01.1', 'V01.1O')}.zip"
        app.locator("input[type=file][data-letter=Y]").set_input_files(
            as_file(wrong, zipped({"a.jar": "wrong"}))
        )
        hand_in(opener)
        told = opener.locator("#rp-manual-toast", has_text="请核对有没有选错")
        told.wait_for()
        cam.shot(opener, "pilot-refused", [told], at=app, height=900)
        fill_build(opener, FIRST, "101", {"sql/demo.sql": "1"}, config=True)
        hand_in(opener)
        heading(opener, "开发核对包里有自己的改动").wait_for(timeout=60000)
        items = opener.locator(".rp-item-form")
        items.nth(0).locator("input").fill("示例开发甲")
        items.nth(0).get_by_role("button", name="已核对").click()
        opener.get_by_text("还差 1 个任务").wait_for()
        second_item = opener.locator(".rp-item-form").nth(1)
        cam.shot(
            opener,
            "pilot-check",
            [second_item.locator("input"), second_item.get_by_role("button")],
            at=heading(opener, "开发核对包里有自己的改动"),
        )
        cam.shot(
            opener,
            "pilot-notice",
            [opener.locator("#rp-notice-card").get_by_role("button", name="复制这段话")],
            at=heading(opener, "在集成环境验证能启动"),
            height=900,
        )
        back = opener.locator("#rp-back-card")
        back.locator("summary").click()
        opener.select_option("#rp-back-step", "BUILD")
        cam.shot(
            opener,
            "pilot-back",
            [opener.locator("#rp-back-step"), back.get_by_role("button", name="退回到这一步")],
            at=back,
            height=520,
        )
        second_item.locator("input").fill("示例开发乙")
        second_item.get_by_role("button", name="已核对").click()
        opener.get_by_text("还差").wait_for(state="detached")
        opener.locator("section.section", has=heading(opener, "开发核对包里")).locator(
            ".rp-task-form button"
        ).click()
        heading(opener, "开发核对包里").wait_for(state="detached")
        finish_task(opener, "在集成环境验证能启动", "全部启动成功")
        says(opener, "等放行人放行")
        cam.shot(
            opener,
            "pilot-waiting",
            [opener.locator("#rp-notice-card").get_by_role("button", name="复制这段话")],
            height=900,
        )

        approver.goto(url)
        cam.shot(
            approver,
            "pilot-approve-list",
            [approver.get_by_role("link", name="打开核对")],
            height=620,
        )
        button(approver, "放行发布").click()
        cam.shot(approver, "pilot-approve-dialog", height=620)
        approver.keyboard.press("Escape")
        approve(approver, order, FIRST, cam)
        until_pushed(opener)
        cam.shot(opener, "pilot-published", [opener.locator(".rp-task-form").first], height=900)
        finish_task(opener, "填报单并提交", "报单 DEMO-9001")

        # The last functional version of the batch, which also makes the formal one.
        open_order(opener, url, LAST)
        opener.locator("[data-field=summary]").fill(
            SUMMARY.format(sql="DEMO-1005", config="", files="sql/more.sql")
        )
        opener.fill("[data-field=formal_version]", FORMAL)
        hand_in(opener)
        to_build(opener)
        fill_build(opener, LAST, "102", {"sql/more.sql": "2"}, config=True)
        cam.shot(opener, "pilot-last", at=opener.locator("fieldset.part").nth(1), height=900)
        hand_in(opener)
        heading(opener, "开发核对包里有自己的改动").wait_for(timeout=60000)
        last = opener.url
        for n in (0, 1):
            form = opener.locator(".rp-item-form").nth(n)
            form.locator("input").fill("示例开发甲")
            form.get_by_role("button", name="已核对").click()
            opener.locator(".rp-item-form").nth(n).get_by_text("撤回").wait_for()
        opener.locator("section.section", has=heading(opener, "开发核对包里")).locator(
            ".rp-task-form button"
        ).click()
        heading(opener, "开发核对包里").wait_for(state="detached")
        finish_task(opener, "在集成环境验证能启动", "全部启动成功")
        says(opener, "等放行人放行")
        approve(approver, last, LAST)
        until_pushed(opener)

        # The formal version of the same build.
        open_order(opener, url, FORMAL)
        cam.shot(
            opener,
            "pilot-formal",
            [
                opener.locator("label", has=opener.locator("[data-field=same_build]")),
                button(opener, "核对并继续"),
            ],
            at=opener.locator("#rp-manual-card"),
        )
        hand_in(opener)
        to_build(opener)
        cam.shot(opener, "pilot-formal-build", at=opener.locator("#rp-manual-card"), height=900)

        # A list with orders in several states, and what the administrator sees.
        opener.goto(url)
        cam.shot(
            opener,
            "pilot-list",
            [button(opener, "新建发版单"), opener.locator("article.big .btn-primary").first],
            height=820,
        )
        admin.goto(f"{url}/settings")
        row = admin.locator("details", has=admin.locator("form[data-system=version_relay]"))
        row.locator("summary").click()
        form = row.locator("form")
        form.locator("[name=endpoint]").fill("http://127.0.0.1:8080")
        cam.shot(
            admin,
            "pilot-credentials",
            [
                form.locator("[name=endpoint]"),
                form.locator("[name=secret]"),
                form.get_by_role("button"),
            ],
            at=row,
            height=460,
        )
        cam.shot(
            admin,
            "pilot-two",
            [admin.locator("#rp-two-person-reason"), admin.locator("#rp-two-person-form button")],
            height=460,
        )


# ---- the check before a build ---------------------------------------------------------


def shoot_precheck(browser: Browser, work: Path, cam: Camera) -> None:
    code, folder = work / "code", work / "precheck"
    for path in (code, folder):
        path.mkdir(parents=True)

    def git(*args: str) -> None:
        who = [
            "-c",
            "user.name=示例开发甲",
            "-c",
            "user.email=demo@example.com",
            "-c",
            "commit.gpgsign=false",
        ]
        subprocess.run(["git", "-C", str(code), *who, *args], check=True, stdout=subprocess.DEVNULL)

    def commit(message: str, files: dict[str, str]) -> None:
        for name, text in files.items():
            (code / name).parent.mkdir(parents=True, exist_ok=True)
            (code / name).write_text(text, encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", message)

    def pom(name: str, *needs: str) -> str:
        used = "".join(f"<dependency><artifactId>{n}</artifactId></dependency>" for n in needs)
        return f'<project xmlns="http://maven.apache.org/POM/4.0.0"><artifactId>{name}</artifactId><dependencies>{used}</dependencies></project>'

    git("init", "-q", "-b", "last-batch")
    poms = {
        "demo-gate": ["demo-util"],
        "demo-pay": ["demo-util"],
        "demo-query": ["demo-util"],
        "demo-util": [],
    }
    commit("DEMO-1 开始", {f"{name}/pom.xml": pom(name, *needs) for name, needs in poms.items()})
    git("checkout", "-q", "-b", "DEMO_P20260101_dev")
    commit("DEMO-1001 修改查询条件", {"demo-gate/src/Query.java": "1"})
    commit("DEMO-1002 增加示例表", {"sql/demo.sql": "1"})
    commit("增加索引", {"sql/index.sql": "1"})
    commit("DEMO-1001 公共方法改名", {"demo-util/src/Util.java": "1"})
    commit("临时调整", {"demo-pay/src/Pay.java": "1"})
    layout = yaml.safe_load(
        (REPO / "packaging/precheck/出包前检查配置.yaml").read_text(encoding="utf-8")
    )
    layout |= {"repo": str(code), "deployed": ["demo-gate", "demo-pay", "demo-query"]}
    (folder / "出包前检查配置.yaml").write_text(
        yaml.safe_dump(layout, allow_unicode=True), encoding="utf-8"
    )
    shutil.copy(REPO / "packaging/precheck/汇总单.txt", folder)
    done = subprocess.run(
        [sys.executable, "-m", "pilot", "precheck", "--base", "last-batch", "--branch", "DEMO_P20260101_dev"],
        cwd=folder, env=os.environ | {"PYTHONPATH": str(REPO)}, text=True, capture_output=True,
    )  # fmt: skip
    if done.returncode != 1:
        raise SystemExit(f"出包前检查没有按预期查出问题：{done.stdout}{done.stderr}")
    print(done.stdout)
    page = browser.new_page(viewport={"width": 1280, "height": 860}, device_scale_factor=2)
    page.goto((folder / "出包前检查.html").as_uri())
    cam.shot(page, "precheck-result", height=860)
    cam.shot(page, "precheck-modules", at=page.locator("h2", has_text="公共模块").first, height=620)


# ---- the browser helper ---------------------------------------------------------------

WEBSITE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>示例发版管理</title><style>
body{margin:0;font:16px/1.6 "Microsoft YaHei","Noto Sans SC",sans-serif;color:#10243e;background:#f3f8fe}
header{background:#0a5fe0;color:#fff;padding:14px 32px;font-weight:600}main{padding:28px 32px}h1{font-size:22px}
input,button{font:inherit;padding:8px 14px;border-radius:8px;border:1px solid #a9c4e4}button{background:#0a5fe0;color:#fff}
table{border-collapse:collapse;width:100%;margin-top:18px;background:#fff}th,td{text-align:left;padding:10px 14px;border:1px solid #cfe0f3}
</style><header>示例发版管理</header><main><label>版本号 <input id="v" size="34"></label> <button id="q">查询</button>
<h1></h1><table hidden><thead><tr><th>模块</th><th>代码仓库</th><th>提交号</th></tr></thead><tbody></tbody></table></main><script>
document.getElementById('q').onclick = async () => {
  const query = new URLSearchParams({version: document.getElementById('v').value, pageNum: 1});
  const rows = await (await fetch('/list?' + query)).json();
  document.querySelector('h1').textContent = '发版单 ' + query.get('version');
  document.querySelector('table').hidden = false;
  document.querySelector('tbody').innerHTML = rows.map((r) => '<tr>' + r.map((c) => `<td>${c}</td>`).join('') + '</tr>').join('');
};</script></html>"""
MODULES = ["demo-gate", "demo-pay", "demo-query"]


class Website(BaseHTTPRequestHandler):
    def log_message(self, *_: Any) -> None: ...

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        body, kind = WEBSITE, "text/html"
        if url.path == "/list":
            asked = parse_qs(url.query).get("version", [""])[0]
            rows = [[m, f"demo-org/{m}", str(n) * 40] for n, m in enumerate(MODULES, 1)]
            body, kind = json.dumps(rows if asked == FIRST else []), "application/json"
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def shows_the_way(cam: Camera, page: Page) -> None:
    def bar(name: str) -> Locator:
        return page.get_by_role("button", name=name)

    page.locator("#v").click()
    page.keyboard.type(FIRST)
    page.locator("#q").click()
    page.get_by_text("demo-pay", exact=True).wait_for()
    cam.shot(page, "helper-walk", [bar("到了，选表格")], height=560, after=True)
    bar("到了，选表格").click()
    row = page.locator("tbody tr").nth(1)
    cam.shot(page, "helper-table", [row], height=560, after=True)
    page.get_by_text("demo-pay", exact=True).click()
    bar("只有一页").click()
    title = page.get_by_role("heading")
    cam.shot(page, "helper-version", [title], height=560, after=True)
    title.click()
    bar("没有，保存").wait_for()
    cam.shot(page, "helper-save", [bar("没有，保存")], height=560, after=True)
    bar("没有，保存").click()


def helper_job(kind: str, payload: dict[str, Any], state: Path, out: Path) -> dict[str, Any]:
    """What the helper does, with this script in the place of the person."""
    import web_pilot.demonstrate as wp

    from pilot.helper_client import perform

    real = wp.demonstrate
    wp.demonstrate = lambda *a, **k: real(
        *a, **k, on_page=lambda page: shows_the_way(Camera(out), page)
    )
    return perform(kind, payload, state, headless=True)


def assist(address: str, code: str, state: Path, out: Path, jobs: Any) -> None:
    """The helper, one job for every word in ``jobs``. A process of its own: Playwright runs once in each."""
    from pilot.helper_client import AGENT_PREFIX

    with httpx.Client(
        base_url=address, headers={"Authorization": f"Bearer {code}"}, trust_env=False, timeout=30
    ) as http:
        http.post(AGENT_PREFIX + "claim").raise_for_status()
        while jobs.get():
            while (job := http.post(AGENT_PREFIX + "claim").json()["job"]) is None:
                time.sleep(0.2)
            data = helper_job(job["kind"], job["payload"], state, out)
            http.post(
                f"{AGENT_PREFIX}jobs/{job['id']}/result", json={"ok": True, "data": data}
            ).raise_for_status()


def shoot_helper(browser: Browser, work: Path, cam: Camera) -> None:
    website = ThreadingHTTPServer(("127.0.0.1", 0), Website)
    threading.Thread(target=website.serve_forever, daemon=True).start()
    spawn = multiprocessing.get_context("spawn")
    jobs = spawn.Queue()
    state = work / "helper"
    state.mkdir(parents=True)
    with platform(work, by_summary=False) as url:
        opener, admin = sign_in(browser, url, OPENER), sign_in(browser, url, ADMIN)
        open_order(opener, url, FIRST)
        order = opener.url
        opener.goto(f"{url}/helper")
        button(opener, "生成连接码").click()
        code = opener.locator("#rp-code-text")
        code.wait_for()
        address, _, secret = code.input_value().partition("#")
        code.evaluate("(e) => { e.value = 'http://demo.example.com#连接码只显示这一次'; }")
        cam.shot(
            opener,
            "helper-connect",
            [code, opener.locator("[data-copy-for=rp-code-text]")],
            height=560,
        )
        helper = spawn.Process(
            target=assist, args=(address, secret, state, cam.out, jobs), daemon=True
        )
        helper.start()

        def work_on(start: Callable[[], None], until: Locator) -> None:
            start()
            jobs.put(True)
            until.wait_for(timeout=40000)

        for _ in range(50):
            opener.goto(f"{url}/helper")
            if opener.get_by_text("助手已经连上").count():
                break
            time.sleep(0.2)
        form = opener.locator("#rp-record-form")
        form.locator("[name=url]").fill("http://demo.example.com/")
        cam.shot(
            opener,
            "helper-record",
            [
                form.locator("[name=order_id]"),
                form.locator("[name=url]"),
                form.get_by_role("button", name="开始录制"),
            ],
            at=heading(opener, "登录要查的网站"),
            height=640,
        )
        form.locator("[name=url]").fill(f"http://127.0.0.1:{website.server_port}/")
        work_on(form.get_by_role("button", name="开始录制").click, opener.locator("#rp-check-form"))
        check = opener.locator("#rp-check-form")
        cam.shot(
            opener,
            "helper-columns",
            [check.locator("[data-column]").first, check.get_by_role("button")],
            at=heading(opener, "录好了，请核对"),
            height=900,
        )
        work_on(check.get_by_role("button").click, heading(opener, "等待启用"))
        admin.goto(f"{url}/helper")
        adopt = admin.get_by_role("button", name="启用", exact=True)
        cam.shot(admin, "helper-adopt", [adopt], at=heading(admin, "等待启用"), height=1040)
        adopt.click()
        admin.get_by_text("正在使用").first.wait_for()
        opener.goto(order)
        ask = button(opener, "让助手去查")
        cam.shot(opener, "helper-ask", [ask], at=ask, height=460)
        fill = opener.locator("#rp-use-draft")
        work_on(ask.click, fill)
        fill.click()
        cam.shot(
            opener,
            "helper-draft",
            [fill, opener.locator("[data-field=entries]"), opener.locator("#rp-draft-check")],
            at=fill,
            height=520,
        )
        jobs.put(False)
        helper.join(10)
    website.shutdown()


PARTS = {"pilot": shoot_platform, "precheck": shoot_precheck, "helper": shoot_helper}


def main() -> None:
    if len(sys.argv) < 2 or not set(sys.argv[2:]) <= set(PARTS):
        raise SystemExit(f"用法：python docs/manual/tools/shots.py 输出目录 [{' '.join(PARTS)}]")
    os.environ["TZ"] = "Asia/Shanghai"  # the pages and the check show local time
    # Pages name the account that ran a command; never the one of whoever takes the pictures.
    os.environ.update(dict.fromkeys(("LOGNAME", "USER", "LNAME", "USERNAME"), "demo-admin"))
    cam = Camera(Path(sys.argv[1]).resolve())
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        )
        for name in sys.argv[2:] or PARTS:
            PARTS[name](browser, Path(tmp) / name, cam)
        browser.close()


if __name__ == "__main__":
    main()
