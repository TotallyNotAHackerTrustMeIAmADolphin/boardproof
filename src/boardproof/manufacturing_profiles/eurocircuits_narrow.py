"""Narrow places of the merged copper of one layer (issue 477).

Two measures, one for width and one for spacing, on shapely geometry:

* ``part_gaps``: the distance between any two separate parts of the copper, measured directly and without a filter.
* ``narrow``: the places of a region narrower than ``w`` (necks and spokes of the copper; slots and pockets of the
  free area). The region is eroded by ``w/2`` and dilated back; a lost piece counts when it touches the rest in two
  or more separate places, or reaches farther from where it is attached than a corner of 45 degrees does, or is
  larger than such a corner.

Curved copper is drawn on the unsafe side of the measure: grown for spacing, shrunk for width.
"""

from __future__ import annotations

import math
from typing import Any

import shapely
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import linemerge, unary_union

TOL_MM = 0.0005  # a value this little under a class limit still has that class
CURVE_ERROR_MM = 0.0001
REACH_FACTOR = 1.7  # a corner of 45 degrees reaches w/2 * (1 / sin(22.5 deg) - 1) = 1.61 * w/2
RIGHT_ANGLE_REACH = 0.42  # a right-angled corner: sqrt(2) - 1
CORNER_AREA = 1.5  # times (w/2)^2; a 45 degree corner loses 1.24 times it
TINY_MM2 = 1e-4
_QUAD = 16


def shape(core: list[tuple[float, float]], r: float, sagitta: float, grown: bool) -> Any:
    """The copper of one primitive: ``core`` (point, line or polygon) grown by ``r``. ``grown`` draws it no smaller
    than the real copper, else no larger. ``sagitta`` is how far the real copper may lie from the core."""
    base = shapely.make_valid(Polygon(core)) if len(core) > 2 else Point(core[0]) if core[0] == core[-1] else LineString(core)
    radius = r + sagitta if grown else r - sagitta
    if radius <= 0:
        return base if len(core) > 2 else Polygon()
    quad = max(8, math.ceil(math.pi / (4 * math.acos(radius / (radius + CURVE_ERROR_MM)))))
    if grown:
        radius /= math.cos(math.pi / (4 * quad))
    return base.buffer(radius, quad_segs=quad)


def parts(geom: Any) -> list[Any]:
    if geom.is_empty:
        return []
    if geom.geom_type in ("Polygon", "LineString"):
        return [geom]
    return [p for g in getattr(geom, "geoms", []) for p in parts(g)]


def merge(shapes: list[Any]) -> Any:
    return unary_union([s for s in shapes if not s.is_empty])


def part_gaps(copper: Any, reach: float) -> list[tuple[float, tuple[float, float]]]:
    """(distance, place) of every two separate parts of ``copper`` closer than ``reach``."""
    found = parts(copper)
    if len(found) < 2:
        return []
    tree = shapely.STRtree(found)
    left, right = tree.query(found, predicate="dwithin", distance=reach)
    out = []
    for i, j in zip(left.tolist(), right.tolist(), strict=True):
        if i >= j:
            continue
        line = shapely.shortest_line(found[i], found[j])
        if line.length < reach:
            out.append((line.length, (line.coords[0][0], line.coords[0][1])))
    return out


def free_area(copper: Any) -> Any:
    """What is not copper, inside a frame 1 mm round it."""
    if copper.is_empty:
        return copper
    x0, y0, x1, y1 = copper.bounds
    return box(x0 - 1, y0 - 1, x1 + 1, y1 + 1).difference(copper)


def narrow(region: Any, w: float) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """(places, dropped): where ``region`` is narrower than ``w``, and the places a filter left out although they
    reach farther than a right-angled corner does (a short dead end, a tiny piece)."""
    r = w / 2 - TOL_MM
    if region.is_empty or r <= 0:
        return [], []
    opened = region.buffer(-r, quad_segs=_QUAD).buffer(r, quad_segs=_QUAD)
    near = opened.buffer(TOL_MM * 2, quad_segs=4)
    lost = parts(region.difference(near))
    if not lost:
        return [], []

    edge = near.boundary
    lines = parts(edge)
    segments = [LineString(p) for line in lines for p in zip(line.coords, line.coords[1:], strict=False)]
    tree = shapely.STRtree(segments)
    places, dropped = [], []
    for index, piece in enumerate(lost):
        point = piece.representative_point()
        place = (point.x, point.y)
        reach = piece.buffer(TOL_MM, quad_segs=2)
        touching = [segments[k] for k in tree.query(reach, predicate="intersects").tolist()]
        chains = parts(unary_union(touching).intersection(reach)) if touching else []
        count = len(parts(linemerge(chains))) if len(chains) > 1 else len(chains)
        # how far the piece reaches from where IT is attached, never from other copper that merely lies close by
        if chains:
            root = unary_union(chains)
            extent = max(Point(q).distance(root) for q in piece.exterior.coords)
        else:
            extent = math.inf
        if piece.area >= TINY_MM2 and (count >= 2 or extent > REACH_FACTOR * r or piece.area > CORNER_AREA * r * r):
            places.append(place)
        elif extent > RIGHT_ANGLE_REACH * r:
            dropped.append(place)
    return places, dropped
