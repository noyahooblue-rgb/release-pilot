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


#: The same page of a website that asks with POST.
POST_PAGE = PAGE.replace(
    "fetch('/list?' + query)",
    "fetch('/ask', {method: 'POST', headers: {'Content-Type': 'application/json'},"
    " body: JSON.stringify({op: 'list', ...Object.fromEntries(query)})})",
)


class Site(BaseHTTPRequestHandler):
    changed = False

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
            asks = CHANGED if self.changed else POST_PAGE
            return self.answer(asks if url.path == "/post" else PAGE, "text/html")
        self.table(parse_qs(url.query)["version"][0])

    def do_POST(self) -> None:
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.table(asked["version"] if asked["op"] == "list" else "")

    def table(self, version: str) -> None:
        found = version == FEATURE
        rows = [["demo-core", "1" * 40], ["demo-pay", "2" * 40]] if found else []
        self.answer(json.dumps(rows), "application/json")


#: The website after an update: it sends one field more.
CHANGED = POST_PAGE.replace("{op: 'list',", "{op: 'list', extra: 1,")


def shows_the_way(page: Any) -> None:
    page.locator("#v").click()
    page.keyboard.type(FEATURE)
    page.locator("#q").click()
    page.get_by_text("demo-pay").wait_for()
    page.get_by_role("button", name="到了，选表格").click()
    page.get_by_text("demo-pay").click()
    page.get_by_role("button", name="只有一页").click()
    page.get_by_role("heading").click()
    if page.url.endswith("/post"):
        page.get_by_label("只是查询 1").check()
        page.get_by_role("button", name="勾好了").click()
    page.get_by_role("button", name="没有，保存").click()


def by_a_robot(kind: str, payload: dict[str, Any], state: Path) -> dict[str, Any]:
    import web_pilot.demonstrate as wp

    real = wp.demonstrate
    wp.demonstrate = lambda *a, **k: real(*a, **k, on_page=shows_the_way)
    return perform(kind, payload, state, headless=True)


@pytest.mark.parametrize("path", ["", "post"])
def test_recorded_once_and_then_looked_up(
    tmp_path: Path, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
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
            "url": f"http://127.0.0.1:{server.server_port}/{path}",
            "order_id": desk.oid,
        }
        recorded = done(desk.opener.post("/api/helper/record", json=body))
        assert recorded["state"] == "DONE", recorded
        columns = {"module": "模块", "commit": "提交号"}
        checked = done(desk.check(recorded["id"], columns=columns))
        assert checked["state"] == "DONE", checked
        result = desk.services.helper.job(recorded["id"], "opener").result
        text = result["flow"]
        # The request that proves the table is up to date.
        assert ("/ask" if path else "/list") in text
        page = desk.boss.get("/helper").text
        assert "判断不了表格有没有更新完" not in page
        assert ("&#34;op&#34;: &#34;list&#34;" in page) is bool(path)
        assert result["writes"] == []
        body = {"job_id": checked["id"], "recorded_by": "opener", "sha256": seal(text, columns)}
        assert desk.boss.post("/api/helper/adopt", json=body).status_code == 200

        found = done(desk.query())
        assert found["state"] == "DONE", found
        page = desk.opener.get(f"/orders/{desk.oid}").text
        assert f"demo-pay\t\t\t{'2' * 40}" in page and "版本号来自标题" in page

        monkeypatch.setattr(Site, "changed", True)
        again = done(desk.query())
        assert again["state"] == ("FAILED" if path else "DONE")
        assert ("/ask，它和录制时确认过的不一样" in again["message"]) is bool(path), again
    finally:
        server.shutdown()
        server.server_close()
