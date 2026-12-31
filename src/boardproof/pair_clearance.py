"""Which clearance KiCad holds two nets apart by, before and after a change (GitHub issue 896).

One answer to "which rule wins" for a pair of nets, measured with ``kicad-cli`` 10.0.9 (``tests/test_pair_clearance.py``):
of the matching clearance rules of the ``.kicad_dru`` the LAST one wins and replaces both net class clearances and the
board minimum, downwards too; a winner of severity ``ignore`` or ``warning`` leaves no error, so it holds nothing apart;
a rule without a ``min`` takes no part; with no matching rule the largest of the two nets' class clearances and the board
minimum holds. A rule that cannot be evaluated for a pair of nets (an item type, a layer, a wildcard, a value that is
not read) is never guessed: it may or may not apply to the items at hand, and every such case is counted.

Not covered, because no tool here changes them: clearance settings of single pads, footprints and zones.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import Any, Callable, Iterator

from boardproof import dru

_MAX_UNSURE = 10  # 2**10 cases per pair of classes; beyond it the two states are compared by their extremes
_EPS = 1e-9
NO_NET = "(no net)"


@dataclass(frozen=True)
class Side:
    """One net as the project states it: its classes as KiCad ranks them, its class clearance and the class that
    gives it."""

    net: str
    classes: tuple[str, ...]
    clearance: float
    source: str


@dataclass(frozen=True)
class _Entry:
    key: tuple | None  # None: the rule matches; else the variable "this rule applies"
    value: float | None  # None: a value that is not read
    name: str


@dataclass(frozen=True)
class State:
    """What can hold one pair of nets apart: the rules that do or may match, in file order, over the class value."""

    entries: tuple[_Entry, ...]
    base: float
    base_name: str

    def variables(self) -> set[tuple]:
        return {e.key for e in self.entries if e.key is not None}

    def resolve(self, assumed: set[tuple]) -> tuple[float | None, str, tuple | None]:
        """``(value, what wins, the winner's variable)`` when exactly the rules in ``assumed`` apply beside the
        ones that match for certain."""
        for entry in reversed(self.entries):
            if entry.key is None or entry.key in assumed:
                return entry.value, entry.name, entry.key
        return self.base, self.base_name, None


def base_clearance(a: Side, b: Side, board_min: float) -> tuple[float, str]:
    """What holds two nets apart when no rule matches, and what states it."""
    if board_min >= a.clearance and board_min >= b.clearance:
        return board_min, "board minimum"
    side = a if a.clearance >= b.clearance else b
    return side.clearance, f"net class {side.source}"


def state(rules: list[dru.Rule], a: Side, b: Side, board_min: float, tag: str = "") -> State:
    """``tag`` separates the cases of a rule that names net classes when the pair's classes changed: the items it
    holds for may then be others than before."""
    ctx_a, ctx_b = dru.NetCtx(a.net, a.classes), dru.NetCtx(b.net, b.classes)
    entries: list[_Entry] = []
    seen: dict[str, int] = {}
    for rule in rules:
        nth = seen[rule.text] = seen.get(rule.text, -1) + 1
        clearance = rule.clearance()
        if clearance is None or (clearance.min_mm is None and not clearance.unread):
            continue
        verdict = dru.matches(rule.condition, ctx_a, ctx_b)
        if verdict is False:
            continue
        unsure = verdict is None or rule.layer is not None or clearance.min_mm is None
        value, name = clearance.min_mm, f"rule {rule.name!r}"
        if rule.severity not in (None, "error"):
            value, name = 0.0, f"{name} (severity {rule.severity}: KiCad reports no error)"
        own_tag = tag if "netclass" in (rule.condition or "").lower() else ""
        entries.append(_Entry((rule.text, nth, own_tag) if unsure else None, value, name))
    return State(tuple(entries), *base_clearance(a, b, board_min))


def cases(states: list[State]) -> Iterator[set[tuple]] | None:
    """Every choice of which unsure rules apply, the fewest first; None when there are too many to walk."""
    names = sorted({v for s in states for v in s.variables()})
    if len(names) > _MAX_UNSURE:
        return None
    choices = sorted(product((False, True), repeat=len(names)), key=sum)
    return ({n for n, on in zip(names, choice, strict=True) if on} for choice in choices)


def _rule_names(keys: set[tuple], states: list[State]) -> list[str]:
    return sorted({e.name for s in states for e in s.entries if e.key in keys})


def drop(before: State, after: State) -> dict | None:
    """The worst case in which the pair is held apart by less than before, or None when there is none."""
    walk = cases([before, after])
    if walk is None:  # not walked: smaller unless the least of after is not under the most of before
        highs = [before.base, *(e.value for e in before.entries)]
        lows = [after.base, *(e.value for e in after.entries)]
        if before.entries == after.entries and after.base >= before.base - _EPS:
            return None
        if None not in highs and None not in lows and min(lows) >= max(highs) - _EPS:
            return None
        names = _rule_names(before.variables() | after.variables(), [before, after])
        return {"before": None, "after": None, "before_source": "too many rules to compare", "after_source": "", "unproven_rules": names}
    worst: tuple[tuple, dict] | None = None
    for assumed in walk:
        was, was_name, was_key = before.resolve(assumed)
        now, now_name, now_key = after.resolve(assumed)
        if was is None or now is None:
            if was_key == now_key and was_key is not None:
                continue
        elif now >= was - _EPS:
            continue
        unknown = was is None or now is None
        # a case that needs no unsure rule is proven; among the others, the largest fall
        rank = (not assumed, not unknown, 0.0 if unknown else was - now, -len(assumed))
        if worst is None or rank > worst[0]:
            found = {"before": was, "after": now, "before_source": was_name, "after_source": now_name}
            if assumed:
                found["unproven_rules"] = _rule_names(assumed, [before, after])
            worst = (rank, found)
    return worst[1] if worst else None


def short_of(after: State, asked: float) -> dict | None:
    """The worst case in which the pair is held apart by less than ``asked``, or None when there is none."""
    walk = cases([after])
    if walk is None:
        values = [(e.value, e.name, {e.key} - {None}) for e in after.entries] + [(after.base, after.base_name, set())]
        outcomes: list[tuple] = [(v, n, k) for v, n, k in values]
    else:
        outcomes = []
        for assumed in walk:
            value, name, _key = after.resolve(assumed)
            outcomes.append((value, name, assumed))
    short = [o for o in outcomes if o[0] is None or o[0] < asked - _EPS]
    if not short:
        return None
    value, name, assumed = min(short, key=lambda o: (bool(o[2]), o[0] is None, o[0] or 0.0, len(o[2])))
    found: dict[str, Any] = {"after": value, "wins": name}
    if assumed:
        found["unproven_rules"] = _rule_names(assumed, [after])
    return found


@dataclass(frozen=True)
class Demand:
    """One clearance the request asked for, and the pairs of nets it speaks of."""

    asked_by: str
    value: float
    holds: Callable[[Side, Side], bool]


def _listed(sides: list[Side]) -> list[str]:
    return sorted(side.net or NO_NET for side in sides)


def compare(
    before: dict[str, Side],
    after: dict[str, Side],
    before_rules: list[dru.Rule],
    after_rules: list[dru.Rule],
    before_min: float,
    after_min: float,
    demands: list[Demand],
) -> tuple[list[dict], list[dict]]:
    """``(smaller, short)`` over every pair of the nets: the pairs held apart by less than before, and the pairs
    held apart by less than a demand asks for. Nets that the two states and every rule condition treat alike are
    judged once and listed together."""
    literals: set[str] = set()
    for rule in [*before_rules, *after_rules]:
        text = (rule.condition or "").lower()
        if "netname" in text:
            literals.update(text.split("'")[1::2])
    groups: dict[tuple, list[str]] = {}
    for net in sorted(before):
        a, b = before[net], after[net]
        key = (a.classes, a.clearance, a.source, b.classes, b.clearance, b.source, net.lower() if net.lower() in literals else None)
        groups.setdefault(key, []).append(net)
    members = list(groups.values())
    smaller: list[dict] = []
    short: list[dict] = []
    for i, first in enumerate(members):
        for second in members[i:]:
            if first is second and len(first) < 2 and first[0] != "":
                continue  # the items of one net are not held apart (the no-net items are)
            x, y = first[0], (second[1] if first is second and len(second) > 1 else second[0])
            tag = (before[x].classes, before[y].classes) != (after[x].classes, after[y].classes)
            was = state(before_rules, before[x], before[y], before_min, "before" if tag else "")
            now = state(after_rules, after[x], after[y], after_min, "after" if tag else "")
            names = {
                "a_class": ",".join(after[x].classes),
                "b_class": ",".join(after[y].classes),
                "nets_a": _listed([after[n] for n in first]),
                "nets_b": _listed([after[n] for n in second]),
            }
            if found := drop(was, now):
                smaller.append({**names, **found})
            for demand in demands:
                if demand.holds(after[x], after[y]) and (found := short_of(now, demand.value)):
                    short.append({**names, "asked_by": demand.asked_by, "asked": demand.value, **found})
    return smaller, short
