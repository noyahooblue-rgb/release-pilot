"""P1-01 safety & public-repo hygiene gate tests (R1 / R2 / R4 / R9)."""

from __future__ import annotations

from pathlib import Path

from tools.gate import scan_repo, scan_text

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_repo_passes_gate_cleanly() -> None:
    findings = scan_repo(REPO_ROOT)
    assert findings == [], f"Unexpected gate findings: {findings}"


def test_gate_blocks_every_forbidden_pattern() -> None:
    # Assemble violation samples dynamically so this test file itself stays gate-clean.
    del_word = "DEL" + "ETE"
    jfrog_word = "jf" + "rog"
    art_word = "arti" + "factory"
    git_push = "git" + " push origin main"
    force_flag = "--for" + "ce"
    fake_gh_pat = "github_" + "pat_" + "A" * 24
    fake_oai = "s" + "k-" + "B" * 24
    fake_aws = "AK" + "IA" + "1234567890ABCDEF"
    fake_priv = "-----BEGIN " + "PRIVATE KEY-----"
    fake_ip = "10." + "24." + "35." + "46"
    ci_secret = "${{ " + "secrets.DEMO_KEY }}"

    cases = [
        ("pilot/bad.py", f"requests.{del_word.lower()}('http://127.0.0.1/x')", "R1_HTTP_DELETE"),
        ("pilot/bad.py", f"client.request(method='{del_word}', url='/x')", "R1_HTTP_DELETE"),
        ("scripts/bad.sh", git_push, "R1_GIT_PUSH"),
        ("scripts/bad.sh", f"cmd {force_flag} now", "R1_FORCE_FLAG"),
        ("pilot/bad.py", f"url = 'http://127.0.0.1/{art_word}/repo'", "R1_ARTIFACTORY_API"),
        ("pilot/bad.py", f"headers = {{'X-{jfrog_word}-Art-Api': 'x'}}", "R1_ARTIFACTORY_API"),
        ("pilot/bad.py", f"tok = '{fake_gh_pat}'", "R4_GITHUB_PAT"),
        ("pilot/bad.py", f"tok = '{fake_oai}'", "R4_OPENAI_KEY"),
        ("pilot/bad.py", f"key = '{fake_aws}'", "R4_AWS_KEY"),
        ("docs/bad.md", fake_priv, "R4_PRIVATE_KEY"),
        ("pilot/bad.py", f"host = '{fake_ip}'", "R2_RAW_IP"),
        (".github/workflows/bad.yml", f"env:\n  TOKEN: {ci_secret}", "R9_CI_SECRETS"),
    ]

    for rel_path, sample, expected_rule in cases:
        hits = scan_text(sample, rel_path)
        rules = {h.rule for h in hits}
        assert expected_rule in rules, f"Expected {expected_rule} for {rel_path}, got {hits}"


def test_gate_allows_loopback_and_rfc5737_ips() -> None:
    clean_sample = (
        "local = '127.0.0.1'\n"
        "bind = '0.0.0.0'\n"
        "doc1 = '192.0.2.10'\n"
        "doc2 = '198.51.100.20'\n"
        "doc3 = '203.0.113.30'\n"
    )
    assert scan_text(clean_sample, "pilot/ok.py") == []
