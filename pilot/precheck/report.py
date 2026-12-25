"""The result as one HTML page that opens anywhere, and as a few lines for the console."""

from __future__ import annotations

from html import escape
from pathlib import Path

from pilot.precheck.check import Finding, Result

_TOKENS = Path(__file__).resolve().parents[1] / "web" / "static" / "tokens.css"


def summary_lines(result: Result) -> list[str]:
    done = len(result.questions) - len(result.open_questions)
    return [
        f"会漏掉：{len(result.missing)} 项",
        f"要开发答复：{len(result.open_questions)} 项" + (f"（另有 {done} 项已写明原因）" if done else ""),
        f"会多带：{len(result.extra)} 项",
        f"程序判断不了：{len(result.unknown)} 项",
        *(
            [f"要你核对是不是这次出的备单：{'、'.join(f.what for f in result.unconfirmed)}"]
            if result.unconfirmed
            else []
        ),
    ]


def verdict(result: Result) -> str:
    if result.clear and result.unconfirmed:
        return f"能查的都没有问题，还有 {len(result.unconfirmed)} 个备单号要你核对是不是这次要出的，核对完再跑流水线"
    if result.clear:
        return "没有发现漏登记或多带的改动，可以跑流水线"
    if result.missing or result.open_questions:
        return "先不要跑流水线，把下面的问题处理完再查一次"
    return "没有发现会漏掉的改动，但下面几项要先核对"


def _section(title: str, findings: list[Finding], empty: str) -> str:
    if not findings:
        return f'<section class="card"><h3>{escape(title)}</h3><p class="order-meta">{escape(empty)}</p></section>'
    rows = "".join(
        f"<tr><td><strong>{escape(f.what)}</strong></td><td>{escape(f.detail)}</td>"
        f"<td>{'<br>'.join(escape(c) for c in f.commits) or '-'}</td></tr>"
        for f in findings
    )
    return (
        f'<section class="card"><h3>{escape(title)}（{len(findings)}）</h3><div class="table-wrap">'
        '<table class="data-table"><thead><tr><th>问题</th><th>说明</th><th>相关提交</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></div></section>"
    )


def html_report(result: Result, answers_name: str, points_name: str = "") -> str:
    """``points_name``: the file with the commit of every repository, when there are several."""
    base = result.base.strip('"').replace("\\", "/").rsplit("/", 1)[-1] if result.base.lower().endswith(".csv") else result.base
    questions = "".join(
        f"<tr><td><strong>{escape(q.module)}</strong></td><td>{escape(q.deployed)}</td><td>{escape(q.commit)}</td>"
        f"<td>{escape(q.reason) or '还没有答复'}</td></tr>"
        for q in result.questions
    )
    asked = (
        '<section class="card"><h3>公共模块改了，这些部署模块没有填'
        f"（{len(result.questions)}）</h3>"
        "<p>没填的部署模块里仍是旧的 jar。由开发决定：到备单里补填，或者在 "
        f"{escape(answers_name)} 里写明不用出的原因。</p>"
        '<div class="table-wrap"><table class="data-table"><thead><tr><th>公共模块</th><th>没填的部署模块</th>'
        f"<th>最新提交</th><th>不用出的原因</th></tr></thead><tbody>{questions}</tbody></table></div></section>"
        if result.questions
        else ""
    )
    tone = "alert-ok" if result.clear and not result.unconfirmed else "alert-warn"
    facts = (
        f"分支 {result.tip}（{f'最后一个提交在 {result.tip_date}，各仓库的提交号记在 {points_name}' if points_name else f'查到提交 {result.tip_sha}，{result.tip_date}'}"
        f"，下次出问题单版本时拿它做比较起点），和 {base} 相比多了 "
        f"{result.commit_count} 个提交；汇总单 {result.ticket_count} 张备单；"
        + (f"查了 {result.repo_count} 个仓库；" if result.repo_count else "")
        + f"会构建 {'、'.join(result.building) or '（备单里没有部署模块）'}"
        + (f"；没有这个分支、所以没有比较的仓库：{'、'.join(result.repos_absent)}" if result.repos_absent else "")
    )
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><title>出包前检查</title>'
        f"<style>{_TOKENS.read_text(encoding='utf-8')}</style></head><body><main class=\"container\">"
        f'<section class="card"><h2>出包前检查</h2><div class="alert {tone}">{escape(verdict(result))}</div>'
        f"<p>{'<br>'.join(escape(x) for x in summary_lines(result))}</p>"
        f'<p class="order-meta">{escape(facts)}</p></section>'
        + (
            _section("请到备单平台核对是不是这次要出的备单", result.unconfirmed, "")
            if result.unconfirmed
            else ""
        )
        + _section("会漏掉", result.missing, "没有发现")
        + asked
        + _section("会多带", result.extra, "没有发现")
        + _section("程序判断不了，请人核对", result.unknown, "没有")
        + "</main></body></html>\n"
    )
