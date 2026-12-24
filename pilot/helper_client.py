"""The browser helper: runs on a person's own desktop and looks things up in their browser.

    python -m pilot.helper_client

It asks the release platform for work, one job at a time, and every job runs in a process of its
own, so that a job the person cancels can be ended. It only ever replays readonly flows. The sign-in
state of the websites stays on this computer, encrypted for the Windows user; no password is kept.
"""

from __future__ import annotations

import multiprocessing
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

import httpx
import yaml

from pilot.core.helper import CHECK, QUERY, RECORD, SIGN_IN, check_flow, digest
from pilot.web.helper_routes import AGENT_PREFIX

#: The website itself usually ends a session earlier; this is only the upper limit.
SIGN_IN_SECONDS = 72 * 3600.0
IDLE_SECONDS = 2.0
#: Name, program and company policies of the browsers that the helper can use; only the first one
#: that is installed counts.
BROWSERS = (
    ("Chrome", "Google/Chrome/Application/chrome.exe", r"SOFTWARE\Policies\Google\Chrome"),
    ("Edge", "Microsoft/Edge/Application/msedge.exe", r"SOFTWARE\Policies\Microsoft\Edge"),
)
#: Values of these policies under which no program may drive the browser.
FORBIDDING = {"RemoteDebuggingAllowed": 0, "DeveloperToolsAvailability": 2}
DOING = {SIGN_IN: "登录网站", RECORD: "录制", CHECK: "核对录制", QUERY: "查询"}
REASONS = {
    "SITE_BLOCKED": "网页要访问录制时没有的网站，已拦下",
    "DANGER_BLOCKED": "网页要发出查询以外的请求，已拦下",
    "PAGE_CHANGED": "网页上找不到要点的位置，可能是登录过期，也可能是网页改版",
    "EXPECT_FAILED": "网页内容和预期不同，可能是登录过期，也可能是网页改版",
    "INCOMPLETE": "表格没有读全，或版本号对不上",
    "TIMEOUT": "网页太久没有反应",
    "HUMAN_NEEDED": "网页要求人来操作，可能是登录过期",
}


class HelperError(RuntimeError):
    """The job cannot be done; the text is for the person."""


def home() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "release-pilot-helper"


# ---- the jobs, each in a process of its own ---------------------------------------------------


def perform(
    kind: str, payload: dict[str, Any], state: Path, *, headless: bool = False
) -> dict[str, Any]:
    # Only the helper's own package has web-pilot; the platform runs without it.
    from web_pilot.credentials import EncryptedStorageStateVault  # type: ignore
    from web_pilot.demonstrate import (  # type: ignore
        Demonstration,
        DemonstrationError,
        demonstrate,
        sign_in,
        verify,
    )
    from web_pilot.engine import run  # type: ignore
    from web_pilot.flow import validate_flow_data  # type: ignore

    vault_path = state / "sign-in.bin"
    vault = EncryptedStorageStateVault(vault_path, ttl_seconds=SIGN_IN_SECONDS)
    try:
        if kind == SIGN_IN:
            sign_in(payload["url"], vault, headless=headless)
            return {}
        if kind == RECORD:
            demo = demonstrate(
                payload["url"],
                name=payload["step"].lower(),
                inputs=payload["inputs"],
                versions=[name for name in payload["inputs"] if name.startswith("version")],
                vault=vault,
                headless=headless,
            )
            return asdict(demo) | {"flow": _dump(demo.flow)}
        with tempfile.TemporaryDirectory() as workdir:
            if kind == CHECK:
                raw = payload["recording"]
                demo = Demonstration(**(raw | {"flow": check_flow(raw["flow"])}))
                done = verify(
                    demo,
                    payload["inputs"],
                    Path(workdir),
                    vault_path=vault_path,
                    vault_ttl_seconds=SIGN_IN_SECONDS,
                    headless=headless,
                )
                return {"rows": done.outputs["rows"]}
            if kind != QUERY:
                raise HelperError("助手版本太旧，不认识这个任务")
            if digest(payload["flow"]) != payload["sha256"]:
                raise HelperError("流程文件和启用时的不一致，没有运行")
            flow = validate_flow_data(check_flow(payload["flow"]))
            done = run(
                flow,
                payload["inputs"],
                None,
                Path(workdir),
                headless=headless,
                storage_state_path=vault_path,
                storage_state_ttl_seconds=SIGN_IN_SECONDS,
            )
            if done.status != "passed":
                raise HelperError(why_not(done, [post.url for post in flow.query_posts]))
            return {"rows": done.outputs["rows"]}
    except DemonstrationError as exc:
        raise HelperError(str(exc)) from exc


def why_not(done: Any, confirmed: Sequence[str]) -> str:
    """What to tell the person about a run that failed.

    `confirmed` holds the addresses of the POST queries of the flow. Every text here is kept by the
    platform, so an address goes in without anything that may be a secret.
    """
    why = REASONS.get(done.reason.value, done.reason.value)
    text = f"{why}（停在 {done.failed_step_id}）"
    outside = [b for b in done.blocked_requests if b.reason == "SITE_BLOCKED"]
    if done.reason.value == "SITE_BLOCKED":
        # The last one is what the run stopped at; a browser asks for other things by itself.
        sites = dict.fromkeys(urlsplit(b.target).hostname or "" for b in reversed(outside))
        return text + (f"：{_some([site for site in sites if site])}" if any(sites) else "")
    held = [b for b in done.blocked_requests if b.reason != "SITE_BLOCKED"]
    if away := [b for b in held if "redirected" in b.reason]:
        return f"{text}。查询被网站转到了 {_some(_shown(away))}，多半是登录过期，请重新登录再查"
    changed = [b for b in held if b.target in confirmed]
    if changed:
        return (
            f"{text}。拦下了网页发出的请求：{_some(_shown(changed))}，它和录制时确认过的不一样。"
            "先重新登录再查；还是这样就重新录制，这一次手工填写"
        )
    return text + (f"。另外拦下了录制时没有确认过的请求：{_some(_shown(held))}" if held else "")


def _clean(text: str) -> str:
    """An error without the tickets that an address in it may hold."""
    pattern = r"(?i)(?:https?|wss?)://[^\s\"<>]+"
    return re.sub(pattern, lambda url: without_secrets(url[0]), text)


def unexpected(exc: Exception) -> str:
    return _clean(f"浏览器出错：{type(exc).__name__}: {str(exc).partition(chr(10))[0]}")


def _shown(requests: Sequence[Any]) -> list[str]:
    return list(dict.fromkeys(f"{b.method} {without_secrets(b.target)}" for b in requests))


def _some(names: Sequence[str]) -> str:
    return "、".join(names[:3]) + (f" 等 {len(names)} 个" if len(names) > 3 else "")


def without_secrets(address: str) -> str:
    """Site and path; a part of the path that looks like a key or a token is left out."""
    try:
        url = urlsplit(address)
    except ValueError:  # not an address after all
        return "…"
    parts = [
        "…" if len(part) >= 16 and re.search(r"\d|eyJ|%", part) else part
        for part in (part.partition(";")[0] for part in url.path.split("/"))
    ]
    return f"{url.scheme}://{url.netloc.rpartition('@')[2]}{'/'.join(parts)}"


def _dump(flow: dict[str, Any]) -> str:
    return str(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False))


Performer = Callable[[str, dict[str, Any], Path], dict[str, Any]]


def _child(
    out: Connection, do: Performer, kind: str, payload: dict[str, Any], state: Path, scratch: str
) -> None:
    tempfile.tempdir = scratch  # the parent removes it, even when this process is ended
    try:
        out.send((True, do(kind, payload, state)))
    except HelperError as exc:
        out.send((False, str(exc)))  # written for the person, its addresses are clean already
    except ValueError as exc:
        out.send((False, _clean(str(exc))))
    except Exception as exc:
        out.send((False, unexpected(exc)))


@contextmanager
def ending_with(child: BaseProcess) -> Iterator[None]:
    """Ends the browser that `child` started together with this block.

    On Windows a process that is ended leaves the ones it started behind. A job object ends them all
    when its last handle is closed, and Windows closes the handle of a helper that is ended itself.
    """
    if sys.platform != "win32":
        yield
        return
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = (
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        )

    class Extended(ctypes.Structure):
        _fields_ = (
            ("BasicLimitInformation", Basic),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        )

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    kernel.SetInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    )
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)

    limits = Extended()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    job = kernel.CreateJobObjectW(None, None)
    try:
        # 9 is JobObjectExtendedLimitInformation; the sentinel of a process is its handle.
        if not (
            job
            and kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, child.sentinel)
        ):
            print("提醒：中途关掉助手时，它打开的浏览器窗口可能要自己关")
        yield
    finally:
        if job:
            kernel.CloseHandle(job)


# ---- talking to the platform ------------------------------------------------------------------


class Helper:
    def __init__(self, http: httpx.Client, state: Path, do: Performer = perform) -> None:
        self._http = http
        self._state = state
        self._do = do

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        reply = self._http.request(method, AGENT_PREFIX + path, json=body)
        if reply.status_code == 401:
            raise HelperError("连接码无效或已过期，请在“浏览器助手”页重新生成")
        reply.raise_for_status()
        try:
            data = reply.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):  # a proxy or a gateway answered instead
            raise httpx.DecodingError("not the platform's answer", request=reply.request)
        return data

    def _wanted(self, job_id: int) -> bool:
        try:
            return bool(self._call("GET", f"jobs/{job_id}")["open"])
        except httpx.HTTPError:
            return True  # the network may come back before the job is done

    def once(self) -> bool:
        """Do the next job if there is one."""
        job = self._call("POST", "claim")["job"]
        if job is None:
            return False
        print(f"开始{DOING.get(job['kind'], '任务')}")
        # Screenshots are not kept. A browser that is just closing may hold a file for a moment.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
            return self._run(job, scratch)

    def _run(self, job: dict[str, Any], scratch: str) -> bool:
        spawn = multiprocessing.get_context("spawn")
        out, into = spawn.Pipe(duplex=False)
        child = spawn.Process(
            target=_child,
            args=(into, self._do, job["kind"], job["payload"], self._state, scratch),
            daemon=True,
        )
        child.start()
        into.close()  # so that a child that dies ends the pipe
        with ending_with(child):
            try:
                while not out.poll(2.0):
                    if not self._wanted(job["id"]):
                        print("已取消")
                        return True
                try:
                    ok, answer = out.recv()
                except EOFError:
                    ok, answer = False, "助手的浏览器进程意外结束"
            finally:
                child.terminate()
                child.join()
        self._hand_in(
            job["id"], {"ok": True, "data": answer} if ok else {"ok": False, "message": answer}
        )
        print("做完了，请回到发版平台查看" if ok else f"没有做成：{answer}")
        return True

    def _hand_in(self, job_id: int, body: dict[str, Any]) -> None:
        for wait in (1, 3, 10, 0):
            try:
                self._call("POST", f"jobs/{job_id}/result", body)
                return
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500:
                    print("发版平台没有收下结果，任务可能已经取消或超时")
                    return
            except httpx.RequestError:
                pass
            time.sleep(wait)
        print("连不上发版平台，结果没有交回，请重新查一次")

    def serve(self) -> None:
        connected = True
        while True:
            try:
                busy = self.once()
                if not connected:
                    print("已重新连上")
                connected = True
            except httpx.HTTPError:
                if connected:
                    print("连不上发版平台，会一直重试")
                connected, busy = False, False
            if not busy:
                time.sleep(IDLE_SECONDS)


# ---- starting ---------------------------------------------------------------------------------


def only_one(state: Path) -> IO[str] | None:
    """A lock for as long as the file stays open; None when another helper has it.

    Two helpers of one person would take each other's jobs for interrupted ones.
    """
    lock = open(state / "running.lock", "w")  # noqa: SIM115
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return None
    return lock


def parse_code(text: str) -> tuple[str, str]:
    """The connection code of the page: the platform's address, ``#`` and the secret."""
    address, _, code = text.strip().partition("#")
    if not address.startswith(("http://", "https://")) or not code:
        raise HelperError("连接码不完整，请在页面上整段复制")
    return address, code


def installed(program: str) -> str | None:
    for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        if base := os.environ.get(name):
            path = Path(base) / program
            if path.is_file():
                return str(path)
    return None


def forbidden_by(policy: str) -> list[str]:
    """Company policies of this computer that keep programs from driving a browser."""
    if sys.platform != "win32":
        return []
    import winreg

    found = []
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for name, value in FORBIDDING.items():
            try:
                with winreg.OpenKey(root, policy) as key:
                    if winreg.QueryValueEx(key, name)[0] == value:
                        found.append(name)
            except OSError:
                continue
    return sorted(set(found))


def choose_browser() -> tuple[str, str]:
    """Name and program of the browser to use, the one that this company uses.

    When its policy forbids programs to drive it, another browser is no way around that.
    """
    for name, program, policy in BROWSERS:
        if (path := installed(program)) is None:
            continue
        if policies := forbidden_by(policy):
            raise HelperError(
                f"公司策略（{'、'.join(policies)}）不允许程序操作这台电脑的 {name}，助手不能用。"
                "请照常手工填写，不要自己改策略。"
            )
        return name, path
    raise HelperError("这台电脑上没有找到 Chrome 或 Edge 浏览器，助手不能用，请照常手工填写。")


def main() -> int:
    from web_pilot.credentials import EncryptedStorageStateVault

    state = home()
    state.mkdir(parents=True, exist_ok=True)
    lock = only_one(state)
    if lock is None:
        print("助手已经在另一个窗口里运行，这个窗口可以关掉。")
        return 1
    try:
        name, path = choose_browser()
    except HelperError as exc:
        print(exc)
        return 1
    os.environ["PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"] = path
    print(f"助手会用 {name} 打开网页，和你平时开着的窗口互不影响。")
    kept = EncryptedStorageStateVault(state / "connection.bin", ttl_seconds=-1)
    saved = kept.load()
    while True:
        try:
            if saved is None:
                address, code = parse_code(input("请粘贴“浏览器助手”页上的连接码，然后按回车："))
                saved = {"address": address, "code": code}
            with httpx.Client(
                base_url=saved["address"],
                headers={"Authorization": f"Bearer {saved['code']}"},
                timeout=30.0,
                trust_env=False,
            ) as http:
                helper = Helper(http, state)
                kept.save(saved)
                print(f"助手在运行，发版平台：{saved['address']}。不用时关掉这个窗口即可。")
                helper.serve()
        except HelperError as exc:
            print(exc)
            kept.clear()
            saved = None
        except (KeyboardInterrupt, EOFError):
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
