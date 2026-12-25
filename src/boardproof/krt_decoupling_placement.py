"""Decoupling capacitors placed by KiCadRoutingTools' placer, behind the checkpoint (issue 27, part 2).

One call covers a collection: every capacitor the decoupling check of issue 26 (``decoupling_check``) flags as
too far from, or on the other side than, its IC supply pin; or the capacitors the caller names. The research note
``docs/research-krt-placement-crosscheck.md`` (part 1) fixed the form:

- run A's mode: only the target capacitors may move. On a throw-away copy every other footprint is locked
  (``placement_anchor.write_lock_state``), so ``place_simple`` seats it; a result that moves any of them anyway is
  refused (``placer_moved_seated``).
- the placer runs at arm's length (``kicad_placer_tools.run_place_simple``, a subprocess, one fixed seed recorded in
  the result with the KiCadRoutingTools version); only the raw ``(at x y angle)`` of the targets is read back
  (``placement_delta``). Its output board and the ``.kicad_pro`` it writes are never adopted.
- the poses are applied to a second throw-away copy through the write layer (``placement_anchor.write_poses``,
  which verifies its own reload) and graded there by the same decoupling check, before and after, per capacitor.
  The grade is reported, not trusted as a verdict: the research note found KRT's position for the rung-1 C3 fails
  the rung-1 rule's escape-axis clause, which this check does not measure.
- any parse gap refuses: the check cannot read the board, a named reference is unknown, a target is skipped by the
  check, a footprint has no or a shared reference, a target has no measurable shape, or a target is locked.
- confirm writes a NEW revision (``checkpoint.build_revision``: copy, write, reload and compare, then move into
  place); the source board, the rung-1 input among them, is never rewritten. The token carries the project's
  composite hash: any change since the proposal refuses with ``drift_detected``; a KiCad lock file of the project
  refuses with ``file_open_in_kicad``.

Test seams: ``_clock`` and the module-level ``_placer_problem`` / ``_run_placer``; no tool parameter names them.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any

from boardproof import checkpoint, decoupling_check, placement_anchor, raw_geometry, write_layer
from boardproof.routers import kicad_placer_tools

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "drift_detected: the project changed since the proposal; propose again"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_FLAGGED = ("too_far", "different_side", "incomplete")  # incomplete: not shown to be near, so never clean


def _placer_problem() -> str | None:
    return kicad_placer_tools.placer_problem()


def _run_placer(board: Path, run_dir: Path, refs: list[str], seed: int, timeout: int) -> dict:
    return kicad_placer_tools.run_place_simple(board, run_dir, refs, seed=seed, timeout=timeout)


SENTENCE = (
    "Moves only decoupling capacitors: by default every capacitor that check_decoupling_placement flags (supply pad "
    "too far from the nearest IC supply pin, or on the other board side), or the capacitors named. Every other "
    "footprint is locked on a throw-away copy and must not move. The poses come from KiCadRoutingTools place_simple, "
    "run as a subprocess with one fixed seed (recorded with the placer version; the same board and seed give the same "
    "poses); its output board and project file are never adopted. Graded by check_decoupling_placement before and "
    "after per capacitor (a measurement, not a verdict: it does not check escape paths of neighbouring pins, routes or "
    "datasheet rules). A capacitor whose supply pad ends nearest another IC than before is listed in ic_changed and "
    "in not_within_bound_after, never read as within bound. Refuses on any parse gap (an unreadable board, an unknown, missing, shared or unmeasurable "
    "reference, a capacitor the check skipped) and on a locked capacitor."
)


def _error(code: str, reason: str, **extra: Any) -> dict:
    return {"status": "error", "code": code, "reason": reason + "; nothing was proposed", **extra}


def _grade(pcb: Path, capacitors: list[str] | None, power_nets: list[str] | None, root: Any = None) -> dict:
    return decoupling_check.check_decoupling_placement(
        pcb, power_nets=power_nets, capacitors=capacitors, detail=True, limit=decoupling_check.MAX_LIMIT, board_root=root
    )


def _rows(grade: dict) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for row in grade["capacitors"]["items"]:
        out.setdefault(row["capacitor"], []).append(
            {"supply_pad": row["supply_pad"], "net": row["net"], "status": row["status"],
             "gap_mm": row["nearest"]["gap_mm"], "ic": row["nearest"]["ic"], "pin": row["nearest"]["pin"]})
    return out


def _references(root: Any) -> list[str]:
    return [raw_geometry.reference_of(n) or "" for n in root.children if not n.is_atom and n.name == "footprint"]


def propose_decoupling_placement(
    pcb_path: str | Path,
    capacitors: list[str] | None = None,
    power_nets: list[str] | None = None,
    seed: int = 0,
    timeout_seconds: int = 300,
    output_dir: str | Path | None = None,
) -> dict:
    """Dry run: run the placer on a throw-away copy and grade its poses. Writes nothing to the board."""
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < 2**31:
        return _error("invalid_argument", f"seed must be an integer from 0 to 2147483647, got {seed!r}")
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or not 10 <= timeout_seconds <= 1800:
        return _error("invalid_argument", f"timeout_seconds must be an integer from 10 to 1800, got {timeout_seconds!r}")
    for name, value in (("capacitors", capacitors), ("power_nets", power_nets)):
        if value is not None and (not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value)):
            return _error("invalid_argument", f"{name} must be a non-empty list of names")
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else resolved.parent.parent / f"{resolved.parent.name}_krt_decoupling"
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the placement"):
        return _error("invalid_argument", problem)

    root = raw_geometry.tree_or_none(src)  # one tree of the unchanged board for the checks before the placer, only read
    before = _grade(src, capacitors, power_nets, root)
    if "summary" not in before:
        return _error("parse_gap", f"the decoupling check could not read the board: {before.get('reason')}")
    try:
        root = write_layer.load(src) if root is None else root
        refs = _references(root)
        not_measured: list[str] = []
        parts = {p.reference: p for p in placement_anchor.read_parts(root, unmeasured=not_measured)}
        del root
    except Exception as exc:  # noqa: BLE001
        return _error("parse_gap", f"could not read the footprints: {exc}")
    if "" in refs or len(set(refs)) != len(refs):
        return _error("parse_gap", "a footprint has no reference or shares its reference with another")
    if unknown := before["classification"]["unknown_references"]:
        return _error("parse_gap", f"unknown capacitor reference(s) {unknown}")
    rows = _rows(before)
    if capacitors is not None:
        targets = sorted(set(capacitors))
    else:
        targets = sorted(r for r, rs in rows.items() if any(x["status"] in _FLAGGED for x in rs))
    skipped = [s for s in before["skipped"] if s.get("reference") in targets or s.get("reason") in ("empty_reference", "pad_copper_not_measured")]
    if skipped:
        return _error("parse_gap", "the decoupling check skipped a target capacitor", skipped=skipped)
    if undecided := [r for r in targets if any(x["status"] == "incomplete" for x in rows.get(r, []))]:
        return _error("parse_gap", f"the decoupling check could not decide {undecided}: the copper or outline of a pad is not known")
    if missing := [r for r in targets if r not in rows]:
        return _error("parse_gap", f"{missing} have no supply pad the decoupling check could judge")
    if bad := [r for r in targets if r in not_measured or r not in parts]:
        return _error("parse_gap", f"{bad} have no courtyard and no pad to measure")
    grading_before = {r: rows[r] for r in targets}
    if not targets:
        return {"status": "nothing_to_do", "revision_token": None, "seed": seed,
                "reason": "check_decoupling_placement flags no capacitor", "grading_before": grading_before}
    if locked := [r for r in targets if parts[r].locked]:
        return _error("locked_footprint", f"{locked} are locked")
    if (problem := _placer_problem()) is not None:
        return _error("placer_unavailable", problem)

    seat = {r: True for r, p in parts.items() if r not in targets and not p.locked}
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp = Path(tmp_dir)
        try:
            trial = checkpoint.copy_project(src, tmp / "in", skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
            if seat:
                placement_anchor.write_lock_state(trial, seat)
            run = _run_placer(trial, tmp / "run", refs, seed, timeout_seconds)
            delta = kicad_placer_tools.placement_delta(trial, run["output_pcb"])
        except Exception as exc:  # noqa: BLE001
            return _error("placer_failed", f"place_simple failed: {exc}", seed=seed)
        placer = {"script": "place_simple", "seed": seed, "router_version": run.get("router_version"),
                  "elapsed_s": run.get("elapsed_s")}
        if moved_seated := sorted(r for r in delta if r not in targets):
            return _error("placer_moved_seated", f"the placer moved footprint(s) {moved_seated} it was told to hold",
                          seed=seed, placer=placer)
        if not delta:
            return {"status": "nothing_to_do", "revision_token": None, "seed": seed, "placer": placer,
                    "reason": "the placer left every target capacitor where it is", "grading_before": grading_before}
        try:
            graded = checkpoint.copy_project(src, tmp / "graded", skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
            placement_anchor.write_poses(graded, delta)
            root_after = write_layer.load(graded)
            after = _grade(graded, capacitors, power_nets, root_after)
            outline, outline_problem = placement_anchor.outline_rect(root_after)
            after_parts = placement_anchor.read_parts(root_after, unmeasured=[])
        except Exception as exc:  # noqa: BLE001
            return _error("placer_result_unreadable", f"the placer's poses could not be applied to a copy: {exc}",
                          seed=seed, placer=placer)
    if "summary" not in after:
        return _error("parse_gap", f"the decoupling check could not read the placed copy: {after.get('reason')}", seed=seed)
    boxes = {p.reference: p.box for p in after_parts if p.reference in delta}
    problems = [f"{placement_anchor.pair_text(c)} overlap" for c in placement_anchor.collisions(boxes, after_parts, src)]
    if outline is not None and outline_problem is None:
        problems += [f"{r} lies outside the outline" for r, b in boxes.items() if not placement_anchor.inside(b, outline.box)]
    if problems:
        return _error("placer_result_illegal", "; ".join(problems[:8]), problems=problems, seed=seed, placer=placer)
    grading_after = {r: rs for r, rs in _rows(after).items() if r in targets}
    # a supply pad whose nearest IC changed now sits next to an IC it did not serve: never read as clean
    ic_changed = sorted(r for r in targets if {(x["supply_pad"], x["ic"]) for x in grading_after.get(r, [])}
                        != {(x["supply_pad"], x["ic"]) for x in grading_before[r]})
    worse = sorted(set(ic_changed) | {r for r in targets
                                      if any(x["status"] != "ok" for x in grading_after.get(r, [{"status": "missing"}]))})
    poses = {r: [round(v, 6) for v in pose] for r, pose in delta.items()}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "poses": poses})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed",
        "revision_token": token,
        "seed": seed,
        "placer": placer,
        "targets": targets,
        "moved": {r: {"from": [round(parts[r].at[0], 6), round(parts[r].at[1], 6), parts[r].angle], "to": poses[r]}
                  for r in poses},
        "grading_before": grading_before,
        "grading_after": grading_after,
        "not_within_bound_after": worse,
        "ic_changed": ic_changed,
        "output_pcb": str(out_dir / src.name),
        "not_checked": decoupling_check.NOT_CHECKED,
        "note": ("Poses are page (at x y angle) of the board file. A candidate to review, not a verdict: call "
                 "confirm_decoupling_placement to write a new revision; the source board stays untouched. Only a "
                 "verify_board PASS is a verdict on a board."),
    }


def _write(src: Path, entry: dict, tmp: Path) -> Path:
    pcb = checkpoint.copy_project(src, tmp, outputs=(Path(entry["out_dir"]).name,), skip_suffixes=(".kicad_net",),
                                  max_bytes=_MAX_COPY_BYTES)
    try:
        placement_anchor.write_poses(pcb, {r: tuple(p) for r, p in entry["poses"].items()})
    except placement_anchor.NotVerified as exc:  # the write layer's own reload check fired
        raise checkpoint.Failed("error", f"the written copy is not the intended change: {exc}", ok=False,
                                code=checkpoint.WRITE_NOT_VERIFIED) from exc
    return pcb


def _verify(src: Path, poses: dict[str, list[float]]):
    def verify(tmp: Path, pcb: Path) -> dict:
        try:
            old, _ = kicad_placer_tools._raw_poses(src)
            new, _ = kicad_placer_tools._raw_poses(pcb)
        except Exception as exc:  # noqa: BLE001
            raise checkpoint.NotVerified(f"the revision does not parse: {exc}",
                                         [checkpoint.mismatch(pcb.name, "board", "a board that parses", str(exc))]) from exc
        bad = []
        for ref in sorted(set(old) | set(new)):
            want = tuple(poses[ref]) if ref in poses else old.get(ref)
            got = new.get(ref)
            if want is None or got is None or abs(got[0] - want[0]) > 1e-6 or abs(got[1] - want[1]) > 1e-6 \
                    or min((got[2] - want[2]) % 360.0, (want[2] - got[2]) % 360.0) > 1e-6:
                bad.append(checkpoint.mismatch(pcb.name, f"{ref} (at x y angle)", want and list(want), got and list(got)))
        if bad:
            raise checkpoint.NotVerified(f"{len(bad)} footprint pose(s) differ from the proposal after the reload", bad)
        return {"verified": "reloaded from disk: only the target capacitors' (at x y angle) changed, each to its proposed pose"}
    return verify


def confirm_decoupling_placement(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal onto a new board revision, reload it and verify before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        if refused["reason"] == _DRIFT:
            refused["code"] = "drift_detected"
        return refused
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the placement"):
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=lambda tmp: _write(src, entry, tmp),
        verify=_verify(src, entry["poses"]),
        success="placed",
        before_verified="the placement failed before a revision was verified",
        note=_KEPT,
    )
    if built["status"] == "placed":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["applied"] = sorted(entry["poses"])
        built["note"] = ("Run check_decoupling_placement and pcb_check_placement on output_pcb. This is not a routing or "
                         "done claim: only verify_board produces one.")
    return built
