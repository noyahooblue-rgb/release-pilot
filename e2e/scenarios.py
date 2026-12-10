"""Reusable end-to-end release pipeline runner for Batch 6 (P1-12)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from fakes.code_repo import VALID_DEMO_TOKEN
from fakes.launcher import FakeCluster
from pilot.adapters.asset_platform import AssetPlatformClient, load_selectors
from pilot.adapters.build_platform import BuildPlatformClient, load_build_labels
from pilot.adapters.code_repo import CodeRepoClient
from pilot.adapters.version_relay import VersionRelayClient
from pilot.core.audit import AuditLogger
from pilot.core.auth import AuthManager
from pilot.core.config import PilotConfig
from pilot.core.db import Database
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import Order, OrderStore, Stage
from pilot.steps.check_materials import run_check_materials
from pilot.steps.collect_plan import run_collect_plan
from pilot.steps.ingest_and_publish import approve_and_publish, run_ingest_and_seal
from pilot.steps.package_release import load_package_template, run_package_step
from pilot.steps.run_build import run_build_step

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SELECTORS_YAML = REPO_ROOT / "config" / "demo-selectors.yaml"
DEFAULT_BUILD_LABELS_YAML = REPO_ROOT / "config" / "demo-build-labels.yaml"
DEFAULT_PACKAGE_TEMPLATE_YAML = REPO_ROOT / "config" / "demo-package-template.yaml"
DEMO_RELAY_TOKEN = "demo-relay-full-token"


@dataclass
class E2EContext:
    config: PilotConfig
    redactor: SecretRedactor
    db: Database
    audit: AuditLogger
    auth: AuthManager
    store: OrderStore
    work_root: Path
    artifacts_dir: Path
    evidence_dir: Path


def create_e2e_context(tmp_path: Path) -> E2EContext:
    """Initialize an isolated ReleasePilot SQLite/Audit/Auth/OrderStore context."""
    cfg = PilotConfig(data_dir=tmp_path / "pilot_data")
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    redactor = SecretRedactor()
    redactor.register_server_dir(cfg.data_dir)
    redactor.register_secret(VALID_DEMO_TOKEN)
    redactor.register_secret(DEMO_RELAY_TOKEN)
    redactor.register_secret("demo-asset-pass")
    db = Database(cfg.db_path)
    audit = AuditLogger(db, redactor)
    auth = AuthManager(db, redactor, audit)
    store = OrderStore(db, cfg, redactor, audit)
    return E2EContext(
        config=cfg,
        redactor=redactor,
        db=db,
        audit=audit,
        auth=auth,
        store=store,
        work_root=tmp_path / "work",
        artifacts_dir=tmp_path / "artifacts",
        evidence_dir=tmp_path / "evidence",
    )


def run_happy_path_to_done(
    cluster: FakeCluster,
    ctx: E2EContext,
    *,
    version_name: str = "DEMO-ABC-V1.2.3-20260101",
    operator: str = "dev-a",
    approver: str = "dev-b",
) -> Order:
    """Execute the full ReleasePilot pipeline from DRAFT to DONE against FakeCluster."""
    order = ctx.store.create_order(version_name=version_name, actor=operator)

    asset_client = AssetPlatformClient(
        base_url=cluster.urls["asset_platform"],
        username=operator,
        password="demo-asset-pass",
        selectors=load_selectors(DEFAULT_SELECTORS_YAML),
    )
    order = run_collect_plan(
        ctx.store,
        order.id,
        asset_client,
        actor=operator,
        evidence_dir=ctx.evidence_dir,
    )
    assert order.stage == Stage.CHECK_MATERIALS

    repo_client = CodeRepoClient(
        base_url=cluster.urls["code_repo"],
        token=VALID_DEMO_TOKEN,
    )
    order = run_check_materials(
        ctx.store,
        order.id,
        repo_client,
        actor=operator,
        audit=ctx.audit,
    )
    assert order.stage == Stage.BUILD

    build_client = BuildPlatformClient(base_url=cluster.urls["build_platform"])
    order = run_build_step(
        ctx.store,
        order.id,
        build_client,
        label_config=load_build_labels(DEFAULT_BUILD_LABELS_YAML),
        artifacts_dir=ctx.artifacts_dir,
        redactor=ctx.redactor,
        actor=operator,
        code_repo=repo_client,
        sleep_fn=lambda _: None,
    )
    assert order.stage == Stage.PACKAGE

    order = run_package_step(
        ctx.store,
        order.id,
        template=load_package_template(DEFAULT_PACKAGE_TEMPLATE_YAML),
        artifacts_dir=ctx.artifacts_dir,
        work_root=ctx.work_root,
        code_repo=repo_client,
        actor=operator,
    )
    assert order.stage == Stage.INGEST

    relay_client = VersionRelayClient(
        base_url=cluster.urls["version_relay"],
        token=DEMO_RELAY_TOKEN,
    )
    order = run_ingest_and_seal(
        ctx.store,
        order.id,
        relay_client,
        work_root=ctx.work_root,
        actor=operator,
        audit=ctx.audit,
    )
    assert order.stage == Stage.PENDING_APPROVAL

    ctx.auth.create_user(username=approver, password="ApproverPassword123!", role="approver")
    res = ctx.auth.authenticate(username=approver, password="ApproverPassword123!")
    assert res is not None
    approver_sess = res.session

    order = approve_and_publish(
        ctx.store,
        order.id,
        relay_client,
        user=approver_sess,
        confirm_version_name=version_name,
        audit=ctx.audit,
        sleep_fn=lambda _: None,
    )
    return order
