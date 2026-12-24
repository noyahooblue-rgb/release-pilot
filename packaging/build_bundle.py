"""Build the Windows offline bundle: Python, the program and every library, nothing to download on site.

Run it on any machine with Python 3.11+, git and internet access, from a clean checkout:

    python packaging/build_bundle.py

Every download is pinned by SHA-256. The program files come from the current commit, not from the
working copy, so the same commit always gives the same files.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parents[1]
PACKAGING = REPO / "packaging"
PYTHON = (
    "https://api.nuget.org/v3-flatcontainer/python/3.13.17/python.3.13.17.nupkg",
    "dce409744b088f94c6e37ba41f8100c384c27e029e843237364c602d30d475e5",
)
WINSW = (
    "https://github.com/winsw/winsw/releases/download/v2.12.0/WinSW-x64.exe",
    "05b82d46ad331cc16bdc00de5c6332c1ef818df8ceefcd49c726553209b3a0da",
)
#: Parts of the Python distribution nobody needs at run time.
UNUSED_LIB = ("test", "idlelib", "tkinter", "turtledemo", "ensurepip", "site-packages")
SERVICE = "release-pilot-service"

#: Double-clicked files. Contents stay ASCII because cmd reads them in the machine's own code page.
ELEVATE = (
    "@echo off\r\n"
    "fltmc >nul 2>&1 && goto ready\r\n"
    'if "%1"=="elevated" goto ready\r\n'
    "powershell -NoProfile -Command \"Start-Process -FilePath '%~f0' -ArgumentList elevated -Verb RunAs\"\r\n"
    "exit /b\r\n"
    ":ready\r\n"
    'cd /d "%~dp0"\r\n'
)
IN_BUNDLE = ELEVATE + "python\\python.exe -I tools\\field_setup.py {command}\r\npause\r\n"
IN_ROOT = (
    ELEVATE + "set /p V=<current.txt\r\n"
    '"versions\\%V%\\python\\python.exe" -I "versions\\%V%\\tools\\field_setup.py" {command}\r\npause\r\n'
)
BUNDLE_BATS = {"安装.bat": "install", "升级.bat": "upgrade"}
ROOT_BATS = {
    "改配置.bat": "configure",
    "查看状态.bat": "status",
    "重设密码.bat": "password",
    "换回上一版.bat": "rollback",
    "卸载服务.bat": "uninstall",
}


def download(url: str, sha256: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as reply:
        data: bytes = reply.read()
    actual = hashlib.sha256(data).hexdigest()
    if actual != sha256:
        raise SystemExit(f"{url} 的 SHA-256 是 {actual}，和写定的不一致，停止打包")
    return data


def git(*args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(REPO), *args], check=True, stdout=subprocess.PIPE
    ).stdout


def add_python(target: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(download(*PYTHON))) as nupkg:
        for item in nupkg.infolist():
            parts = PurePosixPath(item.filename).parts
            if item.is_dir() or parts[0] != "tools" or parts[1] in ("include", "libs"):
                continue
            if parts[1] == "Lib" and parts[2] in UNUSED_LIB:
                continue
            path = target.joinpath(*parts[1:])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(nupkg.read(item))


def add_libraries(site_packages: Path) -> None:
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--quiet",
            "--disable-pip-version-check",
            "--no-compile",
        ]
        + ["--target", str(site_packages), "--no-deps", "--require-hashes", "--only-binary=:all:"]
        + ["--platform", "win_amd64", "--python-version", "3.13", "--implementation", "cp"]
        + ["-r", str(PACKAGING / "requirements-windows.txt")],
        check=True,
    )
    shutil.rmtree(site_packages / "bin", ignore_errors=True)
    shutil.rmtree(site_packages / "Scripts", ignore_errors=True)
    # The browser driver is 110 MB and only needed once pages are automated, which is not yet.
    shutil.rmtree(site_packages / "playwright" / "driver", ignore_errors=True)
    # The program is not a wheel (its pages would be left out); Python finds it through this file.
    (site_packages / "release-pilot.pth").write_bytes(b"../../../app\n")


def add_program(bundle: Path) -> None:
    # autocrlf off: a Windows checkout must give the same bytes as a Linux one.
    archive = git(
        "-c", "core.autocrlf=false", "archive", "HEAD", "pilot", "config", "docs", "packaging"
    )
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(tmp, filter="data")
        source = Path(tmp)
        for name in ("pilot", "config", "docs"):
            shutil.copytree(source / name, bundle / "app" / name)
        for name in ("site", "tools"):
            shutil.copytree(source / "packaging" / name, bundle / name)
        (bundle / "service").mkdir()
        shutil.copyfile(
            source / "packaging" / "release-pilot-winsw.xml", bundle / "service" / f"{SERVICE}.xml"
        )
        shutil.copyfile(
            source / "packaging" / "现场安装和操作说明.md", bundle / "现场安装和操作说明.md"
        )


def write_sums(bundle: Path) -> None:
    lines = []
    for path in sorted(p for p in bundle.rglob("*") if p.is_file()):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {path.relative_to(bundle).as_posix()}\n")
    (bundle / "SHA256SUMS.txt").write_bytes("".join(lines).encode())


def write_zip(bundle: Path, target: Path) -> None:
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as out:
        for path in sorted(p for p in bundle.rglob("*") if p.is_file()):
            info = zipfile.ZipInfo(
                f"{bundle.name}/{path.relative_to(bundle).as_posix()}", (2026, 1, 1, 0, 0, 0)
            )
            info.compress_type = zipfile.ZIP_DEFLATED
            out.writestr(info, path.read_bytes())


def main() -> int:
    parser = argparse.ArgumentParser(description="打 Windows 离线安装包")
    parser.add_argument("--output", type=Path, default=REPO / "dist")
    args = parser.parse_args()
    version = (
        git("show", "-s", "--format=%cd-%h", "--date=format:%Y%m%d", "--abbrev=7", "HEAD")
        .decode()
        .strip()
    )
    args.output.mkdir(parents=True, exist_ok=True)
    target = args.output / f"release-pilot-{version}-windows.zip"
    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp) / f"release-pilot-{version}"
        add_python(bundle / "python")
        add_libraries(bundle / "python" / "Lib" / "site-packages")
        add_program(bundle)
        (bundle / "service" / f"{SERVICE}.exe").write_bytes(download(*WINSW))
        (bundle / "root").mkdir()
        for name, command in BUNDLE_BATS.items():
            (bundle / name).write_bytes(IN_BUNDLE.format(command=command).encode("ascii"))
        for name, command in ROOT_BATS.items():
            (bundle / "root" / name).write_bytes(IN_ROOT.format(command=command).encode("ascii"))
        (bundle / "VERSION.txt").write_bytes(version.encode())
        write_sums(bundle)
        write_zip(bundle, target)
    print(
        f"{target}\n大小 {target.stat().st_size} 字节\nSHA-256 {hashlib.sha256(target.read_bytes()).hexdigest()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
