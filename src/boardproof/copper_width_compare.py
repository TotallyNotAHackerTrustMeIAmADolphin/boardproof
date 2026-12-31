"""The narrowest copper of named paths on two states of a board (GitHub issue 636).

Read-only. Both boards are measured by ``copper_width`` (``read_board``, ``measure_pairs``); nothing is measured here a
second time. What this module adds is the comparison per path and ``near``: which pads, vias, tracks, zones, rule areas and
board edges stand next to the narrowest place, and whether the other board has the same item at the same distance.

P9: a path that one of the two boards does not settle is ``unknown`` and the answer ``incomplete``; it is never counted as
within the tolerance. ``near`` only names neighbours: it is not a proof of the cause, and an item it cannot read is listed.

``revision_widths`` is the same comparison in the answer of a tool that wrote a refilled revision (issue 666).
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from boardproof import board_window, checkpoint, copper_width as cw, output_detail, raw_geometry, spec_check, track_edit

DEFAULT_TOLERANCE_MM = 0.05
NEAR_MM = 2.0  # an item counts as near when it is within this of the disc that just fits at the narrowest place
NEAR_LISTED = 5
_SAME_MM = 0.001
AT_PAD_MM = 1.0  # a thermal spoke lies within its gap of the pad
TIME_LIMIT_S = (5, 3600)
_ORDER = ("lost", "narrower", "not_calculated", "unknown", "joined", "wider", "no_path", "within_tolerance")
_UNCHANGED = ("no_path", "within_tolerance")  # only counted without detail


def _number(value: Any, low: float, high: float) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and low <= value <= high

NOTE = ("Read-only; a narrower path is not an error by itself, and this is not DRC and not verify_board. One corridor per path: "
        "parallel copper, via barrels and length are not compared (report_copper_resistance sees them). Only the narrowest place "
        "counts: copper lost where the path is still wider is not seen on any within_tolerance path. A frequent case is counted in "
        "narrowest_at_end_pad_count: the narrowest place is at an end pad (often a thermal spoke), or was not located.")


WIDTH_PATHS_SENTENCE = (
    "width_paths (optional, {nets, pads?} as compare_copper_width takes them) names power paths: after the write the answer's "
    "copper_width is compare_copper_width of the source with a fresh kicad-cli fill against the new revision, and lists the paths that "
    "are lost, narrower, wider, joined or unknown (not measured, never unchanged). A narrower path is information: the revision is "
    "written all the same. copper_width with status error means nothing was compared; then ask compare_copper_width with "
    "a copy of the source whose zones were refilled (with a stale stored fill it answers unknown). "
    "It adds up to three kicad-cli zone refills and the measuring to the call, so it takes longer on a large board."
)
NOT_USED = "nothing was written and the revision_token was not used"


def _line(points: list[tuple[float, float]]) -> Any:
    from shapely.geometry import LineString, Point

    return Point(points[0]) if len(set(points)) == 1 else LineString(points)


def _edge(item: raw_geometry.OutlineItem) -> Any:
    from shapely.geometry import Point, Polygon

    p = item.points
    if item.kind == "circle":
        return Point(p[0]).buffer(math.dist(*p), quad_segs=64).exterior
    if item.kind == "rect":
        (x1, y1), (x2, y2) = p
        return Polygon([(x1, y1), (x2, y1), (x2, y2), (x1, y2)]).exterior
    if item.kind == "line":
        return _line(list(p))
    if item.kind == "arc":
        return _line(board_window._arc_points(*p))
    if item.kind == "curve":
        return _line([raw_geometry._bezier(*p, k / 64) for k in range(65)])
    return _line(_ring(item.contour))


def _ring(contour: Any) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    for part in contour.items:
        points += board_window._arc_points(part.start, part.mid, part.end) if isinstance(part, raw_geometry.Arc) else [part]
    return [*points, points[0]]


class _Surroundings:
    """What stands on a board: per copper layer the items as (kind, name, net, copper or None, hole or None)."""

    def __init__(self, root: Any) -> None:
        self.table = raw_geometry.net_table(root)
        self.rows = raw_geometry.board_copper_layers(root) or ()
        self.layers = [name for name, _user in self.rows]
        self.items: dict[str, list[tuple]] = {name: [] for name in self.layers}
        self.unread: list[str] = []
        for node in root.children:
            if node.is_atom:
                continue
            if node.name in ("segment", "arc", "via"):
                self._take(node.name, lambda node=node: self._track(node))
            elif node.name == "zone":
                self._take("zone", lambda node=node: self._zone(node, None))
        for fp in (c for c in root.children if not c.is_atom and c.name == "footprint"):
            self._take("footprint", lambda fp=fp: self._footprint(fp))
        outline = raw_geometry.read_board_outline(root)
        self.unread.extend(f"board edge: {p}" for p in outline.problems)
        for item in outline.items:
            self._take("board edge", lambda item=item: self._add(self.layers, "board edge", "board edge", None, _edge(item), None))

    def _take(self, what: str, read: Any) -> None:
        try:
            read()
        except Exception as exc:  # noqa: BLE001 - it is named in near_not_read, the widths do not depend on it
            self.unread.append(f"{what}: {exc}")

    def _add(self, layers: Any, kind: str, name: str, net: str | None, copper: Any, hole: Any) -> None:
        for layer in layers:
            self.items[layer].append((kind, name, net, copper, hole))

    def _track(self, node: Any) -> None:
        net = raw_geometry.net_name(node, self.table)
        if node.name == "via":
            at = track_edit.xy(node, "at")
            size, drill = (raw_geometry.num(node.find(k).values[0], k) for k in ("size", "drill"))
            self._add(board_window._via_layers(node, self.layers), "via", f"via at ({at[0]:g}, {at[1]:g})", net,
                      cw._disc(at, size), cw._disc(at, drill))
            return
        start, end = track_edit.xy(node, "start"), track_edit.xy(node, "end")
        points = [start, end] if node.name == "segment" else board_window._arc_points(start, track_edit.xy(node, "mid"), end)
        width = raw_geometry.num(node.find("width").values[0], "width")
        self._add([track_edit.layer(node)], "track", f"track ({start[0]:g}, {start[1]:g}) to ({end[0]:g}, {end[1]:g})", net,
                  _line(points).buffer(width / 2), None)

    def _zone(self, node: Any, owner: Any) -> None:
        from shapely.geometry import Polygon
        from shapely.ops import unary_union

        zone = raw_geometry._zone(node, owner)
        on = raw_geometry.zone_copper_layers(zone.layers, self.layers)
        area = Polygon(_ring(zone.outline), [_ring(h) for h in zone.holes]) if on else None
        if zone.keepout:
            if any(str(v) == "not_allowed" for t in node.find("keepout").find_all("copperpour") for v in t.values):
                self._add(on, "rule area", f"rule area {zone.name or zone.uuid}", None, area, None)
            return
        net = raw_geometry.net_name(node, self.table)
        fills: dict[str, list] = {}
        for layer, poly in cw._fill_shapes(node):
            fills.setdefault(layer, []).append(poly)
        for layer in on:
            name = f"zone {zone.name or net}"
            if layer in fills:
                self._add([layer], "zone", name, net, unary_union(fills[layer]), None)
            else:
                self._add([layer], "zone", f"{name} (no stored fill, its outline)", net, area, None)

    def _footprint(self, fp: Any) -> None:
        from shapely.geometry import Polygon

        ref = raw_geometry.reference_of(fp) or "?"
        x, y, angle = raw_geometry.at_of(fp, f"footprint {ref}")

        def pad(node: Any) -> None:
            read = raw_geometry.read_pad(node, (x, y), angle, ref, self.rows)
            name, hole = f"pad {ref}.{read.number}", cw._pad_hole(node, read)
            net = raw_geometry.net_name(node, self.table)
            for layer in self.layers:
                copper = None
                if read.kind != "np_thru_hole" and read.may_be_on(layer):
                    try:
                        copper = cw._pad_shape(read.whole(), layer)
                    except raw_geometry.RawGeometryError:  # another outline: the rectangle that holds it
                        copper = Polygon(raw_geometry.pad_ring(read, ref))
                if copper is not None or hole is not None:
                    self._add([layer], "pad", name, net, copper, hole)

        for node in (c for c in fp.children if not c.is_atom):
            if node.name == "pad":
                self._take(f"a pad of {ref}", lambda node=node: pad(node))
            elif node.name == "zone":
                self._take(f"a zone in {ref}", lambda node=node: self._zone(node, fp))

    def at(self, net: str, layer: str, point: tuple[float, float], reach: float) -> list[tuple[str, str, str | None, float]]:
        """(kind, name, net, distance) of what lies within ``reach``: other nets' copper and holes, and of ``net`` itself
        only the holes, because its copper belongs to the path."""
        from shapely.geometry import Point

        spot = Point(point)
        out = []
        for kind, name, of, copper, hole in self.items.get(layer, []):
            shapes = [g for g in ((hole,) if of == net else (copper, hole)) if g is not None]
            if shapes and (gap := min(g.distance(spot) for g in shapes)) <= reach:
                out.append((kind, name, of, gap))
        return out


def _near(row: dict, place: dict, width: float, after: _Surroundings, before: _Surroundings, detail: bool) -> dict:
    point, reach = (place["x_mm"], place["y_mm"]), width / 2 + NEAR_MM
    if point[0] is None:
        return {"near": [], "near_count": None}
    was: dict[tuple, list[float]] = {}
    for *key, gap in before.at(row["net"], place["layer"], point, reach + _SAME_MM):
        was.setdefault(tuple(key), []).append(gap)
    items = [{"item": name, "kind": kind, "net": of, "distance_mm": round(gap, 3),
              "same_before": any(abs(gap - g) <= _SAME_MM for g in was.get((kind, name, of), []))}
             for kind, name, of, gap in after.at(row["net"], place["layer"], point, reach)]
    items.sort(key=lambda i: (i["same_before"], i["distance_mm"], i["item"]))
    return {"near": items if detail else items[:NEAR_LISTED], "near_count": len(items)}


def _compared(old: dict, new: dict, tolerance: float) -> dict:
    """The change of one path between its rows of the two boards."""
    row = {"net": new["net"], "pads": new["pads"], "change": "unknown", "before_mm": old["width_mm"],
           "after_mm": new["width_mm"], "difference_mm": None}
    settled = ("measured", "no_path")
    unsettled = [side for side, r in (("before", old), ("after", new)) if r["status"] not in settled]
    if unsettled:
        return {**row, "not_measured_on": unsettled}
    if old["status"] == "no_path" or new["status"] == "no_path":
        change = "no_path" if old["status"] == new["status"] else "lost" if new["status"] == "no_path" else "joined"
        return {**row, "change": change}
    difference = round(new["width_mm"] - old["width_mm"], 4)
    change = "within_tolerance" if abs(difference) <= tolerance else "narrower" if difference < 0 else "wider"
    return {**row, "change": change, "difference_mm": difference}


def _at_end_pad(net: Any, measured: dict) -> bool | None:
    """Whether the narrowest place of a measured path lies within ``AT_PAD_MM`` of one of its two end pads;
    None when the place is not located."""
    from shapely.geometry import Point

    spot = measured["bottleneck"]
    if spot["x_mm"] is None:
        return None
    here = Point(spot["x_mm"], spot["y_mm"])
    return any(shape.distance(here) <= AT_PAD_MM for name in measured["pads"] for pad in net.terminals[name]
               for layer, shape in pad["shapes"].items() if layer == spot["layer"])


def compare_copper_width(
    before_pcb_path: str | Path,
    after_pcb_path: str | Path,
    nets: list[str],
    pads: list[str] | None = None,
    tolerance_mm: float = DEFAULT_TOLERANCE_MM,
    resolution_mm: float = cw.DEFAULT_RESOLUTION_MM,
    detail: bool = False,
    time_limit_s: float | None = None,
    *,
    cancel: threading.Event | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """``time_limit_s`` None: calculated in this process, without a limit."""
    began = time.monotonic()
    if time_limit_s is not None and not _number(time_limit_s, *TIME_LIMIT_S):
        return cw._error(f"time_limit_s must be a number in [{TIME_LIMIT_S[0]}, {TIME_LIMIT_S[1]}]")
    sources = {"before": Path(before_pcb_path), "after": Path(after_pcb_path)}
    for side, src in sources.items():
        if not src.is_file():
            return cw._error(f"{side}: file not found: {src}")
    if sources["before"].samefile(sources["after"]):
        return cw._error("before_pcb_path and after_pcb_path are the same file: keep a copy of the project from before the change")
    if problem := cw.arguments_problem(nets, pads, resolution_mm, detail):
        return cw._error(problem)
    if isinstance(tolerance_mm, bool) or not isinstance(tolerance_mm, (int, float)) \
            or not (math.isfinite(tolerance_mm) and tolerance_mm > 0):
        return cw._error("tolerance_mm must be a finite number above 0")
    if tolerance_mm < resolution_mm:  # the widths step by the resolution: a coarser one hides a change
        return cw._error(f"tolerance_mm ({tolerance_mm}) must be at least resolution_mm ({resolution_mm})")
    request = {
        "before_pcb_path": str(sources["before"]),
        "after_pcb_path": str(sources["after"]),
        "nets": list(nets),
        "pads": list(pads) if pads is not None else None,
        "tolerance_mm": tolerance_mm,
        "resolution_mm": resolution_mm,
        "detail": detail,
    }
    if time_limit_s is None and cancel is None:
        report = calculate(request, lambda _part: None)
    else:
        with tempfile.TemporaryDirectory(prefix="boardproof_width_compare_") as tmp:
            report = _limited(request, Path(tmp), time_limit_s, began, cancel=cancel, progress=progress)
    if "parameters" in report:
        report["parameters"]["time_limit_s"] = time_limit_s
    return report


def _report(
    jobs: list[tuple[str, str, str]],
    parts: dict[int, dict],
    reasons: dict[str, list[str]],
    unnamed: list[str],
    unread: list[str],
    tolerance_mm: float,
    resolution_mm: float,
    detail: bool,
    missing: str = "",
) -> dict:
    """Build the comparison answer from finished path parts; any unfinished path is ``not_calculated``."""
    compared: list[dict] = []
    extra_reasons: list[str] = []
    for i, job in enumerate(jobs):
        if i in parts:
            compared.append(parts[i]["row"])
        else:
            compared.append({
                "net": job[0],
                "pads": [job[1], job[2]],
                "change": "not_calculated",
                "before_mm": None,
                "after_mm": None,
                "difference_mm": None,
            })
            extra_reasons.append(f"{job[0]}: {job[1]} to {job[2]}: not calculated: {missing}")
    compared.sort(key=lambda r: (_ORDER.index(r["change"]), -abs(r["difference_mm"] or 0.0), r["net"], r["pads"]))
    shown = compared if detail else [r for r in compared if r["change"] not in _UNCHANGED]
    incomplete = [f"{' and '.join(sides)}: {text}" for text, sides in reasons.items()] + extra_reasons
    not_done = bool(extra_reasons) or bool(missing)
    if missing and not extra_reasons:
        incomplete.append(f"not calculated: {missing}")
    return {
        "status": "incomplete" if (incomplete or not_done or any(r["change"] in ("unknown", "not_calculated") for r in compared))
        else "measured" if compared else "nothing_checked",
        **output_detail.capped("paths", compared, True, "change"),
        **{k: v for k, v in output_detail.capped("paths", shown, detail, None).items() if k != "paths_count"},
        "narrowest_at_end_pad_count": sum(1 for r in compared if r.get("narrowest_at_end_pad", False) is not False),
        "incomplete_reasons": incomplete,
        "nets_without_named_pads": unnamed,
        **(output_detail.listing("near_not_read", unread, detail) if unread else {}),
        "parameters": {"tolerance_mm": tolerance_mm, "resolution_mm": resolution_mm},
        "accuracy": (f"each width is at most {resolution_mm} mm and 0.2 percent under its true value, never over it, so a "
                     "difference is off by at most that much either way"),
        "note": NOTE,
    }


def calculate(request: dict, done: Callable[[dict], None]) -> dict:
    """Measure and compare a checked request pair by pair. ``done`` receives ``meta`` then each finished path."""
    sources = {"before": Path(request["before_pcb_path"]), "after": Path(request["after_pcb_path"])}
    nets = request["nets"]
    pads = request["pads"]
    tolerance_mm = request["tolerance_mm"]
    resolution_mm = request["resolution_mm"]
    detail = request["detail"]
    names = list(dict.fromkeys(nets))
    roots, reads = {}, {}
    for side, src in sources.items():
        try:
            roots[side], reads[side] = cw.read_board(src, names)
        except Exception as exc:  # noqa: BLE001 - the message names the file or token
            return cw._error(f"{side}: could not read the board: {exc}")

    reasons: dict[str, list[str]] = {}  # text -> the sides it holds for
    jobs: list[tuple[str, str, str]] = []
    unnamed: list[str] = []
    found: set[str] = set()
    for name in names:
        on = {side: set(read[name].terminals) for side, read in reads.items()}
        either = on["before"] | on["after"]
        found |= either
        chosen = sorted(either if pads is None else either & set(pads))
        if pads is not None and not chosen and either:
            unnamed.append(name)
            continue
        if len(chosen) < 2:
            reasons[f"{name}: fewer than two {'selected ' if pads else ''}pads on this net, nothing compared"] = list(sources)
        for side in sources:
            for pad in chosen:
                if pad not in on[side]:
                    reasons.setdefault(f"{name}: pad {pad} was not found on this net", []).append(side)
        jobs.extend((name, a, b) for i, a in enumerate(chosen) for b in chosen[i + 1:])
    if pads is not None and (unknown := sorted(set(pads) - found)):
        return cw._error(f"pads not found on the nets {names} of either board: {unknown}")
    if len(jobs) > cw.MAX_PAIRS:
        return cw._error(f"{len(jobs)} pad pairs, over the cap of {cw.MAX_PAIRS}: name the pads to compare in pads")

    for side, read in reads.items():
        for name in names:
            if name not in unnamed:
                for text in dict.fromkeys(read[name].reasons):
                    sides = reasons.setdefault(f"{name}: {text}", [])
                    if side not in sides:
                        sides.append(side)

    done({"meta": {"jobs": [list(j) for j in jobs], "unnamed": unnamed, "reasons": reasons}})

    parts: dict[int, dict] = {}
    around: dict[str, _Surroundings] = {}
    absent_base = {"status": "incomplete", "width_mm": None}
    for i, job in enumerate(jobs):
        pair_reasons: list[tuple[str, str]] = []
        measured_pair: dict[str, dict] = {}
        for side, read in reads.items():
            net_name, a, b = job
            if {a, b} <= set(read[net_name].terminals):
                measured, unsettled = cw.measure_pairs(read, [job], resolution_mm)
                measured_pair[side] = measured[0]
                for text in dict.fromkeys(unsettled):
                    sides = reasons.setdefault(text, [])
                    if side not in sides:
                        sides.append(side)
                    pair_reasons.append((text, side))
                for text in dict.fromkeys(read[net_name].reasons):
                    key = f"{net_name}: {text}"
                    sides = reasons.setdefault(key, [])
                    if side not in sides:
                        sides.append(side)
                    pair_reasons.append((key, side))
            else:
                measured_pair[side] = {"net": net_name, "pads": [a, b], **absent_base}
        old, new = measured_pair["before"], measured_pair["after"]
        row = _compared(old, new, tolerance_mm)
        if row["change"] in ("lost", "narrower", "joined", "wider"):
            around = around or {side: _Surroundings(root) for side, root in roots.items()}
            side, at = ("before", old) if row["change"] == "lost" else ("after", new)
            row = {**row, "place_of": side, "place": at["bottleneck"],
                   **_near(row, at["bottleneck"], at["width_mm"], around["after"], around["before"], detail)}
        elif row["change"] == "within_tolerance":
            found_at = [_at_end_pad(reads[side][job[0]], r) for side, r in (("before", old), ("after", new))]
            row["narrowest_at_end_pad"] = True if True in found_at else None if None in found_at else False
        unread = [f"{side}: {why}" for side, s in around.items() for why in s.unread]
        part = {"path": i, "row": row, "pair_reasons": pair_reasons, "unread": unread}
        parts[i] = part
        done(part)
    unread = [f"{side}: {why}" for side, s in around.items() for why in s.unread]
    return _report(jobs, parts, reasons, unnamed, unread, tolerance_mm, resolution_mm, detail)


def _worker_command() -> list[str]:
    """The one place the child process is named (tests replace it)."""
    return [sys.executable, "-P", "-X", "utf8", "-m", "boardproof._width_compare_worker"]


def _limited(
    request: dict,
    tmp: Path,
    limit: float | None,
    began: float,
    *,
    cancel: threading.Event | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """``calculate`` in a child process ended at ``limit`` seconds after ``began`` or on ``cancel``. Its scratch files lie in ``tmp``."""
    from boardproof import _cancellable_child

    parts_file, errors_file = tmp / "parts.jsonl", tmp / "errors.txt"
    source = str(Path(__file__).resolve().parents[1])  # the same code as here
    env = {**os.environ, **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(tmp)),
           "PYTHONPATH": os.pathsep.join(filter(None, [source, os.environ.get("PYTHONPATH")]))}
    payload = {
        **request,
        "before_pcb_path": str(Path(request["before_pcb_path"]).absolute()),
        "after_pcb_path": str(Path(request["after_pcb_path"]).absolute()),
    }
    (tmp / "request.json").write_text(json.dumps(payload), encoding="utf-8")
    if progress is not None:
        progress(f"compare_copper_width: starting {len(request['nets'])} net(s)")
    late = False
    cancelled = False
    timeout = None if limit is None else max(0.0, limit - (time.monotonic() - began))
    with errors_file.open("wb") as errors, subprocess.Popen(
            [*_worker_command(), str(tmp)], stdin=subprocess.PIPE, stdout=errors, stderr=errors, env=env, start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0) as child:
        late, cancelled = _cancellable_child.wait_child(
            child,
            timeout=timeout,
            cancel=cancel,
            on_poll=_cancellable_child.parts_progress(parts_file, "compare_copper_width", progress),
        )
    if cancelled:
        return cw._error("cancelled")
    parts: dict[int, dict] = {}
    jobs: list[tuple[str, str, str]] = []
    unnamed: list[str] = []
    reasons: dict[str, list[str]] = {}
    unread: list[str] = []
    for line in (parts_file.read_text(encoding="utf-8") if parts_file.is_file() else "").splitlines(keepends=True):
        if not line.endswith("\n"):
            break  # the child was ended while it wrote this one
        part = json.loads(line)
        if "report" in part:
            return part["report"]
        if "meta" in part:
            meta = part["meta"]
            jobs = [tuple(j) for j in meta["jobs"]]
            unnamed = list(meta["unnamed"])
            reasons = {k: list(v) for k, v in meta["reasons"].items()}
        elif "path" in part:
            parts[part["path"]] = part
            unread = part.get("unread", unread)  # all so far, so the last part has them
            for text, side in part.get("pair_reasons", []):
                sides = reasons.setdefault(text, [])
                if side not in sides:
                    sides.append(side)
    if late and limit is not None:
        missing = f"the time limit of {limit:g} s was reached first. Ask for fewer pads or nets, or allow a larger time_limit_s or resolution_mm"
    else:
        tail = errors_file.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1:]
        missing = f"the calculation ended early (exit code {child.returncode}{': ' + tail[0] if tail else ''})"
    return _report(jobs, parts, reasons, unnamed, unread, request["tolerance_mm"], request["resolution_mm"], request["detail"], missing)


def width_paths_problem(width_paths: Any) -> str | None:
    """Why the ``width_paths`` of a writing tool cannot be used, or None. Asked before anything is written."""
    if width_paths is None:
        return None
    if not isinstance(width_paths, dict):
        return "width_paths must be an object {nets, pads?}"
    problem = spec_check.unknown(width_paths, ("nets", "pads")) or cw.arguments_problem(
        width_paths.get("nets"), width_paths.get("pads"), cw.DEFAULT_RESOLUTION_MM, False)
    return f"width_paths: {problem}" if problem else None


def revision_widths(src: Path, token: str, revision: Path, width_paths: dict | None, fill: Any, *, max_bytes: int) -> dict:
    """``{"copper_width": ...}`` for a revision that is already written and verified, ``{}`` when no paths were given.

    Before is a scratch copy of ``src`` that ``fill`` refilled, so that a stale stored fill of the source does not count as
    a change. ``token`` is the proposal's: a source that is no longer the one it was made for is not compared. Whatever fails
    here is reported in ``copper_width`` and never as a failure of the write."""
    if width_paths is None:
        return {}
    try:
        with tempfile.TemporaryDirectory(prefix="boardproof-widths-") as scratch:
            before = checkpoint.copy_project(src, Path(scratch) / "before", max_bytes=max_bytes)
            want = checkpoint.token_design_hash(token)
            if want is None or checkpoint._design_hash(src) != want:
                raise ValueError("the source board changed during the call" if want else "the revision token is malformed")
            fill(before)
            found = compare_copper_width(before, revision, **width_paths)
    except Exception as exc:  # noqa: BLE001 - the revision is written; its widths are then not known
        found = cw._error(f"the widths were not compared: {exc}")
    return {"copper_width": found}
