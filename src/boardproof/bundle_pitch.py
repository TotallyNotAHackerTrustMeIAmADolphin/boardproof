"""Set a bundle pitch: pull the parallel tracks of one bundle onto one even pitch (GitHub issue 379).

A bundle is one that ``report_track_bundles`` finds (same default parameters), named by its layer, its nets and one
member segment (its two ends exactly as that report lists them). Each net must have exactly one member segment there. The member
with the smallest offset across the bundle stays; member k (in offset order) moves sideways, both ends by the same
vector, onto ``first + k * pitch_mm``. A move changes the coordinate tokens of the existing nodes (the plan has the
shape of ``track_edit``'s end moves, so ``confirm_track_edit`` applies it with its own raw read-back self-check).

Connectivity: at each old member end every other segment end of the same net on the same layer is dragged along,
so a bend stays joined. A via or an arc of the net at a member end, or a locked item, refuses the whole call.

Proof before a token is issued: the plan is written to a scratch copy of the project, and
* ``check_changed_copper`` on the moved uuids must be ``complete`` with no violation and no ``rule_dependent`` row
  (it reads the stored zone fill, so a stale fill near a moved track refuses rather than passes);
* a kicad-cli DRC of the copy before and after must not count more unconnected pairs on any net (see ``_unconnected``).
  A contact at a moved end other than a segment end, via or arc (an end on a pad, another track's T-junction on a
  member's middle) is protected only by this per-net proof.
Otherwise the call is refused and nothing is written. Test seam ``drc`` is a keyword of the Python function only.
"""

from __future__ import annotations

import math
import tempfile
from pathlib import Path
from typing import Any

from boardproof import checkpoint, raw_geometry, track_bundles, write_layer
from boardproof import track_edit as te
from boardproof.changed_copper import check_changed_copper
from boardproof.dangling_copper import _drc, net_of_uuids
from boardproof.placement_anchor import is_locked
from boardproof.track_merge import pairs_per_net

MAX_PITCH_MM = track_bundles.MAX_DISTANCE_MM


class _Refused(Exception):
    pass


def _norm(p: Any) -> tuple[float, float]:
    return te._r(p[0]), te._r(p[1])


def _plan_bundle(root: Any, report: dict, index: int, spec: dict, planned: dict) -> list[dict]:
    try:
        on_layer, nets, pitch = str(spec["layer"]), sorted(str(n) for n in spec["nets"]), spec["pitch_mm"]
        member = sorted((_norm(spec["member"][0]), _norm(spec["member"][1])))
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise _Refused(f"bundle {index} needs layer, nets, member [[x, y], [x, y]] and pitch_mm: {exc}") from exc
    if isinstance(pitch, bool) or not isinstance(pitch, (int, float)) or not 0 < pitch <= MAX_PITCH_MM:
        raise _Refused(f"bundle {index}: pitch_mm must be a number above 0 and at most {MAX_PITCH_MM}")
    hits = [b for b in report["bundles"] if b["layer"] == on_layer and b["nets"] == nets
            and any(sorted((_norm(m["from"]), _norm(m["to"]))) == member for m in b["members"])]
    if len(hits) != 1:
        raise _Refused(f"bundle {index}: {len(hits)} bundles of report_track_bundles on {on_layer} have exactly these nets and the member {member}; need 1")
    members = hits[0]["members"]
    if len({m["net"] for m in members}) != len(members):
        raise _Refused(f"bundle {index}: a net has more than one member segment; only one segment per net is moved")
    nodes, table = te._copper(root)
    segs = []
    for m in members:
        ends = sorted((_norm(m["from"]), _norm(m["to"])))
        found = [n for n in nodes if n.name == "segment" and te.layer(n) == on_layer and raw_geometry.net_name(n, table) == m["net"]
                 and sorted((te.xy(n, "start"), te.xy(n, "end"))) == ends]
        if len(found) != 1:
            raise _Refused(f"bundle {index}: {len(found)} segments of {m['net']} match the member {ends}; need 1")
        segs.append(found[0])
    ref = max(segs, key=lambda n: math.dist(te.xy(n, "start"), te.xy(n, "end")))
    a, b = te.xy(ref, "start"), te.xy(ref, "end")
    length = math.dist(a, b)
    normal = (-(b[1] - a[1]) / length, (b[0] - a[0]) / length)

    def offset(n: Any) -> float:
        s, e = te.xy(n, "start"), te.xy(n, "end")
        return ((s[0] + e[0]) / 2 - a[0]) * normal[0] + ((s[1] + e[1]) / 2 - a[1]) * normal[1]

    segs.sort(key=offset)
    first = offset(segs[0])
    moved: list[dict] = []
    for k, seg in enumerate(segs):
        shift = first + k * pitch - offset(seg)
        dx, dy = shift * normal[0], shift * normal[1]
        uid = te.uuid(seg)
        if is_locked(seg) and abs(shift) > 1e-6:
            raise _Refused(f"bundle {index}: segment {uid} is locked")
        net = raw_geometry.net_name(seg, table)
        for tag in ("start", "end"):
            old = te.xy(seg, tag)
            new = (te._r(old[0] + dx), te._r(old[1] + dy))
            if new == old:
                continue
            joined = [(seg, tag)]
            for node in nodes:
                if node is seg or raw_geometry.net_name(node, table) != net:
                    continue
                if node.name == "via" and te.xy(node, "at") == old:
                    raise _Refused(f"bundle {index}: a via of {net} sits at the member end {list(old)}; vias are not moved")
                if node.name in ("segment", "arc") and te.layer(node) == on_layer:
                    for t in ("start", "end"):
                        if te.xy(node, t) == old:
                            if node.name == "arc":
                                raise _Refused(f"bundle {index}: arc {te.uuid(node)} ends at the member end {list(old)}; arcs are not moved")
                            if is_locked(node):
                                raise _Refused(f"bundle {index}: segment {te.uuid(node)} is locked")
                            joined.append((node, t))
            for node, t in joined:
                key = (te.uuid(node), t)
                if key in planned and planned[key] != new:
                    raise _Refused(f"bundle {index}: the {t} of {key[0]} would be moved twice")
                planned[key] = new
                moved.append({"uuid": key[0], "end": t, "from": list(old), "to": list(new), "bundle": index,
                              "role": "member" if node is seg else "joined"})
    return moved


def _plan(root: Any, report: dict, specs: list[dict]) -> dict:
    planned: dict[tuple[str, str], tuple[float, float]] = {}
    moved = [row for i, spec in enumerate(specs) for row in _plan_bundle(root, report, i, spec, planned)]
    by_uuid = {te.uuid(n): n for n in root.children if not n.is_atom and n.name == "segment"}
    for uid, _tag in planned:
        ends = [planned.get((uid, t), te.xy(by_uuid[uid], t)) for t in ("start", "end")]
        if ends[0] == ends[1]:
            raise _Refused(f"segment {uid} would have zero length")
    return {"remove": [], "moves": [[u, t, list(p)] for (u, t), p in planned.items()], "moved": moved}


def _prove(src: Path, plan: dict, drc: Any) -> dict:
    """Write the plan to scratch copies and return the clearance check and the unconnected pairs per net before and after."""
    with tempfile.TemporaryDirectory(prefix="bundle_pitch_") as tmp:
        base = checkpoint.copy_project(src, Path(tmp) / "before", skip_suffixes=(".kicad_net",), max_bytes=te._MAX_COPY_BYTES)
        root = write_layer.load(base)
        refill = any(n.name == "zone" for n in root.children if not n.is_atom)
        before = _unconnected(_drc(drc, base, refill), root)
        after_pcb = te._write(src, plan, Path(tmp) / "after")["pcb"]
        copper = check_changed_copper(after_pcb, uuids=sorted({u for u, _t, _p in plan["moves"]}))
        after = _unconnected(_drc(drc, after_pcb, refill), write_layer.load(after_pcb))
    return {"copper": copper, "unconnected_before": before, "unconnected_after": after}


def _unconnected(report: dict, root: Any) -> dict[str, int]:
    """KiCad's unconnected pairs counted per net, so a break on one net cannot hide behind a heal on another
    (review of issue 379). A pair with no single known net refuses (``pairs_per_net``)."""
    pairs = pairs_per_net(report, net_of_uuids(root, raw_geometry.net_table(root)), "bundle pitch")
    return {net: len(p) for net, p in sorted(pairs.items())}


def propose_bundle_pitch(pcb_path: str | Path, bundles: list[dict], output_dir: str | Path | None = None, *, drc: Any = None) -> dict:
    """Dry run: each ``{layer, nets, member, pitch_mm}`` puts that bundle's members on one even pitch. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    return {**_propose(src, bundles, output_dir, drc), **te.frame(src)}


def _propose(src: Path, bundles: Any, output_dir: str | Path | None, drc: Any) -> dict:
    if not isinstance(bundles, list) or not bundles or not all(isinstance(b, dict) for b in bundles):
        return {"status": "refused", "revision_token": None, "reason": "give a non-empty list of bundles"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else resolved.parent.parent / f"{resolved.parent.name}_track_edit"
    problem = checkpoint.output_dir_problem(src, out_dir, what="the track edit")
    if problem:
        return {"status": "error", "reason": problem}
    report = track_bundles.report_track_bundles(src)
    if report["status"] == "error":
        return {"status": "blocked", "revision_token": None, "reason": f"report_track_bundles failed: {report['reason']}"}
    try:
        plan = _plan(write_layer.load(src), report, bundles)
    except _Refused as exc:
        return {"status": "refused", "revision_token": None, "reason": f"{exc}; nothing was written"}
    except raw_geometry.RawGeometryError as exc:
        return {"status": "blocked", "revision_token": None, "reason": f"the board cannot be read safely: {exc}"}
    if not plan["moves"]:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "every bundle is already on its pitch", "moved": []}
    try:
        proof = _prove(src, plan, drc)
    except Exception as exc:  # noqa: BLE001 - a check that cannot run proves nothing
        return {"status": "incomplete", "revision_token": None, "reason": f"the clearance or connectivity check could not run: {exc}", "moved": plan["moved"]}
    copper = proof["copper"]
    shown = {"moved": plan["moved"], "clearance": {k: copper.get(k) for k in ("status", "summary", "violations", "rule_dependent", "incomplete_reasons", "reason")},
             "unconnected_before": proof["unconnected_before"], "unconnected_after": proof["unconnected_after"]}
    if copper.get("status") != "complete" or copper["summary"]["violations"] or copper["summary"]["rule_dependent"]:
        return {"status": "refused", "revision_token": None, **shown,
                "reason": "a moved track would come closer than its clearance to other copper or a hole, or that is not proven (see clearance); nothing was written"}
    risen = sorted(n for n, c in proof["unconnected_after"].items() if c > proof["unconnected_before"].get(n, 0))
    if risen:
        return {"status": "refused", "revision_token": None, **shown,
                "reason": f"the kicad-cli DRC count of unconnected pairs would rise on {', '.join(risen)} (a moved end left a pad or a T-junction?); nothing was written"}
    try:
        token = te._PENDING.issue(src, {"out_dir": str(out_dir), "plan": plan})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
            "note": "creates a new board revision; the original is untouched. Call confirm_track_edit to apply.", **shown}
