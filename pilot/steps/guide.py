"""How to finish a release by hand from where it stands (always available, also as a file)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pilot.core.config import PilotConfig
from pilot.core.human_steps import AFTER_PUBLISH, BEFORE_SEAL, HumanTask, is_uploaded
from pilot.core.state_machine import Order, Stage
from pilot.steps.manual_results import COLUMNS
from pilot.steps.sub_versions import order_versions, package_parts

STEP_NAMES = {
    Stage.COLLECT_PLAN.value: "汇总模块清单",
    Stage.CHECK_MATERIALS.value: "核对材料",
    Stage.BUILD.value: "构建出包",
    Stage.PACKAGE.value: "组包",
    Stage.INGEST.value: "入库并封版",
    Stage.PENDING_APPROVAL.value: "放行",
    Stage.PUBLISHING.value: "推送到制品库",
}

#: Generic wording; a site replaces it with its own page names through ``step_guides``.
DEFAULT_GUIDES = {
    Stage.COLLECT_PLAN.value: "打开本版本的发版单，把每个模块抄成一行："
    + "、".join(COLUMNS)
    + "。可以从表格里直接复制粘贴。",
    Stage.CHECK_MATERIALS.value: "逐个模块核对：分支存在、提交号在这个分支上、有变更手册、需要 SQL 的有脚本。"
    "然后上传每个模块的变更手册。",
    Stage.BUILD.value: "到构建平台按清单里的模块构建。成功后下载产物 zip，上传到这里，并填写构建编号。",
    Stage.PACKAGE.value: "由平台组包并计算哈希，不需要人做。",
    Stage.INGEST.value: "把组好的包上传到中转站的目标路径，再封版。manifest.json 只用于核对，不要上传。",
    Stage.PENDING_APPROVAL.value: "由放行人在本页核对版本号后放行。这一步不能在别处代替。",
    Stage.PUBLISHING.value: "在中转站的发布页推送这个版本，等它显示已发布。",
}

#: The same steps when the release comes from the summary of its tickets.
SUMMARY_GUIDES = {
    Stage.COLLECT_PLAN.value: "在备单平台全选待出版本的备单，点版本确认，把汇总单的内容抄到对应的名称后面。"
    "这次是批次的最后一个功能版本时，再填上正式版本号，平台会把整个批次的内容补齐。",
    Stage.CHECK_MATERIALS.value: "从代码平台取出本批次的任务文档和安装、维护、应急手册，打成一个 zip 上传。"
    "zip 里的目录会原样放进每个版本的文档目录。",
    Stage.BUILD.value: "按下面列出的参数依次跑流水线，批次第一次出版本先从上一批次拷贝。跑完后填构建编号，上传产物。",
}

_ORDER = list(STEP_NAMES)


@dataclass(frozen=True)
class GuideItem:
    key: str
    name: str
    state: str  # done | now | next
    how: str
    note: str = ""


def _position(order: Order, stopped_at: str = "") -> int:
    if order.stage == Stage.PUBLISHED:
        return len(_ORDER)
    key = order.failed_stage if order.stage == Stage.NEEDS_ACTION else stopped_at or order.stage.value
    return _ORDER.index(key) if key in _ORDER else 0


def _facts(order: Order, key: str) -> str:
    """What a person needs to have at hand for one step."""
    plan = order.plan
    package: dict[str, Any] = plan.get("package", {})
    if key == Stage.BUILD.value and plan.get("build"):
        builds = plan["build"].get("parts") or [plan["build"]]
        return "；".join(
            f"{' '.join(filter(None, (b.get('name'), b.get('letter'), '')))}"
            f"{'构建编号 ' + b['build_id'] + '，' if b['build_id'] else ''}产物 SHA-256 {b['artifact_sha256']}"
            for b in builds
        )
    if key == Stage.PACKAGE.value and package:
        return f"共 {package['file_count']} 个文件，在数据目录的 work/packages/{package['order_rel_dir']}"
    if key in (Stage.INGEST.value, Stage.PUBLISHING.value) and package:
        result = plan.get("ingest" if key == Stage.INGEST.value else "publish", {})
        unchecked = "，内容没有和中转站核对过" if result.get("verified") is False else ""
        return f"目标路径 {'、'.join(p['target_path'] for p in package_parts(package))}{unchecked}"
    if key == Stage.PENDING_APPROVAL.value and plan.get("approval"):
        return f"放行人 {plan['approval']['approved_by']}"
    return ""


def build_guide(
    order: Order, config: PilotConfig, *, summary: bool = False, stopped_at: str = ""
) -> list[GuideItem]:
    """``summary``: releases of this site come from the summary of their tickets.
    ``stopped_at``: the step at which a cancelled order was left."""
    here = _position(order, stopped_at)
    done_tasks = order.plan.get("tasks", {})
    items: list[GuideItem] = []

    def add_tasks(before: str, reached: bool) -> None:
        for task in config.human_tasks:
            if task.before == before:
                items.append(_task_item(task, done_tasks.get(task.id), reached))

    for i, key in enumerate(_ORDER):
        add_tasks(key, i <= here)
        by_summary = SUMMARY_GUIDES if summary else {}
        how = config.step_guides.get(key) or by_summary.get(key) or DEFAULT_GUIDES[key]
        state = "done" if i < here else "now" if i == here else "next"
        if i == here and any(it.state == "now" for it in items):
            state = "next"  # a person's task comes first
        if key == Stage.INGEST.value:
            # In between: the files are uploaded, people check them, and only then they are sealed.
            add_tasks(BEFORE_SEAL, i < here or (i == here and is_uploaded(order.plan)))
            if i == here and any(it.state == "now" for it in items):
                state = "next"
        items.append(GuideItem(key, STEP_NAMES[key], state, how, _facts(order, key)))
    add_tasks(AFTER_PUBLISH, order.stage == Stage.PUBLISHED)
    return items


def _task_item(task: HumanTask, done: dict[str, Any] | None, reached: bool) -> GuideItem:
    if done:
        return GuideItem(task.id, task.name, "done", task.how, f"{done['by']}：{done['result']}")
    return GuideItem(task.id, task.name, "now" if reached else "next", task.how)


def _field_line(name: str, value: str) -> str:
    lines = value.split("\n")
    if len(lines) == 1:
        return f"- {name}：{value or '（留空）'}"
    return "\n".join([f"- {name}（一行一个）：", "", *(f"      {x}" for x in lines), ""])


def guide_text(
    order: Order,
    config: PilotConfig,
    *,
    summary: bool = False,
    parameters: list[tuple[str, list[tuple[str, str]]]] | None = None,
) -> str:
    """The guide as Markdown, readable without this platform."""
    marks = {"done": "已完成", "now": "现在做", "next": "接下来"}
    lines = [f"# {order.version_name} 发版步骤", "", f"单号 {order.id}，开单人 {order.created_by}。", ""]
    versions = order_versions(order.plan)
    if versions:
        lines += [f"包含子版本：{'、'.join(v.name for v in versions)}。", ""]
    if order.stage == Stage.CANCELLED:
        lines += ["这张单已中止。", ""]
    if order.stage == Stage.NEEDS_ACTION and order.reason_message:
        lines += [f"当前停在这里：{order.reason_message}", ""]
    for no, item in enumerate(build_guide(order, config, summary=summary), start=1):
        lines.append(f"## {no}. {item.name}（{marks[item.state]}）")
        lines.append("")
        lines += [t for t in (item.how if item.state != "done" else "", item.note) if t]
        lines.append("")
    for pipeline, fields in parameters or []:
        lines += [f"## 填到{pipeline}", "", *(_field_line(*f) for f in fields), ""]
    if parameters:
        lines += ["## 本次任务", "", *(f"- {t}" for t in order.plan.get("release_tasks", []))]
    entries = [] if parameters else order.plan.get("entries", [])
    if entries:
        lines += ["## 模块清单", "", "| " + " | ".join(COLUMNS) + " |", "|" + " --- |" * len(COLUMNS)]
        for e in entries:
            cells = [e["module"], e["repo"], e["branch"], e["commit"], e["manual_path"]]
            cells.append("是" if e.get("sql_flag") else "否")
            lines.append("| " + " | ".join(str(c).replace("|", "/") for c in cells) + " |")
    return "\n".join(lines).rstrip() + "\n"
