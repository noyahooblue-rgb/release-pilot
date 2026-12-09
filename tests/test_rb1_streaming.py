"""RB1 / P1-RP6, RP-O1, RP-O5: upload and packaging in constant memory, one HTTP client, 4 MiB
chunks, zip bomb limits."""

from __future__ import annotations

import hashlib
import inspect
import os
import tracemalloc
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from fakes.launcher import FakeCluster
from pilot.adapters.version_relay import DEFAULT_CHUNK_SIZE, VersionRelayClient
from pilot.steps.ingest_and_publish import run_ingest_and_seal
from pilot.steps.package_release import (
    PathTraversalError,
    ZipBombError,
    ZipLimits,
    safe_extract_zip,
    sha256_stream,
)

MIB = 1024 * 1024
RELAY_TOKEN = "demo-relay-full-token"


@pytest.fixture(scope="module")
def cluster() -> Any:
    with FakeCluster() as c:
        yield c


def _blob(path: Path, size: int) -> str:
    h = hashlib.sha256()
    with path.open("wb") as fh:
        remaining = size
        while remaining:
            part = os.urandom(min(MIB, remaining))
            fh.write(part)
            h.update(part)
            remaining -= len(part)
    return h.hexdigest()


def _client(cluster: FakeCluster) -> VersionRelayClient:
    return VersionRelayClient(base_url=cluster.urls["version_relay"], token=RELAY_TOKEN)


def _reset(cluster: FakeCluster) -> None:
    httpx.Client(trust_env=False).post(f"{cluster.urls['version_relay']}/__control/reset")


def _ingest(
    client: VersionRelayClient, file_path: Path, size: int, sha: str, tag: str
) -> dict[str, Any]:
    created = client.create_ingest(
        target_path=f"DEMO-PROJ/DEMO-BATCH/DEMO-ABC/DEMO-ABC-V1.2.3-2026010{tag}",
        idempotency_key=f"rb1-{tag}",
        files=[{"rel": "pkg/big.bin", "size": size, "sha256": sha}],
    )
    client.upload_file_resumable(
        session_id=created["session_id"], rel_path="pkg/big.bin", file_path=file_path
    )
    return client.complete_ingest(created["session_id"])


# --- upload -----------------------------------------------------------------------------------


def test_chunks_are_4_mib_by_default() -> None:
    assert DEFAULT_CHUNK_SIZE == 4 * MIB
    assert (
        inspect.signature(VersionRelayClient.upload_file_resumable).parameters["chunk_size"].default
        == 4 * MIB
    )
    assert inspect.signature(run_ingest_and_seal).parameters["chunk_size"].default == 4 * MIB


def test_upload_streams_and_never_loads_the_file(
    cluster: FakeCluster, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset(cluster)
    big = tmp_path / "big.bin"
    sha = _blob(big, 9 * MIB + 123)

    def forbidden(self: Path) -> bytes:
        raise AssertionError("the whole file must not be read into memory")

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    offsets: list[tuple[int, int]] = []
    original = VersionRelayClient.upload_file_chunk

    def spy(self: VersionRelayClient, **kw: Any) -> dict[str, Any]:
        offsets.append((kw["offset"], len(kw["chunk"])))
        return original(self, **kw)

    monkeypatch.setattr(VersionRelayClient, "upload_file_chunk", spy)
    with _client(cluster) as client:
        done = _ingest(client, big, 9 * MIB + 123, sha, "1")
    assert done["file_count"] == 1
    assert offsets == [(0, 4 * MIB), (4 * MIB, 4 * MIB), (8 * MIB, MIB + 123)]


def test_upload_can_resume_from_an_offset(cluster: FakeCluster, tmp_path: Path) -> None:
    _reset(cluster)
    big = tmp_path / "big.bin"
    size = 6 * MIB
    sha = _blob(big, size)
    with _client(cluster) as client:
        created = client.create_ingest(
            target_path="DEMO-PROJ/DEMO-BATCH/DEMO-ABC/DEMO-ABC-V1.2.3-20260102",
            idempotency_key="rb1-resume",
            files=[{"rel": "pkg/big.bin", "size": size, "sha256": sha}],
        )
        sid = created["session_id"]
        with big.open("rb") as fh:
            client.upload_file_chunk(
                session_id=sid, rel_path="pkg/big.bin", chunk=fh.read(4 * MIB), offset=0
            )
        end = client.upload_file_resumable(
            session_id=sid, rel_path="pkg/big.bin", file_path=big, start_offset=4 * MIB
        )
        assert end == size
        assert client.complete_ingest(sid)["file_count"] == 1


def test_upload_memory_stays_bounded(cluster: FakeCluster, tmp_path: Path) -> None:
    _reset(cluster)
    big = tmp_path / "big.bin"
    sha = _blob(big, 24 * MIB)
    with _client(cluster) as client:
        created = client.create_ingest(
            target_path="DEMO-PROJ/DEMO-BATCH/DEMO-ABC/DEMO-ABC-V1.2.3-20260103",
            idempotency_key="rb1-mem",
            files=[{"rel": "pkg/big.bin", "size": 24 * MIB, "sha256": sha}],
        )
        tracemalloc.start()
        try:
            client.upload_file_resumable(
                session_id=created["session_id"], rel_path="pkg/big.bin", file_path=big
            )
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert peak < 16 * MIB, f"peak {peak / MIB:.1f} MiB for a 24 MiB file"


def test_one_http_client_serves_every_call_and_honours_the_two_connection_cap(
    cluster: FakeCluster, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset(cluster)
    made: list[dict[str, Any]] = []
    real_client = httpx.Client

    class Counting(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            made.append(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", Counting)
    big = tmp_path / "big.bin"
    sha = _blob(big, 9 * MIB)
    with _client(cluster) as client:
        _ingest(client, big, 9 * MIB, sha, "4")
        client.get_version_status("DEMO-PROJ/DEMO-BATCH/DEMO-ABC/DEMO-ABC-V1.2.3-20260104")
    assert len(made) == 1, f"{len(made)} HTTP clients were created"
    limits = made[0].get("limits")
    assert limits is not None and limits.max_connections <= 2


def test_close_is_safe_to_repeat(cluster: FakeCluster) -> None:
    client = _client(cluster)
    client.close()
    client.close()


# --- hashing and extraction -----------------------------------------------------------------------


def test_sha256_stream_matches_hashlib_without_reading_the_file_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "x.bin"
    sha = _blob(f, 5 * MIB + 7)

    def forbidden(self: Path) -> bytes:
        raise AssertionError("whole-file read")

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    assert sha256_stream(f) == (5 * MIB + 7, sha)
    empty = tmp_path / "empty"
    empty.write_bytes(b"")
    assert sha256_stream(empty) == (0, hashlib.sha256(b"").hexdigest())


def _zip(path: Path, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)


def test_extraction_streams_and_returns_the_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = os.urandom(3 * MIB)
    z = tmp_path / "a.zip"
    _zip(z, {"bin/app.bin": payload, "readme.txt": b"hello"})

    def no_read(self: zipfile.ZipFile, name: Any, pwd: Any = None) -> bytes:
        raise AssertionError("members must be streamed, not read whole")

    monkeypatch.setattr(zipfile.ZipFile, "read", no_read)
    out = safe_extract_zip(z, tmp_path / "out")
    assert out == {
        "bin/app.bin": (len(payload), hashlib.sha256(payload).hexdigest()),
        "readme.txt": (5, hashlib.sha256(b"hello").hexdigest()),
    }
    assert (tmp_path / "out" / "bin" / "app.bin").read_bytes() == payload


@pytest.mark.parametrize("name", ["../evil.txt", "/abs.txt", "a/../../evil.txt"])
def test_extraction_still_rejects_path_tricks(tmp_path: Path, name: str) -> None:
    z = tmp_path / "bad.zip"
    _zip(z, {name: b"x"})
    with pytest.raises(PathTraversalError):
        safe_extract_zip(z, tmp_path / "out")
    assert not (tmp_path / "evil.txt").exists()


def test_too_many_entries_is_a_zip_bomb(tmp_path: Path) -> None:
    z = tmp_path / "many.zip"
    _zip(z, {f"f{i}.txt": b"x" for i in range(11)})
    with pytest.raises(ZipBombError):
        safe_extract_zip(z, tmp_path / "out", limits=ZipLimits(max_entries=10))


def test_too_much_data_is_a_zip_bomb(tmp_path: Path) -> None:
    z = tmp_path / "big.zip"
    _zip(z, {"a.bin": os.urandom(2 * MIB), "b.bin": os.urandom(2 * MIB)})
    with pytest.raises(ZipBombError):
        safe_extract_zip(z, tmp_path / "out", limits=ZipLimits(max_total_bytes=3 * MIB))


def test_absurd_compression_ratio_is_a_zip_bomb(tmp_path: Path) -> None:
    z = tmp_path / "ratio.zip"
    _zip(z, {"zeros.bin": b"\0" * (8 * MIB)})
    with pytest.raises(ZipBombError):
        safe_extract_zip(z, tmp_path / "out", limits=ZipLimits(max_ratio=100.0))


def test_a_bomb_leaves_no_partial_output_that_looks_complete(tmp_path: Path) -> None:
    z = tmp_path / "many.zip"
    _zip(z, {f"f{i}.txt": b"x" for i in range(11)})
    with pytest.raises(ZipBombError):
        safe_extract_zip(z, tmp_path / "out", limits=ZipLimits(max_entries=10))
    out = tmp_path / "out"
    assert not out.exists() or not any(out.rglob("*.txt"))
