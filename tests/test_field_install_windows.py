"""The offline bundle installed for real: a Windows service, its account, upgrade and rollback.

Runs only on a throw-away GitHub Windows machine, because it registers a service.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

if sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true":
    pytest.skip("registers a Windows service; CI machines only", allow_module_level=True)

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "packaging"))
import build_bundle  # noqa: E402

NAME, PORT, PASSWORD = "RpInstallTest", 18097, "DemoPassword123!"
URL = f"http://127.0.0.1:{PORT}"
SECRET = "demo-relay-token-0123456789"


Answer = tuple[str, str | Callable[[], str]]


def talk(command: list[str], answers: list[Answer], cwd: Path) -> tuple[int, str]:
    """Run a program that asks questions: wait for each text, then type (or work out) the answer."""
    process = subprocess.Popen(
        command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    assert process.stdin is not None and process.stdout is not None
    # The whole tree: a child that waits for an answer keeps the output open.
    kill = ["taskkill", "/PID", str(process.pid), "/T", "/F"]
    watchdog = threading.Timer(180, lambda: subprocess.run(kill, check=False, capture_output=True))
    watchdog.start()
    said, seen, waiting = b"", 0, list(answers)
    try:
        while chunk := os.read(process.stdout.fileno(), 4096):
            said += chunk
            while waiting and (at := said.find(waiting[0][0].encode(), seen)) >= 0:
                seen = at + 1
                answer = waiting.pop(0)[1]
                typed = answer if isinstance(answer, str) else answer()
                process.stdin.write(typed.encode() + b"\r\n")
                process.stdin.flush()
            if not waiting and not process.stdin.closed:
                with contextlib.suppress(OSError):
                    process.stdin.close()  # "pause" at the end of a .bat goes on, a question fails
        return process.wait(), said.decode(errors="replace")
    finally:
        watchdog.cancel()


def tool(where: Path, *arguments: str, answers: list[Answer] | None = None) -> tuple[int, str]:
    python = [str(where / "python" / "python.exe"), "-I", "-u", "-X", "utf8"]
    code, said = talk(
        [*python, str(where / "tools" / "field_setup.py"), *arguments], answers or [], where
    )
    print(said)
    return code, said


def output(*command: str) -> str:
    done = subprocess.run(command, capture_output=True, check=False)
    return (done.stdout + done.stderr).decode(errors="replace")


def variant(bundle: Path, version: str, *, broken: bool = False) -> Path:
    """The same program under another version number."""
    copy = bundle.with_name(f"bundle {version}")
    shutil.copytree(bundle, copy, ignore=shutil.ignore_patterns("__pycache__"))
    (copy / "VERSION.txt").write_text(version)
    if broken:
        (copy / "app" / "pilot" / "__main__.py").write_text(
            "raise SystemExit('broken on purpose')\n"
        )
    (copy / "SHA256SUMS.txt").unlink()
    build_bundle.write_sums(copy)
    return copy


@pytest.fixture(scope="module")
def bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("dist")
    subprocess.run(
        [sys.executable, str(REPO / "packaging" / "build_bundle.py"), "--output", str(out)],
        check=True,
        env={**os.environ, "PYTHONUTF8": "1"},
    )
    shutil.unpack_archive(next(out.glob("*.zip")), out)
    return next(p for p in out.iterdir() if p.is_dir())


@pytest.fixture(scope="module")
def root(bundle: Path) -> Iterator[Path]:
    where = Path(os.environ["SYSTEMDRIVE"] + "\\") / "发版 平台 test"
    options = ["--dir", str(where), "--name", NAME, "--port", str(PORT), "--lan", "no"]
    answers: list[Answer] = [
        ("给 admin 设置密码", PASSWORD),
        ("放行人的登录名", "approver1"),
        ("给 approver1 设置密码", PASSWORD),
    ]
    try:
        code, said = tool(bundle, "install", *options, answers=answers)
        logs = (
            "".join(p.read_text(errors="replace") for p in (where / "logs").glob("*"))
            if code
            else ""
        )
        assert code == 0 and "装好了" in said, said + output("sc.exe", "qc", NAME) + logs
        yield where
    finally:
        output(str(where / "release-pilot-service.exe"), "stopwait")
        output(str(where / "release-pilot-service.exe"), "uninstall")


def current(root: Path) -> Path:
    return root / "versions" / (root / "current.txt").read_text()


@contextlib.contextmanager
def admin() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=URL, trust_env=False, timeout=20) as client:
        answer = client.post("/api/login", json={"username": "admin", "password": PASSWORD})
        assert answer.status_code == 200, answer.text
        client.headers["X-CSRF-Token"] = answer.json()["csrf_token"]
        yield client


def runs_as_its_own_account() -> bool:
    return f"NT SERVICE\\{NAME}".lower() in output("sc.exe", "qc", NAME).lower()


def token_can_be_read(note: str) -> bool:
    """The service hides a stored token in its records only when it could decrypt it at start."""
    with admin() as client:
        body: dict[str, Any] = {"two_person_required": True, "reason": f"{note} {SECRET}"}
        assert client.post("/api/settings/approval", json=body).status_code == 200
        records = client.get("/api/audit").text
    assert note in records
    return SECRET not in records


def test_installed_service_has_few_rights_and_keeps_its_token(root: Path) -> None:
    assert runs_as_its_own_account()
    for part, right in (("", "RX"), ("data", "M"), ("logs", "M")):
        rights = output("icacls", str(root / part))
        assert f"NT SERVICE\\{NAME}:(OI)(CI)({right})" in rights, rights
        accounts = {"SERVICE", "Administrators:", "SYSTEM:"}
        granted = [line for line in rights.splitlines() if ":(" in line]
        assert granted and all(any(a in line for a in accounts) for line in granted), rights
    with admin() as client:
        body = {"system": "version_relay", "secret": SECRET, "endpoint": "http://127.0.0.1:9"}
        assert client.post("/api/settings/credentials", json=body).status_code == 200
    output("sc.exe", "stop", NAME)
    for _ in range(30):
        if "STOPPED" in output("sc.exe", "query", NAME):
            break
        time.sleep(1)
    with pytest.raises(httpx.ConnectError):
        httpx.get(URL, trust_env=False)
    output("sc.exe", "start", NAME)
    code, said = tool(current(root), "status", "--dir", str(root))
    assert code == 0 and "页面：正常" in said
    assert token_can_be_read("after-restart")


def test_double_clicked_file_finds_the_installed_version(root: Path) -> None:
    code, said = talk(["cmd.exe", "/c", str(root / "查看状态.bat")], [], root)
    assert code == 0 and str(PORT) in said, said


def test_configuration_is_changed_and_a_port_in_use_is_refused(root: Path) -> None:
    config = root / "site" / "pilot.yaml"
    # Windows looks beside python.exe first: this "Notepad" closes at once, the test edits the file.
    shutil.copyfile(
        Path(os.environ["SYSTEMROOT"]) / "System32" / "where.exe",
        current(root) / "python" / "notepad.exe",
    )

    def port(new: int) -> Callable[[], str]:
        def change() -> str:
            text = config.read_text(encoding="utf-8")
            line = next(x for x in text.splitlines() if x.startswith("port:"))
            config.write_text(text.replace(line, f"port: {new}"), encoding="utf-8")
            return ""

        return change

    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        used = taken.getsockname()[1]
        answers: list[Answer] = [
            ("在记事本里改 pilot.yaml", port(used)),
            ("在记事本里改 package-template.yaml", ""),
            (f"端口 {used} 已被别的程序占用", ""),
            ("在记事本里改 pilot.yaml", port(PORT + 2)),
            ("在记事本里改 package-template.yaml", ""),
        ]
        code, said = tool(current(root), "configure", "--dir", str(root), answers=answers)
    assert code == 0 and f"配置已生效：http://127.0.0.1:{PORT + 2}" in said, said
    answers = [
        ("在记事本里改 pilot.yaml", port(PORT)),
        ("在记事本里改 package-template.yaml", ""),
    ]
    code, said = tool(current(root), "configure", "--dir", str(root), answers=answers)
    assert code == 0, said
    assert token_can_be_read("after-configure")


def test_a_second_installation_leaves_the_first_alone(
    root: Path, bundle: Path, tmp_path: Path
) -> None:
    other = [
        "--dir",
        str(tmp_path / "other"),
        "--port",
        str(PORT + 1),
        "--lan",
        "no",
        "--name",
        NAME,
    ]
    code, said = tool(bundle, "install", *other)
    assert code == 1 and "已有名为" in said
    assert not (tmp_path / "other").exists()
    with admin():
        pass


def test_upgrade_failed_upgrade_and_rollback(root: Path, bundle: Path) -> None:
    first = (root / "current.txt").read_text()
    code, said = tool(variant(bundle, "broken-1", broken=True), "upgrade", "--dir", str(root))
    assert code == 1 and f"已换回 {first}" in said, said
    assert (root / "current.txt").read_text() == first

    code, said = tool(variant(bundle, "next-1"), "upgrade", "--dir", str(root))
    assert code == 0, said
    assert (root / "current.txt").read_text() == "next-1"
    assert runs_as_its_own_account() and token_can_be_read("after-upgrade")

    code, said = tool(current(root), "rollback", "--dir", str(root))
    assert code == 0, said
    assert (root / "current.txt").read_text() == first
    assert token_can_be_read("after-rollback")


def test_a_reset_password_works_at_once(root: Path) -> None:
    answers: list[Answer] = [
        ("登录名", "opener1"),
        ("角色", "1"),
        ("给 opener1 设置密码", PASSWORD),
    ]
    code, said = tool(current(root), "password", "--dir", str(root), answers=answers)
    assert code == 0, said
    login = httpx.post(
        f"{URL}/api/login", json={"username": "opener1", "password": PASSWORD}, trust_env=False
    )
    assert login.status_code == 200
    assert token_can_be_read("after-new-user"), "the service can still write its database"


def test_uninstall_keeps_the_data(root: Path) -> None:
    code, said = tool(
        current(root), "uninstall", "--dir", str(root), answers=[("输入服务名确认", NAME)]
    )
    assert code == 0, said
    assert "1060" in output("sc.exe", "qc", NAME)
    assert (root / "data" / "pilot.db").is_file()
