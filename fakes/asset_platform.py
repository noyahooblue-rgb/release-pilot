"""Fake Asset Platform web service with fault injection (P1-04).

100% fictional data and intentionally generic HTML structure (R2 / R9).
"""

from __future__ import annotations

import secrets
import time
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
        "version_name": "DEMO-G-APP_V01.1Y_B44.10",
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
        "version_name": "DEMO-G-APP_V01.1Y_B44.10",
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
        "version_name": "DEMO-G-APP_V01.1Y_B44.10",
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
    app = FastAPI(title="FakeAssetPlatform", version="0.1.0")
    state = AssetState()
    app.state.fake_state = state

    @app.middleware("http")
    async def record_and_delay(request: Request, call_next: Any) -> Response:
        if not request.url.path.startswith("/__control"):
            state.access_log.append({"method": request.method, "path": request.url.path})
            if state.faults.slow_ms > 0:
                time.sleep(state.faults.slow_ms / 1000.0)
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
        resp.set_cookie("fake_asset_sid", sid, httponly=True)
        return resp

    def _check_auth(sid: str | None) -> None:
        if not sid or sid not in state.sessions:
            raise HTTPException(status_code=401, detail="unauthenticated")

    @app.get("/releases", response_class=HTMLResponse)
    def list_releases(
        page: int = 1,
        fake_asset_sid: str | None = Cookie(default=None),
    ) -> HTMLResponse:
        _check_auth(fake_asset_sid)
        order_ids = sorted(DEFAULT_ORDERS.keys())
        ps = max(1, state.faults.page_size)
        start = (max(1, page) - 1) * ps
        chunk = order_ids[start : start + ps]
        total_pages = (len(order_ids) + ps - 1) // ps
        rows = "".join(
            f'<tr data-order="{oid}"><td><a class="order-link" href="/releases/{oid}">{oid}</a></td>'
            f'<td>{DEFAULT_ORDERS[oid]["version_name"]}</td></tr>'
            for oid in chunk
        )
        next_link = (
            f'<a id="next-page" href="/releases?page={page + 1}">下一页</a>'
            if page < total_pages
            else ""
        )
        return HTMLResponse(
            f"""<!DOCTYPE html><html lang="zh-CN"><body>
            <h1>发版单列表（第 {page}/{total_pages} 页）</h1>
            <table id="release-list-table"><tbody>{rows}</tbody></table>
            {next_link}
            </body></html>"""
        )

    @app.get("/releases/{order_no}", response_class=HTMLResponse)
    def release_detail(
        order_no: str,
        fake_asset_sid: str | None = Cookie(default=None),
    ) -> HTMLResponse:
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
        rows = "".join(
            f'<tr class="req-row">'
            f'<td class="col-module">{e["module"]}</td>'
            f'<td class="col-repo">{e["repo"]}</td>'
            f'<td class="col-branch">{e["branch"]}</td>'
            f'<td class="col-commit">{e["commit"]}</td>'
            f'<td class="col-manual">{e["manual_path"]}</td>'
            f'<td class="col-sql">{"是" if e["sql_flag"] else "否"}</td>'
            f"</tr>"
            for e in entries
        )
        return HTMLResponse(
            f"""<!DOCTYPE html><html lang="zh-CN"><body>
            <h1 id="order-title">{order_no}</h1>
            <div id="order-version">{order["version_name"]}</div>
            <table id="{table_id}"><tbody>{rows}</tbody></table>
            </body></html>"""
        )

    return app
