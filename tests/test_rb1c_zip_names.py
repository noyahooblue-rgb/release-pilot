"""RB1c: zip member names are normalised before any check; a name that appears twice is refused."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
import yaml

from pilot.steps.package_release import PathTraversalError, safe_extract_zip

REPO_ROOT = Path(__file__).resolve().parents[1]


def _zip(path: Path, members: list[tuple[str, bytes]]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members:
            zf.writestr(zipfile.ZipInfo(name), data)
    return path


@pytest.mark.parametrize(
    "names",
    [
        ["app/a.txt", "app/a.txt"],
        ["app/a.txt", "app\\a.txt"],
        ["app/a.txt", "APP/A.TXT"],
        ["app/a.txt", "app//a.txt"],
        ["app/a.txt", "./app/a.txt"],
    ],
)
def test_a_member_that_appears_twice_is_refused_before_writing(tmp_path: Path, names: list[str]) -> None:
    zp = _zip(tmp_path / "dup.zip", [(n, b"x" * (i + 1)) for i, n in enumerate(names)])
    dest = tmp_path / "out"
    with pytest.raises(PathTraversalError, match="duplicate"):
        safe_extract_zip(zp, dest)
    assert not dest.exists() or not any(dest.rglob("*"))


@pytest.mark.parametrize("name", ["app\\..\\..\\escape.txt", "..\\escape.txt", "C:\\escape.txt", "\\\\host\\share\\x"])
def test_backslash_tricks_are_refused_on_every_platform(tmp_path: Path, name: str) -> None:
    zp = _zip(tmp_path / "bs.zip", [(name, b"x")])
    with pytest.raises(PathTraversalError):
        safe_extract_zip(zp, tmp_path / "out")


def test_backslash_names_land_in_the_same_place_on_every_platform(tmp_path: Path) -> None:
    zp = _zip(tmp_path / "w.zip", [("app\\lib\\a.jar", b"jar")])
    result = safe_extract_zip(zp, tmp_path / "out")
    assert list(result) == ["app/lib/a.jar"]
    assert (tmp_path / "out" / "app" / "lib" / "a.jar").read_bytes() == b"jar"


def test_bench_artifacts_are_kept_seven_days() -> None:
    wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "bench.yml").read_text("utf-8"))
    uploads = [s for s in wf["jobs"]["bench"]["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact")]
    assert uploads and all(s["with"].get("retention-days") == 7 for s in uploads)
