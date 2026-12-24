"""The helper with the real web-pilot and a browser; web-pilot is only in the helper's own package."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from test_helper import Desk
from test_manual_steps import FEATURE

from pilot.core.helper import seal
from pilot.helper_client import Helper, perform

pytest.importorskip("web_pilot.demonstrate")

PAGE = """<!doctype html><meta charset="utf-8"><h1></h1><label>版本 <input id="v"></label>
<button id="q">查询</button><table id="g"><thead><tr><th>模块</th><th>提交号</th></tr></thead>
<tbody id="t"></tbody></table><script>
document.getElementById('q').onclick = async () => {
  const query = new URLSearchParams({version: document.getElementById('v').value, pageNum: 1});
  const rows = await (await fetch('/list?' + query)).json();
  document.querySelector('h1').textContent = '发版单 ' + query.get('version');
  document.getElementById('t').innerHTML =
    rows.map(r => `<tr><td>${r[0]}</td><td>${r[1]}</td></tr>`).join('');
};</script>"""


class Site(BaseHTTPRequestHandler):
    def log_message(self, *_: Any) -> None: ...

    def answer(self, body: str, kind: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if url.path != "/list":
            return self.answer(PAGE, "text/html")
        found = parse_qs(url.query)["version"] == [FEATURE]
        rows = [["demo-core", "1" * 40], ["demo-pay", "2" * 40]] if found else []
        self.answer(json.dumps(rows), "application/json")


def shows_the_way(page: Any) -> None:
    page.locator("#v").click()
    page.keyboard.type(FEATURE)
    page.locator("#q").click()
    page.get_by_text("demo-pay").wait_for()
    page.get_by_role("button", name="到了，选表格").click()
    page.get_by_text("demo-pay").click()
    page.get_by_role("button", name="只有一页").click()
    page.get_by_role("heading").click()
    page.get_by_role("button", name="没有，保存").click()


def by_a_robot(kind: str, payload: dict[str, Any], state: Path) -> dict[str, Any]:
    import web_pilot.demonstrate as wp

    real = wp.demonstrate
    wp.demonstrate = lambda *a, **k: real(*a, **k, on_page=shows_the_way)
    return perform(kind, payload, state, headless=True)


def test_recorded_once_and_then_looked_up(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        desk = Desk(tmp_path)
        helper = Helper(desk.agent, tmp_path, by_a_robot)

        def done(reply: Any) -> dict[str, Any]:
            assert reply.status_code == 201, reply.text
            job_id = reply.json()["job_id"]
            assert helper.once()
            return desk.state(job_id)

        body = {
            "step": "COLLECT_PLAN",
            "url": f"http://127.0.0.1:{server.server_port}/",
            "order_id": desk.oid,
        }
        recorded = done(desk.opener.post("/api/helper/record", json=body))
        assert recorded["state"] == "DONE", recorded
        columns = {"module": "模块", "commit": "提交号"}
        checked = done(desk.check(recorded["id"], columns=columns))
        assert checked["state"] == "DONE", checked
        text = desk.services.helper.job(recorded["id"], "opener").result["flow"]
        assert "/list" in text  # the request that proves the table is up to date
        assert "判断不了表格有没有更新完" not in desk.boss.get("/helper").text
        body = {"job_id": checked["id"], "recorded_by": "opener", "sha256": seal(text, columns)}
        assert desk.boss.post("/api/helper/adopt", json=body).status_code == 200

        found = done(desk.query())
        assert found["state"] == "DONE", found
        page = desk.opener.get(f"/orders/{desk.oid}").text
        assert f"demo-pay\t\t\t{'2' * 40}" in page and "版本号来自标题" in page
    finally:
        server.shutdown()
        server.server_close()
