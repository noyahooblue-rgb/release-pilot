"""Fake read-only Code Repository REST API (Gitea-style) with fault injection (P1-04).

Strictly GET-only business routes (R1). 100% fictional data (R2 / R9).
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

VALID_DEMO_TOKEN = "demo-readonly-repo-token"


@dataclass
class RepoFaults:
    token_invalid_401: bool = False
    rate_limit_429_remaining: int = 0
    retry_after_sec: int = 0
    force_404_paths: list[str] = field(default_factory=list)
    token_has_write_scope: bool = False


class RepoFaultUpdate(BaseModel):
    token_invalid_401: bool | None = None
    rate_limit_429_remaining: int | None = None
    retry_after_sec: int | None = None
    force_404_paths: list[str] | None = None
    token_has_write_scope: bool | None = None


DEFAULT_REPOS: dict[str, dict[str, Any]] = {
    "demo-org/demo-core": {
        "branches": {"release/b44": "1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        "commits": {
            "1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": {
                "branch": "release/b44",
                "author": "dev-a",
                "timestamp": "2026-12-06T08:00:00Z",
                "message": "feat(demo-core): update order handler",
            }
        },
        "files": {
            "docs/manual-core.md": "# demo-core 变更手册\n- 虚构步骤 1\n",
            "sql/001_init.sql": "CREATE TABLE demo_items (id INT PRIMARY KEY);\n",
            "src/core/service.java": "public class Service {\n  void run() {}\n}\n",
        },
        "blame": {
            "src/core/service.java": {
                42: {
                    "commit": "1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "author": "dev-a",
                    "timestamp": "2026-12-06T08:00:00Z",
                    "line_text": "int total = missingSymbol;",
                }
            }
        },
    },
    "demo-org/demo-pay": {
        "branches": {"release/b44": "2222222bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},
        "commits": {
            "2222222bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": {
                "branch": "release/b44",
                "author": "dev-b",
                "timestamp": "2026-12-06T08:30:00Z",
                "message": "feat(demo-pay): add demo ledger",
            }
        },
        "files": {
            "docs/manual-pay.md": "# demo-pay 变更手册\n- 虚构步骤 1\n",
        },
        "blame": {},
    },
    "demo-org/demo-web": {
        "branches": {"release/b44": "3333333ccccccccccccccccccccccccccccccccc"},
        "commits": {
            "3333333ccccccccccccccccccccccccccccccccc": {
                "branch": "release/b44",
                "author": "dev-a",
                "timestamp": "2026-12-06T09:00:00Z",
                "message": "feat(demo-web): update demo view",
            }
        },
        "files": {
            "docs/manual-web.md": "# demo-web 变更手册\n",
        },
        "blame": {},
    },
    "demo-org/demo-notify": {
        "branches": {"release/b44": "4444444ddddddddddddddddddddddddddddddddd"},
        "commits": {
            "4444444ddddddddddddddddddddddddddddddddd": {
                "branch": "release/b44",
                "author": "dev-b",
                "timestamp": "2026-12-06T09:15:00Z",
                "message": "feat(demo-notify): add demo template",
            }
        },
        "files": {
            "docs/manual-notify.md": "# demo-notify 变更手册\n",
        },
        "blame": {},
    },
}


@dataclass
class RepoState:
    faults: RepoFaults = field(default_factory=RepoFaults)
    access_log: list[dict[str, str]] = field(default_factory=list)


def create_code_repo_app() -> FastAPI:
    app = FastAPI(title="FakeCodeRepo", version="0.1.0")
    state = RepoState()
    app.state.fake_state = state

    @app.middleware("http")
    async def track_and_rate_limit(request: Request, call_next: Any) -> Response:
        path = request.url.path
        if not path.startswith("/__control") and path != "/health":
            state.access_log.append({"method": request.method, "path": path})
            if state.faults.rate_limit_429_remaining > 0:
                state.faults.rate_limit_429_remaining -= 1
                return JSONResponse(
                    status_code=429,
                    content={"message": "rate limit exceeded"},
                    headers={"Retry-After": str(state.faults.retry_after_sec)},
                )
            if any(path.endswith(p) or p in path for p in state.faults.force_404_paths):
                return JSONResponse(status_code=404, content={"message": "injected not found"})
        resp: Response = await call_next(request)
        return resp

    def _require_token(authorization: str | None) -> None:
        if state.faults.token_invalid_401:
            raise HTTPException(status_code=401, detail="token invalidated")
        if not authorization or not authorization.startswith(("token ", "Bearer ")):
            raise HTTPException(status_code=401, detail="missing authorization token")
        tok = authorization.split(" ", 1)[1].strip()
        if tok != VALID_DEMO_TOKEN:
            raise HTTPException(status_code=401, detail="invalid token")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "fake-code-repo"}

    @app.post("/__control/faults")
    def set_faults(body: RepoFaultUpdate) -> dict[str, Any]:
        updates = body.model_dump(exclude_none=True) if hasattr(body, "model_dump") else body.dict(exclude_none=True)
        for k, v in updates.items():
            setattr(state.faults, k, v)
        return state.faults.__dict__

    @app.post("/__control/reset")
    def reset() -> dict[str, str]:
        state.faults = RepoFaults()
        state.access_log.clear()
        return {"status": "reset"}

    @app.get("/__control/audit")
    def audit() -> dict[str, Any]:
        return {"access_log": list(state.access_log)}

    @app.get("/api/v1/user")
    def get_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _require_token(authorization)
        scopes = ["read:repository", "write:repository"] if state.faults.token_has_write_scope else ["read:repository"]
        return {"username": "demo-bot", "scopes": scopes}

    @app.get("/api/v1/repos/{owner}/{repo}")
    def get_repo(
        owner: str,
        repo: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(authorization)
        key = f"{owner}/{repo}"
        if key not in DEFAULT_REPOS:
            raise HTTPException(status_code=404, detail="repo not found")
        return {"full_name": key, "default_branch": "release/b44"}

    @app.get("/api/v1/repos/{owner}/{repo}/branches/{branch:path}")
    def get_branch(
        owner: str,
        repo: str,
        branch: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(authorization)
        rdata = DEFAULT_REPOS.get(f"{owner}/{repo}")
        if rdata is None or branch not in rdata["branches"]:
            raise HTTPException(status_code=404, detail="branch not found")
        return {"name": branch, "commit": {"id": rdata["branches"][branch]}}

    @app.get("/api/v1/repos/{owner}/{repo}/git/commits/{sha}")
    def get_commit(
        owner: str,
        repo: str,
        sha: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(authorization)
        rdata = DEFAULT_REPOS.get(f"{owner}/{repo}")
        if rdata is None or sha not in rdata["commits"]:
            raise HTTPException(status_code=404, detail="commit not found")
        info = rdata["commits"][sha]
        return {"sha": sha, **info}

    @app.get("/api/v1/repos/{owner}/{repo}/contents/{file_path:path}")
    def get_contents(
        owner: str,
        repo: str,
        file_path: str,
        authorization: str | None = Header(default=None),
    ) -> Any:
        _require_token(authorization)
        rdata = DEFAULT_REPOS.get(f"{owner}/{repo}")
        if rdata is None:
            raise HTTPException(status_code=404, detail="repo not found")
        files: dict[str, str] = rdata["files"]
        clean = file_path.strip("/")
        if clean in files:
            content_b64 = base64.b64encode(files[clean].encode("utf-8")).decode("ascii")
            return {"type": "file", "path": clean, "encoding": "base64", "content": content_b64}
        # Directory listing (e.g. sql/)
        prefix = clean + "/"
        entries = [
            {"type": "file", "path": k, "name": k.rsplit("/", 1)[-1]}
            for k in sorted(files)
            if k.startswith(prefix)
        ]
        if entries:
            return entries
        raise HTTPException(status_code=404, detail="path not found")

    @app.get("/api/v1/repos/{owner}/{repo}/blame/{file_path:path}")
    def get_blame(
        owner: str,
        repo: str,
        file_path: str,
        line: int = 1,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_token(authorization)
        rdata = DEFAULT_REPOS.get(f"{owner}/{repo}")
        if rdata is None:
            raise HTTPException(status_code=404, detail="repo not found")
        blame_map = rdata.get("blame", {}).get(file_path.strip("/"), {})
        hit = blame_map.get(line)
        if hit is None:
            raise HTTPException(status_code=404, detail="blame line not found")
        return {"file": file_path.strip("/"), "line": line, **hit}

    return app
