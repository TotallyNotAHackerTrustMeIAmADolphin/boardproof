"""Track ends that just miss their target, and short off-angle pieces, as a sorted diff-able text list (GitHub issue 306).

Read-only. Every figure comes from the raw ``(start)``, ``(end)``, ``(at)`` and ``(layer)`` tokens (``raw_geometry`` for
net names, pad positions and ``pad_covers``), never from a ``kicad_tools`` convenience property. Coordinates are the
stored ones (page frame, mm, y down).

* ``near_miss``: a segment end of a net and layer that lies more than 0 and at most ``max_miss_mm`` away from a target
  of the same net: another track end on the same layer, a via centre (a via links every layer; spans are not read) or
  a pad centre (its ``(at)``) where the pad's copper on that layer covers the end. Such an end is off the grid the rest
  of the track uses; a snap would move it onto the target. A pair of track ends is listed once.
* ``short_off_angle``: a segment not at a multiple of 45 degrees within ``angle_tol_deg`` and shorter than
  ``short_piece_mm``: the tiny step or zigzag piece that ``find_track_jogs`` lists among all off-angle segments.

P9: an arc (not analysed), an unreadable track or via, a pad near an end whose copper on that layer is not proven, or a
named net that is not on the board makes the result ``incomplete``; findings found anyway stay listed. Not a verdict on
the board and not ``verify_board``. Writing a snap is out of scope here.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from boardproof import output_detail, raw_geometry, track_merge, write_layer
from boardproof.track_jogs import ZERO_LENGTH_MM, _error, _fmt, _pt, _valid_number

DEFAULT_MAX_MISS_MM = 0.01
MAX_MAX_MISS_MM = 0.1
DEFAULT_SHORT_PIECE_MM = 0.2
MAX_SHORT_PIECE_MM = 10.0
DEFAULT_ANGLE_TOL_DEG = 0.5
MAX_ANGLE_TOL_DEG = 5.0
MIN_MISS_MM = 5e-7  # KiCad stores whole nanometres: anything closer is the same point
# KiCad connects two items when their copper shapes collide (ItemsTouchOnLayer, pcbnew/connectivity/connectivity_algo.cpp,
# KiCad master 261e1b1): a track end within half its width of the target is connected copper. Below this a miss is
# rounding: counted in summary.rounding_misses, not listed (coordinator decision, issue 366).
ROUNDING_MM = 0.001

_JOINTS_NOTE = ("All such joints of the board, whatever nets says. They are no misses: status and findings do not count them. "
                "propose_track_cleanup merges them, except those with not_merged.")

NOT_CHECKED = [
    "Arcs are not analysed: their ends are neither checked nor targets, and a board with an arc is incomplete.",
    "Targets are track ends, via centres and pad (at) centres of the same net; a track end near a segment's interior "
    "(a T junction) or near another net's item is not a miss here.",
    "Via layer spans are not read: a via is a target on every layer.",
    "Not a verdict on the board and not verify_board; nothing is written (a snap is a separate step).",
]


def find_track_end_misses(
    pcb_path: str | Path,
    nets: list[str] | None = None,
    max_miss_mm: float = DEFAULT_MAX_MISS_MM,
    short_piece_mm: float = DEFAULT_SHORT_PIECE_MM,
    angle_tol_deg: float = DEFAULT_ANGLE_TOL_DEG,
    detail: bool = False,
    *,
    board_root: Any = None,
) -> dict:
    """``board_root``: the raw tree of ``pcb_path`` when the caller has read it; it is only read."""
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if not _valid_number(max_miss_mm, 0.0, MAX_MAX_MISS_MM, low_open=True):
        return _error(f"max_miss_mm must be a finite number above 0 and at most {MAX_MAX_MISS_MM}")
    if not _valid_number(short_piece_mm, 0.0, MAX_SHORT_PIECE_MM, low_open=True):
        return _error(f"short_piece_mm must be a finite number above 0 and at most {MAX_SHORT_PIECE_MM}")
    if not _valid_number(angle_tol_deg, 0.0, MAX_ANGLE_TOL_DEG, low_open=True):
        return _error(f"angle_tol_deg must be a finite number above 0 and at most {MAX_ANGLE_TOL_DEG}")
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
                if net:
                    pads.append((net, f"{fp.reference or '?'}.{pad.number or '?'}", pad))
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    if not board_copper:
        return _error("the board has no (layers ...) table, so its copper layers are unknown")
    copper = {name for name, _user in board_copper}

    unreadable: list[str] = []
    segments: dict[tuple[str, str], list[tuple[tuple[float, float], tuple[float, float], str]]] = {}
    vias: dict[str, list[tuple[float, float]]] = {}
    arcs = 0
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc", "via"):
            continue
        uid = raw_geometry.direct_uuid(node) or "no uuid"
        try:
            net = raw_geometry.net_name(node, table)
            if node.name == "via":
                vias.setdefault(net, []).append(_pt(node, "at"))
                continue
            if node.name == "arc":
                arcs += 1
                continue
            layer_node = node.find("layer")
            layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
            if layer not in copper:
                raise raw_geometry.RawGeometryError(f"layer {layer!r} is not a copper layer of the board")
            segments.setdefault((net, layer), []).append((_pt(node, "start"), _pt(node, "end"), uid))
        except raw_geometry.RawGeometryError as exc:
            unreadable.append(f"{node.name} {uid}: {exc}")
    declared = set(table.values()) | {n for n, _layer in segments}
    unknown = sorted(set(nets or []) - declared)

    findings: list[dict] = []
    unproven: list[str] = []
    checked = net_layers = 0
    for (net, layer), items in sorted(segments.items()):
        if nets is not None and net not in nets:
            continue
        net_layers += 1
        checked += len(items)
        ends = [(p, i, uid) for i, (a, b, uid) in enumerate(items) for p in (a, b)]
        pairs: dict[tuple, dict] = {}  # one line per pair of points, however many segments share them
        joined = {tuple(sorted((a, b))) for a, b, _uid in items}  # two points one segment joins are never a miss
        for k, (p, i, uid) in enumerate(ends):
            for q, j, other in ends[k + 1:]:
                d = math.dist(p, q)
                lo, hi = sorted((p, q))
                if j != i and MIN_MISS_MM < d <= max_miss_mm and (lo, hi) not in joined:
                    item = pairs.setdefault((lo, hi), _miss(net, layer, lo, hi, "track_end", d, []))
                    item["uuids"] = sorted(set(item["uuids"]) | {uid, other})
            for at in vias.get(net, []):
                d = math.dist(p, at)
                if MIN_MISS_MM < d <= max_miss_mm:
                    findings.append(_miss(net, layer, p, at, "via", d, [uid]))
            for pnet, label, pad in pads:
                d = math.dist(p, pad.at_mm)
                if pnet != net or not MIN_MISS_MM < d <= max_miss_mm:
                    continue
                covered = raw_geometry.pad_covers(pad, layer, p)
                if covered is None:
                    unproven.append(f"{net} {layer} {_fmt(p)} near pad {label}")
                elif covered:
                    findings.append(_miss(net, layer, p, pad.at_mm, f"pad {label}", d, [uid]))
        findings.extend(pairs.values())
        for a, b, uid in items:
            length = math.dist(a, b)
            if length < ZERO_LENGTH_MM or length >= short_piece_mm:
                continue
            angle = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])) % 180.0
            off = abs(angle - round(angle / 45.0) * 45.0)
            if off > angle_tol_deg:
                lo, hi = sorted((a, b))
                findings.append({"net": net, "layer": layer, "kind": "short_off_angle", "from": list(lo), "to": list(hi),
                                 "uuids": [uid], "length_mm": round(length, 4), "angle_deg": round(angle, 3),
                                 "off_grid_deg": round(off, 3),
                                 "detail": f"length {length:.4f} mm, angle {angle:.3f} deg, {off:.3f} deg off the 45 degree grid"})
    rounding = [f for f in findings if f["kind"] == "near_miss" and f["distance_mm"] < ROUNDING_MM]
    findings = [f for f in findings if not (f["kind"] == "near_miss" and f["distance_mm"] < ROUNDING_MM)]
    for f in findings:
        f["line"] = f"{f['net'] or '(no net)'}\t{f['layer']}\t{f['kind']}\t{_fmt(tuple(f['from']))} -> {_fmt(tuple(f['to']))}\t{f['detail']}"
    findings.sort(key=lambda f: f["line"])

    reasons: list[str] = []
    if unreadable:
        reasons.append(f"{len(unreadable)} track or via item(s) could not be read (see unreadable)")
    if arcs:
        reasons.append(f"{arcs} arc(s) are not analysed; a miss at an arc end is not found")
    if unknown:
        reasons.append(f"net(s) not on the board: {unknown}")
    if unproven:
        reasons.append(f"{len(unproven)} track end(s) lie near a pad centre whose copper on that layer is not proven: {unproven}")
    if not net_layers:
        status = "incomplete" if unreadable else "nothing_checked"
    elif findings:
        status = "findings"
    else:
        status = "incomplete" if reasons else "none_found"
    try:
        joints = track_merge.joint_field(track_merge.joints(root), _JOINTS_NOTE)
    except Exception as exc:  # noqa: BLE001 - what cannot be read is incomplete, never "no joint"
        joints = track_merge.joint_field(None, "", f"the joints could not be read: {exc}")
    result = {
        "status": status,
        **output_detail.capped("findings", findings, detail, "kind"),
        "unreadable": unreadable,
        "incomplete_reasons": reasons,
        "unknown_nets": unknown,
        "parameters": {"rounding_mm": ROUNDING_MM, "max_miss_mm": max_miss_mm, "short_piece_mm": short_piece_mm, "angle_tol_deg": angle_tol_deg},
        "summary": {
            "segments_checked": checked,
            "net_layers_checked": net_layers,
            "arcs_not_checked": arcs,
            "rounding_misses": len(rounding),
            "coverage_complete": not reasons and bool(net_layers),
            **{k: sum(1 for f in findings if f["kind"] == k) for k in ("near_miss", "short_off_angle")},
        },
        "collinear_joints": joints,
        "not_checked": NOT_CHECKED,
        "note": "Read-only; coordinates are the stored page frame in mm. Not a verdict on the board and not verify_board.",
    }
    if status == "findings" and reasons:
        result["status_note"] = "findings are listed; the coverage is incomplete (see incomplete_reasons)"
    return result


def _miss(net: str, layer: str, end: tuple, target: tuple, what: str, d: float, uuids: list[str]) -> dict:
    return {"net": net, "layer": layer, "kind": "near_miss", "from": list(end), "to": list(target), "target": what,
            "distance_mm": round(d, 6), "uuids": uuids, "detail": f"{what}, {d:.6f} mm"}
