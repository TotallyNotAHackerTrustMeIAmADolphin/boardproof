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

from dataclasses import replace
from functools import reduce
from pathlib import Path
from typing import Any

from shapely import LineString, Point, Polygon
from shapely.ops import polygonize_full, unary_union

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


def _copper(root: Any) -> list[dict]:
    items = []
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
        else:
            pts = [_pt(node.find("start"), what), _pt(node.find("end"), what)]
            if node.name == "arc":
                pts = footprint_silk._three_point_arc(pts[0], _pt(node.find("mid"), what), pts[1])
            w = raw_geometry.num(node.find("width").values[0], f"{what} width")
            geom, layers = LineString(pts).buffer(w / 2), [str(node.find("layer").values[0])]
        items.append({"kind": node.name, "item": uid, "layer": "/".join(layers), "footprint": None, "geom": geom})
    namesakes = placement_anchor.namesakes(root)
    for node, fp in zip(raw_geometry._children(root, "footprint"), raw_geometry.read_footprints(root), strict=True):
        which = {"which": [namesakes[id(node)]]} if id(node) in namesakes else {}
        for pad in fp.pads:
            if not pad.carries_copper:  # an NPTH no larger than its hole: KiCad's PAD::FlashLayer gives it no copper
                continue
            # flashed as if every layer were kept: a remove_unused_layers pad then says more, never less
            stack = replace(pad.whole(), remove_unused_layers=False)
            for layer in sorted(stack._on_copper(f"pad {pad.number} of {fp.reference}")):
                cu = stack.copper_on(layer)  # raises on copper it cannot resolve: the result is then incomplete
                own = [cu.box(f"pad {pad.number} of {fp.reference} on {layer}")]
                own += [pad.custom_box] if cu is pad.copper[0] and pad.custom_box else []
                ox, oy = cu.offset_mm
                geom = unary_union([Polygon([raw_geometry.place(pad.at_mm, pad.angle_deg, (x + ox, y + oy))
                                             for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]) for x0, y0, x1, y1 in own])
                items.append({"kind": "pad", "item": pad.uuid or f"{fp.reference}:{pad.number}", "layer": layer,
                              "footprint": fp.reference, "geom": geom, "which": which})
    zones = raw_geometry._children(root, "zone")
    for fp in raw_geometry._children(root, "footprint"):
        zones += raw_geometry._children(fp, "zone")
    for zone in zones:
        uid = raw_geometry._uuid(zone)
        for fill in raw_geometry._children(zone, "filled_polygon"):
            contour = raw_geometry._contour(fill.find("pts"), f"zone {uid} fill")
            pts = []
            for c in contour.items:
                pts += footprint_silk._three_point_arc(c.start, c.mid, c.end) if isinstance(c, raw_geometry.Arc) else [c]
            items.append({"kind": "zone_fill", "item": uid, "layer": str(fill.find("layer").values[0]),
                          "footprint": None, "geom": Polygon(pts).buffer(0)})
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
