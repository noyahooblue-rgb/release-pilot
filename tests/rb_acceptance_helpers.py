"""Shared harness for the RB4/RB6 acceptance tests (Atlas, 2026-12-10).

Runs the fake relay / code-repo apps on real loopback sockets (uvicorn in a thread) so the
product clients exercise real HTTP, and builds orders directly at the stage under test.
Demo tokens only (they are the fakes' published fixtures).
"""

from __future__ import annotations

import hashlib
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from pilot.adapters.version_relay import VersionRelayClient
from pilot.core.audit import AuditLogger
from pilot.core.config import PilotConfig
from pilot.core.db import Database
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import OrderStore, Stage
from pilot.steps.package_release import compute_manifest_sha256

RELAY_FULL = "demo-relay-full-token"
RELAY_NO_PUBLISH = "demo-relay-no-publish"
ACTOR = "demo-op"
LAYER = "DEMO-PROJ/B44/DEMO-ABC"


@contextmanager
def serve(app: Any) -> Iterator[str]:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("fake server did not start")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def control(url: str, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
    with httpx.Client(trust_env=False, timeout=10) as client:
        if body is None:
            return client.get(f"{url}{path}")
        return client.post(f"{url}{path}", json=body)


def reset_relay(url: str) -> None:
    control(url, "/__control/reset", {})


def relay_audit(url: str) -> list[dict[str, Any]]:
    return list(control(url, "/__control/audit").json()["audit_log"])


def make_store(tmp_path: Path) -> tuple[OrderStore, AuditLogger]:
    cfg = PilotConfig(data_dir=tmp_path / "data")
    redactor = SecretRedactor()
    db = Database(cfg.db_path)
    audit = AuditLogger(db, redactor)
    return OrderStore(db, cfg, redactor, audit), audit


def walk(store: OrderStore, order_id: str, *stages: Stage) -> None:
    for stage in stages:
        store.transition(order_id, stage, actor=ACTOR)


def files_spec(files: dict[str, bytes]) -> list[dict[str, Any]]:
    return [
        {"rel": rel, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for rel, data in sorted(files.items())
    ]


def ingest_order(
    store: OrderStore,
    work_root: Path,
    version: str,
    files: dict[str, bytes],
    *,
    layer: str = LAYER,
) -> str:
    """An order in INGEST with a packaged tree under work_root/pkg_<id>/."""
    order = store.create_order(version_name=version, actor=ACTOR)
    rel_dir = f"pkg_{order.id}"
    pkg_dir = work_root / rel_dir
    for rel, data in files.items():
        dest = pkg_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    spec = files_spec(files)
    plan = {
        "batch": "B44",
        "package": {
            "order_rel_dir": rel_dir,
            "target_path": f"{layer}/{version}",
            "layer_path": layer,
            "folder": version,
            "files": spec,
            "manifest_sha256": compute_manifest_sha256(
                {f["rel"]: f["sha256"] for f in spec}
            ),
        },
    }
    store.update_plan(order.id, plan=plan, actor=ACTOR)
    walk(
        store,
        order.id,
        Stage.COLLECT_PLAN,
        Stage.CHECK_MATERIALS,
        Stage.BUILD,
        Stage.PACKAGE,
        Stage.INGEST,
    )
    return order.id


class CountingRelay(VersionRelayClient):
    """Real client + call counters (PUT / claim / seal-publish evidence)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.put_calls = 0
        self.claim_calls = 0
        self.seal_calls: list[dict[str, Any]] = []

    def upload_file_resumable(self, **kwargs: Any) -> int:
        self.put_calls += 1
        return super().upload_file_resumable(**kwargs)

    def claim_ingest_file(self, **kwargs: Any) -> dict[str, Any]:
        self.claim_calls += 1
        return super().claim_ingest_file(**kwargs)

    def seal(self, **kwargs: Any) -> dict[str, Any]:
        self.seal_calls.append(dict(kwargs))
        return super().seal(**kwargs)
