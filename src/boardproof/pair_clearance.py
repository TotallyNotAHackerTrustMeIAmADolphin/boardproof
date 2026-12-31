"""Which clearance KiCad holds two nets apart by, before and after a change (GitHub issue 896).

One answer to "which rule wins" for a pair of nets, measured with ``kicad-cli`` 10.0.9 (``tests/test_pair_clearance.py``):
of the matching clearance rules of the ``.kicad_dru`` the LAST one wins and replaces both net class clearances and the
board minimum, downwards too; a winner of severity ``ignore`` or ``warning`` leaves no error, so it holds nothing apart;
a rule without a ``min`` takes no part; with no matching rule the largest of the two nets' class clearances and the board
minimum holds, or for the two nets of a differential pair the pair gap (``diff_pair``).

A rule's verdict is certain only inside a closed list (``_tree``): ``A|B.NetClass`` and ``A|B.NetName`` compared with
``==`` or ``!=`` to a quoted text (``*`` and ``?`` are wildcards), ``A|B.hasNetclass('name')``, joined by ``&&``, ``||``
and parentheses. Every other condition, a rule of some layers only and a value that is not read "may apply": every case
is counted, and a pair is called smaller only when it is smaller in all of them; else it is not worked out.

Not covered, because no tool here changes them: clearance settings of single pads, footprints and zones.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import combinations, product
from typing import Any, Callable, Iterator

from boardproof import diff_pair, dru

_MAX_UNSURE = 10  # 2**10 cases per pair of classes; beyond it the two states are compared by their extremes
_EPS = 1e-9
NO_NET = "(no net)"

_TOKEN = re.compile(r""" *(\(|\)|&&|\|\||==|!=|'[^'\\]*'|[AB]\.(?:hasNetclass|NetClass|NetName)(?![A-Za-z0-9_]))""")


def _tree(condition: str | None) -> tuple | None:
    """The condition as a tree when it is in the closed list, else None. KiCad binds ``||`` tighter than ``&&``."""
    text = (condition or "").strip(" ")
    if not text:
        return ("and",)
    if "${" in text or "@{" in text or dru.condition_problem(text) is not None:
        return None
    tokens: list[str] = []
    at = 0
    while at < len(text):
        match = _TOKEN.match(text, at)
        if match is None:
            return None
        tokens.append(match[1])
        at = match.end()
    tokens.reverse()

    def take(wanted: str) -> bool:
        if tokens and tokens[-1] == wanted:
            tokens.pop()
            return True
        return False

    def literal() -> str:
        if not tokens or not tokens[-1].startswith("'"):
            raise ValueError
        return tokens.pop()[1:-1]

    def every() -> tuple:
        parts = [either()]
        while take("&&"):
            parts.append(either())
        return ("and", *parts)

    def either() -> tuple:
        parts = [atom()]
        while take("||"):
            parts.append(atom())
        return ("or", *parts)

    def atom() -> tuple:
        if take("("):
            inner = every()
            if not take(")"):
                raise ValueError
            return inner
        if not tokens or tokens[-1][1:2] != ".":
            raise ValueError
        side, _, member = tokens.pop().partition(".")
        if member == "hasNetclass":
            if not take("("):
                raise ValueError
            wanted = literal()
            if not take(")") or any(c in wanted for c in "*?,"):
                raise ValueError
            return ("has", side, wanted)
        equal = take("==")
        if not equal and not take("!="):
            raise ValueError
        return (member, side, literal(), equal)

    try:
        tree = every()
    except (ValueError, RecursionError):
        return None
    return None if tokens else tree


def _same(wanted: str, have: str) -> bool | None:
    """KiCad's ``==`` on a net or class name: no case, ``*`` and ``?`` as wildcards. None: not proven (other letters
    than ASCII)."""
    if "*" in wanted or "?" in wanted:
        if not (wanted.isascii() and have.isascii()):
            return None
        pattern = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in wanted)
        return re.fullmatch(pattern, have, re.IGNORECASE | re.DOTALL) is not None
    if wanted == have:
        return True
    if wanted.lower() != have.lower():
        return False
    return True if wanted.isascii() and have.isascii() else None


def _holds(tree: tuple, items: dict[str, Any]) -> bool | None:
    kind = tree[0]
    if kind in ("and", "or"):
        found = [_holds(part, items) for part in tree[1:]]
        decides = kind == "or"
        if decides in found:
            return decides
        return None if None in found else not decides
    side = items[tree[1]]
    if kind == "has":
        return tree[2] in side.classes
    names = [side.net] if kind == "NetName" else [*side.classes, ",".join(side.classes)]
    found = [_same(tree[2], name) for name in names]
    equal = True if True in found else None if None in found else False
    return equal if equal is None or tree[3] else not equal


def _net_patterns(tree: tuple | None) -> set[str]:
    if tree is None:
        return set()
    if tree[0] in ("and", "or"):
        return {p for part in tree[1:] for p in _net_patterns(part)}
    return {tree[2]} if tree[0] == "NetName" else set()


@dataclass(frozen=True)
class _Rule:
    rule: dru.Rule
    tree: tuple | None
    nth: int  # of the rules with this text: the same rule before and after a change


def read(rules: list[dru.Rule]) -> list[_Rule]:
    """The rules that can hold two nets apart, their conditions read once."""
    seen: dict[str, int] = {}
    out = []
    for rule in rules:
        nth = seen[rule.text] = seen.get(rule.text, -1) + 1
        clearance = rule.clearance()
        if clearance is not None and (clearance.min_mm is not None or clearance.unread):
            out.append(_Rule(rule, _tree(rule.condition), nth))
    return out


@dataclass(frozen=True)
class Side:
    """One net as the project states it: its classes as KiCad ranks them, its class clearance and the class that
    gives it."""

    net: str
    classes: tuple[str, ...]
    clearance: float
    source: str
    gap: float | None = None  # the class's differential pair gap
    profile: bool = False  # one of its classes has a tuning profile


def pair_gap(a: Side, b: Side, board_min: float) -> tuple[float, float] | None:
    """``(low, high)`` when KiCad holds the two nets by the rule of a differential pair, else None."""
    if not diff_pair.coupled(a.net, b.net):
        return None
    return diff_pair.clearance(a.clearance, a.gap, a.profile, b.clearance, b.gap, b.profile, board_min)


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


def state(rules: list[_Rule], a: Side, b: Side, board_min: float, tag: str = "") -> State:
    """``tag`` separates the unsure rules of a pair whose classes changed: the items they hold for may then be others
    than before."""
    entries: list[_Entry] = []
    base = base_clearance(a, b, board_min)
    if (paired := pair_gap(a, b, board_min)) is not None:
        low, high = paired
        base = (high, "differential pair gap")
        if low < high:  # not decided: the lower value may hold (it stands first, so every rule wins over it)
            base = (high, "differential pair, pair gap not decided")
            entries.append(_Entry(("differential pair gap", 0, tag), low, "differential pair gap not decided"))
    for read_rule in rules:
        rule, tree = read_rule.rule, read_rule.tree
        verdict = None
        if tree is not None:
            orders = (_holds(tree, {"A": a, "B": b}), _holds(tree, {"A": b, "B": a}))
            verdict = True if True in orders else None if None in orders else False
        if verdict is False:
            continue
        clearance = rule.clearance()
        unsure = verdict is None or rule.layer is not None or clearance.min_mm is None
        value, name = clearance.min_mm, f"rule {rule.name!r}"
        if rule.severity not in (None, "error"):
            value, name = 0.0, f"{name} (severity {rule.severity}: KiCad reports no error)"
        entries.append(_Entry((rule.text, read_rule.nth, tag) if unsure else None, value, name))
    return State(tuple(entries), *base)


def cases(states: list[State]) -> Iterator[set[tuple]] | None:
    """Every choice of which unsure rules apply, the fewest first; None when there are too many to walk."""
    names = sorted({v for s in states for v in s.variables()})
    if len(names) > _MAX_UNSURE:
        return None
    choices = sorted(product((False, True), repeat=len(names)), key=sum)
    return ({n for n, on in zip(names, choice, strict=True) if on} for choice in choices)


def _rule_names(keys: set[tuple], states: list[State]) -> list[str]:
    return sorted({e.name for s in states for e in s.entries if e.key in keys})


def _values(state: State) -> list[float | None]:
    return [state.base, *(e.value for e in state.entries)]


def drop(before: State, after: State) -> tuple[bool, dict] | None:
    """None when the pair is held apart by no less than before in every case; else ``(proven, figures)``, proven
    when it is held apart by less in every case."""
    walk = cases([before, after])
    if walk is None:  # too many cases to walk: only the extremes can prove anything
        if before.entries == after.entries and after.base >= before.base - _EPS:
            return None  # the same rules over a value that does not fall: nothing gets closer in any case
        was, now = _values(before), _values(after)
        if None not in was and None not in now:
            if min(now) >= max(was) - _EPS:
                return None
            if max(now) < min(was) - _EPS:
                return True, {"before": min(was), "after": max(now), "before_source": "rules", "after_source": "rules"}
        names = _rule_names(before.variables() | after.variables(), [before, after])
        return False, {"unproven_rules": names, "reason": "too many rules that may apply to walk through every case"}
    total = smaller = 0
    first: dict | None = None
    vary = False  # whether the cases differ in their figures
    worst: tuple[float, dict, set[tuple]] | None = None
    for assumed in walk:
        total += 1
        was, was_name, was_key = before.resolve(assumed)
        now, now_name, now_key = after.resolve(assumed)
        figures = {"before": was, "after": now, "before_source": was_name, "after_source": now_name}
        if was is None or now is None:
            if was_key == now_key and was_key is not None:
                continue
            fall = float("inf")
        elif now >= was - _EPS:
            continue
        else:
            fall = was - now
            smaller += 1
            vary = vary or (first is not None and (first["before"], first["after"]) != (was, now))
            first = first or figures
        if worst is None or fall > worst[0]:
            worst = (fall, figures, assumed)
    if worst is None:
        return None
    if smaller == total:
        return True, {**first, "figures_vary": True} if vary else first
    names = _rule_names(worst[2] or before.variables() | after.variables(), [before, after])
    return False, {**worst[1], "unproven_rules": names, "reason": "it depends on whether these rules apply to the items"}


def short_of(after: State, asked: float) -> tuple[bool, dict] | None:
    """None when the pair is held apart by ``asked`` or more in every case; else ``(proven, figures)``, proven when it
    is held apart by less in every case."""
    walk = cases([after])
    if walk is None:
        outcomes = [(e.value, e.name, {e.key} - {None}) for e in after.entries] + [(after.base, after.base_name, set())]
        values = _values(after)
        proven = None not in values and max(values) < asked - _EPS
    else:
        outcomes = []
        for assumed in walk:
            value, name, _key = after.resolve(assumed)
            outcomes.append((value, name, assumed))
        proven = all(o[0] is not None and o[0] < asked - _EPS for o in outcomes)
    short = [o for o in outcomes if o[0] is None or o[0] < asked - _EPS]
    if not short:
        return None
    value, name, assumed = min(short, key=lambda o: (bool(o[2]), o[0] is None, o[0] or 0.0, len(o[2])))
    found: dict[str, Any] = {"after": value, "wins": name, "certain": proven}
    if assumed or not proven:
        found["unproven_rules"] = _rule_names(assumed or after.variables(), [after])
    return proven, found


@dataclass(frozen=True)
class Demand:
    """One clearance the request asked for, and the pairs of nets it speaks of."""

    asked_by: str
    value: float
    holds: Callable[[Side, Side], bool]
    nets: frozenset = frozenset()  # the nets ``holds`` tells apart by name


def _listed(sides: list[Side]) -> list[str]:
    return sorted(side.net or NO_NET for side in sides)


def compare(
    before: dict[str, Side],
    after: dict[str, Side],
    scenarios: list[tuple[list[dru.Rule], list[dru.Rule]]],
    before_min: float,
    after_min: float,
    demands: list[Demand],
    hidden: str | None = None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """``(smaller, not_worked_out, short)`` over every pair of the nets. ``scenarios``: the rules before and after,
    once for each way KiCad may take the file; a pair is proven smaller only when it is in all of them. ``hidden``:
    why KiCad may see other rules than the ones read; then nothing is proven and every pair whose classes, class
    values, minimum or rules change is not worked out. Nets that the states and every rule condition treat alike are
    judged once and listed together."""
    read_rules = [(read(old), read(new)) for old, new in scenarios]
    patterns = sorted({p for pair in read_rules for rules in pair for r in rules for p in _net_patterns(r.tree)})
    named = [d.nets for d in demands if d.nets]
    groups: dict[tuple, list[str]] = {}
    for net in sorted(before):
        a, b = before[net], after[net]
        key = (a.classes, a.clearance, a.source, a.gap, a.profile, b.classes, b.clearance, b.source, b.gap, b.profile,
               tuple(_same(p, net) for p in patterns), tuple(net in nets for nets in named))
        groups.setdefault(key, []).append(net)
    members = list(groups.values())
    group_of = {net: i for i, group in enumerate(members) for net in group}
    # a differential pair is a matter of two names, not of a group: each one that KiCad treats as one is judged alone
    alone: dict[tuple[int, int], list[tuple[str, str]]] = {}
    buckets: dict[str, list[str]] = {}
    for net in sorted(before):
        buckets.setdefault(net.translate(str.maketrans("-N", "+P")), []).append(net)
    for bucket in buckets.values():
        for x, y in combinations(bucket, 2):
            if pair_gap(before[x], before[y], before_min) is None and pair_gap(after[x], after[y], after_min) is None:
                continue
            key = tuple(sorted((group_of[x], group_of[y])))
            alone.setdefault(key, []).append((x, y))
    smaller: list[dict] = []
    unknown: list[dict] = []
    short: list[dict] = []
    known: dict[tuple, Any] = {}  # many pairs of groups hold the same two states

    def judge(x: str, y: str, names: dict) -> None:
        changed = (before[x].classes, before[y].classes) != (after[x].classes, after[y].classes)
        if changed:
            names = {**names, "classes_changed": True}
        states = [
            (state(old, before[x], before[y], before_min, "before" if changed else ""),
             state(new, after[x], after[y], after_min, "after" if changed else ""))
            for old, new in read_rules
        ]
        if hidden:
            if (before[x], before[y], before_min) != (after[x], after[y], after_min) or any(w != n for w, n in states):
                unknown.append({**names, "reason": hidden})
        else:
            drops = []
            for pair in states:
                if pair not in known:
                    known[pair] = drop(*pair)
                drops.append(known[pair])
            if all(d is not None and d[0] for d in drops):
                smaller.append({**names, **drops[0][1]})
            elif any(drops):
                found = dict(next(d for d in drops if d)[1])
                found.setdefault("reason", "the rules file is not read in full: it holds only if KiCad does not load it, or only if it does")
                unknown.append({**names, **found})
        for demand in demands:
            if not demand.holds(after[x], after[y]):
                continue
            shorts = [short_of(now, demand.value) for _was, now in states]
            if any(shorts):
                proven = not hidden and all(s is not None and s[0] for s in shorts)
                found = next(s for s in shorts if s)[1]
                short.append({**names, "asked_by": demand.asked_by, "asked": demand.value, **found, "certain": proven})

    for i, first in enumerate(members):
        for j in range(i, len(members)):
            second = members[j]
            apart = {frozenset(p) for p in alone.get((i, j), [])}
            # the items of one net are not held apart (the no-net items are)
            usual = next(
                ((x, y) for x in first for y in second if (x != y or x == "") and frozenset((x, y)) not in apart), None
            )
            if usual is not None:
                names = {"nets_a": _listed([after[n] for n in first]), "nets_b": _listed([after[n] for n in second])}
                if apart:
                    names["except_pairs"] = sorted(sorted(p) for p in apart)
                judge(*usual, {"a_class": ",".join(after[usual[0]].classes), "b_class": ",".join(after[usual[1]].classes), **names})
            for x, y in alone.get((i, j), []):
                judge(x, y, {"a_class": ",".join(after[x].classes), "b_class": ",".join(after[y].classes), "nets_a": [x], "nets_b": [y]})
    return smaller, unknown, short
