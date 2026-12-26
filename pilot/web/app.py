"""FastAPI application factory for ReleasePilot Workbench (P1-01 / P1-02 / P1-03 / P1-11)."""

from __future__ import annotations

import logging
import os
import re
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml
from fastapi import Cookie, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from pilot.core.audit import AuditLogger
from pilot.core.auth import LOGIN_LOCK_MINUTES, AuthManager, LoginLockedError, UserSession
from pilot.core.backup import KEEP as BACKUPS_KEPT
from pilot.core.backup import DailyBackup
from pilot.core.cleanup import CLEANED, CLEANUP_INCOMPLETE, KEEP_DAYS, Cleaner, CleanupChangedError
from pilot.core.config import PilotConfig
from pilot.core.credential_provider import VaultCredentialProvider
from pilot.core.credentials import ALLOWED_CREDENTIAL_SYSTEMS, CredentialStore
from pilot.core.db import Database
from pilot.core.disk import DISK_FULL, DISK_FULL_TEXT, KEEP_FREE_BYTES, is_disk_full
from pilot.core.effects import TRIGGER_BUILD
from pilot.core.executor import RUNNABLE_STAGES, StepExecutor, host_owner_prefix
from pilot.core.helper import FIELDS, QUERY, HelperDesk
from pilot.core.human_steps import (
    AFTER_PUBLISH,
    HUMAN_TASK,
    MANUAL_STEP,
    MANUAL_STEPS,
    SENT_BACK,
    items_of,
    next_tasks,
    open_tasks,
    result_fillers,
    review_digest,
    steps_before,
)
from pilot.core.instance_lock import hold_data_dir, release_data_dir
from pilot.core.judge import AlreadyAnsweredError, JudgeMode, JudgeService
from pilot.core.pipeline import PipelineRunner
from pilot.core.sanitize import RedactingLogFilter, SecretRedactor
from pilot.core.state_machine import (
    PUSH_QUEUED,
    PUSH_STOPPED,
    DuplicateActiveOrderError,
    InvalidTransitionError,
    Order,
    OrderNotFoundError,
    OrderStore,
    SelfApprovalError,
    Stage,
    is_stale_build,
)
from pilot.steps.batches import batch_doubt, batch_question, known_batches
from pilot.steps.failure_analysis import JUDGE_BUILD_FAILURE
from pilot.steps.formal_version import (
    build_numbers,
    functional_order,
    later_versions,
    refuse_outdated,
)
from pilot.steps.guide import STEP_NAMES, build_guide, guide_text
from pilot.steps.manual_results import COLUMNS, KEEP_LAST, entries_text, version_digest
from pilot.steps.notices import notice_for, reachable
from pilot.steps.sub_versions import ReleaseShape, order_versions, package_parts
from pilot.steps.summary_plan import EMPTY_FORM, build_parameters, full_parameters
from pilot.web.helper_routes import AGENT_PREFIX, helper_router

#: One handed-over file; the packaging step has its own limits for what a zip may expand to.
MAX_UPLOAD_BYTES = 16 * 1024**3

SESSION_COOKIE_NAME = "rp_session"
#: Readable by the page's own script (not HttpOnly); sent back in CSRF_HEADER_NAME on every write.
CSRF_COOKIE_NAME = "rp_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"

#: The only routes reachable without a session. Everything else, including routes added later,
#: needs one: the check sits in front of the router, not in each handler.
PUBLIC_ROUTES = frozenset({("GET", "/health"), ("HEAD", "/health"), ("GET", "/"), ("POST", "/api/login")})
PUBLIC_PREFIXES = ("/static/",)
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

LOGIN_FAILED_DETAIL = "用户名或密码错误"
LOGIN_LOCKED_DETAIL = f"登录失败次数过多，请 {LOGIN_LOCK_MINUTES} 分钟后再试"
WEB_DIR = Path(__file__).resolve().parent

#: One name for each step, wherever it is shown.
STAGE_LABELS: dict[str, str] = {
    Stage.DRAFT.value: "草稿",
    **STEP_NAMES,
    Stage.PENDING_APPROVAL.value: "等放行",
    Stage.PUBLISHED.value: "已完成",
    Stage.NEEDS_ACTION.value: "出错停下",
    Stage.CANCELLED.value: "已中止",
}

#: What the audit log records, as the page shows it. The log itself keeps the original words.
AUDIT_WORDS = {
    "login": "登录",
    "order_create": "开单",
    "state_transition": "状态变更",
    "manual_action": "人工操作",
    "credential_change": "凭据变更",
    "external_call": "调用外部系统",
    "settings_change": "设置变更",
    "helper": "浏览器助手",
    "login_success": "登录成功",
    "login_failed": "登录失败",
    "login_locked": "失败太多次，暂时锁定",
    "login_refused_locked": "锁定期间尝试登录",
    "logout": "退出登录",
    "set_user": "新建或修改账号",
    "create_order": "开单",
    "update_plan": "更新清单",
    "hand_over_file": "上传文件",
    "complete_by_hand": "人工完成一步",
    "finish_task": "记录事项结果",
    "tick_item": "记录任务核对",
    "send_back": "退回改错",
    "retry": "重试",
    "rebuild": "重新构建",
    "skip": "跳过一步",
    "cancel": "中止",
    "attach_build": "回填构建编号",
    "build_started_but_unused": "构建已触发，没有使用",
    "ingest_and_seal": "上传中转站并封版",
    "approve": "放行",
    "approve_and_publish": "放行并推送",
    "approve_denied": "放行被拒绝",
    "stop_waiting": "停止排队",
    "restored": "从备份恢复，进行中的单已停下",
    CLEANED: "清理本机文件",
    CLEANUP_INCOMPLETE: "有文件没有清理掉",
    "set_credential": "录入凭据",
    "token_scope_warning": "令牌权限提醒",
    "judge_mode": "改判断方式",
    "judge_mode_denied": "改判断方式被拒绝",
    "judge_answer": "记录判断",
    "judge_exam": "陪跑对答案",
    "two_person_approval_on": "打开双人放行",
    "two_person_approval_off": "关闭双人放行",
    "two_person_approval_denied": "改双人放行被拒绝",
    "connect": "生成连接码",
    "disconnect": "断开助手",
    "adopt": "启用录制的流程",
    "sign_in": "打开网站登录",
    "record": "录制怎么查",
    "check": "重做一遍核对",
    "query": "查清单",
    "sign_in_done": "登录完成",
    "record_done": "录制完成",
    "check_done": "核对完成",
    "query_done": "查清单完成",
    "sign_in_failed": "登录没有做成",
    "record_failed": "录制没有做成",
    "check_failed": "核对没有做成",
    "query_failed": "查清单没有做成",
}

#: Reasons to stop that are part of the plan: nothing went wrong.
YOUR_TURN = {
    MANUAL_STEP: "等人填结果",
    HUMAN_TASK: "等人完成事项",
    SENT_BACK: "已退回，等人改正",
    PUSH_STOPPED: "已停止排队",
}

PIPELINE_STAGES: list[tuple[str, str]] = list(STEP_NAMES.items())

SYSTEM_LABELS: dict[str, str] = {
    "asset_platform": "资产平台（只读）",
    "code_repo": "代码仓库（只读）",
    "build_platform": "构建平台",
    "version_relay": "版本中转站",
    "model_primary": "判断模型主用密钥（地址写在配置文件里）",
    "model_backup": "判断模型备用密钥（地址写在配置文件里）",
}

ROLE_NAMES = {"operator": "操作员", "approver": "放行人", "admin": "系统管理员"}

JUDGE_MODE_LABELS: dict[str, str] = {
    JudgeMode.MANUAL.value: "人工",
    JudgeMode.SHADOW.value: "陪跑",
    JudgeMode.SUGGEST.value: "建议",
    JudgeMode.AUTO.value: "自动",
}

#: Why a decision point is asking a person.
JUDGE_REASONS: dict[str, str] = {
    "MANUAL_MODE": "这个判断点设为人工，请选择。",
    "SHADOW": "模型在后台陪跑，它的答案等你选完再显示。",
    "SUGGESTED": "模型给了建议和依据，由你决定。",
    "UNSURE": "模型没有把握，请选择。",
    "MODEL": "模型自动判断的，判错了请在这里改。",
    "RULE": "按报错规则判断的，判错了请在这里改。",
    "NO_INPUT": "没有读到日志，请到构建平台查看后选择。",
    "NO_MODEL": "没有配置模型，请选择。",
    "MODEL_CHANGED": "模型服务换了型号，成绩要重新攒，请选择。",
    "ENDPOINT_NOT_INTERNAL": "模型地址不在内网，日志没有发出，请选择并让管理员核对配置。",
    "DATA_NOT_ALLOWED": "配置的模型不允许接收内部数据，请选择。",
}
JUDGE_REASON_FALLBACK = "模型这次没有给出可用的答案，请选择。"


#: Written by a step or an approval, never by whoever opens an order.
STEP_RESULT_KEYS = frozenset(
    {"sub_versions", "approval", "tasks", "files", "tickets", "release_tasks", "material_check", "build", "package"}
    | {"ingest", "publish", "form", "summary_input", "formal", "formal_version", "batch_added"}
    | {"same_build_as", "taken_list", "later_ignored", "held_back", "full_kinds", "used_archives", "sealed_before"}
    | {"last_build", "task_items", "batch_doubt"}
)


class LoginRequest(BaseModel):
    username: str
    password: str


class CreateOrderRequest(BaseModel):
    version_name: str
    plan: dict[str, Any] = {}
    #: Which sub-versions to release, where the site has several; None: all of them.
    letters: list[str] | None = None
    #: Whether to ask back when the batch looks mistyped, instead of only telling the approver.
    ask: bool = False


class ApproveOrderRequest(BaseModel):
    confirm_version_name: str
    reason: str = ""
    #: review_digest of the page the approver is looking at
    seen: str = ""


class ApprovalSettingRequest(BaseModel):
    two_person_required: bool
    reason: str = ""


class ManualActionRequest(BaseModel):
    action: str
    confirm: bool = False
    seen_attempt: int | None = None


class SendBackRequest(BaseModel):
    step: str


class AttachBuildRequest(BaseModel):
    build_id: str


class ManualResultRequest(BaseModel):
    step: str
    data: dict[str, Any] = {}


class TaskResultRequest(BaseModel):
    result: str
    #: ``sent_back`` of the page the person is looking at
    round: int | None = None


class ItemTickRequest(BaseModel):
    item: str
    #: Who checked it; empty takes the record back.
    who: str = ""
    round: int


class JudgeSettingRequest(BaseModel):
    judge_id: str
    mode: JudgeMode


class DecisionAnswerRequest(BaseModel):
    choice: str


class SetCredentialRequest(BaseModel):
    system: str
    secret: str
    username: str = ""
    endpoint: str = ""


class CleanupItem(BaseModel):
    order_id: str
    #: Bytes as the page showed them.
    size: int


class CleanupRequest(BaseModel):
    orders: list[CleanupItem]


class PilotServices:
    """Container holding initialized core services for a FastAPI app instance."""

    def __init__(self, config: PilotConfig) -> None:
        self.config = config
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        # Before anything touches the database: a second copy must not disturb the running one.
        hold_data_dir(self.config.data_dir)
        self._stopped = False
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
        self.helper = HelperDesk(self.db, self.audit)
        self.initial_admin_password = self.auth.ensure_initial_admin()
        # RB3: steps run in the executor; adapters get credentials only via the provider.
        self.credential_provider = VaultCredentialProvider(self.credentials)
        self.judge = JudgeService(
            self.db,
            self.redactor,
            self.audit,
            specs=[JUDGE_BUILD_FAILURE],
            endpoints=self.config.models,
            settings=self.config.judges,
            credentials=self.credential_provider,
        )
        self.pipeline = PipelineRunner(
            config=self.config,
            store=self.orders,
            credentials=self.credential_provider,
            redactor=self.redactor,
            audit=self.audit,
            judge=self.judge,
        )
        self.executor = StepExecutor(
            self.orders,
            self.pipeline,
            workers=self.config.executor_workers,
            lease_sec=self.config.executor_lease_sec,
        )

        self.backup = DailyBackup(
            self.config.data_dir,
            db_path=self.config.db_path,
            credentials_dir=self.config.credentials_dir,
            site_dir=self.config.site_config_dir,
        )
        self.cleaner = Cleaner(self.orders, self.config.work_dir, self.audit)

        # Attach R4 redacting filter to root pilot logger.
        pilot_logger = logging.getLogger("pilot")
        pilot_logger.addFilter(RedactingLogFilter(self.redactor))

    def start_background(self) -> None:
        """Startup recovery: void this host's stale leases, re-check interrupted orders, queue them."""
        self.judge.forget_old_inputs()
        self.pipeline.manual.drop_partials()
        self.orders.clear_all_leases(owner_prefix=host_owner_prefix())
        self.orders.hold_restored()
        self.orders.resume_incomplete_orders(self.pipeline)
        self.executor.submit_runnable()
        self.backup.start()

    def shutdown(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.pipeline.stop()
        self.backup.stop()
        self.executor.shutdown(wait=False)
        # While a step or a model answer may still write, the process exit closes the database
        # (closing a connection another thread is using crashes SQLite) and frees the directory
        # (a new service must not start next to that work). Steps first: they start judgements.
        idle = self.executor.is_idle() and self.judge.is_idle()
        self.pipeline.close()
        if idle:
            self.db.close()
            release_data_dir(self.config.data_dir)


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


def _stage_label(order: Order) -> str:
    if order.stage == Stage.NEEDS_ACTION and order.reason_code in YOUR_TURN:
        return "等你操作"
    if order.stage == Stage.PUBLISHING and order.checkpoint == PUSH_QUEUED:
        return "排队等推送"
    return STAGE_LABELS.get(order.stage.value, order.stage.value)


def _stage_badge_class(order: Order) -> str:
    if order.stage == Stage.PUBLISHED:
        return "badge-ok"
    if order.stage == Stage.PENDING_APPROVAL or order.reason_code in YOUR_TURN:
        return "badge-warn"
    if order.stage in (Stage.NEEDS_ACTION, Stage.CANCELLED):
        return "badge-danger"
    return ""


def _local_time(stamp: str) -> str:
    """A stored UTC time on the clock of this computer, which stands in the same office as its users."""
    try:
        return datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return stamp


def _plain(text: str) -> str:
    """The name people know for a step, where a message has the one the program uses."""
    return re.sub(r"步骤 ([A-Z_]+)", lambda m: f"“{STAGE_LABELS[m[1]]}”" if m[1] in STAGE_LABELS else m[0], text)


def _audit_word(word: str) -> str:
    """What was recorded, in the words of the pages; a word without a translation stays as it is."""
    # An order stops both for a failure and because a person is to do the next thing.
    names = STAGE_LABELS | {Stage.NEEDS_ACTION.value: "停下"}
    return AUDIT_WORDS.get(word) or " → ".join(names.get(part, part) for part in word.split("->"))


def _file_size(size: int) -> str:
    """In the units that Windows shows."""
    for unit, factor in (("GB", 1024**3), ("MB", 1024**2)):
        if size >= factor:
            return f"{size / factor:.1f} {unit}"
    return f"{max(1, round(size / 1024))} KB"


def _build_no(version_name: str) -> tuple[str, str]:
    """The end of a version name, by which people tell versions apart: ("B44.", "01"), ("", "B44").

    ("", "") when the name has no such end; the page then shows the whole name instead.
    """
    _, _, end = version_name.rpartition("_")
    if "_" not in version_name or not 0 < len(end) <= 12:
        return "", ""
    head, dot, tail = end.rpartition(".")
    return head + dot, tail


def _wants_page(request: Request) -> bool:
    """Whether a person opened this address in a browser, and not a script or the helper."""
    return request.method == "GET" and not request.url.path.startswith("/api/") and "text/html" in request.headers.get("accept", "")


def create_app(config: PilotConfig | None = None) -> FastAPI:
    cfg = config or PilotConfig()
    services = PilotServices(cfg)
    # The pages for developers load their parts from the internet, which the site does not have.
    app = FastAPI(title="ReleasePilot", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.services = services
    app.router.on_shutdown.append(services.shutdown)
    services.start_background()

    templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))
    templates.env.filters["local_time"] = _local_time
    templates.env.filters["build_no"] = _build_no
    templates.env.filters["plain"] = _plain
    templates.env.filters["file_size"] = _file_size
    templates.env.filters["audit_word"] = _audit_word
    templates.env.globals["role_names"] = ROLE_NAMES
    static_dir = WEB_DIR / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.middleware("http")
    async def access_guard(request: Request, call_next: Any) -> Response:
        method = request.method.upper()
        path = request.url.path
        # 1) Same-origin check on writes (second line behind the CSRF token).
        if method in UNSAFE_METHODS:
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
        # The helper of one person: its own code, no cookie, and nothing but its own calls.
        if path.startswith(AGENT_PREFIX):
            scheme, _, code = request.headers.get("authorization", "").partition(" ")
            owner = services.helper.owner(code) if scheme.lower() == "bearer" and code else None
            if owner is None:
                return JSONResponse(status_code=401, content={"detail": "连接码无效或已过期"})
            request.state.helper_owner = owner
            answer: Response = await call_next(request)
            return answer
        # 2) Session on everything but the public routes.
        if (method, path) in PUBLIC_ROUTES or (
            method in ("GET", "HEAD") and path.startswith(PUBLIC_PREFIXES)
        ):
            request.state.session = services.auth.get_session(request.cookies.get(SESSION_COOKIE_NAME))
            resp: Response = await call_next(request)
            return resp
        sess = services.auth.get_session(request.cookies.get(SESSION_COOKIE_NAME))
        if sess is None:
            # A download is an address of the interface that a person opens.
            by_person = method == "GET" and "text/html" in request.headers.get("accept", "")
            if path.startswith("/api/") and not by_person:
                return JSONResponse(status_code=401, content={"detail": "请先登录"})
            return RedirectResponse(url="/", status_code=303)
        # 3) CSRF token of this very session on every write.
        if method in UNSAFE_METHODS and not sess.csrf_ok(request.headers.get(CSRF_HEADER_NAME)):
            return JSONResponse(status_code=403, content={"detail": "缺少或错误的 CSRF 令牌，请刷新页面"})
        request.state.session = sess
        resp = await call_next(request)
        return resp

    def require_session(rp_session: str | None) -> UserSession:
        sess = services.auth.get_session(rp_session)
        if sess is None:
            raise HTTPException(status_code=401, detail="请先登录")
        return sess

    @contextmanager
    def order_errors() -> Iterator[None]:
        try:
            yield
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=404, detail="发版单不存在") from exc
        except InvalidTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    app.include_router(
        helper_router(
            services.helper, services.orders, templates.env.get_template("helper.html"), order_errors
        )
    )

    def problem_page(request: Request, status: int, title: str, detail: str) -> HTMLResponse:
        try:
            sess = services.auth.get_session(request.cookies.get(SESSION_COOKIE_NAME))
        except Exception:  # the database may be what broke; the page must still say so
            sess = None
        page = templates.env.get_template("problem.html").render(session=sess, title=title, detail=detail)
        return HTMLResponse(content=page, status_code=status)

    @app.exception_handler(StarletteHTTPException)
    async def http_problem(request: Request, exc: StarletteHTTPException) -> Response:
        if not _wants_page(request):
            return await http_exception_handler(request, exc)
        if exc.status_code == 404:
            return problem_page(request, 404, "没有这个页面", "网址可能抄错了，或者这张发版单不在这个平台上。")
        return problem_page(request, exc.status_code, "打不开这个页面", str(exc.detail))

    @app.exception_handler(Exception)
    async def sanitized_exception_handler(request: Request, exc: Exception) -> Response:
        if is_disk_full(exc):
            if _wants_page(request):
                return problem_page(request, 507, "服务器磁盘满了", DISK_FULL_TEXT)
            return JSONResponse(status_code=507, content={"code": DISK_FULL, "message": DISK_FULL_TEXT})
        msg = services.redactor.redact(str(exc), scrub_paths=True)
        if _wants_page(request):
            return problem_page(request, 500, "平台出错了", f"刷新一次；还是这样就把这句话发给管理员：{msg}")
        return JSONResponse(status_code=500, content={"code": "INTERNAL_ERROR", "message": msg})

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "release-pilot", "version": "0.1.0"}

    def shape_for_page() -> ReleaseShape | None:
        """A broken template file must not take the pages down; opening an order reports it."""
        try:
            return services.pipeline.package_template().shape
        except (OSError, ValueError, yaml.YAMLError):
            return None

    def built_names(order: Order) -> list[str]:
        """The sub-versions of the functional version whose build this formal one shares; [] when unknown."""
        shape, base = shape_for_page(), str(order.plan.get("same_build_as", ""))
        if shape is None or not base:
            return []
        try:
            return [v.name for v in shape.names(base, [v.letter for v in order_versions(order.plan)])]
        except ValueError:  # the rules were changed since; the page still has to open
            return []

    def shared_numbers(order: Order) -> dict[str, str]:
        """Pipeline -> build number of the functional order whose build this formal one shares."""
        name = order.plan.get("same_build_as")
        other = functional_order(services.orders, order) if name else None
        return build_numbers(other) if other and other.version_name == name else {}

    def document_folders() -> list[str]:
        try:
            rules = services.pipeline.package_template().documents
        except (OSError, ValueError, yaml.YAMLError):
            return []
        return [f for f in (rules.task_dir, rules.manuals_dir) if f] if rules else []

    def summary_for_page() -> bool:
        """Whether releases of this site come from the summary of their tickets."""
        try:
            return services.pipeline.package_template().documents is not None
        except (OSError, ValueError, yaml.YAMLError):
            return False

    def is_formal(order: Order) -> bool:
        try:
            return services.pipeline.package_template().is_formal(order.version_name)
        except (OSError, ValueError, yaml.YAMLError):
            return True

    def asks_for_reason(order: Order) -> bool:
        """Whether the archives are compared with the list of files strictly, as for a formal version."""
        shape = shape_for_page()
        return shape is not None and any(p.listed for p in shape.pipelines) and is_formal(order)

    def relay_address() -> str:
        meta = next((m for m in services.credentials.list_meta() if m.system == "version_relay"), None)
        return reachable(meta.endpoint) if meta else ""

    def waiting_for(order: Order) -> list[str] | None:
        """Versions whose push this order waits for; None when it does not wait."""
        if order.stage != Stage.PUBLISHING or order.checkpoint != PUSH_QUEUED:
            return None
        return [o.version_name for o in services.orders.pushing_in_layer(order)]

    def parameters_for_page(order: Order) -> list[tuple[str, list[tuple[str, str]]]]:
        """What to type into the build platform; of a version that another build brings along, only the rest."""
        if order.plan.get("same_build_as"):
            return full_parameters(order.plan, shape_for_page())
        try:
            return build_parameters(order.version_name, order.plan, shape_for_page(), formal=is_formal(order))
        except ValueError as exc:  # the naming rule of the site changed after the order was opened
            return [(f"流水线（算不出来，请管理员核对配置：{exc}）", [])]

    def outdated(order: Order) -> str:
        """Why a formal order no longer matches its functional one, from the build until it is released."""
        if order.stage in (Stage.PUBLISHED, Stage.CANCELLED) or not order.plan.get("build"):
            return ""
        try:
            refuse_outdated(services.orders, order)
        except ValueError as exc:
            return str(exc)
        return ""

    @app.get("/", response_class=HTMLResponse)
    def home_page(request: Request, rp_session: str | None = Cookie(default=None)) -> HTMLResponse:
        sess = services.auth.get_session(rp_session)
        # Without a session the page is only the login form: no order data at all.
        orders = services.orders.list_orders(limit=50) if sess else []
        can_approve = bool(sess and services.auth.can_approve(sess.role))
        can_manage_credentials = bool(sess and services.auth.can_manage_credentials(sess.role))
        summary = {
            "total": len(orders),
            "active": sum(
                1 for o in orders if o.stage not in {Stage.PUBLISHED, Stage.CANCELLED, Stage.NEEDS_ACTION}
            ),
            "your_turn": sum(1 for o in orders if o.stage == Stage.NEEDS_ACTION and o.reason_code in YOUR_TURN),
            "failed": sum(1 for o in orders if o.stage == Stage.NEEDS_ACTION and o.reason_code not in YOUR_TURN),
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
            stage_label=_stage_label,
            step_names=STEP_NAMES,
            batches=known_batches(orders),
            own={
                o.id
                for o in orders
                if sess
                and not services.orders.two_person_required()
                and (o.created_by == sess.username or sess.username in result_fillers(o.plan))
            },
            stage_badge_class=_stage_badge_class,
            two_person_required=services.orders.two_person_required(),
            needs_batch=bool(cfg.relay_project),
            backup_problem=services.backup.problem if sess and sess.role == "admin" else "",
            shape=shape_for_page(),
            tasks_left={
                o.id: len(open_tasks(cfg.human_tasks, o.plan, AFTER_PUBLISH))
                for o in orders
                if o.stage == Stage.PUBLISHED
            },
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
        build_effect = services.orders.effects.latest(order_id, TRIGGER_BUILD)
        inbox_files = services.pipeline.manual.inbox(order_id).files(order.plan)
        waiting_at = order.failed_stage if order.stage == Stage.NEEDS_ACTION else ""
        # The helper looks up a list of modules; it does not know the summary of tickets yet.
        by_summary = summary_for_page()
        helper_ready = (
            not by_summary and waiting_at in FIELDS and services.helper.flow(waiting_at) is not None
        )
        at_start = by_summary and waiting_at == Stage.COLLECT_PLAN.value
        functional = functional_order(services.orders, order) if at_start else None
        stopped_at = ""
        if order.stage == Stage.CANCELLED:
            stopped_at = next(
                (t.from_stage for t in reversed(transitions) if t.from_stage != Stage.NEEDS_ACTION), ""
            )
        html = templates.env.get_template("order_detail.html").render(
            request=request,
            session=sess,
            order=order,
            transitions=transitions,
            audit_events=audit_events,
            guide=build_guide(order, cfg, summary=by_summary, stopped_at=stopped_at),
            by_summary=by_summary,
            document_folders=document_folders(),
            summary_text=order.plan.get("summary_input") or EMPTY_FORM,
            build_parameters=parameters_for_page(order),
            is_formal=is_formal(order),
            outdated=outdated(order),
            functional=functional,
            later=later_versions(services.orders, order, functional) if functional else [],
            manual_step=order.failed_stage in MANUAL_STEPS and order.reason_code != HUMAN_TASK,
            stopped_at=stopped_at,
            open_tasks=next_tasks(
                services.orders.waiting_tasks(
                    order.plan, AFTER_PUBLISH if order.stage == Stage.PUBLISHED else order.failed_stage
                )
            )
            if order.stage == Stage.PUBLISHED or order.reason_code == HUMAN_TASK
            else [],
            items_of=items_of,
            notice=notice_for(order, cfg, page=reachable(str(request.base_url)), relay=relay_address()),
            last_archives=services.pipeline.manual.archives_to_offer(order, shape_for_page())
            if waiting_at == Stage.BUILD.value
            else {},
            keep_last=KEEP_LAST,
            asks_for_reason=waiting_at == Stage.BUILD.value and asks_for_reason(order),
            entry_columns=COLUMNS,
            helper_ready=helper_ready,
            helper_job=services.helper.latest(sess.username, order_id=order_id, kinds=(QUERY,))
            if sess and helper_ready
            else None,
            draft=services.helper.draft(sess.username, order) if sess and helper_ready else None,
            draft_kept=bool(sess and services.helper.drafts(sess.username, order)),
            entries_text=entries_text(order.plan.get("entries", [])),
            step_names=STEP_NAMES,
            review_digest=review_digest(order.plan),
            stale_build=is_stale_build(order, build_effect),
            back_steps=steps_before(order.failed_stage or order.stage.value),
            inbox_files=inbox_files,
            zips=[f for f in inbox_files if f["name"].lower().endswith(".zip")],
            fillers=sorted(result_fillers(order.plan)),
            two_person_required=services.orders.two_person_required(),
            skippable=order.failed_stage in cfg.skippable_stages,
            build_effect=build_effect,
            shape=shape_for_page(),
            sub_versions=order_versions(order.plan),
            built_names=built_names(order),
            shared_numbers=shared_numbers(order) if waiting_at == Stage.BUILD.value else {},
            package_parts=package_parts(order.plan.get("package", {})),
            version_digest=version_digest,
            decision=next(iter(services.judge.for_order(order_id)), None),
            judge_reasons=JUDGE_REASONS,
            judge_reason_fallback=JUDGE_REASON_FALLBACK,
            can_approve=can_approve,
            can_manage_credentials=can_manage_credentials,
            stage_labels=STAGE_LABELS,
            stage_label=_stage_label,
            your_turn=YOUR_TURN,
            pipeline_stages=PIPELINE_STAGES,
            waiting_for=waiting_for(order),
            cleaned=next((ev for ev in audit_events if ev.action == CLEANED), None),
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
        is_admin = bool(sess and sess.role == "admin")
        html = templates.env.get_template("settings.html").render(
            request=request,
            session=sess,
            can_manage_credentials=can_manage,
            allowed_systems=sorted(ALLOWED_CREDENTIAL_SYSTEMS),
            system_labels=SYSTEM_LABELS,
            creds_by_sys=creds_by_sys,
            audit_events=audit_events,
            two_person_required=services.orders.two_person_required(),
            is_admin=is_admin,
            backup={"latest": services.backup.latest(), "problem": services.backup.problem, "keep": BACKUPS_KEPT},
            leftovers=services.cleaner.leftovers() if is_admin else [],
            keep_days=KEEP_DAYS,
            judges=services.judge.overview(),
            judge_mode_labels=JUDGE_MODE_LABELS,
        )
        return HTMLResponse(content=html)

    @app.post("/api/login")
    def api_login(body: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        source = request.client.host if request.client else ""
        try:
            result = services.auth.authenticate(
                username=body.username, password=body.password, source=source
            )
        except LoginLockedError as exc:
            raise HTTPException(status_code=429, detail=LOGIN_LOCKED_DETAIL) from exc
        if result is None:
            raise HTTPException(status_code=401, detail=LOGIN_FAILED_DETAIL)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=result.session_token,
            httponly=True,
            samesite="strict",
        )
        response.set_cookie(
            key=CSRF_COOKIE_NAME,
            value=result.csrf_token,
            httponly=False,
            samesite="strict",
        )
        sess = result.session
        return {"username": sess.username, "role": sess.role, "csrf_token": result.csrf_token}

    @app.post("/api/logout")
    def api_logout(response: Response, rp_session: str | None = Cookie(default=None)) -> dict[str, str]:
        services.auth.logout(rp_session)
        response.delete_cookie(key=SESSION_COOKIE_NAME)
        response.delete_cookie(key=CSRF_COOKIE_NAME)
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
    ) -> Any:
        sess = require_session(rp_session)
        written_by_steps = STEP_RESULT_KEYS & body.plan.keys()
        if written_by_steps:
            raise HTTPException(status_code=400, detail=f"开单时不能带步骤结果：{'、'.join(sorted(written_by_steps))}")
        try:
            plan = dict(body.plan)
            batch = str(plan.get("batch", "")).strip()
            if batch:
                known = known_batches(services.orders.list_orders(limit=500))
                question = batch_question(body.version_name, batch, known) if body.ask else ""
                if question:
                    return JSONResponse(status_code=409, content={"detail": question, "question": question})
                doubt = batch_doubt(body.version_name, batch)
                if doubt:
                    plan["batch_doubt"] = doubt
            shape = services.pipeline.package_template().shape
            if shape is not None:
                plan["sub_versions"] = [asdict(v) for v in shape.names(body.version_name.strip(), body.letters)]
            order = services.orders.create_order(
                version_name=body.version_name,
                actor=sess.username,
                plan=plan,
            )
        except DuplicateActiveOrderError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except yaml.YAMLError as exc:
            raise HTTPException(status_code=400, detail="package-template.yaml 格式不对，请管理员改好") from exc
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
                order_id, action=body.action,
                actor=sess.username,
                confirm=body.confirm,
                seen_attempt=body.seen_attempt,
            )
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=404, detail="发版单不存在") from exc
        except (InvalidTransitionError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if order.stage in RUNNABLE_STAGES:
            services.executor.submit(order_id, actor=sess.username)
        return asdict(order)

    @app.post("/api/orders/{order_id}/attach-build")
    def api_attach_build(
        order_id: str,
        body: AttachBuildRequest,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        """Settle a build trigger with an unknown outcome by naming the build a person found."""
        sess = require_session(rp_session)
        try:
            order = services.orders.attach_build(
                order_id, build_id=body.build_id, actor=sess.username
            )
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=404, detail="发版单不存在") from exc
        except InvalidTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        services.executor.submit(order_id, actor=sess.username)
        return asdict(order)

    def helper_drafts(order_id: str, username: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        """What the helper found for this person at this step, whether they use it or not."""
        drafts = services.helper.drafts(username, services.orders.get_order(order_id))
        used = str(data.get("helper_job") or "")
        if used and used not in [str(d["job_id"]) for d in drafts]:
            raise InvalidTransitionError("助手查到的内容已经过期，请刷新页面")
        return drafts

    @app.post("/api/orders/{order_id}/manual-result")
    def api_manual_result(
        order_id: str,
        body: ManualResultRequest,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        """The result of a step a person did; checked by the same rules as the program's."""
        sess = require_session(rp_session)
        with order_errors():
            drafts = helper_drafts(order_id, sess.username, body.data)
            order = services.pipeline.manual.submit(
                order_id, step=body.step, actor=sess.username, data=body.data, drafts=drafts
            )
        if order.stage in RUNNABLE_STAGES:
            services.executor.submit(order_id, actor=sess.username)
        return asdict(order)

    @app.post("/api/orders/{order_id}/send-back")
    def api_send_back(
        order_id: str,
        body: SendBackRequest,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        """Return a waiting order to an earlier step to correct it; nothing runs until told to."""
        sess = require_session(rp_session)
        with order_errors():
            return asdict(services.orders.send_back(order_id, body.step, actor=sess.username))

    @app.post("/api/orders/{order_id}/tasks/{task_id}")
    def api_finish_task(
        order_id: str,
        task_id: str,
        body: TaskResultRequest,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        sess = require_session(rp_session)
        with order_errors():
            order = services.orders.finish_task(
                order_id, task_id, actor=sess.username, result=body.result, seen_round=body.round
            )
        if order.stage in RUNNABLE_STAGES:
            services.executor.submit(order_id, actor=sess.username)
        return asdict(order)

    @app.post("/api/orders/{order_id}/tasks/{task_id}/items")
    def api_tick_item(
        order_id: str,
        task_id: str,
        body: ItemTickRequest,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        """One item of a task that is recorded for every requirement of the release."""
        sess = require_session(rp_session)
        with order_errors():
            return asdict(
                services.orders.tick_item(
                    order_id, task_id, body.item, actor=sess.username, who=body.who, seen_round=body.round
                )
            )

    @app.put("/api/orders/{order_id}/files/{name}", status_code=201)
    async def api_hand_over_file(
        order_id: str,
        name: str,
        request: Request,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        """Receive one file (raw body) for a step done by hand; replaces the sender's own file of that name."""
        sess = require_session(rp_session)
        with order_errors():
            order = services.orders.get_order(order_id)
            services.orders.check_file_name(order, name, actor=sess.username)
            partial, final = services.pipeline.manual.inbox(order_id).start(name)
        limit = min(MAX_UPLOAD_BYTES, shutil.disk_usage(partial.parent).free - KEEP_FREE_BYTES)
        size = 0
        try:
            with partial.open("wb") as fh:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(status_code=413, detail="文件太大，或服务器磁盘快满了")
                    await run_in_threadpool(fh.write, chunk)
            with order_errors():
                services.orders.record_file(
                    order_id,
                    name,
                    actor=sess.username,
                    size=size,
                    place=lambda: os.replace(partial, final),
                )
        except PermissionError as exc:  # Windows: a step is reading the old file
            raise HTTPException(status_code=409, detail="同名文件正在使用，请稍后再传") from exc
        except ClientDisconnect as exc:
            raise HTTPException(status_code=400, detail="上传中断，请重传") from exc
        finally:
            partial.unlink(missing_ok=True)
        return {"name": name, "size": size}

    @app.get("/api/orders/{order_id}/guide")
    def api_guide(order_id: str, rp_session: str | None = Cookie(default=None)) -> Response:
        require_session(rp_session)
        with order_errors():
            order = services.orders.get_order(order_id)
        return Response(
            guide_text(order, cfg, summary=summary_for_page(), parameters=parameters_for_page(order)),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{order.id}.md"'},
        )

    @app.post("/api/orders/{order_id}/start", status_code=202)
    def api_start_order(
        order_id: str,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        """DRAFT -> COLLECT_PLAN, then the executor runs the steps up to PENDING_APPROVAL."""
        sess = require_session(rp_session)
        try:
            order = services.orders.transition(
                order_id, Stage.COLLECT_PLAN, actor=sess.username, checkpoint="STARTED"
            )
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=404, detail="发版单不存在") from exc
        except InvalidTransitionError as exc:
            raise HTTPException(status_code=409, detail="只有草稿状态的发版单可以开始执行") from exc
        services.executor.submit(order_id, actor=sess.username)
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
            refuse_outdated(services.orders, services.orders.get_order(order_id))
            updated = services.orders.approve(
                order_id,
                approver=sess.username,
                confirm_version_name=body.confirm_version_name,
                reason=body.reason,
                seen=body.seen,
            )
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=404, detail="发版单不存在") from exc
        except SelfApprovalError as exc:
            services.audit.record(
                "manual_action",
                actor=sess.username,
                order_id=order_id,
                action="approve_denied",
                status_code=403,
                detail={"reason": "self_approval"},
            )
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except InvalidTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        services.executor.submit(order_id, actor=sess.username)
        return asdict(updated)

    @app.post("/api/orders/{order_id}/stop-waiting")
    def api_stop_waiting(order_id: str, rp_session: str | None = Cookie(default=None)) -> dict[str, Any]:
        """Take an approved order out of the queue before its push has begun."""
        sess = require_session(rp_session)
        with order_errors():
            return asdict(services.orders.stop_waiting(order_id, actor=sess.username))

    @app.post("/api/settings/cleanup")
    def api_cleanup(body: CleanupRequest, rp_session: str | None = Cookie(default=None)) -> dict[str, Any]:
        """Remove the local files of releases that ended long ago; administrators only, on record."""
        sess = require_session(rp_session)
        if sess.role != "admin":
            raise HTTPException(status_code=403, detail="仅系统管理员可清理")
        try:
            stayed = services.cleaner.clean([(o.order_id, o.size) for o in body.orders], actor=sess.username)
        except CleanupChangedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"stayed": stayed}

    @app.get("/api/settings/approval")
    def api_get_approval_setting(rp_session: str | None = Cookie(default=None)) -> dict[str, Any]:
        require_session(rp_session)
        return {"two_person_required": services.orders.two_person_required()}

    @app.post("/api/settings/approval")
    def api_set_approval_setting(
        body: ApprovalSettingRequest,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        """Two-person approval switch: system administrators only, every change audited."""
        sess = require_session(rp_session)
        if sess.role != "admin":
            services.audit.record(
                "settings_change",
                actor=sess.username,
                action="two_person_approval_denied",
                status_code=403,
                detail={"role": sess.role},
            )
            raise HTTPException(status_code=403, detail="仅系统管理员可切换双人放行")
        enabled = services.orders.set_two_person_required(
            body.two_person_required, actor=sess.username, reason=body.reason
        )
        return {"two_person_required": enabled}

    @app.post("/api/settings/judges")
    def api_set_judge_mode(
        body: JudgeSettingRequest,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        """Who answers a decision point: system administrators only, every change audited."""
        sess = require_session(rp_session)
        if sess.role != "admin":
            services.audit.record(
                "settings_change",
                actor=sess.username,
                action="judge_mode_denied",
                status_code=403,
                detail={"role": sess.role},
            )
            raise HTTPException(status_code=403, detail="仅系统管理员可切换判断方式")
        try:
            services.judge.set_mode(body.judge_id, body.mode, actor=sess.username)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="判断点不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"judges": services.judge.overview()}

    @app.post("/api/decisions/{decision_id}/answer")
    def api_answer_decision(
        decision_id: int,
        body: DecisionAnswerRequest,
        rp_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        """A person's answer: recorded and scored; it starts no step by itself."""
        sess = require_session(rp_session)
        try:
            services.judge.answer(decision_id, body.choice, actor=sess.username)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="判断记录不存在") from exc
        except AlreadyAnsweredError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"id": decision_id, "choice": body.choice}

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
