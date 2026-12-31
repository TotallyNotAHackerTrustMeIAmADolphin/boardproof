"""Width changes on a straight run, per net and layer, as a sorted diff-able text list (GitHub issue 305).

Read-only. Every figure comes from the raw ``(start)``, ``(end)``, ``(width)`` and ``(layer)`` tokens of the board's
top-level ``(segment ...)`` nodes (``raw_geometry`` for net names and pad positions), never from a ``kicad_tools``
convenience property. Coordinates are the stored ones (page frame, mm, y down).

A width change is a joint where exactly two segments of one net and layer meet end to end, nothing else is there (no
third segment end, no segment interior passing within 2 micrometres, no via of the net, no arc end, no pad), the joint
lies between the two outer ends and at most ``straight_tol_mm`` off the line through them, and the two widths differ.
Routers leave such pieces of odd width; DRC does not report them.

The joint, pad and via rules are those of ``track_jogs`` (issue 297), whose readers this module reuses. Arcs are not
analysed: an arc end cuts a joint and a board with an arc and no finding is ``incomplete``, never ``none_found``.
With ``all_joints`` the answer has one more field, ``all_joints`` (``track_joints.width_changes``, issue 690): the width changes at bends,
branches, vias, pads and arc ends, and the length per width of each net. Nothing else in the answer changes with it.
P9: an unreadable item, a layer the board lacks or a named net that is not on the board makes the result incomplete.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from boardproof import output_detail, raw_geometry, write_layer
from boardproof.track_jogs import _error, _fmt, _key, _pt, _valid_number

DEFAULT_STRAIGHT_TOL_MM = 0.001
MAX_STRAIGHT_TOL_MM = 0.5
TOUCH_MM = 0.002  # a segment interior this close to a joint is a T junction there
SAME_WIDTH_MM = 1e-6

NOT_CHECKED = [
    "Only a joint of exactly two segments is read; a joint with a via, pad, arc end, third segment or a segment passing through it is not. "
    "A pad is there when its copper on the joint's layer covers the joint (its layers and its exact circle, oval, rect or roundrect "
    "outline with its rotation); a pad of another shape near the joint also cuts it and makes the result incomplete.",
    "A joint more than straight_tol_mm off the line through the two outer ends is not listed (a bend, not a straight run); "
    "raise straight_tol_mm (at most 0.5) to list near-straight joints.",
    "Arcs are not analysed; an arc end cuts a joint (summary.arcs_not_checked), and a result with an arc and no finding is incomplete.",
    "Whether a width is allowed (net class, fab floor, current) is not judged; only that it changes along a straight run.",
    "Not a verdict on the board and not verify_board.",
]


def _dist_to_segment(q: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    vx, vy = b[0] - a[0], b[1] - a[1]
    n2 = vx * vx + vy * vy
    t = 0.0 if n2 == 0 else max(0.0, min(1.0, ((q[0] - a[0]) * vx + (q[1] - a[1]) * vy) / n2))
    return math.dist(q, (a[0] + t * vx, a[1] + t * vy))


def find_track_width_changes(
    pcb_path: str | Path,
    nets: list[str] | None = None,
    straight_tol_mm: float = DEFAULT_STRAIGHT_TOL_MM,
    detail: bool = False,
    all_joints: bool = False,
    *,
    board_root: Any = None,
) -> dict:
    """``board_root``: the raw tree of ``pcb_path`` when the caller has read it; it is only read."""
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if not isinstance(all_joints, bool):
        return _error("all_joints must be true or false")
    if not _valid_number(straight_tol_mm, 0.0, MAX_STRAIGHT_TOL_MM, low_open=True):
        return _error(f"straight_tol_mm must be a finite number above 0 and at most {MAX_STRAIGHT_TOL_MM}")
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
    unproven = 0  # joints cut because a pad there has a copper outline that is not proven

    unreadable: list[str] = []
    segments: dict[tuple[str, str], list[tuple[tuple[float, float], tuple[float, float], float]]] = {}
    stops: dict[tuple[str, str], set] = {}
    vias: list[tuple[str, tuple[float, float]]] = []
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
                continue
            width_node = node.find("width")
            if width_node is None or not width_node.values:
                raise raw_geometry.RawGeometryError("no (width w)")
            segments.setdefault((net, layer), []).append((start, end, raw_geometry.num(width_node.values[0], "width")))
        except raw_geometry.RawGeometryError as exc:
            unreadable.append(f"{node.name} {uid}: {exc}")
    declared = set(table.values()) | {n for n, _layer in segments}
    unknown = sorted(set(nets or []) - declared)
    wanted = set(nets) if nets is not None else None

    findings: list[dict] = []
    checked = net_layers = 0
    for (net, layer), items in sorted(segments.items()):
        if wanted is not None and net not in wanted:
            continue
        net_layers += 1
        checked += len(items)
        joints: dict[tuple[float, float], list[tuple[int, tuple[float, float], tuple[float, float]]]] = {}
        for i, (a, b, _w) in enumerate(items):
            joints.setdefault(_key(a), []).append((i, a, b))
            joints.setdefault(_key(b), []).append((i, b, a))
        blocked = stops.get((net, layer), set()) | {_key(at) for vnet, at in vias if vnet == net}
        for key, here in joints.items():
            if len(here) != 2 or here[0][0] == here[1][0] or key in blocked:
                continue
            (i, q, p), (j, _q2, r) = here
            wi, wj = items[i][2], items[j][2]
            if abs(wi - wj) <= SAME_WIDTH_MM:
                continue
            span = math.dist(p, r)
            if span == 0:
                continue
            t = ((q[0] - p[0]) * (r[0] - p[0]) + (q[1] - p[1]) * (r[1] - p[1])) / span**2
            off = abs((q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])) / span
            if not 0.0 < t < 1.0 or off > straight_tol_mm:
                continue
            if any(_dist_to_segment(q, a, b) < TOUCH_MM for k, (a, b, _w) in enumerate(items) if k not in (i, j)):
                continue
            covered = raw_geometry.pads_cover(pads, layer, q)
            if covered is not False:
                unproven += covered is None
                continue
            pieces = sorted([(p, wi, math.dist(p, q)), (r, wj, math.dist(r, q))])  # from the smaller outer end: direction-free
            widths, lengths = [round(x[1], 6) for x in pieces], [round(x[2], 6) for x in pieces]
            line = (f"{net or '(no net)'}\t{layer}\t{_fmt(q)}\twidth {widths[0]:.4f} -> {widths[1]:.4f} mm"
                    f"\tlength {lengths[0]:.4f} + {lengths[1]:.4f} mm")
            findings.append({"net": net, "layer": layer, "joint": list(q), "widths_mm": widths, "lengths_mm": lengths,
                             "offset_mm": round(off, 6), "line": line})
    findings.sort(key=lambda f: f["line"])

    reasons: list[str] = []
    if unreadable:
        reasons.append(f"{len(unreadable)} track or via item(s) could not be read (see unreadable)")
    if arcs:
        reasons.append(f"{arcs} arc(s) are not analysed; a width change at an arc is not found")
    if unknown:
        reasons.append(f"net(s) not on the board: {unknown}")
    if unproven:
        reasons.append(f"{unproven} width change joint(s) lie near a pad whose copper outline on that layer is not proven "
                       "(custom, trapezoid, chamfered, padstack, a second drill or unresolved layers); each is cut, so it is not listed")
    if not net_layers:
        status = "incomplete" if unreadable else "nothing_checked"
    elif findings:
        status = "findings"
    else:
        status = "incomplete" if reasons else "none_found"
    result: dict[str, Any] = {
        "status": status,
        **output_detail.capped("findings", findings, detail, None),
        "unreadable": unreadable,
        "incomplete_reasons": reasons,
        "unknown_nets": unknown,
        "parameters": {"straight_tol_mm": straight_tol_mm},
        "summary": {
            "segments_checked": checked,
            "net_layers_checked": net_layers,
            "arcs_not_checked": arcs,
            "width_changes": len(findings),
            "coverage_complete": not reasons and bool(net_layers),
        },
        "not_checked": NOT_CHECKED,
        "note": "Read-only; coordinates are the stored page frame in mm. Not a verdict on the board and not verify_board.",
    }
    if status == "findings" and reasons:
        result["status_note"] = "findings are listed; the coverage is incomplete (see incomplete_reasons)"
    if all_joints:
        from boardproof import track_joints

        try:
            result["all_joints"] = track_joints.width_changes(root, nets, findings, detail)
        except Exception as exc:  # noqa: BLE001 - the message names the item; the findings above stand
            result["all_joints"] = {"status": "not_measured", "reason": f"{type(exc).__name__}: {exc}"}
    return result
