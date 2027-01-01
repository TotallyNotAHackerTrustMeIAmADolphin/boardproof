"""Move parts and redraw their tracks as one change (propose_part_move / confirm_part_move; issue 933).

The proposal runs on a scratch copy of the project, with the tools that exist: ``place_footprints`` moves, then the copper
that belonged to the old places goes (:func:`removal`), then ``add_traces`` draws at the new pads and ``via_edit`` adds
the vias. Nothing of the user's board is written. The confirm writes exactly that tree to a new revision, refills the
zones, reads it back and judges it with KiCad's DRC and KiCad's own nets.

What goes (:func:`removal`), judged on the board before the move and only for pads whose place or shape changes:

* a track with an end point inside a moved pad of its net, and a via centred in one;
* then, and only where this took something away: a track one of whose ends now touches no track, via or pad, and a via
  with at most one connection left (a track, a pad, or the stored zone fill of its net on a layer). So it stops at a
  junction, a pad and a used via. A pour is no stop for a track: a track into a pour goes too, and KiCad's DRC says when
  that opens a link. Copper that only passes by is never a start;
* a track that would go but that kept copper touches on its way is cut back to there, if that point lies on its straight
  centre line; else it stays whole and is listed with the reason.

Locked or grouped copper that would go or be cut refuses the whole call.

Test seam ``drc`` is a keyword of the Python functions only; the tool layer must not expose it.
"""

from __future__ import annotations

import math
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from boardproof import (
    changed_copper,
    checkpoint,
    decoupling_copper,
    drc_compare,
    guided_route,
    muted_checks,
    net_groups,
    net_propagation,
    ratsnest,
    raw_geometry,
    rule_files,
    spec_check,
    track_edit as te,
    via_edit,
    write_layer,
    zone_refill,
)
from boardproof import verify_board as gate
from boardproof.placement_anchor import is_locked

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_part_move"
_KEPT = "nothing was written and the revision_token is still valid"
_SUFFIX = "_part_move"
_ON_LINE = 0.001  # mm: a contact this close to a track's centre line can be where the track is cut back to
_TOL = 1e-6  # mm
_DANGLING = ("track_dangling", "via_dangling")
_NOTE = "This is not a routing or done claim: only verify_board produces one."


class _Refused(Exception):
    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = reasons


# --- what goes --------------------------------------------------------------------------------------------------


def _pads_of(items: dict[str, Any], root: Any, references: set[str]) -> dict[tuple[int, int], Any]:
    """``{(footprint index, pad index): item}`` of the footprints called as in ``references``."""
    by_node = {id(i.node): i for i in items.values() if i.kind == "pad"}
    out = {}
    footprints = [c for c in root.children if not c.is_atom and c.name == "footprint"]
    for f, footprint in enumerate(footprints):
        if raw_geometry.reference_of(footprint) in references:
            pads = [c for c in footprint.children if not c.is_atom and c.name == "pad"]
            out |= {(f, p): by_node[id(node)] for p, node in enumerate(pads) if id(node) in by_node}
    return out


def _shape_key(pad: Any) -> tuple:
    return (tuple(round(v, 5) for v in pad.at),
            tuple(sorted((layer, tuple(round(v, 5) for v in core.bounds), round(r, 5)) for layer, core, r in pad.shapes)))


def _reaches(item: Any, point: tuple[float, float], layers: set[str], extra: float = 0.0) -> bool:
    """Whether ``point`` (with ``extra`` round it) lies in the copper of ``item`` on one of ``layers``."""
    from shapely.geometry import Point

    at = Point(point)
    arc = changed_copper._ARC_TOL if item.arc else 0.0
    return any(layer in layers and core.distance(at) <= r + extra + arc + _TOL for layer, core, r in item.shapes)


class _Copper:
    """The tracks, vias, pads and zones of the board before the move, by uuid."""

    def __init__(self, root: Any) -> None:
        te._copper(root)  # refuses a track or via without a uuid of its own
        notes: list[str] = []
        self.items = changed_copper._read_items(root, notes)[0]
        self.tracks = {k: i for k, i in self.items.items() if i.kind in ("track", "arc")}
        self.vias = {k: i for k, i in self.items.items() if i.kind == "via"}
        self.pads = {k: i for k, i in self.items.items() if i.kind == "pad"}
        self.zones = [i for i in self.items.values() if i.kind == "zone"]
        self.by_net: dict[str, list[str]] = {}
        for key, item in self.items.items():
            if item.kind != "zone":
                self.by_net.setdefault(item.net, []).append(key)

    def layers(self, key: str) -> set[str]:
        return {layer for layer, _core, _r in self.items[key].shapes}

    def ends(self, key: str) -> dict[str, tuple[float, float]]:
        return {tag: te.xy(self.items[key].node, tag) for tag in ("start", "end")}

    def radius(self, key: str) -> float:
        return self.items[key].shapes[0][2]

    def line(self, key: str) -> Any:
        return self.items[key].shapes[0][1]

    def at_end(self, key: str, point: tuple[float, float]) -> set[str]:
        """What the end of track ``key`` at ``point`` is connected to: copper of its net that holds the point, or whose
        own end or centre lies in the round end of the track."""
        layers, mine, found = self.layers(key), self.radius(key), set()
        for other in self.by_net.get(self.items[key].net, []):
            item = self.items[other]
            if other == key or not self.layers(other) & layers:
                continue
            own = [item.at] if item.kind == "via" else list(self.ends(other).values()) if other in self.tracks else []
            if _reaches(item, point, layers) or any(math.dist(point, q) <= mine + _TOL for q in own):
                found.add(other)
        return found

    def on_way(self, key: str, other: str) -> list[tuple[float, float]]:
        """The points of ``other`` (same net) by which it touches track ``key``: its ends or centre in the track's
        copper, where the centre lines cross, and for a pad the nearest point of the line to its place."""
        from shapely.geometry import Point

        track, item, layers = self.items[key], self.items[other], self.layers(key)
        if item.net != track.net or not self.layers(other) & layers:
            return []
        line = self.line(key)
        points: list[tuple[float, float]] = []
        if other in self.pads:
            near = line.interpolate(line.project(Point(item.at)))
            point = (near.x, near.y)
            if _reaches(item, point, layers):
                return [point]
            if any(layer in layers and core.distance(line) <= r + self.radius(key) + _TOL for layer, core, r in item.shapes):
                return [(float("nan"), float("nan"))]  # touches the side of the track: no point to cut back to
            return []
        own = [item.at] if other in self.vias else list(self.ends(other).values())
        points += [q for q in own if _reaches(track, q, layers, item.shapes[0][2] if other in self.vias else 0.0)]
        if other in self.tracks:
            crossed = line.intersection(self.line(other))
            points += [] if crossed.is_empty else [(crossed.representative_point().x, crossed.representative_point().y)]
        return points

    def uses(self, key: str, gone: set[str]) -> int:
        """The connections via ``key`` has left: kept tracks and pads on it, and zone fills of its net, one per layer."""
        via, layers = self.items[key], self.layers(key)
        count = sum(1 for other in self.by_net.get(via.net, [])
                    if other != key and other not in gone and other not in self.vias and self.touch(via, self.items[other]))
        filled: set[str] = set()
        for zone in self.zones:
            if zone.net != via.net:
                continue
            filled |= {layer for layer, core, r in zone.shapes if layer in layers
                       and any(on == layer and shape.distance(core) <= rv + r + _TOL for on, shape, rv in via.shapes)}
            if not zone.shapes and _outline_holds(zone.node, via.at):  # no stored fill: it may connect the via
                count += 2
        return count + len(filled)

    def touch(self, a: Any, b: Any) -> bool:
        return any(la == lb and ca.distance(cb) <= ra + rb + _TOL for la, ca, ra in a.shapes for lb, cb, rb in b.shapes)


def _outline_holds(zone: Any, at: tuple[float, float]) -> bool:
    from shapely.geometry import Point, Polygon

    rings = [decoupling_copper._ring(raw_geometry.child(c, "pts")) for c in zone.children if not c.is_atom and c.name == "polygon"]
    if not rings:
        raise raw_geometry.RawGeometryError("a zone has no readable outline")
    return any(len(ring) >= 3 and Polygon(ring).buffer(0).distance(Point(at)) <= _TOL for ring in rings)


def _cut_points(copper: _Copper, key: str, gone: set[str], moved_pads: set[str], seeded: set[str]) -> list[tuple[float, float]]:
    """Where kept copper touches track ``key``. A track that itself ends in a moved pad does not hold it inside that pad."""
    net = copper.by_net.get(copper.items[key].net, [])
    pads = [copper.items[p] for p in moved_pads]
    return [q for other in net if other != key and other not in gone and other not in moved_pads
            for q in copper.on_way(key, other)
            if other not in seeded or not any(_reaches(pad, q, copper.layers(key)) for pad in pads)]


def _trim(copper: _Copper, key: str, free: list[str], points: list[tuple[float, float]]) -> tuple[str, Any]:
    """``("gone", None)``, ``("cut", {end: point})`` or ``("keep", reason)`` for a track with free ends that kept copper
    touches at ``points`` (none of them at an end that is still connected)."""
    from shapely.geometry import Point

    ends, line = copper.ends(key), copper.line(key)
    if copper.items[key].arc:
        return "keep", "kept copper touches this arc on its way, and an arc is not cut"
    if any(math.isnan(q[0]) or line.distance(Point(q)) > _ON_LINE for q in points):
        return "keep", "kept copper touches it beside its centre line, so there is no proven point to cut it back to"
    new: dict[str, tuple[float, float]] = {}
    for tag in free:
        nearest = min(points, key=lambda q: math.dist(q, ends[tag]))
        on = line.interpolate(line.project(Point(nearest)))
        new[tag] = (round(on.x, 6), round(on.y, 6))
    final = ends | new
    if math.dist(final["start"], final["end"]) <= _ON_LINE:
        return "gone", None
    return "cut", new


def removal(before: Any, after: Any, moved: set[str], extra: list[str], connected: bool = True) -> dict:
    """``{"gone": uuids, "cut": {uuid: {end: page point}}, "kept": {uuid: reason}, "items": copper}`` for the board
    ``before`` and the same board with the parts ``moved`` in their new places (``after``, only its pads are read).
    ``extra``: further uuids of tracks, arcs and vias to remove. Raises :class:`_Refused`."""
    copper = _Copper(before)
    old, new = _pads_of(copper.items, before, moved), _pads_of(changed_copper._read_items(after, [])[0], after, moved)
    if old.keys() != new.keys():
        raise _Refused(["the pads of the moved parts cannot be matched before and after the move"])
    shifted = {key: pad for key, pad in old.items() if _shape_key(pad) != _shape_key(new[key])}
    keys = {id(i): k for k, i in copper.items.items()}
    moved_pads = {keys[id(pad)] for pad in shifted.values()}
    by_uuid = {i.uuid: k for k, i in copper.items.items() if k in copper.tracks or k in copper.vias}
    if unknown := [u for u in extra if u not in by_uuid]:
        raise _Refused([f"also_remove: {u!r} is no track, arc or via of this board" for u in unknown])
    gone = {by_uuid[u] for u in extra}
    reasons: list[str] = []
    seeded: dict[str, set[str]] = {}  # the ends of tracks that lie in a moved pad: free by definition
    for key in moved_pads if connected else ():
        pad = copper.items[key]
        for other in copper.by_net.get(pad.net, []):
            if other in copper.tracks:
                inside = {tag for tag, q in copper.ends(other).items() if _reaches(pad, q, copper.layers(other))}
            elif other in copper.vias:
                inside = {"at"} if _reaches(pad, copper.items[other].at, copper.layers(other)) else set()
            else:
                continue
            if inside and pad.boxed & copper.layers(other):
                reasons.append(f"{pad.owner}: its copper is only known as a box round it, so whether copper ends on it is not "
                               "proven: name the tracks in also_remove and set remove_connected=false")
            elif inside and other in copper.vias:
                gone.add(other)
            elif inside:
                seeded[other] = seeded.get(other, set()) | inside
    if reasons:
        raise _Refused(list(dict.fromkeys(reasons)))
    cut: dict[str, dict] = {}
    kept: dict[str, str] = {}
    changed = connected
    while changed:  # every track with a free end is judged anew each round: what it was cut to may have gone since
        changed = False
        taken = gone | moved_pads
        for key in copper.tracks:
            if key in gone:
                continue
            ends = copper.ends(key)
            at = {tag: copper.at_end(key, p) for tag, p in ends.items()}
            free = [tag for tag in ends if tag in seeded.get(key, ()) or at[tag] & taken and not at[tag] - taken]
            if not free:
                continue
            points = _cut_points(copper, key, gone, moved_pads, set(seeded))
            points = [q for q in points if not any(math.dist(q, ends[t]) <= copper.radius(key) for t in ends if t not in free)]
            if not points:
                kind, what = "gone", None
            else:
                kind, what = _trim(copper, key, free, points)
                if kind == "cut" and len(what) == 2 and what["start"] == what["end"]:
                    kind = "gone"
            if kind == "gone":
                gone.add(key)
                cut.pop(key, None)
                kept.pop(key, None)
                changed = True
            elif kind == "keep" and kept.get(key) != what:
                kept[key] = what
                cut.pop(key, None)
                changed = True
            elif kind == "cut" and cut.get(key) != what:
                cut[key] = what
                kept.pop(key, None)
                changed = True
        for key, via in copper.vias.items():
            if key in gone:
                continue
            lost = [o for o in taken if o in copper.items and copper.items[o].net == via.net and copper.touch(via, copper.items[o])]
            if not lost:
                continue
            left = copper.uses(key, gone | moved_pads)
            if left <= 1:
                gone.add(key)
                kept.pop(key, None)
                changed = True
            else:
                kept[key] = f"the via stays: it has {left} other connections"
    members = te._members(before)
    for key in [*gone, *cut]:
        item = copper.items[key]
        state = "locked" if is_locked(item.node) else "a group member" if item.uuid in members else ""
        if state:
            reasons.append(f"{item.kind} {item.uuid} of net {item.net!r} is {state} and would be {'removed' if key in gone else 'cut back'}")
    if reasons:
        raise _Refused(sorted(reasons))
    return {"gone": gone, "cut": cut, "kept": kept, "items": copper}


# --- the planned board ------------------------------------------------------------------------------------------


def _stage_refusal(stage: str, reasons: list[str], **extra: Any) -> dict:
    return {"status": "refused", "revision_token": None, "stage": stage, "errors": reasons,
            "reason": f"{stage}: " + "; ".join(reasons[:10]) + "; nothing was written", **extra}


def _move_problems(moves: Any, root: Any) -> list[str]:
    if not isinstance(moves, list) or not moves or not all(isinstance(m, dict) for m in moves):
        return ["moves must be a non-empty list of objects"]
    on_board = {raw_geometry.reference_of(c) for c in root.children if not c.is_atom and c.name == "footprint"}
    return [f"moves[{i}]: {m.get('reference')!r} is no part on this board{spec_check.did_you_mean(str(m.get('reference')), on_board)}"
            for i, m in enumerate(moves)  # without a text reference place_footprints judges the spec itself
            if isinstance(m.get("reference"), str) and m["reference"] not in on_board]


def _without(root: Any, plan: dict) -> None:
    """Take out of ``root`` what goes, and cut back what is cut."""
    copper = plan["items"]
    gone = {copper.items[k].uuid for k in plan["gone"]}
    cut = {copper.items[k].uuid: ends for k, ends in plan["cut"].items()}
    root.children[:] = [c for c in root.children
                        if c.is_atom or c.name not in ("segment", "arc", "via") or te.uuid(c) not in gone]
    for node in root.children:
        if not node.is_atom and node.name == "segment" and te.uuid(node) in cut:
            for tag, point in cut[te.uuid(node)].items():
                for i, value in enumerate(point):
                    write_layer.set_number(raw_geometry.child(node, tag), i, value)


def _poses(before: Any, after: Any, references: list[str], origin: list[float]) -> list[dict]:
    """Where each part was and is: place and angle from the raw ``(at ...)``, board-local."""
    rows = []
    for reference in references:
        row: dict = {"reference": reference}
        for name, root in (("from", before), ("to", after)):
            node = next(c for c in root.children if not c.is_atom and c.name == "footprint" and raw_geometry.reference_of(c) == reference)
            x, y, angle = raw_geometry.at_of(node, f"footprint {reference}")
            row[name] = {"at": _local((x, y), origin), "rotation": angle, "layer": te.layer(node)}
        rows.append(row)
    return rows


def _add_vias(pcb: Path, vias: list[dict], origin: list[float]) -> list[dict]:
    if not vias:
        return []
    if not isinstance(vias, list) or not all(isinstance(v, dict) and "action" not in v for v in vias):
        raise _Refused(["vias must be a list of objects {at, net, size_mm, drill_mm, layers?}"])
    edits = []
    for i, via in enumerate(vias):
        if spec_check.point(via.get("at")) is not None:
            raise _Refused([f"vias[{i}].at must be [x, y] in board-local mm"])
        edits.append({**via, "action": "add", "at": [round(via["at"][0] + origin[0], 6), round(via["at"][1] + origin[1], 6)]})
    root = write_layer.load(pcb)
    try:
        add = via_edit._plan(root, edits)["add"]
    except te._Refused as exc:
        raise _Refused([str(exc).replace("edits[", "vias[")]) from exc
    te._apply(root, {"remove": [], "moves": [], "add": add})
    write_layer.save(root, pcb)
    return add


def _local(point: Any, origin: list[float]) -> list[float]:
    return [round(point[0] - origin[0], 4), round(point[1] - origin[1], 4)]


def _removed_rows(plan: dict, origin: list[float]) -> dict:
    copper = plan["items"]
    out: dict[str, list[dict]] = {}
    for key in sorted(plan["gone"] | set(plan["cut"])):
        item = copper.items[key]
        row: dict = {"kind": item.kind, "uuid": item.uuid}
        if item.kind == "via":
            row["at"] = _local(item.at, origin)
        else:
            row |= {tag: _local(p, origin) for tag, p in copper.ends(key).items()} | {"layer": te.layer(item.node)}
        if key in plan["cut"]:
            row["cut_back"] = {tag: _local(p, origin) for tag, p in plan["cut"][key].items()}
        out.setdefault(item.net, []).append(row)
    return out


def _figures(root: Any, nets: set[str]) -> dict[str, dict]:
    """Track length, vias and crossings on the board plane (against tracks of other nets, both sides together) per net."""
    items = changed_copper._read_items(root, [])[0].values()
    out = {net: {"length_mm": 0.0, "vias": 0, "crossings": 0} for net in nets}
    lines = []
    for item in items:
        if item.kind == "via" and item.net in out:
            out[item.net]["vias"] += 1
        elif item.kind in ("track", "arc"):
            core = item.shapes[0][1]
            points = list(core.coords)
            if item.net in out:
                out[item.net]["length_mm"] += core.length
            lines += [ratsnest.Line(item.net, 0, 0, a, b) for a, b in zip(points, points[1:], strict=False)]
    per_net = ratsnest.crossings(lines)[1]
    for net, row in out.items():
        row |= {"length_mm": round(row["length_mm"], 3), "crossings": per_net.get(net, 0)}
    return out


def _decides(finding: dict) -> bool:
    """Whether a new finding keeps the answer from being clean. A finding of a copper check counts at any severity, as
    in the gate: a project that lowers a check, or ignores one (the scratch runs set it to warning), hides nothing."""
    return finding.get("severity") != "warning" or finding.get("type") in muted_checks.COPPER_CHECKS or finding.get("type") in _DANGLING


def _judge(before: dict, after: dict, states: list[str], name: str) -> dict:
    """What KiCad's DRC says of ``after`` and not of ``before`` (two results of ``guided_route._measure``)."""
    new: list[dict] = []
    opened: list[dict] = []
    for state in states:
        was = before.get(state) or before["stored"]
        new += [f for f in drc_compare.new_findings(was["run"], after[state]["run"], name) if f not in new]
        opened += [o for o in net_groups.opened(was["unconnected"], after[state]["unconnected"]) if o not in opened]
    return {
        "new_errors": [f for f in new if _decides(f)],
        "new_warnings": [f for f in new if not _decides(f)],
        "opened": opened,
        "open_links": {"before": net_groups.counts((before.get(states[-1]) or before["stored"])["unconnected"]),
                       "after": net_groups.counts(after[states[-1]]["unconnected"])},
    }


def _not_clean(drc: dict, copper: dict) -> list[str]:
    why = []
    if drc["new_errors"]:
        why.append(f"{len(drc['new_errors'])} new DRC error or dangling-copper finding(s) (drc.new_errors)")
    if drc["opened"]:
        why.append("a connection opened or may have on " + ", ".join(sorted({o["net"] for o in drc["opened"]})) + " (drc.opened)")
    if any((copper.get("copper_counts") or {}).values()):
        why.append("the copper check found shorts or clearance faults (copper_counts)")
    if copper and copper["copper_check"]["status"] != "complete":
        why.append("the quick copper check is not complete (copper_check); KiCad's DRC above judged the board")
    return why


def _unjudged(src: Path) -> list[str]:
    """Why an answer is not clean although no finding says so: a silk or text check that the DRC runs leave out
    (``guided_route._exempt``: new copper cannot change it, a moved part can) and that the project or a custom rule sets to
    error."""
    left_out = set(guided_route._exempt(src)) - set(guided_route._UNCHANGED_BY_COPPER)
    project = src.with_suffix(".kicad_pro")
    data, why = rule_files.load_applied(project) if project.is_file() else ({}, None)
    if data is None:
        return [f"the project's severities cannot be read ({why}), so the silk and text checks are not judged"]
    severities = data.get("board", {}).get("design_settings", {}).get("rule_severities", {})
    raised = sorted(k for k in left_out if severities.get(k) == "error")
    raised += sorted(f"{c.kind} of custom rule {r.name!r}" for r in changed_copper.PairClearances(src, []).rules
                     if r.severity == "error" for c in r.constraints if c.kind in ("text_height", "text_thickness"))
    return [f"set to error and not judged for a move: {', '.join(raised)}; only a verify_board PASS says that a board is done"] if raised else []


def _marks(copper: _Copper, before: Any, after: Any, moved: set[str]) -> tuple[list[list], list[list]]:
    """The old pads of the moved parts as rectangles (page mm), and the corners the picture has to hold."""
    rings, corners = [], []
    for items, root, draw in ((copper.items, before, True), (changed_copper._read_items(after, [])[0], after, False)):
        for pad in _pads_of(items, root, moved).values():
            for _layer, core, r in pad.shapes[:1]:
                x0, y0, x1, y1 = core.bounds
                ring = [(x0 - r, y0 - r), (x1 + r, y0 - r), (x1 + r, y1 + r), (x0 - r, y1 + r), (x0 - r, y0 - r)]
                corners += [ring[0], ring[2]]
                if draw:
                    rings.append(ring)
    return rings, corners


@checkpoint.reads_before_issue
def propose_part_move(pcb_path: str | Path, moves: list[dict], traces: list[dict] | None = None, vias: list[dict] | None = None,
                      also_remove: list[str] | None = None, remove_connected: bool = True, output_dir: str | None = None, *,
                      place: Callable[..., dict], draw: Callable[..., dict], picture: Callable[..., dict], picture_dir: str,
                      drc: Any = None) -> dict:
    """Dry run. ``place`` is place_footprints, ``draw`` add_traces, ``picture`` board_routing_view.planned_picture."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "revision_token": None, "reason": f"file not found: {pcb_path}"}
    traces, vias, also_remove = traces if traces is not None else [], vias or [], also_remove or []
    if not isinstance(remove_connected, bool):
        return _stage_refusal("arguments", [f"remove_connected must be true or false, got {remove_connected!r}"])
    if not isinstance(also_remove, list) or not all(isinstance(u, str) for u in also_remove):
        return _stage_refusal("arguments", ["also_remove must be a list of uuids"])
    if not isinstance(traces, list):
        return _stage_refusal("arguments", ["traces must be a list of add_traces specs"])
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(src.resolve(), _SUFFIX)
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the part move"):
        return {"status": "error", "revision_token": None, "reason": problem}
    try:
        before = write_layer.load(src)
        if problems := _move_problems(moves, before):
            return _stage_refusal("moves", problems)
        rules = changed_copper.PairClearances(src, []).rules
        if muted := [r.name for r in rules if r.severity == "ignore"]:
            return {"status": "incomplete", "revision_token": None,
                    "reason": f"custom rule(s) {', '.join(map(repr, muted))} set severity ignore, so KiCad does not report what they "
                              "forbid: set a reported severity first"}
        if teardrops := zone_refill._teardrop_reason(before):
            return {"status": "incomplete", "revision_token": None, "reason": teardrops}
        with tempfile.TemporaryDirectory(prefix="part_move_") as tmp:
            return _plan_on_copy(src, Path(tmp), out_dir, before, moves, traces, vias, also_remove, remove_connected,
                                 place, draw, picture, picture_dir, drc)
    except _Refused as exc:
        return _stage_refusal("removal_and_vias", exc.reasons)
    except Exception as exc:  # noqa: BLE001 - what cannot be read or proven gives no token
        return {"status": "incomplete", "revision_token": None,
                "reason": f"the move could not be planned or proven: {type(exc).__name__}: {exc}; nothing was written"}


def _plan_on_copy(src: Path, tmp: Path, out_dir: Path, before: Any, moves: list[dict], traces: list, vias: list,
                  also_remove: list[str], remove_connected: bool, place: Any, draw: Any, picture: Any, picture_dir: str,
                  drc: Any) -> dict:
    base = checkpoint.copy_project(src, tmp / "before", skip_suffixes=(".kicad_net",), max_bytes=te._MAX_COPY_BYTES)
    work = checkpoint.copy_project(src, tmp / "planned", skip_suffixes=(".kicad_net",), max_bytes=te._MAX_COPY_BYTES)
    placed = place(str(work), moves, detail=True, check_copper=False)
    if placed.get("errors") or placed.get("status") not in ("ok", decoupling_copper.INCOMPLETE) or placed.get("moved_count") != len(moves):
        errors = [str(e.get("reason", e)) for e in placed.get("errors") or []]
        return _stage_refusal("moves", errors or [str(placed.get("reason", placed))])
    moved = {str(m["reference"]) for m in moves}
    moved_tree = write_layer.load(work)
    plan = removal(before, moved_tree, moved, also_remove, remove_connected)
    root = write_layer.load(work)
    _without(root, plan)
    write_layer.save(root, work)
    drawn: dict = {}
    if traces:
        drawn = draw(str(work), traces, check_copper=False)
        if drawn.get("status") == "error" or "added" not in drawn or drawn.get("errors", True):  # a failed save lists no errors
            return _stage_refusal("traces", [str(drawn.get("reason", drawn))])
        if drawn.get("net_differences"):
            return _stage_refusal("traces", [str(drawn.get("reason"))], net_differences=drawn["net_differences"])
    origin = placed["origin_mm"]
    new_vias = _add_vias(work, vias, origin)
    final = write_layer.load(work)

    # the board before, without what goes: what is left has to match item by item
    left = write_layer.load(base)
    _without(left, plan)
    copper = decoupling_copper.of_change(src, left, final, moved)  # counts; the lists are in the file it names

    measured_before = guided_route._measure(base, drc)
    measured_after = guided_route._measure(work, drc)
    state = "refilled" if "refilled" in measured_after else "stored"  # the confirm refills the zones
    judged = _judge(measured_before, measured_after, [state], src.name)

    nets = {i.net for k, i in plan["items"].items.items() if k in plan["gone"] or k in plan["cut"]}
    nets |= {i.net for i in _pads_of(plan["items"].items, before, moved).values()}
    nets |= {v["net"] for v in new_vias} | {r["net"] for r in drawn.get("pin_tracks", [])}
    nets |= {t["net"] for t in traces if isinstance(t, dict) and t.get("net")}
    nets.discard("")
    figures_before, figures_after = _figures(before, nets), _figures(final, nets)

    answer: dict = {
        "removed": _removed_rows(plan, origin),
        "kept": [{"uuid": plan["items"].items[k].uuid, "reason": why} for k, why in plan["kept"].items()],
        "moved": _poses(before, final, [str(m["reference"]) for m in moves], origin),
        "drawn": {k: drawn[k] for k in ("added", "tracks", "pin_tracks", "duplicates_skipped") if k in drawn},
        "vias": [{**v, "at": _local(v["at"], origin)} for v in new_vias],
        **{k: v for k, v in copper.items() if k not in ("zone_refill", "zone_refill_count")},  # the confirm refills
        "drc": judged,
        "nets": {net: {"before": figures_before[net], "after": figures_after[net]} for net in sorted(nets)},
    }
    marked, corners = _marks(plan["items"], before, final, moved)
    old_tracks = {te.uuid(c) for c in before.children if not c.is_atom and c.name == "segment"}
    new_tracks = [c for c in final.children if not c.is_atom and c.name == "segment" and te.uuid(c) not in old_tracks]
    try:
        answer["picture"] = picture(src, final, new_tracks, tuple(origin), picture_dir, marked=marked, corners=corners)
    except Exception as exc:  # noqa: BLE001 - no picture is said, never passed over
        answer["picture_problem"] = f"it could not be drawn: {type(exc).__name__}: {exc}"
    unjudged = _unjudged(src)
    try:
        token = _PENDING.issue(src, {
            "out_dir": str(out_dir), "tree": final, "measured": measured_before, "unjudged": unjudged,
            "planned": write_layer.serialise(zone_refill.without_fill(write_layer.load(work)), compact=True),
        })
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "revision_token": None, "reason": str(exc)}
    why = _not_clean(judged, copper) + unjudged
    if "picture_problem" in answer:
        why.append("no picture")
    status = {"status": decoupling_copper.INCOMPLETE, "reason": "; ".join(why)} if why else {"status": "proposed"}
    return {**status, "revision_token": token, "output_pcb": str(out_dir / src.name), **answer, "frame": "board-local mm",
            "origin_mm": origin,
            "note": "nothing was written. confirm_part_move writes this as a new revision and refills the zones. " + _NOTE}


# --- the confirm ------------------------------------------------------------------------------------------------


def _write(src: Path, entry: dict, tmp: Path, fill: Any) -> Path:
    pcb = checkpoint.copy_project(src, tmp, outputs=(f"{src.parent.name}{_SUFFIX}",), skip_suffixes=(".kicad_net",),
                                  max_bytes=te._MAX_COPY_BYTES)
    write_layer.save(entry["tree"], pcb)
    if not zone_refill._copper_zones(entry["tree"]):
        return pcb
    with tempfile.TemporaryDirectory(prefix="part_move_fill_") as folder:
        scratch = checkpoint.copy_project(pcb, Path(folder) / "p", max_bytes=te._MAX_COPY_BYTES)
        fill(scratch)
        refilled = write_layer.load(scratch)
    root = write_layer.load(pcb)
    zone_refill._transplant(root, refilled)
    zone_refill._mark_fill_form(root)
    write_layer.save(root, pcb)
    return pcb


def _verify(src: Path, entry: dict, pcb: Path, drc: Any) -> dict:
    name = pcb.name
    written = write_layer.load(pcb)
    if write_layer.serialise(zone_refill.without_fill(write_layer.load(pcb)), compact=True) != entry["planned"]:
        raise checkpoint.NotVerified("CRITICAL: the board after reload is not the proposed one",
                                     [checkpoint.mismatch(name, "board without zone fill", "as proposed", "differs")])
    source = write_layer.load(src)
    ids = net_propagation.changed_ids(source, written)
    check = net_propagation.check_written(pcb, ids)
    differences = check["net_differences"]
    if not check["ok"]:
        if not differences:
            raise checkpoint.NotVerified(check["reason"], [checkpoint.mismatch(name, "nets", "compared", check["reason"])])
        old = net_propagation.source_differences(source, pcb, {d["uuid"] for d in differences})
        seen = {(d["uuid"], d["written_net"], d["kicad_net"]) for d in old}
        if new := [d for d in differences if (d["uuid"], d["written_net"], d["kicad_net"]) not in seen]:
            raise checkpoint.NotVerified(
                f"KiCad gives {len(new)} copper item(s) another net than written",
                [checkpoint.mismatch(name, d["uuid"], d["written_net"], d["kicad_net"]) for d in new])
    after = guided_route._measure(pcb, drc)
    fields: dict = {"drc": _judge(entry["measured"], after, list(after), name)}
    if differences:
        fields["net_differences"] = differences
    return fields


def confirm_part_move(pcb_path: str | Path, revision_token: str, *, fill: Any = None, drc: Any = None) -> dict:
    """Write the proposed board as a new revision, refill, read back, compare the nets and run DRC."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the part move"):
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=lambda tmp: _write(src, entry, tmp, fill or gate.kicad_refill_in_place),
        verify=lambda _tmp, pcb: _verify(src, entry, pcb, drc),
        success="applied",
        before_verified="the part move failed before a revision was verified",
        note=_KEPT,
    )
    if built["status"] != "applied":
        return built
    _PENDING.spend(revision_token)
    built["output_pcb"] = str(out_dir / src.name)
    built["note"] = _NOTE
    why = _not_clean(built["drc"], {}) + entry["unjudged"]
    if built.get("net_differences"):
        why.append("KiCad gives copper another net than the file, as on the source board (net_differences)")
    if why:
        built |= {"status": decoupling_copper.INCOMPLETE, "reason": "the revision was written, but: " + "; ".join(why)}
    return built
