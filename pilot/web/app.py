"""FastAPI application factory for ReleasePilot Workbench (P1-01 / P1-02 / P1-03 / P1-11)."""

from __future__ import annotations

import logging
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import Cookie, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from pilot.core.audit import AuditLogger
from pilot.core.auth import AuthManager, UserSession
from pilot.core.config import PilotConfig
from pilot.core.credentials import ALLOWED_CREDENTIAL_SYSTEMS, CredentialStore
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

STAGE_LABELS: dict[str, str] = {
    Stage.DRAFT.value: "草稿",
    Stage.COLLECT_PLAN.value: "采集发版单",
    Stage.CHECK_MATERIALS.value: "核对材料",
    Stage.BUILD.value: "构建出包",
    Stage.PACKAGE.value: "规范打包",
    Stage.INGEST.value: "入库封包",
    Stage.PENDING_APPROVAL.value: "待审批放行",
    Stage.PUBLISHING.value: "发布中",
    Stage.PUBLISHED.value: "已完成",
    Stage.NEEDS_ACTION.value: "需人工介入",
    Stage.CANCELLED.value: "已中止",
}

PIPELINE_STAGES: list[tuple[str, str]] = [
    (Stage.DRAFT.value, "草稿"),
    (Stage.COLLECT_PLAN.value, "采集计划"),
    (Stage.CHECK_MATERIALS.value, "核对材料"),
    (Stage.BUILD.value, "构建"),
    (Stage.PACKAGE.value, "打包"),
    (Stage.INGEST.value, "入库封包"),
    (Stage.PENDING_APPROVAL.value, "待放行"),
    (Stage.PUBLISHING.value, "发布中"),
    (Stage.PUBLISHED.value, "已完成"),
]

SYSTEM_LABELS: dict[str, str] = {
    "asset_platform": "资产平台（只读）",
    "code_repo": "代码仓库（只读）",
    "build_platform": "构建平台",
    "version_relay": "VersionRelay 网关",
}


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


def _is_same_origin(header_url: str, request: Request) -> bool:
    parsed = urlparse(header_url)
    if not parsed.scheme or not parsed.netloc:
        return False
    req_host = (request.headers.get("host") or request.url.netloc or "").lower()
    hdr_host = parsed.netloc.lower()
    if hdr_host == req_host:
        return True
    # Allow localhost <-> 127.0.0.1 loopback equivalence on the same port.
    req_name, _, req_port = req_host.partition(":")
    hdr_name, _, hdr_port = hdr_host.partition(":")
    loopbacks = {"localhost", "127.0.0.1", "testserver"}
    return req_name in loopbacks and hdr_name in loopbacks and req_port == hdr_port


def _stage_badge_class(stage_val: str) -> str:
    if stage_val == Stage.PUBLISHED.value:
        return "badge-ok"
    if stage_val in {Stage.NEEDS_ACTION.value, Stage.CANCELLED.value}:
        return "badge-danger"
    if stage_val == Stage.PENDING_APPROVAL.value:
        return "badge-warn"
    return ""


def create_app(config: PilotConfig | None = None) -> FastAPI:
    cfg = config or PilotConfig()
    services = PilotServices(cfg)
    app = FastAPI(title="ReleasePilot", version="0.1.0")
    app.state.services = services

    templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))
    static_dir = WEB_DIR / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.middleware("http")
    async def same_origin_write_guard(request: Request, call_next: Any) -> Response:
        if request.method.upper() in {"POST", "PUT", "PATCH"}:
            origin = request.headers.get("origin")
            referer = request.headers.get("referer")
            if origin and not _is_same_origin(origin, request):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "跨站请求已拒绝（Origin 不匹配）"},
                )
            if not origin and referer and not _is_same_origin(referer, request):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "跨站请求已拒绝（Referer 不匹配）"},
                )
        resp: Response = await call_next(request)
        return resp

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
        can_manage_credentials = bool(sess and services.auth.can_manage_credentials(sess.role))
        summary = {
            "total": len(orders),
            "active": sum(
                1 for o in orders if o.stage not in {Stage.PUBLISHED, Stage.CANCELLED, Stage.NEEDS_ACTION}
            ),
            "needs_action": sum(1 for o in orders if o.stage == Stage.NEEDS_ACTION),
            "pending_approval": sum(1 for o in orders if o.stage == Stage.PENDING_APPROVAL),
            "done": sum(1 for o in orders if o.stage == Stage.PUBLISHED),
        }
        html = templates.env.get_template("index.html").render(
            request=request,
            session=sess,
            orders=orders,
            summary=summary,
            can_approve=can_approve,
            can_manage_credentials=can_manage_credentials,
            stage_labels=STAGE_LABELS,
            stage_badge_class=_stage_badge_class,
        )
        return HTMLResponse(content=html)

    @app.get("/orders/{order_id}", response_class=HTMLResponse)
    def order_detail_page(
        order_id: str,
        request: Request,
        rp_session: str | None = Cookie(default=None),
    ) -> HTMLResponse:
        sess = services.auth.get_session(rp_session)
        try:
            order = services.orders.get_order(order_id)
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=404, detail="发版单不存在") from exc
        transitions = services.orders.list_transitions(order_id)
        audit_events = services.audit.query(order_id=order_id)
        can_approve = bool(sess and services.auth.can_approve(sess.role))
        can_manage_credentials = bool(sess and services.auth.can_manage_credentials(sess.role))
        html = templates.env.get_template("order_detail.html").render(
            request=request,
            session=sess,
            order=order,
            transitions=transitions,
            audit_events=audit_events,
            can_approve=can_approve,
            can_manage_credentials=can_manage_credentials,
            stage_labels=STAGE_LABELS,
            pipeline_stages=PIPELINE_STAGES,
            stage_badge_class=_stage_badge_class,
        )
        return HTMLResponse(content=html)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(
        request: Request,
        rp_session: str | None = Cookie(default=None),
    ) -> HTMLResponse:
        sess = services.auth.get_session(rp_session)
        can_manage = bool(sess and services.auth.can_manage_credentials(sess.role))
        creds_by_sys = (
            {m.system: asdict(m) for m in services.credentials.list_meta()}
            if can_manage
            else {}
        )
        audit_events = services.audit.query()[:100] if sess else []
        html = templates.env.get_template("settings.html").render(
            request=request,
            session=sess,
            can_manage_credentials=can_manage,
            allowed_systems=sorted(ALLOWED_CREDENTIAL_SYSTEMS),
            system_labels=SYSTEM_LABELS,
            creds_by_sys=creds_by_sys,
            audit_events=audit_events,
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

    @app.post("/api/logout")
    def api_logout(response: Response) -> dict[str, str]:
        response.delete_cookie(key=SESSION_COOKIE_NAME)
        return {"status": "logged_out"}

    @app.get("/api/me")
    def api_me(rp_session: str | None = Cookie(default=None)) -> dict[str, Any]:
        sess = require_session(rp_session)
        return {
            "username": sess.username,
            "role": sess.role,
            "can_approve": services.auth.can_approve(sess.role),
            "can_manage_credentials": services.auth.can_manage_credentials(sess.role),
        }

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
