"""The check before a build, on a small repository made for each test."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from pilot.__main__ import main
from pilot.precheck.check import Result, run_check, ticket_at_start
from pilot.precheck.cli import LAYOUT as LAYOUT_FILE
from pilot.precheck.cli import SUMMARY as SUMMARY_FILE
from pilot.precheck.cli import precheck_command
from pilot.precheck.inputs import (
    Layout,
    PrecheckError,
    answers_csv,
    load_answers,
    load_layout,
    parse_summary,
    read_summary,
    read_text,
)
from pilot.precheck.repo import Clone, Clones, open_code
from pilot.precheck.report import html_report, summary_lines, verdict

LAYOUT = Layout(deployed=("demo-gate", "demo-pay"), config=("conf/*",), ignore=("*.md",))


def pom(name: str, *needs: str, parent: str = "", scope: str = "") -> str:
    deps = "".join(
        f"<dependency><artifactId>{n}</artifactId>{f'<scope>{scope}</scope>' if scope else ''}</dependency>"
        for n in needs
    )
    above = f"<parent><artifactId>{parent}</artifactId></parent>" if parent else ""
    return (
        f'<project xmlns="http://maven.apache.org/POM/4.0.0">{above}<artifactId>{name}</artifactId>'
        f"<dependencies>{deps}</dependencies></project>"
    )


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self.git("init", "-q", "-b", "dev")
        # demo-gate -> demo-util -> demo-core; demo-pay -> demo-core
        self.commit(
            "DEMO-1 开始",
            {
                "demo-gate/pom.xml": pom("demo-gate", "demo-util"),
                "demo-pay/pom.xml": pom("demo-pay", "demo-core"),
                "demo-util/pom.xml": pom("demo-util", "demo-core"),
                "demo-core/pom.xml": pom("demo-core"),
            },
        )
        self.git("tag", "last")

    def git(self, *args: str) -> str:
        who = ["-c", "user.name=demo", "-c", "user.email=demo@example.com", "-c", "commit.gpgsign=false"]
        done = subprocess.run(["git", "-C", str(self.path), *who, *args], check=True, capture_output=True)
        return done.stdout.decode()

    def commit(self, message: str, files: dict[str, str]) -> None:
        for name, text in files.items():
            (self.path / name).parent.mkdir(parents=True, exist_ok=True)
            (self.path / name).write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def check(self, summary: str, layout: Layout = LAYOUT, **more: object) -> Result:
        text = summary if "：" in summary else "备单号\t类型\t模块\t文件\n" + summary
        return run_check(Clone(self.path), layout, read_summary(text), base="last", branch="dev", **more)  # type: ignore[arg-type]


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "code")


def whats(findings: list) -> list[str]:  # type: ignore[type-arg]
    return [f.what for f in findings]


def test_registered_work_is_clear(repo: Repo) -> None:
    repo.commit("DEMO-11 改支付\n\n正文", {"demo-pay/src/A.java": "1", "说明.md": "x"})
    repo.commit("DEMO-12 加表", {"sql/中文 表.sql": "1"})
    repo.commit("DEMO-13 加配置", {"conf/a.properties": "1"})
    result = repo.check(
        "DEMO-11\t普通\tdemo-pay\t\nDEMO-12\t数据库\tdemo-pay\tsql/中文 表.sql\n"
        "DEMO-13\t配置文件\tdemo-pay\ta.properties"
    )
    assert result.clear, result
    assert result.building == ["demo-pay"]
    assert result.commit_count == 3


def test_sql_and_config_without_ticket_are_missing(repo: Repo) -> None:
    repo.commit("加表", {"sql/a.sql": "1"})
    repo.commit("修正 DEMO-11 配置", {"conf/a.properties": "1"})
    repo.commit("DEMO-11 改支付", {"demo-pay/A.java": "1"})
    result = repo.check("DEMO-11\t普通\tdemo-pay\t")
    assert whats(result.missing) == ["配置文件 不会进包", "SQL 不会进包"]
    assert "没有写在提交信息的最开头" in result.missing[0].detail


def test_deleted_or_later_registered_sql_is_not_called_missing(repo: Repo) -> None:
    repo.commit("加表", {"sql/a.sql": "1", "sql/b.sql": "1"})
    repo.commit("DEMO-11 改表", {"sql/a.sql": "2"})
    (repo.path / "sql/b.sql").unlink()
    repo.commit("不要了", {})
    result = repo.check("DEMO-11\t数据库\tdemo-pay\tsql/a.sql")
    assert result.missing == []
    assert whats(result.unknown) == ["SQL 有一部分提交没用对备单号"]


def test_code_goes_in_only_with_its_module(repo: Repo) -> None:
    """Merged code of a module nobody named stays out; in a named module it goes in unregistered."""
    repo.commit("没写单号", {"demo-gate/A.java": "1"})
    repo.commit("也没写", {"demo-pay/A.java": "1"})
    repo.commit("DEMO-11 改支付", {"demo-pay/B.java": "1"})
    result = repo.check("DEMO-11\t普通\tdemo-pay\t")
    assert whats(result.missing) == ["demo-gate 的改动不会进包"]
    assert whats(result.extra) == ["demo-pay 会带上没登记的改动"]
    assert "也没写" in result.extra[0].commits[0]


def test_ticket_that_names_the_wrong_module(repo: Repo) -> None:
    repo.commit("DEMO-11 改入口", {"demo-gate/A.java": "1"})
    repo.commit("DEMO-12 改入口", {"demo-gate/B.java": "1"})
    result = repo.check("DEMO-11\t普通\tdemo-pay\t\nDEMO-12\t普通\tdemo-gate\t")
    assert whats(result.extra) == ["demo-gate 的改动靠别人的备单才进包"]
    only_wrong = repo.check("DEMO-11\t普通\tdemo-pay\t")
    assert "demo-gate 的改动不会进包" in whats(only_wrong.missing)


def test_ticket_without_commit_and_file_without_change(repo: Repo) -> None:
    repo.commit("DEMO-11 改支付", {"demo-pay/A.java": "1"})
    result = repo.check("DEMO-11\t数据库\tdemo-pay\tsql/a.sql\nDEMO-14\t普通\tdemo-pay\t")
    assert whats(result.missing) == ["备单 DEMO-11 登记的文件没有找到", "备单 DEMO-14 没有找到提交"]


def test_shared_module_asks_about_every_module_that_uses_it(repo: Repo) -> None:
    """demo-gate uses demo-core only through demo-util, and still carries its jar."""
    repo.commit("DEMO-11 改公共", {"demo-core/A.java": "1"})
    result = repo.check("DEMO-11\t普通\tdemo-pay\t")
    (question,) = result.open_questions
    assert (question.module, question.deployed) == ("demo-core", "demo-gate")
    key = (question.module, question.commit, question.deployed)
    assert repo.check("DEMO-11\t普通\tdemo-pay\t", answers={key: "没用到"}).clear
    repo.commit("DEMO-11 再改公共", {"demo-core/A.java": "2"})
    assert repo.check("DEMO-11\t普通\tdemo-pay\t", answers={key: "没用到"}).open_questions
    assert repo.check("DEMO-11\t普通\tdemo-pay、demo-gate\t").clear


def test_modules_from_poms_and_configuration(repo: Repo) -> None:
    repo.commit(
        "DEMO-11 挪依赖",
        {
            "pom.xml": pom("demo-parent", "demo-core"),
            "demo-gate/pom.xml": pom("demo-gate", parent="demo-parent"),
            "demo-pay/pom.xml": pom("demo-pay", "demo-core", scope="test"),
            "demo-core/A.java": "1",
        },
    )
    clone = Clone(repo.path)
    tip = clone.resolve("dev")
    _, needs = clone.maven_modules(tip, clone.files(tip))
    assert needs["demo-gate"] == {"demo-core"}, "the parent's dependencies are inherited"
    assert needs["demo-pay"] == set(), "a test jar is not in lib"
    told = Layout(("demo-gate", "demo-pay"), uses={"demo-pay": frozenset({"demo-core"})}, config=("conf/*",))
    result = repo.check("DEMO-11\t普通\tdemo-gate\t", told)
    assert ("demo-core", "demo-pay") in {(q.module, q.deployed) for q in result.questions}


def test_without_poms_the_gap_is_said(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "plain")
    for name in ("gate", "pay", "util", "core"):
        (repo.path / f"demo-{name}/pom.xml").unlink()
    repo.commit("DEMO-11 换掉", {"demo-gate/A.java": "1", "demo-pay/A.java": "1"})
    result = repo.check("DEMO-11\t普通\tdemo-pay,demo-gate\t")
    assert "模块关系不全" in whats(result.unknown)
    with pytest.raises(PrecheckError, match="demo-none"):
        repo.check("DEMO-11\t普通\tdemo-pay\t", Layout(("demo-none",)))


def test_merge_brings_the_commits_and_shows_hand_edits(repo: Repo) -> None:
    repo.git("checkout", "-q", "-b", "feature")
    repo.commit("DEMO-11 特性", {"demo-pay/A.java": "feature"})
    repo.git("checkout", "-q", "dev")
    repo.commit("DEMO-12 同一处", {"demo-pay/A.java": "dev"})
    summary = "DEMO-11\t普通\tdemo-pay\t\nDEMO-12\t普通\tdemo-pay\t"
    assert whats(repo.check(summary).missing) == ["备单 DEMO-11 没有找到提交"], "not merged yet"
    with pytest.raises(subprocess.CalledProcessError):
        repo.git("merge", "-q", "feature")
    repo.commit("Merge feature", {"demo-pay/A.java": "both"})
    result = repo.check(summary)
    assert result.missing == []
    assert "合并时手工改过文件" in whats(result.unknown)


def test_ticket_at_start() -> None:
    numbers = ["DEMO-1", "DEMO-10"]
    assert ticket_at_start("DEMO-10：改", numbers) == "DEMO-10"
    assert ticket_at_start("DEMO-1改", numbers) == "DEMO-1"
    assert ticket_at_start("DEMO-101 改", numbers) == ""
    assert ticket_at_start(" DEMO-1 改", numbers) == ""


def test_summary_forms() -> None:
    quoted = '序号\t备单号\t涉及模块\n1\tDEMO-1\t"demo-a\ndemo-b"\n2\tDEMO-1\tdemo-c\n'
    assert parse_summary(quoted)["DEMO-1"].modules == {"demo-a", "demo-b", "demo-c"}
    assert parse_summary("备单号|模块|路径\r\nDEMO-1|demo-a|sql\\a.sql\r\n")["DEMO-1"].files == {"sql/a.sql"}
    for bad, text in [("DEMO-1\tdemo-a", "表头"), ("备单号\t模块\n", "没有备单"), ("备单号\t模块\n\tdemo-a", "没有备单号")]:
        with pytest.raises(PrecheckError, match=text):
            parse_summary(bad)


FORM = """查看备单
* 分支
DEMO_P20261224_dev
任务编号：DEMO-202612-00001,DEMO-202612-00002
是否涉及第三方jar包变更：否
数据库备单号：DEMO-12, DEMO-14
配置文件或脚本备单号\tDEMO-13
涉及jar包：demo-gate,demo-pay
程序清单：sql\\中文 表.sql
/conf/a.properties
备注：conf/not-this.yml
"""


def form_of(branch: str = "b", sql: str = "", config: str = "", modules: str = "", files: str = "") -> str:
    return (
        f"分支：{branch}\n任务编号：T1\n数据库备单号（必填）：{sql}\n配置文件或脚本备单号：{config}\n"
        f"涉及jar包：{modules}\n程序清单：{files}\n"
    )


def test_a_table_may_have_the_tasks_above_it() -> None:
    table = read_summary("任务编号：T1,T2\n分支：b\n\n备单号\t模块\nDEMO-1\tdemo-pay\n")
    assert table.by_ticket and table.tasks == ["T1", "T2"] and table.branch == "b"
    assert table.modules == {"demo-pay"} and set(table.tickets) == {"DEMO-1"}
    with pytest.raises(PrecheckError, match="数据库备单号"):
        read_summary("任务编号：T1\n数据库备单号：DEMO-5\n备单号\t模块\nDEMO-1\tdemo-pay\n")


def test_the_form_of_the_ticket_platform_is_read() -> None:
    form = read_summary(FORM)
    assert {n: t.kinds for n, t in form.tickets.items()} == {
        "DEMO-12": {"数据库"},
        "DEMO-14": {"数据库"},
        "DEMO-13": {"配置文件"},
    }
    assert form.modules == {"demo-gate", "demo-pay"} and form.files == {"sql/中文 表.sql", "conf/a.properties"}
    assert form.tasks == ["DEMO-202612-00001", "DEMO-202612-00002"] and form.branch == "DEMO_P20261224_dev"
    assert not form.by_ticket
    only_code = read_summary(form_of(modules="demo-pay", sql="无"))
    assert not only_code.tickets and only_code.modules == {"demo-pay"} and not only_code.files
    for bad, why in (
        (form_of(), "没有备单号，也没有模块"),
        (form_of(sql="请看附件"), "看不懂"),
        (form_of(branch="a\nb", modules="demo-pay"), "只能有一个"),
        # What is not recognised must not take its numbers out of the release without a word.
        (form_of(modules="demo-pay").replace("\n数据库备单号", "\t数据库备单号"), "没有找到“数据库备单号”"),
        ("敏捷组：g\n" + form_of().replace("数据库备单号", "数据库的备单号"), "没有找到“数据库备单号”"),
    ):
        with pytest.raises(PrecheckError, match=why):
            read_summary(bad)


def test_the_form_is_compared_with_the_commits(repo: Repo) -> None:
    repo.commit("DEMO-12 加表", {"sql/中文 表.sql": "1"})
    repo.commit("DEMO-13 加配置", {"conf/a.properties": "1"})
    repo.commit("DEMO-20 改支付", {"demo-pay/A.java": "1"})
    form = FORM.replace(", DEMO-14", "")
    assert whats(repo.check(form).unknown) == ["登记的模块没有改动"]  # demo-gate
    repo.commit("DEMO-20 改入口", {"demo-gate/A.java": "1"})
    clear = repo.check(form)
    assert clear.clear, clear
    # The form does not list tickets that are only about code: a person has to look at those.
    assert whats(clear.unconfirmed) == ["DEMO-20"] and "DEMO-20 改支付" in html_report(clear, "x.csv")
    assert "1 个备单号要你核对" in verdict(clear) and "DEMO-20" in "".join(summary_lines(clear))

    repo.commit("改支付", {"demo-pay/B.java": "1"})
    repo.commit("DEMO-20 加表", {"sql/b.sql": "1"})
    repo.commit("DEMO-12 加表", {"sql/c.sql": "1"})
    found = repo.check(form.replace("sql\\中文", "sql/none.sql\nsql\\中文").replace("demo-gate,", ""))
    assert whats(found.missing) == ["程序清单里的文件没有找到改动", "SQL 不会进包", "demo-gate 的改动不会进包"]
    assert whats(found.extra) == ["demo-pay 会带上没登记的改动"]
    assert whats(found.unknown) == ["备单 DEMO-12 提交了没有登记的文件"]
    left = repo.check(form_of(sql="DEMO-12", modules="demo-gate"))
    assert "demo-pay 的改动不会进包" in whats(left.missing) and whats(left.unknown) == ["没有按文件核对"]


def test_layout_refuses_typos(tmp_path: Path) -> None:
    file = tmp_path / "layout.yaml"
    for text, message in [
        ("deploy: [a]", "不认识"),
        ("sql: ['*.sql']", "deployed"),
        ("deployed: a", "列表"),
        ("deployed: [a]\nuses: {b: [c]}", "不在"),
        ("deployed: [a", "格式"),
    ]:
        file.write_text(text, encoding="utf-8")
        with pytest.raises(PrecheckError, match=message):
            load_layout(file)


def test_command_from_end_to_end(repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo.commit("DEMO-11 改公共", {"demo-core/A.java": "1"})
    layout, summary, out = tmp_path / "layout.yaml", tmp_path / "汇总单.txt", tmp_path / "结果"
    layout.write_text("deployed: [demo-gate, demo-pay]\nconfig: ['conf/*']\n", encoding="utf-8")
    summary.write_bytes("备单号\t模块\nDEMO-11\tdemo-pay\n".encode("gbk"))
    args = ["precheck", "--repo", str(repo.path), "--base", "last", "--branch", "dev"]
    args += ["--summary", str(summary), "--layout", str(layout), "--out", str(out)]
    assert main(args) == 1
    assert "先不要跑流水线" in capsys.readouterr().out
    page = (out / "出包前检查.html").read_text(encoding="utf-8")
    assert "demo-gate" in page
    answers = out / "公共模块答复.csv"
    text = answers.read_bytes().decode("utf-8-sig")
    answers.write_bytes(text.rstrip("\r\n").encode("gbk") + "入口没用到\r\n".encode("gbk"))  # as Excel saves it
    assert main(args) == 0
    assert "入口没用到" in load_answers(answers).values()
    assert main([*args, "--branch", "none"]) == 2
    assert "请先更新代码" in capsys.readouterr().err
    before = repo.git("status", "--porcelain")
    assert before == "", "the clone is only read"


def test_page_escapes_what_developers_typed(repo: Repo) -> None:
    repo.commit("<script>x</script>", {"demo-pay/A.java": "1"})
    repo.commit("DEMO-11 改", {"demo-pay/B.java": "1"})
    page = html_report(repo.check("DEMO-11\t普通\tdemo-pay\t"), "x.csv")
    assert "&lt;script&gt;x" in page and "<script" not in page


def test_files_in_the_bundle_are_usable() -> None:
    folder = Path(__file__).resolve().parents[1] / "packaging" / "precheck"
    layout = load_layout(folder / LAYOUT_FILE)
    tickets = read_summary(read_text(folder / SUMMARY_FILE)).tickets
    assert {m for t in tickets.values() for m in t.modules} <= set(layout.deployed)


def test_what_is_left_out_is_said(tmp_path: Path, repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    folder = Path(__file__).resolve().parents[1] / "packaging" / "precheck"
    args = ["--layout", str(folder / LAYOUT_FILE), "--summary", str(folder / SUMMARY_FILE)]
    assert precheck_command([*args, "--repo", str(repo.path), "--out", str(tmp_path)]) == 2
    assert "从哪里开始比" in capsys.readouterr().err


def test_runs_without_the_libraries_of_the_platform() -> None:
    code = "import sys, pilot.precheck.cli; print(sorted(set(sys.modules) & {'fastapi', 'uvicorn', 'httpx'}))"
    done = subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True)
    assert done.stdout.strip() == "[]"


# ---- the kind of a ticket decides whether the build takes a file ----------------------


def test_files_under_a_code_ticket_stay_out(repo: Repo) -> None:
    """The builds are given the numbers of the database and configuration tickets only."""
    repo.commit("DEMO-11 改支付", {"demo-pay/A.java": "1", "sql/x.sql": "1", "conf/a.yml": "1"})
    result = repo.check("DEMO-11\t普通\tdemo-pay\t")
    assert whats(result.missing) == ["配置文件 不会进包", "SQL 不会进包"]
    assert "DEMO-11 不是数据库备单" in result.missing[1].detail
    crossed = repo.check("DEMO-11\t配置文件备单\tdemo-pay\tconf/a.yml")
    assert whats(crossed.missing) == ["SQL 不会进包"]


def test_files_of_a_ticket_without_a_kind_cannot_be_judged(repo: Repo) -> None:
    repo.commit("DEMO-11 改表", {"demo-pay/A.java": "1", "sql/x.sql": "1"})
    result = repo.check("DEMO-11\t\tdemo-pay\tsql/x.sql")
    assert not result.missing and whats(result.unknown) == ["不知道文件会不会进包"]


def test_what_a_ticket_registers_and_what_it_commits_are_compared(repo: Repo) -> None:
    repo.commit("DEMO-11 改表", {"sql/x.sql": "1", "sql/y.sql": "1"})
    repo.commit("DEMO-12 改表", {"demo-pay/A.java": "1"})
    result = repo.check("DEMO-11\t数据库\tdemo-pay\tx.sql\nDEMO-12\t数据库\tdemo-pay\t")
    assert whats(result.unknown) == ["备单 DEMO-11 提交了没有登记的文件", "数据库备单 DEMO-12 的提交里没有数据库的文件"]
    assert result.unknown[0].detail == "sql/y.sql"
    nothing_named = repo.check("DEMO-11\t数据库\tdemo-pay\t")
    assert "没有按文件核对" in whats(nothing_named.unknown)


def test_files_may_be_in_a_column_for_each_kind() -> None:
    text = (
        "备单号\t类型\t模块\t是否涉及SQL\tSQL路径\t配置文件路径\nDEMO-1\t数据库\tdemo-a\t是\ta.sql\tb.yml\n"
    )
    (ticket,) = parse_summary(text).values()
    assert ticket.files == {"a.sql", "b.yml"} and ticket.kinds == {"数据库"}


def test_a_commit_that_looks_like_a_number_survives_excel(tmp_path: Path) -> None:
    path = tmp_path / "a.csv"
    path.write_bytes(answers_csv([("demo-core", "12345e6789", "demo-gate", "没用到")]))
    assert "g12345e6789" in path.read_text(encoding="utf-8-sig")
    assert load_answers(path) == {("demo-core", "12345e6789", "demo-gate"): "没用到"}


# ---- a repository for every module ---------------------------------------------------


class Repos:
    """demo-gate and demo-pay both carry demo-core; each has its own repository."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self.each = {}
        for name, needs in (("demo-core", ()), ("demo-gate", ("demo-core",)), ("demo-pay", ("demo-core",))):
            repo = self.each[name] = Repo.__new__(Repo)
            repo.path = path / name
            repo.path.mkdir()
            repo.git("init", "-q", "-b", "old")
            repo.commit("DEMO-1 开始", {"pom.xml": pom(name, *needs)})

    def branch(self, *names: str) -> None:
        for name in names:
            self.each[name].git("checkout", "-q", "-b", "dev")

    def check(self, summary: str, base: str = "old") -> Result:
        text = "备单号\t类型\t模块\t文件\n" + summary
        return run_check(open_code(self.path), LAYOUT, read_summary(text), base=base, branch="dev")


@pytest.fixture
def repos(tmp_path: Path) -> Repos:
    return Repos(tmp_path / "all")


def test_a_shared_module_in_another_repository_is_asked_about(repos: Repos) -> None:
    repos.branch("demo-core", "demo-gate")  # demo-pay has no part in this batch, but carries demo-core
    repos.each["demo-core"].commit("DEMO-11 改公共", {"src/A.java": "1", "conf/a.yml": "1"})
    repos.each["demo-gate"].commit("DEMO-12 加表", {"sql/a.sql": "1"})
    result = repos.check("DEMO-11\t普通\tdemo-gate\t\nDEMO-12\t数据库\tdemo-gate\tsql/a.sql")
    assert [(q.module, q.deployed) for q in result.questions] == [("demo-core", "demo-pay")]
    assert whats(result.missing) == ["配置文件 不会进包"]  # conf/* counts inside of every repository
    assert result.repos_absent == ["demo-pay"] and not result.unknown, result
    assert "demo-pay" in html_report(result, "a.csv", "p.csv") and result.commit_count == 2


def test_a_registered_module_without_the_branch_is_missing(repos: Repos) -> None:
    repos.branch("demo-gate")
    repos.each["demo-gate"].commit("DEMO-11 改", {"src/A.java": "1"})
    result = repos.check("DEMO-11\t普通\tdemo-gate、demo-pay\t")
    assert "登记的模块没有这次的分支" in whats(result.missing)


def test_a_repository_without_a_start_or_not_updated_is_not_passed_over(repos: Repos) -> None:
    repos.branch("demo-gate", "demo-pay")
    repos.each["demo-pay"].git("branch", "-m", "old", "main")
    repos.each["demo-gate"].commit("DEMO-11 改", {"src/A.java": "1"})
    config = repos.path / "demo-core" / ".git" / "config"
    os.utime(config, (0, 0))
    result = repos.check("DEMO-11\t普通\tdemo-gate\t")
    assert whats(result.unknown) == ["有仓库没有查", "有仓库不是最新的"] and not result.clear
    assert whats(repos.check("DEMO-11\t普通\tdemo-gate\t", base="old,main").unknown) == ["有仓库不是最新的"]
    with pytest.raises(PrecheckError, match="没有一个仓库"):
        repos.check("DEMO-11\t普通\tdemo-gate\t", base="nowhere")


def test_an_update_that_failed_is_not_an_update(repos: Repos) -> None:
    repos.branch("demo-gate")
    gate = repos.each["demo-gate"]
    gate.commit("DEMO-11 改", {"src/A.java": "1"})
    assert repos.check("DEMO-11\t普通\tdemo-gate\t").clear
    gate.git("remote", "add", "origin", str(repos.path / "nowhere"))
    subprocess.run(["git", "-C", str(gate.path), "fetch"], capture_output=True, check=False)
    assert whats(repos.check("DEMO-11\t普通\tdemo-gate\t").unknown) == ["有仓库不是最新的"]


def test_no_new_commit_at_all_is_not_a_good_result(repos: Repos) -> None:
    repos.branch("demo-gate")
    result = run_check(open_code(repos.path), LAYOUT, read_summary(form_of(modules="demo-gate")), base="old", branch="dev")
    assert whats(result.unknown) == ["没有新的提交"] and not result.clear and result.repo_count == 3


def test_repositories_that_nobody_looked_at_are_named(repos: Repos, tmp_path: Path) -> None:
    repos.branch("demo-gate")
    repos.each["demo-gate"].commit("DEMO-11 改", {"src/A.java": "1"})
    repos.each["demo-core"].git("branch", "-m", "old", "work")
    clones = Clones(repos.path)
    clones.start("old")
    clones.finish("dev")
    points = tmp_path / "p.csv"
    points.write_bytes(clones.points_csv())
    # demo-core had neither branch, so where it stands is no start for the next time.
    assert "demo-core" not in points.read_text(encoding="utf-8-sig")

    with points.open("a", encoding="utf-8") as out:
        out.write("demo-util,g1234567\n")
    (repos.path / "group").mkdir()
    repos.each["demo-core"].path.rename(repos.path / "group" / "demo-core")
    result = repos.check("DEMO-11\t普通\tdemo-gate\t", base=str(points))
    found = {f.detail.split("：")[0] for f in result.unknown if f.what == "有仓库没有查"}
    assert found == {"demo-util", "group"}


def test_a_listed_file_that_two_repositories_have(repos: Repos) -> None:
    for name in ("demo-gate", "demo-pay"):
        repos.each[name].commit("DEMO-1 开始", {"conf/a.yml": "0"})
    repos.branch("demo-gate", "demo-pay")
    repos.each["demo-gate"].commit("DEMO-13 配置", {"conf/a.yml": "1"})
    text = form_of(config="DEMO-13", modules="demo-gate", files="conf/a.yml")
    result = run_check(open_code(repos.path), LAYOUT, read_summary(text), base="old", branch="dev")
    assert whats(result.unknown) == ["程序清单里的文件不止一个仓库有"]


def test_the_branch_of_the_server_counts(repos: Repos, tmp_path: Path) -> None:
    server = repos.each["demo-gate"]
    repos.branch("demo-gate")
    mine = tmp_path / "mine"
    mine.mkdir()
    server.git("clone", "-q", str(server.path), str(mine / "demo-gate"))
    server.commit("DEMO-11 改", {"src/A.java": "1"})
    subprocess.run(["git", "-C", str(mine / "demo-gate"), "fetch", "-q"], check=True)
    layout = Layout(deployed=("demo-gate",), config=("conf/*",))
    summary = read_summary("备单号\t类型\t模块\nDEMO-11\t普通\tdemo-gate\n")
    assert run_check(open_code(mine), layout, summary, base="old", branch="dev").commit_count == 1


def test_the_recorded_commits_are_the_next_start(
    repos: Repos, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repos.branch("demo-gate")
    repos.each["demo-gate"].commit("DEMO-11 改", {"src/A.java": "1"})
    (tmp_path / "s.txt").write_text("备单号\t类型\t模块\t文件\nDEMO-11\t普通\tdemo-gate\t\n", encoding="utf-8")
    (tmp_path / "l.yaml").write_text("deployed: [demo-gate, demo-pay]\nconfig: ['conf/*']\n", encoding="utf-8")
    common = ["--repo", str(repos.path), "--branch", "dev", "--summary", str(tmp_path / "s.txt")]
    common += ["--layout", str(tmp_path / "l.yaml"), "--out", str(tmp_path / "out")]
    assert precheck_command([*common, "--base", "old"]) == 0, capsys.readouterr()
    (points,) = (tmp_path / "out" / "提交号记录").iterdir()
    assert precheck_command([*common, "--base", str(points)]) == 1  # nothing new: the ticket has no commit
    assert "没有找到提交" in (tmp_path / "out" / "出包前检查.html").read_text(encoding="utf-8")
    (tmp_path / "other.csv").write_text("a,b\n", encoding="utf-8")
    assert precheck_command([*common, "--base", str(tmp_path / "other.csv")]) == 2
