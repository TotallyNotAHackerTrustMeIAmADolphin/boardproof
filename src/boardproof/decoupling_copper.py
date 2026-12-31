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


def _hits(found: dict, moved: set[str], new: set[str], shared: set[str]) -> dict[str, list[dict]]:
    """``changed_copper``'s rows per moved reference or new item; each hit holds its own item's id under ``_mine``."""
    hits: dict[str, list[dict]] = {}
    for rule_dependent, rows in ((False, found["violations"]), (True, found["rule_dependent"])):
        for row in rows:
            for mine, other in ((row["changed"], row["other"]), (row["other"], row["changed"])):
                ref = (mine["owner"] or "").rsplit(" pad ", 1)[0]
                pad = mine["kind"] == "pad" and ref in moved
                if not (pad or mine["uuid"] in new) or other["kind"] == "zone":
                    continue
                if pad and ref not in shared and other["kind"] == "pad" and (other["owner"] or "").rsplit(" pad ", 1)[0] == ref:
                    continue  # two pads of one footprint: no matter of the place
                hit = {"_mine": mine["uuid"], **({"pad": mine["owner"]} if pad else {}), "layer": row["layer"],
                       "kind": other["kind"], "net": other["net"], "id": other["uuid"], "distance_mm": row["distance_mm"],
                       "required_mm": row["required_mm"],
                       "touches": row["distance_mm"] is not None and row["distance_mm"] <= 0}
                if other["owner"]:
                    hit["owner"] = other["owner"]
                if "hole_of" in row:
                    hit["hole_clearance"] = True
                if rule_dependent:
                    hit |= {"rule_dependent": True, "reason": row.get("reason")}
                hits.setdefault(ref if pad else mine["uuid"], []).append(hit)
    return hits


def _was_there(hit: dict, old: list[dict]) -> bool:
    """Whether the board had this finding before, at least as bad."""
    return any(all(o.get(k) == hit.get(k) for k in ("_mine", "id", "layer", "hole_clearance"))
               and o["distance_mm"] <= hit["distance_mm"] + _TOUCH
               and (hit.get("rule_dependent") or not o.get("rule_dependent"))
               for o in old if o["distance_mm"] is not None and hit["distance_mm"] is not None)


def _new_hits(src: Path, root_before: Any, found: dict, moved: set[str], new: set[str], shared: set[str]) -> dict[str, list[dict]]:
    hits = _hits(found, moved, new, shared)
    if hits:  # only then is the board as it was measured too; if that fails, every hit stays
        old = changed_copper.check_items(src, root_before, lambda items, _named: list(_pads(items, moved)))
        if "summary" in old:
            prior = [h for rows in _hits(old, moved, set(), shared).values() for h in rows]
            hits = {name: kept for name, rows in hits.items() if (kept := [h for h in rows if not _was_there(h, prior)])}
    return {name: [{k: v for k, v in h.items() if k != "_mine"} for h in rows] for name, rows in hits.items()}


def _unread(reason: str) -> dict:
    return {"copper_check": {"status": "not_checked", "reasons": [reason]},
            "copper_hits": None, "lost_connections": None, "zone_refill": None}


def _identity(items: dict[str, Any]) -> dict[tuple, str]:
    """``{identity: key}``, to find an item again in another tree: the keys of ``_read_items`` change when a footprint
    is added (an item without a uuid is numbered by its place, and a uuid that is now shared gets a number too)."""
    found: dict[tuple, str] = {}
    seen: Counter = Counter()
    for key, item in items.items():
        same = (item.kind, "" if item.uuid.startswith("no-uuid-") else item.uuid, _reference(item), item.owner)
        found[(*same, seen[same])] = key
        seen[same] += 1
    return found


def report(src: Path, root_before: Any, root_after: Any, moved: set[str], key_name: str = "capacitor") -> dict:
    """See the module docstring. ``src`` gives the project and the custom rules; both trees are only read. ``moved``
    holds the references of the moved, flipped and added footprints; new tracks and vias are found by comparing."""
    try:
        read_before = changed_copper._read_items(root_before, [])[0]
        after = changed_copper._read_items(root_after, [])[0]
        was, now = _identity(read_before), _identity(after)
        before = {now[who]: read_before[key] for who, key in was.items() if who in now}  # under the keys of ``after``
        if len(before) != len(read_before):
            raise raw_geometry.RawGeometryError("items of the board before the change cannot be matched after it")
        new = [k for k, item in after.items() if k not in before and item.kind in _COPPER]
        keys = _selected(after, moved, new)
        on_board = Counter(raw_geometry.reference_of(c) for c in root_after.children if not c.is_atom and c.name == "footprint")
        if moved - set(on_board) or not (moved or new):  # nothing to measure is no clean result
            raise raw_geometry.RawGeometryError(f"what changed was not found on the board ({sorted(moved - set(on_board))})")
        found = changed_copper.check_items(src, root_after, lambda items, _named: _selected(items, moved, new))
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
            out["copper_hits"] = _new_hits(src, root_before, found, moved, {after[k].uuid for k in new},
                                            {ref for ref, count in on_board.items() if count > 1})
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
        rows = [h for found in hits.values() for h in found]
        shorts = sum(h["touches"] for h in rows)
        text.append(f"New: {shorts} short(s) and {len(rows) - shorts} clearance fault(s) at {', '.join(sorted(hits))} (copper_hits).")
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
