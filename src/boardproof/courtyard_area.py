"""The area a courtyard outline encloses, from a footprint's raw ``fp_*`` items (GitHub issues 522 and 637).

KiCad's own measure (10.0.7, ``footprint.cpp BuildCourtyardCaches``): the shapes of one courtyard layer are chained into
closed outlines (ends joined within 0.02 mm), arcs and circles become polygons with at most 0.005 mm error, an outline
inside another is a hole in it, the result is deflated by 0.005 mm, and two courtyards collide when the deflated areas
do (or come closer than a ``courtyard_clearance`` rule).

Shortcut: lines are joined on a 0.005 mm grid, so ends KiCad still joins (up to 0.02 mm apart) can count as open here;
both callers then keep more distance.
"""

from __future__ import annotations

import math
from typing import Any

from boardproof import raw_geometry
from boardproof.copper_path_check import arc_points, node_layer

_COINCIDE_MM = 0.02  # an outline closer than this to another is no proven hole in it (KiCad joins outline ends below 0.02 mm)
_GRID_MM = 5e-3  # courtyard lines are joined on this grid
_IU_MM = 1e-6  # KiCad's unit: a smaller corner radius is none


def polygon(points: list[tuple[float, float]]) -> Any:
    """The area inside ``points``, or None when they enclose none or the outline crosses or touches itself."""
    import shapely

    poly = shapely.Polygon(points) if len(points) > 2 else None
    return poly if poly is not None and poly.is_valid and poly.area > 0 else None


def ring(contour: raw_geometry.Contour, sag: float | None = None) -> list[tuple[float, float]]:
    """The contour's points in order, its arcs as polylines."""
    out: list[tuple[float, float]] = []
    for entry in contour.items:
        out += arc_points(entry.start, entry.mid, entry.end, sag) if isinstance(entry, raw_geometry.Arc) else [entry]
    return out


def _curve_points(p: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """A polyline of 32 pieces for the cubic Bezier curve with the control points ``p``."""
    return [tuple(sum(w * q[k] for w, q in zip(((1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t ** 3), p, strict=True)) for k in (0, 1))
            for t in (i / 32 for i in range(33))]


def _quad_segs(radius: float, sag: float | None) -> int:
    """Segments per quarter circle: 32, or as many as keep the polygon within ``sag`` mm of the circle."""
    if sag is None or radius <= sag:
        return 32
    return max(32, math.ceil(math.pi / 2 / (2 * math.acos(1 - sag / radius))))


def _rounded(corners: list, radius: float, sag: float | None) -> Any:
    """The rectangle with the four ``corners`` (in order) and the corner ``radius`` of an ``fp_rect``, which KiCad keeps as
    material in a hole: the hull of one circle per corner. A radius over half a side counts as half that side."""
    import shapely

    (x0, y0), (x1, y1), (x3, y3) = corners[0], corners[1], corners[3]
    width, height = math.dist(corners[0], corners[1]), math.dist(corners[0], corners[3])
    radius = min(radius, width / 2, height / 2)
    ux, uy, vx, vy = (x1 - x0) / width, (y1 - y0) / width, (x3 - x0) / height, (y3 - y0) / height
    centres = [(x + radius * (i * ux + j * vx), y + radius * (i * uy + j * vy))
               for (x, y), (i, j) in zip(corners, ((1, 1), (-1, 1), (-1, -1), (1, -1)), strict=True)]
    quad = _quad_segs(radius, sag)
    return shapely.union_all([shapely.Point(c).buffer(radius, quad_segs=quad) for c in centres]).convex_hull


def side_area(node: Any, at: tuple[float, float], angle: float, layer: str, sag: float | None = None) -> tuple[Any, list, list]:
    """``(area, broken, rings)`` of footprint ``node``'s shapes on courtyard ``layer`` with the footprint at page ``at`` and
    ``angle``. ``area`` is what the closed outlines enclose, holes left out, an ``fp_rect``'s corners rounded by its
    ``(radius ...)``; None without any. ``broken`` holds the shapes
    that make no usable outline (open, crossing itself or another, coinciding, enclosing nothing): where it is not empty
    ``area`` says nothing, and ``rings`` are the closed outlines beside them. With ``sag`` no arc or circle polyline is
    farther than that from the curve, and a Bezier curve, which has no such
    bound, is in ``broken``."""
    import shapely
    from shapely.ops import polygonize_full, unary_union

    lines, rings, broken = [], [], []
    for child in node.children:
        if child.is_atom or not child.name.startswith("fp_") or node_layer(child) != layer:
            continue
        if child.name[3:] not in raw_geometry._SHAPES:
            continue  # a text is no part of the courtyard
        item = raw_geometry._outline_item(child, "fp_", node, at, angle)
        page = list(item.points)
        if item.kind == "curve" and sag is not None:  # the polyline below is not proven to stay within ``sag``
            broken.append(shapely.MultiPoint(page))
            continue
        if item.kind in ("line", "arc", "curve"):
            lines.append(shapely.LineString(arc_points(*page, sag) if item.kind == "arc" else _curve_points(page) if item.kind == "curve" else page))
            continue
        if item.kind == "circle":
            radius = math.dist(*page)
            area = shapely.Point(page[0]).buffer(radius, quad_segs=_quad_segs(radius, sag))
        else:
            if item.kind == "rect":
                (x0, y0), (x1, y1) = page
                page = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
            else:
                page = ring(item.contour, sag)
            area = polygon(page)
            radius = child.find("radius") if child.name == "fp_rect" else None
            if area is not None and radius is not None and (r := raw_geometry.num(radius.values[0], "radius")) >= _IU_MM:  # below it: none
                area = _rounded(page, r, sag)
        if area is None or area.is_empty:  # an empty shape would block nothing
            broken.append(shapely.MultiPoint(page))
        else:
            rings.append(area)
    if lines:
        closed, cuts, dangles, invalid = polygonize_full(unary_union(shapely.set_precision(lines, _GRID_MM)))
        if len(cuts.geoms) + len(dangles.geoms) + len(invalid.geoms):
            broken += lines
        rings += [shapely.Polygon(g.exterior) for g in closed.geoms]
    area = shapely.Polygon()
    for one in [] if broken else sorted(rings, key=lambda g: -g.area):
        if area.is_empty or area.distance(one) > 0:
            area = area.union(one)
        elif area.contains(one) and area.boundary.distance(one) > _COINCIDE_MM:
            area = area.difference(one)
        else:
            broken.append(one)
    return (area if rings and not broken else None), broken, rings
