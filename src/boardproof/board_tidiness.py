"""Board tidiness: the owner's eye for a tidy board as one repeatable, size-capped summary (GitHub issue 519).

Read-only. ``report_board_tidiness`` runs the existing finders (bundle pitch, redundant copper, jogs, detours, width
changes, via and test-point lines), counts KiCad's own dangling-copper findings, and adds the two checks that had no
finder: ``mini_diagonals`` and ``part_rows``. Per check it gives a status, counts per kind, a few lines and, in
``not_measured``, the number of reasons why something could not be judged and the first of them (never none of them); the
tool named in ``full_list`` gives the rest, for the two own checks this one with ``detail``.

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
footprint's raw (at) is off that grid, counted from the board's grid origin). Pairs are issue 540, not this module.

P9: a check that raised, refused or read only a part is named with its reason and never counts as tidy; a check left out
by the caller makes the result ``incomplete`` when nothing was found. Not a verdict on the board and not ``verify_board``.
"""

from __future__ import annotations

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
    kicad_cli,
    raw_geometry,
    redundant_copper,
    track_bundles,
    track_detours,
    track_jogs,
    track_width_changes,
    write_layer,
)
from boardproof.track_jogs import _error, _fmt, _pt, _valid_number

# the coordinator's decision in issue 519, 2026-12-22
DEFAULT_MINI_DIAGONAL_MAX_MM = 0.2
DEFAULT_ROW_LINE_TOL_MM = 0.5
DEFAULT_ROW_GAP_MAX_MM = 10.0
DEFAULT_ROW_PITCH_TOL_MM = 0.05
ANGLE_TOL_DEG = 0.5
FLOOR_MM = 0.001  # below it two coordinates are the same
ZERO_LENGTH_MM = 1e-3
ROW_MIN_PARTS = 3

SHOWN = 5  # lines and reasons listed per check in the summary
TEXT_MAX = 240  # characters of one listed line or reason
SIZE_CAP_BYTES = 16_000  # of the summary as indented JSON (detail=false)

LIMITS = [
    "A finding is a matter of taste, not an error; some stay for a good reason (a jog that dodges a pad).",
    "Each check keeps the limits its own tool states (see full_list); one piece can be listed by more than one check.",
    "A row is three or more parts of one footprint on one side; rows of mixed footprints, diagonal rows and pairs are not read.",
    "A part's position is the middle of the box round all its pads' size rectangles and custom outlines, holes and paste pads included, not of its body "
    "or exact copper; the offset of a part turned differently from its row depends on that choice.",
    "Whether parts sit on a placement grid is only checked when grid_mm is given (grid_checked), and only for parts in a row.",
    "Not a verdict on the board and not verify_board.",
]


def _result(findings: list[dict], reasons: list[str], checked: int, summary: dict) -> dict:
    findings.sort(key=lambda f: f["line"])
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


def _middle(fp: raw_geometry.FootprintGeometry) -> tuple[float, float]:
    """The middle of the box round every pad's size rectangle (own turn, drill offset) and custom outline, copper or not, on the page."""
    corners = []
    for p in fp.pads:
        w, h = p.size_mm[0] / 2, p.size_mm[1] / 2
        for x0, y0, x1, y1 in [(-w, -h, w, h), *([p.custom_box] if p.custom_box else [])]:
            corners += [raw_geometry.place(p.local_mm, p.local_angle_deg, (x + p.offset_mm[0], y + p.offset_mm[1]))
                        for x in (x0, x1) for y in (y0, y1)]
    xs, ys = [c[0] for c in corners], [c[1] for c in corners]
    return raw_geometry.place(fp.at_mm, fp.angle_deg, ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2))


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


def part_rows(root: Any, line_tol: float, gap_max: float, pitch_tol: float, grid_mm: float | None) -> dict:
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
        for axis in ("x", "y"):
            points = middles if axis == "x" else [(y, x) for x, y in middles]
            for line, run in _rows(points, line_tol, gap_max):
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
                    rest = [(c - o) - round((c - o) / grid_mm) * grid_mm for c, o in zip(fps[i].at_mm, grid, strict=True)]
                    if max(map(abs, rest)) > FLOOR_MM and id(fps[i]) not in off_grid:
                        off_grid.add(id(fps[i]))
                        add("row_off_grid", f"{fps[i].reference or '?'} (at) {_fmt(fps[i].at_mm)}",
                            f"{rest[0]:+.4f}, {rest[1]:+.4f} mm off the {grid_mm:g} mm grid", part=fps[i].reference,
                            offset_xy_mm=[round(r, 4) for r in rest])
    findings += turned.values()
    return _result(findings, reasons, rows, {"parts_read": len(footprints), "rows": rows})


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
    for v in violations:
        if v["type"] in kinds:
            item = (v.get("items") or [{}])[0]
            pos = item.get("pos") or {}
            where = f"({pos['x']:.4f}, {pos['y']:.4f})" if {"x", "y"} <= pos.keys() else "(no position)"
            findings.append({"kind": v["type"], "line": f"{v['type']}\t{item.get('description', '?')}\t{where}"})
    reasons = [f"the board's rule severities ignore {k}, so KiCad does not report it" for k in ignored]
    return _result(findings, reasons, copper, {})


# --- the summary ---

# check -> (tool with the full list, as text for full_list, the tool's list name, kind when its items carry none, worst-first figure)
_FULL: dict[str, tuple[str, str, str, str]] = {
    "bundle_spacing": ("report_track_bundles", "bundles", "uneven_pitch", "pitch_spread_mm"),
    "stubs": ("find_redundant_copper", "findings", "", ""),
    "free_ends": ("pcb_run_drc (one check; only a verify_board PASS counts)", "findings", "", ""),
    "jogs": ("find_track_jogs", "findings", "", ""),
    "mini_diagonals": ("report_board_tidiness", "findings", "", ""),
    "detours": ("find_track_detours", "detours", "detour", "excess_mm"),
    "width_changes": ("find_track_width_changes", "findings", "width_change", ""),
    "via_lines": ("find_alignment_offsets", "findings", "", ""),
    "part_rows": ("report_board_tidiness", "findings", "", ""),
}
CHECKS = tuple(_FULL)
OWN = ("mini_diagonals", "part_rows")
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


def report_board_tidiness(
    pcb_path: str | Path,
    checks: list[str] | None = None,
    mini_diagonal_max_mm: float = DEFAULT_MINI_DIAGONAL_MAX_MM,
    row_line_tol_mm: float = DEFAULT_ROW_LINE_TOL_MM,
    row_gap_max_mm: float = DEFAULT_ROW_GAP_MAX_MM,
    row_pitch_tol_mm: float = DEFAULT_ROW_PITCH_TOL_MM,
    grid_mm: float | None = None,
    detail: bool = False,
) -> dict:
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if checks is not None and (not isinstance(checks, list) or not checks or not all(isinstance(c, str) and c in CHECKS for c in checks)):
        return _error(f"checks must be a non-empty list out of {list(CHECKS)}, or omitted for every check")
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
    try:
        before = hashlib.sha256(src.read_bytes()).hexdigest()
        root = write_layer.load(src)
        if not raw_geometry.board_copper_layers(root):
            return _error("the board has no (layers ...) table, so its copper layers are unknown")
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")

    run: dict[str, Callable[[], dict]] = {
        "bundle_spacing": lambda: track_bundles.report_track_bundles(src),
        "stubs": lambda: redundant_copper.find_redundant_copper(src, detail=True),
        "free_ends": lambda: free_ends(src, root),
        "jogs": lambda: track_jogs.find_track_jogs(src, detail=True),
        "mini_diagonals": lambda: mini_diagonals(root, mini_diagonal_max_mm),
        "detours": lambda: track_detours.find_track_detours(src, detail=True),
        "width_changes": lambda: track_width_changes.find_track_width_changes(src, detail=True),
        "via_lines": lambda: alignment_offsets.find_alignment_offsets(src, detail=True),
        "part_rows": lambda: part_rows(root, row_line_tol_mm, row_gap_max_mm, row_pitch_tol_mm, grid_mm),
    }
    done: dict[str, dict] = {}
    for check in CHECKS:
        if checks is not None and check not in checks:
            continue
        try:
            done[check] = _digest(check, run[check]())
        except Exception as exc:  # noqa: BLE001 - one check that fails is named, the others still count
            done[check] = {"status": "not_measured", "items": [], "reasons": [f"{type(exc).__name__}: {exc}"]}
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
            if check == "part_rows":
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
                           "fixed": {"angle_tol_deg": ANGLE_TOL_DEG, "same_coordinate_mm": FLOOR_MM, "row_min_parts": ROW_MIN_PARTS,
                                     "mini_diagonal_min_mm": ZERO_LENGTH_MM}},
            "limits": LIMITS,
            "note": "Read-only; page frame, mm. The counts cover every finding and reason. " + (
                "Listed: every finding and reason of mini_diagonals and part_rows, of the other checks at most 5 lines and 5 reasons; "
                "no size cap." if detail else
                f"Listed: at most 5 lines and 5 reasons per check, fewer when the answer would pass {SIZE_CAP_BYTES} bytes."),
        }

    result = build(SHOWN, SHOWN)
    for shown, why, width in ((3, 5, TEXT_MAX), (2, 3, TEXT_MAX), (1, 2, TEXT_MAX), (0, 1, TEXT_MAX), (0, 1, 60)):  # a reason always stays
        if detail or _size(result) <= SIZE_CAP_BYTES:
            break
        result = build(shown, why, width)
    return result
