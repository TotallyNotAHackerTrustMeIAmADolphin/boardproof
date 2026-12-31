"""Move a via that lies outside its net's stored zone fill into the fill (propose/confirm; GitHub issue 411).

A sibling of ``propose_dangling_copper_removal``: that pair only removes copper and its self-check requires every
other node to stay byte-equal, which a refill breaks, so the move is its own checkpointed pair (the issue allows it).

Propose: a via is listed when its net has a zone on a copper layer the via spans and the via's centre lies outside the
STORED fill of that net on such a layer. The new position is the raster point (0.1 mm, aligned to the fill's bounding
box; its fill membership re-checked against the real polygons) nearest the via that lies inside the
same-net stored fill on every zone layer the via spans and keeps the via radius plus the zone clearance plus
``zone_islands.DEFAULT_MARGIN_MM`` from all foreign copper on every layer it spans; this is the via-point rule of
``zone_islands`` (its ``_Scene`` reads every copper item from raw tokens). A via a track ends on is not moved (the
track would be cut off); a via with no legal point is listed in ``no_point`` with its reason. A zone without stored
fill on a layer the via spans makes the via ``incomplete`` (P9), never ``nothing_to_do``. Locked vias are listed with
``locked: true`` and are moved only when the confirm names them in ``move_locked``.

A new point also keeps the board's clearances, the hole to hole distance, the board edge (where the outline is understood)
and every rule area that forbids something, to the board and to the other proposed moves (``testpoint_placement._Board``).

Confirm: copies the project, refills the unchanged copy (baseline: kicad-cli DRC), sets each via's raw ``(at)`` through
the write layer, refills, reloads and refuses (nothing written) unless every moved via reads back at its planned
point, its centre lies inside the same-net stored fill on every zone layer it spans, no new error-level DRC finding
appears and no unconnected item opened (``net_groups``).

Test seams ``fill`` and ``drc`` are keywords of the Python functions only; the tool layer must not expose them.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

from boardproof import checkpoint, drc_compare, edge_loops, kicad_cli, net_groups, raw_geometry, rule_files, write_layer, zone_islands
from boardproof import testpoint_placement as tpp
from boardproof.copper_path_check import node_num, node_xy
from boardproof.placement_anchor import is_locked
from boardproof.pad_stitching_vias import _via_item
from boardproof.stitching_vias import _measure, shared_uuid_refusal_of

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_via_fill_moves"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_OUT_SUFFIX = "_vias_moved"
_GRID = 0.1
_CHUNK = 256  # raster points judged at a time, nearest first
_NEAREST = 20000  # raster points judged per via, at most

MOVE_SENTENCE = (
    "A via is listed when its net has a zone on a layer the via spans and the via's centre lies outside that net's "
    "STORED fill there (refill first; a zone with no stored fill on such a layer makes the result incomplete). The "
    "proposed point is the nearest point of a 0.1 mm search raster (aligned to the fill, not to the board origin) that "
    "lies inside the same-net stored fill polygons on every zone layer the via spans and keeps the via radius plus the "
    "zone clearance plus 0.25 mm from all foreign copper, measured on that raster (about one cell). It also keeps "
    "the board's clearances, the hole to hole distance to every hole, the board edge (where the outline is understood) and every rule area that forbids "
    "something, to the board as it is and to the other proposed moves (their old places stay taken, so any of them may "
    "be left out); the confirm's DRC run is the check of all of it. A board with items that share a uuid and a DRC error "
    "naming one gives no proposal. A via a track ends on (an end within the via radius), or "
    "with no such point, is listed in no_point with the reason. Locked vias are moved only when the confirm names them "
    "in move_locked."
)


def _inside(p: tuple[float, float], rings: list[list[tuple[float, float]]]) -> bool:
    return any(edge_loops.point_in_ring(p, r) for r in rings)


def _far(board: Any, points: Any, size: float) -> set[str]:
    """Keys of the items too far from every point to matter for a via of ``size``, so that the search leaves them out (the
    margin of ``pad_stitching_vias``: more than any clearance the rules can ask for)."""
    margin = size / 2 + board.reach + board.hole_to_hole + 1.0
    (x0, y0), (x1, y1) = points.min(axis=0) - margin, points.max(axis=0) + margin

    def far(core: Any, r: float) -> bool:
        a, b, c, d = core.bounds
        return a - r > x1 or c + r < x0 or b - r > y1 or d + r < y0

    return {key for key, item in board.items.items() if all(far(core, r) for _layer, core, r in [*item.shapes, *item.holes])}


def _plan(pcb: Path) -> dict:
    import numpy as np
    from PIL import Image, ImageDraw
    from scipy import ndimage

    root = write_layer.load(pcb)
    board = raw_geometry.copper_stack(root)
    if not board:
        raise raw_geometry.RawGeometryError("the board has no (layers ...) table")
    scene = zone_islands._Scene(root, board)
    table = raw_geometry.net_table(root)
    ends: list[tuple[str, float, float]] = []
    for node in root.children:
        if not node.is_atom and node.name in ("segment", "arc"):
            net = raw_geometry.net_name(node, table)
            ends += [(net, x, y) for x, y in (node_xy(node, "start"), node_xy(node, "end"))]
    moves, no_point, incomplete = [], [], []
    copper = None  # the board's rules and every item, read only when a via has to move
    keys: dict[int, str] = {}
    for node in root.children:
        if node.is_atom or node.name != "via":
            continue
        net = raw_geometry.net_name(node, table)
        names = [str(v) for v in raw_geometry.child(node, "layers").values]
        lo, hi = sorted(board.index(n) for n in (names[0], names[-1]))
        span = board[lo: hi + 1]
        gone = raw_geometry.drilled_out(node, board)  # a fill keeps off the via there
        zones = [(n, g) for n, g in scene.zones if g.net == net and not g.keepout]
        zone_layers = [lay for lay in span if lay not in gone and any(lay in raw_geometry.zone_copper_layers(g.layers, board) for _n, g in zones)]
        if not zone_layers:
            continue
        x, y = node_xy(node, "at")
        row = {"uuid": raw_geometry.direct_uuid(node), "net": net, "at": [x, y], "layers": names, "locked": is_locked(node)}
        if raw_geometry.post_machined(node):  # a fill keeps off it on layers that are not read here
            incomplete.append(row | {"reason": "it is counterbored or countersunk: the layers a zone can still join it on are not read"})
            continue
        unfilled = [lay for lay in zone_layers if not any(la == lay and n == net for la, n, _r in scene.fills)]
        if unfilled:
            incomplete.append(row | {"reason": f"zone of {net} with no stored fill on {', '.join(unfilled)}: refill the zones first"})
            continue
        fills = {lay: [r for la, n, r in scene.fills if la == lay and n == net] for lay in zone_layers}
        if all(_inside((x, y), fills[lay]) for lay in zone_layers):
            continue
        radius = node_num(node, "size") / 2
        if any(n == net and math.hypot(ex - x, ey - y) <= radius for n, ex, ey in ends):  # an end anywhere on the via's copper
            no_point.append(row | {"reason": "a track ends on it; moving the via alone would cut the track off"})
            continue
        pts = [p for rings in fills.values() for r in rings for p in r] + [(x, y)]
        x0, y0 = min(p[0] for p in pts) - 2, min(p[1] for p in pts) - 2
        w, h = int((max(p[0] for p in pts) + 2 - x0) / _GRID) + 1, int((max(p[1] for p in pts) + 2 - y0) / _GRID) + 1

        def draw(shapes: list, x0: float = x0, y0: float = y0, w: int = w, h: int = h) -> Any:
            img = Image.new("1", (w, h), 0)
            d = ImageDraw.Draw(img)
            for s in shapes:
                px = [((a - x0) / _GRID, (b - y0) / _GRID) for a, b in s[1]]
                if s[0] == "poly":
                    d.polygon(px, fill=1)
                else:
                    d.line(px, fill=1, width=max(1, round(s[2] / _GRID)), joint="curve")
            return np.asarray(img, dtype=bool)

        reach = node_num(node, "size") / 2 + max(zone_islands._zone_clearance(n) for n, _g in zones) + zone_islands.DEFAULT_MARGIN_MM
        ok = np.ones((h, w), dtype=bool)
        for lay in span:
            foreign = draw([s for la, n, s in scene.items if la == lay and n != net] + [("poly", r) for la, n, r in scene.fills if la == lay and n != net])
            ok &= ndimage.distance_transform_edt(~foreign) * _GRID >= reach if foreign.any() else True
            if lay in fills:
                ok &= draw([("poly", r) for r in fills[lay]])
        if not ok.any():
            no_point.append(row | {"reason": "no point inside the same-net fill on every zone layer it spans keeps clearance to foreign copper"})
            continue
        rows, cols = np.nonzero(ok)
        cx, cy = x0 + cols * _GRID, y0 + rows * _GRID  # PIL draws pixel i at coordinate i, so the cell's point is x0 + i * grid
        if copper is None:
            copper = tpp._Board(pcb, root, courtyards=False, need_outline=False)
            keys = {id(item.node): key for key, item in copper.items.items()}
        size, drill = node_num(node, "size"), node_num(node, "drill")
        item = _via_item("moved via", {"net": net, "x": 0.0, "y": 0.0, "size": size, "drill": drill}, span)
        order = np.argsort((cx - x) ** 2 + (cy - y) ** 2, kind="stable")[:_NEAREST]
        to, inside = None, False
        far = _far(copper, np.stack([cx[order], cy[order]], axis=1), size) | {keys[id(node)]}
        for start in range(0, len(order), _CHUNK):
            some = order[start: start + _CHUNK]
            points = np.round(np.stack([cx[some], cy[some]], axis=1), 3)
            blocked = copper.copper_blocked(item, points, far, same_net=False)[0]
            for p, taken in zip(points.tolist(), blocked, strict=True):
                if all(_inside(tuple(p), fills[lay]) for lay in zone_layers):  # the raster's pick, checked against the real polygons
                    inside = True
                    if not taken:
                        to = p
                        break
            if to is not None:
                break
        if to is None:
            why = "lies outside the same-net fill polygons on a zone layer"
            if inside:
                why += " or comes too close to a hole, to other copper, to the board edge or into a rule area (the other proposed moves count)"
            no_point.append(row | {"reason": f"each of the {len(order)} grid points tried, nearest first, {why}"})
            continue
        planned = _via_item(f"planned move {len(moves)}", {"net": net, "x": to[0], "y": to[1], "size": size, "drill": drill}, span)
        copper.items[planned.uuid] = planned
        moves.append(row | {"to": to, "distance_mm": round(math.hypot(to[0] - x, to[1] - y), 3)})
    edge = {}
    if copper is not None and copper.no_outline:
        edge = {"edge_not_judged": f"the distance to the board edge was not judged here, the confirm's DRC judges it: {copper.no_outline}"}
    return {"moves": moves, "no_point": no_point, "incomplete": incomplete, "unreadable": scene.reasons} | edge


@drc_compare.names_checks_off(links=True, judged=("via_dangling",))
@checkpoint.reads_before_issue
def propose_via_fill_moves(pcb_path: str | Path, output_dir: str | Path | None = None) -> dict:
    """Dry run: each via outside its net's stored fill with the point it would move to. Writes nothing."""
    src = Path(pcb_path)
    if refused := rule_files.refusal(src, "moving vias into the fill (it refills and saves the zones)"):
        return {**refused, "revision_token": None}
    if not src.is_file():
        return {"status": "error", "reason": f"file not found: {pcb_path}"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, _OUT_SUFFIX)
    problem = checkpoint.output_dir_problem(src, out_dir, what="the via move")
    if problem:
        return {"status": "error", "reason": problem}
    try:
        plan = _plan(src)
    except Exception as exc:  # noqa: BLE001 - the message names the token
        return {"status": "incomplete", "revision_token": None, "reason": f"could not read the board: {exc}"}
    if not plan["moves"]:
        status = "incomplete" if plan["incomplete"] or plan["unreadable"] else "nothing_to_do"
        return {"status": status, "revision_token": None, "reason": "no via outside its fill with a legal point", **plan}
    try:
        if refused := shared_uuid_refusal_of(src):
            return {**refused, **plan}
    except Exception as exc:  # noqa: BLE001 - a check that cannot run gives no proposal
        return {"status": "incomplete", "revision_token": None, "reason": f"no proposal: the board holds items that share a uuid, and the check "
                                                                         f"of them could not run: {exc}", **plan}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "moves": plan["moves"]})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "revision_token": None, "reason": str(exc)}
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
            "note": "creates a new board revision; the original is untouched. Call confirm_via_fill_moves to apply "
                    "(name locked vias in move_locked).", **plan}


def _write(src: Path, moves: list[dict], tmp: Path, fill: Any, drc: Any) -> dict:
    pcb = checkpoint.copy_project(src, tmp, outputs=(f"{src.parent.name}{_OUT_SUFFIX}",), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    refill = fill or kicad_cli.refill_and_save
    refill(pcb)  # the baseline: KiCad's own refill of the unchanged copy
    before = _measure(pcb, drc)
    root = write_layer.load(pcb)
    vias = {raw_geometry.direct_uuid(n): n for n in root.children if not n.is_atom and n.name == "via"}
    for m in moves:
        node = vias.get(m["uuid"])
        if node is None or list(node_xy(node, "at")) != m["at"]:
            raise checkpoint.Failed("error", f"via {m['uuid']} is not where the proposal found it: nothing was written")
        at = node.find("at")
        write_layer.set_number(at, 0, m["to"][0])
        write_layer.set_number(at, 1, m["to"][1])
    write_layer.save(root, pcb)
    refill(pcb)
    return {"pcb": pcb, "before": before, "moves": moves, "drc": drc}


def _verify(tmp: Path, state: dict) -> dict:
    pcb: Path = state["pcb"]
    name = pcb.name
    mm = checkpoint.mismatch
    try:
        fresh = write_layer.load(pcb)
        board = raw_geometry.copper_stack(fresh)
        scene = zone_islands._Scene(fresh, board)
        table = raw_geometry.net_table(fresh)
        vias = {raw_geometry.direct_uuid(n): n for n in fresh.children if not n.is_atom and n.name == "via"}
        wrong = []
        for m in state["moves"]:
            node = vias.get(m["uuid"])
            got = list(node_xy(node, "at")) if node is not None else None
            if got != m["to"]:
                wrong.append(mm(name, f"via {m['uuid']} position", m["to"], got))
                continue
            net = raw_geometry.net_name(node, table)
            zone_layers = {lay for z, g in scene.zones if g.net == net and not g.keepout for lay in raw_geometry.zone_copper_layers(g.layers, board)}
            lo, hi = sorted(board.index(n) for n in (m["layers"][0], m["layers"][-1]))
            gone = raw_geometry.drilled_out(node, board)
            for lay in [la for la in board[lo: hi + 1] if la in zone_layers - gone]:
                if not _inside(tuple(m["to"]), [r for la, n, r in scene.fills if la == lay and n == net]):
                    wrong.append(mm(name, f"via {m['uuid']} on {lay}", "inside the stored fill of its net", "outside"))
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"CRITICAL: the written board failed to re-read: {exc}", [mm(name, "board", "a board that parses", str(exc))]) from exc
    if wrong:
        raise checkpoint.NotVerified(f"CRITICAL: {len(wrong)} moved via check(s) failed (position or fill connection); refused", wrong)
    try:
        report = (state["drc"] or kicad_cli.run_drc)(pcb)
        after = _measure(pcb, lambda _p: report)
    except (checkpoint.NotVerified, checkpoint.Failed):
        raise
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"the check could not run on the written copy: {exc}", [mm(name, "kicad-cli DRC", "a report", str(exc))]) from exc
    moved = {m["uuid"] for m in state["moves"]}
    # stricter than "new since before": the move exists to connect the via, so any via_dangling naming it refuses
    still = sorted({i.get("uuid") for v in report.get("violations", []) if isinstance(v, dict) and v.get("type") == "via_dangling"
                    for i in v.get("items", []) if isinstance(i, dict)} & moved)
    if still:
        raise checkpoint.NotVerified(f"CRITICAL: {len(still)} moved via(s) still dangling after the refill; refused",
                                     [mm(name, f"via {u}", "connected (no via_dangling)", "via_dangling") for u in still])
    before = state["before"]
    new = drc_compare.new_findings(before["errors"], after["errors"], name)
    if new:
        raise checkpoint.NotVerified(f"CRITICAL: {drc_compare.new_finding_reason(new)}; refused",
                                     drc_compare.new_finding_mismatches(new, name))
    net_groups.refuse_opened(before["groups"], after["groups"], name)
    return {"vias_moved": [{k: m[k] for k in ("uuid", "net", "at", "to")} for m in state["moves"]],
            "unconnected_after": sum(len(v) for v in after["unconnected"].values())}


@drc_compare.names_checks_off(links=True, judged=("via_dangling",))
def confirm_via_fill_moves(pcb_path: str | Path, revision_token: str, move_locked: list[str] | None = None, *,
                           fill: Any = None, drc: Any = None) -> dict:
    """Apply a proposal onto a new revision (locked vias only when named in ``move_locked``), refill, reload, verify."""
    src = Path(pcb_path)
    if refused := rule_files.refusal(src, "moving vias into the fill (it refills and saves the zones)"):
        return refused
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    named = set(move_locked or [])
    locked = {m["uuid"] for m in entry["moves"] if m["locked"]}
    if named - locked:
        return {"status": "error", "reason": f"move_locked names via(s) the proposal does not list as locked: {sorted(named - locked)}",
                "note": _KEPT}
    moves = [m for m in entry["moves"] if not m["locked"] or m["uuid"] in named]
    if not moves:
        return {"status": "error", "reason": f"every proposed via is locked: name the ones to move in move_locked ({sorted(locked)})", "note": _KEPT}
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the via move")
    if problem:
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(out_dir, source_pcb=src, write=lambda tmp: _write(src, moves, tmp, fill, drc), verify=_verify,
                                      success="moved", before_verified="the via move failed before a revision was verified", note=_KEPT)
    if built["status"] == "moved":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["verified"] = "reloaded from disk after a kicad-cli refill: each via at its planned point and inside its net's fill, no new DRC error, no new unconnected item"
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
    return built
