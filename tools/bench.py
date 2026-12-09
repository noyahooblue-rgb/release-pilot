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


SCENARIOS: dict[str, Scenario] = {"gate_scan": _scenario_gate_scan}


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
