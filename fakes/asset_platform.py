"""Fake Asset Platform web service with client-side JS rendering & fault injection (P1-04 / P1-05).

100% fictional data and intentionally generic HTML structure (R2 / R9).
The /releases and /releases/{order_no} pages render their tables dynamically via
client-side JavaScript fetching JSON from /api/releases*, so a plain HTTP/HTML
scraper sees zero rows and real browser execution (Playwright) is required.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import dataclass, field
from typing import Any

from fastapi import Cookie, FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel


@dataclass
class AssetFaults:
    login_fail: bool = False
    slow_ms: int = 0
    rename_element: bool = False
    page_size: int = 2
    conflict_commit: bool = False


DEFAULT_ORDERS: dict[str, dict[str, Any]] = {
    "DEMO-REQ-101": {
        "order_no": "DEMO-REQ-101",
        "version_name": "DEMO-ABC-V1.2.3-20260101",
        "entries": [
            {
                "module": "demo-core",
                "repo": "demo-org/demo-core",
                "branch": "release/b44",
                "commit": "1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "manual_path": "docs/manual-core.md",
                "sql_flag": True,
            },
            {
                "module": "demo-pay",
                "repo": "demo-org/demo-pay",
                "branch": "release/b44",
                "commit": "2222222bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                "manual_path": "docs/manual-pay.md",
                "sql_flag": False,
            },
        ],
    },
    "DEMO-REQ-102": {
        "order_no": "DEMO-REQ-102",
        "version_name": "DEMO-ABC-V1.2.3-20260101",
        "entries": [
            {
                # Duplicate of demo-core from DEMO-REQ-101 (should be deduplicated).
                "module": "demo-core",
                "repo": "demo-org/demo-core",
                "branch": "release/b44",
                "commit": "1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "manual_path": "docs/manual-core.md",
                "sql_flag": True,
            },
            {
                "module": "demo-web",
                "repo": "demo-org/demo-web",
                "branch": "release/b44",
                "commit": "3333333ccccccccccccccccccccccccccccccccc",
                "manual_path": "docs/manual-web.md",
                "sql_flag": False,
            },
        ],
    },
    "DEMO-REQ-103": {
        "order_no": "DEMO-REQ-103",
        "version_name": "DEMO-ABC-V1.2.3-20260101",
        "entries": [
            {
                "module": "demo-notify",
                "repo": "demo-org/demo-notify",
                "branch": "release/b44",
                "commit": "4444444ddddddddddddddddddddddddddddddddd",
                "manual_path": "docs/manual-notify.md",
                "sql_flag": False,
            },
        ],
    },
}


class FaultUpdate(BaseModel):
    login_fail: bool | None = None
    slow_ms: int | None = None
    rename_element: bool | None = None
    page_size: int | None = None
    conflict_commit: bool | None = None


@dataclass
class AssetState:
    faults: AssetFaults = field(default_factory=AssetFaults)
    sessions: set[str] = field(default_factory=set)
    access_log: list[dict[str, str]] = field(default_factory=list)


def create_asset_app() -> FastAPI:
    app = FastAPI(title="FakeAssetPlatform", version="0.2.0")
    state = AssetState()
    app.state.fake_state = state

    @app.middleware("http")
    async def record_and_delay(request: Request, call_next: Any) -> Response:
        if not request.url.path.startswith("/__control"):
            state.access_log.append({"method": request.method, "path": request.url.path})
            if state.faults.slow_ms > 0:
                await asyncio.sleep(state.faults.slow_ms / 1000.0)
        resp: Response = await call_next(request)
        return resp

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "fake-asset-platform"}

    @app.post("/__control/faults")
    def set_faults(body: FaultUpdate) -> dict[str, Any]:
        updates = body.model_dump(exclude_none=True) if hasattr(body, "model_dump") else body.dict(exclude_none=True)
        for k, v in updates.items():
            setattr(state.faults, k, v)
        return state.faults.__dict__

    @app.post("/__control/reset")
    def reset() -> dict[str, str]:
        state.faults = AssetFaults()
        state.sessions.clear()
        state.access_log.clear()
        return {"status": "reset"}

    @app.get("/__control/audit")
    def audit() -> dict[str, Any]:
        return {"access_log": list(state.access_log)}

    @app.get("/login", response_class=HTMLResponse)
    def login_page() -> HTMLResponse:
        return HTMLResponse(
            """<!DOCTYPE html><html lang="zh-CN"><body>
            <h1>虚构资产平台登录</h1>
            <form id="asset-login-form" method="post" action="/login">
              <input name="username" id="asset-user" type="text">
              <input name="password" id="asset-pass" type="password">
              <button id="asset-submit" type="submit">登录</button>
            </form></body></html>"""
        )

    @app.post("/login")
    def do_login(username: str = Form(...), password: str = Form(...)) -> Response:
        if state.faults.login_fail or not username.strip() or not password.strip():
            raise HTTPException(status_code=401, detail="login failed")
        sid = secrets.token_hex(12)
        state.sessions.add(sid)
        resp = RedirectResponse(url="/releases", status_code=303)
        resp.set_cookie("fake_asset_sid", sid, httponly=True, samesite="lax")
        return resp

    def _check_auth(sid: str | None) -> None:
        if not sid or sid not in state.sessions:
            raise HTTPException(status_code=401, detail="unauthenticated")

    @app.get("/api/releases")
    def api_list_releases(
        page: int = 1,
        fake_asset_sid: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _check_auth(fake_asset_sid)
        order_ids = sorted(DEFAULT_ORDERS.keys())
        ps = max(1, state.faults.page_size)
        cur_page = max(1, page)
        start = (cur_page - 1) * ps
        chunk = order_ids[start : start + ps]
        total_pages = (len(order_ids) + ps - 1) // ps
        return {
            "page": cur_page,
            "total_pages": total_pages,
            "has_next": cur_page < total_pages,
            "next_url": f"/releases?page={cur_page + 1}" if cur_page < total_pages else None,
            "orders": [
                {
                    "order_no": oid,
                    "version_name": DEFAULT_ORDERS[oid]["version_name"],
                    "detail_url": f"/releases/{oid}",
                }
                for oid in chunk
            ],
        }

    @app.get("/api/releases/{order_no}")
    def api_release_detail(
        order_no: str,
        fake_asset_sid: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _check_auth(fake_asset_sid)
        order = DEFAULT_ORDERS.get(order_no)
        if order is None:
            raise HTTPException(status_code=404, detail="order not found")
        entries = [dict(e) for e in order["entries"]]
        if state.faults.conflict_commit and order_no == "DEMO-REQ-102":
            for e in entries:
                if e["module"] == "demo-core":
                    e["commit"] = "9999999fffffffffffffffffffffffffffffffff"
        table_id = "renamed-items-grid" if state.faults.rename_element else "req-entries-table"
        return {
            "order_no": order_no,
            "version_name": order["version_name"],
            "table_id": table_id,
            "entries": entries,
        }

    @app.get("/releases", response_class=HTMLResponse)
    def list_releases(
        page: int = 1,
        fake_asset_sid: str | None = Cookie(default=None),
    ) -> HTMLResponse:
        _check_auth(fake_asset_sid)
        cur_page = max(1, page)
        return HTMLResponse(
            f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><title>发版单列表</title></head><body>
            <div id="app" data-page="{cur_page}">正在加载发版单列表...</div>
            <script>
            (async function () {{
              const page = {cur_page};
              const resp = await fetch('/api/releases?page=' + page, {{ credentials: 'same-origin' }});
              if (!resp.ok) {{
                document.getElementById('app').textContent = '加载失败: HTTP ' + resp.status;
                return;
              }}
              const data = await resp.json();
              const root = document.getElementById('app');
              root.textContent = '';
              const h1 = document.createElement('h1');
              h1.textContent = '发版单列表（第 ' + data.page + '/' + data.total_pages + ' 页）';
              root.appendChild(h1);

              const table = document.createElement('table');
              table.id = 'release-list-table';
              const tbody = document.createElement('tbody');
              for (const item of data.orders) {{
                const tr = document.createElement('tr');
                tr.dataset.order = item.order_no;
                const td1 = document.createElement('td');
                const a = document.createElement('a');
                a.className = 'order-link';
                a.href = item.detail_url;
                a.textContent = item.order_no;
                td1.appendChild(a);
                const td2 = document.createElement('td');
                td2.textContent = item.version_name;
                tr.appendChild(td1);
                tr.appendChild(td2);
                tbody.appendChild(tr);
              }}
              table.appendChild(tbody);
              root.appendChild(table);

              if (data.has_next && data.next_url) {{
                const nxt = document.createElement('a');
                nxt.id = 'next-page';
                nxt.href = data.next_url;
                nxt.textContent = '下一页';
                root.appendChild(nxt);
              }}
              document.body.dataset.rendered = '1';
            }})();
            </script>
            </body></html>"""
        )

    @app.get("/releases/{order_no}", response_class=HTMLResponse)
    def release_detail(
        order_no: str,
        fake_asset_sid: str | None = Cookie(default=None),
    ) -> HTMLResponse:
        _check_auth(fake_asset_sid)
        if order_no not in DEFAULT_ORDERS:
            raise HTTPException(status_code=404, detail="order not found")
        safe_order_json = json.dumps(order_no)
        return HTMLResponse(
            f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><title>发版单详情</title></head><body>
            <div id="app">正在加载发版单详情...</div>
            <script>
            (async function () {{
              const orderNo = {safe_order_json};
              const resp = await fetch('/api/releases/' + encodeURIComponent(orderNo), {{ credentials: 'same-origin' }});
              if (!resp.ok) {{
                document.getElementById('app').textContent = '加载失败: HTTP ' + resp.status;
                return;
              }}
              const data = await resp.json();
              const root = document.getElementById('app');
              root.textContent = '';

              const h1 = document.createElement('h1');
              h1.id = 'order-title';
              h1.textContent = data.order_no;
              root.appendChild(h1);

              const ver = document.createElement('div');
              ver.id = 'order-version';
              ver.textContent = data.version_name;
              root.appendChild(ver);

              const table = document.createElement('table');
              table.id = data.table_id;
              const tbody = document.createElement('tbody');
              for (const e of data.entries) {{
                const tr = document.createElement('tr');
                tr.className = 'req-row';
                const cols = [
                  ['col-module', e.module],
                  ['col-repo', e.repo],
                  ['col-branch', e.branch],
                  ['col-commit', e.commit],
                  ['col-manual', e.manual_path],
                  ['col-sql', e.sql_flag ? '是' : '否'],
                ];
                for (const [cls, val] of cols) {{
                  const td = document.createElement('td');
                  td.className = cls;
                  td.textContent = val;
                  tr.appendChild(td);
                }}
                tbody.appendChild(tr);
              }}
              table.appendChild(tbody);
              root.appendChild(table);
              document.body.dataset.rendered = '1';
            }})();
            </script>
            </body></html>"""
        )

    return app
