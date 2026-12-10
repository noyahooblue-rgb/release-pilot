"""Atlas acceptance for release-pilot #14 final-review P2-1 (qm7zsdrk #472).

1. zip with CON / nul.txt / LPT9.dat / "a." / "b " refused before the
   first byte is written (a good member first proves no partial output).
2. Batch COM1 or trailing dot -> NEEDS_ACTION / INVALID_TARGET_PATH.
3. CONFIG.txt / console.log / COM10 unaffected.
"""

from __future__ import annotations

import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from fakes.code_repo import VALID_DEMO_TOKEN, create_code_repo_app
from pilot.adapters.code_repo import CodeRepoClient
from pilot.core.state_machine import Stage
from pilot.steps.package_release import (
    PackageTemplate,
    PathTraversalError,
    run_package_step,
    safe_extract_zip,
    windows_unsafe_segment,
)
from tests.rb_acceptance_helpers import ACTOR, make_store, serve, walk


def _zip(path: Path, members: list[tuple[str, bytes]]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members:
            zf.writestr(zipfile.ZipInfo(name), data)
    return path


@pytest.mark.parametrize("bad", ["CON", "nul.txt", "LPT9.dat", "a.", "b ", "dir/Com1.log", "PRN"])
def test_reserved_names_refused_before_first_byte(tmp_path: Path, bad: str) -> None:
    zp = _zip(tmp_path / "bad.zip", [("good.txt", b"good"), (bad, b"x")])
    dest = tmp_path / "out"
    with pytest.raises(PathTraversalError):
        safe_extract_zip(zp, dest)
    assert not dest.exists() or not any(p.is_file() for p in dest.rglob("*"))


def test_normal_names_unaffected(tmp_path: Path) -> None:
    for name in ["CONFIG.txt", "console.log", "COM10", "COM10.txt", "nullable.txt", "a.b"]:
        assert not windows_unsafe_segment(name), name
    zp = _zip(
        tmp_path / "ok.zip",
        [("CONFIG.txt", b"1"), ("console.log", b"2"), ("COM10", b"3")],
    )
    result = safe_extract_zip(zp, tmp_path / "out")
    assert set(result) == {"CONFIG.txt", "console.log", "COM10"}


@pytest.fixture(scope="module")
def code_url() -> Iterator[str]:
    with serve(create_code_repo_app()) as url:
        yield url


def _package_order(store: Any, tmp_path: Path, version: str, batch: str) -> str:
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(artifacts / "demo.zip", "w") as zf:
        zf.writestr("app.jar", b"DEMO jar")
    order = store.create_order(version_name=version, actor=ACTOR)
    plan = {
        "build": {"artifact_file": "demo.zip"},
        "batch": batch,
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
    }
    store.update_plan(order.id, plan=plan, actor=ACTOR)
    walk(store, order.id, Stage.COLLECT_PLAN, Stage.CHECK_MATERIALS, Stage.BUILD, Stage.PACKAGE)
    return order.id


@pytest.mark.parametrize("batch,version", [("COM1", "DEMO-ABC-V2.1"), ("B44.", "DEMO-ABC-V2.2")])
def test_bad_batch_needs_action(code_url: str, tmp_path: Path, batch: str, version: str) -> None:
    store, _ = make_store(tmp_path)
    oid = _package_order(store, tmp_path, version, batch)
    done = run_package_step(
        store,
        oid,
        template=PackageTemplate(default_bucket="DEMO-DEFAULT", version_buckets=()),
        artifacts_dir=tmp_path / "artifacts",
        work_root=tmp_path / "work",
        code_repo=CodeRepoClient(base_url=code_url, token=VALID_DEMO_TOKEN),
        actor=ACTOR,
        relay_project="DEMO-PROJ",
    )
    assert done.stage == Stage.NEEDS_ACTION
    assert done.reason_code == "INVALID_TARGET_PATH"
