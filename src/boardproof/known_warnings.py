"""The warnings a board had when its rules were pinned, and which of the gate's warnings are new since then (issue 642).

``pin_rule_baseline`` stores them in the baseline file, ``verify_board`` lists the new ones first. What is new is decided by
``drc_compare.compare_drc_results``, finding by finding; there is no comparison here. Nothing here is a verdict input, and what
could not be compared is said, never read as "no new warnings".

One case is added to that comparison (issue 693): KiCad prints the net into the words of an item, so a renamed net makes every warning on
it look new. ``_renamed`` matches such a warning by its objects, only where the names are the one difference and the net is
proven to be the same one, and the answer says how many were matched that way.

A second one is added (issue 791): a warning is known by its place, so a moved footprint made its own warnings look new. ``_moved`` matches
a silkscreen warning (``_PAIR_KINDS``) by its objects when they all belong to one footprint and each stands where that footprint's move, turn or change of side puts it.
Same objects that moved in any other way stay new, and the entry says so.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Collection
from typing import Any, NamedTuple

from boardproof import drc_compare, raw_geometry, report_nets
from boardproof.drc_compare import _as_one
from boardproof.drc_limits import list_limit
from boardproof.raw_geometry import Point

KEY = "known_warnings"  # in the baseline file; outside rules_digest, with a digest of its own
OTHER_WAY = "compare_drc_results (verification toolset) compares two pcb_run_drc results, which is no verify_board verdict"
_SHARED = "two items of the board share a uuid this warning names, so it cannot be told whether it was there at the pin"
_SIDED = re.compile(r"\b[FB]\.(?=(?:Cu|Silkscreen|Mask|Paste|Fab|Courtyard|Adhesive)\b)")  # a layer of one side, in KiCad's words
_SAME_PLACE_MM = 1e-5  # ten times the rounding of the report's positions
# The kinds a move can make known, and only with both parties listed: another warning may come from something it does not name (a
# rule area of an assertion_failure), so the same item elsewhere can be a new fault.
_PAIR_KINDS = frozenset({"silk_overlap", "silk_over_copper"})
_UNREADABLE = "its type, words or items could not be read, so it cannot be told whether it was there at the pin"


def _digest(state: dict) -> str:
    told = {k: v for k, v in state.items() if k != "digest"}
    return hashlib.sha256(json.dumps(told, sort_keys=True).encode("utf-8")).hexdigest()


def _on_shared_uuid(told: dict) -> bool:
    return bool(told.get("reported", {}).get("shared_uuid"))


class _Names(NamedTuple):
    """What a board file says about its nets, for ``_renamed``, and its footprints, for ``_moved``. ``of_item``: uuid (``drc_compare._as_one``) to net name, for every uuid
    the file gives to one item only ("" for an item on no net). ``pads``: every net name the file holds anywhere, to a digest of the
    net's pads; None for a net without pads or with one that has no uuid of its own."""

    of_item: dict[str, str]
    pads: dict[str, str | None]
    owner: dict[str, str]  # uuid to the uuid of the footprint it is in, or is
    places: dict[str, tuple[float, float, float, str]]  # footprint uuid to its raw (at x y angle) and side
    rects: dict[str, tuple[float, ...]]  # uuid of a footprint's rectangle to its raw (start) and (end)


_NO_NAMES = _Names({}, {}, {}, {}, {})  # nothing is matched by it


def _footprints(root: Any, unique: set[str]) -> tuple[dict[str, str], dict[str, tuple[float, float, float, str]], dict[str, tuple[float, ...]]]:
    """``owner``, ``places`` and ``rects`` of ``_Names``. A footprint whose uuid, place or side cannot be told has none of them."""
    owner, places, rects = {}, {}, {}
    for footprint in (c for c in root.children if not c.is_atom and c.name == "footprint"):
        try:
            uid = _ids(footprint)
            layer = raw_geometry.child(footprint, "layer")
            side = {"F.Cu": "front", "B.Cu": "back"}.get(str(layer.values[0]))
            if len(uid) != 1 or uid[0] not in unique or side is None:
                continue
            places[uid[0]] = (*raw_geometry.at_of(footprint, "footprint"), side)
        except Exception:  # noqa: BLE001 - nothing of it is matched by a move
            continue
        owner.update({i: uid[0] for node in footprint.iter_all() if not node.is_atom for i in _ids(node) if i in unique})
        for node in footprint.children:
            if not node.is_atom and node.name == "fp_rect" and len(ids := _ids(node)) == 1:
                ends = [raw_geometry.child(node, end) for end in ("start", "end")]
                if all(end is not None and len(end.values) == 2 for end in ends):
                    rects[ids[0]] = tuple(float(v) for end in ends for v in end.values)
    return owner, places, rects


def _ids(node: Any) -> list[str]:
    return [_as_one(str(c.values[0])) for c in node.children if not c.is_atom and c.name in ("uuid", "tstamp") and c.values]


def _names(root: Any) -> _Names:
    try:
        table = raw_geometry.net_table(root)
        nets = {_as_one(u): "" for u in drc_compare._uuids(root)[0]}
        owner, places, rects = _footprints(root, set(nets))
        pads: dict[str, list[str | None]] = {}
        for node in root.iter_all():
            if not node.is_atom and node.name == "net":  # of an item or of the net table: the name is in use
                pads.setdefault(raw_geometry.net_node_name(node, table), [])
            net = None if node.is_atom else raw_geometry.child(node, "net")
            if net is None:
                continue
            name = raw_geometry.net_node_name(net, table)
            ids = _ids(node)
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
                         for name, ids in pads.items()}, owner, places, rects)


def _stored(entry: Any, names: _Names) -> dict:
    """What the comparison reads of a finding, and nothing else; unreadable items stay unreadable. An item the board file knows by a
    uuid of its own also has that uuid and its net as the file names it, and the footprint it belongs to."""
    items = entry.get("items")
    readable = isinstance(items, list) and all(isinstance(i, dict) for i in items)
    return {**{k: entry.get(k) for k in ("type", "severity", "description")},
            "items": [{**{k: i.get(k) for k in ("description", "pos")}, **_object(i, names)} for i in items] if readable else None}


def _object(item: dict, names: _Names) -> dict:
    uid = _as_one(str(item.get("uuid")))
    owner = {"owner": names.owner[uid]} if uid in names.owner else {}
    if uid in names.rects:
        owner["rect"] = names.rects[uid]
    return {"uuid": uid, "net": names.of_item[uid], **owner} if uid in names.of_item else {}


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


def _renamed(state: dict, told: list[dict], left: list[dict], new: Collection[int], cut: Collection[str], names: _Names) -> dict[int, dict]:
    """Per index among ``new`` the entry of ``left`` its warning is, for those whose warning is one of ``left`` (the pinned entries nothing matched) on a net that got another
    name: the same objects, places and words, and every net that is named differently is a renamed one (``_only_renamed``). Never one of
    two that read alike without the net names, at the pin or now, nor one of a kind whose list KiCad cut: the twin may be cut."""
    now = {e["index"]: _stored(e, names) for e in told}
    keys = {n: _without_nets(e) for n, e in now.items()}
    count_now, count_then = Counter(keys.values()), Counter(map(_without_nets, state["entries"]))
    free = {_without_nets(e): e for e in left}
    pads_then, matched = state.get("nets") or {}, {}
    for n in new:
        key = keys[n]
        if key is None or key not in free or count_now[key] != 1 or count_then[key] != 1 or key[0] in {*cut, *state["cut"]}:
            continue
        net_then, net_now = ({i["uuid"]: i["net"] for i in e["items"]} for e in (free[key], now[n]))
        if all(net == net_now[uid] or _only_renamed(net, net_now[uid], pads_then, names.pads) for uid, net in net_then.items()):
            matched[n] = free[key]
    return matched


def _same_objects(entry: dict) -> tuple | None:
    """A ``_stored`` warning by its objects, wherever they are: type, own words without the measured distance, and per item the uuid
    and its words without the side. None when one of them cannot be told."""
    if entry.get("severity") != "warning" or drc_compare._key("violations", entry) is None:
        return None
    if not all(isinstance(item.get("uuid"), str) for item in entry["items"]):
        return None
    measured = drc_compare._measured(entry["description"])
    items = sorted((item["uuid"], _as_polygon(_SIDED.sub("?.", item["description"]))) for item in entry["items"])
    return (entry["type"], measured[0] if measured else entry["description"], tuple(items))


def _as_polygon(words: str) -> str:
    """KiCad calls a footprint's rectangle a polygon while it stands off the 90 degree grid (measured, kicad-cli 10.0.9)."""
    return re.sub(r"^Rectangle ", "Polygon ", words)


def _other_side(words: str) -> str:
    return _SIDED.sub(lambda m: "B." if m[0] == "F." else "F.", words)


def _at(item: dict) -> Point:
    return float(item["pos"]["x"]), float(item["pos"]["y"])


def _near(a: Point, b: Point) -> bool:
    return abs(a[0] - b[0]) <= _SAME_PLACE_MM and abs(a[1] - b[1]) <= _SAME_PLACE_MM


def _corners(rect: Collection[float], mirrored: bool = False) -> list[Point]:
    x1, y1, x2, y2 = rect
    return [(x, -y if mirrored else y) for x in (x1, x2) for y in (y1, y2)]


def _same_corners(then: Collection[float], now: Collection[float], flipped: bool) -> bool:
    before, after = _corners(then, flipped), _corners(now)
    return all(any(_near(a, b) for b in after) for a in before) and all(any(_near(a, b) for a in before) for b in after)


def _carried(then: dict[str, dict], now: dict[str, dict], places_then: dict, places_now: dict) -> bool:
    """Whether all items (per uuid, at the pin and now) are of one footprint that moved, turned or changed its side, and each stands
    where that puts it, with the words it had (the layers of the other side after a change of side)."""
    owners = {item.get("owner") for item in [*then.values(), *now.values()]}
    owner = owners.pop() if len(owners) == 1 else None
    if owner is None or owner not in places_then or owner not in places_now:
        return False
    (x, y, angle, side), (to_x, to_y, to_angle, to_side) = places_then[owner], places_now[owner]
    flipped = side != to_side
    if not flipped and _near((x, y), (to_x, to_y)) and (to_angle - angle) % 360 == 0:
        return False
    for uid, item in then.items():
        words = _other_side(item["description"]) if flipped else item["description"]
        px, py = _at(item)
        lx, ly = raw_geometry.place((0.0, 0.0), -angle, (px - x, py - y))  # in the footprint's own frame
        stands = raw_geometry.place((to_x, to_y), to_angle, (lx, -ly if flipped else ly))  # KiCad's flip mirrors its y
        where = _at(now[uid])
        if "rect" in item or "rect" in now[uid]:
            # off the grid KiCad reports a corner of its own choice for a rectangle: any corner of the same rectangle stands for it
            if "rect" not in item or "rect" not in now[uid] or not _same_corners(item["rect"], now[uid]["rect"], flipped):
                return False
            own = raw_geometry.place((0.0, 0.0), -to_angle, (where[0] - to_x, where[1] - to_y))
            if not any(_near((lx, ly), c) for c in _corners(item["rect"])) or not any(_near(own, c) for c in _corners(now[uid]["rect"])):
                return False
            stands = where
        found = now[uid]["description"]
        if angle % 90 or to_angle % 90:
            words, found = _as_polygon(words), _as_polygon(found)
        if found != words or not _near(stands, where):
            return False
    return True


def _moved_words(then: dict, now: dict) -> str:
    before, after = (drc_compare._ACTUAL.findall(e["description"]) for e in (then, now))
    if len(before) == 1 and len(after) == 1:
        return f"same objects as a pinned warning, moved; distance {before[0][1]} before, {after[0][1]} now"
    return "same objects, moved"


def _moved(state: dict, told: list[dict], left: list[dict], new: Collection[int], cut: Collection[str], names: _Names) -> tuple[set[int], dict[int, str]]:
    """``(known, words)`` for the warnings among ``new`` that name the objects of one of ``left``. Known: a kind of ``_PAIR_KINDS``
    with two items or more, ``_carried``, and the same own words, a printed distance included. Otherwise, when an item is somewhere else, the words for the entry, which stays new. Never
    one of two that read alike by their objects, at the pin or now, nor one of a kind whose list KiCad cut."""
    now = {e["index"]: _stored(e, names) for e in told}
    keys = {n: _same_objects(e) for n, e in now.items()}
    count_now, count_then = Counter(keys.values()), Counter(map(_same_objects, state["entries"]))
    free = {_same_objects(e): e for e in left}
    known, words = set(), {}
    for n in new:
        key = keys[n]
        if key is None or key not in free or count_now[key] != 1 or count_then[key] != 1 or key[0] in {*cut, *state["cut"]}:
            continue
        then = free[key]
        items_then, items_now = ({i["uuid"]: i for i in e["items"]} for e in (then, now[n]))
        if len(items_then) != len(then["items"]):
            continue
        pair = then["type"] in _PAIR_KINDS and len(items_then) >= 2
        if pair and then["description"] == now[n]["description"] and _carried(items_then, items_now, state["footprints"], names.places):
            known.add(n)
        elif any(not _near(_at(item), _at(items_now[uid])) for uid, item in items_then.items()):
            words[n] = _moved_words(then, now[n])
    return known, words


def pinned(warnings: list[dict], cut: Collection[str], load: Callable[[], Any], run: dict) -> dict:
    """The state for the baseline file. ``cut``: the kinds whose list KiCad cut; ``load`` gives the parsed board; ``run``: what
    decides which warnings a run can show (``parity``: ``proven``, ``unproven`` or ``no_schematic``; ``kicad_version``)."""
    root = load() if warnings else None
    told = drc_compare.told_apart(warnings, root) if warnings else []
    names = _names(root) if warnings else _NO_NAMES
    entries = [_stored(e, names) for e in told]
    owners = {i["owner"] for e in entries for i in e["items"] or [] if "owner" in i}
    state = {"status": "complete", "count": len(told), "cut": sorted(cut), "on_shared_uuid": sum(map(_on_shared_uuid, told)), "run": run,
             "entries": entries, "nets": names.pads, "footprints": {uid: names.places[uid] for uid in sorted(owners)}}
    return {**state, "digest": _digest(state)}


def not_read(why: str) -> dict:
    return {"status": "not_read", "reason": why}


def without_entries(state: dict) -> dict:
    """For the answer of ``pin_rule_baseline``: the count, not the list."""
    return {k: v for k, v in state.items() if k not in ("entries", "nets", "footprints", "digest")}


def not_compared(why: str) -> dict:
    return {"status": "not_compared", "new": None, "known": None, "matched_by_renamed_net": None, "matched_by_moved_item": None, "reasons": [why],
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
    renamed, carried, said = {}, set(), {}
    if new:
        names, left = _names(root), compared["resolved"]
        renamed = _renamed(state, told, left, [n for n, why in new.items() if why is None], cut, names)
        if "footprints" in state:
            left = [e for e in left if not any(e is taken for taken in renamed.values())]
            carried, said = _moved(state, told, left, [n for n, why in new.items() if why is None and n not in renamed], cut, names)
    new = {n: why for n, why in new.items() if n not in renamed and n not in carried}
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
    new.update(said)  # after the count of those that cannot be told: these can
    return new, {"status": "partly_compared" if reasons else "compared", "new": len(new), "known": len(warnings) - len(new),
                 "matched_by_renamed_net": len(renamed), "matched_by_moved_item": len(carried), "reasons": reasons,
                 "statement": _statement(len(new), len(warnings), reasons) + _said_renamed(len(renamed)) + _said_moved(len(carried)) + _said_still_new(len(said))
                              + (_PIN_AGAIN if new and "footprints" not in state else "")}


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


_PIN_AGAIN = (" The pin holds no footprint places (an earlier version made it), so a warning on a footprint that was moved counts as new; "
              "the board has to be pinned again.")


def _said_moved(count: int) -> str:
    return (f" {count} of the known ones are silkscreen warnings that moved with their footprint: the same items of one footprint, each where its move, turn or change of side puts it."
            if count else "")


def _said_still_new(count: int) -> str:
    return f" {count} of the new ones name the same objects as a pinned warning, moved (new_because)." if count else ""


def _statement(new: int, total: int, reasons: list[str]) -> str:
    if not reasons:
        return f"{new} of {total} warning(s) are new since the pin." if total else "KiCad reports no warnings."
    return (f"{new} of {total} warning(s) are not among those of the pin, but the comparison is incomplete, so a listed one may be old "
            f"and a new one may be missing: {'; '.join(reasons)}.")
