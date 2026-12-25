"""Detours: routed pad-to-pad connections whose copper path is much longer than the straight line (GitHub issue 308).

Read-only. Every figure comes from the raw ``(segment)``, ``(arc)``, ``(via)``, ``(zone)`` and pad tokens (``raw_geometry``
for pads, nets and zones; ``critical_nets._arc_length`` for arcs), never from a ``kicad_tools`` convenience property.
Coordinates are the stored page frame in mm.

Per net and copper layer, the track ends form a graph: segments and arcs are edges with their centreline length; an end
joins another end at the same point, a via of the net whose disc holds it (the via links every layer) and a pad of the net
whose copper on that layer covers it (``raw_geometry.pad_covers``). A connection is a shortest track path from one pad to
another pad of the net that passes through no third pad. Its path is compared with the straight distance between the two
pad centres; it is listed when ``ratio > max_ratio`` and ``excess > min_excess_mm``.

P9: a net that cannot be fully traced is not measured and makes the result incomplete, never clean: a zone of the net
(copper the tracks do not show), a track end on another track's interior (a T junction this reader does not split), a pad
whose copper outline is not proven at a track end, or an unreadable item anywhere.
"""

from __future__ import annotations

import heapq
import math
from pathlib import Path
from typing import Any

from boardproof import output_detail, raw_geometry, write_layer
from boardproof.critical_nets import _arc_length
from boardproof.track_jogs import _error, _key, _pt, _valid_number
from boardproof.track_width_changes import TOUCH_MM, _dist_to_segment

# coordinator proposal, 2026-12-03, pending owner confirmation
DEFAULT_MAX_RATIO = 1.5
DEFAULT_MIN_EXCESS_MM = 2.0

NOT_CHECKED = [
    "Only track copper is a path: a net with a zone is not measured (incomplete), and pads or vias are not crossed as copper "
    "beyond joining the track ends they hold.",
    "A via links every copper layer of the board (blind and buried via spans are not read), but for a ring that a backdrill, "
    "counterbore or countersink takes or may take: a net with a track end there is not measured (incomplete).",
    "A connection runs from pad centre to pad centre in a straight line; pad size does not count.",
    "Track inside a pad's or via's copper is joined at zero length: a stub that ends inside a via disc or pad is not "
    "counted, so the path can be shorter than the raw centreline sum.",
    "A pad of a measured net that no track reaches is in no connection and not in the report.",
    "Not a verdict on the board and not verify_board.",
]


def _on_arc(q: tuple[float, float], s: tuple, m: tuple, e: tuple) -> bool:
    """True when ``q`` lies within TOUCH_MM of the arc's interior (not its ends)."""
    if min(math.dist(q, s), math.dist(q, e)) < TOUCH_MM:
        return False
    ax, ay = s
    bx, by, cx, cy = m[0] - ax, m[1] - ay, e[0] - ax, e[1] - ay
    d = 2 * (bx * cy - by * cx)
    ux = (cy * (bx * bx + by * by) - by * (cx * cx + cy * cy)) / d
    uy = (bx * (cx * cx + cy * cy) - cx * (bx * bx + by * by)) / d
    if abs(math.dist(q, (ax + ux, ay + uy)) - math.hypot(ux, uy)) >= TOUCH_MM:
        return False
    # on the circle: q is inside when, turning from s the way m lies, q comes before e
    def turn(p: tuple) -> float:
        return math.atan2(p[1] - ay - uy, p[0] - ax - ux)

    a_s, two_pi = turn(s), 2 * math.pi
    ccw = (turn(m) - a_s) % two_pi < (turn(e) - a_s) % two_pi
    sign = 1 if ccw else -1
    return (sign * (turn(q) - a_s)) % two_pi < (sign * (turn(e) - a_s)) % two_pi



def _dijkstra(adj: dict, source: Any, stop: set) -> dict:
    best = {source: 0.0}
    pieces = {source: 0}
    heap = [(0.0, 0, source)]
    n = 0
    while heap:
        d, _, node = heapq.heappop(heap)
        if d > best[node] or (node in stop and node != source):
            continue
        for other, length, piece in adj.get(node, ()):
            nd = d + length
            if nd < best.get(other, math.inf):
                best[other] = nd
                pieces[other] = pieces[node] + piece
                n += 1
                heapq.heappush(heap, (nd, n, other))
    return {k: (v, pieces[k]) for k, v in best.items()}


def find_track_detours(
    pcb_path: str | Path,
    nets: list[str] | None = None,
    max_ratio: float = DEFAULT_MAX_RATIO,
    min_excess_mm: float = DEFAULT_MIN_EXCESS_MM,
    detail: bool = False,
) -> dict:
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if not _valid_number(max_ratio, 1.0, 1000.0, low_open=False):
        return _error("max_ratio must be a finite number from 1 to 1000")
    if not _valid_number(min_excess_mm, 0.0, 1000.0, low_open=False):
        return _error("min_excess_mm must be a finite number from 0 to 1000")
    if nets is not None and (not isinstance(nets, list) or not nets or not all(isinstance(n, str) for n in nets)):
        return _error("nets must be a non-empty list of net names, or omitted for every net")
    try:
        root = write_layer.load(src)
        table = raw_geometry.net_table(root)
        board_copper = raw_geometry.board_copper_layers(root)
        footprints = raw_geometry.read_footprints(root)
        zones = raw_geometry.read_zones(root)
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
    tracks: dict[str, list[tuple[str, tuple, tuple, float, tuple | None]]] = {}  # net -> (layer, start, end, length, arc mid)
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
            layer_node = node.find("layer")
            layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
            if layer not in copper:
                raise raw_geometry.RawGeometryError(f"layer {layer!r} is not a copper layer of the board")
            start, end = _pt(node, "start"), _pt(node, "end")
            mid = _pt(node, "mid") if node.name == "arc" else None
            length = _arc_length(start, mid, end) if mid else math.dist(start, end)
            tracks.setdefault(net, []).append((layer, start, end, length, mid))
        except raw_geometry.RawGeometryError as exc:
            unreadable.append(f"{node.name} {uid}: {exc}")

    declared = set(table.values()) | set(tracks) | {p[0] for p in pads}
    unknown = sorted(set(nets or []) - declared)
    zone_nets = {z.net for z in zones if not z.keepout and z.net}
    net_gaps: list[str] = []
    detours: list[dict] = []
    measured = 0
    for net in sorted(set(tracks) | zone_nets):  # a net carried by a zone alone is a gap too
        if not net or (nets is not None and net not in nets):
            continue
        items = tracks.get(net, [])
        if net in zone_nets:
            net_gaps.append(f"{net}: a zone of the net carries copper the tracks do not show")
            continue
        my_pads = [(label, pad) for pnet, label, pad in pads if pnet == net]
        adj: dict[Any, list] = {}

        def link(a: Any, b: Any, length: float = 0.0, piece: int = 0, adj: dict = adj) -> None:
            adj.setdefault(a, []).append((b, length, piece))
            adj.setdefault(b, []).append((a, length, piece))

        gap = ""
        for i, (layer, start, end, length, _arc) in enumerate(items):
            link(("e", layer, _key(start)), ("e", layer, _key(end)), length, 1)
            for q in (start, end):
                end_node = ("e", layer, _key(q))
                for k, (at, radius, gone) in enumerate(vias.get(net, [])):
                    if math.dist(q, at) <= radius and layer in gone:
                        gap = gap or f"{net}: a track on {layer} ends at a via whose ring there is or may be drilled away, at ({at[0]:.4f}, {at[1]:.4f})"
                    elif math.dist(q, at) <= radius:
                        link(end_node, ("v", k))
                for label, pad in my_pads:
                    covered = raw_geometry.pad_covers(pad, layer, q)
                    if covered is None:
                        gap = gap or f"{net}: pad {label} at a track end on {layer} has a copper outline that is not proven"
                    elif covered:
                        link(end_node, ("p", label))
                if not gap and any(
                    o_layer == layer and not o_mid and j != i and _key(q) not in (_key(a), _key(b))
                    and _dist_to_segment(q, a, b) < TOUCH_MM
                    for j, (o_layer, a, b, _len, o_mid) in enumerate(items)
                ):
                    gap = f"{net}: a track end on {layer} at ({q[0]:.4f}, {q[1]:.4f}) lies on another track's interior"
                if not gap and any(
                    o_layer == layer and o_mid and j != i and _on_arc(q, a, o_mid, b)
                    for j, (o_layer, a, b, _len, o_mid) in enumerate(items)
                ):
                    gap = f"{net}: a track end on {layer} at ({q[0]:.4f}, {q[1]:.4f}) lies on an arc's interior"
        if gap:
            net_gaps.append(gap)
            continue
        terminals = {("p", label) for label, _pad in my_pads}
        where = dict(my_pads)
        for label, pad in sorted(my_pads, key=lambda lp: lp[0]):
            best = _dijkstra(adj, ("p", label), terminals)
            for node, (path, count) in sorted(best.items(), key=lambda kv: str(kv[0])):
                if node[0] != "p" or node[1] <= label:
                    continue
                other = node[1]
                straight = math.dist(pad.at_mm, where[other].at_mm)
                measured += 1
                if straight <= 0:
                    continue
                ratio, excess = path / straight, path - straight
                if ratio > max_ratio and excess > min_excess_mm:
                    line = (f"{net}\t{label} - {other}\tpath {path:.4f} mm\tstraight {straight:.4f} mm"
                            f"\tpieces {count}\tratio {ratio:.3f}\texcess {excess:.4f} mm")
                    detours.append({"net": net, "pads": [label, other], "path_mm": round(path, 4), "pieces": count,
                                    "straight_mm": round(straight, 4), "ratio": round(ratio, 3),
                                    "excess_mm": round(excess, 4), "line": line})
    detours.sort(key=lambda d: d["line"])

    reasons: list[str] = []
    if unreadable:
        reasons.append(f"{len(unreadable)} track or via item(s) could not be read (see unreadable)")
    if unknown:
        reasons.append(f"net(s) not on the board: {unknown}")
    reasons += [f"net not measured: {g}" for g in net_gaps]
    if detours:
        status = "findings"
    elif reasons:
        status = "incomplete"
    else:
        status = "none_found" if measured else "nothing_checked"
    result: dict[str, Any] = {
        "status": status,
        **output_detail.capped("detours", detours, detail, None),
        "unreadable": unreadable,
        "incomplete_reasons": reasons,
        "unknown_nets": unknown,
        "parameters": {"max_ratio": max_ratio, "min_excess_mm": min_excess_mm,
                       "defaults": "max_ratio 1.5, min_excess_mm 2.0: coordinator proposal, 2026-12-03, pending owner confirmation"},
        "summary": {"connections_measured": measured, "detours": len(detours), "nets_not_measured": len(net_gaps),
                    "coverage_complete": not reasons and bool(measured)},
        "not_checked": NOT_CHECKED,
        "note": "Read-only; lengths in mm from raw tokens. Not a verdict on the board and not verify_board.",
    }
    if status == "findings" and reasons:
        result["status_note"] = "detours are listed; the coverage is incomplete (see incomplete_reasons)"
    return result
