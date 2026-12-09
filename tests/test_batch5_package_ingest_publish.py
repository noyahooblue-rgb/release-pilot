"""Tests for Batch 5: P1-09 packaging & safe cleanup + P1-10 ingest, seal, and approver-only publish."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from fakes.code_repo import VALID_DEMO_TOKEN
from fakes.launcher import FakeCluster
from pilot.adapters.asset_platform import AssetPlatformClient, load_selectors
from pilot.adapters.build_platform import BuildPlatformClient, load_build_labels
from pilot.adapters.code_repo import CodeRepoClient
from pilot.adapters.version_relay import VersionRelayClient
from pilot.core.audit import AuditLogger
from pilot.core.auth import UserSession
from pilot.core.config import PilotConfig
from pilot.core.db import Database
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import OrderStore, Stage
from pilot.steps.check_materials import run_check_materials
from pilot.steps.collect_plan import run_collect_plan
from pilot.steps.ingest_and_publish import approve_and_publish, run_ingest_and_seal
from pilot.steps.package_release import (
    PathTraversalError,
    load_package_template,
    run_package_step,
    safe_cleanup_workdir,
)
from pilot.steps.run_build import run_build_step

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_SELECTORS_PATH = REPO_ROOT / "config" / "demo-selectors.yaml"
DEMO_LABELS_PATH = REPO_ROOT / "config" / "demo-build-labels.yaml"
DEMO_PKG_TEMPLATE_PATH = REPO_ROOT / "config" / "demo-package-template.yaml"
RELAY_FULL_TOKEN = "demo-relay-full-token"
RELAY_READ_TOKEN = "demo-relay-read-only"


@pytest.fixture(scope="module")
def cluster() -> Any:
    with FakeCluster() as c:
        yield c


def _reset_fakes(cluster: FakeCluster) -> None:
    for name in ("asset_platform", "code_repo", "build_platform", "version_relay"):
        httpx.Client(trust_env=False).post(f"{cluster.urls[name]}/__control/reset")


def _make_store(tmp_path: Path) -> tuple[OrderStore, AuditLogger, SecretRedactor]:
    cfg = PilotConfig(data_dir=tmp_path)
    redactor = SecretRedactor()
    redactor.register_secrets([VALID_DEMO_TOKEN, RELAY_FULL_TOKEN, RELAY_READ_TOKEN])
    redactor.register_server_dir(tmp_path)
    db = Database(cfg.db_path)
    audit = AuditLogger(db, redactor)
    return OrderStore(db, cfg, redactor, audit), audit, redactor


def _advance_to_package(
    cluster: FakeCluster,
    store: OrderStore,
    audit: AuditLogger,
    redactor: SecretRedactor,
    tmp_path: Path,
    version_name: str,
) -> str:
    order = store.create_order(version_name=version_name, actor="demo-op")
    asset_client = AssetPlatformClient(
        base_url=cluster.urls["asset_platform"],
        username="demo-op",
        password="demo-asset-pass",
        selectors=load_selectors(DEMO_SELECTORS_PATH),
    )
    run_collect_plan(store, order.id, asset_client, actor="demo-op")
    repo_client = CodeRepoClient(base_url=cluster.urls["code_repo"], token=VALID_DEMO_TOKEN)
    run_check_materials(store, order.id, repo_client, actor="demo-op", audit=audit)
    build_client = BuildPlatformClient(base_url=cluster.urls["build_platform"])
    run_build_step(
        store,
        order.id,
        build_client,
        label_config=load_build_labels(DEMO_LABELS_PATH),
        artifacts_dir=tmp_path / "artifacts",
        redactor=redactor,
        actor="demo-op",
        sleep_fn=lambda _: None,
    )
    return order.id


def test_p1_09_package_three_dirs_unrecognized_version_and_safe_cleanup(
    cluster: FakeCluster,
    tmp_path: Path,
) -> None:
    _reset_fakes(cluster)
    store, audit, redactor = _make_store(tmp_path)
    work_root = tmp_path / "work"
    repo_client = CodeRepoClient(base_url=cluster.urls["code_repo"], token=VALID_DEMO_TOKEN)
    tpl = load_package_template(DEMO_PKG_TEMPLATE_PATH)

    # Unrecognized version prefix -> non-blocking warning, falls back to DEMO-DEFAULT.
    order_id = _advance_to_package(
        cluster, store, audit, redactor, tmp_path, "CUSTOM-UNLISTED_V99"
    )
    packaged = run_package_step(
        store,
        order_id,
        template=tpl,
        artifacts_dir=tmp_path / "artifacts",
        work_root=work_root,
        code_repo=repo_client,
        actor="demo-op",
    )
    assert packaged.stage == Stage.INGEST
    assert packaged.plan["package"]["bucket"] == "DEMO-DEFAULT"
    assert any(w["code"] == "UNRECOGNIZED_VERSION_PREFIX" for w in packaged.plan["package"]["warnings"])

    pkg_dir = work_root / packaged.plan["package"]["order_rel_dir"]
    assert (pkg_dir / "01_app").is_dir()
    assert (pkg_dir / "02_sql").is_dir()
    assert (pkg_dir / "03_doc").is_dir()
    assert (pkg_dir / "manifest.json").is_file()
    assert len(packaged.plan["package"]["manifest_sha256"]) == 64

    # Safe cleanup rejects ../ traversal and root itself, accepts valid child dir.
    with pytest.raises(PathTraversalError):
        safe_cleanup_workdir(work_root, "../artifacts")
    with pytest.raises(PathTraversalError):
        safe_cleanup_workdir(work_root, "/tmp")
    with pytest.raises(PathTraversalError):
        safe_cleanup_workdir(work_root, ".")
    assert safe_cleanup_workdir(work_root, packaged.plan["package"]["order_rel_dir"]) is True
    assert not pkg_dir.exists()


def test_p1_10_ingest_seal_zero_publish_before_approval_and_rbac_gate(
    cluster: FakeCluster,
    tmp_path: Path,
) -> None:
    _reset_fakes(cluster)
    store, audit, redactor = _make_store(tmp_path)
    work_root = tmp_path / "work"
    repo_client = CodeRepoClient(base_url=cluster.urls["code_repo"], token=VALID_DEMO_TOKEN)
    relay_client = VersionRelayClient(base_url=cluster.urls["version_relay"], token=RELAY_FULL_TOKEN)
    tpl = load_package_template(DEMO_PKG_TEMPLATE_PATH)

    version_name = "DEMO-ABC-V1.2.18-20260101"
    order_id = _advance_to_package(cluster, store, audit, redactor, tmp_path, version_name)
    run_package_step(
        store,
        order_id,
        template=tpl,
        artifacts_dir=tmp_path / "artifacts",
        work_root=work_root,
        code_repo=repo_client,
        actor="demo-op",
    )

    # Use tiny chunk_size=32 to exercise multi-chunk ?offset= resumable upload!
    pending = run_ingest_and_seal(
        store,
        order_id,
        relay_client,
        work_root=work_root,
        actor="demo-op",
        chunk_size=32,
        audit=audit,
    )
    assert pending.stage == Stage.PENDING_APPROVAL
    assert pending.checkpoint == "SEALED_AWAITING_APPROVAL"

    # Verify ZERO publish=True calls in VersionRelay audit log before human approval!
    relay_audit = httpx.Client(trust_env=False).get(f"{cluster.urls['version_relay']}/__control/audit").json()["audit_log"]
    seal_calls = [e for e in relay_audit if e.get("endpoint") == "POST /api/v1/seal"]
    assert len(seal_calls) == 1
    assert seal_calls[0]["publish"] is False

    # Operator role MUST be rejected (403 / PermissionError) with zero relay publish calls.
    op_user = UserSession(username="demo-op", role="operator", expires_at="2099-01-01T00:00:00+00:00")
    with pytest.raises(PermissionError):
        approve_and_publish(
            store,
            order_id,
            relay_client,
            user=op_user,
            confirm_version_name=version_name,
            audit=audit,
            sleep_fn=lambda _: None,
        )

    # Approver with mismatched 2nd-confirm version name MUST be rejected.
    app_user = UserSession(username="demo-approver", role="approver", expires_at="2099-01-01T00:00:00+00:00")
    with pytest.raises(ValueError):
        approve_and_publish(
            store,
            order_id,
            relay_client,
            user=app_user,
            confirm_version_name="WRONG-VERSION",
            audit=audit,
            sleep_fn=lambda _: None,
        )

    # Still zero publish=True calls!
    relay_audit_2 = httpx.Client(trust_env=False).get(f"{cluster.urls['version_relay']}/__control/audit").json()["audit_log"]
    assert all(e.get("publish") is not True for e in relay_audit_2)

    # Approver with exact 2nd confirmation succeeds -> PUBLISHED.
    published = approve_and_publish(
        store,
        order_id,
        relay_client,
        user=app_user,
        confirm_version_name=version_name,
        audit=audit,
        sleep_fn=lambda _: None,
    )
    assert published.stage == Stage.PUBLISHED
    assert published.checkpoint == "PUBLISHED"
    assert published.external_ref.startswith("job-")


def test_p1_10_publish_needs_action_and_401_403_409_error_handling(
    cluster: FakeCluster,
    tmp_path: Path,
) -> None:
    _reset_fakes(cluster)
    store, audit, redactor = _make_store(tmp_path)
    work_root = tmp_path / "work"
    repo_client = CodeRepoClient(base_url=cluster.urls["code_repo"], token=VALID_DEMO_TOKEN)
    tpl = load_package_template(DEMO_PKG_TEMPLATE_PATH)
    app_user = UserSession(username="demo-approver", role="approver", expires_at="2099-01-01T00:00:00+00:00")

    # Case 1: publish_needs_action -> PUBLISHING -> NEEDS_ACTION with remote reason code.
    httpx.Client(trust_env=False).post(
        f"{cluster.urls['version_relay']}/__control/faults",
        json={"publish_needs_action": True},
        timeout=5.0,
    )
    v1 = "DEMO-ABC-V1.2.19-20260101"
    o1 = _advance_to_package(cluster, store, audit, redactor, tmp_path, v1)
    run_package_step(store, o1, template=tpl, artifacts_dir=tmp_path / "artifacts", work_root=work_root, code_repo=repo_client)
    relay_full = VersionRelayClient(base_url=cluster.urls["version_relay"], token=RELAY_FULL_TOKEN)
    run_ingest_and_seal(store, o1, relay_full, work_root=work_root, audit=audit)
    r1 = approve_and_publish(store, o1, relay_full, user=app_user, confirm_version_name=v1, audit=audit, sleep_fn=lambda _: None)
    assert r1.stage == Stage.NEEDS_ACTION
    assert r1.reason_code == "REMOTE_PRECHECK_CONFLICT"

    # Case 2: 409 ALREADY_SEALED during ingest -> NEEDS_ACTION.
    _reset_fakes(cluster)
    httpx.Client(trust_env=False).post(f"{cluster.urls['version_relay']}/__control/faults", json={"force_409_sealed": True})
    o2 = _advance_to_package(cluster, store, audit, redactor, tmp_path, "DEMO-ABC-V1.2.20-20260101")
    run_package_step(store, o2, template=tpl, artifacts_dir=tmp_path / "artifacts", work_root=work_root, code_repo=repo_client)
    r2 = run_ingest_and_seal(store, o2, relay_full, work_root=work_root, audit=audit)
    assert r2.stage == Stage.NEEDS_ACTION
    assert r2.reason_code == "ALREADY_SEALED"

    # Case 3: 403 read-only token on ingest -> NEEDS_ACTION (RELAY_FORBIDDEN).
    _reset_fakes(cluster)
    o3 = _advance_to_package(cluster, store, audit, redactor, tmp_path, "DEMO-ABC-V1.2.21-20260101")
    run_package_step(store, o3, template=tpl, artifacts_dir=tmp_path / "artifacts", work_root=work_root, code_repo=repo_client)
    relay_ro = VersionRelayClient(base_url=cluster.urls["version_relay"], token=RELAY_READ_TOKEN)
    r3 = run_ingest_and_seal(store, o3, relay_ro, work_root=work_root, audit=audit)
    assert r3.stage == Stage.NEEDS_ACTION
    assert r3.reason_code == "RELAY_FORBIDDEN"

    # Case 4: 401 invalid token -> NEEDS_ACTION (RELAY_AUTH_FAILED), zero token leak.
    o4 = _advance_to_package(cluster, store, audit, redactor, tmp_path, "DEMO-ABC-V1.2.22-20260101")
    run_package_step(store, o4, template=tpl, artifacts_dir=tmp_path / "artifacts", work_root=work_root, code_repo=repo_client)
    relay_bad = VersionRelayClient(base_url=cluster.urls["version_relay"], token="bad-token-xyz")
    r4 = run_ingest_and_seal(store, o4, relay_bad, work_root=work_root, audit=audit)
    assert r4.stage == Stage.NEEDS_ACTION
    assert r4.reason_code == "RELAY_AUTH_FAILED"
    assert "bad-token-xyz" not in r4.reason_message


def test_r8_relay_client_concurrency_hard_capped_at_two() -> None:
    client = VersionRelayClient(
        base_url="http://127.0.0.1:18104",
        token=RELAY_FULL_TOKEN,
        max_concurrent_sessions=10,  # Must be hard-capped to 2 (R8).
    )
    assert client.max_concurrent_sessions == 2

    def worker() -> None:
        with client.ingest_slot():
            time.sleep(0.05)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert client.peak_concurrent_sessions <= 2
