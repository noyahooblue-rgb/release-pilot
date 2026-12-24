"""The page of the browser helper, and the two calls that the helper itself makes."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from pilot.core.auth import UserSession
from pilot.core.helper import (
    CHECK,
    DONE,
    FIELDS,
    RECORD,
    REQUIRED_FIELDS,
    SIGN_IN,
    HelperDesk,
    Job,
    seal,
    unproven,
)
from pilot.core.state_machine import OrderStore, Stage
from pilot.steps.guide import STEP_NAMES

#: Calls with the helper's own code instead of a session; that code opens nothing else.
AGENT_PREFIX = "/api/helper/agent/"


class SignInRequest(BaseModel):
    url: str


class RecordRequest(BaseModel):
    step: str
    url: str
    order_id: str


class CheckRequest(BaseModel):
    job_id: int
    columns: dict[str, str]


class AdoptRequest(BaseModel):
    job_id: int
    recorded_by: str
    sha256: str


class AgentResult(BaseModel):
    ok: bool
    data: dict[str, Any] = {}
    message: str = ""


def _public(job: Job | None) -> dict[str, Any] | None:
    if job is None:
        return None
    return {"id": job.id, "kind": job.kind, "state": job.state, "message": job.message}


def _row(step: dict[str, Any]) -> str:
    """Which row a step looks in, when its element is called the same in every row."""
    target = step.get("target")
    found = [c for c in target if isinstance(c, dict)] if isinstance(target, list) else []
    rows = dict.fromkeys(str(c["row"]) for c in found if c.get("row"))
    return f"（在写着 {'、'.join(rows)} 的那一行）" if rows else ""


def _summary(step: str, text: str, columns: dict[str, str]) -> dict[str, Any]:
    """A flow as an administrator reads it before adopting it."""
    flow = yaml.safe_load(text)
    return {
        "sites": flow.get("sites", []),
        "steps": [
            "：".join(str(s[k]) for k in ("intent", "url", "value") if s.get(k)) + _row(s)
            for s in flow["steps"]
        ],
        "columns": {name: columns.get(field, "") for field, name in FIELDS[step].items()},
        "unproven": unproven(flow),
        "seal": seal(text, columns),
        "text": text,
    }


def helper_router(
    desk: HelperDesk,
    orders: OrderStore,
    template: Any,
    errors: Callable[[], AbstractContextManager[None]],
) -> APIRouter:
    router = APIRouter()

    def me(request: Request) -> UserSession:
        sess: UserSession = request.state.session
        return sess

    @router.get("/helper", response_class=HTMLResponse)
    def page(request: Request) -> HTMLResponse:
        sess = me(request)
        job = desk.latest(sess.username, kinds=(SIGN_IN, RECORD, CHECK))
        recording = job if job is not None and job.kind == RECORD and job.state == DONE else None
        if job is not None and job.kind == CHECK and job.state != DONE and not job.open:
            # A replay that failed: choose the columns again, or just repeat it.
            last = desk.latest(sess.username, kinds=(RECORD,))
            recording = last if last is not None and last.state == DONE else None
        return HTMLResponse(
            template.render(
                request=request,
                session=sess,
                status=desk.status(sess.username),
                job=job,
                recording=recording,
                fields=FIELDS,
                required=REQUIRED_FIELDS,
                step_names=STEP_NAMES,
                orders=[o for o in orders.list_orders(limit=20) if o.stage != Stage.CANCELLED],
                flows={
                    s: (f, _summary(s, f.text, f.columns))
                    for s in FIELDS
                    if (f := desk.flow(s)) is not None
                },
                waiting=[
                    (j, _summary(p["step"], p["recording"]["flow"], p["columns"]))
                    for j in desk.to_adopt()
                    if (p := j.payload)
                ],
                is_admin=sess.role == "admin",
            )
        )

    @router.post("/api/helper/connect")
    def connect(request: Request) -> dict[str, str]:
        return {"code": desk.connect(me(request).username)}

    @router.post("/api/helper/disconnect")
    def disconnect(request: Request) -> dict[str, bool]:
        desk.disconnect(me(request).username)
        return {"ok": True}

    @router.post("/api/helper/sign-in", status_code=201)
    def sign_in(body: SignInRequest, request: Request) -> dict[str, int]:
        with errors():
            return {"job_id": desk.sign_in(me(request).username, body.url)}

    @router.post("/api/helper/record", status_code=201)
    def record(body: RecordRequest, request: Request) -> dict[str, int]:
        with errors():
            order = orders.get_order(body.order_id)
            return {"job_id": desk.record(me(request).username, body.step, body.url, order)}

    @router.post("/api/helper/check", status_code=201)
    def check(body: CheckRequest, request: Request) -> dict[str, int]:
        with errors():
            return {"job_id": desk.check(me(request).username, body.job_id, body.columns)}

    @router.post("/api/helper/adopt")
    def adopt(body: AdoptRequest, request: Request) -> dict[str, bool]:
        sess = me(request)
        if sess.role != "admin":
            raise HTTPException(status_code=403, detail="只有系统管理员可以启用录制")
        with errors():
            desk.adopt(body.job_id, body.recorded_by, sess.username, body.sha256)
        return {"ok": True}

    @router.post("/api/orders/{order_id}/helper-query", status_code=201)
    def query(order_id: str, request: Request) -> dict[str, int]:
        with errors():
            return {"job_id": desk.query(me(request).username, orders.get_order(order_id))}

    @router.get("/api/helper/jobs/{job_id}")
    def job(job_id: int, request: Request) -> dict[str, Any]:
        username = me(request).username
        with errors():
            return {"job": _public(desk.job(job_id, username)), "helper": desk.status(username)}

    @router.post("/api/helper/jobs/{job_id}/cancel")
    def cancel(job_id: int, request: Request) -> dict[str, bool]:
        desk.cancel(me(request).username, job_id)
        return {"ok": True}

    # ---- called by the helper ----

    @router.post(AGENT_PREFIX + "claim")
    def claim(request: Request) -> dict[str, Any]:
        job = desk.claim(request.state.helper_owner)
        if job is None:
            return {"job": None}
        return {"job": {"id": job.id, "kind": job.kind, "payload": job.payload}}

    @router.get(AGENT_PREFIX + "jobs/{job_id}")
    def still_wanted(job_id: int, request: Request) -> dict[str, bool]:
        with errors():
            return {"open": desk.job(job_id, request.state.helper_owner).open}

    @router.post(AGENT_PREFIX + "jobs/{job_id}/result")
    def result(job_id: int, body: AgentResult, request: Request) -> dict[str, bool]:
        with errors():
            desk.finish(
                request.state.helper_owner, job_id, body.data if body.ok else None, body.message
            )
        return {"ok": True}

    return router
