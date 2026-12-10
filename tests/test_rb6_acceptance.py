"""RB6 acceptance (PR #17, ec08d1d): same-machine handoff claim, HTTP fallback.

Criteria (Claude's acceptance list, Atlas run 2026-12-10), emphasis on the read-only
handoff file:
1. everything claimed: PUT = 0, complete passes, handoff dir left with no files
2. handoff not opened (409): HTTP fallback byte-identical, evidence disabled=true
3. symlink / hard link / cross-volume / path escape refused: fallback or failure,
   never claim an external file
4. modifying the source after claim does not affect what was ingested
5. leftover from the same attempt is cleared and rewritten
6. Windows read-only does not block rename / complete / cleanup (proven by windows CI)
7. 256MB handoff vs HTTP timing (env-gated: RB_BENCH_256=1, environment labelled)
8. existing suite green: the full pytest run itself.

Plus the handoff invariants: O_EXCL create, fsync before claim, read-only before claim,
never touch the path after a successful claim, fallback removes our copy, session
errors propagate instead of falling back.
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from fakes.version_relay import create_version_relay_app
from pilot.adapters.version_relay import RelayConflictError
from pilot.core.state_machine import Stage
from pilot.steps.handoff import (
    HandoffPathError,
    HandoffSender,
    _copy_durable_readonly,
    _remove,
)
from pilot.steps.ingest_and_publish import run_ingest_and_seal
from tests.rb_acceptance_helpers import (
    ACTOR,
    LAYER,
    RELAY_FULL,
    CountingRelay,
    control,
    ingest_order,
    make_store,
    relay_audit,
    reset_relay,
    serve,
)

FILES = {
    "01_app/app.jar": b"DEMO jar bytes" * 128,
    "02_sql/001.sql": b"CREATE TABLE demo (id INT);\n",
    "03_doc/readme.txt": b"readme\n",
}


@pytest.fixture(scope="module")
def relay_url() -> Iterator[str]:
    with serve(create_version_relay_app()) as url:
        yield url


def _open_handoff(relay_url: str, handoff_dir: Path) -> None:
    handoff_dir.mkdir(parents=True, exist_ok=True)
    control(relay_url, "/__control/handoff", {"handoff_dir": str(handoff_dir)})


def _leftover_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink())


def _version_files(relay: CountingRelay, version: str) -> dict[str, str]:
    return dict(relay.get_version_status(f"{LAYER}/{version}")["files"])


def _expected_sha(files: dict[str, bytes]) -> dict[str, str]:
    return {rel: hashlib.sha256(data).hexdigest() for rel, data in files.items()}


# --- 1. all claimed -------------------------------------------------------------


def test_rb6_1_all_claimed_zero_put(relay_url: str, tmp_path: Path) -> None:
    reset_relay(relay_url)
    handoff_dir = tmp_path / "handoff"
    _open_handoff(relay_url, handoff_dir)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V1.0", FILES)
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    done = run_ingest_and_seal(
        store, oid, relay, work_root=work, actor=ACTOR, audit=audit, handoff_dir=handoff_dir
    )
    assert done.stage == Stage.PENDING_APPROVAL
    assert relay.put_calls == 0
    assert relay.claim_calls == len(FILES)
    evidence = done.plan["ingest"]["handoff"]
    assert evidence == {"claimed": len(FILES), "disabled": False, "fallbacks": []}
    assert _leftover_files(handoff_dir) == []
    assert _version_files(relay, "DEMO-ABC-V1.0") == _expected_sha(FILES)
    claims = [e for e in relay_audit(relay_url) if e["endpoint"] == "POST /api/v1/ingest/claim"]
    assert len(claims) == len(FILES)


# --- 2. disabled -> HTTP fallback, byte-identical --------------------------------


def test_rb6_2_disabled_falls_back_http_identical(relay_url: str, tmp_path: Path) -> None:
    # Baseline: pure HTTP.
    reset_relay(relay_url)
    store, audit = make_store(tmp_path / "base")
    work = tmp_path / "base" / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V2.0", FILES)
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    base = run_ingest_and_seal(store, oid, relay, work_root=work, actor=ACTOR, audit=audit)
    assert base.stage == Stage.PENDING_APPROVAL
    base_sha = base.plan["ingest"]["layer_manifest_sha256"]
    assert relay.put_calls == len(FILES)

    # Handoff configured locally, relay has it closed: 409 -> HTTP for the whole order.
    reset_relay(relay_url)
    store2, audit2 = make_store(tmp_path / "fb")
    work2 = tmp_path / "fb" / "work"
    handoff_dir = tmp_path / "fb" / "handoff"
    handoff_dir.mkdir(parents=True)
    oid2 = ingest_order(store2, work2, "DEMO-ABC-V2.0", FILES)
    relay2 = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    done = run_ingest_and_seal(
        store2, oid2, relay2, work_root=work2, actor=ACTOR, audit=audit2, handoff_dir=handoff_dir
    )
    assert done.stage == Stage.PENDING_APPROVAL
    evidence = done.plan["ingest"]["handoff"]
    assert evidence["disabled"] is True
    assert evidence["claimed"] == 0
    assert evidence["fallbacks"][0]["code"] == "handoff_disabled"
    # Only the first file attempted a claim; the rest went straight to HTTP.
    assert relay2.claim_calls == 1
    assert relay2.put_calls == len(FILES)
    assert done.plan["ingest"]["layer_manifest_sha256"] == base_sha
    assert _version_files(relay2, "DEMO-ABC-V2.0") == _expected_sha(FILES)
    assert _leftover_files(handoff_dir) == []  # our refused copy was removed


# --- 3. links / escape / cross-volume --------------------------------------------


def test_rb6_3_symlink_component_rejected_falls_back(relay_url: str, tmp_path: Path) -> None:
    reset_relay(relay_url)
    handoff_dir = tmp_path / "handoff"
    _open_handoff(relay_url, handoff_dir)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V3.0", FILES)
    # Pre-plant a symlink where the 01_app directory of this attempt would be,
    # pointing at another directory inside the handoff root.
    elsewhere = handoff_dir / "elsewhere"
    elsewhere.mkdir(parents=True)
    attempt_dir = handoff_dir / oid / "1"
    attempt_dir.mkdir(parents=True)
    try:
        (attempt_dir / "01_app").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation not permitted on this host")
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    done = run_ingest_and_seal(
        store, oid, relay, work_root=work, actor=ACTOR, audit=audit, handoff_dir=handoff_dir
    )
    assert done.stage == Stage.PENDING_APPROVAL
    evidence = done.plan["ingest"]["handoff"]
    assert evidence["claimed"] == len(FILES) - 1
    assert {"file": "01_app/app.jar", "code": "handoff_rejected"} in evidence["fallbacks"]
    assert relay.put_calls == 1  # only the rejected file went over HTTP
    assert _version_files(relay, "DEMO-ABC-V3.0") == _expected_sha(FILES)
    assert _leftover_files(elsewhere) == []  # fallback removed our copy


def test_rb6_3_symlink_to_external_file_never_touched(relay_url: str, tmp_path: Path) -> None:
    reset_relay(relay_url)
    handoff_dir = tmp_path / "handoff"
    _open_handoff(relay_url, handoff_dir)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V3.1", FILES)
    sentinel = tmp_path / "outside-sentinel.bin"
    sentinel.write_bytes(b"SENTINEL-DO-NOT-TOUCH")
    dest_dir = handoff_dir / oid / "1" / "01_app"
    dest_dir.mkdir(parents=True)
    try:
        (dest_dir / "app.jar").symlink_to(sentinel)
    except OSError:
        pytest.skip("symlink creation not permitted on this host")
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    # The resolved destination leaves the handoff root: refused before any copy,
    # so the external file is neither written through nor claimed.
    with pytest.raises(HandoffPathError):
        run_ingest_and_seal(
            store, oid, relay, work_root=work, actor=ACTOR, audit=audit, handoff_dir=handoff_dir
        )
    assert sentinel.read_bytes() == b"SENTINEL-DO-NOT-TOUCH"
    assert relay.claim_calls == 0
    assert relay.put_calls == 0
    assert store.get_order(oid).stage == Stage.INGEST


def test_rb6_3_destination_escape_refused(tmp_path: Path) -> None:
    sender = HandoffSender(root=tmp_path / "handoff")
    with pytest.raises(HandoffPathError):
        sender.destination("../../escape", 1, "a.txt")
    with pytest.raises(HandoffPathError):
        sender.destination("ref", 1, "../../../escape.txt")
    dest, rel = sender.destination("ref", 2, "01_app/app.jar")
    assert rel == "ref/2/01_app/app.jar"
    assert dest.parent.name == "01_app"


class _HardlinkBeforeClaim(CountingRelay):
    """Create a second hard link to our copy just before claiming (nlink becomes 2)."""

    def __init__(self, *args: Any, handoff_dir: Path, order_id: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._dest = handoff_dir / order_id / "1" / "01_app" / "app.jar"
        self.linked = False

    def claim_ingest_file(self, **kwargs: Any) -> dict[str, Any]:
        if not self.linked and kwargs["file_rel"] == "01_app/app.jar":
            os.link(self._dest, self._dest.with_suffix(".hardlink"))
            self.linked = True
        return super().claim_ingest_file(**kwargs)


def test_rb6_3_hardlink_rejected_falls_back(relay_url: str, tmp_path: Path) -> None:
    reset_relay(relay_url)
    handoff_dir = tmp_path / "handoff"
    _open_handoff(relay_url, handoff_dir)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V3.2", FILES)
    relay = _HardlinkBeforeClaim(
        base_url=relay_url, token=RELAY_FULL, handoff_dir=handoff_dir, order_id=oid
    )
    try:
        done = run_ingest_and_seal(
            store, oid, relay, work_root=work, actor=ACTOR, audit=audit, handoff_dir=handoff_dir
        )
    except OSError:
        pytest.skip("hard link creation not permitted on this host")
    assert done.stage == Stage.PENDING_APPROVAL
    evidence = done.plan["ingest"]["handoff"]
    assert {"file": "01_app/app.jar", "code": "handoff_rejected"} in evidence["fallbacks"]
    assert relay.put_calls == 1
    assert _version_files(relay, "DEMO-ABC-V3.2") == _expected_sha(FILES)
    # Our copy at the claim path was removed by the fallback; only the test's own
    # extra link remains, and it holds our bytes, not an external file's.
    dest = handoff_dir / oid / "1" / "01_app" / "app.jar"
    assert not dest.exists()
    extra = dest.with_suffix(".hardlink")
    assert extra.read_bytes() == FILES["01_app/app.jar"]
    _remove(extra)


class _ClaimDisabled:
    """Stub relay answering what a cross-volume / unconfigured relay answers."""

    def claim_ingest_file(self, **kwargs: Any) -> dict[str, Any]:
        raise RelayConflictError(
            "中转站状态冲突：同机交接未开启", status_code=409, code="handoff_disabled"
        )


def test_rb6_3_cross_volume_disabled_code_falls_back(tmp_path: Path) -> None:
    # A real second volume is not available in CI/sandbox; the relay reports
    # cross-volume exactly as handoff_disabled, which is the path proven here
    # (and end-to-end in test_rb6_2). The copy must be removed, sender disabled.
    handoff_dir = tmp_path / "handoff"
    source = tmp_path / "src.bin"
    source.write_bytes(b"payload")
    sender = HandoffSender(root=handoff_dir)
    sent = sender.send(
        _ClaimDisabled(),  # type: ignore[arg-type]
        session_id="s1",
        client_ref="ref",
        attempt_no=1,
        rel="a.bin",
        source=source,
    )
    assert sent is False
    assert sender.disabled is True
    assert _leftover_files(handoff_dir) == []


def test_rb6_3_leftover_hardlink_to_external_not_written_through(
    relay_url: str, tmp_path: Path
) -> None:
    reset_relay(relay_url)
    handoff_dir = tmp_path / "handoff"
    _open_handoff(relay_url, handoff_dir)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V3.3", FILES)
    sentinel = tmp_path / "external.bin"
    sentinel.write_bytes(b"EXTERNAL-ORIGINAL")
    dest = handoff_dir / oid / "1" / "01_app" / "app.jar"
    dest.parent.mkdir(parents=True)
    try:
        os.link(sentinel, dest)  # leftover sharing an inode with an external file
    except OSError:
        pytest.skip("hard link creation not permitted on this host")
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    done = run_ingest_and_seal(
        store, oid, relay, work_root=work, actor=ACTOR, audit=audit, handoff_dir=handoff_dir
    )
    assert done.stage == Stage.PENDING_APPROVAL
    assert relay.put_calls == 0  # unlinked, recreated O_EXCL, claimed
    assert sentinel.read_bytes() == b"EXTERNAL-ORIGINAL"  # never written through
    assert _version_files(relay, "DEMO-ABC-V3.3") == _expected_sha(FILES)


# --- 4. source changed after claim ------------------------------------------------


class _MutateSourceAfterClaim(CountingRelay):
    def __init__(self, *args: Any, source: Path, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._source = source
        self.mutated = False

    def claim_ingest_file(self, **kwargs: Any) -> dict[str, Any]:
        result = super().claim_ingest_file(**kwargs)
        if kwargs["file_rel"] == "01_app/app.jar" and not self.mutated:
            data = self._source.read_bytes()
            self._source.write_bytes(b"X" * len(data))  # same size, different bytes
            self.mutated = True
        return result


def test_rb6_4_source_change_after_claim_no_effect(relay_url: str, tmp_path: Path) -> None:
    reset_relay(relay_url)
    handoff_dir = tmp_path / "handoff"
    _open_handoff(relay_url, handoff_dir)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V4.0", FILES)
    source = work / f"pkg_{oid}" / "01_app" / "app.jar"
    relay = _MutateSourceAfterClaim(base_url=relay_url, token=RELAY_FULL, source=source)
    done = run_ingest_and_seal(
        store, oid, relay, work_root=work, actor=ACTOR, audit=audit, handoff_dir=handoff_dir
    )
    assert relay.mutated is True
    assert done.stage == Stage.PENDING_APPROVAL  # complete re-hash passed on claimed bytes
    assert _version_files(relay, "DEMO-ABC-V4.0") == _expected_sha(FILES)


# --- 5. same-attempt leftover ------------------------------------------------------


def test_rb6_5_same_attempt_leftover_cleared_and_rewritten(
    relay_url: str, tmp_path: Path
) -> None:
    reset_relay(relay_url)
    handoff_dir = tmp_path / "handoff"
    _open_handoff(relay_url, handoff_dir)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V5.0", FILES)
    for rel in FILES:  # read-only leftovers with wrong content from an interrupted run
        dest = handoff_dir / oid / "1" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"STALE")
        os.chmod(dest, stat.S_IREAD)
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    done = run_ingest_and_seal(
        store, oid, relay, work_root=work, actor=ACTOR, audit=audit, handoff_dir=handoff_dir
    )
    assert done.stage == Stage.PENDING_APPROVAL
    assert relay.put_calls == 0
    assert done.plan["ingest"]["handoff"]["claimed"] == len(FILES)
    assert _leftover_files(handoff_dir) == []
    assert _version_files(relay, "DEMO-ABC-V5.0") == _expected_sha(FILES)


# --- 6. read-only does not block rename / cleanup (windows CI proves it) -----------


def test_rb6_6_readonly_rename_and_cleanup(tmp_path: Path) -> None:
    source = tmp_path / "src.bin"
    source.write_bytes(b"payload" * 1024)
    dest = tmp_path / "handoff" / "ref" / "1" / "a.bin"
    _copy_durable_readonly(source, dest)
    mode = dest.stat().st_mode
    assert not (mode & stat.S_IWRITE)  # read-only before any claim
    renamed = dest.with_name("a.bin.renamed")
    os.rename(dest, renamed)  # what the relay does on claim
    assert renamed.read_bytes() == source.read_bytes()
    _remove(renamed)  # fallback/cleanup path chmods first
    assert not renamed.exists()
    print(f"\nreadonly rename/cleanup ok on {sys.platform}")


# --- invariants: O_EXCL, fsync, read-only timing, claim-then-never-touch -----------


def test_rb6_invariants_oexcl_fsync_readonly_before_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    real_open, real_fsync = os.open, os.fsync

    def spy_open(path: Any, flags: int, mode: int = 0o777) -> int:
        if flags & os.O_CREAT:
            events.append(f"open_excl={bool(flags & os.O_EXCL)}")
        return real_open(path, flags, mode)

    def spy_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "fsync", spy_fsync)

    handoff_dir = tmp_path / "handoff"
    source = tmp_path / "src.bin"
    source.write_bytes(b"durable payload")
    dest = handoff_dir / "ref" / "1" / "a.bin"

    class _Relay:
        def claim_ingest_file(self, **kwargs: Any) -> dict[str, Any]:
            events.append("claim")
            assert dest.read_bytes() == b"durable payload"
            assert not (dest.stat().st_mode & stat.S_IWRITE)  # already read-only
            os.rename(dest, dest.with_suffix(".claimed"))  # relay renames it away
            return {"claimed": True}

    sender = HandoffSender(root=handoff_dir)
    sent = sender.send(
        _Relay(),  # type: ignore[arg-type]
        session_id="s1",
        client_ref="ref",
        attempt_no=1,
        rel="a.bin",
        source=source,
    )
    assert sent is True
    assert events == ["open_excl=True", "fsync", "claim"]
    # After a successful claim the sender never touches the path again.
    assert not dest.exists()
    assert sender.claimed == 1


class _ClaimSessionSuperseded(CountingRelay):
    def claim_ingest_file(self, **kwargs: Any) -> dict[str, Any]:
        raise RelayConflictError(
            "中转站状态冲突：session superseded", status_code=409, code="session_superseded"
        )


def test_rb6_session_error_propagates_no_http_fallback(relay_url: str, tmp_path: Path) -> None:
    reset_relay(relay_url)
    handoff_dir = tmp_path / "handoff"
    _open_handoff(relay_url, handoff_dir)
    store, audit = make_store(tmp_path)
    work = tmp_path / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V6.0", FILES)
    relay = _ClaimSessionSuperseded(base_url=relay_url, token=RELAY_FULL)
    done = run_ingest_and_seal(
        store, oid, relay, work_root=work, actor=ACTOR, audit=audit, handoff_dir=handoff_dir
    )
    assert done.stage == Stage.NEEDS_ACTION
    assert done.reason_code == "session_superseded"
    assert relay.put_calls == 0  # session errors are not swallowed into HTTP fallback
    assert _leftover_files(handoff_dir) == []  # our copy was still removed


# --- 7. 256MB timing (env-gated; numbers + environment go in the report) ------------


@pytest.mark.skipif(
    os.environ.get("RB_BENCH_256") != "1", reason="256MB bench: set RB_BENCH_256=1"
)
def test_rb6_7_256mb_handoff_vs_http(relay_url: str, tmp_path: Path) -> None:
    size = 256 * 1024 * 1024
    block = hashlib.sha256(b"demo").digest() * (1024 * 1024 // 32)
    big = {"01_app/big.bin": block * 256}
    assert len(big["01_app/big.bin"]) == size

    reset_relay(relay_url)
    handoff_dir = tmp_path / "handoff"
    _open_handoff(relay_url, handoff_dir)
    store, audit = make_store(tmp_path / "ho")
    work = tmp_path / "ho" / "work"
    oid = ingest_order(store, work, "DEMO-ABC-V7-ho", big)
    relay = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    t0 = time.monotonic()
    done = run_ingest_and_seal(
        store, oid, relay, work_root=work, actor=ACTOR, audit=audit, handoff_dir=handoff_dir
    )
    handoff_sec = time.monotonic() - t0
    assert done.stage == Stage.PENDING_APPROVAL
    assert relay.put_calls == 0

    reset_relay(relay_url)
    store2, audit2 = make_store(tmp_path / "http")
    work2 = tmp_path / "http" / "work"
    oid2 = ingest_order(store2, work2, "DEMO-ABC-V7-http", big)
    relay2 = CountingRelay(base_url=relay_url, token=RELAY_FULL)
    t0 = time.monotonic()
    done2 = run_ingest_and_seal(store2, oid2, relay2, work_root=work2, actor=ACTOR, audit=audit2)
    http_sec = time.monotonic() - t0
    assert done2.stage == Stage.PENDING_APPROVAL
    print(
        f"\n256MB ingest+seal env={sys.platform} fake-relay loopback tmpfs/disk={tmp_path} "
        f"handoff={handoff_sec:.2f}s http={http_sec:.2f}s"
    )
