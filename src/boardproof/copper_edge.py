"""Copper outside the Edge.Cuts outline (issue 420), read from the raw S-expression.

A pre-check; KiCad's ``copper_edge_clearance`` DRC stays the verdict (it also flags copper inside
the board that sits closer to the edge than ``min_copper_edge_clearance``; this check reports only
copper that reaches past the outline). Measured: tracks (``segment``, ``arc``), vias, footprint pads
and zone fills (``filled_polygon``), on every copper layer. The board area is the closed faces of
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

from dataclasses import replace
from functools import reduce
from pathlib import Path
from typing import Any

from shapely import LineString, Point, Polygon, box
from shapely.ops import nearest_points, polygonize_full, unary_union
from shapely.prepared import prep

from boardproof import footprint_silk, placement_anchor, raw_geometry, silk_overlap, write_layer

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
    ``outside_area_mm2`` and ``position_mm`` (a point of the copper outside). ``status`` is complete or
    incomplete (no result: the board, its outline or a copper item could not be read). ``root``: the board's raw
    tree when the caller has read it; it is only read."""
    try:
        root = write_layer.load(pcb_path) if root is None else root
        area = _board_area(root)
        items = _copper(root)
    except Exception as exc:  # noqa: BLE001 - unreadable means incomplete, never clear
        return {"status": "incomplete", "reason": f"copper or board edge could not be read: {exc}", "findings": []}
    grown = area.buffer(_SLACK)
    findings = []
    for it in items:
        out = it["geom"].difference(grown)
        if out.is_empty:
            continue
        p = out.representative_point()
        findings.append({"kind": it["kind"], "item": it["item"], "layer": it["layer"], "footprint": it["footprint"],
                         "wholly_outside": not it["geom"].intersects(area),
                         "outside_area_mm2": round(it["geom"].difference(area).area, 6),
                         "position_mm": [round(p.x, 6), round(p.y, 6)], **it.get("which", {})})
    findings.sort(key=lambda f: (f["kind"], f["footprint"] or "", f["item"]))
    return {"status": "complete", "finding_count": len(findings), "findings": findings}


def _unmeasured_copper(root: Any) -> list[str]:
    """The copper drawings and texts, which this module does not measure."""
    found = []
    for holder in [root, *raw_geometry._children(root, "footprint")]:
        for node in holder.children:
            if node.is_atom or not (node.name.startswith(("gr_", "fp_")) or node.name in ("property", "dimension", "barcode", "table")):
                continue
            holders, layers = [node], []
            while holders:  # a table names its layer in its cells
                part = holders.pop()
                holders += [c for c in part.children if not c.is_atom] if node.name == "table" else []
                layers += [v for name in ("layer", "layers") if (c := raw_geometry.child(part, name)) is not None for v in c.values]
            hidden = (h := raw_geometry.child(node, "hide")) is not None and h.values[:1] != ["no"]
            if not hidden and any(str(v).endswith(".Cu") for v in layers):
                found.append(node.name)
    return found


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
    close; ``at_least_mm`` is the box's distance. ``status`` incomplete: nothing could be read. ``not_measured``: copper
    drawings and texts, which are not measured."""
    try:
        root = write_layer.load(pcb_path) if root is None else root
        area = _board_area(root)
        items = _copper(root)
        far = prep(area.buffer(-(limit_mm - _SLACK)))  # copper wholly in here is at least the limit away
        outline = area.boundary
        findings = []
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
            findings.append({"kind": it["kind"], "item": it["item"], "layer": it["layer"], "footprint": it["footprint"],
                             "physical": physical, "net": raw_geometry.net_name(it["node"], it["table"]) if "node" in it else None,
                             "exact": it["exact"], ("distance_mm" if it["exact"] else "at_least_mm"): round(distance, 4),
                             "position_mm": [round(p.x, 4), round(p.y, 4)]})
        findings.sort(key=lambda f: (f.get("distance_mm", f.get("at_least_mm")), f["kind"], f["item"]))
        unmeasured = _unmeasured_copper(root)
    except Exception as exc:  # noqa: BLE001 - unreadable means incomplete, never clear
        return {"status": "incomplete", "reason": f"copper or board edge could not be read: {exc}", "findings": []}
    return {"status": "complete", "finding_count": len(findings), "findings": findings, "not_measured": len(unmeasured)}
