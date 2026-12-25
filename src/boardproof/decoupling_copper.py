"""What moving decoupling capacitors does to the copper of a board (issue 726). Read-only, not a gate.

``report`` compares the board as it is with the same tree holding the proposed poses:

- ``copper_hits``: per moved capacitor, the tracks, arcs, vias, pads and holes of other nets that a pad at the new
  place touches or comes nearer than the required clearance (``changed_copper``'s shapes and rule resolution; a pair a
  rule may change is listed too, never read as clear);
- ``lost_connections``: the tracks, arcs, vias and pads of a pad's own net that touch it at the old place and are not
  proven to touch it at the new one;
- ``zone_refill``: the zones on a moved pad's layer whose outline (or stored fill) reaches its old or new place within
  the required, the zone's own or its thermal clearance: their stored fill may be out of date. A fill never leaves its
  outline, so a zone that reaches the place only after a refill is named too;
- ``copper_check``: ``complete``, ``incomplete`` (with reasons: something was not checked) or ``not_checked``.

``lost_connections`` and ``zone_refill`` are None when the copper could not be read: unknown, never "none".
Rows name an item under ``id``, not ``uuid``: ``check_changed_copper`` takes every ``uuid`` of a confirm result as a
changed item.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from boardproof import changed_copper, raw_geometry

_TOUCH = 1e-6  # mm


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


def _lost(before: dict[str, Any], after: dict[str, Any], moved: set[str]) -> list[dict]:
    by_net: dict[str, list[str]] = {}
    for key, item in before.items():
        if item.kind != "zone" and item.net:
            by_net.setdefault(item.net, []).append(key)
    rows = []
    for key, pad in _pads(before, moved).items():
        lost = []
        for other_key in by_net.get(pad.net, []):
            other = before[other_key]
            if other_key == key or (other.kind == "pad" and _reference(other) == _reference(pad)):
                continue
            found = _distance(pad, other)
            reach = changed_copper._ARC_TOL if other.arc else _TOUCH
            if found and found[0] <= reach and not _sure_contact(after[key], after[other_key]):
                lost.append(_row(other))
        if lost:
            rows.append({"capacitor": _reference(pad), "pad": pad.owner, "net": pad.net, "items": lost})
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


def _zones(before: dict[str, Any], after: dict[str, Any], moved: set[str], reach: float, layers: list[str]) -> list[dict]:
    rows = []
    pads = _pads(before, moved)
    for zone in before.values():
        if zone.kind != "zone":
            continue
        shapes, own = _zone_area(zone, layers)
        area = SimpleNamespace(shapes=shapes)
        limit = max(reach, own + 0.01)
        touched = sorted({_reference(pad) for pad_key, pad in pads.items()
                          for found in (_distance(pad, area), _distance(after[pad_key], area)) if found and found[0] <= limit})
        if touched:
            name = raw_geometry.child(zone.node, "name")
            rows.append({"id": zone.uuid, "net": zone.net, "name": str(name.values[0]) if name is not None and name.values else "",
                         "capacitors": touched})
    return rows


def _hits(found: dict, moved: set[str]) -> dict[str, list[dict]]:
    hits: dict[str, list[dict]] = {}
    for rule_dependent, rows in ((False, found["violations"]), (True, found["rule_dependent"])):
        for row in rows:
            for mine, other in ((row["changed"], row["other"]), (row["other"], row["changed"])):
                ref = (mine["owner"] or "").rsplit(" pad ", 1)[0]
                if mine["kind"] != "pad" or ref not in moved or other["kind"] == "zone":
                    continue
                if other["kind"] == "pad" and (other["owner"] or "").rsplit(" pad ", 1)[0] == ref:
                    continue  # two pads of one footprint: no matter of the place
                hit = {"pad": mine["owner"], "layer": row["layer"], "kind": other["kind"], "net": other["net"],
                       "id": other["uuid"], "distance_mm": row["distance_mm"], "required_mm": row["required_mm"],
                       "touches": row["distance_mm"] <= 0}
                if other["owner"]:
                    hit["owner"] = other["owner"]
                if "hole_of" in row:
                    hit["hole_clearance"] = True
                if rule_dependent:
                    hit |= {"rule_dependent": True, "reason": row.get("reason")}
                hits.setdefault(ref, []).append(hit)
    return hits


def report(src: Path, root_before: Any, root_after: Any, moved: set[str]) -> dict:
    """See the module docstring. ``src`` gives the project and the custom rules; both trees are only read."""
    try:
        before = changed_copper._read_items(root_before, [])[0]
        after = changed_copper._read_items(root_after, [])[0]
        if set(before) != set(after):
            raise raw_geometry.RawGeometryError("the items of the two trees differ")
        found = changed_copper.check_items(src, root_after, lambda items, _named: list(_pads(items, moved)))
        lost = _lost(before, after, moved)
        try:
            clearances = changed_copper.PairClearances(src, [])
            reach = clearances.reach(before.values()) + 0.01
        except changed_copper.ProjectNotApplied:  # the check says why the rules are not read
            reach = 1.0
        zones = _zones(before, after, moved, reach, raw_geometry.copper_stack(root_before))
    except Exception as exc:  # noqa: BLE001 - unread copper is no check at all
        return {"copper_check": {"status": "not_checked", "reasons": [f"could not read the copper: {exc}"]},
                "copper_hits": None, "lost_connections": None, "zone_refill": None}
    out: dict = {"lost_connections": lost, "zone_refill": zones}
    if "summary" not in found:  # no pair was measured
        out["copper_check"] = {"status": "not_checked", "reasons": found.get("incomplete_reasons") or [found.get("reason")]}
        out["copper_hits"] = None
    else:
        out["copper_check"] = {"status": found["status"], "reasons": found["incomplete_reasons"]}
        out["copper_hits"] = _hits(found, moved)
    return out
