"""The warnings a board had when its rules were pinned, and which of the gate's warnings are new since then (issue 642).

``pin_rule_baseline`` stores them in the baseline file, ``verify_board`` lists the new ones first. What is new is decided by
``drc_compare.compare_drc_results``, finding by finding; there is no comparison here. Nothing here is a verdict input, and what
could not be compared is said, never read as "no new warnings".

One case is added to that comparison (issue 693): KiCad prints the net into the words of an item, so a renamed net makes every warning on
it look new. ``_renamed`` matches such a warning by its objects, only where the names are the one difference and the net is
proven to be the same one, and the answer says how many were matched that way.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Collection
from typing import Any, NamedTuple

from boardproof import drc_compare, raw_geometry, report_nets
from boardproof.drc_compare import _as_one
from boardproof.drc_limits import list_limit

KEY = "known_warnings"  # in the baseline file; outside rules_digest, with a digest of its own
OTHER_WAY = "compare_drc_results (verification toolset) compares two pcb_run_drc results, which is no verify_board verdict"
_SHARED = "two items of the board share a uuid this warning names, so it cannot be told whether it was there at the pin"
_UNREADABLE = "its type, words or items could not be read, so it cannot be told whether it was there at the pin"


def _digest(state: dict) -> str:
    told = {k: v for k, v in state.items() if k != "digest"}
    return hashlib.sha256(json.dumps(told, sort_keys=True).encode("utf-8")).hexdigest()


def _on_shared_uuid(told: dict) -> bool:
    return bool(told.get("reported", {}).get("shared_uuid"))


class _Names(NamedTuple):
    """What a board file says about its nets, for ``_renamed``. ``of_item``: uuid (``drc_compare._as_one``) to net name, for every uuid
    the file gives to one item only ("" for an item on no net). ``pads``: every net name the file holds anywhere, to a digest of the
    net's pads; None for a net without pads or with one that has no uuid of its own."""

    of_item: dict[str, str]
    pads: dict[str, str | None]


_NO_NAMES = _Names({}, {})  # nothing is matched by it


def _names(root: Any) -> _Names:
    try:
        table = raw_geometry.net_table(root)
        nets = {_as_one(u): "" for u in drc_compare._uuids(root)[0]}
        pads: dict[str, list[str | None]] = {}
        for node in root.iter_all():
            if not node.is_atom and node.name == "net":  # of an item or of the net table: the name is in use
                pads.setdefault(raw_geometry.net_node_name(node, table), [])
            net = None if node.is_atom else raw_geometry.child(node, "net")
            if net is None:
                continue
            name = raw_geometry.net_node_name(net, table)
            ids = [_as_one(str(c.values[0])) for c in node.children if not c.is_atom and c.name in ("uuid", "tstamp") and c.values]
            own = ids[0] if len(ids) == 1 and ids[0] in nets else None
            for uid in ids:
                nets.pop(uid, None)  # an item with two ids is not told by either
            if own is not None:
                nets[own] = name
            if node.name == "pad":
                pads.setdefault(name, []).append(own)
    except Exception:  # noqa: BLE001 - names that cannot be read match nothing: the warnings stay new
        return _NO_NAMES
    return _Names(nets, {name: None if not ids or None in ids else hashlib.sha256(" ".join(sorted(map(str, ids))).encode()).hexdigest()
                         for name, ids in pads.items()})


def _stored(entry: Any, names: _Names) -> dict:
    """What the comparison reads of a finding, and nothing else; unreadable items stay unreadable. An item the board file knows by a
    uuid of its own also has that uuid and its net as the file names it."""
    items = entry.get("items")
    readable = isinstance(items, list) and all(isinstance(i, dict) for i in items)
    return {**{k: entry.get(k) for k in ("type", "severity", "description")},
            "items": [{**{k: i.get(k) for k in ("description", "pos")}, **_object(i, names)} for i in items] if readable else None}


def _object(item: dict, names: _Names) -> dict:
    uid = _as_one(str(item.get("uuid")))
    return {"uuid": uid, "net": names.of_item[uid]} if uid in names.of_item else {}


def _without_nets(entry: dict) -> tuple | None:
    """A ``_stored`` warning by its objects: type, own words, and per item the uuid, the place and the words around its net. None when
    one of them cannot be told: an item without a uuid of its own, or words that do not hold its net exactly once."""
    if entry.get("severity") != "warning" or (read := drc_compare._key("violations", entry)) is None:
        return None
    told = []
    for item in entry["items"]:
        if not isinstance(item.get("uuid"), str) or not isinstance(item.get("net"), str):
            return None
        around = item["description"].split(f"[{report_nets.printed(item['net'])}]") if item["net"] else [item["description"]]
        if len(around) != (2 if item["net"] else 1):
            return None
        told.append((item["uuid"], tuple(around), round(float(item["pos"]["x"]), 4), round(float(item["pos"]["y"]), 4)))
    return (read[1], read[3], tuple(sorted(told)))


def _only_renamed(old: str, new: str, then: dict[str, str | None], now: dict[str, str | None]) -> bool:
    """Whether the net ``old`` of the pin is ``new`` now: it has exactly the pads it had, nothing on the board has the old name any more
    (else it was split) and nothing had the new one at the pin (else it was joined to that net). The pads tell a net: copper
    without pads that it lost or got under yet another name is not looked for, as copper drawn or deleted since the pin is not."""
    return old not in now and new not in then and then.get(old) is not None and then[old] == now.get(new)


def _renamed(state: dict, told: list[dict], left: list[dict], new: Collection[int], cut: Collection[str], names: _Names) -> set[int]:
    """The indices among ``new`` whose warning is one of ``left`` (the pinned entries nothing matched) on a net that got another
    name: the same objects, places and words, and every net that is named differently is a renamed one (``_only_renamed``). Never one of
    two that read alike without the net names, at the pin or now, nor one of a kind whose list KiCad cut: the twin may be cut."""
    now = {e["index"]: _stored(e, names) for e in told}
    keys = {n: _without_nets(e) for n, e in now.items()}
    count_now, count_then = Counter(keys.values()), Counter(map(_without_nets, state["entries"]))
    free = {_without_nets(e): e for e in left}
    pads_then, matched = state.get("nets") or {}, set()
    for n in new:
        key = keys[n]
        if key is None or key not in free or count_now[key] != 1 or count_then[key] != 1 or key[0] in {*cut, *state["cut"]}:
            continue
        net_then, net_now = ({i["uuid"]: i["net"] for i in e["items"]} for e in (free[key], now[n]))
        if all(net == net_now[uid] or _only_renamed(net, net_now[uid], pads_then, names.pads) for uid, net in net_then.items()):
            matched.add(n)
    return matched


def pinned(warnings: list[dict], cut: Collection[str], load: Callable[[], Any], run: dict) -> dict:
    """The state for the baseline file. ``cut``: the kinds whose list KiCad cut; ``load`` gives the parsed board; ``run``: what
    decides which warnings a run can show (``parity``: ``proven``, ``unproven`` or ``no_schematic``; ``kicad_version``)."""
    root = load() if warnings else None
    told = drc_compare.told_apart(warnings, root) if warnings else []
    names = _names(root) if warnings else _NO_NAMES
    entries = [_stored(e, names) for e in told]
    state = {"status": "complete", "count": len(told), "cut": sorted(cut), "on_shared_uuid": sum(map(_on_shared_uuid, told)), "run": run,
             "entries": entries, "nets": names.pads}
    return {**state, "digest": _digest(state)}


def not_read(why: str) -> dict:
    return {"status": "not_read", "reason": why}


def without_entries(state: dict) -> dict:
    """For the answer of ``pin_rule_baseline``: the count, not the list."""
    return {k: v for k, v in state.items() if k not in ("entries", "nets", "digest")}


def not_compared(why: str) -> dict:
    return {"status": "not_compared", "new": None, "known": None, "matched_by_renamed_net": None, "reasons": [why],
            "statement": f"No warning was compared with an earlier state ({why}), so nothing is said about new ones; {OTHER_WAY}."}


def _unusable(baseline: dict) -> str | None:
    state = baseline.get(KEY)
    if state is None:
        return "the baseline holds no warnings: it was pinned before they were stored, or is a rules dict; pin again before the next change"
    if not isinstance(state, dict):
        return "the baseline's warnings are malformed; pin again before the next change"
    if state.get("status") == "not_read":
        return f"the warnings could not be read at the pin: {state.get('reason')}"
    if "entries" not in state:
        return "the inline result of pin_rule_baseline holds only the number of warnings; pass baseline_path"
    if state.get("digest") != _digest(state) or state.get("status") != "complete":
        return "the baseline's warnings were edited: they no longer match their digest; pin again before the next change"
    return None


def compare(baseline: dict, warnings: list[dict], cut: Collection[str], load: Callable[[], Any], *,
            changed: Collection[str], unproven: bool, run: dict) -> tuple[dict[int, str | None], dict]:
    """``(new, summary)``: per index of a new warning the reason why it only counts as new, or None. ``changed``: the pinned rule
    settings that differ now; ``unproven``: the rules are not proven to be the pinned ones; ``run``: as in ``pinned``."""
    if why := _unusable(baseline):
        return {}, not_compared(why)
    state = baseline[KEY]
    root = load() if warnings else None
    told = [{**e, "index": n} for n, e in enumerate(drc_compare.told_apart(warnings, root))] if warnings else []
    compared = drc_compare.compare_graded(state["entries"], told, same_rules=not changed)
    new = {}
    for entry in compared["new"]:
        new[entry["index"]] = _SHARED if _on_shared_uuid(entry) else _UNREADABLE if drc_compare._key("violations", entry) is None else None
    renamed = _renamed(state, told, compared["resolved"], [n for n, why in new.items() if why is None], cut, _names(root)) if new else set()
    new = {n: why for n, why in new.items() if n not in renamed}
    reasons = list(compared["incomplete_reasons"])
    if unproven and not changed:
        reasons.append("the rules are not proven to be the pinned ones (incomplete_reasons)")
    reasons += _run_doubts(state["run"], run)
    if state["on_shared_uuid"]:
        reasons.append(f"{state['on_shared_uuid']} warning(s) at the pin named a uuid that two items shared, so one that is still there counts as new")
    if untold := sum(why is not None for why in new.values()):
        reasons.append(f"{untold} warning(s) only count as new, because it cannot be told (new_because: a shared uuid, or not readable)")
    for when, kinds in (("at the pin", state["cut"]), ("now", cut)):
        reasons += [f"KiCad cut its list of {kind} {when} (at {list_limit(kind)})" for kind in sorted(kinds)]
    return new, {"status": "partly_compared" if reasons else "compared", "new": len(new), "known": len(warnings) - len(new),
                 "matched_by_renamed_net": len(renamed), "reasons": reasons,
                 "statement": _statement(len(new), len(warnings), reasons) + _said_renamed(len(renamed))}


def _run_doubts(then: dict, now: dict) -> list[str]:
    """Why the two runs may not show the same warnings. Parity is compared only when it is proven on both sides or neither has a
    schematic: kicad-cli skips a schematic it cannot read without a word."""
    doubts = []
    unproven = [when for when, run in (("at the pin", then), ("now", now)) if run["parity"] not in ("proven", "no_schematic")]
    if unproven:
        doubts.append(f"it is not proven that KiCad compared the whole schematic (schematic parity) {' and '.join(unproven)}, so warnings of that check may be missing there")
    elif then["parity"] != now["parity"]:
        doubts.append(f"a schematic was compared (schematic parity) only {'now' if now['parity'] == 'proven' else 'at the pin'}, so warnings of that check are on one side only")
    if not then["kicad_version"] or not now["kicad_version"]:
        doubts.append("the KiCad version of the pin or of this run is not known: checks and words can differ")
    elif then["kicad_version"] != now["kicad_version"]:
        doubts.append(f"the pin was made with KiCad {then['kicad_version']}, this run with {now['kicad_version']}: checks and words can differ")
    return doubts


def _said_renamed(count: int) -> str:
    return (f" {count} of the known ones name a net that has another name than at the pin: same items, same places, and the net has the same pads, its old name is gone and the new one is new."
            if count else "")


def _statement(new: int, total: int, reasons: list[str]) -> str:
    if not reasons:
        return f"{new} of {total} warning(s) are new since the pin." if total else "KiCad reports no warnings."
    return (f"{new} of {total} warning(s) are not among those of the pin, but the comparison is incomplete, so a listed one may be old "
            f"and a new one may be missing: {'; '.join(reasons)}.")
