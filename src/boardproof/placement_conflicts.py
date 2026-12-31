"""The pair rules of the placement checks on the project's own readers (issue 893): courtyards, pads and holes of two
footprints, and silk over a pad.

Every shape comes from the raw tokens: pads and holes through ``raw_geometry`` (``pad_drawing``, issue 613), courtyards
through ``courtyard_area.side_area`` (issue 637), board sides as KiCad's courtyard rules take them (issue 559). What a
reader cannot prove is named in ``unread``; the caller then answers ``incomplete``, never clean.

Not looked at: tracks, vias, zones and board-level drawings. A footprint without any courtyard, which KiCad leaves out
of its courtyard rules, is compared as the box of its pads on its own side, grown by ``courtyard_margin``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

import shapely
from kicad_tools.placement import DesignRules
from kicad_tools.placement.conflict import Conflict, ConflictSeverity, ConflictType, Point, Rectangle

from boardproof import courtyard_area, placement_anchor, raw_geometry, silk_overlap
from boardproof.copper_edge import _core
from boardproof.copper_path_check import node_layer
from boardproof.reference_text_placement import _field, _mask_margin, _text_box

SIDES = ("front", "back")
_COURTYARD = placement_anchor._COURTYARD
# KiCad deflates each courtyard by 0.005 mm before it collides two. One is eroded by less than the sum: parts abutting within
# 0.005 mm (common on the demo boards, silent in KiCad) stay clean, and nothing KiCad reports (over 0.01 mm) is missed.
_DEPTH = 0.0075
_SAG = placement_anchor._OUTLINE_SAG_MM
_EPS = 1e-6
_SILK_SIDE = {"F.SilkS": ("F.Mask", "F.Cu"), "B.SilkS": ("B.Mask", "B.Cu")}

# (core geometry, radius): the copper is every point within the radius of the core
Piece = tuple[Any, float]


@dataclass
class _Pad:
    number: str
    net: str
    geo: Any
    node: Any
    local_clearance: float
    hole: Piece | None
    sure: dict[str, list[Piece]] = field(default_factory=dict)  # copper layer -> pieces
    hold: dict[str, list[Piece]] = field(default_factory=dict)
    unread: str | None = None


@dataclass
class Foot:
    name: str
    node: Any
    geo: Any
    pads: list[_Pad]
    courtyards: dict[str, Any]  # side -> area that KiCad's courtyard rules take
    fallback: dict[str, Any]  # side -> box of the pads, only for a footprint with no courtyard at all
    edge_box: Rectangle | None  # page frame: courtyard, else pads grown by the margin
    pads_box: Rectangle | None


def _gap(a: list[Piece], b: list[Piece]) -> float:
    return min((x.distance(y) - p - q for x, p in a for y, q in b), default=float("inf"))


def _bounds(pieces: list[Piece]) -> tuple[float, float, float, float]:
    boxes = [(g.bounds, r) for g, r in pieces]
    return (min(b[0] - r for b, r in boxes), min(b[1] - r for b, r in boxes),
            max(b[2] + r for b, r in boxes), max(b[3] + r for b, r in boxes))


def _pieces(drawn: tuple) -> list[Piece]:
    return [(_core(p), p.radius) for p in drawn]


def _local_clearance(*nodes: Any) -> float:
    """The largest ``(clearance)`` a footprint, pad or padstack layer states of its own, 0 without one."""
    found = [0.0]
    for node in nodes:
        layers = [la for ps in raw_geometry._children(node, "padstack") for la in raw_geometry._children(ps, "layer")]
        for holder in (node, *layers):
            if (own := raw_geometry.child(holder, "clearance")) is not None:
                found.append(raw_geometry.num(own.values[0], "clearance"))
    return max(found)


def _hole(pad: Any, node: Any) -> Piece | None:
    """The drilled hole of a pad on the page: a disc, or the line a slot is milled along."""
    if pad.kind not in ("thru_hole", "np_thru_hole"):
        return None
    drill = raw_geometry.child(node, "drill")
    atoms = raw_geometry.drill_atoms(drill)
    sizes = [raw_geometry.num(v, "drill") for v in atoms if v != "oval"][:2]
    if not sizes:
        raise raw_geometry.RawGeometryError(f"pad {pad.number or '?'} is drilled but states no drill size")
    w, h = sizes[0], sizes[-1] if "oval" in atoms else sizes[0]
    half = (w - h) / 2
    ends = [(-half, 0.0), (half, 0.0)] if half > 0 else [(0.0, half), (0.0, -half)]
    page = [raw_geometry.place(pad.at_mm, pad.angle_deg, p) for p in ends]
    core = shapely.Point(page[0]) if abs(half) < _EPS else shapely.LineString(page)
    return core, min(w, h) / 2


def _draw(pad: _Pad, layers: list[str], owner: str) -> None:
    """The copper of ``pad`` on each copper layer it may be on; ``pad.unread`` where that is not proven."""
    geo = pad.geo
    if geo.kind == "np_thru_hole" and not geo.carries_copper:
        return
    # flashed on every layer it names: a removed ring can then only report more
    whole = replace(geo.whole(), remove_unused_layers=False)
    drawn: dict[Any, Any] = {}
    try:
        for layer in layers:
            if not geo.may_be_on(layer):
                continue
            copper = whole.copper_on(layer)
            if id(copper) not in drawn:
                drawn[id(copper)] = raw_geometry.pad_drawing(whole, copper, owner)
            pad.sure[layer], pad.hold[layer] = _pieces(drawn[id(copper)].sure), _pieces(drawn[id(copper)].hold)
    except raw_geometry.RawGeometryError as exc:
        pad.sure, pad.hold, pad.unread = {}, {}, str(exc)


def _fallback_box(node: Any, geo: Any, margin: float) -> Any:
    own = tuple(p for p in geo.pads if geo.side in placement_anchor._pad_sides(p, geo.side))
    points = placement_anchor._pad_points(own, geo.side, placement_anchor._owner(node))
    points += [c for b in placement_anchor._drilled_boxes(node, geo.pads, geo.side) for c in (b[:2], b[2:])]
    if not points:
        return None
    x0, y0, x1, y1 = placement_anchor._box(points)
    return shapely.box(x0 - margin, y0 - margin, x1 + margin, y1 + margin)


def _rect(box: tuple[float, float, float, float]) -> Rectangle:
    return Rectangle(*box)


def read(root: Any, margin: float, name_of: Callable[[Any, str], str]) -> tuple[list[Foot], list[str]]:
    """``(footprints, unread)``. Raises where the board cannot be read at all."""
    nodes = [c for c in root.children if not c.is_atom and c.name == "footprint"]
    table = raw_geometry.net_table(root)
    stack = [name for name, _ in raw_geometry.board_copper_layers(root) or ()]
    feet: list[Foot] = []
    unread: list[str] = []
    for node, geo in zip(nodes, raw_geometry.read_footprints(root), strict=True):
        name = name_of(node, geo.reference)
        who = f"footprint {geo.reference or '?'}"
        layer = raw_geometry.child(node, "layer")
        if layer is None or layer.values[:1] not in (["F.Cu"], ["B.Cu"]):
            unread.append(f"{who}: its side cannot be read from its (layer)")
        pads = []
        for pad, pnode in zip(geo.pads, [c for c in node.children if not c.is_atom and c.name == "pad"], strict=True):
            one = _Pad(pad.number, "", pad, pnode, 0.0, None)
            try:
                one.net = raw_geometry.net_name(pnode, table)
                one.local_clearance = _local_clearance(node, pnode)
                one.hole = _hole(pad, pnode)
                if not stack:
                    raise raw_geometry.RawGeometryError("the board has no (layers ...) table with copper")
                _draw(one, stack, who)
            except raw_geometry.RawGeometryError as exc:
                one.unread = str(exc)
            if one.unread:
                unread.append(f"{who} pad {pad.number or '?'}: {one.unread}")
            pads.append(one)

        courtyards: dict[str, Any] = {}
        points: dict[str, list] = {}
        stated = False
        for side, crtyd in _COURTYARD.items():
            try:
                points[side] = placement_anchor._courtyard_points(node, geo.at_mm, geo.angle_deg, (crtyd,))
                area, broken, _rings = courtyard_area.side_area(node, geo.at_mm, geo.angle_deg, crtyd, _SAG)
            except raw_geometry.RawGeometryError as exc:
                stated = True
                unread.append(f"{who}: its courtyard on {crtyd} cannot be read: {exc}")
                continue
            stated = stated or bool(points[side]) or bool(broken)
            if broken:
                unread.append(f"{who}: its courtyard on {crtyd} is open, crosses itself, coincides or holds a curve")
            elif area is not None:
                courtyards[side] = area

        fallback: dict[str, Any] = {}
        if not stated and (area := _fallback_box(node, geo, margin)) is not None:
            fallback[geo.side] = area
        hull = placement_anchor._pad_hull(node, geo.pads)
        pads_box = _rect(placement_anchor._box(hull)) if hull else None
        yard = points.get(geo.side) or points.get("front") or points.get("back")
        edge_box = (_rect(placement_anchor._box(yard)) if yard
                    else pads_box.expand(margin) if pads_box is not None else None)
        feet.append(Foot(name, node, geo, pads, courtyards, fallback, edge_box, pads_box))
    return feet, unread


def _near(geometries: list[Any], reach: float) -> list[tuple[int, int]]:
    """Index pairs ``i < j`` of boxes that come within ``reach`` of each other."""
    if not geometries:
        return []
    tree = shapely.STRtree(geometries)
    grown = [shapely.box(x0 - reach, y0 - reach, x1 + reach, y1 + reach) for x0, y0, x1, y1 in (g.bounds for g in geometries)]
    left, right = tree.query(grown)
    return sorted((int(i), int(j)) for i, j in zip(left, right, strict=True) if i < j)


def _conflict(kind: ConflictType, severity: ConflictSeverity, a: str, b: str, message: str, at: Any, **values: Any) -> Conflict:
    return Conflict(type=kind, severity=severity, component1=a, component2=b, message=message, location=Point(at.x, at.y), **values)


def _courtyards(feet: list[Foot], gap: float) -> list[Conflict]:
    out = []
    seen: set[tuple[int, int]] = set()
    for side in SIDES:
        have = [(i, area) for i, foot in enumerate(feet) if (area := foot.courtyards.get(side) or foot.fallback.get(side))]
        for x, y in _near([area for _, area in have], gap):
            (i, a), (j, b) = have[x], have[y]
            if (i, j) in seen:
                continue
            boxed = side in feet[i].fallback or side in feet[j].fallback
            distance = a.distance(b)
            if not (a.buffer(-_DEPTH).intersects(b) or distance < gap - _EPS):
                continue
            seen.add((i, j))
            common = a.intersection(b)
            what = "boxes of the pads (no courtyard artwork)" if boxed else "courtyards"
            message = (f"{what} on the {side} overlap by {common.area:.3f}mm^2" if common.area else
                       f"courtyards on the {side} are {distance:.3f}mm apart (min {gap:.3f}mm)")
            out.append(_conflict(
                ConflictType.COURTYARD_OVERLAP, ConflictSeverity.WARNING, feet[i].name, feet[j].name, message,
                common.centroid if common.area else a.centroid, overlap_amount=common.area ** 0.5 or None, is_bbox_fallback=boxed))
    return out


def _holes_in_courtyards(feet: list[Foot]) -> list[Conflict]:
    """KiCad's pth_inside_courtyard and npth_inside_courtyard: a hole in another footprint's courtyard, on either side."""
    holes = [(i, pad, pad.hole[0].buffer(pad.hole[1])) for i, foot in enumerate(feet) for pad in foot.pads if pad.hole]
    areas = [(j, area.buffer(-_DEPTH)) for j, foot in enumerate(feet) for area in foot.courtyards.values()]
    if not holes or not areas:
        return []
    tree = shapely.STRtree([area for _, area in areas])
    found: dict[tuple[int, int], Conflict] = {}
    left, right = tree.query([hole for _, _, hole in holes], predicate="intersects")
    for x, y in sorted(zip(left.tolist(), right.tolist(), strict=True)):
        (i, pad, hole), (j, _) = holes[x], areas[y]
        if i != j and (i, j) not in found:
            found[i, j] = _conflict(
                ConflictType.COURTYARD_OVERLAP, ConflictSeverity.WARNING, feet[i].name, feet[j].name,
                f"the hole of pad {pad.number or '?'} of {feet[i].geo.reference} lies inside the courtyard of {feet[j].geo.reference}",
                hole.centroid)
    return list(found.values())


def _pads(feet: list[Foot], clearance: float, hole_clearance: float) -> tuple[list[Conflict], list[str]]:
    every = [(i, pad) for i, foot in enumerate(feet) for pad in foot.pads]
    out: list[Conflict] = []
    unread: list[str] = []

    def bare(pad: _Pad) -> bool:
        return pad.geo.kind == "np_thru_hole" and not pad.hold and pad.hole is not None and not pad.unread

    shapes = []
    for k, (_, pad) in enumerate(every):
        pieces = [p for layer in pad.hold.values() for p in layer] + ([pad.hole] if pad.hole else [])
        if pieces:
            shapes.append((k, shapely.box(*_bounds(pieces))))
    reach = max([clearance, hole_clearance] + [pad.local_clearance for _, pad in every])
    for x, y in _near([box for _, box in shapes], reach):
        (i, a), (j, b) = every[shapes[x][0]], every[shapes[y][0]]
        if i == j or a.unread or b.unread:
            continue
        need = max(clearance, a.local_clearance, b.local_clearance)
        if bare(a) or bare(b):  # a hole without copper is copper of no net to the other pad
            if bare(a) and bare(b):
                continue
            hole, other = (a, b) if bare(a) else (b, a)
            need = max(need, hole_clearance)
            gap = min((_gap([hole.hole], pieces) for pieces in other.hold.values()), default=need)
            if gap < need - _EPS:
                sure = min((_gap([hole.hole], pieces) for pieces in other.sure.values()), default=need)
                if sure >= need - _EPS:
                    unread.append(f"pads near the hole of footprint {feet[i if hole is a else j].geo.reference}: "
                                  f"the outline of a pad of {feet[j if hole is a else i].geo.reference} is known only as a box")
                    continue
                gap = sure
            else:
                continue
            message = f"copper to hole clearance {gap:.3f}mm (min {need:.3f}mm)"
        else:
            if a.net and a.net == b.net:
                continue
            shared = sorted(a.hold.keys() & b.hold.keys())
            gap = min((_gap(a.hold[layer], b.hold[layer]) for layer in shared), default=need)
            if gap >= need - _EPS:
                continue
            gap = min(_gap(a.sure[layer], b.sure[layer]) for layer in shared)
            if gap >= need - _EPS:
                unread.append(f"footprint {feet[i].geo.reference} pad {a.number or '?'} and footprint {feet[j].geo.reference} "
                              f"pad {b.number or '?'}: an outline is known only as a box, so their clearance is not proven")
                continue
            message = f"pad clearance {gap:.3f}mm (min {need:.3f}mm)"
        mid = shapely.Point((a.geo.at_mm[0] + b.geo.at_mm[0]) / 2, (a.geo.at_mm[1] + b.geo.at_mm[1]) / 2)
        out.append(_conflict(
            ConflictType.PAD_CLEARANCE, ConflictSeverity.ERROR if gap <= 0 else ConflictSeverity.WARNING,
            feet[i].name, feet[j].name, message, mid, actual_clearance=gap, required_clearance=need))
    return out, unread


def _hole_to_hole(feet: list[Foot], minimum: float) -> list[Conflict]:
    holes = [(i, pad) for i, foot in enumerate(feet) for pad in foot.pads if pad.hole]
    out = []
    for x, y in _near([shapely.box(*_bounds([pad.hole])) for _, pad in holes], minimum):
        (i, a), (j, b) = holes[x], holes[y]
        gap = _gap([a.hole], [b.hole])
        if i == j or gap >= minimum - _EPS:
            continue
        mid = shapely.Point((a.geo.at_mm[0] + b.geo.at_mm[0]) / 2, (a.geo.at_mm[1] + b.geo.at_mm[1]) / 2)
        out.append(_conflict(
            ConflictType.HOLE_TO_HOLE, ConflictSeverity.ERROR if gap <= 0 else ConflictSeverity.WARNING,
            feet[i].name, feet[j].name, f"holes {gap:.3f}mm apart (min {minimum:.3f}mm)", mid,
            actual_clearance=gap, required_clearance=minimum))
    return out


def _copper_drawings(feet: list[Foot], clearance: float) -> list[str]:
    """Copper a footprint draws is not measured: name it where it could reach a pad of another footprint."""
    pads = [(i, layer, shapely.box(*_bounds(pieces)))
            for i, foot in enumerate(feet) for pad in foot.pads for layer, pieces in pad.hold.items()]
    tree = shapely.STRtree([box for _, _, box in pads]) if pads else None
    unread = []
    for i, foot in enumerate(feet):
        for node in foot.node.children:
            if node.is_atom or not (node.name.startswith("fp_") or node.name in ("property", "zone")):
                continue
            if node.name == "zone":
                if raw_geometry.child(node, "keepout") is None:
                    unread.append(f"footprint {foot.geo.reference}: its zone is not measured")
                continue
            layer = node_layer(node)
            if not layer or not layer.endswith(".Cu") or silk_overlap._hidden(node):
                continue
            box = None
            if node.name[3:] in raw_geometry._SHAPES:
                try:
                    item = raw_geometry._outline_item(node, "fp_", foot.node, foot.geo.at_mm, foot.geo.angle_deg)
                    points = raw_geometry.extent(item)
                    if points:
                        half = raw_geometry.half_stroke(node) + clearance
                        x0, y0, x1, y1 = placement_anchor._box(points)
                        box = shapely.box(x0 - half, y0 - half, x1 + half, y1 + half)
                except raw_geometry.RawGeometryError:
                    box = None
            if box is not None and (tree is None or not any(
                    pads[k][0] != i and pads[k][1] == layer for k in tree.query(box, predicate="intersects").tolist())):
                continue
            unread.append(f"footprint {foot.geo.reference}: its {node.name} on {layer} is not measured against other pads")
    return unread


def conflicts(feet: list[Foot], rules: DesignRules, courtyard_gap: float, hole_clearance: float) -> tuple[list[Conflict], list[str]]:
    """``(conflicts, unread)`` of the footprint pairs, page frame."""
    pads, unread = _pads(feet, rules.min_pad_clearance, hole_clearance)
    found = [*_courtyards(feet, courtyard_gap), *_holes_in_courtyards(feet), *pads,
             *_hole_to_hole(feet, rules.min_hole_to_hole)]
    return found, unread + _copper_drawings(feet, rules.min_pad_clearance)


def _tight(fp: Any, shape: dict) -> dict:
    """``shape`` of a footprint text with the box of ``reference_text_placement`` (stroke-font advances) where it has one."""
    ref = raw_geometry.reference_of(fp)
    for node in fp.children:
        if node.is_atom or node.name not in ("property", "fp_text") or raw_geometry.direct_uuid(node) != shape["uuid"]:
            continue
        x, y, angle = raw_geometry.at_of(fp, f"footprint {ref or '?'}")
        corners, turn, half = _text_box(node, ref, _field(fp, "Value"))
        tx, ty = raw_geometry.at_of(node, f"text of {ref or '?'}")[:2]
        anchor = raw_geometry.place((x, y), angle, (tx, ty))
        return {**shape, "pts": [raw_geometry.place(anchor, turn, p) for p in corners], "half": half}
    return shape


def silk_over_pads(root: Any, clearance_mm: float) -> dict:
    """Footprint silk that covers a solder-mask opening of a pad, or comes closer than ``clearance_mm``. ``findings`` are
    silk shapes on pads with a known outline; ``possible`` are pairs not proven, because a text is known only as a box
    larger than its glyphs or a pad outline only as a box (as ``silk_overlaps`` lists its text pairs, marked
    ``over_approximated``). ``status`` is complete, partial (``not_checked`` holds something) or incomplete."""
    try:
        shapes, not_checked = silk_overlap._read(root)
        setup = root.find_child("setup")
        openings = []  # (silk layer, footprint index, reference, pad number, piece, margin)
        footprints = [c for c in root.children if not c.is_atom and c.name == "footprint"]
        copper = raw_geometry.board_copper_layers(root)
        for index, fp in enumerate(footprints):
            ref = raw_geometry.reference_of(fp)
            x, y, angle = raw_geometry.at_of(fp, f"footprint {ref or '?'}")
            for node in (c for c in fp.children if not c.is_atom and c.name == "pad"):
                try:
                    pad = raw_geometry.read_pad(node, (x, y), angle, f"footprint {ref or '?'}", copper)
                    sides = [s for s, (mask, _) in _SILK_SIDE.items() if set(pad.layers) & {mask, "*.Mask", "F&B.Mask"}]
                    if not sides:
                        continue
                    for side in sides:
                        entry = pad.copper[0]
                        if pad.stack_mode != "normal" and side == "B.SilkS":
                            entry = pad._entry("B.Cu", f"pad {pad.number or '?'}")
                        margin = _mask_margin(setup, fp, node)
                        drawn = raw_geometry.pad_drawing(pad, entry, ref)
                        openings += [(side, index, ref, pad.number, piece, margin, drawn.exact) for piece in _pieces(drawn.hold)]
                except raw_geometry.RawGeometryError as exc:
                    not_checked.append({"footprint": ref, "kind": "pad", "layer": None, "reason": str(exc)})
    except Exception as exc:  # noqa: BLE001 - unreadable means incomplete, never clear
        return {"status": "incomplete", "reason": f"silk or pads could not be read: {exc}", "findings": [], "possible": [],
                "not_checked": []}
    findings: dict[tuple, dict] = {}
    if openings and shapes:
        tree = shapely.STRtree([shapely.box(*_bounds([o[4]])) for o in openings])
        for shape in shapes:
            if shape["text"]:  # the box of silk_overlap covers every reading of a text, far more than its glyphs
                shape = _tight(footprints[shape["fp_index"]], shape)
            geom = silk_overlap._silk_geometry(shape)
            reach = shape["half"] + clearance_mm + max(o[5] for o in openings)
            x0, y0, x1, y1 = geom.bounds
            for k in sorted(tree.query(shapely.box(x0 - reach, y0 - reach, x1 + reach, y1 + reach)).tolist()):
                side, _index, ref, number, (core, radius), margin, exact = openings[k]
                if side != shape["layer"]:
                    continue
                gap = geom.distance(core) - shape["half"] - radius - margin
                if gap + shape["tol"] >= clearance_mm - _EPS:
                    continue
                proven = exact and not shape["text"]
                findings.setdefault((shape["uuid"], shape["fp_index"], openings[k][1], number, proven), {
                    "footprint": shape["footprint"], "layer": side, "item": shape["uuid"], "pad_footprint": ref,
                    "pad": number, "gap_mm": round(gap, 6), "over_approximated": not proven,
                    **({"which": shape["which"]} if shape["which"] else {})})
    listed = sorted(findings.values(), key=lambda f: (f["pad_footprint"], f["pad"], f["footprint"], str(f["item"])))
    sure = [f for f in listed if not f["over_approximated"]]
    possible = [f for f in listed if f["over_approximated"]]
    return {"status": "partial" if not_checked else "complete", "clearance_mm": clearance_mm,
            "finding_count": len(sure), "findings": sure, "possible_count": len(possible), "possible": possible,
            "not_checked": not_checked}
