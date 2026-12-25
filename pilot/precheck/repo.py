"""Read a local clone with git. Nothing here writes to the clone or talks to a server."""

from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from pilot.precheck.inputs import PrecheckError

_END, _FIELD = "\x1e", "\x1f"


@dataclass(frozen=True)
class Commit:
    sha: str
    author: str
    date: str
    message: str
    files: tuple[str, ...]
    merge: bool

    @property
    def title(self) -> str:
        return self.message.strip().split("\n", 1)[0].strip()


class Clone:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._git("rev-parse", "--git-dir")

    def _git(self, *args: str) -> str:
        cmd = ["git", "--no-optional-locks", "-C", str(self.path), "-c", "core.quotePath=false", *args]
        try:
            done = subprocess.run(cmd, capture_output=True, check=False, stdin=subprocess.DEVNULL)
        except OSError as exc:
            raise PrecheckError("这台电脑上没有找到 git，请先安装 Git") from exc
        if done.returncode:
            detail = done.stderr.decode("utf-8", "replace").strip().split("\n")[-1]
            raise PrecheckError(f"读代码目录 {self.path} 失败：{detail}")
        return done.stdout.decode("utf-8", "replace")

    def resolve(self, ref: str) -> str:
        """The full commit id of a branch, tag or commit."""
        if ref.startswith("-"):
            raise PrecheckError(f"分支名不对：{ref}")
        try:
            return self._git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip()
        except PrecheckError as exc:
            raise PrecheckError(f"代码目录里没有 {ref} 这个分支或提交，请先更新代码再试") from exc

    def date(self, sha: str) -> str:
        return self._git("show", "-s", "--format=%cd", "--date=format:%Y-%m-%d %H:%M", sha).strip()

    def files(self, sha: str) -> set[str]:
        return set(filter(None, self._git("ls-tree", "-r", "-z", "--name-only", sha).split("\0")))

    def commits(self, base: str, tip: str) -> list[Commit]:
        """Commits in ``tip`` that are not in ``base``, newest first.

        A merge lists only the files that were edited while merging (``-c``): the rest comes with
        the merged commits themselves.
        """
        # git log puts NUL between names with -z, and the names of a commit after its message.
        out = self._git(
            "log",
            "-c",
            "-z",
            "--name-only",
            "--no-renames",
            "--encoding=UTF-8",
            "--date=format:%Y-%m-%d %H:%M",
            f"--format={_END}" + "%H%x1f%P%x1f%an%x1f%cd%x1f%B%x1f",
            f"{base}..{tip}",
        )
        found = []
        for block in out.split(_END)[1:]:
            sha, parents, author, date, rest = block.split(_FIELD, 4)
            message, names = rest.rsplit(_FIELD, 1)
            files = tuple(n for n in (x.strip("\n") for x in names.split("\0")) if n)
            found.append(Commit(sha, author, date, message, files, len(parents.split()) > 1))
        return found

    def maven_modules(self, sha: str, files: set[str]) -> tuple[dict[str, str], dict[str, set[str]]]:
        """(directory -> module, module -> modules that it needs, directly or through others).

        Only modules of this repository count. A pom that cannot be read is an error, not a gap:
        the check would otherwise stay silent about the modules behind it.
        """
        names: dict[str, str] = {}
        needs: dict[str, set[str]] = {}
        parents: dict[str, str] = {}
        for path in sorted(f for f in files if PurePosixPath(f).name == "pom.xml"):
            try:
                root = ET.fromstring(self._git("show", f"{sha}:{path}"))
            except ET.ParseError as exc:
                raise PrecheckError(f"{path} 不是完整的 XML，读不出模块关系") from exc
            for node in root.iter():
                node.tag = str(node.tag).rsplit("}", 1)[-1]
            name = (root.findtext("artifactId") or "").strip()
            if not name:
                raise PrecheckError(f"{path} 里没有 artifactId")
            directory = str(PurePosixPath(path).parent)
            names["" if directory == "." else directory] = name
            parents[name] = (root.findtext("parent/artifactId") or "").strip()
            # "test" and "provided" jars are not put into the lib directory.
            needs[name] = {
                (d.findtext("artifactId") or "").strip()
                for d in root.findall("dependencies/dependency")
                if (d.findtext("scope") or "compile").strip() not in ("test", "provided")
            }
        ours = set(names.values())
        for name in ours:  # a module also gets the dependencies of the poms above it
            above, seen_above = parents[name], {name}
            while above in ours and above not in seen_above:
                needs[name] |= needs[above]
                seen_above.add(above)
                above = parents[above]
        closed = {}
        for name in ours:
            seen: set[str] = set()
            todo = [name]
            while todo:
                new = (needs[todo.pop()] & ours) - seen
                seen |= new
                todo += new
            closed[name] = seen - {name}
        return names, closed
