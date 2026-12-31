"""Merge collinear track joints and remove duplicate tracks (propose/confirm; GitHub issue 304).

Read from the raw ``(start)``, ``(end)``, ``(width)``, ``(layer)`` and ``(net)`` tokens of the board's top-level
``(segment ...)`` nodes, never from a ``kicad_tools`` convenience property. Two kinds of change:

* ``duplicate``: segments of one net, layer and width with the same two ends (either order). The first in file
  order stays, the others go. All coordinates and widths are compared as integer nanometres, as KiCad stores them
  (``_nm``: the token times 1e6, rounded half away from zero).
* ``collinear``: a joint where exactly two segment ends of one net and layer meet (no third segment end, no via,
  no arc end, no pad copper on that layer), both of one width, and the joint lies on the straight line between
  the two far ends exactly (integer cross product 0, no tolerance) and between them. A chain of such joints becomes one segment: the
  first segment of the chain in file order keeps its uuid and gets the chain's two free ends; the others go.

Left alone and listed in ``not_checked``: an arc (its ends block a joint), a joint a pad of a shape
``raw_geometry.pad_covers`` cannot prove may cover, locked tracks and group members (never changed). An unreadable track, via or arc blocks the
whole proposal (a joint next to it cannot be proven free).

Self-check: the written copy is parsed again and must equal, node for node, the planned tree; every segment end
point per net and layer must already have been one before; a second kicad-cli DRC run must show no unconnected pair that
opened (``net_groups``: a pair that closes does not make up for it) and no
more dangling tracks. Exactness (no tolerance parameter) is an owner decision of 2026-12-04: KiCad joins tracks by
copper overlap, so straightening a bend within a looser tolerance moves copper and can change connectivity.

Test seam ``drc`` is a keyword of the Python functions only; the tool layer must not expose it.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

from boardproof import checkpoint, drc_compare, net_groups, raw_geometry, write_layer
from boardproof.dangling_copper import _drc, net_of_uuids, _uuid
from boardproof.placement_anchor import is_locked
from boardproof.raw_geometry import RawGeometryError

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_track_cleanup"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_OUT_SUFFIX = "_tracks_cleaned"
ZERO_LENGTH_MM = 1e-3

CLEANUP_SENTENCE = (
    "Coordinates are compared in integer nanometres, as KiCad stores them. A duplicate is a track of the same net, "
    "layer and width with the same two ends as an earlier one: the extras go. "
    "A collinear joint is a point where exactly two track ends of one net, layer and width meet with no via, arc end, "
    "third track end or pad copper on that layer there, and the joint lies exactly on the straight line between the "
    "two far ends (no tolerance) and between them: a chain of such joints becomes one track (the first in file "
    "order keeps its uuid). Arcs, locked tracks, group members and joints near a pad whose outline cannot be proven "
    "are left alone and listed in not_checked; an unreadable track, via or arc blocks the proposal."
)

Point = tuple[float, float]


def _nm(v: float) -> int:
    """A token in mm as KiCad stores it: the parser multiplies the double by 1e6 and rounds half away from zero
    (``KiROUND`` in ``PCB_IO_KICAD_SEXPR_PARSER::parseBoardUnits``)."""
    x = v * 1_000_000
    return int(math.floor(x + 0.5)) if x >= 0 else -int(math.floor(-x + 0.5))


def _key(p: Point) -> tuple[int, int]:
    return _nm(p[0]), _nm(p[1])


def _collinear_between(joint: Point, a: Point, b: Point) -> bool:
    """Exact, in integer nm: the joint lies on the line a-b (cross product 0) and strictly between a and b."""
    (jx, jy), (ax, ay), (bx, by) = _key(joint), _key(a), _key(b)
    cross = (bx - ax) * (jy - ay) - (by - ay) * (jx - ax)
    return cross == 0 and (ax - jx) * (bx - jx) + (ay - jy) * (by - jy) < 0


def _pt(node: Any, name: str) -> Point:
    child = node.find(name)
    if child is None or len(child.values) < 2:
        raise RawGeometryError(f"no ({name} x y)")
    return raw_geometry.num(child.values[0], name), raw_geometry.num(child.values[1], name)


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


_FIXED = {"locked": "a locked track", "group member": "a group member"}  # why the cleanup leaves an item alone


def _plan(root: Any) -> dict:
    """Pure: the duplicates and the collinear chains of a parsed board. Raises RawGeometryError on anything unread."""
    table = raw_geometry.net_table(root)
    copper = {name for name, _user in (raw_geometry.board_copper_layers(root) or ())}
    if not copper:
        raise RawGeometryError("the board has no (layers ...) table, so its copper layers are unknown")
    pads = raw_geometry.PadIndex([p for fp in raw_geometry.read_footprints(root) for p in fp.pads])
    members = _members(root)
    segs: list[dict] = []
    stops: set[tuple[str, Point]] = set()  # (layer or "*", key): via or arc end; blocks a joint
    not_checked: list[dict] = []
    seen_uuids: set[str] = set()
    for order, node in enumerate(root.children):
        if node.is_atom or node.name not in ("segment", "arc", "via"):
            continue
        uid = _uuid(node)
        if not uid or uid in seen_uuids:
            raise RawGeometryError(f"a {node.name} has no uuid or shares it with another item")
        seen_uuids.add(uid)
        net = raw_geometry.net_name(node, table)
        if node.name == "via":
            stops.add(("*", _key(_pt(node, "at"))))
            continue
        layer_node = node.find("layer")
        layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
        if layer not in copper:
            raise RawGeometryError(f"{node.name} {uid}: layer {layer!r} is not a copper layer of the board")
        a, b = _pt(node, "start"), _pt(node, "end")
        if node.name == "arc":
            _pt(node, "mid")
            stops.update(((layer, _key(a)), (layer, _key(b))))
            not_checked.append({"uuid": uid, "net": net, "layer": layer, "reason": "an arc is not analysed"})
            continue
        width_node = node.find("width")
        if width_node is None or not width_node.values:
            raise RawGeometryError(f"segment {uid}: no (width ...)")
        width = raw_geometry.num(width_node.values[0], "width")
        fixed = "locked" if is_locked(node) else "group member" if uid in members else ""
        if fixed:
            not_checked.append({"uuid": uid, "net": net, "layer": layer, "reason": f"it is a {fixed}" if fixed != "locked" else "it is locked"})
        segs.append({"i": len(segs), "order": order, "uuid": uid, "net": net, "layer": layer, "width": width,
                     "start": a, "end": b, "fixed": fixed})

    # duplicates: same net, layer, width and unordered ends; the first in file order stays
    removed: set[int] = set()
    duplicates: list[dict] = []
    fixed_duplicates: list[dict] = []
    first: dict[tuple, dict] = {}
    for s in segs:
        k = (s["net"], s["layer"], _nm(s["width"]), frozenset((_key(s["start"]), _key(s["end"]))))
        keep = first.setdefault(k, s)
        if keep is s:
            continue
        row = {"uuid": s["uuid"], "kept": keep["uuid"], "net": s["net"], "layer": s["layer"],
               "start": list(s["start"]), "end": list(s["end"]), "width": s["width"]}
        if s["fixed"]:  # a locked or grouped copy stays (already in not_checked)
            fixed_duplicates.append(row | {"not_merged": _FIXED[s["fixed"]]})
            continue
        removed.add(s["i"])
        duplicates.append(row)

    live = [s for s in segs if s["i"] not in removed]
    ends: dict[tuple[str, str, Point], list[tuple[dict, Point]]] = {}
    for s in live:
        ends.setdefault((s["net"], s["layer"], _key(s["start"])), []).append((s, s["end"]))
        ends.setdefault((s["net"], s["layer"], _key(s["end"])), []).append((s, s["start"]))
    any_layer_ends: dict[tuple[str, Point], int] = {}  # another net's end at the joint is a third item too
    for (_net, layer, key), items in ends.items():
        any_layer_ends[(layer, key)] = any_layer_ends.get((layer, key), 0) + len(items)

    link: dict[int, list[tuple[int, Point]]] = {}  # segment -> [(other segment, joint point)]
    found_joints: list[dict] = []  # every merged joint, and every one a pad leaves unproven
    for (net, layer, key), items in sorted(ends.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])):
        if len(items) != 2:
            continue  # this net has one end here (a free end, or another net's end meets it) or a branch
        if any_layer_ends[(layer, key)] != 2:
            continue  # another net's track end is a third item at the joint
        (s, far_s), (t, far_t) = items
        if s is t or s["width"] != t["width"]:
            continue
        if ("*", key) in stops or (layer, key) in stops:
            continue
        joint = s["start"] if _key(s["start"]) == key else s["end"]
        if math.dist(far_s, far_t) < ZERO_LENGTH_MM or not _collinear_between(joint, far_s, far_t):
            continue  # not exactly on the line in integer nm, or a fold-back
        covered = raw_geometry.pads_cover(pads, layer, joint)
        fixed = s["fixed"] or t["fixed"]
        if covered is None and not fixed:
            not_checked.append({"net": net, "layer": layer, "at": list(joint),
                                "reason": "a pad whose copper there cannot be proven may cover the joint"})
        if covered is not True:
            found_joints.append({"net": net, "layer": layer, "at": list(joint), "uuids": sorted((s["uuid"], t["uuid"])),
                           "proven": covered is False, **({"not_merged": _FIXED[fixed]} if fixed else {})})
        if covered is not False or fixed:
            continue
        link.setdefault(s["i"], []).append((t["i"], joint))
        link.setdefault(t["i"], []).append((s["i"], joint))

    by_i = {s["i"]: s for s in live}
    done: set[int] = set()
    merges: list[dict] = []
    for s in live:
        if s["i"] in done or len(link.get(s["i"], [])) != 1:
            continue  # start each chain at a segment with one merged joint
        chain = [s["i"]]
        joints: list[Point] = []
        prev, cur = None, s["i"]
        while True:
            nxt = [(o, p) for o, p in link.get(cur, []) if o != prev]
            if not nxt:
                break
            prev, (cur, p) = cur, nxt[0]
            chain.append(cur)
            joints.append(p)
        done.update(chain)
        head, tail = by_i[chain[0]], by_i[chain[-1]]
        joint0, joint1 = joints[0], joints[-1]
        a = head["end"] if _key(head["start"]) == _key(joint0) else head["start"]
        b = tail["end"] if _key(tail["start"]) == _key(joint1) else tail["start"]
        # no drift check: every joint is exactly on its neighbours' line in integer nm, so the whole chain is one line
        kept = min((by_i[i] for i in chain), key=lambda x: x["order"])
        merges.append({"kept": kept["uuid"], "removed": sorted(by_i[i]["uuid"] for i in chain if i != kept["i"]),
                       "net": head["net"], "layer": head["layer"], "width": head["width"],
                       "start": list(a), "end": list(b), "pieces": len(chain)})
    merges.sort(key=lambda m: (m["net"], m["layer"], m["kept"]))
    duplicates.sort(key=lambda d: (d["net"], d["layer"], d["uuid"]))
    return {"duplicates": duplicates, "merges": merges, "not_checked": not_checked, "segments": len(segs),
            "joints": found_joints, "fixed_duplicates": fixed_duplicates}


JOINTS_SENTENCE = (
    "A collinear joint is a point where two track ends of one net, layer and width meet on one straight line with no "
    "via, arc end or third track end there (pad copper at the point makes it none); propose_track_cleanup merges it "
    "unless a track there is locked or a group member. status incomplete: the board could not be read, or a pad whose "
    "copper cannot be judged may cover a joint (listed in unproven); no list or count then means none were proven, not "
    "that there are none."
)


def joints(root: Any) -> dict[tuple, dict]:
    """The joints of ``_plan``, keyed by net, layer, position (integer nm) and the two uuids. Raises on anything unread."""
    return {(j["net"], j["layer"], _key(j["at"]), tuple(j["uuids"])): j for j in _plan(root)["joints"]}


def place(joint: dict) -> dict:
    return {k: v for k, v in joint.items() if k != "proven"}


def joint_field(found: dict[tuple, dict] | None, note: str, reason: str = "") -> dict:
    """The ``collinear_joints`` field. ``found`` None: nothing could be read (``reason``)."""
    if found is None:
        return {"status": "incomplete", "reason": reason}
    rows = [found[k] for k in sorted(found)]
    places = [place(j) for j in rows if j["proven"]]
    unproven = [place(j) for j in rows if not j["proven"]]
    if not unproven:
        return {"status": "complete", "count": len(places), "places": places, "note": note}
    shown = {"count": len(places), "places": places} if places else {}
    return {"status": "incomplete", **shown, "unproven": unproven,
            "reason": "a pad whose copper cannot be judged may cover the joint(s) in unproven", "note": note}


def _signature(plan: dict) -> list:
    return [sorted(d["uuid"] for d in plan["duplicates"]),
            [(m["kept"], m["removed"], m["start"], m["end"]) for m in plan["merges"]]]


def _apply(root: Any, plan: dict) -> None:
    """Change the parsed tree (write layer, low-level nodes only): drop removed segments, give kept ones new ends."""
    gone = {d["uuid"] for d in plan["duplicates"]} | {u for m in plan["merges"] for u in m["removed"]}
    ends = {m["kept"]: (m["start"], m["end"]) for m in plan["merges"]}
    found = 0
    keep: list[Any] = []
    for node in root.children:
        if not node.is_atom and node.name == "segment" and _uuid(node) in gone:
            found += 1
            continue
        if not node.is_atom and node.name == "segment" and _uuid(node) in ends:
            a, b = ends[_uuid(node)]
            for name, p in (("start", a), ("end", b)):
                child = node.find(name)
                write_layer.set_number(child, 0, p[0])
                write_layer.set_number(child, 1, p[1])
        keep.append(node)
    if found != len(gone):  # defensive: the plan was made on this same parsed tree, so this cannot fire today
        raise checkpoint.Failed("error", f"expected to remove {len(gone)} segment(s) and found {found}: nothing was written")
    root.children[:] = keep


def _dangling(report: dict, pcb: Path, root: Any, kept_as: dict[str, str]) -> dict:
    """The ``track_dangling`` findings for ``drc_compare.new_findings``. A track that goes (``kept_as``) counts as the one that takes
    its copper over, so a dangling end that stays is not new and another one is."""
    def survivor(uid: Any) -> Any:
        while uid in kept_as and not drc_compare.shared_uuid(root, uid):
            uid = kept_as[uid]
        return uid

    found = report.get("violations")
    if isinstance(found, list):
        report = report | {"violations": [v | {"items": [i | {"uuid": survivor(i.get("uuid"))} for i in v["items"]]}
                                          if isinstance(v, dict) and v.get("type") == "track_dangling" and isinstance(v.get("items"), list) else v for v in found]}
    return drc_compare.judged_run(report, pcb, root, kinds=("track_dangling",), by_uuid=True)


def _segment_ends(root: Any) -> set[tuple[str, str, Point]]:
    table = raw_geometry.net_table(root)
    out: set[tuple[str, str, Point]] = set()
    for node in root.children:
        if not node.is_atom and node.name == "segment":
            layer = str(node.find("layer").values[0])
            net = raw_geometry.net_name(node, table)
            out.update((net, layer, _key(_pt(node, n))) for n in ("start", "end"))
    return out


@drc_compare.names_checks_off(kinds=("track_dangling",), rules=())
@checkpoint.reads_before_issue
def propose_track_cleanup(pcb_path: str | Path, output_dir: str | Path | None = None) -> dict:
    """Dry run: lists each duplicate that would go and each collinear chain that would become one track. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, _OUT_SUFFIX)
    problem = checkpoint.output_dir_problem(src, out_dir, what="the track cleanup")
    if problem:
        return {"status": "error", "reason": problem}
    try:
        plan = _plan(write_layer.load(src))
    except RawGeometryError as exc:
        return {"status": "blocked", "revision_token": None, "reason": f"the board cannot be read safely: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"could not plan the cleanup: {exc}"}
    base = {"duplicates": plan["duplicates"], "merges": plan["merges"], "not_checked": plan["not_checked"],
            "summary": {"segments": plan["segments"], "duplicates": len(plan["duplicates"]), "merges": len(plan["merges"]),
                        "segments_removed": len(plan["duplicates"]) + sum(len(m["removed"]) for m in plan["merges"]),
                        "not_checked": len(plan["not_checked"])}}
    if not plan["duplicates"] and not plan["merges"]:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "no duplicate track and no collinear joint to merge", **base}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "signature": _signature(plan)})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
            "note": "creates a new board revision; the original is untouched. Call confirm_track_cleanup to apply.", **base}


def _write(src: Path, entry: dict, tmp: Path, drc: Any) -> dict:
    tmp_pcb = checkpoint.copy_project(src, tmp, outputs=(f"{src.parent.name}{_OUT_SUFFIX}",),
                                      skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    root = write_layer.load(tmp_pcb)
    try:
        plan = _plan(root)  # against the copy: one consistent snapshot
    except RawGeometryError as exc:
        raise checkpoint.Failed("blocked", f"the board cannot be read safely: {exc}") from exc
    if _signature(plan) != entry["signature"]:
        raise checkpoint.Failed("error", _DRIFT, note="nothing was written; the proposal is stale and its revision_token is spent", stale=True)
    refill = any(n.name == "zone" for n in root.children if not n.is_atom)
    report = _drc(drc, tmp_pcb, refill)
    before = net_groups.open_links(report, tmp_pcb, root, refill)
    kept_as = {d["uuid"]: d["kept"] for d in plan["duplicates"]} | {u: m["kept"] for m in plan["merges"] for u in m["removed"]}
    dangling = _dangling(report, tmp_pcb, root, kept_as)
    ends_before = _segment_ends(root)
    _apply(root, plan)
    expected = [write_layer.serialise(n, compact=True) for n in root.children]
    write_layer.save(root, tmp_pcb)
    return {"pcb": tmp_pcb, "expected": expected, "before": before, "dangling": dangling, "ends": ends_before,
            "refill": refill, "drc": drc, "plan": plan}


def _verify(tmp: Path, state: dict) -> dict:
    """From a fresh parse and a fresh DRC run of the saved file: the board is exactly the planned tree, no segment end
    is new, no unconnected pair opened (``net_groups``) and no more tracks dangle."""
    pcb: Path = state["pcb"]
    name = pcb.name
    try:
        fresh = write_layer.load(pcb)
        net_of_uuids(fresh, raw_geometry.net_table(fresh))  # an unknown net form raises here
        ends = _segment_ends(fresh)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"CRITICAL: file failed to re-parse: {exc}",
                                     [checkpoint.mismatch(name, "board", "a board that parses", str(exc))]) from exc
    got = [write_layer.serialise(n, compact=True) for n in fresh.children]
    if got != state["expected"]:
        raise checkpoint.NotVerified("CRITICAL: the board after reload is not exactly the planned cleanup",
                                     [checkpoint.mismatch(name, "top-level nodes", len(state["expected"]), len(got))])
    new_ends = sorted(ends - state["ends"])
    if new_ends:
        raise checkpoint.NotVerified(f"CRITICAL: {len(new_ends)} track end point(s) are new after the cleanup",
                                     [checkpoint.mismatch(name, f"track end on {n} {la}", "absent before", list(p)) for n, la, p in new_ends])
    try:
        report = _drc(state["drc"], pcb, state["refill"])
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"the connectivity check could not run on the written copy: {exc}",
                                     [checkpoint.mismatch(name, "kicad-cli DRC", "a report", str(exc))]) from exc
    after = net_groups.open_links(report, pcb, fresh, state["refill"])
    net_groups.refuse_opened(state["before"], after, name)
    new = drc_compare.new_findings(state["dangling"], _dangling(report, pcb, fresh, {}), name)
    if new:
        raise checkpoint.NotVerified(f"CRITICAL: {drc_compare.new_finding_reason(new, 'track(s) dangle that did not before the cleanup')}",
                                     drc_compare.new_finding_mismatches(new, name))
    plan = state["plan"]
    return {"duplicates_removed": len(plan["duplicates"]), "merges": len(plan["merges"]),
            "segments_removed": len(plan["duplicates"]) + sum(len(m["removed"]) for m in plan["merges"]),
            "unconnected_after": sum(g.links for g in after.values())}


@drc_compare.names_checks_off(kinds=("track_dangling",), rules=())
def confirm_track_cleanup(pcb_path: str | Path, revision_token: str, *, drc: Any = None) -> dict:
    """Apply a proposal onto a new revision, reload it, run DRC on it and verify before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the track cleanup")
    if problem:
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(out_dir, source_pcb=src, write=lambda tmp: _write(src, entry, tmp, drc), verify=_verify,
                                      success="cleaned", before_verified="track cleanup failed before a revision was verified", note=_KEPT)
    if built.get("stale") or built["status"] == "cleaned":
        _PENDING.spend(revision_token)
    if built["status"] == "cleaned":
        built["output_pcb"] = str(out_dir / src.name)
        built["verified"] = "reloaded from disk: exactly the planned tree, no new track end, no new unconnected pair, no more dangling tracks"
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
    return built
