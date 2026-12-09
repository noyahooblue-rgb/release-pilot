"""WB0: the measurement harness itself (ratio maths, matching, honesty of the source column)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools import bench


def test_measure_reports_the_median_of_the_requested_samples() -> None:
    calls: list[int] = []
    row = bench.measure("x", lambda: calls.append(1), samples=5)
    assert row.samples == 5
    assert len(calls) == 6  # one warm-up that is not recorded
    assert row.median_ms >= 0.0
    assert row.source == bench.SOURCE_MEASURED


def test_measure_rejects_zero_samples() -> None:
    with pytest.raises(ValueError):
        bench.measure("x", lambda: None, samples=0)


def test_compare_computes_ratio_and_flags_unmatched_and_mixed_sources(tmp_path: Path) -> None:
    before = ("Env A", [bench.BenchRow("up", 30, 400.0), bench.BenchRow("only-before", 30, 1.0)])
    after = (
        "Env A",
        [
            bench.BenchRow("up", 30, 4.0, bench.SOURCE_EXTRAPOLATED),
            bench.BenchRow("new", 30, 2.0),
        ],
    )
    table = bench.compare_markdown(before, after)
    assert "| up | Env A | 30 | 400.000 | 4.000 | 100.00x | measured/extrapolated |" in table
    assert "| new | Env A | 30 | n/a | 2.000 | n/a | measured |" in table
    assert "only-before" not in table


def test_save_and_load_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "run.json"
    rows = [bench.BenchRow("a", 3, 1.5), bench.BenchRow("b", 3, 2.5, bench.SOURCE_EXTRAPOLATED)]
    bench.save(path, rows)
    env, loaded = bench.load(path)
    assert loaded == rows
    assert env == bench.environment()


def test_cli_lists_and_runs_the_gate_scenario(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert bench.main(["--list"]) == 0
    assert "gate_scan" in capsys.readouterr().out
    out = tmp_path / "r.json"
    assert bench.main(["--scenario", "gate_scan", "--samples", "2", "--out", str(out)]) == 0
    assert out.exists()
    assert bench.main(["--scenario", "nope"]) == 2


def test_environment_label_is_anonymous() -> None:
    import re

    assert re.fullmatch(r"[A-Za-z]+ py\d+\.\d+\.\d+ \d+cpu (?:CI|local)", bench.environment())
