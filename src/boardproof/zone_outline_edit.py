"""Edit the outline of existing copper zones, then refill (propose/confirm; GitHub issue 560).

Each edit selects one board-level copper zone (``uuid``, or ``name`` plus ``net``) and gives either the whole new
``outline`` (page millimetres), a rectangle or a circle to add or cut, or single corners to move. Several edits of one zone
apply in list order. Propose is a dry run on raw tokens. Confirm builds a new revision:

1. the unchanged board gets a fresh kicad-cli fill in a scratch copy (the baseline) and is measured;
2. the outlines are set through the write layer in a scratch copy, and ``_filled`` stores a fresh fill of that copy
   in the revision (``zone_refill``: only fill nodes are carried over, KiCad's own save never reaches the revision).

Self-check (any failure: ``ok: false``, ``write_not_verified``, nothing moved into place, the source untouched):
- every edited outline reads back from the raw ``(xy ...)`` tokens as planned, one contour, no arc;
- with the fill of all zones and the outlines of the edited ones taken out, the revision equals the source (the fill
  includes the ``filled_areas_thickness`` token of an older file, see ``zone_refill._mark_fill_form``);
- the stored fill matches a second fresh refill and is read by KiCad as stored (``zone_refill._verify``);
- kicad-cli DRC reports no error-level finding that the baseline lacks (by type and the items' uuids).

A circle is written as chords, not as an arc (issue 630, measured with kicad-cli 10.0.9): KiCad keeps an arc in a zone outline, but
its fill then came 0.5 um nearer to the middle than the radius, and the readers and the self-check here take no arc. The chords of
a cut touch the circle from outside, those of an added disc end on it.

The confirm also applies the proposals of ``zone_add_merge`` (issue 634). A plan row with ``node`` adds that zone, and one
with ``absorbs`` takes the zones named there away; both are compared as whole nodes, not only by their outline.

Unconnected items and islands are measured and reported, not refused: cutting a zone may separate copper on purpose.

Test seams ``fill`` and ``drc`` are keywords of the Python functions only; the tool layer must not expose them.
"""

from __future__ import annotations

import copy
import math
import secrets
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import board_groups, changed_copper, checkpoint, copper_width_compare, drc_compare, edge_loops, kicad_cli, net_groups, raw_geometry, rule_files, spec_check, write_layer, zone_fill_pieces, zone_refill
from boardproof import verify_board as gate
from boardproof.copper_path_check import node_layer
from boardproof.dangling_copper import net_of_uuids
from boardproof.net_groups import links_per_net
from boardproof.placement_anchor import is_locked

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: make a new proposal"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_OUT_SUFFIX = "_zone_outline"
_ACTION = "the zone outline edit (it refills the zones)"
MAX_EDITS = 100
MAX_POINTS = 500
_COORD_LIMIT = 1e5
_NUMBERS = f"finite numbers of at most {_COORD_LIMIT:.0f} mm"
_DIGITS = 6  # KiCad stores whole nanometres
_EDGE_TOL_MM = 1e-6
_CURVE_MM = 2 * edge_loops.SAMPLING_TOL_MM  # a chord lies up to the tolerance off its curve, and is widened by as much
_AREA_TOL_MM2 = 1e-6  # float noise of an area sum only
_LISTED = 50
_SHAPES = ("outline", "add_rect", "cut_rect", "add_circle", "cut_circle", "move_corners")
_RECT_KEYS = ("x", "y", "width", "height")
_CIRCLE_KEYS = ("x", "y", "radius")
_MOVE = {"from": spec_check.need(spec_check.point), "to": spec_check.need(spec_check.point)}
MAX_RADIUS_MM = 100
CHORD_MM = 0.01  # how far the ends of a chord lie outside a cut circle, or its middle inside an added one
_ROUNDING_MM = 2e-6  # more than the rounding of a corner to whole nanometres can bring a chord nearer
_SAME_CORNER_MM = 0.001

Point = tuple[float, float]

EDIT_SENTENCE = (
    "Each edit is {uuid} or {name, net} plus exactly one of outline ([[x, y], ...], the whole new contour), add_rect or "
    "cut_rect ({x, y, width, height}, x and y the corner with the smallest coordinates), add_circle or cut_circle ({x, y, radius}, "
    "x and y the middle), or move_corners ([{from: [x, y], to: [x, y]}, ...], each from a corner of the outline, all moved at once). Coordinates are page "
    "millimetres, as the zone's raw (xy ...) tokens store them. Edits of one zone apply in list order. A circle is written as "
    f"short chords, no arc: a cut keeps at least the radius from the middle and at most {CHORD_MM} mm more at its corners, an added disc stays inside the "
    "radius. To make a crude cut-out round, add_rect over the crude part first, then cut_circle; the circle must still reach the edge of the zone."
)
REFUSAL_SENTENCE = (
    "Refused: a selector that matches no zone or several; a keepout, teardrop or footprint zone, a locked zone or one in "
    "a locked group, a zone on no copper layer or with a hole; a rectangle, circle or corner move on an outline with arcs; an outline that "
    "crosses itself, leaves the board outline, or overlaps or touches the outline of a zone with the same priority and "
    "another net on a shared layer (curves are sampled: an outline within 0.01 mm of a curved board edge or of a zone "
    "with an arc may be refused too); a rectangle or circle that changes nothing, makes a hole (a circle wholly inside the zone) or splits the zone; "
    "a later edit that brings the outline back inside a cut_circle of the call; and any board whose Edge.Cuts is "
    "not one closed outer outline. Closed cut-outs inside it are accepted, and an outline may cover them."
)
CHECK_SENTENCE = (
    "The confirm refuses (ok false, nothing written) unless: every edited outline and every added zone reads back from the raw "
    "tokens as planned, and every zone merged into another is gone; nothing else but zone fill (with its filled_areas_thickness token in files older than KiCad 10) differs "
    "from the source; the stored fill matches a second kicad-cli refill and KiCad reads it with the stored outline; "
    "and kicad-cli DRC has no error-level finding that the freshly refilled source lacks (matched by type and item "
    "uuids; a zone merged into another counts as that one)."
)


class _Refusal(Exception):
    """An edit that is not applied; the message is the reason."""


# --------------------------------------------------------------------------- reading


def _child(node: Any, name: str) -> Any:
    """The node's OWN child (``find`` also returns a deeper descendant)."""
    return next((c for c in node.children if not c.is_atom and c.name == name), None)


def _ring(contour: raw_geometry.Contour) -> list[Point]:
    out: list[Point] = []
    for item in contour.items:
        if isinstance(item, raw_geometry.Arc):
            out += edge_loops.arc_points(item.start, item.mid, item.end) or [item.start, item.end]
        else:
            out.append(item)
    return out


def _is_locked_group(group: Any) -> bool:
    """``is_locked`` that tells a group named "locked" (quoted) from the bare ``locked`` atom, wherever it stands."""
    return is_locked(SimpleNamespace(children=[c for c in group.children if not c.is_atom or write_layer.atom_text(c) == "locked"]))


def _in_locked_groups(root: Any) -> set[str]:
    """The keys (``board_groups.member_key``) of every member of a locked group, members of the groups nested in it included."""
    groups = board_groups.resolve(root)
    key = board_groups.member_key  # a locked group may spell a uuid in another way than the zone or group does
    held = {key(u) for g in groups if _is_locked_group(g["node"]) for u in g["member_uuids"]}
    while True:
        more = {key(u) for g in groups if board_groups.node_keys(g["node"]) & held for u in g["member_uuids"]} - held
        if not more:
            return held
        held |= more


def _read_zones(root: Any) -> list[dict]:
    """Every copper zone, footprint zones included, from raw tokens. Raises when one cannot be read."""
    table = raw_geometry.net_table(root)
    copper = raw_geometry.copper_stack(root)
    if not copper:
        raise raw_geometry.RawGeometryError("the board has no (layers ...) table, so its copper layers are unknown")
    nodes = [c for c in root.children if not c.is_atom and c.name == "zone"]
    for fp in root.children:
        if not fp.is_atom and fp.name == "footprint":
            nodes += [c for c in fp.children if not c.is_atom and c.name == "zone"]
    in_locked_group = _in_locked_groups(root)
    zones = []
    for node, geo in zip(nodes, raw_geometry.read_zones(root), strict=True):
        priority = _child(node, "priority")
        zones.append({
            "node": node, "uuid": geo.uuid, "name": geo.name, "keepout": geo.keepout,
            "net": "" if geo.keepout else raw_geometry.net_name(node, table),
            "layers": raw_geometry.zone_copper_layers(geo.layers, copper),
            "priority": int(raw_geometry.num(priority.values[0], "zone priority")) if priority is not None else 0,
            "locked": is_locked(node), "in_locked_group": bool(board_groups.node_keys(node) & in_locked_group),
            "teardrop": gate._is_teardrop(node),
            "in_footprint": geo.footprint_uuid is not None,
            "arcs": any(isinstance(i, raw_geometry.Arc) for c in (geo.outline, *geo.holes) for i in c.items),
            "ring": _ring(geo.outline), "holes": [_ring(h) for h in geo.holes],
        })
    return zones


# --------------------------------------------------------------------------- one edit


def _num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) <= _COORD_LIMIT  # False for nan and inf


def _rounded(points: list[Point]) -> list[Point]:
    return [(round(float(x), _DIGITS) + 0.0, round(float(y), _DIGITS) + 0.0) for x, y in points]


def _checked_ring(points: list[Point]) -> list[Point]:
    ring = _rounded(points)
    if len(ring) > 1 and ring[0] == ring[-1]:
        ring.pop()  # a closed list repeats its first point
    if len(ring) < 3:
        raise _Refusal("the new outline has fewer than three points")
    if not edge_loops.ring_is_simple(ring) or abs(edge_loops.ring_area(ring)) < _AREA_TOL_MM2:
        raise _Refusal("the new outline crosses itself, repeats a point or has no area")
    return ring


def _given_outline(value: Any) -> list[Point]:
    if not isinstance(value, list) or not 3 <= len(value) <= MAX_POINTS:
        raise _Refusal(f"outline needs 3 to {MAX_POINTS} points")
    if not all(isinstance(p, (list, tuple)) and len(p) == 2 and _num(p[0]) and _num(p[1]) for p in value):
        raise _Refusal(f"every outline point must be [x, y] with {_NUMBERS}")
    return _checked_ring(value)


def _with_rect(ring: list[Point], kind: str, rect: Any) -> list[Point]:
    from shapely.geometry import box

    if not isinstance(rect, dict) or set(rect) != set(_RECT_KEYS) or not all(_num(rect[k]) for k in _RECT_KEYS):
        raise _Refusal(f"{kind} needs exactly the numbers x, y, width and height, {_NUMBERS}{spec_check.hint(rect, _RECT_KEYS)}")
    if rect["width"] <= 0 or rect["height"] <= 0:
        raise _Refusal(f"{kind} width and height must be positive")
    return _combined(ring, kind, "rectangle", box(rect["x"], rect["y"], rect["x"] + rect["width"], rect["y"] + rect["height"]))


def _with_circle(ring: list[Point], kind: str, circle: Any) -> list[Point]:
    from shapely.geometry import Polygon

    if not isinstance(circle, dict) or set(circle) != set(_CIRCLE_KEYS) or not all(_num(circle[k]) for k in _CIRCLE_KEYS):
        raise _Refusal(f"{kind} needs exactly the numbers x, y and radius, {_NUMBERS}{spec_check.hint(circle, _CIRCLE_KEYS)}")
    x, y, radius = (float(circle[k]) for k in _CIRCLE_KEYS)
    if not 0 < radius <= MAX_RADIUS_MM:
        raise _Refusal(f"{kind} radius must be above 0 and at most {MAX_RADIUS_MM} mm")
    count = max(4, 4 * math.ceil(math.pi / 4 / math.acos(radius / (radius + CHORD_MM))))
    cut = kind == "cut_circle"
    # Cut: every chord touches the circle from outside, the first with its middle at angle 0. Added: every corner lies on the circle.
    reach = (radius + _ROUNDING_MM) / math.cos(math.pi / count) if cut else max(radius - _ROUNDING_MM, radius / 2)
    angles = [2 * math.pi * (k + (0.5 if cut else 0)) / count for k in range(count)]
    return _combined(ring, kind, "circle", Polygon([(x + reach * math.cos(a), y + reach * math.sin(a)) for a in angles]))


def _combined(ring: list[Point], kind: str, what: str, shape: Any) -> list[Point]:
    """The outline with ``shape`` added or cut (``kind`` says which), or the reason why that is no outline."""
    from shapely.geometry import Polygon

    zone = Polygon(ring)
    if not zone.is_valid:
        raise _Refusal(f"the zone's present outline crosses itself: give the whole new outline instead of a {what}")
    adds = kind.startswith("add_")
    result = zone.union(shape) if adds else zone.difference(shape)
    if abs(result.area - zone.area) < _AREA_TOL_MM2:
        raise _Refusal(f"{kind} changes nothing: the zone's area would change by less than {_AREA_TOL_MM2:.6f} mm2")
    if result.is_empty:
        raise _Refusal(f"{kind} removes the whole zone")
    if result.geom_type != "Polygon":
        raise _Refusal(f"the {what} does not share an edge or area with the zone" if adds else f"{kind} splits the zone into several parts")
    if result.interiors:
        raise _Refusal(f"{kind} would make a hole in the zone, which this tool does not write")
    corners = [(round(px, _DIGITS), round(py, _DIGITS)) for px, py in result.exterior.coords]
    return _checked_ring([p for i, p in enumerate(corners) if i == 0 or p != corners[i - 1]])  # an edge can meet a chord within a nanometre of its end


def _with_moved_corners(ring: list[Point], moves: Any) -> list[Point]:
    if problem := spec_check.problems(moves, _MOVE, "move_corners"):
        raise _Refusal(problem)
    if not all(_num(v) for m in moves for v in (*m["from"], *m["to"])):
        raise _Refusal(f"move_corners needs {_NUMBERS}")
    out, taken = list(ring), set()
    for move in moves:
        x, y = move["from"]
        hits = [i for i, p in enumerate(ring) if math.dist(p, (x, y)) <= _SAME_CORNER_MM]
        if len(hits) != 1:
            near = min(ring, key=lambda p: math.dist(p, (x, y)))
            raise _Refusal(f"{len(hits)} corners of the outline are within {_SAME_CORNER_MM} mm of ({x}, {y})" if hits else
                           f"no corner of the outline is at ({x}, {y}); the nearest is ({near[0]}, {near[1]})")
        if hits[0] in taken:
            raise _Refusal(f"the corner at ({x}, {y}) is named twice in move_corners")
        taken.add(hits[0])
        out[hits[0]] = tuple(move["to"])
    moved = _checked_ring(out)
    if moved == _rounded(ring):
        raise _Refusal("move_corners changes nothing")
    return moved


def _select(zones: list[dict], edit: dict) -> dict:
    by_uuid = "uuid" in edit
    if by_uuid == ("name" in edit or "net" in edit) or (not by_uuid and not ("name" in edit and "net" in edit)):
        raise _Refusal("select the zone by uuid, or by name and net together")
    keys = ("uuid",) if by_uuid else ("name", "net")
    if not all(isinstance(edit[k], str) and edit[k] for k in keys):
        raise _Refusal(f"{' and '.join(keys)} must be non-empty text")
    hits = [z for z in zones if all(z[k] == edit[k] for k in keys)]
    if len(hits) != 1:
        found = f" (uuids {', '.join(z['uuid'] or '?' for z in hits)})" if hits else ""
        raise _Refusal(f"{len(hits)} zones match {({k: edit[k] for k in keys})}{found}; exactly one is needed")
    zone = hits[0]
    for bad, why in (
        (zone["keepout"], "it is a keepout: use propose_keepouts_and_slots"),
        (zone["teardrop"], "it is a teardrop, which KiCad regenerates"),
        (zone["in_footprint"], "it belongs to a footprint"),
        (zone["locked"], "it is locked"),
        (zone["in_locked_group"], "it is in a locked group"),
        (not zone["layers"], "it is on no copper layer"),
        (not zone["uuid"], "it has no uuid, so its fill cannot be matched"),
        (bool(zone["holes"]), "it has a hole (a second polygon), which this tool does not write"),
    ):
        if bad:
            raise _Refusal(f"zone {zone['uuid'] or zone['name'] or '?'} is not edited: {why}")
    return zone


def _apply(zones: list[dict], edit: Any, rings: dict[str, list[Point]], cuts: dict[str, list[dict]]) -> None:
    """Sets the zone's outline in ``rings``; ``cuts`` collects the circles cut from it."""
    if not isinstance(edit, dict):
        raise _Refusal("each edit must be an object")
    if unknown := spec_check.unknown(edit, ("uuid", "name", "net", *_SHAPES)):
        raise _Refusal(unknown)
    shapes = [k for k in _SHAPES if k in edit]
    if len(shapes) != 1:
        raise _Refusal(f"give exactly one of {', '.join(_SHAPES)}")
    zone, kind = _select(zones, edit), shapes[0]
    if kind == "outline":
        rings[zone["uuid"]] = _given_outline(edit[kind])
        return
    if zone["arcs"] and zone["uuid"] not in rings:
        raise _Refusal(f"zone {zone['uuid']} has an arc in its outline: give the whole new outline instead of {kind}")
    ring = rings.get(zone["uuid"], zone["ring"])
    if kind == "move_corners":
        rings[zone["uuid"]] = _with_moved_corners(ring, edit[kind])
    elif kind in ("add_circle", "cut_circle"):
        rings[zone["uuid"]] = _with_circle(ring, kind, edit[kind])
        if kind == "cut_circle":
            cuts.setdefault(zone["uuid"], []).append(dict(edit[kind]))
    else:
        rings[zone["uuid"]] = _with_rect(ring, kind, edit[kind])


def _measured_cuts(ring: list[Point], cuts: list[dict]) -> list[dict]:
    """Each cut circle with the distance of the planned zone from its middle, refused where that is below the radius."""
    from shapely.geometry import Point as Dot
    from shapely.geometry import Polygon

    out = []
    for cut in cuts:
        gap = Polygon(ring).distance(Dot(cut["x"], cut["y"]))
        if gap < cut["radius"]:
            raise _Refusal(f"a later edit brings the outline back to {round(gap, 4)} mm from the middle of cut_circle {cut}")
        out.append(cut | {"nearest_mm": round(gap, _DIGITS)})
    return out


# --------------------------------------------------------------------------- the plan


def _board_shape(root: Any) -> tuple[Any, bool]:
    """``(polygon, curved)``: the area inside the outer board outline. A curve is read as chords that lie up to
    ``SAMPLING_TOL_MM`` to either side of the board, so a band of that width along each curve is left out: what the
    polygon covers is on the board. A straight edge may be reached (``_EDGE_TOL_MM`` is float noise only)."""
    from shapely.geometry import LineString, Polygon
    from shapely.ops import unary_union

    outline = edge_loops.classify(root)
    if outline.outer is None or outline.problems:
        raise _Refusal("whether the new outline stays on the board is unknown, because Edge.Cuts is not one closed outline: "
                       + "; ".join(outline.problems))
    board = Polygon(outline.outer.points).buffer(_EDGE_TOL_MM)
    bands = []
    for node in outline.outer.nodes:
        if node.name == "gr_rect":  # its straight sides are exact; only the arcs of rounded corners are chords
            ends = [edge_loops._xy(node, name) for name in ("start", "end")]
            rounded = raw_geometry.rounded_corners(node, *ends)
            bands += [LineString(edge_loops.arc_points(a.start, a.mid, a.end)).buffer(edge_loops.SAMPLING_TOL_MM)
                      for a in (rounded[1] if rounded else ())]
        elif node.name not in ("gr_line", "gr_poly"):
            points, _closed, _problem = edge_loops._item(node)  # a circle's closing chord lies on the board: no band needed
            bands.append(LineString(points).buffer(edge_loops.SAMPLING_TOL_MM))
    return board.difference(unary_union(bands)) if bands else board, bool(bands)


def _label(zone: dict) -> str:
    return f"{zone['uuid'] or '?'} ({zone['name'] or 'no name'}, net {zone['net'] or 'none'})"


def _shape(zone: dict, rings: dict[str, list[Point]]) -> Any:
    """The area inside the zone's outline, the planned one where ``rings`` has it."""
    from shapely import make_valid
    from shapely.geometry import Polygon

    ring = rings.get(zone["uuid"]) if not zone["in_footprint"] else None
    if ring:
        return make_valid(Polygon(ring))
    present = make_valid(Polygon(zone["ring"], zone["holes"]))
    return present.buffer(edge_loops.SAMPLING_TOL_MM) if zone["arcs"] else present  # its arcs are read as chords


def _conflicts(zones: list[dict], rings: dict[str, list[Point]], board: Any, curved: bool) -> list[str]:
    from shapely import make_valid
    from shapely.geometry import Polygon

    found = []
    for zone in (z for z in zones if z["uuid"] in rings and not z["keepout"]):
        mine = _shape(zone, rings)
        if not board.covers(mine):
            was = "" if zone.get("added") or board.covers(make_valid(Polygon(zone["ring"]))) else " (its present outline already does)"
            near = f" or comes within {_CURVE_MM} mm of a curved edge of it" if curved else ""
            found.append(f"the new outline of zone {_label(zone)} leaves the board outline{near}{was}")
        for other in zones:
            if other is zone or other["keepout"] or other["net"] == zone["net"] or other["priority"] != zone["priority"]:
                continue
            shared = [la for la in zone["layers"] if la in other["layers"]]
            if shared and mine.intersects(_shape(other, rings)):
                near = f" or comes within {_CURVE_MM} mm of" if other["arcs"] and other["uuid"] not in rings else ""
                found.append(f"the new outline of zone {_label(zone)} meets{near} zone {_label(other)}, which has the same "
                             f"priority {zone['priority']}, on {', '.join(shared)}")
    return found


def _zones_told_apart(root: Any) -> list[dict]:
    """``_read_zones``, refused when the confirm could not match every fill by uuid."""
    zones = _read_zones(root)
    repeated = zone_refill._duplicates([z["uuid"] for z in zones if z["uuid"] and not z["keepout"]])
    if repeated:
        raise _Refusal(f"several copper zones share a uuid ({', '.join(repeated)}): the fill cannot be matched by uuid")
    return zones


def _plan(root: Any, edits: Any) -> list[dict]:
    """The planned zones, or ``_Refusal`` with every reason found."""
    if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDITS:
        raise _Refusal(f"edits must be a list of 1 to {MAX_EDITS} edits")
    zones = _zones_told_apart(root)
    rings: dict[str, list[Point]] = {}
    cuts: dict[str, list[dict]] = {}
    problems = []
    for i, edit in enumerate(edits):
        try:
            _apply(zones, edit, rings, cuts)
        except _Refusal as exc:
            problems.append(f"edit {i}: {exc}")
    for uid, circles in () if problems else cuts.items():
        try:
            cuts[uid] = _measured_cuts(rings[uid], circles)
        except _Refusal as exc:
            problems.append(f"zone {uid}: {exc}")
    problems = problems or _conflicts(zones, rings, *_board_shape(root))
    if problems:
        raise _Refusal("; ".join(problems))
    return [
        {"uuid": z["uuid"], "name": z["name"], "net": z["net"], "layers": z["layers"], "priority": z["priority"],
         "outline_before": [list(p) for p in z["ring"]], "outline_after": [list(p) for p in rings[z["uuid"]]],
         "outline_area_mm2": {"before": round(abs(edge_loops.ring_area(z["ring"])), 4),
                              "after": round(abs(edge_loops.ring_area(rings[z["uuid"]])), 4)},
         **({"cut_circles": cuts[z["uuid"]]} if z["uuid"] in cuts else {})}
        for z in zones if z["uuid"] in rings and not z["keepout"]
    ]


@drc_compare.names_checks_off(links=True)
@checkpoint.reads_before_issue
def propose_zone_outline_edits(pcb_path: str | Path, edits: list[dict], output_dir: str | Path | None = None) -> dict:
    """Dry run: check every edit against the raw board and list the planned outlines. Writes nothing."""
    return _propose(pcb_path, output_dir, lambda root: _plan(root, edits))


def _propose(pcb_path: str | Path, output_dir: str | Path | None, planned: Any) -> dict:
    """The dry run round ``planned(root)``, which gives the plan or raises ``_Refusal``."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "revision_token": None, "reason": f"file not found: {pcb_path}"}
    if refused := rule_files.refusal(src, _ACTION):
        return {**refused, "revision_token": None}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, _OUT_SUFFIX)
    problem = checkpoint.output_dir_problem(src, out_dir, what="the zone edit")
    if problem:
        return {"status": "error", "revision_token": None, "reason": problem}
    try:
        plan = planned(write_layer.load(src))
    except _Refusal as exc:
        return {"status": "refused", "revision_token": None, "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - an unreadable board is never planned on
        return {"status": "incomplete", "revision_token": None, "reason": f"could not read the board: {exc}"}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "plan": plan})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "revision_token": None, "reason": str(exc)}
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name), "zones": [{k: v for k, v in z.items() if k != "node"} for z in plan],
            "note": "creates a new board revision; the original is untouched. The fill is not computed yet: "
                    "confirm_zone_outline_edits applies the edit, refills and reports the fill."}


# --------------------------------------------------------------------------- the revision


def _filled(src: Path, dest: Path, fill: Any) -> Path:
    """A copy of the project of ``src`` at ``dest`` with a fresh kicad-cli fill stored: the only place this module refills."""
    return zone_refill._write(src, dest, fill)


def _prepared(src: Path, dest: Path, plan: list[dict]) -> Path:
    """A copy of the project of ``src`` at ``dest`` with the planned outlines set, ready for ``_filled``."""
    pcb = checkpoint.copy_project(src, dest, max_bytes=_MAX_COPY_BYTES)
    root = write_layer.load(pcb)
    nodes = gate._zone_nodes(root)
    for z in plan:
        if "node" in z:
            root.append(write_layer.parse_string(z["node"]))
        else:
            _set_outline(nodes[z["uuid"]], z["outline_after"])
    gone = [nodes[uid] for z in plan for uid in z.get("absorbs", ())]
    root.children[:] = [c for c in root.children if not any(c is g for g in gone)]
    write_layer.save(root, pcb)
    return pcb


def _set_outline(zone: Any, ring: list[list[float]]) -> None:
    num = write_layer.number
    pts = SExp.list("pts", *(SExp.list("xy", num(x), num(y)) for x, y in ring))
    index = next(i for i, c in enumerate(zone.children) if not c.is_atom and c.name == "polygon")
    zone.children[index] = SExp.list("polygon", pts)


def _fill_areas(root: Any) -> dict[tuple[str, str], float]:
    """``(zone uuid, layer) -> mm2`` of the stored fill (KiCad stores fractured rings: the shoelace sum is the area)."""
    out: dict[tuple[str, str], float] = {}
    for uid, node in gate._zone_nodes(root).items():
        for poly in node.find_all("filled_polygon"):
            ring = [(float(p.values[0]), float(p.values[1])) for p in poly.find("pts").find_all("xy")]
            key = (uid, node_layer(poly))
            out[key] = out.get(key, 0.0) + abs(edge_loops.ring_area(ring))
    return out


def _islands(pcb: Path, nets: list[str], on_board: list[str] | None = None) -> dict:
    """Fill pieces of the edited nets (``on_board``: those with a zone in ``pcb``, None: all) that no via and no through-hole pad links to another layer."""
    if not nets:
        return {"status": "not_checked", "count": None, "reasons": ["the edited zones have no net"]}
    if on_board == []:
        return {"status": "listed", "count": 0, "items": []}  # none of the nets has a zone yet, so there is no fill
    found = zone_fill_pieces.find_zone_fill_pieces(pcb, nets if on_board is None else on_board, detail=True)
    if found["status"] != "listed":
        return {"status": "incomplete", "count": None, "reasons": found.get("incomplete_reasons") or [found.get("reason", found["status"])]}
    items = [{k: p[k] for k in ("net", "layer", "area_mm2", "pads", "island", "box")} for p in found["pieces"] if p["island"]]
    return {"status": "listed", "count": len(items), "items": items[:_LISTED]}


def _measure(pcb: Path, nets: list[str], drc: Any) -> dict:
    root = write_layer.load(pcb)
    report = (drc or kicad_cli.run_drc)(pcb)
    known = net_of_uuids(root, raw_geometry.net_table(root))
    unconnected = links_per_net(report, root, known, pcb.name)
    drc_compare.refuse_cut_lists(report, pcb, kinds=("unconnected_items",))
    # An item counts by its uuid, because an edited zone reports another position.
    errors = drc_compare.judged_run(report, pcb, root, by_uuid=True)
    zoned = {raw_geometry.net_name(node, raw_geometry.net_table(root)) for node in gate._zone_nodes(root).values()}
    return {"areas": _fill_areas(root), "errors": errors,
            "unconnected": unconnected, "groups": net_groups.groups_of(root, unconnected), "islands": _islands(pcb, nets, [n for n in nets if n in zoned])}


def _new_zone_links(pcb: Path, plan: list[dict]) -> dict[str, dict]:
    """What the stored fill of each added zone touches: pads and vias of its net, pads whose outline on the layer is only known by
    a box (``unclear_pads``), and the layers of the zone without any fill."""
    new = {p["uuid"]: p for p in plan if "node" in p}
    if not new:
        return {}
    items, _named, _layers = changed_copper._read_items(write_layer.load(pcb), [])
    out = {}
    for uid, p in new.items():
        fills = items[uid].shapes
        found: dict[str, set] = {"pad": set(), "via": set(), "unclear": set()}
        for other in items.values():
            if other.kind in ("pad", "via") and other.net == p["net"]:
                on = {la for la, core, r in other.shapes for lb, fill, _r in fills if la == lb and core.distance(fill) <= r + _EDGE_TOL_MM}
                if on:
                    found["unclear" if on <= other.boxed else other.kind].add(other.owner or other.uuid)
        out[uid] = {"pads": len(found["pad"]), "vias": len(found["via"]), "unclear_pads": sorted(found["unclear"]),
                    "layers_without_fill": [la for la in p["layers"] if la not in {lb for lb, _f, _r in fills}]}
    return out


def _to_check(p: dict, links: dict) -> str:
    """Why an added zone may not be what was wanted, or ""."""
    if len(links["layers_without_fill"]) == len(p["layers"]):
        return "it has no fill on any of its layers"
    why = [f"it has no fill on {', '.join(links['layers_without_fill'])}"] if links["layers_without_fill"] else []
    if not links["pads"] and not links["vias"]:
        why.append("its fill touches no pad and no via of its net" + (f" for certain (not known for {', '.join(links['unclear_pads'])})" if links["unclear_pads"] else ""))
    return "; ".join(why)


def _write(src: Path, plan: list[dict], tmp: Path, fill: Any, drc: Any) -> dict:
    nets = sorted({z["net"] for z in plan if z["net"]})
    with tempfile.TemporaryDirectory(prefix="boardproof-zone-outline-") as scratch:
        # A random folder name: zone_refill leaves a top-level "<folder>_refilled" out of its copy.
        work = Path(scratch) / secrets.token_hex(8)
        before = _measure(_filled(_prepared(src, work / f"s{work.name}", []), work / "baseline", fill), nets, drc)
        edited = _prepared(src, work / f"e{work.name}", plan)
        pcb = _filled(edited, tmp, fill)
        # Proves the stored fill against the edited copy, which is gone after this block; ``_verify`` then proves
        # the revision against the source.
        return {"pcb": pcb, "before": before, "nets": nets, "fill_check": _fill_check(edited, pcb, fill)}


def _fill_check(edited: Path, pcb: Path, fill: Any) -> checkpoint.NotVerified | None:
    try:
        zone_refill._verify(edited, pcb, fill)
    except checkpoint.NotVerified as exc:
        return exc  # raised by the verify step, where it becomes write_not_verified
    return None


def _without_edited(pcb: Path, plan: list[dict]) -> str:
    """The board's text without any zone fill, the outlines of the edited zones, and the zones added or taken away."""
    root = zone_refill.without_fill(write_layer.load(pcb))
    nodes = gate._zone_nodes(root)
    whole = {p["uuid"] for p in plan if "node" in p} | {uid for p in plan for uid in p.get("absorbs", ())}
    root.children[:] = [c for c in root.children if not any(c is nodes.get(uid) for uid in whole)]
    edited = {p["uuid"] for p in plan} - whole
    for uid, node in nodes.items():
        if uid in edited:
            node.children[:] = [c for c in node.children if c.is_atom or c.name != "polygon"]
    return write_layer.serialise(root, compact=True)


def _wrong_zones(board: Any, name: str, plan: list[dict]) -> list[dict]:
    """Every added zone whose tokens are not the planned ones, and every absorbed zone that is still there. ``board``, the raw tree of
    the written file, is only read: the fill is left out of a copy of the zone."""
    nodes = gate._zone_nodes(board)
    wrong = []
    for p in plan:
        if "node" in p:
            read = (write_layer.serialise(zone_refill.without_fill(copy.deepcopy(nodes[p["uuid"]])), compact=True)
                    if p["uuid"] in nodes else None)
            if read != p["node"]:
                wrong.append(checkpoint.mismatch(name, f"added zone {p['uuid']}", p["node"], read))
        wrong += [checkpoint.mismatch(name, f"zone {uid}", f"merged into {p['uuid']}", "still there") for uid in p.get("absorbs", ()) if uid in nodes]
    return wrong


def _as_merged(run: dict, plan: list[dict]) -> dict:
    """A ``judged_run`` by uuid in which each absorbed zone goes by the uuid of the zone it is merged into, so that a finding it had is
    not new on that zone. The findings keep their number: one old finding excuses one."""
    stays = {uid: p["uuid"] for p in plan for uid in p.get("absorbs", ())}
    if not stays:
        return run
    return run | {"violations": [v | {"items": [i | {"description": stays.get(i.get("description"), i.get("description"))} for i in v["items"]]}
                                 if isinstance(v, dict) and isinstance(v.get("items"), list) else v for v in run["violations"]]}


def _verify(src: Path, plan: list[dict], state: dict, drc: Any) -> dict:
    pcb: Path = state["pcb"]
    mm = checkpoint.mismatch
    try:
        written = write_layer.load(pcb)  # for the two checks that only read it; ``_without_edited`` strips a tree of its own
        zones = {z["uuid"]: z for z in _read_zones(written) if not z["keepout"]}
        wrong = []
        for p in plan:
            got = zones.get(p["uuid"])
            read = None if got is None or got["arcs"] or got["holes"] else [list(q) for q in got["ring"]]
            if read != p["outline_after"]:
                wrong.append(mm(pcb.name, f"outline of zone {p['uuid']}", p["outline_after"], read))
        wrong += _wrong_zones(written, pcb.name, plan)
        del written
        rest_differs = _without_edited(pcb, plan) != _without_edited(src, plan)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"CRITICAL: the written board failed to re-read: {exc}",
                                     [mm(pcb.name, "board", "a board that parses", str(exc))]) from exc
    if wrong:
        raise checkpoint.NotVerified(f"CRITICAL: {len(wrong)} zone(s) do not read back as planned", wrong)
    if rest_differs:
        raise checkpoint.NotVerified("CRITICAL: something other than the planned outlines and the zone fill changed",
                                     [mm(pcb.name, "board without fill and edited outlines", "equal to the original", "differs")])
    if state["fill_check"] is not None:
        raise state["fill_check"]
    try:
        after = _measure(pcb, state["nets"], drc)
        links = _new_zone_links(pcb, plan)
    except (checkpoint.NotVerified, checkpoint.Failed):
        raise
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.Failed("incomplete", f"the revision could not be measured, so none was written: {exc}") from exc
    before = state["before"]
    new = drc_compare.new_findings(_as_merged(before["errors"], plan), after["errors"], pcb.name)
    if new:
        raise checkpoint.NotVerified(f"CRITICAL: {drc_compare.new_finding_reason(new)}; refused",
                                     drc_compare.new_finding_mismatches(new, pcb.name))
    return _report(plan, zones, before, after, links)


def _report(plan: list[dict], zones: dict[str, dict], before: dict, after: dict, links: dict[str, dict]) -> dict:
    def change(layer: str, *uids: str) -> dict:
        return {side: round(sum(m["areas"].get((uid, layer), 0.0) for uid in uids), 4) for side, m in (("before", before), ("after", after))}

    edited = {uid for p in plan for uid in (p["uuid"], *p.get("absorbs", ()))}
    check = [{"uuid": p["uuid"], "name": p["name"], "net": p["net"], "reason": why}
             for p in plan if p["uuid"] in links and (why := _to_check(p, links[p["uuid"]]))]
    others = []
    for uid, layer in sorted(set(before["areas"]) | set(after["areas"])):
        fill = change(layer, uid)
        if uid not in edited and fill["before"] != fill["after"]:
            others.append({"uuid": uid, "name": zones[uid]["name"], "net": zones[uid]["net"], "layer": layer, "fill_area_mm2": fill,
                           "fill_lost_mm2": round(max(0.0, fill["before"] - fill["after"]), 4)})
    counts = {n: {"before": before["unconnected"].get(n, 0), "after": after["unconnected"].get(n, 0)}
              for n in sorted(set(before["unconnected"]) | set(after["unconnected"]))}
    changed = {n: c for n, c in counts.items() if c["before"] != c["after"]}
    rose = [n for n, c in changed.items() if c["after"] > c["before"]]
    opened = [{"net": o["net"], "link": o["text"]} for o in net_groups.opened(before["groups"], after["groups"]) if o["net"] not in rose]
    return {
        "zones": [{k: p[k] for k in ("uuid", "name", "net", "layers", "action", "absorbs", "outline_after", "outline_area_mm2", "cut_circles") if k in p}
                  | {"fill_area_mm2": {la: change(la, p["uuid"], *p.get("absorbs", ())) for la in p["layers"]}}
                  | ({"connected": links[p["uuid"]]} if p["uuid"] in links else {}) for p in plan],
        **({"new_zones_to_check": check} if check else {}),
        "other_zones_changed": {"count": len(others), "items": others[:_LISTED]},
        "islands": {"before": before["islands"], "after": after["islands"]},
        "unconnected_changed": changed,
        "unconnected_total": {"before": sum(before["unconnected"].values()), "after": sum(after["unconnected"].values())},
        **({"warning": f"unconnected items rose on {', '.join(rose)}: the edit separates copper that the zone joined"} if rose else {}),
        **({"unconnected_opened": {"nets": sorted({o["net"] for o in opened}), "items": opened[:_LISTED], "note":
                                   "the number of open links did not rise there because others closed; an entry that says cannot be compared is not proven either way"}} if opened else {}),
    }


@drc_compare.names_checks_off(links=True)
def confirm_zone_outline_edits(pcb_path: str | Path, revision_token: str, width_paths: dict | None = None, *, fill: Any = None, drc: Any = None) -> dict:
    """Apply a proposal onto a new revision, refill, reload and verify before it is moved into place. ``width_paths``:
    ``copper_width_compare.revision_widths``."""
    if problem := copper_width_compare.width_paths_problem(width_paths):
        return {"status": "error", "reason": problem, "note": copper_width_compare.NOT_USED}
    fill = fill or gate.kicad_refill_in_place
    src = Path(pcb_path)
    if refused := rule_files.refusal(src, _ACTION):
        return refused
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir, plan = Path(entry["out_dir"]), entry["plan"]
    problem = checkpoint.output_dir_problem(src, out_dir, what="the zone edit")
    if problem:
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=lambda tmp: _write(src, plan, tmp, fill, drc),
        verify=lambda _tmp, state: _verify(src, plan, state, drc),
        success="edited", before_verified="the zone edit failed before a revision was verified", note=_KEPT)
    if built["status"] == "edited":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["note"] = ("before is the source with a fresh kicad-cli fill, after is the revision; unconnected items are counted "
                         "per net. This is not a routing or done claim: only verify_board produces one.")
        built |= copper_width_compare.revision_widths(src, revision_token, out_dir / src.name, width_paths, fill, max_bytes=_MAX_COPY_BYTES)
    return built
