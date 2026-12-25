"""What the check needs to know: the site's module layout and the summary of this release."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

#: Header cells of the summary, in the words different pages use for the same column.
_HEADERS = {
    "ticket": ("备单号", "备单编号", "备单"),
    "kind": ("类型", "备单类型"),
    "modules": ("模块", "涉及模块", "部署模块"),
}
#: Any other column whose heading has one of these words names files; there may be one for each kind.
_FILE_WORDS = ("文件", "路径", "SQL")
#: ... unless it only says what kind of files, or whether there are any.
_NOT_FILES = ("类型", "是否", "有无")
#: Words in the kind of a ticket whose number makes the build take SQL or configuration files.
SQL_KIND, CONFIG_KIND = "数据库", "配置文件"
_SPLIT_RE = re.compile(r"[\n,，、;；]+")


class PrecheckError(ValueError):
    """The check cannot run; the message says what to correct."""


def read_text(path: Path) -> str:
    """Text saved by Excel or Notepad: UTF-8 with or without BOM, or the Chinese Windows code page."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PrecheckError(f"打不开文件 {path}") from exc
    for codec in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(codec)
        except UnicodeDecodeError:
            continue
    raise PrecheckError(f"{path.name} 不是文本文件，请另存为 UTF-8 或 GBK 的文本")


@dataclass(frozen=True)
class Layout:
    deployed: tuple[str, ...]
    #: Module -> its directory, only where the name of the directory is not the name of the module.
    dirs: dict[str, str] = field(default_factory=dict)
    #: Deployed module -> the modules in its lib directory. Overrules what the poms say.
    uses: dict[str, frozenset[str]] = field(default_factory=dict)
    sql: tuple[str, ...] = ("*.sql",)
    config: tuple[str, ...] = ()
    ignore: tuple[str, ...] = ()
    #: The local clone, so that it need not be typed each time.
    repo: str = ""
    #: What a ticket number looks like at the start of a commit message.
    ticket: str = r"[A-Z][A-Z0-9_]*-\d+"


def _names(raw: Any, what: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str | int) and str(x).strip() for x in raw):
        raise PrecheckError(f"配置里的 {what} 要写成列表")
    return tuple(str(x).strip() for x in raw)


def _mapping(raw: Any, what: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PrecheckError(f"配置里的 {what} 要写成“名字: 值”")
    return {str(k).strip(): v for k, v in raw.items()}


def load_layout(path: Path) -> Layout:
    try:
        raw = _mapping(yaml.safe_load(read_text(path)), path.name)
    except yaml.YAMLError as exc:
        raise PrecheckError(f"{path.name} 的格式不对：{exc}") from exc
    unknown = raw.keys() - {"deployed", "dirs", "uses", "sql", "config", "ignore", "repo", "ticket"}
    if unknown:
        raise PrecheckError(f"配置里有不认识的项：{'、'.join(sorted(unknown))}")
    deployed = _names(raw.get("deployed"), "deployed")
    if not deployed:
        raise PrecheckError("配置里要用 deployed 写明哪些是部署模块")
    uses = {k: frozenset(_names(v, f"uses.{k}")) for k, v in _mapping(raw.get("uses"), "uses").items()}
    if uses.keys() - set(deployed):
        raise PrecheckError(f"uses 里的 {'、'.join(sorted(uses.keys() - set(deployed)))} 不在 deployed 里")
    ticket = str(raw.get("ticket") or Layout.ticket).strip()
    try:
        if re.compile(ticket).match(""):
            raise PrecheckError("配置里的 ticket 太宽，什么都算备单号")
    except re.error as exc:
        raise PrecheckError(f"配置里的 ticket 不是合法的正则：{exc}") from exc
    return Layout(
        ticket=ticket,
        deployed=deployed,
        dirs={k: str(v).replace("\\", "/").strip("/") for k, v in _mapping(raw.get("dirs"), "dirs").items()},
        uses=uses,
        sql=_names(raw.get("sql"), "sql") or Layout.sql,
        config=_names(raw.get("config"), "config"),
        ignore=_names(raw.get("ignore"), "ignore"),
        repo=str(raw.get("repo") or "").strip(),
    )


@dataclass
class Ticket:
    number: str
    kinds: set[str] = field(default_factory=set)
    modules: set[str] = field(default_factory=set)
    files: set[str] = field(default_factory=set)

    def is_kind(self, word: str) -> bool:
        return any(word in kind for kind in self.kinds)


def _cells(value: str) -> set[str]:
    return {x.strip() for x in _SPLIT_RE.split(value) if x.strip()}


def parse_summary(text: str) -> dict[str, Ticket]:
    """The summary copied from a web page or a spreadsheet: a header row, then one or more rows a ticket."""
    text = text.replace("\r\n", "\n")
    first = next((line for line in text.split("\n") if line.strip()), "")
    delimiter = max("\t|,", key=first.count)
    rows = csv.reader(io.StringIO(text), delimiter=delimiter)
    columns: dict[str, int] | None = None
    file_columns: list[int] = []
    tickets: dict[str, Ticket] = {}
    for row in rows:
        cells = [c.strip() for c in row]
        if not any(cells):
            continue
        if columns is None:
            plain = [c.replace(" ", "") for c in cells]
            columns = {
                key: plain.index(name)
                for key, names in _HEADERS.items()
                for name in reversed(names)
                if name in plain
            }
            if not {"ticket", "modules"} <= columns.keys():
                raise PrecheckError("汇总单第一行要有表头，至少有“备单号”和“模块”两列")
            file_columns = [
                i
                for i, name in enumerate(plain)
                if i not in columns.values() and not any(word in name for word in _NOT_FILES) and any(word in name.upper() for word in _FILE_WORDS)
            ]
            continue

        def cell(key: str, cells: list[str] = cells, columns: dict[str, int] = columns) -> str:
            at = columns.get(key, -1)
            return cells[at] if 0 <= at < len(cells) else ""

        number = cell("ticket")
        if not number:
            raise PrecheckError(f"汇总单第 {rows.line_num} 行没有备单号")
        ticket = tickets.setdefault(number, Ticket(number))
        ticket.kinds |= _cells(cell("kind"))
        ticket.modules |= _cells(cell("modules"))
        for at in file_columns:
            named = _cells(cells[at]) if at < len(cells) else set()
            ticket.files |= {f.replace("\\", "/").strip("/") for f in named}
    if not tickets:
        raise PrecheckError("汇总单里没有备单")
    return tickets


@dataclass
class Summary:
    """What a release consists of, whichever way the ticket platform shows it."""

    tickets: dict[str, Ticket] = field(default_factory=dict)
    modules: set[str] = field(default_factory=set)
    files: set[str] = field(default_factory=set)
    tasks: list[str] = field(default_factory=list)
    branch: str = ""
    #: A table tells the modules and files of each ticket. The form tells only those of the whole
    #: release, and it does not have the numbers of the tickets that are only about code.
    by_ticket: bool = True


#: The fields of the form that count, by the name they have here.
FORM_LABELS = {
    "branch": "分支",
    "tasks": "任务编号",
    "sql": "数据库备单号",
    "config": "配置文件或脚本备单号",
    "modules": "涉及jar包",
    "files": "程序清单",
}
#: Its other fields: each ends the value of the field above it.
_OTHER_LABELS = (
    *("版本分类", "版本输入", "备单提交人", "敏捷组", "问题单编号", "是否涉及第三方jar包变更"),
    *("手册路径", "备注", "修订记录"),
)
_LABEL_RE = re.compile(
    r"\s*[*＊]?\s*("
    + "|".join(sorted((*FORM_LABELS.values(), *_OTHER_LABELS), key=len, reverse=True))
    + r")\s*(?:[（(][^（）()]*[）)])?\s*[*＊]?\s*(?:[:：\t]\s*(.*)|$)",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_EMPTY = {"无", "/", "-", "不涉及", "请输入", "请选择"}


def _form_fields(text: str) -> dict[str, list[str]]:
    keys = {label.lower(): key for key, label in FORM_LABELS.items()}
    fields: dict[str, list[str]] = {}
    current = ""
    for line in text.splitlines():
        found = _LABEL_RE.match(line)
        if found:
            current = keys.get(found.group(1).lower(), "")
            line = found.group(2) or ""
        if current:
            fields.setdefault(current, []).append(line)
    return fields


def _words(lines: list[str], label: str) -> list[str]:
    words = [w for w in re.split(r"[\s,，、;；]+", "\n".join(lines)) if w and w not in _EMPTY]
    strange = [w for w in words if not _WORD_RE.fullmatch(w)]
    if strange:
        raise PrecheckError(f"“{label}”里有看不懂的内容：{'、'.join(strange[:3])}")
    return list(dict.fromkeys(words))


def _branch(fields: dict[str, list[str]]) -> str:
    words = " ".join(fields.get("branch", [])).split()
    if len(words) > 1:
        raise PrecheckError("“分支”只能有一个，请核对是不是和别的内容写在了一起")
    return words[0] if words else ""


def _is_header(line: str) -> bool:
    cells = {c.strip().replace(" ", "") for c in re.split(r"[\t|,]", line)}
    return bool(cells & set(_HEADERS["ticket"])) and bool(cells & set(_HEADERS["modules"]))


def read_summary(text: str) -> Summary:
    """The summary as the form of the ticket platform ("名称：内容"), or as a table of tickets."""
    lines = text.splitlines()
    header = next((n for n, line in enumerate(lines) if _is_header(line)), None)
    fields = _form_fields("\n".join(lines[:header]))
    if header is not None or not fields:
        # A table does not tell the tasks and the branch; they may stand above it like in the form.
        other = [FORM_LABELS[key] for key in fields if key not in ("tasks", "branch")]
        if other:
            raise PrecheckError(f"表格上面只能写任务编号和分支，“{'”“'.join(other)}”请写进表格里")
        tickets = parse_summary("\n".join(lines[header or 0 :]))
        return Summary(
            tickets,
            {m for t in tickets.values() for m in t.modules},
            {f for t in tickets.values() for f in t.files},
            _words(fields.get("tasks", []), FORM_LABELS["tasks"]),
            _branch(fields),
        )
    # A name that is not recognised would silently take its numbers out of the release.
    absent = [label for key, label in FORM_LABELS.items() if key not in fields]
    if absent:
        raise PrecheckError(
            f"没有找到“{'”“'.join(absent)}”。每个名称都要在，各占一行、后面写冒号；没有内容就留空"
        )
    words = {
        key: _words(fields.get(key, []), label)
        for key, label in FORM_LABELS.items()
        if key not in ("branch", "files")
    }
    tickets = {}
    for key, kind in (("sql", SQL_KIND), ("config", CONFIG_KIND)):
        for number in words[key]:
            tickets.setdefault(number, Ticket(number)).kinds.add(kind)
    if not tickets and not words["modules"]:
        raise PrecheckError("汇总单里没有备单号，也没有模块，请核对有没有复制全")
    files = {f.replace("\\", "/").strip("/") for f in _cells("\n".join(fields.get("files", [])))}
    return Summary(
        tickets,
        set(words["modules"]),
        files - _EMPTY - {""},
        words["tasks"],
        _branch(fields),
        by_ticket=False,
    )


#: Before a commit in that file, as "git describe" writes it: Excel would turn 12345e6789 into a number.
_COMMIT_MARK = "g"

#: Columns of the file where developers say why a module stays with the old jar.
ANSWER_COLUMNS = ("公共模块", "最新提交", "没填的部署模块", "不用出的原因")


def load_answers(path: Path) -> dict[tuple[str, str, str], str]:
    """(module, commit, deployed module) -> reason. Asked again only when the module changed again."""
    if not path.is_file():
        return {}
    text = read_text(path)
    rows = list(csv.reader(io.StringIO(text), delimiter="\t" if "\t" in text.split("\n")[0] else ","))
    if not rows or tuple(c.strip() for c in rows[0][:4]) != ANSWER_COLUMNS:
        raise PrecheckError(f"{path.name} 的表头被改过，应为：{'、'.join(ANSWER_COLUMNS)}")
    return {
        (r[0].strip(), r[1].strip().removeprefix(_COMMIT_MARK), r[2].strip()): r[3].strip()
        for r in rows[1:]
        if len(r) >= 4 and r[3].strip()
    }


def answers_csv(rows: list[tuple[str, str, str, str]]) -> bytes:
    """With a BOM: Excel would show the Chinese text as garbage without it."""
    out = io.StringIO()
    marked = [(module, _COMMIT_MARK + sha, deployed, reason) for module, sha, deployed, reason in rows]
    csv.writer(out).writerows([ANSWER_COLUMNS, *marked])
    return out.getvalue().encode("utf-8-sig")
