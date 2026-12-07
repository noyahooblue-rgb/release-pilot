"""CLI entrypoint for ReleasePilot workbench with loopback-by-default host guard (P1-11)."""

from __future__ import annotations

import argparse
import ipaddress
import sys
from pathlib import Path

import uvicorn

from pilot.core.config import PilotConfig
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ReleasePilot 发版工作台")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8088, help="监听端口（默认 8088）")
    parser.add_argument("--data-dir", default=".pilot-data", help="数据目录路径")
    parser.add_argument(
        "--allow-lan",
        action="store_true",
        help="显式允许监听非回环地址（需配合内网防火墙策略）",
    )
    args = parser.parse_args(argv)

    try:
        bind_host = validate_bind_host(args.host, allow_lan=args.allow_lan)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    cfg = PilotConfig(data_dir=Path(args.data_dir))
    app = create_app(cfg)
    uvicorn.run(app, host=bind_host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
