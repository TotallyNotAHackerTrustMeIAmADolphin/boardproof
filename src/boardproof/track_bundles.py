"""Track bundles: parallel tracks of different nets laid close together, per layer, as sorted diff-able text (GitHub issue 313).

Read-only. Every figure comes from the raw ``(start)``, ``(end)`` and ``(layer)`` tokens of the board's top-level
``(segment ...)`` nodes (``raw_geometry`` for the net names), never from a ``kicad_tools`` convenience property.
Coordinates are the stored ones (page frame, mm, y down); a direction is the angle from +x, 0 to 180 degrees.

Two segments are neighbours when they lie on one layer, belong to different nets, are parallel within
``parallel_tol_deg``, overlap along their direction and their centrelines are at most ``max_pitch_mm`` apart. A bundle is
a connected group of neighbours. Per bundle:

* ``pitch_*_mm``: median, min and max centre-to-centre spacing over the neighbour pairs with no other member between them.
* ``overlap_mm``: the length along the bundle direction where at least one neighbour pair overlaps.
* ``uneven_pitch``: a bundle with three or more tracks (two or more pitches) whose largest and smallest pitch differ by more
  than ``pitch_spread_tol_mm``; a pair is never uneven.
* ``target_pitch_mm``: the members' common width plus the clearance of their nets (the largest net class clearance of the
  bundle's nets from the ``.kicad_pro``, at least the board minimum); None when the widths differ, a width or the project
  cannot be read (a value of a wrong JSON type or a clearance KiCad does not apply as written counts as that), or a ``.kicad_dru`` exists (custom rules are not read). Never guessed.
* ``outliers``: segments of other nets that run the same way and overlap a member along the direction, at a distance above
  ``max_pitch_mm`` and at most ``outlier_max_mm`` from the nearest such member: candidates to join.

Arcs are not analysed (counted in ``summary.arcs_not_checked``). An arc, an unreadable segment, a missing or non-copper layer
or a missing ``(net ...)`` makes the result ``incomplete`` when nothing was found and ``coverage_complete`` false when
something was. Not a verdict on the board and not ``verify_board``.
"""

from __future__ import annotations

import math
import statistics
from pathlib import Path
from typing import Any

from boardproof import board_rules, raw_geometry, rule_files, write_layer
from boardproof.critical_nets import _f, _parallel_interval, _pt, _union, _width

DEFAULT_MAX_PITCH_MM = 1.0
DEFAULT_PARALLEL_TOL_DEG = 1.0
DEFAULT_OUTLIER_MAX_MM = 3.0
DEFAULT_PITCH_SPREAD_TOL_MM = 0.05
MAX_PITCH_SPREAD_TOL_MM = 5.0
MAX_DISTANCE_MM = 20.0
MAX_PARALLEL_TOL_DEG = 10.0
ZERO_LENGTH_MM = 1e-3
_BOX_SLACK_MM = 1e-3  # above any rounding of the neighbour test

NOT_CHECKED = [
    "Arcs are not analysed (summary.arcs_not_checked); a result with an arc and no bundle is incomplete.",
    "The pitch is the centreline spacing, not a gap between copper edges. Only target_pitch_mm reads widths and the "
    ".kicad_pro net class clearances; custom rules in a .kicad_dru are not read (target_pitch_mm is then null).",
    "Only straight segments count: a bundle that bends is listed as one bundle per straight direction.",
    "Pads, vias and zones are not read.",
    "Not a verdict on the board and not verify_board.",
]


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason}


def _valid(value: Any, high: float, low: float = 0.0) -> bool:
    ok = not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
    return ok and low < value <= high


def _offset(p: tuple[float, float], a: tuple[float, float], u: tuple[float, float]) -> float:
    """Signed distance of ``p`` from the line through ``a`` along the unit vector ``u``."""
    return (p[0] - a[0]) * -u[1] + (p[1] - a[1]) * u[0]


def _proj(p: tuple[float, float], u: tuple[float, float]) -> float:
    return p[0] * u[0] + p[1] * u[1]


def centre_distance(a: tuple, b: tuple, c: tuple, d: tuple, sin_tol: float) -> float | None:
    """The bundle neighbour measure: distance of ``c``-``d``'s midpoint from the line ``a``-``b`` when the two are
    parallel within ``sin_tol`` and overlap along it, else None (also used by ``track_jogs``, issue 372)."""
    if _parallel_interval((a, b), (c, d), sin_tol) is None:
        return None
    length = math.dist(a, b)
    u = ((b[0] - a[0]) / length, (b[1] - a[1]) / length)
    return abs(_offset(((c[0] + d[0]) / 2, (c[1] + d[1]) / 2), a, u))


def _candidates(segs: list[dict], sin_tol: float, max_mm: float) -> Any:
    """For each segment, in order, the later ones (ascending) that ``centre_distance`` can put within ``max_mm`` of it;
    a superset (issue 877). The distance is that of the other segment's midpoint, so a point of it beside this one may
    lie farther out, by half the other's length times the sine of the angle: each box grows by that and ``max_mm``."""
    from shapely import STRtree, box

    def bounds(s: dict, grow: float) -> Any:
        (ax, ay), (bx, by) = s["a"], s["b"]
        return box(min(ax, bx) - grow, min(ay, by) - grow, max(ax, bx) + grow, max(ay, by) + grow)

    tree = STRtree([bounds(s, max_mm + s["len"] * sin_tol / 2 + _BOX_SLACK_MM) for s in segs])
    for i, s in enumerate(segs):
        yield i, sorted(j for j in tree.query(bounds(s, 0.0)).tolist() if j > i)


def _root(parent: list[int], i: int) -> int:
    while parent[i] != i:
        parent[i] = parent[parent[i]]
        i = parent[i]
    return i


def _target_pitch(src: Path, widths: set, nets: list[str]) -> float | None:
    """Common width plus the clearance KiCad applies between the nets, or None when any part is not read."""
    if len(widths) != 1 or None in widths or src.with_suffix(".kicad_dru").exists():
        return None
    data, _why = rule_files.load_clearances(src.with_suffix(".kicad_pro"))
    if data is None:  # missing, unreadable, a wrong type, or clearances KiCad is not shown to apply
        return None
    try:
        clearances = [board_rules._net_value(data, net, "clearance")[0] for net in nets]
        board_min = board_rules._constraint_before(data, "min_clearance")[0] or 0.0
    except Exception:  # noqa: BLE001 - an unsupported net class pattern: no target
        return None
    if any(c is None for c in clearances):
        return None
    return round(next(iter(widths)) + max(*clearances, board_min), 4)


def _label(net: str) -> str:
    return net or "(no net)"


def report_track_bundles(
    pcb_path: str | Path,
    max_pitch_mm: float = DEFAULT_MAX_PITCH_MM,
    parallel_tol_deg: float = DEFAULT_PARALLEL_TOL_DEG,
    outlier_max_mm: float = DEFAULT_OUTLIER_MAX_MM,
    pitch_spread_tol_mm: float = DEFAULT_PITCH_SPREAD_TOL_MM,
    *,
    board_root: Any = None,
) -> dict:
    """``board_root``: the raw tree of ``pcb_path`` when the caller has read it; it is only read."""
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if not _valid(max_pitch_mm, MAX_DISTANCE_MM):
        return _error(f"max_pitch_mm must be a finite number above 0 and at most {MAX_DISTANCE_MM}")
    if not _valid(parallel_tol_deg, MAX_PARALLEL_TOL_DEG):
        return _error(f"parallel_tol_deg must be a finite number above 0 and at most {MAX_PARALLEL_TOL_DEG}")
    if not _valid(outlier_max_mm, MAX_DISTANCE_MM, low=max_pitch_mm):
        return _error(f"outlier_max_mm must be a finite number above max_pitch_mm and at most {MAX_DISTANCE_MM}")
    if not _valid(pitch_spread_tol_mm, MAX_PITCH_SPREAD_TOL_MM):
        return _error(f"pitch_spread_tol_mm must be a finite number above 0 and at most {MAX_PITCH_SPREAD_TOL_MM}")
    try:
        root = write_layer.load(src) if board_root is None else board_root
        table = raw_geometry.net_table(root)
        board_copper = raw_geometry.board_copper_layers(root)
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    if not board_copper:
        return _error("the board has no (layers ...) table, so its copper layers are unknown")
    copper = {name for name, _user in board_copper}

    unreadable: list[str] = []
    arcs = zero = 0
    by_layer: dict[str, list[dict]] = {}
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc"):
            continue
        uid = str(node.find("uuid").values[0]) if node.find("uuid") is not None and node.find("uuid").values else "no uuid"
        try:
            if node.find("net") is None:
                raise raw_geometry.RawGeometryError("no (net ...)")
            net = raw_geometry.net_name(node, table)
            layer_node = node.find("layer")
            layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
            if layer not in copper:
                raise raw_geometry.RawGeometryError(f"layer {layer!r} is not a copper layer of the board")
            a, b = sorted((_pt(node, "start"), _pt(node, "end")))
            if node.name == "arc":
                _pt(node, "mid")
                arcs += 1
                continue
        except raw_geometry.RawGeometryError as exc:
            unreadable.append(f"{node.name} {uid}: {exc}")
            continue
        try:
            width: float | None = _width(node)
        except raw_geometry.RawGeometryError:
            width = None  # only the target pitch needs it; it becomes None there
        length = math.dist(a, b)
        if length < ZERO_LENGTH_MM:
            zero += 1  # no direction
            continue
        angle = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])) % 180.0
        by_layer.setdefault(layer, []).append({"net": net, "a": a, "b": b, "len": length, "width": width, "angle": angle})

    sin_tol = math.sin(math.radians(parallel_tol_deg))
    bundles: list[dict] = []
    checked = sum(len(v) for v in by_layer.values())
    for layer, segs in sorted(by_layer.items()):
        segs.sort(key=lambda s: (s["a"], s["b"], s["net"]))  # file order never changes an index-dependent choice
        # parallel pairs (any nets) with their centre distance
        near: dict[int, list[tuple[int, float]]] = {i: [] for i in range(len(segs))}
        for i, later in _candidates(segs, sin_tol, outlier_max_mm):
            s = segs[i]
            for j in later:
                t = segs[j]
                if s["net"] == t["net"]:
                    continue
                d = centre_distance(s["a"], s["b"], t["a"], t["b"], sin_tol)
                if d is not None and d <= outlier_max_mm:
                    near[i].append((j, d))
                    near[j].append((i, d))
        parent = list(range(len(segs)))

        for i, pairs in near.items():
            for j, d in pairs:
                if d <= max_pitch_mm:
                    parent[_root(parent, i)] = _root(parent, j)
        groups: dict[int, list[int]] = {}
        for i in range(len(segs)):
            groups.setdefault(_root(parent, i), []).append(i)
        for members in groups.values():
            nets = sorted({segs[i]["net"] for i in members})
            if len(nets) < 2:
                continue
            ref = segs[max(members, key=lambda i: (segs[i]["len"], -i))]
            u = ((ref["b"][0] - ref["a"][0]) / ref["len"], (ref["b"][1] - ref["a"][1]) / ref["len"])
            off = {i: _offset(((segs[i]["a"][0] + segs[i]["b"][0]) / 2, (segs[i]["a"][1] + segs[i]["b"][1]) / 2), ref["a"], u)
                   for i in members}
            span = {i: tuple(sorted((_proj(segs[i]["a"], u), _proj(segs[i]["b"], u)))) for i in members}
            inside = set(members)
            pitches: list[float] = []
            overlaps: list[tuple[float, float]] = []
            for i in members:
                for j, d in near[i]:
                    if j not in inside or j < i or d > max_pitch_mm:
                        continue
                    lo, hi = max(span[i][0], span[j][0]), min(span[i][1], span[j][1])
                    overlaps.append((lo, hi))
                    low, high = sorted((off[i], off[j]))
                    between = any(low < off[k] < high and max(lo, span[k][0]) < min(hi, span[k][1]) for k in members if k not in (i, j))
                    if not between:  # a member between them makes this pair not neighbours for the pitch
                        pitches.append(d)
            lo_all = min(lo for lo, _hi in overlaps)
            hi_all = max(hi for _lo, hi in overlaps)
            outliers: dict[str, dict] = {}
            for i in members:
                for j, d in near[i]:
                    if j in inside or segs[j]["net"] in nets or d <= max_pitch_mm:
                        continue
                    sj = tuple(sorted((_proj(segs[j]["a"], u), _proj(segs[j]["b"], u))))
                    run = min(sj[1], hi_all) - max(sj[0], lo_all)
                    if run <= 0:
                        continue
                    net = segs[j]["net"]
                    best = outliers.get(net)
                    if best is None or d < best["distance_mm"]:
                        outliers[net] = {"net": net, "distance_mm": round(d, 4), "overlap_mm": round(run, 4)}
            angle = round(ref["angle"], 1) % 180.0
            spread = max(pitches) - min(pitches)
            widths = {segs[i]["width"] for i in members}
            bundles.append({
                "layer": layer,
                "direction_deg": angle,
                "nets": nets,
                "pitch_median_mm": round(statistics.median(pitches), 4),
                "pitch_min_mm": round(min(pitches), 4),
                "pitch_max_mm": round(max(pitches), 4),
                "pitch_spread_mm": round(spread, 4),
                "uneven_pitch": len(pitches) >= 2 and round(spread, 4) > pitch_spread_tol_mm,
                "target_pitch_mm": _target_pitch(src, widths, nets),
                "overlap_mm": round(_union(overlaps), 4),
                "outliers": [outliers[n] for n in sorted(outliers)],
                "members": [{"net": segs[i]["net"], "from": list(segs[i]["a"]), "to": list(segs[i]["b"])} for i in sorted(members)],
            })

    lines: list[str] = []
    for b in bundles:
        head = f"{b['layer']}\tdir={b['direction_deg']:.1f}\t{','.join(_label(n) for n in b['nets'])}"
        box = [m[k] for m in b["members"] for k in ("from", "to")]
        lines.append(f"{head}\tbundle\tpitch_median_mm={_f(b['pitch_median_mm'])}\tpitch_min_mm={_f(b['pitch_min_mm'])}"
                     f"\tpitch_max_mm={_f(b['pitch_max_mm'])}\toverlap_mm={_f(b['overlap_mm'])}\tmembers={len(b['members'])}"
                     f"\ttarget_pitch_mm={'none' if b['target_pitch_mm'] is None else _f(b['target_pitch_mm'])}"
                     f"\tbox=({_f(min(p[0] for p in box))}, {_f(min(p[1] for p in box))})-({_f(max(p[0] for p in box))}, {_f(max(p[1] for p in box))})")
        if b["uneven_pitch"]:
            lines.append(f"{head}\tuneven_pitch\tpitch_spread_mm={_f(b['pitch_spread_mm'])}\tpitch_min_mm={_f(b['pitch_min_mm'])}"
                         f"\tpitch_max_mm={_f(b['pitch_max_mm'])}")
        lines += [f"{head}\toutlier\t{_label(o['net'])}\tdistance_mm={_f(o['distance_mm'])}\toverlap_mm={_f(o['overlap_mm'])}" for o in b["outliers"]]
    lines.sort()
    bundles.sort(key=lambda b: (b["layer"], b["direction_deg"], b["nets"], b["members"][0]["from"]))

    reasons: list[str] = []
    if unreadable:
        reasons.append(f"{len(unreadable)} track item(s) could not be read (see unreadable)")
    if arcs:
        reasons.append(f"{arcs} arc(s) are not analysed; a bundle with a curve is not found there")
    if not checked:
        status = "incomplete" if unreadable or arcs else "nothing_checked"
    elif bundles:
        status = "findings"
    else:
        status = "incomplete" if reasons else "none_found"
    return {
        "status": status,
        "bundles": bundles,
        "lines": lines,
        "unreadable": unreadable,
        "incomplete_reasons": reasons,
        "parameters": {"max_pitch_mm": max_pitch_mm, "parallel_tol_deg": parallel_tol_deg, "outlier_max_mm": outlier_max_mm,
                       "pitch_spread_tol_mm": pitch_spread_tol_mm},
        "summary": {
            "segments_checked": checked,
            "bundles": len(bundles),
            "uneven_pitch": sum(1 for b in bundles if b["uneven_pitch"]),
            "arcs_not_checked": arcs,
            "zero_length_skipped": zero,
            "coverage_complete": not reasons and bool(checked),
        },
        "not_checked": NOT_CHECKED,
        "note": "Read-only; coordinates are the stored page frame in mm. Not a verdict on the board and not verify_board.",
    }
