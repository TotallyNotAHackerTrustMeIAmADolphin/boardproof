"""Edge anchoring, locked footprints and the inside-the-outline guarantee, on raw tokens
(GitHub issue 133).

Every position here is read from the board's own S-expression tokens (a footprint's ``(at x y
angle)``, the courtyard items it holds, its pads' ``(at)``/``(size)``, the Edge.Cuts items) through
``raw_geometry``, never from a ``kicad_tools`` convenience property (CLAUDE.md hard rule 2). All
boxes are in the page frame (y down); the tools report board-local millimetres, local = page minus
the Edge.Cuts bounding-box corner (``outline_rect(...).origin``).

A footprint is *locked* when it carries ``(locked yes)`` (KiCad 8 and later; the older bare
``locked`` atom is read too). The tools in this module and the placement tools that call it never
move a locked footprint.

Writes go through the write layer's low-level API only: ``write_layer.set_number`` on the
footprint's ``(at)`` and ``write_layer.symbol`` for the ``locked`` token, saved with
``write_layer.save`` whose ``verify`` reloads the temporary sibling and refuses (``NotVerified``)
unless every other node is unchanged and every changed footprint holds exactly the intended token.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from boardproof import _self_check, courtyard_area, dru, edge_loops, output_detail, raw_geometry, spec_check, write_layer
from boardproof.raw_geometry import Point, RawGeometryError

Box = tuple[float, float, float, float]  # (min x, min y, max x, max y), page mm, y down
SIDES = {"F.Cu": "front", "B.Cu": "back"}  # the footprint layers KiCad writes; any other says no side
_COURTYARD = {"front": "F.CrtYd", "back": "B.CrtYd"}

EDGES = ("left", "right", "top", "bottom")
_EDGE_KEYS = frozenset({"reference", "edge", "offset_mm", "along_mm"})
_EPS = 1e-6
# The outline test (issue 637). KiCad deflates each courtyard by 0.005 mm before it collides two; this tool erodes one of
# them by less, so what the polylines and the 0.005 mm grid cost stays on the side of a reported overlap.
_OUTLINE_SAG_MM = 5e-4
_OUTLINE_DEPTH_MM = 1e-3


class NotVerified(Exception):
    """The reloaded file is not the intended change; ``mismatches`` name what differs."""

    def __init__(self, reason: str, mismatches: list[str]) -> None:
        super().__init__(reason)
        self.reason = reason
        self.mismatches = mismatches


@dataclass(frozen=True)
class Outline:
    """The board outline as an axis-aligned rectangle, page frame. ``cutouts`` are the bounding
    boxes of the slots (closed Edge.Cuts loops inside it, issue 132): material is missing there."""

    box: Box
    cutouts: tuple[Box, ...] = ()

    @property
    def origin(self) -> Point:
        return (self.box[0], self.box[1])


@dataclass
class Part:
    """One footprint as read from its raw tokens."""

    reference: str
    node: Any
    at: Point  # page frame, as stored
    angle: float  # as stored
    locked: bool
    side: str  # "front" or "back"
    through_hole: bool
    box: Box  # hull of the courtyard and the pads (the pads alone without a courtyard), page frame
    box_source: str  # "courtyard" (it has one, the pads are added) or "pads"
    pads: tuple[raw_geometry.PadGeometry, ...] = ()  # raw pads, page frame (the box source where no courtyard exists)
    side_known: bool = True  # False: the footprint's (layer ...) is neither F.Cu nor B.Cu, so ``side`` is a guess
    # (``box`` when it was measured, {side: the boxes the part takes there}); see ``_side_boxes`` (issue 559)
    extents: tuple[Box, dict[str, tuple[Box, ...]]] | None = None
    # its number among the footprints with its reference, in file order from 1, measured or not, and how many there
    # are: what tells namesakes apart (issue 568; a uuid can be shared too, issue 606)
    copy: int = 1
    copies: int = 1

    @property
    def key(self) -> tuple[str, int]:
        return self.reference, self.copy

    def sides(self) -> set[str]:
        if not self.side_known:
            return {"front", "back"}
        if self.extents is not None:
            return {side for side, boxes in self.extents[1].items() if boxes}
        return {"front", "back"} if self.through_hole else {self.side}

    def boxes_on(self, side: str, box: Box) -> tuple[Box, ...]:
        """What the part takes on ``side`` when its box is ``box``: the measured boxes moved along. Without
        them, with an unknown side or with a ``box`` that is no translation of the measured one (a turned
        part: use ``posed``), the whole ``box`` on every side the part has."""
        if side not in self.sides():
            return ()
        if self.extents is not None and self.side_known:
            measured, by_side = self.extents
            dx, dy = box[0] - measured[0], box[1] - measured[1]
            if abs(box[2] - measured[2] - dx) < 1e-5 and abs(box[3] - measured[3] - dy) < 1e-5:
                return tuple(shift(b, dx, dy) for b in by_side[side])
        return (box,)


# --------------------------------------------------------------------------- reading


def is_locked(footprint: Any) -> bool:
    """``(locked yes)`` (or ``(locked)``) or the older bare ``locked`` atom on a footprint node."""
    for child in footprint.children:
        if child.is_atom:
            if child.value == "locked":
                return True
        elif child.name == "locked":
            return not child.values or str(child.values[0]) != "no"
    return False


def locked_references(root: Any) -> set[str]:
    """References whose footprint is locked (read raw; needs no courtyard or pad). Of footprints that share a
    reference the first one counts: it is the one a move by reference takes (issue 568)."""
    return {ref for node, (ref, copy) in _copies(root) if copy == 1 and is_locked(node)}


def reference_count(root: Any, reference: str) -> int:
    """How many footprints on the board carry ``reference``."""
    return sum(ref == reference for _node, (ref, _copy) in _copies(root))


def _copies(root: Any) -> list[tuple[Any, tuple[str, int]]]:
    """Every footprint node in file order with its key: its reference and its number among those that share it."""
    count: Counter[str] = Counter()
    out = []
    for node in root.children:
        if not node.is_atom and node.name == "footprint":
            ref = raw_geometry.reference_of(node)
            count[ref] += 1
            out.append((node, (ref, count[ref])))
    return out


def _num(value: Any) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise RawGeometryError(f"{value!r} is not a finite number")
    return number


def _local_points(node: Any) -> list[Point]:
    """The footprint-local points of one ``fp_*`` courtyard item (its extent is taken after
    the move to the page, so an arc keeps its exact box)."""
    name = node.name
    if name == "fp_line":
        pts = [node.find("start"), node.find("end")]
    elif name == "fp_circle":
        pts = [node.find("center"), node.find("end")]
    elif name == "fp_arc":
        pts = [node.find("start"), node.find("mid"), node.find("end")]
    else:
        return []
    out = []
    for p in pts:
        if p is None or len(p.values) < 2:
            raise RawGeometryError(f"({name} ...) has a point without x and y")
        out.append((_num(p.values[0]), _num(p.values[1])))
    return out


def _courtyard_points(fp: Any, at: Point, angle: float, layers: tuple[str, ...] = ("F.CrtYd", "B.CrtYd")) -> list[Point]:
    """Points whose box is the courtyard's on ``layers`` with the footprint at ``at`` and ``angle``. Raises
    ``RawGeometryError`` for a polygon or curve that cannot be read: its extent is unknown, not zero."""
    out: list[Point] = []
    for node in fp.children:
        if node.is_atom or not (node.name or "").startswith("fp_"):
            continue
        layer = node.find("layer")
        if layer is None or not layer.values or layer.values[0] not in layers:
            continue
        if node.name in ("fp_rect", "fp_poly", "fp_curve"):  # a rectangle can be turned, a polygon hold arcs, a curve bulge
            found = raw_geometry.extent(raw_geometry._outline_item(node, "fp_", fp, at, angle))
            if found is None:
                raise RawGeometryError(f"a collinear arc in {node.name} on {layer.values[0]}")
            out += found
            continue
        local = _local_points(node)
        if not local:
            continue
        page = [raw_geometry.place(at, angle, p) for p in local]
        if node.name == "fp_circle":
            cx, cy = page[0]
            r = math.dist(local[0], local[1])
            out += [(cx - r, cy - r), (cx + r, cy + r)]
        elif node.name == "fp_arc":
            extent = raw_geometry.arc_extent(*page)
            out += extent if extent is not None else page
        else:
            out += page
    return out


def _pad_points(pads: tuple[raw_geometry.PadGeometry, ...], side: str | None = None, owner: str = "") -> list[Point]:
    """Page points whose box holds the copper of ``pads`` on board ``side``, or on every side each pad is on: each
    padstack layer by its own shape, size and offset, a custom pad with its primitives (issues 233, 601). Raises,
    naming ``owner`` and the pad, for a layer that is not measured."""
    out: list[Point] = []
    for pad in pads:
        # no side named: a pad whose layers name none counts as mounted on either
        for on in (side,) if side else sorted(_pad_sides(pad, "front") | _pad_sides(pad, "back")):
            for x0, y0, x1, y1 in raw_geometry.layer_boxes(pad, owner, raw_geometry.side_copper(pad, on, owner)):
                out += [raw_geometry.place(pad.at_mm, pad.angle_deg, c) for c in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    return out


def _box(points: list[Point]) -> Box:
    return (min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points))


def _owner(node: Any) -> str:
    return f"footprint {raw_geometry.reference_of(node) or '?'}"


def _drilled(pad: raw_geometry.PadGeometry) -> bool:
    return pad.kind in ("thru_hole", "np_thru_hole")


def _pad_sides(pad: raw_geometry.PadGeometry, mounted: str) -> set[str]:
    """The board sides a pad is on: both when it is drilled, else by its ``(layers ...)`` (the mounted side
    when they name none)."""
    if _drilled(pad) or any(t.startswith(("*.", "F&B.")) for t in pad.layers):
        return {"front", "back"}
    named = {side for prefix, side in (("F.", "front"), ("B.", "back")) if any(t.startswith(prefix) for t in pad.layers)}
    return named or {mounted}


def _drilled_box(node: Any, pad: raw_geometry.PadGeometry, side: str | None, owner: str) -> Box:
    """The box of a drilled pad on ``side`` (None: on both): its copper and its hole, which can be the wider one.
    KiCad's own rule (pth_inside_courtyard) looks at the hole only; the copper ring is counted too, as the
    hull of courtyard and pads counts it."""
    points = _pad_points((pad,), side, owner)
    drill = node.find("drill")
    # the hole's size atoms; (offset x y) is a child list, and "oval" a word
    sizes = [_num(c.value) for c in drill.children if c.is_atom and c.value != "oval"][:2] if drill is not None else []
    if sizes:
        w, h = sizes[0] / 2, sizes[-1] / 2
        points += [raw_geometry.place(pad.at_mm, pad.angle_deg, c) for c in ((-w, -h), (w, -h), (w, h), (-w, h))]
    return _box(points)


def _drilled_boxes(node: Any, pads: tuple[raw_geometry.PadGeometry, ...], side: str | None = None) -> tuple[Box, ...]:
    nodes = [c for c in node.children if not c.is_atom and c.name == "pad"]
    return tuple(_drilled_box(n, p, side, _owner(node)) for n, p in zip(nodes, pads, strict=True) if _drilled(p))


def _pad_hull(node: Any, pads: tuple[raw_geometry.PadGeometry, ...]) -> list[Point]:
    """Points whose box holds all ``pads`` of footprint ``node``, their holes and offset copper included."""
    return _pad_points(pads, None, _owner(node)) + [c for b in _drilled_boxes(node, pads) for c in (b[:2], b[2:])]


def _side_boxes(node: Any, at: Point, angle: float, mounted: str, pads: tuple[raw_geometry.PadGeometry, ...]) -> dict[str, tuple[Box, ...]]:
    """What a footprint takes on each board side, after KiCad's courtyard rules (measured, issue 559):
    a side with a courtyard of its own layer takes the hull of it and the pads on that side; the mounted
    side without one takes the hull of its pads, and so does a side with undrilled pads when the footprint has no
    courtyard at all; any other side takes only its drilled pads, each by its own box, so
    a part fits between the pin rows of one on the other side. A pad counts with its copper on that side
    (``raw_geometry.side_copper``)."""
    yards = {side: _courtyard_points(node, at, angle, (layer,)) for side, layer in _COURTYARD.items()}
    out: dict[str, tuple[Box, ...]] = {}
    for side, yard in yards.items():
        holes = _drilled_boxes(node, pads, side)
        own = tuple(p for p in pads if side in _pad_sides(p, mounted))
        bare = not any(yards.values()) and any(not _drilled(p) for p in own)
        if yard or side == mounted or bare:
            points = yard + _pad_points(own, side, _owner(node)) + [c for b in holes for c in (b[:2], b[2:])]
            out[side] = (_box(points),) if points else ()
        else:
            out[side] = holes
    return out


def read_parts(root: Any, only: set[str] | None = None, unmeasured: list[str] | None = None) -> list[Part]:
    """Every footprint (or only those whose reference is in ``only``), in file order, with its raw
    box. Raises ``RawGeometryError`` naming a measured footprint with no courtyard and no pad, or a
    token that is not a number; a footprint left out by ``only`` is not measured. With a list passed
    as ``unmeasured`` a footprint with no courtyard and no pad is left out of the result and its name
    appended to that list instead (it is absent from every box check, never a pass of one)."""
    geometry = raw_geometry.read_footprints(root, only)
    numbered = _copies(root)
    copies = Counter(ref for _node, (ref, _copy) in numbered)
    parts = []
    for (node, (_ref, copy)), geo in zip([n for n in numbered if only is None or n[1][0] in only], geometry, strict=True):
        # the hull of the courtyard and the pads: an adopted footprint can have pads outside its courtyard (issue 228)
        points = _courtyard_points(node, geo.at_mm, geo.angle_deg)
        source = "courtyard" if points else "pads"
        points = points + _pad_hull(node, geo.pads)
        if not points:
            name = geo.reference or f"lib_id {geo.lib_id or '?'}"  # never a bare id that could equal a reference
            if unmeasured is None:
                raise RawGeometryError(f"footprint {name} has no courtyard and no pad to measure")
            unmeasured.append(name)
            continue
        layer = node.find("layer")
        box = _box(points)
        parts.append(Part(
            geo.reference, node, geo.at_mm, geo.angle_deg, is_locked(node), geo.side,
            any(p.kind == "thru_hole" for p in geo.pads), box, source, geo.pads,
            layer is not None and layer.values[:1] in (["F.Cu"], ["B.Cu"]),
            (box, _side_boxes(node, geo.at_mm, geo.angle_deg, geo.side, geo.pads)),
            copy, copies[geo.reference],
        ))
    return parts


def box_at(part: Part, at: Point, angle: float) -> Box:
    """The part's box if its footprint stood at page ``at`` with ``angle``, from the same raw
    courtyard items and pads as ``read_parts`` (their hull). Pad angles are stored
    board-absolute, so a pad turns with the footprint by the difference of the angles."""
    yard = _courtyard_points(part.node, at, angle) if part.box_source == "courtyard" else []
    return _box(yard + _pad_hull(part.node, _posed_pads(part, at, angle)))


def _posed_pads(part: Part, at: Point, angle: float) -> tuple[raw_geometry.PadGeometry, ...]:
    out = []
    cos_sin = raw_geometry.angle_cos_sin(part.angle)  # inverse of place(): page offset -> footprint-local
    for pad in part.pads:
        dx, dy = pad.at_mm[0] - part.at[0], pad.at_mm[1] - part.at[1]
        local = (dx * cos_sin[0] - dy * cos_sin[1], dx * cos_sin[1] + dy * cos_sin[0])
        out.append(replace(pad, at_mm=raw_geometry.place(at, angle, local), angle_deg=pad.angle_deg + (angle - part.angle)))
    return tuple(out)


def posed(part: Part, at: Point, angle: float) -> Part:
    """``part`` as it would be measured with its footprint at page ``at`` and ``angle`` (its node stays as read)."""
    pads, box = _posed_pads(part, at, angle), box_at(part, at, angle)
    return replace(part, at=at, angle=angle, pads=pads, box=box,
                   extents=(box, _side_boxes(part.node, at, angle, part.side, pads)))


def outline_rect(root: Any) -> tuple[Outline | None, str | None]:
    """``(outline, problem)``. ``outline`` is the Edge.Cuts rectangle when the board's outline is
    exactly one axis-aligned rectangle (one ``gr_rect``, or four axis-aligned ``gr_line`` that close
    it); ``None`` with ``problem`` None when there is no outline at all; ``None`` with a reason
    otherwise (a polygon, an arc or circle, a footprint on Edge.Cuts, a rectangle turned off the axes,
    an open or doubled chain)."""
    outline = raw_geometry.read_board_outline(root)
    if outline.bbox_mm is None and not outline.items and not outline.problems:
        return None, None
    if outline.problems:
        return None, "Edge.Cuts is not read exactly: " + "; ".join(outline.problems)
    if any(item.footprint_uuid is not None for item in outline.items):
        return None, "a footprint carries Edge.Cuts items"
    x0, y0, x1, y1 = outline.bbox_mm  # type: ignore[misc]
    items = list(outline.items)
    cutouts: tuple[Box, ...] = ()
    if len(items) > 1:
        # Slots (issue 132): closed loops strictly inside the outer loop. The rectangle test is made on
        # the outer loop's own items; the slots are reported as cutouts, never as part of the outline.
        parts = edge_loops.classify(root)
        if parts.outer is not None and parts.slots and not parts.problems and all(parts.outer.uuids):
            keep = set(parts.outer.uuids)
            outer_items = [item for item in items if item.uuid in keep]
            if len(outer_items) == len(parts.outer.uuids):
                items = outer_items
                x0, y0, x1, y1 = parts.outer.box
                cutouts = tuple(slot.box for slot in parts.slots)
    found = _rect_cutouts(items, (x0, y0, x1, y1))
    if found is not None:
        return Outline((x0, y0, x1, y1), tuple(found) + cutouts), None
    return None, (
        "the outline is not one axis-aligned rectangle (one gr_rect, or four closing gr_line, "
        "optionally with each corner replaced by a quarter-circle gr_arc); "
        f"its items are {sorted({item.kind for item in items})}"
    )


def _rect_cutouts(items: list[Any], box: Box) -> list[Box] | None:
    """The loop's own items (``gr_rect``, four closing ``gr_line``, or such a rectangle with quarter-arc
    corners) read as an axis-aligned rectangle with box ``box``: the boxes of the material its corner
    arcs cut away (none for a plain rectangle); None when it is not one."""
    x0, y0, x1, y1 = box
    kinds = [item.kind for item in items]
    if kinds == ["rect"]:
        return []
    if kinds == ["line"] * 4:
        sides = set()
        for item in items:
            (ax, ay), (bx, by) = item.points
            if abs(ax - bx) < _EPS and abs(min(ay, by) - y0) < _EPS and abs(max(ay, by) - y1) < _EPS:
                if abs(ax - x0) < _EPS:
                    sides.add("left")
                elif abs(ax - x1) < _EPS:
                    sides.add("right")
            elif abs(ay - by) < _EPS and abs(min(ax, bx) - x0) < _EPS and abs(max(ax, bx) - x1) < _EPS:
                if abs(ay - y0) < _EPS:
                    sides.add("top")
                elif abs(ay - y1) < _EPS:
                    sides.add("bottom")
        if sides == set(EDGES):
            return []
    if "arc" in kinds:
        return _rounded_corner_cutouts(items, box)
    return None


def _strips(radius: float) -> int:
    """Strips per corner: the cut-out is covered from outside, never under-covered, and a strip
    reaches at most about 0.4 mm past the arc (for a radius up to 32 mm)."""
    return min(64, max(8, math.ceil(2 * radius)))


_ARC_TOL = 1e-4  # mm; board_outline rounds the arc points to 6 decimals


def _circle_centre(a: Point, m: Point, b: Point) -> Point | None:
    (x1, y1), (x2, y2), (x3, y3) = a, m, b
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return None
    s1, s2, s3 = x1 * x1 + y1 * y1, x2 * x2 + y2 * y2, x3 * x3 + y3 * y3
    return ((s1 * (y2 - y3) + s2 * (y3 - y1) + s3 * (y1 - y2)) / d,
            (s1 * (x3 - x2) + s2 * (x1 - x3) + s3 * (x2 - x1)) / d)


def _rounded_corner_cutouts(items: list[Any], box: Box) -> list[Box] | None:
    """The outer loop is an axis-aligned rectangle whose corners are replaced by quarter arcs:
    ``gr_line`` items on the box sides and at most one ``gr_arc`` per corner, each read from its raw
    ``(start)``, ``(mid)``, ``(end)``. The loop is already known to be one closed chain, so lines on
    the sides plus one corner arc each make exactly the rounded rectangle. Returns the material the
    arcs cut away, as boxes that cover it (strips of the square between the arc and the corner), or
    None when anything else is in the loop: a circle, a half or three-quarter arc, an arc not at a
    corner, an arc turned inward, a radius over half the shorter side, a line off the sides."""
    x0, y0, x1, y1 = box
    half = min(x1 - x0, y1 - y0) / 2
    seen: set[tuple[int, int]] = set()
    cutouts: list[Box] = []
    for item in items:
        if item.kind == "line":
            (ax, ay), (bx, by) = item.points
            on_x = abs(ax - bx) < _EPS and min(abs(ax - x0), abs(ax - x1)) < _EPS
            on_y = abs(ay - by) < _EPS and min(abs(ay - y0), abs(ay - y1)) < _EPS
            if not (on_x or on_y):
                return None
            continue
        if item.kind != "arc":
            return None
        a, m, b = item.points
        centre = _circle_centre(a, m, b)
        if centre is None:
            return None
        cx, cy = centre
        radius = math.dist(centre, a)
        if radius <= _ARC_TOL or radius > half + _ARC_TOL:
            return None
        # a quarter arc: its end points lie on the horizontal and the vertical through the centre,
        # its mid point in the quadrant they span, the corner they span is a corner of the box
        horizontal = [p for p in (a, b) if abs(p[1] - cy) < _ARC_TOL and abs(abs(p[0] - cx) - radius) < _ARC_TOL]
        vertical = [p for p in (a, b) if abs(p[0] - cx) < _ARC_TOL and abs(abs(p[1] - cy) - radius) < _ARC_TOL]
        if len(horizontal) != 1 or len(vertical) != 1 or abs(math.dist(centre, m) - radius) > _ARC_TOL:
            return None
        sx = 1 if horizontal[0][0] > cx else -1
        sy = 1 if vertical[0][1] > cy else -1
        if (m[0] - cx) * sx <= _ARC_TOL or (m[1] - cy) * sy <= _ARC_TOL:
            return None
        corner = (cx + sx * radius, cy + sy * radius)
        if min(abs(corner[0] - x0), abs(corner[0] - x1)) > _ARC_TOL or min(abs(corner[1] - y0), abs(corner[1] - y1)) > _ARC_TOL:
            return None
        if (sx, sy) in seen:
            return None
        seen.add((sx, sy))
        n = _strips(radius)
        for k in range(n):
            # strip edges at equal steps of the angle, dense where the arc is steep
            u0, u1 = radius * math.sin(math.pi / 2 * k / n), radius * math.sin(math.pi / 2 * (k + 1) / n)
            v0 = radius * math.cos(math.pi / 2 * (k + 1) / n)  # the arc's lowest point over the strip
            xa, xb = cx + sx * u0, cx + sx * u1
            ya, yb = cy + sy * v0, cy + sy * radius
            cutouts.append((min(xa, xb), min(ya, yb), max(xa, xb), max(ya, yb)))
    return cutouts


class RoundedCornerUnreadable(Exception):
    """The outer loop has an arc that is not a quarter-circle corner of a rectangle."""


class OutlineNotRectangular(Exception):
    """The outer loop is lines only and not one axis-aligned rectangle."""


def _is_stadium(items: list[Any], box: Box) -> bool:
    """Exactly two convex semicircle arcs, each with the box's shorter side as diameter, on opposite
    ends of the box (a circle when the box is square), joined by two lines (none for a circle). Read
    from the raw (start) (mid) (end): the centre is the chord's mid point and sits where the box puts
    it, the arc's mid point lies outward from the box centre along the axis, perpendicular to the chord."""
    arcs = [i for i in items if i.kind == "arc"]
    lines = sum(i.kind == "line" for i in items)
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    d = min(w, h)
    square = abs(w - h) < 1e-3
    if len(arcs) != 2 or lines != (0 if square else 2):
        return False
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    outward = []
    for arc in arcs:
        a, m, b = arc.points
        centre = _circle_centre(a, m, b)
        if centre is None or abs(2 * math.dist(centre, a) - d) > 1e-3:
            return False
        if math.dist(centre, ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)) > 1e-3:
            return False
        u = ((m[0] - centre[0]) / (d / 2), (m[1] - centre[1]) / (d / 2))
        if min(abs(u[0]), abs(u[1])) > 1e-3:  # |u| = 1 by the fitted circle, one component 0
            return False  # the mid point is not straight out along an axis
        if abs((b[0] - a[0]) * u[0] + (b[1] - a[1]) * u[1]) > 1e-3:
            return False  # the chord is not perpendicular to it
        if square:
            want = (cx, cy)
        elif w > h:
            want = (x0 + d / 2, cy) if u[0] < 0 else (x1 - d / 2, cy)
        else:
            want = (cx, y0 + d / 2) if u[1] < 0 else (cx, y1 - d / 2)
        if (not square and abs(u[0] if w > h else u[1]) < 0.5) or math.dist(centre, want) > 1e-3:
            return False
        outward.append(u)
    return abs(outward[0][0] + outward[1][0]) < 1e-3 and abs(outward[0][1] + outward[1][1]) < 1e-3


def _is_plain_rectangle_poly(item: Any) -> bool:
    """A ``gr_poly`` of four axis-aligned corners (a closing repeat of the first point allowed)."""
    pts = list(item.contour.items) if item.contour is not None else []
    if len(pts) == 5 and pts[0] == pts[-1]:
        pts = pts[:-1]
    if len(pts) != 4 or not all(isinstance(p, tuple) for p in pts):
        return False
    xs, ys = sorted({round(p[0], 6) for p in pts}), sorted({round(p[1], 6) for p in pts})
    return len(xs) == 2 and len(ys) == 2 and len({(round(p[0], 6), round(p[1], 6)) for p in pts}) == 4 and all(
        abs(pts[k][0] - pts[(k + 1) % 4][0]) < _EPS or abs(pts[k][1] - pts[(k + 1) % 4][1]) < _EPS for k in range(4))


def _items_box(items: list[Any]) -> Box | None:
    points = [p for i in items for p in (raw_geometry.extent(i) or ())]
    return _box(points) if points else None


def _outer_slot_boxes(items: list[Any]) -> tuple[Box, ...] | None:
    """The cut-away boxes of an outer loop given by its own items when it is understood (a rectangle
    with or without quarter-arc corners, a circle, a stadium, an axis-aligned rectangular ``gr_poly``);
    None when it is not. Raises ``RoundedCornerUnreadable`` for lines and arcs and
    ``OutlineNotRectangular`` for anything else that is not understood."""
    box = _items_box(items)
    if box is None:
        raise OutlineNotRectangular("the outer loop cannot be measured")
    found = _rect_cutouts(items, box)
    if found is not None:
        return tuple(found)
    if len(items) == 1 and items[0].kind == "circle":
        return ()
    if len(items) == 1 and items[0].kind == "poly" and _is_plain_rectangle_poly(items[0]):
        return ()
    line_arc = all(i.kind in ("line", "arc") for i in items)
    if line_arc and _is_stadium(items, box):
        return ()
    if line_arc and any(i.kind == "arc" for i in items):
        raise RoundedCornerUnreadable(
            "the outer loop has arcs the tool cannot read as quarter-arc corners of a rectangle "
            "(an arc off a quarter circle, a corner built from several arcs, a bite or notch in a side)")
    raise OutlineNotRectangular(
        "the outer loop is not one axis-aligned rectangle (lines only, a polygon or another shape: an L shape, for instance)")


class EdgeCutsUnreadable(Exception):
    """Edge.Cuts has items the tool cannot read as one outer loop with clean slots."""


def cutout_boxes(root: Any) -> tuple[Box, ...]:
    """The boxes of the material the outline is missing: a rectangle's rounded corners and the
    slots. Fail closed: a board with Edge.Cuts whose outer loop is not understood (a rectangle, quarter-arc
    rectangle, circle, stadium or axis-aligned rectangular ``gr_poly``), or whose Edge.Cuts has any other
    problem (a stray or open item, a slot that touches, a missing uuid cannot hide it), raises; only a board
    with no Edge.Cuts at all returns ``()``."""
    outline, _ = outline_rect(root)
    if outline is not None:
        return outline.cutouts
    read = raw_geometry.read_board_outline(root)
    if not read.items and not read.problems:
        return ()  # no Edge.Cuts at all: nothing to measure against, as before
    if read.problems:
        raise EdgeCutsUnreadable("Edge.Cuts is not read exactly: " + "; ".join(read.problems))
    if any(i.footprint_uuid is not None for i in read.items):
        raise EdgeCutsUnreadable("a footprint carries Edge.Cuts items")
    parts = edge_loops.classify(root)
    # the gr_ items in file order are read.items one to one (no problems, no footprint items), so the
    # outer loop's nodes pick their items by position, never by uuid
    nodes = [n for n in root.children if not n.is_atom and n.name in edge_loops.EDGE_KINDS
             and n.find("layer") is not None and n.find("layer").values[:1] == ["Edge.Cuts"]]
    if parts.outer is None or len(nodes) != len(read.items):
        raise EdgeCutsUnreadable("Edge.Cuts has no outer loop that can be read: " + "; ".join(parts.problems))
    position = {id(n): k for k, n in enumerate(nodes)}
    if any(id(n) not in position for n in parts.outer.nodes):
        raise EdgeCutsUnreadable("the outer loop of Edge.Cuts cannot be matched to its items")
    cuts = _outer_slot_boxes([read.items[position[id(n)]] for n in parts.outer.nodes])
    if parts.problems:
        raise EdgeCutsUnreadable("Edge.Cuts has problems besides the outer loop: " + "; ".join(parts.problems))
    return tuple(cuts or ()) + tuple(slot.box for slot in parts.slots)


def overlap(a: Box, b: Box) -> bool:
    """Whether two boxes share area (touching edges do not)."""
    return a[0] < b[2] - _EPS and b[0] < a[2] - _EPS and a[1] < b[3] - _EPS and b[1] < a[3] - _EPS


def inside(box: Box, rect: Box) -> bool:
    return box[0] >= rect[0] - _EPS and box[1] >= rect[1] - _EPS and box[2] <= rect[2] + _EPS and box[3] <= rect[3] + _EPS


def shift(box: Box, dx: float, dy: float) -> Box:
    return (box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy)


def courtyard_gap(pcb: Path) -> float | None:
    """The distance the board's custom rules ask courtyards to keep: the largest minimum any ``courtyard_clearance``
    constraint sets, whatever its condition (it can only report more), 0 without one; None when the rules cannot be read."""
    path = pcb.with_suffix(dru.DRU_SUFFIX)
    try:
        if not pcb.is_file():
            return None  # no board here: its rules file cannot be told from a missing one
        if not path.is_file():
            return 0.0
        rules, _version, problems = dru.parse(path.read_bytes().decode("utf-8"))  # bytes: a lone CR is no line end for KiCad
    except Exception:  # noqa: BLE001 - unreadable rules say nothing about the distance
        return None
    minima = [c.min_mm for r in rules for c in r.constraints if c.kind == "courtyard_clearance"]
    if problems or any(v is None for v in minima):
        return None
    return max([0.0, *minima])


def _outline_on(part: Part, side: str, boxes: tuple[Box, ...]) -> tuple[Any, bool]:
    """``(area, doubt)``: what the part takes on ``side``, by outline, when its boxes there are ``boxes``. The area is the
    courtyard and each pad by its own box. None where the box is the measure: no courtyard on the side, a courtyard that
    is an axis-parallel rectangle (the box holds it and the pads, issue 228), a turned part or one not measured. ``doubt``:
    a courtyard is there and its outline cannot be used, so the box stands in."""
    import shapely

    if not part.side_known or part.extents is None:
        return None, False
    measured, by_side = part.extents
    dx, dy = boxes[0][0] - by_side[side][0][0], boxes[0][1] - by_side[side][0][1]
    if len(by_side[side]) != len(boxes) or any(math.dist(shift(a, dx, dy), b) > 1e-5 for a, b in zip(by_side[side], boxes, strict=True)):
        return None, False
    layer = _COURTYARD[side]
    try:
        if not _courtyard_points(part.node, part.at, part.angle, (layer,)):
            return None, False
        area, _broken, _rings = courtyard_area.side_area(part.node, part.at, part.angle, layer, _OUTLINE_SAG_MM)
        if area is None:
            return None, True
        if shapely.box(*area.bounds).area - area.area < 1e-6:
            return None, False
        own = tuple(p for p in part.pads if side in _pad_sides(p, part.side))
        corners = _pad_points(own, side, _owner(part.node))
        pads = [shapely.Polygon(corners[i:i + 4]) for i in range(0, len(corners), 4)]
        holes = [shapely.box(*b) for b in _drilled_boxes(part.node, part.pads, side)]
        whole = shapely.union_all([area, *pads, *holes])
        return shapely.transform(whole, lambda c: c + (dx, dy)), False
    except Exception:  # noqa: BLE001 - what cannot be measured by outline counts as its box
        return None, True


def _meet(a: Part, boxes_a: tuple[Box, ...], b: Part, boxes_b: tuple[Box, ...], side: str, gap: float | None) -> bool | list[Part]:
    """Whether two parts whose boxes overlap on ``side`` meet there: False, or True, or the parts whose box stood in for
    an outline that cannot be used. ``gap`` None: the rules are not known, so the boxes decide."""
    import shapely

    if gap is None:
        return True
    (area_a, doubt_a), (area_b, doubt_b) = _outline_on(a, side, boxes_a), _outline_on(b, side, boxes_b)
    doubted = [p for p, doubt in ((a, doubt_a), (b, doubt_b)) if doubt]
    if area_a is None and area_b is None:
        return doubted or True
    area_a = area_a if area_a is not None else shapely.union_all([shapely.box(*x) for x in boxes_a])
    area_b = area_b if area_b is not None else shapely.union_all([shapely.box(*x) for x in boxes_b])
    if area_a.buffer(-_OUTLINE_DEPTH_MM).intersects(area_b) or area_a.distance(area_b) < gap:
        return doubted or True
    return False


def _overlapping(movers: list[int], parts: list[Part], taken: list[dict[str, tuple[Box, ...]]],
                 gap: float | None) -> list[tuple[int, int, list[Part]]]:
    """``(mover, other, parts that count by their box for want of an outline)`` for the parts that meet on one board side,
    each pair once: the boxes (``taken``) first, then the outlines (``_meet``; ``gap`` None keeps the boxes)."""
    out: dict[frozenset[int], tuple[int, int, list[Part]]] = {}
    for i in movers:
        for j, theirs in enumerate(taken):
            if i == j or frozenset((i, j)) in out:
                continue
            for side in _COURTYARD:
                if any(overlap(a, b) for a in taken[i][side] for b in theirs[side]):
                    if met := _meet(parts[i], taken[i][side], parts[j], theirs[side], side, gap):
                        out[frozenset((i, j))] = (i, j, [] if met is True else met)
                        break
    return list(out.values())


def _taken(part: Part, box: Box) -> dict[str, tuple[Box, ...]]:
    return {side: part.boxes_on(side, box) for side in _COURTYARD}


def _identity(reference: str, copy: int, copies: int, node: Any, at: Point | None) -> dict:
    return {"reference": reference, "copy": copy, "copies": copies,
            "uuid": raw_geometry.direct_uuid(node) or None, "at_page_mm": [round(v, 6) for v in at] if at else None}


def identities(root: Any) -> dict[int, dict]:
    """What ``which`` says of every footprint of the board (its position null when it cannot be read), by ``id`` of its node."""
    every = _copies(root)
    copies = Counter(ref for _node, (ref, _copy) in every)
    out = {}
    for node, (ref, copy) in every:
        try:
            at = raw_geometry.at_of(node, f"footprint {ref or '?'}")[:2]
        except RawGeometryError:
            at = None
        out[id(node)] = _identity(ref, copy, copies[ref], node, at)
    return out


def namesakes(root: Any) -> dict[int, dict]:
    """``identities`` of the footprints whose reference several share: only these need a ``which`` in a report."""
    return {key: one for key, one in identities(root).items() if one["copies"] > 1}


def _pair(a: Part, b: Part, boxed: list[Part] | tuple = ()) -> dict:
    """The two parts of one overlap by reference, plus ``which``: those of them whose reference several footprints share,
    and ``by_box``: those whose box stood in for a courtyard outline that cannot be used."""
    a, b = sorted((a, b), key=lambda p: p.key)
    which = [_identity(p.reference, p.copy, p.copies, p.node, p.at) for p in (a, b) if p.copies > 1]
    by_box = sorted(p.reference for p in boxed)
    return {"between": [a.reference, b.reference], **({"which": which} if which else {}), **({"by_box": by_box} if by_box else {})}


def pair_text(pair: dict) -> str:
    """An overlap as words for a refusal: the references, and which footprint a shared one means."""
    which = [f"{w['reference'] or 'the footprint without a reference'} number {w['copy']} of {w['copies']} in the file, "
             f"uuid {w['uuid']}, at page {w['at_page_mm']}" for w in pair.get("which", ())]
    if by_box := pair.get("by_box"):
        which.append(f"counted by its box for want of a usable courtyard outline: {', '.join(by_box)}")
    if reason := pair.get("boxes_only"):
        which.append(f"counted by their boxes, {reason}")
    return str(pair["between"]) + (f" ({'; '.join(which)})" if which else "")


def collisions(moved: dict[str, Box], parts: list[Part], pcb: Path | None = None) -> list[dict]:
    """Courtyard overlaps involving a part in ``moved`` (reference -> its planned box), the other
    parts at their current boxes, side by side (``_side_boxes``): a front part and a back part meet only
    at a drilled pad or where one also has a courtyard on the other's side (or, with no courtyard at all,
    pads there). Each pair of footprints is listed once, with ``which`` for a shared reference (``_pair``).
    With ``pcb`` (the board, for its custom rules) courtyards that are no axis-parallel rectangle are compared by their
    outlines (``_meet``); without it by their boxes.
    Raises ``RawGeometryError`` for a reference in ``moved`` that several parts share (the plan does not say
    which one it means) and ``KeyError`` for one no part has."""
    index: dict[str, list[int]] = {}
    for i, p in enumerate(parts):
        index.setdefault(p.reference, []).append(i)
    if shared := sorted(ref for ref in moved if len(index[ref]) > 1):
        raise RawGeometryError(f"several footprints carry the reference {', '.join(shared)}")
    taken = [_taken(p, moved.get(p.reference, p.box)) for p in parts]
    gap = None if pcb is None else courtyard_gap(pcb)
    unread = {"boxes_only": "the custom rules cannot be read"} if pcb is not None and gap is None else {}
    return [{**_pair(parts[i], parts[j], boxed), **unread}
            for i, j, boxed in _overlapping([index[ref][0] for ref in moved], parts, taken, gap)]


COLLISION_NOTE = (
    "collisions lists the courtyard overlaps in which a footprint this call moved takes part (boxes of courtyard and pads "
    "first; where a courtyard is no axis-parallel rectangle, its outline and each pad; an entry's by_box names footprints "
    "whose outline is open, crossing or unreadable and counted as its box, which can be a false alarm), "
    "existed_before marking one that was there before the call; it is a measurement of those footprints only, and a count of 0 says "
    "only that none was measured. Sides count as in KiCad's courtyard rules: front courtyards count against front ones, back against "
    "back ones, and two footprints on opposite sides only at a drilled pad of one of them or where one also has a courtyard on the "
    "other's side (or, with no courtyard at all, pads there). A footprint with neither "
    "courtyard nor pad, or whose side cannot be read, is named under collisions_not_measured and is "
    "absent from the check. Each overlapping pair of footprints is one entry; where several footprints on the board share a "
    "reference (or have none), which tells the ones meant apart: copy (its number among them in file order), copies, uuid and "
    "at_page_mm (its position on the page after the call), and not_measured_which does so for those not measured. "
    "collision_check not_measured means the check could not run and no count is given."
)


def _numbered(parts: list[Part]) -> dict[tuple[str, int], Part]:
    """The parts by their key (a move keeps the file order). Raises rather than drop one of two with the same key."""
    out = {p.key: p for p in parts}
    if len(out) != len(parts):
        double = sorted({ref or "(no reference)" for (ref, _copy), n in Counter(p.key for p in parts).items() if n > 1})
        raise RawGeometryError(f"footprints that share the reference {', '.join(double)} cannot be told apart")
    return out


def moved_collisions(before: list[Part], after: list[Part], moved: set[str], blind: set[str] | None = None,
                     gap: float | None = None) -> list[dict]:
    """Courtyard overlaps in which a footprint of ``moved`` takes part, in ``after``; each with
    ``existed_before``: the pair also overlapped in ``before`` (a footprint new in ``after`` has no before).
    Of footprints that share a reference only those whose pose changed count as moved. When none changed all
    of them count, except for a reference in ``blind``: a footprint of that name could not be measured, is
    not in ``after`` and may be the one that moved. Each pair of footprints is one entry (``_pair``)."""
    old, new = _numbered(before), _numbered(after)

    def changed(key: tuple[str, int]) -> bool:
        was = old.get(key)
        return was is None or (was.at, was.angle, was.box) != (new[key].at, new[key].angle, new[key].box)

    changed_refs = {key[0] for key in new if changed(key)}
    movers = {k for k in new if k[0] in moved and (changed(k) or k[0] not in changed_refs | (blind or set()))}

    def pairs(parts: dict[tuple[str, int], Part]) -> dict[tuple, list[Part]]:
        keys, listed = list(parts), list(parts.values())
        found = _overlapping([i for i, k in enumerate(keys) if k in movers], listed, [_taken(p, p.box) for p in listed], gap)
        return {tuple(sorted((keys[i], keys[j]))): boxed for i, j, boxed in found}

    was = set(pairs(old))
    return [{**_pair(new[a], new[b], boxed), "existed_before": (a, b) in was} for (a, b), boxed in pairs(new).items()]


def collision_report(before_root: Any, after_parts: Callable[[list[str]], list[Part]] | Any, moved: set[str],
                     pcb: Path | None = None) -> dict:
    """The full collision fields of a call that moved ``moved`` (references), read raw: ``before_root`` is
    the board before and ``after_parts`` the board after (a parsed root) or a callable giving its parts.
    ``pcb`` as in ``collisions``; rules that cannot be read leave the boxes and add ``collision_outlines_not_used``.
    Never raises: a board that cannot be read gives ``collision_check: not_measured`` and a reason."""
    blind: list[str] = []
    try:
        before = read_parts(before_root, unmeasured=[])
        after = after_parts(blind) if callable(after_parts) else read_parts(after_parts, unmeasured=blind)
        blind += [p.reference or "a footprint without a reference" for p in after if not p.side_known]
        known = [p for p in before if p.side_known]
        fresh = [p for p in after if p.side_known]
        board = before_root if callable(after_parts) else after_parts  # a planned move leaves every reference as it is
        every = _copies(board)
        measured = {p.key for p in fresh}
        unread = [(node, key) for node, key in every if key not in measured]  # raw references, "" too: ``blind`` holds shown names
        gap = None if pcb is None else courtyard_gap(pcb)
        found = moved_collisions(known, fresh, moved, {ref for _node, (ref, _copy) in unread}, gap)
        copies = Counter(ref for _node, (ref, _copy) in every)
        which = [_identity(ref, copy, copies[ref], node, raw_geometry.at_of(node, f"footprint {ref or '?'}")[:2])
                 for node, (ref, copy) in sorted(unread, key=lambda u: u[1]) if copies[ref] > 1]
    except Exception as exc:  # noqa: BLE001 - unknown never reads as no collision
        return {"collision_check": "not_measured", "collision_reason": f"the collision check could not run: {exc}"}
    return {"collision_check": "measured", "collisions": found, **({"collisions_not_measured": sorted(blind)} if blind else {}),
            **({"collision_outlines_not_used": "the custom rules cannot be read, so courtyards count as their boxes"}
               if pcb is not None and gap is None else {}),
            **({"not_measured_which": which} if which else {})}


def collision_fields(report: dict, detail: bool) -> dict:
    """``report`` as answer fields: the first 20 collisions with ``collisions_count`` unless ``detail`` (pass
    ``True`` where the collisions are decision data: a partial or refused answer)."""
    out = {k: v for k, v in report.items() if k != "collisions"}
    if "collisions" in report:
        out.update(output_detail.listing("collisions", report["collisions"], detail))
    return out


# --------------------------------------------------------------------------- writing


def _set_at(node: Any, x: float, y: float) -> None:
    at = node.find("at")
    write_layer.set_number(at, 0, x)
    write_layer.set_number(at, 1, y)


def set_locked(node: Any, locked: bool) -> None:
    """Make ``node`` (a footprint) locked or not: ``(locked yes)`` right after the library id, as
    KiCad writes it; an unlocked footprint carries no ``locked`` token."""
    for child in list(node.children):
        if child.is_atom:
            if child.value == "locked":
                node.children.remove(child)
        elif child.name == "locked":
            node.children.remove(child)
    if locked:
        token = write_layer.SExp.list("locked", write_layer.symbol("yes"))
        node.children.insert(1, token)


def _same_except(source: Any, memory: Any, reloaded: Any, changed_before: list[Any], changed_after: list[Any]) -> None:
    differences = _self_check.reload_differences(
        source=source, removed=changed_before, written=changed_after, memory=memory, reloaded=reloaded
    )
    if differences["missing"] or differences["unexpected"]:
        raise NotVerified(
            "the reloaded file is not the intended change: " + _self_check.describe(differences),
            differences["missing"] + differences["unexpected"],
        )


def save_footprint_edits(
    path: Path,
    edit: Callable[[Any, list[Part]], list[Any]],
    check: Callable[[Any, list[Part]], list[str]],
    needed: frozenset[str] = frozenset(),
) -> dict:
    """Load ``path`` twice (the source and a copy to edit), call ``edit(root, parts)`` (it changes
    footprint nodes in place and returns them), save through the write layer, and on the temporary
    sibling refuse unless (a) every top-level node other than the changed footprints equals the
    source and the changed ones equal what was saved, and (b) ``check(reloaded_root, parts)``, the
    tool's own raw re-measurement of the intended facts, returns no complaint. Returns
    ``{"changed": n}``, plus ``"not_measured"`` (names) when footprints with no courtyard and no pad
    stand on the board: they are left out of ``parts`` and of the checks, and the "every other node
    equals the source" proof still covers them. A footprint in ``needed`` with no shape is refused
    (``RawGeometryError``). Raises ``NotVerified`` (the file is untouched) or a write-layer error."""
    source = write_layer.load(path)
    root = write_layer.load(path)
    skipped: list[str] = []
    parts = read_parts(root, unmeasured=skipped)
    if bad := sorted(needed & set(skipped)):
        raise RawGeometryError(f"footprint(s) {bad} have no courtyard and no pad to measure: not changed")
    extra = {"not_measured": sorted(skipped)} if skipped else {}
    changed = edit(root, parts)
    if not changed:
        return {"changed": 0, **extra}
    before = [n for n in source.children if not n.is_atom and n.name == "footprint"]
    index = {id(n): i for i, n in enumerate(c for c in root.children if not c.is_atom and c.name == "footprint")}
    removed = [before[index[id(n)]] for n in changed]

    def verify(temp: Path) -> None:
        reloaded = write_layer.load(temp)
        _same_except(source, root, reloaded, removed, changed)
        complaints = check(reloaded, parts)
        if complaints:
            raise NotVerified("the reloaded file does not hold the intended placement: " + "; ".join(complaints[:5]), complaints)

    write_layer.save(root, path, verify=verify)
    return {"changed": len(changed), **extra}


def raw_at(root: Any, reference: str) -> Point | None:
    """The page ``(at x y)`` of the footprint with ``reference`` in ``root``, read raw."""
    for part in read_parts(root, unmeasured=[]):
        if part.reference == reference:
            return part.at
    return None


def write_lock_state(path: Path, wanted: dict[str, bool]) -> dict:
    """Set the lock of each footprint in ``wanted`` (reference -> locked) and prove it on the
    reload: those footprints hold exactly that state, nothing else on the board changed."""
    def edit(root: Any, parts: list[Part]) -> list[Any]:
        nodes = []
        for part in parts:
            if part.reference in wanted and part.locked != wanted[part.reference]:
                set_locked(part.node, wanted[part.reference])
                nodes.append(part.node)
        return nodes

    def check(reloaded: Any, parts: list[Part]) -> list[str]:
        after = {p.reference: p.locked for p in read_parts(reloaded, unmeasured=[])}
        return [f"{ref} is {'locked' if after.get(ref) else 'unlocked'}, intended {'locked' if want else 'unlocked'}"
                for ref, want in wanted.items() if after.get(ref) != want]

    return save_footprint_edits(path, edit, check, frozenset(wanted))


def write_trial_copy(path: Path, poses: dict[str, tuple[float, float, float]], locks: dict[str, bool]) -> dict:
    """One write of a throw-away placer copy: the ``poses`` and the lock states of ``locks`` together, both proven on
    the reload. One write instead of two, because a write of a large board takes tens of seconds (issue 726)."""
    def edit(root: Any, parts: list[Part]) -> list[Any]:
        nodes = []
        for part in parts:
            ref = part.reference
            moved = ref in poses
            if moved:
                _set_pose(part, poses[ref])
            relock = ref in locks and part.locked != locks[ref]
            if relock:
                set_locked(part.node, locks[ref])
            if moved or relock:
                nodes.append(part.node)
        return nodes

    def check(reloaded: Any, parts: list[Part]) -> list[str]:
        after = {p.reference: p for p in read_parts(reloaded, unmeasured=[])}
        bad = [f"{ref} is not {'locked' if want else 'unlocked'}" for ref, want in locks.items()
               if ref not in after or after[ref].locked != want]
        bad += [f"{ref} is not at {list(pose)}" for ref, pose in poses.items() if ref not in after
                or math.dist(after[ref].at, pose[:2]) > 1e-6 or not _same_angle(after[ref].angle, pose[2])]
        return bad

    return save_footprint_edits(path, edit, check, frozenset(poses) | frozenset(locks))


def write_positions(
    path: Path, targets: dict[str, Point], extra: Callable[[Any, list[Part]], list[str]] | None = None
) -> dict:
    """Set the page ``(at x y)`` of each footprint in ``targets`` (reference -> (x, y)); its angle,
    pads and texts stay as they are. The reload must hold exactly those positions, the same angles
    and the same locked state, and every other footprint where it was."""
    def edit(root: Any, parts: list[Part]) -> list[Any]:
        nodes = []
        for part in parts:
            if part.reference in targets and (abs(targets[part.reference][0] - part.at[0]) > 1e-9
                                              or abs(targets[part.reference][1] - part.at[1]) > 1e-9):
                _set_at(part.node, *targets[part.reference])
                nodes.append(part.node)
        return nodes

    def check(reloaded: Any, parts: list[Part]) -> list[str]:
        complaints = []
        after = _numbered(read_parts(reloaded, unmeasured=[]))
        for part in parts:
            now = after.get(part.key)
            if now is None:
                complaints.append(f"{part.reference} is gone")
                continue
            want = targets.get(part.reference, part.at)
            if abs(now.at[0] - want[0]) > 1e-6 or abs(now.at[1] - want[1]) > 1e-6:
                complaints.append(f"{part.reference} is at {list(now.at)}, intended {list(want)}")
            if now.angle != part.angle or now.locked != part.locked:
                complaints.append(f"{part.reference} changed its angle or lock")
        return complaints + (extra(reloaded, parts) if extra is not None else [])

    return save_footprint_edits(path, edit, check, frozenset(targets))


class PoseRefused(Exception):
    """``write_poses`` refused before writing anything; ``problems`` lists every reason."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def _wrap(angle: float) -> float:
    """``angle`` folded into (-180, 180], rounded so a turn by a non-quarter angle stays tidy."""
    a = round(math.fmod(angle, 360.0), 9) + 0.0
    return a - 360.0 if a > 180.0 else (a + 360.0 if a <= -180.0 else a)


def _angle_nodes(fp: Any) -> list[tuple[Any, int]]:
    """Every token of footprint ``fp`` that stores a board-absolute angle, as ``(node, index)``: a
    pad's, a text's or a property's ``(at x y angle)`` (index 2) and a text box's ``(angle a)``
    (index 0). The footprint's own ``(at)`` is not among them. Graphics (fp_line, fp_arc, ...),
    pad shapes and the 3D model carry no angle and stay in the footprint's own frame."""
    out: list[tuple[Any, int]] = []
    for child in fp.children:
        if child.is_atom:
            continue
        if child.name in ("pad", "fp_text", "property"):
            if child.find("at") is not None:
                out.append((child.find("at"), 2))
        elif child.name == "fp_text_box" and child.find("angle") is not None:
            out.append((child.find("angle"), 0))
    return out


def _angle_of(node: Any, index: int) -> float:
    return _num(node.values[index]) if len(node.values) > index else 0.0


def _frame(fp: Any) -> tuple[Any, list[float]]:
    """What a pose write must leave alone: the footprint as nested tuples without its own ``(at)``
    and without every absolute-angle atom, and each such angle relative to the footprint's own."""
    own = _angle_of(fp.find("at"), 2)
    tokens = _angle_nodes(fp)
    skip = {id(n): i for n, i in tokens}

    def strip(node: Any) -> Any:
        if node.is_atom:
            return ("atom", node.value)
        if node is fp.find("at"):
            return ("own-at",)
        drop = skip.get(id(node))
        # an (at x y angle) keeps x, y (children before index 2: a missing angle is not a change);
        # an (angle a) keeps nothing
        return (node.name, tuple(strip(c) for i, c in enumerate(node.children) if drop is None or i < drop))

    return strip(fp), [(_angle_of(n, i) - own) % 360.0 for n, i in tokens]


def _same_angle(a: float, b: float) -> bool:
    d = (a - b) % 360.0
    return min(d, 360.0 - d) < 1e-6


def _set_pose(part: Part, pose: tuple[float, float, float]) -> None:
    """Put ``part``'s footprint node at ``pose`` (page x, y, angle); its pad, text and property angles turn with it."""
    x, y, angle = pose
    turns = not _same_angle(angle, part.angle)
    if turns:
        for node, index in _angle_nodes(part.node):
            write_layer.set_number(node, index, _wrap(_angle_of(node, index) + angle - part.angle))
    at = raw_geometry.child(part.node, "at")
    write_layer.set_number(at, 0, x)
    write_layer.set_number(at, 1, y)
    if turns:
        write_layer.set_number(at, 2, _wrap(angle))


def posed_tree(path: Path, targets: dict[str, tuple[float, float, float]]) -> Any:
    """The tree of ``path`` with each footprint of ``targets`` at its pose, in memory only, to measure a proposal.
    Nothing is written; ``write_poses`` writes and proves a pose."""
    root = write_layer.load(path)
    for part in read_parts(root, unmeasured=[]):
        if part.reference in targets:
            _set_pose(part, targets[part.reference])
    return root


def write_poses(path: Path, targets: dict[str, tuple[float, float, float]]) -> dict:
    """Set the page ``(at x y angle)`` of each footprint in ``targets`` (reference -> (x, y, angle)).

    The footprint turns by ``delta = new angle - old angle``. KiCad stores pad, text and property
    angles board-absolute, so every one of them (and a text box's ``(angle)``) moves by the same
    ``delta`` in the file's own sense, on F.Cu and on B.Cu alike; pad and graphic coordinates are
    footprint-local and stay. A locked, unknown, ambiguous or non-finite target is refused with
    ``PoseRefused`` before anything is written. The reload must hold: every other node unchanged;
    each target at its pose; each pad's page position equal to the old offset from the footprint
    origin turned by ``delta`` (hand-computed, hard rule 2); every pad, text and graphic otherwise
    exactly as before (their angles relative to the footprint unchanged)."""
    frames: dict[str, tuple[Any, list[float]]] = {}

    def edit(root: Any, parts: list[Part]) -> list[Any]:
        problems = []
        for ref, pose in targets.items():
            if len(pose) != 3 or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in pose):
                problems.append(f"{ref}: the pose {pose!r} is not three finite numbers")
            hits = [p for p in parts if p.reference == ref]
            if len(hits) != 1:
                problems.append(f"{ref}: {'no footprint' if not hits else 'more than one footprint'} has this reference")
            elif hits[0].locked:
                problems.append(f"{ref}: the footprint is locked")
        if problems:
            raise PoseRefused(problems)
        nodes = []
        for part in parts:
            if part.reference not in targets:
                continue
            x, y, angle = targets[part.reference]
            turns = not _same_angle(angle, part.angle)
            if not turns and abs(x - part.at[0]) <= 1e-9 and abs(y - part.at[1]) <= 1e-9:
                continue
            frames[part.reference] = _frame(part.node)  # before the edit
            _set_pose(part, (x, y, angle))
            nodes.append(part.node)
        return nodes

    def check(reloaded: Any, parts: list[Part]) -> list[str]:
        complaints = []
        after = {p.reference: p for p in read_parts(reloaded, unmeasured=[])}
        for part in parts:
            if part.reference not in frames:
                continue
            now = after.get(part.reference)
            if now is None:
                complaints.append(f"{part.reference} is gone")
                continue
            x, y, angle = targets[part.reference]
            if abs(now.at[0] - x) > 1e-6 or abs(now.at[1] - y) > 1e-6 or not _same_angle(now.angle, angle):
                complaints.append(f"{part.reference} is at {list(now.at)} angle {now.angle}, intended {[x, y, angle]}")
            if now.locked != part.locked:
                complaints.append(f"{part.reference} changed its lock")
            if len(now.pads) != len(part.pads):
                complaints.append(f"{part.reference} changed its pad count")
                continue
            for old, new in zip(part.pads, now.pads, strict=True):
                # the old offset from the origin, turned by delta, from the new origin
                offset = (old.at_mm[0] - part.at[0], old.at_mm[1] - part.at[1])
                want = raw_geometry.place((x, y), angle - part.angle, offset)
                if math.dist(want, new.at_mm) > 1e-6 or math.dist(old.local_mm, new.local_mm) > 1e-9:
                    complaints.append(f"{part.reference} pad {old.number} is at {list(new.at_mm)}, expected {list(want)}")
            node = next(n for n in reloaded.children
                        if not n.is_atom and n.name == "footprint" and raw_geometry.reference_of(n) == part.reference)
            new_shape, new_rel = _frame(node)
            old_shape, old_rel = frames[part.reference]
            if old_shape != new_shape or len(old_rel) != len(new_rel) or not all(map(_same_angle, old_rel, new_rel)):
                complaints.append(f"{part.reference}: something other than the pose changed inside the footprint")
        return complaints

    return save_footprint_edits(path, edit, check, frozenset(targets))


# --------------------------------------------------------------------------- edge anchoring


def edge_target(box: Box, rect: Box, edge: str, offset: float, along: float | None) -> tuple[float, float]:
    """The shift ``(dx, dy)`` that puts the courtyard ``box`` ``offset`` mm from the ``edge`` of
    ``rect`` and its centre ``along`` mm from the rect's top (left and right edges) or left corner
    (top and bottom edges); ``None``: the middle of the edge."""
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    if edge == "left":
        want_x = rect[0] + offset + (box[2] - box[0]) / 2
        want_y = (rect[1] + along) if along is not None else (rect[1] + rect[3]) / 2
    elif edge == "right":
        want_x = rect[2] - offset - (box[2] - box[0]) / 2
        want_y = (rect[1] + along) if along is not None else (rect[1] + rect[3]) / 2
    elif edge == "top":
        want_y = rect[1] + offset + (box[3] - box[1]) / 2
        want_x = (rect[0] + along) if along is not None else (rect[0] + rect[2]) / 2
    else:
        want_y = rect[3] - offset - (box[3] - box[1]) / 2
        want_x = (rect[0] + along) if along is not None else (rect[0] + rect[2]) / 2
    return want_x - cx, want_y - cy


def gap_to_edge(box: Box, rect: Box, edge: str) -> float:
    """Distance from the courtyard box to ``edge`` of the rectangle."""
    return {"left": box[0] - rect[0], "right": rect[2] - box[2], "top": box[1] - rect[1], "bottom": rect[3] - box[3]}[edge]


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def plan_edge_placement(
    parts: list[Part], rect: Box, specs: list[dict], cutouts: tuple[Box, ...] = (), pcb: Path | None = None
) -> tuple[dict[str, tuple[float, float]], dict[str, dict], list[dict]]:
    """``(new_at, info, problems)``: for every valid spec the new page ``(x, y)`` of the footprint
    and its facts; each problem is ``{"reference", "code", "reason"}``. All or nothing: the caller
    writes only when ``problems`` is empty. ``cutouts`` are the slot boxes of the outline
    (``Outline.cutouts``): a courtyard that would overlap one is the problem ``in_cutout``."""
    by_ref: dict[str, list[Part]] = {}
    for p in parts:
        by_ref.setdefault(p.reference, []).append(p)
    problems: list[dict] = []
    new_at: dict[str, tuple[float, float]] = {}
    boxes: dict[str, Box] = {}
    info: dict[str, dict] = {}
    seen: set[str] = set()

    def bad(ref: Any, code: str, reason: str) -> None:
        problems.append({"reference": ref, "code": code, "reason": reason})

    for spec in specs:
        ref = spec.get("reference") if isinstance(spec, dict) else None
        if not isinstance(ref, str) or not ref:
            bad(ref, "invalid_spec", "each spec needs a 'reference' string" + spec_check.hint(spec, _EDGE_KEYS))
            continue
        if unknown := spec_check.unknown(spec, _EDGE_KEYS):
            bad(ref, "invalid_spec", unknown)
            continue
        if ref in seen:
            bad(ref, "duplicate_reference", "a reference appears in two specs")
            continue
        seen.add(ref)
        edge, offset, along = spec.get("edge"), spec.get("offset_mm", 0.0), spec.get("along_mm")
        if edge not in EDGES:
            bad(ref, "invalid_spec", f"edge must be one of {list(EDGES)}, got {edge!r}")
            continue
        if not _finite(offset) or offset < 0:
            bad(ref, "invalid_spec", f"offset_mm must be a finite number >= 0, got {offset!r}")
            continue
        if along is not None and not _finite(along):
            bad(ref, "invalid_spec", f"along_mm must be a finite number, got {along!r}")
            continue
        found = by_ref.get(ref, [])
        if not found:
            bad(ref, "unknown_reference", "no footprint with this reference on the board")
            continue
        if len(found) > 1:
            bad(ref, "ambiguous_reference", f"{len(found)} footprints carry this reference")
            continue
        part = found[0]
        if part.locked:
            bad(ref, "locked_footprint", "the footprint is locked; unlock it with lock_footprints (locked=false) first")
            continue
        dx, dy = edge_target(part.box, rect, edge, float(offset), None if along is None else float(along))
        dx, dy = round(dx, 6), round(dy, 6)
        box = shift(part.box, dx, dy)
        if not inside(box, rect):
            bad(ref, "outside_outline", f"at edge {edge}, offset {offset} and along {along} its courtyard "
                                        f"{[round(v, 6) for v in box]} leaves the outline {[round(v, 6) for v in rect]}")
            continue
        if any(overlap(box, cut) for cut in cutouts):
            bad(ref, "in_cutout", f"its courtyard {[round(v, 6) for v in box]} would overlap a slot of the outline")
            continue
        new_at[ref] = (round(part.at[0] + dx, 6), round(part.at[1] + dy, 6))
        boxes[ref] = box
        info[ref] = {"edge": edge, "offset_mm": float(offset), "box": box, "box_source": part.box_source}
    if not problems:
        for pair in collisions(boxes, parts, pcb):
            a, b = pair["between"]
            bad(a, "collision", f"its courtyard at the new position overlaps {b}'s" + (f": {pair_text(pair)}" if {"which", "by_box", "boxes_only"} & pair.keys() else ""))
    return new_at, info, problems


# --------------------------------------------------------------------------- packing inside a region


def pack(
    sizes: list[tuple[str, float, float]],
    region: Box,
    blocked: list[tuple[Box, set[str]]],
    sides: dict[str, set[str]],
    spacing: float,
) -> tuple[dict[str, tuple[float, float]], list[str]]:
    """First-fit packing of boxes of ``(reference, width, height)`` into ``region``, in the given
    order: each box takes the lowest, then leftmost, position (a corner of the region or of a box
    already placed or blocked, plus ``spacing``) where it lies inside the region and keeps
    ``spacing`` mm from every blocked box and every box placed before it that shares a board side.
    Returns ``({reference: (centre x, centre y)}, [references that fit nowhere])``; a box that fits
    nowhere is left out and the rest are still placed."""
    placed: list[tuple[Box, set[str]]] = []
    centres: dict[str, tuple[float, float]] = {}
    unplaced: list[str] = []
    for ref, w, h in sizes:
        mine = sides[ref]
        others = [(b, s) for b, s in blocked + placed if s & mine]
        xs = sorted({region[0], *(b[2] + spacing for b, _ in others)})
        ys = sorted({region[1], *(b[3] + spacing for b, _ in others)})
        found = None
        for y in ys:
            for x in xs:
                box = (x, y, x + w, y + h)
                if not inside(box, region):
                    continue
                grown = (box[0] - spacing, box[1] - spacing, box[2] + spacing, box[3] + spacing)
                if any(overlap(grown, b) for b, _ in others):
                    continue
                found = box
                break
            if found is not None:
                break
        if found is None:
            unplaced.append(ref)
            continue
        placed.append((found, mine))
        centres[ref] = ((found[0] + found[2]) / 2, (found[1] + found[3]) / 2)
    return centres, unplaced
