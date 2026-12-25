"""Read a local clone with git. Nothing here writes to the clone or talks to a server."""

from __future__ import annotations

import csv
import io
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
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
    #: Which repository, when there are several.
    repo: str = ""

    @property
    def title(self) -> str:
        return self.message.strip().split("\n", 1)[0].strip()


class Clone:
    #: Several repositories: those without the branch, those with it but without a start, those not updated.
    absent: tuple[str, ...] = ()
    unstarted: tuple[str, ...] = ()
    stale: tuple[str, ...] = ()
    #: ... those in the record of the last time but not here, and directories with repositories one level down.
    gone: tuple[str, ...] = ()
    deeper: tuple[str, ...] = ()
    #: How many there are; 0: this is one repository.
    count: int = 0

    @staticmethod
    def inner(path: str) -> str:
        """The path inside its repository."""
        return path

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
        return close_modules(*self.read_poms(sha, files))

    def read_poms(self, sha: str, files: set[str]) -> tuple[dict[str, str], dict[str, set[str]], dict[str, str]]:
        """(directory -> module, module -> what its pom names, module -> its parent)."""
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
        return names, needs, parents


def close_modules(
    names: dict[str, str], needs: dict[str, set[str]], parents: dict[str, str]
) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Dependencies followed through the modules that we have the code of."""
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


#: Columns of the file that says where every repository stood; it is the start of a later comparison.
POINT_COLUMNS = ("仓库", "提交号")
_DAY = 24 * 3600


class Clones(Clone):
    """One repository a module, all of them in one directory. Paths begin with the name of the repository."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._each = {
            p.name: Clone(p) for p in sorted(path.iterdir()) if p.is_dir() and (p / ".git").exists()
        }
        self.count = len(self._each)
        self.deeper = tuple(
            p.name
            for p in sorted(path.iterdir())
            if p.is_dir() and p.name not in self._each and any((q / ".git").exists() for q in p.iterdir())
        )
        self._base: dict[str, str] = {}
        self._tip: dict[str, str] = {}
        old = time.time() - _DAY
        self.stale = tuple(n for n, c in self._each.items() if _last_update(c.path) < old)

    @staticmethod
    def inner(path: str) -> str:
        return path.partition("/")[2] or path

    def _find(self, ref: str) -> dict[str, str]:
        """Every repository that has ``ref``, by preference as the server has it: that is what is built."""
        found = {}
        for name, clone in self._each.items():
            for candidate in (f"refs/remotes/origin/{ref}", ref):
                try:
                    found[name] = clone.resolve(candidate)
                    break
                except PrecheckError:
                    continue
        return found

    def start(self, base: str) -> None:
        """``base``: a branch or tag, several of them in order of preference, or a file with commits."""
        wanted = base.strip().strip('"')
        if wanted.lower().endswith(".csv"):
            self._base = self._points(Path(wanted))
            return
        refs = [r.strip() for r in wanted.replace("，", ",").split(",") if r.strip()]
        for ref in reversed(refs):
            self._base |= self._find(ref)
        if not self._base:
            raise PrecheckError(f"没有一个仓库有 {base} 这个分支或提交，请先更新代码再试")

    def _points(self, path: Path) -> dict[str, str]:
        try:
            rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig"))))
        except (OSError, UnicodeDecodeError) as exc:
            raise PrecheckError(f"打不开提交号记录 {path}") from exc
        if not rows or tuple(rows[0][:2]) != POINT_COLUMNS:
            raise PrecheckError(f"{path.name} 不是检查时生成的提交号记录")
        points = {r[0]: r[1].removeprefix("g") for r in rows[1:] if len(r) >= 2}
        self.gone = tuple(sorted(points.keys() - self._each.keys()))
        return {name: c.resolve(points[name]) for name, c in self._each.items() if name in points}

    def finish(self, branch: str) -> None:
        self._tip = self._find(branch)
        if not self._tip:
            raise PrecheckError(f"没有一个仓库有 {branch} 这个分支，请先更新代码再试")
        self.absent = tuple(n for n in self._each if n not in self._tip)
        self.unstarted = tuple(n for n in self._tip if n not in self._base)

    def points_csv(self) -> bytes:
        """Where every repository stands now. The "g" keeps Excel from reading a commit as a number.

        One without the branch and without a start is left out: nobody has looked at its commits yet.
        """
        out = io.StringIO()
        known = self._base | self._tip
        csv.writer(out).writerows([POINT_COLUMNS, *((n, "g" + known[n]) for n in self._each if n in known)])
        return out.getvalue().encode("utf-8-sig")

    def _now(self, name: str) -> str:
        """The branch, or what a repository without it had before: its modules are still in use."""
        return self._tip.get(name) or self._base.get(name) or self._each[name].resolve("HEAD")

    def date(self, sha: str) -> str:
        return max(self._each[n].date(s) for n, s in self._tip.items())

    def files(self, sha: str) -> set[str]:
        return {f"{n}/{f}" for n, c in self._each.items() for f in c.files(self._now(n))}

    def commits(self, base: str, tip: str) -> list[Commit]:
        return [
            replace(c, files=tuple(f"{n}/{f}" for f in c.files), repo=n)
            for n, sha in self._tip.items()
            if n in self._base
            for c in self._each[n].commits(self._base[n], sha)
        ]

    def maven_modules(self, sha: str, files: set[str]) -> tuple[dict[str, str], dict[str, set[str]]]:
        names: dict[str, str] = {}
        needs: dict[str, set[str]] = {}
        parents: dict[str, str] = {}
        for n, clone in self._each.items():
            mine = {f.partition("/")[2] for f in files if f.startswith(f"{n}/")}
            its_names, its_needs, its_parents = clone.read_poms(self._now(n), mine)
            names |= {f"{n}/{d}" if d else n: m for d, m in its_names.items()}
            for module, used in its_needs.items():  # one name in two repositories: rather ask too much
                needs.setdefault(module, set()).update(used)
                parents[module] = its_parents[module] or parents.get(module, "")
        return close_modules(names, needs, parents)


def _last_update(path: Path) -> float:
    """When the clone last heard from its server; a new clone has not fetched yet."""
    git = path / ".git"
    for name in ("FETCH_HEAD", "config"):
        if (git / name).is_file():
            found = (git / name).stat()
            # git empties FETCH_HEAD before it calls the server, so after a failure nothing is in it.
            return found.st_mtime if found.st_size else 0.0
    return time.time()


def open_code(path: Path) -> Clone:
    """A directory that is a repository, or one that has a repository for every module."""
    if path.is_dir() and not (path / ".git").exists() and any((p / ".git").exists() for p in path.iterdir()):
        return Clones(path)
    return Clone(path)
