"""Measurement harness for the performance work (RB0 scaffold, filled in by RB1..RB4).

One scenario = one function that returns timing rows. Runs are saved as JSON; two saved runs
(before and after a change) are compared into the table the acceptance review asks for:
item, environment, samples, median before, median after, ratio, source.

Nothing here reads the network, credentials, host names or user names (public-repo rules).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

SOURCE_MEASURED = "measured"
SOURCE_EXTRAPOLATED = "extrapolated"


@dataclass(frozen=True)
class BenchRow:
    item: str
    samples: int
    median_ms: float
    source: str = SOURCE_MEASURED


def environment() -> str:
    """Short, anonymous environment label, e.g. 'Linux py3.11 4cpu CI'."""
    ci = "CI" if os.environ.get("CI") else "local"
    return f"{platform.system()} py{platform.python_version()} {os.cpu_count() or 1}cpu {ci}"


def measure(item: str, fn: Callable[[], object], *, samples: int = 30) -> BenchRow:
    """Time `fn` `samples` times (after one unrecorded warm-up) and report the median."""
    if samples < 1:
        raise ValueError("samples must be >= 1")
    fn()
    times: list[float] = []
    for _ in range(samples):
        t0 = time.perf_counter()
        fn()
        times.append((time.perf_counter() - t0) * 1000.0)
    return BenchRow(item=item, samples=samples, median_ms=statistics.median(times))


Scenario = Callable[[int], list[BenchRow]]


def _scenario_gate_scan(samples: int) -> list[BenchRow]:
    from tools.gate import scan_repo

    root = Path(__file__).resolve().parents[1]
    return [measure("static gate scan of the repository", lambda: scan_repo(root), samples=samples)]


def _scenario_upload(samples: int) -> list[BenchRow]:
    """24 MiB through the relay client against the fake relay: time and peak memory.

    Uses only calls that exist before and after RB1, so the same scenario measures both.
    Memory is reported in KiB in the value column (the item name says so).
    """
    import hashlib
    import tempfile
    import tracemalloc

    import httpx

    from fakes.launcher import FakeCluster
    from pilot.adapters.version_relay import VersionRelayClient

    size = 24 * 1024 * 1024
    peaks: list[float] = []
    counter = [0]
    with FakeCluster() as cluster, tempfile.TemporaryDirectory() as td:
        blob = Path(td) / "big.bin"
        blob.write_bytes(os.urandom(size))
        sha = hashlib.sha256(blob.read_bytes()).hexdigest()
        client = VersionRelayClient(
            base_url=cluster.urls["version_relay"], token="demo-relay-full-token"
        )

        def one(measure_memory: bool = False) -> None:
            counter[0] += 1
            httpx.Client(trust_env=False).post(f"{cluster.urls['version_relay']}/__control/reset")
            created = client.create_ingest(
                target_path=f"DEMO-PROJ/DEMO-BATCH/DEMO-ABC/DEMO-ABC-V1.2.3-{counter[0]:08d}",
                idempotency_key=f"bench-{counter[0]}",
                files=[{"rel": "pkg/big.bin", "size": size, "sha256": sha}],
            )
            if measure_memory:
                tracemalloc.start()
            client.upload_file_resumable(
                session_id=created["session_id"], rel_path="pkg/big.bin", file_path=blob
            )
            if measure_memory:
                peaks.append(tracemalloc.get_traced_memory()[1] / 1024.0)
                tracemalloc.stop()

        time_row = measure("upload 24 MiB to the fake relay (ms)", one, samples=samples)
        for _ in range(max(3, samples // 5)):
            one(measure_memory=True)
    mem_row = BenchRow(
        item="upload 24 MiB: peak client memory (KiB, not ms)",
        samples=len(peaks),
        median_ms=statistics.median(peaks),
    )
    return [time_row, mem_row]


def _scenario_redact(samples: int) -> list[BenchRow]:
    """redact() on a short log line after 200 static secrets and 100 session logins."""
    from pilot.core.sanitize import SecretRedactor

    redactor = SecretRedactor()
    redactor.register_secrets([f"static-secret-value-{i:04d}" for i in range(200)])
    for i in range(100):  # before RB1 each login registered its token; after, nothing is registered
        redactor.register_secret(f"session-token-{i:04d}-{'x' * 32}")
    line = "GET /orders/42 200 12ms nothing to hide in this line " * 4

    def many() -> None:
        for _ in range(200):
            redactor.redact(line)

    return [measure("redact a log line x200 (ms)", many, samples=samples)]


def _scenario_extract(samples: int) -> list[BenchRow]:
    """Unpack a 48 MiB zip and hash the result, the way packaging does."""
    import hashlib
    import tempfile
    import zipfile

    from pilot.steps import package_release as pr

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        archive = root / "a.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
            for i in range(12):
                zf.writestr(f"bin/part{i}.bin", os.urandom(4 * 1024 * 1024))
        counter = [0]

        def one() -> None:
            counter[0] += 1
            dest = root / f"out{counter[0]}"
            extract_hashed = getattr(pr, "safe_extract_zip", None)
            if extract_hashed is not None:
                extract_hashed(archive, dest)  # hashes while writing
            else:
                for path in pr._safe_extract_zip(archive, dest):
                    hashlib.sha256(path.read_bytes()).hexdigest()
            import shutil

            shutil.rmtree(dest)

        return [measure("unpack and hash a 48 MiB zip (ms)", one, samples=samples)]


SCENARIOS: dict[str, Scenario] = {
    "gate_scan": _scenario_gate_scan,
    "upload": _scenario_upload,
    "redact": _scenario_redact,
    "extract": _scenario_extract,
}


def save(path: Path, rows: list[BenchRow]) -> None:
    payload = {"environment": environment(), "rows": [asdict(r) for r in rows]}
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def load(path: Path) -> tuple[str, list[BenchRow]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return str(data["environment"]), [BenchRow(**r) for r in data["rows"]]


def compare_markdown(before: tuple[str, list[BenchRow]], after: tuple[str, list[BenchRow]]) -> str:
    """Table of before/after medians. Rows are matched by item; unmatched items are listed."""
    env_b, rows_b = before
    env_a, rows_a = after
    by_item = {r.item: r for r in rows_b}
    lines = [
        "| item | environment | samples | before ms | after ms | ratio | source |",
        "|---|---|---|---|---|---|---|",
    ]
    note = "" if env_b == env_a else f" (before: {env_b})"
    for ra in rows_a:
        rb = by_item.get(ra.item)
        if rb is None:
            lines.append(
                f"| {ra.item} | {env_a} | {ra.samples} | n/a | {ra.median_ms:.3f} | n/a "
                f"| {ra.source} |"
            )
            continue
        ratio = rb.median_ms / ra.median_ms if ra.median_ms > 0 else float("inf")
        source = ra.source if ra.source == rb.source else f"{rb.source}/{ra.source}"
        lines.append(
            f"| {ra.item} | {env_a}{note} | {min(ra.samples, rb.samples)} | {rb.median_ms:.3f} "
            f"| {ra.median_ms:.3f} | {ratio:.2f}x | {source} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tools.bench")
    ap.add_argument("--list", action="store_true", help="list scenarios")
    ap.add_argument("--scenario", action="append", default=[], help="scenario name (repeatable)")
    ap.add_argument("--samples", type=int, default=30)
    ap.add_argument("--out", type=Path, help="write the run as JSON")
    ap.add_argument("--compare", nargs=2, type=Path, metavar=("BEFORE", "AFTER"))
    args = ap.parse_args(argv)

    if args.list:
        print("\n".join(sorted(SCENARIOS)))
        return 0
    if args.compare:
        print(compare_markdown(load(args.compare[0]), load(args.compare[1])))
        return 0
    names = args.scenario or sorted(SCENARIOS)
    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        print(f"unknown scenario: {', '.join(unknown)}", file=sys.stderr)
        return 2
    rows: list[BenchRow] = []
    for n in names:
        rows.extend(SCENARIOS[n](args.samples))
    for r in rows:
        print(f"{r.item}: median {r.median_ms:.3f} ms over {r.samples} samples [{r.source}]")
    if args.out:
        save(args.out, rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
