"""Add copper zones for a part of the board, and merge zones of one net (propose only; GitHub issue 634).

``zone_outline_edit`` holds the reader of the zones, the checks of an outline and the whole confirm: a proposal made here is
applied by ``confirm_zone_outline_edits``, with the same refills and self-check. This module only makes the plan:

- ``add``: a new zone, with every setting given or copied from another zone (``settings_from``); none is a silent default;
- ``merge``: zones of one net on the same layers whose outlines overlap or share an edge become one. The first zone stays, or
  the one ``settings_from`` names, and gets the joined outline; the others go. Settings that differ refuse the merge unless
  ``settings_from`` says which zone counts.

Every overlap of a new or joined outline with a zone of another net is named with both priorities. KiCad fills the zone with the
higher priority first and the other keeps its clearance to it; which of two zones with equal priority gives way is not the
caller's choice, so that is refused.
"""

from __future__ import annotations

import copy
import uuid
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import board_groups, checkpoint, drc_compare, edge_loops, pour_step, raw_geometry, spec_check, write_layer, zone_refill
from boardproof import zone_outline_edit as zo

_Refusal = zo._Refusal

MAX_PRIORITY = 10000
MAX_SETTING_MM = 500  # KiCad's own limit for a zone clearance; its fill keeps 600 and drops 2100 without a word (issue 634)
_LISTED = 20
MIN_WIDTH_MM = 0.025  # KiCad's least zone width (ZONE_THICKNESS_MIN_VALUE_MM)
_CONNECTIONS = {"thermal": None, "solid": "yes", "none": "no", "thru_hole_thermal": "thru_hole_only"}  # name -> KiCad's atom
SETTINGS = ("clearance", "min_width", "pad_connection", "thermal_gap", "thermal_bridge_width")
_IDENTITY = {"net", "net_name", "uuid", "tstamp", "layer", "layers", "name", "priority", "polygon"}  # what makes a zone this zone; fill is gone before it is read
_READ = {"connect_pads", "min_thickness", "fill"}  # what ``_settings`` reads

_ADD = {
    "name": spec_check.need(spec_check.text), "net": spec_check.need(spec_check.text), "layers": spec_check.need(spec_check.texts),
    "outline": spec_check.need(spec_check.anything), "priority": spec_check.need(spec_check.whole),
    "settings_from": spec_check.may(spec_check.text), "clearance": spec_check.may(spec_check.number), "min_width": spec_check.may(spec_check.positive),
    "pad_connection": spec_check.may(spec_check.one_of(*_CONNECTIONS)), "thermal_gap": spec_check.may(spec_check.number),
    "thermal_bridge_width": spec_check.may(spec_check.positive),
}
_MERGE = {"zones": spec_check.need(spec_check.texts), "settings_from": spec_check.may(spec_check.text)}

ADD_SENTENCE = (
    "add: a list of new zones, each {name, net, layers: [\"F.Cu\", ...], outline: [[x, y], ...] in page millimetres, priority} "
    "plus the settings clearance, min_width, pad_connection (thermal, solid, thru_hole_thermal or none), thermal_gap and "
    "thermal_bridge_width in mm (at most 500). settings_from (the uuid or the name of a zone of the board) copies them, with its other fill "
    "settings; a setting that is given wins. Settings neither given nor copied are refused, all named at once with the zones that can be copied from."
)
MERGE_SENTENCE = (
    "merge: a list of {zones: [uuid, uuid, ...], settings_from}: zones of one net on the same layers (mask and other layers included) whose outlines overlap or "
    "share an edge become one zone with the joined outline. The first zone stays, or the one settings_from names (one of the "
    "uuids), and the others are removed. Zones whose settings differ (name and priority included) are refused, with each "
    "setting named, unless settings_from says which zone counts."
)
REFUSAL_SENTENCE = (
    "Refused: a new or joined outline that crosses itself, leaves the board outline, or overlaps or touches a zone of another net "
    "with the same priority on a shared layer, or that newly meets a zone of its own net with the same priority (curves are sampled: within 0.01 mm of a curved board edge or of a zone with an arc "
    "may be refused too); a net or layer the board does not have; a name another zone of the net has; a board with teardrops; and a merge "
    "that would leave a hole or several parts, or of a zone that is a keepout or teardrop, locked, in a group, in a footprint, "
    "or has a hole or an arc in its outline."
)


# --------------------------------------------------------------------------- the settings of a zone


def _value(node: Any, name: str) -> float | None:
    child = zo._child(node, name) if node is not None else None
    return None if child is None else float(raw_geometry.num(child.values[0], f"zone {name}"))


def _settings(node: Any) -> dict[str, Any]:
    """The five settings a caller can give, from raw tokens; None where the zone does not state one."""
    pads, fill = zo._child(node, "connect_pads"), zo._child(node, "fill")
    connection = None
    if pads is not None:
        atoms = [write_layer.atom_text(c) for c in pads.children if c.is_atom]
        connection = next((k for k, atom in _CONNECTIONS.items() if atoms == ([atom] if atom else [])), None)
        if connection is None:
            raise _Refusal(f"zone {raw_geometry.direct_uuid(node) or '?'} has a pad connection this tool does not know: {' '.join(atoms)}")
    return {"clearance": _value(pads, "clearance"), "min_width": _value(node, "min_thickness"), "pad_connection": connection,
            "thermal_gap": _value(fill, "thermal_gap"), "thermal_bridge_width": _value(fill, "thermal_bridge_width")}


def _bare(node: Any) -> Any:
    """A copy of the zone without its fill."""
    return zone_refill.without_fill(copy.deepcopy(node))


def _other_fill(node: Any) -> list[Any]:
    """What the zone's ``(fill ...)`` says beyond the two thermal settings: mode, smoothing, islands, hatch."""
    fill = zo._child(node, "fill")
    return [] if fill is None else [c for c in fill.children if c.is_atom or c.name not in ("thermal_gap", "thermal_bridge_width")]


def _traits(zone: dict) -> dict[str, str]:
    """Every setting of the zone by name, as text to compare: all but its net, layers, uuid, outline and fill."""
    node = _bare(zone["node"])
    traits = {"name": repr(zone["name"]), "priority": str(zone["priority"])} | {k: str(v) for k, v in _settings(node).items()}
    traits["other fill settings"] = " ".join(write_layer.serialise(c, compact=True) for c in _other_fill(node)) or "none"
    for child in node.children:
        key = write_layer.atom_text(child) if child.is_atom else child.name
        if key not in _IDENTITY | _READ:
            traits[key] = f"{traits.get(key, '')} {write_layer.serialise(child, compact=True)}".strip()
    return traits


# --------------------------------------------------------------------------- a new zone


def _source(zones: list[dict], wanted: str) -> dict:
    found = [z for z in zones if z["node"] is not None and not z["keepout"] and not z["teardrop"]]
    hits = [z for z in found if z["uuid"] == wanted] or [z for z in found if z["name"] == wanted]
    if len(hits) != 1:
        raise _Refusal(f"settings_from: {len(hits)} copper zones have the uuid or name {wanted!r}; exactly one is needed")
    return hits[0]


def _not_copied(node: Any) -> list[str]:
    return sorted({write_layer.atom_text(c) if c.is_atom else c.name for c in node.children} - _IDENTITY - _READ - {"hatch", "locked", "attr"})


def _advice(zones: list[dict]) -> str:
    """What to do about a missing setting, with the zones ``settings_from`` can copy every setting from."""
    found = []
    for z in zones:
        if z["node"] is None or z["keepout"] or z["teardrop"] or not z["uuid"]:
            continue
        node = _bare(z["node"])
        try:
            if None not in _settings(node).values() and not _not_copied(node):
                found.append(zo._label(z))
        except (_Refusal, raw_geometry.RawGeometryError):
            continue
    more = f" and {len(found) - _LISTED} more" if len(found) > _LISTED else ""
    return f"give the values, or settings_from, which can be {', '.join(found[:_LISTED])}{more}" if found else "give the values (the board has no zone they can all be copied from)"


def _spec_problems(zones: list[dict], add: Any, merge: Any) -> list[str]:
    """Everything wrong with the call itself, each missing setting included, so that one more call is enough."""
    found = [p for p in (spec_check.problems(add, _ADD, "add", empty=True), spec_check.problems(merge, _MERGE, "merge", empty=True)) if p]
    open_ = {i: [k for k in SETTINGS if k not in spec] for i, spec in enumerate(add if isinstance(add, list) else ())
             if isinstance(spec, dict) and "settings_from" not in spec}
    lacking = [f"add[{i}] does not give {', '.join(keys)}" for i, keys in open_.items() if keys]
    if lacking:
        found += [*lacking, _advice(zones)]
    if not found and not 1 <= len(add) + len(merge) <= zo.MAX_EDITS:
        found = [f"give 1 to {zo.MAX_EDITS} entries in add and merge together"]
    return found


def _new_node(spec: dict, settings: dict, source: Any, net: list[SExp], uid: str, ring: list[zo.Point]) -> SExp:
    text, num = write_layer.string, write_layer.number
    atom = _CONNECTIONS[settings["pad_connection"]]
    hatch = zo._child(source, "hatch") if source is not None else None
    layers = spec["layers"]
    node = SExp.list(
        "zone", *net, SExp.list("layer", text(layers[0])) if len(layers) == 1 else SExp.list("layers", *map(text, layers)),
        SExp.list("uuid", text(uid)), SExp.list("name", text(spec["name"])),
        hatch if hatch is not None else SExp.list("hatch", write_layer.symbol("edge"), num(0.5)), SExp.list("priority", num(int(spec["priority"]))),
        SExp.list("connect_pads", *([write_layer.symbol(atom)] if atom else []), SExp.list("clearance", num(settings["clearance"]))),
        SExp.list("min_thickness", num(settings["min_width"])),
        SExp.list("fill", SExp.list("thermal_gap", num(settings["thermal_gap"])), SExp.list("thermal_bridge_width", num(settings["thermal_bridge_width"])),
                  *(_other_fill(source) if source is not None else [])),
        SExp.list("polygon", SExp.list("pts")))
    zo._set_outline(node, [list(p) for p in ring])
    return node


def _bad_settings(settings: dict) -> str:
    bad = []
    if settings["clearance"] < 0 or settings["thermal_gap"] < 0:
        bad.append("clearance and thermal_gap must not be negative")
    if settings["min_width"] < MIN_WIDTH_MM:
        bad.append(f"min_width must be at least {MIN_WIDTH_MM} mm")
    if settings["thermal_bridge_width"] < settings["min_width"]:
        bad.append(f"thermal_bridge_width {settings['thermal_bridge_width']} is below min_width {settings['min_width']}, which KiCad does not allow")
    if over := [k for k, v in settings.items() if not isinstance(v, str) and v > MAX_SETTING_MM]:
        bad.append(f"{', '.join(over)} must be at most {MAX_SETTING_MM} mm")
    return "; ".join(bad)


def _added(root: Any, zones: list[dict], spec: dict) -> dict:
    """The plan row of a new zone; ``zones`` holds the zones of the board and those added before."""
    name, net, layers = spec["name"], spec["net"], spec["layers"]
    if name != name.strip() or not name.isprintable():
        raise _Refusal("name must be printable text without a space at either end")
    if spec["priority"] > MAX_PRIORITY:
        raise _Refusal(f"priority must be at most {MAX_PRIORITY}")
    if net not in pour_step._net_names(root):
        raise _Refusal(f"the board has no net {net!r}{spec_check.did_you_mean(net, pour_step._net_names(root))}")
    copper = raw_geometry.copper_stack(root)
    if (off := [la for la in layers if la not in copper]) or len(set(layers)) != len(layers):
        raise _Refusal(f"layers must be different copper layers of the board ({', '.join(copper)})" + (f", not {', '.join(off)}" if off else ""))
    if any(z["name"] == name and z["net"] == net and not z["keepout"] for z in zones):
        raise _Refusal(f"net {net} already has a zone named {name!r}")
    source = _source(zones, spec["settings_from"]) if "settings_from" in spec else None
    node = None if source is None else _bare(source["node"])
    settings = (dict.fromkeys(SETTINGS) if node is None else _settings(node)) | {k: spec[k] for k in SETTINGS if k in spec}
    if open_ := [k for k in SETTINGS if settings[k] is None]:
        raise _Refusal(f"the zone in settings_from does not state {', '.join(open_)}: {_advice(zones)}")
    if node is not None and (more := _not_copied(node)):
        raise _Refusal(f"the zone in settings_from has settings this tool does not copy: {', '.join(more)}")
    if bad := _bad_settings(settings):
        raise _Refusal(bad)
    ring = zo._given_outline(spec["outline"])
    table = raw_geometry.net_table(root)
    number = next((n for n, v in table.items() if v == net), None)
    if table and number is None:
        raise _Refusal(f"net {net!r} is not in the board's net table")
    token = [SExp.list("net", write_layer.number(number)), SExp.list("net_name", write_layer.string(net))] if table else [SExp.list("net", write_layer.string(net))]
    uid = str(uuid.uuid4())
    built = _new_node(spec, settings, node, token, uid, ring)
    zones.append({"node": None, "added": True, "uuid": uid, "name": name, "keepout": False, "net": net, "layers": [la for la in copper if la in layers],
                  "priority": int(spec["priority"]), "locked": False, "in_locked_group": False, "teardrop": False, "in_footprint": False,
                  "arcs": False, "ring": ring, "holes": []})
    return {"uuid": uid, "action": "added", "settings": settings, "other_fill_settings": _traits(zones[-1] | {"node": built})["other fill settings"],
            **({"settings_from": source["uuid"]} if source else {}), "outline_before": [],
            "outline_area_mm2": {"before": 0.0, "after": round(abs(edge_loops.ring_area(ring)), 4)}, "node": write_layer.serialise(built, compact=True)}


# --------------------------------------------------------------------------- a merge


def _other_layers(node: Any) -> list[str]:
    """The layers a zone names beside copper, for example a mask opening, as written."""
    named = [str(v) for tag in ("layer", "layers") if (child := zo._child(node, tag)) is not None for v in child.values]
    return sorted(la for la in named if not la.endswith(".Cu"))


def _merged(root: Any, zones: list[dict], spec: dict, taken: set[str]) -> tuple[dict, list[zo.Point]]:
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    uuids = spec["zones"]
    if len(uuids) < 2 or len(set(uuids)) != len(uuids):
        raise _Refusal("zones must name at least two different zones")
    parts = [zo._select(zones, {"uuid": u}) for u in uuids]  # refuses keepouts, teardrops, locked zones, holes
    if again := sorted(taken & set(uuids)):
        raise _Refusal(f"zone {', '.join(again)} is in more than one merge")
    keep = spec.get("settings_from", uuids[0])
    if keep not in uuids:
        raise _Refusal("settings_from must be one of the uuids in zones")
    stays = next(p for p in parts if p["uuid"] == keep)
    if len({p["net"] for p in parts}) > 1:
        raise _Refusal("the zones are on different nets: " + ", ".join(zo._label(p) for p in parts))
    layers = [p["layers"] + _other_layers(p["node"]) for p in parts]
    if any(found != layers[0] for found in layers):
        raise _Refusal("the zones are on different layers: " + ", ".join(f"{p['uuid']} on {', '.join(found)}" for p, found in zip(parts, layers, strict=True)))
    if arcs := [p["uuid"] for p in parts if p["arcs"]]:
        raise _Refusal(f"zone {', '.join(arcs)} has an arc in its outline")
    grouped = {board_groups.member_key(u) for g in board_groups.resolve(root) for u in g["member_uuids"]}
    if held := [p["uuid"] for p in parts if board_groups.node_keys(p["node"]) & grouped]:
        raise _Refusal(f"zone {', '.join(held)} is in a group: take it out of the group first")
    traits = [_traits(p) for p in parts]
    differ = {k: {p["uuid"]: t.get(k, "not set") for p, t in zip(parts, traits, strict=True)}
              for k in dict.fromkeys(k for t in traits for k in t) if len({t.get(k) for t in traits}) > 1}
    if differ and "settings_from" not in spec:
        raise _Refusal("the zones have different settings, so say in settings_from which zone counts: "
                       + "; ".join(f"{k} ({', '.join(f'{u}: {v}' for u, v in values.items())})" for k, values in differ.items()))
    shapes = [Polygon(p["ring"]) for p in parts]
    if crossed := [p["uuid"] for p, s in zip(parts, shapes, strict=True) if not s.is_valid]:
        raise _Refusal(f"the present outline of zone {', '.join(crossed)} crosses itself")
    joined = unary_union(shapes)
    if joined.geom_type != "Polygon":
        raise _Refusal("the outlines do not all overlap or share an edge, so they do not make one zone")
    if joined.interiors:
        raise _Refusal("the joined outline would have a hole, which this tool does not write")
    ring = zo._checked_ring(list(joined.exterior.coords))
    taken |= set(uuids)
    return {"uuid": keep, "action": "merged", "absorbs": [u for u in uuids if u != keep], "settings_that_differed": differ,
            "outline_before": [list(p) for p in stays["ring"]],
            "outline_area_mm2": {"before": round(abs(edge_loops.ring_area(stays["ring"])), 4), "after": round(abs(edge_loops.ring_area(ring)), 4)}}, ring


# --------------------------------------------------------------------------- the plan


def _overlaps(zones: list[dict], rings: dict[str, list[zo.Point]], zone: dict) -> tuple[list[dict], list[dict]]:
    """The zones whose outline the zone's new one overlaps on a shared layer: those of other nets, then those of its own."""
    mine = zo._shape(zone, rings)
    other_nets, own_net = [], []
    for other in zones:
        layers = [la for la in zone["layers"] if la in other["layers"]]
        if other is zone or other["keepout"] or not layers:
            continue
        area = mine.intersection(zo._shape(other, rings)).area
        if area < zo._AREA_TOL_MM2:
            continue
        row = {"uuid": other["uuid"], "name": other["name"], "net": other["net"], "layers": layers, "overlap_mm2": round(area, 4),
               "priority": other["priority"], "priority_here": zone["priority"]}
        if other["net"] == zone["net"]:
            own_net.append(row)
        else:
            other_nets.append(row | {"gives_way": "this zone" if other["priority"] > zone["priority"] else "the other zone"})
    return other_nets, own_net


def _own_net_conflicts(zones: list[dict], left: list[dict], rings: dict[str, list[zo.Point]], rows: list[dict]) -> list[str]:
    """New and joined zones that meet a zone of their own net with equal priority: KiCad's DRC reports the two (``zones_intersect``),
    so the confirm would refuse them. Two zones may meet when a part of the one met a part of the other before with equal priority: the finding is not new."""
    def meet(a: dict, b: dict, planned: dict) -> bool:
        return bool(set(a["layers"]) & set(b["layers"])) and zo._shape(a, planned).intersects(zo._shape(b, planned))

    absorbs = {r["uuid"]: r.get("absorbs", ()) for r in rows}

    def parts(zone: dict) -> list[dict]:
        """The present zones that make up ``zone``: itself and those merged into it, none for a new zone."""
        return [] if zone.get("added") else [zone, *(z for z in zones if z["uuid"] in absorbs.get(zone["uuid"], ()))]

    found = []
    for zone in (z for z in left if z["uuid"] in rings and not z["keepout"]):
        for other in left:
            if other is zone or other["keepout"] or other["net"] != zone["net"] or other["priority"] != zone["priority"] or not meet(zone, other, rings):
                continue
            if any(p["priority"] == q["priority"] and meet(p, q, {}) for p in parts(zone) for q in parts(other)):
                continue
            near = f" or comes within {zo._CURVE_MM} mm of" if other["arcs"] and other["uuid"] not in rings else ""
            what = f"the new zone {zone['name']!r}" if zone.get("added") else f"the joined outline of zone {zo._label(zone)}"
            found.append(f"{what} overlaps or touches{near} zone {zo._label(other)} of its own net, which has the same priority {other['priority']}: KiCad's DRC reports "
                         "zones of equal priority that intersect, at a shared edge too. Give it another priority, or make the two one zone")
    return found


def _plan(root: Any, add: list[dict], merge: list[dict]) -> list[dict]:
    if teardrops := zone_refill._teardrop_reason(root):
        raise _Refusal(teardrops)
    zones = zo._zones_told_apart(root)
    if wrong := _spec_problems(zones, add, merge):
        raise _Refusal("; ".join(wrong))
    rows, rings, problems, taken = [], {}, [], set()
    for i, spec in enumerate(merge):
        try:
            row, ring = _merged(root, zones, spec, taken)
            rows.append(row)
            rings[row["uuid"]] = ring
        except _Refusal as exc:
            problems.append(f"merge[{i}]: {exc}")
    gone = {u for r in rows for u in r["absorbs"]}
    for i, spec in enumerate(add):
        try:
            rows.append(_added(root, zones, spec))
            rings[rows[-1]["uuid"]] = zones[-1]["ring"]
        except _Refusal as exc:
            problems.append(f"add[{i}]: {exc}")
    left = [z for z in zones if z["uuid"] not in gone or z["in_footprint"]]
    problems = problems or zo._conflicts(left, rings, *zo._board_shape(root))
    problems = problems or _own_net_conflicts(zones, left, rings, rows)
    if problems:
        raise _Refusal("; ".join(problems))
    by_uuid = {z["uuid"]: z for z in left if z["uuid"] and not z["keepout"]}
    plan = []
    for row in rows:
        zone = by_uuid[row["uuid"]]
        other_nets, own_net = _overlaps(left, rings, zone)
        plan.append({k: zone[k] for k in ("uuid", "name", "net", "layers", "priority")} | row
                    | {"outline_after": [list(p) for p in rings[row["uuid"]]], "overlaps_other_nets": other_nets, "overlaps_same_net": own_net})
    return plan


@drc_compare.names_checks_off(links=True)
@checkpoint.reads_before_issue
def propose_add_or_merge_zones(
    pcb_path: str | Path, add: list[dict] | None = None, merge: list[dict] | None = None, output_dir: str | Path | None = None,
) -> dict:
    """Dry run: plan new copper zones and merges of zones, for ``zone_outline_edit.confirm_zone_outline_edits``. Writes nothing."""
    add, merge = [] if add is None else add, [] if merge is None else merge
    return zo._propose(pcb_path, output_dir, lambda root: _plan(root, add, merge))
