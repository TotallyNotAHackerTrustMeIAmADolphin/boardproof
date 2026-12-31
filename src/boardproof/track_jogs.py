"""Track jogs, hooks and off-angle segments, per net and layer, as a sorted diff-able text list (GitHub issue 297).

Read-only. Every figure comes from the raw ``(start)``, ``(end)`` and ``(layer)`` tokens of the board's top-level
``(segment ...)`` nodes (``raw_geometry`` for the net names and the pad positions), never from a ``kicad_tools``
convenience property. Coordinates are the stored ones (page frame, mm, y down).

A run is a chain of segments of one net and layer that meet end to end where exactly two segment ends touch and
nothing else does (no third segment, via, arc end or pad). On a run:

* ``jog``: three consecutive segments S1, S2, S3 where S1 and S3 are parallel and point the same way and S2 is not
  parallel to them: the track continues with a sideways offset (the distance of S3's line from S1's line).
* ``hook``: the same with S1 and S3 pointing opposite ways: a U-turn with a small gap.
  A jog or hook is listed when its offset is below ``jog_max_mm``. Only the three-segment form is read.
* ``off_angle``: a segment whose direction is not a multiple of 45 degrees within ``angle_tol_deg``.
* ``zero_length``: a segment shorter than 1 micrometre (its direction is undefined).

Arcs are not analysed (a curve has no direction to compare): an arc end ends a run, the arcs are counted in
``summary.arcs_not_checked`` and a board with an arc and no finding is ``incomplete``, never ``none_found``.

P9: a track with a missing or unparsable token, on a layer the board lacks, or a net that is not declared makes the
result ``incomplete``; findings found anyway stay listed. Not a verdict on the board and not ``verify_board``.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from boardproof import board_rules, dru, output_detail, raw_geometry, rule_files, track_bundles, write_layer
from boardproof.edge_loops import point_segment_distance, shape_distance

DEFAULT_JOG_MAX_MM = 1.0
DEFAULT_ANGLE_TOL_DEG = 0.5
MAX_JOG_MM = 10.0
MAX_ANGLE_TOL_DEG = 5.0
ZERO_LENGTH_MM = 1e-3
_KEY_DIGITS = 4  # joined ends are written identically; 0.1 micrometre absorbs any text rounding

NOT_CHECKED = [
    "Only a three-segment sideways step (jog) or U-turn (hook) is read: a step made of more than one diagonal, or one with a "
    "via, pad, third segment or arc on a joint, is not. A run is cut at every such joint.",
    "Arcs are not analysed; an arc end ends a run (summary.arcs_not_checked), and a result with an arc and no finding is incomplete.",
    "A track end that lands in the middle of another segment (a T junction without a shared end) is not a joint here. A pad cuts a "
    "joint when its copper on the joint's layer covers the point: the pad's layers and its exact circle, oval, rect or "
    "roundrect outline with its rotation. A pad of another shape (custom, trapezoid, chamfered, padstack roundrect) near "
    "the joint also cuts it and makes the result incomplete.",
    "The offset is measured between the two parallel lines, not from track edges.",
    "straight_piece does not read keepout rule areas: a free piece may cross a track keepout. Copper farther than the "
    "largest clearance plus 1 mm is not looked at (distance_mm is then null).",
    "straight_piece measures the straight piece only (copper edge to copper edge, saved zone fill, every via on every layer), "
    "not the joints it moves; the clearance is the net classes' and the board minimum, so a .kicad_dru rule makes it unknown. "
    "Nothing is refilled: a piece that only stored fills of other nets stand against is unknown (refill_nets).",
    "Not a verdict on the board and not verify_board.",
]


def _error(reason: str, **extra: Any) -> dict:
    return {"status": "error", "reason": reason, **extra}


def _pt(node: Any, name: str) -> tuple[float, float]:
    child = node.find(name)
    if child is None or len(child.values) < 2:
        raise raw_geometry.RawGeometryError(f"no ({name} x y)")
    return raw_geometry.num(child.values[0], name), raw_geometry.num(child.values[1], name)


def _key(p: tuple[float, float]) -> tuple[float, float]:
    return round(p[0], _KEY_DIGITS), round(p[1], _KEY_DIGITS)


def _fmt(p: tuple[float, float]) -> str:
    return f"({p[0]:.4f}, {p[1]:.4f})"


def _cross(a: tuple[float, float], b: tuple[float, float]) -> float:
    return a[0] * b[1] - a[1] * b[0]


def _valid_number(value: Any, low: float, high: float, *, low_open: bool) -> bool:
    ok = not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
    return ok and (low < value if low_open else low <= value) and value <= high


def _line(net: str, layer: str, kind: str, a: tuple[float, float], b: tuple[float, float], detail: str) -> str:
    return f"{net or '(no net)'}\t{layer}\t{kind}\t{_fmt(a)} -> {_fmt(b)}\t{detail}"


def _neighbour(point: tuple[float, float], me: int, joints: dict, blocked: set, on_pad: Any) -> tuple[float, float] | None:
    """The far end of the one other segment that meets segment ``me`` at ``point`` when nothing else does.
    ``on_pad(point)`` is True or None (not proven, counted by the caller) when a pad may be there: both cut."""
    here = joints[_key(point)]
    if len(here) != 2 or _key(point) in blocked or on_pad(point) is not False:
        return None
    other = [far for j, far in here if j != me]
    return other[0] if len(other) == 1 else None


def find_track_jogs(
    pcb_path: str | Path,
    nets: list[str] | None = None,
    jog_max_mm: float = DEFAULT_JOG_MAX_MM,
    angle_tol_deg: float = DEFAULT_ANGLE_TOL_DEG,
    detail: bool = False,
    *,
    board_root: Any = None,
) -> dict:
    """``board_root``: the raw tree of ``pcb_path`` when the caller has read it; it is only read."""
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if not _valid_number(jog_max_mm, 0.0, MAX_JOG_MM, low_open=True):
        return _error(f"jog_max_mm must be a finite number above 0 and at most {MAX_JOG_MM}")
    if not _valid_number(angle_tol_deg, 0.0, MAX_ANGLE_TOL_DEG, low_open=True):
        return _error(f"angle_tol_deg must be a finite number above 0 and at most {MAX_ANGLE_TOL_DEG}")
    if nets is not None and (not isinstance(nets, list) or not nets or not all(isinstance(n, str) for n in nets)):
        return _error("nets must be a non-empty list of net names, or omitted for every net")
    try:
        root = write_layer.load(src) if board_root is None else board_root
        table = raw_geometry.net_table(root)
        board_copper = raw_geometry.board_copper_layers(root)
        footprints = raw_geometry.read_footprints(root)
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    if not board_copper:
        return _error("the board has no (layers ...) table, so its copper layers are unknown")
    copper = {name for name, _user in board_copper}
    pads = raw_geometry.PadIndex([p for fp in footprints for p in fp.pads])
    unproven: set = set()  # (layer, joint key) where a pad of a shape not proven may cover the joint

    unreadable: list[str] = []
    bad_pads = 0
    pad_nets: list[tuple[str, Any]] = []  # (net, pad) for the straight-piece measure
    fp_nodes = [n for n in root.children if not n.is_atom and n.name == "footprint"]
    for fp, fnode in zip(footprints, fp_nodes, strict=True):
        pnodes = [c for c in fnode.children if not c.is_atom and c.name == "pad"]
        for pad, pn in zip(fp.pads, pnodes, strict=True):
            try:
                pad_nets.append((raw_geometry.net_name(pn, table), pad))
            except raw_geometry.RawGeometryError as exc:
                unreadable.append(f"pad {fp.reference or '?'}.{pad.number or '?'}: {exc}")
                bad_pads += 1
    segments: dict[tuple[str, str], list[tuple[tuple[float, float], tuple[float, float], str, float]]] = {}
    stops: dict[tuple[str, str], set] = {}  # per net and layer: keys where a via or an arc end ends a run
    vias: list[tuple[str, tuple[float, float], float]] = []  # net, at, size (a via is a stop on every layer of its net)
    arc_items: list[tuple[str, str, tuple, tuple, tuple, float]] = []  # net, layer, start, mid, end, width
    arcs = 0
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc", "via"):
            continue
        uid = str(node.find("uuid").values[0]) if node.find("uuid") is not None and node.find("uuid").values else "no uuid"
        try:
            net = raw_geometry.net_name(node, table)
            if node.name == "via":
                size = node.find("size")
                vias.append((net, _pt(node, "at"), raw_geometry.num(size.values[0], "size") if size is not None and size.values else math.nan))
                continue
            layer_node = node.find("layer")
            layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
            if layer not in copper:
                raise raw_geometry.RawGeometryError(f"layer {layer!r} is not a copper layer of the board")
            start, end = _pt(node, "start"), _pt(node, "end")
            width = _width(node)
            if node.name == "arc":
                arc_items.append((net, layer, start, _pt(node, "mid"), end, width))
                arcs += 1
                stops.setdefault((net, layer), set()).update((_key(start), _key(end)))
            else:
                segments.setdefault((net, layer), []).append((start, end, uid, width))
        except raw_geometry.RawGeometryError as exc:
            unreadable.append(f"{node.name} {uid}: {exc}")
    declared = set(table.values()) | {n for n, _layer in segments}
    unknown = sorted(set(nets or []) - declared)
    wanted = set(nets) if nets is not None else None

    findings: list[dict] = []
    clearance = _clearance_reader(src)
    limit = SEARCH_MARGIN_MM + max([c for c in (clearance(n, n)[0] for n in set(table.values())) if c is not None], default=0.0)
    copper_of = _ForeignCopper(segments, arc_items, vias, pad_nets, root, table, unreadable, bad_pads, limit)
    checked = net_layers = 0
    sin_tol = math.sin(math.radians(angle_tol_deg))
    for (net, layer), items in sorted(segments.items()):
        if wanted is not None and net not in wanted:
            continue
        net_layers += 1
        checked += len(items)
        joints: dict[tuple[float, float], list[tuple[int, tuple[float, float]]]] = {}  # key -> (segment, its other end)
        for i, (a, b, _uid, _w) in enumerate(items):
            joints.setdefault(_key(a), []).append((i, b))
            joints.setdefault(_key(b), []).append((i, a))
        blocked = stops.get((net, layer), set()) | {_key(at) for vnet, at, _size in vias if vnet == net}

        for i, (a, b, uid, _w) in enumerate(items):
            v = (b[0] - a[0], b[1] - a[1])
            length = math.hypot(*v)
            lo, hi = sorted((a, b))
            if length < ZERO_LENGTH_MM:
                findings.append({"net": net, "layer": layer, "kind": "zero_length", "from": list(lo), "to": list(hi), "uuids": [uid],
                                 "detail": f"length {length:.6f} mm"})
                continue
            angle = math.degrees(math.atan2(v[1], v[0])) % 180.0
            off = abs(angle - round(angle / 45.0) * 45.0)
            if off > angle_tol_deg:
                findings.append({"net": net, "layer": layer, "kind": "off_angle", "from": list(lo), "to": list(hi), "uuids": [uid],
                                 "angle_deg": round(angle, 3), "off_grid_deg": round(off, 3), "length_mm": round(length, 4),
                                 "detail": f"angle {angle:.3f} deg, {off:.3f} deg off the 45 degree grid, length {length:.4f} mm"})
            def on_pad(point: tuple[float, float], layer: str = layer) -> bool | None:
                covered = raw_geometry.pads_cover(pads, layer, point)
                if covered is None:
                    unproven.add((layer, _key(point)))
                return covered

            p0, q = _neighbour(a, i, joints, blocked, on_pad), _neighbour(b, i, joints, blocked, on_pad)
            if p0 is None or q is None:
                continue
            d1, d3 = (a[0] - p0[0], a[1] - p0[1]), (q[0] - b[0], q[1] - b[1])
            n1, n3 = math.hypot(*d1), math.hypot(*d3)
            if min(n1, n3) < ZERO_LENGTH_MM or abs(_cross(d1, d3)) > sin_tol * n1 * n3:
                continue  # a zero-length neighbour has no direction, or S1 and S3 are not parallel
            side = abs(_cross(d1, v)) / n1  # distance of S3's line from S1's line
            if abs(_cross(d1, v)) <= sin_tol * n1 * length or side >= jog_max_mm:
                continue  # S2 runs along S1 (no step), or the offset is not small
            kind = "jog" if d1[0] * d3[0] + d1[1] * d3[1] > 0 else "hook"
            item = {"net": net, "layer": layer, "kind": kind, "from": list(lo), "to": list(hi), "uuids": [items[i][2]],
                    "offset_mm": round(side, 4), "detail": f"offset {side:.4f} mm"}
            if kind == "jog":
                w1, w3 = _joint_width(items, joints, a, i), _joint_width(items, joints, b, i)
                u1, u3 = (d1[0] / n1, d1[1] / n1), (d3[0] / n3, d3[1] / n3)
                pieces = [("first", p0, _foot(p0, u1, q), w1), ("third", _foot(q, u3, p0), q, w3)]
                item["straight_piece"] = _best([copper_of.measure(net, layer, s, e, w, clearance) | {"on_line_of": side_name}
                                                for side_name, s, e, w in pieces])
                item.update(copper_of.bundle(net, layer, item["straight_piece"], clearance))
            findings.append(item)
    for f in findings:
        f["line"] = _line(f["net"], f["layer"], f["kind"], tuple(f["from"]), tuple(f["to"]), f["detail"])
    findings.sort(key=lambda f: f["line"])

    reasons: list[str] = []
    if len(unreadable) > bad_pads:
        reasons.append(f"{len(unreadable) - bad_pads} track or via item(s) could not be read (see unreadable)")
    if bad_pads:
        reasons.append(f"{bad_pads} pad(s) whose net could not be read (see unreadable)")
    if arcs:
        reasons.append(f"{arcs} arc(s) are not analysed (a curve has no direction); jogs made with an arc are not found")
    if unknown:
        reasons.append(f"net(s) not on the board: {unknown}")
    if unproven:
        reasons.append(f"{len(unproven)} joint(s) lie near a pad whose copper outline on that layer is not proven "
                       "(custom, trapezoid, chamfered, padstack, a second drill or unresolved layers); each is cut, so a jog there is not found")
    if not net_layers:
        status = "incomplete" if unreadable else "nothing_checked"
    elif findings:
        status = "findings"
    else:
        status = "incomplete" if reasons else "none_found"
    if status == "findings" and reasons:
        status_note = "findings are listed; the coverage is incomplete (see incomplete_reasons)"
    else:
        status_note = None
    counts = {k: sum(1 for f in findings if f["kind"] == k) for k in ("jog", "hook", "off_angle", "zero_length")}
    result = {
        "status": status,
        **output_detail.capped("findings", findings, detail, "kind"),
        "unreadable": unreadable,
        "incomplete_reasons": reasons,
        "unknown_nets": unknown,
        "parameters": {"jog_max_mm": jog_max_mm, "angle_tol_deg": angle_tol_deg},
        "summary": {
            "segments_checked": checked,
            "net_layers_checked": net_layers,
            "arcs_not_checked": arcs,
            "coverage_complete": not reasons and bool(net_layers),
            **counts,
            "jogs_in_bundle": sum(1 for f in findings if f.get("in_bundle") is True),
        },
        "not_checked": NOT_CHECKED,
        "note": "Read-only; coordinates are the stored page frame in mm. Not a verdict on the board and not verify_board.",
    }
    if status_note:
        result["status_note"] = status_note
    return result


# --- issue 366: the straight replacement piece of a jog against foreign copper on its layer ---

_STATUS_RANK = {"free": 0, "unknown": 1, "blocked": 2}


def _width(node: Any) -> float:
    w = node.find("width")
    if w is None or not w.values:
        raise raw_geometry.RawGeometryError("no (width w)")
    return raw_geometry.num(w.values[0], "width")


def _joint_width(items: list, joints: dict, point: tuple[float, float], me: int) -> float:
    return next(items[j][3] for j, _far in joints[_key(point)] if j != me)


def _foot(origin: tuple[float, float], u: tuple[float, float], p: tuple[float, float]) -> tuple[float, float]:
    """The foot of ``p`` on the line through ``origin`` with unit direction ``u``."""
    t = (p[0] - origin[0]) * u[0] + (p[1] - origin[1]) * u[1]
    return origin[0] + t * u[0], origin[1] + t * u[1]


def _best(candidates: list[dict]) -> dict:
    return min(candidates, key=lambda c: (_STATUS_RANK[c["status"]], "refill_nets" in c, -(c["distance_mm"] if c["distance_mm"] is not None else math.inf)))


def _clearance_reader(pcb: Path) -> Any:
    """``required(net_a, net_b) -> (mm or None, reason or None)``: the larger of the board minimum and the two nets'
    net-class clearances (KiCad's resolution, ``board_rules._net_value``); None when the project or a rule is not read."""
    try:
        data, why = rule_files.load_clearances(pcb.with_suffix(".kicad_pro"))
        text, problem = board_rules._rules_text(pcb)
    except Exception as exc:  # noqa: BLE001 - an unreadable rules file leaves the clearance unknown
        data, why = None, str(exc)
    if data is None:
        said = f"the clearances of the project could not be read: {why}"
        return lambda _a, _b: (None, said)
    rules, _version, problems = dru.parse(text) if text is not None else ([], None, [])
    if problem or problems or rules:
        clearing = [r for r in rules if any(c.kind.endswith("clearance") for c in r.constraints)]
        names = ", ".join(repr(r.name) for r in (clearing or rules))
        said_rules = ("the board's .kicad_dru is not readable as KiCad loads it" if problem or problems
                      else f"the required distance may depend on a custom rule of the .kicad_dru ({names}); which applies is not resolved here")
        return lambda _a, _b: (None, said_rules)
    floor = board_rules._constraint_before(data, "min_clearance")[0] or 0.0

    def required(a: str, b: str) -> tuple[float | None, str | None]:
        try:
            values = [board_rules._net_value(data, n, "clearance")[0] for n in (a, b)]
        except Exception as exc:  # noqa: BLE001 - an unsupported net-class pattern
            return None, f"net class not resolved: {exc}"
        if None in values:
            return None, "a net class defines no clearance"
        return max(floor, *values), None

    return required


_CELL_MM = 2.0
SEARCH_MARGIN_MM = 1.0  # distance_mm is measured up to the largest clearance plus this; farther copper is not looked at


class _Grid:
    """Items by bounding box in square cells, so a piece only looks at what may lie near it."""

    def __init__(self) -> None:
        self.cells: dict[tuple[int, int], list[int]] = {}
        self.items: list[tuple[tuple[float, float, float, float], Any]] = []
        self.everywhere: list[Any] = []  # items with no known bound: near every box

    def add(self, box: tuple[float, float, float, float], item: Any) -> None:
        if not all(map(math.isfinite, box)):
            self.everywhere.append(item)
            return
        k = len(self.items)
        self.items.append((box, item))
        for cx in range(math.floor(box[0] / _CELL_MM), math.floor(box[2] / _CELL_MM) + 1):
            for cy in range(math.floor(box[1] / _CELL_MM), math.floor(box[3] / _CELL_MM) + 1):
                self.cells.setdefault((cx, cy), []).append(k)

    def near(self, box: tuple[float, float, float, float]) -> list[Any]:
        seen: set[int] = set()
        out = list(self.everywhere)
        for cx in range(math.floor(box[0] / _CELL_MM), math.floor(box[2] / _CELL_MM) + 1):
            for cy in range(math.floor(box[1] / _CELL_MM), math.floor(box[3] / _CELL_MM) + 1):
                for k in self.cells.get((cx, cy), ()):
                    b, item = self.items[k]
                    if k not in seen and b[0] <= box[2] and box[0] <= b[2] and b[1] <= box[3] and box[1] <= b[3]:
                        seen.add(k)
                        out.append(item)
        return out


def _box(points: list, grow: float) -> tuple[float, float, float, float]:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs) - grow, min(ys) - grow, max(xs) + grow, max(ys) + grow


class _ForeignCopper:
    """Copper of other nets per layer, from the raw tokens ``find_track_jogs`` read, plus the saved zone fills, indexed
    once per call by each item's full copper box (pad: its reach circle; arc: the circle about its mid point)."""

    def __init__(self, segments: dict, arcs: list, vias: list, pads: list, root: Any, table: dict, unreadable: list[str],
                 bad_pads: int, limit: float) -> None:
        self.limit = limit
        self.reasons_always: list[str] = []
        if len(unreadable) > bad_pads:
            self.reasons_always.append("track or via item(s) could not be read (see unreadable)")
        if bad_pads:
            self.reasons_always.append("pad(s) whose net could not be read (see unreadable)")
        self.bad_fill_layers: set[str] = set()
        self.grids: dict[str | None, _Grid] = {}  # layer -> grid; None: every layer (vias)
        self.fills: list[tuple[list, dict[int, list]]] = []  # ring, edges by y band (for the inside test)

        def grid(layer: str | None) -> _Grid:
            return self.grids.setdefault(layer, _Grid())

        for (onet, layer), items in segments.items():
            for a, b, _u, w in items:
                grid(layer).add(_box([a, b], w / 2), ("track", onet, (a, b, w)))
        for onet, layer, a, m, b, w in arcs:
            r = max(math.dist(m, a), math.dist(m, b)) + w / 2  # shortcut: holds for an arc under 180 degrees, the track case
            grid(layer).add(_box([m], r), ("arc", onet, (a, m, b, w)))
        for onet, at, size in vias:
            if math.isnan(size):
                self.reasons_always.append("a via without a readable (size) is on the board")
            else:
                grid(None).add(_box([at], size / 2), ("via", onet, (at, size)))
        for onet, pad in pads:
            grid(None).add(_box([raw_geometry.front_centre(pad)], raw_geometry.pad_reach(pad)), ("pad", onet, pad))
        zone_nodes = [z for z in root.children if not z.is_atom and z.name == "zone"]
        zone_nodes += [z for fp in root.children if not fp.is_atom and fp.name == "footprint"
                       for z in fp.children if not z.is_atom and z.name == "zone"]
        for z in zone_nodes:
            try:
                net: str | None = raw_geometry.net_name(z, table)
            except raw_geometry.RawGeometryError:
                net = None
            for fill in z.find_all("filled_polygon"):
                layer_node = fill.find("layer")
                layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
                try:
                    ring = [_pt_xy(xy) for xy in fill.find("pts").children if not xy.is_atom]
                except (raw_geometry.RawGeometryError, AttributeError):
                    ring = []
                if net is None or len(ring) < 3:
                    self.bad_fill_layers.add(layer)  # its extent is unknown: every piece on the layer is unknown
                    continue
                bands: dict[int, list] = {}
                k = len(self.fills)
                for i, p in enumerate(ring):
                    q = ring[(i + 1) % len(ring)]
                    grid(layer).add(_box([p, q], 0.0), ("edge", net, (p, q, k)))
                    for band in range(math.floor(min(p[1], q[1]) / _CELL_MM), math.floor(max(p[1], q[1]) / _CELL_MM) + 1):
                        bands.setdefault(band, []).append((p, q))
                self.fills.append((ring, bands))
                grid(layer).add(_box(ring, 0.0), ("fill", net, k))

    def _inside(self, k: int, point: tuple[float, float]) -> bool:
        """Even-odd ray cast to +x over the fill's edges in the point's y band only."""
        inside = False
        for (x1, y1), (x2, y2) in self.fills[k][1].get(math.floor(point[1] / _CELL_MM), ()):
            if (y1 > point[1]) != (y2 > point[1]) and point[0] < (x2 - x1) * (point[1] - y1) / (y2 - y1) + x1:
                inside = not inside
        return inside

    def bundle(self, net: str, layer: str, piece: dict, required: Any) -> dict:
        """report_track_bundles' neighbour test (its default pitch and angle) between the straight piece and each foreign
        track on the layer at or beyond the pair's clearance (edge to edge; above 0 when the clearance is unknown): a track
        the piece would cross or crowd is what blocks it, not a neighbour. With none found, an unreadable track or a foreign
        arc within the pitch leaves it unknown."""
        s, e = sorted((tuple(piece["from"]), tuple(piece["to"])))
        pitch = track_bundles.DEFAULT_MAX_PITCH_MM
        sin_tol = math.sin(math.radians(track_bundles.DEFAULT_PARALLEL_TOL_DEG))
        best: dict[str, float] = {}
        arc_near = False
        for kind, onet, data in self.grids[layer].near(_box([s, e], pitch)) if layer in self.grids else ():
            if onet == net:
                continue
            if kind == "arc":
                arc_near = True
            elif kind == "track":
                a, b = sorted(data[:2])
                d = track_bundles.centre_distance(s, e, a, b, sin_tol)
                if d is None or d > pitch or d >= best.get(onet, math.inf):
                    continue
                edge = shape_distance([s, e], False, [a, b], False) - piece["width_mm"] / 2 - data[2] / 2
                if edge > 0 and edge >= (required(net, onet)[0] or 0.0) - 1e-9:
                    best[onet] = d
        found = [{"net": n, "distance_mm": round(best[n], 4)} for n in sorted(best)]
        out: dict[str, Any] = {"in_bundle": bool(found), "bundle_neighbours": found}
        why = [r for r in self.reasons_always if r.startswith("track")] + (["a foreign arc lies within the pitch (arcs are not analysed)"]
                                                                          if arc_near else [])
        if not found and why:
            out.update(in_bundle=None, in_bundle_reason="; ".join(why))
        return out

    def measure(self, net: str, layer: str, s: tuple, e: tuple, width: float, required: Any) -> dict:
        found: list[tuple[float, str, str]] = []  # (copper edge distance, label, other net)
        reasons: list[str] = list(self.reasons_always)
        if layer in self.bad_fill_layers:
            reasons.append("a zone fill on the layer could not be read")
        half = width / 2
        box = _box([s, e], half + self.limit)
        near = [x for key in (layer, None) if key in self.grids for x in self.grids[key].near(box)]

        def bound(lower: float, label: str, other: str) -> None:
            if lower < (required(net, other)[0] or math.inf):
                reasons.append(f"{label}: its outline is not measured here and may lie closer than the clearance")

        for kind, onet, data in near:
            if onet == net:
                continue
            if kind == "track":
                a, b, w = data
                found.append((shape_distance([s, e], False, [a, b], False) - half - w / 2, f"track {onet}", onet))
            elif kind == "arc":
                a, m, b, w = data
                bound(point_segment_distance(m, s, e) - max(math.dist(m, a), math.dist(m, b)) - half - w / 2, f"arc {onet}", onet)
            elif kind == "via":
                at, size = data
                found.append((point_segment_distance(at, s, e) - half - size / 2, f"via {onet}", onet))
            elif kind == "pad":
                d = _pad_distance(data, layer, s, e)
                if isinstance(d, tuple):
                    bound(d[0] - half, f"pad {onet or '(no net)'}", onet)
                elif d is not None:
                    found.append((d - half, f"pad {onet or '(no net)'}", onet))
            elif kind == "edge":
                p, q, _k = data
                found.append((shape_distance([s, e], False, [p, q], False) - half, f"zone fill {onet}", onet))
            elif kind == "fill" and self._inside(data, s):
                found.append((0.0, f"zone fill {onet}", onet))

        out: dict[str, Any] = {"from": [round(v, 4) for v in s], "to": [round(v, 4) for v in e], "width_mm": width,
                               "distance_mm": None, "nearest": None, "required_mm": None}
        hits: list[tuple[float, str, str]] = []  # what the piece runs into or too near
        for d, label, onet in found:
            need, why = required(net, onet)
            if why:
                reasons.append(why)
            if d <= 0 or (need is not None and d < need - 1e-9):
                hits.append((d, label, onet))
        hard = [h for h in hits if not h[1].startswith("zone fill ")]
        refill = sorted({h[2] or "(no net)" for h in hits}) if hits and not hard else []
        if refill:  # a refill would draw these fills back: not a block, and not free either until it is done and checked
            reasons.append(f"the piece runs into or too near the stored zone fill of net(s) {', '.join(refill)}; a refill would draw "
                           "that fill back around it, so it is not free until a refill and a check")
            out["refill_nets"] = refill
        if found:
            d, label, onet = min(hard or found)
            out.update(distance_mm=round(max(d, 0.0), 4), nearest=label, required_mm=required(net, onet)[0])
        else:
            need, why = required(net, net)
            out["required_mm"] = need
            reasons += [why] if why else []
        status = "blocked" if hard else "unknown" if reasons else "free"
        out.update(status=status, meets_clearance={"free": True, "blocked": False}.get(status), reasons=sorted(set(reasons)))
        return out


def _pt_xy(node: Any) -> tuple[float, float]:
    if node.name != "xy" or len(node.values) < 2:
        raise raw_geometry.RawGeometryError(f"({node.name} ...) in a zone fill")
    return raw_geometry.num(node.values[0], "xy"), raw_geometry.num(node.values[1], "xy")


def _pad_distance(pad: Any, layer: str, s: tuple, e: tuple) -> float | tuple[float] | None:
    """Edge distance from the centreline ``s``-``e`` to the pad's copper on ``layer``; None when the pad has no copper
    there; a one-tuple ``(lower bound,)`` when its outline is not proven (``raw_geometry.pad_outline``), minus infinity
    for a pad whose copper is not measured. A ring that a second drill takes counts: KiCad keeps foreign copper off it."""
    try:
        if layer not in pad._on_copper("pad"):
            return None
        outline = raw_geometry.pad_outline(pad, pad.whole().copper_on(layer))
    except raw_geometry.RawGeometryError:
        outline = None
    if outline is None:
        return (point_segment_distance(raw_geometry.front_centre(pad), s, e) - raw_geometry.pad_reach(pad),)
    centre, hx, hy, r = outline
    if hx == hy == 0:
        return point_segment_distance(centre, s, e) - r
    ends = [raw_geometry.pad_local(pad, centre, p) for p in (s, e)]
    return shape_distance(ends, False, [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)], True) - r
