"""Sense (Kelvin) pairs: length, length difference, parallel stretch, spacing, foreign tracks between and vias, per named
pair of nets, as sorted diff-able text (GitHub issue 309).

Read-only. Every figure comes from the raw ``(start)``, ``(end)``, ``(mid)``, ``(layer)`` and ``(at)`` tokens of the board's
top-level ``(segment ...)``, ``(arc ...)`` and ``(via ...)`` nodes (``raw_geometry`` for the net names), with the readers and
geometry helpers of ``critical_nets``. Coordinates are the stored ones (page frame, mm, y down). Per pair:

* ``length_mm`` per net (segments and arcs, centreline), ``length_diff_mm`` and ``vias`` per net (each via is a layer change).
* ``layers``: per copper layer the ``parallel_mm`` (the length of the shorter net's segments along which a segment of the other
  net runs parallel within ``parallel_tol_deg`` at a centreline spacing up to ``max_spacing_mm``, counted once) and the
  ``spacing_min_mm`` / ``spacing_max_mm`` (centreline, not a copper gap) over those segment pairs.
* ``broadside``: per pair of different copper layers the same measurement with the shorter net's segments on one layer and
  the other net's on the other (the pair stacked; any two copper layers, also non-adjacent ones with a plane between), ``broadside_mm`` with the lateral centreline ``offset_min_mm`` /
  ``offset_max_mm``, bounded by the same ``max_spacing_mm``; ``broadside_mm`` and ``broadside_fraction`` per pair.
* ``foreign_between``: per layer and other net the length of its parallel segments that lie strictly between the two pair
  tracks inside such a stretch.
* ``paired_mm`` / ``paired_fraction``: the union of both along the shorter net, each stretch once (``parallel_mm`` plus
  ``broadside_mm`` can exceed it).
* ``findings``: ``apart`` when ``paired_mm`` is below ``min_parallel_fraction`` of the shorter net's length;
  ``foreign_between`` when another net's track runs between them.

An arc anywhere on the board (not analysed for parallel runs), an unreadable item, a named net that is not on the board or a
pair net with no track makes the result ``incomplete`` when nothing was found, and ``coverage_complete`` false when something
was. Not a verdict on the board and not ``verify_board``.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from boardproof import raw_geometry, write_layer
from boardproof.critical_nets import _arc_length, _f, _label, _parallel_interval, _pt, _union
from boardproof.track_bundles import _offset, _valid

DEFAULT_MAX_SPACING_MM = 1.0
DEFAULT_PARALLEL_TOL_DEG = 1.0
DEFAULT_MIN_PARALLEL_FRACTION = 0.5
MAX_SPACING_MM = 20.0
MAX_PARALLEL_TOL_DEG = 10.0
ZERO_LENGTH_MM = 1e-3
THRESHOLD_NOTE = ("max_spacing_mm, parallel_tol_deg and min_parallel_fraction defaults are a coordinator proposal, "
                  "2026-12-03, pending owner confirmation.")

NOT_CHECKED = [
    "Arcs count in a net's length but are not analysed for parallel runs or foreign tracks; an arc anywhere makes the result incomplete.",
    "The spacing is the centreline distance, not a copper gap or a DRC clearance.",
    "Only parallel straight segments count as running together or as a foreign track between; pads, vias and zones of other nets are not read.",
    "Length is the copper centreline; it is not a delay, an impedance or a Kelvin connection check at the pads.",
    "Not a verdict on the board and not verify_board.",
]


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason}


def _unit(s: tuple) -> tuple[float, float]:
    length = math.dist(*s)
    return ((s[1][0] - s[0][0]) / length, (s[1][1] - s[0][1]) / length)


def _offset_along(a: tuple, u: tuple, c: tuple):
    """The signed offset of segment ``c`` from the line of ``a`` as a function of the distance along ``a`` (linear)."""
    (t1, o1), (t2, o2) = (((p[0] - a[0][0]) * u[0] + (p[1] - a[0][1]) * u[1], _offset(p, a[0], u)) for p in c)
    return lambda t: o1 + (o2 - o1) * (t - t1) / (t2 - t1)  # t2 != t1: c is parallel to a, not a point


def _keep(lo: float, hi: float, h, strict: bool) -> tuple[float, float] | None:
    """The part of [lo, hi] where the linear function ``h`` is positive (``strict``) or at least zero."""
    ok = (lambda v: v > 0) if strict else (lambda v: v >= -1e-9)
    h_lo, h_hi = h(lo), h(hi)
    if ok(h_lo) and ok(h_hi):
        return lo, hi
    if not ok(h_lo) and not ok(h_hi):
        return None
    cut = lo + (hi - lo) * h_lo / (h_lo - h_hi)
    part = (lo, cut) if ok(h_lo) else (cut, hi)
    return part if part[1] > part[0] else None


def _pair_on_layer(mine: list, theirs: list, others: dict[str, list], max_spacing: float, sin_tol: float,
                   covered: dict | None = None) -> tuple:
    """Parallel stretch along ``mine``, the spacings, and per foreign net the length between the two tracks.

    Offsets are taken along the shared stretch (both ends), never from a segment's midpoint: a long segment tilted within
    the tolerance drifts sideways along its length."""
    run = 0.0
    spacings: list[float] = []
    between: dict[str, list[tuple[float, float]]] = {}
    for a in mine:
        u = _unit(a)
        spans = []
        for b in theirs:
            span = _parallel_interval(a, b, sin_tol)
            if span is None:
                continue
            ob = _offset_along(a, u, b)
            span = _keep(*span, lambda t, ob=ob: max_spacing - abs(ob(t)), strict=False)  # |ob| is convex: one interval
            if span is None:
                continue
            spans.append(span)
            spacings += [abs(ob(span[0])), abs(ob(span[1]))]
            side = math.copysign(1, ob((span[0] + span[1]) / 2))
            for net, segs in others.items():
                for c in segs:
                    inner = _parallel_interval(a, c, sin_tol)
                    if inner is None or max(span[0], inner[0]) >= min(span[1], inner[1]):
                        continue
                    oc = _offset_along(a, u, c)
                    part = _keep(max(span[0], inner[0]), min(span[1], inner[1]), lambda t, oc=oc, side=side: side * oc(t), strict=True)
                    part = part and _keep(*part, lambda t, oc=oc, ob=ob, side=side: side * (ob(t) - oc(t)), strict=True)
                    if part:
                        between.setdefault(net, []).append(part)
        run += _union(spans)
        if covered is not None:  # per segment of ``mine`` (by identity), for the union over all layers
            covered.setdefault(id(a), []).extend(spans)
    return run, spacings, {net: _union(iv) for net, iv in between.items()}


def report_sense_pairs(
    pcb_path: str | Path,
    pairs: list[list[str]],
    max_spacing_mm: float = DEFAULT_MAX_SPACING_MM,
    parallel_tol_deg: float = DEFAULT_PARALLEL_TOL_DEG,
    min_parallel_fraction: float = DEFAULT_MIN_PARALLEL_FRACTION,
) -> dict:
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if not isinstance(pairs, list) or not pairs or not all(
            isinstance(p, list) and len(p) == 2 and all(isinstance(n, str) for n in p) and p[0] != p[1] for p in pairs):
        return _error("pairs must be a non-empty list of [net, net] pairs of two different net names")
    if not _valid(max_spacing_mm, MAX_SPACING_MM):
        return _error(f"max_spacing_mm must be a finite number above 0 and at most {MAX_SPACING_MM}")
    if not _valid(parallel_tol_deg, MAX_PARALLEL_TOL_DEG):
        return _error(f"parallel_tol_deg must be a finite number above 0 and at most {MAX_PARALLEL_TOL_DEG}")
    if not _valid(min_parallel_fraction, 1.0):
        return _error("min_parallel_fraction must be a finite number above 0 and at most 1")
    try:
        root = write_layer.load(src)
        table = raw_geometry.net_table(root)
        board_copper = raw_geometry.board_copper_layers(root)
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    if not board_copper:
        return _error("the board has no (layers ...) table, so its copper layers are unknown")
    copper = {name for name, _user in board_copper}

    unreadable: list[str] = []
    segments: dict[str, dict[str, list[tuple]]] = {}  # layer -> net -> (a, b), ends sorted
    length: dict[str, float] = {}
    vias: dict[str, int] = {}
    arcs = 0
    seen: set[str] = set(table.values())
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc", "via"):
            continue
        uid = str(node.find("uuid").values[0]) if node.find("uuid") is not None and node.find("uuid").values else "no uuid"
        try:
            if node.find("net") is None:
                raise raw_geometry.RawGeometryError("no (net ...)")
            net = raw_geometry.net_name(node, table)
            seen.add(net)
            if node.name == "via":
                _pt(node, "at")
                vias[net] = vias.get(net, 0) + 1
                continue
            layer_node = node.find("layer")
            layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
            if layer not in copper:
                raise raw_geometry.RawGeometryError(f"layer {layer!r} is not a copper layer of the board")
            a, b = sorted((_pt(node, "start"), _pt(node, "end")))
            if node.name == "arc":
                length[net] = length.get(net, 0.0) + _arc_length(a, _pt(node, "mid"), b)
                arcs += 1
                continue
        except raw_geometry.RawGeometryError as exc:
            unreadable.append(f"{node.name} {uid}: {exc}")
            continue
        length[net] = length.get(net, 0.0) + math.dist(a, b)
        if math.dist(a, b) >= ZERO_LENGTH_MM:
            segments.setdefault(layer, {}).setdefault(net, []).append((a, b))

    wanted = sorted({tuple(sorted(p)) for p in pairs})
    unknown = sorted({n for p in wanted for n in p if n not in seen})
    reasons: list[str] = []
    sin_tol = math.sin(math.radians(parallel_tol_deg))
    rows: list[dict] = []
    for first, second in wanted:
        if first in unknown or second in unknown:
            continue
        row: dict[str, Any] = {"nets": [first, second], "layers": [], "broadside": [], "foreign_between": [], "findings": []}
        row["length_mm"] = {n: round(length.get(n, 0.0), 4) for n in (first, second)}
        row["vias"] = {n: vias.get(n, 0) for n in (first, second)}
        row["length_diff_mm"] = round(abs(length.get(first, 0.0) - length.get(second, 0.0)), 4)
        total = 0.0
        covered: dict[int, list] = {}
        # measured along the shorter net, the length the fraction is taken of; a tie keeps name order
        short, long_ = (second, first) if length.get(second, 0.0) < length.get(first, 0.0) else (first, second)
        for layer in sorted(segments):
            per = segments[layer]
            if first not in per or second not in per:
                continue
            others = {n: s for n, s in sorted(per.items()) if n not in (first, second)}
            run, spacings, between = _pair_on_layer(per[short], per[long_], others, max_spacing_mm, sin_tol, covered)
            if run > 0:
                total += run
                row["layers"].append({"layer": layer, "parallel_mm": round(run, 4), "spacing_min_mm": round(min(spacings), 4),
                                      "spacing_max_mm": round(max(spacings), 4)})
            row["foreign_between"] += [{"layer": layer, "net": n, "length_mm": round(v, 4)} for n, v in sorted(between.items()) if v > 0]
        broad = 0.0
        for la in sorted(segments):  # stacked: the same measurement across two layers, no foreign net (issue 365)
            for lb in sorted(segments):
                if la == lb or short not in segments[la] or long_ not in segments[lb]:
                    continue
                run, offsets, _ = _pair_on_layer(segments[la][short], segments[lb][long_], {}, max_spacing_mm, sin_tol, covered)
                if run > 0:
                    broad += run
                    row["broadside"].append({"layers": [la, lb], "broadside_mm": round(run, 4),
                                             "offset_min_mm": round(min(offsets), 4), "offset_max_mm": round(max(offsets), 4)})
        shorter = min(length.get(first, 0.0), length.get(second, 0.0))
        row["parallel_mm"] = round(total, 4)
        row["parallel_fraction"] = round(total / shorter, 4) if shorter > 0 else 0.0
        row["broadside_mm"] = round(broad, 4)
        row["broadside_fraction"] = round(broad / shorter, 4) if shorter > 0 else 0.0
        paired = sum(_union(spans) for spans in covered.values())  # a stretch paired on two layers counts once
        row["paired_mm"] = round(paired, 4)
        row["paired_fraction"] = round(paired / shorter, 4) if shorter > 0 else 0.0
        if shorter <= 0:
            reasons.append(f"{_label(first)}|{_label(second)}: a net of the pair has no track (unrouted, or not on copper)")
        elif paired < min_parallel_fraction * shorter:
            row["findings"].append("apart")
        if row["foreign_between"]:
            row["findings"].append("foreign_between")
        rows.append(row)

    lines: list[str] = []
    for row in rows:
        head = "|".join(_label(n) for n in row["nets"])
        (n1, l1), (n2, l2) = row["length_mm"].items()
        lines.append(f"{head}\ttotal\tlength_mm={_f(l1)},{_f(l2)}\tlength_diff_mm={_f(row['length_diff_mm'])}"
                     f"\tvias={row['vias'][n1]},{row['vias'][n2]}\tparallel_mm={_f(row['parallel_mm'])}"
                     f"\tparallel_fraction={_f(row['parallel_fraction'])}\tbroadside_mm={_f(row['broadside_mm'])}\tpaired_mm={_f(row['paired_mm'])}")
        lines += [f"{head}\t{x['layer']}\tparallel\tparallel_mm={_f(x['parallel_mm'])}\tspacing_min_mm={_f(x['spacing_min_mm'])}"
                  f"\tspacing_max_mm={_f(x['spacing_max_mm'])}" for x in row["layers"]]
        lines += [f"{head}\t{x['layers'][0]}>{x['layers'][1]}\tbroadside\tbroadside_mm={_f(x['broadside_mm'])}"
                  f"\toffset_min_mm={_f(x['offset_min_mm'])}\toffset_max_mm={_f(x['offset_max_mm'])}" for x in row["broadside"]]
        lines += [f"{head}\t{x['layer']}\tforeign_between\t{_label(x['net'])}\tlength_mm={_f(x['length_mm'])}" for x in row["foreign_between"]]
        if "apart" in row["findings"]:
            lines.append(f"{head}\tapart\tpaired_fraction={_f(row['paired_fraction'])}\tmin_parallel_fraction={_f(min_parallel_fraction)}")
    lines.sort()

    if unreadable:
        reasons.append(f"{len(unreadable)} track or via item(s) could not be read (see unreadable)")
    if arcs:
        reasons.append(f"{arcs} arc(s) on the board are not analysed for parallel runs or foreign tracks")
    if unknown:
        reasons.append(f"net(s) not on the board: {unknown}")
    found = any(r["findings"] for r in rows)
    status = "findings" if found else "incomplete" if reasons else "none_found"
    return {
        "status": status,
        "pairs": rows,
        "lines": lines,
        "unreadable": unreadable,
        "unknown_nets": unknown,
        "incomplete_reasons": reasons,
        "parameters": {"max_spacing_mm": max_spacing_mm, "parallel_tol_deg": parallel_tol_deg,
                       "min_parallel_fraction": min_parallel_fraction, "note": THRESHOLD_NOTE},
        "summary": {"pairs_reported": len(rows), "with_findings": sum(1 for r in rows if r["findings"]),
                    "arcs_not_checked": arcs, "coverage_complete": not reasons and bool(rows)},
        "not_checked": NOT_CHECKED,
        "note": "Read-only; coordinates are the stored page frame in mm. Not a verdict on the board and not verify_board.",
    }
