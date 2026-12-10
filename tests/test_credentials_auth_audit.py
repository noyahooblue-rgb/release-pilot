"""P1-03 encrypted credentials, RBAC approval isolation, audit coverage, and R4/R6 redaction tests."""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi.testclient import TestClient

from pilot.core.config import PilotConfig
from pilot.core.sanitize import scrub_server_paths
from pilot.core.state_machine import Stage
from pilot.web.app import create_app


def _csrf(cookies: dict[str, str]) -> dict[str, str]:
    return {"X-CSRF-Token": cookies["rp_csrf"]}


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    resp = client.post("/api/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.cookies


def test_zero_plaintext_secrets_in_db_logs_html_and_api(tmp_path: Path) -> None:
    cfg = PilotConfig(data_dir=tmp_path / "vault_data")
    app = create_app(cfg)
    services = app.state.services
    admin_pw = services.initial_admin_password
    assert admin_pw is not None

    # Attach a file log handler under pilot logger to verify R4 log redaction.
    log_file = tmp_path / "pilot.log"
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    pilot_logger = logging.getLogger("pilot")
    pilot_logger.setLevel(logging.INFO)
    pilot_logger.addHandler(file_handler)

    fake_secrets = {
        "asset_platform": "FAKE_ASSET_SECRET_9911",
        "code_repo": "FAKE_REPO_TOKEN_8822",
        "build_platform": "FAKE_BUILD_SECRET_7733",
        "version_relay": "FAKE_RELAY_TOKEN_6644",
    }

    try:
        client = TestClient(app)
        admin_cookies = _login(client, "admin", admin_pw)

        for sys_name, secret_val in fake_secrets.items():
            res = client.post(
                "/api/settings/credentials",
                json={
                    "system": sys_name,
                    "username": "dev-a",
                    "secret": secret_val,
                    "endpoint": "http://127.0.0.1:9999",
                },
                cookies=admin_cookies,
            headers=_csrf(admin_cookies),
            )
            assert res.status_code == 200, res.text
            assert secret_val not in res.text

        # Unallowed system (e.g. external artifact repo) must be rejected with 400.
        bad_sys = client.post(
            "/api/settings/credentials",
            json={"system": "external_repo_x", "secret": "FAKE_X_0000"},
            cookies=admin_cookies,
            headers=_csrf(admin_cookies),
        )
        assert bad_sys.status_code == 400

        # Emit deliberate log lines containing secrets + Authorization header.
        pilot_logger.info("Connecting with Authorization: Bearer %s", fake_secrets["version_relay"])
        pilot_logger.info("Debug secret leak attempt %s", fake_secrets["code_repo"])
        file_handler.flush()

        # Check metadata endpoint, audit endpoint, and HTML home page.
        meta_resp = client.get("/api/settings/credentials", cookies=admin_cookies)
        assert meta_resp.status_code == 200
        audit_resp = client.get("/api/audit", cookies=admin_cookies)
        assert audit_resp.status_code == 200
        home_resp = client.get("/", cookies=admin_cookies)
        assert home_resp.status_code == 200

        combined_outputs = [
            meta_resp.text,
            audit_resp.text,
            home_resp.text,
            log_file.read_text(encoding="utf-8"),
        ]
        # Scan every file in data_dir (SQLite DB, WAL, encrypted vault, etc.) as raw bytes.
        raw_blobs: list[bytes] = []
        for fpath in cfg.data_dir.rglob("*"):
            if fpath.is_file():
                raw_blobs.append(fpath.read_bytes())

        for secret_val in fake_secrets.values():
            for text in combined_outputs:
                assert secret_val not in text, "Plaintext secret leaked in output!"
            raw_needle = secret_val.encode("utf-8")
            for blob in raw_blobs:
                assert raw_needle not in blob, "Plaintext secret leaked on disk!"

        # Internal decryption still returns exact stored secret for adapter usage.
        decrypted = services.credentials.get_secret("version_relay")
        assert decrypted is not None
        assert decrypted.secret == fake_secrets["version_relay"]
    finally:
        pilot_logger.removeHandler(file_handler)
        file_handler.close()


def test_operator_cannot_approve_in_ui_or_api_and_approver_can(tmp_path: Path) -> None:
    cfg = PilotConfig(data_dir=tmp_path / "rbac_data")
    app = create_app(cfg)
    services = app.state.services
    services.auth.create_user(username="dev-a", password="OpPassword123!", role="operator")
    services.auth.create_user(username="dev-b", password="AppPassword123!", role="approver")

    client = TestClient(app)
    op_cookies = _login(client, "dev-a", "OpPassword123!")
    ap_cookies = _login(client, "dev-b", "AppPassword123!")

    # Operator creates order and system moves it to PENDING_APPROVAL.
    created = client.post(
        "/api/orders",
        json={"version_name": "DEMO-ABC-V1.2.9-20260101"},
        cookies=op_cookies,
            headers=_csrf(op_cookies),
    )
    assert created.status_code == 201
    order_id = created.json()["id"]
    for st in (
        Stage.COLLECT_PLAN,
        Stage.CHECK_MATERIALS,
        Stage.BUILD,
        Stage.PACKAGE,
        Stage.INGEST,
        Stage.PENDING_APPROVAL,
    ):
        services.orders.transition(order_id, st, actor="system")

    # UI check: operator does NOT see approve button; approver DOES see approve button.
    op_html = client.get("/", cookies=op_cookies).text
    assert "rp-approve-btn" not in op_html
    ap_html = client.get("/", cookies=ap_cookies).text
    assert "rp-approve-btn" in ap_html

    # API check: operator direct POST to approve MUST return 403.
    denied = client.post(
        f"/api/orders/{order_id}/approve",
        json={"confirm_version_name": "DEMO-ABC-V1.2.9-20260101"},
        cookies=op_cookies,
            headers=_csrf(op_cookies),
    )
    assert denied.status_code == 403

    # Approver with wrong version confirmation gets 400.
    wrong = client.post(
        f"/api/orders/{order_id}/approve",
        json={"confirm_version_name": "WRONG-VERSION"},
        cookies=ap_cookies,
            headers=_csrf(ap_cookies),
    )
    assert wrong.status_code == 400

    # Approver with exact version confirmation succeeds -> PUBLISHING.
    ok = client.post(
        f"/api/orders/{order_id}/approve",
        json={"confirm_version_name": "DEMO-ABC-V1.2.9-20260101"},
        cookies=ap_cookies,
            headers=_csrf(ap_cookies),
    )
    assert ok.status_code == 200
    assert ok.json()["stage"] == Stage.PUBLISHING.value


def test_audit_covers_all_six_event_types_and_filters(tmp_path: Path) -> None:
    cfg = PilotConfig(data_dir=tmp_path / "audit_data")
    app = create_app(cfg)
    services = app.state.services
    admin_pw = services.initial_admin_password
    assert admin_pw is not None
    client = TestClient(app)
    admin_cookies = _login(client, "admin", admin_pw)

    # 1. login already recorded; 2. credential_change
    client.post(
        "/api/settings/credentials",
        json={"system": "code_repo", "secret": "FAKE_AUDIT_TOK_1234"},
        cookies=admin_cookies,
            headers=_csrf(admin_cookies),
    )
    # 3. order_create
    o = client.post(
        "/api/orders",
        json={"version_name": "DEMO-ABC-V1.2.30-20260101"},
        cookies=admin_cookies,
            headers=_csrf(admin_cookies),
    ).json()
    oid = o["id"]
    # 4. state_transition -> NEEDS_ACTION -> 5. manual_action
    services.orders.transition(oid, Stage.COLLECT_PLAN, actor="system")
    services.orders.fail_to_needs_action(oid, reason_code="TEST_FAIL", reason_message="测试失败")
    services.orders.manual_action(oid, action="retry", actor="admin")
    # 6. external_call
    services.audit.record(
        "external_call",
        actor="system",
        order_id=oid,
        target_system="code_repo",
        action="GET /api/v1/repos/demo",
        status_code=200,
        duration_ms=42,
    )

    all_events = client.get("/api/audit", cookies=admin_cookies).json()["events"]
    seen_types = {e["event_type"] for e in all_events}
    assert seen_types == {
        "login",
        "order_create",
        "state_transition",
        "manual_action",
        "credential_change",
        "external_call",
    }

    by_order = client.get(f"/api/audit?order_id={oid}", cookies=admin_cookies).json()["events"]
    assert all(e["order_id"] == oid for e in by_order)
    assert len(by_order) >= 4

    by_actor = client.get("/api/audit?actor=admin", cookies=admin_cookies).json()["events"]
    assert all(e["actor"] == "admin" for e in by_actor)


def test_r6_server_absolute_paths_are_scrubbed() -> None:
    raw = r"Failed reading C:\Pilot\Data\secret.db and \\filesrv\share\pkg and /var/lib/pilot/x"
    cleaned = scrub_server_paths(raw)
    assert r"C:\Pilot" not in cleaned
    assert r"\\filesrv" not in cleaned
    assert "/var/lib/pilot" not in cleaned
    assert "[服务端路径]" in cleaned
