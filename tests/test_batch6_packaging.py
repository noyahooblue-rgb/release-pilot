"""P1-13 tests: Offline bundle script, WinSW XML template, and field onboarding guide validation."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_p1_13_winsw_xml_is_valid_and_loopback_by_default() -> None:
    xml_path = REPO_ROOT / "packaging" / "release-pilot-winsw.xml"
    assert xml_path.is_file()
    tree = ET.parse(xml_path)
    root = tree.getroot()
    assert root.tag == "service"
    args = root.findtext("arguments") or ""
    assert "--host 127.0.0.1" in args
    assert "--allow-lan" not in args
    env_nodes = root.findall("env")
    assert any(e.attrib.get("name") == "PLAYWRIGHT_BROWSERS_PATH" for e in env_nodes)


def test_p1_13_offline_bundle_script_and_guides_exist_and_cover_essentials() -> None:
    ps1 = (REPO_ROOT / "packaging" / "build_offline_bundle.ps1").read_text(encoding="utf-8")
    assert "pip download" in ps1
    assert "playwright install chromium" in ps1
    assert "SHA256SUMS.txt" in ps1
    assert "release-pilot-winsw.xml" in ps1

    pkg_readme = (REPO_ROOT / "packaging" / "README.md").read_text(encoding="utf-8")
    assert "build_offline_bundle.ps1" in pkg_readme
    assert "127.0.0.1:8088" in pkg_readme

    field_doc = (REPO_ROOT / "docs" / "field-onboarding-and-recording.md").read_text(encoding="utf-8")
    assert "playwright codegen" in field_doc
    assert "PAGE_CHANGED" in field_doc
    assert "site-selectors.yaml" in field_doc
