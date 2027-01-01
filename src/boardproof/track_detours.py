"""Detours: routed pad-to-pad connections whose copper path is much longer than the straight line (GitHub issue 308).

Read-only. Every figure comes from the raw ``(segment)``, ``(arc)``, ``(via)``, ``(zone)`` and pad tokens (``raw_geometry``
for pads, nets and zones; ``critical_nets._arc_length`` for arcs), never from a ``kicad_tools`` convenience property.
Coordinates are the stored page frame in mm.

Per net and copper layer, the track ends form a graph: segments and arcs are edges with their centreline length; an end
joins another end at the same point, a via of the net whose disc holds it (the via links every layer) and a pad of the net
whose copper on that layer covers it (``raw_geometry.pad_covers``). A track is split where a track end lies on its
centreline (a T junction), and where the disc of a via or the copper of a pad of the net holds a point of it but neither of
its ends (joined at the point of the centreline nearest the centre, at zero length). A connection is a shortest track path
from one pad to another pad of the net that passes through no third pad. Its path is compared with the straight distance
between the two pad centres; it is listed when ``ratio > max_ratio`` and ``excess > min_excess_mm``.

Where copper of the net overlaps (track, via or pad) a way through that place is compared (straight between the two
centrelines, to the centre of a pad or via): a connection that would be listed and whose figure it shortens by more than
``CONTACT_TOL_MM``, or whose listing it would take away, and a connection that only such a place makes, is not measured;
the other connections of the net are. Only track ends, points along arcs, crossings, vias and points near a pad are compared, so
where tracks overlap elsewhere (the arms of a sharp bend) a figure can be over the copper way by more.

P9: a net that cannot be fully traced is not measured and makes the result incomplete, never clean: a zone of the net that
reaches its copper, a pad whose copper outline or a via
whose ring is not proven at a track, a track without a width, or an unreadable item anywhere.
"""

from __future__ import annotations

import heapq
import math
from pathlib import Path
from typing import Any

from boardproof import output_detail, placement_quality, raw_geometry, write_layer
from boardproof.copper_shorts import _pad_gap
from boardproof.critical_nets import _arc_length
from boardproof.track_jogs import _error, _key, _pt, _valid_number
from boardproof.track_width_changes import TOUCH_MM

# coordinator proposal, 2026-12-03, pending owner confirmation
DEFAULT_MAX_RATIO = 1.5
DEFAULT_MIN_EXCESS_MM = 2.0

NOT_CHECKED = [
    "Only track copper is a path: a net is not measured (incomplete) when a zone of it, by its outline or stored fill, reaches "
    "the box round any of its tracks, vias or pads; pads and vias are not crossed as copper beyond joining the tracks they hold.",
    "A detour whose figure a way through touching copper of the net would shorten by more than 0.5 mm, or would take off the "
    "list, is not measured. Touching copper is looked for only at track ends, points along arcs, crossings, vias and points "
    "along a track near a pad: where tracks overlap elsewhere (the two arms of a sharp bend), a listed figure can be "
    "over the copper way by more.",
    "A via links every copper layer of the board (blind and buried via spans are not read), but for a ring that a backdrill, "
    "counterbore or countersink takes or may take: a net with a track end there is not measured (incomplete).",
    "A connection runs from pad centre to pad centre in a straight line; pad size does not count.",
    "Track inside a pad's or via's copper is joined at zero length: a stub that ends inside a via disc or pad is not "
    "counted, so the path can be shorter than the raw centreline sum.",
    "A pad of a measured net that no track reaches is in no connection and not in the report.",
    "Not a verdict on the board and not verify_board.",
]


_ZONE = "a zone of the net reaches its copper, so a path through the zone may be shorter"
_PAD = "a pad at a track has a copper outline that is not proven"
_VIA = "a track meets a via whose ring is or may be drilled away"
_TOUCH = "copper of the net touches off its centreline where no joint states it, so a path through it may be shorter"
_WIDTH = "a track of the net has no readable width"
CONTACT_TOL_MM = 0.5  # the most a way through a compared place may shorten a listed figure; see NOT_CHECKED for the places
_NO_GAIN_MM = 0.01
_ZONE_MARGIN_MM = 0.5  # over the outline and stored fill, for a fill that an older file widens


def _nearest(q: tuple[float, float], a: tuple, mid: tuple | None, b: tuple) -> tuple[float, float]:
    """``(distance, fraction of the length from a)`` of the point of the segment or arc a-mid-b that is nearest ``q``."""
    ax, ay = a
    if mid is None:
        vx, vy = b[0] - ax, b[1] - ay
        n2 = vx * vx + vy * vy
        t = 0.0 if n2 == 0 else max(0.0, min(1.0, ((q[0] - ax) * vx + (q[1] - ay) * vy) / n2))
        return math.dist(q, (ax + t * vx, ay + t * vy)), t
    bx, by, cx, cy = mid[0] - ax, mid[1] - ay, b[0] - ax, b[1] - ay
    d = 2 * (bx * cy - by * cx)
    if abs(d) < 1e-12:  # three points in a line: _arc_length takes the chord too
        return _nearest(q, a, None, b)
    ux = ax + (cy * (bx * bx + by * by) - by * (cx * cx + cy * cy)) / d
    uy = ay + (bx * (cx * cx + cy * cy) - cx * (bx * bx + by * by)) / d

    def turn(p: tuple) -> float:
        return math.atan2(p[1] - uy, p[0] - ux)

    a_s, two_pi = turn(a), 2 * math.pi
    ccw = (turn(mid) - a_s) % two_pi < (turn(b) - a_s) % two_pi
    sign = 1 if ccw else -1
    sweep, at = (sign * (turn(b) - a_s)) % two_pi, (sign * (turn(q) - a_s)) % two_pi
    if at <= sweep:
        return abs(math.dist(q, (ux, uy)) - math.dist(a, (ux, uy))), at / sweep if sweep else 0.0
    return min((math.dist(q, a), 0.0), (math.dist(q, b), 1.0))


def _zone_boxes(root: Any, table: dict) -> dict[str, list[tuple[str, tuple[float, float, float, float] | None]]]:
    """net -> (layer, box round one outline or stored fill polygon of a zone on it; None: not bounded). Rule areas are no copper."""
    out: dict = {}
    nodes = [n for n in root.children if not n.is_atom and n.name == "zone"]
    nodes += [z for fp in root.children if not fp.is_atom and fp.name == "footprint"
              for z in fp.children if not z.is_atom and z.name == "zone"]
    for z in nodes:
        if z.find("keepout") is not None:
            continue
        name = raw_geometry.child(z, "net_name")
        net = str(name.values[0]) if name is not None and name.values else raw_geometry.net_name(z, table)
        layers = [str(v) for tag in ("layer", "layers") for c in z.children
                  if not c.is_atom and c.name == tag for v in c.values]
        for poly in [c for c in z.children if not c.is_atom and c.name in ("polygon", "filled_polygon")]:
            pts, own = poly.find("pts"), raw_geometry.child(poly, "layer")
            kids = [] if pts is None else [c for c in pts.children if not c.is_atom]
            box = None  # no points, or an arc, which may bulge past its three points
            if kids and all(c.name == "xy" and len(c.values) >= 2 for c in kids):
                xs = [raw_geometry.num(c.values[0], "zone") for c in kids]
                ys = [raw_geometry.num(c.values[1], "zone") for c in kids]
                box = (min(xs) - _ZONE_MARGIN_MM, min(ys) - _ZONE_MARGIN_MM, max(xs) + _ZONE_MARGIN_MM, max(ys) + _ZONE_MARGIN_MM)
            on = [str(own.values[0])] if poly.name == "filled_polygon" and own is not None and own.values else layers
            out.setdefault(net, []).extend((layer, box) for layer in on or [""])
    return out


def _pad_may_be_on(pad: Any, layer: str) -> bool:
    """False only when the file says the pad has no copper on ``layer``; a pad whose layers are not known may be there."""
    try:
        return layer in pad._on_copper("pad")
    except raw_geometry.RawGeometryError:
        return True


def _zone_reaches(zones: list, copper: set, items: list, vias: list, pads: list) -> bool:
    """Whether a zone's box meets the circle or box of any track, via or pad of the net on the zone's layer."""
    for layer, box in zones:
        if box is None:
            return True
        every = layer not in copper  # "*.Cu", "F&B.Cu" and the like: every layer
        x0, y0, x1, y1 = box

        def meets(lo_x: float, lo_y: float, hi_x: float, hi_y: float, x0: float = x0, y0: float = y0,
                  x1: float = x1, y1: float = y1) -> bool:
            return lo_x <= x1 and x0 <= hi_x and lo_y <= y1 and y0 <= hi_y

        for on, a, b, length, mid, width in items:
            r = (width or 0.0) / 2 + (length if mid else 0.0)  # an arc stays within its length of its ends
            if (every or on == layer) and meets(min(a[0], b[0]) - r, min(a[1], b[1]) - r, max(a[0], b[0]) + r, max(a[1], b[1]) + r):
                return True
        circles = [(at, radius) for at, radius, _gone in vias]
        circles += [(raw_geometry.front_centre(p), raw_geometry.pad_reach(p)) for _label, p in pads
                    if every or _pad_may_be_on(p, layer)]
        if any(meets(c[0] - r, c[1] - r, c[0] + r, c[1] + r) for c, r in circles):
            return True
    return False


def _point_at(a: tuple, mid: tuple | None, b: tuple, frac: float) -> tuple[float, float]:
    """The point of the segment or arc a-mid-b at ``frac`` of its length from a."""
    if mid is not None:
        bx, by, cx, cy = mid[0] - a[0], mid[1] - a[1], b[0] - a[0], b[1] - a[1]
        d = 2 * (bx * cy - by * cx)
        if abs(d) >= 1e-12:
            ux = a[0] + (cy * (bx * bx + by * by) - by * (cx * cx + cy * cy)) / d
            uy = a[1] + (bx * (cx * cx + cy * cy) - cx * (bx * bx + by * by)) / d
            start = math.atan2(a[1] - uy, a[0] - ux)
            two_pi = 2 * math.pi
            to_mid = (math.atan2(mid[1] - uy, mid[0] - ux) - start) % two_pi
            to_end = (math.atan2(b[1] - uy, b[0] - ux) - start) % two_pi
            sweep = to_end if to_mid < to_end else to_end - two_pi
            angle, r = start + sweep * frac, math.dist(a, (ux, uy))
            return ux + r * math.cos(angle), uy + r * math.sin(angle)
    return a[0] + (b[0] - a[0]) * frac, a[1] + (b[1] - a[1]) * frac


def _joined(adj: dict, sources: list, targets: dict, limit: float) -> bool:
    """Whether the graph leads from a source to a target (both: node, extra length) within ``limit``."""
    best: dict = {}
    heap = [(extra, n, node) for n, (node, extra) in enumerate(sources)]
    heapq.heapify(heap)
    seq = len(heap)
    while heap:
        d, _, node = heapq.heappop(heap)
        if d > limit:
            return False
        if node in best:
            continue
        best[node] = d
        if node in targets and d + targets[node] <= limit:
            return True
        for other, length, _track in adj.get(node, ()):
            if other not in best:
                seq += 1
                heapq.heappush(heap, (d + length, seq, other))
    return False


def _outline(a: tuple, mid: tuple | None, b: tuple) -> list[tuple[float, float]]:
    return [a, b] if mid is None else [_point_at(a, mid, b, k / 32) for k in range(33)]


def _crossings(one: list, two: list) -> list[tuple[float, float]]:
    """The points where the two polylines cross."""
    found = []
    for p, q in zip(one, one[1:], strict=False):
        for r, t in zip(two, two[1:], strict=False):
            vx, vy, wx, wy = q[0] - p[0], q[1] - p[1], t[0] - r[0], t[1] - r[1]
            d = vx * wy - vy * wx
            if abs(d) > 1e-12:
                u = ((r[0] - p[0]) * wy - (r[1] - p[1]) * wx) / d
                v = ((r[0] - p[0]) * vy - (r[1] - p[1]) * vx) / d
                if 0 <= u <= 1 and 0 <= v <= 1:
                    found.append((p[0] + u * vx, p[1] + u * vy))
    return found


def _unjoined_contacts(adj: dict, chains: dict, items: list, vias: list, pads: list) -> tuple[list, str]:
    """``(contacts, where an unproven pad outline meets a track)``. A contact is a place where copper of the net overlaps
    where the graph's way between the two points is longer than the straight one, as
    ``(anchors, anchors, straight length between them (to the centre of a pad or via), where)``; anchors are ``(node, track length to it)``."""
    contacts: list = []
    def anchors(i: int, frac: float) -> list[tuple[Any, float]]:
        chain, length = chains[i], items[i][3]
        k = next((n for n in range(1, len(chain)) if frac <= chain[n][0]), len(chain) - 1)
        return [(node, abs(frac - at) * length) for at, node in chain[k - 1:k + 1]]

    def where(layer: str, q: tuple) -> str:
        return f"on {layer} at ({q[0]:.4f}, {q[1]:.4f})"

    shapes = [_outline(a, mid, b) for _layer, a, b, _length, mid, _width in items]
    boxes = [(min(p[0] for p in o), min(p[1] for p in o), max(p[0] for p in o), max(p[1] for p in o)) for o in shapes]
    for i, (layer, a, b, length, mid, width) in enumerate(items):
        for j in range(i + 1, len(items)):
            o_layer, c, d, _o_length, o_mid, o_width = items[j]
            reach = (width + o_width) / 2
            if o_layer != layer or any(boxes[i][k] - reach > boxes[j][k + 2] or boxes[j][k] - reach > boxes[i][k + 2] for k in (0, 1)):
                continue
            places = []
            for q in shapes[i]:
                dist, fj = _nearest(q, c, o_mid, d)
                places.append((_nearest(q, a, mid, b)[1], dist, fj, q))
            for q in shapes[j]:
                dist, fi = _nearest(q, a, mid, b)
                places.append((fi, dist, _nearest(q, c, o_mid, d)[1], q))
            places += [(_nearest(q, a, mid, b)[1], 0.0, _nearest(q, c, o_mid, d)[1], q) for q in _crossings(shapes[i], shapes[j])]
            for fi, dist, fj, q in places:
                if dist < reach - 1e-6 and not _joined(adj, anchors(i, fi), dict(anchors(j, fj)), dist + _NO_GAIN_MM):
                    contacts.append((anchors(i, fi), anchors(j, fj), dist, where(layer, q)))
        for k, (at, radius, gone) in enumerate(vias):
            dist, frac = _nearest(at, a, mid, b)
            if layer not in gone and dist < radius + width / 2 - 1e-6 and not _joined(
                    adj, anchors(i, frac), {("v", k): 0.0}, dist + _NO_GAIN_MM):
                contacts.append((anchors(i, frac), [(("v", k), 0.0)], dist, where(layer, at)))
        for label, pad in pads:
            centre, reach = raw_geometry.front_centre(pad), raw_geometry.pad_reach(pad)
            if _nearest(centre, a, mid, b)[0] > reach + width / 2:
                continue
            steps = max(1, math.ceil(length / max(width / 4, 0.02)))
            for n in range(steps + 1):
                q = _point_at(a, mid, b, n / steps)
                if math.dist(q, centre) > reach + width / 2:
                    continue
                found = _pad_gap(pad, layer, [q, q])
                if found is None:
                    continue
                dist = found[0] if isinstance(found, tuple) else found
                inward = math.dist(q, centre)
                if dist < width / 2 - 1e-6 and not _joined(adj, anchors(i, n / steps), {("p", label): 0.0}, inward + _NO_GAIN_MM):
                    said = f"pad {label} beside a track {where(layer, q)}"
                    if isinstance(found, tuple):
                        return contacts, said
                    contacts.append((anchors(i, n / steps), [(("p", label), 0.0)], inward, said))
    linked = [(k, at, radius) for k, (at, radius, _gone) in enumerate(vias) if ("v", k) in adj]
    for n, (k, at, radius) in enumerate(linked):
        for o, o_at, o_radius in linked[n + 1:]:
            apart = math.dist(at, o_at)
            if apart < radius + o_radius - 1e-6 and not _joined(adj, [(("v", k), 0.0)], {("v", o): 0.0}, apart + _NO_GAIN_MM):
                contacts.append(([(("v", k), 0.0)], [(("v", o), 0.0)], apart, f"at the via at ({at[0]:.4f}, {at[1]:.4f})"))
        for label, pad in pads:
            reach = raw_geometry.pad_reach(pad)
            if math.dist(at, raw_geometry.front_centre(pad)) > reach + radius:
                continue
            for layer in sorted({item[0] for item in items} - vias[k][2]):
                found = _pad_gap(pad, layer, [at, at])
                dist = None if found is None else found[0] if isinstance(found, tuple) else found
                apart = math.dist(at, raw_geometry.front_centre(pad))
                if dist is not None and dist < radius - 1e-6 and not _joined(
                        adj, [(("v", k), 0.0)], {("p", label): 0.0}, apart + _NO_GAIN_MM):
                    contacts.append(([(("v", k), 0.0)], [(("p", label), 0.0)], apart,
                                     f"pad {label} at the via at ({at[0]:.4f}, {at[1]:.4f})"))
    return contacts, ""


def _with_contacts(adj: dict, contacts: list) -> dict:
    """The graph with every contact as a way too: no copper path is shorter than the shortest way in it."""
    out = {node: list(edges) for node, edges in adj.items()}

    def link(a: Any, b: Any, length: float) -> None:
        out.setdefault(a, []).append((b, length, None))
        out.setdefault(b, []).append((a, length, None))

    for n, (one, two, length, _where) in enumerate(contacts):
        for side, anchors in enumerate((one, two)):
            for node, extra in anchors:
                link(("c", n, side), node, extra)
        link(("c", n, 0), ("c", n, 1), length)
    return out


def _dijkstra(adj: dict, source: Any, stop: set) -> dict:
    """node -> (length, number of segments and arcs on the path); edges carry the index of their track or None."""
    best = {source: 0.0}
    pieces = {source: 0}
    last: dict = {source: None}
    heap = [(0.0, 0, source)]
    n = 0
    while heap:
        d, _, node = heapq.heappop(heap)
        if d > best[node] or (node in stop and node != source):
            continue
        for other, length, track in adj.get(node, ()):
            nd = d + length
            if nd < best.get(other, math.inf):
                best[other] = nd
                pieces[other] = pieces[node] + (track is not None and track != last[node])  # a split track counts once
                last[other] = last[node] if track is None else track
                n += 1
                heapq.heappush(heap, (nd, n, other))
    return {k: (v, pieces[k]) for k, v in best.items()}


def find_track_detours(
    pcb_path: str | Path,
    nets: list[str] | None = None,
    max_ratio: float = DEFAULT_MAX_RATIO,
    min_excess_mm: float = DEFAULT_MIN_EXCESS_MM,
    detail: bool = False,
    *,
    board_root: Any = None,
) -> dict:
    """``board_root``: the raw tree of ``pcb_path`` when the caller has read it; it is only read."""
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
        root = write_layer.load(src) if board_root is None else board_root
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
    tracks: dict[str, list[tuple[str, tuple, tuple, float, tuple | None, float | None]]] = {}  # net -> (layer, start, end, length, arc mid, width)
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
            width = raw_geometry.child(node, "width")
            width_mm = raw_geometry.num(width.values[0], "width") if width is not None and width.values else None
            tracks.setdefault(net, []).append((layer, start, end, length, mid, width_mm))
        except raw_geometry.RawGeometryError as exc:
            unreadable.append(f"{node.name} {uid}: {exc}")

    declared = set(table.values()) | set(tracks) | {p[0] for p in pads}
    unknown = sorted(set(nets or []) - declared)
    zone_nets = {z.net for z in zones if not z.keepout and z.net}
    try:
        zone_boxes = _zone_boxes(root, table)
    except raw_geometry.RawGeometryError as exc:
        return _error(f"could not read the board: {exc}")
    zone_nets |= {net for net in zone_boxes if net}  # also a zone that names its net by number alone
    net_gaps: list[tuple[str, str, str]] = []  # net, reason, where
    partial: dict[str, int] = {}  # net -> connections of it without a figure, the others are measured
    detours: list[dict] = []
    measured = 0
    for net in sorted(set(tracks) | zone_nets):  # a net carried by a zone alone is a gap too
        if not net or (nets is not None and net not in nets):
            continue
        items = tracks.get(net, [])
        my_pads = [(label, pad) for pnet, label, pad in pads if pnet == net]
        my_vias = vias.get(net, [])
        boxes = zone_boxes.get(net, [])
        if net in zone_nets and (not items or not boxes or _zone_reaches(boxes, copper, items, my_vias, my_pads)):
            where = "the net has no track" if not items else "a zone of the net carries copper the tracks do not show"
            net_gaps.append((net, _ZONE, where))
            continue
        adj: dict[Any, list] = {}

        def link(a: Any, b: Any, length: float = 0.0, track: int | None = None, adj: dict = adj) -> None:
            adj.setdefault(a, []).append((b, length, track))
            adj.setdefault(b, []).append((a, length, track))

        gap: tuple[str, str] | None = None
        splits: dict[int, list[tuple[float, Any]]] = {}  # track -> (fraction of its length, the node there)
        for i, (layer, start, end, _length, _mid, width) in enumerate(items):
            if width is None:
                gap = gap or (_WIDTH, f"on {layer} at ({start[0]:.4f}, {start[1]:.4f})")
                continue
            for q in (start, end):
                end_node = ("e", layer, _key(q))
                for k, (at, radius, gone) in enumerate(my_vias):
                    if math.dist(q, at) <= radius and layer in gone:
                        gap = gap or (_VIA, f"a track on {layer} ends at the via at ({at[0]:.4f}, {at[1]:.4f})")
                    elif math.dist(q, at) <= radius:
                        link(end_node, ("v", k))
                for label, pad in my_pads:
                    covered = raw_geometry.pad_covers(pad, layer, q)
                    if covered is None:
                        gap = gap or (_PAD, f"pad {label} at a track end on {layer}")
                    elif covered:
                        link(end_node, ("p", label))
                for j, (o_layer, a, b, o_length, o_mid, _o_width) in enumerate(items):
                    if j == i or o_layer != layer or _key(q) in (_key(a), _key(b)):
                        continue
                    dist, frac = _nearest(q, a, o_mid, b)
                    if dist < TOUCH_MM:
                        if frac * o_length < TOUCH_MM:
                            link(end_node, ("e", layer, _key(a)))
                        elif (1 - frac) * o_length < TOUCH_MM:
                            link(end_node, ("e", layer, _key(b)))
                        else:
                            splits.setdefault(j, []).append((frac, end_node))

        # a via or a pad that a track runs into between its ends
        for j, (layer, a, b, _length, mid, _width) in enumerate(items):
            for k, (at, radius, gone) in enumerate(my_vias):
                if math.dist(a, at) <= radius or math.dist(b, at) <= radius:
                    continue
                dist, frac = _nearest(at, a, mid, b)
                if dist <= radius and layer in gone:
                    gap = gap or (_VIA, f"a track on {layer} crosses the via at ({at[0]:.4f}, {at[1]:.4f})")
                elif dist <= radius:
                    node = ("s", j, round(frac, 9))
                    splits.setdefault(j, []).append((frac, node))
                    link(node, ("v", k))
            for label, pad in my_pads:
                _dist, frac = _nearest(raw_geometry.front_centre(pad), a, mid, b)
                point = _point_at(a, mid, b, frac)
                covered = raw_geometry.pad_covers(pad, layer, point)
                if covered is False or raw_geometry.pad_covers(pad, layer, a) or raw_geometry.pad_covers(pad, layer, b):
                    continue
                if covered is None:
                    gap = gap or (_PAD, f"pad {label} beside a track on {layer}")
                else:
                    node = ("s", j, round(frac, 9))
                    splits.setdefault(j, []).append((frac, node))
                    link(node, ("p", label))

        # a via whose centre lies on a pad joins it
        for k, (at, _radius, gone) in enumerate(my_vias):
            for label, pad in my_pads:
                if any(raw_geometry.pad_covers(pad, layer, at) for layer in copper - gone):
                    link(("v", k), ("p", label))

        chains: dict[int, list[tuple[float, Any]]] = {}
        for i, (layer, start, end, length, _mid, _width) in enumerate(items):
            chains[i] = [(0.0, ("e", layer, _key(start))), *sorted(splits.get(i, []), key=lambda s: s[0]),
                         (1.0, ("e", layer, _key(end)))]
            at_frac, node = 0.0, ("e", layer, _key(start))
            for frac, other in sorted(splits.get(i, []), key=lambda s: s[0]):
                link(node, other, (frac - at_frac) * length, i)
                at_frac, node = frac, other
            link(node, ("e", layer, _key(end)), (1 - at_frac) * length, i)
        contacts, unproven = ([], "") if gap else _unjoined_contacts(adj, chains, items, my_vias, my_pads)
        if unproven:
            gap = (_PAD, unproven)
        if gap:
            net_gaps.append((net, *gap))
            continue
        terminals = {("p", label) for label, _pad in my_pads}
        where = dict(my_pads)
        low_adj = _with_contacts(adj, contacts) if contacts else None
        unsure = 0
        for label, pad in sorted(my_pads, key=lambda lp: lp[0]):
            best = _dijkstra(adj, ("p", label), terminals)
            low = _dijkstra(low_adj, ("p", label), terminals) if low_adj else best
            unsure += sum(node[0] == "p" and node[1] > label and node not in best for node in low)  # joined by a contact alone
            for node, (path, count) in sorted(best.items(), key=lambda kv: str(kv[0])):
                if node[0] != "p" or node[1] <= label:
                    continue
                other = node[1]
                straight = math.dist(pad.at_mm, where[other].at_mm)
                ratio, excess = (path / straight, path - straight) if straight > 0 else (0.0, 0.0)
                listed = straight > 0 and ratio > max_ratio and excess > min_excess_mm
                short = low[node][0]  # a contact may make the real path shorter: no figure, and no verdict it could turn
                still = straight > 0 and short / straight > max_ratio and short - straight > min_excess_mm
                if listed and (path - short > CONTACT_TOL_MM or (not still and path - short > _NO_GAIN_MM)):
                    unsure += 1
                    continue
                measured += 1
                if listed:
                    line = (f"{net}\t{label} - {other}\tpath {path:.4f} mm\tstraight {straight:.4f} mm"
                            f"\tpieces {count}\tratio {ratio:.3f}\texcess {excess:.4f} mm")
                    detours.append({"net": net, "pads": [label, other], "path_mm": round(path, 4), "pieces": count,
                                    "straight_mm": round(straight, 4), "ratio": round(ratio, 3),
                                    "excess_mm": round(excess, 4), "line": line})
        if unsure:
            partial[net] = unsure
            net_gaps.append((net, _TOUCH, f"{unsure} connection(s), first contact {contacts[0][3]}"))
    detours.sort(key=lambda d: d["line"])

    reasons: list[str] = []
    if unreadable:
        reasons.append(f"{len(unreadable)} track or via item(s) could not be read (see unreadable)")
    if unknown:
        reasons.append(f"net(s) not on the board: {unknown}")
    reasons += [f"net not measured{' in full' if net in partial else ''}: {net}: {why}: {where}" for net, why, where in net_gaps]
    groups: dict[str, list[str]] = {}
    for net, why, where in net_gaps:
        groups.setdefault(why, []).append(f"{net}: {where}")
    if detours:
        status = "findings"
    elif reasons:
        status = "incomplete"
    else:
        status = "none_found" if measured else "nothing_checked"
    result: dict[str, Any] = {
        "status": status,
        **({"option": placement_quality.MOVE_A_PART} if detours else {}),
        **output_detail.capped("detours", detours, detail, None),
        "unreadable": unreadable,
        "incomplete_reasons": reasons,
        "unknown_nets": unknown,
        "not_measured": [{"reason": why, "net_count": len(lines), "lines": lines} for why, lines in sorted(groups.items())],
        "parameters": {"max_ratio": max_ratio, "min_excess_mm": min_excess_mm,
                       "defaults": "max_ratio 1.5, min_excess_mm 2.0: coordinator proposal, 2026-12-03, pending owner confirmation"},
        "summary": {"connections_measured": measured, "detours": len(detours), "nets_not_measured": len(net_gaps) - len(partial), "nets_measured_in_part": len(partial),
                    "connections_not_measured_of_partly_measured_nets": sum(partial.values()),
                    "coverage_complete": not reasons and bool(measured)},
        "not_checked": NOT_CHECKED,
        "note": "Read-only; lengths in mm from raw tokens. Not a verdict on the board and not verify_board.",
    }
    if status == "findings" and reasons:
        result["status_note"] = "detours are listed; the coverage is incomplete (see incomplete_reasons)"
    return result
