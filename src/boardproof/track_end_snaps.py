"""Snap track ends that just miss their target onto it (propose/confirm; GitHub issue 486, port of the reference
routing scripts' snap step, owner decision 2026-12-16 in issue 486).

Finding is ``find_track_end_misses`` (its ``near_miss`` rows). Rows of one net and layer are joined into clusters;
each cluster snaps onto one target, in this order (the reference rule): a via centre of the net within
``max_miss_mm`` of a cluster point, else the centre of a pad whose copper on that layer covers a cluster end, else
the end of the longest piece in the cluster. Every figure is read from the raw ``(start)``, ``(end)`` and ``(at)``
tokens (hard rule 2).

Writing reuses ``track_edit``: each moved point becomes an end move with its exact point and the exact count of
segment ends there (``_plan_moves``: exact endpoint addressing and the hit-count check), applied and read back by
``track_edit._write`` / ``_verify``. A cluster is left out and listed in ``not_snapped`` (nothing of it is written)
when its target is ambiguous, a point lies farther than ``max_miss_mm`` from the target (a via at any cluster point is
always its target, so no via moves), an arc of the net ends at a moved point, an item there is locked,
a moved segment is or may be touched by a copper drawing or footprint zone (``copper_edge.DrawingContacts``), a segment would reach zero length, or a segment on the 45 degree
grid would leave it. A snap whose moved segments have a ``rule_dependent`` clearance row on a scratch copy is left
out the same way, and the rest is checked again (issue 725). ``short_pieces`` reports moved segments shorter than ``min_piece_mm`` afterwards.

Proof, at propose on a scratch copy and again in the confirm self-check on the written copy before it is moved into
place: ``check_changed_copper`` on the moved segments is complete with no violation and no ``rule_dependent`` row, and
a kicad-cli DRC on the stored zone fill (never a refill) shows no unconnected pair that opened (``net_groups``) and
no error-level finding that the source does not have (``drc_compare``, one by one). Otherwise nothing is written. Test seam ``drc`` is a keyword of
the Python functions only. Not a routing or done claim: only ``verify_board`` gives one.
"""

from __future__ import annotations

import math
import shutil
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from boardproof import checkpoint, copper_edge, drc_compare, net_groups, raw_geometry, write_layer
from boardproof import track_edit as te
from boardproof.net_groups import counts, open_links
from boardproof.changed_copper import check_changed_copper, required_words
from boardproof.dangling_copper import _drc
from boardproof.placement_anchor import is_locked
from boardproof.track_end_misses import DEFAULT_ANGLE_TOL_DEG, MAX_MAX_MISS_MM, find_track_end_misses
from boardproof.track_jogs import _valid_number

DEFAULT_MAX_MISS_MM = 0.012  # the reference snap radius
DEFAULT_MIN_PIECE_MM = 0.06  # the reference's short-piece report limit
MAX_MIN_PIECE_MM = 10.0

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_track_end_snaps"


def _off_grid(a: tuple, b: tuple) -> bool:
    angle = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])) % 180.0
    return abs(angle - round(angle / 45.0) * 45.0) > DEFAULT_ANGLE_TOL_DEG


def _clusters(rows: list[dict]) -> list[dict]:
    """Union of the near_miss rows per (net, layer): points, and the via/pad targets the rows name."""
    parent: dict[tuple, tuple] = {}

    def find(k: tuple) -> tuple:
        parent.setdefault(k, k)
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    pads: dict[tuple, set] = {}
    for row in rows:
        net, on = row["net"], row["layer"]
        p = (net, on, tuple(te._r(v) for v in row["from"]))
        find(p)
        if row["target"] == "track_end":
            parent[find(p)] = find((net, on, tuple(te._r(v) for v in row["to"])))
        elif row["target"].startswith("pad "):
            pads.setdefault(p, set()).add((row["target"], tuple(te._r(v) for v in row["to"])))
    groups: dict[tuple, dict] = {}
    for k in list(parent):
        g = groups.setdefault(find(k), {"net": k[0], "layer": k[1], "points": set(), "pads": set()})
        g["points"].add(k[2])
        g["pads"] |= pads.get(k, set())
    return sorted(groups.values(), key=lambda g: (g["net"], g["layer"], sorted(g["points"])))


def _plan_cluster(g: dict, nodes: list, table: dict, max_miss: float, contacts: Any) -> tuple[dict | None, str]:
    """(snap row with its end-move specs, "") or (None, reason it is not snapped)."""
    net, on, points = g["net"], g["layer"], sorted(g["points"])
    ours = [n for n in nodes if raw_geometry.net_name(n, table) == net]
    vias = sorted({te.xy(n, "at") for n in ours if n.name == "via" and any(math.dist(te.xy(n, "at"), p) <= max_miss for p in points)})
    segs = [n for n in ours if n.name == "segment" and te.layer(n) == on]
    if len(vias) > 1:
        return None, f"{len(vias)} via centres of the net lie near the cluster"
    if vias:
        target, what = vias[0], "via"
    elif len({at for _l, at in g["pads"]}) > 1:
        return None, f"{len(g['pads'])} pad centres lie near the cluster"
    elif g["pads"]:
        what, target = next(iter(g["pads"]))
    else:
        ends = [(math.dist(te.xy(n, "start"), te.xy(n, "end")), te.xy(n, t)) for n in segs for t in ("start", "end") if te.xy(n, t) in points]
        if not ends:
            return None, "no segment end of the cluster was found"
        target, what = max(ends, key=lambda e: (e[0], [-v for v in e[1]]))[1], "longest piece"
    far = [p for p in points if math.dist(p, target) > max_miss]
    if far:
        return None, f"point(s) {far} lie farther than max_miss_mm from the target {list(target)}"
    moved = [p for p in points if p != target]
    specs, rows = [], []
    for p in moved:
        if any(n.name == "arc" and te.layer(n) == on and p in (te.xy(n, "start"), te.xy(n, "end")) for n in ours):
            return None, f"an arc of the net ends at {list(p)}; arcs are not moved"
        hits = [(n, t) for n in segs for t in ("start", "end") if te.xy(n, t) == p]
        for n, t in hits:
            if is_locked(n):
                return None, f"segment {te.uuid(n)} is locked"
            if why := contacts.node(n):
                return None, f"segment {te.uuid(n)}: {why}"
            a, b = te.xy(n, "start"), te.xy(n, "end")
            new = [target if x == t else te.xy(n, x) for x in ("start", "end")]
            other = te.xy(n, "end" if t == "start" else "start")
            if other in points:
                return None, f"segment {te.uuid(n)} would reach zero length"
            if not _off_grid(a, b) and _off_grid(*new):
                return None, f"segment {te.uuid(n)} would leave the 45 degree grid"
            rows.append({"uuid": te.uuid(n), "end": t, "from": list(p), "to": list(target)})
        specs.append({"net": net, "layer": on, "from": list(p), "to": list(target), "expected": len(hits)})
    snap = {"net": net, "layer": on, "to": list(target), "target": what,
            "spread_mm": round(max(math.dist(p, target) for p in points), 6), "ends": rows}
    return {"snap": snap, "specs": specs}, ""


def _plan(src: Path, nets: Any, max_miss: float, min_piece: float) -> dict:
    root = raw_geometry.tree_or_none(src)  # one tree of the unchanged board for finding and planning, only read
    found = find_track_end_misses(src, nets, max_miss, detail=True, board_root=root)
    if found["status"] == "error":
        raise checkpoint.Failed("error", found["reason"])
    rows = [f for f in found["findings"] if f["kind"] == "near_miss"]
    if root is None:
        root = write_layer.load(src)
    nodes, table = te._copper(root)
    snapped, not_snapped, specs = [], [], []
    contacts = copper_edge.DrawingContacts(root)
    for g in _clusters(rows):
        planned, reason = _plan_cluster(g, nodes, table, max_miss, contacts)
        if planned is None:
            not_snapped.append({"net": g["net"], "layer": g["layer"], "points": [list(p) for p in sorted(g["points"])], "reason": reason})
        elif planned["specs"]:
            snapped.append(planned["snap"])
            specs.append(planned["specs"])
    return {"root": root, "nodes": nodes, "snapped": snapped, "specs": specs, "not_snapped": not_snapped,
            "min_piece": min_piece, "incomplete_reasons": found.get("incomplete_reasons", [])}


def _batch(found: dict, picked: list[int]) -> tuple[dict, list[dict]]:
    """The edit and the short pieces of the snaps ``picked``."""
    specs = [spec for i in picked for spec in found["specs"][i]]
    nodes = found["nodes"]
    plan = te._plan_moves(found["root"], specs) if specs else {"remove": [], "moves": [], "moved": []}
    targets = {(u, t): tuple(p) for u, t, p in plan["moves"]}
    by_uuid = {te.uuid(n): n for n in nodes}
    short = []
    for uid in sorted({u for u, _t in targets}):
        a, b = (targets.get((uid, t), te.xy(by_uuid[uid], t)) for t in ("start", "end"))
        if math.dist(a, b) < found["min_piece"]:
            short.append({"uuid": uid, "from": list(a), "to": list(b), "length_mm": round(math.dist(a, b), 6)})
    return plan, short


def _dependent_reason(uid: str, row: dict) -> str:
    other = row["other"]
    return (f"the clearance of segment {uid} to {other['kind']} {other['owner'] or ''} {other['net'] or '(no net)'} is rule_dependent: "
            f"{row['distance_mm']} mm, {required_words(row)}")


def _leave_dependent(src: Path, found: dict, work: Path) -> tuple[list[int], Path | None]:
    """The snaps whose moved segments have no ``rule_dependent`` row, checked on a scratch copy until none has; the
    others go to ``not_snapped``. A check that is not complete or has a violation takes nothing out: the proof refuses.
    Also gives the last written copy: while snaps are picked it holds exactly their plan, so the proof judges it without a second write."""
    picked = list(range(len(found["snapped"])))
    written = None
    while picked:
        plan, _short = _batch(found, picked)
        shutil.rmtree(work, ignore_errors=True)
        written = te._write(src, plan, work)["pcb"]
        copper = check_changed_copper(written, uuids=sorted(_moved(plan)))
        if copper.get("status") != "complete" or copper["summary"]["violations"]:
            break
        reasons: dict[int, str] = {}
        for row in copper["rule_dependent"]:
            uid = row["changed"]["uuid"]
            for i in picked:
                if any(end["uuid"] == uid for end in found["snapped"][i]["ends"]):
                    reasons.setdefault(i, _dependent_reason(uid, row))
        if not reasons:
            break
        for i, reason in reasons.items():
            snap = found["snapped"][i]
            points = sorted({tuple(end["from"]) for end in snap["ends"]} | {tuple(snap["to"])})
            found["not_snapped"].append({"net": snap["net"], "layer": snap["layer"], "points": [list(p) for p in points], "reason": reason})
        picked = [i for i in picked if i not in reasons]
    return picked, written


def _measure(pcb: Path, drc: Any, moved: set[str]) -> dict:
    """The joined copper of the nets with unconnected pairs and the error-level findings. A finding is known by its items' uuids, one on a
    moved segment also by its figures: they say how bad it is."""
    report = _drc(drc, pcb, False)  # the stored fill: a refill could hide what the stored copper does
    root = write_layer.load(pcb)
    return {"unconnected": open_links(report, pcb, root),
            "run": drc_compare.judged_run(report, pcb, root, by_uuid=True, moved=moved)}


def _shown(measured: dict) -> dict:
    return {"unconnected": counts(measured["unconnected"]), "errors": dict(Counter(v["type"] for v in measured["run"]["violations"]))}


def _moved(plan: dict) -> set[str]:
    return {u for u, _t, _p in plan["moves"]}


def _proof_problems(after_pcb: Path, plan: dict, before: dict, drc: Any) -> tuple[list[dict], dict]:
    """Mismatches of the written copy against the source's DRC figures, and the figures shown."""
    copper = check_changed_copper(after_pcb, uuids=sorted(_moved(plan)))
    after = _measure(after_pcb, drc, _moved(plan))
    name = after_pcb.name
    problems = []
    if copper.get("status") != "complete" or copper["summary"]["violations"] or copper["summary"]["rule_dependent"]:
        problems.append(checkpoint.mismatch(name, "check_changed_copper", "complete, no violation, no rule_dependent row",
                                            {k: copper.get(k) for k in ("status", "summary", "reason")}))
    problems += net_groups.mismatches(net_groups.opened(before["unconnected"], after["unconnected"]), name)
    problems += drc_compare.new_finding_mismatches(drc_compare.new_findings(before["run"], after["run"], name), name)
    shown = {"clearance": {k: copper.get(k) for k in ("status", "summary", "violations", "rule_dependent", "incomplete_reasons", "reason")},
             "drc_before": _shown(before), "drc_after": _shown(after),
             "note": "kicad-cli DRC counts on the stored zone fill before and after the snap; not a verdict on the board and not verify_board."}
    return problems, shown


@drc_compare.names_checks_off(links=True)
@checkpoint.reads_before_issue
def propose_track_end_snaps(pcb_path: str | Path, nets: list[str] | None = None, max_miss_mm: float = DEFAULT_MAX_MISS_MM,
                            min_piece_mm: float = DEFAULT_MIN_PIECE_MM, output_dir: str | Path | None = None, *, drc: Any = None) -> dict:
    """Dry run: the snaps of every near-miss cluster, proven on a scratch copy. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "error", "revision_token": None, "reason": f"file not found: {pcb_path}"}
    return {**_propose(src, nets, max_miss_mm, min_piece_mm, output_dir, drc), **te.frame(src)}


def _propose(src: Path, nets: Any, max_miss: Any, min_piece: Any, output_dir: Any, drc: Any) -> dict:
    if not _valid_number(max_miss, 0.0, MAX_MAX_MISS_MM, low_open=True):
        return {"status": "error", "revision_token": None, "reason": f"max_miss_mm must be a finite number above 0 and at most {MAX_MAX_MISS_MM}"}
    if not _valid_number(min_piece, 0.0, MAX_MIN_PIECE_MM, low_open=True):
        return {"status": "error", "revision_token": None, "reason": f"min_piece_mm must be a finite number above 0 and at most {MAX_MIN_PIECE_MM}"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_track_edit")
    problem = checkpoint.output_dir_problem(src, out_dir, what="the track end snap")
    if problem:
        return {"status": "error", "revision_token": None, "reason": problem}
    try:
        found = _plan(src, nets, max_miss, min_piece)
        picked = list(range(len(found["snapped"])))
        plan, short = _batch(found, picked)
    except checkpoint.Failed as exc:
        return {"status": exc.status, "revision_token": None, "reason": exc.reason}
    except te._Refused as exc:
        return {"status": "refused", "revision_token": None, "reason": f"{exc}; nothing was written"}
    except raw_geometry.RawGeometryError as exc:
        return {"status": "blocked", "revision_token": None, "reason": f"the board cannot be read safely: {exc}"}
    def listed() -> dict:
        return {"snapped": [found["snapped"][i] for i in picked], "not_snapped": found["not_snapped"], "short_pieces": short,
                "incomplete_reasons": found["incomplete_reasons"], "moved": plan["moved"],
                "coverage_complete": not found["incomplete_reasons"]}

    shown = listed()
    nothing = {"status": "nothing_to_do", "revision_token": None, "reason": "no track end can be snapped (see not_snapped)"}
    if not plan["moves"]:
        return {**nothing, **shown}
    try:
        with tempfile.TemporaryDirectory(prefix="track_end_snaps_") as tmp:
            picked, after = _leave_dependent(src, found, Path(tmp) / "after")
            plan, short = _batch(found, picked)
            shown = listed()
            if not plan["moves"]:
                return {**nothing, **shown}
            base = checkpoint.copy_project(src, Path(tmp) / "before", skip_suffixes=(".kicad_net",), max_bytes=te._MAX_COPY_BYTES)
            before = _measure(base, drc, _moved(plan))
            problems, proof = _proof_problems(after, plan, before, drc)
    except checkpoint.NotVerified as exc:
        return {"status": "incomplete", "revision_token": None, "reason": f"{exc}", "mismatches": exc.mismatches, **shown}
    except checkpoint.Failed as exc:
        return {"status": exc.status, "revision_token": None, "reason": exc.reason, **shown}
    except Exception as exc:  # noqa: BLE001 - a check that cannot run proves nothing
        return {"status": "incomplete", "revision_token": None, "reason": f"the clearance or DRC check could not run: {exc}", **shown}
    if problems:
        return {"status": "refused", "revision_token": None, **shown, **proof, "mismatches": problems,
                "reason": "the snapped copy fails the proof: " + "; ".join(f"{p}" for p in problems) + "; nothing was written"}
    shown["collinear_joints"] = te.joints_left(src, plan, found["root"])
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "plan": plan, "before": before, "joints": shown["collinear_joints"]})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "revision_token": None, "reason": str(exc), **shown}
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name), **shown, **proof,
            "note": "creates a new board revision; the original is untouched. Call confirm_track_end_snaps to apply."}


@drc_compare.names_checks_off(links=True)
def confirm_track_end_snaps(pcb_path: str | Path, revision_token: str, *, drc: Any = None) -> dict:
    """Apply a propose_track_end_snaps proposal onto a new revision, read back and DRC-checked before it is kept."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return {**refused, **te.frame(src)}
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the track end snap")
    if problem:
        return {"status": "error", "reason": problem}

    def verify(tmp: Path, state: dict) -> dict:
        fields = te._verify(tmp, state)
        try:
            problems, proof = _proof_problems(state["pcb"], entry["plan"], entry["before"], drc)
        except (checkpoint.NotVerified, checkpoint.Failed):
            raise
        except Exception as exc:  # noqa: BLE001 - a check that cannot run proves nothing
            raise checkpoint.NotVerified(f"CRITICAL: the clearance or DRC check could not run: {exc}",
                                         [checkpoint.mismatch(state["pcb"].name, "proof", "a run", str(exc))]) from exc
        if problems:
            raise checkpoint.NotVerified("CRITICAL: the stored snapped board fails the clearance or DRC proof", problems)
        return {**fields, **proof}

    built = checkpoint.build_revision(out_dir, source_pcb=src, write=lambda tmp: te._write(src, entry["plan"], tmp), verify=verify,
                                      success="snapped", before_verified="track end snap failed before a revision was verified", note=te._KEPT)
    if built["status"] == "snapped":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["moved_uuids"] = sorted({u for u, _t, _p in entry["plan"]["moves"]})
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
        built["collinear_joints"] = entry["joints"]
    return {**built, **te.frame(src)}
