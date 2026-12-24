"""The helper with the real web-pilot and a browser; web-pilot is only in the helper's own package."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from test_helper import Desk
from test_manual_steps import FEATURE

from pilot.core.helper import digest
from pilot.helper_client import Helper, perform

pytest.importorskip("web_pilot.demonstrate")

PAGE = """<!doctype html><meta charset="utf-8"><label>版本 <input id="v"></label>
<button id="q">查询</button><table id="g"><thead><tr><th>模块</th><th>提交号</th></tr></thead>
<tbody id="t"></tbody></table><script>
document.getElementById('q').onclick = async () => {
  const body = JSON.stringify({version: document.getElementById('v').value, pageNum: 1});
  const rows = await (await fetch('/list', {method: 'POST', body})).json();
  document.getElementById('t').innerHTML =
    rows.map(r => `<tr><td>${r[0]}</td><td>${r[1]}</td></tr>`).join('');
};</script>"""


class Site(BaseHTTPRequestHandler):
    def log_message(self, *_: Any) -> None: ...

    def answer(self, body: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self) -> None:
        self.answer(PAGE)

    def do_POST(self) -> None:
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        found = asked["version"] == FEATURE
        self.answer(json.dumps([["demo-core", "1" * 40], ["demo-pay", "2" * 40]] if found else []))


def shows_the_way(page: Any) -> None:
    page.locator("#v").click()
    page.keyboard.type(FEATURE)
    page.locator("#q").click()
    page.get_by_text("demo-pay").wait_for()
    page.get_by_role("button", name="到了，选表格").click()
    page.get_by_text("demo-pay").click()
    page.get_by_role("button", name="只有一页").click()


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
        blocked = done(desk.check(recorded["id"], columns=columns))
        assert blocked["state"] == "FAILED" and "/list" in blocked["message"]

        writes = desk.services.helper.job(recorded["id"], "opener").result["writes"]
        assert "{input.version}" in writes[0]
        checked = done(desk.check(recorded["id"], columns=columns, confirmed=writes))
        assert checked["state"] == "DONE", checked
        text = desk.services.helper.job(checked["id"], "opener").result["flow"]
        body = {"job_id": checked["id"], "recorded_by": "opener", "sha256": digest(text)}
        assert "放行的查询请求" in desk.boss.get("/helper").text
        assert desk.boss.post("/api/helper/adopt", json=body).status_code == 200

        found = done(desk.query())
        assert found["state"] == "DONE", found
        page = desk.opener.get(f"/orders/{desk.oid}").text
        assert f"demo-pay\t\t\t{'2' * 40}" in page
    finally:
        server.shutdown()
        server.server_close()
