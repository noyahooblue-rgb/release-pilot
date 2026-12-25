"""Build the Windows offline bundle: Python, the program and every library, nothing to download on site.

Run it on any machine with Python 3.11+, git and internet access, from a clean checkout:

    python packaging/build_bundle.py
    python packaging/build_bundle.py --helper PATH-TO-WEB-PILOT
    python packaging/build_bundle.py --precheck

The second form builds the browser helper instead, the program for a person's own desktop. The third
builds the check before a build, which needs neither the platform nor an installation.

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
#: The web-pilot commit in the helper; it must be on the main branch of that repository.
WEB_PILOT = "7d55f7549a632fddc52c9d9cfffc4f91a9d6a72a"
HELPER_BAT = (
    '@echo off\r\ncd /d "%~dp0"\r\npython\\python.exe -I -X utf8 -m pilot.helper_client\r\npause\r\n'
)
PRECHECK_BAT = (
    '@echo off\r\ncd /d "%~dp0"\r\npython\\python.exe -I -X utf8 -m pilot.precheck\r\npause\r\n'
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


def git(*args: str, repo: Path = REPO) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, stdout=subprocess.PIPE
    ).stdout


def unpack(target: Path, commit: str, *paths: str, repo: Path = REPO) -> None:
    # autocrlf off: a Windows checkout must give the same bytes as a Linux one.
    archive = git("-c", "core.autocrlf=false", "archive", commit, *paths, repo=repo)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(target, filter="data")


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


def add_libraries(site_packages: Path, *requirements: str) -> None:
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
        + [arg for name in requirements for arg in ("-r", str(PACKAGING / name))],
        check=True,
    )
    shutil.rmtree(site_packages / "bin", ignore_errors=True)
    shutil.rmtree(site_packages / "Scripts", ignore_errors=True)
    # The program is not a wheel (its pages would be left out); Python finds it through this file.
    (site_packages / "release-pilot.pth").write_bytes(b"../../../app\n")


def add_program(bundle: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        unpack(Path(tmp), "HEAD", "pilot", "config", "docs", "packaging")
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


def fill_platform(bundle: Path) -> None:
    site_packages = bundle / "python" / "Lib" / "site-packages"
    add_libraries(site_packages, "requirements-windows.txt")
    # The browser driver is 110 MB, and only the helper opens pages.
    shutil.rmtree(site_packages / "playwright" / "driver", ignore_errors=True)
    add_program(bundle)
    (bundle / "service" / f"{SERVICE}.exe").write_bytes(download(*WINSW))
    (bundle / "root").mkdir()
    for name, command in BUNDLE_BATS.items():
        (bundle / name).write_bytes(IN_BUNDLE.format(command=command).encode("ascii"))
    for name, command in ROOT_BATS.items():
        (bundle / "root" / name).write_bytes(IN_ROOT.format(command=command).encode("ascii"))


def fill_helper(bundle: Path, web_pilot: Path) -> None:
    """The helper runs from where it is unpacked: no installation, no administrator rights."""
    site_packages = bundle / "python" / "Lib" / "site-packages"
    add_libraries(site_packages, "requirements-windows.txt", "requirements-helper-windows.txt")
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp)
        unpack(source, "HEAD", "pilot", "packaging/浏览器助手使用说明.md")
        unpack(source, WEB_PILOT, "src/web_pilot", repo=web_pilot)
        shutil.copytree(source / "pilot", bundle / "app" / "pilot")
        shutil.copytree(source / "src" / "web_pilot", bundle / "app" / "web_pilot")
        shutil.copyfile(
            source / "packaging" / "浏览器助手使用说明.md", bundle / "浏览器助手使用说明.md"
        )
    (bundle / "启动助手.bat").write_bytes(HELPER_BAT.encode("ascii"))


def fill_precheck(bundle: Path) -> None:
    """Runs from where it is unpacked, on the PC that has the clone of the code."""
    add_libraries(bundle / "python" / "Lib" / "site-packages", "requirements-precheck-windows.txt")
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp)
        unpack(source, "HEAD", "pilot", "packaging/precheck")
        app = bundle / "app" / "pilot"
        shutil.copytree(source / "pilot" / "precheck", app / "precheck")
        shutil.copyfile(source / "pilot" / "__init__.py", app / "__init__.py")
        (app / "web" / "static").mkdir(parents=True)
        for name in ("tokens.css", "app.css", "icons.svg"):  # what precheck/report.py puts in its page
            style = Path("web", "static", name)
            shutil.copyfile(source / "pilot" / style, app / style)
        shutil.copytree(source / "packaging" / "precheck", bundle, dirs_exist_ok=True)
    (bundle / "出包前检查.bat").write_bytes(PRECHECK_BAT.encode("ascii"))


def main() -> int:
    parser = argparse.ArgumentParser(description="打 Windows 离线安装包")
    parser.add_argument("--output", type=Path, default=REPO / "dist")
    parser.add_argument("--helper", type=Path, metavar="WEB_PILOT", help="改打浏览器助手的包")
    parser.add_argument("--precheck", action="store_true", help="改打出包前检查的包")
    args = parser.parse_args()
    if args.helper and args.precheck:
        parser.error("--helper 和 --precheck 一次只能选一个")
    version = (
        git("show", "-s", "--format=%cd-%h", "--date=format:%Y%m%d", "--abbrev=7", "HEAD")
        .decode()
        .strip()
    )
    args.output.mkdir(parents=True, exist_ok=True)
    product = "release-pilot" + ("-helper" if args.helper else "-precheck" if args.precheck else "")
    target = args.output / f"{product}-{version}-windows.zip"
    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp) / f"{product}-{version}"
        add_python(bundle / "python")
        if args.helper:
            fill_helper(bundle, args.helper)
        elif args.precheck:
            fill_precheck(bundle)
        else:
            fill_platform(bundle)
        (bundle / "VERSION.txt").write_bytes(version.encode())
        write_sums(bundle)
        write_zip(bundle, target)
    print(
        f"{target}\n大小 {target.stat().st_size} 字节\nSHA-256 {hashlib.sha256(target.read_bytes()).hexdigest()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
