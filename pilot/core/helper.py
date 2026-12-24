"""Work for the browser helper: a program on a person's own desktop that looks things up for them.

The helper signs in to nothing by itself and decides nothing. It asks for the jobs of the one person
it belongs to, does them in that person's browser and hands back what it read. A result is only a
draft: the person puts it into the form of the step and submits it like anything typed by hand.

A recorded flow is used for orders only after its replay matched and an administrator adopted it.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import yaml

from pilot.core.audit import AuditLogger
from pilot.core.db import Database
from pilot.core.state_machine import InvalidTransitionError, Order, Stage

#: Steps whose result a helper can look up, with the columns of that result.
FIELDS: dict[str, dict[str, str]] = {
    Stage.COLLECT_PLAN.value: {
        "module": "模块",
        "repo": "仓库",
        "branch": "分支",
        "commit": "提交号",
        "manual_path": "手册路径",
        "sql_flag": "含 SQL",
    }
}
#: Without these the draft is useless; the others can be typed in.
REQUIRED_FIELDS = ("module", "commit")

SIGN_IN, RECORD, CHECK, QUERY = "sign_in", "record", "check", "query"
QUEUED, RUNNING, DONE, FAILED = "QUEUED", "RUNNING", "DONE", "FAILED"
#: How long a job may take from its start, a person's part included.
MINUTES = {SIGN_IN: 20, RECORD: 40, CHECK: 10, QUERY: 15}
TOKEN_DAYS = 90
ONLINE_SECONDS = 20
MAX_ROWS = 5000

Row = dict[str, str]


@dataclass(frozen=True)
class Job:
    id: int
    kind: str
    username: str
    order_id: str
    state: str
    payload: dict[str, Any]
    result: dict[str, Any]
    message: str
    created_at: str
    finished_at: str

    @property
    def open(self) -> bool:
        return self.state in (QUEUED, RUNNING)


@dataclass(frozen=True)
class Flow:
    step: str
    text: str
    sha256: str
    columns: dict[str, str]
    recorded_by: str
    adopted_by: str
    adopted_at: str


def order_inputs(order: Order) -> dict[str, str]:
    """What a flow may use of an order; recording and looking up must name them alike."""
    inputs = {"version": order.version_name, "batch": str(order.plan.get("batch", ""))}
    for sub in order.plan.get("sub_versions", []):
        inputs[f"version_{str(sub['letter']).lower()}"] = str(sub["name"])
    return {key: value for key, value in inputs.items() if value}


def check_flow(text: str) -> dict[str, Any]:
    flow = yaml.safe_load(text)
    steps = flow.get("steps") if isinstance(flow, dict) else None
    if (
        not isinstance(flow, dict)
        or not isinstance(steps, list)
        or not all(isinstance(s, dict) and s.get("intent") and s.get("action") for s in steps)
        or not isinstance(flow.get("sites", []), list)
        or not isinstance(flow.get("inputs", {}), dict)
        or not _plain(flow)
    ):
        raise ValueError("流程文件格式不对")
    if flow.get("level") != "readonly":
        raise ValueError("助手只能运行只读流程")
    if not all(_proof_ok(s.get("loaded_by")) for s in steps) or any(
        "shows" in s and s["action"] != "read_table" for s in steps
    ):
        raise ValueError("流程文件格式不对")
    if not isinstance(posts := flow.get("query_posts", []), list) or not all(map(_post_ok, posts)):
        raise ValueError("流程文件格式不对")
    # Only what leads the way counts, not the description or the proof that the data arrived.
    done = [[s.get("url"), s.get("value"), *_named(s.get("target"))] for s in steps]
    if "{input.version" not in json.dumps(done):
        raise ValueError(
            "这次录制没有用到发版单的版本号，换一张单查到的还是同一份清单。请从搜索版本号开始重新录"
        )
    tables = [s for s in steps if s["action"] == "read_table"]
    if not tables or not all(_names_version(s.get("shows")) for s in tables):
        raise ValueError(
            "这次录制没有指出网页上哪里写着版本号，助手没法核对读到的是不是这张单。请重新录"
        )
    if not all(isinstance(s.get("columns"), list) and s["columns"] for s in tables):
        raise ValueError("这次录制没有记下表格的列名，助手可能认错表格。请重新录")
    return flow


def _names_version(shows: Any) -> bool:
    if not isinstance(shows, dict) or not str(shows.get("input", "")).startswith("version"):
        return False
    named = f"{{input.{shows['input']}}}" in str(shows.get("text", ""))
    return bool(shows.get("column") or (shows.get("at") and named))


def checks(flow: dict[str, Any]) -> list[str]:
    """What has to be on the page before a table is read, in words."""
    found = [s["shows"] for s in flow["steps"] if s.get("shows")]
    return [
        f"表格“{s['column']}”列的每一格都是 {{input.{s['input']}}}"
        if s.get("column")
        else f"表格外写着“{s['text']}”"
        for s in found
    ]


def by_title(flow: dict[str, Any]) -> bool:
    """The page names the version beside the table only, not in every row."""
    return any(not s["shows"].get("column") for s in flow["steps"] if s.get("shows"))


def _proof_ok(proof: Any) -> bool:
    return proof is None or (
        isinstance(proof, dict)
        and isinstance(answers := proof.get("answers"), list)
        and all(isinstance(a, dict) for a in answers)
    )


#: What a value that may differ is called; web-pilot writes the marks and compares all the rest.
_MARKS = {
    "page": "页码",
    "time": "时间",
    "number": "每次不同的数字",
    "uuid": "每次不同的编号",
    "any": "不核对，录制时像密钥或编号",
}


def _plain(value: Any) -> bool:
    """Only what JSON can say: no dates, sets, bytes or loops, which YAML allows."""
    try:
        text = json.dumps(value, ensure_ascii=False)
        text.encode()  # half a character could not be sent to any browser
        return bool(json.loads(text) == value)
    except (TypeError, ValueError, RecursionError):
        return False


def _post_ok(post: Any) -> bool:
    """Only what ``posts`` can show; an administrator must not agree to anything unseen."""

    def pairs(given: Any) -> bool:
        return isinstance(given, list) and all(
            isinstance(p, list) and len(p) == 2 and all(isinstance(t, str) for t in p)
            for p in given
        )

    return (
        isinstance(post, dict)
        and post.keys() <= {"url", "content_type", "query", "headers", "form", "json"}
        and all(isinstance(post.get(k), str) for k in ("url", "content_type"))
        and all(pairs(post.get(k, [])) for k in ("query", "headers", "form"))
    )


#: Blank to the eye, though Unicode calls them printable.
_BLANK = "\u2800\u3164\uffa0\ufe0e\ufe0f"


def _exactly(value: Any, *, marks: bool = True) -> str:
    """As JSON, so that 7 and "7" differ, with every character that nobody would see spelled out."""
    text = "".join(
        c if c in " \n" or (c.isprintable() and c not in _BLANK) else f"\\u{ord(c):04x}"
        for c in json.dumps(value, ensure_ascii=False, indent=2)
    )
    # A mark is a whole value: in quotes that are not a part of a longer text, and no name.
    mark = r'(?<!\\)"\{(?:(page|time|number)(?::int)?|(uuid|any))\}"(?!:)'
    if not marks:
        return text
    return re.sub(mark, lambda m: f"〔{_MARKS[m.group(1) or m.group(2)]}〕", text)


def posts(flow: dict[str, Any]) -> list[str]:
    """The POST requests that the helper lets out, whole, for an administrator to judge."""
    shown = []
    for post in flow.get("query_posts", []):
        lines = [
            f"POST {_exactly(post['url'])[1:-1]}",
            f"内容类型：{_exactly(post['content_type'])}",
        ]
        for key, name in (("query", "网址参数"), ("headers", "请求头"), ("form", "内容")):
            lines += [f"{name} {_exactly(k, marks=False)} = {_exactly(v)}" for k, v in post.get(key, [])]
        if "json" in post:
            lines.append(f"内容：\n{_exactly(post['json'])}")
        shown.append("\n".join(lines))
    return shown


def _named(target: Any) -> list[Any]:
    """The names by which a step finds its element."""
    found = [c for c in target if isinstance(c, dict)] if isinstance(target, list) else []
    return [c.get(k) for c in found if c.get("strategy") != "css" for k in ("name", "value")]


def unproven(flow: dict[str, Any]) -> bool:
    """Nothing in the flow says which request brought the table."""
    return not any((s.get("loaded_by") or {}).get("answers") for s in flow["steps"])


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def seal(text: str, columns: dict[str, str]) -> str:
    """What an administrator agrees to: the flow and which column is which."""
    return digest(json.dumps([text, columns], ensure_ascii=False, sort_keys=True))


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _job(row: sqlite3.Row) -> Job:
    return Job(
        id=int(row["id"]),
        kind=str(row["kind"]),
        username=str(row["username"]),
        order_id=str(row["order_id"]),
        state=str(row["state"]),
        payload=json.loads(row["payload_json"]),
        result=json.loads(row["result_json"]),
        message=str(row["message"]),
        created_at=str(row["created_at"]),
        finished_at=str(row["finished_at"]),
    )


class HelperDesk:
    def __init__(
        self,
        db: Database,
        audit: AuditLogger,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._db = db
        self._audit = audit
        self.clock = clock

    def _now(self, **ahead: float) -> str:
        return (self.clock() + timedelta(**ahead)).isoformat(timespec="seconds")

    # ---- which helper belongs to whom ---------------------------------------------------

    def connect(self, username: str) -> str:
        """A new code for the helper of this person; the one before it stops working."""
        token = secrets.token_urlsafe(32)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO helpers (username, token_hash, created_at, expires_at, seen_at) "
                "VALUES (?, ?, ?, ?, '') ON CONFLICT(username) DO UPDATE SET "
                "token_hash = excluded.token_hash, created_at = excluded.created_at, "
                "expires_at = excluded.expires_at, seen_at = ''",
                (username, _hash(token), self._now(), self._now(days=TOKEN_DAYS)),
            )
            self._audit.record("helper", actor=username, action="connect", conn=conn)
        return token

    def disconnect(self, username: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM helpers WHERE username = ?", (username,))
            end_jobs(conn, username, "助手已断开", self._now())
            self._audit.record("helper", actor=username, action="disconnect", conn=conn)

    def owner(self, token: str) -> str | None:
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT h.username FROM helpers h JOIN users u ON u.username = h.username "
                "WHERE h.token_hash = ? AND h.expires_at > ?",
                (_hash(token), self._now()),
            ).fetchone()
        return None if row is None else str(row["username"])

    def status(self, username: str) -> str:
        """none | offline | online"""
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT seen_at FROM helpers WHERE username = ? AND expires_at > ?",
                (username, self._now()),
            ).fetchone()
            busy = conn.execute(
                "SELECT 1 FROM helper_jobs WHERE username = ? AND state = ? AND deadline > ?",
                (username, RUNNING, self._now()),
            ).fetchone()
        if row is None:
            return "none"
        # A helper that works on a job does not ask for the next one meanwhile.
        seen = str(row["seen_at"]) >= self._now(seconds=-ONLINE_SECONDS)
        return "online" if seen or busy else "offline"

    # ---- jobs ---------------------------------------------------------------------------

    def _add(
        self,
        conn: sqlite3.Connection,
        kind: str,
        username: str,
        payload: dict[str, Any],
        order_id: str = "",
    ) -> int:
        self._expire(conn)
        if conn.execute(
            "SELECT 1 FROM helper_jobs WHERE username = ? AND state IN (?, ?)",
            (username, QUEUED, RUNNING),
        ).fetchone():
            raise InvalidTransitionError("助手还有一件事没做完，请先做完或取消")
        cur = conn.execute(
            "INSERT INTO helper_jobs (kind, username, order_id, state, payload_json, created_at, deadline) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                username,
                order_id,
                QUEUED,
                json.dumps(payload, ensure_ascii=False),
                self._now(),
                self._now(minutes=MINUTES[kind]),
            ),
        )
        self._audit.record("helper", actor=username, order_id=order_id, action=kind, conn=conn)
        return int(cur.lastrowid or 0)

    def _expire(self, conn: sqlite3.Connection) -> None:
        """End the jobs that ran out of time, and the queries whose order has moved on."""
        conn.execute(
            "UPDATE helper_jobs SET state = ?, message = ?, finished_at = ? "
            "WHERE state IN (?, ?) AND kind = ? AND json_extract(payload_json, '$.round') IS NOT "
            f"({_ROUND.format('helper_jobs.order_id')})",
            (FAILED, "发版单已经离开这一步，这次查询作废", self._now(), QUEUED, RUNNING, QUERY),
        )
        conn.execute(
            "UPDATE helper_jobs SET state = ?, message = ?, finished_at = ? "
            "WHERE state IN (?, ?) AND deadline <= ?",
            (
                FAILED,
                "助手没有按时做完，请重试或手工填写",
                self._now(),
                QUEUED,
                RUNNING,
                self._now(),
            ),
        )

    def sign_in(self, username: str, url: str) -> int:
        with self._db.transaction() as conn:
            return self._add(conn, SIGN_IN, username, {"url": _web_address(url)})

    def record(self, username: str, step: str, url: str, order: Order) -> int:
        """Record the way for ``step`` once, with the values of a real order as the example."""
        if step not in FIELDS:
            raise ValueError("这一步还不能由助手查")
        payload = {"step": step, "url": _web_address(url), "inputs": order_inputs(order)}
        with self._db.transaction() as conn:
            return self._add(conn, RECORD, username, payload, order.id)

    def check(self, username: str, job_id: int, columns: dict[str, str]) -> int:
        """Replay a recording and compare it with what the person saw."""
        job = self.job(job_id, username)
        if job.kind != RECORD or job.state != DONE:
            raise InvalidTransitionError("这次录制还没有完成")
        fields = FIELDS[job.payload["step"]]
        chosen = {f: c for f, c in columns.items() if c}
        headers = job.result["headers"]
        if not set(chosen) <= set(fields) or not set(chosen.values()) <= set(headers):
            raise ValueError("列对不上，请重新选择")
        for f in REQUIRED_FIELDS:
            if f not in chosen:
                raise ValueError(f"请选择“{fields[f]}”是表格里的哪一列")
        if len(set(chosen.values())) != len(chosen):
            raise ValueError("同一列不能选两次")
        payload = {
            "step": job.payload["step"],
            "inputs": job.payload["inputs"],
            "recording": job.result,
            "columns": chosen,
        }
        with self._db.transaction() as conn:
            return self._add(conn, CHECK, username, payload, job.order_id)

    def query(self, username: str, order: Order) -> int:
        step = order.failed_stage
        if order.stage != Stage.NEEDS_ACTION or step not in FIELDS:
            raise InvalidTransitionError("发版单已经不在这一步，请刷新页面")
        flow = self.flow(step)
        if flow is None:
            raise InvalidTransitionError("这一步还没有启用的录制，请先录制")
        wanted = check_flow(flow.text).get("inputs") or {}
        inputs = order_inputs(order)
        missing = [k for k in wanted if k not in inputs]
        if missing:
            raise ValueError(f"录制用到了这张单没有的内容（{'、'.join(missing)}），请手工填写")
        payload: dict[str, Any] = {
            "step": step,
            "flow": flow.text,
            "sha256": flow.sha256,
            "inputs": {k: inputs[k] for k in wanted},
            "columns": flow.columns,
        }
        with self._db.transaction() as conn:
            payload["round"] = _round(conn, order.id)
            return self._add(conn, QUERY, username, payload, order.id)

    def cancel(self, username: str, job_id: int) -> None:
        with self._db.transaction() as conn:
            ended = conn.execute(
                "UPDATE helper_jobs SET state = ?, message = ?, finished_at = ? "
                "WHERE id = ? AND username = ? AND state IN (?, ?)",
                (FAILED, "已取消", self._now(), job_id, username, QUEUED, RUNNING),
            ).rowcount
            if ended:
                self._audit.record(
                    "helper", actor=username, action="cancel", detail={"job_id": job_id}, conn=conn
                )

    def job(self, job_id: int, username: str) -> Job:
        with self._db.transaction(durable=False) as conn:
            self._expire(conn)
            row = conn.execute(
                "SELECT * FROM helper_jobs WHERE id = ? AND username = ?", (job_id, username)
            ).fetchone()
        if row is None:
            raise ValueError("没有这个任务")
        return _job(row)

    def latest(
        self, username: str, *, order_id: str = "", kinds: tuple[str, ...] = ()
    ) -> Job | None:
        marks = ",".join("?" * len(kinds))
        with self._db.transaction(durable=False) as conn:
            self._expire(conn)
            row = conn.execute(
                f"SELECT * FROM helper_jobs WHERE username = ? AND kind IN ({marks}) "
                "AND (? = '' OR order_id = ?) ORDER BY id DESC LIMIT 1",
                (username, *kinds, order_id, order_id),
            ).fetchone()
        return None if row is None else _job(row)

    # ---- the helper's side --------------------------------------------------------------

    def claim(self, username: str) -> Job | None:
        """The next job. A helper that asks is idle, so whatever it had running is lost."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE helpers SET seen_at = ? WHERE username = ?", (self._now(), username)
            )
            end_jobs(conn, username, "助手中途重启了，请重试", self._now(), states=(RUNNING,))
            self._expire(conn)
            row = conn.execute(
                "SELECT * FROM helper_jobs WHERE username = ? AND state = ? ORDER BY id LIMIT 1",
                (username, QUEUED),
            ).fetchone()
            if row is None:
                return None
            conn.execute("UPDATE helper_jobs SET state = ? WHERE id = ?", (RUNNING, row["id"]))
        return _job(row)

    def finish(
        self, username: str, job_id: int, result: dict[str, Any] | None, message: str
    ) -> None:
        """Take a result; one that comes too late or after a cancel changes nothing."""
        job = self.job(job_id, username)
        if job.state != RUNNING:
            raise InvalidTransitionError("这个任务已经结束")
        checked: dict[str, Any] = {}
        if result is not None:
            try:
                checked = _checked_result(job, result)
            except (ValueError, yaml.YAMLError) as exc:
                result, message = None, str(exc)
        with self._db.transaction() as conn:
            done = conn.execute(
                "UPDATE helper_jobs SET state = ?, result_json = ?, message = ?, finished_at = ? "
                "WHERE id = ? AND state = ?",
                (
                    FAILED if result is None else DONE,
                    json.dumps(checked, ensure_ascii=False),
                    message[:1000],
                    self._now(),
                    job_id,
                    RUNNING,
                ),
            ).rowcount
            if not done:
                raise InvalidTransitionError("这个任务已经结束")
            self._audit.record(
                "helper",
                actor=username,
                order_id=job.order_id,
                action=f"{job.kind}_{'failed' if result is None else 'done'}",
                detail={
                    "rows": rows if isinstance(rows := checked.get("rows", 0), int) else len(rows)
                },
                conn=conn,
            )

    # ---- flows in use -------------------------------------------------------------------

    def adopt(self, job_id: int, recorded_by: str, admin: str, seen_sha256: str) -> None:
        job = self.job(job_id, recorded_by)
        if job.kind != CHECK or job.state != DONE:
            raise InvalidTransitionError("这次录制还没有核对通过")
        text = str(job.payload["recording"]["flow"])
        check_flow(text)
        if seal(text, job.payload["columns"]) != seen_sha256:
            raise InvalidTransitionError("录制内容变了，请刷新页面重看")
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO helper_flows (step, text, sha256, columns_json, recorded_by, adopted_by, "
                "adopted_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    job.payload["step"],
                    text,
                    digest(text),
                    json.dumps(job.payload["columns"], ensure_ascii=False),
                    recorded_by,
                    admin,
                    self._now(),
                ),
            )
            self._audit.record(
                "helper",
                actor=admin,
                action="adopt",
                detail={
                    "step": job.payload["step"],
                    "sha256": digest(text),
                    "columns": job.payload["columns"],
                    "recorded_by": recorded_by,
                },
                conn=conn,
            )

    def flow(self, step: str) -> Flow | None:
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT * FROM helper_flows WHERE step = ? ORDER BY id DESC LIMIT 1", (step,)
            ).fetchone()
        if row is None:
            return None
        return Flow(
            step=str(row["step"]),
            text=str(row["text"]),
            sha256=str(row["sha256"]),
            columns=json.loads(row["columns_json"]),
            recorded_by=str(row["recorded_by"]),
            adopted_by=str(row["adopted_by"]),
            adopted_at=str(row["adopted_at"]),
        )

    def to_adopt(self) -> list[Job]:
        """Recordings whose replay matched and that are not the flow in use."""
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM helper_jobs WHERE kind = ? AND state = ? ORDER BY id DESC LIMIT 5",
                (CHECK, DONE),
            ).fetchall()
        jobs = [_job(r) for r in rows]
        used = {step: self.flow(step) for step in FIELDS}
        newest: dict[str, Job] = {}
        for job in jobs:
            newest.setdefault(job.payload["step"], job)
        return [
            j
            for step, j in newest.items()
            if (f := used[step]) is None
            or (
                (f.text, f.columns) != (j.payload["recording"]["flow"], j.payload["columns"])
                and f.adopted_at <= j.finished_at
            )
        ]

    def draft(self, username: str, order: Order) -> dict[str, Any] | None:
        """What the last look found for the step that this order waits at."""
        job = self.latest(username, order_id=order.id, kinds=(QUERY,))
        found = self.drafts(username, order)
        return found[0] if job is not None and found and found[0]["job_id"] == job.id else None

    def drafts(self, username: str, order: Order) -> list[dict[str, Any]]:
        """All that was found since the order came to this step, the latest first.

        Any of them may still be in the form, also when a later look failed or runs.
        """
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM helper_jobs WHERE username = ? AND order_id = ? AND kind = ? "
                "AND state = ? AND json_extract(payload_json, '$.round') = ? ORDER BY id DESC",
                (username, order.id, QUERY, DONE, _round(conn, order.id)),
            ).fetchall()
        jobs = [_job(r) for r in rows]
        return [_draft(j) for j in jobs if j.payload["step"] == order.failed_stage]


def _draft(job: Job) -> dict[str, Any]:
    fields = FIELDS[job.payload["step"]]
    flow = check_flow(job.payload["flow"])
    rows = [
        {f: " ".join(r.get(job.payload["columns"].get(f, ""), "").split()) for f in fields}
        for r in job.result["rows"]
    ]
    return {
        "job_id": job.id,
        "rows": len(rows),
        "entries": rows,
        "text": "\n".join("\t".join(r.values()) for r in rows),
        "missing": [name for f, name in fields.items() if f not in job.payload["columns"]],
        "unproven": unproven(flow),
        "by_title": by_title(flow),
        "at": job.finished_at,
    }


#: Changes whenever an order enters or leaves a step, whichever way it does.
_ROUND = "SELECT MAX(id) FROM order_transitions WHERE order_id = {} AND from_stage != to_stage"


def _round(conn: sqlite3.Connection, order_id: str) -> int:
    return int(conn.execute(_ROUND.format("?"), (order_id,)).fetchone()[0])


def end_jobs(
    conn: sqlite3.Connection,
    username: str,
    why: str,
    now: str,
    *,
    states: tuple[str, ...] = (QUEUED, RUNNING),
) -> None:
    conn.executemany(
        "UPDATE helper_jobs SET state = ?, message = ?, finished_at = ? WHERE username = ? AND state = ?",
        [(FAILED, why, now, username, state) for state in states],
    )


def _web_address(url: str) -> str:
    parts = urlsplit(url.strip())
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username
        or parts.password
    ):
        raise ValueError("请填写 http:// 或 https:// 开头的网址，不要带账号密码")
    return url.strip()


def _rows(raw: Any) -> list[Row]:
    if (
        not isinstance(raw, list)
        or len(raw) > MAX_ROWS
        or not all(isinstance(r, dict) for r in raw)
    ):
        raise ValueError("助手交回的表格格式不对")
    return [{str(k): str(v) for k, v in r.items()} for r in raw]


def _checked_result(job: Job, result: dict[str, Any]) -> dict[str, Any]:
    if job.kind == SIGN_IN:
        return {}
    if job.kind == QUERY:
        rows = _rows(result.get("rows"))
        if not rows:
            raise ValueError("助手没有读到任何行")
        lost = [c for c in job.payload["columns"].values() if any(c not in r for r in rows)]
        if lost:
            raise ValueError(f"表格里没有这些列了：{'、'.join(lost)}。网页可能改版了，请重新录制")
        return {"rows": rows}
    if job.kind == CHECK:
        return {"rows": len(_rows(result.get("rows")))}
    text = str(result.get("flow", ""))
    check_flow(text)
    return {
        "flow": text,
        "headers": [str(h) for h in result.get("headers") or []],
        "seen": _rows(result.get("seen")),
        "writes": [str(w) for w in result.get("writes") or []],
    }
