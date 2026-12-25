"""Mirror table: the partners left and right of an axis with their offset and rotation (GitHub issue 629).

Read-only and a measurement, not a verdict. A part's position is that of ``board_tidiness.part_rows`` (``_middle``: the middle
of the box round all its pads), so both checks agree.

Partners have the same footprint (library id) and lie on the same side of the board, on the two halves. Per group of equal
parts one assignment is taken: the smallest sum of offsets, where two parts left alone cost as much as one pair at
``max_offset_mm`` (``ALONE_EXTRA_MM`` more, so that a pair exactly at the limit is a pair). ``_options`` finds every partner a
part has in any assignment as good as the best one: more than one, and nothing is chosen (``not_unique``).

The mirrored rotation comes from the pads. In a footprint's own frame, directions measured counter-clockwise from its middle, a
mirror image is ``direction -> s - direction``; a part at angle ``a`` whose pads fit onto its partner's under that map has its
mirror image at ``180 - a - s`` for an upright axis and at ``-a - s`` for a level one. ``_turns`` looks for every such ``s``, first
with each pad on the pad of the same number, then by the pads' outlines alone (shape and size rectangle). A pad whose outline its
rectangle does not settle (``_unsettled``) makes the rotation ``not_measured``.

A part whose pads reach over both sides of the axis is on the axis and has no partner. Every part meant is in exactly one of the counts.
"""

from __future__ import annotations

import fnmatch
import math
from collections import Counter
from pathlib import Path
from typing import Any

from boardproof import board_tidiness, raw_geometry, write_layer
from boardproof.board_tidiness import FLOOR_MM
from boardproof.track_jogs import _error, _valid_number

DEFAULT_MAX_OFFSET_MM = 3.0  # as pair_tol_mm of report_board_tidiness
ALONE_EXTRA_MM = 0.01
PAD_TOL_MM = 0.005  # two pad corners on one spot
SNAP_TOL_MM = 0.001  # the mirrored angle is taken as a whole degree when that moves no pad corner by more
ANGLE_TOL_DEG = 0.01
MAX_GROUP = 300  # equal parts on one half that hang together through possible partners; the search is cubic
SHOWN = 12  # rows per list without detail
_SIDES = {"x": ("left", "right"), "y": ("top", "bottom")}

LIMITS = [
    "A measurement, not a verdict: a part can be placed or turned differently on purpose.",
    "A part's position is the middle of the box round all its pads' size rectangles and custom outlines, as in part_rows of report_board_tidiness, not of its body.",
    "Partners are found by footprint, board side and position only; a different value is shown (values), nets are not read.",
    "rotation_by pad_outlines: no rotation puts every pad on the mirror image of the pad of its number (an IC with equal pads), so the pads' shapes and "
    "size rectangles decide; a half turn that leaves them alike is then not seen: read angles_deg.",
    "The rotation is not measured where a pad is custom, a trapezoid, chamfered or has another shape or size per layer, or where no angle mirrors the pads (a DIP whose pad 1 has a shape of its own). Drills are not compared.",
]


# --- the best assignment ---


def _hungarian(cost: list[list[float]]) -> tuple[list[int], list[float], list[float]]:
    """The cheapest assignment of a square matrix (column of each row) with the row and column potentials that prove it."""
    n = len(cost)
    u, v = [0.0] * (n + 1), [0.0] * (n + 1)
    row_of, way = [0] * (n + 1), [0] * (n + 1)  # 1-based; 0 is the start column
    for i in range(1, n + 1):
        row_of[0], j0 = i, 0
        least, used = [math.inf] * (n + 1), [False] * (n + 1)
        while row_of[j0]:
            used[j0] = True
            i0, delta, j1 = row_of[j0], math.inf, 0
            row, ui = cost[i0 - 1], u[i0]
            for j in range(1, n + 1):
                if not used[j]:
                    reduced = row[j - 1] - ui - v[j]
                    if reduced < least[j]:
                        least[j], way[j] = reduced, j0
                    if least[j] < delta:
                        delta, j1 = least[j], j
            for j in range(n + 1):
                if used[j]:
                    u[row_of[j]] += delta
                    v[j] -= delta
                else:
                    least[j] -= delta
            j0 = j1
        while j0:
            row_of[j0] = row_of[way[j0]]
            j0 = way[j0]
    column_of = [0] * n
    for j in range(1, n + 1):
        column_of[row_of[j] - 1] = j - 1
    return column_of, u[1:], v[1:]


def _options(offsets: dict[tuple[int, int], float], lows: list[int], highs: list[int], limit: float) -> dict[tuple[int, int], bool]:
    """The pairs of one connected group that are in any best assignment (within ``FLOOR_MM``), each with True when it is in all of them.

    A pair outside the assignment found is in another best one exactly when its reduced cost is zero and it lies on a cycle of
    such pairs and assigned ones."""
    n, alone = max(len(lows), len(highs)), limit + ALONE_EXTRA_MM
    cost = [[offsets.get((lows[i], highs[j]), alone) if i < len(lows) and j < len(highs) else alone for j in range(n)] for i in range(n)]
    column_of, u, v = _hungarian(cost)
    row_of = {j: i for i, j in enumerate(column_of)}
    tight = [{row_of[j] for j in range(n) if cost[i][j] - u[i] - v[j] <= FLOOR_MM} | {i} for i in range(n)]
    reach = [sum(1 << k for k in row) for row in tight]
    for k in range(n):
        for i in range(n):
            if reach[i] >> k & 1:
                reach[i] |= reach[k]
    found = {}
    for i in range(n):
        partners = [column_of[k] for k in tight[i] if reach[k] >> i & 1]
        for j in partners:
            if i < len(lows) and j < len(highs) and (lows[i], highs[j]) in offsets:
                found[lows[i], highs[j]] = len(partners) == 1
    return found


def _groups(offsets: dict[tuple[int, int], float]) -> list[tuple[list[int], list[int]]]:
    """The parts that hang together through possible partners, as (low half, high half)."""
    near: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for i, k in offsets:
        near.setdefault((0, i), []).append((1, k))
        near.setdefault((1, k), []).append((0, i))
    seen: set[tuple[int, int]] = set()
    groups = []
    for start in sorted(near):
        if start in seen:
            continue
        seen.add(start)
        members = [start]
        for node in members:
            for other in near[node]:
                if other not in seen:
                    seen.add(other)
                    members.append(other)
        groups.append((sorted(i for half, i in members if not half), sorted(i for half, i in members if half)))
    return groups


# --- the mirrored rotation ---


def _is_round(pad: raw_geometry.PadGeometry) -> bool:
    w, h = pad.size_mm
    return pad.shape == "circle" or w == h and (pad.shape == "oval" or pad.shape == "roundrect" and pad.rratio >= 0.5)


def _unsettled(pad: raw_geometry.PadGeometry) -> bool:
    """The pad's outline is not settled by its shape and size rectangle."""
    return pad.shape in ("custom", "trapezoid") or pad.chamfered or pad.stack_mode != "normal"


def _centre(pad: raw_geometry.PadGeometry) -> tuple[float, float]:
    """The middle of the pad's copper in the footprint's own frame."""
    return raw_geometry.place(pad.local_mm, pad.local_angle_deg, pad.offset_mm)


def _features(fp: raw_geometry.FootprintGeometry, numbers: bool) -> list[tuple[tuple, float, float]]:
    """The pads as points (tag, radius, direction) round the part's middle in its own frame: the corners of a pad, of a round one its centre."""
    mx, my = board_tidiness.local_middle(fp)
    out = []
    for pad in fp.pads:
        size = tuple(sorted(round(s, 3) for s in pad.size_mm))
        shape = "round" if _is_round(pad) else f"roundrect {pad.rratio:.3f}" if pad.shape == "roundrect" else pad.shape
        for x, y in [_centre(pad)] if _is_round(pad) else board_tidiness.pad_corners(pad):
            radius = math.hypot(x - mx, y - my)
            out.append(((pad.number if numbers else "", shape, size), radius, math.degrees(math.atan2(my - y, x - mx))))
    return out


def _fits(first: list, second: list, s: float) -> bool:
    """Every point of ``first``, mirrored by ``s``, lies on a point of ``second`` with its tag, and the other way round."""
    def spots(features: list, mirrored: bool) -> dict[tuple, list]:
        by_tag: dict[tuple, list] = {}
        for tag, radius, direction in features:
            a = math.radians(s - direction if mirrored else direction)
            by_tag.setdefault(tag, []).append((radius * math.cos(a), radius * math.sin(a)))
        return by_tag

    def all_on(points: list, others: list) -> bool:
        cells: dict[tuple[int, int], list] = {}
        for q in others:
            cells.setdefault((math.floor(q[0] / PAD_TOL_MM), math.floor(q[1] / PAD_TOL_MM)), []).append(q)
        for p in points:
            cx, cy = math.floor(p[0] / PAD_TOL_MM), math.floor(p[1] / PAD_TOL_MM)
            if not any(math.dist(p, q) <= PAD_TOL_MM for dx in (0, -1, 1) for dy in (0, -1, 1) for q in cells.get((cx + dx, cy + dy), ())):
                return False
        return True

    here, there = spots(first, True), spots(second, False)
    return here.keys() == there.keys() and all(
        len(a) == len(there[tag]) and all_on(a, there[tag]) and all_on(there[tag], a) for tag, a in here.items())


def _turns(first: raw_geometry.FootprintGeometry, second: raw_geometry.FootprintGeometry, numbers: bool) -> list[float] | None:
    """Every ``s`` that puts the pads of ``first`` on those of ``second``; None when any does (one round pad)."""
    a, b = _features(first, numbers), _features(second, numbers)
    tag, radius, direction = max(a, key=lambda f: f[1])
    if radius <= PAD_TOL_MM:
        return None if _fits(a, b, 0.0) else []
    found: list[float] = []
    for other, r, d in b:
        if other != tag or abs(r - radius) > PAD_TOL_MM:
            continue
        exact = direction + d
        whole = float(round(exact))  # footprints are drawn at whole degrees; the corners carry the file's rounding
        for s in ([whole] if math.radians(abs(exact - whole)) * radius <= SNAP_TOL_MM else []) + [exact]:
            if _fits(a, b, s):
                if all(abs(_signed(s - t)) > ANGLE_TOL_DEG for t in found):
                    found.append(s)
                break
    return found


def _signed(angle: float) -> float:
    """The angle in (-180, 180]."""
    return 180.0 - (180.0 - angle) % 360.0


def _nearest_turn(turns: list[float], first: Any, second: Any, axis: str) -> float:
    base = 180.0 if axis == "x" else 0.0
    return min((_signed(second.angle_deg - (base - first.angle_deg - s)) for s in turns), key=lambda d: (round(abs(d), 6), -d))


def rotation_of(first: raw_geometry.FootprintGeometry, second: raw_geometry.FootprintGeometry, axis: str) -> dict:
    """How ``second`` is turned against the mirror image of ``first``."""
    if any(_unsettled(p) for fp in (first, second) for p in fp.pads):
        return {"rotation": "not_measured", "rotation_why": "a pad is custom, a trapezoid, chamfered or has another shape or size per layer, so its size does not settle its outline"}
    by_number, by_outline = _turns(first, second, True), _turns(first, second, False)
    if by_outline is None:
        return {"rotation": "any", "rotation_why": "one round pad looks the same at every angle"}
    turns, by = (by_number, "pad_numbers") if by_number else (by_outline, "pad_outlines")
    if not turns:
        return {"rotation": "not_measured", "rotation_why": "at no angle are the pads of one part, by shape and size, the mirror image of the other's"}
    off = _nearest_turn(turns, first, second, axis)
    size = abs(off)
    kind = "mirrored" if size <= ANGLE_TOL_DEG else "turned_180" if size >= 180.0 - ANGLE_TOL_DEG else "turned"
    out = {"rotation": kind, "rotation_off_deg": round(off, 3) + 0.0, "rotation_by": by}
    if kind != "mirrored":
        out["pads_look_mirrored"] = abs(_nearest_turn(by_outline, first, second, axis)) <= ANGLE_TOL_DEG
    return out


# --- the table ---


def report_mirror_pairs(
    pcb_path: str | Path,
    axis: str = "x",
    at_mm: float | None = None,
    parts: list[str] | None = None,
    max_offset_mm: float = DEFAULT_MAX_OFFSET_MM,
    detail: bool = False,
) -> dict:
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if axis not in ("x", "y"):
        return _error("axis must be 'x' (the upright line x = at_mm) or 'y' (the level line y = at_mm)")
    if at_mm is not None and not _valid_number(at_mm, -10_000.0, 10_000.0, low_open=False):
        return _error("at_mm must be a finite number from -10000 to 10000, or omitted for the middle of the board outline")
    if parts is not None and (not isinstance(parts, list) or not parts or not all(isinstance(p, str) and p for p in parts)):
        return _error("parts must be a non-empty list of references or patterns such as 'R*', or omitted for every part")
    if not _valid_number(max_offset_mm, FLOOR_MM, 50.0, low_open=True):
        return _error(f"max_offset_mm must be a finite number above {FLOOR_MM} and at most 50")
    try:
        root = write_layer.load(src)
        footprints = raw_geometry.read_footprints(root)
        nodes = [n for n in root.children if not n.is_atom and n.name == "footprint"]
        values = [board_tidiness._value_of(node) for node in nodes]
        if at_mm is None:
            outline = raw_geometry.read_board_outline(root)
            if outline.bbox_mm is None or outline.problems:
                why = "; ".join(outline.problems[:3]) or "the board has no outline"
                return _error(f"the middle of the board outline cannot be measured ({why}): give at_mm")
            low, high = (0, 2) if axis == "x" else (1, 3)
            line = (outline.bbox_mm[low] + outline.bbox_mm[high]) / 2
        else:
            line = float(at_mm)
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    return _table(footprints, values, axis, line, at_mm is not None, parts, max_offset_mm, detail)


def _table(footprints: list, values: list[str], axis: str, line: float, given: bool, patterns: list[str] | None, limit: float, detail: bool) -> dict:
    def match(ref: str, pattern: str) -> bool:
        return ref == pattern or fnmatch.fnmatchcase(ref, pattern)

    names = [fp.reference or f"(no reference, {fp.uuid or 'no uuid'})" for fp in footprints]
    meant = [i for i, fp in enumerate(footprints) if patterns is None or any(match(fp.reference, p) for p in patterns)]
    reasons = [f"parts {p!r} matches no part" for p in patterns or () if not any(match(fp.reference, p) for fp in footprints)]
    lacking: dict[str, list[int]] = {}
    for i in meant:
        if not footprints[i].pads or not footprints[i].lib_id:
            lacking.setdefault("a library id" if footprints[i].pads else "pads, so no position", []).append(i)

    def listed(members: list[int]) -> str:
        shown = members if detail else members[:SHOWN]
        return ", ".join(names[i] for i in shown) + (f" and {len(members) - len(shown)} more" if len(members) > len(shown) else "")

    for what, members in sorted(lacking.items()):
        reasons.append(f"{len(members)} part(s) without {what}, not compared: {listed(members)}")
    compared = {i for i in meant if footprints[i].pads and footprints[i].lib_id}

    # every position as (across, along): the distance from the axis, the coordinate along it
    turn = (lambda p: (p[0] - line, p[1])) if axis == "x" else (lambda p: (p[1] - line, p[0]))
    middles = {i: board_tidiness._middle(fp) for i, fp in enumerate(footprints) if fp.pads}
    at = {i: turn(p) for i, p in middles.items()}

    def offset(i: int, k: int) -> tuple[float, float]:
        """Along and across the axis: where k lies against the mirrored place of i (across: how much farther from the axis)."""
        across = at[i][0] + at[k][0]
        return at[k][1] - at[i][1], across if at[i][0] <= 0 else -across

    def spot(i: int) -> list[float]:
        return [round(c, 4) + 0.0 for c in middles[i]]

    def on_axis(i: int) -> bool:
        fp = footprints[i]
        across = []
        for p in fp.pads:
            reach = p.size_mm[0] / 2 if _is_round(p) else 0.0
            for c in [_centre(p)] if reach else board_tidiness.pad_corners(p):
                middle = turn(raw_geometry.place(fp.at_mm, fp.angle_deg, c))[0]
                across += [middle - reach, middle + reach]
        return min(across) < -FLOOR_MM and max(across) > FLOOR_MM

    crossing = {i for i in sorted(compared) if on_axis(i)}
    halves: dict[tuple[str, str], tuple[list[int], list[int]]] = {}
    for i in sorted(compared - crossing):
        halves.setdefault((footprints[i].lib_id, footprints[i].side), ([], []))[at[i][0] > 0].append(i)

    def pair(i: int, k: int) -> dict:
        along, across = offset(i, k)
        row = {"parts": [names[i], names[k]], "along_mm": round(along, 4) + 0.0, "across_mm": round(across, 4) + 0.0,
               "angles_deg": [round(footprints[n].angle_deg % 360.0, 3) % 360.0 for n in (i, k)],
               **rotation_of(footprints[i], footprints[k], axis), "positions_mm": [spot(i), spot(k)],
               "footprint": footprints[i].lib_id, "side": footprints[i].side}
        if values[i] != values[k]:
            row["values"] = [values[i], values[k]]
        return row

    pairs: list[dict] = []
    open_choice: list[dict] = []
    settled: set[int] = set()
    partner: dict[int, int] = {}
    too_many = 0
    for _key, (lows, highs) in sorted(halves.items()):
        offsets = {(i, k): d for i in lows for k in highs if (d := math.hypot(*offset(i, k))) <= limit + 1e-9}
        of_low: dict[int, dict[tuple[int, int], float]] = {}
        for key, d in offsets.items():
            of_low.setdefault(key[0], {})[key] = d
        for low, high in _groups(offsets):
            if max(len(low), len(high)) > MAX_GROUP:
                too_many += len(low) + len(high)
                reasons.append(f"{len(low)} and {len(high)} equal parts ({footprints[low[0]].lib_id}, {footprints[low[0]].side}) lie too close together to "
                               f"assign (at most {MAX_GROUP} on a half), not compared: name fewer in parts or lower max_offset_mm: {listed(low + high)}")
                settled |= {*low, *high}
                continue
            options = _options({key: d for i in low for key, d in of_low[i].items()}, low, high, limit)
            count = Counter(n for key in options for n in key)
            sure = {key for key, only in options.items() if only and count[key[0]] == count[key[1]] == 1}
            for i, k in sorted(sure):
                pairs.append(pair(i, k))
                partner[i], partner[k] = k, i
            for some_low, some_high in _groups({key: 0.0 for key in options if key not in sure}):
                candidates = [key for key in sorted(options) if key[0] in some_low and key not in sure]
                row = {"parts": [[names[i] for i in some_low], [names[k] for k in some_high]], "equally_good_pairs": len(candidates)}
                if detail:
                    row["candidates"] = [pair(i, k) for i, k in candidates]
                open_choice.append(row)
                settled |= {*some_low, *some_high}
    settled |= partner.keys()

    lone: list[dict] = []
    for i in sorted(compared - crossing - settled):
        fp = footprints[i]
        row = {"part": names[i], "half": _SIDES[axis][at[i][0] > 0], "position_mm": spot(i), "footprint": fp.lib_id, "side": fp.side}
        near = sorted((math.hypot(*offset(i, k)), k) for k, other in enumerate(footprints) if k != i and other.pads and other.lib_id == fp.lib_id
                      and (k in crossing or at[k][0] * at[i][0] < 0))
        same = [(d, k) for d, k in near if k in compared and footprints[k].side == fp.side]
        if same:
            d, k = same[0]
            row["nearest"] = {"part": names[k], "offset_mm": round(d, 4), **({"on_axis": True} if k in crossing else {}),
                              **({"partner_of": names[partner[k]]} if k in partner else {})}
        there = [f"{names[k]}: " + (f"on the {footprints[k].side}" if footprints[k].side != fp.side else "not among the parts meant")
                 for d, k in near if d <= limit + 1e-9 and (k not in compared or footprints[k].side != fp.side)]
        if there:
            row["at_the_mirrored_place"] = there
        lone.append(row)

    middle_parts = [{"part": names[i], "off_axis_mm": round(at[i][0], 4) + 0.0, "position_mm": spot(i), "footprint": footprints[i].lib_id,
                     "side": footprints[i].side} for i in crossing]
    middle_parts.sort(key=lambda r: (-abs(r["off_axis_mm"]), r["part"]))

    def moved(row: dict) -> bool:
        return max(abs(row["along_mm"]), abs(row["across_mm"])) > FLOOR_MM

    pairs.sort(key=lambda r: (-round(math.hypot(r["along_mm"], r["across_mm"]), 3), r["rotation"] in ("mirrored", "any"), r["parts"]))
    fitting: list[dict] = []
    off: list[dict] = []
    unmeasured: list[dict] = []  # at its place, but how it is turned is not known
    for row in pairs:
        if moved(row) or row["rotation"] in ("turned", "turned_180"):
            off.append(row)
        else:
            (unmeasured if row["rotation"] == "not_measured" else fitting).append(row)
    unknown = sum(r["rotation"] == "not_measured" for r in pairs)
    if unknown:
        reasons.append(f"{unknown} pair(s) whose rotation could not be measured (rotation not_measured)")
    turned = Counter(r["rotation"] for r in pairs)
    counts = {
        "parts_meant": len(meant), "pairs": len(pairs), "parts_not_unique": sum(len(h) for r in open_choice for h in r["parts"]),
        "parts_without_partner": len(lone), "parts_on_axis": len(crossing), "parts_not_compared": len(meant) - len(compared) + too_many,
        "pairs_mirrored": len(fitting), "pairs_off": len(off), "pairs_rotation_not_measured": len(unmeasured), "of_them_moved": sum(map(moved, off)), "of_them_turned_180": turned["turned_180"],
        "of_them_turned_otherwise": turned["turned"], "on_axis_but_off_its_line": sum(abs(r["off_axis_mm"]) > FLOOR_MM for r in middle_parts),
    }
    lists = {"pairs_off": off, "rotation_not_measured": unmeasured, "not_unique": open_choice, "without_partner": lone, "on_axis": middle_parts, "pairs_mirrored": fitting}
    room = {name: len(rows) if detail else 0 if name == "pairs_mirrored" else SHOWN for name, rows in lists.items()}
    found = off or open_choice or lone or counts["on_axis_but_off_its_line"]
    return {
        "status": "findings" if found else "incomplete" if reasons else "none_found" if compared else "nothing_checked",
        "axis": {"line": f"{axis} = {line:.4f}",
                 "from": "at_mm" if given else "the middle of the board outline's box", "halves": list(_SIDES[axis])},
        "counts": counts,
        **{name: rows[:room[name]] for name, rows in lists.items() if detail or name != "pairs_mirrored"},
        "not_listed": {name: len(rows) - room[name] for name, rows in lists.items() if len(rows) > room[name]},
        "coverage_complete": not reasons and bool(compared),
        "incomplete_reasons": reasons,
        "parameters": {"axis": axis, "at_mm": line, "parts": patterns, "max_offset_mm": limit, "same_place_mm": FLOOR_MM, "same_angle_deg": ANGLE_TOL_DEG},
        "limits": LIMITS,
        "note": "Read-only; page frame, mm, y down. detail=true lists everything." if not detail else "Read-only; page frame, mm, y down. Everything is listed.",
    }
