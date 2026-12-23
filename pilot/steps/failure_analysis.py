"""Step P1-08: Build failure log classification, blame attribution, and optional LLM analysis."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from pilot.adapters.code_repo import CodeRepoClient, CodeRepoError
from pilot.core.judge import JudgeMode, JudgeSpec
from pilot.core.sanitize import SecretRedactor


@dataclass(frozen=True)
class FailureRule:
    failure_type: str
    category: str  # "code" | "env"
    label_zh: str
    action_hint_zh: str
    patterns: tuple[re.Pattern[str], ...]


FAILURE_RULES: tuple[FailureRule, ...] = (
    FailureRule(
        failure_type="code_syntax",
        category="code",
        label_zh="代码语法错误",
        action_hint_zh="请联系提交责任人修复语法错误后重新触发构建",
        patterns=(
            re.compile(r"SyntaxError", re.IGNORECASE),
            re.compile(r"unexpected token", re.IGNORECASE),
            re.compile(r"illegal start of expression", re.IGNORECASE),
        ),
    ),
    FailureRule(
        failure_type="code_compile",
        category="code",
        label_zh="代码编译失败",
        action_hint_zh="请联系提交责任人修复编译依赖或符号引用后重试",
        patterns=(
            re.compile(r"cannot find symbol", re.IGNORECASE),
            re.compile(r"compilation failure|compilation error", re.IGNORECASE),
            re.compile(r"error:\s+package\s+\S+\s+does not exist", re.IGNORECASE),
        ),
    ),
    FailureRule(
        failure_type="code_test",
        category="code",
        label_zh="单元测试失败",
        action_hint_zh="请联系提交责任人核对失败用例并修复代码",
        patterns=(
            re.compile(r"\bAssertionError\b", re.IGNORECASE),
            re.compile(r"Tests failed|There are test failures", re.IGNORECASE),
        ),
    ),
    FailureRule(
        failure_type="env_timeout",
        category="env",
        label_zh="构建环境网络超时",
        action_hint_zh="属于构建环境波动，环境恢复后点“重新构建”",
        patterns=(
            re.compile(r"Read timed out", re.IGNORECASE),
            re.compile(r"Connection timed out", re.IGNORECASE),
            re.compile(r"SocketTimeoutException", re.IGNORECASE),
        ),
    ),
    FailureRule(
        failure_type="env_disk_full",
        category="env",
        label_zh="构建节点磁盘空间不足",
        action_hint_zh="请联系运维清理构建节点磁盘后重试",
        patterns=(
            re.compile(r"No space left on device", re.IGNORECASE),
            re.compile(r"Disk quota exceeded", re.IGNORECASE),
        ),
    ),
    FailureRule(
        failure_type="env_node_offline",
        category="env",
        label_zh="构建节点离线断开",
        action_hint_zh="请检查构建代理节点在线状态后重试",
        patterns=(
            re.compile(r"(agent|worker|node)[^\n]{0,40}(offline|disconnected)", re.IGNORECASE),
            re.compile(r"ChannelClosedException", re.IGNORECASE),
        ),
    ),
)

#: category -> (label, advice) when only the category is known, not the exact failure type
CATEGORY_ADVICE: dict[str, tuple[str, str]] = {
    "code": ("代码问题", "请联系提交责任人看日志修复后重新构建"),
    "env": ("环境问题", "请先确认构建环境恢复正常，再重新构建"),
}

JUDGE_BUILD_FAILURE = JudgeSpec(
    id="build_failure",
    question="这次构建失败是代码的问题，还是构建环境的问题？",
    options={
        "code": "代码问题：编译、语法、测试或依赖声明有错，要改代码才能过",
        "env": "环境问题：网络、磁盘、节点或外部服务故障，不改代码、环境恢复后就能过",
        "unsure": "看不出来，或两种都有",
    },
    unsure="unsure",
    prompt_version="1",
    # Automatic use would save one click; not worth it before a first field trial shows the need.
    max_mode=JudgeMode.SUGGEST,
    # Either way round sends the wrong person to work.
    serious=frozenset({("code", "env"), ("env", "code")}),
)

#: Lines a build log itself marks as harmless: a retried timeout is a warning, not the cause.
QUIET_LINE_RE = re.compile(r"^[\[\]\d:.,TZ+\-/ ]*(?:INFO|WARN|WARNING|DEBUG|TRACE)\b", re.IGNORECASE)
TROUBLE_RE = re.compile(r"error|fatal|exception|fail|denied|refused|timed out|失败|错误", re.IGNORECASE)

FILE_LINE_RE = re.compile(r"(?P<file>[A-Za-z0-9_./-]+\.(?:java|py|ts|tsx|js|go|xml|sql)):(?P<line>\d+)")


@dataclass(frozen=True)
class LLMAnalysisConfig:
    enabled: bool = False
    base_url: str = ""
    model: str = "demo-model"
    api_key: str = ""
    max_log_chars: int = 2000
    timeout_sec: float = 10.0


@dataclass(frozen=True)
class FailureAnalysis:
    failure_type: str
    category: str
    label_zh: str
    matched_line: str
    file_path: str
    line_no: int | None
    blame: dict[str, Any] | None
    llm_suggestion: str
    copyable_summary: str
    action_hint_zh: str
    extra: dict[str, Any] = field(default_factory=dict)

    def to_evidence(self) -> dict[str, Any]:
        return {
            "failure_type": self.failure_type,
            "category": self.category,
            "label_zh": self.label_zh,
            "matched_line": self.matched_line,
            "file_path": self.file_path,
            "line_no": self.line_no,
            "blame": self.blame,
            "llm_suggestion": self.llm_suggestion,
            "copyable_summary": self.copyable_summary,
            "action_hint_zh": self.action_hint_zh,
        }


def classify_build_log(log_text: str) -> tuple[str, str, str, str, str]:
    """Return (failure_type, category, label_zh, action_hint_zh, matched_line).

    The last matching line wins, because that is what stopped the build. Signs of both a code
    and an environment problem are left as unknown rather than guessed.
    """
    lines = log_text.splitlines()
    hits = [
        (rule, line)
        for line in lines
        if not QUIET_LINE_RE.match(line)
        for rule in FAILURE_RULES
        if any(p.search(line) for p in rule.patterns)
    ]
    if hits and len({rule.category for rule, _ in hits}) == 1:
        rule, line = hits[-1]
        return (rule.failure_type, rule.category, rule.label_zh, rule.action_hint_zh, line.strip())
    fallback_line = next((ln.strip() for ln in lines if "[ERROR]" in ln), "")
    if not fallback_line and lines:
        fallback_line = lines[-1].strip()
    return (
        "unknown",
        "unknown",
        "未识别的构建失败",
        "请查看构建日志详情并人工定位原因",
        fallback_line,
    )


def excerpt_log(log_text: str, max_chars: int = 8000) -> str:
    """The part of a log worth reading: lines around trouble, and the end. Later lines win."""
    lines = [ln[:500] for ln in log_text.splitlines()]
    keep = set(range(max(0, len(lines) - 40), len(lines)))
    for i, line in enumerate(lines):
        if TROUBLE_RE.search(line) and not QUIET_LINE_RE.match(line):
            keep.update(range(max(0, i - 2), min(len(lines), i + 3)))
    picked: list[str] = []
    size = 0
    for i in sorted(keep, reverse=True):
        size += len(lines[i]) + 1
        if size > max_chars:
            break
        picked.append(lines[i])
    return "\n".join(reversed(picked))


def extract_file_line(log_text: str) -> tuple[str, int] | None:
    """Extract first relative source file:line reference from a build log."""
    m = FILE_LINE_RE.search(log_text)
    if not m:
        return None
    file_path = m.group("file").lstrip("/")
    return file_path, int(m.group("line"))


def _query_optional_llm(
    sanitized_log: str,
    *,
    llm_config: LLMAnalysisConfig,
    redactor: SecretRedactor,
) -> str:
    if not llm_config.enabled or not llm_config.base_url.strip():
        return ""
    truncated = sanitized_log[: max(64, llm_config.max_log_chars)]
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if llm_config.api_key:
        headers["Authorization"] = f"Bearer {llm_config.api_key}"
    payload = {
        "model": llm_config.model,
        "messages": [
            {
                "role": "system",
                "content": "你是构建失败分析助手，请用简洁中文指出根因和修复建议。",
            },
            {"role": "user", "content": truncated},
        ],
    }
    url = llm_config.base_url.rstrip("/") + "/chat/completions"
    try:
        with httpx.Client(trust_env=False, timeout=llm_config.timeout_sec) as client:
            resp = client.post(url, json=payload, headers=headers)
        if resp.status_code >= 400:
            return ""
        data = resp.json()
        choices = data.get("choices", [])
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message", {})
            if isinstance(msg, dict):
                return redactor.redact(str(msg.get("content", "")).strip(), scrub_paths=True)
    except (httpx.HTTPError, ValueError):
        return ""
    return ""


def analyze_build_failure(
    log_text: str,
    *,
    version_name: str,
    build_id: str,
    redactor: SecretRedactor,
    entries: list[dict[str, Any]] | None = None,
    code_repo: CodeRepoClient | None = None,
    llm_config: LLMAnalysisConfig | None = None,
) -> FailureAnalysis:
    """Classify a failed build log, attribute blame via GET-only code_repo, and build copyable summary."""
    sanitized_log = redactor.redact(log_text, scrub_paths=True)
    failure_type, category, label_zh, action_hint_zh, matched_line = classify_build_log(sanitized_log)
    file_line = extract_file_line(sanitized_log)
    file_path = file_line[0] if file_line else ""
    line_no = file_line[1] if file_line else None

    blame_info: dict[str, Any] | None = None
    if file_line and code_repo is not None and entries:
        for entry in entries:
            repo = str(entry.get("repo", "")).strip()
            if not repo:
                continue
            try:
                hit = code_repo.get_blame(repo, file_path, line_no or 1)
            except CodeRepoError:
                hit = None
            if hit is not None:
                blame_info = {
                    "repo": repo,
                    "module": str(entry.get("module", "")),
                    "file": str(hit.get("file", file_path)),
                    "line": int(hit.get("line", line_no or 1)),
                    "author": str(hit.get("author", "")),
                    "commit": str(hit.get("commit", "")),
                    "timestamp": str(hit.get("timestamp", "")),
                }
                break

    llm_suggestion = ""
    if llm_config is not None and llm_config.enabled:
        llm_suggestion = _query_optional_llm(sanitized_log, llm_config=llm_config, redactor=redactor)

    summary_lines = [
        f"【构建失败摘要】版本：{version_name}｜构建号：{build_id}",
        f"分类：{label_zh}（{failure_type} / {category}）",
    ]
    if matched_line:
        summary_lines.append(f"关键报错：{matched_line}")
    if blame_info is not None:
        summary_lines.append(
            f"定位责任人：{blame_info['author']}（{blame_info['repo']} {blame_info['file']}:{blame_info['line']}，提交 {blame_info['commit'][:8]}）"
        )
    elif file_path and line_no is not None:
        summary_lines.append(f"定位位置：{file_path}:{line_no}")
    if llm_suggestion:
        summary_lines.append(f"辅助建议：{llm_suggestion}")
    summary_lines.append(f"处理建议：{action_hint_zh}")

    copyable_summary = redactor.redact("\n".join(summary_lines), scrub_paths=True)
    return FailureAnalysis(
        failure_type=failure_type,
        category=category,
        label_zh=label_zh,
        matched_line=redactor.redact(matched_line, scrub_paths=True),
        file_path=file_path,
        line_no=line_no,
        blame=blame_info,
        llm_suggestion=llm_suggestion,
        copyable_summary=copyable_summary,
        action_hint_zh=action_hint_zh,
    )
