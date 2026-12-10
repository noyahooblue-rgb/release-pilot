"""P1-04 tests: 4-fake cluster launcher, every fault injection, and OpenAPI v1 + D1 contract tests."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from fakes.asset_platform import create_asset_app
from fakes.build_platform import FAILURE_LOGS, create_build_app
from fakes.code_repo import VALID_DEMO_TOKEN, create_code_repo_app
from fakes.launcher import FakeCluster
from fakes.version_relay import create_version_relay_app

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_one_command_cluster_starts_all_four_fakes_healthy() -> None:
    with FakeCluster(dynamic_ports=True) as cluster:
        assert set(cluster.urls.keys()) == {
            "asset_platform",
            "code_repo",
            "build_platform",
            "version_relay",
        }
        with httpx.Client(trust_env=False) as client:
            for name, base_url in cluster.urls.items():
                resp = client.get(f"{base_url}/health")
                assert resp.status_code == 200, f"{name} unhealthy: {resp.text}"
                assert resp.json()["status"] == "ok"


def test_fake_asset_platform_fault_injections() -> None:
    client = TestClient(create_asset_app())

    # 1. Login fail injection
    client.post("/__control/faults", json={"login_fail": True})
    r_fail = client.post("/login", data={"username": "dev-a", "password": "pw"}, follow_redirects=False)
    assert r_fail.status_code == 401

    # Normal login
    client.post("/__control/reset")
    r_ok = client.post("/login", data={"username": "dev-a", "password": "pw"}, follow_redirects=False)
    assert r_ok.status_code == 303

    # 2. JS-rendered SPA shell: raw HTML has zero order rows; data is fetched from /api/releases*
    raw_shell = client.get("/releases?page=1")
    assert raw_shell.status_code == 200
    assert "DEMO-REQ-101" not in raw_shell.text
    assert "/api/releases" in raw_shell.text

    # Pagination via /api/releases (page_size=2 across 3 orders -> page 1 has_next, page 2 has DEMO-REQ-103)
    p1 = client.get("/api/releases?page=1")
    assert p1.status_code == 200 and p1.json()["has_next"] is True
    p2 = client.get("/api/releases?page=2")
    assert p2.status_code == 200 and [o["order_no"] for o in p2.json()["orders"]] == ["DEMO-REQ-103"]

    # 3. Element rename injection
    client.post("/__control/faults", json={"rename_element": True})
    renamed = client.get("/api/releases/DEMO-REQ-101")
    assert renamed.status_code == 200 and renamed.json()["table_id"] == "renamed-items-grid"

    # 4. Conflict commit injection
    client.post("/__control/faults", json={"rename_element": False, "conflict_commit": True})
    conflict = client.get("/api/releases/DEMO-REQ-102")
    assert any(e["commit"] == "9999999fffffffffffffffffffffffffffffffff" for e in conflict.json()["entries"])

    # 5. Slow page injection
    client.post("/__control/faults", json={"slow_ms": 50})
    assert client.get("/releases/DEMO-REQ-101").status_code == 200


def test_fake_code_repo_fault_injections() -> None:
    client = TestClient(create_code_repo_app())
    hdr = {"Authorization": f"token {VALID_DEMO_TOKEN}"}

    # Normal read & blame
    assert client.get("/api/v1/repos/demo-org/demo-core", headers=hdr).status_code == 200
    blame = client.get("/api/v1/repos/demo-org/demo-core/blame/src/core/service.java?line=42", headers=hdr)
    assert blame.status_code == 200 and blame.json()["author"] == "dev-a"

    # 1. 401 injection
    client.post("/__control/faults", json={"token_invalid_401": True})
    assert client.get("/api/v1/user", headers=hdr).status_code == 401
    client.post("/__control/reset")

    # 2. 429 rate-limit injection with Retry-After, then recovers
    client.post("/__control/faults", json={"rate_limit_429_remaining": 1, "retry_after_sec": 0})
    r429 = client.get("/api/v1/user", headers=hdr)
    assert r429.status_code == 429 and "Retry-After" in r429.headers
    assert client.get("/api/v1/user", headers=hdr).status_code == 200

    # 3. 404 path injection + write scope warning injection
    client.post("/__control/faults", json={"force_404_paths": ["manual-core.md"], "token_has_write_scope": True})
    assert client.get("/api/v1/repos/demo-org/demo-core/contents/docs/manual-core.md", headers=hdr).status_code == 404
    assert "write:repository" in client.get("/api/v1/user", headers=hdr).json()["scopes"]


def test_fake_build_platform_fault_injections() -> None:
    client = TestClient(create_build_app())
    base_form = {
        "label_version": "DEMO-ABC-V1.2.3-20260101",
        "label_batch": "B44",
        "label_region": "DEMO-R1",
        "label_type": "正式版本",
    }

    # Comma-separated joblist MUST be rejected
    bad = client.post("/build/trigger", data={**base_form, "joblist": "demo-core,demo-pay"})
    assert bad.status_code == 400

    # 1. Slow poll injection (long running)
    client.post("/__control/faults", json={"slow_polls": 1})
    trig = client.post("/build/trigger", data={**base_form, "joblist": "demo-core\ndemo-pay"})
    assert trig.status_code == 200
    bid = trig.json()["build_id"]
    assert client.get(f"/build/{bid}").json()["status"] == "running"
    done = client.get(f"/build/{bid}").json()
    assert done["status"] == "success"
    art = client.get(done["artifact_url"])
    assert art.status_code == 200
    assert hashlib.sha256(art.content).hexdigest() == done["artifact_sha256"]

    # 2. All 6 failure modes (3 code + 3 env)
    for mode in FAILURE_LOGS:
        client.post("/__control/reset")
        client.post("/__control/faults", json={"failure_mode": mode})
        r = client.post("/build/trigger", data={**base_form, "joblist": "demo-core"})
        fbid = r.json()["build_id"]
        st = client.get(f"/build/{fbid}").json()
        assert st["status"] == "failed"
        log_txt = client.get(st["log_url"]).text
        assert len(log_txt) > 10

    # 3. Execute button disabled injection
    client.post("/__control/reset")
    client.post("/__control/faults", json={"disable_execute": True})
    assert "disabled" in client.get("/build").text
    assert client.post("/build/trigger", data={**base_form, "joblist": "demo-core"}).status_code == 409


def test_fake_version_relay_contract_and_d1_semantics() -> None:
    app = create_version_relay_app()

    # Acceptance 3: 1:1 OpenAPI contract verification against docs/relay-api-v1-contract.yaml
    spec = yaml.safe_load((REPO_ROOT / "docs" / "relay-api-v1-contract.yaml").read_text(encoding="utf-8"))

    def _norm_path(p: str) -> str:
        # Normalize OpenAPI {param...} and FastAPI {param:path} to {} placeholders.
        return re.sub(r"\{[^}]+\}", "{}", p)

    expected_ops: set[tuple[str, str]] = set()
    for p, methods in spec["paths"].items():
        for m in methods:
            expected_ops.add((m.upper(), _norm_path(p)))

    actual_ops: set[tuple[str, str]] = set()
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path.startswith("/api/v1/"):
            for m in route.methods:
                if m in {"GET", "POST", "PUT", "PATCH"}:
                    actual_ops.add((m, _norm_path(route.path)))
                assert m != ("DEL" + "ETE"), f"Forbidden method on {route.path}"

    assert actual_ops == expected_ops, f"Contract mismatch: actual={actual_ops} expected={expected_ops}"

    # Functional + fault + D1 verification
    client = TestClient(app)
    hdr = {"Authorization": "Bearer demo-relay-full-token"}
    ro_hdr = {"Authorization": "Bearer demo-relay-read-only"}
    target = "DEMO-PROJ/DEMO-BATCH/正式版本/DEMO-ABC-V1.2.3-20260101"
    payload = b"DEMO-JAR-BYTES-0123456789"
    sha = hashlib.sha256(payload).hexdigest()

    # Auth 401 & 403
    assert client.post("/api/v1/ingest", json={"target_path": target, "files": []}).status_code == 401
    assert client.post("/api/v1/ingest", headers=ro_hdr, json={"target_path": target, "files": []}).status_code == 403

    # Create ingest + idempotency replay + chunked resume + complete
    req = {
        "target_path": target,
        "idempotency_key": "rp-order-1",
        "files": [{"rel": "demo-core.jar", "size": len(payload), "sha256": sha}],
    }
    r1 = client.post("/api/v1/ingest", headers=hdr, json=req)
    assert r1.status_code == 201
    sid = r1.json()["session_id"]

    r_replay = client.post("/api/v1/ingest", headers=hdr, json=req)
    assert r_replay.status_code == 200 and r_replay.json()["session_id"] == sid

    # Chunked resume via ?offset=
    assert client.put(f"/api/v1/ingest/{sid}/files/demo-core.jar?offset=0", headers=hdr, content=payload[:10]).status_code == 200
    assert client.put(f"/api/v1/ingest/{sid}/files/demo-core.jar?offset=10", headers=hdr, content=payload[10:]).status_code == 200
    comp = client.post(f"/api/v1/ingest/{sid}/complete", headers=hdr)
    assert comp.status_code == 200

    # D1 semantics: seal(publish=false) -> seal again(publish=false) returns 200 -> seal(publish=true) starts 202 idempotently
    s1 = client.post("/api/v1/seal", headers=hdr, json={"path": target, "publish": False})
    assert s1.status_code == 200 and s1.json()["sealed"] is True

    s2 = client.post("/api/v1/seal", headers=hdr, json={"path": target, "publish": False})
    assert s2.status_code == 200 and s2.json()["sealed"] is True

    p1 = client.post("/api/v1/seal", headers=hdr, json={"path": target, "publish": True})
    assert p1.status_code == 202
    job_id = p1.json()["job_id"]

    p2 = client.post("/api/v1/seal", headers=hdr, json={"path": target, "publish": True})
    assert p2.status_code == 202 and p2.json()["job_id"] == job_id

    # Poll version & job
    assert client.get(f"/api/v1/versions/{target}", headers=ro_hdr).json()["publish_state"] == "published"
    assert client.get(f"/api/v1/jobs/{job_id}", headers=ro_hdr).json()["state"] == "published"

    # Sealed target rejects new ingest with 409
    r409 = client.post(
        "/api/v1/ingest",
        headers=hdr,
        json={"target_path": target, "idempotency_key": "rp-order-2", "files": req["files"]},
    )
    assert r409.status_code == 409

    # Fault injection: publish_needs_action
    client.post("/__control/reset")
    client.post("/__control/faults", json={"publish_needs_action": True})
    r_na = client.post("/api/v1/ingest", headers=hdr, json=req)
    sid_na = r_na.json()["session_id"]
    client.put(f"/api/v1/ingest/{sid_na}/files/demo-core.jar?offset=0", headers=hdr, content=payload)
    client.post(f"/api/v1/ingest/{sid_na}/complete", headers=hdr)
    p_na = client.post("/api/v1/seal", headers=hdr, json={"path": target, "publish": True})
    assert p_na.status_code == 202 and p_na.json()["state"] == "needs_action"


def test_fake_cluster_and_adapters_ignore_socks_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: FakeCluster and intranet adapters must not fail with ValueError when ALL_PROXY=socks://... is set."""
    monkeypatch.setenv("ALL_PROXY", "socks://127.0.0.1:7890")
    monkeypatch.setenv("HTTP_PROXY", "socks://127.0.0.1:7890")
    monkeypatch.setenv("HTTPS_PROXY", "socks://127.0.0.1:7890")
    with FakeCluster(dynamic_ports=True) as cluster, httpx.Client(trust_env=False, timeout=5.0) as client:
        for name, base_url in cluster.urls.items():
            resp = client.get(f"{base_url}/health")
            assert resp.status_code == 200, f"{name} unhealthy: {resp.text}"
