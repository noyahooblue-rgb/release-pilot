"""Texts to send to colleagues when an order waits for them. The platform sends nothing by itself."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from urllib.parse import urlparse

from pilot.core.config import PilotConfig
from pilot.core.human_steps import BEFORE_SEAL, HUMAN_TASK, open_tasks, uploaded_paths
from pilot.core.state_machine import Order, Stage
from pilot.steps.sub_versions import package_parts


@dataclass(frozen=True)
class Notice:
    title: str
    text: str
    #: What the person has to add, because this computer knows only its own name for it.
    missing: str = ""


def reachable(url: str) -> str:
    """``url`` without a path or an account; "" when only this computer can open it."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
    except ValueError:  # typed wrong by whoever stored it: the pages have to work all the same
        return ""
    if parsed.scheme not in ("http", "https") or host in ("", "localhost"):
        return ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass  # a name
    else:
        if address.is_loopback or address.is_unspecified:
            return ""
    return f"{parsed.scheme}://{f'[{host}]' if ':' in host else host}{port}"


def notice_for(order: Order, config: PilotConfig, *, page: str, relay: str) -> Notice | None:
    """What to tell whom while the order stands where it is.

    ``page`` and ``relay``: addresses of this platform and of the relay, "" when others cannot open them.
    """
    where = [f"中转站地址：{relay}" if relay else ""]
    if package_parts(order.plan.get("package", {})):
        where.append("\n".join(["中转站位置：", *uploaded_paths(order.plan)]))
    link = f"发版单：{page}/orders/{order.id}" if page else ""
    no_relay = "" if relay else "中转站的地址平台只知道本机的写法，别人打不开，请自己补上。"
    no_page = "" if page else "你是用本机地址打开的，所以没有带发版单链接；用这台电脑的 IP 打开本页就会带上。"
    if order.stage == Stage.NEEDS_ACTION and order.reason_code == HUMAN_TASK:
        if not order.plan.get("ingest", {}).get("uploaded") or not open_tasks(config.human_tasks, order.plan, BEFORE_SEAL):
            return None
        tasks = [str(t) for t in order.plan.get("release_tasks", [])]
        lines = [
            f"【请核对】{order.version_name} 已上传到中转站，还没有封版，请本次任务的开发核对包里有没有自己的改动。",
            "执行码看 class 和 lib 里的 jar，有数据库和配置文件改动的，也看 SQL 包和配置文件。",
            f"本次任务：{'、'.join(tasks)}" if tasks else "",
            *where,
            "没问题，回复“任务编号 + 已核对”；有问题，请尽快说明缺了什么，封版之后就不能直接改了。",
        ]
        # Without a link to the order: developers have no account here.
        return Notice("请开发核对", _join(lines), no_relay)
    if order.stage == Stage.PENDING_APPROVAL:
        warnings = order.plan.get("package", {}).get("warnings", [])
        lines = [
            f"【请放行】{order.version_name} 已封版，等你放行。放行后会推送到制品库，不能撤回。",
            f"页面上有 {len(warnings)} 条提醒，请逐条看过再放行。" if warnings else "",
            *where,
            link,
        ]
        return Notice("请放行人处理", _join(lines), no_page)
    if order.stage == Stage.PUBLISHED:
        return Notice("告诉大家已经发完", _join([f"【已推送】{order.version_name} 已推送到制品库。", *where]), no_relay)
    return None


def _join(lines: list[str]) -> str:
    return "\n".join(line for line in lines if line)
