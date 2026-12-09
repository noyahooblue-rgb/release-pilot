#!/usr/bin/env python3
"""ReleasePilot static safety & public-repo hygiene gate (R1 / R2 / R4 / R9).

Scans repository files for:
  - R1: HTTP deletion methods, pushing to a remote (plain or forced), or artifact-repository
    direct API paths.
  - R2/R9: Non-loopback / non-RFC5737 IPv4 literals, CI GitHub secrets usage (any spelling),
    fork-exposed workflow constructs.
  - R4: Suspected plaintext tokens or private key blocks.

There is no exemption mechanism: no marker comment, no file or directory allow-list. The gate
scans its own source like any other file; its patterns are assembled so they never match it.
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
    ".cmd",
    ".xml",
    ".properties",
}

# Scanned by exact name or prefix although the suffix is empty or unusual.
TEXT_NAMES = {"Makefile", "Dockerfile"}
TEXT_NAME_PREFIXES = (".env",)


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
            rf"|\.request\(\s*['\"]{_DEL_WORD}['\"]"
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
    ("R4_ARTIFACT_KEY", re.compile(r"\bAK" + r"Cp[A-Za-z0-9]{20,}\b")),
    ("R4_PRIVATE_KEY", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
]

# An expression is any ${{ ... }}. The tempered dot stops at the closing braces, so the word in a
# later, unrelated place does not count, while a multi-line expression still does. Comments are
# NOT exempt: expressions are expanded before the shell ever sees the script.
R9_CI_SECRETS_EXPR = re.compile(r"\$\{\{(?:(?!\}\}).)*?\bsecrets\b", re.IGNORECASE | re.DOTALL)
R9_CI_SECRETS_KEY = re.compile(r"^[ \t]*(?:-[ \t]*)?secrets[ \t]*:", re.IGNORECASE | re.MULTILINE)
R9_CI_FORK_PATTERN = re.compile(r"\b(?:pull_request_target|self-hosted)\b", re.IGNORECASE)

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
    is_workflow = norm_path.startswith(".github/") and norm_path.endswith((".yml", ".yaml"))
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

        # R2/R9 non-loopback / non-RFC5737 IPv4 literal check.
        for match in IPV4_PATTERN.finditer(line):
            ip_str = match.group(1)
            if not _is_allowed_ipv4(ip_str):
                findings.append(Finding(rule="R2_RAW_IP", path=norm_path, line=lineno, detail=f"disallowed IPv4 literal {ip_str}"))

    if is_workflow:
        findings.extend(_scan_workflow(content, norm_path))
    return findings


def _scan_workflow(content: str, norm_path: str) -> list[Finding]:
    """R9 CI rules over the whole file (expressions may span lines)."""
    found: list[Finding] = []

    def _line_of(pos: int) -> int:
        return content.count("\n", 0, pos) + 1

    for m in R9_CI_SECRETS_EXPR.finditer(content):
        found.append(Finding("R9_CI_SECRETS", norm_path, _line_of(m.start()), "CI must not reference secrets"))
    for m in R9_CI_SECRETS_KEY.finditer(content):
        found.append(Finding("R9_CI_SECRETS", norm_path, _line_of(m.start()), "CI must not pass secrets"))
    for m in R9_CI_FORK_PATTERN.finditer(content):
        found.append(
            Finding("R9_CI_FORK", norm_path, _line_of(m.start()), f"fork-exposed construct: {m.group(0).lower()}")
        )
    return found


def _is_text_file(path: Path) -> bool:
    name = path.name
    return (
        path.suffix.lower() in TEXT_EXTENSIONS
        or name in TEXT_NAMES
        or name.lower().startswith(TEXT_NAME_PREFIXES)
    )


def read_for_scan(path: Path) -> tuple[str | None, str | None]:
    """(text, finding) for a file the gate must judge. A file is never silently skipped.

    UTF-8 (with or without BOM) has no finding. Anything else is still decoded so that its rules
    apply, and is reported on its own: UTF-16/32 with a BOM, GB18030/GBK, text with NUL bytes
    (UTF-16 without a BOM). A file no decoder understands is (None, finding): a failure.
    """
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, f"file cannot be read: {exc.__class__.__name__}"
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = None
    if text is not None:
        if "\x00" in text:
            return text.replace("\x00", ""), "text file contains NUL bytes (UTF-16 without a BOM?)"
        return text, None
    for bom, codec in (
        (b"\xff\xfe\x00\x00", "utf-32"),
        (b"\x00\x00\xfe\xff", "utf-32"),
        (b"\xff\xfe", "utf-16"),
        (b"\xfe\xff", "utf-16"),
    ):
        if raw.startswith(bom):
            try:
                return raw.decode(codec), f"file is {codec.upper()} encoded, not UTF-8"
            except UnicodeDecodeError:
                break
    try:
        return raw.decode("gb18030"), "file is not UTF-8 (decoded as GB18030)"
    except UnicodeDecodeError:
        return None, "file cannot be decoded (not UTF-8, UTF-16/32 or GB18030)"


def scan_repo(root: Path) -> list[Finding]:
    """Walk the repository and scan all text files."""
    findings: list[Finding] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel_obj = path.relative_to(root)
        # Only directories BELOW the scan root count: a checkout living under a directory that
        # happens to be called "build" must still be scanned.
        if any(part in SKIP_DIRS for part in rel_obj.parts[:-1]):
            continue
        if not _is_text_file(path):
            continue
        text, note = read_for_scan(path)
        if note is not None:
            findings.append(Finding("R_GATE_ENCODING", rel_obj.as_posix(), 0, note))
        if text is not None:
            findings.extend(scan_text(text, rel_obj.as_posix()))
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
