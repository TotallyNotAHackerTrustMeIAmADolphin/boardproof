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

from boardproof import board_rules, courtyard_area, diff_pair, dru, placement_anchor, raw_geometry, silk_overlap
from boardproof.copper_edge import _core
from boardproof.reference_text_placement import _field, _mask_margin, _text_box

SIDES = ("front", "back")
_COURTYARD = placement_anchor._COURTYARD
# KiCad deflates each courtyard by 0.005 mm before it collides two. One is eroded by less than the sum: parts abutting within
# 0.005 mm (common on the demo boards, silent in KiCad) stay clean, and nothing KiCad reports (over 0.01 mm) is missed.
_DEPTH = 0.0075
_SAG = placement_anchor._OUTLINE_SAG_MM
_EPS = 1e-6
_SILK_SIDE = {"F.SilkS": ("F.Mask", "F.Cu"), "B.SilkS": ("B.Mask", "B.Cu")}

# both names of a physical constraint: ``dru`` alone pairs them
_COPPER_KINDS = {"clearance", "creepage", *(k for k in dru.PHYSICAL_KINDS if "hole" not in k)}
_HOLE_KINDS = {"hole_clearance", *(k for k in dru.PHYSICAL_KINDS if "hole" in k)}


@dataclass(frozen=True)
class Pending:
    """A distance of a custom rule that the check does not apply: a pair closer than it, which the rule may match, is a gap."""

    name: str
    kind: str
    min_mm: float | None
    condition: str | None = None
    layer: str | None = None


@dataclass(frozen=True)
class Distances:
    clearance: float  # the board-wide value
    hole_clearance: float
    courtyard_gap: float = 0.0
    data: dict | None = None  # the .kicad_pro, for the classes of each net and local clearances; None: ``clearance`` alone
    rule_clearance: bool = False  # an unconditioned clearance rule: it replaces the pair gap
    pending: tuple = ()
    local: bool = True  # apply the (clearance) a pad or footprint states of its own
    classes: bool = True  # hold pads to their net classes; ``data`` still says which class a net is in, for the rules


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


def _ctx(distances: Distances, foot: Foot, pad: _Pad) -> dru.NetCtx:
    try:
        classes = tuple(board_rules._netclass_chain(distances.data, pad.net)) if distances.data is not None else ()
    except Exception:  # noqa: BLE001 - named once by _unresolved
        classes = ()
    return dru.NetCtx(pad.net, classes, dru.ItemCtx("Pad", True, foot.geo.reference, foot.geo.lib_id))


def _rule_text(rule: Pending) -> str:
    return f"the custom rule {rule.name!r} ({rule.kind} {rule.min_mm:g} mm)"


def _may_rule(rule: Pending, a: dru.NetCtx, b: dru.NetCtx) -> bool:
    # a net of unknown classes proves nothing about a condition; a rule without one (a layer rule too) may always match
    return not (a.classes and b.classes) or not dru.cannot_match(rule.condition, a, b)


def _reach(feet: list[Foot], distances: Distances) -> float:
    """The largest distance anything here may ask of two footprints: the board-wide ones, every local clearance, every
    class clearance and pair gap of the project (used or not) and every rule that is not applied."""
    classes = ((distances.data or {}).get("net_settings") or {}).get("classes") or []
    return max([distances.clearance, distances.hole_clearance]
               + [pad.local_clearance for foot in feet for pad in foot.pads]
               + [float(v) for c in classes for k, v in c.items() if k in ("clearance", "diff_pair_gap") and isinstance(v, (int, float))]
               + [r.min_mm for r in distances.pending if r.min_mm is not None])


def _unresolved(feet: list[Foot], distances: Distances) -> tuple[dict[str, tuple], list[str]]:
    """Per net of a pad its class values ``(clearance, pair gap, has a tuning profile)``; the nets whose class is not
    resolved are named."""
    sides: dict[str, tuple] = {}
    unread: list[str] = []
    if distances.data is None or not distances.classes:
        return sides, unread
    for net in sorted({pad.net for foot in feet for pad in foot.pads}):
        try:
            names = [*board_rules._netclass_chain(distances.data, net), "Default"]
            own = board_rules._net_value(distances.data, net, "clearance")[0]
            if own is None:
                raise ValueError("no net class states a clearance")
            sides[net] = (own, board_rules._net_value(distances.data, net, "diff_pair_gap")[0],
                          any((board_rules._class_by_name(distances.data, n) or {}).get("tuning_profile") for n in names))
        except Exception as exc:  # noqa: BLE001 - an unknown distance is named, never assumed
            unread.append(f"net {net or '(no net)'}: its net class clearance is not resolved: {exc}")
    return sides, unread


def _need(a: _Pad, b: _Pad, sides: dict, distances: Distances) -> tuple[float, float]:
    """``(low, high)`` mm between the copper of two pads of different nets: the clearance KiCad applies lies in it, the two
    equal where it is decided. Net classes and, inside a differential pair, the class's pair gap (``diff_pair``)."""
    local = max(a.local_clearance, b.local_clearance) if distances.local else 0.0
    low = high = max(distances.clearance, local)
    # an unconditioned clearance rule replaces the classes and the pair gap
    if distances.data is not None and distances.classes and not distances.rule_clearance:
        own = [sides[pad.net] for pad in (a, b) if pad.net in sides]
        low = high = max([low, *(s[0] for s in own)])
        if len(own) == 2 and diff_pair.coupled(a.net, b.net):
            floor = board_rules._constraint_before(distances.data, "min_clearance")[0] or 0.0
            if (paired := diff_pair.clearance(*own[0], *own[1], floor)) is not None:
                low, high = (max(v, local) for v in paired)
    return low, high


def _pads(feet: list[Foot], distances: Distances) -> tuple[list[Conflict], list[str]]:
    every = [(i, pad) for i, foot in enumerate(feet) for pad in foot.pads]
    out: list[Conflict] = []
    sides, unread = _unresolved(feet, distances)
    pending = [r for r in distances.pending if r.kind in _COPPER_KINDS | _HOLE_KINDS and r.min_mm is not None]

    def bare(pad: _Pad) -> bool:
        return pad.geo.kind == "np_thru_hole" and not pad.hold and pad.hole is not None and not pad.unread

    shapes = []
    for k, (_, pad) in enumerate(every):
        pieces = [p for layer in pad.hold.values() for p in layer] + ([pad.hole] if pad.hole else [])
        if pieces:
            shapes.append((k, shapely.box(*_bounds(pieces))))
    for x, y in _near([box for _, box in shapes], _reach(feet, distances)):
        (i, a), (j, b) = every[shapes[x][0]], every[shapes[y][0]]
        if i == j or a.unread or b.unread:
            continue
        who = (f"footprint {feet[i].geo.reference} pad {a.number or '?'} and footprint {feet[j].geo.reference} "
               f"pad {b.number or '?'}")
        same_net = bool(a.net) and a.net == b.net
        low, high = _need(a, b, sides, distances)
        shared = sorted(a.hold.keys() & b.hold.keys())
        copper = min((_gap(a.hold[layer], b.hold[layer]) for layer in shared), default=float("inf"))
        # each hole against the other pad's copper
        holes = [(hole, other, min((_gap([hole.hole], pieces) for pieces in other.hold.values()), default=float("inf")))
                 for hole, other in ((a, b), (b, a)) if hole.hole]
        found: tuple[float, float, str] | None = None
        if not same_net and not (bare(a) and bare(b)):
            if copper < low - _EPS:
                sure = min((_gap(a.sure[layer], b.sure[layer]) for layer in shared), default=float("inf"))
                if sure < low - _EPS:
                    found = (sure, low, "pad clearance")
                else:
                    unread.append(f"{who}: an outline is known only as a box, so their clearance is not proven")
            elif copper < high - _EPS:
                unread.append(f"{who}: {copper:.3f}mm apart, and the differential pair rule asks {low:g} or {high:g} mm")
            for hole, other, gap in holes:
                need = max(distances.hole_clearance, low if bare(hole) else 0.0)
                if found is None and gap < need - _EPS:
                    sure = min((_gap([hole.hole], pieces) for pieces in other.sure.values()), default=float("inf"))
                    if sure < need - _EPS:
                        found = (sure, need, "copper to hole clearance")
                    else:
                        unread.append(f"{who}: an outline is known only as a box, so the hole clearance is not proven")
        if found is not None:
            gap, need, what = found
            mid = shapely.Point((a.geo.at_mm[0] + b.geo.at_mm[0]) / 2, (a.geo.at_mm[1] + b.geo.at_mm[1]) / 2)
            out.append(_conflict(
                ConflictType.PAD_CLEARANCE, ConflictSeverity.ERROR if gap <= 0 else ConflictSeverity.WARNING,
                feet[i].name, feet[j].name, f"{what} {gap:.3f}mm (min {need:.3f}mm)", mid,
                actual_clearance=gap, required_clearance=need))
            continue
        for rule in pending:
            # a physical clearance holds for one net too
            if same_net and rule.kind not in dru.PHYSICAL_KINDS:
                continue
            gap = min((g for _, _, g in holes), default=float("inf")) if rule.kind in _HOLE_KINDS else copper
            if gap < rule.min_mm - _EPS and _may_rule(rule, _ctx(distances, feet[i], a), _ctx(distances, feet[j], b)):
                unread.append(f"{who}: {gap:.3f}mm apart, and {_rule_text(rule)} may apply")
    return out, unread


def _hole_to_hole(feet: list[Foot], minimum: float, pending: list[Pending]) -> tuple[list[Conflict], list[str]]:
    holes = [(i, pad) for i, foot in enumerate(feet) for pad in foot.pads if pad.hole]
    rules = [r for r in pending if r.kind == "hole_to_hole" and r.min_mm is not None]
    out, unread = [], []
    reach = max([minimum] + [r.min_mm for r in rules])
    for x, y in _near([shapely.box(*_bounds([pad.hole])) for _, pad in holes], reach):
        (i, a), (j, b) = holes[x], holes[y]
        gap = _gap([a.hole], [b.hole])
        if i == j:
            continue
        if gap >= minimum - _EPS:
            unread += [f"holes of footprint {feet[i].geo.reference} and footprint {feet[j].geo.reference}: {gap:.3f}mm "
                       f"apart, and {_rule_text(r)} may apply" for r in rules if gap < r.min_mm - _EPS]
            continue
        mid = shapely.Point((a.geo.at_mm[0] + b.geo.at_mm[0]) / 2, (a.geo.at_mm[1] + b.geo.at_mm[1]) / 2)
        out.append(_conflict(
            ConflictType.HOLE_TO_HOLE, ConflictSeverity.ERROR if gap <= 0 else ConflictSeverity.WARNING,
            feet[i].name, feet[j].name, f"holes {gap:.3f}mm apart (min {minimum:.3f}mm)", mid,
            actual_clearance=gap, required_clearance=minimum))
    return out, unread


def _courtyard_rules(feet: list[Foot], found: list[Conflict], pending: list[Pending]) -> list[str]:
    rules = [r for r in pending if r.kind == "courtyard_clearance" and r.min_mm is not None]
    if not rules:
        return []
    listed = {frozenset((c.component1, c.component2)) for c in found}
    out = []
    for side in SIDES:
        have = [(i, area) for i, foot in enumerate(feet) if (area := foot.courtyards.get(side))]
        for x, y in _near([area for _, area in have], max(r.min_mm for r in rules)):
            (i, a), (j, b) = have[x], have[y]
            if frozenset((feet[i].name, feet[j].name)) in listed:
                continue
            out += [f"courtyards of footprint {feet[i].geo.reference} and footprint {feet[j].geo.reference}: "
                    f"{a.distance(b):.3f}mm apart, and {_rule_text(r)} may apply" for r in rules if a.distance(b) < r.min_mm - _EPS]
    return out


def _on_copper(node: Any) -> set[str]:
    """The copper layers a footprint's child names in its (layer) or (layers), a table's cells included."""
    found, holders = set(), [node]
    while holders:
        part = holders.pop()
        holders += [c for c in part.children if not c.is_atom] if node.name == "table" else []
        for key in ("layer", "layers"):
            if (own := raw_geometry.child(part, key)) is not None:
                found |= {str(v) for v in own.values if str(v).endswith(".Cu")}
    return found


def _drawing_box(foot: Foot, node: Any, grow: float) -> Any:
    if not node.name.startswith("fp_") or node.name[3:] not in raw_geometry._SHAPES:
        return None
    try:
        points = raw_geometry.extent(raw_geometry._outline_item(node, "fp_", foot.node, foot.geo.at_mm, foot.geo.angle_deg))
        if not points:
            return None
        half = raw_geometry.half_stroke(node) + grow
    except raw_geometry.RawGeometryError:
        return None
    x0, y0, x1, y1 = placement_anchor._box(points)
    return shapely.box(x0 - half, y0 - half, x1 + half, y1 + half)


def _copper_drawings(feet: list[Foot], reach: float) -> list[str]:
    """Whatever a footprint holds on copper beside its pads is not measured. It is named unless its box, grown by
    ``reach``, is clear of every other footprint's pads, holes and such copper; without a box it is always named."""
    near = [(i, set(pad.hold), shapely.box(*_bounds([p for layer in pad.hold.values() for p in layer])))
            for i, foot in enumerate(feet) for pad in foot.pads if pad.hold]
    near += [(i, {"*.Cu"}, shapely.box(*_bounds([pad.hole]))) for i, foot in enumerate(feet) for pad in foot.pads if pad.hole]
    drawings = []
    for i, foot in enumerate(feet):
        for node in foot.node.children:
            if node.is_atom or node.name == "pad" or not (layers := _on_copper(node)):
                continue
            if node.name == "zone" and raw_geometry.child(node, "keepout") is not None:
                continue
            if node.name in ("property", "fp_text", "fp_text_box") and silk_overlap._hidden(node):
                continue
            drawings.append((i, node, layers, _drawing_box(foot, node, reach)))
    near += [(i, layers, box) for i, _, layers, box in drawings if box is not None]
    tree = shapely.STRtree([box for _, _, box in near]) if near else None

    def meets(i: int, layers: set[str], box: Any) -> bool:
        every = {"*.Cu", "F&B.Cu"}
        return any(near[k][0] != i and (layers & near[k][1] or every & (layers | near[k][1]))
                   for k in tree.query(box, predicate="intersects").tolist())

    return [f"footprint {feet[i].geo.reference}: its {node.name} on {', '.join(sorted(layers))} is not measured"
            for i, node, layers, box in drawings if box is None or meets(i, layers, box)]


def conflicts(feet: list[Foot], rules: DesignRules, distances: Distances) -> tuple[list[Conflict], list[str]]:
    """``(conflicts, unread)`` of the footprint pairs, page frame."""
    pads, unread = _pads(feet, distances)
    yards = _courtyards(feet, distances.courtyard_gap)
    holes, more = _hole_to_hole(feet, rules.min_hole_to_hole, distances.pending)
    found = [*yards, *_holes_in_courtyards(feet), *pads, *holes]
    unread += more + _courtyard_rules(feet, yards, distances.pending)
    unread += [f"the custom rule {r.name!r} ({r.kind}): its distance is not read" for r in distances.pending if r.min_mm is None]
    return found, unread + _copper_drawings(feet, _reach(feet, distances))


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
