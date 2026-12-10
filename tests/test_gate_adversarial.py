"""RB0 (P2-RP4 + parity with the web-pilot WB0 gate fixes): the gate must not be bypassable by
workflow spelling, by where the checkout lives, or by file naming; and CI must actually run on the kiro/** branches that carry the
red/green evidence."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tools.gate import scan_repo, scan_text

REPO_ROOT = Path(__file__).resolve().parent.parent

# Assembled so this file stays clean under the gate it tests.
_DEL = "DEL" + "ETE"
_SECRETS = "sec" + "rets"


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _rules(text: str, rel: str) -> set[str]:
    return {f.rule for f in scan_text(text, rel)}


_SPELLINGS = [
    "${{ SECRETS.DEMO_TOKEN }}",
    "${{SECRETS.DEMO_TOKEN}}",
    "${{ SECRETS['DEMO_TOKEN'] }}",
    '${{ SECRETS["DEMO_TOKEN"] }}',
    "${{ toJSON(SECRETS) }}",
    "${{ format('{0}', SECRETS.DEMO_TOKEN) }}",
    "${{\n          SECRETS.DEMO_TOKEN }}",
]


@pytest.mark.parametrize("spelling", _SPELLINGS)
def test_workflow_secret_spellings_are_rejected(spelling: str) -> None:
    spelling = spelling.replace("SECRETS", _SECRETS)
    wf = f"on: push\njobs:\n  j:\n    runs-on: x\n    env:\n      A: {spelling}\n"
    assert "R9_CI_SECRETS" in _rules(wf, ".github/workflows/ci.yml")


@pytest.mark.parametrize("key", [f"{_SECRETS}: inherit", f"{_SECRETS}:\n      token: x"])
def test_workflow_secrets_key_is_rejected(key: str) -> None:
    wf = f"on: push\njobs:\n  j:\n    uses: ./.github/workflows/o.yml\n    {key}\n"
    assert "R9_CI_SECRETS" in _rules(wf, ".github/workflows/ci.yaml")


def test_secret_reference_in_shell_comment_still_counts() -> None:
    wf = (
        "on: push\njobs:\n  j:\n    runs-on: x\n    steps:\n"
        f"      - run: |\n          # ${{{{ {_SECRETS}.X }}}}\n          echo hi\n"
    )
    assert "R9_CI_SECRETS" in _rules(wf, ".github/workflows/ci.yml")


def test_composite_action_is_checked_too() -> None:
    body = f"runs:\n  using: composite\n  steps: []\n# ${{{{ {_SECRETS}.A }}}}\n"
    assert "R9_CI_SECRETS" in _rules(body, ".github/actions/x/action.yml")


@pytest.mark.parametrize(
    "text",
    [
        "on:\n  pull_request_target:\n    branches: [main]\n",
        "jobs:\n  j:\n    runs-on: [self-hosted, linux]\n",
    ],
)
def test_fork_exposed_constructs_are_rejected(text: str) -> None:
    assert "R9_CI_FORK" in _rules(text, ".github/workflows/ci.yml")


def test_ordinary_workflow_is_clean() -> None:
    wf = (
        f"# This CI uses no {_SECRETS}.\n"
        "on:\n  push:\n    branches: [main]\npermissions:\n  contents: read\n"
        "jobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - uses: actions/checkout@v4\n      - run: echo ${{ github.sha }}\n"
    )
    assert scan_text(wf, ".github/workflows/ci.yml") == []


def test_http_client_positional_method_is_rejected() -> None:
    sample = f"conn.request('{_DEL}', '/x')"
    assert "R1_HTTP_DELETE" in _rules(sample, "pilot/bad.py")


def test_artifact_registry_api_key_prefix_is_rejected() -> None:
    sample = "key = '" + "AK" + "Cp" + "8" * 24 + "'"
    assert "R4_ARTIFACT_KEY" in _rules(sample, "pilot/bad.py")


def test_parent_directory_named_build_does_not_disable_the_scan(tmp_path: Path) -> None:
    root = tmp_path / "build" / "checkout"
    _write(root, "pilot/bad.py", f"requests.{_DEL.lower()}('http://127.0.0.1/x')\n")
    assert any(f.rule == "R1_HTTP_DELETE" for f in scan_repo(root))


def test_env_style_files_are_scanned(tmp_path: Path) -> None:
    tok = "gh" + "p_" + "A1B2C3D4E5F6G7H8I9J0K1L2"
    _write(tmp_path, ".env", f"TOKEN={tok}\n")
    assert any(f.path == ".env" and f.rule == "R4_GITHUB_PAT" for f in scan_repo(tmp_path))


def test_gate_scans_its_own_source(tmp_path: Path) -> None:
    ip_lit = ".".join(["10", "24", "8", "99"])
    _write(tmp_path, "tools/gate.py", f"HOST = '{ip_lit}'\n")
    assert any(f.rule == "R2_RAW_IP" for f in scan_repo(tmp_path))


def test_ci_runs_on_main_and_kiro_branches() -> None:
    wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    triggers = wf.get("on", wf.get(True))
    branches = triggers["push"]["branches"]
    assert "main" in branches
    assert "kiro/**" in branches
    assert "claude/**" in branches
    assert wf["permissions"] == {"contents": "read"}
