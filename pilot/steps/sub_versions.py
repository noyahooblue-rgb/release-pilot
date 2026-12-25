"""One order for several sub-versions: their names, and which build output belongs to which.

A site describes its own release in ``package-template.yaml``; without these sections an order is
one version from one build, as before.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from pilot.core.effects import TRIGGER_BUILD

_ID_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
_LETTER_RE = re.compile(r"[A-Za-z0-9]{1,8}")


class LayoutError(ValueError):
    """The build output does not fit the rules of this site."""


@dataclass(frozen=True)
class SubVersion:
    letter: str
    name: str


@dataclass(frozen=True)
class Pipeline:
    id: str
    name: str
    required: bool = True
    #: One archive for each sub-version instead of one for all of them.
    each: bool = False
    #: Belongs to tickets of this kind: must be there when the summary has one, must not when it has none.
    kind: str = ""
    #: Files made by hand elsewhere, not by a build: there is no build number to ask for.
    built: bool = True
    #: Fields of the build page and what to type into them, see ``_parameters``.
    parameters: tuple[tuple[str, str], ...] = ()

    @property
    def action(self) -> str:
        """The name of its builds in the effect log: two pipelines may well count alike."""
        return f"{TRIGGER_BUILD}:{self.id}"


@dataclass(frozen=True)
class ContentRule:
    """Files under ``source`` in the archive of a pipeline go to ``target`` in the package."""

    pipeline: str
    source: str
    target: str
    #: Only these sub-versions get the files; empty: all of them.
    only: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReleaseShape:
    letters: tuple[str, ...]
    after: re.Pattern[str]
    pipelines: tuple[Pipeline, ...]
    contents: tuple[ContentRule, ...]

    def pipeline(self, pipeline_id: str) -> Pipeline:
        return next(p for p in self.pipelines if p.id == pipeline_id)

    def names(self, base: str, letters: list[str] | None = None) -> list[SubVersion]:
        """The sub-versions of one release, named by putting the letter behind the version number."""
        found = self.after.search(base)
        if found is None:
            raise ValueError("版本号和配置里的规则对不上，找不到放子版本字母的位置，请核对版本号")
        at = found.end()
        if base[at : at + 1].isalpha():
            raise ValueError("请填不带子版本字母的版本号，字母由平台加上")
        wanted = list(self.letters) if letters is None else letters
        if not wanted or len(set(wanted)) != len(wanted) or not set(wanted) <= set(self.letters):
            raise ValueError(f"子版本只能从 {'、'.join(self.letters)} 里选，至少选一个")
        return [SubVersion(x, base[:at] + x + base[at:]) for x in self.letters if x in wanted]


def _text_path(raw: Any, where: str) -> str:
    path = str(raw or "").replace("\\", "/").strip("/")
    if any(part in ("", ".", "..") or ":" in part for part in path.split("/")) and path:
        raise ValueError(f"{where} 不是合法的目录：{raw}")
    if re.search(r"[{}]", re.sub(r"\{(version|letter|base)\}", "", path)):
        raise ValueError(f"{where} 里只能用 {{version}}、{{letter}}、{{base}}")
    return path


#: Words in the parameters of a pipeline besides the letters: numbers of a kind, whether there are any.
TOKEN_RE = re.compile(r"\{([^{}]*)\}")
PLAIN_TOKENS = frozenset({"version", "formal", "modules", "branch", "is_formal"})


def _parameters(raw: Any, pipeline: str, letters: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    """``parameters`` of one pipeline; ``{tickets:kind}`` and ``{has:kind}`` go by the kind of ticket."""
    if not isinstance(raw or {}, dict):
        raise ValueError(f"流水线 {pipeline} 的 parameters 要写成“名字: 值”")
    known = PLAIN_TOKENS | set(letters) | {f"formal_{x}" for x in letters}
    for name, value in (raw or {}).items():
        text = str(value)
        words = TOKEN_RE.findall(text)
        strange = [w for w in words if w not in known and not re.fullmatch(r"(tickets|has):\S+", w)]
        if strange or re.search(r"[{}]", TOKEN_RE.sub("", text)):
            raise ValueError(f"流水线 {pipeline} 的 parameters.{name} 里有不认识的内容：{text}")
    return tuple((str(name), str(value)) for name, value in (raw or {}).items())


def load_shape(section: dict[str, Any]) -> ReleaseShape | None:
    """``sub_versions``, ``pipelines`` and ``contents`` of the packaging template."""
    sub = section.get("sub_versions")
    if not sub:
        if section.get("pipelines") or section.get("contents"):
            raise ValueError("写了 pipelines 或 contents，就必须写 sub_versions")
        return None
    letters = tuple(str(x) for x in sub.get("letters") or [])
    if not letters or len({x.casefold() for x in letters}) != len(letters):
        raise ValueError("sub_versions.letters 不能为空或重复")
    if not all(_LETTER_RE.fullmatch(x) for x in letters):
        raise ValueError("sub_versions.letters 只能用字母和数字")
    try:
        after = re.compile(str(sub.get("after") or ""))
    except re.error as exc:
        raise ValueError(f"sub_versions.after 不是合法的正则：{exc}") from exc
    if not after.pattern or after.search("") is not None:
        raise ValueError("sub_versions.after 要写明字母放在版本号的哪一段后面")

    pipelines = []
    for item in section.get("pipelines") or []:
        kind = str(item.get("archive", "one"))
        if not _ID_RE.fullmatch(str(item.get("id", ""))) or not str(item.get("name", "")).strip():
            raise ValueError("pipelines 的每一条都要有 id（小写字母、数字、下划线）和 name")
        if kind not in ("one", "each"):
            raise ValueError(f"流水线 {item['id']} 的 archive 只能写 one 或 each")
        ticket_kind = str(item.get("when") or "").strip()
        pipelines.append(
            Pipeline(
                str(item["id"]),
                str(item["name"]),
                required=item.get("required") is not False and not ticket_kind,
                each=kind == "each",
                kind=ticket_kind,
                built=item.get("build_id") is not False,
                parameters=_parameters(item.get("parameters"), str(item["id"]), letters),
            )
        )
    kinds = {p.kind for p in pipelines if p.kind}
    for p in pipelines:
        for name, value in p.parameters:
            used = {w.partition(":")[2] for w in TOKEN_RE.findall(value) if ":" in w}
            if used - kinds:
                raise ValueError(
                    f"流水线 {p.id} 的 parameters.{name} 里的备单类型 {'、'.join(sorted(used - kinds))} 没有在任何 when 里写"
                )
    ids = {p.id for p in pipelines}
    if not pipelines or len(ids) != len(pipelines):
        raise ValueError("pipelines 不能为空，id 不能重复")
    if not any(p.built and (p.required or p.kind) for p in pipelines):
        raise ValueError("pipelines 里至少有一条是必做的")
    contents = tuple(
        ContentRule(
            str(item.get("pipeline", "")),
            _text_path(item.get("from"), "contents.from"),
            _text_path(item.get("to"), "contents.to"),
            tuple(str(x) for x in item.get("only") or []),
        )
        for item in section.get("contents") or []
    )
    for rule in contents:
        if rule.pipeline not in ids:
            raise ValueError(f"contents 里的流水线 {rule.pipeline} 没有在 pipelines 里写")
        if not set(rule.only) <= set(letters):
            raise ValueError(f"contents.only 只能从 {'、'.join(letters)} 里选")
    for p in pipelines:
        rules = [r for r in contents if r.pipeline == p.id]
        if not rules:
            raise ValueError(f"contents 里没有写流水线 {p.id} 的产物放到哪里")
        if len({r.source for r in rules}) != len(rules):
            raise ValueError(f"流水线 {p.id} 的同一个目录写了两次")
    return ReleaseShape(letters, after, tuple(pipelines), contents)


def order_versions(plan: dict[str, Any]) -> list[SubVersion]:
    """The sub-versions of an order; empty for an order of one plain version."""
    return [SubVersion(v["letter"], v["name"]) for v in plan.get("sub_versions", [])]


def package_parts(package: dict[str, Any]) -> list[dict[str, Any]]:
    """One entry for each version folder: target_path, folder, files, order_rel_dir, manifest_sha256."""
    return list(package.get("versions") or ([package] if package else []))


def place_files(
    rels: list[str],
    rules: list[ContentRule],
    base: str,
    versions: list[SubVersion],
    unselected: list[SubVersion] | None = None,
) -> tuple[dict[str, list[tuple[SubVersion, str]]], dict[str, int]]:
    """Where each file of one archive goes, and how many files of ``unselected`` ones stay out.

    The most specific directory decides, never two of them. A file without a place, or a version
    without a file of its own, stops the release: guessing here would put one sub-version's files
    into another. ``unselected`` are the sub-versions of this site that this order does not release; one
    counted with 0 files should have had some, and they may be among those that several versions share.
    """
    wanted = {v.name for v in versions}
    kept_to = {x for r in rules for x in r.only}
    if kept_to and all(r.only for r in rules) and not kept_to & {v.letter for v in versions}:
        # Nobody has decided where such files go then; leaving them out silently would lose them.
        raise LayoutError(f"这些文件按规则只放 {'、'.join(sorted(kept_to))}，但这张单没有它，请先确认放到哪里")
    #: Directory in the archive -> (sub-version, directory in its package, whether it is only its own).
    dirs: dict[str, list[tuple[SubVersion, str, bool]]] = {}
    for rule in rules:
        own = "{version}" in rule.source or "{letter}" in rule.source
        for v in [*versions, *(unselected or [])]:
            if rule.only and v.letter not in rule.only:
                continue
            fill = {"version": v.name, "letter": v.letter, "base": base}
            dirs.setdefault(rule.source.format(**fill), []).append((v, rule.target.format(**fill), own))
    placed: dict[str, list[tuple[SubVersion, str]]] = {}
    left_out: dict[str, int] = {}
    served: set[str] = set()
    shared = False
    lost = []
    for rel in rels:
        parts = rel.split("/")
        depths = range(len(parts) - 1, -1, -1)
        at = next((n for n in depths if "/".join(parts[:n]) in dirs), None)
        if at is None:
            lost.append(rel)
            continue
        rest = "/".join(parts[at:])
        homes = dirs["/".join(parts[:at])]
        mine = [(v, target, own) for v, target, own in homes if v.name in wanted]
        if not mine:
            for name in {v.name for v, _, _ in homes}:
                left_out[name] = left_out.get(name, 0) + 1
            continue
        placed[rel] = [(v, f"{target}/{rest}" if target else rest) for v, target, _ in mine]
        served |= {v.name for v, _, own in mine if own}
        shared = shared or not all(own for _, _, own in mine)
    if lost:
        raise LayoutError(f"有 {len(lost)} 个文件没有归到任何子版本，例如 {'、'.join(sorted(lost)[:3])}")
    if not any("{version}" in r.source or "{letter}" in r.source for r in rules):
        served = {v.name for homes_ in placed.values() for v, _ in homes_}
    due = {v.name for v in versions if any(not r.only or v.letter in r.only for r in rules)}
    empty = [v.name for v in versions if v.name in due and v.name not in served]
    if empty:
        raise LayoutError(f"{'、'.join(empty)} 没有拿到自己的文件")
    if shared:
        own_dirs = {v.name for homes_ in dirs.values() for v, _, own in homes_ if own}
        for v in unselected or []:
            if v.name in own_dirs:
                left_out.setdefault(v.name, 0)
    return placed, left_out
