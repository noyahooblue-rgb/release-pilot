"""Install, configure, upgrade and roll back ReleasePilot on the Windows machine it runs on.

Runs with the Python inside the bundle. Layout of an installation:

    versions/<version>/   program files, one directory per version, never changed in place
    site/                 the site's configuration
    data/                 orders, work files and encrypted credentials
    backups/<time>/       database, credentials and configuration, copied before each switch
    service.exe, .xml     the Windows service; the .xml names the version in use
    current.txt           the version in use
    previous.txt          the version to go back to

Switching versions only rewrites the two small files, so going back is as quick as going forward.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]  # versions/<version>, or the unpacked bundle
DEFAULT_ROOT = r"C:\ReleasePilot"
SERVICE = "release-pilot-service"
ADMINS, SYSTEM = "*S-1-5-32-544", "*S-1-5-18"


class SetupError(Exception):
    """Something the person at the machine has to act on."""


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


def write(path: Path, text: str) -> None:
    """Never leave half a file behind: these name the version that runs."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(path)


# ---- the program files -------------------------------------------------------------


def verify(bundle: Path) -> str:
    """Compare every file with SHA256SUMS.txt; return the version of the bundle."""
    listed = {}
    for line in read(bundle / "SHA256SUMS.txt").splitlines():
        digest, _, name = line.partition("  ")
        listed[name] = digest
    if not listed:
        raise SetupError("找不到 SHA256SUMS.txt，安装包不完整，请重新解压")
    bad = []
    for name, digest in listed.items():
        path = bundle / name
        if not path.is_file():
            bad.append(name)
            continue
        with path.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != digest:
                bad.append(name)
    if bad:
        raise SetupError(
            f"安装包有 {len(bad)} 个文件缺失或被改动，例如 {bad[0]}。请重新解压或重新拷贝"
        )
    return read(bundle / "VERSION.txt")


def copy_version(bundle: Path, root: Path, version: str) -> None:
    target = root / "versions" / version
    if target.is_dir():
        verify(target)
        return
    partial = target.with_name(version + ".partial")
    if partial.exists():
        shutil.rmtree(partial)
    names = [line.partition("  ")[2] for line in read(bundle / "SHA256SUMS.txt").splitlines()]
    for name in [*names, "SHA256SUMS.txt"]:
        (partial / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(bundle / name, partial / name)
    partial.rename(target)


def service_xml(template: str, *, version: str, name: str, lan: bool) -> str:
    text = template.replace("@VERSION@", version)
    text = text.replace("<id>ReleasePilot</id>", f"<id>{name}</id>")
    text = text.replace("<name>ReleasePilot</name>", f"<name>{name}</name>")
    if lan:
        text = text.replace("--host 127.0.0.1", "--host 0.0.0.0 --allow-lan")
    return text


def installed(root: Path) -> tuple[str, bool]:
    """Service name and whether other machines may connect, from the service's own file."""
    path = root / f"{SERVICE}.xml"
    if not path.is_file():
        raise SetupError(f"{root} 里没有装过发版平台")
    tree = ET.parse(path).getroot()
    return tree.findtext("id") or "ReleasePilot", "--allow-lan" in (
        tree.findtext("arguments") or ""
    )


def use_version(root: Path, version: str, *, name: str, lan: bool) -> None:
    template = read(root / "versions" / version / "service" / f"{SERVICE}.xml")
    write(root / f"{SERVICE}.xml", service_xml(template, version=version, name=name, lan=lan))
    write(root / "current.txt", version)


# ---- configuration -----------------------------------------------------------------


def check_site(site: Path) -> int:
    """Load the configuration the way the service does; return the port."""
    from pilot.core.config import PilotConfig
    from pilot.steps.package_release import load_package_template

    name = "pilot.yaml"
    try:
        config = PilotConfig.from_yaml(site / name)
        name = "package-template.yaml"
        template = load_package_template(site / name)
    except UnicodeDecodeError as exc:
        raise SetupError(f"{name} 要存成 UTF-8 编码（记事本：另存为，编码选 UTF-8）") from exc
    except FileNotFoundError as exc:
        raise SetupError(f"site 目录里缺少 {name}") from exc
    except Exception as exc:
        raise SetupError(f"{name} 写得不对：{exc}") from exc
    if not config.relay_project:
        print("提醒：pilot.yaml 的 relay_project 还没填，填好之前不能组包入库。")
    if template.shape is not None:
        names = "、".join(f"{p.name}{'' if p.required else '（可选）'}" for p in template.shape.pipelines)
        print(f"一张单包含的子版本：{'、'.join(template.shape.letters)}；构建流水线：{names}。")
    return config.port


# ---- Windows -----------------------------------------------------------------------


def run(*command: str | Path) -> int:
    return subprocess.run([str(part) for part in command], check=False).returncode


def require_admin() -> None:
    import ctypes

    if not ctypes.windll.shell32.IsUserAnAdmin():  # type: ignore[attr-defined]
        raise SetupError("需要管理员权限：右键点这个文件，选“以管理员身份运行”")


def service_directory(name: str) -> Path | None:
    """Where the registered service of this name lives, or None when there is none."""
    import winreg

    try:
        with winreg.OpenKey(  # type: ignore[attr-defined]
            winreg.HKEY_LOCAL_MACHINE,  # type: ignore[attr-defined]
            rf"SYSTEM\CurrentControlSet\Services\{name}",
        ) as key:
            image = str(winreg.QueryValueEx(key, "ImagePath")[0])  # type: ignore[attr-defined]
    except FileNotFoundError:
        return None
    path = image.split('"')[1] if image.startswith('"') else image.split(".exe")[0] + ".exe"
    return Path(path).resolve().parent


def own_service(root: Path, name: str) -> bool:
    """True when the service is registered from this directory; refuse to touch anyone else's."""
    where = service_directory(name)
    if where is None:
        return False
    if where != root.resolve():
        raise SetupError(f"服务 {name} 属于另一个目录 {where}，没有动它。要装第二套请换一个服务名")
    return True


def service(root: Path, action: str) -> None:
    if run(root / f"{SERVICE}.exe", action) != 0:
        raise SetupError(f"服务操作 {action} 失败，原因见上面的提示和 {root / 'logs'}")


def stop(root: Path) -> None:
    run(root / f"{SERVICE}.exe", "stopwait")
    if port_open(check_port(root)):
        raise SetupError("服务没有停下来，已中止")


def check_port(root: Path) -> int:
    return check_site(root / "site")


def port_open(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def healthy(port: int, seconds: int = 60) -> bool:
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({})
    )  # an office proxy must not answer
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with opener.open(f"http://127.0.0.1:{port}/health", timeout=3) as reply:
                if b"release-pilot" in reply.read():
                    return True
        except OSError:
            pass
        time.sleep(1)
    return False


def start(root: Path, port: int) -> None:
    service(root, "start")
    if not healthy(port):
        raise SetupError(f"服务启动后 60 秒内打不开页面，日志在 {root / 'logs'}")


# ---- commands ----------------------------------------------------------------------


def backup(root: Path) -> Path:
    target = root / "backups" / time.strftime("%Y%m%d-%H%M%S")
    while target.exists():  # two within one second
        target = target.with_name(f"{target.name}-1")
    target.mkdir(parents=True)
    db = root / "data" / "pilot.db"
    if db.is_file():
        source, copy = sqlite3.connect(db), sqlite3.connect(target / "pilot.db")
        try:
            source.backup(copy)
        finally:
            source.close()
            copy.close()
    for name in ("site", "data/credentials"):
        if (root / name).is_dir():
            shutil.copytree(root / name, target / Path(name).name)
    return target


def set_user(root: Path, username: str, role: str) -> None:
    print(f"\n给 {username} 设置密码（输入时不显示）：")
    command = [sys.executable, "-I", "-X", "utf8", "-m", "pilot", "set-user", "--data-dir", str(root / "data")]
    for _ in range(3):
        if run(*command, "--username", username, "--role", role) == 0:
            return
    raise SetupError(f"{username} 的密码没有设成。用“重设密码.bat”再试")


def install(root: Path, *, name: str, port: int, lan: bool) -> None:
    require_admin()
    print("[1/5] 核对安装包……")
    version = verify(HERE)
    if root.exists():
        if any(root.iterdir()):
            raise SetupError(f"{root} 不是空目录。升级请用“升级.bat”；重新安装请换一个目录")
        root.rmdir()  # made anew below, so that rights somebody gave to the old one are gone
    if service_directory(name) is not None:
        raise SetupError(f"这台机器上已有名为 {name} 的服务，没有动它。要装第二套请换一个服务名")
    if port_open(port):
        raise SetupError(f"端口 {port} 已被占用，请换一个，例如 {port + 1}")

    try:
        _install(root, version, name=name, port=port, lan=lan)
    except (SetupError, OSError, KeyboardInterrupt) as exc:
        raise SetupError(
            f"{str(exc) or '已取消'}\n安装停在一半。先运行 {root} 里的“卸载服务.bat”（提示没有注册就不用管），再删掉这个目录重装"
        ) from exc


def _install(root: Path, version: str, *, name: str, port: int, lan: bool) -> None:
    print(f"[2/5] 复制到 {root}……")
    for part in ("data", "site", "logs", "backups", "versions"):
        (root / part).mkdir(parents=True, exist_ok=True)
    # Whoever can write here can change the program or reset an approver's password.
    if (
        run(
            "icacls",
            root,
            "/inheritance:r",
            "/grant:r",
            f"{ADMINS}:(OI)(CI)F",
            f"{SYSTEM}:(OI)(CI)F",
        )
        != 0
    ):
        raise SetupError("没能收紧目录权限，已停止安装")
    copy_version(HERE, root, version)
    for path in (HERE / "site").iterdir():
        shutil.copyfile(path, root / "site" / path.name)
    config = root / "site" / "pilot.yaml"
    write(config, read(config).replace("port: 8088", f"port: {port}", 1) + "\n")
    for path in (HERE / "root").iterdir():
        shutil.copyfile(path, root / path.name)
    shutil.copyfile(HERE / "service" / f"{SERVICE}.exe", root / f"{SERVICE}.exe")
    use_version(root, version, name=name, lan=lan)
    check_site(root / "site")

    print("[3/5] 注册并启动服务……")
    service(root, "install")
    # Its own account, which exists only for this service, instead of the all-powerful LocalSystem.
    account = rf"NT SERVICE\{name}"
    if run("sc.exe", "config", name, "obj=", account) != 0:
        raise SetupError("没能给服务换成专用账户")
    grants = [(root, "RX"), (root / "data", "M"), (root / "logs", "M")]
    if any(
        run("icacls", path, "/grant", f"{account}:(OI)(CI){right}") != 0 for path, right in grants
    ):
        raise SetupError("没能给服务账户授权")
    start(root, port)

    print("[4/5] 设置账号。默认双人放行：开单的人不能自己放行，所以要两个账号。")
    try:
        set_user(root, "admin", "admin")
        approver = input("放行人的登录名（直接回车跳过，以后用“重设密码.bat”建）：").strip()
        if approver:
            set_user(root, approver, "approver")
    except (SetupError, KeyboardInterrupt) as exc:  # the service runs; accounts can wait
        print(str(exc) or "账号没有建完，以后用“重设密码.bat”建。")

    print(f"\n[5/5] 装好了，版本 {version}。在这台机器上打开 http://127.0.0.1:{port}")
    if lan:
        print(
            f"别的电脑用这台机器的地址加端口 {port} 打开；打不开时请让管理员在防火墙放行这个端口。"
        )
    print(f"下一步：运行 {root} 里的“改配置.bat”，填上中转站的项目目录名。")


def go_back(root: Path, port: int, restore: Callable[[], None]) -> None:
    """Restore the former state and start it; say plainly when even that does not work."""
    try:
        run(root / f"{SERVICE}.exe", "stopwait")
        restore()
        try:
            start(root, port)
        except SetupError:
            if not healthy(port, 3):  # it may never have stopped
                raise
    except BaseException as exc:
        raise SetupError(
            f"换回之后也没有启动成功，发版平台现在是停着的：{str(exc) or '已取消'}\n"
            "急着发版就先照导出的手工步骤做，并把 logs 目录里的日志发给 Claude"
        ) from exc


def switch(root: Path, version: str) -> None:
    """Move the running service to another version; whatever goes wrong, the old one runs again."""
    name, lan = installed(root)
    if not own_service(root, name):
        raise SetupError(f"服务 {name} 没有注册，不能切换版本")
    port = check_port(root)
    old = read(root / "current.txt")
    try:
        stop(root)
        print(f"已备份到 {backup(root)}")
        use_version(root, version, name=name, lan=lan)
        start(root, port)
    except BaseException as exc:  # also when the window is told to stop with Ctrl+C
        print(f"没有换成：{str(exc) or '已取消'}\n正在换回原来的版本……")
        go_back(root, port, lambda: use_version(root, old, name=name, lan=lan))
        raise SetupError(f"{str(exc) or '已取消'}\n已换回 {old}，发版平台仍可使用") from exc
    write(root / "previous.txt", old)
    print(f"已从 {old} 换到 {version}，页面能打开。")


def upgrade(root: Path) -> None:
    require_admin()
    installed(root)
    print("核对安装包……")
    version = verify(HERE)
    if version == read(root / "current.txt"):
        raise SetupError(f"现在用的就是 {version}，不用升级")
    copy_version(HERE, root, version)
    switch(root, version)


def rollback(root: Path) -> None:
    require_admin()
    previous = read(root / "previous.txt")
    if not previous or not (root / "versions" / previous).is_dir():
        raise SetupError("没有可以换回的版本")
    switch(root, previous)


def configure(root: Path) -> None:
    """Edit, check, restart. The files on disk are always those the service runs with."""
    require_admin()
    name, _ = installed(root)
    if not own_service(root, name):
        raise SetupError(f"服务 {name} 没有注册")
    files = [root / "site" / filename for filename in ("pilot.yaml", "package-template.yaml")]
    before = {path: path.read_bytes() for path in files}
    try:
        old_port = check_port(root)
    except SetupError as exc:
        print(f"现在的配置就有问题：{exc}")
        old_port = 0

    def restore() -> None:
        for path, content in before.items():
            path.with_name(path.name + ".failed").write_bytes(path.read_bytes())
            path.write_bytes(content)

    stopped = False
    try:
        port = edit(root, files, old_port)
        stopped = True
        run(root / f"{SERVICE}.exe", "stopwait")
        start(root, port)
    except BaseException as exc:
        reason = str(exc) or "已取消"
        if stopped and old_port:
            print(f"没有生效：{reason}\n正在换回改之前的配置……")
            go_back(root, old_port, restore)
        else:
            restore()
        note = "已换回改之前的配置，你改的内容存在 site 目录的 .failed 文件里"
        if stopped and not old_port:
            note += "。改之前的配置本来就有问题，发版平台现在是停着的，请再运行一次“改配置.bat”"
        raise SetupError(f"{reason}\n{note}") from exc
    print(f"配置已生效：http://127.0.0.1:{port}")


def edit(root: Path, files: list[Path], old_port: int) -> int:
    """Let the person edit until the files are right; return the port."""
    while True:
        for path in files:
            run("notepad.exe", path)
            # Some versions of Notepad return at once, so closing the window is not a reliable sign.
            input(f"在记事本里改 {path.name}，保存后回到这里按回车……")
        try:
            port = check_port(root)
            if port == old_port or not port_open(port):
                return port
            print(f"端口 {port} 已被别的程序占用，请换一个。")
        except SetupError as exc:
            print(exc)
        input("现在的服务没有动。按回车重新打开文件修改，按 Ctrl+C 放弃……")


def password(root: Path) -> None:
    require_admin()
    installed(root)
    username = input("登录名：").strip()
    roles = {"1": "operator", "2": "approver", "3": "admin"}
    role = roles.get(input("角色：1 开单和操作的人　2 放行人　3 系统管理员。输入数字：").strip())
    if not username or role is None:
        raise SetupError("登录名或角色没有填对，没有改动")
    set_user(root, username, role)


def status(root: Path) -> None:
    name, lan = installed(root)
    port = check_port(root)
    print(f"版本：{read(root / 'current.txt')}　上一版：{read(root / 'previous.txt') or '无'}")
    print(f"服务：{name}　端口：{port}　别的电脑{'能' if lan else '不能'}访问")
    print("页面：正常" if healthy(port, seconds=5) else f"页面：打不开，日志在 {root / 'logs'}")


def uninstall(root: Path) -> None:
    require_admin()
    name, _ = installed(root)
    if not own_service(root, name):
        raise SetupError(f"服务 {name} 没有注册")
    if input(f"将停止并移除服务 {name}，数据和配置都保留。输入服务名确认：").strip() != name:
        raise SetupError("没有确认，什么都没改")
    run(root / f"{SERVICE}.exe", "stopwait")
    service(root, "uninstall")
    print(f"服务已移除。数据还在 {root}，不需要时由你自己删除。")


def ask(question: str, default: str) -> str:
    return input(f"{question}（直接回车用 {default}）：").strip() or default


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # type: ignore[union-attr]
    parser = argparse.ArgumentParser(prog="field_setup")
    commands = {f.__name__: f for f in (upgrade, rollback, configure, password, status, uninstall)}
    parser.add_argument("command", choices=["install", *commands])
    parser.add_argument("--dir", help="安装目录")
    parser.add_argument("--name", help="Windows 服务名")
    parser.add_argument("--port", type=int)
    parser.add_argument("--lan", choices=["yes", "no"], help="是否允许别的电脑访问")
    args = parser.parse_args(argv)
    try:
        # Run from an installation, this file sits in <root>/versions/<version>/tools.
        inside = HERE.parent.name == "versions"
        root = (
            Path(args.dir)
            if args.dir
            else HERE.parents[1]
            if inside
            else Path(ask("安装目录", DEFAULT_ROOT))
        )
        if not root.is_absolute():
            raise SetupError("安装目录要写完整路径，例如 D:\\ReleasePilot")
        if args.command == "install":
            name = args.name or ask("服务名", "ReleasePilot")
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,60}", name):
                raise SetupError("服务名只能用英文字母、数字、下划线和短横线，以字母开头")
            port = args.port or int(ask("端口", "8088"))
            lan = args.lan or ask("放行人要在别的电脑上打开页面吗？yes 或 no", "no")
            if lan not in ("yes", "no"):
                raise SetupError("最后一问只能回答 yes 或 no")
            install(root, name=name, port=port, lan=lan == "yes")
        else:
            commands[args.command](root)
    except (SetupError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"\n没有完成：{exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\n已取消", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
