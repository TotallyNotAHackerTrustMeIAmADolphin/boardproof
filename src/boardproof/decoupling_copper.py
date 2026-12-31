"""What moving parts or adding tracks does to the copper of a board (issues 726, 894). Read-only, not a gate.

``report`` compares the board as it is with the tree after the change (moved, flipped or added footprints, new tracks
and vias):

- ``copper_hits``: per moved footprint or new track, the tracks, arcs, vias, pads and holes of other nets that its
  copper touches or comes nearer than the required clearance (``changed_copper``'s shapes and rule resolution; a pair a
  rule may change is listed too, never read as clear). A finding the board had before, no nearer now, is left out;
- ``lost_connections``: the tracks, arcs, vias and pads of a pad's own net that touch it at the old place and are not
  proven to touch it at the new one;
- ``zone_refill``: the zones on a moved pad's layer whose outline (or stored fill) reaches its old or new place within
  the required, the zone's own or its thermal clearance: their stored fill may be out of date. A fill never leaves its
  outline, so a zone that reaches the place only after a refill is named too;
- ``copper_check``: ``complete``, ``incomplete`` (with reasons: something was not checked) or ``not_checked``.

``lost_connections`` and ``zone_refill`` are None when the copper could not be read: unknown, never "none".

``of_change`` is the same as answer fields for a tool; ``damaged`` says whether the answer's status must be
``INCOMPLETE``, the one word of every such tool. Only a complete check that found nothing keeps the tool's own word.
Rows name an item under ``id``, not ``uuid``: ``check_changed_copper`` takes every ``uuid`` of a confirm result as a
changed item.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from boardproof import changed_copper, raw_geometry

_TOUCH = 1e-6  # mm
INCOMPLETE = "incomplete"  # the status of a change that breaks copper, or whose copper was not fully checked
ROW_CAP = 50  # rows of copper_hits and of lost_connections in an answer without detail=true
SKIPPED = "skipped: check_copper=false"
_COPPER = ("track", "arc", "via")


def routed_copper(root: Any) -> dict[str, int]:
    names = [c.name for c in root.children if not c.is_atom]
    return {"track_segments": names.count("segment") + names.count("arc"), "vias": names.count("via")}


def _reference(item: Any) -> str:
    return raw_geometry.reference_of(item.parent) if item.parent is not None else ""


def _pads(items: dict[str, Any], references: set[str]) -> dict[str, Any]:
    return {key: item for key, item in items.items() if item.kind == "pad" and _reference(item) in references}


def _distance(a: Any, b: Any) -> tuple[float, str] | None:
    """The smallest distance of two items' copper on a layer they share, with that layer."""
    found = [(core.distance(other) - r - rb, layer) for layer, core, r in a.shapes for on, other, rb in b.shapes if on == layer]
    return min(found) if found else None


def _sure_contact(pad: Any, other: Any) -> bool:
    """Whether the two surely touch: a shape that is only a box round its copper, or an arc within its chord error,
    proves nothing."""
    margin = -changed_copper._ARC_TOL if pad.arc or other.arc else _TOUCH
    return any(on == layer and layer not in pad.boxed and layer not in other.boxed and core.distance(shape) - r - rb <= margin
               for layer, core, r in pad.shapes for on, shape, rb in other.shapes)


def _row(item: Any) -> dict:
    row = {"kind": item.kind, "net": item.net, "id": item.uuid}
    if item.owner:
        row["owner"] = item.owner
    if item.at:
        row["at_mm"] = [round(v, 4) for v in item.at]
    return row


def _lost(before: dict[str, Any], after: dict[str, Any], moved: set[str], key_name: str) -> list[dict]:
    by_net: dict[str, list[str]] = {}
    for key, item in before.items():
        if item.kind != "zone" and item.net:
            by_net.setdefault(item.net, []).append(key)
    rows = []
    for key, pad in _pads(before, moved).items():
        lost = []
        for other_key in by_net.get(pad.net, []):
            other = before[other_key]
            if other_key == key or (other.kind == "pad" and other.parent is pad.parent):
                continue
            found = _distance(pad, other)
            reach = changed_copper._ARC_TOL if other.arc else _TOUCH
            if found and found[0] <= reach and not _sure_contact(after[key], after[other_key]):
                lost.append(_row(other))
        if lost:
            rows.append({key_name: _reference(pad), "pad": pad.owner, "net": pad.net, "items": lost})
    return rows


def _ring(pts: Any) -> list[tuple[float, float]]:
    ring: list[tuple[float, float]] = []
    for node in [c for c in pts.children if not c.is_atom]:
        points = {c.name: (raw_geometry.num(c.values[0], "zone x"), raw_geometry.num(c.values[1], "zone y"))
                  for c in ([node] if node.name == "xy" else [c for c in node.children if not c.is_atom])}
        if node.name == "xy":
            ring.append(points["xy"])
        elif node.name == "arc":
            ring += changed_copper._arc_points(points["start"], points["mid"], points["end"])
        else:
            raise raw_geometry.RawGeometryError(f"a zone outline holds ({node.name})")
    return ring


def _zone_area(zone: Any, layers: list[str]) -> tuple[Any, float]:
    """The zone's outline and stored fill as shapes per copper layer, and the clearance its own settings ask for."""
    from shapely import make_valid
    from shapely.geometry import Polygon

    node = zone.node
    stated = [str(v) for tag in ("layer", "layers") for found in [raw_geometry.child(node, tag)] if found is not None
              for v in found.values]
    rings = [_ring(raw_geometry.child(c, "pts")) for c in node.children if not c.is_atom and c.name == "polygon"]
    if not rings or any(len(ring) < 3 for ring in rings):
        raise raw_geometry.RawGeometryError(f"zone {zone.uuid or '(no uuid)'} has no readable outline")
    shapes = [(layer, make_valid(Polygon(ring)), 0.0) for layer in raw_geometry.zone_copper_layers(stated, layers)
              for ring in rings] + zone.shapes
    own = 0.0
    pads, fill = raw_geometry.child(node, "connect_pads"), raw_geometry.child(node, "fill")
    for parent, name in ((pads, "clearance"), (fill, "thermal_gap")):
        value = None if parent is None else raw_geometry.child(parent, name)
        if value is not None:
            own = max(own, raw_geometry.num(value.values[0], f"zone {name}"))
    return shapes, own


def _selected(items: dict[str, Any], moved: set[str], new: list[str]) -> list[str]:
    """The changed items of one tree: the pads of the moved footprints and the new tracks and vias."""
    return [*_pads(items, moved), *(key for key in new if key in items)]


def _zones(before: dict[str, Any], after: dict[str, Any], keys: list[str], moved: set[str], reach: float, layers: list[str],
           key_name: str) -> list[dict]:
    rows = []
    for zone_key, zone in after.items():
        if zone.kind != "zone":
            continue
        if zone.parent is not None and (ref := _reference(zone)) in moved:  # it went along: its stored fill is not proven
            rows.append({"id": zone.uuid, "net": zone.net, "name": "", f"{key_name}s": [ref]})
            continue
        if zone_key not in before:
            continue
        zone = before[zone_key]
        shapes, own = _zone_area(zone, layers)
        area = SimpleNamespace(shapes=shapes)
        limit = max(reach, own + 0.01)
        touched = sorted({_reference(after[k]) or after[k].uuid for k in keys
                          for item in (before.get(k), after[k]) if item is not None
                          if after[k].net != zone.net or after[k].kind == "pad"
                          for found in [_distance(item, area)] if found and found[0] <= limit})
        if touched:
            name = raw_geometry.child(zone.node, "name")
            rows.append({"id": zone.uuid, "net": zone.net, "name": str(name.values[0]) if name is not None and name.values else "",
                         f"{key_name}s": touched})
    return rows


def _places(items: dict[str, Any], root: Any) -> dict[str, str]:
    """``{place: key}``. An item's place is what it is in the file (the n-th pad of the n-th footprint, the n-th track or
    via, the n-th zone), never a uuid or reference: copied footprints share both (issue 894). The changes made here keep
    the order and append what is new, which ``report`` checks item by item."""
    places: dict[int, str] = {}
    footprints = tracks = zones = 0
    for node in root.children:
        if node.is_atom:
            continue
        if node.name == "footprint":
            inner: Counter = Counter()
            for child in node.children:
                if not child.is_atom and child.name in ("pad", "zone"):
                    places[id(child)] = f"{child.name} {footprints}.{inner[child.name]}"
                    inner[child.name] += 1
            footprints += 1
        elif node.name in ("segment", "arc", "via"):
            places[id(node)] = f"track {tracks}"
            tracks += 1
        elif node.name == "zone":
            places[id(node)] = f"zone {zones}"
            zones += 1
    return {places[id(item.node)]: key for key, item in items.items()}


def _footprint(place: str) -> str:
    """The footprint of a pad's place."""
    return place.split(".")[0]


def _read(root: Any) -> dict[str, Any]:
    items = changed_copper._read_items(root, [])[0]
    return {place: items[key] for place, key in _places(items, root).items()}


def _check(src: Path, root: Any, moved: set[str], new: list[str], uuids: dict[str, str]) -> dict:
    """``changed_copper``'s check of the changed items, whose rows name every item by its place; ``uuids`` gets the uuid
    of each place."""
    def select(items: dict[str, Any], _named: Any) -> list[str]:
        places = _places(items, root)
        for place, key in places.items():
            uuids[place], items[key].uuid = items[key].uuid, place
        return [places[place] for place in _selected({p: items[k] for p, k in places.items()}, moved, new)]

    return changed_copper.check_items(src, root, select)


def _pairs(found: dict, selected: set[str]) -> dict[frozenset, list[tuple[dict, bool]]]:
    """``changed_copper``'s rows that concern a changed item, per pair of items (places): ``(row, rule_dependent)``."""
    pairs: dict[frozenset, list[tuple[dict, bool]]] = {}
    for rule_dependent, rows in ((False, found["violations"]), (True, found["rule_dependent"])):
        for row in rows:
            a, b = row["changed"], row["other"]
            if "zone" in (a["kind"], b["kind"]) or not {a["uuid"], b["uuid"]} & selected:
                continue
            if a["kind"] == b["kind"] == "pad" and _footprint(a["uuid"]) == _footprint(b["uuid"]):
                continue  # two pads of one footprint: no matter of the place
            pairs.setdefault(frozenset((a["uuid"], b["uuid"])), []).append((row, rule_dependent))
    return pairs


def _covered(row: dict, dependent: bool, old: list[tuple[dict, bool]]) -> bool:
    """Whether the pair had this finding before, at least as bad."""
    return any(o["layer"] == row["layer"] and ("hole_of" in o) == ("hole_of" in row)
               and o["distance_mm"] <= row["distance_mm"] + _TOUCH and (dependent or not old_dependent)
               for o, old_dependent in old)


def _finding(a: dict, b: dict, rows: list[tuple[dict, bool]]) -> str:
    """The one kind of a pair's record; counts and words come from it alone. A track or via without a net takes in KiCad
    the net of what it touches, and a box round a pad's copper can touch where the copper does not: neither is judged."""
    touching = [dependent for row, dependent in rows if "hole_of" not in row and row["distance_mm"] <= 0]
    if not touching:
        return "clearance_fault"
    if any(side["kind"] in _COPPER and not side["net"] for side in (a, b)) or all(touching):
        return "not_judged"
    return "short"


def _record(mine: dict, other: dict, rows: list[tuple[dict, bool]]) -> dict:
    """One pair as it is listed under ``mine``; ``id`` is the other item's place."""
    nearest, _dependent = min(rows, key=lambda found: found[0]["distance_mm"])
    record = {**({"pad": mine["owner"]} if mine["kind"] == "pad" else {}), "finding": _finding(mine, other, rows),
              "layers": sorted({row["layer"] for row, _ in rows}), "kind": other["kind"], "net": other["net"],
              "id": other["uuid"], "distance_mm": nearest["distance_mm"], "required_mm": nearest["required_mm"],
              "touches": any("hole_of" not in row and row["distance_mm"] <= 0 for row, _ in rows),
              "touches_hole": any("hole_of" in row and row["distance_mm"] <= 0 for row, _ in rows)}
    if other["owner"]:
        record["owner"] = other["owner"]
    if any("hole_of" in row for row, _ in rows):
        record["hole_clearance"] = True
    if all(dependent for _, dependent in rows):
        record |= {"rule_dependent": True, "reason": nearest.get("reason")}
    return record


def _new_hits(src: Path, root_before: Any, found: dict, moved: set[str], selected: set[str],
              uuids: dict[str, str]) -> tuple[dict[str, list[dict]], dict[str, int]]:
    """The records of the pairs with a finding the board did not have before, listed under each changed part or new item
    of the pair, and their counts, each pair once."""
    pairs = _pairs(found, selected)
    if pairs:  # only then is the board as it was measured too; if that fails, every pair stays
        old = _check(src, root_before, moved, [], {})
        if "summary" in old:
            prior = _pairs(old, selected)
            pairs = {pair: rows for pair, rows in pairs.items()
                     if not all(_covered(row, dependent, prior.get(pair, [])) for row, dependent in rows)}
    hits: dict[str, list[dict]] = {}
    counts = Counter()
    for rows in pairs.values():
        a, b = rows[0][0]["changed"], rows[0][0]["other"]
        for mine, other in ((a, b), (b, a)):
            if mine["uuid"] not in selected:
                continue
            record = _record(mine, other, rows)
            name = (mine["owner"] or "").rsplit(" pad ", 1)[0] if mine["kind"] == "pad" else uuids[mine["uuid"]]
            hits.setdefault(name, []).append(record | {"id": uuids[record["id"]]})
        counts[record["finding"]] += 1
        counts["also_touching_a_hole"] += record["touches"] and record["touches_hole"]
    return hits, {"shorts": counts["short"], "clearance_faults": counts["clearance_fault"],
                  "not_judged": counts["not_judged"], "also_touching_a_hole": counts["also_touching_a_hole"]}


def _unread(reason: str) -> dict:
    return {"copper_check": {"status": "not_checked", "reasons": [reason]},
            "copper_hits": None, "lost_connections": None, "zone_refill": None}


def _said(item: Any) -> tuple:
    """What the file says of an item, which a change of place leaves alone."""
    return item.kind, "" if item.uuid.startswith("no-uuid-") else item.uuid, item.owner, item.net


def report(src: Path, root_before: Any, root_after: Any, moved: set[str], key_name: str = "capacitor") -> dict:
    """See the module docstring. ``src`` gives the project and the custom rules; both trees are only read. ``moved``
    holds the references of the moved, flipped and added footprints; new tracks and vias are found by comparing."""
    try:
        before, after = _read(root_before), _read(root_after)
        if any(place not in after or _said(item) != _said(after[place]) for place, item in before.items()):
            raise raw_geometry.RawGeometryError("items of the board before the change cannot be matched after it")
        new = [place for place, item in after.items() if place not in before and item.kind in _COPPER]
        keys = _selected(after, moved, new)
        on_board = {raw_geometry.reference_of(c) for c in root_after.children if not c.is_atom and c.name == "footprint"}
        if moved - on_board or not (moved or new):  # nothing to measure is no clean result
            raise raw_geometry.RawGeometryError(f"what changed was not found on the board ({sorted(moved - on_board)})")
        uuids: dict[str, str] = {}
        found = _check(src, root_after, moved, new, uuids)
        lost = _lost(before, after, moved, key_name)
        try:
            clearances = changed_copper.PairClearances(src, [])
            reach = clearances.reach(before.values()) + 0.01
        except changed_copper.ProjectNotApplied:  # the check says why the rules are not read
            reach = 1.0
        zones = _zones(before, after, keys, moved, reach, raw_geometry.copper_stack(root_before), key_name)
        out: dict = {"lost_connections": lost, "zone_refill": zones}
        if "summary" not in found:  # no pair was measured
            out["copper_check"] = {"status": "not_checked", "reasons": found.get("incomplete_reasons") or [found.get("reason")]}
            out["copper_hits"] = None
        else:
            out["copper_check"] = {"status": found["status"], "reasons": found["incomplete_reasons"]}
            out["copper_hits"], out["copper_counts"] = _new_hits(src, root_before, found, moved, set(keys), uuids)
    except Exception as exc:  # noqa: BLE001 - unread copper is no check at all
        return _unread(f"could not read the copper: {exc}")
    return out


def damaged(out: dict) -> bool:
    """Whether the change of these fields may not be read as all is well: a new finding, or not fully checked."""
    return (out["copper_check"]["status"] != "complete" or bool(out["copper_hits"]) or bool(out["lost_connections"])
            or bool(out["zone_refill"]))


def _summary(out: dict, key_name: str) -> str:
    check, hits, lost = out["copper_check"], out["copper_hits"], out["lost_connections"]
    text = []
    if check["status"] != "complete":
        why = "; ".join(str(r) for r in check["reasons"][:3])
        text.append(f"Copper was NOT checked: {why}." if check["status"] == "not_checked" else
                    f"The copper check is incomplete: {why}.")
    if hits:
        counts = out["copper_counts"]
        text.append(f"New or worse: {counts['shorts']} short(s), {counts['clearance_faults']} clearance fault(s) and "
                    f"{counts['not_judged']} contact(s) not judged at {', '.join(sorted(hits))} (copper_hits).")
        if counts["not_judged"]:
            text.append("Not judged means that copper may touch and it was not decided whether that is a short: for example a "
                        "track or via without a net (KiCad gives it the net it touches), a pad measured by a box round its "
                        "copper, or a value that was not resolved (see rule_dependent and reason).")
        if counts["also_touching_a_hole"]:
            text.append(f"{counts['also_touching_a_hole']} of these pairs also touch a hole (touches_hole).")
    if lost:
        text.append(f"Connections are lost at {', '.join(sorted({r[key_name] for r in lost}))} (lost_connections).")
    elif lost is None:
        text.append("Which connections are lost is unknown.")
    if out["zone_refill"]:
        text.append(f"{len(out['zone_refill'])} zone(s) need a refill; a connection through a fill is not judged (zone_refill).")
    return " ".join(text) or "No new short, clearance fault or lost connection was found."


def of_change(src: Path, root_before: Any, root_after: Any, moved: set[str], *, check: bool = True,
              detail: bool = False) -> dict:
    """The answer fields of a tool for its own change: ``report`` under the key ``reference``, with ``copper_summary``.
    ``root_after`` None: the changed board could not be read. ``check`` False: the caller asked to skip it."""
    if not check:
        out = _unread(SKIPPED)
    elif root_before is None or root_after is None:
        out = _unread("the board before and after the change could not both be read")
    elif not moved and routed_copper(root_before) == routed_copper(root_after):  # no part moved, no copper added
        out = {"copper_check": {"status": "complete", "reasons": []}, "copper_hits": {}, "lost_connections": [], "zone_refill": []}
    else:
        out = report(src, root_before, root_after, moved, "reference")
    if check:
        out["copper_check"]["skip_with"] = "check_copper=false"
    out["copper_summary"] = _summary(out, "reference")
    total = {"copper_hits": sum(map(len, (out["copper_hits"] or {}).values())),
             "lost_connections": sum(len(r["items"]) for r in out["lost_connections"] or [])}
    if not detail and max(total.values()) > ROW_CAP:
        hits, left = {}, ROW_CAP
        for name, rows in (out["copper_hits"] or {}).items():
            if left > 0:
                hits[name], left = rows[:left], left - len(rows[:left])
        lost, left = [], ROW_CAP
        for row in out["lost_connections"] or []:
            if left > 0:
                lost.append({**row, "items": row["items"][:left]})
                left -= len(lost[-1]["items"])
        out |= {"copper_hits": None if out["copper_hits"] is None else hits,
                "lost_connections": None if out["lost_connections"] is None else lost,
                "copper_rows_cut": {**total, "shown": ROW_CAP, "note": "detail=true lists every row"}}
    return out
