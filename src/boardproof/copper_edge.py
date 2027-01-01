"""Copper outside the Edge.Cuts outline (issue 420), read from the raw S-expression.

A pre-check; KiCad's ``copper_edge_clearance`` DRC stays the verdict (it also flags copper inside
the board that sits closer to the edge than ``min_copper_edge_clearance``; this check reports only
copper that reaches past the outline). Measured: tracks (``segment``, ``arc``), vias, footprint pads,
zone fills (``filled_polygon``) and copper drawings, texts and text boxes (``read_drawings``), on every copper layer. The board area is the closed faces of
the Edge.Cuts lines (the outline reading of ``silk_overlap.find_edge_clearance``, issue 416); a face
inside another is a cut-out. Pads are measured as their rotated ``(size)`` rectangle (a round or
rounded pad is over-approximated: its corners can be reported when only they reach out); an NPTH pad
KiCad flashes no copper for (``PadGeometry.carries_copper``, issue 423) is skipped, and an NPTH with
a padstack makes the result ``incomplete``. Edge arcs are polylines whose chords lie up to 0.5 um
inside the arc, so copper past the outline by less than 1 um is not reported. Outline ends within
10 um are joined into one point, KiCad's ``DEFAULT_CHAINING_EPSILON_MM`` (pcbnew/board.h), so copper
within 10 um of a joined corner may be reported or missed. A board, outline or item that cannot be
read, or an outline that encloses no area, makes the result ``incomplete``, never clear.
"""

from __future__ import annotations

import json
import math
import re

from dataclasses import astuple, replace
from functools import reduce
from pathlib import Path
from typing import Any

from shapely import LineString, Point, Polygon, box
from shapely.ops import nearest_points, polygonize_full, unary_union
from shapely.prepared import prep

from boardproof import footprint_silk, placement_anchor, raw_geometry, silk_minimums, silk_overlap, write_layer

_SLACK = 1e-3  # mm: edge arc chord error (0.5 um) plus float noise


def _board_area(root: Any) -> Any:
    outline = raw_geometry.read_board_outline(root)
    if outline.problems:
        raise ValueError("; ".join(outline.problems))
    if not outline.items:
        raise ValueError("the board has no Edge.Cuts outline")
    polys, cuts, dangles, invalid = polygonize_full(unary_union(silk_overlap._edge_lines(outline)))
    if not polys.geoms or not (cuts.is_empty and dangles.is_empty and invalid.is_empty):
        raise ValueError("the Edge.Cuts outline is not closed (an edge line bounds no area)")
    faces = [Polygon(f.exterior) for f in polys.geoms]
    return reduce(lambda a, b: a.symmetric_difference(b), faces)  # nested faces are cut-outs


def _pt(node: Any, what: str) -> tuple[float, float]:
    return raw_geometry._point(node, what)


def _exact_pad(pad: Any, copper: Any) -> bool:
    """Whether the outline of this copper entry of ``pad`` is read with certainty as a core and a radius: a circle, oval or
    rectangle, or a roundrect that states one usable ``roundrect_rratio``. Never with chamfers, removed rings, a second
    drill or a counterbore."""
    if (copper.shape not in ("circle", "oval", "rect", "roundrect") or copper.node is None or copper.chamfered
            or (pad.chamfered and copper is pad.copper[0]) or pad.remove_unused_layers or pad.second_drills or pad.machined):
        return False
    if copper.shape != "roundrect":
        return True
    ratios = raw_geometry._children(copper.node, "roundrect_rratio")
    return (len(ratios) == 1 and len(ratios[0].values) == 1
            and 0.0 <= raw_geometry.num(ratios[0].values[0], "roundrect_rratio") <= 0.5)


def _core(piece: Any) -> Any:
    """The shapely form of a ``raw_geometry.Piece`` without its radius."""
    if len(piece.points) == 1:
        return Point(piece.points[0])
    return Polygon(piece.points) if piece.filled else LineString(piece.points)


def _copper(root: Any) -> list[dict]:
    items = []
    table = raw_geometry.net_table(root)
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc", "via"):
            continue
        uid, what = raw_geometry._uuid(node), f"{node.name} {raw_geometry._uuid(node) or '?'}"
        if node.name == "via":
            # shortcut: the largest padstack size on every layer of the via; per-layer attribution if ever needed
            sizes = [node.find("size")] + [s for ps in raw_geometry._children(node, "padstack")
                                           for lay in raw_geometry._children(ps, "layer") for s in raw_geometry._children(lay, "size")]
            r = max(raw_geometry.num(s.values[0], f"{what} size") for s in sizes) / 2
            geom, layers = Point(_pt(node.find("at"), what)).buffer(r), [str(v) for v in raw_geometry.child(node, "layers").values]
            # with removed rings, which layers hold copper is not in the file
            cores, exact = [(Point(_pt(raw_geometry.child(node, "at"), what)), r)], not raw_geometry._yes_no(node, "remove_unused_layers", what)
        else:
            pts = [_pt(node.find("start"), what), _pt(node.find("end"), what)]
            if node.name == "arc":
                pts = footprint_silk._three_point_arc(pts[0], _pt(node.find("mid"), what), pts[1])
            w = raw_geometry.num(node.find("width").values[0], f"{what} width")
            geom, layers = LineString(pts).buffer(w / 2), [str(node.find("layer").values[0])]
            cores, exact = [(LineString(pts), w / 2)], True
        items.append({"kind": node.name, "item": uid, "layer": "/".join(layers), "footprint": None, "geom": geom, "node": node,
                      "table": table, "cores": cores, "exact": exact})
    namesakes = placement_anchor.namesakes(root)
    for node, fp in zip(raw_geometry._children(root, "footprint"), raw_geometry.read_footprints(root), strict=True):
        which = {"which": [namesakes[id(node)]]} if id(node) in namesakes else {}
        for pad in fp.pads:
            if not pad.carries_copper:  # an NPTH no larger than its hole: KiCad's PAD::FlashLayer gives it no copper
                continue
            physical = f"pad {len(items)}"  # one for all its layers
            # flashed as if every layer were kept: a remove_unused_layers pad then says more, never less
            stack = replace(pad.whole(), remove_unused_layers=False)
            for layer in sorted(stack._on_copper(f"pad {pad.number} of {fp.reference}")):
                cu = stack.copper_on(layer)  # raises on copper it cannot resolve: the result is then incomplete
                own = [cu.box(f"pad {pad.number} of {fp.reference} on {layer}")]
                own += [pad.custom_box] if cu is pad.copper[0] and pad.custom_box else []
                ox, oy = cu.offset_mm
                geom = unary_union([Polygon([raw_geometry.place(pad.at_mm, pad.angle_deg, (x + ox, y + oy))
                                             for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]) for x0, y0, x1, y1 in own])
                drawn = raw_geometry.pad_drawing(pad, cu, fp.reference) if _exact_pad(pad, cu) else None
                exact = drawn is not None and drawn.exact
                items.append({"kind": "pad", "item": pad.uuid or f"{fp.reference}:{pad.number}", "layer": layer,
                              "footprint": fp.reference, "geom": geom, "which": which, "exact": exact, "physical": physical,
                              "cores": [(_core(piece), piece.radius) for piece in drawn.sure] if exact else [(geom, 0.0)]})
    zones = raw_geometry._children(root, "zone")
    for fp in raw_geometry._children(root, "footprint"):
        zones += raw_geometry._children(fp, "zone")
    for zone in zones:
        uid = raw_geometry._uuid(zone)
        for fill in raw_geometry._children(zone, "filled_polygon"):
            if not str(raw_geometry.child(fill, "layer").values[0]).endswith(".Cu"):  # a fill on a mask, silk or other layer is no copper
                continue
            contour = raw_geometry._contour(fill.find("pts"), f"zone {uid} fill")
            pts = []
            for c in contour.items:
                pts += footprint_silk._three_point_arc(c.start, c.mid, c.end) if isinstance(c, raw_geometry.Arc) else [c]
            geom = Polygon(pts).buffer(0)
            items.append({"kind": "zone_fill", "item": uid, "layer": str(fill.find("layer").values[0]),
                          "footprint": None, "geom": geom, "node": zone, "table": table, "cores": [(geom, 0.0)], "exact": True})
    return items


def find_copper_outside_edge(pcb_path: str | Path, *, root: Any = None) -> dict:
    """Every copper item (track, via, pad, zone fill) that reaches past the Edge.Cuts outline, one
    finding per item: ``kind``, ``item`` (uuid), ``layer``, ``footprint`` (pads), ``wholly_outside``,
    ``outside_area_mm2`` and ``position_mm`` (a point of the copper outside). A text, a text box or a drawing read as
    more than it may be is never a finding: where only its box reaches past, it is in ``not_decided``. ``status`` is
    complete or incomplete: the board, its outline or a copper item could not be read (no findings), or a drawing or text
    could not be read or is not decided (``reason`` names it; the findings stand). ``root``: the board's raw tree when
    the caller has read it; it is only read."""
    try:
        root = write_layer.load(pcb_path) if root is None else root
        area = _board_area(root)
        drawings, unread = _drawn(root)
        items = _copper(root) + drawings
    except Exception as exc:  # noqa: BLE001 - unreadable means incomplete, never clear
        return {"status": "incomplete", "reason": f"copper or board edge could not be read: {exc}", "findings": []}
    grown = area.buffer(_SLACK)
    findings, undecided = [], []
    for it in items:
        out = it["geom"].difference(grown)
        if out.is_empty:
            continue
        if _only_a_box(it):
            undecided.append(_not_decided(it, 0.0))
            continue
        p = out.representative_point()
        findings.append({"kind": it["kind"], "item": it["item"], "layer": it["layer"], "footprint": it["footprint"],
                         "wholly_outside": not it["geom"].intersects(area),
                         "outside_area_mm2": round(it["geom"].difference(area).area, 6),
                         "position_mm": [round(p.x, 6), round(p.y, 6)], **it.get("which", {})})
    findings.sort(key=lambda f: (f["kind"], f["footprint"] or "", f["item"]))
    return _closed({"status": "complete", "finding_count": len(findings), "findings": findings}, unread, undecided)


_SHAPES = ("line", "arc", "circle", "rect", "poly", "curve")
_TEXTS = ("gr_text", "fp_text", "property")
_BOXES = ("gr_text_box", "fp_text_box")
_MEASURED_ELSEWHERE = frozenset(("segment", "arc", "via", "pad", "zone", "footprint"))  # tracks, vias, pads, zone fills
_CURVE_SAG = 0.001  # mm: how far the polyline of a bezier may lie from the curve
_child = raw_geometry.child  # a direct child only
_MID_TOL = 0.005  # mm: how far an arc's mid may be from halfway (KiCad writes it there, rounded to 1 nm)


def _strings(node: Any, name: str) -> list[str]:
    child = _child(node, name)
    return [str(v) for v in child.values] if child is not None else []


def _off_copper(node: Any) -> bool:
    """Whether ``node`` draws nothing on copper: it names no copper layer, or it is a hidden field or footprint text. A table
    names its layer in its cells. A drawing without a layer is unknown and raises."""
    parts, layers = [node], []
    while parts:
        part = parts.pop()
        parts += [c for c in part.children if not c.is_atom] if node.name == "table" else []
        layers += _strings(part, "layer") + _strings(part, "layers")
    if not layers:
        if node.name == "property":  # a text variable of the board, or a field KiCad does not draw
            return True
        raise ValueError("it names no layer")
    if not any(v.endswith(".Cu") for v in layers):
        return True
    return node.name in ("property", "fp_text") and silk_minimums._is_hidden(node, _child(node, "effects"), 2)


def _bezier(points: list) -> list:
    """The polyline of a cubic bezier, within ``_CURVE_SAG`` of it (the bound of the second derivative)."""
    p0, p1, p2, p3 = points
    bend = 6 * max(math.hypot(a[0] - 2 * b[0] + c[0], a[1] - 2 * b[1] + c[1]) for a, b, c in ((p0, p1, p2), (p1, p2, p3)))
    n = max(8, math.ceil(math.sqrt(bend / (8 * _CURVE_SAG))))
    if n > 4096:
        raise ValueError("the curve is too large to sample")
    return [tuple((1 - t) ** 3 * p0[i] + 3 * (1 - t) ** 2 * t * p1[i] + 3 * (1 - t) * t**2 * p2[i] + t**3 * p3[i] for i in (0, 1))
            for t in (k / n for k in range(n + 1))]


def _arc_line(start: tuple, mid: tuple, end: tuple) -> list:
    if math.dist(start, end) < 1e-6:  # KiCad may draw a full circle; the three points do not say
        raise ValueError("an arc whose ends meet is not measured")
    if abs(math.dist(start, mid) - math.dist(mid, end)) > _MID_TOL:  # seen: KiCad plots the other side of the circle
        raise ValueError("an arc whose mid is not halfway between its ends is not measured")
    return footprint_silk._three_point_arc(start, mid, end)


def _shape_area(node: Any, kind: str, place: Any) -> tuple[Any, bool]:
    """``(area on the page, exact)`` of a line, arc, circle, rectangle, polygon or curve."""
    def point(name: str) -> tuple[float, float]:
        return _pt(_child(node, name), f"{node.name} {name}")

    closed, exact = kind in ("circle", "rect", "poly"), True
    if kind == "line":
        pts = [place(point("start")), place(point("end"))]
    elif kind == "arc":
        ends = point("start"), point("mid"), point("end")  # the old (angle) form has no mid: it raises
        pts = [place(p) for p in _arc_line(*ends)]
    elif kind == "circle":
        c, e = point("center"), point("end")
        pts = [place(p) for p in footprint_silk._arc_points(c[0], c[1], math.dist(c, e), 0.0, 2 * math.pi)[:-1]]
    elif kind == "rect":
        (x0, y0), (x1, y1) = point("start"), point("end")
        corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        if (rounded := _child(node, "radius")) is not None:
            r = raw_geometry.num(rounded.values[0], f"{node.name} radius")
            if not 0 <= r <= min(abs(x1 - x0), abs(y1 - y0)) / 2 + 1e-6:
                raise ValueError("a corner radius that does not fit the rectangle is not measured")
            core = box(min(x0, x1) + r, min(y0, y1) + r, max(x0, x1) - r, max(y0, y1) - r)
            if r:
                corners = list(core.buffer(r, quad_segs=64).exterior.coords)[:-1]
        pts = [place(p) for p in corners]
    else:
        contour = raw_geometry._contour(_child(node, "pts"), node.name)
        if kind == "curve":
            if len(contour.items) != 4 or any(isinstance(c, raw_geometry.Arc) for c in contour.items):
                raise ValueError("a curve needs 4 points")
            pts = _bezier([place(p) for p in contour.items])
        else:
            pts = []
            for c in contour.items:
                pts += [place(p) for p in (_arc_line(*astuple(c)) if isinstance(c, raw_geometry.Arc) else [c])]
    stroke = _child(node, "stroke")
    half = max(0.0, footprint_silk._width(node)) / 2
    exact = exact and (stroke is None or _strings(stroke, "type") in ([], ["solid"], ["default"]))  # dashes are read as a whole line
    fill = _strings(node, "fill")
    filled = closed and len(pts) > 2 and fill not in (["no"], ["none"])  # any other fill, hatched or unsaid: read as filled
    exact = exact and (not filled or fill in (["yes"], ["solid"]))
    if half == 0 and not filled:
        raise ValueError("a line without a width is not measured")
    line = LineString(pts + pts[:1] if closed else pts)
    parts = [line.buffer(half, quad_segs=32)] if half else []
    if filled:
        area = Polygon(pts)
        if not area.is_valid:  # which parts KiCad fills of a ring that crosses or touches itself is not proven
            raise ValueError("a filled outline that crosses or touches itself is not measured")
        parts.append(area.buffer(half, quad_segs=32))
    return unary_union(parts), exact


# The stroke font, measured on kicad-cli 10.0.9's plot of every printable ASCII character, plain, bold, italic and both, in
# em of the text size (issue 891; tests/test_copper_edge.py plots them again). advance: how far the character moves on.
_ADVANCES = {
    0.39: '`',
    0.48: "!',.:;Iij",
    0.53: 'l',
    0.58: '^ft',
    0.62: 'r',
    0.67: '()[\\]{}',
    0.72: '~',
    0.77: ' "*JT_vy',
    0.81: 'Lksxz',
    0.86: '?AFVYce',
    0.91: 'Eabdghnopqu',
    0.96: '$0123456789SXZ|',
    1.0: '#BCDGKPR',
    1.05: '/HNOQUw',
    1.15: '%MW',
    1.24: '&+-<=>',
    1.29: '@',
    1.34: 'm',
}
_ADVANCE = {c: width for width, chars in _ADVANCES.items() for c in chars}
_OVERHANG = 0.2  # ink past the advances of a line (measured 0.124), with a margin
_PITCH = 1.62  # from line to line at line_spacing 1 (measured 1.61)
# how far ink reaches above or below the anchor line, markup included, whichever way the text is turned over
_CENTRED, _JUSTIFIED = 0.93, 1.52  # measured 0.889 and 1.474
_BOX_SPILL = 0.35  # how far a line may reach past the text box it fits (markup measured 0.3 past the anchor line)


def _check_words(words: str) -> None:
    """Raises unless every character of ``words`` is one whose drawn size is measured."""
    if odd := sorted({c for c in words if c != "\n" and c not in _ADVANCE}):
        raise ValueError(f"the character U+{ord(odd[0]):04X} is not measured (printable ASCII only)")
    if "${" in words or "@{" in words or "%R" in words or "%V" in words:
        raise ValueError("a text variable is not expanded")
    plain = re.sub(r"[~^_]\{[^{}~^_]*\}", "\0", words)  # one level of overbar, superscript and subscript
    if re.search(r"[~^_]\{", plain):
        raise ValueError("nested or unclosed text markup is not measured")
    if re.search(r"\{[A-Za-z]+\}", plain):
        raise ValueError("an escaped character in braces is not measured")


def _advance(line: str, size: float) -> float:
    return sum(_ADVANCE[c] for c in line) * size


def _text_font(node: Any) -> tuple[float, float, float, set[str]]:
    """``(size, stroke, line spacing, justify words)`` of a text."""
    effects = _child(node, "effects")
    font = _child(effects, "font") if effects is not None else None
    if font is None or _child(font, "size") is None or _child(font, "thickness") is None or _child(font, "face") is not None:
        raise ValueError("a text without (font (size) (thickness)) or in a TrueType face is not measured")
    size = max(raw_geometry.num(v, "text size") for v in _child(font, "size").values[:2])
    thick = raw_geometry.num(_child(font, "thickness").values[0], "text thickness")
    gap = _child(font, "line_spacing") or _child(effects, "line_spacing")
    spacing = raw_geometry.num(gap.values[0], "line_spacing") if gap is not None else 1.0
    if not (size > 0 and spacing > 0):
        raise ValueError("a text size or line spacing that is not positive is not measured")
    justify = _child(effects, "justify")
    sides = {str(v) for v in justify.values} if justify is not None else set()
    return size, thick if thick > 0 else size / 5, spacing, sides


def _words(node: Any) -> str:
    """The text of a text or text box as the file stores it; the old bare ``locked`` stands before it."""
    skip = 1 if node.name in ("fp_text", "property") else 0  # "reference", "value", "user" or the field's name
    values = [c for c in node.children if c.is_atom]
    if node.name != "property" and len(values) > skip + 1 and str(values[skip].value) == "locked":
        skip += 1
    if len(values) <= skip:
        raise ValueError("it has no text")
    return str(values[skip].value)


def _check_spacing(lines: list[str], spacing: float) -> None:
    if len(lines) > 1 and spacing < 1:  # KiCad plots such lines taller than the spacing says
        raise ValueError("several lines with a line_spacing below 1 are not measured")


def _text_area(node: Any, ref: str | None, place: Any) -> Any:
    """A box that holds the drawn text (it over-reports, never under), or None for an empty text. ``ref``: the reference of
    the footprint it lies in, None for a board text, where KiCad draws ``${REFERENCE}`` as it stands."""
    words = _words(node).replace("${REFERENCE}", ref) if ref else _words(node)
    if "knockout" in _strings(node, "layer")[1:]:
        raise ValueError("a knockout text is not measured")
    _check_words(words)
    if not words:
        return None
    size, stroke, spacing, sides = _text_font(node)
    lines = words.split("\n")
    _check_spacing(lines, spacing)
    wide = max(_advance(line, size) for line in lines)
    # left, right, top and bottom: mirroring and keep-upright may turn the text to the other side, so both sides get it all
    half_w = (wide if sides & {"left", "right"} else wide / 2) + _OVERHANG * size + stroke / 2
    inner = (len(lines) - 1) * _PITCH * spacing
    half_h = (inner + _JUSTIFIED if sides & {"top", "bottom"} else inner / 2 + _CENTRED) * size + stroke / 2
    x, y, angle = raw_geometry.at_of(node, "text")
    anchor = place((x, y))
    return Polygon([raw_geometry.place(anchor, angle, p) for p in ((-half_w, -half_h), (half_w, -half_h), (half_w, half_h), (-half_w, half_h))])


def _box_area(node: Any, ref: str | None, place: Any) -> Any:
    """A text box and whatever its lines can reach above or below it. A box whose text KiCad may wrap raises."""
    words = _words(node).replace("${REFERENCE}", ref) if ref else _words(node)
    if "knockout" in _strings(node, "layer")[1:]:
        raise ValueError("a knockout text is not measured")
    _check_words(words)
    if node.name == "fp_text_box" and math.dist(place((1.0, 0.0)), [v + d for v, d in zip(place((0.0, 0.0)), (1.0, 0.0), strict=True)]) > 1e-9:
        raise ValueError("a text box of a turned footprint is not measured")  # KiCad turns its text with it
    if _child(node, "start") is not None:
        (x0, y0), (x1, y1) = _pt(_child(node, "start"), "start"), _pt(_child(node, "end"), "end")
        corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    else:
        corners = raw_geometry._contour(_child(node, "pts"), node.name).items
        if any(isinstance(c, raw_geometry.Arc) for c in corners):
            raise ValueError("a text box with an arc is not measured")
    corners = [place(p) for p in corners]
    area = Polygon(corners)
    half = max(0.0, footprint_silk._width(node)) / 2 if _child(node, "stroke") is not None else 0.0
    if not words:
        return area.buffer(half) if half else None
    size, thick, spacing, _ = _text_font(node)
    turn = _child(node, "angle")
    a = math.radians(raw_geometry.num(turn.values[0], "angle")) if turn is not None else 0.0
    spans = [[x * u + y * v for x, y in corners] for u, v in ((math.cos(a), -math.sin(a)), (math.sin(a), math.cos(a)))]
    width, height = (max(s) - min(s) for s in spans)
    margins = [raw_geometry.num(v, "margins") for v in m.values] if (m := _child(node, "margins")) is not None else [0.0] * 4
    width -= margins[0] + margins[2]
    height -= margins[1] + margins[3]
    paragraphs = words.split("\n")
    _check_spacing(paragraphs, spacing)
    # where KiCad wraps is not proven (spaces, markup, the stroke), so a box whose text might wrap is not read
    if max(_advance(line, size) for line in paragraphs) + _OVERHANG * size + 2 * thick > width:
        raise ValueError("a text box whose text may wrap is not measured")
    tall = ((len(paragraphs) - 1) * _PITCH * spacing + 2 * _CENTRED) * size
    over = max(_BOX_SPILL * size, tall + thick - height)  # an overbar or a descender passes the box even where the text fits
    return area.buffer(over + half + thick / 2, join_style="mitre")


def read_drawings(root: Any) -> tuple[list[dict], list[dict]]:
    """``(items, unread)``: the copper drawings, texts and text boxes of the board and its footprints (issue 891), and what
    may be copper but cannot be read. A closed world: a node is a token that is known to hold no copper, one that another
    reader measures (tracks, vias, pads, zones), or it is read here; everything else is in ``unread``. An item has ``kind``,
    ``item`` (uuid), ``layer``, ``footprint``, ``geom`` (its area on the page, the stored one or a larger one) and ``exact``."""
    from boardproof.board_routing_view import _NO_COPPER  # lazy: that module draws pictures

    items: list[dict] = []
    unread: list[dict] = []
    namesakes = placement_anchor.namesakes(root)
    try:
        raw_geometry.copper_stack(root)  # copper on a row that is not named as KiCad reads it would be missed
    except Exception as exc:  # noqa: BLE001
        unread.append({"kind": "layers", "item": "layer table", "footprint": None, "reason": str(exc)})

    def read(node: Any, ref: str | None, place: Any, which: dict) -> None:
        if node.name in _MEASURED_ELSEWHERE or node.name in _NO_COPPER:
            return
        kind = node.name[3:] if node.name.startswith(("gr_", "fp_")) else ""
        uid = raw_geometry._uuid(node) or "(no uuid)"
        try:
            if _off_copper(node):
                return
            if kind in _SHAPES:
                geom, exact = _shape_area(node, kind, place)
            elif node.name in _TEXTS:
                geom, exact = _text_area(node, ref, place), False
            elif node.name in _BOXES:
                geom, exact = _box_area(node, ref, place), False
            else:
                raise ValueError(f"({node.name} ...) on copper is not measured")
        except Exception as exc:  # noqa: BLE001 - what cannot be read is named, never skipped
            unread.append({"kind": node.name, "item": uid, "footprint": ref, "reason": str(exc)})
            return
        if geom is None:
            return
        layers = [v for v in _strings(node, "layer") + _strings(node, "layers") if v.endswith(".Cu")]
        items.append({"kind": node.name, "item": uid, "layer": "/".join(layers), "footprint": ref, "geom": geom,
                      "exact": exact, "node": node, "which": which})

    for node in root.children:
        if node.is_atom:
            continue
        if node.name != "footprint":
            read(node, None, lambda p: p, {})
            continue
        ref = raw_geometry.reference_of(node)
        which = {"which": [namesakes[id(node)]]} if id(node) in namesakes else {}
        try:
            x, y, angle = raw_geometry.at_of(node, f"footprint {ref or '?'}")
        except Exception as exc:  # noqa: BLE001
            unread.append({"kind": "footprint", "item": raw_geometry._uuid(node) or "(no uuid)", "footprint": ref, "reason": str(exc)})
            continue
        for child in node.children:
            if not child.is_atom:
                read(child, ref, lambda p, x=x, y=y, angle=angle: raw_geometry.place((x, y), angle, p), which)
    return items, unread


def unread_reason(unread: list[dict]) -> str:
    """The names of what ``read_drawings`` could not read, the first of them."""
    names = [f"{u['kind']} {u['item']}" + (f" of {u['footprint']}" if u["footprint"] else "") + f" ({u['reason']})" for u in unread[:5]]
    more = f", and {len(unread) - 5} more" if len(unread) > 5 else ""
    return f"{len(unread)} item(s) that may be copper cannot be read: " + "; ".join(names) + more


_CONTACT = 0.01  # mm: copper this close touches; far above the chord error of the curves ``read_drawings`` samples


def _footprint_zones(root: Any) -> tuple[list[dict], list[dict]]:
    """``(items, unread)`` in ``read_drawings``' form for the copper zones of footprints: each stored fill (exact) and each
    outline (more than KiCad may fill, so not exact). Board zones are not read: their copper is KiCad's refill."""
    items: list[dict] = []
    unread: list[dict] = []
    for fp in raw_geometry._children(root, "footprint"):
        for zone in raw_geometry._children(fp, "zone"):
            uid, ref = raw_geometry._uuid(zone) or "(no uuid)", None
            try:
                ref = raw_geometry.reference_of(fp)
                layers = _strings(zone, "layer") + _strings(zone, "layers")
                if raw_geometry._children(zone, "keepout") or not any(v.endswith(".Cu") for v in layers):
                    continue
                parts = [(fill, _strings(fill, "layer"), True) for fill in raw_geometry._children(zone, "filled_polygon")]
                parts += [(outline, layers, False) for outline in raw_geometry._children(zone, "polygon")]
                if not any(v.endswith(".Cu") for _node, on, _exact in parts for v in on):
                    raise ValueError("a copper zone with neither an outline nor a copper fill")
                for node, on, exact in parts:
                    if not any(v.endswith(".Cu") for v in on):
                        continue
                    pts: list = []
                    for c in raw_geometry._contour(node.find("pts"), f"zone {uid}").items:
                        pts += _arc_line(*astuple(c)) if isinstance(c, raw_geometry.Arc) else [c]
                    # only a ring that bounds one area says what is filled; of any other (crossing, pinched, flat) the
                    # hull of its points holds whatever KiCad fills
                    area = Polygon(pts)
                    proven = area.is_valid and area.area > 0
                    items.append({"kind": "zone", "item": uid, "footprint": ref, "layer": "/".join(on),
                                  "geom": area if proven else LineString(pts).convex_hull,
                                  "exact": exact and proven})
            except Exception as exc:  # noqa: BLE001 - what cannot be read is named, never skipped
                unread.append({"kind": "zone", "item": uid, "footprint": ref, "reason": str(exc)})
    return items, unread


class DrawingContacts:
    """Which tracks, arcs and vias copper drawings, texts (``read_drawings``) and zones of footprints touch (issue 900).

    Each question gives None where nothing does, else why the copper must not be called redundant or removed: it is
    touched, or it is "not decided", because only a box round a text is known and reaches it, or because something that
    may be copper cannot be read (then every piece: where that lies is not known)."""

    def __init__(self, root: Any) -> None:
        try:
            self.items, self.unread = read_drawings(root)
            zones, unread = _footprint_zones(root)
            self.items, self.unread = self.items + zones, self.unread + unread
            self.stack = raw_geometry.copper_stack(root)
        except Exception as exc:  # noqa: BLE001 - unreadable means not decided, never clear
            self.items, self.stack = [], []
            self.unread = [{"kind": "board", "item": "copper drawings", "footprint": None, "reason": str(exc)}]

    def line(self, layer: str | None, points: list, half: float) -> str | None:
        """The piece along ``points`` of half width ``half`` on ``layer`` (None: every layer)."""
        core = LineString(points) if len(set(map(tuple, points))) > 1 else Point(points[0])
        x0, y0, x1, y1 = core.bounds
        near = box(x0 - half - _CONTACT, y0 - half - _CONTACT, x1 + half + _CONTACT, y1 + half + _CONTACT)
        boxed = None
        for item in self.items:
            on = item["layer"].split("/")
            if layer is not None and layer not in on and not any("*" in v or "&" in v for v in on):
                continue
            if not item["geom"].intersects(near) or core.distance(item["geom"]) > half + _CONTACT:
                continue
            name = f"{item['kind']} {item['item']}" + (f" of {item['footprint']}" if item["footprint"] else "")
            if item["exact"]:
                return f"copper of {name} touches it"
            boxed = boxed or f"not decided: only the outline or a box round {name} is known, and it reaches this copper"
        if boxed:
            return boxed
        return f"not decided: {unread_reason(self.unread)}" if self.unread else None

    def node(self, node: Any) -> str | None:
        """``line`` of a raw top-level ``segment``, ``arc`` or ``via``."""
        if not self.items and not self.unread:
            return None
        try:
            if node.name == "via":
                half = raw_geometry.num(raw_geometry.child(node, "size").values[0], "via size") / 2
                span = [str(v) for v in raw_geometry.child(node, "layers").values]
                lo, hi = sorted(self.stack.index(name) for name in (span[0], span[-1]))
                found = [self.line(layer, [_pt(_child(node, "at"), "via")], half) for layer in self.stack[lo:hi + 1]]
                return next((w for w in found if w and not w.startswith("not decided")), next((w for w in found if w), None))
            points = [_pt(_child(node, name), node.name) for name in ("start", "end")]
            if node.name == "arc":
                points = footprint_silk._three_point_arc(points[0], _pt(_child(node, "mid"), "arc"), points[1])
            half = raw_geometry.num(raw_geometry.child(node, "width").values[0], "width") / 2
            layer = raw_geometry.track_layer(node)
            if layer is None:
                return f"not decided: the copper layer of the {node.name} is not read"
            return self.line(layer, points, half)
        except Exception as exc:  # noqa: BLE001 - unreadable means not decided, never clear
            return f"not decided: the {node.name} cannot be read ({exc})"

    def named(self, root: Any, uuids: set[str]) -> dict:
        """``{"drawing_contacts": [{uuid, reason}]}`` for the tracks and vias of ``uuids``, {} when none is touched: what
        an edit that the caller asked for by name says (it is not refused)."""
        rows = []
        for node in root.children:
            if node.is_atom or node.name not in ("segment", "arc", "via"):
                continue
            uid = raw_geometry.direct_uuid(node)
            if uid in uuids and (why := self.node(node)):
                rows.append({"uuid": uid, "reason": why})
        return {"drawing_contacts": rows} if rows else {}


CONTACT_SENTENCE = (
    "Copper drawings, copper texts and zones of footprints count: a track or via they touch is never called redundant or "
    "removed; one that only a box or an outline of them reaches, or any while such copper cannot be read, is not decided."
)


def _only_a_box(item: dict) -> bool:
    """Whether ``item`` is a drawing or text of which only something larger is known: too near the edge, it decides nothing."""
    return "node" in item and item["kind"].startswith(("gr_", "fp_", "property")) and not item["exact"]


def _not_decided(item: dict, distance: float) -> dict:
    return {"kind": item["kind"], "item": item["item"], "layer": item["layer"], "footprint": item["footprint"],
            "box_distance_mm": distance, **item.get("which", {})}


def _closed(result: dict, unread: list[dict], undecided: list[dict]) -> dict:
    """``result``, incomplete where something was not read or is not decided, each by name."""
    reasons = [unread_reason(unread)] if unread else []
    if undecided:
        names = [f"{u['kind']} {u['item']}" + (f" of {u['footprint']}" if u["footprint"] else "")
                 + (f" (its box is {u['box_distance_mm']:g} mm from the edge)" if u["box_distance_mm"] else " (its box reaches the edge)")
                 for u in undecided[:5]]
        more = f", and {len(undecided) - 5} more" if len(undecided) > 5 else ""
        reasons.append(f"{len(undecided)} copper item(s) are not decided, only a box round each was measured: " + "; ".join(names) + more)
        result["not_decided"] = undecided
    if reasons:
        result.update(status="incomplete", reason="; ".join(reasons))
    return result


def _drawn(root: Any) -> tuple[list[dict], list[dict]]:
    """``read_drawings`` in the form of ``_copper``'s entries."""
    items, unread = read_drawings(root)
    table = raw_geometry.net_table(root)
    for n, it in enumerate(items):
        it.update(table=table, cores=[(it["geom"], 0.0)], physical=f"drawing {n}")
    return items, unread


def _unmeasured_copper(root: Any) -> list[str]:
    """The kinds of what ``read_drawings`` cannot read."""
    return [u["kind"] for u in read_drawings(root)[1]]


def _gap(core: Any, radius: float, area: Any, outline: Any) -> tuple[float, Any]:
    """The distance of the copper ``core`` grown by ``radius`` to the outline (0 when it reaches it or lies past), and the
    point of the copper that is nearest."""
    near, edge = nearest_points(core, outline)
    away = near.distance(edge)
    if not area.contains(core) or away <= radius:
        return 0.0, edge if away <= radius else near
    share = radius / away
    return away - radius, Point(near.x + (edge.x - near.x) * share, near.y + (edge.y - near.y) * share)


def one_per_item(rows: list[dict]) -> list[dict]:
    """The first row of each physical item of ``find_copper_near_edge``'s rows: a pad has a row per copper layer, a zone
    one per filled polygon (kept once per layer)."""
    first: dict = {}
    for row in rows:
        first.setdefault(row["physical"], row)
    return list(first.values())


def split_items(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """``(sure, unsure)`` of ``find_copper_near_edge``'s rows, one row per physical item: an item with an exact row is sure,
    whatever its other layers say; the nearest row of each comes first, as in ``rows``."""
    sure = one_per_item([r for r in rows if r["exact"]])
    named = {r["physical"] for r in sure}
    return sure, one_per_item([r for r in rows if r["physical"] not in named])


CURVE_ERROR_MM = 0.005  # KiCad's default error for curves (the project's ``max_error``)


def curve_error(pcb_path: str | Path) -> float:
    """The error KiCad allows itself in curves of this board: the project's ``max_error`` where it is read, never more than
    KiCad's default. A board can only make the limit stricter: a track or a pad has no curve to approximate."""
    try:
        data = json.loads(Path(pcb_path).with_suffix(".kicad_pro").read_text(encoding="utf-8"))
        value = data["board"]["design_settings"]["rules"]["max_error"]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return CURVE_ERROR_MM
    return min(float(value), CURVE_ERROR_MM) if type(value) in (int, float) and value > 0 else CURVE_ERROR_MM


def within_curve_error(found_mm: float, limit_mm: float, error_mm: float) -> bool:
    """Whether ``found_mm`` falls short of ``limit_mm`` by no more than ``error_mm`` (issue 847). Copper on or past the
    outline, at 0, never does."""
    return found_mm > 0 and round(limit_mm - found_mm, 6) <= error_mm


def find_copper_near_edge(pcb_path: str | Path, limit_mm: float, *, root: Any = None) -> dict:
    """The copper (tracks, vias, pads, zone fill as STORED in the file) that is closer than ``limit_mm`` to the Edge.Cuts
    outline or its cut-outs, or past it: one finding per item (a pad: per copper layer too) and filled polygon with ``net`` (tracks, vias, zone fill).
    ``exact`` true: the outline of the copper is read, and ``distance_mm`` is its distance (0 when it reaches the outline).
    ``exact`` false (``_exact_pad``, a via with removed rings): only a box round it is known, so the copper MAY be that
    close; ``at_least_mm`` is the box's distance. A copper text or text box is such a box, but no finding:
    where its box is that close it is in ``not_decided`` with ``box_distance_mm``. ``status`` incomplete: nothing
    could be read, or ``not_measured`` copper drawings and texts could not be (``reason`` names them; the findings of the
    rest stand)."""
    try:
        root = write_layer.load(pcb_path) if root is None else root
        area = _board_area(root)
        drawings, unread = _drawn(root)
        items = _copper(root) + drawings
        far = prep(area.buffer(-(limit_mm - _SLACK)))  # copper wholly in here is at least the limit away
        outline = area.boundary
        findings, undecided = [], []
        for n, it in enumerate(items):
            physical = it.get("physical") or (f"{it['kind']} {it['item']} {it['layer']}" if it["kind"] == "zone_fill" else f"item {n}")
            gaps = []
            for core, radius in it["cores"]:
                if core.is_empty:
                    continue
                x0, y0, x1, y1 = core.bounds
                if not far.contains(box(x0 - radius, y0 - radius, x1 + radius, y1 + radius)):
                    gaps.append(_gap(core, radius, area, outline))
            if not gaps:
                continue
            distance, p = min(gaps, key=lambda g: g[0])
            if distance >= limit_mm - _SLACK:
                continue
            if _only_a_box(it):
                undecided.append(_not_decided(it, round(distance, 4)))
                continue
            findings.append({"kind": it["kind"], "item": it["item"], "layer": it["layer"], "footprint": it["footprint"],
                             "physical": physical, "net": raw_geometry.net_name(it["node"], it["table"]) if "node" in it else None,
                             "exact": it["exact"], ("distance_mm" if it["exact"] else "at_least_mm"): round(distance, 4),
                             "position_mm": [round(p.x, 4), round(p.y, 4)]})
        findings.sort(key=lambda f: (f.get("distance_mm", f.get("at_least_mm")), f["kind"], f["item"]))
    except Exception as exc:  # noqa: BLE001 - unreadable means incomplete, never clear
        return {"status": "incomplete", "reason": f"copper or board edge could not be read: {exc}", "findings": []}
    return _closed({"status": "complete", "finding_count": len(findings), "findings": findings, "not_measured": len(unread)},
                   unread, undecided)
