"""Copper that zone fill dropped because tracks enclose it: find the cut-off areas, propose stitching vias (GitHub issue 294).

A zone fill removes islands (copper with no connection to the zone's net). When tracks of other nets enclose a
stretch of the zone, that stretch is not filled and DRC says nothing: the copper is simply missing. This module finds
such areas (read-only, ``find_cut_off_zone_areas``) and each result carries a proposed via point. The checkpointed pair that places the vias and refills is ``stitching_vias`` (issue 296).

Method (approximate, the figures say so): per copper layer, on a grid of ``grid_mm`` (default 0.25), a cell is a
candidate when it lies inside the net's zone outline and inside the board outline (further than the zone clearance plus
``margin_mm`` from Edge.Cuts), is further than clearance plus margin from any copper of another net (tracks, arcs, vias, pads, the stored
fill of other nets) and is not covered by the stored fill or by copper of the same net (that coverage is dilated by one
cell, so the fill edge is not read as a gap). Connected candidate cells above ``min_area_mm2`` are cut-off areas. For
each, a via point is the cell deepest inside the area where a through via keeps clearance on every copper layer and the
stored fill (or copper) of the same net on another layer covers it. Everything is read from raw tokens
(``raw_geometry``, never ``kicad_tools`` convenience properties) and from the STORED fill: refill the zones first.

P9: a zone with no stored fill, an outline with arcs or a grid over the cell cap is ``incomplete``, never "none found".
No verdict on the board and not a replacement for ``verify_board``.
"""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path
from typing import Any, Callable

from boardproof import copper_path_check as cp
from boardproof import edge_loops
from boardproof import decoupling_check as dc
from boardproof import raw_geometry, write_layer

DEFAULT_GRID_MM = 0.25
MIN_GRID_MM = 0.05
MAX_GRID_MM = 1.0
DEFAULT_MIN_AREA_MM2 = 1.0
DEFAULT_MARGIN_MM = 0.25
DEFAULT_VIA_SIZE_MM = 0.6  # the size and drill of pour_step's anchor via
DEFAULT_VIA_DRILL_MM = 0.3
VIA_SIZE_RANGE_MM = (0.1, 10.0)
VIA_DRILL_RANGE_MM = (0.05, 10.0)
MAX_CELLS = 4_000_000  # grid cells of one layer over the selected zones' bounding box
DEFAULT_ZONE_CLEARANCE_MM = 0.5  # a zone without (connect_pads (clearance ..)): the net class value is not read here

NOT_CHECKED = [
    "Approximate: a 0.25 mm grid (grid_mm), so areas and via points are good to about one cell; a cut-off area, or a gap between its enclosing copper, narrower than 3 grid cells (0.75 mm at the default grid) is dropped by the 3x3 opening and not reported. Lower grid_mm or margin_mm to look closer.",
    "It reads the STORED fill. A fill older than the last board change is not detected here (refill, then run it); a zone "
    "with no stored fill on a layer makes that net and layer incomplete.",
    "Clearance is the zone's own (connect_pads (clearance ..)), default 0.5 mm when absent, or the larger one a pad of another net or its footprint states; not a net class or a custom rule. "
    "Board-level copper text (by an estimated box: font width per character, 1.5 line heights) and copper lines, arcs, rectangles, circles and polygons are read as foreign copper; a text box, a curve or any footprint item on a copper layer is listed in unreadable (coverage incomplete). Board-edge clearance, zones inside footprints and non-through holes are not read; a rule area is a "
    "keepout only when it forbids copper pour.",
    "Cells outside the board outline (Edge.Cuts) or within the zone clearance plus margin of it are not looked at (the fill is "
    "kept back from the board edge), so a cut-off area at the very edge of the board is not found. A board whose Edge.Cuts is "
    "not one closed outline with cut-outs is an error here, never a guess.",
    "A pad is foreign copper with all the copper it may have, and a target for a via only with the copper that is surely there; one drawn by a "
    "box (an odd chamfer, a curve, a rounded rectangle primitive) or not measured is listed in unreadable.",
    "A proposed via is a point where this tool's own clearance rule holds, not a DRC result: the confirm of the pair measures "
    "DRC before and after with kicad-cli.",
    "Not a verdict on the board and not verify_board.",
]


# why an area has no proposed via
NO_ROOM = "no point inside the area keeps clearance on every copper layer with same-net copper on another layer under it"
CROWDED = "its via point is too close to another proposed via"
MAX_PICKS = 2000  # the deepest points of an area that ``pick`` is asked about
NOT_CLEAR = ("no point of the area with same-net copper on another layer under it keeps the board's clearances (copper, holes, "
             "board edge and rule areas that forbid vias; a custom hole to hole or edge minimum counts as if it always held, whatever "
             f"its condition or severity, and never lowers the board's own), the {MAX_PICKS} deepest looked at")


def _error(reason: str, **extra: Any) -> dict:
    return {"status": "error", "reason": reason, **extra}


def _zone_clearance(node: Any) -> float:
    connect = node.find("connect_pads")
    found = connect.find("clearance") if connect is not None else None
    if found is not None and found.values:
        return raw_geometry.num(found.values[0], "(connect_pads (clearance))")
    return DEFAULT_ZONE_CLEARANCE_MM


def _stated_clearance(node: Any) -> float | None:
    """The value of the node's own ``(clearance ...)``, None where it has none; only a direct child counts (a custom pad has
    ``(options (clearance outline))``). Anything else than one number of at least 0 is refused."""
    found = [c for c in node.children if not c.is_atom and c.name == "clearance"]
    if not found:
        return None
    if len(found) != 1 or len(found[0].values) != 1:
        raise raw_geometry.RawGeometryError("(clearance ...) does not state one value")
    value = raw_geometry.num(found[0].values[0], "(clearance)")
    if not math.isfinite(value) or value < 0:
        raise raw_geometry.RawGeometryError(f"(clearance {value}) is not a distance")
    return value


def _local_clearance(pad: Any, footprint: Any) -> float | None:
    """The clearance a pad asks for itself, as KiCad 10.0.9 takes it (measured, issue 850): the pad's value, and where it has
    none or 0 the footprint's. None: neither states one."""
    return _stated_clearance(pad) or _stated_clearance(footprint)


def _keepout_blocks_pour(node: Any) -> bool:
    keep = node.find("keepout")
    pour = keep.find("copperpour") if keep is not None else None
    return bool(pour is not None and pour.values and str(pour.values[0]) == "not_allowed")


def _corners(contour: raw_geometry.Contour, what: str) -> list[tuple[float, float]]:
    if any(isinstance(i, raw_geometry.Arc) for i in contour.items):
        raise raw_geometry.RawGeometryError(f"{what} has an arc in its outline")
    return list(contour.corners())



def _text_box(node: Any) -> list[tuple[float, float]]:
    at = node.find("at")
    x, y = raw_geometry.num(at.values[0], "(gr_text (at))"), raw_geometry.num(at.values[1], "(gr_text (at))")
    angle = raw_geometry.num(at.values[2], "(gr_text (at))") if len(at.values) > 2 else 0.0
    text = str(node.values[0]) if node.values else ""
    font = node.find("effects").find("font")
    size = font.find("size")
    sw, sh = raw_geometry.num(size.values[0], "(size)"), raw_geometry.num(size.values[1], "(size)")
    thick = raw_geometry.num(font.find("thickness").values[0], "(thickness)") if font.find("thickness") is not None else 0.15
    just = {str(v) for j in node.find("effects").find_all("justify") for v in j.values}
    if "mirror" in just:  # a mirrored text swaps the sides its left and right justification refer to
        just = {{"left": "right", "right": "left"}.get(v, v) for v in just}
    lines = text.split("\n")
    w, h = max(len(line) for line in lines) * sw + thick, len(lines) * sh * 1.5 + thick
    x0 = 0.0 if "left" in just else -w if "right" in just else -w / 2
    y0 = 0.0 if "top" in just else -h if "bottom" in just else -h / 2
    return [raw_geometry.place((x, y), angle, p) for p in ((x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h))]


def _graphic(node: Any) -> tuple:
    stroke = node.find("stroke")
    wnode = (stroke.find("width") if stroke is not None else None) or node.find("width")
    width = raw_geometry.num(wnode.values[0], f"({node.name} width)") if wnode is not None else 0.0
    fill = node.find("fill")
    filled = fill is not None and bool(fill.values) and str(fill.values[0]) in ("yes", "solid") or (fill is not None and fill.find("type") is not None and str(fill.find("type").values[0]) in ("yes", "solid"))
    if node.name == "gr_line":
        return ("line", [cp.node_xy(node, "start"), cp.node_xy(node, "end")], max(width, 0.01))
    if node.name == "gr_arc":
        return ("line", cp.arc_points(cp.node_xy(node, "start"), cp.node_xy(node, "mid"), cp.node_xy(node, "end")), max(width, 0.01))
    if node.name == "gr_rect":
        (x1, y1), (x2, y2) = cp.node_xy(node, "start"), cp.node_xy(node, "end")
        ring = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    elif node.name == "gr_circle":
        c, e = cp.node_xy(node, "center"), cp.node_xy(node, "end")
        ring = cp.ellipse(c, (2 * math.hypot(e[0] - c[0], e[1] - c[1]),) * 2, 0.0)
    else:
        ring = [(float(xy.values[0]), float(xy.values[1])) for xy in node.find("pts").find_all("xy")]
        if not ring:
            raise raw_geometry.RawGeometryError("no points")
    return ("poly", ring) if filled else ("line", ring + ring[:1], max(width, 0.01))


class _Scene:
    """Every copper item of the board by layer and net, read once from raw tokens."""

    def __init__(self, root: Any, board: list[str]) -> None:
        self.layers = board
        table = raw_geometry.net_table(root)
        self.items: list[tuple[str, str, tuple]] = []  # (layer, net, ("poly", pts) | ("line", pts, width)): all copper there may be
        self.sure: list[tuple[str, str, tuple]] = []  # the same with each pad as the copper that is surely there: what a via can join
        self.fills: list[tuple[str, str, list[tuple[float, float]]]] = []  # (layer, net, ring) of every stored filled_polygon
        self.keepouts: list[tuple[list[str], list[tuple[float, float]]]] = []
        self.wide: list[tuple[float, str, str, tuple]] = []  # (clearance, layer, net, item): copper with a clearance of its own
        self.unclear: list[tuple[str, str]] = []  # (net, reason): a pad whose own clearance cannot be read
        self.reasons: list[str] = []
        self.unflashed: list[str] = []  # pads drawn on a layer where KiCad may have no copper of them
        self.outline: Any = None  # edge_loops.Outline, set by the caller
        footprints = raw_geometry.read_footprints(root)
        fp_nodes = [c for c in root.children if not c.is_atom and c.name == "footprint"]
        pads_of: list[tuple[str, str, tuple]] = []
        for fp, node in zip(footprints, fp_nodes, strict=True):
            pad_nodes = [n for n in node.children if not n.is_atom and n.name == "pad"]
            for pad, pnode in zip(fp.pads, pad_nodes, strict=True):
                net = dc.pad_net(pnode, table)
                try:
                    own = _local_clearance(pnode, node)
                except raw_geometry.RawGeometryError as exc:
                    own, where = None, f"{fp.reference or 'a footprint'} pad {pad.number or '?'}"
                    self.unclear.append((net, f"{where}: {exc}"))
                before = len(self.items)
                if pad.kind == "np_thru_hole":  # a hole: the fill keeps its clearance from it like from copper
                    self.items += [(name, "\0hole", ("poly", cp.ellipse(pad.at_mm, pad.size_mm, pad.angle_deg))) for name in board]
                    if not pad.carries_copper:
                        if own:
                            self.wide += [(own, *item) for item in self.items[before:]]
                        continue
                for name in board:
                    hold, sure = self._pad(fp.reference, pad, name)
                    self.items += [(name, net, item) for item in hold]
                    pads_of += [(name, net, item) for item in sure]
                if own:
                    self.wide += [(own, *item) for item in self.items[before:]]
        if self.unflashed:
            self.reasons.append(f"{len(self.unflashed)} pad ring(s) are read as copper although KiCad draws them only where a track or via connects "
                                f"(remove_unused_layers) or their layer is not resolved, so an area under one can be missed: "
                                f"{', '.join(self.unflashed[:10])}{', ...' if len(self.unflashed) > 10 else ''}")
        sure: list[tuple[str, str, tuple]] = []
        for node in root.children:
            if node.is_atom or node.name not in ("segment", "arc", "via"):
                continue
            net = raw_geometry.net_name(node, table)
            if node.name == "via":
                at, size = cp.node_xy(node, "at"), cp.node_num(node, "size")
                span = raw_geometry.child(node, "layers")
                names = [str(v) for v in span.values] if span is not None and span.values else [board[0], board[-1]]
                if len(names) < 2 or any(n not in board for n in names):
                    self.reasons.append(f"a via at {at} names layers {names} that the board lacks")
                    continue
                lo, hi = sorted(board.index(n) for n in (names[0], names[-1]))
                disc = cp.ellipse(at, (size, size), 0.0)
                self.items += [(name, net, ("poly", disc)) for name in board[lo: hi + 1]]
                if raw_geometry.post_machined(node):
                    self.reasons.append(f"a via at {at} is counterbored or countersunk: the layers it still joins are not read")
                    continue
                gone = raw_geometry.drilled_out(node, board)
                sure += [(name, net, ("poly", disc)) for name in board[lo: hi + 1] if name not in gone]
                continue
            layer = cp.node_layer(node)
            if layer not in board:
                continue
            pts = [cp.node_xy(node, "start"), cp.node_xy(node, "end")]
            if node.name == "arc":
                pts = cp.arc_points(cp.node_xy(node, "start"), cp.node_xy(node, "mid"), cp.node_xy(node, "end"))
            sure.append((layer, net, ("line", pts, cp.node_num(node, "width"))))
            self.items.append(sure[-1])
        self.sure = pads_of + sure
        self._graphics(root, board)
        zone_nodes = [c for c in root.children if not c.is_atom and c.name == "zone"]
        self.zones = list(zip(zone_nodes, raw_geometry.read_zones(root)[: len(zone_nodes)], strict=True))
        for node, geo in self.zones:
            if geo.keepout:
                if _keepout_blocks_pour(node):
                    try:
                        self.keepouts.append((raw_geometry.zone_copper_layers(geo.layers, board), _corners(geo.outline, "a keepout")))
                    except raw_geometry.RawGeometryError as exc:
                        self.reasons.append(str(exc))
                continue
            for fill in node.find_all("filled_polygon"):
                layer, pts = cp.node_layer(fill), fill.find("pts")
                if layer in board and pts is not None:
                    self.fills.append((layer, geo.net, [(float(xy.values[0]), float(xy.values[1])) for xy in pts.find_all("xy")]))

    def _pad(self, reference: str, pad: raw_geometry.PadGeometry, layer: str) -> tuple[list[tuple], list[tuple]]:
        """What to draw for a pad on ``layer``: the copper that may be there and the copper that surely is. A pad whose copper
        is not the same in both is listed in ``reasons``: an area beside it can be missed."""
        name = f"{reference or 'a footprint'} pad {pad.number or '?'}"
        try:
            sure, hold, exact = cp.pad_items(pad.whole(), layer, reference)
            if not exact:
                self.reasons.append(f"{name} on {layer} is drawn by a box round its copper")
            try:
                return hold, [] if pad.drilled_away(layer) else sure  # KiCad's fill keeps off the ring there, and joins it nowhere
            except raw_geometry.UnmeasuredCopper as exc:
                if (why := f"{reference or 'a footprint'} {exc}") not in self.reasons:  # once, not once per layer
                    self.reasons.append(why)
                return hold, []
        except raw_geometry.UnmeasuredCopper as exc:
            self.reasons.append(str(exc))
            return [], []
        except raw_geometry.RawGeometryError:
            if not pad.may_be_on(layer):
                return [], []
        out: list[tuple] = []  # a ring that is there only where something connects, or a layer that is not resolved: every entry it may have
        self.unflashed.append(f"{name} on {layer}")
        for entry in pad.copper:
            try:
                out += [i for p in raw_geometry.pad_drawing(pad, entry, reference).hold for i in cp.piece_items(p, True)]
            except raw_geometry.UnmeasuredCopper as exc:
                self.reasons.append(str(exc))
        return out, []

    def _graphics(self, root: Any, board: list[str]) -> None:
        """Board-level copper text and graphics are copper of no net (foreign). Text by the box its characters fill (an
        estimate: advance = font width, line = 1.5 x font height, plus the stroke); a shape this reader does not take, or
        anything of a footprint on a copper layer, is listed in ``reasons`` (coverage incomplete, never read as no copper)."""
        for node in root.children:
            if node.is_atom or not node.name.startswith("gr_"):
                continue
            layer = cp.node_layer(node)
            if layer not in board:
                continue
            try:
                if node.name == "gr_text":
                    self.items.append((layer, "", ("poly", _text_box(node))))
                elif node.name in ("gr_line", "gr_rect", "gr_circle", "gr_poly", "gr_arc"):
                    self.items.append((layer, "", _graphic(node)))
                else:
                    self.reasons.append(f"a {node.name} on {layer} is copper this reader does not take")
            except (raw_geometry.RawGeometryError, ValueError, IndexError, AttributeError) as exc:
                self.reasons.append(f"a {node.name} on {layer} could not be read: {exc}")
        owners = []
        for fp in (c for c in root.children if not c.is_atom and c.name == "footprint"):
            if any(not i.is_atom and i.name.startswith("fp_") and cp.node_layer(i) in board for i in fp.children):
                owners.append(raw_geometry.direct_uuid(fp) or "(no uuid)")
        if owners:
            self.reasons.append(f"{len(owners)} footprint(s) carry fp_* items on a copper layer, which are not read (uuids: {', '.join(owners[:10])}{', ...' if len(owners) > 10 else ''})")

def _grid(zones: list[tuple[Any, raw_geometry.ZoneGeometry]], grid: float) -> tuple[float, float, int, int] | None:
    pts = [p for _n, g in zones for p in g.outline.corners()]
    if not pts:
        return None
    x0, y0 = min(p[0] for p in pts) - 2 * grid, min(p[1] for p in pts) - 2 * grid
    return x0, y0, int((max(p[0] for p in pts) + 2 * grid - x0) / grid) + 2, int((max(p[1] for p in pts) + 2 * grid - y0) / grid) + 2


def find_cut_off_zone_areas(
    pcb_path: str | Path,
    nets: list[str] | str | None = None,
    min_area_mm2: float = DEFAULT_MIN_AREA_MM2,
    *,
    grid_mm: float = DEFAULT_GRID_MM,
    margin_mm: float = DEFAULT_MARGIN_MM,
    via_size_mm: float = DEFAULT_VIA_SIZE_MM,
    via_drill_mm: float = DEFAULT_VIA_DRILL_MM,
    size_of: Callable[[str], tuple[float, float] | str] | None = None,
    pick: Callable[[str, list[tuple[float, float]], float, float], int | None] | None = None,
) -> dict:
    """Read-only: the cut-off areas of the zones of ``nets`` (None: every zone net), each with a proposed stitching via.

    ``size_of`` gives the via of a net instead of ``via_size_mm`` and ``via_drill_mm``: ``(size, drill)``, or why no via of any
    size may be placed, which is then the reason of every area of that net. ``pick`` judges the points of an area, best first
    (``(net, points, size, drill)``): the index of the one to take, which it then counts as a via, or None."""
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    for name, value, low, high in (("min_area_mm2", min_area_mm2, 0.01, 1e6), ("grid_mm", grid_mm, MIN_GRID_MM, MAX_GRID_MM),
                                   ("margin_mm", margin_mm, 0.0, 5.0), ("via_size_mm", via_size_mm, *VIA_SIZE_RANGE_MM),
                                   ("via_drill_mm", via_drill_mm, *VIA_DRILL_RANGE_MM)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
            return _error(f"{name} must be a finite number in [{low}, {high}]")
    if via_drill_mm >= via_size_mm:
        return _error("via_drill_mm must be smaller than via_size_mm")
    if isinstance(nets, str):
        nets = [nets]
    if nets is not None and (not isinstance(nets, list) or not nets or not all(isinstance(n, str) and n for n in nets)):
        return _error("nets must be a non-empty list of net names, or omitted for every zone net")
    for lib in ("numpy", "PIL", "scipy"):
        if importlib.util.find_spec(lib) is None:
            return _error(f"a library this check needs is missing ({lib})" + ("; scipy comes with the krt extra" if lib == "scipy" else ""))
    try:
        root = write_layer.load(src)
        board = raw_geometry.copper_stack(root)
        if not board:
            return _error("the board has no (layers ...) table, so its copper layers are unknown")
        scene = _Scene(root, board)
        scene.outline = edge_loops.classify(root)
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    if scene.outline.outer is None or scene.outline.problems:
        return _error("the board outline (Edge.Cuts) is not one closed outline: " + "; ".join(scene.outline.problems))
    zone_nets = sorted({g.net for _n, g in scene.zones if g.net and not g.keepout})
    wanted = zone_nets if nets is None else sorted(set(nets))
    unknown = [n for n in wanted if n not in zone_nets]
    rows: list[dict] = []
    regions: list[dict] = []
    sizes: dict[str, tuple[float, float] | str] = {}
    for net in [n for n in wanted if n in zone_nets]:
        sizes[net] = size_of(net) if size_of else (via_size_mm, via_drill_mm)
        scan_size = via_size_mm if isinstance(sizes[net], str) else sizes[net][0]
        net_rows, net_regions = _scan_net(scene, net, grid_mm, margin_mm, min_area_mm2, scan_size)
        rows += net_rows
        regions += net_regions
    regions.sort(key=lambda r: -r["area_mm2"])  # largest first; the sort is stable, so equal areas keep file order
    for r in regions:
        size = sizes[r["net"]]
        if isinstance(size, str):
            r.pop("_via")
            r["proposed_via"], r["reason"] = None, size
            continue
        r["proposed_via"] = _via(r, *size, board, pick)
        if size_of and not r["proposed_via"]:
            r["reason"] = f"{r['reason']} (via {size[0]}/{size[1]} mm)"
    _drop_crowded(regions, margin_mm)
    gaps: list[str] = []
    if scene.reasons:
        gaps.append("unreadable_items")
    if unknown:
        gaps.append("unknown_nets")
    if any(r["status"] == "incomplete" for r in rows):
        gaps.append("incomplete_zones")
    if not rows:
        gaps.append("nothing_checked")
    status = "nothing_checked" if not rows else "findings" if regions else "incomplete" if gaps else "none_found"
    return {
        "status": status,
        "approximate": True,
        "grid_mm": grid_mm,
        "parameters": {"min_area_mm2": min_area_mm2, "margin_mm": margin_mm, "via_size_mm": via_size_mm, "via_drill_mm": via_drill_mm},
        "summary": {
            "cut_off_areas": len(regions),
            "with_proposed_via": sum(1 for r in regions if r["proposed_via"]),
            "without_via_point": sum(1 for r in regions if not r["proposed_via"]),
            "net_layers_checked": len(rows),
            "net_layers_incomplete": sum(1 for r in rows if r["status"] == "incomplete"),
            "coverage_complete": not gaps,
            "coverage_gaps": gaps,
        },
        "unknown_nets": unknown,
        "unreadable": scene.reasons,
        "net_layers": rows,
        "areas": regions,
        "not_checked": NOT_CHECKED,
    }


def _scan_net(scene: _Scene, net: str, grid: float, margin: float, min_area: float, via_size: float) -> tuple[list[dict], list[dict]]:
    import numpy as np
    from PIL import Image, ImageDraw
    from scipy import ndimage

    board = scene.layers
    zones = [(n, g) for n, g in scene.zones if g.net == net and not g.keepout]
    rows: list[dict] = []
    reasons: list[str] = []
    ok_zones: list[tuple[Any, raw_geometry.ZoneGeometry, list]] = []
    for node, geo in zones:
        try:
            raw_geometry.zone_copper_layers(geo.layers, board)  # raises here, not where the layers are used
            ok_zones.append((node, geo, _corners(geo.outline, f"zone {geo.name or geo.uuid}")))
            for hole in geo.holes:
                _corners(hole, f"zone {geo.name or geo.uuid}")
        except raw_geometry.RawGeometryError as exc:
            reasons.append(str(exc))
    # how far the fill keeps off such a pad is not known, so no gap of this net is known to be one
    if unclear := [why for other, why in scene.unclear if other != net]:  # one reason, however many pads
        more = f"; {len(unclear) - 5} more" if len(unclear) > 5 else ""
        reasons.append(f"the clearance of {len(unclear)} pad(s) of other nets could not be read: {'; '.join(unclear[:5])}{more}")
    frame = _grid([(n, g) for n, g, _c in ok_zones], grid)
    layers_of = sorted({lay for _n, g, _c in ok_zones for lay in raw_geometry.zone_copper_layers(g.layers, board)}, key=board.index)
    if reasons or frame is None:
        return [{"net": net, "layer": lay, "status": "incomplete", "reasons": reasons or ["no readable zone outline"], "areas": 0}
                for lay in (layers_of or ["?"])], []
    x0, y0, w, h = frame
    if w * h > MAX_CELLS:
        return [{"net": net, "layer": lay, "status": "incomplete", "areas": 0,
                 "reasons": [f"the zones' bounding box is {w}x{h} cells, over the {MAX_CELLS} cell cap: raise grid_mm"]} for lay in layers_of], []

    def px(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
        return [((x - x0) / grid, (y - y0) / grid) for x, y in pts]

    def draw(shapes: list) -> Any:
        img = Image.new("1", (w, h), 0)
        cp.draw_items(ImageDraw.Draw(img), shapes, px, grid)
        return np.asarray(img, dtype=bool)

    clearance = max(_zone_clearance(n) for n, _g, _c in ok_zones)
    reach = clearance + margin

    def dist(mask: Any) -> Any:  # mm to the nearest True cell; inf when there is none
        return ndimage.distance_transform_edt(~mask) * grid if mask.any() else np.full(mask.shape, np.inf)

    foreign, same, same_raw, d_foreign = {}, {}, {}, {}
    for lay in board:
        foreign[lay] = draw([s for la, n, s in scene.items if la == lay and n != net]
                            + [("poly", r) for la, n, r in scene.fills if la == lay and n != net])
        fills = [("poly", r) for la, n, r in scene.fills if la == lay and n == net]
        same_raw[lay] = draw([s for la, n, s in scene.sure if la == lay and n == net] + fills)
        same[lay] = ndimage.binary_dilation(draw([s for la, n, s in scene.items if la == lay and n == net] + fills))
        d_foreign[lay] = dist(foreign[lay])
    # round a pad that asks for more than the zone, KiCad leaves a wider ring empty on purpose (issue 850)
    wider: dict[tuple[float, str], list] = {}
    for own, lay, n, shape in scene.wide:
        if n != net and own > clearance:
            wider.setdefault((own, lay), []).append(shape)
    ringed = {lay: np.zeros((h, w), dtype=bool) for lay in board}  # inside such a ring
    via_ringed = np.zeros((h, w), dtype=bool)
    for (own, lay), shapes in wider.items():
        apart = dist(draw(shapes))
        ringed[lay] |= apart <= own + margin
        via_ringed |= apart < via_size / 2 + own + margin
    # the fill is kept back from Edge.Cuts: cells outside the board or within the clearance of its edge are no gap
    inboard = dist(~(draw([("poly", list(scene.outline.outer.points))]) & ~draw([("poly", list(sl.points)) for sl in scene.outline.slots]))) > reach
    hard = {lay: ndimage.binary_dilation(draw([("poly", p) for ls, p in scene.keepouts if lay in ls])) for lay in board}

    candidates: dict[str, Any] = {}
    for lay in layers_of:
        mine = [(n, g, c) for n, g, c in ok_zones if lay in raw_geometry.zone_copper_layers(g.layers, board)]
        unfilled = [g.name or g.uuid or "zone" for n, g, _c in mine if lay not in {cp.node_layer(f) for f in n.find_all("filled_polygon")}]
        if unfilled:
            rows.append({"net": net, "layer": lay, "status": "incomplete", "areas": 0,
                         "reasons": [f"zone with no stored fill on {lay} ({', '.join(unfilled)}): refill the zones first"]})
            continue
        zone = draw([("poly", ring) for _n, _g, ring in mine])
        holes = draw([("poly", _corners(hc, "hole")) for _n, g, _c in mine for hc in g.holes])
        zone = zone & ~holes
        candidates[lay] = zone & inboard & ~same[lay] & (d_foreign[lay] > reach) & ~ringed[lay] & ~hard[lay]
        rows.append({"net": net, "layer": lay, "status": "ok", "reasons": [], "areas": 0})

    via_r = via_size / 2
    via_ok = ~via_ringed
    for lay in board:
        via_ok &= d_foreign[lay] >= via_r + reach
    covered_d = {lay: dist(~same_raw[lay]) if same_raw[lay].any() else None for lay in board}  # inside same copper: mm to its edge
    regions: list[dict] = []
    for lay, cand in candidates.items():
        cand = ndimage.binary_opening(cand, structure=np.ones((3, 3), dtype=bool))  # one-cell lines and rims are no area
        labels, count = ndimage.label(cand)
        for k in range(1, count + 1):
            mask = labels == k
            area = float(mask.sum()) * grid * grid
            if area < min_area:
                continue
            depth = ndimage.distance_transform_edt(mask) * grid
            ys, xs = np.nonzero(mask)
            found: list[dict] = []
            for other in board:
                if other == lay or covered_d[other] is None:
                    continue
                ok = mask & via_ok & (covered_d[other] >= via_r)
                rows_of, cols_of = np.nonzero(ok)
                deepest = np.argsort(-depth[rows_of, cols_of], kind="stable")[:MAX_PICKS]
                found += [{"x": x0 + (c + 0.5) * grid, "y": y0 + (r + 0.5) * grid, "to_layer": other, "depth": float(depth[r, c])}
                          for r, c in zip(rows_of[deepest], cols_of[deepest], strict=True)]
            regions.append({
                "net": net, "layer": lay, "area_mm2": round(area, 2),
                "centre": [round(float(x0 + (xs.mean() + 0.5) * grid), 3), round(float(y0 + (ys.mean() + 0.5) * grid), 3)],
                "bbox": [round(float(v), 3) for v in (x0 + xs.min() * grid, y0 + ys.min() * grid, x0 + (xs.max() + 1) * grid, y0 + (ys.max() + 1) * grid)],
                "_via": sorted(found, key=lambda cell: -cell["depth"])[:MAX_PICKS],  # stable: the deepest first, then by layer
            })
            next(r for r in rows if r["layer"] == lay)["areas"] += 1
    return rows, regions


def _via(region: dict, size: float, drill: float, board: list[str], pick: Any = None) -> dict | None:
    cells = region.pop("_via")
    if not cells:
        region["reason"] = NO_ROOM
        return None
    points = [(round(float(c["x"]), 2), round(float(c["y"]), 2)) for c in cells]
    at = pick(region["net"], points, size, drill) if pick else 0
    if at is None:
        region["reason"] = NOT_CLEAR
        return None
    best = cells[at]
    return {"x": points[at][0], "y": points[at][1], "size": size, "drill": drill, "layers": [board[0], board[-1]],
            "net": region["net"], "connects_to_layer": best["to_layer"]}


def _drop_crowded(regions: list[dict], margin: float) -> None:
    """Two proposed vias closer than their diameters plus the margin: the later one is dropped with its reason."""
    kept: list[dict] = []
    for r in regions:
        v = r["proposed_via"]
        if v and any(math.hypot(v["x"] - k["x"], v["y"] - k["y"]) < max(v["size"], k["size"]) + margin for k in kept):
            r["proposed_via"], r["reason"] = None, CROWDED
        elif v:
            kept.append(v)

