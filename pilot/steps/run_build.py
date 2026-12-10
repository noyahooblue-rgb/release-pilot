"""Step P1-07: Trigger or resume build, poll until completion, verify artifact, and classify failures."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from pilot.adapters.build_platform import (
    BuildChecksumError,
    BuildCredentialError,
    BuildDisabledError,
    BuildLabelConfig,
    BuildPlatformClient,
    BuildPlatformError,
)
from pilot.adapters.code_repo import CodeRepoClient
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import Order, OrderStore, Stage
from pilot.steps.failure_analysis import LLMAnalysisConfig, analyze_build_failure


def run_build_step(
    store: OrderStore,
    order_id: str,
    build_client: BuildPlatformClient,
    *,
    label_config: BuildLabelConfig,
    artifacts_dir: Path,
    redactor: SecretRedactor,
    actor: str = "system",
    code_repo: CodeRepoClient | None = None,
    llm_config: LLMAnalysisConfig | None = None,
    batch: str | None = None,
    region: str | None = None,
    build_type: str | None = None,
    poll_interval_sec: float = 0.05,
    timeout_sec: float = 60.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> Order:
    """Execute or resume BUILD stage without ever double-triggering an existing external_ref."""
    order = store.get_order(order_id)
    if order.stage != Stage.BUILD:
        raise ValueError(f"expected order in BUILD, got {order.stage.value}")

    entries = order.plan.get("entries", [])
    modules = [str(e["module"]) for e in entries if isinstance(e, dict) and e.get("module")]
    if not modules:
        return store.fail_to_needs_action(
            order_id,
            reason_code="EMPTY_PLAN",
            reason_message="发版计划缺少待构建模块列表",
            actor=actor,
            evidence={"stage": Stage.BUILD.value},
        )

    # Duplicate-trigger guard: reuse persisted external_ref if already triggered before crash/retry.
    build_id = order.external_ref.strip()
    if not build_id:
        try:
            triggered = build_client.trigger_build(
                version=order.version_name,
                batch=batch or label_config.default_batch,
                region=region or label_config.default_region,
                build_type=build_type or label_config.default_type,
                modules=modules,
                label_config=label_config,
            )
        except BuildCredentialError as exc:
            return store.fail_to_needs_action(
                order_id,
                reason_code="BUILD_CREDENTIAL",
                reason_message=str(exc),
                actor=actor,
                evidence={"source": "build_platform"},
            )
        except BuildDisabledError as exc:
            return store.fail_to_needs_action(
                order_id,
                reason_code="BUILD_DISABLED",
                reason_message=str(exc),
                actor=actor,
                evidence={"source": "build_platform"},
            )
        except BuildPlatformError as exc:
            return store.fail_to_needs_action(
                order_id,
                reason_code="BUILD_TRIGGER_FAILED",
                reason_message=str(exc),
                actor=actor,
                evidence={"source": "build_platform"},
            )

        build_id = str(triggered.get("build_id", "")).strip()
        if not build_id:
            return store.fail_to_needs_action(
                order_id,
                reason_code="BUILD_TRIGGER_FAILED",
                reason_message="构建平台未返回有效构建编号",
                actor=actor,
                evidence={"source": "build_platform"},
            )
        # Persist external_ref immediately in WAL before polling so crash resume never double-triggers.
        order = store.update_checkpoint(
            order_id,
            checkpoint="BUILD_TRIGGERED",
            actor=actor,
            external_ref=build_id,
            evidence={"build_id": build_id, "modules": modules},
        )

    deadline = monotonic_fn() + max(0.0, timeout_sec)
    while True:
        try:
            status_data = build_client.get_build_status(build_id)
        except BuildCredentialError as exc:
            return store.fail_to_needs_action(
                order_id,
                reason_code="BUILD_CREDENTIAL",
                reason_message=str(exc),
                actor=actor,
                evidence={"build_id": build_id},
            )
        except BuildPlatformError as exc:
            return store.fail_to_needs_action(
                order_id,
                reason_code="BUILD_POLL_FAILED",
                reason_message=str(exc),
                actor=actor,
                evidence={"build_id": build_id},
            )

        status = str(status_data.get("status", "")).lower()
        if status == "success":
            artifact_filename = f"{order.id}_{build_id}.zip"
            dest_path = artifacts_dir / artifact_filename
            expected_sha = str(status_data.get("artifact_sha256", "")).strip() or None
            try:
                actual_sha = build_client.download_artifact(
                    build_id,
                    dest_path=dest_path,
                    expected_sha256=expected_sha,
                )
            except (BuildChecksumError, BuildPlatformError) as exc:
                return store.fail_to_needs_action(
                    order_id,
                    reason_code="ARTIFACT_DOWNLOAD_FAILED",
                    reason_message=str(exc),
                    actor=actor,
                    evidence={"build_id": build_id},
                )

            updated_plan = dict(order.plan)
            updated_plan["build"] = {
                "build_id": build_id,
                "artifact_file": artifact_filename,
                "artifact_sha256": actual_sha,
                "modules": modules,
            }
            store.update_plan(order_id, plan=updated_plan, actor=actor)
            return store.transition(
                order_id,
                Stage.PACKAGE,
                actor=actor,
                checkpoint="BUILD_SUCCEEDED",
                external_ref=build_id,
                evidence={
                    "build_id": build_id,
                    "artifact_file": artifact_filename,
                    "artifact_sha256": actual_sha,
                },
            )

        if status == "failed":
            try:
                log_text = build_client.get_build_log(build_id)
            except BuildPlatformError:
                log_text = ""
            analysis = analyze_build_failure(
                log_text,
                version_name=order.version_name,
                build_id=build_id,
                redactor=redactor,
                entries=entries if isinstance(entries, list) else None,
                code_repo=code_repo,
                llm_config=llm_config,
            )
            reason_code = f"BUILD_FAILED_{analysis.category.upper()}"
            evidence = analysis.to_evidence()
            evidence["build_id"] = build_id
            return store.fail_to_needs_action(
                order_id,
                reason_code=reason_code,
                reason_message=f"构建失败（{analysis.label_zh}）：{analysis.action_hint_zh}",
                actor=actor,
                evidence=evidence,
            )

        if monotonic_fn() >= deadline:
            return store.fail_to_needs_action(
                order_id,
                reason_code="BUILD_TIMEOUT",
                reason_message=f"构建任务 {build_id} 轮询超时，请核对构建平台状态后重试（重试不会重复触发）",
                actor=actor,
                evidence={"build_id": build_id, "last_status": status},
            )
        sleep_fn(poll_interval_sec)
