"""The further warnings of ``verify_board``: Boardproof's other board checks, KiCad's checks that are off by default, and
what did not run (issue 781). ``own_warnings`` holds the section and its first kinds.

Only the call of the tool ``verify_board`` makes them, and never as an input of the verdict. A worker process runs beside
the gate on a scratch copy of the project and hands over one row per kind; after the verdict the call waits a limited time,
then ends the worker, and every kind without a row is said as cut off. A part that was not read is never a count of zero.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from boardproof import own_warnings, rule_files, write_layer
from boardproof.own_warnings import Kind

# After the verdict the worker may go on for a share of the time the gate took, between these two (issue 781). No call waits
# for tidiness alone: it is ended as soon as everything before it is there.
LIMIT_FLOOR_S = 10.0
LIMIT_CAP_S = 60.0
LIMIT_SHARE = 0.5
_REASON = 300  # characters of one reason


class NothingJudged(Exception):
    """The check judged no item. That is never said as an absence or as "nothing found": the row is ``partly_read``.
    ``unread``: something was skipped or could not be read, so it is more than "no such part was recognised"."""

    def __init__(self, gap: str | None, *, unread: bool = False) -> None:
        super().__init__(gap or "no such part was recognised")
        self.unread = unread


def _refused(result: dict) -> None:
    if result.get("status") == "error":
        raise ValueError(str(result.get("reason")))


def _gap(*parts: Any) -> str | None:
    said = [str(p) for p in parts if p]
    return "; ".join(said) or None


def _not_whole(result: dict) -> str | None:
    summary = result.get("summary") or {}
    if summary.get("coverage_complete") is True:
        return None
    return f"not all was judged: {', '.join(map(str, summary.get('coverage_gaps') or ['coverage not complete']))}"


def _short_list(result: dict, name: str) -> str | None:
    return f"only a part of the {name} was listed" if result.get(f"{name}_truncated") else None


def _xy(at: Any) -> str:
    return f"({at[0]:g}, {at[1]:g})"


# the one finding for which solder can run into the hole: only it goes into the owner's sentence
_DRAINS = "open_hole_under_paste"


def _vias_in_pads(pcb: Path) -> tuple[list[dict], list, str | None]:
    from boardproof import pad_vias

    r = pad_vias.check_vias_in_pads(pcb, detail=True)
    _refused(r)
    if "findings" not in r:
        raise ValueError(str(r.get("reason") or "no findings list"))
    found = sorted((f for f in r["findings"] if "accepted_reason" not in f),
                   key=lambda f: f["kind"] != _DRAINS)
    gaps = r["summary"]["coverage_gaps"]
    if "nothing_checked" in gaps:
        raise NothingJudged(_not_whole(r), unread=gaps != ["nothing_checked"] or bool(r.get("unmeasured")))
    places = [{"where": f"pad {f['pad']} ({f['side']}): {f['kind']}"
                        + (", not stated as filled" if f["kind"] == _DRAINS else ""), "drains_solder": f["kind"] == _DRAINS}
              for f in found]
    return places, [], _gap(_not_whole(r), _short_list(r, "findings"))


def _ground_paths(pcb: Path) -> tuple[list[dict], list, str | None]:
    from boardproof import copper_path_check

    r = copper_path_check.check_ground_copper_paths(pcb, detail=True)
    _refused(r)
    rows = [row for key in ("ics", "capacitors") for row in r[key]["items"]]
    places, unproven = [], []
    for row in rows:
        pair = row.get("worst") or row.get("nearest") or {}
        if row["status"] in ("long_path", "no_copper_path"):
            path = "no copper path" if pair.get("path_mm") is None else f"copper path {pair['path_mm']:g} mm"
            # a capacitor's row names its IC too, but its path runs from its own pad to the IC's (issue 851)
            pads = (f"{row['capacitor']} pad {pair.get('pad_a')} to {row['ic']} pad {pair.get('pad_b')}" if "capacitor" in row
                    else f"{row['ic']} ground pads {pair.get('pad_a')}-{pair.get('pad_b')}")
            places.append({"where": f"{pads} on {row['net']}: {path}, "
                                    f"straight {pair.get('straight_mm')} mm"})
        elif row["status"] != "ok":
            ref = f"{row['capacitor']} (to {row['ic']})" if "capacitor" in row else row["ic"]
            unproven.append({"where": f"{ref} on {row['net']}: {'; '.join(map(str, row.get('reasons') or []))}"})
    gap = _not_whole(r)
    if not rows:
        raise NothingJudged(gap, unread=bool(r.get("skipped")))
    return places, unproven, gap


def _cut_off(pcb: Path) -> tuple[list[dict], list, str | None]:
    from boardproof import zone_islands

    r = zone_islands.find_cut_off_zone_areas(pcb)
    _refused(r)
    # an area with a via point that only lies too close to another one has room; counted apart from those with none
    places = [{"where": f"{a['net']} on {a['layer']} at {_xy(a['centre'])}, {a['area_mm2']:g} mm2",
               "via_room": a["proposed_via"] is not None or a.get("reason") == zone_islands.CROWDED} for a in r["areas"]]
    if r["status"] == "nothing_checked":
        raise NothingJudged(_not_whole(r), unread=r["summary"]["coverage_gaps"] != ["nothing_checked"])
    return places, [], _not_whole(r)


def _default_class(pcb: Path) -> tuple[list[dict], list, str | None]:
    from boardproof import default_class_nets

    r = default_class_nets.find_default_class_power_nets(pcb, detail=True)
    _refused(r)
    if "findings" not in r:
        raise ValueError("; ".join(map(str, r.get("incomplete_reasons") or ["no findings list"])))
    places = [{"where": f"net {f['net']} ({f['kind']}), {f['tracks']} track(s)"} for f in r["findings"]]
    gap = None
    if r["status"] == "incomplete" or r["summary"].get("coverage_complete") is not True:
        gap = _gap(*(r.get("incomplete_reasons") or []), *(r.get("unmeasured") or [])) or "coverage not complete"
    return places, [], gap


def _testpoints(pcb: Path) -> tuple[list[dict], list, str | None]:
    from boardproof import testpoint_distance

    r = testpoint_distance.check_testpoint_distances(pcb, detail=True)
    _refused(r)
    places, unproven = [], []
    for row in r["rows"]:
        near = row.get("nearest_pad") or {}
        said = f", {near['distance_mm']:g} mm to {near.get('part')} pad {near.get('pad')}" if near.get("distance_mm") is not None else ""
        place = {"where": f"{row['testpoint']} pad {row['pad']}{said}"}
        if row["result"] == "finding":
            places.append(place)
        elif row["result"] != "clear":
            unproven.append(place)
    gap = _gap(*(r.get("incomplete_reasons") or []), _short_list(r, "rows"))
    if r["status"] == "nothing_checked":
        raise NothingJudged(gap, unread=bool(gap or r.get("unread_count") or r.get("refused")))
    return places, unproven, gap


def _decoupling(pcb: Path) -> tuple[list[dict], list, str | None]:
    from boardproof import decoupling_check

    every: dict = {}
    r = decoupling_check.check_decoupling_placement(pcb, every=every)
    _refused(r)
    places, unproven = [], []
    for row in every["capacitors"]["items"]:
        near = row.get("nearest") or {}
        said = f", {near['gap_mm']:g} mm to {near.get('ic')}.{near.get('pin')}" if near.get("gap_mm") is not None else ""
        place = {"where": f"{row['capacitor']} pad {row['supply_pad']} on {row['net']}: {row['status']}{said}"}
        if row["status"] in ("too_far", "different_side"):
            places.append(place)
        elif row["status"] != "ok":
            unproven.append(place)
    bulk = [{"where": f"{s['reference']} pad {s['supply_pad']} on {s['net']}: not judged, bulk capacitor of another part "
                           f"({s['value']}, {s['gap_mm']:g} mm from {s['ic']}, {s['nearer_gap_mm']:g} mm from {s['nearer']})"}
                 for s in r.get("skipped") or [] if s["reason"] == decoupling_check.BULK]
    unproven += bulk
    rows = every["capacitors"]
    gap = _gap(_not_whole(r), f"only {len(rows['items'])} of {rows['total']} rows were judged"
               if len(rows["items"]) < rows["total"] else None)
    summary = r["summary"]
    if not summary["checked"]:
        raise NothingJudged("; ".join(filter(None, [gap, *(b["where"] for b in bulk)])) or None, unread=bool(summary.get("skipped")))
    return places, unproven, gap


def _passives(pcb: Path) -> tuple[list[dict], list, str | None]:
    from boardproof import passive_distance

    r = passive_distance.check_passive_distance(pcb, detail=True)
    _refused(r)
    places = [{"where": f"{p['reference']} {p['distance_mm']:g} mm from {p['pin']} on {p['net']}"}
              for p in r["passives"] if p["over_threshold"]]
    gap = _gap(_not_whole(r), _short_list(r, "passives"))
    if not r["summary"]["passives_found"]:
        raise NothingJudged(gap, unread=bool(r["summary"].get("not_measured")))
    return places, [], gap


# A consequence (a sentence in tell_the_owner) only where a finding is not usual: a kind with findings on more than half of
# the KiCad demo boards where it had something to check is a warning only (15 boards up to 6 MB, 2026-12-29); vias in pads
# keep their sentence whatever the count.
FURTHER: tuple[Kind, ...] = (
    Kind("via_in_pad", "check_vias_in_pads", _vias_in_pads,
         "solder can run into a hole under the paste that is not stated as filled or capped, and the joint fails"),
    Kind("ground_copper_path", "check_ground_copper_paths", _ground_paths, None),
    Kind("cut_off_zone_area", "find_cut_off_zone_areas", _cut_off, None),
    Kind("default_class_power_net", "find_default_class_power_nets", _default_class, None),
    Kind("testpoint_distance", "check_testpoint_distances", _testpoints,
         "a slipping probe can short the test point to another net"),
    Kind("decoupling_distance", "check_decoupling_placement", _decoupling, None),
    Kind("passive_distance", "check_passive_distance", _passives, None),
)

# --- KiCad's checks that are off by default ----------------------------------

KICAD_OFF = "verify_board(detail=true)"  # no other tool runs a check the project has off
IGNORED_CHECKS: dict[str, str | None] = {  # check: consequence for the owner (None: only a warning)
    "track_not_centered_on_via": None,
    "missing_courtyard": None,
    "footprint_type_mismatch": None,
    "footprint_filters_mismatch": None,
    "tuning_profile_track_geometries": "a controlled-impedance track may not have the impedance of its profile",
}
_FILTERS = "footprint_filters_mismatch"
_TUNING = "tuning_profile_track_geometries"
# KiCad reports what a tuning profile asks under these types, not under the check's own name (measured with 10.0.9: a
# profile's width as a track_width finding that names the board setup)
_TUNING_TYPES = frozenset({_TUNING, "track_width", "diff_pair_gap_out_of_range", "diff_pair_uncoupled_length_too_long"})


def _ignored_rows(pcb: Path, emit: Callable[[dict], None]) -> None:
    """One DRC on a scratch copy in which the checks the project leaves off are warnings."""
    from boardproof import kicad_cli, verify_board as gate
    from boardproof.drc_limits import truncated_codes

    def row(check: str, **said: Any) -> None:
        emit({"kind": check, "tool": KICAD_OFF, **said})

    left = list(IGNORED_CHECKS)
    try:
        if why := rule_files.problem(pcb, every_value=True):
            raise ValueError(f"{rule_files.CODE}: {why}")
        project = pcb.with_suffix(".kicad_pro")
        data = json.loads(project.read_text(encoding="utf-8"))
        severities = data.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rule_severities", {})
        for check in list(left):
            if severities.get(check, "ignore") != "ignore":
                row(check, status="in_kicad_lists", reason="the project has this check on: see warnings and violations")
                left.remove(check)
        schematic = pcb.with_suffix(".kicad_sch")
        if _FILTERS in left and not schematic.is_file():
            row(_FILTERS, status="not_read", reason="no schematic beside the board")
            left.remove(_FILTERS)
        classes = (data.get("net_settings") or {}).get("classes") or []
        named = {c.get("tuning_profile") for c in classes} - {None, ""}
        defined = {p.get("profile_name") for p in (data.get("tuning_profiles") or {}).get("tuning_profiles_impedance_geometric") or []}
        if _TUNING in left and not named & defined:
            why = "a net class names a tuning profile that the project does not define" if named else "no net class names a tuning profile"
            emit(_nothing_judged(_TUNING, KICAD_OFF, why, unread=bool(named)))
            left.remove(_TUNING)
        undefined = sorted(named - defined) if _TUNING in left else []
        if not left:
            return
        # kicad-cli reports no parity finding, with exit code 0, for a schematic it cannot read: proven as the gate proves it
        doubts: list[str] = []
        if _FILTERS in left:
            with tempfile.TemporaryDirectory() as tmp:
                sheet = gate._copy_project(pcb, Path(tmp)).with_suffix(".kicad_sch")  # noqa: SLF001 - its load check rewrites sheets
                doubts = gate._parity_doubts(sheet)  # noqa: SLF001

        def run(raised: list[str], parity: bool) -> dict:
            severities.update({c: "warning" if c in raised else "ignore" for c in left})
            write_layer.save_project(data, project)
            report = kicad_cli.run_drc(pcb, schematic_parity=parity)
            if not all(isinstance(report.get(k), list) for k in ("violations", "ignored_checks")):
                raise ValueError("the DRC report has no list of violations or of ignored checks")
            if not str(report.get("kicad_version", "")).startswith("10."):
                raise ValueError(f"not measured on KiCad {report.get('kicad_version')}")
            if still := set(raised) & {str(e.get("key")) for e in report["ignored_checks"]}:
                raise ValueError(f"KiCad still ignored {', '.join(sorted(still))}")
            return report

        report = run([c for c in left if c != _TUNING], _FILTERS in left)
        findings = {c: [v for v in [*report["violations"], *(report.get("schematic_parity") or [])] if v.get("type") == c]
                    for c in left if c != _TUNING}
        cut = set(truncated_codes(report))
        if _TUNING in left:  # raising it changes what the width checks ask: what only that run shows is the profile's
            tuned = run(left, False)
            before = Counter(map(_identity, report["violations"]))
            findings[_TUNING] = []
            for v in tuned["violations"]:
                if v.get("type") in _TUNING_TYPES:
                    if before[_identity(v)]:
                        before[_identity(v)] -= 1
                    else:
                        findings[_TUNING].append(v)
            if _TUNING_TYPES & set(truncated_codes(tuned)):
                cut.add(_TUNING)
    except Exception as exc:  # noqa: BLE001 - said per check, never as none
        for check in left:
            row(check, status="not_read", reason=f"{type(exc).__name__}: {exc}"[:_REASON])
        return
    for check in left:
        if check == _FILTERS and not isinstance(report.get("schematic_parity"), list):
            row(check, status="not_read", reason="the DRC report has no schematic comparison")
            continue
        places = [{"where": _finding_place(v)} for v in findings[check] if v.get("severity") != "exclusion"]
        gap = _gap("KiCad stopped at its limit, so there are more" if check in cut else None,
                   f"not defined in the project: the tuning profile(s) {', '.join(undefined)}" if check == _TUNING and undefined else None,
                   f"the schematic comparison is not proven: {'; '.join(doubts)}" if check == _FILTERS and doubts else None)
        _emit_found(emit, check, KICAD_OFF, places, [], gap)


def _identity(finding: dict) -> str:
    return json.dumps([finding.get("type"), finding.get("description"), finding.get("items")], sort_keys=True)


def _finding_place(finding: dict) -> str:
    parts = []
    for item in finding.get("items") or []:
        pos = item.get("pos") or {}
        parts.append(f"{item.get('description', '?')}" + (f" at ({pos['x']:g}, {pos['y']:g})" if "x" in pos and "y" in pos else ""))
    return " / ".join(parts) or str(finding.get("description", "?"))


def _emit_found(emit: Callable[[dict], None], kind: str, tool: str, places: list, unproven: list, gap: str | None) -> None:
    rooms = [p["via_room"] for p in places if "via_room" in p]
    apart = {"with_via_room": sum(rooms), "without_via_room": len(rooms) - sum(rooms)} if rooms else {}
    if not unproven and not gap:
        emit({"kind": kind, "status": "read", "count": len(places), **apart, "places": places, "tool": tool})
        return
    reason = _gap(gap, f"{len(unproven)} item(s) could not be judged (unproven)" if unproven else None)
    emit({"kind": kind, "status": "partly_read", **({"count": len(places), **apart, "places": places} if places else {}),
          **({"unproven": unproven} if unproven else {}), "reason": str(reason)[:_REASON], "tool": tool})


def _nothing_judged(kind: str, tool: str, why: str, *, unread: bool = False) -> dict:
    return {"kind": kind, "status": "partly_read", "reason": f"nothing was judged: {why}"[:_REASON], "tool": tool,
            **({} if unread else {"nothing_recognised": True})}


def _kind_row(kind: Kind, pcb: Path, emit: Callable[[dict], None]) -> None:
    try:
        places, unproven, gap = kind.reader(pcb)
    except NothingJudged as exc:
        emit(_nothing_judged(kind.name, kind.tool, str(exc), unread=exc.unread))
    except Exception as exc:  # noqa: BLE001 - said as not read, never as none
        emit({"kind": kind.name, "status": "not_read", "reason": f"{type(exc).__name__}: {exc}"[:_REASON], "tool": kind.tool})
    else:
        _emit_found(emit, kind.name, kind.tool, places, unproven, gap)


# --- tidiness ----------------------------------------------------------------

TIDINESS = "tidiness"
TIDINESS_TOOL = "report_board_tidiness"
# The sub-checks run here, under 6 s each on the video demo (5.8 MB); the others took 9 to 62 s there and never start here.
TIDY_HERE = ("mini_diagonals", "part_rows", "part_pairs", "width_changes", "via_lines", "detours")
TIDY_NOT_HERE = ("free_ends", "bundle_spacing", "stubs", "jogs")
# the finders that a sub-check run here is: they are named as not run only when it did not run
TIDY_TOOLS = {"detours": "find_track_detours", "width_changes": "find_track_width_changes", "via_lines": "find_alignment_offsets"}


def _tidy_part(check: str, pcb: Path) -> dict:
    from boardproof import board_tidiness

    try:
        r = board_tidiness.report_board_tidiness(pcb, checks=[check])
        _refused(r)
        if check in r["checks"]:
            done = r["checks"][check]
            # a count only from a check that says it found something or nothing; every other word judged nothing
            if done["status"] not in ("findings", "none_found"):
                return {"tidy": check, "gap": f"nothing was judged ({done['status']})"}
            gap = "in part" if check in [m["check"] for m in r["not_measured"]] else None
            return {"tidy": check, "count": done["count"], "gap": gap}
        return {"tidy": check, "gap": "not measured"}
    except Exception as exc:  # noqa: BLE001 - said, never as none
        return {"tidy": check, "gap": f"{type(exc).__name__}: {exc}"[:_REASON]}


def _tidiness_row(parts: list[dict], cut: str | None) -> dict:
    """The one line of tidiness from the parts that came back; ``cut``: why the others did not."""
    done = {p["tidy"]: p for p in parts}
    counts = {c: p["count"] for c, p in done.items() if "count" in p and (p["count"] or not p["gap"])}
    partly = [c for c, p in done.items() if p["gap"]]
    missing = [c for c in TIDY_HERE if c not in done]
    if not done:
        return {"kind": TIDINESS, "status": "not_read", "reason": cut or "no part ran", "tool": TIDINESS_TOOL}
    reason = _gap(f"not or only partly measured: {', '.join(partly)}" if partly else None,
                  f"{cut}: {', '.join(missing)}" if missing else None)
    return {"kind": TIDINESS, "status": "partly_read" if reason else "read", "counts": counts,
            **({"reason": reason[:_REASON]} if reason else {}), "tool": TIDINESS_TOOL}


# --- the worker --------------------------------------------------------------


def work(pcb_path: Path, out: Path, tidiness: bool) -> None:
    """The child: rows into ``out``, one line each, as they come."""
    from boardproof import verify_board as gate

    with out.open("w", encoding="utf-8", newline="\n") as lines, tempfile.TemporaryDirectory() as tmp:
        def emit(row: dict) -> None:
            lines.write(json.dumps(row).replace(json.dumps(tmp)[1:-1], "<copy>") + "\n")
            lines.flush()

        pcb = gate._copy_project(pcb_path, Path(tmp) / "checked")  # noqa: SLF001 - the user's files are never opened to write
        for kind in FURTHER:
            _kind_row(kind, pcb, emit)
        # on a copy of its own: it changes the project's severities
        _ignored_rows(gate._copy_project(pcb_path, Path(tmp) / "raised"), emit)  # noqa: SLF001
        emit({"before_tidiness": "done"})
        if tidiness:
            for check in TIDY_HERE:
                emit(_tidy_part(check, pcb))


def limit_s(gate_s: float) -> float:
    """Seconds the worker may go on after the verdict, when the gate took ``gate_s``."""
    return min(LIMIT_CAP_S, max(LIMIT_FLOOR_S, LIMIT_SHARE * gate_s))


def _worker_command() -> list[str]:
    """The one place the child process is named (tests replace it)."""
    return [sys.executable, "-P", "-X", "utf8", "-m", "boardproof.own_checks"]


class Run:
    """The worker of one ``verify_board`` call: started before the gate, ``finish`` after its verdict. Ends with the block."""

    def __init__(self, pcb_path: str | Path, tidiness: bool = True) -> None:
        self.tidiness = tidiness
        self.child: subprocess.Popen | None = None
        self.failed: str | None = None
        self.cancelled = threading.Event()
        self.ended = False
        self.started = time.monotonic()
        self.tmp = tempfile.TemporaryDirectory(prefix="own_checks_", ignore_cleanup_errors=True)
        folder = Path(self.tmp.name)
        self.out, self.errors = folder / "rows.jsonl", folder / "errors.txt"
        try:
            if not Path(pcb_path).is_file():
                raise FileNotFoundError("the board file was not found")
            source = str(Path(__file__).resolve().parents[1])  # the same code as here
            env = {**os.environ, **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(folder)),
                   "PYTHONPATH": os.pathsep.join(filter(None, [source, os.environ.get("PYTHONPATH")]))}
            with self.errors.open("wb") as errors:
                self.child = subprocess.Popen(
                    [*_worker_command(), str(Path(pcb_path).absolute()), str(self.out), "1" if tidiness else "0"],
                    stdin=subprocess.PIPE, stdout=errors, stderr=errors, env=env, start_new_session=os.name != "nt",
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
        except Exception as exc:  # noqa: BLE001 - said in the section, never at the cost of the verdict
            self.failed = f"{type(exc).__name__}: {exc}"

    def __enter__(self) -> "Run":
        return self

    def __exit__(self, *_exc: object) -> None:
        self._end()
        self.tmp.cleanup()

    def cancel(self) -> None:
        """The call was cancelled: the worker ends now, with what it started. May be called from another thread."""
        self.cancelled.set()
        self._end()

    def _end(self) -> None:
        if self.child is None or self.ended:
            return
        self.ended = True
        from boardproof.routers.kicad_placer_tools import _kill_tree

        # also when it has ended by itself: what it started is in its group and can still run
        if self.child.poll() is None or os.name != "nt":
            _kill_tree(self.child)
            self.child.wait()
        if self.child.stdin is not None:
            self.child.stdin.close()

    def _lines(self) -> list[dict]:
        if not self.out.is_file():
            return []
        return [json.loads(line) for line in self.out.read_text(encoding="utf-8").split("\n")[:-1]]  # whole lines only

    def _collect(self) -> tuple[list[dict], str]:
        """The lines that came back, and why any other did not."""
        from boardproof import _cancellable_child

        if self.child is None:
            return [], f"failed: {self.failed}"
        limit = limit_s(time.monotonic() - self.started)
        stop = threading.Event()

        seen = -1

        def only_tidiness_left() -> None:
            nonlocal seen
            size = self.out.stat().st_size if self.out.is_file() else 0
            if self.cancelled.is_set() or size != seen and any("before_tidiness" in line for line in self._lines()):
                stop.set()
            seen = size

        late, stopped = _cancellable_child.wait_child(self.child, timeout=limit, cancel=stop, on_poll=only_tidiness_left)
        lines = self._lines()
        if self.cancelled.is_set():
            return lines, "failed: the call was cancelled"
        if late:
            return lines, f"cut off by time ({limit:.0f} s after the verdict)"
        if stopped:
            return lines, "cut off by time (no call waits for tidiness alone)"
        tail = self.errors.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1:]
        return lines, (f"failed: the process of the checks ended early (exit code {self.child.returncode}"
                       f"{': ' + tail[0][:200] if tail else ''})")

    def finish(self, section: dict[str, Any]) -> dict[str, Any]:
        """``section`` (``boardproof_warnings`` of the library result) with the further kinds and ``not_run``."""
        try:
            lines, why = self._collect()
        except Exception as exc:  # noqa: BLE001 - said, never at the cost of the verdict
            lines, why = [], f"failed: {type(exc).__name__}: {exc}"
        came = {line["kind"]: line for line in lines if "kind" in line}
        named = [(k.name, k.tool) for k in FURTHER] + [(c, KICAD_OFF) for c in IGNORED_CHECKS]
        rows = [came.get(name) or {"kind": name, "status": "not_read", "reason": why, "tool": tool} for name, tool in named]
        if self.tidiness:
            rows.append(_tidiness_row([line for line in lines if "tidy" in line], why))
        tidied = frozenset(line["tidy"] for line in lines if "count" in line and "tidy" in line)
        return combined(section, rows, tidiness=self.tidiness, tidied=tidied)


# --- what did not run --------------------------------------------------------

# Read-only tools for a board that are no kind here. The DRC tool is not among them: the gate itself runs DRC.
NOT_PART: tuple[str, ...] = (
    "check_bom_against_lcsc", "check_changed_copper", "check_fab_rules", "check_symbol_flag_parity", "check_symbol_pins_vs_pads",
    "compare_board_revisions", "compare_copper_width", "compare_drc_results", "compare_footprints_to_library",
    "copilot_get_board_state", "diagnose_placement_congestion", "find_copper_shorts",
    "find_floating_connections", "find_redundant_copper", "find_track_end_misses", "find_track_jogs",
    "find_zone_fill_pieces", "get_manufacturer_design_rules", "list_adopted_courtyard_errors", "list_board_courtyard_errors",
    "list_footprint_groups", "pcb_check_collisions", "pcb_check_manufacturability", "pcb_check_placement",
    "pcb_get_design_rules", "pcb_validate_proposed_placements", "query_board_window", "report_clearance_coverage",
    "report_copper_resistance", "report_copper_width", "report_critical_nets", "report_mask_opening_distances",
    "report_measured_clearances", "report_mirror_pairs", "report_sense_pairs", "report_track_bundles", "report_zone_corners",
    "score_part_rotations", "sch_run_erc",
)


def combined(section: dict[str, Any], rows: list[dict], *, tidiness: bool, tidied: frozenset[str] = frozenset()) -> dict[str, Any]:
    first, further, rows = section["kinds"], rows, [*section["kinds"], *rows]
    not_run: dict[str, Any] = {}
    cut = [r["kind"] for r in rows if str(r.get("reason", "")).startswith("cut off by time")]
    if cut:
        not_run["cut_off_by_time"] = cut
    failed = [r["kind"] for r in rows if r["status"] == "not_read" and r["kind"] not in cut]
    if failed:
        not_run["failed"] = failed
    if tidiness:
        not_run["not_started_here"] = {"tool": TIDINESS_TOOL, "sub_checks": list(TIDY_NOT_HERE)}
    else:
        not_run["switched_off"] = [TIDINESS]
    not_run["not_part_of_this_tool"] = sorted([*NOT_PART, *(tool for check, tool in TIDY_TOOLS.items() if check not in tidied)])
    states = {"read" if r["status"] in ("read", "in_kicad_lists") else r["status"] for r in rows}
    status = states.pop() if len(states) == 1 else "partly_read"
    count = sum(r.get("count", 0) for r in rows)
    # a further kind that found nothing is named, not listed as a row; rows with a finding come first
    empty = [r for r in further if r["status"] == "read" and r.get("count") == 0]
    on = [r["kind"] for r in further if r["status"] == "in_kicad_lists"]
    named = {r["kind"] for r in empty} | set(on)
    kinds = sorted((r for r in [*first, *further] if r["kind"] not in named), key=lambda r: not r.get("count"))
    return {"status": status, **({"count": count} if count or status == "read" else {}), "kinds": kinds,
            **({"without_finding": [r["kind"] for r in empty]} if empty else {}),
            **({"in_kicad_lists": on} if on else {}),
            "not_run": not_run, "note": section.get("note", own_warnings.NOTE)}


if __name__ == "__main__":
    # through the imported module, so that there is one NothingJudged
    from boardproof import _resistance_worker, own_checks

    # the parent's end of standard input ends this process and what it started, also when the parent dies
    threading.Thread(target=_resistance_worker._end_with_parent, args=(_resistance_worker._private_stdin(),),  # noqa: SLF001
                     daemon=True).start()
    own_checks.work(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3] == "1")
