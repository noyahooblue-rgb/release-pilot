"""The batch of an order: a directory of the relay that a typing mistake would create anew."""

from __future__ import annotations

import re

from pilot.core.human_steps import batch_key
from pilot.core.state_machine import Order, Stage

#: "B44" in "DEMO-ABC-APP_V01.1_B44.01": letters and a number that nothing else belongs to.
_MARK_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]+)(\d+)(?![A-Za-z0-9])")


def known_batches(orders: list[Order]) -> list[str]:
    """As they were first written, the latest batch first."""
    found: dict[str, str] = {}
    for o in orders:
        key = batch_key(o.plan)
        if key and o.stage != Stage.CANCELLED:
            text = str(o.plan["batch"]).strip()
            found[key] = text  # orders come newest first, so the oldest spelling stays
    return list(found.values())


def batch_doubt(version_name: str, batch: str) -> str:
    """Why the batch does not fit the version number; "" when it does or the number does not tell."""

    def marks(text: str) -> set[tuple[str, int]]:
        return {(m.group(1).casefold(), int(m.group(2))) for m in _MARK_RE.finditer(text)}

    mine = marks(batch)
    said = {m for m in marks(version_name) if m[0] in {letters for letters, _ in mine}}
    if not said or said & mine:
        return ""
    names = "、".join(f"{letters.upper()}{number}" for letters, number in sorted(said))
    return f"版本号里写的是 {names}，批次填的是 {batch}"


def batch_question(version_name: str, batch: str, known: list[str]) -> str:
    """What to ask before the order is opened; "" when nothing looks odd."""
    doubt = batch_doubt(version_name, batch)
    if doubt:
        return f"{doubt}，对不上。确定要放到批次 {batch} 下面吗？"
    same = next((k for k in known if k.casefold() == batch.casefold()), None)
    if known and same is None:
        return f"以前没有用过批次 {batch}，最近用的是 {'、'.join(known[:3])}。这是一个新批次吗？"
    if same is not None and same != batch:
        return f"以前写的是 {same}，这次写的是 {batch}，大小写不一样。确定要这样写吗？"
    return ""
