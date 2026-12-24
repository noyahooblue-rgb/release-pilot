"""Fake VersionRelay Open API v1 service aligned with docs/api-v1.yaml + §6 D1 semantics (P1-04)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

DEMO_RELAY_TOKENS: dict[str, set[str]] = {
    "demo-relay-full-token": {"ingest", "seal", "publish", "read"},
    "demo-relay-no-publish": {"ingest", "seal", "read"},
    "demo-relay-read-only": {"read"},
}


class IngestFileSpec(BaseModel):
    rel: str
    size: int
    sha256: str


class IngestCreateRequest(BaseModel):
    target_path: str
    idempotency_key: str = ""
    client_ref: str = ""
    attempt_no: int = 0
    files: list[IngestFileSpec]


class SealRequest(BaseModel):
    path: str
    publish: bool = False
    folders: list[str] = []
    client_ref: str = ""
    attempt_no: int = 0


class ClaimRequest(BaseModel):
    file: str
    handoff_rel: str


class HandoffConfig(BaseModel):
    handoff_dir: str = ""


class RelayFaultUpdate(BaseModel):
    force_401: bool | None = None
    force_403: bool | None = None
    force_409_sealed: bool | None = None
    force_409_conflict: bool | None = None
    publish_needs_action: bool | None = None
    publish_reason_code: str | None = None
    publish_reason_message: str | None = None


@dataclass
class RelayFaults:
    force_401: bool = False
    force_403: bool = False
    force_409_sealed: bool = False
    force_409_conflict: bool = False
    publish_needs_action: bool = False
    publish_reason_code: str = "REMOTE_PRECHECK_CONFLICT"
    publish_reason_message: str = "远端已存在同名不同内容文件，需人工清理后复检"


@dataclass
class IngestSession:
    session_id: str
    token: str
    target_path: str
    idempotency_key: str
    specs: dict[str, IngestFileSpec]
    buffers: dict[str, bytearray] = field(default_factory=dict)
    completed: bool = False
    superseded: bool = False
    attempt_no: int = 0


@dataclass
class VersionRecord:
    path: str
    files: dict[str, str] = field(default_factory=dict)  # rel -> sha256
    file_sizes: dict[str, int] = field(default_factory=dict)  # rel -> size in bytes
    sealed: bool = False
    manifest_sha256: str = ""
    publish_job_id: str = ""
    publish_state: str = "unsealed"


@dataclass
class RelayState:
    faults: RelayFaults = field(default_factory=RelayFaults)
    sessions: dict[str, IngestSession] = field(default_factory=dict)
    idempotency_map: dict[str, str] = field(default_factory=dict)
    # API 1.1: (client_ref, target_path) -> (attempt_no, session_id); not bound to the token.
    client_refs: dict[tuple[str, str], tuple[int, str]] = field(default_factory=dict)
    versions: dict[str, VersionRecord] = field(default_factory=dict)
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    audit_log: list[dict[str, Any]] = field(default_factory=list)
    handoff_dir: str = ""  # "" = handoff disabled (409 handoff_disabled)


def _compute_manifest_sha256(files: dict[str, str]) -> str:
    payload = json.dumps(sorted(files.items()), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _compute_folder_digest(files: dict[str, str], file_sizes: dict[str, int]) -> str:
    """Folder digest, same algorithm as the relay's seal Digest: one line per file,
    "rel\\0size\\0sha256hex", sorted by rel byte order, joined with "\\n", sha256 of the whole."""
    lines = [
        f"{rel}\x00{file_sizes.get(rel, 0)}\x00{files[rel]}"
        for rel in sorted(files, key=lambda r: r.encode("utf-8"))
    ]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def create_version_relay_app() -> FastAPI:
    app = FastAPI(title="FakeVersionRelayAPIv1", version="0.9.0")
    state = RelayState()
    app.state.fake_state = state

    def _layer_record(layer: str) -> VersionRecord | None:
        """A 3-level type layer: one record over every version folder beneath it (created once)."""
        if layer.count("/") != 2:
            return None
        prefix = layer + "/"
        members = {
            p: v
            for p, v in state.versions.items()
            if p.startswith(prefix) and p != layer and "/" not in p[len(prefix) :]
        }
        if not members:
            return None
        rec = state.versions.get(layer) or VersionRecord(path=layer)
        files = {
            f"{p[len(prefix):]}/{rel}": sha for p, v in sorted(members.items()) for rel, sha in v.files.items()
        }
        sizes = {
            f"{p[len(prefix):]}/{rel}": size
            for p, v in sorted(members.items())
            for rel, size in v.file_sizes.items()
        }
        if files != rec.files or sizes != rec.file_sizes:  # a version added changes the layer digest
            rec.files = files
            rec.file_sizes = sizes
            rec.manifest_sha256 = _compute_manifest_sha256(files)
        state.versions[layer] = rec
        return rec

    def _err(status_code: int, code: str, message: str) -> JSONResponse:
        return JSONResponse(status_code=status_code, content={"code": code, "message": message})

    def _auth(authorization: str | None, scope: str) -> str:
        if state.faults.force_401:
            raise HTTPException(status_code=401, detail={"code": "UNAUTHORIZED", "message": "injected 401"})
        if state.faults.force_403:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "injected 403"})
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail={"code": "UNAUTHORIZED", "message": "missing bearer token"})
        token = authorization.split(" ", 1)[1].strip()
        scopes = DEMO_RELAY_TOKENS.get(token)
        if scopes is None:
            raise HTTPException(status_code=401, detail={"code": "UNAUTHORIZED", "message": "invalid token"})
        if scope not in scopes:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": f"missing scope {scope}"})
        return token

    @app.exception_handler(HTTPException)
    async def http_err_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        if isinstance(exc.detail, dict) and "code" in exc.detail:
            return JSONResponse(status_code=exc.status_code, content=exc.detail)
        return JSONResponse(status_code=exc.status_code, content={"code": "HTTP_ERROR", "message": str(exc.detail)})

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "fake-version-relay"}

    @app.post("/__control/faults")
    def set_faults(body: RelayFaultUpdate) -> dict[str, Any]:
        updates = body.model_dump(exclude_none=True) if hasattr(body, "model_dump") else body.dict(exclude_none=True)
        for k, v in updates.items():
            setattr(state.faults, k, v)
        return state.faults.__dict__

    @app.post("/__control/reset")
    def reset() -> dict[str, str]:
        state.faults = RelayFaults()
        state.sessions.clear()
        state.idempotency_map.clear()
        state.client_refs.clear()
        state.handoff_dir = ""
        state.versions.clear()
        state.jobs.clear()
        state.audit_log.clear()
        return {"status": "reset"}

    @app.get("/__control/audit")
    def audit() -> dict[str, Any]:
        return {"audit_log": list(state.audit_log)}

    @app.post("/api/v1/ingest")
    def create_ingest(
        body: IngestCreateRequest,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        token = _auth(authorization, "ingest")
        target = body.target_path.strip("/")
        state.audit_log.append({"endpoint": "POST /api/v1/ingest", "target_path": target})

        if body.client_ref:
            if body.attempt_no < 1:
                return _err(400, "invalid_attempt_no", "attempt_no 必须 >= 1")
            prev = state.client_refs.get((body.client_ref, target))
            if prev is not None:
                prev_attempt, prev_sid = prev
                if body.attempt_no < prev_attempt:
                    return _err(409, "attempt_superseded", "已有更高的 attempt_no")
                if body.attempt_no == prev_attempt and prev_sid in state.sessions:
                    sess = state.sessions[prev_sid]
                    return JSONResponse(
                        status_code=200,
                        content={"session_id": sess.session_id, "status": "open", "target_path": sess.target_path, "replayed": True},
                    )
                if prev_sid in state.sessions:
                    state.sessions[prev_sid].superseded = True

        if body.idempotency_key:
            existing_id = state.idempotency_map.get(f"{token}:{body.idempotency_key}")
            if existing_id and existing_id in state.sessions:
                sess = state.sessions[existing_id]
                return JSONResponse(
                    status_code=200,
                    content={"session_id": sess.session_id, "target_path": sess.target_path, "replayed": True},
                )

        if state.faults.force_409_sealed:
            return _err(409, "ALREADY_SEALED", "目标版本已封版，禁止覆盖写入")
        if state.faults.force_409_conflict:
            return _err(409, "CONTENT_CONFLICT", "目标存在同名不同内容文件")

        ver = state.versions.get(target)
        if ver is not None:
            if ver.sealed:
                return _err(409, "ALREADY_SEALED", "目标版本已封版，禁止覆盖写入")
            for f in body.files:
                if f.rel in ver.files and ver.files[f.rel] != f.sha256:
                    return _err(409, "CONTENT_CONFLICT", f"同名异内容冲突：{f.rel}")

        active_for_token = sum(
            1
            for s in state.sessions.values()
            if s.token == token and not s.completed and not s.superseded
        )
        if active_for_token >= 2:
            return _err(429, "CONCURRENCY_LIMIT", "单令牌并发入库会话上限为 2")

        sid = f"ing-{uuid.uuid4().hex[:10]}"
        specs = {f.rel: f for f in body.files}
        state.sessions[sid] = IngestSession(
            session_id=sid,
            token=token,
            target_path=target,
            idempotency_key=body.idempotency_key,
            specs=specs,
            buffers={f.rel: bytearray() for f in body.files},
        )
        state.sessions[sid].attempt_no = body.attempt_no
        if body.client_ref:
            state.client_refs[(body.client_ref, target)] = (body.attempt_no, sid)
        if body.idempotency_key:
            state.idempotency_map[f"{token}:{body.idempotency_key}"] = sid
        return JSONResponse(
            status_code=201,
            content={"session_id": sid, "target_path": target, "replayed": False},
        )

    @app.put("/api/v1/ingest/{session_id}/files/{file_path:path}")
    async def upload_file_chunk(
        session_id: str,
        file_path: str,
        request: Request,
        offset: int = Query(default=0, ge=0),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _auth(authorization, "ingest")
        sess = state.sessions.get(session_id)
        clean_rel = file_path.strip("/")
        if sess is None:
            raise HTTPException(status_code=404, detail={"code": "session_not_found", "message": "session not found"})
        if sess.superseded:
            raise HTTPException(status_code=409, detail={"code": "session_superseded", "message": "session superseded"})
        if clean_rel not in sess.specs:
            raise HTTPException(status_code=404, detail={"code": "file_not_in_manifest", "message": "file not declared"})
        chunk = await request.body()
        buf = sess.buffers[clean_rel]
        if offset == 0:
            buf[:] = chunk
        elif offset == len(buf):
            buf.extend(chunk)
        elif offset < len(buf):
            buf[offset : offset + len(chunk)] = chunk
        else:
            raise HTTPException(status_code=400, detail={"code": "BAD_OFFSET", "message": "offset exceeds written bytes"})
        return {
            "session_id": session_id,
            "file": clean_rel,
            "received_bytes": len(buf),
            "received": len(buf),
            "expected": sess.specs[clean_rel].size,
        }

    @app.post("/__control/handoff")
    def set_handoff(body: HandoffConfig) -> dict[str, str]:
        state.handoff_dir = body.handoff_dir
        return {"handoff_dir": state.handoff_dir}

    @app.post("/api/v1/ingest/{session_id}/claim")
    def claim_file(
        session_id: str,
        body: ClaimRequest,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        """Same checks as the relay: inside the root, no links on the way, regular, nlink == 1."""
        _auth(authorization, "ingest")
        if not state.handoff_dir:
            return _err(409, "handoff_disabled", "同机交接未开启")
        sess = state.sessions.get(session_id)
        if sess is None:
            return _err(404, "session_not_found", "session not found")
        if sess.superseded:
            return _err(409, "session_superseded", "session superseded")
        if sess.completed:
            return _err(409, "session_closed", "session closed")
        rel = body.file.strip("/")
        if rel not in sess.specs:
            return _err(404, "file_not_in_manifest", "file not declared")
        parts = [p for p in body.handoff_rel.replace("\\", "/").split("/") if p]
        if not parts or any(p in (".", "..") or ":" in p for p in parts):
            return _err(400, "invalid_file", "bad handoff_rel")
        cur = Path(state.handoff_dir)
        for i, part in enumerate(parts):
            cur = cur / part
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                return _err(404, "handoff_not_found", "handoff file not found")
            # Links, and on Windows junctions / other reparse points (0x400).
            if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
                return _err(422, "handoff_rejected", "link on the handoff path")
            last = i == len(parts) - 1
            if not last and not stat.S_ISDIR(st.st_mode):
                return _err(422, "handoff_rejected", "not a directory")
            if last and (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1):
                return _err(422, "handoff_rejected", "not a regular single-link file")
        if os.lstat(cur).st_size != sess.specs[rel].size:
            return _err(422, "size_mismatch", "size differs from the declared size")
        sess.buffers[rel] = bytearray(cur.read_bytes())
        os.chmod(cur, stat.S_IREAD | stat.S_IWRITE)
        cur.unlink()  # the relay renames it away: nothing stays at handoff_rel
        state.audit_log.append({"endpoint": "POST /api/v1/ingest/claim", "file": rel})
        size = len(sess.buffers[rel])
        return JSONResponse(status_code=200, content={"file": rel, "claimed": True, "received": size, "expected": size})

    @app.post("/api/v1/ingest/{session_id}/complete")
    def complete_ingest(
        session_id: str,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        _auth(authorization, "ingest")
        sess = state.sessions.get(session_id)
        if sess is None:
            return _err(404, "session_not_found", "session not found")
        if sess.superseded:
            return _err(409, "session_superseded", "session superseded")
        ver = state.versions.get(sess.target_path)
        if ver is not None and ver.sealed:
            return _err(409, "ALREADY_SEALED", "目标层在提交前已封版")

        committed: dict[str, str] = {}
        for rel, spec in sess.specs.items():
            raw = bytes(sess.buffers.get(rel, b""))
            actual_sha = hashlib.sha256(raw).hexdigest()
            if len(raw) != spec.size or actual_sha != spec.sha256:
                return _err(422, "HASH_MISMATCH", f"文件 {rel} 大小或 SHA-256 校验不符")
            committed[rel] = actual_sha

        sess.completed = True
        if ver is None:
            ver = VersionRecord(path=sess.target_path)
            state.versions[sess.target_path] = ver
        ver.files.update(committed)
        ver.file_sizes.update({rel: spec.size for rel, spec in sess.specs.items()})
        ver.manifest_sha256 = _compute_manifest_sha256(ver.files)
        state.audit_log.append({"endpoint": "POST /api/v1/ingest/complete", "target_path": sess.target_path})
        return JSONResponse(
            status_code=200,
            content={
                "session_id": session_id,
                "status": "ingested",
                "target_path": sess.target_path,
                "manifest_sha256": ver.manifest_sha256,
                "file_count": len(ver.files),
                "total_bytes": sum(spec.size for spec in sess.specs.values()),
            },
        )

    @app.post("/api/v1/seal")
    def seal_version(
        body: SealRequest,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        token = _auth(authorization, "seal")
        if body.publish and "publish" not in DEMO_RELAY_TOKENS.get(token, set()):
            return _err(403, "scope_denied", "publish=true 需要 seal + publish 两个权限范围")
        target = body.path.strip("/")
        state.audit_log.append(
            {"endpoint": "POST /api/v1/seal", "path": target, "publish": body.publish, "folders": list(body.folders)}
        )

        ver = _layer_record(target) or state.versions.get(target)
        if ver is None:
            return _err(404, "NOT_FOUND", "版本不存在")
        if body.folders:
            # Judged by depth, as on the real relay: the layer record that _layer_record()
            # keeps in state.versions must not make every 3-level path look like a version.
            if target.count("/") != 2:
                return _err(400, "invalid_folders", "folders 只能配 3 级类型层路径")
            missing = [f for f in body.folders if f"{target}/{f}" not in state.versions]
            if missing:
                return _err(400, "folder_not_found", f"类型层下没有版本 {missing[0]}")

        # D1 semantics:
        # - publish=false on already-sealed version returns current status 200 without error.
        # - publish=true on unsealed OR already-sealed version starts/reuses publish idempotently (202).
        already = ver.sealed
        if not ver.sealed:
            ver.sealed = True
            ver.manifest_sha256 = _compute_manifest_sha256(ver.files)
            ver.publish_state = "sealed"

        if not body.publish:
            return JSONResponse(
                status_code=200,
                content={
                    "job_id": "",
                    "status": "sealed",
                    "publish_state": ver.publish_state,
                    "path": target,
                    "sealed": True,
                    "already_sealed": already,
                    "manifest_sha256": ver.manifest_sha256,
                    "file_count": len(ver.files),
                },
            )

        # Idempotent publish trigger (D1): reuse existing active/done job_id if already started.
        if ver.publish_job_id and ver.publish_job_id in state.jobs:
            job = state.jobs[ver.publish_job_id]
            return JSONResponse(status_code=202, content=job)

        job_id = f"job-{uuid.uuid4().hex[:10]}"
        if state.faults.publish_needs_action:
            job = {
                "job_id": job_id,
                "path": target,
                "status": "needs_action",
                "state": "needs_action",
                "reason_code": state.faults.publish_reason_code,
                "reason_message": state.faults.publish_reason_message,
            }
            ver.publish_state = "needs_action"
        else:
            job = {
                "job_id": job_id,
                "path": target,
                "status": "published",
                "state": "published",
                "reason_code": "",
                "reason_message": "",
            }
            ver.publish_state = "published"
        ver.publish_job_id = job_id
        state.jobs[job_id] = job
        return JSONResponse(status_code=202, content=job)

    @app.get("/api/v1/versions/{rest:path}")
    def get_version_status(
        rest: str,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        _auth(authorization, "read")
        target = rest.strip("/")
        ver = _layer_record(target) or state.versions.get(target)
        if ver is None:
            return _err(404, "NOT_FOUND", "版本不存在")
        job = state.jobs.get(ver.publish_job_id, {})
        content: dict[str, Any] = {
            "path": ver.path,
            "status": ver.publish_state,
            "file_count": len(ver.files),
            "sealed": ver.sealed,
            "manifest_sha256": ver.manifest_sha256,
            "publish_state": ver.publish_state,
            "job_id": ver.publish_job_id,
            "reason_code": job.get("reason_code", ""),
            "reason_message": job.get("reason_message", ""),
            "files": ver.files,
        }
        if target.count("/") == 3:
            # 4-level version query: folder{name, digest}; digest only once sealed
            # (the version itself, or the type layer it was sealed with).
            folder: dict[str, Any] = {"name": target.rsplit("/", 1)[1]}
            layer = state.versions.get(target.rsplit("/", 1)[0])
            if ver.sealed or (layer is not None and layer.sealed):
                folder["digest"] = _compute_folder_digest(ver.files, ver.file_sizes)
            content["folder"] = folder
        return JSONResponse(status_code=200, content=content)

    @app.get("/api/v1/status")
    def relay_status(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _auth(authorization, "read")
        return {"version": "fake-1.1", "api_version": "1.1", "active_downloads": 0, "max_streams": 4}

    @app.get("/api/v1/jobs/{job_id}")
    def get_job_status(
        job_id: str,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        _auth(authorization, "read")
        job = state.jobs.get(job_id)
        if job is None:
            return _err(404, "NOT_FOUND", "任务不存在")
        return JSONResponse(status_code=200, content=job)

    return app
