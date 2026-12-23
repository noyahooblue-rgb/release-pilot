"""The two-person switch and the config file work through the real entry points."""

from __future__ import annotations

import io
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import pilot.__main__ as cli
from pilot.core.config import PilotConfig
from pilot.web.app import CSRF_HEADER_NAME, create_app


def _login(app: Any, username: str, password: str) -> TestClient:
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post("/api/login", json={"username": username, "password": password})
    client.headers[CSRF_HEADER_NAME] = resp.json()["csrf_token"]
    return client


def test_admin_can_switch_two_person_approval_and_it_is_audited(tmp_path: Path) -> None:
    app = create_app(PilotConfig(data_dir=tmp_path))
    services = app.state.services
    client = _login(app, "admin", services.initial_admin_password)
    resp = client.post("/api/settings/approval", json={"two_person_required": False, "reason": "演练"})
    assert resp.status_code == 200, resp.text
    assert services.orders.two_person_required() is False
    events = services.audit.query(event_type="settings_change")
    assert [e.action for e in events] == ["two_person_approval_off"]


def test_config_file_is_loaded_and_the_command_line_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(cli, "create_app", lambda cfg: seen.setdefault("cfg", cfg))
    monkeypatch.setattr(cli.uvicorn, "run", lambda _app, **kw: seen.update(kw))
    path = tmp_path / "config.yaml"
    path.write_text(f"data_dir: {(tmp_path / 'a').as_posix()}\nport: 8123\nrelay_project: DEMO\n", encoding="utf-8")

    assert cli.main(["--config", str(path), "--data-dir", str(tmp_path / "b")]) == 0
    assert seen["cfg"].relay_project == "DEMO"
    assert seen["cfg"].data_dir == tmp_path / "b"
    assert (seen["host"], seen["port"]) == ("127.0.0.1", 8123)


def test_config_file_cannot_open_the_service_to_the_network(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("host: 0.0.0.0\n", encoding="utf-8")
    assert cli.main(["--config", str(path)]) == 2
    assert "--allow-lan" in capsys.readouterr().err


def test_settings_page_tells_configured_from_missing_credentials(tmp_path: Path) -> None:
    app = create_app(PilotConfig(data_dir=tmp_path))
    services = app.state.services
    client = _login(app, "admin", services.initial_admin_password)
    page = client.get("/settings").text
    assert "已配置" not in page and "未配置" in page
    services.credentials.set_credential("code_repo", secret="demo-secret-value", actor="admin")
    assert client.get("/settings").text.count("已配置") == 1


def test_set_user_makes_a_fresh_install_usable_and_ends_old_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def set_user(password: str, *extra: str) -> int:
        monkeypatch.setattr(sys, "stdin", io.StringIO(password + "\n"))
        return cli.main(["set-user", "--data-dir", str(tmp_path), "--username", "admin", "--role", "admin", *extra])

    app = create_app(PilotConfig(data_dir=tmp_path))
    assert set_user("demo-first-pass") == 0
    client = _login(app, "admin", "demo-first-pass")
    assert client.get("/api/me").status_code == 200
    assert set_user("demo-second-pass") == 0
    assert client.get("/api/me").status_code == 401
    assert _login(app, "admin", "demo-second-pass").get("/api/me").status_code == 200

    monkeypatch.setattr(sys, "stdin", io.StringIO("demo-third-pass\n"))
    demote = ["set-user", "--data-dir", str(tmp_path), "--username", "admin", "--role", "operator"]
    assert cli.main(demote) == 2
    missing = ["set-user", "--data-dir", str(tmp_path / "typo"), "--username", "a", "--role", "admin"]
    assert cli.main(missing) == 2
    assert not (tmp_path / "typo").exists()
    assert set_user("short") == 2
    assert set_user("", "--password=demo-visible-pass") == 2
    out = capsys.readouterr()
    assert "demo-" not in out.out + out.err
