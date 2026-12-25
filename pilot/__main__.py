"""CLI entrypoint for ReleasePilot workbench with loopback-by-default host guard (P1-11)."""

from __future__ import annotations

import argparse
import ipaddress
import sys
from pathlib import Path

import uvicorn

from pilot.core.audit import AuditLogger
from pilot.core.auth import VALID_ROLES, AuthManager
from pilot.core.config import PilotConfig
from pilot.core.credentials import ALLOWED_CREDENTIAL_SYSTEMS, CredentialStore, current_account
from pilot.core.db import Database
from pilot.core.instance_lock import DataDirBusyError
from pilot.core.sanitize import SecretRedactor
from pilot.precheck.cli import precheck_command
from pilot.web.app import create_app

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback_host(host: str) -> bool:
    """Return True if host resolves to a loopback interface."""
    normalized = host.strip().lower()
    if normalized in LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def validate_bind_host(host: str, *, allow_lan: bool = False) -> str:
    """Enforce loopback-only binding unless allow_lan=True is explicitly requested."""
    if not allow_lan and not is_loopback_host(host):
        raise ValueError(
            f"安全限制：默认仅允许绑定本机回环地址（127.0.0.1），拒绝绑定 {host}；"
            "如确需局域网访问请显式传入 --allow-lan"
        )
    return host


def _secret_on_command_line(argv: list[str]) -> bool:
    """Refuse it before argparse does: argparse would echo the value back in its error message."""
    for arg in argv:
        name = arg.split("=", 1)[0].lower()
        if name in ("--secret", "--password", "--token", "--passwd"):
            print(f"不接受在命令行传入 {name}：凭据只从标准输入读取（命令行参数他人可见）", file=sys.stderr)
            return True
    return False


def _read_secret(prompt: str) -> str:
    if sys.stdin.isatty():
        import getpass

        return getpass.getpass(prompt)
    return sys.stdin.readline().rstrip("\r\n")


def set_user_command(argv: list[str]) -> int:
    """Create a workbench user or reset one, from the machine itself (also the first admin)."""
    if _secret_on_command_line(argv):
        return 2
    parser = argparse.ArgumentParser(prog="python -m pilot set-user", description="新建用户或重设密码")
    parser.add_argument("--data-dir", default=".pilot-data", help="数据目录路径")
    parser.add_argument("--username", required=True)
    parser.add_argument("--role", required=True, choices=sorted(VALID_ROLES))
    args = parser.parse_args(argv)
    db_path = PilotConfig(data_dir=Path(args.data_dir)).db_path
    if not db_path.is_file():
        print(f"没有找到数据库 {db_path}：请核对 --data-dir，并先启动一次服务", file=sys.stderr)
        return 2
    password = _read_secret("新密码（不回显）：")
    if sys.stdin.isatty() and _read_secret("再输一遍：") != password:
        print("两次输入不一致，未保存", file=sys.stderr)
        return 2
    redactor = SecretRedactor()
    db = Database(db_path)
    try:
        created = AuthManager(db, redactor, AuditLogger(db, redactor)).set_user(
            username=args.username, password=password, role=args.role, actor=f"cli:{current_account()}"
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        db.close()
    print(f"{'已新建' if created else '已更新'}用户 {args.username.strip()}（{args.role}）")
    return 0


def set_credential_command(argv: list[str]) -> int:
    """Store one credential as the account running this command (run it as the service account).

    The secret is read from standard input, never from the command line (which other local
    users can see in the process list) and never echoed.
    """
    if _secret_on_command_line(argv):
        return 2
    parser = argparse.ArgumentParser(prog="python -m pilot set-credential", description="录入凭据")
    parser.add_argument("--data-dir", default=".pilot-data", help="数据目录路径")
    parser.add_argument("--system", required=True, choices=sorted(ALLOWED_CREDENTIAL_SYSTEMS))
    parser.add_argument("--username", default="")
    parser.add_argument("--endpoint", default="")
    args = parser.parse_args(argv)
    secret = _read_secret("凭据（不回显）：")
    if not secret.strip():
        print("凭据为空，未保存", file=sys.stderr)
        return 2
    cfg = PilotConfig(data_dir=Path(args.data_dir))
    store = CredentialStore(cfg.credentials_dir, SecretRedactor())
    meta = store.set_credential(
        args.system,
        secret=secret,
        actor=f"cli:{current_account()}",
        username=args.username,
        endpoint=args.endpoint,
    )
    print(f"已保存 {meta.system} 凭据（账户 {meta.account}）。服务必须以同一账户运行。")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["set-credential"]:
        return set_credential_command(argv[1:])
    if argv[:1] == ["set-user"]:
        return set_user_command(argv[1:])
    if argv[:1] == ["precheck"]:
        return precheck_command(argv[1:])
    parser = argparse.ArgumentParser(description="ReleasePilot 发版工作台")
    parser.add_argument("--config", help="配置文件（YAML）；下面三项写了就以命令行为准")
    parser.add_argument("--host", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, help="监听端口（默认 8088）")
    parser.add_argument("--data-dir", help="数据目录路径（默认 .pilot-data）")
    parser.add_argument(
        "--allow-lan",
        action="store_true",
        help="显式允许监听非回环地址（需配合内网防火墙策略）",
    )
    args = parser.parse_args(argv)

    try:
        cfg = PilotConfig.from_yaml(Path(args.config)) if args.config else PilotConfig(port=8088)
        bind_host = validate_bind_host(args.host or cfg.host, allow_lan=args.allow_lan)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.data_dir:
        cfg.data_dir = Path(args.data_dir)
    try:
        app = create_app(cfg)
    except DataDirBusyError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    uvicorn.run(app, host=bind_host, port=args.port or cfg.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
