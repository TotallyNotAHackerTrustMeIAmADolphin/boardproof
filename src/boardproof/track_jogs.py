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

from boardproof import output_detail, raw_geometry, write_layer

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
    "The offset is measured between the two parallel lines, not from track edges; width and clearance are not read.",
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
) -> dict:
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
        root = write_layer.load(src)
        table = raw_geometry.net_table(root)
        board_copper = raw_geometry.board_copper_layers(root)
        footprints = raw_geometry.read_footprints(root)
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    if not board_copper:
        return _error("the board has no (layers ...) table, so its copper layers are unknown")
    copper = {name for name, _user in board_copper}
    pads = [p for fp in footprints for p in fp.pads]
    unproven: set = set()  # (layer, joint key) where a pad of a shape not proven may cover the joint

    unreadable: list[str] = []
    segments: dict[tuple[str, str], list[tuple[tuple[float, float], tuple[float, float], str]]] = {}
    stops: dict[tuple[str, str], set] = {}  # per net and layer: keys where a via or an arc end ends a run
    vias: list[tuple[str, tuple[float, float]]] = []  # net, at (a via is a stop on every layer of its net)
    arcs = 0
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc", "via"):
            continue
        uid = str(node.find("uuid").values[0]) if node.find("uuid") is not None and node.find("uuid").values else "no uuid"
        try:
            net = raw_geometry.net_name(node, table)
            if node.name == "via":
                vias.append((net, _pt(node, "at")))
                continue
            layer_node = node.find("layer")
            layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
            if layer not in copper:
                raise raw_geometry.RawGeometryError(f"layer {layer!r} is not a copper layer of the board")
            start, end = _pt(node, "start"), _pt(node, "end")
            if node.name == "arc":
                _pt(node, "mid")
                arcs += 1
                stops.setdefault((net, layer), set()).update((_key(start), _key(end)))
            else:
                segments.setdefault((net, layer), []).append((start, end, uid))
        except raw_geometry.RawGeometryError as exc:
            unreadable.append(f"{node.name} {uid}: {exc}")
    declared = set(table.values()) | {n for n, _layer in segments}
    unknown = sorted(set(nets or []) - declared)
    wanted = set(nets) if nets is not None else None

    findings: list[dict] = []
    checked = net_layers = 0
    sin_tol = math.sin(math.radians(angle_tol_deg))
    for (net, layer), items in sorted(segments.items()):
        if wanted is not None and net not in wanted:
            continue
        net_layers += 1
        checked += len(items)
        joints: dict[tuple[float, float], list[tuple[int, tuple[float, float]]]] = {}  # key -> (segment, its other end)
        for i, (a, b, _uid) in enumerate(items):
            joints.setdefault(_key(a), []).append((i, b))
            joints.setdefault(_key(b), []).append((i, a))
        blocked = stops.get((net, layer), set()) | {_key(at) for vnet, at in vias if vnet == net}

        for i, (a, b, uid) in enumerate(items):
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
            findings.append({"net": net, "layer": layer, "kind": kind, "from": list(lo), "to": list(hi), "uuids": [items[i][2]],
                             "offset_mm": round(side, 4), "detail": f"offset {side:.4f} mm"})
    for f in findings:
        f["line"] = _line(f["net"], f["layer"], f["kind"], tuple(f["from"]), tuple(f["to"]), f["detail"])
    findings.sort(key=lambda f: f["line"])

    reasons: list[str] = []
    if unreadable:
        reasons.append(f"{len(unreadable)} track or via item(s) could not be read (see unreadable)")
    if arcs:
        reasons.append(f"{arcs} arc(s) are not analysed (a curve has no direction); jogs made with an arc are not found")
    if unknown:
        reasons.append(f"net(s) not on the board: {unknown}")
    if unproven:
        reasons.append(f"{len(unproven)} joint(s) lie near a pad whose copper outline on that layer is not proven "
                       "(custom, trapezoid, chamfered, padstack or unresolved layers); each is cut, so a jog there is not found")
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
        },
        "not_checked": NOT_CHECKED,
        "note": "Read-only; coordinates are the stored page frame in mm. Not a verdict on the board and not verify_board.",
    }
    if status_note:
        result["status_note"] = status_note
    return result
