"""A grid of stitching vias inside a zone or an outline (propose only; GitHub issue 683).

``pad_stitching_vias`` holds the reader of the board, the rule check of a via and the whole confirm: a proposal made here is applied
by ``confirm_pad_stitching_vias``, with the same refills and self-check. This module only chooses the places.

Propose writes nothing beside the board: kicad-cli refills a scratch copy, and the plan is made on KiCad's own fill there. The grid is
centred on the bounding box of the zone's outline or of the given one. Its points inside that outline are taken one by one, and a point
gets no via, and is counted with the first reason of ``REASONS`` that holds, where the whole via

1. does not lie inside the outline;
2. is nearer than ``pad_distance`` to a pad, of any net, on any layer;
3. breaks a rule of the board (``testpoint_placement._Board.copper_blocked``); fill of another net is no obstacle, the refill moves it back;
4. does not lie in stored fill of its net on two layers, for a zone one of them a layer of the zone: such a via joins nothing;
5. lies in fill that reaches no pad, track or via of the net, not even through the other planned vias (those only tried do not count until
   they are kept). KiCad keeps the fill of a pour that has no pad at all and does not count it as an open piece; with vias in it, it does,
   and the confirm refuses. A pad or via whose copper is not proven (``pad_stitching_vias._Copper``) does not count, so this can leave out too much;
6. is too near a via of another grid of the call.

``outside_fill`` tries the points of 4 as well: KiCad drops a piece of fill that reaches no pad, and a via can bring it back. The
proposal adds the vias to its scratch copy, refills it once, and keeps those that then pass 4 and whose fill reaches a pad through
the vias that are kept: a track or via does not make KiCad keep a piece of fill.

What the confirm would refuse for every via of a grid (a size below a minimum, holes too close at that pitch, a value KiCad would
round, a DRC check the project ignores) is refused here, by name.
"""

from __future__ import annotations

import math
import re
import tempfile
from pathlib import Path
from typing import Any

from boardproof import board_rules, checkpoint, drc_compare, dru, pour_step, rule_files, spec_check, write_layer
from boardproof import pad_stitching_vias as psv
from boardproof import testpoint_placement as tpp
from boardproof import zone_outline_edit as zo
from boardproof.stitching_vias import shared_uuid_trial

_Refusal = zo._Refusal

MAX_GRIDS = 20
MAX_POINTS = 10_000  # grid points in one call, over the bounding boxes: those outside an outline count too
_CHUNK = 1000
_DIGITS = 6  # KiCad stores whole nanometres
_EPS = 1e-6
_NUMBERS = ("pitch", "size", "drill", "pad_distance")

_GRID = {
    "zone": spec_check.may(spec_check.text), "outline": spec_check.may(spec_check.anything), "net": spec_check.may(spec_check.text),
    "pitch": spec_check.need(spec_check.positive), "size": spec_check.need(spec_check.positive), "drill": spec_check.need(spec_check.positive),
    "pad_distance": spec_check.need(spec_check.number), "outside_fill": spec_check.may(spec_check.flag),
}

REASONS = {
    "outline": "the via would not lie wholly inside the outline",
    "pad_distance": "nearer than pad_distance to a pad",
    "rules": "breaks a clearance, hole, edge or rule-area rule of the board, or is too near a via of its own net (a custom rule for the distance of holes or to the edge "
             "counts whatever its condition, one for a clearance unless its condition surely does not hold)",
    "no_fill": "the whole via does not lie in stored fill of its net that connects pads on two layers (for a zone, one of them a layer of the zone), so it would join nothing",
    "no_pad": "the fill the via lies in reaches no track of its net and no pad or via whose contact this tool can measure, not even through the other vias of the call that lie in fill, so the vias could make a new open piece of the net",
    "no_pad_after_refill": "outside_fill: the fill that came with the via reaches no pad of its net whose contact this tool can measure through the vias that are kept, so KiCad could drop it again",
    "planned": "too near a via of another grid of the call, one that outside_fill tries included",
    "no_fill_after_refill": "outside_fill: with the via there and the zones refilled, it still does not lie in fill of its net on two layers (for a zone, one of them a layer of the zone)",
}

GRID_SENTENCE = (
    "grids: a list of {zone: uuid of a copper zone} or {outline: [[x, y], ...] in page millimetres, net}, each with pitch, size, drill and "
    "pad_distance in mm (all required; pad_distance is from the edge of the via to the edge of any pad, 0 leaves it to the board's rules). "
    "The square grid is centred on the bounding box of the outline. A point gets a through via where the whole via lies inside the outline and in "
    "stored fill of its net on at least two layers (for a zone, one of them a layer of the zone) that reaches a pad, track or via of the net. outside_fill: true also tries points without that fill: "
    "kept are those where the fill comes with the via and reaches a pad, seen on a refilled scratch copy; a via that joins nothing is never proposed."
)


# --------------------------------------------------------------------------- the call


def _spec_extra(spec: Any) -> list[str]:
    """What the shape cannot say about one grid."""
    found = []
    if ("zone" in spec) == ("outline" in spec):
        found.append(" needs either zone or outline")
    if "outline" in spec and "net" not in spec:
        found.append(" gives an outline, so it needs net")
    if "zone" in spec and "net" in spec:
        found.append(" names a zone, which has its own net: leave net out")
    given = {k: spec[k] for k in _NUMBERS if spec_check.number(spec.get(k)) is None}
    if fine := [k for k, v in given.items() if round(v, _DIGITS) != v]:
        found.append(f" gives {', '.join(fine)} with more than {_DIGITS} decimals, which KiCad does not store")
    if given.get("pad_distance", 0) < 0:
        found.append(".pad_distance must not be negative")
    if "size" in given and "drill" in given and given["drill"] >= given["size"]:
        found.append(".drill must be smaller than size")
    if "size" in given and "pitch" in given and given["pitch"] < given["size"]:
        found.append(".pitch must be at least size, or the vias overlap")
    return found


# --------------------------------------------------------------------------- the size


def _holds(rule: dru.Rule, net: dru.NetCtx, pair: bool = False) -> bool | None:
    """Whether a custom rule applies to a through via of ``net``, or with ``pair`` between two of them: None when that cannot be read.
    ``A.Type`` is read here, as what a via is."""
    if rule.layer:
        return None

    def as_net(m: re.Match) -> str:  # a comparison dru.evaluate can read, with the same answer
        same = (m[3].lower() == "via") == (m[2] == "==")
        return f"{m[1]}.NetName {'==' if same else '!='} '{net.name}'"
    condition = re.sub(rf"\b([{'AB' if pair else 'A'}])\.Type\s*(==|!=)\s*'([\w ]*)'", as_net, rule.condition or "")
    return dru.evaluate(condition, net, net if pair else dru.NetCtx("", ()))


def _judge(what: str, value: float, kind: str, floor: tuple[float, str], rules: list[tuple[dru.Rule, bool | None]]) -> tuple[str, str]:
    """``(why value is refused, or "", which custom rules leave that open, or "")``. A later rule that holds counts instead of the board's
    minimum and of the rules before it; one whose condition is not read may or may not, so every limit it leaves possible is looked at."""
    possible = [(floor[0], math.inf, floor[1])]
    for rule, holds in rules:
        for c in (c for c in rule.constraints if c.kind == kind and holds is not False):
            limit = (c.min_mm or 0.0, math.inf if c.max_mm is None else c.max_mm, f"custom rule {rule.name!r} ({kind})")
            possible = [limit] if holds else [*possible, limit]
    broken = [f"{source} asks for {f'at least {low}' if value < low else f'at most {high}'} mm" for low, high, source in possible if not low - 1e-9 <= value <= high + 1e-9]
    if not broken:
        return "", ""
    if len(broken) == len(possible):
        return f"{what} {round(value, _DIGITS)} mm, and {', and '.join(broken)}", ""
    return "", (f"{what} {round(value, _DIGITS)} mm: {', and '.join(broken)}. Which limit counts depends on a custom rule for {kind} whose condition this tool does not read; "
                "if a limit named here does, the confirm refuses")


def _size_problems(board: Any, net: str, pitch: float, size: float, drill: float) -> tuple[list[str], list[str]]:
    """``(what the DRC of the confirm would refuse for every via, custom rules that may refuse one)``."""
    ctx = board.rules.ctx(net)[0]
    if ctx is None:
        raise tpp._Incomplete("; ".join(board.incomplete))
    rules = [r for r in board.rules.rules if r.severity not in ("ignore", "warning")]  # an exclusion is an error for kicad-cli (measured)
    alone, pairs = [(r, _holds(r, ctx)) for r in rules], [(r, _holds(r, ctx, pair=True)) for r in rules]
    via = f"a via of {size}/{drill} mm has"

    def least(key: str) -> tuple[float, str]:
        return board_rules._constraint_before(board.rules.data, key)[0] or 0.0, f"the board's {key}"
    judged = [
        _judge(f"{via} via_diameter", size, "via_diameter", least("min_via_diameter"), alone),
        _judge(f"{via} hole_size", drill, "hole_size", least("min_through_hole_diameter"), alone),
        _judge(f"{via} annular_width", (size - drill) / 2, "annular_width", least("min_via_annular_width"), alone),
        _judge(f"pitch {pitch} leaves between the holes", pitch - drill, "hole_to_hole", (board._limit("min_hole_to_hole", "", custom=False), "the board's min_hole_to_hole"), pairs),
    ]
    bad, unsure = [b for b, _u in judged if b], [u for _b, u in judged if u]
    for rule, holds in alone:
        banned = {w for m in re.finditer(r"\(\s*constraint\s+disallow\s+([^()]*)\)", rule.text) for w in m[1].split()}
        if banned & {"via", "through_via", "hole"} and holds is not False:
            if holds:
                bad.append(f"custom rule {rule.name!r} disallows vias of net {net}")
            else:
                unsure.append(f"custom rule {rule.name!r} disallows vias on a condition this tool does not read: the confirm refuses a via it names")
        if any(c.kind == "via_count" for c in rule.constraints) and holds is not False:
            unsure.append(f"custom rule {rule.name!r} limits the number of vias, which is not counted here")
    return bad, unsure


# --------------------------------------------------------------------------- the points


def _area(root: Any, zones: list[dict], spec: dict) -> tuple[str, Any, set[str] | None]:
    """``(net, area, layers of the zone or None)`` of one grid."""
    import shapely

    if "outline" in spec:
        if spec["net"] not in (names := pour_step._net_names(root)):
            raise _Refusal(f"the board has no net {spec['net']!r}{spec_check.did_you_mean(spec['net'], names)}")
        return spec["net"], shapely.Polygon(zo._given_outline(spec["outline"])), None
    hits = [z for z in zones if z["uuid"] == spec["zone"]]
    if len(hits) != 1:
        raise _Refusal(f"{len(hits)} zones have the uuid {spec['zone']!r}; exactly one is needed")
    [zone] = hits
    for wrong, why in ((zone["keepout"], "it is a keepout"), (zone["teardrop"], "it is a teardrop"), (not zone["net"], "it has no net")):
        if wrong:
            raise _Refusal(f"zone {spec['zone']} gets no vias: {why}")
    whole = shapely.make_valid(shapely.Polygon(zone["ring"], zone["holes"]))
    # a ring that touches itself leaves lines beside the areas, and such a mix has no boundary to measure to
    return zone["net"], shapely.union_all([p for one in shapely.get_parts(whole) for p in shapely.get_parts(one) if p.geom_type == "Polygon"]), set(zone["layers"])


def _points(area: Any, pitch: float, left: int) -> tuple[Any, int]:
    """The grid points inside ``area``, on whole nanometres, so that two neighbours are exactly ``pitch`` apart, and how many there are over its bounding box."""
    import numpy as np
    import shapely

    x0, y0, x1, y1 = area.bounds
    nx, ny = (math.floor((b - a) / pitch + 1e-9) + 1 for a, b in ((x0, x1), (y0, y1)))
    if nx * ny > left:
        raise _Refusal(f"pitch {pitch} gives {nx * ny} points over the outline, more than the {left} left of {MAX_POINTS} for one call: use a larger pitch or a smaller outline")
    xs, ys = (np.round(round((a + b - (n - 1) * pitch) / 2, _DIGITS) + np.arange(n) * pitch, _DIGITS) for a, b, n in ((x0, x1, nx), (y0, y1, ny)))
    at = np.stack(np.meshgrid(xs, ys), axis=-1).reshape(-1, 2)
    return at[shapely.intersects_xy(area, at)], len(at)


def _pad_gap(board: Any, at: Any) -> Any:
    """The distance from each point to the nearest pad, its copper on any layer and its hole."""
    import numpy as np
    import shapely

    gap = np.full(len(at), np.inf)
    points = shapely.points(at)
    for item in board.items.values():
        if item.kind == "pad":
            for _on, core, r in [*item.shapes, *item.holes]:
                gap = np.minimum(gap, shapely.distance(points, core) - r)
    return gap


def _joined(board: Any, net: str, at: Any, size: float, own: set[str] | None) -> list[list[str]]:
    """The layers on which each point holds the whole via in stored fill of ``net``; none for a point that so joins nothing."""
    held = {la: psv._held(board, net, la, at, size) for la in board.layers}
    out = []
    for i in range(len(at)):
        on = [la for la in board.layers if held[la][i]]
        out.append(on if len(on) > 1 and (own is None or own & set(on)) else [])
    return out


def _reaches_net(copper: Any, net: str, vias: list[dict], left_out: set[str] = frozenset()) -> list[bool]:
    """Whether the fill each planned via lies in reaches a pad, track or via of ``net``, through its copper and the vias of the list alone:
    ``left_out`` names items of the board that do not count. A pad or ring whose outline ``pad_stitching_vias`` does not prove counts as none.
    For a via whose fill came with it only a pad counts: KiCad had dropped that fill, and drops it
    again when it reaches none, whatever track lies in it."""
    import shapely
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    kinds = {uid: item.kind for uid, item in copper.board.items.items()}
    node: dict[Any, int] = {f"planned {i}": i for i in range(len(vias))}
    links: list[tuple[int, int]] = []
    held: set[int] = set()
    pads: set[int] = set()
    for layer in copper.board.layers:
        shapes, ids = [], []
        for n, (uid, shape) in enumerate(copper.shapes.get((net, layer), [])):
            if uid in left_out:
                continue
            key = (layer, n) if kinds[uid] == "zone" else uid  # the pieces of a fill are not joined by being of one zone
            ids.append(node.setdefault(key, len(node)))
            shapes.append(shape)
            if kinds[uid] in ("pad", "track", "arc", "via"):
                held.add(ids[-1])
            if kinds[uid] == "pad":
                pads.add(ids[-1])
        ids += range(len(vias))
        shapes += [shapely.Point(v["x"], v["y"]).buffer(v["size"] / 2) for v in vias]
        links += [(ids[a], ids[b]) for a, b in shapely.STRtree(shapes).query(shapes, predicate="dwithin", distance=_EPS).T]
    a, b = zip(*links, strict=True)
    group = connected_components(coo_matrix(([1] * len(links), (a, b)), shape=(len(node),) * 2), directed=False)[1]
    joined, padded = {group[p] for p in held}, {group[p] for p in pads}
    return [group[i] in (padded if "fill_came_with_via" in v else joined) for i, v in enumerate(vias)]


def _plan_grid(board: Any, root: Any, zones: list[dict], spec: dict, left: int) -> dict:
    """One grid by itself: the points that can have a via (``on_fill_of`` empty where only ``outside_fill`` lets it be tried), the others with their reason."""
    import numpy as np
    import shapely

    pitch, size, drill, pad_distance = (float(spec[k]) for k in _NUMBERS)
    net, area, own = _area(root, zones, spec)
    bad, unsure = _size_problems(board, net, pitch, size, drill)
    if bad:
        raise _Refusal("; ".join(bad))
    at, over = _points(area, pitch, left)
    reason = np.full(len(at), "", dtype=object)

    def leave(where: Any, key: str) -> None:
        reason[(reason == "") & where] = key
    points = shapely.points(at)
    leave(shapely.distance(points, shapely.boundary(area)) < size / 2 - _EPS, "outline")
    leave(_pad_gap(board, at) - size / 2 < pad_distance - _EPS, "pad_distance")
    item = psv._via_item("new via", {"net": net, "x": 0.0, "y": 0.0, "size": size, "drill": drill}, board.layers)
    todo = np.nonzero(reason == "")[0]
    for k in range(0, len(todo), _CHUNK):
        some = todo[k: k + _CHUNK]
        reason[some[board.copper_blocked(item, at[some], set())[0]]] = "rules"
    layers = _joined(board, net, at, size, own)
    if not spec.get("outside_fill"):
        leave(np.array([not on for on in layers], dtype=bool), "no_fill")
    vias = [{"x": float(at[i][0]), "y": float(at[i][1]), "size": size, "drill": drill, "layers": [board.layers[0], board.layers[-1]], "net": net, "on_fill_of": layers[i]}
            for i in np.nonzero(reason == "")[0]]
    return {"net": net, "own": own, "size": size, "item": item, "over": over, "points": len(at), "vias": vias, "unsure": unsure,
            "left_out": [{"x": float(at[i][0]), "y": float(at[i][1]), "reason": reason[i]} for i in np.nonzero(reason != "")[0]]}


def _drop(grid: dict, vias: list[dict], reason: str) -> None:
    gone = {id(v) for v in vias}
    grid["left_out"] += [{"x": v["x"], "y": v["y"], "reason": reason} for v in vias]
    grid["vias"] = [v for v in grid["vias"] if id(v) not in gone]


def _check_pads(copper: Any, plan: list[dict], left_out: set[str] = frozenset()) -> None:
    """Leave out the vias in fill that reaches no pad, track or via of its net; those ``outside_fill`` still has to try are neither judged nor a way.
    Judged again until none goes: a via left out may have been the way of another one."""
    for net in dict.fromkeys(g["net"] for g in plan):
        while some := [(g, v) for g in plan if g["net"] == net for v in g["vias"] if v["on_fill_of"]]:
            good = _reaches_net(copper, net, [v for _g, v in some], left_out)
            if all(good):
                break
            for g in plan:
                bad = [v for (of, v), ok in zip(some, good, strict=True) if of is g and not ok]
                _drop(g, [v for v in bad if "fill_came_with_via" not in v], "no_pad")
                _drop(g, [v for v in bad if "fill_came_with_via" in v], "no_pad_after_refill")


def _keep_apart(board: Any, plan: list[dict]) -> None:
    """Leave out each via too near one of another grid: the sure ones come first, in the order of the grids, then those to be tried."""
    import numpy as np

    present, planned = set(board.items), {}
    for tried in (False, True):
        for i, g in enumerate(plan):
            some = [v for v in g["vias"] if (not v["on_fill_of"]) == tried]
            if not some:
                continue
            mine = {u for u, k in planned.items() if k == i}
            blocked = np.zeros(len(some), dtype=bool)
            if len(planned) > len(mine):
                at = np.array([[v["x"], v["y"]] for v in some])
                blocked = np.concatenate([board.copper_blocked(g["item"], at[k: k + _CHUNK], present | mine)[0] for k in range(0, len(at), _CHUNK)])
            _drop(g, [v for v, bad in zip(some, blocked, strict=True) if bad], "planned")
            for v, bad in zip(some, blocked, strict=True):
                if not bad:
                    item = psv._via_item(f"planned via {len(board.items)}", v, board.layers)
                    board.items[item.uuid] = item
                    planned[item.uuid] = i


def _try_outside_fill(pcb: Path, plan: list[dict], fill: Any) -> None:
    """Refill the scratch copy once with every planned via, and leave out those to be tried that then join nothing or reach no pad."""
    import numpy as np

    if all(v["on_fill_of"] for g in plan for v in g["vias"]):
        return
    root = write_layer.load(pcb)
    added = psv._add_vias(root, [v for g in plan for v in g["vias"]])
    write_layer.save(root, pcb)
    (fill or psv.kicad_cli.refill_and_save)(pcb)
    copper = psv._Copper(pcb, write_layer.load(pcb))
    for g in plan:
        tried = [v for v in g["vias"] if not v["on_fill_of"]]
        if not tried:
            continue
        for v, on in zip(tried, _joined(copper.board, g["net"], np.array([[v["x"], v["y"]] for v in tried]), g["size"], g["own"]), strict=True):
            v |= {"on_fill_of": on, "fill_came_with_via": True}
        _drop(g, [v for v in tried if not v["on_fill_of"]], "no_fill_after_refill")
    _check_pads(copper, plan, left_out={v["uuid"] for v in added})  # a via left out just now may have held fill in place


def _plan(pcb: Path, grids: list[dict], fill: Any) -> tuple[list[dict], list[str]]:
    root = write_layer.load(pcb)
    copper = psv._Copper(pcb, root)
    board = copper.board
    severities = board.rules.data.get("board", {}).get("design_settings", {}).get("rule_severities") or {}
    if off := sorted(k for k, v in severities.items() if v == "ignore" and k not in psv._MAY_BE_IGNORED):
        raise _Refusal(psv.ignored_reason(off))
    zones, plan, problems, left = zo._read_zones(root), [], [], MAX_POINTS
    for i, spec in enumerate(grids):
        try:
            plan.append(_plan_grid(board, root, zones, spec, left))
            left -= plan[-1]["over"]
        except _Refusal as exc:
            problems.append(f"grids[{i}]: {exc}")
    if problems:
        raise _Refusal("; ".join(problems))
    _check_pads(copper, plan)
    _keep_apart(board, plan)
    _check_pads(copper, plan)  # a via left out for another grid may have been the way to the pad
    _try_outside_fill(pcb, plan, fill)
    return plan, board.notes


# --------------------------------------------------------------------------- the answer


def _counts(values: list[str]) -> dict[str, int]:
    return {k: values.count(k) for k in dict.fromkeys(values)}


def _row(i: int, spec: dict, grid: dict, detail: bool) -> dict:
    row = {"grid": i, **({"zone": spec["zone"]} if "zone" in spec else {}), "net": grid["net"], **{k: spec[k] for k in _NUMBERS}, "points": grid["points"],
           "vias": len(grid["vias"]), "joins": _counts([" + ".join(v["on_fill_of"]) for v in grid["vias"]]), "left_out": _counts([p["reason"] for p in grid["left_out"]])}
    if came := sum("fill_came_with_via" in v for v in grid["vias"]):
        row["fill_came_with_via"] = came
    if detail:
        row |= {"via_points": [{k: v[k] for k in ("x", "y", "on_fill_of", "fill_came_with_via") if k in v} for v in grid["vias"]], "left_out_points": grid["left_out"]}
    return row


@drc_compare.names_checks_off(links=True, judged=("via_dangling",))
@checkpoint.reads_before_issue
def propose_via_grid(pcb_path: str | Path, grids: list[dict], detail: bool = False, output_dir: str | Path | None = None, *, fill: Any = None, locked: bool = False) -> dict:
    """Dry run: plan the vias of each grid, for ``pad_stitching_vias.confirm_pad_stitching_vias``. Does not write the board."""
    src = Path(pcb_path)
    if problem := spec_check.problems(grids, _GRID, "grids", extra=_spec_extra):
        return psv._error(problem, revision_token=None)
    if not isinstance(locked, bool):
        return psv._error(f"locked must be true or false, got {locked!r}", revision_token=None)
    if len(grids) > MAX_GRIDS:
        return psv._error(f"give at most {MAX_GRIDS} grids", revision_token=None)
    if not src.is_file():
        return psv._error(f"file not found: {pcb_path}", revision_token=None)
    if refused := rule_files.refusal(src, psv._WHAT):
        return {**refused, "revision_token": None}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, psv._OUT_SUFFIX)
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the via grid"):
        return psv._error(problem, revision_token=None)
    before = checkpoint._design_hash(src)
    try:
        with tempfile.TemporaryDirectory(prefix="via_grid_") as tmp:
            plan, notes = _plan(psv._refilled(src, Path(tmp) / "copy", fill), grids, fill)
    except _Refusal as exc:
        return {"status": "refused", "revision_token": None, "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - what cannot be read or refilled gives no proposal
        return {"status": "incomplete", "revision_token": None, "reason": f"no proposal: {exc}"}
    rows = [_row(i, spec, g, detail) for i, (spec, g) in enumerate(zip(grids, plan, strict=True))]
    vias = [v | {"grid": i} for i, g in enumerate(plan) for v in g["vias"]]
    left = _counts([p["reason"] for g in plan for p in g["left_out"]])
    base = {"summary": {"points": sum(g["points"] for g in plan), "vias": len(vias), "left_out": left}, "grids": rows,
            "reasons": {k: REASONS[k] for k in left}, "not_measured": list(dict.fromkeys([*notes, *(u for g in plan for u in g["unsure"])]))}
    if not vias:
        return {"status": "incomplete", "revision_token": None, "reason": "no grid point can have a via: see left_out and reasons", **base}
    if before is None or checkpoint._design_hash(src) != before:
        return {"status": "incomplete", "revision_token": None, "reason": "the project could not be hashed, or changed while it was read: run it again"}
    entry = {"out_dir": str(out_dir), "vias": vias, "covered": [], "without_via": [], "limit": 0.0, "left_out": left, "locked": locked}
    if refused := shared_uuid_trial(src, lambda tmp: psv._write(src, entry, tmp, fill, None), psv._verify):
        return {**refused, **base}
    try:
        token = psv._PENDING.issue(src, entry)
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "revision_token": None, "reason": str(exc)}
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
            "note": "creates a new board revision; the original is untouched. Call confirm_pad_stitching_vias to apply.", **base}
