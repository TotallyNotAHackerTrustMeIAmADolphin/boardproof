"""Zone fill pieces per net and copper layer, with vias, pads and an island flag (GitHub issue 310).

Read-only. The fill is the STORED one: the zones' ``(filled_polygon ...)`` tokens, so every figure is as of the last
fill. Pieces of one net and layer that touch or overlap (two zones, or KiCad's fractured outlines) are merged with
shapely into separate pieces. A via of the net counts when its disc (raw ``(at)`` and ``(size)``) touches the piece on a
layer it spans; a pad of the net counts when its copper on that layer (raw tokens through ``raw_geometry``, drawn as in
``check_ground_copper_paths``) touches the piece. Island kinds: ``no_via_no_pad`` and ``pads_no_via`` (pads, but no
via and no through-hole pad that would link the piece to another layer).

P9: a zone with no stored fill on one of its layers, an unreadable polygon, via or pad, a named net with no zone, or a zone on a net inside a footprint (not read)
makes the result incomplete, never a clean word.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from boardproof import decoupling_check as dc
from boardproof import output_detail, raw_geometry, write_layer
from boardproof.changed_copper import pieces_area
from boardproof.copper_path_check import ellipse, node_layer, node_num, node_xy, _zones

NOT_CHECKED = [
    "The fill is the stored one (filled_polygon): the figures are as of the last fill; a fill older than the last board change is not detected here.",
    "Tracks are not counted: a piece reached only by a track of its net is listed with no via and no pad.",
    "A pad counts where the copper that is surely there touches the piece; one that is only known by a box (an odd chamfer, a curve) and may touch makes the result incomplete. A zone on a net inside a footprint is not read and makes the result incomplete.",
    "Not DRC, not a verdict on the board and not verify_board.",
]


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason}


def find_zone_fill_pieces(pcb_path: str | Path, nets: list[str] | None = None, detail: bool = False) -> dict:
    from shapely import make_valid
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if nets is not None and (not isinstance(nets, list) or not nets or not all(isinstance(n, str) for n in nets)):
        return _error("nets must be a non-empty list of net names, or omitted for every net with a filled zone")
    try:
        root = write_layer.load(src)
        table = raw_geometry.net_table(root)
        copper = raw_geometry.copper_stack(root)
        zones = _zones(root)
        footprints = raw_geometry.read_footprints(root)
        nodes = [c for c in root.children if not c.is_atom and c.name == "footprint"]
        pad_nets = [[dc.pad_net(n, table) for n in node.children if not n.is_atom and n.name == "pad"] for node in nodes]
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    if not copper:
        return _error("the board has no (layers ...) table, so its copper layers are unknown")

    unreadable: list[str] = []
    reasons: list[str] = []
    polys: dict[tuple[str, str], list] = {}
    zone_nets: set[str] = set()
    for node, geo in zones:
        if geo.keepout or not geo.net:
            continue
        zone_nets.add(geo.net)
        if nets is not None and geo.net not in nets:
            continue
        name = geo.name or geo.net
        filled: set[str] = set()
        for fill in node.find_all("filled_polygon"):
            try:
                layer = node_layer(fill)
                pts = fill.find("pts")
                xy = [(raw_geometry.num(p.values[0], "xy"), raw_geometry.num(p.values[1], "xy")) for p in pts.find_all("xy")]
                if layer not in copper:  # fewer than 3 points: shapely raises below
                    raise raw_geometry.RawGeometryError(f"filled_polygon on {layer!r} with {len(xy)} points")
                shape = make_valid(Polygon(xy))
            except Exception as exc:  # noqa: BLE001 - names the zone
                unreadable.append(f"zone {name}: {exc}")
                continue
            filled.add(layer)
            polys.setdefault((geo.net, layer), []).append(shape)
        try:
            missing = [c for c in raw_geometry.zone_copper_layers(geo.layers, copper) if c not in filled]
        except raw_geometry.RawGeometryError as exc:
            unreadable.append(f"zone {name}: {exc}")
            continue
        if missing:
            reasons.append(f"zone {name} ({geo.net}) has no stored fill on {', '.join(missing)}")

    vias: list[tuple[str, list[str], Any]] = []
    for node in root.children:
        if node.is_atom or node.name != "via":
            continue
        try:
            net = raw_geometry.net_name(node, table)
            span = raw_geometry.child(node, "layers")
            names = [str(v) for v in span.values] if span is not None and span.values else [copper[0], copper[-1]]
            lo, hi = sorted(copper.index(n) for n in (names[0], names[-1]))
            if raw_geometry.post_machined(node):
                raise raw_geometry.RawGeometryError(f"the one at {node_xy(node, 'at')} is counterbored or countersunk: the layers it still joins are not read")
            gone = raw_geometry.drilled_out(node, copper)
            vias.append((net, [name for name in copper[lo: hi + 1] if name not in gone], Polygon(ellipse(node_xy(node, "at"), (node_num(node, "size"),) * 2, 0.0))))
        except Exception as exc:  # noqa: BLE001
            unreadable.append(f"via: {exc}")
    pads: list[tuple[str, str, bool, Any, Any, str]] = []  # net, layer, through-hole, copper surely there, all copper, name

    for fp, pnets in zip(footprints, pad_nets, strict=True):
        for pad, net in zip(fp.pads, pnets, strict=True):
            if pad.kind == "np_thru_hole" or not net:
                continue
            try:
                on = pad._on_copper(f"pad {pad.number}")
            except raw_geometry.RawGeometryError as exc:
                unreadable.append(f"{fp.reference or 'footprint'} {exc}")
                continue
            for layer in copper:
                if layer not in on or (net, layer) not in polys:
                    continue  # not on this layer, or no fill there to touch
                try:
                    drawing = raw_geometry.pad_drawing(pad, pad.whole().copper_on(layer), fp.reference)
                    sure = drawing.sure if pad.surely_on(layer) else ()  # KiCad's fill keeps off a ring that a second drill takes
                    pads.append((net, layer, pad.kind == "thru_hole", pieces_area(sure), pieces_area(drawing.hold, hold=True), f"{fp.reference or 'footprint'} pad {pad.number}"))
                except raw_geometry.RawGeometryError as exc:  # on the layer, but its copper there is unknown
                    unreadable.append(f"{fp.reference or 'footprint'} {exc}")
    every = raw_geometry.read_zones(root)  # board zones and those inside footprints
    netless = sum(not z.keepout and not z.net for z in every) if nets is None else 0  # named below (issue 836)
    inner = sorted({z.footprint_reference or "?" for z in every
                    if z.footprint_uuid and not z.keepout and z.net and (nets is None or z.net in nets)})
    if inner:
        reasons.append(f"zones inside footprints are not read: {inner}")

    unclear: set[str] = set()
    unknown = sorted(set(nets or []) - {n for n, _l in polys} - zone_nets)
    if unknown:
        reasons.append(f"net(s) with no zone on the board: {unknown}")
    if unreadable:
        reasons.append(f"{len(unreadable)} item(s) could not be read (see unreadable)")

    pieces: list[dict] = []
    totals: list[dict] = []
    for (net, layer), shapes in sorted(polys.items()):
        merged = unary_union(shapes)
        parts = [g for g in getattr(merged, "geoms", [merged]) if g.geom_type == "Polygon" and g.area > 0]
        totals.append({"net": net, "layer": layer, "area_mm2": round(sum(g.area for g in parts), 4), "pieces": len(parts)})
        for g in parts:
            nv = sum(1 for vn, on, disc in vias if vn == net and layer in on and disc.intersects(g))
            hits = []
            for pn, pl, tht, sure, hold, name in pads:
                if pn == net and pl == layer and hold.intersects(g):
                    if sure.intersects(g):
                        hits.append(tht)
                    else:
                        unclear.add(f"{name} on {layer}")
            island = "no_via_no_pad" if not nv and not hits else ("pads_no_via" if not nv and not any(hits) else None)
            x0, y0, x1, y1 = g.bounds
            area = round(g.area, 4)
            line = (f"{net}\t{layer}\tarea {area:.4f} mm2\tvias {nv}\tpads {len(hits)}\t{island or 'linked'}"
                    f"\tbox ({x0:.4f}, {y0:.4f}) - ({x1:.4f}, {y1:.4f})")
            pieces.append({"net": net, "layer": layer, "area_mm2": area, "vias": nv, "pads": len(hits), "island": island,
                           "box": [round(v, 4) for v in (x0, y0, x1, y1)], "line": line})
    pieces.sort(key=lambda p: p["line"])
    if unclear:
        reasons.append(f"pads whose copper there is not known exactly (an outline, a second drill) may touch a piece: {sorted(unclear)}")

    status = ("incomplete" if reasons else "nothing_checked") if not pieces else ("incomplete" if reasons else "listed")
    result = {
        "status": status,
        **output_detail.capped("pieces", pieces, detail, "island"),
        "totals": totals,
        "unreadable": unreadable,
        "incomplete_reasons": reasons,
        "unknown_nets": unknown,
        "summary": {"pieces": len(pieces), "islands": sum(1 for p in pieces if p["island"]),
                    "coverage_complete": not reasons and bool(pieces) and not netless},
        "not_checked": NOT_CHECKED,
        "note": "Read-only; the figures are as of the last fill (stored filled_polygon). Not a verdict on the board and not verify_board.",
    }
    if netless:
        result["zones_without_net_not_listed"] = netless
    return result
