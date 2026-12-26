"""RB4 acceptance (PR #16, 7d1f2df): relay contract alignment API 1.1.

Criteria (Claude's acceptance list, Atlas run 2026-12-10):
1. four-level target path; missing batch / illegal segment -> INVALID_TARGET_PATH
2. rerun reuses the session; 404 session_not_found rebuilds with attempt_no=2;
   old session 409 superseded -> NEEDS_ACTION
3. pre-publish recheck is per sub-version: a sibling version added to the same layer
   after sealing still publishes; this order's own version digest changed ->
   VERSION_DIGEST_CHANGED, publish never sent
4. missing publish scope wording names seal+publish
5. job failed / unknown status -> NEEDS_ACTION immediately (one poll)
6. material check: 10 modules four at a time, issue order = plan order,
   429 retried
7. contract smoke vs the real relay binary: run manually (tools/contract_smoke.py),
   not in pytest -- see the acceptance report. Loopback guard is unit-checked here.
8. existing suite green: the full pytest run itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from fakes.code_repo import VALID_DEMO_TOKEN, create_code_repo_app
from fakes.version_relay import create_version_relay_app
from pilot.adapters.code_repo import CodeRepoClient
from pilot.adapters.version_relay import (
    RelayConflictError,
    RelayForbiddenError,
    RelayNotFoundError,
    VersionRelayClient,
)
from pilot.core.auth import UserSession
from pilot.core.state_machine import Stage
from pilot.steps.check_materials import run_check_materials
from pilot.steps.ingest_and_publish import approve_and_publish, run_ingest_and_seal
from pilot.steps.package_release import PackageTemplate, run_package_step
from tests.rb_acceptance_helpers import (
    ACTOR,
    LAYER,
    RELAY_FULL,
    RELAY_NO_PUBLISH,
    CountingRelay,
    control,
    files_spec,
    ingest_order,
    make_store,
    relay_audit,
    reset_relay,
    serve,
    walk,
)

FILES = {"01_app/app.jar": b"DEMO jar bytes" * 64, "03_doc/readme.txt": b"readme\n"}
APPROVER = UserSession(
    username="demo-approver", role="approver", expires_at="2099-01-01T00:00:00+00:00"
)


@pytest.fixture(scope="module")
def relay_url() -> Iterator[str]:
    with serve(create_version_relay_app()) as url:
        yield url


@pytest.fixture(scope="module")
def code_url() -> Iterator[str]:
    with serve(create_code_repo_app()) as url:
        yield url


def _package_order(store: Any, tmp_path: Path, version: str, plan_extra: dict[str, Any]) -> str:
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(artifacts / "demo.zip", "w") as zf:
        zf.writestr("app.jar", b"DEMO jar")
    order = store.create_order(version_name=version, actor=ACTOR)
    plan = {
        "build": {"artifact_file": "demo.zip"},
        "entries": [
            {
                "module": "demo-core",
                "repo": "demo-org/demo-core",
                "branch": "release/b44",
                "commit": "1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "manual_path": "docs/manual-core.md",
                "sql_flag": True,
            }
        ],
        **plan_extra,
    }
    store.update_plan(order.id, plan=plan, actor=ACTOR)
    walk(store, order.id, Stage.COLLECT_PLAN, Stage.CHECK_MATERIALS, Stage.BUILD, Stage.PACKAGE)
    return order.id


# --- 1. four-level path -------------------------------------------------------


def test_rb4_1_four_level_target_path(code_url: str, tmp_path: Path) -> None:
    store, _ = make_store(tmp_path)
    oid = _package_order(store, tmp_path, "DEMO-ABC-V1.0", {"batch": "B44"})
    repo = CodeRepoClient(base_url=code_url, token=VALID_DEMO_TOKEN)
    done = run_package_step(
        store,
        oid,
        template=PackageTemplate(default_bucket="DEMO-DEFAULT", version_buckets=()),
        artifacts_dir=tmp_path / "artifacts",
        work_root=tmp_path / "work",
        code_repo=repo,
        actor=ACTOR,
        relay_project="DEMO-PROJ",
    )
    assert done.stage == Stage.INGEST
    pkg = done.plan["package"]
    # The template has no bucket rules here, so the type layer is the default bucket.
    assert pkg["layer_path"] == "DEMO-PROJ/B44/DEMO-DEFAULT"
    assert pkg["target_path"] == "DEMO-PROJ/B44/DEMO-DEFAULT/DEMO-ABC-V1.0"
    assert pkg["folder"] == "DEMO-ABC-V1.0"
    assert pkg["target_path"].count("/") == 3


@pytest.mark.parametrize(
    "plan_extra,relay_project,version",
    [
        ({}, "DEMO-PROJ", "DEMO-ABC-V1.1"),  # missing batch
        ({"batch": "B*44"}, "DEMO-PROJ", "DEMO-ABC-V1.2"),  # illegal batch char
        ({"batch": "B44/../evil"}, "DEMO-PROJ", "DEMO-ABC-V1.3"),  # separator in batch
        ({"batch": "B44"}, "DEMO/PROJ", "DEMO-ABC-V1.4"),  # separator in project
        ({"batch": ".."}, "DEMO-PROJ", "DEMO-ABC-V1.5"),  # dot-segment batch
        ({"batch": "B44"}, "DEMO-PROJ", "DEMO:ABC-V1.6"),  # illegal version char
    ],
)
def test_rb4_1_invalid_target_path(
    code_url: str,
    tmp_path: Path,
    plan_extra: dict[str, Any],
    relay_project: str,
    version: str,
) -> None:
    store, _ = make_store(tmp_path)
    oid = _package_order(store, tmp_path, version, plan_extra)
    repo = CodeRepoClient(base_url=code_url, token=VALID_DEMO_TOKEN)
    done = run_package_step(
        store,
        oid,
        template=PackageTemplate(default_bucket="DEMO-DEFAULT", version_buckets=()),
        artifacts_dir=tmp_path / "artifacts",
        work_root=tmp_path / "work",
        code_repo=repo,
        actor=ACTOR,
        relay_project=relay_project,
    )
    assert done.stage == Stage.NEEDS_ACTION
    assert done.reason_code == "INVALID_TARGET_PATH"


# --- 2. session reuse / rebuild / superseded ----------------------------------


def test_rb4_2_rerun_reuses_session(relay_url: str, tmp_path: Path) -> None:
    reset_relay(relay_url)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V2.0", FILES)
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    first = run_ingest_and_seal(store, oid, relay, work_root=work, actor=ACTOR, audit=audit)
    assert first.stage == Stage.PENDING_APPROVAL
    sid1 = first.plan["ingest"]["session_id"]

    # Operator sends it back and the step reruns with the same attempt_no.
    store.transition(oid, Stage.NEEDS_ACTION, actor=ACTOR, reason_code="RECHECK")
    store.transition(oid, Stage.INGEST, actor=ACTOR)
    second = run_ingest_and_seal(store, oid, relay, work_root=work, actor=ACTOR, audit=audit)
    assert second.stage == Stage.PENDING_APPROVAL
    assert second.plan["ingest"]["session_id"] == sid1
    assert second.plan["ingest"]["attempt_no"] == 1


class _SessionLostOnce(CountingRelay):
    """First complete answers 404 session_not_found (relay restarted mid-ingest)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.lost = False

    def complete_ingest(self, session_id: str) -> dict[str, Any]:
        if not self.lost:
            self.lost = True
            raise RelayNotFoundError(
                "中转站找不到对象：session not found", status_code=404, code="session_not_found"
            )
        return super().complete_ingest(session_id)


def test_rb4_2_session_not_found_rebuilds_attempt_2(relay_url: str, tmp_path: Path) -> None:
    reset_relay(relay_url)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V2.1", FILES)
    relay = _SessionLostOnce(base_url=relay_url, token=RELAY_FULL)
    done = run_ingest_and_seal(store, oid, relay, work_root=work, actor=ACTOR, audit=audit)
    assert done.stage == Stage.PENDING_APPROVAL
    assert done.plan["ingest"]["attempt_no"] == 2
    assert done.plan["relay_attempt_no"] == 2
    assert relay.seal_calls[-1]["attempt_no"] == 2


def test_rb4_2_old_session_superseded_needs_action(relay_url: str, tmp_path: Path) -> None:
    reset_relay(relay_url)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V2.2", FILES)
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    target = f"{LAYER}/DEMO-ABC-V2.2"
    # A newer attempt already exists on the relay for this order (client_ref = order id).
    relay.create_ingest(
        target_path=target, files=files_spec(FILES), client_ref=oid, attempt_no=2
    )
    done = run_ingest_and_seal(store, oid, relay, work_root=work, actor=ACTOR, audit=audit)
    assert done.stage == Stage.NEEDS_ACTION
    assert done.reason_code == "attempt_superseded"
    assert relay.put_calls == 0

    # Directly: writing to the superseded session is a 409 session_superseded.
    reset_relay(relay_url)
    s1 = relay.create_ingest(
        target_path=target, files=files_spec(FILES), client_ref="ref-x", attempt_no=1
    )
    relay.create_ingest(
        target_path=target, files=files_spec(FILES), client_ref="ref-x", attempt_no=2
    )
    with pytest.raises(RelayConflictError) as excinfo:
        relay.upload_file_chunk(
            session_id=s1["session_id"], rel_path="03_doc/readme.txt", chunk=b"x", offset=0
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "session_superseded"


# --- 3. per-version digest recheck before publish -------------------------------


def _expected_folder_digest(files: dict[str, bytes]) -> str:
    """Relay seal Digest over the packaged files: "rel\\0size\\0sha256hex" lines,
    sorted by rel byte order, joined with "\\n", sha256 of the whole string."""
    lines = [
        f"{rel}\x00{len(files[rel])}\x00{hashlib.sha256(files[rel]).hexdigest()}"
        for rel in sorted(files, key=lambda r: r.encode("utf-8"))
    ]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def test_rb4_3_sibling_version_added_after_seal_still_publishes(
    relay_url: str, tmp_path: Path
) -> None:
    """Another sub-version landing in the same layer after A was sealed must not
    stop A's publish: only A's own version digest is rechecked."""
    reset_relay(relay_url)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    oid_a = ingest_order(store, work, "DEMO-ABC-V3.0", FILES)
    sealed_a = run_ingest_and_seal(store, oid_a, relay, work_root=work, actor=ACTOR, audit=audit)
    assert sealed_a.stage == Stage.PENDING_APPROVAL

    # Another sub-version lands in the same type layer after A was sealed.
    oid_b = ingest_order(store, work, "DEMO-ABC-V3.1", FILES)
    sealed_b = run_ingest_and_seal(store, oid_b, relay, work_root=work, actor=ACTOR, audit=audit)
    assert sealed_b.stage == Stage.PENDING_APPROVAL
    assert (
        sealed_b.plan["ingest"]["layer_manifest_sha256"]
        != sealed_a.plan["ingest"]["layer_manifest_sha256"]
    )

    done = approve_and_publish(
        store,
        oid_a,
        relay,
        user=APPROVER,
        confirm_version_name="DEMO-ABC-V3.0",
        audit=audit,
        sleep_fn=lambda _: None,
    )
    assert done.stage == Stage.PUBLISHED, f"{done.reason_code}: {done.reason_message}"


def test_rb4_3_version_digest_changed_blocks_publish(tmp_path: Path) -> None:
    """This order's own sub-version no longer matches what was sealed (the fake
    relay record is tampered with directly): stop before any publish=true."""
    app = create_version_relay_app()
    with serve(app) as relay_url:
        store, audit = make_store(tmp_path)
        work = tmp_path / "work"
        relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
        oid = ingest_order(store, work, "DEMO-ABC-V3.2", FILES)
        sealed = run_ingest_and_seal(store, oid, relay, work_root=work, actor=ACTOR, audit=audit)
        assert sealed.stage == Stage.PENDING_APPROVAL

        target = f"{LAYER}/DEMO-ABC-V3.2"
        folder = relay.get_version_status(target)["folder"]
        assert folder == {"name": "DEMO-ABC-V3.2", "digest": _expected_folder_digest(FILES)}

        # Tamper with this version's record on the relay after sealing.
        record = app.state.fake_state.versions[target]
        tampered = b"tampered readme\n"
        record.files["03_doc/readme.txt"] = hashlib.sha256(tampered).hexdigest()
        record.file_sizes["03_doc/readme.txt"] = len(tampered)
        assert relay.get_version_status(target)["folder"]["digest"] != folder["digest"]

        done = approve_and_publish(
            store,
            oid,
            relay,
            user=APPROVER,
            confirm_version_name="DEMO-ABC-V3.2",
            audit=audit,
            sleep_fn=lambda _: None,
        )
        assert done.stage == Stage.NEEDS_ACTION
        assert done.reason_code == "VERSION_DIGEST_CHANGED"
        assert all(c["publish"] is False for c in relay.seal_calls)
        assert all(e.get("publish") is not True for e in relay_audit(relay_url))


# --- 4. publish scope wording ---------------------------------------------------


def test_rb4_4_missing_publish_scope_wording(relay_url: str, tmp_path: Path) -> None:
    reset_relay(relay_url)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V4.0", FILES)
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    run_ingest_and_seal(store, oid, relay, work_root=work, actor=ACTOR, audit=audit)

    no_publish = CountingRelay(base_url=relay_url, token=RELAY_NO_PUBLISH)
    with pytest.raises(RelayForbiddenError) as excinfo:
        no_publish.seal(path=LAYER, publish=True, folders=["DEMO-ABC-V4.0"])
    assert excinfo.value.code == "scope_denied"
    assert "seal+publish" in str(excinfo.value)

    done = approve_and_publish(
        store,
        oid,
        no_publish,
        user=APPROVER,
        confirm_version_name="DEMO-ABC-V4.0",
        audit=audit,
        sleep_fn=lambda _: None,
    )
    assert done.stage == Stage.NEEDS_ACTION
    assert done.reason_code == "RELAY_FORBIDDEN"
    assert "seal+publish" in done.reason_message


# --- 5. job failed / unknown ----------------------------------------------------


class _JobStatus(CountingRelay):
    """Publish trigger stubbed (the fake relay cannot accept folders[] yet -- see
    test_rb4_publish_four_level_happy_path); job-status mapping is what is under test."""

    def __init__(self, *args: Any, status: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._status = status
        self.polls = 0

    def seal(self, **kwargs: Any) -> dict[str, Any]:
        self.seal_calls.append(dict(kwargs))
        return {"job_id": "job-acceptance", "status": "publishing"}

    def get_job_status(self, job_id: str) -> dict[str, Any]:
        self.polls += 1
        return {"job_id": job_id, "status": self._status}


def test_rb4_publish_four_level_happy_path(relay_url: str, tmp_path: Path) -> None:
    """Four-level order, approver publish through the fake relay -> PUBLISHED.

    KNOWN RED at ec08d1d (Atlas acceptance 2026-12-10): the fake relay rejects every
    seal(publish=true, folders=[...]) with 400 invalid_folders. Root cause in
    fakes/version_relay.py seal_version: _layer_record() inserts the layer into
    state.versions, then `if target in state.versions` treats the 3-level layer as a
    version record. The real relay accepts folders[] with a 3-level layer
    (sealFolders in apiv1_phase1.go). Suggested fake fix: reject only when
    target.count("/") != 2. Product code is not changed by this acceptance run.
    """
    reset_relay(relay_url)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V5-happy", FILES)
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    run_ingest_and_seal(store, oid, relay, work_root=work, actor=ACTOR, audit=audit)
    done = approve_and_publish(
        store,
        oid,
        relay,
        user=APPROVER,
        confirm_version_name="DEMO-ABC-V5-happy",
        audit=audit,
        sleep_fn=lambda _: None,
    )
    assert done.stage == Stage.PUBLISHED, f"{done.reason_code}: {done.reason_message}"


@pytest.mark.parametrize(
    "status,reason",
    [("failed", "PUBLISH_FAILED"), ("blocked", "PUBLISH_BLOCKED"), ("weird", "PUBLISH_WEIRD")],
)
def test_rb4_5_job_failed_or_unknown_needs_action(
    relay_url: str, tmp_path: Path, status: str, reason: str
) -> None:
    reset_relay(relay_url)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    version = f"DEMO-ABC-V5-{status}"
    oid = ingest_order(store, work, version, FILES)
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    run_ingest_and_seal(store, oid, relay, work_root=work, actor=ACTOR, audit=audit)

    job_relay = _JobStatus(base_url=relay_url, token=RELAY_FULL, status=status)
    done = approve_and_publish(
        store,
        oid,
        job_relay,
        user=APPROVER,
        confirm_version_name=version,
        audit=audit,
        sleep_fn=lambda _: None,
    )
    assert done.stage == Stage.NEEDS_ACTION
    assert done.reason_code == reason
    assert job_relay.polls == 1  # immediately, no polling loop


# --- 6. concurrent material check + 429 -----------------------------------------


class _Together(BaseHTTPMiddleware):
    """Lets requests through in full groups only, so that the speed of the machine does not matter."""

    size = 1  # how many must be inside at the same moment
    grouped = 0  # for this many requests; the last modules cannot fill a group
    came = now = peak = 0
    short = False  # a group was not filled

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        cls = _Together
        if request.url.path == "/api/v1/user":  # the check of the token, before the modules
            return await call_next(request)
        cls.came += 1
        cls.now += 1
        cls.peak = max(cls.peak, cls.now)
        try:
            if cls.came <= cls.grouped:
                full = ((cls.came - 1) // cls.size + 1) * cls.size
                deadline = time.monotonic() + 5
                while cls.came < full and not cls.short:
                    cls.short = time.monotonic() > deadline
                    await asyncio.sleep(0.005)
            return await call_next(request)
        finally:
            cls.now -= 1

    @classmethod
    def expect(cls, size: int, grouped: int) -> None:
        cls.size, cls.grouped, cls.came, cls.now, cls.peak, cls.short = size, grouped, 0, 0, 0, False


def _material_order(store: Any, version: str, entries: list[dict[str, Any]]) -> str:
    order = store.create_order(version_name=version, actor=ACTOR)
    store.update_plan(order.id, plan={"entries": entries}, actor=ACTOR)
    walk(store, order.id, Stage.COLLECT_PLAN, Stage.CHECK_MATERIALS)
    return order.id


def _entries(bad_manual: set[int] | None = None) -> list[dict[str, Any]]:
    bad = bad_manual or set()
    return [
        {
            "module": f"mod{i}",
            "repo": "demo-org/demo-core",
            "branch": "release/b44",
            "commit": "1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "manual_path": "docs/missing.md" if i in bad else "docs/manual-core.md",
            "sql_flag": True,
        }
        for i in range(10)
    ]


def test_rb4_6_materials_concurrent_and_ordered(tmp_path: Path) -> None:
    app = create_code_repo_app()
    app.add_middleware(_Together)
    with serve(app) as url:
        store, audit = make_store(tmp_path)
        client = CodeRepoClient(base_url=url, token=VALID_DEMO_TOKEN)

        oid_serial = _material_order(store, "DEMO-ABC-V6-serial", _entries())
        _Together.expect(1, 0)
        serial = run_check_materials(
            store, oid_serial, client, actor=ACTOR, audit=audit, max_workers=1
        )
        assert serial.stage == Stage.BUILD
        assert _Together.peak == 1 and _Together.came == 50

        oid_par = _material_order(store, "DEMO-ABC-V6-parallel", _entries())
        # Four workers take 4 + 4 + 2 modules of five requests each: the first 40 come in fours.
        _Together.expect(4, 40)
        parallel = run_check_materials(
            store, oid_par, client, actor=ACTOR, audit=audit, max_workers=4
        )
        assert parallel.stage == Stage.BUILD
        assert parallel.plan["material_check"]["checked_count"] == 10
        assert _Together.peak == 4 and not _Together.short and _Together.came == 50

        _Together.expect(1, 0)
        # Issues come back in plan order even though entries run concurrently.
        oid_bad = _material_order(store, "DEMO-ABC-V6-bad", _entries(bad_manual={2, 5, 7}))
        bad = run_check_materials(store, oid_bad, client, actor=ACTOR, audit=audit, max_workers=4)
        assert bad.stage == Stage.NEEDS_ACTION
        assert [i["module"] for i in bad.evidence["issues"]] == ["mod2", "mod5", "mod7"]


def test_rb4_6_materials_429_retried(code_url: str, tmp_path: Path) -> None:
    control(code_url, "/__control/reset", {})
    control(
        code_url,
        "/__control/faults",
        {"rate_limit_429_remaining": 2, "retry_after_sec": 0},
    )
    store, audit = make_store(tmp_path)
    oid = _material_order(store, "DEMO-ABC-V6-429", _entries()[:1])
    waits: list[float] = []
    client = CodeRepoClient(
        base_url=code_url, token=VALID_DEMO_TOKEN, sleep_fn=waits.append
    )
    done = run_check_materials(store, oid, client, actor=ACTOR, audit=audit)
    assert done.stage == Stage.BUILD
    assert client.rate_limit_waits == [0, 0]
    assert waits == [0.0, 0.0]

    # 429 that never clears -> NEEDS_ACTION RATE_LIMITED with the attempt count.
    control(
        code_url,
        "/__control/faults",
        {"rate_limit_429_remaining": 50, "retry_after_sec": 0},
    )
    oid2 = _material_order(store, "DEMO-ABC-V6-429b", _entries()[:1])
    client2 = CodeRepoClient(
        base_url=code_url, token=VALID_DEMO_TOKEN, max_retries=2, sleep_fn=lambda _: None
    )
    done2 = run_check_materials(store, oid2, client2, actor=ACTOR, audit=audit)
    assert done2.stage == Stage.NEEDS_ACTION
    assert done2.reason_code == "RATE_LIMITED"
    assert done2.evidence["attempts"] == 3
    control(code_url, "/__control/reset", {})


# --- 7. contract smoke guard (real-binary run is manual evidence) ---------------


def test_rb4_7_contract_smoke_loopback_only() -> None:
    path = Path(__file__).resolve().parents[1] / "tools" / "contract_smoke.py"
    spec = importlib.util.spec_from_file_location("contract_smoke", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._loopback_only("http://127.0.0.1:18080")
    with pytest.raises(SystemExit):
        module._loopback_only("http://192.0.2.10:18080")
    # publish=true is never sent by the smoke script.
    assert '"publish": True' not in path.read_text(encoding="utf-8")
    assert "publish=True" not in path.read_text(encoding="utf-8").replace(
        "publish=true is NEVER sent", ""
    )


def test_rb4_status_endpoint_shape(relay_url: str) -> None:
    reset_relay(relay_url)
    relay = VersionRelayClient(base_url=relay_url, token=RELAY_FULL)
    status = relay.get_relay_status()
    assert status["api_version"] == "1.1"
