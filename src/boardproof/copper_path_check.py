"""Ground copper path check: how far apart are the ground pads of one IC through copper? (GitHub issue 283)

Read-only and batch: one call looks at every IC with two or more ground pads on one ground net, and at every
decoupling capacitor whose ground pad sits on such a net. DRC reports a pad as connected when any copper joins it,
so a pour split by one track, a thin web or a 50 mm detour passes DRC and ``verify_board`` while two ground pins of an MCU
are far apart electrically. This check measures the copper path (pad edge to pad edge) against the straight pad gap.

Method (the figures are approximate and say so): the stored fill (``filled_polygon``), tracks, arcs, vias and pads
of one ground net are drawn on a grid (``grid_mm``, default 0.1) per copper layer; a via or a through-hole pad links
the layers it spans; a shortest path over the 8-neighbour grid (octile steps, up to about 8 percent too long on a
diagonal) gives the path length. A web narrower than the grid can read as no path. Every number is read from raw
``(at)``, ``(start)``, ``(filled_polygon)`` tokens (``raw_geometry``, never ``kicad_tools`` convenience properties).

Never an "ok" by default (P9): a zone with no stored fill, a grid too fine for the node cap, a pad with no readable copper or a net that cannot be read makes the affected rows ``incomplete`` unless the path found is already fine
(a path over less copper is an upper bound). Nothing is a verdict on layout quality or a replacement for ``verify_board``.
"""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path
from typing import Any

from boardproof import decoupling_check as dc
from boardproof import raw_geometry, write_layer

DEFAULT_GRID_MM = 0.1
MIN_GRID_MM = 0.02
MAX_GRID_MM = 1.0
MAX_NODES = 6_000_000  # grid cells over all layers of one net's bounding box; beyond it the net is incomplete
MAX_DETOUR_RATIO = 3.0
MIN_EXCESS_MM = 5.0
FULL_PAIRS_UP_TO = 12  # more ground pads on one IC: only the pairs with the first pad are measured (pairs_scope says so)
_EPS = 1e-6  # mm; a link must have a nonzero weight in a sparse graph
_MARGIN_MM = 2.0

NOT_CHECKED = [
    "Approximate: a grid path (octile steps, grid_mm), not an exact copper measurement; it can read a little long and a web "
    "narrower than grid_mm as no path. Lower grid_mm to check such a case.",
    "It reads the STORED fill. A fill older than the last board change is not detected here (verify_board's stored_fill note "
    "and its refilled copy are the check for that); a zone with no stored fill makes the affected rows incomplete.",
    "Not a verdict on layout quality, not DRC and not verify_board. The thresholds (max_detour_ratio, min_excess_mm) are defaults "
    "of this tool, not a datasheet or fab rule; the figures path_mm and straight_mm are what to read.",
    "Pads are drawn as the copper that is surely there; a pad with more (an odd chamfer, a curve, a rounded rectangle primitive) or with copper "
    "that is not measured makes a bad path of its net incomplete. Zones inside a footprint and copper graphics (gr_poly on a copper layer) are not drawn.",
    "Ground nets are found by name (or named in ground_nets); an IC is a U<digits> footprint and a capacitor a C<digits> one "
    "unless ics and capacitors name them.",
]


def _error(reason: str, **extra: Any) -> dict:
    return {"status": "error", "reason": reason, **extra}


def node_num(node: Any, name: str, index: int = 0) -> float:
    child = node.find(name)
    if child is None or len(child.values) <= index:
        raise raw_geometry.RawGeometryError(f"({node.name} ...) has no ({name} ...) value {index}")
    return raw_geometry.num(child.values[index], f"({node.name} {name})")


def node_xy(node: Any, name: str) -> tuple[float, float]:
    return node_num(node, name, 0), node_num(node, name, 1)


def node_layer(node: Any) -> str:
    child = node.find("layer")
    return str(child.values[0]) if child is not None and child.values else ""


def arc_points(s: tuple[float, float], m: tuple[float, float], e: tuple[float, float], sag: float | None = None) -> list[tuple[float, float]]:
    """A polyline for a three-point arc; a degenerate (collinear) arc is its chord. Pieces are at most 0.1 mm long, or with
    ``sag`` none is farther than that from the arc."""
    d = 2 * (s[0] * (m[1] - e[1]) + m[0] * (e[1] - s[1]) + e[0] * (s[1] - m[1]))
    if abs(d) < 1e-12:
        return [s, e]
    ux = ((s[0] ** 2 + s[1] ** 2) * (m[1] - e[1]) + (m[0] ** 2 + m[1] ** 2) * (e[1] - s[1]) + (e[0] ** 2 + e[1] ** 2) * (s[1] - m[1])) / d
    uy = ((s[0] ** 2 + s[1] ** 2) * (e[0] - m[0]) + (m[0] ** 2 + m[1] ** 2) * (s[0] - e[0]) + (e[0] ** 2 + e[1] ** 2) * (m[0] - s[0])) / d
    r = math.hypot(s[0] - ux, s[1] - uy)
    a0, am, a1 = (math.atan2(p[1] - uy, p[0] - ux) for p in (s, m, e))
    tau = 2 * math.pi
    if (am - a0) % tau > (a1 - a0) % tau:  # the mid point is not on the counter-clockwise way: go clockwise
        sweep = -((a0 - a1) % tau)
    else:
        sweep = (a1 - a0) % tau
    step = 0.1 / r if sag is None or r <= sag else 2 * math.acos(1 - sag / r)
    n = max(2, int(abs(sweep) / step) + 1)
    return [(ux + r * math.cos(a0 + sweep * i / n), uy + r * math.sin(a0 + sweep * i / n)) for i in range(n + 1)]


def ellipse(centre: tuple[float, float], size: tuple[float, float], angle_deg: float) -> list[tuple[float, float]]:
    return [
        raw_geometry.place(centre, angle_deg, (size[0] / 2 * math.cos(t), size[1] / 2 * math.sin(t)))
        for t in (2 * math.pi * i / 24 for i in range(24))
    ]


def piece_items(piece: raw_geometry.Piece, hold: bool = False) -> list[tuple]:
    """A piece of copper as things to draw: ("poly", points) and ("line", points, width). A round edge is drawn by chords
    inside it, with ``hold`` outside it."""
    points, r = piece.points, piece.radius
    if r <= 0:
        return [("poly", list(points))] if piece.filled else []
    if len(points) < 3 or (piece.filled and len(points) == 4 and _is_rectangle(points)):
        return [("poly", _grown(points, r / math.cos(math.pi / _ROUND) if hold else r))]
    ends = [("poly", _grown((p,), r)) for p in (points[0], points[-1])]
    return [*([("poly", list(points))] if piece.filled else []), *ends, ("line", [*points, *(points[:1] if piece.filled else ())], 2 * r)]


_ROUND = 24  # chords round a circle


def _is_rectangle(p: tuple[tuple[float, float], ...]) -> bool:
    (ax, ay), (bx, by), (cx, cy), (dx, dy) = p
    return math.hypot(ax + cx - bx - dx, ay + cy - by - dy) < 1e-6 and abs((bx - ax) * (cx - bx) + (by - ay) * (cy - by)) < 1e-6


def _grown(points: tuple[tuple[float, float], ...], r: float) -> list[tuple[float, float]]:
    """The convex hull of a circle of radius ``r`` round each point, its corners on the normals of the first side."""
    turn = math.atan2(points[1][1] - points[0][1], points[1][0] - points[0][0]) if len(points) > 1 else 0.0
    around = sorted({(x + r * math.cos(turn + 2 * math.pi * k / _ROUND), y + r * math.sin(turn + 2 * math.pi * k / _ROUND))
                     for x, y in points for k in range(_ROUND)})
    hull: list[tuple[float, float]] = []
    for part in (around, around[::-1]):
        start = len(hull)
        for p in part:
            while len(hull) - start > 1 and dc._cross(hull[-2], hull[-1], p) <= 0:
                hull.pop()
            hull.append(p)
        hull.pop()
    return hull


def pad_items(pad: raw_geometry.PadGeometry, layer: str, owner: str = "") -> tuple[list[tuple], list[tuple], bool]:
    """``(copper that is surely there, copper that holds all of it, whether both are the same)`` of a pad on ``layer``, as
    ``piece_items``. Raises ``RawGeometryError`` where the file puts no copper on the layer (``copper_on``) and
    ``UnmeasuredCopper`` for copper that is not measured."""
    drawing = raw_geometry.pad_drawing(pad, pad.copper_on(layer), owner)
    return ([i for p in drawing.sure for i in piece_items(p)], [i for p in drawing.hold for i in piece_items(p, True)], drawing.exact)


def draw_items(draw: Any, items: list[tuple], px: Any, grid: float) -> None:
    """Draw ("poly", points) and ("line", points, width) on a Pillow image; ``px`` turns mm points into cells."""
    for s in items:
        if s[0] == "poly":
            draw.polygon(px(s[1]), fill=1)
        else:
            draw.line(px(s[1]), fill=1, width=max(1, round(s[2] / grid)), joint="curve")


class _NetGraph:
    """The copper of one net on the grid: a sparse graph with one virtual node per pad."""

    def __init__(self) -> None:
        self.reasons: list[str] = []  # why a path read from this net may be too long or missing (rows become incomplete)
        self.usable = False
        self.pad_node: dict[tuple[int, int], int] = {}  # (footprint index, pad index): never the pad number, which pads share
        self.labels: Any = None
        self.graph: Any = None
        self.nodes = 0
        self.unfilled_zones: list[str] = []

    def dist(self, a: tuple[str, str], targets: list[tuple[str, str]]) -> list[float]:
        from scipy.sparse.csgraph import dijkstra

        src = self.pad_node[a]
        same = [t for t in targets if self.labels[self.pad_node[t]] == self.labels[src]]
        out = {t: math.inf for t in targets}
        if same:
            row = dijkstra(self.graph, directed=False, indices=src)
            for t in same:
                out[t] = float(row[self.pad_node[t]])
        return [out[t] for t in targets]


def _build_net(net: str, root: Any, table: dict[int, str], layers: list[str], pads: list, grid: float) -> _NetGraph:
    """``pads``: ((footprint index, pad index), raw_geometry.PadGeometry) of every numbered pad on ``net``."""
    import numpy as np
    from PIL import Image, ImageDraw
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    g = _NetGraph()
    shapes: dict[str, list] = {name: [] for name in layers}  # per layer: ("poly", pts) | ("line", pts, width)
    links: list[tuple[list[str], list[tuple[float, float]]]] = []  # vias only: a pad joins its own layers through its node
    pad_shapes: list[tuple[tuple[int, int], str, list[tuple]]] = []
    for pad_key, pad in pads:
        placed = False
        on: list[str] = []
        for layer in layers:
            try:
                items, _hold, exact = pad_items(pad, layer)
            except raw_geometry.UnmeasuredCopper as exc:
                g.reasons.append(f"footprint {pad_key[0]}: {exc}")
                continue
            except raw_geometry.RawGeometryError:
                continue
            if not exact:
                g.reasons.append(f"pad {pad.number} of footprint {pad_key[0]} has copper on {layer} that is not drawn")
            if not items:
                continue
            shapes[layer] += items
            pad_shapes.append((pad_key, layer, items))
            on.append(layer)
            placed = True
        if not placed:
            g.reasons.append(f"pad {pad.number} of footprint {pad_key[0]} has no readable copper on any layer")
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc", "via"):
            continue
        if raw_geometry.net_name(node, table) != net:
            continue
        if node.name == "via":
            at, size = node_xy(node, "at"), node_num(node, "size")
            span = raw_geometry.child(node, "layers")
            names = [str(v) for v in span.values] if span is not None and span.values else [layers[0], layers[-1]]
            if any(n not in layers for n in names) or len(names) < 2:
                g.reasons.append(f"a via at {at} names layers {names} that the board lacks")
                continue
            lo, hi = sorted(layers.index(n) for n in (names[0], names[-1]))
            if raw_geometry.post_machined(node):
                g.reasons.append(f"a via at {at} is counterbored or countersunk: the layers it still joins are not read")
                continue
            disc = ellipse(at, (size, size), 0.0)
            gone = raw_geometry.drilled_out(node, layers)
            on = [name for name in layers[lo: hi + 1] if name not in gone]
            for layer in on:
                shapes[layer].append(("poly", disc))
            links.append((on, disc))
            continue
        layer = node_layer(node)
        if layer not in shapes:
            continue  # copper on a layer the board table does not list is read as not there; the table check is below
        width = node_num(node, "width")
        pts = [node_xy(node, "start"), node_xy(node, "end")]
        if node.name == "arc":
            pts = arc_points(node_xy(node, "start"), node_xy(node, "mid"), node_xy(node, "end"))
        shapes[layer].append(("line", pts, width))
    for zone, geo in _zones(root):
        if geo.keepout or geo.net != net:
            continue
        try:
            wanted = raw_geometry.zone_copper_layers(geo.layers, layers)
        except raw_geometry.RawGeometryError as exc:
            g.reasons.append(f"{geo.name or geo.uuid or 'zone'}: {exc}")
            wanted = []
        filled = {node_layer(f): f for f in zone.find_all("filled_polygon")}
        for fill in zone.find_all("filled_polygon"):
            layer = node_layer(fill)
            pts = fill.find("pts")
            if layer in shapes and pts is not None:
                shapes[layer].append(("poly", [(float(xy.values[0]), float(xy.values[1])) for xy in pts.find_all("xy")]))
        missing = [name for name in wanted if name not in filled]
        if missing:
            g.unfilled_zones.append(f"{geo.name or geo.uuid or 'zone'} on {', '.join(missing)}")
    if g.unfilled_zones:
        g.reasons.append("zone with no stored fill: " + "; ".join(g.unfilled_zones))

    xs = [p[0] for items in shapes.values() for s in items for p in s[1]]
    ys = [p[1] for items in shapes.values() for s in items for p in s[1]]
    if not xs:
        g.reasons.append("the net has no copper on the grid")
        return g
    x0, y0 = min(xs) - _MARGIN_MM, min(ys) - _MARGIN_MM
    w, h = int((max(xs) + _MARGIN_MM - x0) / grid) + 2, int((max(ys) + _MARGIN_MM - y0) / grid) + 2
    if w * h * len(layers) > MAX_NODES:
        g.reasons.append(f"the net's bounding box is {w}x{h} cells on {len(layers)} layers, over the {MAX_NODES} cell cap: raise grid_mm")
        return g

    def px(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
        return [((x - x0) / grid, (y - y0) / grid) for x, y in pts]

    masks = []
    for layer in layers:
        img = Image.new("1", (w, h), 0)
        draw_items(ImageDraw.Draw(img), shapes[layer], px, grid)
        masks.append(np.asarray(img, dtype=bool))
    mask = np.stack(masks)
    idx = np.full(mask.shape, -1, dtype=np.int32)
    n = int(mask.sum())
    idx[mask] = np.arange(n, dtype=np.int32)
    g.nodes = n

    a_all, b_all, w_all = [], [], []
    for dy, dx, step in ((0, 1, grid), (1, 0, grid), (1, 1, grid * math.sqrt(2)), (1, -1, grid * math.sqrt(2))):
        a = idx[:, : h - dy, (1 if dx < 0 else 0): w - (1 if dx > 0 else 0)]
        b = idx[:, dy:, (1 if dx > 0 else 0): w - (1 if dx < 0 else 0)]
        both = (a >= 0) & (b >= 0)
        a_all.append(a[both])
        b_all.append(b[both])
        w_all.append(np.full(int(both.sum()), step))

    def window(items: list[tuple]) -> tuple[Any, Any]:
        """Cell rows and columns under ``items`` (a small image of their own box, then placed back)."""
        p = px([q for s in items for q in s[1]])
        wide = max((s[2] / grid for s in items if s[0] == "line"), default=0.0) / 2
        c0, r0 = max(0, int(min(q[0] for q in p) - wide) - 1), max(0, int(min(q[1] for q in p) - wide) - 1)
        c1, r1 = min(w, int(max(q[0] for q in p) + wide) + 2), min(h, int(max(q[1] for q in p) + wide) + 2)
        if c1 <= c0 or r1 <= r0:
            return np.array([], dtype=int), np.array([], dtype=int)
        img = Image.new("1", (c1 - c0, r1 - r0), 0)
        draw_items(ImageDraw.Draw(img), items, lambda pts: [(x - c0, y - r0) for x, y in px(pts)], grid)
        rr, cc = np.nonzero(np.asarray(img, dtype=bool))
        return rr + r0, cc + c0

    for on, poly in links:
        rr, cc = window([("poly", poly)])
        for l1, l2 in zip(on, on[1:], strict=False):
            i1, i2 = idx[layers.index(l1)][rr, cc], idx[layers.index(l2)][rr, cc]
            ok = (i1 >= 0) & (i2 >= 0)
            a_all.append(i1[ok])
            b_all.append(i2[ok])
            w_all.append(np.full(int(ok.sum()), _EPS))
    virtual = n
    for key, layer, items in pad_shapes:
        rr, cc = window(items)
        cells = idx[layers.index(layer)][rr, cc]
        cells = cells[cells >= 0]
        if key not in g.pad_node:
            g.pad_node[key] = virtual
            virtual += 1
        a_all.append(cells)
        b_all.append(np.full(len(cells), g.pad_node[key], dtype=np.int32))
        w_all.append(np.full(len(cells), _EPS))
    a_cat, b_cat, w_cat = np.concatenate(a_all), np.concatenate(b_all), np.concatenate(w_all)
    g.graph = coo_matrix((w_cat, (a_cat, b_cat)), shape=(virtual, virtual)).tocsr()
    g.labels = connected_components(g.graph, directed=False)[1]
    g.usable = bool(g.pad_node)
    return g


def _zones(root: Any) -> list[tuple[Any, raw_geometry.ZoneGeometry]]:
    nodes = [c for c in root.children if not c.is_atom and c.name == "zone"]
    return list(zip(nodes, raw_geometry.read_zones(root)[: len(nodes)], strict=True))


def _judge(path: float, gap: float | None, ratio: float, excess: float) -> str:
    if gap is None:  # copper of a pad is not measured
        return "incomplete"
    if math.isinf(path):
        return "no_copper_path"
    return "long_path" if path - gap > excess and path > ratio * gap else "ok"


def _gap(a: Any, b: Any) -> float | None:
    """The straight gap between two pads, never larger than the one of their copper; None when copper is not measured."""
    try:
        return dc.outline_gap(dc.pad_outlines(a), dc.pad_outlines(b))[0][0]
    except raw_geometry.RawGeometryError:
        return None


def _pair(a: Any, b: Any, path: float, ratio: float, excess: float) -> dict:
    gap = _gap(a, b)
    return {
        "pad_a": a.number,
        "pad_b": b.number,
        "path_mm": None if math.isinf(path) else round(path, 3),
        "straight_mm": None if gap is None else round(gap, 3),
        "centre_distance_mm": round(math.hypot(a.at_mm[0] - b.at_mm[0], a.at_mm[1] - b.at_mm[1]), 3),
        "excess_mm": None if math.isinf(path) or gap is None else round(path - gap, 3),
        "status": _judge(path, gap, ratio, excess),
    }


_ORDER = {"ok": 0, "incomplete": 1, "long_path": 2, "no_copper_path": 3}


def _excess(pair: dict) -> float:
    return math.inf if pair["excess_mm"] is None else pair["excess_mm"]


def _worst(pairs: list[dict]) -> dict:
    return max(pairs, key=lambda p: (_ORDER[p["status"]], _excess(p)))


def _row_status(pairs: list[dict], graph: _NetGraph | None) -> tuple[str, list[str]]:
    """The row's status: a fine path stays ok (it is an upper bound); a bad or missing one is incomplete when the net's reading was."""
    worst = _worst(pairs)["status"]
    if graph is None or not graph.usable:
        return "incomplete", ["the net could not be put on the grid"] + (graph.reasons if graph else [])
    if worst != "ok" and graph.reasons:
        return "incomplete", list(graph.reasons)
    return worst, ["the copper of a pad is not measured, so its straight gap is not known"] if worst == "incomplete" else []


def check_ground_copper_paths(
    pcb_path: str | Path,
    *,
    grid_mm: float = DEFAULT_GRID_MM,
    max_detour_ratio: float = MAX_DETOUR_RATIO,
    min_excess_mm: float = MIN_EXCESS_MM,
    ground_nets: list[str] | None = None,
    power_nets: list[str] | None = None,
    use_name_patterns: bool = True,
    ics: list[str] | None = None,
    capacitors: list[str] | None = None,
    detail: bool = False,
) -> dict:
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    for name, value, low, high in (("grid_mm", grid_mm, MIN_GRID_MM, MAX_GRID_MM), ("max_detour_ratio", max_detour_ratio, 1.0, 1e6),
                                   ("min_excess_mm", min_excess_mm, 0.0, 1e6)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
            return _error(f"{name} must be a finite number in [{low}, {high}]")
    if not isinstance(detail, bool):
        return _error("detail must be true or false")
    if not isinstance(use_name_patterns, bool):
        return _error("use_name_patterns must be true or false")
    for name, value in (("ground_nets", ground_nets), ("power_nets", power_nets), ("ics", ics), ("capacitors", capacitors)):
        if value is not None and (not isinstance(value, list) or not all(isinstance(v, str) for v in value)):
            return _error(f"{name} must be a list of strings")
    for lib in ("numpy", "PIL", "scipy"):
        if importlib.util.find_spec(lib) is None:
            return _error(f"a library this check needs is missing ({lib})" + ("; scipy comes with the krt extra" if lib == "scipy" else ""))
    try:
        root = write_layer.load(src)
        footprints = raw_geometry.read_footprints(root)
        table = raw_geometry.net_table(root)
        nodes = [c for c in root.children if c.name == "footprint"]
        pad_nets = [[dc.pad_net(n, table) for n in node.children if n.name == "pad"] for node in nodes]
        layers = raw_geometry.copper_stack(root)
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    if not layers:
        return _error("the board has no (layers ...) table, so its copper layers are unknown")
    caller_ground, caller_power = set(ground_nets or []), set(power_nets or [])

    def kind(net: str) -> str:
        if not net:
            return "none"
        if net in caller_ground:
            return "ground"
        k = dc.classify_net(net, caller_power, use_name_patterns)[0]
        return k

    all_pads: dict[str, list] = {}  # ground net -> [((footprint index, pad index), pad)]
    pad_key: dict[int, tuple[int, int]] = {}  # id(pad) -> its graph key
    skipped: list[dict] = []
    fps = []  # (fp, [(pad, net)]) numbered pads only
    for fi, (fp, nets) in enumerate(zip(footprints, pad_nets, strict=True)):
        for pi, p in enumerate(fp.pads):
            pad_key[id(p)] = (fi, pi)
        raw_pads = [(p, n) for p, n in zip(fp.pads, nets, strict=True) if p.kind != "np_thru_hole"]
        fps.append((fp, [(p, n) for p, n in raw_pads if p.number]))
        bad = sorted({n for p, n in raw_pads if not p.number and kind(n) == "ground"})
        if bad:
            skipped.append({"reference": fp.reference, "reason": "unnumbered_pad_on_ground_net", "nets": bad})
        for p, n in raw_pads:
            if p.number and kind(n) == "ground":
                all_pads.setdefault(n, []).append((pad_key[id(p)], p))
    refs: dict[str, int] = {}
    for fp, _p in fps:
        refs[fp.reference] = refs.get(fp.reference, 0) + 1
    unknown = sorted({r for r in (ics or []) + (capacitors or []) if r not in refs})

    def selected(ref: str, rule: Any, given: list[str] | None) -> bool:
        return ref in given if given is not None else bool(rule.match(ref))

    ic_list = [(fp, pads) for fp, pads in fps if fp.reference and selected(fp.reference, dc._IC_REF, ics)]
    cap_list = [(fp, pads) for fp, pads in fps if fp.reference and selected(fp.reference, dc._CAP_REF, capacitors)]

    graphs: dict[str, _NetGraph | None] = {}

    def graph_of(net: str) -> _NetGraph | None:
        if net not in graphs:
            try:
                graphs[net] = _build_net(net, root, table, layers, all_pads.get(net, []), grid_mm)
            except (raw_geometry.RawGeometryError, ValueError) as exc:
                bad = _NetGraph()
                bad.reasons.append(f"the net could not be read: {exc}")
                graphs[net] = bad
        return graphs[net]

    ic_rows: list[dict] = []
    for fp, pads in ic_list:
        by_net: dict[str, list] = {}
        for p, n in pads:
            if kind(n) == "ground":
                by_net.setdefault(n, []).append(p)
        if not by_net:
            continue
        for net, gpads in sorted(by_net.items()):
            if len(gpads) < 2:
                skipped.append({"reference": fp.reference, "reason": "one_ground_pad_on_net", "net": net, "pad": gpads[0].number})
                continue
            graph = graph_of(net)
            keys = [pad_key[id(p)] for p in gpads]
            pairs: list[dict] = []
            star = len(gpads) > FULL_PAIRS_UP_TO
            if graph is not None and graph.usable and all(k in graph.pad_node for k in keys):
                sources = range(1) if star else range(len(gpads) - 1)
                for i in sources:
                    dists = graph.dist(keys[i], keys[i + 1:] if not star else keys[1:])
                    for p, d in zip(gpads[i + 1:] if not star else gpads[1:], dists, strict=True):
                        pairs.append(_pair(gpads[i], p, d, max_detour_ratio, min_excess_mm))
            else:
                pairs = [_pair(gpads[0], gpads[1], math.inf, max_detour_ratio, min_excess_mm)]
            status, why = _row_status(pairs, graph if graph and all(k in graph.pad_node for k in keys) else None)
            row = {
                "ic": fp.reference, "uuid": fp.uuid, "net": net, "ground_pads": [p.number for p in gpads],
                "status": status, "reasons": why, "worst": _worst(pairs),
                "pairs_total": len(pairs), "pairs_scope": "first pad against the others" if star else "every pair",
                "pairs_cut": not detail and len(pairs) > 1,
                **({"pairs": pairs} if detail else {}),
            }
            ic_rows.append(row)
    ic_rows.sort(key=lambda r: (r["status"] == "ok", -_excess(r["worst"]), r["ic"]))

    cap_rows: list[dict] = []
    for fp, pads in cap_list:
        supply = [(p, n) for p, n in pads if kind(n) == "power"]
        ground = [(p, n) for p, n in pads if kind(n) == "ground"]
        for gp, gnet in ground:
            if not supply:
                other_nets = sorted({n for _p, n in pads if n and kind(n) == "other"})
                if other_nets:
                    listed = ", ".join(other_nets)
                    pronoun = "them" if len(other_nets) > 1 else "it"
                    skipped.append({
                        "reference": fp.reference,
                        "reason": f"no_supply_pad_on_capacitor: {listed} not recognised as a supply net; pass {pronoun} in power_nets",
                        "net": gnet,
                        "unrecognised_nets": other_nets,
                    })
                else:
                    skipped.append({"reference": fp.reference, "reason": "no_supply_pad_on_capacitor", "net": gnet})
                continue
            sp, snet = supply[0]
            best, unmeasured = None, False
            for ic_fp, ic_pads in ic_list:
                near = [ip for ip, n in ic_pads if n == snet]
                if near:
                    gaps_near = [_gap(sp, ip) for ip in near]
                    if None in gaps_near:
                        unmeasured = True
                        continue
                    gap = min(gaps_near)
                    if best is None or gap < best[0]:
                        best = (gap, ic_fp, ic_pads)
            if unmeasured:  # which IC is the nearest is not known
                skipped.append({"reference": fp.reference, "reason": "supply_pad_copper_not_measured", "net": snet})
                continue
            if best is None:
                skipped.append({"reference": fp.reference, "reason": "no_ic_on_supply_net", "net": snet})
                continue
            _nearest, ic_fp, ic_pads = best
            targets = [ip for ip, n in ic_pads if n == gnet]
            if not targets:
                skipped.append({"reference": fp.reference, "reason": "ic_has_no_pad_on_capacitor_ground_net", "ic": ic_fp.reference, "net": gnet})
                continue
            graph = graph_of(gnet)
            src_key, t_keys = pad_key[id(gp)], [pad_key[id(t)] for t in targets]
            if graph is not None and graph.usable and src_key in graph.pad_node and all(k in graph.pad_node for k in t_keys):
                dists = graph.dist(src_key, t_keys)
            else:
                dists = [math.inf] * len(targets)
                graph = None
            pairs = [_pair(gp, t, d, max_detour_ratio, min_excess_mm) for t, d in zip(targets, dists, strict=True)]
            nearest = min(pairs, key=lambda p: (p["path_mm"] is None, p["path_mm"] or 0.0))
            status, why = _row_status([nearest], graph)  # the capacitor's own path; the IC's split is in the IC row
            cap_rows.append({
                "capacitor": fp.reference, "uuid": fp.uuid, "ground_pad": gp.number, "net": gnet, "supply_net": snet,
                "ic": ic_fp.reference, "status": status, "reasons": why, "nearest": nearest,
                "pairs_total": len(pairs), "pairs_cut": not detail and len(pairs) > 1,
                **({"pairs": pairs} if detail else {}),
            })
    cap_rows.sort(key=lambda r: (r["status"] == "ok", -_excess(r["nearest"]), r["capacitor"]))

    rows = ic_rows + cap_rows
    flagged = sum(1 for r in rows if r["status"] != "ok")
    gaps = []
    if not rows:
        gaps.append("nothing_checked")
    if skipped:
        gaps.append("skipped")
    if any(r["status"] == "incomplete" for r in rows):
        gaps.append("incomplete_rows")
    if any(r["pairs_scope"] != "every pair" for r in ic_rows):
        gaps.append("partial_pair_scope")
    if unknown:
        gaps.append("unknown_references")
    return {
        "status": ("findings" if flagged else "ok") if rows else "nothing_checked",
        "approximate": True,
        "grid_mm": grid_mm,
        "thresholds": {"max_detour_ratio": max_detour_ratio, "min_excess_mm": min_excess_mm,
                       "rule": "long_path when path - straight > min_excess_mm and path > max_detour_ratio * straight"},
        "measure": "shortest copper path on a grid (stored fill, tracks, vias, pads of one ground net) from pad edge to pad edge, "
                   "against the straight gap between the two pad edges",
        "verdict_is_layout_quality": False,
        "summary": {
            "ics_checked": len(ic_rows), "capacitors_checked": len(cap_rows), "flagged": flagged,
            "incomplete": sum(1 for r in rows if r["status"] == "incomplete"),
            "no_copper_path": sum(1 for r in rows if r["status"] == "no_copper_path"),
            "long_path": sum(1 for r in rows if r["status"] == "long_path"),
            "skipped": len(skipped),
            # true only when something was checked and every checked row is ok; read coverage_complete beside it
            "all_checked_paths_ok": bool(rows) and flagged == 0,
            "coverage_complete": not gaps,
            "coverage_gaps": gaps,
        },
        "classification": {
            "ground_nets": sorted(all_pads),
            "ics": sorted(fp.reference for fp, _p in ic_list),
            "capacitors": sorted(fp.reference for fp, _p in cap_list),
            "unknown_references": unknown,
        },
        "nets": [
            {"net": n, "grid_nodes": g.nodes, "usable": g.usable, "reasons": g.reasons, "unfilled_zones": g.unfilled_zones}
            for n, g in sorted(graphs.items()) if g is not None
        ],
        "skipped": skipped,
        "ics": {"total": len(ic_rows), "pairs_cut": any(r["pairs_cut"] for r in ic_rows), "items": ic_rows},
        "capacitors": {"total": len(cap_rows), "pairs_cut": any(r["pairs_cut"] for r in cap_rows), "items": cap_rows},
        "not_checked": NOT_CHECKED,
    }
