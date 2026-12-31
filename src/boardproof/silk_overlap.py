"""Silk-to-silk overlap between footprints, read from the raw S-expression (issue 344).

A pre-check that saves a KiCad DRC round after a footprint swap; the KiCad DRC (``silk_overlap``)
stays the verdict. Semantics follow KiCad's ``pcbnew/drc/drc_test_provider_silk_clearance.cpp``
on branch 10.0 (the installed KiCad is 10.0.7; read 2026-12-05; master differs only in the R-tree
insert signature and an explicit tree build, no change in what is reported):

- only F.SilkS against F.SilkS and B.SilkS against B.SilkS (its layer pairs);
- two graphic shapes of the same footprint are never compared ("graphics are often compound
  shapes"), so only shapes of two different footprints are;
- the limit is the silk clearance constraint, by default the board setup ``min_silk_clearance``
  (KiCad's default 0); KiCad reports a gap strictly below it, so strokes that touch at clearance 0,
  or a gap exactly at a positive limit, are not reported (both measured with kicad-cli in the tests);
- the stroke width counts (a shape is its centre line widened by half the stroke), and a filled
  shape counts as its area.

Footprint silk text (``fp_text``, visible ``property`` fields, text boxes; issue 351) is measured as a
box, not KiCad's stroke-font outline: it says more, and every pair with text carries
``over_approximated``. The anchor is the text's raw ``(at x y)`` placed by the footprint; the text angle
is stored board-absolute (checked against kicad-cli in the tests). Text with an unexpanded variable, a
TrueType face or no thickness is listed in ``not_checked``. Text is compared against items of other
footprints only (the ticket's scope); text against its own footprint's silk is not compared.

Differences kept. These make the check say less: every board-level silk item (``gr_*``, dimensions, barcodes, tables) and bezier
curves are not measured but listed in ``not_checked``; custom ``.kicad_dru`` silk_clearance rules are
not applied (the caller passes one clearance); arcs and circles are compared as polylines whose
chords lie up to 0.5 um inside the arc, so a pair with a curved shape is reported only when its gap
is below the limit by more than that error. One difference can say more: KiCad skips silk outside
the board outline, this check does not. Footprint shapes are placed with the footprint's own raw
``(at x y angle)``; a back-side footprint's local coordinates are stored already mirrored in the
file, so placing them is the same rotation and translation.
"""

from __future__ import annotations

import math
from dataclasses import astuple
from pathlib import Path
from typing import Any

from shapely import STRtree, box
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import nearest_points, unary_union

from boardproof import footprint_silk, placement_anchor, raw_geometry, write_layer

SILK = ("F.SilkS", "B.SilkS")
_SHAPES = {"fp_line", "fp_rect", "fp_circle", "fp_arc", "fp_poly"}
_CURVED = {"fp_circle", "fp_arc"}  # compared as polylines whose chords cut inside the arc by up to _CHORD_TOL
_TEXT = {"fp_text", "property", "fp_text_box"}
_EPS = 1e-9
_JOIN = 1e-6  # mm, KiCad's unit: where two arcs of a rounded rectangle meet
# mm: Edge.Cuts ends this close are one point, KiCad's DEFAULT_CHAINING_EPSILON_MM (pcbnew/board.h).
# An end moves only onto an unmoved end, so no point moves further than this.
_SNAP = 0.01


def _layer(node: Any) -> str | None:
    layer = node.find_child("layer")  # its own: find() takes the stackup's "F.SilkS" layer for the (setup)'s
    return str(layer.values[0]) if layer is not None and layer.values else None


def _silk_layer(node: Any) -> str | None:
    """The node's own ``(layer ...)`` when it is a silk layer (dimensions, barcodes and tables carry one too)."""
    own = _layer(node)
    return own if own in SILK else None


def _hidden(node: Any) -> bool:
    for holder in (node, node.find("effects")):
        if holder is None:
            continue
        if any(c.is_atom and str(c.value) == "hide" for c in holder.children):
            return True
        hide = holder.find("hide")
        if hide is not None and (not hide.values or str(hide.values[0]) == "yes"):
            return True
    return False


def _seg_dist(p: tuple, q: tuple, r: tuple, s: tuple) -> float:
    def pt_seg(a: tuple, b: tuple, c: tuple) -> float:
        dx, dy = c[0] - b[0], c[1] - b[1]
        n = dx * dx + dy * dy
        t = 0.0 if n == 0 else max(0.0, min(1.0, ((a[0] - b[0]) * dx + (a[1] - b[1]) * dy) / n))
        return math.hypot(a[0] - b[0] - t * dx, a[1] - b[1] - t * dy)

    def cross(a: tuple, b: tuple, c: tuple) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    d1, d2, d3, d4 = cross(r, s, p), cross(r, s, q), cross(p, q, r), cross(p, q, s)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)) and d1 * d2 < 0 and d3 * d4 < 0:
        return 0.0
    return min(pt_seg(p, r, s), pt_seg(q, r, s), pt_seg(r, p, q), pt_seg(s, p, q))


def _inside(point: tuple, poly: list) -> bool:
    x, y, inside = point[0], point[1], False
    for (x0, y0), (x1, y1) in zip(poly, poly[1:] + poly[:1], strict=True):
        if (y0 > y) != (y1 > y) and x < x0 + (y - y0) * (x1 - x0) / (y1 - y0):
            inside = not inside
    return inside


def _segments(shape: dict) -> list:
    pts = shape["pts"]
    segs = list(zip(pts, pts[1:], strict=False)) or [(pts[0], pts[0])]
    return segs + [(pts[-1], pts[0])] if shape["closed"] else segs


def _gap(a: dict, b: dict) -> tuple[float, bool]:
    """(gap between the stroked shapes, whether one lies inside the other's filled area)."""
    dist = min(_seg_dist(p, q, r, s) for p, q in _segments(a) for r, s in _segments(b))
    inside = (a["filled"] and _inside(b["pts"][0], a["pts"])) or (b["filled"] and _inside(a["pts"][0], b["pts"]))
    return dist - a["half"] - b["half"], inside


def _read(root: Any) -> tuple[list[dict], list[dict]]:
    shapes: list[dict] = []
    not_checked: list[dict] = []
    for node in root.children:  # every board-level item on silk: gr_*, dimension, barcode, table, ...
        if not node.is_atom and node.name != "footprint" and (layer := _silk_layer(node)):
            not_checked.append({"footprint": "", "kind": node.name, "layer": layer,
                                "reason": "board-level silk is not measured by this check"})
    namesakes = placement_anchor.namesakes(root)
    for index, fp in enumerate(c for c in root.children if not c.is_atom and c.name == "footprint"):
        ref = raw_geometry.reference_of(fp)
        own = [namesakes[id(fp)]] if id(fp) in namesakes else []
        named = {"footprint": ref, **({"which": own} if own else {})}  # of a not_checked row
        try:
            x, y, angle = raw_geometry.at_of(fp, f"footprint {ref or '?'}")
        except raw_geometry.RawGeometryError as exc:
            not_checked.append({**named, "kind": "footprint", "layer": None, "reason": str(exc)})
            continue
        for node in fp.children:
            if node.is_atom or not (layer := _silk_layer(node)):
                continue
            if node.name in _TEXT:
                if not _hidden(node):
                    try:
                        local, angle_t, half = _text_outline(node, ref)
                    except (raw_geometry.RawGeometryError, footprint_silk.SilkError, ValueError, TypeError) as exc:
                        not_checked.append({**named, "kind": node.name, "layer": layer, "reason": str(exc)})
                        continue
                    if node.name == "fp_text_box":
                        pts = [raw_geometry.place((x, y), angle, p) for p in local]
                    else:  # the anchor is footprint-local, the text angle is stored board-absolute
                        tx, ty, _ = raw_geometry.at_of(node, f"text of {ref or '?'}")
                        anchor = raw_geometry.place((x, y), angle, (tx, ty))
                        pts = [raw_geometry.place(anchor, angle_t, p) for p in local]
                    shapes.append(_shape(ref, index, node, layer, pts, True, True, half, 0.0, text=True) | {"which": own})
                continue
            if node.name == "fp_curve":
                not_checked.append({**named, "kind": node.name, "layer": layer,
                                    "reason": "a bezier curve is not measured by this check"})
                continue
            if node.name not in _SHAPES:
                not_checked.append({**named, "kind": node.name, "layer": layer, "reason": "silk item not measured by this check"})
                continue
            try:
                local, closed, _ = footprint_silk._points(node)
                width = footprint_silk._width(node)
                filled = footprint_silk._filled(node) and closed
            except (footprint_silk.SilkError, raw_geometry.RawGeometryError, ValueError, TypeError) as exc:
                not_checked.append({**named, "kind": node.name, "layer": layer, "reason": str(exc)})
                continue
            pts = [raw_geometry.place((x, y), angle, p) for p in local]
            shapes.append(_shape(ref, index, node, layer, pts, closed, filled, width / 2,
                                 footprint_silk._CHORD_TOL if node.name in _CURVED else 0.0) | {"which": own})
    return shapes, not_checked


def _shape(ref: str, index: int, node: Any, layer: str, pts: list, closed: bool, filled: bool, half: float,
           tol: float, text: bool = False) -> dict:
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return {"footprint": ref, "fp_index": index, "uuid": raw_geometry.direct_uuid(node), "layer": layer, "pts": pts,
            "closed": closed, "filled": filled, "half": half, "tol": tol, "text": text,
            "box": (min(xs) - half, min(ys) - half, max(xs) + half, max(ys) + half)}


def _text_outline(node: Any, ref: str) -> tuple[list, float, float]:
    """(footprint-local box corners for a text box, or text-local corners around the anchor for a text;
    the text's board-absolute angle; half the stroke). shortcut: a box, not KiCad's stroke-font outline;
    it covers every justification, mirroring and keep-upright reading, so it over-reports, never under."""
    if node.name == "fp_text_box":
        if node.find("start") is not None and node.find("end") is not None:
            (x0, y0), (x1, y1) = footprint_silk._xy(node, "start"), footprint_silk._xy(node, "end")
            corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        else:
            corners = footprint_silk._points(node)[0]
        stroke = node.find("border") is not None and node.find("stroke") is not None
        return corners, 0.0, footprint_silk._width(node) / 2 if stroke else 0.0
    if len(node.values) < 2:
        raise ValueError(f"({node.name} ...) has no text")
    text = str(node.values[1]).replace("${REFERENCE}", ref)
    if "${" in text or "@{" in text:  # KiCad draws the value of an expression, which can be longer than its text
        raise ValueError(f"text {text!r} holds a variable this check does not expand")
    effects = node.find("effects")
    font = effects.find("font") if effects is not None else None
    if font is None or font.find("size") is None or font.find("thickness") is None:
        raise ValueError("text without (font (size) (thickness)) is not measured")
    if font.find("face") is not None:
        raise ValueError("text in a TrueType face is not measured (stroke font only)")
    size = max(raw_geometry.num(v, "text size") for v in font.find("size").values[:2])
    half = raw_geometry.num(font.find("thickness").values[0], "text thickness") / 2
    spacing_node = font.find("line_spacing")
    if spacing_node is None:
        spacing_node = effects.find("line_spacing")
    spacing = raw_geometry.num(spacing_node.values[0], "text line_spacing") if spacing_node is not None else 1.0
    if not (math.isfinite(spacing) and spacing > 0):
        raise ValueError(f"text line_spacing {spacing} is not measured")
    lines = text.splitlines() or [""]
    # Measured with KiCad 10.0.7's pcbnew (EDA_TEXT::GetEffectiveTextShape().BBox(), 1 mm size, zero stroke),
    # every printable ASCII character singly and as a run of 10, upright and italic (issue 351 review):
    # worst advance 1.305 em ('m'), worst single half-extent 0.616 em ('/'), worst half height 0.906 em ('}');
    # 3 lines are 4.345 em tall at line_spacing 1 and 10.785 em at 3 (pitch 1.61 em x spacing). Probes of
    # CJK, Cyrillic, Greek and accented letters stay below 1.50 em. Each figure below is that maximum + ~5 %.
    width = max(sum(1.37 if ord(c) < 128 else 2.0 for c in line) for line in lines) * size
    height = (1.91 + (len(lines) - 1) * 1.7 * spacing) * size
    justify = effects.find("justify") if effects is not None else None
    sides = {str(v) for v in justify.values} if justify is not None else set()
    # centred text spreads evenly; left/right/top/bottom extend to the side that mirroring or keep-upright
    # may flip, so those get the full extent on both sides
    hx = width if sides & {"left", "right"} else width / 2
    hy = height if sides & {"top", "bottom"} else height / 2
    _, _, angle = raw_geometry.at_of(node, f"text of {ref or '?'}")
    return [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)], angle, half


def _candidate_pairs(shapes: list[dict], clearance_mm: float) -> list[tuple[int, int]]:
    """Index pairs (i < j, sorted) whose boxes may lie within the clearance: a superset of the pairs the
    exact box test in ``find_overlaps`` keeps (issue 350). A shape whose box is not finite pairs with all."""
    grow = max(clearance_mm, 0.0) + 1e-3  # wider than the exact test's slack, so the tree never drops a pair it keeps
    ok = [i for i, s in enumerate(shapes) if all(math.isfinite(v) for v in s["box"])]
    bad = set(range(len(shapes))) - set(ok)
    pairs = {(min(i, j), max(i, j)) for i in bad for j in range(len(shapes)) if i != j}
    if ok:
        tree = STRtree([box(*shapes[i]["box"]) for i in ok])
        grown = [box(b[0] - grow, b[1] - grow, b[2] + grow, b[3] + grow) for b in (shapes[i]["box"] for i in ok)]
        src, hit = tree.query(grown, predicate="intersects")
        pairs.update((ok[q], ok[t]) for q, t in zip(src.tolist(), hit.tolist(), strict=True) if ok[q] < ok[t])
    return sorted(pairs)


def find_overlaps(pcb_path: str | Path, clearance_mm: float, *, root: Any = None) -> dict:
    """Every pair of silk shapes of two different footprints on one silk layer whose stroked gap is
    below ``clearance_mm`` (or that lie inside the other's filled area). ``status`` is complete,
    partial (something on silk was not measured: see ``not_checked``) or incomplete (no result)."""
    try:
        shapes, not_checked = _read(write_layer.load(pcb_path) if root is None else root)
    except Exception as exc:  # noqa: BLE001 - unreadable means incomplete, never clear
        return {"status": "incomplete", "reason": f"silk could not be read: {exc}", "overlaps": [], "not_checked": []}
    overlaps = []
    for i, j in _candidate_pairs(shapes, clearance_mm):
        a, b = shapes[i], shapes[j]
        if a["layer"] != b["layer"] or a["fp_index"] == b["fp_index"]:  # KiCad: same parent footprint
            continue
        ab, bb, m = a["box"], b["box"], clearance_mm + 1e-6  # slack: the prefilter never decides a touching pair
        if ab[0] - m > bb[2] or bb[0] - m > ab[2] or ab[1] - m > bb[3] or bb[1] - m > ab[3]:
            continue
        gap, inside = _gap(a, b)
        # a curved shape's polyline may sit up to tol nearer than the true arc: count only what holds for the arc too
        if inside or gap + a["tol"] + b["tol"] < clearance_mm - _EPS:
            first, second = sorted((a, b), key=lambda s: s["footprint"])
            overlaps.append({"footprints": [first["footprint"], second["footprint"]], "layer": a["layer"],
                             "items": [first["uuid"], second["uuid"]], "gap_mm": round(gap, 6),
                             "inside_filled_shape": inside,
                             "over_approximated": a["text"] or b["text"],
                             **({"which": which} if (which := first["which"] + second["which"]) else {})})
    overlaps.sort(key=lambda o: (o["footprints"], o["layer"], o["items"]))
    return {"status": "partial" if not_checked else "complete", "clearance_mm": clearance_mm,
            "overlap_count": len(overlaps), "overlaps": overlaps, "not_checked": not_checked}


def _edge_lines(outline: Any) -> list:
    """Every Edge.Cuts item as a centre-line polyline (KiCad's edge DRC sets the edge width to 0)."""
    lines = []
    for item in outline.items:
        p = item.points
        if item.kind == "line":
            pts = list(p)
        elif item.kind == "arc":
            pts = footprint_silk._three_point_arc(*p)
        elif item.kind == "circle":
            r = math.hypot(p[1][0] - p[0][0], p[1][1] - p[0][1])
            pts = footprint_silk._arc_points(p[0][0], p[0][1], r, 0.0, 2 * math.pi)
        elif item.kind == "rect":
            (x0, y0), (x1, y1) = p
            pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
        elif item.kind == "poly":
            pts = []
            for c in item.contour.items:
                arc = isinstance(c, raw_geometry.Arc)
                part = footprint_silk._three_point_arc(c.start, c.mid, c.end) if arc else [c]
                if item.corner_radius_mm:  # the computed ends are off in the last bits, and two arcs can meet end to end
                    part[0], _, part[-1] = astuple(c)
                    part = part[1:] if pts and math.dist(pts[-1], part[0]) <= _JOIN else part
                pts += part
            if item.corner_radius_mm and math.dist(pts[-1], pts[0]) <= _JOIN:
                pts.pop()
            pts.append(pts[0])
        else:  # a bezier curve: not measured, so the edge is unknown
            raise ValueError(f"Edge.Cuts {item.kind} {item.uuid or '?'} is not measured by this check")
        lines.append(pts)
    # KiCad files store a shape's end a few 1e-12 mm off the next one's start (issue 420): join ends within _SNAP
    ends: list = []
    for pts in lines:
        for i in (0, -1):
            pts[i] = next((e for e in ends if math.dist(e, pts[i]) <= _SNAP), pts[i])
            ends.append(pts[i])
    return [LineString(pts) for pts in lines]


def _silk_geometry(shape: dict) -> Any:
    pts = shape["pts"]
    if shape["filled"] and len(pts) > 2:
        return Polygon(pts)
    if len(pts) == 1:
        return Point(pts[0])
    return LineString(pts + pts[:1] if shape["closed"] else pts)


def find_edge_clearance(pcb_path: str | Path, clearance_mm: float, *, root: Any = None) -> dict:
    """Every footprint silk shape that crosses Edge.Cuts or whose stroke lies closer than ``clearance_mm``
    to it (KiCad's ``silk_edge_clearance``; issue 416), one finding per item. ``position_mm`` is the silk
    point nearest the edge, placed from the raw ``(at ...)`` tokens. ``status``: complete, partial (silk
    not measured, see ``not_checked``) or incomplete (no result: the board or an Edge.Cuts shape could not
    be read). Like ``find_overlaps``, board-level silk is listed in ``not_checked``, not measured."""
    try:
        root = write_layer.load(pcb_path) if root is None else root
        shapes, not_checked = _read(root)
        outline = raw_geometry.read_board_outline(root)
        if outline.problems:
            raise ValueError("; ".join(outline.problems))
        if not outline.items:
            raise ValueError("the board has no Edge.Cuts outline")
        edge = unary_union(_edge_lines(outline))
    except Exception as exc:  # noqa: BLE001 - unreadable means incomplete, never clear
        return {"status": "incomplete", "reason": f"silk or board edge could not be read: {exc}",
                "findings": [], "not_checked": []}
    findings = []
    for s in shapes:
        geom = _silk_geometry(s)
        crosses = bool(geom.intersects(edge))
        gap = geom.distance(edge) - s["half"]
        # a curved shape's polyline may sit up to tol nearer than the true arc: count only what holds for the arc too
        if crosses or gap + s["tol"] < clearance_mm - _EPS:
            near = nearest_points(geom.boundary if isinstance(geom, Polygon) else geom, edge)[0]
            findings.append({"footprint": s["footprint"], "layer": s["layer"], "item": s["uuid"],
                             "position_mm": [round(near.x, 6), round(near.y, 6)], "gap_mm": round(gap, 6),
                             "crosses_edge": crosses, "over_approximated": s["text"], **({"which": s["which"]} if s["which"] else {})})
    findings.sort(key=lambda f: (f["footprint"], f["layer"], f["item"]))
    return {"status": "partial" if not_checked else "complete", "clearance_mm": clearance_mm,
            "finding_count": len(findings), "findings": findings, "not_checked": not_checked}
