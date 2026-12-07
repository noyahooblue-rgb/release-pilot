"""FastAPI application factory for ReleasePilot (P1-01 / P1-02 / P1-03 foundation)."""

from __future__ import annotations

import logging
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import Cookie, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from pilot.core.audit import AuditLogger
from pilot.core.auth import AuthManager, UserSession
from pilot.core.config import PilotConfig
from pilot.core.credentials import CredentialStore
from pilot.core.db import Database
from pilot.core.sanitize import RedactingLogFilter, SecretRedactor
from pilot.core.state_machine import (
    DuplicateActiveOrderError,
    InvalidTransitionError,
    OrderNotFoundError,
    OrderStore,
    Stage,
)

SESSION_COOKIE_NAME = "rp_session"
WEB_DIR = Path(__file__).resolve().parent


class LoginRequest(BaseModel):
    username: str
    password: str


class CreateOrderRequest(BaseModel):
    version_name: str
    plan: dict[str, Any] = {}


class ApproveOrderRequest(BaseModel):
    confirm_version_name: str


class ManualActionRequest(BaseModel):
    action: str


class SetCredentialRequest(BaseModel):
    system: str
    secret: str
    username: str = ""
    endpoint: str = ""


class PilotServices:
    """Container holding initialized core services for a FastAPI app instance."""

    def __init__(self, config: PilotConfig) -> None:
        self.config = config
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        self.redactor = SecretRedactor()
        self.redactor.register_server_dir(self.config.data_dir)
        self.db = Database(self.config.db_path)
        self.audit = AuditLogger(self.db, self.redactor)
        self.auth = AuthManager(self.db, self.redactor, self.audit)
        self.credentials = CredentialStore(
            self.config.credentials_dir,
            self.redactor,
            audit=self.audit,
        )
        self.orders = OrderStore(self.db, self.config, self.redactor, self.audit)
        self.initial_admin_password = self.auth.ensure_initial_admin()

        # Attach R4 redacting filter to root pilot logger.
        pilot_logger = logging.getLogger("pilot")
        pilot_logger.addFilter(RedactingLogFilter(self.redactor))


def create_app(config: PilotConfig | None = None) -> FastAPI:
    cfg = config or PilotConfig()
    services = PilotServices(cfg)
    app = FastAPI(title="ReleasePilot", version="0.1.0")
    app.state.services = services

    templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))
    static_dir = WEB_DIR / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    def require_session(rp_session: str | None) -> UserSession:
        sess = services.auth.get_session(rp_session)
        if sess is None:
            raise HTTPException(status_code=401, detail="请先登录")
        return sess

    @app.exception_handler(Exception)
    async def sanitized_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
        msg = services.redactor.redact(str(exc), scrub_paths=True)
        return JSONResponse(status_code=500, content={"code": "INTERNAL_ERROR", "message": msg})

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "release-pilot", "version": "0.1.0"}

    @app.get("/", response_class=HTMLResponse)
    def home_page(request: Request, rp_session: str | None = Cookie(default=None)) -> HTMLResponse:
        sess = services.auth.get_session(rp_session)
        orders = services.orders.list_orders(limit=50)
        can_approve = bool(sess and services.auth.can_approve(sess.role))
        html = templates.env.get_template("index.html").render(
            request=request,
            session=sess,
            orders=orders,
            can_approve=can_approve,
        )
        return HTMLResponse(content=html)

    @app.post("/api/login")
    def api_login(body: LoginRequest, response: Response) -> dict[str, Any]:
        result = services.auth.authenticate(username=body.username, password=body.password)
        if result is None:
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        token, sess = result
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            httponly=True,
            samesite="lax",
        )
        return {"username": sess.username, "role": sess.role}

    @app.get("/api/orders")
    def api_list_orders(rp_session: str | None = Cookie(default=None)) -> dict[str, Any]:
        require_session(rp_session)
        items = [asdict(o) for o in services.orders.list_orders()]
        return {"orders": items}

    @app.post("/api/orders", status_code=201)
    def api_create_order(
        body: CreateOrderRequest,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        sess = require_session(rp_session)
        try:
            order = services.orders.create_order(
                version_name=body.version_name,
                actor=sess.username,
                plan=body.plan,
            )
        except DuplicateActiveOrderError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return asdict(order)

    @app.get("/api/orders/{order_id}")
    def api_get_order(
        order_id: str,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        require_session(rp_session)
        try:
            order = services.orders.get_order(order_id)
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=404, detail="发版单不存在") from exc
        transitions = [asdict(t) for t in services.orders.list_transitions(order_id)]
        return {"order": asdict(order), "transitions": transitions}

    @app.post("/api/orders/{order_id}/action")
    def api_manual_action(
        order_id: str,
        body: ManualActionRequest,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        sess = require_session(rp_session)
        try:
            order = services.orders.manual_action(
                order_id, action=body.action, actor=sess.username
            )
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=404, detail="发版单不存在") from exc
        except (InvalidTransitionError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return asdict(order)

    @app.post("/api/orders/{order_id}/approve")
    def api_approve_order(
        order_id: str,
        body: ApproveOrderRequest,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        sess = require_session(rp_session)
        if not services.auth.can_approve(sess.role):
            services.audit.record(
                "manual_action",
                actor=sess.username,
                order_id=order_id,
                action="approve_denied",
                status_code=403,
                detail={"role": sess.role},
            )
            raise HTTPException(status_code=403, detail="当前角色无放行权限")
        try:
            cur = services.orders.get_order(order_id)
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=404, detail="发版单不存在") from exc
        if body.confirm_version_name.strip() != cur.version_name:
            raise HTTPException(status_code=400, detail="确认版本号与当前发版单不一致")
        try:
            updated = services.orders.transition(
                order_id,
                Stage.PUBLISHING,
                actor=sess.username,
                checkpoint="APPROVED",
                evidence={"approved_by": sess.username},
            )
        except InvalidTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return asdict(updated)

    @app.get("/api/settings/credentials")
    def api_list_credentials(rp_session: str | None = Cookie(default=None)) -> dict[str, Any]:
        sess = require_session(rp_session)
        if not services.auth.can_manage_credentials(sess.role):
            raise HTTPException(status_code=403, detail="仅管理员可查看凭据配置状态")
        return {"credentials": [asdict(m) for m in services.credentials.list_meta()]}

    @app.post("/api/settings/credentials")
    def api_set_credential(
        body: SetCredentialRequest,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        sess = require_session(rp_session)
        if not services.auth.can_manage_credentials(sess.role):
            raise HTTPException(status_code=403, detail="仅管理员可修改凭据")
        try:
            meta = services.credentials.set_credential(
                body.system,
                secret=body.secret,
                actor=sess.username,
                username=body.username,
                endpoint=body.endpoint,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return asdict(meta)

    @app.get("/api/audit")
    def api_list_audit(
        order_id: str = "",
        actor: str = "",
        event_type: str = "",
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        require_session(rp_session)
        events = services.audit.query(order_id=order_id, actor=actor, event_type=event_type)
        return {"events": [asdict(e) for e in events]}

    return app
