"""Critical net report: routed length, vias, neighbours and opposite-layer copper, as sorted diff-able text (GitHub issue 299).

Read-only. Every figure comes from the raw ``(start)``, ``(end)``, ``(mid)``, ``(width)`` and ``(layer)`` tokens of the
board's top-level ``(segment ...)``, ``(arc ...)`` and ``(via ...)`` nodes (``raw_geometry`` for the net names), never from a
``kicad_tools`` convenience property. Coordinates are the stored ones (page frame, mm, y down). Per named net:

* ``length_mm``: the sum of the centreline lengths of its segments and arcs (per layer and in total); ``vias``: its via count.
* ``neighbours``: per copper layer of the net and per other net, the ``parallel_mm`` (the length of the net's segments that
  run alongside a segment of the other net, parallel within ``parallel_tol_deg``, counted once) and the ``min_gap_mm`` (the
  centreline distance minus both half widths, the smallest over every pair of segments, negative when the copper overlaps).
  Only pairs with a gap up to ``neighbour_max_mm`` are listed.
* ``opposite``: per copper layer of the net that is F.Cu or B.Cu, the other outer layer is its opposite layer; per other net
  the length of the net's centreline that lies over the other net's segment copper there (``overlap_mm``, widened by
  ``opposite_margin_mm``, counted once).

Not read: pads, vias, zones and arcs as neighbours or as opposite copper. An arc of any net on the board, a track on an inner
layer (no defined opposite layer), a net that is not on the board or has no track or via, or an unreadable item makes the
result ``incomplete``, never ``listed``; the rows found stay listed. ``listed`` says only that every named net was read: the
neighbours and the opposite copper come from tracks only (``neighbour_scope``), so a smaller gap to a pad, via or zone of
another net can exist. Not a verdict on the board and not ``verify_board``.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from boardproof import raw_geometry, write_layer

DEFAULT_NEIGHBOUR_MAX_MM = 1.0
DEFAULT_PARALLEL_TOL_DEG = 1.0
DEFAULT_OPPOSITE_MARGIN_MM = 0.0
MAX_NEIGHBOUR_MM = 20.0
MAX_PARALLEL_TOL_DEG = 10.0
MAX_MARGIN_MM = 5.0
ZERO_LENGTH_MM = 1e-3
OUTER = {"F.Cu": "B.Cu", "B.Cu": "F.Cu"}

NOT_CHECKED = [
    "Neighbours and opposite copper come from tracks only (neighbour_scope tracks_only). Pads, vias, zones and arcs of other nets are not measured, so a smaller gap to them can exist; status listed does not say otherwise. An arc anywhere on the board makes the result incomplete.",
    "The gap is the centreline distance minus both half widths, not a DRC clearance; it ignores corners, mask and net class rules. A negative gap means the copper overlaps.",
    "The opposite layer is the other outer layer (F.Cu and B.Cu); a track on an inner layer has none, and planes between are not looked at.",
    "The parallel length is the projection of the other net's segments on the net's segment (parallel within parallel_tol_deg), merged so it is counted once; a curved or diagonal approach that is not parallel counts 0.",
    "Length is the copper centreline (arcs by their three points); it is not a delay, an impedance or a length match.",
    "Not a verdict on the board and not verify_board.",
]


def _error(reason: str, **extra: Any) -> dict:
    return {"status": "error", "reason": reason, **extra}


def _pt(node: Any, name: str) -> tuple[float, float]:
    child = node.find(name)
    if child is None or len(child.values) < 2:
        raise raw_geometry.RawGeometryError(f"no ({name} x y)")
    return raw_geometry.num(child.values[0], name), raw_geometry.num(child.values[1], name)


def _width(node: Any) -> float:
    child = node.find("width")
    if child is None or not child.values:
        raise raw_geometry.RawGeometryError("no (width w)")
    w = raw_geometry.num(child.values[0], "width")
    if w < 0:
        raise raw_geometry.RawGeometryError("negative width")
    return w


def _valid_number(value: Any, high: float, *, low_open: bool) -> bool:
    ok = not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
    return ok and (0.0 < value if low_open else 0.0 <= value) and value <= high


def _arc_length(s: tuple[float, float], m: tuple[float, float], e: tuple[float, float]) -> float:
    ax, ay = s
    bx, by = m[0] - ax, m[1] - ay
    cx, cy = e[0] - ax, e[1] - ay
    d = 2 * (bx * cy - by * cx)
    if abs(d) < 1e-9:
        raise raw_geometry.RawGeometryError("arc points are collinear")
    ux = (cy * (bx * bx + by * by) - by * (cx * cx + cy * cy)) / d
    uy = (bx * (cx * cx + cy * cy) - cx * (bx * bx + by * by)) / d
    radius = math.hypot(ux, uy)
    two_pi = 2 * math.pi
    a_s, a_m, a_e = (math.atan2(-uy, -ux), math.atan2(by - uy, bx - ux), math.atan2(cy - uy, cx - ux))
    to_mid, to_end = (a_m - a_s) % two_pi, (a_e - a_s) % two_pi
    return radius * (to_end if to_mid < to_end else two_pi - to_end)


def _point_seg(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    n2 = dx * dx + dy * dy
    t = 0.0 if n2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / n2))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def _seg_dist(a: tuple, b: tuple) -> float:
    (p1, p2), (q1, q2) = a, b

    def side(o: tuple, u: tuple, v: tuple) -> float:
        return (u[0] - o[0]) * (v[1] - o[1]) - (u[1] - o[1]) * (v[0] - o[0])

    if side(p1, p2, q1) * side(p1, p2, q2) < 0 and side(q1, q2, p1) * side(q1, q2, p2) < 0:
        return 0.0  # the centrelines cross
    return min(_point_seg(p1, q1, q2), _point_seg(p2, q1, q2), _point_seg(q1, p1, p2), _point_seg(q2, p1, p2))


def _parallel_interval(a: tuple, b: tuple, sin_tol: float) -> tuple[float, float] | None:
    """The part of ``a`` (as distances from its first end) that ``b`` runs alongside, when the two are parallel."""
    va, vb = (a[1][0] - a[0][0], a[1][1] - a[0][1]), (b[1][0] - b[0][0], b[1][1] - b[0][1])
    la, lb = math.hypot(*va), math.hypot(*vb)
    if min(la, lb) < ZERO_LENGTH_MM or abs(va[0] * vb[1] - va[1] * vb[0]) > sin_tol * la * lb:
        return None
    ts = [((q[0] - a[0][0]) * va[0] + (q[1] - a[0][1]) * va[1]) / la for q in b]
    lo, hi = max(0.0, min(ts)), min(la, max(ts))
    return (lo, hi) if hi > lo else None


def _clip_hull(a: tuple, b: tuple, d: float) -> tuple[float, float] | None:
    """The interval of ``a`` (distances from its first end) within ``d`` of the segment ``b`` (a convex stadium, so one interval)."""
    p, v = a[0], (a[1][0] - a[0][0], a[1][1] - a[0][1])
    la = math.hypot(*v)
    if la < ZERO_LENGTH_MM:
        return None
    parts: list[tuple[float, float]] = []
    for c in b:  # the two end circles
        w = (p[0] - c[0], p[1] - c[1])
        qa, qb, qc = v[0] ** 2 + v[1] ** 2, 2 * (w[0] * v[0] + w[1] * v[1]), w[0] ** 2 + w[1] ** 2 - d * d
        disc = qb * qb - 4 * qa * qc
        if disc >= 0:
            r = math.sqrt(disc)
            lo, hi = max(0.0, (-qb - r) / (2 * qa)), min(1.0, (-qb + r) / (2 * qa))
            if hi > lo:
                parts.append((lo, hi))
    lb = math.hypot(b[1][0] - b[0][0], b[1][1] - b[0][1])
    if lb >= ZERO_LENGTH_MM:  # the rectangle between them
        u = ((b[1][0] - b[0][0]) / lb, (b[1][1] - b[0][1]) / lb)
        n = (-u[1], u[0])
        w = (p[0] - b[0][0], p[1] - b[0][1])
        lo, hi = 0.0, 1.0
        for pos, rate, low, high in ((w[0] * u[0] + w[1] * u[1], v[0] * u[0] + v[1] * u[1], 0.0, lb),
                                     (w[0] * n[0] + w[1] * n[1], v[0] * n[0] + v[1] * n[1], -d, d)):
            if abs(rate) < 1e-12:
                if not low <= pos <= high:
                    lo, hi = 1.0, 0.0
                continue
            t1, t2 = sorted(((low - pos) / rate, (high - pos) / rate))
            lo, hi = max(lo, t1), min(hi, t2)
        if hi > lo:
            parts.append((lo, hi))
    if not parts:
        return None
    return min(x for x, _ in parts) * la, max(y for _, y in parts) * la


def _union(intervals: list[tuple[float, float]]) -> float:
    total, end = 0.0, -math.inf
    for lo, hi in sorted(intervals):
        total += max(0.0, hi - max(lo, end))
        end = max(end, hi)
    return total


def _box_far(a: tuple, b: tuple, margin: float) -> bool:
    return (max(a[0][0], a[1][0]) + margin < min(b[0][0], b[1][0]) or max(b[0][0], b[1][0]) + margin < min(a[0][0], a[1][0])
            or max(a[0][1], a[1][1]) + margin < min(b[0][1], b[1][1]) or max(b[0][1], b[1][1]) + margin < min(a[0][1], a[1][1]))


def _f(x: float) -> str:
    text = f"{x:.4f}"
    return "0.0000" if text == "-0.0000" else text  # a hair below zero is not written with a minus sign


SCOPE_LINE = "# neighbour_scope=tracks_only (pads, vias and zones of other nets are not measured)"


def _label(net: str) -> str:
    return net or "(no net)"


def report_critical_nets(
    pcb_path: str | Path,
    nets: list[str],
    neighbour_max_mm: float = DEFAULT_NEIGHBOUR_MAX_MM,
    parallel_tol_deg: float = DEFAULT_PARALLEL_TOL_DEG,
    opposite_margin_mm: float = DEFAULT_OPPOSITE_MARGIN_MM,
) -> dict:
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if not _valid_number(neighbour_max_mm, MAX_NEIGHBOUR_MM, low_open=False):
        return _error(f"neighbour_max_mm must be a finite number from 0 to {MAX_NEIGHBOUR_MM}")
    if not _valid_number(parallel_tol_deg, MAX_PARALLEL_TOL_DEG, low_open=True):
        return _error(f"parallel_tol_deg must be a finite number above 0 and at most {MAX_PARALLEL_TOL_DEG}")
    if not _valid_number(opposite_margin_mm, MAX_MARGIN_MM, low_open=False):
        return _error(f"opposite_margin_mm must be a finite number from 0 to {MAX_MARGIN_MM}")
    if not isinstance(nets, list) or not nets or not all(isinstance(n, str) for n in nets):
        return _error("nets must be a non-empty list of net names")
    try:
        root = write_layer.load(src)
        table = raw_geometry.net_table(root)
        board_copper = raw_geometry.board_copper_layers(root)
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    if not board_copper:
        return _error("the board has no (layers ...) table, so its copper layers are unknown")
    copper = {name for name, _user in board_copper}
    wanted = sorted(set(nets))

    unreadable: list[str] = []
    segments: dict[str, dict[str, list[tuple[tuple, tuple, float]]]] = {}  # layer -> net -> (a, b, width), ends sorted
    vias: dict[str, int] = {}
    arcs: dict[str, int] = {}
    arc_len: dict[str, dict[str, list[float]]] = {}
    seen: set[str] = set(table.values())
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc", "via"):
            continue
        uid = str(node.find("uuid").values[0]) if node.find("uuid") is not None and node.find("uuid").values else "no uuid"
        try:
            net = raw_geometry.net_name(node, table)
            if node.name == "via":
                _pt(node, "at")
                vias[net] = vias.get(net, 0) + 1
                seen.add(net)
                continue
            layer_node = node.find("layer")
            layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
            if layer not in copper:
                raise raw_geometry.RawGeometryError(f"layer {layer!r} is not a copper layer of the board")
            start, end = _pt(node, "start"), _pt(node, "end")
            width = _width(node)
            if node.name == "arc":
                length = _arc_length(start, _pt(node, "mid"), end)
                arcs[net] = arcs.get(net, 0) + 1
                arc_len.setdefault(net, {}).setdefault(layer, []).append(length)
            else:
                segments.setdefault(layer, {}).setdefault(net, []).append((*sorted((start, end)), width))
            seen.add(net)
        except raw_geometry.RawGeometryError as exc:
            unreadable.append(f"{node.name} {uid}: {exc}")
    for per_net in segments.values():
        for items in per_net.values():
            items.sort()
    unknown = [n for n in wanted if n not in seen]

    rows: list[dict] = []
    reasons: list[str] = []
    sin_tol = math.sin(math.radians(parallel_tol_deg))
    for net in wanted:
        if net in unknown:
            continue
        layers = sorted({layer for layer, per in segments.items() if net in per} | set(arc_len.get(net, {})))
        row: dict[str, Any] = {"net": net, "vias": vias.get(net, 0), "arcs": arcs.get(net, 0), "layers": [], "neighbours": [], "opposite": []}
        total = 0.0
        n_seg = 0
        for layer in layers:
            mine = segments.get(layer, {}).get(net, [])
            length = sum(math.dist(a, b) for a, b, _w in mine) + sum(sorted(arc_len.get(net, {}).get(layer, [])))
            total += length
            n_seg += len(mine)
            row["layers"].append({"layer": layer, "length_mm": length, "segments": len(mine)})
            for other in sorted(n for n in segments.get(layer, {}) if n != net):
                run, gap = 0.0, math.inf
                for a, b, wa in mine:
                    spans = []
                    for c, d, wb in segments[layer][other]:
                        if _box_far((a, b), (c, d), neighbour_max_mm + (wa + wb) / 2):
                            continue
                        g = _seg_dist((a, b), (c, d)) - (wa + wb) / 2
                        if g > neighbour_max_mm:
                            continue
                        gap = min(gap, g)
                        span = _parallel_interval((a, b), (c, d), sin_tol)
                        if span:
                            spans.append(span)
                    run += _union(spans)
                if gap < math.inf:
                    row["neighbours"].append({"layer": layer, "net": other, "parallel_mm": run, "min_gap_mm": gap})
            opp = OUTER.get(layer)
            if opp is None:
                reasons.append(f"{_label(net)}: track on inner layer {layer} has no opposite layer (opposite copper not read there)")
                continue
            for other in sorted(n for n in segments.get(opp, {}) if n != net):
                over = 0.0
                for a, b, wa in mine:
                    spans = []
                    for c, d, wb in segments[opp][other]:
                        reach = (wa + wb) / 2 + opposite_margin_mm
                        if _box_far((a, b), (c, d), reach):
                            continue
                        span = _clip_hull((a, b), (c, d), reach)
                        if span:
                            spans.append(span)
                    over += _union(spans)
                if over > 0:
                    row["opposite"].append({"layer": layer, "opposite_layer": opp, "net": other, "overlap_mm": over})
        row.update(length_mm=total, segments=n_seg)
        rows.append(row)
        if not layers and not row["vias"]:
            reasons.append(f"{_label(net)}: no track or via of this net was read (unrouted, or not on copper)")

    lines: list[str] = []
    for row in rows:
        n = _label(row["net"])
        lines.append(f"{n}\ttotal\tlength_mm={_f(row['length_mm'])}\tvias={row['vias']}\tsegments={row['segments']}\tarcs={row['arcs']}")
        lines += [f"{n}\t{x['layer']}\tlength\tlength_mm={_f(x['length_mm'])}\tsegments={x['segments']}" for x in row["layers"]]
        lines += [f"{n}\t{x['layer']}\tneighbour\t{_label(x['net'])}\tparallel_mm={_f(x['parallel_mm'])}\tmin_gap_mm={_f(x['min_gap_mm'])}"
                  for x in row["neighbours"]]
        lines += [f"{n}\t{x['layer']}\topposite {x['opposite_layer']}\t{_label(x['net'])}\toverlap_mm={_f(x['overlap_mm'])}" for x in row["opposite"]]
    lines.sort()
    lines.insert(0, SCOPE_LINE)

    if unreadable:
        reasons.append(f"{len(unreadable)} track or via item(s) could not be read (see unreadable)")
    if sum(arcs.values()):
        reasons.append(f"{sum(arcs.values())} arc(s) on the board are not analysed as neighbours or opposite copper (a net's own arcs count in its length)")
    if unknown:
        reasons.append(f"net(s) not on the board: {unknown}")
    copper_seen = any(r["layers"] or r["vias"] for r in rows)
    if not copper_seen:
        status = "incomplete" if unreadable else "nothing_checked"
    else:
        status = "incomplete" if reasons else "listed"
    return {
        "status": status,
        "neighbour_scope": "tracks_only",
        "nets": rows,
        "lines": lines,
        "unreadable": unreadable,
        "incomplete_reasons": reasons,
        "unknown_nets": unknown,
        "parameters": {"neighbour_max_mm": neighbour_max_mm, "parallel_tol_deg": parallel_tol_deg, "opposite_margin_mm": opposite_margin_mm},
        "summary": {"nets_reported": len(rows), "arcs_not_analysed": sum(arcs.values()), "rows_complete": not reasons and copper_seen},
        "not_checked": NOT_CHECKED,
        "note": "Read-only; coordinates are the stored page frame in mm. Not a verdict on the board and not verify_board.",
    }
