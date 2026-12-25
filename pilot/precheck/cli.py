"""``python -m pilot precheck`` or ``python -m pilot.precheck``: run on the administrator's PC, next to a local clone of the code."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from pilot.precheck.check import run_check
from pilot.precheck.inputs import (
    PrecheckError,
    answers_csv,
    load_answers,
    load_layout,
    parse_summary,
    read_text,
)
from pilot.precheck.repo import Clone
from pilot.precheck.report import html_report, summary_lines, verdict

LAYOUT, SUMMARY = "出包前检查配置.yaml", "汇总单.txt"
REPORT, ANSWERS = "出包前检查.html", "公共模块答复.csv"


def _ask(question: str) -> str:
    """What was left out on the command line; the double-clicked file gives nothing."""
    if not sys.stdin.isatty():
        raise PrecheckError(f"没有写明{question}")
    answer = input(f"{question}：").strip().strip('"')
    if not answer:
        raise PrecheckError(f"没有填{question}")
    return answer


def precheck_command(argv: list[str] | None = None) -> int:
    """0: nothing found; 1: something to look at; 2: the check did not run."""
    parser = argparse.ArgumentParser(
        prog="python -m pilot precheck", description="出包前检查：拿已合并的提交和备单对照"
    )
    parser.add_argument("--repo", type=Path, help="本机的代码目录，先更新到最新；不写就用配置里的 repo")
    parser.add_argument("--base", help="从哪里开始比：上一批次的分支，或上一次出包时的提交号")
    parser.add_argument("--branch", help="这次出包用的分支")
    parser.add_argument("--summary", default=Path(SUMMARY), type=Path, help="从备单平台复制下来的汇总单（带表头）")
    parser.add_argument("--layout", default=Path(LAYOUT), type=Path, help="模块配置（YAML）")
    parser.add_argument("--out", default=Path("."), type=Path, help="结果放到哪个目录")
    args = parser.parse_args(argv)
    answers_path = args.out / ANSWERS
    try:
        layout = load_layout(args.layout)
        tickets = parse_summary(read_text(args.summary))
        answers = load_answers(answers_path)
        result = run_check(
            Clone(args.repo or Path(layout.repo or _ask("代码目录"))),
            layout,
            tickets,
            base=args.base or _ask("从哪里开始比（上一批次的分支，或上一次出包时的提交号）"),
            branch=args.branch or _ask("这次出包用的分支"),
            answers=answers,
        )
        page = html_report(result, ANSWERS)
        # Reasons for questions that are not asked now stay in the file: they may come back.
        rows = {(q.module, q.commit, q.deployed): q.reason for q in result.questions}
        table = [(*key, reason) for key, reason in (answers | rows).items()]
        args.out.mkdir(parents=True, exist_ok=True)
        if table:
            answers_path.write_bytes(answers_csv(table))
        (args.out / REPORT).write_text(page, encoding="utf-8")
    except PrecheckError as exc:
        print(f"没有查成：{exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"没有查成：写不了结果文件，请先关掉打开着的 {exc.filename}", file=sys.stderr)
        return 2
    print(verdict(result))
    print("\n".join(summary_lines(result)))
    print(f"详细结果：{(args.out / REPORT).resolve()}")
    return 0 if result.clear else 1
