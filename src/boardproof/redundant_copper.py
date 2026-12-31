"""Redundant copper: track pieces that KiCad's dangling checks pass but that add nothing, and T-ends and short pieces at nodes (GitHub issues 301 and 491).

Read-only. Every figure comes from the raw ``(segment)``, ``(arc)``, ``(via)`` and pad tokens (``raw_geometry`` for pads
and nets), never from a ``kicad_tools`` convenience property. Coordinates are the stored page frame in mm.

Per net and copper layer five kinds are listed, each a candidate to look at, not a proven removal. A candidate that a copper
drawing, text or zone of a footprint touches, or may touch, is in ``drawing_held`` with the reason instead (``copper_edge.DrawingContacts``,
issue 900); one not decided makes the coverage incomplete.

- ``dead_end_in_pad``: a segment with a free end (no other track end of the net there, no via disc of the net holding
  it, not on another track's interior) off the pad centre, both ends inside the same pad of its own net
  (``raw_geometry.pad_covers``). A link that carries a neighbour's end to the pad centre ends at the centre and stays.
- ``fully_covered``: a segment whose copper (centreline buffered by half its width, round ends) less the union of the
  other segments of the net on that layer leaves at most ``max_exposed_mm2`` (shapely). Two pieces that cover each other
  are both listed (exact duplicates are issue 304's merge). ``ends_joined`` (0 to 2) counts the piece's ends that meet
  another segment of the net: 2 is a link such as a short 45-degree chamfer piece, which KiCad may still need.
- ``parallel_overlap``: two segments of the net on the layer, parallel within ``parallel_tol_deg``, whose copper
  overlaps (centreline spacing below half the summed widths) along more than ``min_overlap_mm``; a pair where one piece is
  already ``fully_covered`` is not listed again.

- ``t_end`` (issue 491, port of abzweig.py): a free end of a segment (no other segment end of the net and layer within
  0.002 mm, no via disc of the net holding it) that lies on the body of another segment of the net and layer: the
  perpendicular distance is under half that segment's width and the foot lies strictly inside it. No other segment end of the net and layer is
  there; KiCad still joins it through the copper (kicad-cli 10.0.9 measured, on simple_led with a 0.25 mm VCC body (141, 86.23) -> (144, 86.23) and a 0.25 mm stub at
  x 143 whose end lay `off` mm from the body's centreline: joined at off 0.10 and 0.24 (no unconnected item, no
  track_dangling on the stub), not joined at off 0.26 and 0.30; the test here is inside half the hit piece's width), so this is a tidiness finding, not a missing connection.
  The finding carries the piece's length, the cross distance, the distance to the nearer end of the hit piece and the
  own-net pad ("REF.n") that covers the end, or "" (the pad's label only, not the offset from its centre). The via rule
  is any own-net via disc, whatever its layer span. A zero-length piece is listed once.
- ``short_at_node``: a segment shorter than ``SHORT_AT_NODE_MM`` (0.6 mm) with an end at a node of three or more
  segment ends of the net and layer (ends within 0.002 mm), one finding per such end.

P9: a net with an arc (not read here), an unreadable item or a pad whose outline at a free end or T-end is not proven makes the
result incomplete, never none_found.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from boardproof import copper_edge, output_detail, raw_geometry, write_layer
from boardproof.track_jogs import _error, _fmt, _key, _pt, _valid_number
from boardproof.track_width_changes import TOUCH_MM, _dist_to_segment

# coordinator proposal, 2026-12-03, pending owner confirmation
DEFAULT_MAX_EXPOSED_MM2 = 0.003  # the peer report's figure for "fully covered" (issue 301)
DEFAULT_MIN_OVERLAP_MM = 1.0
DEFAULT_PARALLEL_TOL_DEG = 1.0
_AREA_DOUBT_MM2 = 1e-9  # an estimate, not a proof: far above the float noise seen between the two unions (6e-14)
SHORT_AT_NODE_MM = 0.6  # abzweig.py's figure (issue 491, ported with the owner's go-ahead of 2026-12-16)
DEFAULTS = ("max_exposed_mm2 0.003, min_overlap_mm 1.0, parallel_tol_deg 1.0: coordinator proposal, 2026-12-03, "
            "pending owner confirmation")

NOT_CHECKED = [
    "Only segments cover: zone fill, pads and vias are not counted as covering copper, so a piece under a pour is not listed.",
    "A net with an arc is not checked (incomplete).",
    "A listed piece is a candidate, not a proven removal. A fully_covered piece with ends_joined above 0 is a link: KiCad "
    "joins tracks by their end points, so it must not be removed without a pcb_run_drc and a verify_board PASS after the "
    "removal; only that PASS counts.",
    "t_end: KiCad still joins such an end through the copper; it is not a missing connection, and removing the piece or "
    "its neighbour on this report alone can open the net. The pad is named by REF.n only, without its offset from the pad "
    "centre; a via holds an end by any own-net via disc, without a check of its layer span.",
    "Half stitches (a T between two pads) and hooks at pad entries are not detected; see find_track_jogs and find_track_detours.",
    "Not a verdict on the board and not verify_board.",
]


def _shape(a: tuple, b: tuple, width: float) -> Any:
    from shapely.geometry import LineString, Point

    line = Point(a) if _key(a) == _key(b) else LineString([a, b])
    return line.buffer(width / 2, quad_segs=32)


def _angle(a: tuple, b: tuple) -> float:
    return math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])) % 180


def _parallel(i: tuple, j: tuple, tol: float) -> tuple[float, float] | None:
    """(overlap length along i, centreline spacing) when i and j are parallel and their copper overlaps, else None."""
    (_l, a, b, wa), (_m, c, d, wc) = i, j
    length = math.dist(a, b)
    if length == 0 or math.dist(c, d) == 0:
        return None
    diff = abs(_angle(a, b) - _angle(c, d))
    if min(diff, 180 - diff) > tol:
        return None
    ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
    t = sorted(((p[0] - a[0]) * ux + (p[1] - a[1]) * uy) for p in (c, d))
    overlap = min(length, t[1]) - max(0.0, t[0])
    spacing = max(abs((p[0] - a[0]) * uy - (p[1] - a[1]) * ux) for p in (c, d))
    if overlap <= 0 or spacing >= (wa + wc) / 2:
        return None
    return overlap, spacing


def find_redundant_copper(
    pcb_path: str | Path,
    nets: list[str] | None = None,
    max_exposed_mm2: float = DEFAULT_MAX_EXPOSED_MM2,
    min_overlap_mm: float = DEFAULT_MIN_OVERLAP_MM,
    parallel_tol_deg: float = DEFAULT_PARALLEL_TOL_DEG,
    detail: bool = False,
    *,
    board_root: Any = None,
) -> dict:
    """``board_root``: the raw tree of ``pcb_path`` when the caller has read it; it is only read."""
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if not _valid_number(max_exposed_mm2, 0.0, 100.0, low_open=False):
        return _error("max_exposed_mm2 must be a finite number from 0 to 100")
    if not _valid_number(min_overlap_mm, 0.0, 1000.0, low_open=False):
        return _error("min_overlap_mm must be a finite number from 0 to 1000")
    if not _valid_number(parallel_tol_deg, 0.0, 45.0, low_open=False):
        return _error("parallel_tol_deg must be a finite number from 0 to 45")
    if nets is not None and (not isinstance(nets, list) or not nets or not all(isinstance(n, str) for n in nets)):
        return _error("nets must be a non-empty list of net names, or omitted for every net")
    try:
        root = write_layer.load(src) if board_root is None else board_root
        table = raw_geometry.net_table(root)
        board_copper = raw_geometry.board_copper_layers(root)
        footprints = raw_geometry.read_footprints(root)
        pads: list[tuple[str, str, Any]] = []  # (net, "REF.number", pad)
        fp_nodes = [n for n in root.children if not n.is_atom and n.name == "footprint"]
        for fp, node in zip(footprints, fp_nodes, strict=True):
            pad_nodes = [c for c in node.children if not c.is_atom and c.name == "pad"]
            for pad, pnode in zip(fp.pads, pad_nodes, strict=True):
                net = raw_geometry.net_name(pnode, table)
                if net and pad.number:
                    pads.append((net, f"{fp.reference or '?'}.{pad.number}", pad))
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    if not board_copper:
        return _error("the board has no (layers ...) table, so its copper layers are unknown")
    copper = {name for name, _user in board_copper}

    unreadable: list[str] = []
    tracks: dict[str, list[tuple[str, tuple, tuple, float]]] = {}  # net -> (layer, start, end, width)
    arc_nets: set[str] = set()
    netless = 0  # tracks and arcs on no net: no net to report them under, so they are counted (issue 836)
    vias: dict[str, list[tuple[tuple[float, float], float, set[str]]]] = {}  # at, radius, layers where its ring may be gone
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc", "via"):
            continue
        uid = raw_geometry.direct_uuid(node) or "no uuid"
        try:
            net = raw_geometry.net_name(node, table)
            if node.name == "via":
                size = node.find("size")
                if size is None or not size.values:
                    raise raw_geometry.RawGeometryError("no (size d)")
                gone = raw_geometry.unsure_rings(node, [name for name, _user in board_copper])
                vias.setdefault(net, []).append((_pt(node, "at"), raw_geometry.num(size.values[0], "size") / 2, gone))
                continue
            netless += not net and nets is None
            if node.name == "arc":
                arc_nets.add(net)
                continue
            layer_node = node.find("layer")
            layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
            if layer not in copper:
                raise raw_geometry.RawGeometryError(f"layer {layer!r} is not a copper layer of the board")
            width = node.find("width")
            if width is None or not width.values:
                raise raw_geometry.RawGeometryError("no (width w)")
            tracks.setdefault(net, []).append((layer, _pt(node, "start"), _pt(node, "end"),
                                               raw_geometry.num(width.values[0], "width")))
        except raw_geometry.RawGeometryError as exc:
            unreadable.append(f"{node.name} {uid}: {exc}")

    declared = set(table.values()) | set(tracks) | {p[0] for p in pads}
    unknown = sorted(set(nets or []) - declared)
    from shapely import STRtree
    from shapely.ops import unary_union

    contacts = copper_edge.DrawingContacts(root)
    held: list[dict] = []  # would be a finding, but a drawing touches it, or that is not decided
    gaps: list[str] = []
    findings: list[dict] = []
    checked = 0
    for net in sorted(set(tracks) | arc_nets):
        if not net or (nets is not None and net not in nets):
            continue
        if net in arc_nets:
            gaps.append(f"{net}: the net has an arc, which this report does not read")
            continue
        items = tracks[net]
        my_pads = [(label, pad) for pnet, label, pad in pads if pnet == net]
        checked += len(items)
        net_found: list[dict] = []

        def add(kind: str, layer: str, a: tuple, b: tuple, detail: str, extra: dict, net: str = net,
                out: list = net_found, items: list = items, pieces: tuple = ()) -> None:
            line = f"{net}\t{layer}\t{kind}\t{_fmt(a)} -> {_fmt(b)}\t{detail}"
            row = {"kind": kind, "net": net, "layer": layer, "start": [round(a[0], 4), round(a[1], 4)],
                   "end": [round(b[0], 4), round(b[1], 4)], **extra, "line": line}
            # every piece the finding is about, and every piece that lies where it does
            about = [it for it in items if it[0] == layer and {it[1], it[2]} in ({a, b}, *pieces)]
            why = [w for it in about if (w := contacts.line(layer, [it[1], it[2]], it[3] / 2))]
            if why:
                held.append(row | {"reason": min(why, key=lambda w: w.startswith("not decided"))})
            else:
                out.append(row)

        def joined(i: int, q: tuple, items: list = items) -> bool:
            layer = items[i][0]
            return any(j != i and o_layer == layer and (_key(q) in (_key(c), _key(d)) or _dist_to_segment(q, c, d) < TOUCH_MM)
                       for j, (o_layer, c, d, _ow) in enumerate(items))

        gap = ""
        for i, (layer, a, b, _w) in enumerate(items):
            for q in (a, b):
                rings = [gone for at, r, gone in vias.get(net, []) if math.dist(q, at) <= r]
                if rings and all(layer in gone for gone in rings) and not joined(i, q):
                    gap = gap or f"{net}: a track on {layer} ends at {_fmt(q)} on a via whose ring there is or may be drilled away"
        for i, (layer, a, b, _w) in enumerate(items):
            for q, p in ((a, b), (b, a)):
                if joined(i, q) or any(math.dist(q, at) <= r for at, r, _gone in vias.get(net, [])):
                    continue
                for label, pad in my_pads:
                    here = raw_geometry.pad_covers(pad, layer, q)
                    if here is None:
                        gap = gap or f"{net}: pad {label} at a free track end on {layer} has a copper outline that is not proven"
                        continue
                    if here and math.dist(q, pad.at_mm) > TOUCH_MM and raw_geometry.pad_covers(pad, layer, p):
                        add("dead_end_in_pad", layer, a, b, f"free end {_fmt(q)} in pad {label}",
                            {"pad": label, "free_end": [round(q[0], 4), round(q[1], 4)]})
        for i, (layer, a, b, _w) in enumerate(items):
            length = math.dist(a, b)
            for q in dict.fromkeys((a, b)):
                ends = [j for j, (o_layer, c, d, _ow) in enumerate(items)
                        if j != i and o_layer == layer and (math.dist(q, c) < TOUCH_MM or math.dist(q, d) < TOUCH_MM)]
                if len(ends) >= 2 and length < SHORT_AT_NODE_MM:
                    add("short_at_node", layer, a, b, f"node {_fmt(q)} with {len(ends) + 1} ends\tlength {length:.4f} mm",
                        {"node": [round(q[0], 4), round(q[1], 4)], "node_ends": len(ends) + 1, "length_mm": round(length, 4)})
                if ends or any(math.dist(q, at) <= r for at, r, _gone in vias.get(net, [])):
                    continue
                hits = []  # (cross distance, hit piece start, end, width, distance to its nearer end)
                for j, (o_layer, c, d, ow) in enumerate(items):
                    run = math.dist(c, d)
                    if j == i or o_layer != layer or run == 0:
                        continue
                    t = ((q[0] - c[0]) * (d[0] - c[0]) + (q[1] - c[1]) * (d[1] - c[1])) / run**2
                    cross = abs((q[0] - c[0]) * (d[1] - c[1]) - (q[1] - c[1]) * (d[0] - c[0])) / run
                    if cross < ow / 2 and 0 < t < 1:
                        hits.append((cross, c, d, ow, min(t, 1 - t) * run))
                if hits:
                    cross, c, d, _ow, rim = min(hits)
                    pad = ""
                    for label, p in my_pads:
                        here = raw_geometry.pad_covers(p, layer, q)
                        if here is None:
                            gap = gap or f"{net}: pad {label} at a T-end on {layer} has a copper outline that is not proven"
                        elif here and not pad:
                            pad = label
                    add("t_end", layer, a, b, f"end {_fmt(q)} on {_fmt(c)} -> {_fmt(d)}\tcross {cross:.4f} mm\t"
                        f"{rim:.4f} mm from its end\tpiece {length:.4f} mm\tpad {pad or '-'}",
                        {"t_end": [round(q[0], 4), round(q[1], 4)], "cross_mm": round(cross, 4), "to_hit_end_mm": round(rim, 4),
                         "piece_mm": round(length, 4), "pad": pad})
        covered: set[int] = set()
        for layer in sorted({it[0] for it in items}):
            idx = [k for k, it in enumerate(items) if it[0] == layer]
            shapes = {k: _shape(items[k][1], items[k][2], items[k][3]) for k in idx}
            # a shape whose box does not meet this one covers none of it, so it is left out of the union (issue 877)
            tree = STRtree([shapes[k] for k in idx])
            for k in idx:
                others = unary_union([shapes[idx[n]] for n in sorted(tree.query(shapes[k]).tolist()) if idx[n] != k])
                exposed = shapes[k].difference(others).area
                # the two unions can differ in the last bits: where that could show, take the union of all (issue 877)
                if abs(exposed - max_exposed_mm2) <= _AREA_DOUBT_MM2 or abs(exposed * 1e4 % 1 - 0.5) <= _AREA_DOUBT_MM2 * 1e4:
                    exposed = shapes[k].difference(unary_union([shapes[m] for m in idx if m != k])).area
                if exposed <= max_exposed_mm2:
                    covered.add(k)
                    _l, a, b, _w = items[k]
                    ends = joined(k, a) + joined(k, b)
                    add("fully_covered", layer, a, b, f"exposed {exposed:.4f} mm2\tends joined {ends}",
                        {"exposed_mm2": round(exposed, 4), "ends_joined": ends})
            for n, k in enumerate(idx):
                for m in idx[n + 1:]:
                    if k in covered or m in covered:
                        continue
                    hit = _parallel(items[k], items[m], parallel_tol_deg)
                    if hit and hit[0] > min_overlap_mm:
                        (_l, a, b, _w), (_l2, c, d, _w2) = items[k], items[m]
                        add("parallel_overlap", layer, a, b,
                            f"with {_fmt(c)} -> {_fmt(d)}\toverlap {hit[0]:.4f} mm\tspacing {hit[1]:.4f} mm",
                            {"other": [[round(c[0], 4), round(c[1], 4)], [round(d[0], 4), round(d[1], 4)]],
                             "overlap_mm": round(hit[0], 4), "spacing_mm": round(hit[1], 4)}, pieces=({c, d},))
        if gap:
            gaps.append(gap)
        findings += net_found
    findings.sort(key=lambda f: f["line"])

    reasons: list[str] = []
    if unreadable:
        reasons.append(f"{len(unreadable)} track or via item(s) could not be read (see unreadable)")
    if unknown:
        reasons.append(f"net(s) not on the board: {unknown}")
    reasons += [f"net not fully checked: {g}" for g in gaps]
    held.sort(key=lambda f: f["line"])
    if undecided := [f for f in held if f["reason"].startswith("not decided")]:
        reasons.append(f"{len(undecided)} candidate(s) are not decided (see drawing_held): {undecided[0]['reason']}")
    if findings:
        status = "findings"
    elif reasons:
        status = "incomplete"
    else:
        status = "none_found" if checked else "nothing_checked"
    by_kind = {k: sum(f["kind"] == k for f in findings) for k in ("dead_end_in_pad", "fully_covered", "parallel_overlap", "t_end", "short_at_node")}
    result: dict[str, Any] = {
        "status": status,
        **output_detail.capped("findings", findings, detail, "kind"),
        "unreadable": unreadable,
        **({"drawing_held": held} if held else {}),
        "incomplete_reasons": reasons,
        "unknown_nets": unknown,
        "parameters": {"max_exposed_mm2": max_exposed_mm2, "min_overlap_mm": min_overlap_mm,
                       "parallel_tol_deg": parallel_tol_deg, "short_at_node_mm": SHORT_AT_NODE_MM, "defaults": DEFAULTS},
        "summary": {"pieces_checked": checked, **by_kind, "nets_not_checked": len(gaps),
                    "coverage_complete": not reasons and bool(checked) and not netless},
        "not_checked": NOT_CHECKED,
        "note": "Read-only; coordinates in mm from raw tokens. Candidates, not proven removals. Not verify_board.",
    }
    if netless:
        result["tracks_without_net_not_checked"] = netless
    if status == "findings" and reasons:
        result["status_note"] = "findings are listed; the coverage is incomplete (see incomplete_reasons)"
    return result
