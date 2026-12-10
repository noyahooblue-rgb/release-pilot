"""Atlas focus tests for wygc2mmp #467 (P1-2/P1-3/P2-7/set-credential no-echo)."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from pilot.__main__ import main
from pilot.core.config import PilotConfig
from pilot.core.credential_provider import StaticCredentialProvider
from pilot.core.credentials import CredentialPayload
from pilot.core.pipeline import PipelineRunner
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import InvalidTransitionError, Stage
from pilot.steps.ingest_and_publish import approve_and_publish, run_ingest_and_seal
from tests.rb_acceptance_helpers import (
    ACTOR,
    RELAY_FULL,
    CountingRelay,
    ingest_order,
    make_store,
    reset_relay,
    serve,
)

FILES = {"01_app/app.jar": b"jar-bytes", "02_cfg/app.yaml": b"cfg: 1\n"}


@pytest.fixture()
def relay_url() -> Any:
    from fakes.version_relay import create_version_relay_app

    with serve(create_version_relay_app()) as url:
        yield url


def _runner(tmp_path: Path, creds: StaticCredentialProvider) -> PipelineRunner:
    store, audit = make_store(tmp_path)
    return PipelineRunner(
        config=PilotConfig(data_dir=tmp_path / "data"),
        store=store,
        credentials=creds,
        redactor=SecretRedactor(),
        audit=audit,
    )


def test_p1_2_address_change_no_restart_and_global_peak_le_2(tmp_path: Path) -> None:
    creds = StaticCredentialProvider(
        {
            "version_relay": CredentialPayload(
                system="version_relay", username="demo", secret=RELAY_FULL, endpoint="http://127.0.0.1:18001"
            )
        }
    )
    runner = _runner(tmp_path, creds)
    first = runner.relay_client()
    assert first._base_url == "http://127.0.0.1:18001"
    # Settings page changes the address; no restart.
    creds._creds["version_relay"] = CredentialPayload(
        system="version_relay", username="demo", secret=RELAY_FULL, endpoint="http://127.0.0.1:18002"
    )
    second = runner.relay_client()
    assert second is not first
    assert second._base_url == "http://127.0.0.1:18002"
    # Both addresses ingest at once: shared semaphore caps global peak at 2.
    peak = 0
    lock = threading.Lock()
    active = 0

    def hold(client: Any) -> None:
        nonlocal peak, active
        with client.ingest_slot():
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.25)
            with lock:
                active -= 1

    threads = [
        threading.Thread(target=hold, args=(c,))
        for c in (first, second, first, second, second)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert peak <= 2
    runner.close()


def test_p1_3_approve_and_publish_two_person_audit_no_repeat(
    relay_url: str, tmp_path: Path
) -> None:
    from pilot.core.auth import UserSession

    reset_relay(relay_url)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V4.0", FILES)
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    run_ingest_and_seal(store, oid, relay, work_root=work, actor=ACTOR, audit=audit)
    assert store.get_order(oid).stage == Stage.PENDING_APPROVAL
    opener = UserSession(username=ACTOR, role="approver", expires_at="2999-01-01T00:00:00Z")
    # Two-person: opener cannot approve own order (switch on by default).
    with pytest.raises(PermissionError):
        approve_and_publish(
            store, oid, relay, user=opener, confirm_version_name="DEMO-ABC-V4.0", audit=audit
        )
    assert store.get_order(oid).stage == Stage.PENDING_APPROVAL
    approver = UserSession(username="demo-approver", role="approver", expires_at="2999-01-01T00:00:00Z")
    done = approve_and_publish(
        store, oid, relay, user=approver, confirm_version_name="DEMO-ABC-V4.0", audit=audit
    )
    assert done.stage == Stage.PUBLISHED
    assert done.plan.get("approval", {}).get("approved_by") == "demo-approver"
    publishes = [c for c in relay.seal_calls if c.get("publish")]
    assert len(publishes) == 1
    # Repeat call: refused, no second publish.
    with pytest.raises((InvalidTransitionError, ValueError)):
        approve_and_publish(
            store, oid, relay, user=approver, confirm_version_name="DEMO-ABC-V4.0", audit=audit
        )
    assert len([c for c in relay.seal_calls if c.get("publish")]) == 1


def test_p1_3_publishing_state_raises_no_repeat(relay_url: str, tmp_path: Path) -> None:
    from pilot.core.auth import UserSession

    reset_relay(relay_url)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V4.1", FILES)
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    run_ingest_and_seal(store, oid, relay, work_root=work, actor=ACTOR, audit=audit)
    store.transition(oid, Stage.PUBLISHING, actor=ACTOR)
    approver = UserSession(username="demo-approver", role="approver", expires_at="2999-01-01T00:00:00Z")
    with pytest.raises((InvalidTransitionError, ValueError)):
        approve_and_publish(
            store, oid, relay, user=approver, confirm_version_name="DEMO-ABC-V4.1", audit=audit
        )
    assert [c for c in relay.seal_calls if c.get("publish")] == []


def test_p2_7_code_repo_client_closed_after_step(tmp_path: Path) -> None:
    creds = StaticCredentialProvider(
        {
            "code_repo": CredentialPayload(
                system="code_repo", username="demo", secret="demo-token", endpoint="http://127.0.0.1:18003"
            )
        }
    )
    runner = _runner(tmp_path, creds)
    opened: list[Any] = []
    runner._step_local.opened = opened
    client = runner.code_repo_client()
    http = client._http()
    assert not http.is_closed
    # Simulate PipelineRunner.run() finally-block closing step clients.
    for c in opened:
        c.close()
    assert http.is_closed
    assert client._client is None


def test_set_credential_secret_argv_not_echoed(tmp_path: Path, capsys: Any) -> None:
    code = main(
        [
            "set-credential",
            "--data-dir",
            str(tmp_path / "data"),
            "--system",
            "build_platform",
            "--secret=FAKE-ARGV-SECRET",
        ]
    )
    assert code == 2
    captured = capsys.readouterr()
    assert "FAKE-ARGV-SECRET" not in captured.out + captured.err
