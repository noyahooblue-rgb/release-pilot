"""RB2a (P1-RP5): authentication on by default, logout kills the session, CSRF token, login lockout."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from pilot.core.auth import LOGIN_LOCK_MINUTES, LOGIN_MAX_FAILURES
from pilot.core.config import PilotConfig
from pilot.core.state_machine import Stage
from pilot.web.app import CSRF_COOKIE_NAME, CSRF_HEADER_NAME, SESSION_COOKIE_NAME, create_app

PUBLIC_ROUTES = {("GET", "/health"), ("GET", "/"), ("POST", "/api/login")}


def _app(tmp_path: Path) -> Any:
    return create_app(PilotConfig(data_dir=tmp_path / "rb2a"))


def _login(app: Any, username: str, password: str) -> TestClient:
    client = TestClient(app)
    resp = client.post("/api/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    token = client.cookies.get(CSRF_COOKIE_NAME)
    assert token, "login must hand out a CSRF token cookie"
    assert resp.json()["csrf_token"] == token
    client.headers[CSRF_HEADER_NAME] = token
    return client


def _admin(app: Any) -> TestClient:
    pw = app.state.services.initial_admin_password
    assert pw is not None
    return _login(app, "admin", pw)


def test_every_route_but_the_public_ones_requires_a_session(tmp_path: Path) -> None:
    app = _app(tmp_path)
    anon = TestClient(app, follow_redirects=False)
    checked = 0
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        path = route.path.replace("{order_id}", "ORD-X")
        for method in route.methods:
            if (method, route.path) in PUBLIC_ROUTES:
                continue
            resp = anon.request(method, path, json={})
            checked += 1
            if route.path.startswith("/api/"):
                assert resp.status_code == 401, (method, route.path, resp.status_code)
            else:
                assert resp.status_code in (302, 303), (method, route.path, resp.status_code)
                assert resp.headers["location"] == "/"
    assert checked >= 12


def test_home_page_without_a_session_shows_only_the_login_form(tmp_path: Path) -> None:
    app = _app(tmp_path)
    admin = _admin(app)
    assert admin.post("/api/orders", json={"version_name": "DEMO-ABC-V1.2.40-20260101"}).status_code == 201
    html = TestClient(app).get("/").text
    assert "rp-login-form" in html
    assert "DEMO-ABC-V1.2.40-20260101" not in html


def test_logout_deletes_the_session_so_a_replayed_cookie_is_dead(tmp_path: Path) -> None:
    app = _app(tmp_path)
    services = app.state.services
    services.auth.create_user(username="ap-user", password="ApPassword123!", role="approver")
    ap = _login(app, "ap-user", "ApPassword123!")
    oid = ap.post("/api/orders", json={"version_name": "DEMO-ABC-V1.2.41-20260101"}).json()["id"]
    for st in (Stage.COLLECT_PLAN, Stage.CHECK_MATERIALS, Stage.BUILD, Stage.PACKAGE, Stage.INGEST, Stage.PENDING_APPROVAL):
        services.orders.transition(oid, st, actor="system")
    stolen_session = ap.cookies.get(SESSION_COOKIE_NAME)
    stolen_csrf = ap.headers[CSRF_HEADER_NAME]
    assert services.auth.active_session_count() == 1

    assert ap.post("/api/logout").status_code == 200
    assert services.auth.active_session_count() == 0

    replay = TestClient(app, cookies={SESSION_COOKIE_NAME: stolen_session, CSRF_COOKIE_NAME: stolen_csrf})
    replay.headers[CSRF_HEADER_NAME] = stolen_csrf
    assert replay.get("/api/me").status_code == 401
    resp = replay.post(f"/api/orders/{oid}/approve", json={"confirm_version_name": "DEMO-ABC-V1.2.41-20260101"})
    assert resp.status_code == 401
    assert services.orders.get_order(oid).stage == Stage.PENDING_APPROVAL


def test_writes_need_the_csrf_token_of_their_own_session(tmp_path: Path) -> None:
    app = _app(tmp_path)
    app.state.services.auth.create_user(username="op-user", password="OpPassword123!", role="operator")
    admin = _admin(app)
    other = _login(app, "op-user", "OpPassword123!")
    body = {"version_name": "DEMO-ABC-V1.2.42-20260101"}

    del admin.headers[CSRF_HEADER_NAME]
    # No Origin, no Referer, no token: used to pass the same-origin check, must not any more.
    assert admin.post("/api/orders", json=body).status_code == 403
    admin.headers[CSRF_HEADER_NAME] = "rpc_" + "x" * 43
    assert admin.post("/api/orders", json=body).status_code == 403
    admin.headers[CSRF_HEADER_NAME] = other.headers[CSRF_HEADER_NAME]
    assert admin.post("/api/orders", json=body).status_code == 403
    admin.headers[CSRF_HEADER_NAME] = admin.cookies.get(CSRF_COOKIE_NAME)
    assert admin.post("/api/orders", json=body).status_code == 201
    # The Origin check stays as a second line.
    resp = admin.post("/api/orders", json=body, headers={"Origin": "https://evil.example.com"})
    assert resp.status_code == 403


def test_cookie_flags(tmp_path: Path) -> None:
    app = _app(tmp_path)
    client = TestClient(app)
    resp = client.post("/api/login", json={"username": "admin", "password": app.state.services.initial_admin_password})
    cookies = resp.headers.get_list("set-cookie")
    sess = next(c for c in cookies if c.startswith(SESSION_COOKIE_NAME + "="))
    csrf = next(c for c in cookies if c.startswith(CSRF_COOKIE_NAME + "="))
    assert "httponly" in sess.lower() and "samesite=strict" in sess.lower()
    assert "httponly" not in csrf.lower() and "samesite=strict" in csrf.lower()


def test_login_lockout_after_repeated_failures_and_same_answer_for_unknown_users(tmp_path: Path) -> None:
    app = _app(tmp_path)
    services = app.state.services
    services.auth.create_user(username="op-user", password="OpPassword123!", role="operator")
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    services.auth.clock = lambda: now[0]
    client = TestClient(app)

    def attempt(user: str, pw: str) -> Any:
        return client.post("/api/login", json={"username": user, "password": pw})

    answers = set()
    for _ in range(LOGIN_MAX_FAILURES):
        r1 = attempt("op-user", "wrong-password")
        r2 = attempt("nobody", "wrong-password")
        assert r1.status_code == r2.status_code == 401
        answers.add(r1.text)
        answers.add(r2.text)
    assert len(answers) == 1, "known and unknown users must get the same answer"

    locked = attempt("op-user", "OpPassword123!")
    locked_unknown = attempt("nobody", "OpPassword123!")
    assert locked.status_code == locked_unknown.status_code == 429
    assert locked.text == locked_unknown.text
    assert SESSION_COOKIE_NAME not in client.cookies

    now[0] += timedelta(minutes=LOGIN_LOCK_MINUTES, seconds=1)
    assert attempt("op-user", "OpPassword123!").status_code == 200
    # A success clears the counter.
    for _ in range(LOGIN_MAX_FAILURES - 1):
        assert attempt("op-user", "wrong-password").status_code == 401
    assert attempt("op-user", "OpPassword123!").status_code == 200


def test_lockout_is_per_source(tmp_path: Path) -> None:
    app = _app(tmp_path)
    services = app.state.services
    services.auth.create_user(username="op-user", password="OpPassword123!", role="operator")
    for _ in range(LOGIN_MAX_FAILURES):
        services.auth.authenticate(username="op-user", password="bad-one", source="192.0.2.10")
    assert services.auth.is_locked("op-user", "192.0.2.10")
    assert not services.auth.is_locked("op-user", "192.0.2.11")
    assert services.auth.authenticate(username="op-user", password="OpPassword123!", source="192.0.2.11")
