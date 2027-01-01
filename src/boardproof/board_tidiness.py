"""Board tidiness: the owner's eye for a tidy board as one repeatable, size-capped summary (GitHub issue 519).

Read-only. ``report_board_tidiness`` runs the existing finders (bundle pitch, redundant copper, jogs, detours, width
changes, via and test-point lines), counts KiCad's own dangling-copper findings, and adds the three checks that had no
finder: ``mini_diagonals``, ``part_rows`` and ``part_pairs`` (issue 540). Per check it gives a status, counts per kind, a few lines and, in
``not_measured``, the number of reasons why something could not be judged and the first of them (never none of them); the
tool named in ``full_list`` gives the rest, for the three own checks this one with ``detail``.

``mini_diagonals``: a straight segment not along x or y (within ``ANGLE_TOL_DEG``) and at most ``mini_diagonal_max_mm``
long. A piece with both ends on the copper of one pad of its own net is only counted (it cannot be seen).

``part_rows``: a row is three or more parts of one footprint (library id) on one side, neighbours at most
``row_gap_max_mm`` apart along the row and every part at most ``row_line_tol_mm`` off its line; a row runs along x or y
(a column). A part's position is the middle of the box round the size rectangles of all its pads (and custom outlines; holes and paste
pads count, a round pad as its square: a fixed point of the footprint, not its exact copper) in the footprint's own frame, placed with the raw
``(at x y angle)``, so a part turned by any angle keeps its middle. The line is a real part's coordinate, the one most
parts share. Kinds: ``row_off_line`` (a part off the line that more than half share), ``row_no_common_line`` (no line is
shared by more than half), ``row_uneven_pitch`` (a spacing that is not a multiple of the median spacing within
``row_pitch_tol_mm``), ``row_rotated`` and ``row_rotated_180`` (a part turned differently from more than half),
``row_mixed_rotation`` (no rotation is shared by more than half; a part turned in its row and in its column is listed
once, as ``row_rotated`` when one of the two is no half turn) and, only with ``grid_mm``, ``row_off_grid`` (the
footprint's raw (at) is off that grid, counted from the board's grid origin).

``part_pairs``: parts of one footprint and value on one side, or of one of ``pair_patterns`` whatever their value and footprint, at
the same position as in ``part_rows``. Per axis two parts are exactly in line up to ``FLOOR_MM`` across it, almost up to ``pair_tol_mm`` and
``PAIR_OFFSET_MAX_SHARE`` of their distance along it, else unrelated. Lines, not combinations: parts exactly in line are joined first, then
the nearest almost aligned parts of lines not yet joined, and each such join is one ``pair_off_line``; two parts almost in line in
one row of ``part_rows`` are left to it and join nothing. ``pair_off_centre``: two parts in line or almost, at least ``PAIR_CENTRE_MIN_SHARE`` of the board apart, whose middle is
almost on the middle of the board outline's box; each part only with its best partner. ``pair_off_grid``, only with
``grid_mm``: a part in line or almost with another one, in no row, whose raw (at) is off the grid. In a group of more than ``pair_group_max``
parts (not a pattern's) a near line is often chance: ``pair_off_line`` and ``pair_off_centre`` there are counted, named as not listed and left out;
``pair_off_grid_in_many`` is listed.

``overview`` (issue 808) runs none of these checks: see ``board_overview``.

``net_counts`` (issue 690, only when asked): per net the pieces, bends, bends of 90 degrees or less, short steps between two bends and
branches, from ``track_joints``. A field of its own and no check: status, findings_count and coverage_complete do not speak of it.

P9: a check that raised, refused or read only a part is named with its reason and never counts as tidy; a check left out
by the caller makes the result ``incomplete`` when nothing was found. Not a verdict on the board and not ``verify_board``.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import statistics
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from boardproof import (
    alignment_offsets,
    copper_edge,
    kicad_cli,
    raw_geometry,
    redundant_copper,
    track_bundles,
    track_detours,
    track_jogs,
    track_joints,
    track_width_changes,
    write_layer,
)
from boardproof.track_jogs import _error, _fmt, _pt, _valid_number

# the coordinator's decision in issue 519, 2026-12-22
DEFAULT_MINI_DIAGONAL_MAX_MM = 0.2
DEFAULT_ROW_LINE_TOL_MM = 0.5
DEFAULT_ROW_GAP_MAX_MM = 10.0
DEFAULT_ROW_PITCH_TOL_MM = 0.05
# issue 540, measured on the KiCad demos
DEFAULT_PAIR_TOL_MM = 3.0
DEFAULT_PAIR_GROUP_MAX = 8
PAIR_OFFSET_MAX_SHARE = 0.25  # of the distance along the line: beyond it two parts are placed diagonally, not almost in line
PAIR_CENTRE_MIN_SHARE = 0.5  # of the board: a pair nearer together is not taken as mirrored about its middle
ANGLE_TOL_DEG = 0.5
FLOOR_MM = 0.001  # below it two coordinates are the same
ZERO_LENGTH_MM = 1e-3
ROW_MIN_PARTS = 3

SHOWN = 5  # lines and reasons listed per check in the summary
TEXT_MAX = 240  # characters of one listed line or reason
SIZE_CAP_BYTES = 16_000  # of the summary as indented JSON (detail=false)
NET_COUNTS_RESERVE_BYTES = 5_000  # of the cap, kept for net_counts when it is asked for

LIMITS = [
    "A finding is a matter of taste, not an error; some stay for a good reason (a jog that dodges a pad).",
    "Each check keeps the limits its own tool states (see full_list); one piece can be listed by more than one check.",
    "A row is three or more parts of one footprint on one side; rows of mixed footprints and diagonal rows are not read.",
    "A pair is judged by position only, not by its turn; one finding stands for one line of parts almost in line with another, not for every combination; "
    "pair_off_line and pair_off_grid leave two parts in one row to part_rows, pair_off_centre does not. Near lines in a group of many equal parts are counted and not listed (often chance).",
    "A part's position is the middle of the box round all its pads' size rectangles and custom outlines, holes and paste pads included, not of its body "
    "or exact copper; the offset of a part turned differently from its row depends on that choice.",
    "Whether parts sit on a placement grid is only checked when grid_mm is given (grid_checked), and only for parts in a row and for parts in line or almost with "
    "another part of their pair group (equal parts, or one of pair_patterns).",
    "Not a verdict on the board and not verify_board.",
]


def _result(findings: list[dict], reasons: list[str], checked: int, summary: dict) -> dict:
    findings.sort(key=lambda f: (f.get("group_size", 0), -abs(f.get("offset_mm", 0.0)) if "group_size" in f else 0.0, f["line"]))
    if findings:
        status = "findings"
    elif reasons:
        status = "incomplete"
    else:
        status = "none_found" if checked else "nothing_checked"
    return {"status": status, "findings": findings, "incomplete_reasons": reasons,
            "summary": {**summary, "coverage_complete": not reasons and bool(checked)}}


# --- mini diagonals ---


def mini_diagonals(root: Any, max_mm: float) -> dict:
    table = raw_geometry.net_table(root)
    copper = {name for name, _user in raw_geometry.board_copper_layers(root) or ()}
    pads: dict[str, list] = {}
    fp_nodes = [n for n in root.children if not n.is_atom and n.name == "footprint"]
    for fp, node in zip(raw_geometry.read_footprints(root), fp_nodes, strict=True):
        pad_nodes = [c for c in node.children if not c.is_atom and c.name == "pad"]
        for pad, pnode in zip(fp.pads, pad_nodes, strict=True):
            pads.setdefault(raw_geometry.net_name(pnode, table), []).append(pad)
    findings: list[dict] = []
    unreadable = arcs = checked = in_pad = 0
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc"):
            continue
        if node.name == "arc":
            arcs += 1
            continue
        try:
            net = raw_geometry.net_name(node, table)
            layer_node = node.find("layer")
            layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
            if layer not in copper:
                raise raw_geometry.RawGeometryError(f"layer {layer!r} is not a copper layer of the board")
            a, b = sorted((_pt(node, "start"), _pt(node, "end")))
        except raw_geometry.RawGeometryError:
            unreadable += 1
            continue
        checked += 1
        length = math.dist(a, b)
        angle = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])) % 180.0
        if not ZERO_LENGTH_MM <= length <= max_mm + 1e-9 or min(angle % 90.0, 90.0 - angle % 90.0) <= ANGLE_TOL_DEG:
            continue
        if net and any(raw_geometry.pad_covers(p, layer, a) and raw_geometry.pad_covers(p, layer, b) for p in pads.get(net, [])):
            in_pad += 1
            continue
        findings.append({"kind": "mini_diagonal", "net": net, "layer": layer, "from": list(a), "to": list(b),
                         "length_mm": round(length, 4), "angle_deg": round(angle, 3),
                         "line": f"{net or '(no net)'}\t{layer}\tmini_diagonal\t{_fmt(a)} -> {_fmt(b)}\tlength {length:.4f} mm"})
    reasons = []
    if unreadable:
        reasons.append(f"{unreadable} segment(s) could not be read")
    if arcs:
        reasons.append(f"{arcs} arc(s) are not analysed")
    return _result(findings, reasons, checked, {"segments_checked": checked, "inside_pad_not_listed": in_pad})


# --- part rows ---


def pad_corners(pad: raw_geometry.PadGeometry) -> list[tuple[float, float]]:
    """The corners of a pad's size rectangle (own turn, drill offset) and of the box of its custom outline, in the footprint's own frame."""
    w, h = pad.size_mm[0] / 2, pad.size_mm[1] / 2
    return [raw_geometry.place(pad.local_mm, pad.local_angle_deg, (x + pad.offset_mm[0], y + pad.offset_mm[1]))
            for x0, y0, x1, y1 in [(-w, -h, w, h), *([pad.custom_box] if pad.custom_box else [])] for x in (x0, x1) for y in (y0, y1)]


def local_middle(fp: raw_geometry.FootprintGeometry) -> tuple[float, float]:
    """The middle of the box round every pad's corners, copper or not, in the footprint's own frame."""
    corners = [c for p in fp.pads for c in pad_corners(p)]
    xs, ys = [c[0] for c in corners], [c[1] for c in corners]
    return (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2


def _middle(fp: raw_geometry.FootprintGeometry) -> tuple[float, float]:
    """The part's position in every check of parts, mirror_pairs included: ``local_middle`` on the page."""
    return raw_geometry.place(fp.at_mm, fp.angle_deg, local_middle(fp))


def _axes(middles: list[tuple[float, float]]) -> list[tuple[str, list[tuple[float, float]]]]:
    """Each axis a line can run along, with the points as (along, across)."""
    return [("x", middles), ("y", [(y, x) for x, y in middles])]


def _off_grid(at: tuple[float, float], grid: tuple[float, float], grid_mm: float) -> list[float] | None:
    """How far a raw (at) is off the grid in x and y; None when it is on it."""
    rest = [(c - o) - round((c - o) / grid_mm) * grid_mm for c, o in zip(at, grid, strict=True)]
    return rest if max(map(abs, rest)) > FLOOR_MM else None


def _rows(points: list[tuple[float, float]], line_tol: float, gap_max: float) -> list[tuple[float, list[int]]]:
    """Rows along the first coordinate as (line, member indices in order). Greedy: the line most parts share, then the
    longest row, then the smallest; its members are taken out and the search goes on. No chain can drift off the line."""
    left = set(range(len(points)))
    rows = []
    while True:
        best: tuple | None = None
        for line in sorted({points[i][1] for i in left}):
            near = sorted((i for i in left if abs(points[i][1] - line) <= line_tol + 1e-9), key=lambda i: (points[i], i))
            run: list[int] = []
            for i in [*near, None]:
                if i is not None and (not run or points[i][0] - points[run[-1]][0] <= gap_max + 1e-9):
                    run.append(i)
                    continue
                if len(run) >= ROW_MIN_PARTS:
                    shared = sum(abs(points[k][1] - line) <= FLOOR_MM for k in run)
                    rank = (-shared if shared > 1 else 0, -len(run), line, points[run[0]][0])
                    if best is None or rank < best[0]:
                        best = (rank, line, run)
                run = [] if i is None else [i]
        if best is None:
            return rows
        rows.append((best[1], best[2]))
        left -= set(best[2])


def _rows_once(known: dict, key: tuple, points: list[tuple[float, float]], line_tol: float, gap_max: float) -> list[tuple[float, list[int]]]:
    """``_rows`` of one (library id, side, axis), searched once per report: the search is slow for hundreds of equal parts."""
    if key not in known:
        known[key] = _rows(points, line_tol, gap_max)
    return known[key]


def part_rows(root: Any, line_tol: float, gap_max: float, pitch_tol: float, grid_mm: float | None, known: dict | None = None) -> dict:
    known = {} if known is None else known
    groups: dict[tuple[str, str], list] = {}
    footprints = raw_geometry.read_footprints(root)
    for fp in footprints:
        groups.setdefault((fp.lib_id, fp.side), []).append(fp)
    grid = raw_geometry.read_origins(root).grid_mm if grid_mm else (0.0, 0.0)
    findings: list[dict] = []
    reasons: list[str] = []
    rows = 0
    turned: dict[int, dict] = {}  # a part in a row and in a column is listed once for its rotation (a half turn gives way) and its grid
    off_grid: set[int] = set()
    for (lib, side), members in sorted(groups.items()):
        fps = [fp for fp in members if fp.pads]
        if len(members) >= ROW_MIN_PARTS and (not lib or len(fps) < len(members)):
            why = "no library id" if not lib else "no pads, so no middle"
            reasons.append(f"{len(members) if not lib else len(members) - len(fps)} part(s) on the {side} ({lib or '?'}) have {why}")
        if not lib or len(fps) < ROW_MIN_PARTS:
            continue
        middles = [_middle(fp) for fp in fps]
        for axis, points in _axes(middles):
            for line, run in _rows_once(known, (lib, side, axis), points, line_tol, gap_max):
                rows += 1
                name = {i: f"{fps[i].reference or '?'} {_fmt(middles[i])}" for i in run}
                refs = [fps[i].reference or "?" for i in run]
                across = "y" if axis == "x" else "x"

                def add(kind: str, what: str, text: str, head: str = f"{lib}\t{side}\trow along {axis}", refs: list = refs,
                        **figures: Any) -> None:
                    findings.append({"kind": kind, **figures, "row": refs, "line": f"{head}\t{kind}\t{what}\t{text}"})

                whole = f"{name[run[0]]} .. {name[run[-1]]}"
                off = {i: points[i][1] - line for i in run}
                on_line = [i for i in run if abs(off[i]) <= FLOOR_MM]
                if len(on_line) * 2 > len(run):
                    for i in run:
                        if i not in on_line:
                            add("row_off_line", name[i], f"{off[i]:+.4f} mm off {across} {line:.4f}",
                                part=fps[i].reference, offset_mm=round(off[i], 4))
                else:
                    spread = max(off.values()) - min(off.values())
                    add("row_no_common_line", whole, f"{len(run)} parts, {across} spread {spread:.4f} mm", spread_mm=round(spread, 4))
                steps = [points[k][0] - points[i][0] for i, k in zip(run, run[1:], strict=False)]
                median = statistics.median(steps)
                if any(abs(s - max(1, round(s / median)) * median) > pitch_tol + 1e-9 if median > FLOOR_MM else s > pitch_tol + 1e-9 for s in steps):
                    add("row_uneven_pitch", whole, f"spacing {min(steps):.4f} to {max(steps):.4f} mm, median {median:.4f} mm",
                        spacing_mm=[round(s, 4) for s in steps])
                angles = {i: round(fps[i].angle_deg % 360.0, 3) % 360.0 for i in run}
                common, count = sorted(Counter(angles.values()).items(), key=lambda kv: (-kv[1], kv[0]))[0]
                if count * 2 > len(run):
                    for i in run:
                        delta = round((angles[i] - common) % 360.0, 3)
                        listed = turned.get(id(fps[i]))
                        if delta and (listed is None or (listed["kind"] == "row_rotated_180" and delta != 180.0)):
                            add("row_rotated_180" if delta == 180.0 else "row_rotated", name[i],
                                f"at {angles[i]:g} deg, most of the row at {common:g} deg", part=fps[i].reference, delta_deg=delta)
                            turned[id(fps[i])] = findings.pop()
                else:
                    add("row_mixed_rotation", whole, "angles " + ", ".join(f"{a:g}" for a in sorted(set(angles.values()))) + " deg")
                for i in run if grid_mm else ():
                    rest = _off_grid(fps[i].at_mm, grid, grid_mm)
                    if rest and id(fps[i]) not in off_grid:
                        off_grid.add(id(fps[i]))
                        add("row_off_grid", f"{fps[i].reference or '?'} (at) {_fmt(fps[i].at_mm)}",
                            f"{rest[0]:+.4f}, {rest[1]:+.4f} mm off the {grid_mm:g} mm grid", part=fps[i].reference,
                            offset_xy_mm=[round(r, 4) for r in rest])
    findings += turned.values()
    return _result(findings, reasons, rows, {"parts_read": len(footprints), "rows": rows})


# --- part pairs (issue 540) ---


def _value_of(node: Any) -> str:
    """The footprint's value; "" when it has none (KiCad writes an empty field as "~")."""
    for child in node.children:
        if child.is_atom or len(child.children) < 2:
            continue
        if (child.name, child.children[0].value) in (("property", "Value"), ("fp_text", "value")):
            value = str(child.children[1].value).strip()
            return "" if value == "~" else value
    return ""


def _lines(points: list[tuple[float, float]], tol: float, one_row: Callable[[int, int], bool]) -> tuple[list[tuple[int, int]], set[int]]:
    """Kruskal over the parts in line or almost: exact joins first, then the nearest. The joins that are not exact, one per
    pair of lines, and every part that is in line or almost with another. Two parts of one row almost in line join nothing: such a
    join is not reported here, so it must not hide another one between the same lines."""
    joins = []
    linked: set[int] = set()
    for i, (a, across_a) in enumerate(points):
        for k in range(i + 1, len(points)):
            apart, off = abs(points[k][0] - a), abs(points[k][1] - across_a)
            if _related(off, apart, tol):
                linked |= {i, k}
                almost = off > FLOOR_MM + 1e-9
                if not (almost and one_row(i, k)):
                    joins.append((almost, apart, i, k))
    parent = list(range(len(points)))

    def top(i: int) -> int:
        while parent[i] != i:
            parent[i] = i = parent[parent[i]]
        return i

    near = []
    for almost, _apart, i, k in sorted(joins):
        if top(i) != top(k):
            parent[top(i)] = top(k)
            if almost:
                near.append((i, k) if points[i] <= points[k] else (k, i))
    return near, linked


def _related(off: float, apart: float, tol: float) -> bool:
    """Exactly or almost in line: off across the line, apart along it."""
    return off <= min(tol, PAIR_OFFSET_MAX_SHARE * apart) + 1e-9


def _mirrored(points: list[tuple[float, float]], low: float, high: float, tol: float) -> list[tuple[int, int, float]]:
    """Pairs in line or almost, half the board apart, with the offset of their middle from the board's; each part once, best first."""
    order = sorted(range(len(points)), key=lambda i: (points[i], i))
    found = []
    for n, i in enumerate(order):
        for k in order[n + 1:]:
            apart, off = points[k][0] - points[i][0], abs(points[k][1] - points[i][1])
            middle = (points[i][0] + points[k][0]) / 2 - (low + high) / 2
            if apart >= PAIR_CENTRE_MIN_SHARE * (high - low) - 1e-9 and abs(middle) <= tol + 1e-9 and _related(off, apart, tol):
                found.append((abs(middle) + off, i, k, middle))
    taken: set[int] = set()
    best = []
    for _error_mm, i, k, middle in sorted(found):
        if not taken & {i, k}:
            taken |= {i, k}
            best.append((i, k, middle))
    return best


def part_pairs(root: Any, tol: float, group_max: int, patterns: list[str] | None, line_tol: float, gap_max: float, grid_mm: float | None,
               known: dict) -> dict:
    footprints = raw_geometry.read_footprints(root)
    nodes = [n for n in root.children if not n.is_atom and n.name == "footprint"]
    groups: dict[tuple, list] = {}  # (pattern index or -1, value or pattern, library id, side)
    lacking: Counter = Counter()
    for fp, node in zip(footprints, nodes, strict=True):
        named = next((n for n, p in enumerate(patterns or ()) if fnmatch.fnmatchcase(fp.reference, p)), -1)
        value = _value_of(node)
        lack = "pads, so no middle" if not fp.pads else "" if named >= 0 else "a library id" if not fp.lib_id else "a value" if not value else ""
        if lack:
            lacking[lack] += 1
        elif named >= 0:
            groups.setdefault((named, patterns[named], "", fp.side), []).append(fp)
        else:
            groups.setdefault((-1, value, fp.lib_id, fp.side), []).append(fp)
    reasons = [f"{n} part(s) without {what}: not compared with any other" for what, n in sorted(lacking.items())]
    for n, pattern in enumerate(patterns or ()):
        front, back = (len(groups.get((n, pattern, "", side), ())) for side in ("front", "back"))
        lone = [side for side, count in (("front", front), ("back", back)) if count == 1] or ([] if front + back else ["either side"])
        if lone:
            reasons.append(f"pair_patterns {pattern!r}: {front} part(s) with pads on the front, {back} on the back, so nothing to compare on "
                           f"{'the ' if front + back else ''}{' and the '.join(lone)}")
    groups = {key: fps for key, fps in groups.items() if len(fps) > 1}
    box = None
    if groups:
        outline = raw_geometry.read_board_outline(root)
        if outline.bbox_mm is None or outline.problems:
            why = "; ".join(outline.problems[:3]) or "no outline"
            reasons.append(f"pairs were not compared with the board's middle: {why}")
        else:
            box = outline.bbox_mm
    grid = raw_geometry.read_origins(root).grid_mm if grid_mm else (0.0, 0.0)
    by_lib: dict[tuple[str, str], list] = {}
    for fp in footprints:
        if fp.pads and fp.lib_id:
            by_lib.setdefault((fp.lib_id, fp.side), []).append(fp)
    rows_of: dict[tuple[str, str], dict[int, set]] = {}

    def rows(fp: Any) -> set:
        """The rows of part_rows this part is in; read only for a footprint that has a pair to judge."""
        key = (fp.lib_id, fp.side)
        if key not in rows_of:
            rows_of[key] = {}
            for axis, points in _axes([_middle(f) for f in by_lib.get(key, ())]):
                for n, (_line, run) in enumerate(_rows_once(known, (*key, axis), points, line_tol, gap_max)):
                    for i in run:
                        rows_of[key].setdefault(id(by_lib[key][i]), set()).add((key, axis, n))
        return rows_of[key].get(id(fp), set())

    findings: list[dict] = []
    for (named, label, _lib, side), fps in sorted(groups.items()):
        middles = [_middle(fp) for fp in fps]
        tail = "_in_many" if named < 0 and len(fps) > group_max else ""

        def add(kind: str, members: tuple, axis: str, offset: float, text: str, fps: list = fps, middles: list = middles,
                about: tuple = (label, side), tail: str = tail, **figures: Any) -> None:
            who = " / ".join(f"{fps[i].reference or '?'} {_fmt(middles[i])}" for i in members)
            value, on = about
            footprint = ", ".join(sorted({fps[i].lib_id or "?" for i in members}))
            findings.append({"kind": kind + tail, "parts": [fps[i].reference or "?" for i in members], "value": value, "footprint": footprint,
                             "side": on, "group_size": len(fps), "axis": axis, "offset_mm": round(offset, 4), **figures,
                             "line": f"{kind}{tail}\t{who}\t{text}\t{value}\t{footprint}\t{on}"})

        related: set[int] = set()
        for axis, points in _axes(middles):
            across = "y" if axis == "x" else "x"
            near, linked = _lines(points, tol, lambda i, k, fps=fps: bool(rows(fps[i]) & rows(fps[k])))
            related |= linked
            for i, k in near:
                (a, u), (b, v) = points[i], points[k]
                add("pair_off_line", (i, k), across, v - u, f"{abs(v - u):.4f} mm off in {across}, {b - a:.4f} mm apart in {axis}; "
                    f"in line at {across} {u:.4f} or {v:.4f}", distance_mm=round(b - a, 4), nearest_alignment_mm=[round(u, 4), round(v, 4)])
            if box is None:
                continue
            low, high = (box[0], box[2]) if axis == "x" else (box[1], box[3])
            centre = (low + high) / 2
            for i, k, off in _mirrored(points, low, high, tol):
                if abs(off) > FLOOR_MM + 1e-9:
                    add("pair_off_centre", (i, k), axis, off, f"middle at {axis} {centre + off:.4f}, {abs(off):.4f} mm from the board's middle "
                        f"{axis} {centre:.4f}", distance_mm=round(points[k][0] - points[i][0], 4), nearest_alignment_mm=[round(centre, 4)])
        for i in sorted(related) if grid_mm else ():
            rest = _off_grid(fps[i].at_mm, grid, grid_mm)
            if rest and not rows(fps[i]):
                worst = max((0, 1), key=lambda n: abs(rest[n]))
                add("pair_off_grid", (i,), "xy"[worst], rest[worst], f"(at) {_fmt(fps[i].at_mm)} is {rest[0]:+.4f}, {rest[1]:+.4f} mm off the "
                    f"{grid_mm:g} mm grid", offset_xy_mm=[round(r, 4) + 0.0 for r in rest])
    compared = sum(map(len, groups.values()))
    listed = [f for f in findings if f["kind"] not in ("pair_off_line_in_many", "pair_off_centre_in_many")]
    in_many = len(findings) - len(listed)
    if in_many:  # issue 808: mostly chance, so counted and not listed; the reason keeps the check from "none_found"
        reasons.append(f"{in_many} near line(s) among more than {group_max} equal parts are not listed (often chance): "
                       "a larger pair_group_max lists them")
    return _result(listed, reasons, compared, {"parts_read": len(footprints), "parts_compared": compared, "in_many_not_listed": in_many})


# --- KiCad's own dangling copper ---


def free_ends(pcb: Path, root: Any) -> dict:
    copper = sum(1 for n in root.children if not n.is_atom and n.name in ("segment", "arc", "via"))
    if not copper:  # nothing can dangle: that is no evidence of a tidy board
        return _result([], [], 0, {})
    refill = any(n.name == "zone" for n in root.children if not n.is_atom)  # a track may end on a fill
    report = kicad_cli.run_drc(pcb, refill_zones=refill)
    violations = report["violations"]  # a report without the list raises: not measured
    kinds = ("track_dangling", "via_dangling")
    ignored = sorted({c.get("key") for c in report.get("ignored_checks", [])} & set(kinds))
    findings = []
    contacts = copper_edge.DrawingContacts(root)
    nodes = {raw_geometry.direct_uuid(n): n for n in root.children if not n.is_atom and n.name in ("segment", "arc", "via")}
    held = []
    for v in violations:
        if v["type"] in kinds:
            item = (v.get("items") or [{}])[0]
            if (node := nodes.get(item.get("uuid"))) is not None and (why := contacts.node(node)):
                held.append(f"KiCad names {node.name} {item['uuid']} unconnected, and it is not listed: {why}")
                continue
            pos = item.get("pos") or {}
            where = f"({pos['x']:.4f}, {pos['y']:.4f})" if {"x", "y"} <= pos.keys() else "(no position)"
            findings.append({"kind": v["type"], "line": f"{v['type']}\t{item.get('description', '?')}\t{where}"})
    reasons = [f"the board's rule severities ignore {k}, so KiCad does not report it" for k in ignored]
    return _result(findings, reasons + held, copper, {})


# --- the summary ---

# check -> (tool with the full list, as text for full_list, the tool's list name, kind when its items carry none, worst-first figure)
_FULL: dict[str, tuple[str, str, str, str]] = {
    "bundle_spacing": ("report_track_bundles (detail=true)", "bundles", "uneven_pitch", "pitch_spread_mm"),
    "stubs": ("find_redundant_copper (detail=true)", "findings", "", ""),
    "free_ends": ("pcb_run_drc (one check; only a verify_board PASS counts)", "findings", "", ""),
    "jogs": ("find_track_jogs (detail=true)", "findings", "", ""),
    "mini_diagonals": ("report_board_tidiness", "findings", "", ""),
    "detours": ("find_track_detours (detail=true)", "detours", "detour", "excess_mm"),
    "width_changes": ("find_track_width_changes (detail=true)", "findings", "width_change", ""),
    "via_lines": ("find_alignment_offsets (detail=true)", "findings", "", ""),
    "part_rows": ("report_board_tidiness", "findings", "", ""),
    "part_pairs": ("report_board_tidiness", "findings", "", ""),
}
CHECKS = tuple(_FULL)
OWN = ("mini_diagonals", "part_rows", "part_pairs")
_KNOWN = ("findings", "none_found", "incomplete", "nothing_checked")


def _bundle_line(b: dict) -> str:
    first = b["members"][0]["from"]
    return (f"{b['layer']}\tdir={b['direction_deg']:.1f}\t{','.join(n or '(no net)' for n in b['nets'])}\tuneven_pitch"
            f"\tpitch {b['pitch_min_mm']:.4f} to {b['pitch_max_mm']:.4f} mm\tnear {_fmt(tuple(first))}")


def _digest(check: str, out: dict) -> dict:
    """One finder's answer in the common form: status, items (kind, line), reasons. Only a known status with
    coverage_complete true and no finding is none_found."""
    if out.get("status") not in _KNOWN:
        return {"status": "not_measured", "items": [], "reasons": [str(out.get("reason") or f"unexpected status {out.get('status')!r}")]}
    _tool, name, kind, worst = _FULL[check]
    found = out[name]
    if check == "bundle_spacing":
        found = [{**b, "line": _bundle_line(b)} for b in found if b["uneven_pitch"]]
    if worst:
        found = sorted(found, key=lambda f: (-f[worst], f["line"]))
    items = [{**f, "kind": f.get("kind") or kind} for f in found]
    reasons = [str(r) for r in out["incomplete_reasons"]]
    whole = out["summary"]["coverage_complete"] is True and not reasons
    if items:
        status = "findings"
    elif out["status"] == "nothing_checked" and not reasons:
        status = "nothing_checked"
    else:
        status = "none_found" if whole else "incomplete"
    if status in ("incomplete", "findings") and not whole and not reasons:
        reasons = ["the check does not call its coverage complete"]
    limits = {k: v for k, v in out.get("parameters", {}).items() if isinstance(v, (int, float))}  # its "defaults" is a text
    in_pad = out["summary"].get("inside_pad_not_listed")
    return {"status": status, "items": items, "reasons": reasons, "limits": limits, **({} if in_pad is None else {"inside_pad_not_listed": in_pad})}


def _cut(text: str, limit: int = TEXT_MAX) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _size(result: dict) -> int:
    return len(json.dumps(result, indent=2, ensure_ascii=True).encode())


def _counts_shown(counts: dict, limits: dict[str, int] | None, places: int) -> dict:
    """``net_counts`` with the first items of each list (``places`` where ``limits`` does not name it; ``limits`` None: all) and how many there are."""
    out = dict(counts)
    for name in ("nets", "bends_90_or_less", "short_steps", "not_read"):
        if name in out:
            items = out.pop(name)
            rows = len(items) if limits is None else limits.get(name, places)
            out |= {f"{name}_count": len(items), f"{name}_truncated": len(items) > rows,
                    name: [i if limits is None or not isinstance(i, str) else _cut(i) for i in items[:rows]]}
    return out


def report_board_tidiness(
    pcb_path: str | Path,
    checks: list[str] | None = None,
    mini_diagonal_max_mm: float = DEFAULT_MINI_DIAGONAL_MAX_MM,
    row_line_tol_mm: float = DEFAULT_ROW_LINE_TOL_MM,
    row_gap_max_mm: float = DEFAULT_ROW_GAP_MAX_MM,
    row_pitch_tol_mm: float = DEFAULT_ROW_PITCH_TOL_MM,
    grid_mm: float | None = None,
    detail: bool = False,
    pair_tol_mm: float = DEFAULT_PAIR_TOL_MM,
    pair_group_max: int = DEFAULT_PAIR_GROUP_MAX,
    pair_patterns: list[str] | None = None,
    net_counts: bool = False,
    short_step_max_mm: float = track_joints.DEFAULT_SHORT_STEP_MAX_MM,
    overview: bool = False,
) -> dict:
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if not isinstance(net_counts, bool):
        return _error("net_counts must be true or false")
    if not _valid_number(short_step_max_mm, 0.0, 50.0, low_open=True):
        return _error("short_step_max_mm must be a finite number above 0 and at most 50")
    if not isinstance(overview, bool):
        return _error("overview must be true or false")
    if overview:
        unused = {"checks": checks is not None, "net_counts": net_counts, "grid_mm": grid_mm is not None, "pair_patterns": pair_patterns is not None,
                  "mini_diagonal_max_mm": mini_diagonal_max_mm != DEFAULT_MINI_DIAGONAL_MAX_MM, "row_line_tol_mm": row_line_tol_mm != DEFAULT_ROW_LINE_TOL_MM,
                  "row_gap_max_mm": row_gap_max_mm != DEFAULT_ROW_GAP_MAX_MM, "row_pitch_tol_mm": row_pitch_tol_mm != DEFAULT_ROW_PITCH_TOL_MM,
                  "pair_tol_mm": pair_tol_mm != DEFAULT_PAIR_TOL_MM, "pair_group_max": pair_group_max != DEFAULT_PAIR_GROUP_MAX}
        if given := [name for name, used in unused.items() if used]:
            return _error(f"overview=true runs none of the checks, so it takes only detail and short_step_max_mm, not {', '.join(given)}")
        from boardproof import board_overview  # it uses this module's helpers

        return board_overview.overview(src, short_step_max_mm, detail)
    if checks is not None and (not isinstance(checks, list) or not (checks or net_counts) or not all(isinstance(c, str) and c in CHECKS for c in checks)):
        return _error(f"checks must be a non-empty list out of {list(CHECKS)}, or omitted for every check; [] only with net_counts")
    if not _valid_number(mini_diagonal_max_mm, 0.0, 5.0, low_open=True):
        return _error("mini_diagonal_max_mm must be a finite number above 0 and at most 5")
    if not _valid_number(row_line_tol_mm, FLOOR_MM, 5.0, low_open=True):
        return _error(f"row_line_tol_mm must be a finite number above {FLOOR_MM} and at most 5")
    if not _valid_number(row_gap_max_mm, 0.0, 100.0, low_open=True):
        return _error("row_gap_max_mm must be a finite number above 0 and at most 100")
    if not _valid_number(row_pitch_tol_mm, 0.0, 5.0, low_open=True):
        return _error("row_pitch_tol_mm must be a finite number above 0 and at most 5")
    if grid_mm is not None and not _valid_number(grid_mm, 0.01, 50.0, low_open=False):
        return _error("grid_mm must be a finite number from 0.01 to 50, or omitted")
    if not _valid_number(pair_tol_mm, FLOOR_MM, 20.0, low_open=True):
        return _error(f"pair_tol_mm must be a finite number above {FLOOR_MM} and at most 20")
    if isinstance(pair_group_max, bool) or not isinstance(pair_group_max, int) or pair_group_max < 2:
        return _error("pair_group_max must be a whole number from 2")
    if pair_patterns is not None and (not isinstance(pair_patterns, list) or not pair_patterns or not all(isinstance(p, str) and p for p in pair_patterns)):
        return _error("pair_patterns must be a non-empty list of reference patterns such as 'J*', or omitted")
    try:
        before = hashlib.sha256(src.read_bytes()).hexdigest()
        root = write_layer.load(src)
        if not raw_geometry.board_copper_layers(root):
            return _error("the board has no (layers ...) table, so its copper layers are unknown")
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")

    known_rows: dict = {}  # shared by part_rows and part_pairs
    run: dict[str, Callable[[], dict]] = {
        "bundle_spacing": lambda: track_bundles.report_track_bundles(src, board_root=root),
        "stubs": lambda: redundant_copper.find_redundant_copper(src, detail=True, board_root=root),
        "free_ends": lambda: free_ends(src, root),
        "jogs": lambda: track_jogs.find_track_jogs(src, detail=True, board_root=root),
        "mini_diagonals": lambda: mini_diagonals(root, mini_diagonal_max_mm),
        "detours": lambda: track_detours.find_track_detours(src, detail=True, board_root=root),
        "width_changes": lambda: track_width_changes.find_track_width_changes(src, detail=True, board_root=root),
        "via_lines": lambda: alignment_offsets.find_alignment_offsets(src, detail=True, board_root=root),
        "part_rows": lambda: part_rows(root, row_line_tol_mm, row_gap_max_mm, row_pitch_tol_mm, grid_mm, known_rows),
        "part_pairs": lambda: part_pairs(root, pair_tol_mm, pair_group_max, pair_patterns, row_line_tol_mm, row_gap_max_mm, grid_mm, known_rows),
    }
    done: dict[str, dict] = {}
    for check in CHECKS:
        if checks is not None and check not in checks:
            continue
        try:
            done[check] = _digest(check, run[check]())
        except Exception as exc:  # noqa: BLE001 - one check that fails is named, the others still count
            done[check] = {"status": "not_measured", "items": [], "reasons": [f"{type(exc).__name__}: {exc}"]}
    counts: dict[str, Any] | None = None
    if net_counts:
        try:
            counts = track_joints.net_counts(root, short_step_max_mm)
        except Exception as exc:  # noqa: BLE001 - named, the checks still count
            counts = {"status": "not_measured", "reason": f"{type(exc).__name__}: {exc}"}
    try:
        after = hashlib.sha256(src.read_bytes()).hexdigest()
    except OSError as exc:
        return _error(f"the board could not be read again after the checks: {exc}")
    if after != before:
        return _error("the board file changed while the checks ran, so their figures do not belong together: run it again")

    left_out = [c for c in CHECKS if c not in done]
    gaps = left_out or any(d["reasons"] for d in done.values())
    states = {d["status"] for d in done.values()}
    if "findings" in states:
        status = "findings"
    elif gaps:
        status = "incomplete"
    else:
        status = "none_found" if "none_found" in states else "nothing_checked"

    def build(shown: int, why: int, width: int = TEXT_MAX) -> dict:
        rows, not_measured = {}, []
        for check, d in done.items():
            kinds = Counter(i["kind"] for i in d["items"])
            row: dict[str, Any] = {"status": d["status"], "count": len(d["items"]), "counts_by_kind": dict(sorted(kinds.items()))}
            if detail and check in OWN:
                row["findings"] = d["items"]
            else:
                row["first"] = [_cut(i["line"], width) for i in d["items"][:shown]]
            row["full_list"] = _FULL[check][0] + (f" (checks=['{check}'], detail=true)" if check in OWN else "")
            if "inside_pad_not_listed" in d:
                row["inside_pad_not_listed"] = d["inside_pad_not_listed"]
            if d.get("limits"):
                row["limits"] = d["limits"]
            if check in ("part_rows", "part_pairs"):
                row["grid_checked"] = grid_mm is not None
            rows[check] = row
            if d["reasons"]:
                not_measured.append({"check": check, "reason_count": len(d["reasons"]),
                                     "reasons": d["reasons"] if detail and check in OWN else [_cut(r, width) for r in d["reasons"][:why]]})
        return {
            "status": status,
            "findings_count": sum(len(d["items"]) for d in done.values()),
            "coverage_complete": not gaps and status != "nothing_checked",
            "checks": rows,
            "not_measured": not_measured,
            "checks_left_out": left_out,
            "parameters": {"mini_diagonal_max_mm": mini_diagonal_max_mm, "row_line_tol_mm": row_line_tol_mm,
                           "row_gap_max_mm": row_gap_max_mm, "row_pitch_tol_mm": row_pitch_tol_mm, "grid_mm": grid_mm,
                           "pair_tol_mm": pair_tol_mm, "pair_group_max": pair_group_max, "pair_patterns": pair_patterns,
                           "fixed": {"angle_tol_deg": ANGLE_TOL_DEG, "same_coordinate_mm": FLOOR_MM, "row_min_parts": ROW_MIN_PARTS,
                                     "mini_diagonal_min_mm": ZERO_LENGTH_MM,
                                     "pair_offset_max_share": PAIR_OFFSET_MAX_SHARE, "pair_centre_min_share": PAIR_CENTRE_MIN_SHARE}},
            "limits": LIMITS,
            "note": "Read-only; page frame, mm. The counts cover every finding and reason. " + (
                "Listed: every finding and reason of mini_diagonals, part_rows and part_pairs, of the other checks at most 5 lines and 5 reasons; "
                "no size cap." if detail else
                f"Listed: at most 5 lines and 5 reasons per check, fewer when the answer would pass {SIZE_CAP_BYTES} bytes."),
        }

    cap = SIZE_CAP_BYTES - (NET_COUNTS_RESERVE_BYTES if counts else 0)
    result = build(SHOWN, SHOWN)
    for shown, why, width in ((3, 5, TEXT_MAX), (2, 3, TEXT_MAX), (1, 2, TEXT_MAX), (0, 1, TEXT_MAX), (0, 1, 60)):  # a reason always stays
        if detail or _size(result) <= cap:
            break
        result = build(shown, why, width)
    if counts is None:
        return result
    for nets, places in ((15, 3), (8, 2), (3, 1), (0, 0)):
        shown_counts = _counts_shown(counts, None if detail else {"nets": nets, "not_read": 3}, places)
        if detail or _size({**result, "net_counts": shown_counts}) <= SIZE_CAP_BYTES:
            break
    return {**result, "net_counts": shown_counts}
