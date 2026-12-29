"""Is a neck at a pad proven forced? (issue 768)

The claim, and the only one: at this pad no track or via of class width can touch the pad and keep the clearance
to the copper of every other pad. It is not claimed that the neck has to be this long, that it could not be wider,
or that a zone could not connect the pad.

The proof is a search by subdivision for one centre of a disc (diameter: the class track width, or a smaller class
via) that touches the pad and keeps the clearance. It errs in one direction only, towards finding room: the pad to
reach is taken as a box at least as large as its copper, every other pad as a shape inside its copper, routed
copper and zones are left out, and a search that does not end is not a proof.

Every place where KiCad 10.0.9 can give a track or via a clearance below the net class value (``clearance_unknown``
refuses each one):

* ``DRC_ENGINE::loadImplicitRules``: the ``diff_pair_gap`` rule of a net class (``AB.isCoupledDiffPair()``), and
  the rules of a tuning profile;
* ``DRC_ENGINE::loadRules``: a custom ``.kicad_dru`` rule, after text variables are expanded;
* ``DRC_ENGINE::EvalRules``: the net-tie zero, and the local override of a pad or else of its footprint
  (``PAD::GetClearanceOverrides``), which replaces the class value;
* ``DRC_ENGINE::IsNetTieExclusion``, which the copper clearance test asks before it reports a collision;
* net classes written in the board file (old format), which KiCad reads into the project's settings.

Two places do not lower the value but leave copper untested, so ``inner_solid`` takes such a pad for no wall:

* ``DRC_TEST_PROVIDER_COPPER_CLEARANCE::testTrackClearances`` reports nothing between a free pad
  (``PAD::IsFreePad``) and a track that overlaps it;
* ``testSingleLayerItemAgainstItem`` takes a pad that is not flashed on the layer (``PAD::FlashLayer``: unused
  layers removed) for its hole alone.

A local clearance of a track, via or zone only raises (``EvalRules``), and so does the board minimum.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from boardproof import board_rules, dru, raw_geometry

_SLACK_MM = 0.001  # taken off the needed distance: covers KiCad's DRC epsilon, and errs towards room
_RESOLUTION_MM = 0.001  # half side of the smallest square searched; an undecided one is not a proof
_MAX_SQUARES = 200_000


def clearance_unknown(board: Path, root: Any, project: dict, nets: set[str], clearance: float) -> str | None:
    """Why the clearance between ``nets`` may be below ``clearance`` (the net class value used), or ``None``."""
    if any(c.name == "net_class" for c in root.children):
        return "the board file carries its own net class"
    for fp in (c for c in root.children if c.name == "footprint"):
        if raw_geometry.child(fp, "net_tie_pad_groups") is not None:
            return "the board has a net tie footprint"
        if raw_geometry.child(fp, "clearance") is not None or any(raw_geometry.child(p, "clearance") is not None for p in fp.children if p.name == "pad"):
            return "the board has a pad or footprint with its own clearance"
    for net in sorted(nets):
        if not net:
            continue
        gap = board_rules._net_value(project, net, "diff_pair_gap")[0]
        if gap is not None and gap < clearance:
            return f"the differential pair gap of net {net!r} is below the clearance"
    settings = project.get("net_settings")
    classes = settings.get("classes") if isinstance(settings, dict) else None
    if not isinstance(classes, list) or any(not isinstance(c, dict) or c.get("tuning_profile") for c in classes):
        return "a net class has a tuning profile, or the net classes are not readable"
    text, problem = board_rules._rules_text(board)
    if problem:
        return f"the .kicad_dru is not readable: {problem}"
    if text is None:
        return None
    rules, _version, problems = dru.parse(text)
    if problems or "${" in text:
        return "the .kicad_dru is not read in full"
    if any(c.kind == "clearance" for r in rules for c in r.constraints):
        return "the .kicad_dru has a clearance rule"
    return None


@dataclass(frozen=True)
class _Solid:
    """Copper inside a pad, in the pad's own frame: rounded boxes ``(x0, y0, x1, y1, radius)`` and polygons
    ``(points, half stroke, filled)``."""

    boxes: tuple = ()
    polygons: tuple = ()

    def distance(self, x: float, y: float) -> float:
        best = math.inf
        for x0, y0, x1, y1, radius in self.boxes:
            dx = max(x0 + radius - x, 0.0, x - (x1 - radius))
            dy = max(y0 + radius - y, 0.0, y - (y1 - radius))
            best = min(best, math.hypot(dx, dy) - radius)
        for points, half, filled in self.polygons:
            inside, edge = False, math.inf
            for (ax, ay), (bx, by) in zip(points, points[1:] + points[:1], strict=True):
                if (ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay):
                    inside = not inside
                length2 = (bx - ax) ** 2 + (by - ay) ** 2
                t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((x - ax) * (bx - ax) + (y - ay) * (by - ay)) / length2))
                edge = min(edge, math.hypot(x - ax - t * (bx - ax), y - ay - t * (by - ay)))
            best = min(best, 0.0 if inside and filled else edge - half)
        return best


def _floats(node: Any, count: int) -> list[float] | None:
    try:
        values = [float(v) for v in node.values[:count]]
    except (AttributeError, TypeError, ValueError):
        return None
    return values if len(values) == count else None


def _offset(node: Any) -> tuple[float, float] | None:
    """The shape's shift from the pad position, ``(drill (offset x y))``; ``None`` when not read."""
    drill = raw_geometry.child(node, "drill")
    offset = raw_geometry.child(drill, "offset") if drill is not None else None
    if offset is None:
        return (0.0, 0.0)
    values = _floats(offset, 2)
    return None if values is None else (values[0], values[1])


def inner_solid(node: Any) -> _Solid:
    """A shape that lies inside the pad's copper (the pad as an obstacle). A shape, or a part of one, that is
    not read gives nothing, and so does a pad KiCad does not test a track against on every layer it is on."""
    pintype, removed = raw_geometry.child(node, "pintype"), raw_geometry.child(node, "remove_unused_layers")
    if pintype is not None and [str(v) for v in pintype.values] == ["free"]:
        return _Solid()  # a free pad: a track that overlaps it is not reported
    if removed is not None and [str(v) for v in removed.values] != ["no"]:
        return _Solid()  # copper of a layer nothing connects to is taken away, only the hole stays
    shape = str(node.values[2]) if len(node.values) > 2 else ""
    size = _floats(raw_geometry.child(node, "size"), 2)
    offset = _offset(node)
    if size is None or offset is None or raw_geometry.child(node, "padstack") is not None:
        return _Solid()
    (sx, sy), (ox, oy) = size, offset

    def box(half_x: float, half_y: float, radius: float = 0.0) -> tuple:
        return (ox - half_x, oy - half_y, ox + half_x, oy + half_y, radius)

    if shape == "circle":
        return _Solid((box(sx / 2, sx / 2, sx / 2),))
    if shape == "oval":
        return _Solid((box(sx / 2, sy / 2, min(sx, sy) / 2),))
    if shape == "rect":
        return _Solid((box(sx / 2, sy / 2),))
    if shape == "trapezoid":
        delta = raw_geometry.child(node, "rect_delta")
        values = _floats(delta, 2) if delta is not None else [0.0, 0.0]
        if values is None:
            return _Solid()
        cut = (abs(values[0]) + abs(values[1])) / 2
        return _Solid((box(sx / 2 - cut, sy / 2 - cut),)) if min(sx, sy) / 2 > cut else _Solid()
    if shape == "roundrect":
        ratio = raw_geometry.child(node, "roundrect_rratio")
        values = _floats(ratio, 1) if ratio is not None else None
        if values is None:
            return _Solid()
        radius = values[0] * min(sx, sy)
        chamfer = raw_geometry.child(node, "chamfer_ratio")
        if chamfer is None:
            return _Solid((box(sx / 2, sy / 2, radius),))
        ratios = _floats(chamfer, 1)
        if ratios is None:
            return _Solid()
        cut = max(radius, ratios[0] * min(sx, sy))  # two bars that miss every rounded or chamfered corner
        return _Solid((box(sx / 2 - cut, sy / 2), box(sx / 2, sy / 2 - cut)))
    if shape != "custom":
        return _Solid()
    options = raw_geometry.child(node, "options")
    anchor = raw_geometry.child(options, "anchor") if options is not None else None
    kind = str(anchor.values[0]) if anchor is not None and anchor.values else ""
    boxes = {"circle": (box(sx / 2, sx / 2, sx / 2),), "rect": (box(sx / 2, sy / 2),)}.get(kind, ())
    polygons = []
    primitives = raw_geometry.child(node, "primitives")
    for prim in primitives.children if primitives is not None else []:
        pts = raw_geometry.child(prim, "pts")
        if prim.name != "gr_poly" or pts is None or any(p.name != "xy" for p in pts.children):
            continue
        points = [_floats(p, 2) for p in pts.children]
        if len(points) < 3 or any(p is None for p in points):
            continue
        width, fill = raw_geometry.child(prim, "width"), raw_geometry.child(prim, "fill")
        stroke = _floats(width, 1) if width is not None else None
        filled = fill is not None and bool(fill.values) and str(fill.values[0]) in ("yes", "solid")
        polygons.append((tuple((x + ox, y + oy) for x, y in points), stroke[0] / 2 if stroke else 0.0, filled))
    return _Solid(boxes, tuple(polygons))


def outer_box(node: Any, box: tuple | None, radius: float) -> tuple[float, float, float, float] | None:
    """A box round the pad's copper (the pad to reach): ``box`` (the box of the shapes that are read) or, when
    there is none, the square of the reach ``radius``; shifted by the pad's offset. ``None`` when unbounded."""
    offset = _offset(node)
    if offset is None:
        return None
    if box is None:
        if not math.isfinite(radius):
            return None
        box = (-radius, -radius, radius, radius)
    return (box[0] + offset[0], box[1] + offset[1], box[2] + offset[0], box[3] + offset[1])


def find_room(target: Any, obstacles: list[tuple[Any, _Solid, float]], radius: float) -> str | None:
    """``None`` when no disc of ``radius`` can touch a ``target`` box and keep every obstacle at its needed
    distance; else where one can, or that the search did not end. ``target``: ``[(pad, box)]``, the pad to
    reach and any pad of its net that overlaps it. ``obstacles``: ``[(pad, solid, clearance)]``."""
    needs = [(pad, solid, radius + clearance - _SLACK_MM) for pad, solid, clearance in obstacles]
    seen = 0
    for pad, (x0, y0, x1, y1) in target:
        cx, cy = pad.to_world((x0 + x1) / 2, (y0 + y1) / 2)
        stack = [(cx, cy, math.hypot(x1 - x0, y1 - y0) / 2 + radius)]
        while stack:
            seen += 1
            if seen > _MAX_SQUARES:
                return "the search for room did not end"
            x, y, half = stack.pop()
            slop = half * math.sqrt(2)  # every point of the square is this near its centre; distances are 1-Lipschitz
            lx, ly = pad.to_local(x, y)
            to_target = math.hypot(max(x0 - lx, 0.0, lx - x1), max(y0 - ly, 0.0, ly - y1))
            if to_target - slop > radius:
                continue
            free, blocked = True, False
            for other, solid, need in needs:
                distance = solid.distance(*other.to_local(x, y))
                if distance + slop < need:
                    blocked = True
                    break
                free = free and distance >= need
            if blocked:
                continue
            if free and to_target <= radius:
                return f"room at ({x:.3f}, {y:.3f})"
            if half < _RESOLUTION_MM:
                return f"room not ruled out at ({x:.3f}, {y:.3f})"
            stack += [(x + i * half / 2, y + j * half / 2, half / 2) for i in (-1, 1) for j in (-1, 1)]
    return None
