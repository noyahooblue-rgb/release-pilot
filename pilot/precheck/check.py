"""The rules: what the build will leave out, what it will bring along, and what nobody decided.

How a release is built on site (told by its administrator):
- the build takes everything on the branch, and only the deployed modules named in the summary;
- SQL and configuration files are picked by the ticket number at the very start of the commit message;
- a deployed module that is not named keeps the old jar of a shared module.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

from pilot.precheck.inputs import CONFIG_KIND, SQL_KIND, Layout, PrecheckError, Summary, Ticket
from pilot.precheck.repo import Clone, Clones, Commit


@dataclass(frozen=True)
class Finding:
    what: str
    detail: str
    commits: tuple[str, ...] = ()


@dataclass(frozen=True)
class Question:
    """A shared module changed; this deployed module uses it but is not built."""

    module: str
    commit: str
    deployed: str
    reason: str = ""


@dataclass
class Result:
    base: str
    tip: str
    tip_sha: str
    tip_date: str
    commit_count: int
    ticket_count: int
    building: list[str]
    #: Will be missing from the release.
    missing: list[Finding] = field(default_factory=list)
    questions: list[Question] = field(default_factory=list)
    #: Will be in the release although nobody registered it.
    extra: list[Finding] = field(default_factory=list)
    #: The program could not judge these.
    unknown: list[Finding] = field(default_factory=list)
    #: Tickets of commits that go in, but that this kind of summary does not list: a person has to look.
    unconfirmed: list[Finding] = field(default_factory=list)
    #: Several repositories: those that have no such branch, so nothing of them was compared.
    repos_absent: list[str] = field(default_factory=list)
    #: 0: the code is one repository.
    repo_count: int = 0

    @property
    def open_questions(self) -> list[Question]:
        return [q for q in self.questions if not q.reason]

    @property
    def clear(self) -> bool:
        return not (self.missing or self.open_questions or self.extra or self.unknown)


def _matches(path: str, patterns: Iterable[str]) -> bool:
    """``*`` also crosses directories: "*.sql" is every SQL file, "conf/*" everything below conf."""
    return any(fnmatchcase(path.lower(), p.lower()) for p in patterns)


def ticket_at_start(message: str, numbers: Iterable[str]) -> str:
    """The registered number at the very start of the message, or "". DEMO-10 is not DEMO-101."""
    for number in sorted(numbers, key=len, reverse=True):
        rest = message[len(number) :]
        if message.startswith(number) and not re.match(r"[A-Za-z0-9]", rest):
            return number
    return ""


def _mentions(message: str, numbers: Iterable[str]) -> str:
    for n in sorted(numbers, key=len, reverse=True):
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(n)}(?![A-Za-z0-9])", message):
            return n
    return ""


def _why_no_ticket(commit: Commit, tickets: dict[str, Ticket]) -> str:
    number = _mentions(commit.message, tickets)
    if number:
        return f"{number} 没有写在提交信息的最开头"
    return "提交信息开头没有这次汇总单里的备单号"


def _why_not_taken(commit: Commit, tickets: dict[str, Ticket], kind: str) -> str:
    """Why the build does not pick a SQL or configuration file of this commit."""
    number = ticket_at_start(commit.message, tickets)
    return f"{number} 不是{kind}备单" if number else _why_no_ticket(commit, tickets)


def _same_file(path: str, named: str) -> bool:
    """The summary may name the file with less of its path than the repository does."""
    return path == named or path.endswith(f"/{named}")


def _line(commit: Commit) -> str:
    return f"{commit.repo + ' ' if commit.repo else ''}{commit.sha[:10]} {commit.author} {commit.date} {commit.title}"


class _Modules:
    def __init__(self, layout: Layout, clone: Clone, tip: str, files: set[str]) -> None:
        by_dir, needs = clone.maven_modules(tip, files)
        for name in [*layout.deployed, *(m for used in layout.uses.values() for m in used)]:
            if name not in by_dir.values():
                by_dir[name] = name  # without a pom the directory is named like the module
        for name, directory in layout.dirs.items():
            by_dir = {d: n for d, n in by_dir.items() if n != name} | {directory: name}
        roots = {str(p) for f in files for p in PurePosixPath(f).parents}
        lost = sorted(n for d, n in by_dir.items() if d and d not in roots)
        if lost:
            raise PrecheckError(f"代码里没有找到这些模块的目录：{'、'.join(lost)}。请在配置的 dirs 里写明")
        self._by_dir = by_dir
        self.known = set(by_dir.values())
        uses = {d: set(layout.uses.get(d, needs.get(d, set()))) for d in layout.deployed}
        #: Module -> deployed modules that carry it.
        self.carriers = {
            m: frozenset(d for d in layout.deployed if m == d or m in uses[d]) for m in self.known
        }
        self.uses_known = all(d in layout.uses or d in needs for d in layout.deployed)

    def repo_of(self, module: str) -> str:
        """The first directory of a module: its repository when there is one for every module."""
        return next((d.split("/", 1)[0] for d, n in self._by_dir.items() if n == module), "")

    def of(self, path: str) -> str:
        """The module of a file: the closest directory above it that is one."""
        for parent in PurePosixPath(path).parents:
            key = "" if str(parent) == "." else str(parent)
            if key in self._by_dir:
                return self._by_dir[key]
        return ""


def run_check(
    clone: Clone,
    layout: Layout,
    summary: Summary,
    *,
    base: str,
    branch: str,
    answers: dict[tuple[str, str, str], str] | None = None,
) -> Result:
    if isinstance(clone, Clones):
        clone.start(base)
        clone.finish(branch)
        base_sha, tip = "", ""
    else:
        base_sha, tip = clone.resolve(base), clone.resolve(branch)

    def in_place(path: str, patterns: Iterable[str]) -> bool:
        """By its path in the repository as well, so that one rule serves all of them."""
        return _matches(path, patterns) or _matches(clone.inner(path), patterns)

    files = clone.files(tip)
    modules = _Modules(layout, clone, tip, files)
    commits = clone.commits(base_sha, tip)
    tickets = summary.tickets
    registered = summary.modules
    a_ticket = re.compile(rf"(?:{layout.ticket})(?![A-Za-z0-9])")
    unconfirmed: dict[str, list[Commit]] = {}
    ticket_modules: dict[str, set[str]] = {}
    building = {d for d in layout.deployed if d in registered}
    result = Result(base, branch, tip, clone.date(tip), len(commits), len(tickets), sorted(building))

    result.repos_absent, result.repo_count = list(clone.absent), clone.count
    if clone.unstarted:
        what = f"{'、'.join(clone.unstarted)}：这些仓库有这次的分支，但没有 {base}，不知道从哪里开始比"
        result.unknown.append(Finding("有仓库没有查", what))
    if clone.stale:
        what = f"{'、'.join(clone.stale)}：超过一天没有更新，或者上一次更新失败了，请更新代码再查一次"
        result.unknown.append(Finding("有仓库不是最新的", what))
    if clone.gone:
        what = f"{'、'.join(clone.gone)}：提交号记录里有，代码目录里却没有"
        result.unknown.append(Finding("有仓库没有查", what))
    if clone.deeper:
        what = f"{'、'.join(clone.deeper)}：里面还有仓库。请把所有仓库直接放在代码目录下面，不要多一层文件夹"
        result.unknown.append(Finding("有仓库没有查", what))
    if not commits:
        what = f"{branch} 和 {base} 相比一个提交都没有，请核对是不是选错了比较的起点"
        result.unknown.append(Finding("没有新的提交", what))
    lost = sorted(m for m in registered if modules.repo_of(m) in clone.absent)
    if lost:
        what = f"{'、'.join(lost)} 填在备单里，但它的仓库没有 {branch} 这个分支"
        result.missing.append(Finding("登记的模块没有这次的分支", what))
    if not modules.uses_known:
        result.unknown.append(
            Finding("模块关系不全", "有部署模块既没有 pom.xml，也没有在配置的 uses 里写它用到哪些模块，公共模块漏填查不全")
        )
    if not layout.config:
        result.unknown.append(Finding("配置文件没有查", "配置里没有用 config 写明配置文件放在哪些目录"))
    strange = sorted(registered - modules.known)
    if strange:
        result.unknown.append(Finding("备单里有不认识的模块", "、".join(strange)))

    by_ticket: dict[str, list[Commit]] = {}
    loose_files: dict[str, list[Commit]] = {}
    taken: dict[str, set[str]] = {}
    untyped: dict[tuple[str, str], list[Commit]] = {}
    not_built: dict[str, list[Commit]] = {}
    extra: dict[tuple[str, str], list[Commit]] = {}
    wrong_module: dict[tuple[str, str], list[Commit]] = {}
    unplaced: dict[str, list[Commit]] = {}
    changed: dict[str, list[Commit]] = {}

    def add(store: dict, key: object, commit: Commit) -> None:  # type: ignore[type-arg]
        seen = store.setdefault(key, [])
        if commit not in seen:
            seen.append(commit)

    for commit in commits:
        number = ticket_at_start(commit.message, tickets)
        if number:
            by_ticket.setdefault(number, []).append(commit)
        # The form does not list the tickets about code, so their numbers cannot be looked up.
        other = None if number or summary.by_ticket else a_ticket.match(commit.message)
        for path in commit.files:
            if in_place(path, layout.ignore):
                continue
            if in_place(path, (*layout.sql, *layout.config)):
                kind = SQL_KIND if in_place(path, layout.sql) else CONFIG_KIND
                if number and tickets[number].is_kind(kind):
                    taken.setdefault(number, set()).add(path)
                elif path not in files:
                    pass  # a file that is gone by now cannot be missing from the release
                elif number and not tickets[number].kinds:
                    add(untyped, (number, path), commit)
                else:
                    add(loose_files, path, commit)
                continue
            module = modules.of(path)
            carriers = modules.carriers.get(module, frozenset())
            if not carriers:
                add(unplaced, module or path, commit)
                continue
            add(changed, module, commit)
            if not carriers & building:
                add(not_built, module, commit)
            elif other:
                add(unconfirmed, other.group(), commit)
                ticket_modules.setdefault(other.group(), set()).add(module)
            elif not number:
                add(extra, (module, _why_no_ticket(commit, tickets)), commit)
            elif summary.by_ticket and not tickets[number].modules & (carriers | {module}):
                add(wrong_module, (module, number), commit)

    def lines(found: list[Commit]) -> tuple[str, ...]:
        return tuple(_line(c) for c in found)

    result.unconfirmed = [
        Finding(number, "、".join(sorted(ticket_modules[number])), lines(found))
        for number, found in sorted(unconfirmed.items())
    ]
    files_named = bool(summary.files)
    if not files_named and any(t.is_kind(SQL_KIND) or t.is_kind(CONFIG_KIND) for t in tickets.values()):
        result.unknown.append(
            Finding(
                "没有按文件核对",
                "汇总单里没有认出写文件的那一列，或者整列是空的。列名要带“文件”或“路径”"
                if summary.by_ticket
                else "汇总单的“程序清单”是空的",
            )
        )
    for (number, path), found in sorted(untyped.items()):
        result.unknown.append(
            Finding("不知道文件会不会进包", f"{path}：汇总单里没有写备单 {number} 的类型", lines(found))
        )

    for number, ticket in sorted(tickets.items()):
        if number not in by_ticket:
            hint = _mentions("\n".join(c.message for c in commits), [number])
            result.missing.append(
                Finding(
                    f"备单 {number} 没有找到提交",
                    "分支上有提交提到它，但没有写在最开头" if hint else "可能还没有合并到这个分支，或者提交时没写备单号",
                )
            )
            continue
        touched = {f for c in by_ticket[number] for f in c.files}
        for path in sorted(ticket.files):
            if not any(_same_file(f, path) for f in touched):
                result.missing.append(
                    Finding(f"备单 {number} 登记的文件没有找到", f"{path}：这个备单号的提交里没有改过它")
                )
            elif not any(_same_file(f, path) for f in files):
                result.missing.append(Finding(f"备单 {number} 登记的文件已经被删掉", path))
        mine = taken.get(number, set())
        for kind, patterns in ((SQL_KIND, layout.sql), (CONFIG_KIND, layout.config)):
            if patterns and ticket.is_kind(kind) and not any(in_place(f, patterns) for f in mine):
                result.unknown.append(
                    Finding(f"{kind}备单 {number} 的提交里没有{kind}的文件", "请核对是不是用错了备单号")
                )
        if files_named:
            listed = ticket.files if summary.by_ticket else summary.files
            extra_files = sorted(f for f in mine & files if not any(_same_file(f, p) for p in listed))
            if extra_files:
                result.unknown.append(
                    Finding(f"备单 {number} 提交了没有登记的文件", "、".join(extra_files))
                )
    if not summary.by_ticket:
        touched = {f for c in commits for f in c.files}
        for path in sorted(summary.files) if clone.count else []:
            homes = {f.split("/", 1)[0] for f in files if _same_file(f, path)}
            still = homes - {f.split("/", 1)[0] for f in touched if _same_file(f, path)}
            if still and still != homes:
                what = f"{path}：{'、'.join(sorted(homes - still))} 里改了，{'、'.join(sorted(still))} 里也有这个文件但没有改动"
                result.unknown.append(Finding("程序清单里的文件不止一个仓库有", what))
        for path in sorted(summary.files):
            if not any(_same_file(f, path) for f in touched):
                result.missing.append(
                    Finding("程序清单里的文件没有找到改动", f"{path}：可能还没有合并到这个分支，或者路径写错了")
                )
            elif not any(_same_file(f, path) for f in files):
                result.missing.append(Finding("程序清单里的文件已经被删掉", path))
    for path, found in sorted(loose_files.items()):
        kind = "SQL" if in_place(path, layout.sql) else "配置文件"
        why = _why_not_taken(found[0], tickets, SQL_KIND if kind == "SQL" else CONFIG_KIND)
        # Once more under a ticket of its kind is enough: the build then takes the whole file.
        if any(path in paths for paths in taken.values()):
            result.unknown.append(
                Finding(
                    f"{kind} 有一部分提交没用对备单号", f"{path}：{why}。请核对出来的内容是不是最新的", lines(found)
                )
            )
        else:
            result.missing.append(
                Finding(f"{kind} 不会进包", f"{path}：{why}", lines(found))
            )
    for module, found in sorted(not_built.items()):
        needed = "、".join(sorted(modules.carriers[module]))
        result.missing.append(
            Finding(f"{module} 的改动不会进包", f"备单里没有人填 {needed}", lines(found))
        )

    # Of any kind, SQL too. In a table the tickets themselves are looked up, which says more.
    active = {d for c in commits for f in c.files for d in modules.carriers.get(modules.of(f), ())}
    idle = sorted(building - active - {*lost})
    if idle and commits and not summary.by_ticket:
        what = f"{'、'.join(idle)}：它和它用到的公共模块都没有新提交。请核对是不是还没有合并，或者起点选错了"
        result.unknown.append(Finding("登记的模块没有改动", what))

    known = answers or {}
    for module, found in sorted(changed.items()):
        left = modules.carriers[module] - building
        if not modules.carriers[module] & building:
            continue  # already listed as missing altogether
        sha = found[0].sha[:10]
        result.questions += [
            Question(module, sha, d, known.get((module, sha, d), "")) for d in sorted(left)
        ]

    for (module, why), found in sorted(extra.items()):
        result.extra.append(Finding(f"{module} 会带上没登记的改动", why, lines(found)))
    for (module, number), found in sorted(wrong_module.items()):
        result.extra.append(
            Finding(f"{module} 的改动靠别人的备单才进包", f"备单 {number} 没有填这个模块", lines(found))
        )
    for name, found in sorted(unplaced.items()):
        result.unknown.append(Finding("不知道会不会进包", f"{name} 没有对应的部署模块", lines(found)))
    edited = [c for c in commits if c.merge and c.files]
    if edited:
        result.unknown.append(Finding("合并时手工改过文件", "请核对合并的结果", lines(edited)))
    return result
