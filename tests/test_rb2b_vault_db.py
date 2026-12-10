"""RB2b (P1-RP5 / RP-O3): credential vault bound to the service account, atomic and locked writes,
DPAPI with application entropy, one-command credential setup, persistent SQLite connections."""

from __future__ import annotations

import io
import os
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

import pilot.core.credentials as credmod
from pilot.__main__ import main
from pilot.core.audit import AuditLogger
from pilot.core.credentials import (
    CredentialAccountMismatchError,
    CredentialStore,
    FernetFileBackend,
)
from pilot.core.db import Database
from pilot.core.sanitize import SecretRedactor

SYSTEMS = ("asset_platform", "code_repo", "build_platform", "version_relay")


def _store(path: Path) -> CredentialStore:
    return CredentialStore(path, SecretRedactor(), backend=FernetFileBackend(path / ".master.key"))


# --- vault -----------------------------------------------------------------------------------


def test_concurrent_writes_lose_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path / "creds")
    barrier = threading.Barrier(len(SYSTEMS) * 2)

    def put(system: str, n: int) -> None:
        barrier.wait()
        store.set_credential(system, secret=f"FAKE-SECRET-{system}-{n}", actor="t")

    threads = [threading.Thread(target=put, args=(s, n)) for s in SYSTEMS for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    configured = {m.system for m in store.list_meta() if m.configured}
    assert configured == set(SYSTEMS)


def test_failed_replace_keeps_the_old_vault_and_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path / "creds")
    store.set_credential("code_repo", secret="FAKE-OLD-SECRET", actor="t")
    before = (tmp_path / "creds" / "vault.enc.json").read_bytes()

    def boom(src: object, dst: object) -> None:
        raise OSError("simulated crash between write and rename")

    monkeypatch.setattr(credmod.os, "replace", boom)
    with pytest.raises(OSError):
        store.set_credential("code_repo", secret="FAKE-NEW-SECRET", actor="t")
    monkeypatch.undo()

    assert (tmp_path / "creds" / "vault.enc.json").read_bytes() == before
    leftovers = [p.name for p in (tmp_path / "creds").iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    cred = store.get_secret("code_repo")
    assert cred is not None and cred.secret == "FAKE-OLD-SECRET"


def test_vault_entry_records_the_account_and_refuses_another_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(credmod, "current_account", lambda: "DEMO\\svc-pilot")
    store = _store(tmp_path / "creds")
    store.set_credential("version_relay", secret="FAKE-RELAY-TOKEN", actor="t")
    assert store.list_meta()[-1].account == "DEMO\\svc-pilot"

    monkeypatch.setattr(credmod, "current_account", lambda: "DEMO\\someone-else")
    with pytest.raises(CredentialAccountMismatchError) as err:
        store.get_secret("version_relay")
    msg = str(err.value)
    assert "DEMO\\svc-pilot" in msg and "DEMO\\someone-else" in msg
    assert "FAKE-RELAY-TOKEN" not in msg


def test_store_opens_when_another_account_wrote_some_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(credmod, "current_account", lambda: "DEMO\\admin-desk")
    _store(tmp_path / "creds").set_credential("code_repo", secret="FAKE-REPO", actor="t")
    monkeypatch.setattr(credmod, "current_account", lambda: "DEMO\\svc-pilot")
    store = _store(tmp_path / "creds")  # must not raise while registering existing secrets
    assert [m.system for m in store.list_meta() if m.configured] == ["code_repo"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_master_key_is_created_private_and_once(tmp_path: Path) -> None:
    key = tmp_path / "creds" / ".master.key"
    backends: list[FernetFileBackend] = []
    barrier = threading.Barrier(6)

    def make() -> None:
        barrier.wait()
        backends.append(FernetFileBackend(key))

    threads = [threading.Thread(target=make) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert (key.stat().st_mode & 0o777) == 0o600
    blob = backends[0].encrypt(b"x")
    assert all(b.decrypt(blob) == b"x" for b in backends)


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows only")
def test_dpapi_uses_application_entropy_and_reads_old_blobs() -> None:
    backend = credmod.WindowsDPAPIBackend()
    blob = backend.encrypt(b"FAKE-DPAPI")
    with pytest.raises(OSError):
        credmod._dpapi_unprotect(blob, entropy=None)
    assert backend.decrypt(blob) == b"FAKE-DPAPI"
    legacy = credmod._dpapi_protect(b"FAKE-LEGACY", entropy=None)
    assert backend.decrypt(legacy) == b"FAKE-LEGACY"


def test_set_credential_command_reads_the_secret_from_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(credmod, "current_account", lambda: "DEMO\\svc-pilot")
    monkeypatch.setattr(sys, "stdin", io.StringIO("FAKE-CLI-SECRET\n"))
    data = tmp_path / "data"
    rc = main(
        ["set-credential", "--data-dir", str(data), "--system", "build_platform",
         "--username", "bot", "--endpoint", "http://127.0.0.1:9003"]
    )
    out = capsys.readouterr()
    assert rc == 0
    assert "FAKE-CLI-SECRET" not in out.out + out.err
    assert "DEMO\\svc-pilot" in out.out
    store = CredentialStore(data / "credentials", SecretRedactor())
    cred = store.get_secret("build_platform")
    assert cred is not None and cred.secret == "FAKE-CLI-SECRET" and cred.username == "bot"

    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert main(["set-credential", "--data-dir", str(data), "--system", "build_platform"]) == 2


# --- database ----------------------------------------------------------------------------------


def _sync(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA synchronous").fetchone()[0])


def test_connections_are_reused_per_thread(tmp_path: Path) -> None:
    db = Database(tmp_path / "p.db")
    with db.read() as a:
        pass
    with db.transaction() as b:
        pass
    with db.read() as c:
        pass
    assert a is b is c
    other: list[sqlite3.Connection] = []

    def grab() -> None:
        with db.read() as conn:
            other.append(conn)

    t = threading.Thread(target=grab)
    t.start()
    t.join()
    assert other[0] is not a
    db.close()


def test_state_writes_are_full_sync_and_reads_and_audit_are_normal(tmp_path: Path) -> None:
    db = Database(tmp_path / "p.db")
    with db.transaction() as conn:
        assert _sync(conn) == 2  # FULL: external_ref and stage must survive a power cut
    with db.transaction(durable=False) as conn:
        assert _sync(conn) == 1  # NORMAL
    with db.read() as conn:
        assert _sync(conn) == 1
    db.close()


def test_standalone_audit_record_uses_a_non_durable_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "p.db")
    seen: list[bool] = []
    real = db.transaction

    def spy(durable: bool = True):  # type: ignore[no-untyped-def]
        seen.append(durable)
        return real(durable=durable)

    monkeypatch.setattr(db, "transaction", spy)
    AuditLogger(db, SecretRedactor()).record("login", actor="t", action="login_failed")
    assert seen == [False]
    db.close()


def test_a_failed_transaction_rolls_back_and_the_connection_stays_usable(tmp_path: Path) -> None:
    db = Database(tmp_path / "p.db")
    with pytest.raises(RuntimeError), db.transaction() as conn:
        conn.execute(
            "INSERT INTO users (username, role, password_hash, salt, created_at, updated_at) "
            "VALUES ('u', 'operator', 'h', 's', 't', 't')"
        )
        raise RuntimeError("abort")
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(1) FROM users").fetchone()[0] == 0
        assert not conn.in_transaction
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO users (username, role, password_hash, salt, created_at, updated_at) "
            "VALUES ('u', 'operator', 'h', 's', 't', 't')"
        )
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(1) FROM users").fetchone()[0] == 1
    db.close()


def test_nested_transaction_is_refused_instead_of_deadlocking(tmp_path: Path) -> None:
    db = Database(tmp_path / "p.db")
    with pytest.raises(RuntimeError, match="nested"), db.transaction(), db.transaction():
        pass
    with db.transaction() as conn:  # still usable
        conn.execute("SELECT 1")
    db.close()
