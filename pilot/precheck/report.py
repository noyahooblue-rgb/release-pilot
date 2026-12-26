"""The result as one HTML page that opens anywhere, and as a few lines for the console."""

from __future__ import annotations

from html import escape
from pathlib import Path

from pilot.precheck.check import Finding, Result

#: The same look as the pages of the platform. packaging/build_bundle.py copies these files too.
_STATIC = Path(__file__).resolve().parents[1] / "web" / "static"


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


def _icon(name: str) -> str:
    return f'<svg class="i" aria-hidden="true"><use href="#{name}"></use></svg>'


def _table(title: str, lead: str, heads: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    """``rows``: cells that are already HTML."""
    return (
        f'<section class="section"><div class="section-head"><h2>{escape(title)}</h2><span class="count">{len(rows)}</span></div>'
        + (f'<p class="lead">{escape(lead)}</p>' if lead else "")
        + '<div class="table-wrap"><table class="data-table"><thead><tr>'
        + "".join(f"<th>{escape(h)}</th>" for h in heads)
        + "</tr></thead><tbody>"
        + "".join(f"<tr>{''.join(f'<td>{cell}</td>' for cell in row)}</tr>" for row in rows)
        + "</tbody></table></div></section>"
    )


def _section(title: str, findings: list[Finding], lead: str = "") -> str:
    if not findings:
        return ""
    return _table(
        title,
        lead,
        ("问题", "说明", "相关提交"),
        [(f"<b>{escape(f.what)}</b>", escape(f.detail), "<br>".join(escape(c) for c in f.commits)) for f in findings],
    )


def html_report(result: Result, answers_name: str, points_name: str = "") -> str:
    """``points_name``: the file with the commit of every repository, when there are several."""
    base = result.base.strip('"').replace("\\", "/").rsplit("/", 1)[-1] if result.base.lower().endswith(".csv") else result.base
    asked = (
        _table(
            "公共模块改了，这些部署模块没有填",
            f"没填的部署模块里仍是旧的 jar。由开发决定：到备单里补填，或者在 {answers_name} 里写明不用出的原因。",
            ("公共模块", "没填的部署模块", "最新提交", "不用出的原因"),
            [
                (f"<b>{escape(q.module)}</b>", escape(q.deployed), escape(q.commit), escape(q.reason) or "还没有答复")
                for q in result.questions
            ],
        )
        if result.questions
        else ""
    )
    good = result.clear and not result.unconfirmed
    facts = [
        ("分支", result.tip),
        (
            "查到哪里",
            f"最后一个提交在 {result.tip_date}，各仓库的提交号记在 {points_name}，下次出问题单版本时拿它做比较起点"
            if points_name
            else f"提交 {result.tip_sha}，{result.tip_date}，下次出问题单版本时拿它做比较起点",
        ),
        ("和谁比较", f"{base}，多了 {result.commit_count} 个提交"),
        ("汇总单", f"{result.ticket_count} 张备单"),
        ("会构建", "、".join(result.building) or "（备单里没有部署模块）"),
    ]
    if result.repo_count:
        facts.append(("查了几个仓库", f"{result.repo_count} 个"))
    if result.repos_absent:
        facts.append(("没有这个分支、所以没有比较的仓库", "、".join(result.repos_absent)))
    counts = [
        ("会漏掉", len(result.missing)),
        ("要开发答复", len(result.open_questions)),
        ("会多带", len(result.extra)),
        ("程序判断不了", len(result.unknown)),
    ]
    answered = len(result.questions) - len(result.open_questions)
    notes = {"要开发答复": f"另有 {answered} 项已写明原因" if answered else ""}
    cards = "".join(
        f'<article class="big"><header>{name}</header><div class="n">{n}<small class="unit">项</small></div>'
        f'<div class="sub">{notes.get(name) or ("" if n else "没有发现")}</div></article>'
        for name, n in counts
    )
    style = "\n".join((_STATIC / name).read_text(encoding="utf-8") for name in ("tokens.css", "app.css"))
    icons = (_STATIC / "icons.svg").read_text(encoding="utf-8").replace("<svg ", "<svg hidden ", 1)
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1"><title>出包前检查</title>'
        f'<style>{style}</style></head><body>{icons}<main class="container report">'
        f'<header class="page-head"><div><h1>出包前检查</h1><p class="meta"><span>{escape(result.tip)}</span>'
        f"<span>{escape(result.tip_date)}</span></p></div></header>"
        f'<section class="pub-strip" data-phase="{"done" if good else "fault"}"><div class="strip-main"><span class="strip-mark">'
        f'{_icon("check" if good else "alert-triangle")}</span><div class="grow"><h2>{escape(verdict(result))}</h2></div></div></section>'
        f'<div class="cards" style="margin-top:20px">{cards}</div>'
        + _section("请到备单平台核对是不是这次要出的备单", result.unconfirmed)
        + _section("会漏掉", result.missing)
        + asked
        + _section("会多带", result.extra)
        + _section("程序判断不了，请人核对", result.unknown)
        + '<section class="section"><div class="section-head"><h2>这次查了什么</h2></div><table class="data-table facts"><tbody>'
        + "".join(f"<tr><th>{escape(k)}</th><td>{escape(v)}</td></tr>" for k, v in facts)
        + "</tbody></table></section></main></body></html>\n"
    )
