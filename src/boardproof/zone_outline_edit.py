"""Edit the outline of existing copper zones, then refill (propose/confirm; GitHub issue 560).

Each edit selects one board-level copper zone (``uuid``, or ``name`` plus ``net``) and gives either the whole new
``outline`` (page millimetres) or a rectangle to add (``add_rect``) or cut (``cut_rect``). Several edits of one zone
apply in list order. Propose is a dry run on raw tokens. Confirm builds a new revision:

1. the unchanged board gets a fresh kicad-cli fill in a scratch copy (the baseline) and is measured;
2. the outlines are set through the write layer in a scratch copy, and ``_filled`` stores a fresh fill of that copy
   in the revision (``zone_refill``: only fill nodes are carried over, KiCad's own save never reaches the revision).

Self-check (any failure: ``ok: false``, ``write_not_verified``, nothing moved into place, the source untouched):
- every edited outline reads back from the raw ``(xy ...)`` tokens as planned, one contour, no arc;
- with the fill of all zones and the outlines of the edited ones taken out, the revision equals the source (the fill
  includes the ``filled_areas_thickness`` token of an older file, see ``_mark_fill_form``);
- the stored fill matches a second fresh refill (``zone_refill._verify``);
- kicad-cli DRC reports no error-level finding that the baseline lacks (by type and the items' uuids).

Unconnected items and islands are measured and reported, not refused: cutting a zone may separate copper on purpose.

Test seams ``fill`` and ``drc`` are keywords of the Python functions only; the tool layer must not expose them.
"""

from __future__ import annotations

import re
import secrets
import tempfile
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import board_groups, checkpoint, edge_loops, kicad_cli, raw_geometry, rule_files, write_layer, zone_fill_pieces, zone_refill
from boardproof import verify_board as gate
from boardproof.copper_path_check import node_layer
from boardproof.dangling_copper import net_of_uuids
from boardproof.placement_anchor import is_locked
from boardproof.schematic_readability import _ESCAPES

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_zone_outline_edits"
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
_KICAD10_FILE = 20260206  # the first file version measured to need no filled_areas_thickness token
_AREA_TOL_MM2 = 1e-6  # float noise of an area sum only
_LISTED = 50
_SHAPES = ("outline", "add_rect", "cut_rect")
_RECT_KEYS = ("x", "y", "width", "height")

_ESCAPE = re.compile("|".join(map(re.escape, _ESCAPES)))

Point = tuple[float, float]

EDIT_SENTENCE = (
    "Each edit is {uuid} or {name, net} plus exactly one of outline ([[x, y], ...], the whole new contour), add_rect or "
    "cut_rect ({x, y, width, height}, x and y the corner with the smallest coordinates). Coordinates are page "
    "millimetres, as the zone's raw (xy ...) tokens store them. Edits of one zone apply in list order."
)
REFUSAL_SENTENCE = (
    "Refused: a selector that matches no zone or several; a keepout, teardrop or footprint zone, a locked zone or one in "
    "a locked group, a zone on no copper layer or with a hole; a rectangle on an outline with arcs; an outline that "
    "crosses itself, leaves the board outline, or overlaps or touches the outline of a zone with the same priority and "
    "another net on a shared layer (curves are sampled: an outline within 0.01 mm of a curved board edge or of a zone "
    "with an arc may be refused too); a rectangle that changes nothing, makes a hole or splits the zone; and any board whose Edge.Cuts is "
    "not one closed outer outline. Closed cut-outs inside it are accepted, and an outline may cover them."
)
CHECK_SENTENCE = (
    "The confirm refuses (ok false, nothing written) unless: every edited outline reads back from the raw tokens as "
    "planned; nothing else but zone fill (with its filled_areas_thickness token in files older than KiCad 10) differs "
    "from the source; the stored fill matches a second kicad-cli refill; "
    "and kicad-cli DRC has no error-level finding that the freshly refilled source lacks (matched by type and item "
    "uuids)."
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
    """The uuids of every member of a locked group, members of the groups nested in it included."""
    groups = board_groups.resolve(root)
    held = {u for g in groups if _is_locked_group(g["node"]) for u in board_groups._members(g["node"])}
    while True:
        more = {u for g in groups if g["uuid"] in held for u in board_groups._members(g["node"])} - held
        if not more:
            return held
        held |= more


def _read_zones(root: Any) -> list[dict]:
    """Every copper zone, footprint zones included, from raw tokens. Raises when one cannot be read."""
    table = raw_geometry.net_table(root)
    copper = [name for name, _user in raw_geometry.board_copper_layers(root) or ()]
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
            "layers": zone_fill_pieces._zone_layers(geo.layers, copper),
            "priority": int(raw_geometry.num(priority.values[0], "zone priority")) if priority is not None else 0,
            "locked": is_locked(node), "in_locked_group": bool(geo.uuid) and geo.uuid in in_locked_group,
            "teardrop": any(a.find("teardrop") is not None for a in node.find_all("attr")),
            "in_footprint": geo.footprint_uuid is not None,
            "arcs": any(isinstance(i, raw_geometry.Arc) for c in (geo.outline, *geo.holes) for i in c.items),
            "ring": _ring(geo.outline), "holes": [_ring(h) for h in geo.holes],
        })
    return zones


# --------------------------------------------------------------------------- one edit


def _num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) <= _COORD_LIMIT  # False for nan and inf


def _checked_ring(points: list[Point]) -> list[Point]:
    ring = [(round(float(x), _DIGITS) + 0.0, round(float(y), _DIGITS) + 0.0) for x, y in points]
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
    from shapely.geometry import Polygon, box

    if not isinstance(rect, dict) or set(rect) != set(_RECT_KEYS) or not all(_num(rect[k]) for k in _RECT_KEYS):
        raise _Refusal(f"{kind} needs exactly the numbers x, y, width and height, {_NUMBERS}")
    if rect["width"] <= 0 or rect["height"] <= 0:
        raise _Refusal(f"{kind} width and height must be positive")
    zone = Polygon(ring)
    if not zone.is_valid:
        raise _Refusal("the zone's present outline crosses itself: give the whole new outline instead of a rectangle")
    shape = box(rect["x"], rect["y"], rect["x"] + rect["width"], rect["y"] + rect["height"])
    result = zone.union(shape) if kind == "add_rect" else zone.difference(shape)
    if abs(result.area - zone.area) < _AREA_TOL_MM2:
        raise _Refusal(f"{kind} changes nothing: the zone's area would change by less than {_AREA_TOL_MM2:.6f} mm2")
    if result.is_empty:
        raise _Refusal("cut_rect removes the whole zone")
    if result.geom_type != "Polygon":
        raise _Refusal("the rectangle does not share an edge or area with the zone" if kind == "add_rect" else "cut_rect splits the zone into several parts")
    if result.interiors:
        raise _Refusal(f"{kind} would make a hole in the zone, which this tool does not write")
    return _checked_ring(list(result.exterior.coords))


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


def _apply(zones: list[dict], edit: Any, rings: dict[str, list[Point]]) -> None:
    if not isinstance(edit, dict):
        raise _Refusal("each edit must be an object")
    unknown = set(edit) - {"uuid", "name", "net", *_SHAPES}
    if unknown:
        raise _Refusal(f"unknown key(s) {sorted(map(str, unknown))}")
    shapes = [k for k in _SHAPES if k in edit]
    if len(shapes) != 1:
        raise _Refusal(f"give exactly one of {', '.join(_SHAPES)}")
    zone, kind = _select(zones, edit), shapes[0]
    if kind == "outline":
        rings[zone["uuid"]] = _given_outline(edit[kind])
        return
    if zone["arcs"] and zone["uuid"] not in rings:
        raise _Refusal(f"zone {zone['uuid']} has an arc in its outline: give the whole new outline instead of a rectangle")
    rings[zone["uuid"]] = _with_rect(rings.get(zone["uuid"], zone["ring"]), kind, edit[kind])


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
        if node.name not in ("gr_line", "gr_rect", "gr_poly"):
            points, _closed, _problem = edge_loops._item(node)  # a circle's closing chord lies on the board: no band needed
            bands.append(LineString(points).buffer(edge_loops.SAMPLING_TOL_MM))
    return board.difference(unary_union(bands)) if bands else board, bool(bands)


def _label(zone: dict) -> str:
    return f"{zone['uuid'] or '?'} ({zone['name'] or 'no name'}, net {zone['net'] or 'none'})"


def _conflicts(zones: list[dict], rings: dict[str, list[Point]], board: Any, curved: bool) -> list[str]:
    from shapely import make_valid
    from shapely.geometry import Polygon

    def shape(zone: dict) -> Any:
        ring = rings.get(zone["uuid"]) if not zone["in_footprint"] else None
        if ring:
            return make_valid(Polygon(ring))
        present = make_valid(Polygon(zone["ring"], zone["holes"]))
        return present.buffer(edge_loops.SAMPLING_TOL_MM) if zone["arcs"] else present  # its arcs are read as chords

    found = []
    for zone in (z for z in zones if z["uuid"] in rings and not z["keepout"]):
        mine = shape(zone)
        if not board.covers(mine):
            was = "" if board.covers(make_valid(Polygon(zone["ring"]))) else " (its present outline already does)"
            near = f" or comes within {_CURVE_MM} mm of a curved edge of it" if curved else ""
            found.append(f"the new outline of zone {_label(zone)} leaves the board outline{near}{was}")
        for other in zones:
            if other is zone or other["keepout"] or other["net"] == zone["net"] or other["priority"] != zone["priority"]:
                continue
            shared = [la for la in zone["layers"] if la in other["layers"]]
            if shared and mine.intersects(shape(other)):
                near = f" or comes within {_CURVE_MM} mm of" if other["arcs"] and other["uuid"] not in rings else ""
                found.append(f"the new outline of zone {_label(zone)} meets{near} zone {_label(other)}, which has the same "
                             f"priority {zone['priority']}, on {', '.join(shared)}")
    return found


def _plan(root: Any, edits: Any) -> list[dict]:
    """The planned zones, or ``_Refusal`` with every reason found."""
    if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDITS:
        raise _Refusal(f"edits must be a list of 1 to {MAX_EDITS} edits")
    zones = _read_zones(root)
    repeated = zone_refill._duplicates([z["uuid"] for z in zones if z["uuid"] and not z["keepout"]])
    if repeated:
        raise _Refusal(f"several copper zones share a uuid ({', '.join(repeated)}): the fill cannot be matched by uuid")
    rings: dict[str, list[Point]] = {}
    problems = []
    for i, edit in enumerate(edits):
        try:
            _apply(zones, edit, rings)
        except _Refusal as exc:
            problems.append(f"edit {i}: {exc}")
    problems = problems or _conflicts(zones, rings, *_board_shape(root))
    if problems:
        raise _Refusal("; ".join(problems))
    return [
        {"uuid": z["uuid"], "name": z["name"], "net": z["net"], "layers": z["layers"], "priority": z["priority"],
         "outline_before": [list(p) for p in z["ring"]], "outline_after": [list(p) for p in rings[z["uuid"]]],
         "outline_area_mm2": {"before": round(abs(edge_loops.ring_area(z["ring"])), 4),
                              "after": round(abs(edge_loops.ring_area(rings[z["uuid"]])), 4)}}
        for z in zones if z["uuid"] in rings and not z["keepout"]
    ]


def propose_zone_outline_edits(pcb_path: str | Path, edits: list[dict], output_dir: str | Path | None = None) -> dict:
    """Dry run: check every edit against the raw board and list the planned outlines. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "revision_token": None, "reason": f"file not found: {pcb_path}"}
    if refused := rule_files.refusal(src, _ACTION):
        return {**refused, "revision_token": None}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else resolved.parent.parent / f"{resolved.parent.name}{_OUT_SUFFIX}"
    problem = checkpoint.output_dir_problem(src, out_dir, what="the zone edit")
    if problem:
        return {"status": "error", "revision_token": None, "reason": problem}
    try:
        plan = _plan(write_layer.load(src), edits)
    except _Refusal as exc:
        return {"status": "refused", "revision_token": None, "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - an unreadable board is never planned on
        return {"status": "incomplete", "revision_token": None, "reason": f"could not read the board: {exc}"}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "plan": plan})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "revision_token": None, "reason": str(exc)}
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name), "zones": plan,
            "note": "creates a new board revision; the original is untouched. The fill is not computed yet: "
                    "confirm_zone_outline_edits applies the edit, refills and reports the fill."}


# --------------------------------------------------------------------------- the revision


def _filled(src: Path, dest: Path, fill: Any) -> Path:
    """A copy of the project of ``src`` at ``dest`` with a fresh kicad-cli fill stored: the only place this module refills."""
    return zone_refill._write(src, dest, fill)


def _mark_fill_form(root: Any) -> None:
    """``(filled_areas_thickness no)`` on every copper zone of a file older than KiCad 10's form. Without it KiCad draws
    a stored fill with a stroke of ``min_thickness`` round it: half of that closer to all other copper (measured with
    kicad-cli 10.0.9). The fill stored here is always KiCad 10's, which has no such stroke."""
    if int(_child(root, "version").values[0]) >= _KICAD10_FILE:
        return
    for zone in gate._zone_nodes(root).values():
        zone.children[:] = [c for c in zone.children if c.is_atom or c.name != "filled_areas_thickness"]
        at = next(i for i, c in enumerate(zone.children) if not c.is_atom and c.name == "polygon")
        zone.children.insert(at, SExp.list("filled_areas_thickness", write_layer.symbol("no")))


def _prepared(src: Path, dest: Path, plan: list[dict]) -> Path:
    """A copy of the project of ``src`` at ``dest`` with the planned outlines set, ready for ``_filled``."""
    pcb = checkpoint.copy_project(src, dest, max_bytes=_MAX_COPY_BYTES)
    root = write_layer.load(pcb)
    _mark_fill_form(root)
    nodes = gate._zone_nodes(root)
    for z in plan:
        _set_outline(nodes[z["uuid"]], z["outline_after"])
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


def _errors(report: dict, known: dict[str, str], name: str) -> Counter:
    """Error-level findings by type and items. An item counts by its uuid, because an edited zone reports another
    position; one whose uuid is not in the file (KiCad makes one up) counts by description and position."""
    found: Counter = Counter()
    try:
        for v in report["violations"]:
            if v["severity"] == "error":
                items = tuple(sorted(
                    i["uuid"] if i.get("uuid") in known else f"{i['description']} at {i['pos']['x']}, {i['pos']['y']}"
                    for i in v["items"]))
                found[(str(v["type"]), items)] += 1
    except (KeyError, TypeError) as exc:
        raise checkpoint.NotVerified("CRITICAL: the violations of the DRC report are unreadable; refused",
                                     [checkpoint.mismatch(name, "violations", "type, severity and items", repr(exc))]) from exc
    return found


def _unconnected(report: dict, root: Any, known: dict[str, str], name: str) -> dict[str, int]:
    """Unconnected items per net. An item's net comes from its uuid, or, for a pad without a uuid in the file (KiCad
    makes one up per run), from KiCad's ``[net]`` text when the board has that net. No single known net refuses."""
    table = raw_geometry.net_table(root)
    names = {raw_geometry.net_node_name(n, table) for n in root.find_all("net")} - {""}
    printed: dict[str, set[str]] = {}  # KiCad prints A{slash}B as A/B
    for raw in names:
        printed.setdefault(_ESCAPE.sub(lambda m: _ESCAPES[m.group()], raw), set()).add(raw)

    def net_of(item: dict) -> str | None:
        text = gate._net_of({"items": [item]})
        meant = printed.get(text or "", set())
        return known.get(item.get("uuid")) or (next(iter(meant)) if len(meant) == 1 else None)

    counts: Counter = Counter()
    try:
        for entry in report["unconnected_items"]:
            nets = {net_of(i) for i in entry["items"]}
            if len(nets) != 1 or not nets <= names:
                raise ValueError(f"an unconnected item has no single known net: {entry['items']!r}")
            counts[nets.pop()] += 1
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise checkpoint.NotVerified("CRITICAL: the unconnected items of the DRC report are unreadable; refused",
                                     [checkpoint.mismatch(name, "unconnected_items", "entries of one known net each", repr(exc))]) from exc
    return dict(counts)


def _islands(pcb: Path, nets: list[str]) -> dict:
    """Fill pieces of the edited nets that no via and no through-hole pad links to another layer."""
    if not nets:
        return {"status": "not_checked", "count": None, "reasons": ["the edited zones have no net"]}
    found = zone_fill_pieces.find_zone_fill_pieces(pcb, nets, detail=True)
    if found["status"] != "listed":
        return {"status": "incomplete", "count": None, "reasons": found.get("incomplete_reasons") or [found.get("reason", found["status"])]}
    items = [{k: p[k] for k in ("net", "layer", "area_mm2", "pads", "island", "box")} for p in found["pieces"] if p["island"]]
    return {"status": "listed", "count": len(items), "items": items[:_LISTED]}


def _measure(pcb: Path, nets: list[str], drc: Any) -> dict:
    root = write_layer.load(pcb)
    report = (drc or kicad_cli.run_drc)(pcb)
    known = net_of_uuids(root, raw_geometry.net_table(root))
    unconnected, errors = _unconnected(report, root, known, pcb.name), _errors(report, known, pcb.name)
    cut = gate._truncated_codes(report)
    if cut:
        raise checkpoint.Failed("incomplete", f"kicad-cli stops listing {', '.join(cut)} at a fixed count, so new findings "
                                              "cannot be told from old ones: nothing was written")
    return {"areas": _fill_areas(root), "errors": errors,
            "unconnected": unconnected, "islands": _islands(pcb, nets)}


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


def _without_edited(pcb: Path, uuids: set[str]) -> str:
    """The board's text without any zone fill and without the outlines of the edited zones."""
    root = zone_refill.without_fill(write_layer.load(pcb))
    for uid, node in gate._zone_nodes(root).items():
        out = {"filled_areas_thickness"} | ({"polygon"} if uid in uuids else set())
        node.children[:] = [c for c in node.children if c.is_atom or c.name not in out]
    return write_layer.serialise(root, compact=True)


def _verify(src: Path, plan: list[dict], state: dict, drc: Any) -> dict:
    pcb: Path = state["pcb"]
    mm = checkpoint.mismatch
    try:
        zones = {z["uuid"]: z for z in _read_zones(write_layer.load(pcb)) if not z["keepout"]}
        wrong = []
        for p in plan:
            got = zones.get(p["uuid"])
            read = None if got is None or got["arcs"] or got["holes"] else [list(q) for q in got["ring"]]
            if read != p["outline_after"]:
                wrong.append(mm(pcb.name, f"outline of zone {p['uuid']}", p["outline_after"], read))
        edited = {p["uuid"] for p in plan}
        rest_differs = _without_edited(pcb, edited) != _without_edited(src, edited)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"CRITICAL: the written board failed to re-read: {exc}",
                                     [mm(pcb.name, "board", "a board that parses", str(exc))]) from exc
    if wrong:
        raise checkpoint.NotVerified(f"CRITICAL: {len(wrong)} zone outline(s) do not read back as planned", wrong)
    if rest_differs:
        raise checkpoint.NotVerified("CRITICAL: something other than the planned outlines and the zone fill changed",
                                     [mm(pcb.name, "board without fill and edited outlines", "equal to the original", "differs")])
    if state["fill_check"] is not None:
        raise state["fill_check"]
    try:
        after = _measure(pcb, state["nets"], drc)
    except (checkpoint.NotVerified, checkpoint.Failed):
        raise
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.Failed("incomplete", f"the revision could not be measured, so none was written: {exc}") from exc
    before = state["before"]
    new = after["errors"] - before["errors"]
    if new:
        raise checkpoint.NotVerified(f"CRITICAL: {sum(new.values())} new error-level DRC finding(s); refused",
                                     [mm(pcb.name, f"DRC {kind}", "absent before", list(items)) for kind, items in new])
    return _report(plan, zones, before, after)


def _report(plan: list[dict], zones: dict[str, dict], before: dict, after: dict) -> dict:
    def change(uid: str, layer: str) -> dict:
        return {side: round(m["areas"].get((uid, layer), 0.0), 4) for side, m in (("before", before), ("after", after))}

    edited = {p["uuid"] for p in plan}
    others = []
    for uid, layer in sorted(set(before["areas"]) | set(after["areas"])):
        fill = change(uid, layer)
        if uid not in edited and fill["before"] != fill["after"]:
            others.append({"uuid": uid, "name": zones[uid]["name"], "net": zones[uid]["net"], "layer": layer, "fill_area_mm2": fill})
    counts = {n: {"before": before["unconnected"].get(n, 0), "after": after["unconnected"].get(n, 0)}
              for n in sorted(set(before["unconnected"]) | set(after["unconnected"]))}
    changed = {n: c for n, c in counts.items() if c["before"] != c["after"]}
    rose = [n for n, c in changed.items() if c["after"] > c["before"]]
    return {
        "zones": [{k: p[k] for k in ("uuid", "name", "net", "layers", "outline_after", "outline_area_mm2")}
                  | {"fill_area_mm2": {la: change(p["uuid"], la) for la in p["layers"]}} for p in plan],
        "other_zones_changed": {"count": len(others), "items": others[:_LISTED]},
        "islands": {"before": before["islands"], "after": after["islands"]},
        "unconnected_changed": changed,
        "unconnected_total": {"before": sum(before["unconnected"].values()), "after": sum(after["unconnected"].values())},
        **({"warning": f"unconnected items rose on {', '.join(rose)}: the edit separates copper that the zone joined"} if rose else {}),
    }


def confirm_zone_outline_edits(pcb_path: str | Path, revision_token: str, *, fill: Any = None, drc: Any = None) -> dict:
    """Apply a proposal onto a new revision, refill, reload and verify before it is moved into place."""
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
    return built
