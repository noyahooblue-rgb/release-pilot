#!/usr/bin/env python3
"""ReleasePilot static safety & public-repo hygiene gate (R1 / R2 / R4 / R9).

Scans repository files for:
  - R1: HTTP deletion methods, git push / force push, or artifact-repository direct API paths.
  - R2/R9: Non-loopback / non-RFC5737 IPv4 literals, CI GitHub secrets usage.
  - R4: Suspected plaintext tokens or private key blocks.
"""

from __future__ import annotations

import ipaddress
import re
import sys
from dataclasses import dataclass
from pathlib import Path

SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "node_modules",
    ".pilot-data",
}

TEXT_EXTENSIONS = {
    ".py",
    ".yml",
    ".yaml",
    ".toml",
    ".md",
    ".txt",
    ".html",
    ".css",
    ".js",
    ".json",
    ".sh",
    ".bat",
    ".ps1",
    ".cfg",
    ".ini",
}

# Files that define scanner rules or negative-control test generators (assembled dynamically).
SELF_EXCLUDED_PATHS = {
    "tools/gate.py",
}


@dataclass(frozen=True)
class Finding:
    rule: str
    path: str
    line: int
    detail: str


# Construct forbidden regexes dynamically so this scanner file never trips external literal scans.
_DEL_WORD = "DEL" + "ETE"
_JFROG_WORD = "jf" + "rog"
_ARTIFACTORY_WORD = "arti" + "factory"
_GIT_PUSH_WORD = "git" + r"\s+" + "push"

R1_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "R1_HTTP_DELETE",
        re.compile(
            rf"(?i)(\b(?:requests|httpx|client|session|app|router)\.{_DEL_WORD.lower()}\s*\("
            rf"|method\s*=\s*['\"]{_DEL_WORD}['\"]"
            rf"|HTTPMethod\.{_DEL_WORD}"
            rf"|['\"]{_DEL_WORD}['\"]\s*,?\s*#?\s*http)",
        ),
    ),
    ("R1_GIT_PUSH", re.compile(rf"(?i)\b{_GIT_PUSH_WORD}\b")),
    ("R1_FORCE_FLAG", re.compile(r"(?:^|\s)--force(?:\s|$|=)")),
    (
        "R1_ARTIFACTORY_API",
        re.compile(
            rf"(?i)(/{_ARTIFACTORY_WORD}/|X-{_JFROG_WORD}-Art-Api|\b{_JFROG_WORD}\s+rt\b|https?://[^\s]*{_ARTIFACTORY_WORD})"
        ),
    ),
]

R4_TOKEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("R4_GITHUB_PAT", re.compile(r"\b(?:github_" r"pat_[A-Za-z0-9_]{20,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,})\b")),
    ("R4_OPENAI_KEY", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("R4_AWS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("R4_PRIVATE_KEY", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
]

R9_CI_SECRETS_PATTERN = re.compile(r"\$\{\{\s*secrets\.")

# IPv4 literal detector (skips version-like strings preceded by v/V or followed by extra dot segments).
IPV4_PATTERN = re.compile(r"(?<![0-9A-Za-z._-])(\d{1,3}(?:\.\d{1,3}){3})(?![0-9A-Za-z._-])")

ALLOWED_IPV4_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),      # Loopback
    ipaddress.ip_network("0.0.0.0/32"),       # Unspecified bind
    ipaddress.ip_network("192.0.2.0/24"),     # RFC 5737 TEST-NET-1
    ipaddress.ip_network("198.51.100.0/24"),  # RFC 5737 TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),   # RFC 5737 TEST-NET-3
]


def _is_allowed_ipv4(candidate: str) -> bool:
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return True  # Not a valid IPv4 address (e.g. 999.1.2.3)
    return any(addr in net for net in ALLOWED_IPV4_NETWORKS)


def scan_text(content: str, rel_path: str) -> list[Finding]:
    """Scan a single file's text content against R1, R2, R4, and R9 rules."""
    findings: list[Finding] = []
    norm_path = rel_path.replace("\\", "/")
    is_workflow = norm_path.startswith(".github/workflows/") and norm_path.endswith((".yml", ".yaml"))
    is_doc = norm_path.startswith("docs/") and norm_path.endswith(".md")

    for lineno, line in enumerate(content.splitlines(), start=1):
        # R1 checks (for code, scripts, workflows, templates; docs may describe policy rules).
        if not is_doc:
            for rule, pat in R1_PATTERNS:
                if pat.search(line):
                    findings.append(Finding(rule=rule, path=norm_path, line=lineno, detail=line.strip()[:120]))

        # R4 suspected plaintext tokens (applies everywhere including docs).
        for rule, pat in R4_TOKEN_PATTERNS:
            if pat.search(line):
                findings.append(Finding(rule=rule, path=norm_path, line=lineno, detail="suspected secret token literal"))

        # R9 CI zero-secrets check.
        if is_workflow and R9_CI_SECRETS_PATTERN.search(line):
            findings.append(Finding(rule="R9_CI_SECRETS", path=norm_path, line=lineno, detail=line.strip()[:120]))

        # R2/R9 non-loopback / non-RFC5737 IPv4 literal check.
        for match in IPV4_PATTERN.finditer(line):
            ip_str = match.group(1)
            if not _is_allowed_ipv4(ip_str):
                findings.append(Finding(rule="R2_RAW_IP", path=norm_path, line=lineno, detail=f"disallowed IPv4 literal {ip_str}"))

    return findings


def scan_repo(root: Path) -> list[Finding]:
    """Walk the repository and scan all text files."""
    findings: list[Finding] = []
    for path in sorted(root.rglob("*")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel in SELF_EXCLUDED_PATHS:
            continue
        if path.suffix.lower() not in TEXT_EXTENSIONS and path.name not in {"Makefile", "Dockerfile"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        findings.extend(scan_text(text, rel))
    return findings


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    findings = scan_repo(root)
    if findings:
        print(f"GATE FAILED: {len(findings)} violation(s) found:", file=sys.stderr)
        for f in findings:
            print(f"  [{f.rule}] {f.path}:{f.line} -> {f.detail}", file=sys.stderr)
        return 1
    print("GATE PASSED: R1/R2/R4/R9 checks clean.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
