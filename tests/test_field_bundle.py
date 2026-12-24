"""The Windows bundle: field configuration, version switching and what the package contains."""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
import sqlite3
import sys
from pathlib import Path
from types import ModuleType
from xml.etree import ElementTree

import pytest

from pilot.core.config import PilotConfig
from pilot.core.human_steps import MANUAL_STEPS
from pilot.steps.package_release import load_package_template

PACKAGING = Path(__file__).resolve().parents[1] / "packaging"


def load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    return module


setup = load(PACKAGING / "tools" / "field_setup.py")
builder = load(PACKAGING / "build_bundle.py")


def make_bundle(root: Path, version: str) -> Path:
    bundle = root / f"bundle-{version}"
    (bundle / "service").mkdir(parents=True)
    (bundle / "app").mkdir()
    (bundle / "VERSION.txt").write_text(version)
    (bundle / "app" / "页面.html").write_text(version, encoding="utf-8")
    xml = (PACKAGING / "release-pilot-winsw.xml").read_text(encoding="utf-8")
    (bundle / "service" / "release-pilot-service.xml").write_text(xml, encoding="utf-8")
    builder.write_sums(bundle)
    return bundle


def test_field_template_loads_and_keeps_unconnected_steps_manual() -> None:
    config = PilotConfig.from_yaml(PACKAGING / "site" / "pilot.yaml")
    assert config.port == 8088
    assert config.manual_steps == set(MANUAL_STEPS) - {"INGEST", "PUBLISHING"}
    assert not config.models, "no model is asked until the site turns one on"
    assert {t.before for t in config.human_tasks} == {"CHECK_MATERIALS", "BUILD", "SEAL", "DONE"}

    template = load_package_template(PACKAGING / "site" / "package-template.yaml")
    assert template.is_formal("DEMO-G-APP_V01.1Y") and template.is_formal("anything else")
    assert not template.is_formal("DEMO-ABC-APP_V01.1")


def test_a_damaged_bundle_is_refused(tmp_path: Path) -> None:
    bundle = make_bundle(tmp_path, "v1")
    assert setup.verify(bundle) == "v1"
    (bundle / "app" / "页面.html").write_text("changed", encoding="utf-8")
    with pytest.raises(setup.SetupError, match="缺失或被改动"):
        setup.verify(bundle)
    (bundle / "SHA256SUMS.txt").unlink()
    with pytest.raises(setup.SetupError, match="不完整"):
        setup.verify(bundle)


def test_service_file_opens_to_other_machines_only_when_asked() -> None:
    template = (PACKAGING / "release-pilot-winsw.xml").read_text(encoding="utf-8")
    closed = ElementTree.fromstring(
        setup.service_xml(template, version="v1", name="Demo", lan=False)
    )
    assert closed.findtext("id") == closed.findtext("name") == "Demo"
    assert "versions\\v1\\python" in (closed.findtext("executable") or "")
    assert "--host 127.0.0.1" in (closed.findtext("arguments") or "")
    opened = ElementTree.fromstring(
        setup.service_xml(template, version="v1", name="Demo", lan=True)
    )
    assert "--host 0.0.0.0 --allow-lan" in (opened.findtext("arguments") or "")


class FakeMachine:
    """Stands in for the Windows service: `broken` versions never open their page."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        self.root, self.broken, self.started = root, set[str](), list[str]()
        monkeypatch.setattr(setup, "require_admin", lambda: None)
        monkeypatch.setattr(setup, "own_service", lambda root, name: True)
        monkeypatch.setattr(setup, "check_port", lambda root: 8088)
        monkeypatch.setattr(setup, "port_open", lambda port: False)
        monkeypatch.setattr(setup, "run", lambda *command: 0)
        monkeypatch.setattr(setup, "start", self.start)

    def start(self, root: Path, port: int) -> None:
        version = setup.read(root / "current.txt")
        assert f"versions\\{version}\\" in setup.read(root / "release-pilot-service.xml")
        self.started.append(version)
        if version in self.broken:
            raise setup.SetupError("打不开")


def test_upgrade_goes_back_by_itself_and_rollback_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "site"
    (root / "data" / "credentials").mkdir(parents=True)
    (root / "data" / "credentials" / "vault.enc.json").write_text("{}")
    setup.copy_version(make_bundle(tmp_path, "v1"), root, "v1")
    setup.use_version(root, "v1", name="Demo", lan=True)
    machine = FakeMachine(monkeypatch, root)

    machine.broken = {"v2"}
    monkeypatch.setattr(setup, "HERE", make_bundle(tmp_path, "v2"))
    with pytest.raises(setup.SetupError, match="已换回 v1"):
        setup.upgrade(root)
    assert machine.started == ["v2", "v1"]
    assert setup.read(root / "current.txt") == "v1"
    with pytest.raises(setup.SetupError, match="没有可以换回的版本"):
        setup.rollback(root)

    monkeypatch.setattr(setup, "HERE", make_bundle(tmp_path, "v3"))
    monkeypatch.setattr(setup.time, "strftime", lambda _format: "later")
    setup.upgrade(root)
    assert setup.installed(root) == ("Demo", True), "name and access survive an upgrade"
    assert (root / "backups" / "later" / "credentials" / "vault.enc.json").is_file()
    monkeypatch.setattr(setup.time, "strftime", lambda _format: "last")
    setup.rollback(root)
    assert setup.read(root / "current.txt") == "v1"


def test_a_failed_backup_leaves_the_old_version_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "site"
    root.mkdir()
    setup.copy_version(make_bundle(tmp_path, "v1"), root, "v1")
    setup.use_version(root, "v1", name="Demo", lan=False)
    machine = FakeMachine(monkeypatch, root)

    def full(_root: Path) -> Path:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(setup, "backup", full)
    monkeypatch.setattr(setup, "HERE", make_bundle(tmp_path, "v2"))
    with pytest.raises(setup.SetupError, match="已换回 v1"):
        setup.upgrade(root)
    assert machine.started == ["v1"]
    machine.broken = {"v1"}
    with pytest.raises(setup.SetupError, match="现在是停着的"):
        setup.upgrade(root)


class Editing:
    """An installation whose pilot.yaml is changed to each of ``texts`` in turn, then Ctrl+C."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, texts: list[str]) -> None:
        self.root = tmp_path / "site"
        setup.copy_version(make_bundle(tmp_path, "v1"), self.root, "v1")
        setup.use_version(self.root, "v1", name="Demo", lan=False)
        (self.root / "site").mkdir()
        for name in ("pilot.yaml", "package-template.yaml"):
            (self.root / "site" / name).write_text("8088", encoding="utf-8")
        self.config = self.root / "site" / "pilot.yaml"
        self.machine = FakeMachine(monkeypatch, self.root)
        self.texts = texts
        self.commands: list[tuple[object, ...]] = []
        monkeypatch.setattr(setup, "run", lambda *command: self.commands.append(command) or 0)
        monkeypatch.setattr(setup, "check_port", self.check_port)
        monkeypatch.setattr(setup, "port_open", lambda port: port in (8088, 9000))
        monkeypatch.setattr("builtins.input", self.input)

    def input(self, prompt: str) -> str:
        if "pilot.yaml" in prompt:
            if not self.texts:
                raise KeyboardInterrupt
            self.config.write_text(self.texts.pop(0), encoding="utf-8")
        return ""

    def check_port(self, _root: Path) -> int:
        text = self.config.read_text(encoding="utf-8")
        if not text.isdigit():
            raise setup.SetupError("写得不对")
        return int(text)

    def stopped(self) -> bool:
        return any("stopwait" in command for command in self.commands)


def test_a_configuration_that_will_not_start_is_taken_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Editing(tmp_path, monkeypatch, ["8099"])

    def start(_root: Path, port: int) -> None:
        if port != 8088:
            raise setup.SetupError("打不开")

    monkeypatch.setattr(setup, "start", start)
    with pytest.raises(setup.SetupError, match="已换回改之前的配置"):
        setup.configure(site.root)
    assert site.config.read_text(encoding="utf-8") == "8088"
    assert (site.root / "site" / "pilot.yaml.failed").read_text(encoding="utf-8") == "8099"


def test_a_wrong_configuration_never_touches_the_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Editing(tmp_path, monkeypatch, ["oops", "9000"])  # a typing error, then a port in use
    with pytest.raises(setup.SetupError, match="已取消"):
        setup.configure(site.root)
    assert not site.stopped() and site.config.read_text(encoding="utf-8") == "8088"
    site.texts = ["oops", "8088"]
    setup.configure(site.root)
    assert site.stopped() and site.machine.started == ["v1"]


def test_an_interrupted_upgrade_goes_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "site"
    setup.copy_version(make_bundle(tmp_path, "v1"), root, "v1")
    setup.use_version(root, "v1", name="Demo", lan=False)
    machine = FakeMachine(monkeypatch, root)

    def interrupted(_root: Path) -> Path:
        raise KeyboardInterrupt

    monkeypatch.setattr(setup, "backup", interrupted)
    monkeypatch.setattr(setup, "HERE", make_bundle(tmp_path, "v2"))
    with pytest.raises(setup.SetupError, match="已换回 v1"):
        setup.upgrade(root)
    assert machine.started == ["v1"]

    def full(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(setup, "use_version", full)
    with pytest.raises(setup.SetupError, match="现在是停着的"):
        setup.upgrade(root)


def test_an_interrupted_installation_says_how_to_clean_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "site"
    FakeMachine(monkeypatch, root)
    monkeypatch.setattr(setup, "HERE", make_bundle(tmp_path, "v1"))
    monkeypatch.setattr(setup, "service_directory", lambda name: None)
    for trouble in (OSError("disk full"), KeyboardInterrupt()):

        def copy(*_args: object, error: BaseException = trouble) -> None:
            raise error

        monkeypatch.setattr(setup, "copy_version", copy)
        with pytest.raises(setup.SetupError, match="安装停在一半"):
            setup.install(root, name="Demo", port=8088, lan=False)
        shutil.rmtree(root)


def test_ctrl_c_while_stopping_or_going_back_says_what_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "site"
    setup.copy_version(make_bundle(tmp_path, "v1"), root, "v1")
    setup.use_version(root, "v1", name="Demo", lan=False)
    machine = FakeMachine(monkeypatch, root)

    def interrupted(*_args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(setup, "stop", interrupted)
    monkeypatch.setattr(setup, "HERE", make_bundle(tmp_path, "v2"))
    with pytest.raises(setup.SetupError, match="已换回 v1"):
        setup.upgrade(root)
    assert machine.started == ["v1"]
    monkeypatch.setattr(setup, "start", interrupted)
    with pytest.raises(setup.SetupError, match="现在是停着的"):
        setup.upgrade(root)


def test_a_configuration_that_was_broken_before_says_the_service_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Editing(tmp_path, monkeypatch, ["8099"])
    site.config.write_text("oops", encoding="utf-8")
    site.machine.broken = {"v1"}
    with pytest.raises(setup.SetupError, match="打不开\n(.|\n)*现在是停着的"):
        setup.configure(site.root)


def test_downloads_are_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    class Reply:
        def __enter__(self) -> Reply:
            return self

        def __exit__(self, *_: object) -> None: ...

        def read(self) -> bytes:
            return b"swapped"

    monkeypatch.setattr(builder.urllib.request, "urlopen", lambda *_a, **_k: Reply())
    with pytest.raises(SystemExit, match="不一致"):
        builder.download("https://example.invalid/x", hashlib.sha256(b"real").hexdigest())
    lines = (PACKAGING / "requirements-windows.txt").read_text(encoding="utf-8").splitlines()
    pins = [line for line in lines if not line.startswith("#")]
    assert pins and all("==" in line and "--hash=sha256:" in line for line in pins)


def test_double_clicked_files_stay_ascii() -> None:
    for text in (builder.IN_BUNDLE, builder.IN_ROOT):
        assert text.isascii() and "\n" not in text.replace("\r\n", "")


def test_the_helper_starts_without_the_code_page_of_the_machine() -> None:
    lines = builder.HELPER_BAT.encode("ascii").decode().split("\r\n")
    assert lines[1:] == [
        'cd /d "%~dp0"',
        "python\\python.exe -I -X utf8 -m pilot.helper_client",
        "pause",
        "",
    ]
