"""Stage -> step wiring for the executor, and startup resume (RB3, D-RP1).

Every client is built from the CredentialProvider at the moment a step runs; endpoints come
from the stored credential (``endpoint``), site YAML from ``site_config_dir`` (falling back to
the fictional demo files in config/). The VersionRelay client is one per process so that the
R8 cap (two ingest sessions, two connections) holds across all orders.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from pilot.adapters.asset_platform import AssetPlatformClient, load_selectors
from pilot.adapters.build_platform import BuildPlatformClient, load_build_labels
from pilot.adapters.code_repo import CodeRepoClient
from pilot.adapters.version_relay import VersionRelayClient
from pilot.core.audit import AuditLogger
from pilot.core.config import PilotConfig
from pilot.core.credential_provider import CredentialProvider, CredentialUnavailableError
from pilot.core.human_steps import MANUAL_STEP
from pilot.core.judge import JudgeService
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import Order, OrderStore, Stage
from pilot.steps.check_materials import run_check_materials
from pilot.steps.collect_plan import run_collect_plan
from pilot.steps.ingest_and_publish import run_ingest_and_seal, run_publish_step
from pilot.steps.manual_results import ManualResults
from pilot.steps.package_release import PackageTemplate, load_package_template, run_package_step
from pilot.steps.run_build import run_build_step

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_CONFIG = REPO_ROOT / "config"


class PipelineRunner:
    """Implements executor.StepRunner and state_machine.ResumeHandler."""

    def __init__(
        self,
        *,
        config: PilotConfig,
        store: OrderStore,
        credentials: CredentialProvider,
        redactor: SecretRedactor,
        audit: AuditLogger,
        judge: JudgeService | None = None,
    ) -> None:
        self._cfg = config
        self._store = store
        self._creds = credentials
        self._redactor = redactor
        self._audit = audit
        self._judge = judge
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._relay: VersionRelayClient | None = None
        self._relay_endpoint = ""
        self._step_local = threading.local()
        self._retired_relays: list[VersionRelayClient] = []
        # R8: one ingest-session cap for the whole process, kept across client rebuilds.
        self._relay_semaphore = threading.BoundedSemaphore(
            max(1, min(int(self._cfg.max_relay_ingest_concurrency), 2))
        )
        self._build: BuildPlatformClient | None = None
        self.manual = ManualResults(
            store,
            inbox_root=config.work_dir / "inbox",
            artifacts_dir=config.work_dir / "artifacts",
            template=self.package_template,
            relay=self.relay_client,
        )

    def package_template(self) -> PackageTemplate:
        return load_package_template(
            self._cfg.site_file("package-template.yaml", DEMO_CONFIG / "demo-package-template.yaml")
        )

    # ---- clients --------------------------------------------------------------------

    def _endpoint(self, system: str) -> str:
        cred = self._creds.get(system)
        if not cred.endpoint.strip():
            raise CredentialUnavailableError(system, f"{system} 的凭据没有填写服务地址（endpoint）")
        return cred.endpoint.strip()

    def build_client(self) -> BuildPlatformClient:
        with self._lock:
            if self._build is None:
                self._build = BuildPlatformClient(credentials=self._creds)
            return self._build

    def relay_client(self) -> VersionRelayClient:
        """Process-wide relay client; rebuilt when the address on the settings page changes.

        The token is read per request by the client itself. The address is fixed per client
        (its connection pool is bound to it), so a changed address gets a new client. The R8
        session semaphore is shared across rebuilds; a replaced client is closed at shutdown,
        not while another step may still be using it.
        """
        endpoint = self._endpoint("version_relay")
        with self._lock:
            if self._relay is None or self._relay_endpoint != endpoint:
                if self._relay is not None:
                    self._retired_relays.append(self._relay)
                self._relay = VersionRelayClient(
                    base_url=endpoint,
                    credentials=self._creds,
                    max_concurrent_sessions=self._cfg.max_relay_ingest_concurrency,
                    session_semaphore=self._relay_semaphore,
                )
                self._relay_endpoint = endpoint
            return self._relay

    def code_repo_client(self) -> CodeRepoClient:
        """A fresh client (fresh token) per step; run() closes it when the step ends."""
        cred = self._creds.get("code_repo")
        client = CodeRepoClient(base_url=self._endpoint("code_repo"), token=cred.secret)
        opened = getattr(self._step_local, "opened", None)
        if opened is not None:
            opened.append(client)
        return client

    def asset_client(self) -> AssetPlatformClient:
        cred = self._creds.get("asset_platform")
        return AssetPlatformClient(
            base_url=self._endpoint("asset_platform"),
            username=cred.username,
            password=cred.secret,
            selectors=load_selectors(
                self._cfg.site_file("selectors.yaml", DEMO_CONFIG / "demo-selectors.yaml")
            ),
        )

    def stop(self) -> None:
        """The service is about to stop: begin no push any more, and do not wait for one."""
        self._stopping.set()

    def _pause(self, seconds: float) -> None:
        self._stopping.wait(seconds)

    def close(self) -> None:
        with self._lock:
            relay, build = self._relay, self._build
            retired, self._retired_relays = self._retired_relays, []
            self._relay = self._build = None
        for old in retired:
            old.close()
        if relay is not None:
            relay.close()
        if build is not None:
            build.close()

    # ---- StepRunner -----------------------------------------------------------------

    def run(self, order: Order, actor: str) -> Order:
        opened: list[CodeRepoClient] = []
        self._step_local.opened = opened
        try:
            return self._store.stop_for_person(order) or self._run(order, actor)
        except CredentialUnavailableError as exc:
            return self._store.fail_to_needs_action(
                order.id,
                reason_code="CREDENTIAL_UNAVAILABLE",
                reason_message=str(exc),
                actor="system",
                evidence={"stage": order.stage.value, "system": exc.system},
            )
        finally:
            self._step_local.opened = None
            for client in opened:
                client.close()

    def _run(self, order: Order, actor: str) -> Order:
        cfg = self._cfg
        work = cfg.work_dir
        stage = order.stage
        if stage in (Stage.COLLECT_PLAN, Stage.CHECK_MATERIALS) and self.package_template().documents:
            return self._store.fail_to_needs_action(
                order.id,
                reason_code=MANUAL_STEP,
                reason_message="按汇总单发版时，这一步由人填写",
            )
        if stage == Stage.COLLECT_PLAN:
            targets = order.plan.get("target_orders")
            return run_collect_plan(
                self._store,
                order.id,
                self.asset_client(),
                actor=actor,
                target_orders=[str(t) for t in targets] if isinstance(targets, list) else None,
                evidence_dir=work / "evidence" / order.id,
            )
        if stage == Stage.CHECK_MATERIALS:
            return run_check_materials(
                self._store, order.id, self.code_repo_client(), actor=actor, audit=self._audit
            )
        if stage == Stage.BUILD:
            # The code repository only helps the failure analysis name the change; missing
            # repository credentials must not hide the build platform's own credential state.
            try:
                build_repo: CodeRepoClient | None = self.code_repo_client()
            except CredentialUnavailableError:
                build_repo = None
            return run_build_step(
                self._store,
                order.id,
                self.build_client(),
                label_config=load_build_labels(
                    cfg.site_file("build-labels.yaml", DEMO_CONFIG / "demo-build-labels.yaml")
                ),
                artifacts_dir=work / "artifacts",
                redactor=self._redactor,
                actor=actor,
                code_repo=build_repo,
                judge=self._judge,
                poll_interval_sec=cfg.poll_interval_sec,
                timeout_sec=float(cfg.timeout_for(Stage.BUILD.value)),
            )
        if stage == Stage.PACKAGE:
            # Whoever checked the materials by hand also handed the manuals over.
            by_hand = bool(order.plan.get("material_check", {}).get("filled_by"))
            return run_package_step(
                self._store,
                order.id,
                template=self.package_template(),
                artifacts_dir=work / "artifacts",
                work_root=work / "packages",
                code_repo=None if by_hand else self.code_repo_client(),
                actor=actor,
                relay_project=cfg.relay_project,
            )
        if stage == Stage.INGEST:
            return run_ingest_and_seal(
                self._store,
                order.id,
                self.relay_client(),
                work_root=work / "packages",
                actor=actor,
                audit=self._audit,
                handoff_dir=cfg.relay_handoff_dir,
            )
        if stage == Stage.PUBLISHING:
            approver = str(order.plan.get("approval", {}).get("approved_by", "")).strip()
            if not approver:
                # Only /approve (or approve_and_publish) may lead here; never publish unapproved.
                return self._store.fail_to_needs_action(
                    order.id,
                    reason_code="APPROVAL_MISSING",
                    reason_message="发布中的发版单没有放行记录，已停止，请人工核对",
                    actor="system",
                    evidence={"stage": stage.value},
                )
            return run_publish_step(
                self._store,
                order.id,
                self.relay_client(),
                actor=approver,
                poll_interval_sec=cfg.poll_interval_sec,
                timeout_sec=float(cfg.timeout_for(Stage.PUBLISHING.value)),
                sleep_fn=self._pause,
                stopping=self._stopping.is_set,
            )
        return order

    # ---- ResumeHandler --------------------------------------------------------------

    def resume_order(self, order: Order) -> tuple[Stage, str, dict[str, Any]] | None:
        """Every runnable stage is safe to run again from its persisted checkpoint:

        - COLLECT_PLAN / CHECK_MATERIALS: read-only;
        - BUILD: a stored build id is polled, never triggered again;
        - PACKAGE: the per-order package dir is rebuilt;
        - INGEST: the same idempotency key replays the session; files restart at offset 0;
        - PUBLISHING: a stored job id is polled; without one seal(publish=true) is sent again
          (idempotent on the relay side). It still requires the stored approval record.
        """
        if order.stage not in {
            Stage.COLLECT_PLAN,
            Stage.CHECK_MATERIALS,
            Stage.BUILD,
            Stage.PACKAGE,
            Stage.INGEST,
            Stage.PUBLISHING,
        }:
            return None
        return (
            order.stage,
            f"RESUMED_{(order.checkpoint or order.stage.value).removeprefix('RESUMED_')}",
            {"resumed_from": order.checkpoint, "external_ref_kept": bool(order.external_ref)},
        )
