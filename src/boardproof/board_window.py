"""Read-only window query: the nets, track segments, arcs, vias and pads inside rectangles (issue 383).

Every coordinate comes from the raw tokens in the file's own page coordinates (the frame of track_edit): tracks
from ``(start)``/``(mid)``/``(end)``, vias from ``(at)``, pads placed by ``raw_geometry.read_pad`` (footprint-relative
``(at)``, board-absolute pad angle). An item is inside when any part of its copper touches the window (bounds
inclusive): a track by its centreline widened by half its width, a via by its ``(size)`` circle, a pad by its
rotated bounding rectangle. An unreadable board or window is an error, never an empty list.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from boardproof import output_detail, raw_geometry as rg, track_edit, write_layer
from boardproof.edge_loops import point_segment_distance

Point = tuple[float, float]
_ARC_CHORDS = 64  # shortcut: 64 chords lie up to r(1 - cos(pi/64)) (0.12 % of the radius) inside the arc, so a bulge entering the window by less is missed; exact arc test if it ever matters

INSIDE_SENTENCE = (
    "An item counts as inside when any part of its copper touches the window (bounds inclusive): a track or arc by "
    "its centreline widened by half its width (an arc as 64 chords, so a bulge entering by less than 0.12 % of its radius "
    "can be missed), a via by its (size) circle, a pad by its rotated bounding rectangle "
    "(so a round pad corner can count early)."
)


class _Bad(Exception):
    pass


def _rect_dist(p: Point, box: tuple[float, float, float, float]) -> float:
    x0, y0, x1, y1 = box
    return math.hypot(max(x0 - p[0], 0.0, p[0] - x1), max(y0 - p[1], 0.0, p[1] - y1))


def _seg_dist(a: Point, b: Point, box: tuple[float, float, float, float]) -> float:
    """Exact distance between a segment and the box (0 when they meet)."""
    x0, y0, x1, y1 = box
    t0, t1, dx, dy = 0.0, 1.0, b[0] - a[0], b[1] - a[1]
    for p, q in ((-dx, a[0] - x0), (dx, x1 - a[0]), (-dy, a[1] - y0), (dy, y1 - a[1])):  # Liang-Barsky clip
        if p == 0:
            if q < 0:
                t0, t1 = 1.0, 0.0
        elif p < 0:
            t0 = max(t0, q / p)
        else:
            t1 = min(t1, q / p)
    if t0 <= t1:
        return 0.0
    corners = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
    return min(_rect_dist(a, box), _rect_dist(b, box), *(point_segment_distance(c, a, b) for c in corners))


def _arc_points(start: Point, mid: Point, end: Point) -> list[Point]:
    (x1, y1), (x2, y2), (x3, y3) = start, mid, end
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return [start, end]
    s1, s2, s3 = x1 * x1 + y1 * y1, x2 * x2 + y2 * y2, x3 * x3 + y3 * y3
    cx = (s1 * (y2 - y3) + s2 * (y3 - y1) + s3 * (y1 - y2)) / d
    cy = (s1 * (x3 - x2) + s2 * (x1 - x3) + s3 * (x2 - x1)) / d
    r, tau = math.dist((cx, cy), start), 2 * math.pi
    a0, am, a1 = (math.atan2(y - cy, x - cx) for x, y in (start, mid, end))
    span = (a1 - a0) % tau
    if (am - a0) % tau > span:  # the arc runs the other way round
        span -= tau
    return [(cx + r * math.cos(a0 + span * k / _ARC_CHORDS), cy + r * math.sin(a0 + span * k / _ARC_CHORDS)) for k in range(_ARC_CHORDS + 1)]


def _polyline_dist(points: list[Point], box: tuple[float, float, float, float]) -> float:
    return min(_seg_dist(points[i], points[i + 1], box) for i in range(len(points) - 1))


def _pad_layers(names: tuple[str, ...], copper: list[str], what: str) -> set[str]:
    """The pad's copper layers; a pad on non-copper layers only (mask, paste) has none, but an empty (layers) or a
    copper layer the board does not have raises."""
    if not names:
        raise rg.RawGeometryError(f"{what} has an empty (layers)")
    out: set[str] = set()
    for name in names:
        if name == "*.Cu":
            out.update(copper)
        elif name == "F&B.Cu":
            out.update(("F.Cu", "B.Cu"))
        elif name in copper:
            out.add(name)
        elif name.endswith(".Cu"):
            raise rg.RawGeometryError(f"{what} is on copper layer {name!r}, which the board does not have")
    return out


def _via_layers(node: Any, copper: list[str]) -> set[str]:
    child = node.find("layers")
    ends = [str(v) for v in (child.values if child is not None else [])]
    if len(ends) < 2 or any(e not in copper for e in ends[:2]):
        raise rg.RawGeometryError(f"via {track_edit._uuid(node)} has no readable (layers start end)")
    i, j = sorted(copper.index(e) for e in ends[:2])
    return set(copper[i : j + 1])


def _pad_polygon(pad: rg.PadGeometry) -> list[Point]:
    w = max(c.size_mm[0] for c in pad.copper) if pad.copper else pad.size_mm[0]  # largest over the padstack
    h = max(c.size_mm[1] for c in pad.copper) if pad.copper else pad.size_mm[1]
    bx0, by0, bx1, by1 = -w / 2, -h / 2, w / 2, h / 2
    if pad.custom_box is not None:  # a custom pad is its anchor and its primitives together
        cx0, cy0, cx1, cy1 = pad.custom_box
        bx0, by0, bx1, by1 = min(bx0, cx0), min(by0, cy0), max(bx1, cx1), max(by1, cy1)
    ox, oy = pad.offset_mm
    return [rg.place(pad.at_mm, pad.angle_deg, (x + ox, y + oy)) for x, y in ((bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1))]


def _poly_touches(poly: list[Point], box: tuple[float, float, float, float]) -> bool:
    if _polyline_dist([*poly, poly[0]], box) == 0.0:
        return True
    from boardproof.edge_loops import point_in_ring

    return point_in_ring((box[0], box[1]), poly)  # the window lies wholly inside the pad


def _items(root: Any) -> list[dict]:
    """Every track, arc, via and pad as {kind, layers, touches(box), row}."""
    table = rg.net_table(root)
    rows = rg.board_copper_layers(root)
    if not rows:
        raise rg.RawGeometryError("the board has no copper rows in its (layers ...) table")
    copper = [name for name, _ in rows]
    out: list[dict] = []
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc", "via"):
            continue
        uid, net = track_edit._uuid(node), rg.net_name(node, table)
        size = node.find("size") if node.name == "via" else node.find("width")
        if size is None or not size.values:
            raise rg.RawGeometryError(f"{node.name} {uid} has no ({'size' if node.name == 'via' else 'width'})")
        half = rg.num(size.values[0], f"{node.name} {uid} size") / 2
        if node.name == "via":
            at = track_edit._xy(node, "at")
            row = {"kind": "via", "net": net, "at": list(at), "size": half * 2, "uuid": uid}
            out.append({"layers": _via_layers(node, copper), "near": lambda b, at=at: _rect_dist(at, b), "half": half, "row": row})
            continue
        start, end = track_edit._xy(node, "start"), track_edit._xy(node, "end")
        layer = track_edit._layer(node)
        if layer not in copper:
            raise rg.RawGeometryError(f"{node.name} {uid} has layer {layer or '(none)'!r}, not a copper layer of the board")
        row = {"kind": node.name, "net": net, "layer": layer, "start": list(start), "end": list(end), "width": half * 2, "uuid": uid}
        if node.name == "arc":
            mid = track_edit._xy(node, "mid")
            row["mid"] = list(mid)
            pts = _arc_points(start, mid, end)
        else:
            pts = [start, end]
        out.append({"layers": {row["layer"]}, "near": lambda b, pts=pts: _polyline_dist(pts, b), "half": half, "row": row})
    for fp in (c for c in root.children if not c.is_atom and c.name == "footprint"):
        ref = rg.reference_of(fp)
        what = f"footprint {ref or '?'}"
        x, y, angle = rg.at_of(fp, what)
        for node in (c for c in fp.children if not c.is_atom and c.name == "pad"):
            pad = rg.read_pad(node, (x, y), angle, what, rows)
            poly = _pad_polygon(pad)
            row = {"kind": "pad", "net": rg.net_name(node, table), "reference": ref, "number": pad.number,
                   "at": [round(v, 6) for v in pad.at_mm], "angle": pad.angle_deg, "layers": sorted(_pad_layers(pad.layers, copper, f"{what} pad {pad.number or '?'}"))}
            out.append({"layers": set(row["layers"]), "near": lambda b, poly=poly: 0.0 if _poly_touches(poly, b) else math.inf, "half": 0.0, "row": row})
    return out


def _window(index: int, spec: Any, copper: set[str]) -> tuple[tuple[float, float, float, float], list[str]]:
    try:
        box = tuple(rg.num(spec[k], k) for k in ("x_min", "y_min", "x_max", "y_max"))
        layers = [str(v) for v in spec["layers"]]
    except (KeyError, TypeError, rg.RawGeometryError) as exc:
        raise _Bad(f"window {index} needs layers, x_min, y_min, x_max and y_max: {exc}") from exc
    if box[0] > box[2] or box[1] > box[3]:
        raise _Bad(f"window {index} has x_min > x_max or y_min > y_max")
    unknown = sorted(set(layers) - copper)
    if not layers or unknown:
        raise _Bad(f"window {index} needs copper layers of this board; unknown: {unknown or 'none given'}")
    return box, layers  # type: ignore[return-value]


def query_board_window(pcb_path: str | Path, windows: list[dict], detail: bool = False) -> dict:
    """Per window: the nets and every track segment, arc, via and pad on the given layers that touch it."""
    try:
        root = write_layer.load(pcb_path)
        items = _items(root)
        copper = {name for name, _ in rg.board_copper_layers(root) or ()}
        if not isinstance(windows, list) or not windows:
            raise _Bad("windows must be a non-empty list")
        boxes = [_window(i, w, copper) for i, w in enumerate(windows)]
    except Exception as exc:  # unreadable is an error, never an empty answer
        return {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}
    out = []
    for index, (box, layers) in enumerate(boxes):
        hits = [i["row"] for i in items if i["layers"] & set(layers) and i["near"](box) <= i["half"] + 1e-9]
        nets: dict[str, int] = {}
        for row in hits:
            nets[row["net"]] = nets.get(row["net"], 0) + 1
        out.append({"index": index, "box": list(box), "layers": layers, "nets": dict(sorted(nets.items())),
                    **output_detail.capped("items", hits, detail, "kind")})
    return {"status": "listed", **track_edit._frame(Path(pcb_path)), "windows": out}
