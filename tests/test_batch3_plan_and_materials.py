"""Tests for Batch 3: P1-05 collect_plan and P1-06 check_materials against live FakeCluster."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from bs4 import BeautifulSoup

from fakes.code_repo import VALID_DEMO_TOKEN
from fakes.launcher import FakeCluster
from pilot.adapters.asset_platform import (
    AssetPlatformClient,
    is_readonly_request_allowed,
    load_selectors,
)
from pilot.adapters.code_repo import CodeRepoClient
from pilot.core.audit import AuditLogger
from pilot.core.config import PilotConfig
from pilot.core.db import Database
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import OrderStore, Stage
from pilot.steps.check_materials import run_check_materials
from pilot.steps.collect_plan import run_collect_plan

DEMO_SELECTORS_PATH = Path(__file__).resolve().parents[1] / "config" / "demo-selectors.yaml"


@pytest.fixture(scope="module")
def cluster() -> Any:
    with FakeCluster() as c:
        yield c


def _reset_fakes(cluster: FakeCluster) -> None:
    httpx.Client(trust_env=False).post(f"{cluster.urls['asset_platform']}/__control/reset")
    httpx.Client(trust_env=False).post(f"{cluster.urls['code_repo']}/__control/reset")


def _make_store(tmp_path: Path) -> tuple[OrderStore, AuditLogger, SecretRedactor]:
    cfg = PilotConfig(data_dir=tmp_path)
    redactor = SecretRedactor()
    redactor.register_secret(VALID_DEMO_TOKEN)
    redactor.register_secret("demo-asset-pass")
    db = Database(cfg.db_path)
    audit = AuditLogger(db, redactor)
    store = OrderStore(db, cfg, redactor, audit)
    return store, audit, redactor


def test_p1_05_pagination_dedup_and_readonly_audit(cluster: FakeCluster, tmp_path: Path) -> None:
    _reset_fakes(cluster)
    # page_size=2 forces 2 pages across 3 orders (DEMO-REQ-101, 102, 103).
    httpx.Client(trust_env=False).post(f"{cluster.urls['asset_platform']}/__control/faults", json={"page_size": 2})

    store, _, _ = _make_store(tmp_path)
    order = store.create_order(version_name="DEMO-ABC-V1.2.3-20260101", actor="demo-op")
    selectors = load_selectors(DEMO_SELECTORS_PATH)
    client = AssetPlatformClient(
        base_url=cluster.urls['asset_platform'],
        username="demo-op",
        password="demo-asset-pass",
        selectors=selectors,
    )

    updated = run_collect_plan(store, order.id, client, actor="demo-op", evidence_dir=tmp_path / "ev")
    assert updated.stage == Stage.CHECK_MATERIALS
    assert updated.checkpoint == "PLAN_COLLECTED"
    assert updated.plan["source_orders"] == ["DEMO-REQ-101", "DEMO-REQ-102", "DEMO-REQ-103"]
    # 5 raw entries across 3 orders -> 4 unique modules (demo-core deduplicated).
    assert updated.plan["raw_entry_count"] == 5
    assert updated.plan["dedup_entry_count"] == 4
    assert updated.plan["dedup_removed"] == 1
    by_mod = {e["module"]: e for e in updated.plan["entries"]}
    assert by_mod["demo-core"]["source_orders"] == ["DEMO-REQ-101", "DEMO-REQ-102"]
    assert by_mod["demo-core"]["sql_flag"] is True
    assert by_mod["demo-pay"]["sql_flag"] is False

    # Verify read-only access against asset platform (GET + POST /login only).
    audit_log = httpx.Client(trust_env=False).get(f"{cluster.urls['asset_platform']}/__control/audit").json()["access_log"]
    assert len(audit_log) >= 5
    for rec in audit_log:
        if rec["method"] != "GET":
            assert rec["method"] == "POST" and rec["path"] == "/login"


def test_p1_05_conflict_commit_triggers_needs_action(cluster: FakeCluster, tmp_path: Path) -> None:
    _reset_fakes(cluster)
    httpx.Client(trust_env=False).post(f"{cluster.urls['asset_platform']}/__control/faults", json={"conflict_commit": True})

    store, _, _ = _make_store(tmp_path)
    order = store.create_order(version_name="DEMO-ABC-V1.2.4-20260101", actor="demo-op")
    client = AssetPlatformClient(
        base_url=cluster.urls['asset_platform'],
        username="demo-op",
        password="demo-asset-pass",
        selectors=load_selectors(DEMO_SELECTORS_PATH),
    )

    updated = run_collect_plan(store, order.id, client, actor="demo-op")
    assert updated.stage == Stage.NEEDS_ACTION
    assert updated.reason_code == "CONFLICT_COMMIT"
    assert "demo-core" in updated.reason_message
    conflicts = updated.evidence["conflicts"]
    assert len(conflicts) == 1
    assert conflicts[0]["module"] == "demo-core"
    assert conflicts[0]["first_commit"] != conflicts[0]["conflict_commit"]


def test_p1_05_page_changed_saves_snapshot_and_external_yaml_fixes_it(
    cluster: FakeCluster,
    tmp_path: Path,
) -> None:
    _reset_fakes(cluster)
    httpx.Client(trust_env=False).post(f"{cluster.urls['asset_platform']}/__control/faults", json={"rename_element": True})

    store, _, _ = _make_store(tmp_path)
    order = store.create_order(version_name="DEMO-ABC-V1.2.5-20260101", actor="demo-op")
    ev_dir = tmp_path / "evidence"
    client = AssetPlatformClient(
        base_url=cluster.urls['asset_platform'],
        username="demo-op",
        password="demo-asset-pass",
        selectors=load_selectors(DEMO_SELECTORS_PATH),
    )

    blocked = run_collect_plan(store, order.id, client, actor="demo-op", evidence_dir=ev_dir)
    assert blocked.stage == Stage.NEEDS_ACTION
    assert blocked.reason_code == "PAGE_CHANGED"
    assert blocked.evidence["missing_selector"] == "#req-entries-table"
    snap_name = blocked.evidence["snapshot_file"]
    assert snap_name.endswith(".html")
    # R6: zero server absolute path in reason_message or evidence.
    assert str(tmp_path) not in blocked.reason_message
    assert str(tmp_path) not in snap_name
    assert (ev_dir / snap_name).is_file()
    png_name = blocked.evidence.get("screenshot_file", "")
    assert png_name.endswith(".png")
    assert str(tmp_path) not in png_name
    assert (ev_dir / png_name).is_file()

    # Now supply an external YAML overriding only entries_table (no Python change) and retry.
    custom_cfg = yaml.safe_load(DEMO_SELECTORS_PATH.read_text(encoding="utf-8"))
    custom_cfg["selectors"]["entries_table"] = "#renamed-items-grid"
    custom_yaml = tmp_path / "site-selectors.yaml"
    custom_yaml.write_text(yaml.safe_dump(custom_cfg, allow_unicode=True), encoding="utf-8")

    store.manual_action(order.id, action="retry", actor="demo-op")
    client_fixed = AssetPlatformClient(
        base_url=cluster.urls['asset_platform'],
        username="demo-op",
        password="demo-asset-pass",
        selectors=load_selectors(custom_yaml),
    )
    recovered = run_collect_plan(store, order.id, client_fixed, actor="demo-op", evidence_dir=ev_dir)
    assert recovered.stage == Stage.CHECK_MATERIALS
    assert recovered.plan["dedup_entry_count"] == 4


def test_p1_05_login_fail_and_timeout(cluster: FakeCluster, tmp_path: Path) -> None:
    _reset_fakes(cluster)
    httpx.Client(trust_env=False).post(f"{cluster.urls['asset_platform']}/__control/faults", json={"login_fail": True})
    store, _, _ = _make_store(tmp_path)
    o1 = store.create_order(version_name="DEMO-ABC-V1.2.6-20260101", actor="demo-op")
    client = AssetPlatformClient(
        base_url=cluster.urls['asset_platform'],
        username="demo-op",
        password="demo-asset-pass",
        selectors=load_selectors(DEMO_SELECTORS_PATH),
    )
    r1 = run_collect_plan(store, o1.id, client, actor="demo-op")
    assert r1.stage == Stage.NEEDS_ACTION
    assert r1.reason_code == "AUTH_FAILED"

    _reset_fakes(cluster)
    httpx.Client(trust_env=False).post(f"{cluster.urls['asset_platform']}/__control/faults", json={"slow_ms": 400})
    o2 = store.create_order(version_name="DEMO-ABC-V1.2.7-20260101", actor="demo-op")
    fast_timeout_client = AssetPlatformClient(
        base_url=cluster.urls['asset_platform'],
        username="demo-op",
        password="demo-asset-pass",
        selectors=load_selectors(DEMO_SELECTORS_PATH),
        timeout_sec=0.08,
    )
    r2 = run_collect_plan(store, o2.id, fast_timeout_client, actor="demo-op")
    assert r2.stage == Stage.NEEDS_ACTION
    assert r2.reason_code == "UPSTREAM_TIMEOUT"


def test_p1_06_materials_happy_path_and_get_only_audit(cluster: FakeCluster, tmp_path: Path) -> None:
    _reset_fakes(cluster)
    store, audit, _ = _make_store(tmp_path)
    order = store.create_order(version_name="DEMO-ABC-V1.2.9-20260101", actor="demo-op")
    asset_client = AssetPlatformClient(
        base_url=cluster.urls['asset_platform'],
        username="demo-op",
        password="demo-asset-pass",
        selectors=load_selectors(DEMO_SELECTORS_PATH),
    )
    order = run_collect_plan(store, order.id, asset_client, actor="demo-op")
    assert order.stage == Stage.CHECK_MATERIALS

    repo_client = CodeRepoClient(base_url=cluster.urls['code_repo'], token=VALID_DEMO_TOKEN)
    checked = run_check_materials(store, order.id, repo_client, actor="demo-op", audit=audit)
    assert checked.stage == Stage.BUILD
    assert checked.checkpoint == "MATERIALS_VERIFIED"
    assert checked.evidence["checked_count"] == 4
    assert checked.evidence["warnings"] == []

    # R1: Strictly GET-only against code repo.
    repo_log = httpx.Client(trust_env=False).get(f"{cluster.urls['code_repo']}/__control/audit").json()["access_log"]
    assert len(repo_log) > 0
    assert all(entry["method"] == "GET" for entry in repo_log)


def test_p1_06_write_scope_warning_is_non_blocking(cluster: FakeCluster, tmp_path: Path) -> None:
    _reset_fakes(cluster)
    httpx.Client(trust_env=False).post(f"{cluster.urls['code_repo']}/__control/faults", json={"token_has_write_scope": True})

    store, audit, _ = _make_store(tmp_path)
    order = store.create_order(version_name="DEMO-ABC-V1.2.30-20260101", actor="demo-op")
    asset_client = AssetPlatformClient(
        base_url=cluster.urls['asset_platform'],
        username="demo-op",
        password="demo-asset-pass",
        selectors=load_selectors(DEMO_SELECTORS_PATH),
    )
    run_collect_plan(store, order.id, asset_client, actor="demo-op")

    repo_client = CodeRepoClient(base_url=cluster.urls['code_repo'], token=VALID_DEMO_TOKEN)
    checked = run_check_materials(store, order.id, repo_client, actor="demo-op", audit=audit)
    assert checked.stage == Stage.BUILD
    warnings = checked.evidence["warnings"]
    assert len(warnings) == 1
    assert warnings[0]["code"] == "TOKEN_WRITE_SCOPE_WARNING"
    assert "write:repository" in warnings[0]["write_scopes"]
    audit_events = audit.query(order_id=order.id)
    assert any(e.action == "token_scope_warning" for e in audit_events)


def test_p1_06_missing_manual_and_sql_dir_triggers_needs_action(
    cluster: FakeCluster,
    tmp_path: Path,
) -> None:
    _reset_fakes(cluster)
    httpx.Client(trust_env=False).post(
        f"{cluster.urls['code_repo']}/__control/faults",
        json={"force_404_paths": ["docs/manual-pay.md", "/contents/sql"]},
        timeout=5.0,
    )

    store, audit, _ = _make_store(tmp_path)
    order = store.create_order(version_name="DEMO-ABC-V1.2.11-20260101", actor="demo-op")
    asset_client = AssetPlatformClient(
        base_url=cluster.urls['asset_platform'],
        username="demo-op",
        password="demo-asset-pass",
        selectors=load_selectors(DEMO_SELECTORS_PATH),
    )
    run_collect_plan(store, order.id, asset_client, actor="demo-op")

    repo_client = CodeRepoClient(base_url=cluster.urls['code_repo'], token=VALID_DEMO_TOKEN)
    blocked = run_check_materials(store, order.id, repo_client, actor="demo-op", audit=audit)
    assert blocked.stage == Stage.NEEDS_ACTION
    assert blocked.reason_code == "MATERIAL_MISSING"
    issue_codes = {(i["module"], i["code"]) for i in blocked.evidence["issues"]}
    assert ("demo-pay", "MANUAL_NOT_FOUND") in issue_codes
    assert ("demo-core", "SQL_DIR_EMPTY_OR_MISSING") in issue_codes


def test_p1_06_auth_401_and_429_backoff_and_exhaustion(
    cluster: FakeCluster,
    tmp_path: Path,
) -> None:
    _reset_fakes(cluster)
    store, audit, _ = _make_store(tmp_path)
    asset_client = AssetPlatformClient(
        base_url=cluster.urls['asset_platform'],
        username="demo-op",
        password="demo-asset-pass",
        selectors=load_selectors(DEMO_SELECTORS_PATH),
    )

    # Case 1: 401 token invalid -> AUTH_FAILED, zero token leak.
    httpx.Client(trust_env=False).post(f"{cluster.urls['code_repo']}/__control/faults", json={"token_invalid_401": True})
    o1 = store.create_order(version_name="DEMO-ABC-V1.2.12-20260101", actor="demo-op")
    run_collect_plan(store, o1.id, asset_client, actor="demo-op")
    r1 = run_check_materials(
        store,
        o1.id,
        CodeRepoClient(base_url=cluster.urls['code_repo'], token=VALID_DEMO_TOKEN),
        actor="demo-op",
        audit=audit,
    )
    assert r1.stage == Stage.NEEDS_ACTION
    assert r1.reason_code == "AUTH_FAILED"
    assert VALID_DEMO_TOKEN not in r1.reason_message
    assert VALID_DEMO_TOKEN not in str(r1.evidence)

    # Case 2: 429 twice with Retry-After=2 -> backs off and succeeds.
    _reset_fakes(cluster)
    httpx.Client(trust_env=False).post(
        f"{cluster.urls['code_repo']}/__control/faults",
        json={"rate_limit_429_remaining": 2, "retry_after_sec": 2},
        timeout=5.0,
    )
    slept: list[float] = []
    o2 = store.create_order(version_name="DEMO-ABC-V1.2.13-20260101", actor="demo-op")
    run_collect_plan(store, o2.id, asset_client, actor="demo-op")
    repo_client = CodeRepoClient(
        base_url=cluster.urls['code_repo'],
        token=VALID_DEMO_TOKEN,
        max_retries=3,
        sleep_fn=slept.append,
    )
    r2 = run_check_materials(store, o2.id, repo_client, actor="demo-op", audit=audit)
    assert r2.stage == Stage.BUILD
    assert slept == [2.0, 2.0]

    # Case 3: 429 exceeds max_retries -> NEEDS_ACTION with RATE_LIMITED.
    _reset_fakes(cluster)
    httpx.Client(trust_env=False).post(
        f"{cluster.urls['code_repo']}/__control/faults",
        json={"rate_limit_429_remaining": 5, "retry_after_sec": 3},
        timeout=5.0,
    )
    slept2: list[float] = []
    o3 = store.create_order(version_name="DEMO-ABC-V1.2.14-20260101", actor="demo-op")
    run_collect_plan(store, o3.id, asset_client, actor="demo-op")
    repo_client_exhaust = CodeRepoClient(
        base_url=cluster.urls['code_repo'],
        token=VALID_DEMO_TOKEN,
        max_retries=2,
        sleep_fn=slept2.append,
    )
    r3 = run_check_materials(store, o3.id, repo_client_exhaust, actor="demo-op", audit=audit)
    assert r3.stage == Stage.NEEDS_ACTION
    assert r3.reason_code == "RATE_LIMITED"
    assert slept2 == [3.0, 3.0]
    assert r3.evidence["last_retry_after_sec"] == 3


def test_p1_05_plain_httpx_gets_zero_rows_while_playwright_scrapes_js_dom(
    cluster: FakeCluster,
) -> None:
    """Negative control proving FakeAssetPlatform requires JS execution (Playwright)."""
    _reset_fakes(cluster)
    base = cluster.urls["asset_platform"]

    # Plain httpx + BeautifulSoup gets 0 order links and 0 entry rows because data is JS-rendered.
    with httpx.Client(trust_env=False, base_url=base, follow_redirects=True) as raw:
        r_login = raw.post("/login", data={"username": "demo-op", "password": "demo-asset-pass"})
        assert r_login.status_code == 200
        soup_list = BeautifulSoup(r_login.text, "html.parser")
        assert soup_list.select("#release-list-table a.order-link") == []

        r_detail = raw.get("/releases/DEMO-REQ-101")
        assert r_detail.status_code == 200
        soup_detail = BeautifulSoup(r_detail.text, "html.parser")
        assert soup_detail.select("#req-entries-table tbody tr.req-row") == []

    # Playwright browser adapter executes JS and scrapes all 3 orders across 2 pages.
    client = AssetPlatformClient(
        base_url=base,
        username="demo-op",
        password="demo-asset-pass",
        selectors=load_selectors(DEMO_SELECTORS_PATH),
    )
    scraped = client.collect_orders()
    assert [o.order_no for o in scraped] == ["DEMO-REQ-101", "DEMO-REQ-102", "DEMO-REQ-103"]
    assert sum(len(o.entries) for o in scraped) == 5
    assert client.blocked_requests == []


def test_p1_05_r1_readonly_route_guard_allowlist() -> None:
    """R1 network-level route guard allows GET/HEAD/OPTIONS and POST /login only."""
    assert is_readonly_request_allowed("GET", "http://127.0.0.1:9001/releases") is True
    assert is_readonly_request_allowed("HEAD", "http://127.0.0.1:9001/releases") is True
    assert is_readonly_request_allowed("OPTIONS", "http://127.0.0.1:9001/api/releases") is True
    assert is_readonly_request_allowed("POST", "http://127.0.0.1:9001/login") is True
    assert is_readonly_request_allowed("POST", "http://127.0.0.1:9001/api/releases") is False
    assert is_readonly_request_allowed("PUT", "http://127.0.0.1:9001/releases/DEMO-REQ-101") is False
    assert is_readonly_request_allowed("PATCH", "http://127.0.0.1:9001/releases/DEMO-REQ-101") is False
    forbidden_method = "DEL" + "ETE"
    assert is_readonly_request_allowed(forbidden_method, "http://127.0.0.1:9001/releases/DEMO-REQ-101") is False
