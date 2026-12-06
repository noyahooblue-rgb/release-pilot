"""Fake Build Platform web service with 4 labels + newline-only Joblist and fault injection (P1-04)."""

from __future__ import annotations

import hashlib
import io
import zipfile
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel

FAILURE_LOGS: dict[str, str] = {
    "code_compile": (
        "[INFO] Compiling demo-core...\n"
        "[ERROR] src/core/service.java:42: error: cannot find symbol: variable missingSymbol\n"
        "[ERROR] BUILD FAILURE\n"
    ),
    "code_syntax": (
        "[INFO] Parsing demo-core...\n"
        "[ERROR] src/core/service.java:42: SyntaxError: unexpected token ';'\n"
        "[ERROR] BUILD FAILURE\n"
    ),
    "code_test": (
        "[INFO] Running unit tests...\n"
        "[ERROR] AssertionError at src/core/service.java:42 expected 200 got 500\n"
        "[ERROR] Tests failed\n"
    ),
    "env_timeout": (
        "[INFO] Fetching dependencies...\n"
        "[ERROR] Read timed out while downloading mirror dependency package\n"
        "[ERROR] Connection timed out after 60000ms\n"
    ),
    "env_disk_full": (
        "[INFO] Packaging artifacts...\n"
        "[ERROR] java.io.IOException: No space left on device\n"
    ),
    "env_node_offline": (
        "[ERROR] Build agent worker-01 is offline / disconnected during execution\n"
    ),
}


@dataclass
class BuildFaults:
    failure_mode: str = "none"
    slow_polls: int = 0
    disable_execute: bool = False


class BuildFaultUpdate(BaseModel):
    failure_mode: str | None = None
    slow_polls: int | None = None
    disable_execute: bool | None = None


@dataclass
class BuildRecord:
    build_id: str
    labels: dict[str, str]
    joblist: list[str]
    polls_remaining: int
    failure_mode: str
    artifact_bytes: bytes
    artifact_sha256: str


@dataclass
class BuildState:
    faults: BuildFaults = field(default_factory=BuildFaults)
    trigger_count: int = 0
    builds: dict[str, BuildRecord] = field(default_factory=dict)
    submissions: list[dict[str, Any]] = field(default_factory=list)


def _make_demo_artifact(version: str, modules: list[str]) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for mod in modules:
            info = zipfile.ZipInfo(f"{mod}.jar", date_time=(2026, 12, 6, 0, 0, 0))
            zf.writestr(info, f"DEMO-ARTIFACT:{version}:{mod}\n".encode())
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


def create_build_app() -> FastAPI:
    app = FastAPI(title="FakeBuildPlatform", version="0.1.0")
    state = BuildState()
    app.state.fake_state = state

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "fake-build-platform"}

    @app.post("/__control/faults")
    def set_faults(body: BuildFaultUpdate) -> dict[str, Any]:
        updates = body.model_dump(exclude_none=True) if hasattr(body, "model_dump") else body.dict(exclude_none=True)
        for k, v in updates.items():
            setattr(state.faults, k, v)
        return state.faults.__dict__

    @app.post("/__control/reset")
    def reset() -> dict[str, str]:
        state.faults = BuildFaults()
        state.trigger_count = 0
        state.builds.clear()
        state.submissions.clear()
        return {"status": "reset"}

    @app.get("/__control/stats")
    def stats() -> dict[str, Any]:
        return {
            "trigger_count": state.trigger_count,
            "submissions": list(state.submissions),
        }

    @app.get("/build", response_class=HTMLResponse)
    def build_form() -> HTMLResponse:
        disabled = " disabled" if state.faults.disable_execute else ""
        return HTMLResponse(
            f"""<!DOCTYPE html><html lang="zh-CN"><body>
            <h1>虚构构建平台</h1>
            <form id="build-form" method="post" action="/build/trigger">
              <input id="label-version" name="label_version" type="text">
              <input id="label-batch" name="label_batch" type="text">
              <input id="label-region" name="label_region" type="text">
              <input id="label-type" name="label_type" type="text">
              <textarea id="joblist" name="joblist"></textarea>
              <button id="btn-execute" type="submit"{disabled}>执行构建</button>
            </form></body></html>"""
        )

    @app.post("/build/trigger")
    def trigger_build(
        label_version: str = Form(...),
        label_batch: str = Form(...),
        label_region: str = Form(...),
        label_type: str = Form(...),
        joblist: str = Form(...),
    ) -> dict[str, Any]:
        if state.faults.disable_execute:
            raise HTTPException(status_code=409, detail="execute button disabled")
        if "," in joblist:
            raise HTTPException(status_code=400, detail="joblist must be newline-separated, not comma-separated")
        modules = [line.strip() for line in joblist.splitlines() if line.strip()]
        if not modules:
            raise HTTPException(status_code=400, detail="joblist must not be empty")

        state.trigger_count += 1
        build_id = f"DEMO-BUILD-{state.trigger_count:04d}"
        labels = {
            "version": label_version.strip(),
            "batch": label_batch.strip(),
            "region": label_region.strip(),
            "type": label_type.strip(),
        }
        artifact_bytes, artifact_sha = _make_demo_artifact(labels["version"], modules)
        rec = BuildRecord(
            build_id=build_id,
            labels=labels,
            joblist=modules,
            polls_remaining=max(0, state.faults.slow_polls),
            failure_mode=state.faults.failure_mode,
            artifact_bytes=artifact_bytes,
            artifact_sha256=artifact_sha,
        )
        state.builds[build_id] = rec
        state.submissions.append({"build_id": build_id, "labels": labels, "joblist": modules})
        return {"build_id": build_id, "status": "running" if rec.polls_remaining > 0 else "queued"}

    @app.get("/build/{build_id}")
    def get_build(build_id: str) -> dict[str, Any]:
        rec = state.builds.get(build_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="build not found")
        if rec.polls_remaining > 0:
            rec.polls_remaining -= 1
            return {
                "build_id": build_id,
                "status": "running",
                "labels": rec.labels,
                "joblist": rec.joblist,
            }
        if rec.failure_mode != "none":
            return {
                "build_id": build_id,
                "status": "failed",
                "failure_mode": rec.failure_mode,
                "log_url": f"/build/{build_id}/log",
            }
        return {
            "build_id": build_id,
            "status": "success",
            "artifact_url": f"/build/{build_id}/artifact",
            "artifact_sha256": rec.artifact_sha256,
            "log_url": f"/build/{build_id}/log",
        }

    @app.get("/build/{build_id}/log", response_class=PlainTextResponse)
    def get_build_log(build_id: str) -> PlainTextResponse:
        rec = state.builds.get(build_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="build not found")
        if rec.failure_mode in FAILURE_LOGS:
            return PlainTextResponse(FAILURE_LOGS[rec.failure_mode])
        return PlainTextResponse(f"[INFO] Build {build_id} succeeded for {','.join(rec.joblist)}\n")

    @app.get("/build/{build_id}/artifact")
    def get_build_artifact(build_id: str) -> Response:
        rec = state.builds.get(build_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="build not found")
        if rec.failure_mode != "none":
            raise HTTPException(status_code=409, detail="no artifact for failed build")
        return Response(
            content=rec.artifact_bytes,
            media_type="application/zip",
            headers={"X-Artifact-Sha256": rec.artifact_sha256},
        )

    return app
