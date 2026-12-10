"""P1-11 tests: Workbench HTML pages, CSRF/Origin guard, RBAC UI isolation, R4 no-echo, and loopback guard."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pilot.__main__ import is_loopback_host, validate_bind_host
from pilot.core.config import PilotConfig
from pilot.core.state_machine import Stage
from pilot.web.app import create_app


def _login_client(app, username: str, password: str) -> TestClient:
    client = TestClient(app)
    resp = client.post("/api/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    client.headers["X-CSRF-Token"] = resp.json()["csrf_token"]
    return client


def test_p1_11_workbench_pages_offline_safe_and_rbac_isolated(tmp_path: Path) -> None:
    cfg = PilotConfig(data_dir=tmp_path / "wb_data")
    app = create_app(cfg)
    services = app.state.services
    admin_pw = services.initial_admin_password
    assert admin_pw is not None
    services.auth.create_user(username="op-user", password="OpPassword123!", role="operator")
    services.auth.create_user(username="ap-user", password="ApPassword123!", role="approver")

    op_client = _login_client(app, "op-user", "OpPassword123!")
    ap_client = _login_client(app, "ap-user", "ApPassword123!")
    admin_client = _login_client(app, "admin", admin_pw)

    # /api/me reflects role capabilities accurately.
    me_op = op_client.get("/api/me").json()
    assert me_op["can_approve"] is False and me_op["can_manage_credentials"] is False
    me_ap = ap_client.get("/api/me").json()
    assert me_ap["can_approve"] is True and me_ap["can_manage_credentials"] is False
    me_admin = admin_client.get("/api/me").json()
    assert me_admin["can_approve"] is True and me_admin["can_manage_credentials"] is True

    # Create order and advance to PENDING_APPROVAL.
    created = op_client.post("/api/orders", json={"version_name": "DEMO-ABC-V1.2.18-20260101"})
    assert created.status_code == 201
    oid = created.json()["id"]
    for st in (
        Stage.COLLECT_PLAN,
        Stage.CHECK_MATERIALS,
        Stage.BUILD,
        Stage.PACKAGE,
        Stage.INGEST,
        Stage.PENDING_APPROVAL,
    ):
        services.orders.transition(oid, st, actor="system")

    # Home and detail pages contain zero external CDN URLs (100% offline-safe).
    for path in ("/", f"/orders/{oid}", "/settings"):
        html = admin_client.get(path).text
        assert "https://cdn." not in html
        assert "fonts.googleapis.com" not in html
        assert "/static/tokens.css" in html
        assert "/static/workbench.js" in html

    # Detail page RBAC: operator never sees approve button; approver sees double-confirm input.
    op_detail = op_client.get(f"/orders/{oid}").text
    assert "rp-approve-btn" not in op_detail
    assert "rp-confirm-version" not in op_detail

    ap_detail = ap_client.get(f"/orders/{oid}").text
    assert "rp-approve-btn" in ap_detail
    assert "rp-confirm-version" in ap_detail

    # Settings page: admin saves credential; secret never echoed in HTML.
    secret_val = "FAKE_WB_SECRET_778899"
    save_res = admin_client.post(
        "/api/settings/credentials",
        json={"system": "code_repo", "username": "bot", "secret": secret_val, "endpoint": "http://127.0.0.1:9002"},
    )
    assert save_res.status_code == 200
    settings_html = admin_client.get("/settings").text
    assert "已配置" in settings_html
    assert secret_val not in settings_html

    # Non-admin sees permission notice on /settings.
    op_settings = op_client.get("/settings").text
    assert "仅管理员" in op_settings

    # Logout clears session cookie.
    assert op_client.post("/api/logout").status_code == 200
    assert op_client.get("/api/me").status_code == 401


def test_p1_11_same_origin_csrf_guard_blocks_cross_origin_writes(tmp_path: Path) -> None:
    cfg = PilotConfig(data_dir=tmp_path / "csrf_data")
    app = create_app(cfg)
    admin_pw = app.state.services.initial_admin_password
    assert admin_pw is not None
    client = _login_client(app, "admin", admin_pw)

    # Cross-origin Origin header MUST be rejected with 403.
    bad_origin = client.post(
        "/api/orders",
        json={"version_name": "DEMO-ABC-V1.2.19-20260101"},
        headers={"Origin": "https://evil.example.com"},
    )
    assert bad_origin.status_code == 403

    # Cross-origin Referer header (when Origin absent) MUST also be rejected with 403.
    bad_referer = client.post(
        "/api/orders",
        json={"version_name": "DEMO-ABC-V1.2.19-20260101"},
        headers={"Referer": "https://evil.example.com/attack.html"},
    )
    assert bad_referer.status_code == 403

    # Same-origin Origin header succeeds.
    ok_origin = client.post(
        "/api/orders",
        json={"version_name": "DEMO-ABC-V1.2.19-20260101"},
        headers={"Origin": "http://testserver"},
    )
    assert ok_origin.status_code == 201


def test_p1_11_loopback_host_guard() -> None:
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("0.0.0.0") is False
    assert is_loopback_host("192.0.2.10") is False

    assert validate_bind_host("127.0.0.1") == "127.0.0.1"
    with pytest.raises(ValueError, match="回环"):
        validate_bind_host("0.0.0.0", allow_lan=False)
    assert validate_bind_host("0.0.0.0", allow_lan=True) == "0.0.0.0"
