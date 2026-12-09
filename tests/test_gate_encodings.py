"""RB1b (review finding K1 of the web-pilot gate, same code here): a file that is not UTF-8 must
not be skipped silently."""

from __future__ import annotations

from pathlib import Path

from tools.gate import scan_repo

_DEL = "httpx." + "delete"  # assembled so this file stays clean under the gate it tests


def _write(root: Path, rel: str, data: bytes) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def _rules(root: Path) -> set[str]:
    return {f.rule for f in scan_repo(root)}


def test_a_gbk_source_file_is_still_scanned_and_reported(tmp_path: Path) -> None:
    src = f"# -*- coding: gbk -*-\n# 说明\n{_DEL}('http://example.invalid/x')\n"
    _write(tmp_path, "pilot/app.py", src.encode("gb18030"))
    rules = _rules(tmp_path)
    assert "R1_HTTP_DELETE" in rules
    assert "R_GATE_ENCODING" in rules


def test_a_utf16_workflow_is_still_scanned_and_reported(tmp_path: Path) -> None:
    text = "on: push\njobs:\n  a:\n    runs-on: self-hosted\n"
    _write(tmp_path, ".github/workflows/x.yml", text.encode("utf-16"))
    rules = _rules(tmp_path)
    assert "R9_CI_FORK" in rules
    assert "R_GATE_ENCODING" in rules


def test_a_file_no_decoder_understands_is_a_finding(tmp_path: Path) -> None:
    _write(tmp_path, "pilot/blob.py", b"\xff\xff\xff")
    assert "R_GATE_ENCODING" in _rules(tmp_path)


def test_plain_utf8_with_and_without_bom_stays_clean(tmp_path: Path) -> None:
    _write(tmp_path, "pilot/a.py", "x = '清单'\n".encode())
    _write(tmp_path, "pilot/b.py", "x = '清单'\n".encode("utf-8-sig"))
    assert _rules(tmp_path) == set()
