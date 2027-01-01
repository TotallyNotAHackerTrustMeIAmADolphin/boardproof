"""Clear a window of track segments and move track ends in place (propose/confirm; issue 298).

Both operations address copper by the exact end points of the raw ``(start ...)``, ``(end ...)`` and ``(at ...)``
tokens of top-level segments and vias, compared after rounding to 1 nm, in the file's own (page) coordinates:
no board origin is added or taken away, so no origin can disagree. Every request carries an expected hit count
and is refused when the board does not match it exactly; that count caught wrong coordinates in a downstream
project's hand scripts. A move changes the coordinate tokens of the existing node, so the uuid and the rest of
the track stay; ripping a track up and re-laying it from rounded coordinates had created new 0.08 mm offsets.

Self-check before the move into place: the written copy is parsed again and compared with the source node by
node; exactly the planned segments and vias are gone, exactly the planned coordinate tokens hold their targets, the
planned new vias (``via_edit``, issue 639) stand at the end with exactly their tokens, exactly the planned widths
(``track_width_edit``, issue 668) are set, and every other node and child is unchanged; otherwise ``write_not_verified``.
"""

from __future__ import annotations

import copy
import time
from pathlib import Path
from typing import Any

from boardproof import checkpoint, copper_edge, drc_compare, raw_geometry, spec_check, track_merge, write_layer, track_lock
from boardproof.placement_anchor import is_locked
from boardproof.raw_geometry import RawGeometryError, board_copper_layers, net_name, net_table

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run the propose call"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024

FRAME_SENTENCE = (
    "Coordinates are the file's own page coordinates in mm, exactly as the raw (start ...), (end ...) and (at ...) "
    "tokens store them (no board origin is applied), matched after rounding to 1 nm; new coordinates are written rounded to 1 nm. add_traces and the placement tools use "
    "the board-local frame instead: convert one of their coordinates by adding the origin_mm that every result here "
    "carries (frame: page). origin_mm is the origin that add_traces applies; it is null, with origin_problem, where add_traces "
    "refuses the board's outline or layer table, or the board cannot be read."
)


REFILL_NOTE = ("The zone fill stored in the new revision is the one from before the edit, and a wider track may lie in it: "
               "run propose_zone_refill on the new revision next.")


LOOK_NOTE = ("To look at the tracks: load_toolset diagnostics, then render_board_routing draws them without the pours (whole board, regions or tiles). "
             "A picture is no check.")


CONTACTS_CLAUSE = ("drawing_contacts names each changed track that a copper drawing, text or zone of a footprint touches or may touch: "
                   "the edit is not refused for it, so look at what the drawing joins. ")


def frame(pcb: Path) -> dict:
    """``frame`` and the origin that add_traces applies, through add_traces' own load and gate: where it refuses, or the
    board cannot be read, ``origin_mm`` is null and ``origin_problem`` says why."""
    from boardproof.toolsets import placement  # lazy: the toolset imports this module

    try:
        board = write_layer.load_pcb(pcb)  # board._sexp is the file's tree in page coordinates: no second parse
        refusal = placement._frame_gate(board._sexp, board, strict=False)
        origin = None if refusal else placement._outline_frame(board._sexp)[0]["origin_mm"]
        problem = refusal["reason"] if refusal else None
    except Exception as exc:  # noqa: BLE001 - unknown is null with its reason, never a guessed origin
        origin, problem = None, f"the board cannot be read: {exc}"
    if problem is None:
        return {"frame": "page", "origin_mm": origin}
    problem = problem.removesuffix("; nothing was moved").replace(": nothing was moved", "")
    return {"frame": "page", "origin_mm": None, "origin_problem": problem}


JOINTS_NOTE = ("Only the joints this edit leaves, not those the board had (find_track_end_misses lists all). Nothing is merged "
               "here: propose_track_cleanup on the new revision does that.")


JOINTS_CLAUSE = ("collinear_joints (also in the confirm answer) lists the joints this edit leaves in a straight track, that the board "
                 "did not have and that propose_track_cleanup would merge; nothing merges them here. " + track_merge.JOINTS_SENTENCE + " ")


def _editable(tree: Any, plan: dict) -> Any:
    """A copy of ``tree`` that ``_apply`` may change: its own list of top-level items, and its own copy of each item ``plan`` moves."""
    moved = {u for u, _tag, _values in plan["moves"]}
    root = copy.copy(tree)
    root.children = [copy.deepcopy(c) if not c.is_atom and c.name in ("segment", "via", "arc") and uuid(c) in moved else c
                     for c in tree.children]
    return root


def joints_left(src: Path, plan: dict, tree: Any = None) -> dict:
    """``collinear_joints`` of an edit: the joints of the board with ``plan`` applied (in memory) that it did not have before.
    ``tree``: the tree of ``src`` the caller already has; it is only read."""
    try:
        root = write_layer.load(src) if tree is None else _editable(tree, plan)
        before = track_merge.joints(root)
        _apply(root, plan)
        new = {k: j for k, j in track_merge.joints(root).items() if k not in before and "not_merged" not in j}
    except Exception as exc:  # noqa: BLE001 - what cannot be read is incomplete, never "no joint"
        return track_merge.joint_field(None, "", f"the joints of the edited board could not be read: {exc}")
    return track_merge.joint_field(new, JOINTS_NOTE)


class _Refused(Exception):
    pass


def drawing_contacts(root: Any, plan: dict) -> dict:
    """``drawing_contacts`` of an edit (issue 900): the copper it removes or moves that a drawing touches or may touch."""
    return copper_edge.DrawingContacts(root).named(root, {*plan["remove"], *(u for u, _t, _v in plan["moves"])})


def _r(value: Any) -> float:
    return round(float(value), 6)


def uuid(node: Any) -> str:
    """The uuid of a node, or "" when it has none."""
    child = node.find("uuid")
    return str(child.values[0]) if child is not None and child.values else ""


def xy(node: Any, tag: str) -> tuple[float, float]:
    """The rounded (x, y) of a node's (tag x y) child; raises when it is missing."""
    child = node.find(tag)
    if child is None or len(child.values) < 2:
        raise RawGeometryError(f"a {node.name} has no ({tag} x y)")
    return _r(child.values[0]), _r(child.values[1])


def _point(spec: dict, key: str) -> tuple[float, float]:
    value = spec.get(key)
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise _Refused(f"{key} must be [x, y] in mm: {value!r}")
    return _r(value[0]), _r(value[1])


def _copper(root: Any) -> tuple[list[Any], dict[int, str]]:
    table = net_table(root)
    nodes = [n for n in root.children if not n.is_atom and n.name in ("segment", "arc", "via")]
    seen: set[str] = set()
    for node in nodes:
        uid = uuid(node)
        if not uid or uid in seen:
            raise RawGeometryError(f"a {node.name} has no uuid or shares it with another track or via")
        seen.add(uid)
    return nodes, table


def _members(root: Any) -> set[str]:
    found: set[str] = set()
    stack = list(root.children)
    while stack:
        node = stack.pop()
        if not node.is_atom:
            if node.name == "members":
                found.update(str(v) for v in node.values)
            stack.extend(node.children)
    return found


def layer(node: Any) -> str:
    """The layer name of a node, or "" when it has none."""
    child = node.find("layer")
    return str(child.values[0]) if child is not None and child.values else ""


_WINDOW_SHAPE = {
    "net": spec_check.need(spec_check.string), "layer": spec_check.need(spec_check.text), "expected": spec_check.need(spec_check.whole),
    **{k: spec_check.need(spec_check.number) for k in ("x_min", "y_min", "x_max", "y_max")},
}
_MOVE_SHAPE = {
    "net": spec_check.need(spec_check.string), "layer": spec_check.need(spec_check.text),
    "from": spec_check.need(spec_check.point), "to": spec_check.need(spec_check.point),
    "follow": spec_check.may(spec_check.flag), "expected": spec_check.may(spec_check.whole),
}


def window_hits(nodes: list[Any], table: dict[int, str], window: dict, what: str, kinds: tuple[str, ...] = ("segment",)) -> list[Any]:
    """The tracks of ``kinds`` a window of ``_WINDOW_SHAPE`` selects: both ends inside, bounds inclusive. Raises unless exactly ``expected`` match."""
    net, on_layer, expected = window["net"], window["layer"], int(window["expected"])
    x0, y0, x1, y1 = (_r(window[k]) for k in ("x_min", "y_min", "x_max", "y_max"))
    if x0 > x1 or y0 > y1:
        raise _Refused(f"{what} has x_min > x_max or y_min > y_max")
    hits = [
        n
        for n in nodes
        if n.name in kinds
        and layer(n) == on_layer
        and net_name(n, table) == net
        and all(x0 <= x <= x1 and y0 <= y <= y1 for x, y in (xy(n, "start"), xy(n, "end")))
    ]
    if len(hits) != expected:
        raise _Refused(f"{what} expected {expected} {'segment(s)' if kinds == ('segment',) else 'track(s)'} of {net} on {on_layer} and found {len(hits)}")
    return hits


def _plan_windows(root: Any, windows: list[dict]) -> dict:
    nodes, table = _copper(root)
    members = _members(root)
    removed: list[dict] = []
    owner: dict[str, int] = {}
    for index, window in enumerate(windows):
        if (problem := spec_check.problem(window, _WINDOW_SHAPE, f"window {index}")) is not None:
            raise _Refused(problem)
        net, on_layer = window["net"], window["layer"]
        hits = window_hits(nodes, table, window, f"window {index}")
        for node in hits:
            uid = uuid(node)
            if uid in owner:
                raise _Refused(f"segment {uid} lies in two windows ({owner[uid]} and {index})")
            if is_locked(node):
                raise _Refused(f"segment {uid} is locked")
            if uid in members:
                raise _Refused(f"segment {uid} is a group member")
            owner[uid] = index
            removed.append({"uuid": uid, "window": index, "net": net, "layer": on_layer, "start": list(xy(node, "start")), "end": list(xy(node, "end"))})
    gone = set(owner)
    return {"remove": [c["uuid"] for c in removed], "moves": [], "removed": removed, "left_dangling": _left_dangling(nodes, table, removed, gone)}


def _ends_at(nodes: list[Any], point: tuple[float, float]) -> list[tuple[Any, str]]:
    found = [(n, "at") for n in nodes if n.name == "via" and xy(n, "at") == point]
    return found + [(n, t) for n in nodes if n.name != "via" for t in ("start", "end") if xy(n, t) == point]


def _left_dangling(nodes: list[Any], table: dict[int, str], removed: list[dict], gone: set[str]) -> list[dict]:
    """Remaining track ends and vias at a removed segment's end that touch no other remaining track or via of the
    net there afterwards (a via joins all layers). Pads and zones are not read: KiCad's own verdict is
    propose_dangling_copper_removal."""
    out: dict[tuple[str, str], dict] = {}
    for seg in removed:
        rest = [n for n in nodes if uuid(n) not in gone and net_name(n, table) == seg["net"]]
        for point in (tuple(seg["start"]), tuple(seg["end"])):
            here = _ends_at(rest, point)
            for node, tag in here:
                on = layer(node)
                partner = any(
                    other is not node and (node.name == "via" or other.name == "via" or layer(other) == on) for other, _ in here
                )
                if node.name == "via" or on == seg["layer"]:
                    if not partner:
                        out[(uuid(node), tag)] = {"uuid": uuid(node), "kind": node.name, "end": tag, "at": list(point), "net": seg["net"]}
    return sorted(out.values(), key=lambda d: (d["uuid"], d["end"]))


def _plan_moves(root: Any, moves: list[dict]) -> dict:
    nodes, table = _copper(root)
    planned: dict[tuple[str, str], tuple[float, float]] = {}
    listed: list[dict] = []
    for index, move in enumerate(moves):
        if (problem := spec_check.problem(move, _MOVE_SHAPE, f"move {index}")) is not None:
            raise _Refused(problem)
        net, on_layer = move["net"], move["layer"]
        expected, follow = int(move.get("expected", 1)), move.get("follow", False)
        src, dst = _point(move, "from"), _point(move, "to")
        hits: list[tuple[Any, str]] = []
        ours = [n for n in nodes if net_name(n, table) == net]
        # shortcut: any via of the net at `from` joins every layer (its layer span is not read); blind vias would over-join
        via_here = any(n.name == "via" and xy(n, "at") == src for n in ours)
        for node in ours:
            if node.name == "via":
                if follow and xy(node, "at") == src:
                    hits.append((node, "at"))
                continue
            for tag in ("start", "end"):
                if xy(node, tag) == src and (layer(node) == on_layer or (follow and via_here)):
                    if node.name == "arc":
                        raise _Refused(f"move {index}: arc {uuid(node)} ends at {list(src)}; arcs are not moved")
                    hits.append((node, tag))
        if len(hits) != expected:
            raise _Refused(f"move {index} expected {expected} end(s) of {net} at {list(src)} and found {len(hits)}")
        for node, tag in hits:
            key = (uuid(node), tag)
            if key in planned:
                raise _Refused(f"move {index}: the {tag} of {key[0]} is moved twice")
            if is_locked(node):
                raise _Refused(f"move {index}: {node.name} {key[0]} is locked")
            if src != dst:
                planned[key] = dst
                listed.append({"uuid": key[0], "kind": node.name, "end": tag, "from": list(src), "to": list(dst), "move": index})
    by_uuid = {uuid(n): n for n in nodes}
    for uid, _tag in planned:
        node = by_uuid[uid]
        if node.name == "segment":
            ends = [planned.get((uid, t), xy(node, t)) for t in ("start", "end")]
            if ends[0] == ends[1]:
                raise _Refused(f"segment {uid} would have zero length")
    return {"remove": [], "moves": [[u, t, list(p)] for (u, t), p in planned.items()], "moved": listed}


def _apply(root: Any, plan: dict) -> None:
    """Change the parsed board as planned: remove top-level segments and vias by uuid, set coordinate tokens in place, append new vias."""
    gone = set(plan["remove"])
    by_uuid = {uuid(n): n for n in root.children if not n.is_atom and n.name in ("segment", "via", *(("arc",) if plan.get("widths") else ()))}
    if not gone <= set(by_uuid) or not all(u in by_uuid and by_uuid[u].find(tag) is not None for u, tag, _ in plan["moves"]):
        raise checkpoint.Failed("error", "a planned segment or via is missing from the board: nothing was written")
    root.children[:] = [c for c in root.children if c.is_atom or c.name not in ("segment", "via") or uuid(c) not in gone]
    for uid, tag, values in plan["moves"]:
        for index, value in enumerate(values):
            write_layer.set_number(by_uuid[uid].find(tag), index, value)
    if plan.get("add"):
        table = net_table(root)
        for via in plan["add"]:
            node = _via_node(via, table)
            if via.get("locked"):
                track_lock.set_lock(node, True)
            root.children.append(node)


def _via_node(via: dict, table: dict[int, str]) -> Any:
    """A new via (issue 639). A board with a net table (KiCad 9 and older) names the net by its number."""
    numbers = {name: number for number, name in table.items()}
    if table and via["net"] not in numbers:
        raise checkpoint.Failed("error", f"net {via['net']!r} is not in the board's net table: nothing was written")
    num, text, node = write_layer.number, write_layer.string, write_layer.SExp.list
    kind = [] if via["type"] == "through" else [write_layer.symbol(via["type"])]
    return node("via", *kind, node("at", *map(num, via["at"])), node("size", num(via["size_mm"])), node("drill", num(via["drill_mm"])),
                node("layers", *map(text, via["layers"])), node("net", num(numbers[via["net"]]) if table else text(via["net"])),
                node("uuid", text(via["uuid"])))


def _via_read(node: Any, table: dict[int, str]) -> dict:
    """The raw tokens of a via in the form of a planned one, with whatever else the node holds."""
    if node.is_atom or node.name != "via":
        return {"node": write_layer.serialise(node, compact=True)[:80]}
    kinds = [str(c.value) for c in node.children if c.is_atom]
    extra = sorted(c.name for c in node.children if not c.is_atom and c.name not in ("at", "size", "drill", "layers", "net", "uuid", "locked"))
    return {"uuid": uuid(node), "at": list(xy(node, "at")), "net": net_name(node, table), "size_mm": _r(node.find("size").values[0]),
            "drill_mm": _r(node.find("drill").values[0]), "layers": [str(v) for v in raw_geometry.child(node, "layers").values],
            "type": " ".join(kinds) or "through", **({"extra": extra} if extra else {}),
            **({"locked": True} if is_locked(node) else {})}


def _propose(pcb_path: str | Path, output_dir: str | Path | None, specs: Any, what: str, planner: Any) -> dict:
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    return {**_propose_plan(src, output_dir, specs, what, planner), **frame(src)}


def _propose_plan(src: Path, output_dir: str | Path | None, specs: Any, what: str, planner: Any) -> dict:
    if not isinstance(specs, list) or not specs:
        return {"status": "refused", "revision_token": None, "reason": f"give a non-empty list of {what}"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_track_edit")
    problem = checkpoint.output_dir_problem(src, out_dir, what="the track edit")
    if problem:
        return {"status": "error", "reason": problem}
    try:
        root = write_layer.load(src)
        board_copper_layers(root)  # raises where a copper layer cannot be told by its name
        plan = planner(root, specs)
    except _Refused as exc:
        return {"status": "refused", "revision_token": None, "reason": f"{exc}; nothing was written"}
    except RawGeometryError as exc:
        return {"status": "blocked", "revision_token": None, "reason": f"the board cannot be read safely: {exc}"}
    shown = {k: v for k, v in plan.items() if k in ("removed", "moved", "left_dangling")}
    shown |= drawing_contacts(root, plan)
    if not plan["remove"] and not plan["moves"]:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "every end is already at its target", **shown}
    joints = joints_left(src, plan)
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "plan": plan, "joints": joints})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed",
        "collinear_joints": joints,
        "revision_token": token,
        "output_pcb": str(out_dir / src.name),
        "note": "creates a new board revision; the original is untouched. Call confirm_track_edit to apply.",
        **shown,
    }


@checkpoint.reads_before_issue
def propose_track_window_clear(pcb_path: str | Path, windows: list[dict], output_dir: str | Path | None = None) -> dict:
    """Dry run: each window ``{net, layer, x_min, y_min, x_max, y_max, expected}`` lists the top-level segments of
    ``net`` on ``layer`` whose two ends lie inside the rectangle (bounds inclusive); refused unless exactly
    ``expected`` match. Writes nothing."""
    return _propose(pcb_path, output_dir, windows, "windows", _plan_windows)


@checkpoint.reads_before_issue
def propose_track_end_moves(pcb_path: str | Path, moves: list[dict], output_dir: str | Path | None = None) -> dict:
    """Dry run: each move ``{net, layer, from, to, follow=false, expected=1}`` moves the track ends of ``net`` at
    ``from``: without ``follow`` the segment ends on ``layer``, with it every segment end of the net on any layer
    and the net's vias at that point; refused unless exactly ``expected`` match. Writes nothing."""
    return _propose(pcb_path, output_dir, moves, "moves", _plan_moves)


def _write(src: Path, plan: dict, tmp: Path) -> dict:
    tmp_pcb = checkpoint.copy_project(src, tmp, outputs=(f"{src.parent.name}_track_edit",), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    root = write_layer.load(tmp_pcb)
    source = [(n.name if not n.is_atom else None, uuid(n) if not n.is_atom else "", n) for n in write_layer.load(tmp_pcb).children]
    _apply(root, plan)
    write_layer.save(root, tmp_pcb)
    return {"pcb": tmp_pcb, "source": source, "plan": plan}


def _verify(tmp: Path, state: dict) -> dict:
    """Compare the reloaded copy with the source, from the plan alone (not from the in-memory edit)."""
    pcb: Path = state["pcb"]
    name = pcb.name
    plan = state["plan"]
    gone = set(plan["remove"])
    targets = {(u, t): [_r(v) for v in p] for u, t, p in plan["moves"]}
    try:
        fresh_root = write_layer.load(pcb)
        fresh = fresh_root.children
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"CRITICAL: file failed to re-parse: {exc}", [checkpoint.mismatch(name, "board", "a board that parses", str(exc))]) from exc
    kept = [s for s in state["source"] if not (s[0] in ("segment", "via") and s[1] in gone)]
    added = plan.get("add", [])
    problems: list[dict] = []
    if len(kept) + len(added) != len(fresh):
        problems.append(checkpoint.mismatch(name, "top-level nodes", len(kept) + len(added), len(fresh)))
    for want_via, node in zip(added, fresh[len(kept):], strict=False):
        try:
            got_via = _via_read(node, net_table(fresh_root))
        except Exception as exc:  # noqa: BLE001 - what cannot be read back is not verified
            got_via = {"unreadable": str(exc)}
        if got_via != want_via:
            problems.append(checkpoint.mismatch(name, f"via {want_via['uuid']}", want_via, got_via))
    for (_, uid, old), new in zip(kept, fresh, strict=False):
        text = write_layer.serialise
        if old.is_atom or new.is_atom or len(old.children) != len(new.children):
            if text(old, compact=True) != text(new, compact=True):
                problems.append(checkpoint.mismatch(name, uid or str(old.name), text(old, compact=True)[:80], text(new, compact=True)[:80]))
            continue
        for a, b in zip(old.children, new.children, strict=True):
            want = targets.get((uid, a.name)) if not a.is_atom else None
            if want is not None:
                got = [_r(v) for v in b.values] if not b.is_atom and b.name == a.name else None
                if got != want:
                    problems.append(checkpoint.mismatch(name, f"{uid} {a.name}", want, got))
            elif text(a, compact=True) != text(b, compact=True):
                problems.append(checkpoint.mismatch(name, f"{uid or old.name}", text(a, compact=True)[:80], text(b, compact=True)[:80]))
    if problems:
        raise checkpoint.NotVerified("CRITICAL: the board after reload is not exactly the source with the planned edit", problems)
    if plan.get("widths"):
        return {"segments_removed": 0, "ends_moved": 0, "widths_set": len(targets), "changed_uuids": sorted(u for u, _t in targets)}
    if "add" not in plan:
        return {"segments_removed": len(gone), "ends_moved": len(targets)}
    return {"segments_removed": 0, "ends_moved": 0, "vias_added": len(added), "vias_removed": len(gone), "vias_moved": len(targets),
            "added_uuids": [v["uuid"] for v in added], "moved_uuids": sorted(u for u, _t in targets)}


def confirm_track_edit(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal of propose_track_window_clear, propose_track_end_moves, propose_bundle_pitch, propose_via_edits or propose_track_width_edits onto a new revision, verified first."""
    return {**_confirm(Path(pcb_path), revision_token), **frame(Path(pcb_path))}


def _confirm(src: Path, revision_token: str) -> dict:
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the track edit")
    if problem:
        return {"status": "error", "reason": problem}
    off: list[str] = []
    if entry["plan"].get("widths"):  # its proposal names them (issue 784); the other proposals judge no DRC findings
        from boardproof.track_width_edit import propose_track_width_edits  # which imports this module

        off = drc_compare.checks_off(src, **propose_track_width_edits.judges)
    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=lambda tmp: _write(src, entry["plan"], tmp),
        verify=_verify,
        success="edited",
        before_verified="track edit failed before a revision was verified",
        note=_KEPT,
    )
    if built["status"] == "edited":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["look"] = LOOK_NOTE
        if "joints" in entry:
            built["collinear_joints"] = entry["joints"]
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
        if entry["plan"].get("widths"):
            built["refill_needed"] = entry["plan"]["refill_needed"]
            if built["refill_needed"]:
                built["note"] = f"{REFILL_NOTE} {built['note']}"
    return {**built, "checks_off": off} if off else built
