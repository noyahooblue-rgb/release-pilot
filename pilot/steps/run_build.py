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
    BuildOutcomeUnknownError,
    BuildPlatformClient,
    BuildPlatformError,
)
from pilot.adapters.code_repo import CodeRepoClient
from pilot.core.effects import (
    TRIGGER_BUILD,
    EffectElsewhereError,
    EffectState,
    EffectUncertainError,
)
from pilot.core.judge import JudgeService
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import Order, OrderStore, Stage, is_stale_build
from pilot.steps.failure_analysis import (
    CATEGORY_ADVICE,
    JUDGE_BUILD_FAILURE,
    LLMAnalysisConfig,
    analyze_build_failure,
    excerpt_log,
)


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
    judge: JudgeService | None = None,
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

    # Never trigger twice: reuse the stored id, else ask the effect log for permission to send.
    build_id = order.external_ref.strip()
    if not build_id:
        def uncertain(why: str) -> Order:
            return store.fail_to_needs_action(
                order_id,
                reason_code="BUILD_TRIGGER_UNCERTAIN",
                reason_message=(
                    f"{why}。平台不会自动重新触发。请到构建平台查看：找到这次构建就回填构建编号；"
                    "确认没有这次构建，再点“重新构建”"
                ),
                actor=actor,
                evidence={"source": "build_platform", "modules": modules},
            )

        try:
            effect = store.effects.begin(order_id, TRIGGER_BUILD)
        except EffectUncertainError as exc:
            if is_stale_build(order, exc.effect):
                return store.fail_to_needs_action(
                    order_id,
                    reason_code="BUILD_TRIGGER_UNCERTAIN",
                    reason_message=(
                        "退回之前触发过一次构建，没有拿到结果。它用的是旧清单，不能沿用。"
                        "请到构建平台查看，还在跑就先停掉，再点“重新构建”"
                    ),
                    actor=actor,
                    evidence={"source": "build_platform", "modules": modules},
                )
            return uncertain("上一次触发构建后没有拿到结果，构建可能已经开始")
        except EffectElsewhereError as exc:
            other = exc.effect
            found = f"构建编号 {other.external_ref}" if other.external_ref else "没有拿到构建编号"
            return store.fail_to_needs_action(
                order_id,
                reason_code="BUILD_EXISTS_ELSEWHERE",
                reason_message=(
                    f"同一版本的发版单 {other.order_id} 已经触发过构建（{found}），那次构建可能仍在跑。"
                    "要沿用就回填构建编号；确认要重新出包，再点“重新构建”"
                ),
                actor=actor,
                evidence={"other_order": other.order_id, "build_id": other.external_ref},
            )
        if effect.state == EffectState.CONFIRMED:
            build_id = effect.external_ref
        else:
            try:
                triggered = build_client.trigger_build(
                    version=order.version_name,
                    batch=batch or label_config.default_batch,
                    region=region or label_config.default_region,
                    build_type=build_type or label_config.default_type,
                    modules=modules,
                    label_config=label_config,
                )
            except BuildOutcomeUnknownError as exc:
                store.effects.mark_unknown(effect)
                return uncertain(str(exc))
            except BuildPlatformError as exc:
                store.effects.reject(effect)
                reason_code = "BUILD_TRIGGER_FAILED"
                if isinstance(exc, BuildCredentialError):
                    reason_code = "BUILD_CREDENTIAL"
                elif isinstance(exc, BuildDisabledError):
                    reason_code = "BUILD_DISABLED"
                return store.fail_to_needs_action(
                    order_id,
                    reason_code=reason_code,
                    reason_message=str(exc),
                    actor=actor,
                    evidence={"source": "build_platform"},
                )
            build_id = str(triggered["build_id"])
            if not store.effects.confirm(effect, build_id):
                # A person settled this attempt while the request was on its way: theirs stands,
                # but the build this request started is running and must be findable.
                now = store.effects.latest(order_id, TRIGGER_BUILD)
                if now is None or now.external_ref != build_id:
                    store.record_unused_build(order_id, build_id=build_id, attempt=effect.attempt)
                return store.get_order(order_id)
        # The effect log already holds the id; this copy is what polling and the pages read.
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

        labels = status_data.get("labels")
        seen_version = str(labels.get("version", "")).strip() if isinstance(labels, dict) else ""
        if seen_version and seen_version != order.version_name:
            return store.fail_to_needs_action(
                order_id,
                reason_code="BUILD_VERSION_MISMATCH",
                reason_message=f"构建 {build_id} 属于版本 {seen_version}，不是本单版本，已停止",
                actor=actor,
                evidence={"build_id": build_id, "build_version": seen_version},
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
            category, label, advice = analysis.category, analysis.label_zh, analysis.action_hint_zh
            evidence = analysis.to_evidence()
            evidence["build_id"] = build_id
            if judge is not None:
                # Redact the whole log before cutting it: a cut could split a secret in two.
                verdict = judge.decide(
                    JUDGE_BUILD_FAILURE.id,
                    excerpt_log(redactor.redact(log_text, scrub_paths=True)),
                    rule_choice=category if category in CATEGORY_ADVICE else "",
                    order_id=order_id,
                )
                evidence["decision_id"] = verdict.decision_id
                if verdict.source == "model":
                    # Only names the likely owner; whether to build again is still a person's call.
                    category = verdict.choice
                    label, advice = CATEGORY_ADVICE[category]
                    evidence["category"] = category
            reason_code = f"BUILD_FAILED_{category.upper()}"
            return store.fail_to_needs_action(
                order_id,
                reason_code=reason_code,
                reason_message=f"构建失败（{label}）：{advice}",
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
