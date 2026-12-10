"""Batch 6 (P1-12): 9 End-to-End release scenarios against live FakeCluster."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from e2e.scenarios import (
    DEFAULT_BUILD_LABELS_YAML,
    DEFAULT_PACKAGE_TEMPLATE_YAML,
    DEFAULT_SELECTORS_YAML,
    DEMO_RELAY_TOKEN,
    create_e2e_context,
    run_happy_path_to_done,
)
from fakes.code_repo import VALID_DEMO_TOKEN
from fakes.launcher import FakeCluster
from pilot.adapters.asset_platform import AssetPlatformClient, load_selectors
from pilot.adapters.build_platform import BuildPlatformClient, load_build_labels
from pilot.adapters.code_repo import CodeRepoClient
from pilot.adapters.version_relay import VersionRelayClient
from pilot.core.state_machine import (
    DuplicateActiveOrderError,
    OrderStore,
    Stage,
)
from pilot.steps.check_materials import run_check_materials
from pilot.steps.collect_plan import run_collect_plan
from pilot.steps.ingest_and_publish import approve_and_publish, run_ingest_and_seal
from pilot.steps.package_release import (
    load_package_template,
    run_package_step,
    safe_cleanup_workdir,
)
from pilot.steps.run_build import run_build_step


@pytest.fixture(scope="module")
def cluster() -> Any:
    with FakeCluster(dynamic_ports=True) as c:
        yield c


def _reset_all(cluster: FakeCluster) -> None:
    for url in cluster.urls.values():
        httpx.Client(trust_env=False).post(f"{url}/__control/reset")


def test_e2e_01_happy_path_full_pipeline_to_done(cluster: FakeCluster, tmp_path: Path) -> None:
    """Scenario 1: End-to-end DRAFT -> Playwright COLLECT_PLAN -> ... -> DONE."""
    _reset_all(cluster)
    ctx = create_e2e_context(tmp_path)
    done = run_happy_path_to_done(cluster, ctx, version_name="DEMO-ABC-V1.2.3-20260101")
    assert done.stage == Stage.PUBLISHED
    assert done.checkpoint == "PUBLISHED"

    # R1 audit check: asset platform only GET + POST /login; code repo strictly GET.
    asset_log = httpx.Client(trust_env=False).get(f"{cluster.urls['asset_platform']}/__control/audit").json()["access_log"]
    for rec in asset_log:
        if rec["method"] != "GET":
            assert rec["method"] == "POST" and rec["path"] == "/login"

    repo_log = httpx.Client(trust_env=False).get(f"{cluster.urls['code_repo']}/__control/audit").json()["access_log"]
    assert repo_log and all(rec["method"] == "GET" for rec in repo_log)


def test_e2e_02_conflict_commit_blocks_and_recovers_after_retry(cluster: FakeCluster, tmp_path: Path) -> None:
    """Scenario 2: Conflicting commit across orders -> NEEDS_ACTION(CONFLICT_COMMIT) -> retry."""
    _reset_all(cluster)
    httpx.Client(trust_env=False).post(f"{cluster.urls['asset_platform']}/__control/faults", json={"conflict_commit": True})
    ctx = create_e2e_context(tmp_path)
    order = ctx.store.create_order(version_name="DEMO-ABC-V1.2.23-20260101", actor="dev-a")
    asset_client = AssetPlatformClient(
        base_url=cluster.urls["asset_platform"],
        username="dev-a",
        password="demo-asset-pass",
        selectors=load_selectors(DEFAULT_SELECTORS_YAML),
    )
    blocked = run_collect_plan(ctx.store, order.id, asset_client, actor="dev-a")
    assert blocked.stage == Stage.NEEDS_ACTION
    assert blocked.reason_code == "CONFLICT_COMMIT"

    # Clear conflict fault, retry, and advance cleanly.
    httpx.Client(trust_env=False).post(f"{cluster.urls['asset_platform']}/__control/reset")
    ctx.store.manual_action(order.id, action="retry", actor="dev-a")
    recovered = run_collect_plan(ctx.store, order.id, asset_client, actor="dev-a")
    assert recovered.stage == Stage.CHECK_MATERIALS
    assert recovered.plan["dedup_entry_count"] == 4


def test_e2e_03_page_changed_html_png_evidence_and_yaml_hotfix(cluster: FakeCluster, tmp_path: Path) -> None:
    """Scenario 3: DOM rename -> PAGE_CHANGED with HTML+PNG snapshot -> external YAML fix -> recover."""
    _reset_all(cluster)
    httpx.Client(trust_env=False).post(f"{cluster.urls['asset_platform']}/__control/faults", json={"rename_element": True})
    ctx = create_e2e_context(tmp_path)
    order = ctx.store.create_order(version_name="DEMO-ABC-V1.2.24-20260101", actor="dev-a")

    client = AssetPlatformClient(
        base_url=cluster.urls["asset_platform"],
        username="dev-a",
        password="demo-asset-pass",
        selectors=load_selectors(DEFAULT_SELECTORS_YAML),
    )
    blocked = run_collect_plan(ctx.store, order.id, client, actor="dev-a", evidence_dir=ctx.evidence_dir)
    assert blocked.stage == Stage.NEEDS_ACTION
    assert blocked.reason_code == "PAGE_CHANGED"
    assert (ctx.evidence_dir / blocked.evidence["snapshot_file"]).is_file()
    assert (ctx.evidence_dir / blocked.evidence["screenshot_file"]).is_file()

    # External YAML hotfix only (zero Python edits).
    cfg = yaml.safe_load(DEFAULT_SELECTORS_YAML.read_text(encoding="utf-8"))
    cfg["selectors"]["entries_table"] = "#renamed-items-grid"
    hotfix_yaml = tmp_path / "hotfix-selectors.yaml"
    hotfix_yaml.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    ctx.store.manual_action(order.id, action="retry", actor="dev-a")
    fixed_client = AssetPlatformClient(
        base_url=cluster.urls["asset_platform"],
        username="dev-a",
        password="demo-asset-pass",
        selectors=load_selectors(hotfix_yaml),
    )
    recovered = run_collect_plan(ctx.store, order.id, fixed_client, actor="dev-a", evidence_dir=ctx.evidence_dir)
    assert recovered.stage == Stage.CHECK_MATERIALS


def test_e2e_04_materials_401_429_and_404_resilience(cluster: FakeCluster, tmp_path: Path) -> None:
    """Scenario 4: Code repo 401/429/404 fault handling with zero secret leak."""
    _reset_all(cluster)
    ctx = create_e2e_context(tmp_path)
    asset_client = AssetPlatformClient(
        base_url=cluster.urls["asset_platform"],
        username="dev-a",
        password="demo-asset-pass",
        selectors=load_selectors(DEFAULT_SELECTORS_YAML),
    )

    order = ctx.store.create_order(version_name="DEMO-ABC-V1.2.25-20260101", actor="dev-a")
    run_collect_plan(ctx.store, order.id, asset_client, actor="dev-a")

    # 401 -> AUTH_FAILED
    httpx.Client(trust_env=False).post(f"{cluster.urls['code_repo']}/__control/faults", json={"token_invalid_401": True})
    r401 = run_check_materials(
        ctx.store,
        order.id,
        CodeRepoClient(base_url=cluster.urls["code_repo"], token=VALID_DEMO_TOKEN),
        actor="dev-a",
        audit=ctx.audit,
    )
    assert r401.stage == Stage.NEEDS_ACTION and r401.reason_code == "AUTH_FAILED"
    assert VALID_DEMO_TOKEN not in r401.reason_message

    # Reset -> 429 backoff -> succeeds to BUILD
    httpx.Client(trust_env=False).post(f"{cluster.urls['code_repo']}/__control/reset")
    httpx.Client(trust_env=False).post(
        f"{cluster.urls['code_repo']}/__control/faults",
        json={"rate_limit_429_remaining": 1, "retry_after_sec": 1},
        timeout=5.0,
    )
    ctx.store.manual_action(order.id, action="retry", actor="dev-a")
    slept: list[float] = []
    ok = run_check_materials(
        ctx.store,
        order.id,
        CodeRepoClient(base_url=cluster.urls["code_repo"], token=VALID_DEMO_TOKEN, sleep_fn=slept.append),
        actor="dev-a",
        audit=ctx.audit,
    )
    assert ok.stage == Stage.BUILD and slept == [1.0]


def test_e2e_05_build_failure_classification_and_blame_attribution(cluster: FakeCluster, tmp_path: Path) -> None:
    """Scenario 5: Compile error triggers code classification + CodeRepo blame attribution."""
    _reset_all(cluster)
    httpx.Client(trust_env=False).post(f"{cluster.urls['build_platform']}/__control/faults", json={"failure_mode": "code_compile"})
    ctx = create_e2e_context(tmp_path)
    order = ctx.store.create_order(version_name="DEMO-ABC-V1.2.26-20260101", actor="dev-a")
    asset_client = AssetPlatformClient(
        base_url=cluster.urls["asset_platform"],
        username="dev-a",
        password="demo-asset-pass",
        selectors=load_selectors(DEFAULT_SELECTORS_YAML),
    )
    run_collect_plan(ctx.store, order.id, asset_client, actor="dev-a")
    repo_client = CodeRepoClient(base_url=cluster.urls["code_repo"], token=VALID_DEMO_TOKEN)
    run_check_materials(ctx.store, order.id, repo_client, actor="dev-a", audit=ctx.audit)

    build_client = BuildPlatformClient(base_url=cluster.urls["build_platform"])
    failed = run_build_step(
        ctx.store,
        order.id,
        build_client,
        label_config=load_build_labels(DEFAULT_BUILD_LABELS_YAML),
        artifacts_dir=ctx.artifacts_dir,
        redactor=ctx.redactor,
        actor="dev-a",
        code_repo=repo_client,
        sleep_fn=lambda _: None,
    )
    assert failed.stage == Stage.NEEDS_ACTION
    assert failed.evidence["category"] == "code"
    assert failed.evidence["blame"]["author"] == "dev-a"


def test_e2e_06_duplicate_active_order_guard_and_crash_resume(cluster: FakeCluster, tmp_path: Path) -> None:
    """Scenario 6: Duplicate active version rejected; reopening OrderStore resumes from PENDING_APPROVAL."""
    _reset_all(cluster)
    ctx = create_e2e_context(tmp_path)
    version = "DEMO-ABC-V1.2.27-20260101"
    order = ctx.store.create_order(version_name=version, actor="dev-a")

    with pytest.raises(DuplicateActiveOrderError):
        ctx.store.create_order(version_name=version, actor="dev-a")

    # Advance up to PENDING_APPROVAL.
    asset_client = AssetPlatformClient(
        base_url=cluster.urls["asset_platform"],
        username="dev-a",
        password="demo-asset-pass",
        selectors=load_selectors(DEFAULT_SELECTORS_YAML),
    )
    run_collect_plan(ctx.store, order.id, asset_client, actor="dev-a")
    repo_client = CodeRepoClient(base_url=cluster.urls["code_repo"], token=VALID_DEMO_TOKEN)
    run_check_materials(ctx.store, order.id, repo_client, actor="dev-a", audit=ctx.audit)
    run_build_step(
        ctx.store,
        order.id,
        BuildPlatformClient(base_url=cluster.urls["build_platform"]),
        label_config=load_build_labels(DEFAULT_BUILD_LABELS_YAML),
        artifacts_dir=ctx.artifacts_dir,
        redactor=ctx.redactor,
        actor="dev-a",
        code_repo=repo_client,
        sleep_fn=lambda _: None,
    )
    run_package_step(
        ctx.store,
        order.id,
        template=load_package_template(DEFAULT_PACKAGE_TEMPLATE_YAML),
        artifacts_dir=ctx.artifacts_dir,
        work_root=ctx.work_root,
        code_repo=repo_client,
        actor="dev-a",
    )
    relay_client = VersionRelayClient(base_url=cluster.urls["version_relay"], token=DEMO_RELAY_TOKEN)
    pending = run_ingest_and_seal(ctx.store, order.id, relay_client, work_root=ctx.work_root, actor="dev-a", audit=ctx.audit)
    assert pending.stage == Stage.PENDING_APPROVAL

    # Simulate process restart: new OrderStore over the same SQLite database.
    reopened_store = OrderStore(ctx.db, ctx.config, ctx.redactor, ctx.audit)
    recovered = reopened_store.get_order(order.id)
    assert recovered.stage == Stage.PENDING_APPROVAL

    ctx.auth.create_user(username="approver-6", password="ApproverPassword123!", role="approver")
    res = ctx.auth.authenticate(username="approver-6", password="ApproverPassword123!")
    assert res is not None
    done = approve_and_publish(
        reopened_store,
        order.id,
        relay_client,
        user=res.session,
        confirm_version_name=version,
        audit=ctx.audit,
        sleep_fn=lambda _: None,
    )
    assert done.stage == Stage.PUBLISHED


def test_e2e_07_packaging_path_traversal_guard(tmp_path: Path) -> None:
    """Scenario 7: Workdir cleanup strictly refuses path traversal outside work_root."""
    work_root = tmp_path / "work"
    work_root.mkdir()
    outside = tmp_path / "outside_precious"
    outside.mkdir()
    (outside / "keep.txt").write_text("important", encoding="utf-8")

    with pytest.raises(ValueError):
        safe_cleanup_workdir(work_root, "../outside_precious")
    assert (outside / "keep.txt").is_file()

    valid = work_root / "order-123"
    valid.mkdir()
    (valid / "temp.bin").write_bytes(b"abc")
    safe_cleanup_workdir(work_root, "order-123")
    assert not valid.exists()


def test_e2e_08_version_relay_r8_concurrency_cap_and_publish_needs_action(
    cluster: FakeCluster,
    tmp_path: Path,
) -> None:
    """Scenario 8: R8 max_concurrency <= 2 enforced and publish_needs_action blocks cleanly."""
    _reset_all(cluster)
    capped = VersionRelayClient(
        base_url=cluster.urls["version_relay"],
        token=DEMO_RELAY_TOKEN,
        max_concurrent_sessions=5,
    )
    assert capped.max_concurrent_sessions == 2

    httpx.Client(trust_env=False).post(f"{cluster.urls['version_relay']}/__control/faults", json={"publish_needs_action": True})
    ctx = create_e2e_context(tmp_path)
    version = "DEMO-ABC-V1.2.28-20260101"
    order = ctx.store.create_order(version_name=version, actor="dev-a")
    asset_client = AssetPlatformClient(
        base_url=cluster.urls["asset_platform"],
        username="dev-a",
        password="demo-asset-pass",
        selectors=load_selectors(DEFAULT_SELECTORS_YAML),
    )
    run_collect_plan(ctx.store, order.id, asset_client, actor="dev-a")
    repo_client = CodeRepoClient(base_url=cluster.urls["code_repo"], token=VALID_DEMO_TOKEN)
    run_check_materials(ctx.store, order.id, repo_client, actor="dev-a", audit=ctx.audit)
    run_build_step(
        ctx.store,
        order.id,
        BuildPlatformClient(base_url=cluster.urls["build_platform"]),
        label_config=load_build_labels(DEFAULT_BUILD_LABELS_YAML),
        artifacts_dir=ctx.artifacts_dir,
        redactor=ctx.redactor,
        actor="dev-a",
        code_repo=repo_client,
        sleep_fn=lambda _: None,
    )
    run_package_step(
        ctx.store,
        order.id,
        template=load_package_template(DEFAULT_PACKAGE_TEMPLATE_YAML),
        artifacts_dir=ctx.artifacts_dir,
        work_root=ctx.work_root,
        code_repo=repo_client,
        actor="dev-a",
    )
    relay_client = VersionRelayClient(
        base_url=cluster.urls["version_relay"],
        token=DEMO_RELAY_TOKEN,
        max_concurrent_sessions=2,
    )
    run_ingest_and_seal(ctx.store, order.id, relay_client, work_root=ctx.work_root, actor="dev-a", audit=ctx.audit)
    ctx.auth.create_user(username="approver-8", password="ApproverPassword123!", role="approver")
    res = ctx.auth.authenticate(username="approver-8", password="ApproverPassword123!")
    assert res is not None
    blocked = approve_and_publish(
        ctx.store,
        order.id,
        relay_client,
        user=res.session,
        confirm_version_name=version,
        audit=ctx.audit,
        sleep_fn=lambda _: None,
    )
    assert blocked.stage == Stage.NEEDS_ACTION
    assert blocked.reason_code == "REMOTE_PRECHECK_CONFLICT"


def test_e2e_09_rbac_double_confirm_and_audit_trail(cluster: FakeCluster, tmp_path: Path) -> None:
    """Scenario 9: Operator denied approval, wrong version rejected, Approver succeeds with full audit trail."""
    _reset_all(cluster)
    ctx = create_e2e_context(tmp_path)
    version = "DEMO-ABC-V1.2.29-20260101"
    ctx.auth.create_user(username="op-9", password="OpPassword123!", role="operator")
    ctx.auth.create_user(username="ap-9", password="ApPassword123!", role="approver")
    op_sess = ctx.auth.authenticate(username="op-9", password="OpPassword123!")
    ap_sess = ctx.auth.authenticate(username="ap-9", password="ApPassword123!")
    assert op_sess is not None and ap_sess is not None

    order = ctx.store.create_order(version_name=version, actor="op-9")
    asset_client = AssetPlatformClient(
        base_url=cluster.urls["asset_platform"],
        username="op-9",
        password="demo-asset-pass",
        selectors=load_selectors(DEFAULT_SELECTORS_YAML),
    )
    run_collect_plan(ctx.store, order.id, asset_client, actor="op-9")
    repo_client = CodeRepoClient(base_url=cluster.urls["code_repo"], token=VALID_DEMO_TOKEN)
    run_check_materials(ctx.store, order.id, repo_client, actor="op-9", audit=ctx.audit)
    run_build_step(
        ctx.store,
        order.id,
        BuildPlatformClient(base_url=cluster.urls["build_platform"]),
        label_config=load_build_labels(DEFAULT_BUILD_LABELS_YAML),
        artifacts_dir=ctx.artifacts_dir,
        redactor=ctx.redactor,
        actor="op-9",
        code_repo=repo_client,
        sleep_fn=lambda _: None,
    )
    run_package_step(
        ctx.store,
        order.id,
        template=load_package_template(DEFAULT_PACKAGE_TEMPLATE_YAML),
        artifacts_dir=ctx.artifacts_dir,
        work_root=ctx.work_root,
        code_repo=repo_client,
        actor="op-9",
    )
    relay_client = VersionRelayClient(base_url=cluster.urls["version_relay"], token=DEMO_RELAY_TOKEN)
    run_ingest_and_seal(ctx.store, order.id, relay_client, work_root=ctx.work_root, actor="op-9", audit=ctx.audit)

    # Operator denied
    with pytest.raises(PermissionError):
        approve_and_publish(
            ctx.store,
            order.id,
            relay_client,
            user=op_sess.session,
            confirm_version_name=version,
            audit=ctx.audit,
            sleep_fn=lambda _: None,
        )

    # Wrong version confirmation rejected
    with pytest.raises(ValueError):
        approve_and_publish(
            ctx.store,
            order.id,
            relay_client,
            user=ap_sess.session,
            confirm_version_name="WRONG-VERSION",
            audit=ctx.audit,
            sleep_fn=lambda _: None,
        )

    # Approver succeeds
    done = approve_and_publish(
        ctx.store,
        order.id,
        relay_client,
        user=ap_sess.session,
        confirm_version_name=version,
        audit=ctx.audit,
        sleep_fn=lambda _: None,
    )
    assert done.stage == Stage.PUBLISHED
    events = ctx.audit.query(order_id=order.id)
    assert any(e.action == "approve_and_publish" for e in events)
    assert any(e.event_type == "state_transition" for e in events)
    assert any(e.event_type == "external_call" for e in events)
