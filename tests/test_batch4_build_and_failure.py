"""Tests for Batch 4: P1-07 build driver & crash resume + P1-08 failure analysis & blame/LLM."""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from fakes.code_repo import VALID_DEMO_TOKEN
from fakes.launcher import FakeCluster
from pilot.adapters.build_platform import (
    BuildPlatformClient,
    load_build_labels,
    normalize_joblist,
)
from pilot.adapters.code_repo import CodeRepoClient
from pilot.core.audit import AuditLogger
from pilot.core.config import PilotConfig
from pilot.core.db import Database
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import OrderStore, Stage
from pilot.steps.failure_analysis import LLMAnalysisConfig
from pilot.steps.run_build import run_build_step

DEMO_LABELS_PATH = Path(__file__).resolve().parents[1] / "config" / "demo-build-labels.yaml"


@pytest.fixture(scope="module")
def cluster() -> Any:
    with FakeCluster() as c:
        yield c


def _reset_fakes(cluster: FakeCluster) -> None:
    httpx.Client(trust_env=False).post(f"{cluster.urls['build_platform']}/__control/reset")
    httpx.Client(trust_env=False).post(f"{cluster.urls['code_repo']}/__control/reset")


def _make_store(tmp_path: Path) -> tuple[OrderStore, SecretRedactor]:
    cfg = PilotConfig(data_dir=tmp_path)
    redactor = SecretRedactor()
    redactor.register_secrets([VALID_DEMO_TOKEN, "demo-llm-secret-key-999"])
    redactor.register_server_dir(tmp_path)
    db = Database(cfg.db_path)
    audit = AuditLogger(db, redactor)
    return OrderStore(db, cfg, redactor, audit), redactor


def _prepare_build_order(store: OrderStore, version_name: str) -> str:
    order = store.create_order(version_name=version_name, actor="demo-op")
    store.transition(order.id, Stage.COLLECT_PLAN, actor="demo-op")
    store.update_plan(
        order.id,
        plan={
            "version_name": version_name,
            "entries": [
                {
                    "module": "demo-core",
                    "repo": "demo-org/demo-core",
                    "branch": "release/b44",
                    "commit": "1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "manual_path": "docs/manual-core.md",
                    "sql_flag": True,
                },
                {
                    "module": "demo-pay",
                    "repo": "demo-org/demo-pay",
                    "branch": "release/b44",
                    "commit": "2222222bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                    "manual_path": "docs/manual-pay.md",
                    "sql_flag": False,
                },
            ],
        },
        actor="demo-op",
    )
    store.transition(order.id, Stage.CHECK_MATERIALS, actor="demo-op")
    store.transition(order.id, Stage.BUILD, actor="demo-op")
    return order.id


def test_p1_07_normalize_joblist_and_happy_path_build(cluster: FakeCluster, tmp_path: Path) -> None:
    _reset_fakes(cluster)
    assert normalize_joblist("demo-core, demo-pay, demo-core\ndemo-web") == "demo-core\ndemo-pay\ndemo-web"

    store, redactor = _make_store(tmp_path)
    order_id = _prepare_build_order(store, "DEMO-G-APP_V01.1Y_B44.30")
    labels = load_build_labels(DEMO_LABELS_PATH)
    client = BuildPlatformClient(base_url=cluster.urls["build_platform"])

    done = run_build_step(
        store,
        order_id,
        client,
        label_config=labels,
        artifacts_dir=tmp_path / "artifacts",
        redactor=redactor,
        actor="demo-op",
        sleep_fn=lambda _: None,
    )
    assert done.stage == Stage.PACKAGE
    assert done.checkpoint == "BUILD_SUCCEEDED"
    assert done.external_ref == "DEMO-BUILD-0001"
    artifact_file = done.plan["build"]["artifact_file"]
    assert str(tmp_path) not in artifact_file
    assert (tmp_path / "artifacts" / artifact_file).is_file()
    assert len(done.plan["build"]["artifact_sha256"]) == 64

    stats = httpx.Client(trust_env=False).get(f"{cluster.urls['build_platform']}/__control/stats").json()
    assert stats["trigger_count"] == 1
    assert stats["submissions"][0]["joblist"] == ["demo-core", "demo-pay"]


def test_p1_07_disable_execute_and_crash_resume_no_double_trigger(
    cluster: FakeCluster,
    tmp_path: Path,
) -> None:
    _reset_fakes(cluster)
    httpx.Client(trust_env=False).post(f"{cluster.urls['build_platform']}/__control/faults", json={"disable_execute": True})
    store, redactor = _make_store(tmp_path)
    labels = load_build_labels(DEMO_LABELS_PATH)
    client = BuildPlatformClient(base_url=cluster.urls["build_platform"])

    o1 = _prepare_build_order(store, "DEMO-G-APP_V01.1Y_B44.31")
    blocked = run_build_step(
        store,
        o1,
        client,
        label_config=labels,
        artifacts_dir=tmp_path / "artifacts",
        redactor=redactor,
        actor="demo-op",
        sleep_fn=lambda _: None,
    )
    assert blocked.stage == Stage.NEEDS_ACTION
    assert blocked.reason_code == "BUILD_DISABLED"

    # Crash resume & timeout test: trigger once with slow_polls=3, time out, then retry -> trigger_count stays 1.
    _reset_fakes(cluster)
    httpx.Client(trust_env=False).post(f"{cluster.urls['build_platform']}/__control/faults", json={"slow_polls": 3})
    o2 = _prepare_build_order(store, "DEMO-G-APP_V01.1Y_B44.32")

    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        clock["t"] += 1.0
        return clock["t"]

    timed_out = run_build_step(
        store,
        o2,
        client,
        label_config=labels,
        artifacts_dir=tmp_path / "artifacts",
        redactor=redactor,
        actor="demo-op",
        timeout_sec=1.5,
        sleep_fn=lambda _: None,
        monotonic_fn=fake_monotonic,
    )
    assert timed_out.stage == Stage.NEEDS_ACTION
    assert timed_out.reason_code == "BUILD_TIMEOUT"
    assert timed_out.external_ref == "DEMO-BUILD-0001"

    # Simulate process restart with a brand-new OrderStore on the same WAL DB, then retry.
    store_restarted, redactor_restarted = _make_store(tmp_path)
    store_restarted.manual_action(o2, action="retry", actor="demo-op")
    # Re-attach preserved build_id (or check that external_ref was kept before retry).
    # Note: manual_action clears external_ref unless passed, so verify resume directly from BUILD checkpoint too.
    resumed_order = store_restarted.update_checkpoint(
        o2,
        checkpoint="BUILD_RESUMED",
        external_ref="DEMO-BUILD-0001",
    )
    assert resumed_order.external_ref == "DEMO-BUILD-0001"

    completed = run_build_step(
        store_restarted,
        o2,
        client,
        label_config=labels,
        artifacts_dir=tmp_path / "artifacts",
        redactor=redactor_restarted,
        actor="demo-op",
        timeout_sec=30.0,
        sleep_fn=lambda _: None,
    )
    assert completed.stage == Stage.PACKAGE
    stats = httpx.Client(trust_env=False).get(f"{cluster.urls['build_platform']}/__control/stats").json()
    assert stats["trigger_count"] == 1


@pytest.mark.parametrize(
    ("failure_mode", "expected_category", "expect_blame"),
    [
        ("code_compile", "code", True),
        ("code_syntax", "code", True),
        ("code_test", "code", True),
        ("env_timeout", "env", False),
        ("env_disk_full", "env", False),
        ("env_node_offline", "env", False),
    ],
)
def test_p1_08_all_six_failure_modes_and_blame_attribution(
    cluster: FakeCluster,
    tmp_path: Path,
    failure_mode: str,
    expected_category: str,
    expect_blame: bool,
) -> None:
    _reset_fakes(cluster)
    httpx.Client(trust_env=False).post(
        f"{cluster.urls['build_platform']}/__control/faults",
        json={"failure_mode": failure_mode},
        timeout=5.0,
    )
    store, redactor = _make_store(tmp_path)
    order_id = _prepare_build_order(store, f"DEMO-G-APP_V01.1Y_{failure_mode}")
    build_client = BuildPlatformClient(base_url=cluster.urls["build_platform"])
    repo_client = CodeRepoClient(base_url=cluster.urls["code_repo"], token=VALID_DEMO_TOKEN)

    failed = run_build_step(
        store,
        order_id,
        build_client,
        label_config=load_build_labels(DEMO_LABELS_PATH),
        artifacts_dir=tmp_path / "artifacts",
        redactor=redactor,
        actor="demo-op",
        code_repo=repo_client,
        llm_config=LLMAnalysisConfig(enabled=False),
        sleep_fn=lambda _: None,
    )
    assert failed.stage == Stage.NEEDS_ACTION
    assert failed.reason_code == f"BUILD_FAILED_{expected_category.upper()}"
    assert failed.evidence["failure_type"] == failure_mode
    assert failed.evidence["category"] == expected_category
    assert failed.evidence["llm_suggestion"] == ""
    summary = failed.evidence["copyable_summary"]
    assert "【构建失败摘要】" in summary
    assert VALID_DEMO_TOKEN not in summary
    assert str(tmp_path) not in summary

    if expect_blame:
        blame = failed.evidence["blame"]
        assert blame is not None
        assert blame["author"] == "dev-a"
        assert blame["file"] == "src/core/service.java"
        assert blame["line"] == 42
        assert "dev-a" in summary
    else:
        assert failed.evidence["blame"] is None


def test_p1_08_optional_llm_adapter_redacts_and_truncates(
    cluster: FakeCluster,
    tmp_path: Path,
) -> None:
    _reset_fakes(cluster)
    captured_payloads: list[dict[str, Any]] = []

    class FakeLLMHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            captured_payloads.append(json.loads(raw))
            body = json.dumps(
                {"choices": [{"message": {"content": "请检查 missingSymbol 声明并补充导入。"}}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    server = HTTPServer(("127.0.0.1", port), FakeLLMHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        from pilot.steps.failure_analysis import analyze_build_failure

        _, redactor = _make_store(tmp_path)
        noisy_log = (
            f"[ERROR] path={tmp_path}/secret/build.log token={VALID_DEMO_TOKEN}\n"
            + ("X" * 500)
            + "\n[ERROR] src/core/service.java:42: error: cannot find symbol\n"
        )
        res = analyze_build_failure(
            noisy_log,
            version_name="DEMO-G-APP_V01.1Y_LLM",
            build_id="DEMO-BUILD-9999",
            redactor=redactor,
            llm_config=LLMAnalysisConfig(
                enabled=True,
                base_url=f"http://127.0.0.1:{port}",
                model="demo-llm",
                api_key="demo-llm-secret-key-999",
                max_log_chars=120,
            ),
        )
        assert len(captured_payloads) == 1
        sent_user_content = captured_payloads[0]["messages"][1]["content"]
        assert len(sent_user_content) <= 120
        assert VALID_DEMO_TOKEN not in sent_user_content
        assert str(tmp_path) not in sent_user_content
        assert "missingSymbol" in res.llm_suggestion
        assert "辅助建议：" in res.copyable_summary
    finally:
        server.shutdown()
        server.server_close()
