"""One order for several sub-versions: their names, and which build output belongs to which.

A site describes its own release in ``package-template.yaml``; without these sections an order is
one version from one build, as before.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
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
    #: The functional versions of a batch only bring what is new; the formal one has it all, made by itself.
    formal_apart: bool = False
    #: Endings of which every version should have a file, like ".xlsx"; the approver is told otherwise.
    expect: tuple[str, ...] = ()
    #: The files of the summary with these endings should be in the archive, and no others.
    listed: tuple[str, ...] = ()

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
    #: Only the first of these that the order releases gets the files.
    first_of: tuple[str, ...] = ()
    #: The archive stays packed and has this name; "": it is unpacked.
    keep: str = ""

    @property
    def own(self) -> bool:
        """Whether the directory belongs to one version."""
        return bool(_OWN_RE.search(self.source))

    @property
    def named_as_built(self) -> bool:
        """Its directory has the version number of the build, also when a formal version shares that build."""
        return "{built_as}" in self.source


_OWN_RE = re.compile(r"\{(version|letter|region)\}")


@dataclass(frozen=True)
class ReleaseShape:
    letters: tuple[str, ...]
    after: re.Pattern[str]
    pipelines: tuple[Pipeline, ...]
    contents: tuple[ContentRule, ...]
    #: Letter -> what the build output calls that sub-version.
    regions: tuple[tuple[str, str], ...] = ()

    def rules(self, pipeline_id: str) -> list[ContentRule]:
        return [r for r in self.contents if r.pipeline == pipeline_id]

    def may_skip(self, p: Pipeline) -> bool:
        """Whether a person may say that some versions have nothing from this pipeline."""
        return bool(p.kind) and (p.each or any(r.own for r in self.rules(p.id)))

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


def _fill(text: str, v: SubVersion, base: str, built_as: str, regions: dict[str, str]) -> str:
    return text.format(
        version=v.name, letter=v.letter, base=base, built_as=built_as or base, region=regions.get(v.letter, "")
    )


def _text_path(raw: Any, where: str) -> str:
    path = str(raw or "").replace("\\", "/").strip("/")
    if any(part in ("", ".", "..") or ":" in part for part in path.split("/")) and path:
        raise ValueError(f"{where} 不是合法的目录：{raw}")
    if re.search(r"[{}]", re.sub(r"\{(version|letter|base|built_as|region)\}", "", path)):
        raise ValueError(f"{where} 里只能用 {{version}}、{{letter}}、{{base}}、{{built_as}}、{{region}}")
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


def _words(raw: Any, where: str) -> tuple[str, ...]:
    if not isinstance(raw or [], list):
        raise ValueError(f"{where} 要写成列表")
    return tuple(str(x) for x in raw or [])


def _content_rule(item: dict[str, Any], letters: tuple[str, ...], regions: dict[str, str]) -> ContentRule:
    rule = ContentRule(
        str(item.get("pipeline", "")),
        _text_path(item.get("from"), "contents.from"),
        _text_path(item.get("to"), "contents.to"),
        _words(item.get("only"), "contents.only"),
        _words(item.get("first_of"), "contents.first_of"),
        _text_path(item.get("keep"), "contents.keep"),
    )
    for name, chosen in (("only", rule.only), ("first_of", rule.first_of)):
        if not set(chosen) <= set(letters):
            raise ValueError(f"contents.{name} 只能从 {'、'.join(letters)} 里选")
    if rule.only and rule.first_of:
        raise ValueError("contents 的同一条里，only 和 first_of 只能写一个")
    if rule.keep and (rule.source or "/" in rule.keep or not rule.keep.lower().endswith(".zip")):
        raise ValueError("contents.keep 写压缩包的文件名，以 .zip 结尾；整包放进去时不能再写 from")
    if "{region}" in rule.source + rule.target + rule.keep and set(regions) != set(letters):
        raise ValueError("contents 里用了 {region}，就要在 sub_versions.regions 里给每个字母写上名字")
    return rule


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

    regions = sub.get("regions") or {}
    if not isinstance(regions, dict) or not set(regions) <= set(letters):
        raise ValueError("sub_versions.regions 要写成“字母: 名字”，字母只能用 letters 里的")
    regions = {str(k): _text_path(v, "sub_versions.regions") for k, v in regions.items()}
    if not all(regions.values()) or len(set(regions.values())) != len(regions):
        raise ValueError("sub_versions.regions 的名字不能为空或重复")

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
                formal_apart=item.get("formal_apart") is True,
                expect=_words(item.get("expect"), "pipelines.expect"),
                listed=_words(item.get("listed"), "pipelines.listed"),
            )
        )
        if pipelines[-1].formal_apart and (not ticket_kind or pipelines[-1].built):
            raise ValueError(f"流水线 {item['id']} 写了 formal_apart，就要写 when 和 build_id: false")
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
    contents = tuple(_content_rule(item, letters, regions) for item in section.get("contents") or [])
    for rule in contents:
        if rule.pipeline not in ids:
            raise ValueError(f"contents 里的流水线 {rule.pipeline} 没有在 pipelines 里写")
    for p in pipelines:
        rules = [r for r in contents if r.pipeline == p.id]
        if not rules:
            raise ValueError(f"contents 里没有写流水线 {p.id} 的产物放到哪里")
        if len({r.source for r in rules}) != len(rules):
            raise ValueError(f"流水线 {p.id} 的同一个目录写了两次")
        if len(rules) > 1 and any(r.keep for r in rules):
            raise ValueError(f"流水线 {p.id} 写了 keep，contents 里就只能有这一条")
    return ReleaseShape(letters, after, tuple(pipelines), contents, tuple(regions.items()))


def order_versions(plan: dict[str, Any]) -> list[SubVersion]:
    """The sub-versions of an order; empty for an order of one plain version."""
    return [SubVersion(v["letter"], v["name"]) for v in plan.get("sub_versions", [])]


def package_parts(package: dict[str, Any]) -> list[dict[str, Any]]:
    """One entry for each version folder: target_path, folder, files, order_rel_dir, manifest_sha256."""
    return list(package.get("versions") or ([package] if package else []))


def choose_versions(rules: list[ContentRule], versions: list[SubVersion]) -> list[ContentRule]:
    """``first_of`` settled for the versions of one order: the rules then only have ``only``."""
    there = {v.letter for v in versions}
    return [
        replace(r, only=tuple([x for x in r.first_of if x in there][:1]) or r.first_of, first_of=())
        if r.first_of
        else r
        for r in rules
    ]


def kept_name(rule: ContentRule, v: SubVersion, base: str, built_as: str, regions: dict[str, str]) -> str:
    """Where an archive that stays packed goes in the package of ``v``."""
    name = _fill(rule.keep, v, base, built_as, regions)
    target = _fill(rule.target, v, base, built_as, regions)
    return f"{target}/{name}" if target else name


def wrong_archive_name(
    shape: ReleaseShape,
    pipeline: str,
    letter: str,
    name: str,
    versions: list[SubVersion],
    base: str,
    built_as: str,
) -> str:
    """An archive that stays packed tells by its name which version it is; "" when it is the right one."""
    rule = shape.rules(pipeline)[0]
    if not rule.keep:
        return ""
    wanted = {
        _fill(rule.keep, v, base, built_as, dict(shape.regions)) for v in versions if letter in ("", v.letter)
    }
    # A browser adds "(1)" to a second download, and the page puts the pipeline and the letter in front.
    plain = re.sub(r"\s*\(\d+\)(?=\.zip$)", "", name, flags=re.IGNORECASE)
    shown = plain.removeprefix("_".join(filter(None, (pipeline, letter))) + "_")
    if plain in wanted or shown in wanted:
        return ""
    return f"应该是 {'、'.join(sorted(wanted))}，现在是 {shown}，请核对有没有选错"


def place_files(
    rels: list[str],
    rules: list[ContentRule],
    base: str,
    versions: list[SubVersion],
    unselected: list[SubVersion] | None = None,
    *,
    built_as: str = "",
    regions: dict[str, str] | None = None,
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
        for v in [*versions, *(unselected or [])]:
            if rule.only and v.letter not in rule.only:
                continue
            source, target = (_fill(x, v, base, built_as, regions or {}) for x in (rule.source, rule.target))
            dirs.setdefault(source, []).append((v, target, rule.own))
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
    if not any(r.own for r in rules):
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
