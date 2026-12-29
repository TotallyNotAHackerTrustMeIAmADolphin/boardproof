"""Move a whole KiCad group and create a new one (propose/confirm pairs; issue 255, slice 4 of 231).

``move_group``: every member footprint of the named groups moves by one offset (dx, dy), through
``placement_anchor.write_positions`` (the translation write ``place_footprints`` uses). A group that holds a
nested group, a member uuid that matches nothing or does not name one item (``board_groups.member_ambiguity``), a member that is not a footprint or zone (track, via, text), a
locked member footprint or a locked group flag, no footprint at all, or a footprint whose reference is empty
or shared on the board is refused whole and listed, never partly moved. Tracks, vias and text are refused
rather than moved: moving them needs a second write whose net and clearance consequences are not checked here.
Zone members (issue 380) move too: their outline (xy) points shift and their stored fill is dropped (a shifted fill
would be wrong beside copper that did not move); tracks ending on a moved pad are left and listed as tracks_left.

``create_group``: appends one ``(group "name" (uuid ..) (members ..))`` node whose members are footprints named
by reference. Refused: an empty name, a name already used by a group, an unknown, shared or repeated
reference, a footprint that already belongs to a group (KiCad allows one group per item).

Self-check of both: the saved revision is parsed again and compared node by node with the intended change
(move: each member footprint equals the original but for its raw ``(at x y)``, which is the original plus the
offset with the same angle, and its pads' absolute positions follow by the same offset; create: exactly one
new top-level node, equal to the intended one, and every other node identical).

Reused: ``board_groups.resolve`` (the one group reader), ``checkpoint`` (Pending, build_revision), the
``group_lock`` shape, ``placement_anchor.write_positions``, ``raw_geometry`` readers. Test seam ``_clock`` only.
"""

from __future__ import annotations

import hashlib
import math
import time
import uuid
from dataclasses import replace
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from boardproof import board_groups, checkpoint, placement_anchor, raw_geometry, write_layer

_clock = time.time  # replaced in tests
_MOVE = checkpoint.Pending(clock=lambda: _clock())
_CREATE = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: propose again"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_TOL = 2e-6  # mm; positions are written with 6 decimals
_FILLS = ("filled_polygon", "fill_segments")  # a zone's stored fill: KiCad 6+ and the old KiCad 5 form
_NOT_A_CLAIM = "This is not a routing or done claim: only verify_board produces one."

MOVE_GROUP_SENTENCE = (
    "The pair moves every member footprint of the named groups (group names or uuids, see list_footprint_groups) by one "
    "offset dx, dy in mm: only each footprint's (at x y) changes, so its angle and its pad positions relative to the "
    "footprint stay. A group that holds a nested group, a member that is not on the board, a member that is not a "
    "footprint or zone (track, via, text), a locked member footprint, a locked group, or a footprint whose reference is empty or "
    "shared, or a member whose uuid does not name one item (several items have it, the item has several uuids, or KiCad is not known to read it; both ambiguous_reference, which lists the footprints) is refused and listed with the reason, never partly moved. A zone member (for example the small zones over a "
    "Kelvin shunt's pads) moves with the group: its outline points shift by dx, dy and its stored fill is dropped, so "
    "refill before DRC; a locked zone or one whose outline has an arc is refused. Tracks and vias are not followed: "
    "those ending on a moved pad's centre stay where they are and are listed under tracks_left. The confirm reloads the written copy and checks "
    "that only the member footprints' (at) and the member zones' outline points changed, by exactly dx, dy. The answer lists the courtyard collisions in which a moved "
    "footprint takes part (the proposal for the proposed poses, the confirm for the written revision): the first 20 with "
    "collisions_count, every one with detail=true, always every one when a group was refused. " + placement_anchor.COLLISION_NOTE + " "
    + board_groups.HELD_WORDS + ", which does not move it. "
    "No cutout or board-edge check is made: run pcb_check_placement on the new revision after a move. A footprint on the board with neither courtyard nor pad "
    "(a logo) is listed under not_measured and does not stop the move; a member footprint with neither is refused and "
    "listed, never moved."
)
CREATE_GROUP_SENTENCE = (
    "Adds one new group with a fresh uuid whose members are the footprints named by reference. An empty name, a name "
    "that a group already has, an unknown or repeated reference, a reference that several footprints share or a footprint whose uuid does not name one item "
    "(ambiguous_reference, which lists the footprints), and a footprint that already belongs to a group are refused and listed. The confirm reloads the written copy and checks that exactly one top-level node "
    "was added, equal to the proposed group, and every other node is identical."
)


# --------------------------------------------------------------------------- shared flow


def _propose(
    pending: checkpoint.Pending, pcb_path: str | Path, output_dir: str | Path | None, tag: str, what: str,
    plan_fn: Callable[[Path, dict], dict], args: dict, public: Callable[[dict], dict],
) -> dict:
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, f"_{tag}")
    if problem := checkpoint.output_dir_problem(src, out_dir, what=what):
        return {"status": "error", "reason": problem}
    try:
        plan = plan_fn(src, args)
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"could not plan {what}: {exc}"}
    if not plan["changes"]:
        word = "refused" if plan["refused"] else "nothing_to_do"
        return {"status": word, "revision_token": None, "reason": f"nothing would change for {what}", **public(plan)}
    try:
        token = pending.issue(src, {"out_dir": str(out_dir), "args": args, "digest": plan["digest"]})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed",
        "revision_token": token,
        "output_pcb": str(out_dir / src.name),
        "note": "creates a new board revision; the original is untouched. Call the confirm tool to apply.",
        **public(plan),
    }


def _copy_and_plan(src: Path, entry: dict, tmp: Path, plan_fn: Callable[[Path, dict], dict]) -> tuple[Path, dict]:
    pcb = checkpoint.copy_project(src, tmp, outputs=(Path(entry["out_dir"]).name,), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    plan = plan_fn(pcb, entry["args"])  # against the copy: one consistent snapshot
    if plan["digest"] != entry["digest"]:
        raise checkpoint.Failed("error", _DRIFT, note="nothing was written; the proposal is stale and its revision_token is spent", stale=True)
    return pcb, plan


def _confirm(
    pending: checkpoint.Pending, pcb_path: str | Path, revision_token: str, what: str, success: str,
    write: Callable[[Path, dict, Path], Any], verify: Callable[[Path, Any], dict], proof: str,
) -> dict:
    src = Path(pcb_path)
    entry, refused = pending.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what=what):
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=lambda tmp: write(src, entry, tmp), verify=verify, success=success,
        before_verified=f"{what} failed before a revision was verified", note=_KEPT,
    )
    if built.get("stale") or built["status"] == success:
        pending.spend(revision_token)
    if built["status"] == success:
        built["output_pcb"] = str(out_dir / src.name)
        built["verified"] = proof
        built["note"] = _NOT_A_CLAIM
    return built


def _top(root: Any, name: str) -> list[Any]:
    return [c for c in root.children if not c.is_atom and c.name == name]


def _hash(value: Any) -> str:
    return hashlib.sha256(repr(value).encode()).hexdigest()


# --------------------------------------------------------------------------- move_group


def _move_refusal(g: dict, held: dict[str, list[tuple[Any, Any]]], ids: dict[int, dict]) -> dict:
    """Why the group is not moved, as the fields of its refused row; empty when it can move."""
    if unclear := board_groups.member_ambiguity(g, held, ids):
        return unclear
    if why := _not_movable(g):
        return {"reason": why}
    if twice := board_groups.which_of(g["footprint_nodes"], {k: w for k, w in ids.items() if w["copies"] > 1}):
        names = sorted({w["reference"] for w in twice["which"]})
        return {"code": "ambiguous_reference", "reason": f"footprint reference(s) {names} are shared by several footprints on the board", **twice}
    return {}


def _not_movable(g: dict) -> str:
    fps = g["footprint_nodes"]
    names = [raw_geometry.reference_of(f) for f in fps]
    if g["nested_groups"]:
        return f"it holds nested group(s) {g['nested_groups']}: name them one by one"
    if g["unresolved"]:
        return f"member uuid(s) {g['unresolved']} match nothing on the board"
    if other := {k: v for k, v in g["other_members"].items() if k != "zone"}:
        return f"it has members that are not footprints or zones {other}: tracks, vias and text are not moved by this tool"
    for z in g["zone_nodes"]:
        if placement_anchor.is_locked(z):
            return f"member zone {raw_geometry.direct_uuid(z)} is locked: unlock it first"
        if not _zone_xys(z) or any(c.is_atom or c.name != "xy" for p in _zone_pts(z) for c in p.children):
            return f"member zone {raw_geometry.direct_uuid(z)} has an outline that is not plain (xy) points (an arc or none): not moved"
    if not g["uuid"]:
        return "the group has no uuid in a recognised form"
    if not fps:
        return "the group has no footprint member"
    if placement_anchor.is_locked(g["node"]):
        return "the group is locked: unlock it with propose_group_lock first"
    if locked := sorted(n for f, n in zip(fps, names, strict=True) if placement_anchor.is_locked(f)):
        return f"member footprint(s) {locked} are locked: unlock them first"
    if any(not n for n in names):
        return "a member footprint has an empty reference"
    return ""


def _plan_move(pcb: Path, a: dict) -> dict:
    root = write_layer.load(pcb)
    held, ids = board_groups.holders(root), placement_anchor.identities(root)
    not_measured: list[str] = []
    placement_anchor.read_parts(root, unmeasured=not_measured)  # the shape a move needs; those without are listed
    entries = board_groups.resolve(root)
    plan: list[dict] = []
    refused: list[dict] = []
    seen: set[str] = set()
    for ident in dict.fromkeys(a["groups"]):
        g, unknown = board_groups.find(entries, ident, held)
        why = _move_refusal(g, held, ids) if g else {"reason": unknown}
        if g and not why and (blind := sorted(n for n in (raw_geometry.reference_of(f) for f in g["footprint_nodes"]) if n in not_measured)):
            why = {"reason": f"member footprint(s) {blind} have neither courtyard nor pad to measure: not moved"}
        if why:
            refused.append({"group": ident, **why, **(board_groups.held_fields(g) if g else {})})
        elif g["uuid"] not in seen:
            seen.add(g["uuid"])
            fps = []
            for f in g["footprint_nodes"]:
                x, y, _ = raw_geometry.at_of(f, "footprint " + raw_geometry.reference_of(f))
                fps.append({"reference": raw_geometry.reference_of(f), "uuid": raw_geometry.direct_uuid(f), "from": [x, y],
                            "to": [round(x + a["dx"], 6), round(y + a["dy"], 6)]})
            zones = [{"uuid": raw_geometry.direct_uuid(z), "points": len(_zone_xys(z)),
                      "fill_dropped": any(not c.is_atom and c.name in _FILLS for c in z.children)} for z in g["zone_nodes"]]
            plan.append({"group": g["name"], "uuid": g["uuid"], "footprints": sorted(fps, key=lambda p: p["reference"]),
                         "zones": zones, "_zone_xy": [_zone_xys(z) for z in g["zone_nodes"]], **board_groups.held_fields(g)})
    key = (a["dx"], a["dy"], [(g["uuid"], [(p["uuid"], p["from"]) for p in g["footprints"]], g["_zone_xy"]) for g in plan])
    moved = {f["reference"] for g in plan for f in g["footprints"]}
    # shortcut: tracks are not followed; only ends exactly on a moved pad's centre are listed, an off-centre end is not
    pads = [p.at_mm for f in raw_geometry.read_footprints(root, moved) for p in f.pads] if plan else []
    tracks_left = sorted(raw_geometry.direct_uuid(t) for t in root.children if not t.is_atom and t.name in ("segment", "arc", "via")
                         and any(abs(float(e.values[0]) - x) <= 1e-3 and abs(float(e.values[1]) - y) <= 1e-3
                                 for e in t.children if not e.is_atom and e.name in ("start", "end", "at") for x, y in pads))
    report = placement_anchor.collision_report(root, lambda blind: _shifted(root, moved, a, blind), moved, pcb) if plan else {}
    return {"groups": plan, "refused": refused, "changes": bool(plan), "digest": _hash(key), "not_measured": sorted(not_measured),
            "collision": report, "tracks_left": tracks_left}


def _zone_pts(zone: Any) -> list[Any]:
    """Every (pts) of the zone's outline (polygon) nodes; the stored fill (filled_polygon) is not part of it."""
    return [p for poly in zone.children if not poly.is_atom and poly.name == "polygon" for p in poly.children if not p.is_atom and p.name == "pts"]


def _zone_xys(zone: Any) -> list[list[float]]:
    return [[float(v) for v in c.values] for p in _zone_pts(zone) for c in p.children if not c.is_atom and c.name == "xy"]


def _zone_rest(zone: Any) -> str:
    """The zone without its outline and fill: what a move must leave unchanged."""
    keep = [c for c in zone.children if c.is_atom or c.name not in ("polygon", *_FILLS)]
    return write_layer.serialise(write_layer.SExp.list(zone.name, *keep), compact=True)


def _write_zones(pcb: Path, uuids: set[str], dx: float, dy: float) -> None:
    """Shift each member zone's outline points by the offset and drop its stored fill (a refill recomputes it)."""
    root = write_layer.load(pcb)
    for z in (n for n in root.children if not n.is_atom and n.name == "zone" and raw_geometry.direct_uuid(n) in uuids):
        for p in _zone_pts(z):
            for xy in p.children:
                write_layer.set_number(xy, 0, round(float(xy.values[0]) + dx, 6))
                write_layer.set_number(xy, 1, round(float(xy.values[1]) + dy, 6))
        for fill in [c for c in z.children if not c.is_atom and c.name in _FILLS]:
            z.children.remove(fill)
    write_layer.save(root, pcb)


def _shifted(root: Any, moved: set[str], a: dict, blind: list[str]) -> list[placement_anchor.Part]:
    """The parts as the move would leave them: the moved ones' boxes shifted by the offset."""
    return [replace(p, box=placement_anchor.shift(p.box, a["dx"], a["dy"])) if p.reference in moved else p
            for p in placement_anchor.read_parts(root, unmeasured=blind)]


def _move_public(plan: dict, detail: bool = False) -> dict:
    groups = [{"group": g["group"], "uuid": g["uuid"], "footprints": [{k: v for k, v in p.items() if k != "uuid"} for p in g["footprints"]],
               "zones": g["zones"], **{k: g[k] for k in ("held_by_other_group",) if k in g}} for g in plan["groups"]]
    collision = placement_anchor.collision_fields(plan["collision"], detail or bool(plan["refused"])) if plan["collision"] else {}
    return {"groups": groups, "refused": plan["refused"], "not_measured": plan["not_measured"], "tracks_left": plan["tracks_left"], **collision}


@checkpoint.reads_before_issue
def propose_move_group(pcb_path: str | Path, groups: list[str], dx: float, dy: float, output_dir: str | Path | None = None, detail: bool = False) -> dict:
    """Dry run: per group the member footprints with their old and new (at x y). Writes nothing."""
    if not isinstance(groups, list) or not groups or not all(isinstance(g, str) and g for g in groups):
        return {"status": "error", "reason": "groups must be a non-empty list of group names or uuids"}
    for name, v in (("dx", dx), ("dy", dy)):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return {"status": "error", "reason": f"{name} must be a finite number in mm, got {v!r}"}
    if dx == 0 and dy == 0:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "dx and dy are both 0"}
    return _propose(_MOVE, pcb_path, output_dir, "group_moved", "the group move", _plan_move,
                    {"groups": list(groups), "dx": float(dx), "dy": float(dy)}, lambda plan: _move_public(plan, detail))


def _write_move(src: Path, entry: dict, tmp: Path) -> dict:
    pcb, plan = _copy_and_plan(src, entry, tmp, _plan_move)
    root = write_layer.load(pcb)
    moves = {p["uuid"]: p for g in plan["groups"] for p in g["footprints"]}
    before = [write_layer.serialise(n, compact=True) for n in root.children]
    refs = {p["reference"] for p in moves.values()}
    pads = {f.reference: [p.at_mm for p in f.pads] for f in raw_geometry.read_footprints(root, refs)}
    pad_angles = {f.reference: [p.angle_deg for p in f.pads] for f in raw_geometry.read_footprints(root, refs)}
    index = {raw_geometry.direct_uuid(n): i for i, n in enumerate(root.children) if not n.is_atom and n.name == "footprint"}
    moved = {}
    for u, p in moves.items():
        node = root.children[index[u]]
        moved[index[u]] = {"reference": p["reference"], "from": p["from"], "angle": raw_geometry.at_of(node, p["reference"])[2],
                           "stripped": _without_at(node), "pads": pads[p["reference"]], "pad_angles": pad_angles[p["reference"]]}
    zone_ids = {z["uuid"] for g in plan["groups"] for z in g["zones"]}
    zones = {i: {"uuid": raw_geometry.direct_uuid(n), "rest": _zone_rest(n), "xy": _zone_xys(n)} for i, n in enumerate(root.children)
             if not n.is_atom and n.name == "zone" and raw_geometry.direct_uuid(n) in zone_ids}
    dx, dy = entry["args"]["dx"], entry["args"]["dy"]
    placement_anchor.write_positions(pcb, {p["reference"]: tuple(p["to"]) for p in moves.values()})
    if zones:
        _write_zones(pcb, zone_ids, dx, dy)
    return {"pcb": pcb, "before": before, "moved": moved, "zones": zones, "before_root": root, "dx": dx, "dy": dy, "tracks_left": plan["tracks_left"]}


def _without_at(node: Any) -> str:
    drop = {id(c) for c in node.children if not c.is_atom and c.name == "at"}
    return write_layer.serialise(write_layer.SExp.list(node.name, *[c for c in node.children if id(c) not in drop]), compact=True)


def _verify_move(tmp: Path, state: dict) -> dict:
    pcb: Path = state["pcb"]
    try:
        fresh = write_layer.load(pcb)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"CRITICAL: file failed to re-parse: {exc}", [checkpoint.mismatch(pcb.name, "board", "a board that parses", str(exc))]) from exc
    bad: list[dict] = []
    dx, dy = state["dx"], state["dy"]
    if len(fresh.children) != len(state["before"]):
        bad.append(checkpoint.mismatch(pcb.name, "top-level nodes", len(state["before"]), len(fresh.children)))
    for i, (old, node) in enumerate(zip(state["before"], fresh.children, strict=False)):
        m = state["moved"].get(i)
        if (z := state["zones"].get(i)) is not None:
            xy = _zone_xys(node) if not node.is_atom else []
            if node.is_atom or _zone_rest(node) != z["rest"] or any(not c.is_atom and c.name in _FILLS for c in node.children):
                bad.append(checkpoint.mismatch(pcb.name, f"zone {z['uuid']} outside its outline", "unchanged, fill dropped", "changed"))
            if len(xy) != len(z["xy"]) or any(abs(a[0] - (b[0] + dx)) > _TOL or abs(a[1] - (b[1] + dy)) > _TOL for a, b in zip(xy, z["xy"], strict=False)):
                bad.append(checkpoint.mismatch(pcb.name, f"zone {z['uuid']} outline", "old points plus the offset", "differ"))
            continue
        if m is None:
            if write_layer.serialise(node, compact=True) != old:
                bad.append(checkpoint.mismatch(pcb.name, f"top-level node {i}", "unchanged", "changed"))
            continue
        ref = m["reference"]
        if _without_at(node) != m["stripped"]:
            bad.append(checkpoint.mismatch(pcb.name, f"{ref} outside its (at)", "unchanged", "changed"))
        x, y, angle = raw_geometry.at_of(node, ref)
        if abs(x - (m["from"][0] + dx)) > _TOL or abs(y - (m["from"][1] + dy)) > _TOL or angle != m["angle"]:
            bad.append(checkpoint.mismatch(pcb.name, f"{ref} raw (at)", [m["from"][0] + dx, m["from"][1] + dy, m["angle"]], [x, y, angle]))
    after = {f.reference: f for f in raw_geometry.read_footprints(fresh, {m["reference"] for m in state["moved"].values()})}
    for m in state["moved"].values():  # hard rule 2: the pads' absolute positions, read raw, follow by the same offset
        now = after.get(m["reference"])
        pads = [p.at_mm for p in now.pads] if now else []
        angles = [p.angle_deg for p in now.pads] if now else []
        same = len(pads) == len(m["pads"]) and all(abs(a[0] - (b[0] + dx)) <= _TOL and abs(a[1] - (b[1] + dy)) <= _TOL for a, b in zip(pads, m["pads"], strict=True))
        if not same or angles != m["pad_angles"]:
            bad.append(checkpoint.mismatch(pcb.name, f"{m['reference']} pad positions", "old plus the offset, same angles", "differ"))
    if bad:
        raise checkpoint.NotVerified(
            f"CRITICAL: {len(bad)} difference(s) between the intended move and the saved file (first: {bad[0]['item']}); nothing is written", bad
        )
    report = placement_anchor.collision_report(state["before_root"], fresh, {m["reference"] for m in state["moved"].values()}, state["pcb"])
    out = {"footprints_moved": len(state["moved"]), "zones_moved": len(state["zones"]),
           "tracks_left": state["tracks_left"], "_collision_report": report}
    if state["zones"]:
        out["zones_need_refill"] = "the moved zones' stored fill was dropped: refill the zones (verify_board fills them; propose_pour_step writes a fill) before DRC"
    return out


def confirm_move_group(pcb_path: str | Path, revision_token: str, detail: bool = False) -> dict:
    """Apply a proposal onto a new board revision, reload it and check it before it is moved into place."""
    built = _confirm(_MOVE, pcb_path, revision_token, "the group move", "moved", _write_move, _verify_move,
                    "reloaded from disk: only the member footprints' (at) changed, each by exactly the offset, and their pads follow; "
                    "each member zone's outline points moved by exactly the offset, its stored fill is gone and the rest is unchanged")
    report = built.pop("_collision_report", None)
    return {**built, **placement_anchor.collision_fields(report, detail)} if report else built


# --------------------------------------------------------------------------- create_group


def _plan_create(pcb: Path, a: dict) -> dict:
    root = write_layer.load(pcb)
    entries = board_groups.resolve(root)
    held, known = board_groups.holders(root), placement_anchor.identities(root)
    by_ref: dict[str, list[Any]] = {}
    for f in _top(root, "footprint"):
        by_ref.setdefault(raw_geometry.reference_of(f), []).append(f)
    owner = {raw_geometry.direct_uuid(f): e["name"] for e in entries for f in e["footprint_nodes"]}
    name, refs = a["name"], a["members"]
    refused: list[dict] = []
    try:
        write_layer.string(name)
    except Exception as exc:  # noqa: BLE001
        refused.append({"item": "name", "reason": f"the name cannot be written: {exc}"})
    if not name.strip():
        refused.append({"item": "name", "reason": "the name is empty"})
    elif any(e["name"] == name for e in entries):
        refused.append({"item": "name", "reason": f"a group named {name!r} already exists"})
    if dup := sorted(r for r, n in Counter(refs).items() if n > 1):
        refused.append({"item": "members", "reason": f"reference(s) {dup} are listed more than once"})
    ids: list[str] = []
    for ref in dict.fromkeys(refs):
        nodes = by_ref.get(ref, [])
        if not nodes:
            refused.append({"item": ref, "reason": "no footprint with this reference"})
            continue
        if len(nodes) > 1:
            refused.append({"item": ref, "code": "ambiguous_reference", "reason": f"{len(nodes)} footprints share this reference", "which": [known[id(n)] for n in nodes]})
            continue
        uid = raw_geometry.direct_uuid(nodes[0])
        if uid and (ambiguous := board_groups.ambiguity([uid], held, known)):
            refused.append({"item": ref, **ambiguous})
            continue
        if not uid:
            refused.append({"item": ref, "reason": "the footprint has no uuid in a recognised form"})
        elif uid in owner:
            refused.append({"item": ref, "reason": f"it already belongs to group {owner[uid]!r}: a footprint can be in one group only"})
        else:
            ids.append(uid)
    group = {"name": name, "uuid": a["uuid"], "members": list(dict.fromkeys(refs))}
    return {"group": group, "member_uuids": ids, "refused": refused, "changes": not refused,
            "digest": _hash((name, a["uuid"], ids, len(entries)))}


def _create_public(plan: dict) -> dict:
    return {"group": plan["group"] if plan["changes"] else None, "refused": plan["refused"]}


@checkpoint.reads_before_issue
def propose_create_group(pcb_path: str | Path, name: str, members: list[str], output_dir: str | Path | None = None) -> dict:
    """Dry run: the group that would be added. Writes nothing."""
    if not isinstance(name, str):
        return {"status": "error", "reason": "name must be a string"}
    if not isinstance(members, list) or not members or not all(isinstance(m, str) and m for m in members):
        return {"status": "error", "reason": "members must be a non-empty list of footprint references"}
    return _propose(_CREATE, pcb_path, output_dir, "group_created", "the new group", _plan_create,
                    {"name": name, "members": list(members), "uuid": str(uuid.uuid4())}, _create_public)


def _new_node(a: dict, ids: list[str]) -> Any:
    sx = write_layer.SExp
    return sx.list("group", write_layer.string(a["name"]), sx.list("uuid", write_layer.string(a["uuid"])),
                   sx.list("members", *[write_layer.string(u) for u in ids]))


def _write_create(src: Path, entry: dict, tmp: Path) -> dict:
    pcb, plan = _copy_and_plan(src, entry, tmp, _plan_create)
    root = write_layer.load(pcb)
    before = [write_layer.serialise(n, compact=True) for n in root.children]
    node = _new_node(entry["args"], plan["member_uuids"])
    expected = write_layer.serialise(node, compact=True)  # before the save, so nothing done to the node later can change it
    root.append(node)
    write_layer.save(root, pcb)
    return {"pcb": pcb, "before": before, "expected": expected, "name": entry["args"]["name"],
            "members": plan["group"]["members"]}


def _verify_create(tmp: Path, state: dict) -> dict:
    pcb: Path = state["pcb"]
    try:
        fresh = write_layer.load(pcb)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"CRITICAL: file failed to re-parse: {exc}", [checkpoint.mismatch(pcb.name, "board", "a board that parses", str(exc))]) from exc
    bad: list[dict] = []
    n = len(state["before"])
    if len(fresh.children) != n + 1:
        bad.append(checkpoint.mismatch(pcb.name, "top-level nodes", n + 1, len(fresh.children)))
    for i, (old, node) in enumerate(zip(state["before"], fresh.children, strict=False)):
        if write_layer.serialise(node, compact=True) != old:
            bad.append(checkpoint.mismatch(pcb.name, f"top-level node {i}", "unchanged", "changed"))
    if len(fresh.children) > n:
        if write_layer.serialise(fresh.children[n], compact=True) != state["expected"]:
            bad.append(checkpoint.mismatch(pcb.name, "the new group node", state["expected"], write_layer.serialise(fresh.children[n], compact=True)))
        found = [e for e in board_groups.resolve(fresh) if e["name"] == state["name"]]
        got = sorted(raw_geometry.reference_of(f) for e in found for f in e["footprint_nodes"])
        if len(found) != 1 or got != sorted(state["members"]) or found[0]["unresolved"] or found[0]["other_members"]:
            bad.append(checkpoint.mismatch(pcb.name, "group members as read back", sorted(state["members"]), got))
    if bad:
        raise checkpoint.NotVerified(
            f"CRITICAL: {len(bad)} difference(s) between the intended group and the saved file (first: {bad[0]['item']}); nothing is written", bad
        )
    return {"nodes_added": 1}


def confirm_create_group(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal onto a new board revision, reload it and check it before it is moved into place."""
    return _confirm(_CREATE, pcb_path, revision_token, "the new group", "created", _write_create, _verify_create,
                    "reloaded from disk: exactly one top-level node was added, equal to the proposed group; every other node is identical")
