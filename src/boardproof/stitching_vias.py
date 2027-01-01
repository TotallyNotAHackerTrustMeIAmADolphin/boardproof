"""Place the stitching vias that ``find_cut_off_zone_areas`` proposes, then refill (propose/confirm; GitHub issue 296).

Part 2 of issue 294. Propose runs ``zone_islands.find_cut_off_zone_areas`` and lists every area with a proposed via
(one call covers the board; ``nets`` filters); it writes nothing. The via of a net keeps the board's minimums and custom
rules (``_size_of``, ``SIZE_SENTENCE``; issue 911). Confirm copies the project into a new revision and:

1. refills the unchanged copy with kicad-cli (the baseline) and records, from the refilled file and a kicad-cli DRC
   run, the fill area of every zone per layer, the error-level DRC findings and the unconnected items per net;
2. adds the vias through the write layer (low-level nodes; the net token in the board's own form: ``(net N)``
   with a net table, ``(net "name")`` without one), refills with kicad-cli, reloads and runs DRC again.

Self-check (any failure: ``ok: false``, ``write_not_verified``, nothing moved into place, the source untouched):
- vias exact: each new via is read back from its raw ``(at)``, ``(size)``, ``(drill)``, ``(layers)`` and ``(net)``
  tokens and must equal the plan; the board has exactly the planned number of vias more;
- no zone's fill area (per zone and layer, zones that share a uuid each on their own, shoelace over the stored
  ``filled_polygon`` rings) shrank;
- no new error-level DRC finding (matched by type, description and the items' descriptions and positions);
- no unconnected item opened. KiCad's ratsnest line ends vary between runs (measured, issue 294), so the joined copper of
  each net is compared (``net_groups``), never the lines.

Test seams ``fill`` and ``drc`` are keywords of the Python functions only; the tool layer must not expose them.
"""

from __future__ import annotations

import math
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, NamedTuple

from kicad_tools.sexp import SExp

from boardproof import board_rules, changed_copper, checkpoint, drc_compare, kicad_cli, net_groups, raw_geometry, rule_files, verify_board, write_layer, zone_islands
from boardproof.copper_path_check import node_layer, node_num, node_xy
from boardproof.dangling_copper import net_of_uuids
from boardproof.net_groups import pairs_per_net

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_stitching_vias"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_OUT_SUFFIX = "_stitched"
_AREA_TOL_MM2 = 1e-6  # float noise of the shoelace sum only; any real shrink refuses

def _shared_uuids(root: Any) -> list[str]:
    """The uuids, as the board spells them, that two of its items share."""
    shared = drc_compare._uuids(root)[1]  # once: it reads the whole board
    found = {str(n.values[0]) for n in root.iter_all() if not n.is_atom and n.name in ("uuid", "tstamp") and n.values}
    return sorted(u for u in found if drc_compare._as_one(u) in shared)


def shared_uuid_trial(src: Path, write: Any, verify: Any) -> dict | None:
    """For a via proposal on a board where two items share a uuid (issue 901): the confirm's own ``write`` and ``verify`` run
    on a scratch copy that is thrown away. None when no uuid is shared or the confirm succeeds there. Every other end is one
    answer: it could not be worked out, with the reason the try gave. Why it did not succeed is not sorted or judged here."""
    said = "no proposal: it could not be worked out on this board whether the confirm succeeds"
    shared: list[str] = []
    try:
        shared = _shared_uuids(write_layer.load(src))
        if not shared:
            return None
        with tempfile.TemporaryDirectory(prefix="shared_uuid_") as tmp:
            trial = Path(tmp) / "trial"
            built = checkpoint.build_revision(trial, source_pcb=src, write=write, verify=verify, success="ok",
                                              before_verified="the trial failed before it could be checked")
            checkpoint.forget_revision(trial)
        if built["status"] == "ok":
            return None
        why, mismatches = built.get("reason"), built.get("mismatches")
    except Exception as exc:  # noqa: BLE001 - what cannot be worked out gives no proposal
        why, mismatches = str(exc), None
    if not shared:  # the board could not be read for it: nothing was found shared and nothing was tried
        return {"status": "incomplete", "revision_token": None, "reason": f"{said}: {why}"}
    names = ", ".join(shared[:10]) + (f" and {len(shared) - 10} more" if len(shared) > 10 else "")
    return {"status": "incomplete", "revision_token": None, "shared_uuids": shared, "trial_mismatches": mismatches,
            "reason": f"{said}: items of the board share a uuid, so the confirm was tried on a scratch copy, and the try did not "
                      f"succeed: {why}. Shared: {names}. What to do: repair what the reason names; where it names a shared uuid "
                      "or one of those items, give each of them a uuid of its own in KiCad (delete it and paste it again, or "
                      "place it anew)"}


SIZE_SENTENCE = (
    "The via of a net is 0.6 mm with a 0.3 mm drill, or, where the board's minimum via diameter, hole size or annular width or a "
    "custom rule of its .kicad_dru asks otherwise, a size that keeps them all (a rule whose condition is not read is "
    "kept both ways). The point is the deepest one of the area whose via also keeps the board's clearances (min_clearance, net "
    "classes and custom rules, holes, board edge, rule areas that forbid vias). Where the limits leave no size, the net's areas have no via and the reason names the limits (status incomplete "
    "when that leaves nothing to propose); custom rules that are not read make it incomplete too."
)


CHECK_SENTENCE = (
    "The confirm refills the unchanged copy with kicad-cli as the baseline, adds the vias, refills again, reloads and "
    "refuses (ok false, nothing written) unless: every new via reads back exactly as planned from "
    "its raw at, size, drill, layers and net tokens; no zone's fill area on any layer shrank; there is no new "
    "error-level DRC finding (matched by type, description, item descriptions and item positions); and no unconnected "
    "item opened (" + net_groups.OPENED_CLAUSE + "). The joined copper is compared, not KiCad's ratsnest lines: their ends vary between runs."
)


_VIA_LIMITS = (("via_diameter", "min_via_diameter"), ("hole_size", "min_through_hole_diameter"), ("annular_width", "min_via_annular_width"))
_LEAST_RING_MM = 0.001  # a via needs copper round its hole also where every minimum allows none
_DIGITS = 6  # KiCad stores whole nanometres


def _limit_of(kind: str, key: str, data: dict, rules: list[tuple[Any, bool | None]]) -> tuple[tuple[float, str], tuple[float, str]]:
    """``((least, who asks), (most, who asks))`` of one size of a via: the board's minimum, then the custom rules in file order.
    A rule replaces only the side it states (measured on kicad-cli 10.0.9, issue 911). Where ``holds`` is None the rule's
    condition is not read, so the value has to keep the limits both with it and without it."""
    cases = {((board_rules._constraint_before(data, key)[0] or 0.0, f"the board's {key}"), (math.inf, ""))}
    for rule, holds in rules:
        for c in rule.constraints:
            if c.kind != kind or holds is False:
                continue
            who = f"custom rule {rule.name!r} ({kind})"
            changed = {(low if c.min_mm is None else (c.min_mm, who), high if c.max_mm is None else (c.max_mm, who)) for low, high in cases}
            cases = changed if holds else cases | changed
    return max(low for low, _high in cases), min(high for _low, high in cases)


def _fitting_size(limits: dict[str, tuple[tuple[float, str], tuple[float, str]]]) -> tuple[float, float] | str:
    """``(diameter, drill)`` within every limit, the usual 0.6/0.3 mm where that is, or which limits leave none."""
    (d_lo, d_lo_by), (d_hi, d_hi_by) = limits["via_diameter"]
    (h_lo, h_lo_by), (h_hi, h_hi_by) = limits["hole_size"]
    (r_lo, r_lo_by), (r_hi, r_hi_by) = limits["annular_width"]
    r_lo = max(r_lo, _LEAST_RING_MM)

    def clash(what: str, low: float, low_by: str, high: float, high_by: str) -> str | None:
        if low <= high + 1e-9:
            return None
        return f"no via size is left: {low_by} asks for a {what} of at least {round(low, _DIGITS)} mm, {high_by} for at most {round(high, _DIGITS)} mm"

    size_bounds = zone_islands.VIA_SIZE_RANGE_MM, zone_islands.VIA_DRILL_RANGE_MM
    (size_min, size_max), (drill_min, drill_max) = size_bounds
    h_lo, h_lo_by = max((h_lo, h_lo_by), (drill_min, "this tool's smallest drill"))
    h_hi, h_hi_by = min((h_hi, h_hi_by), (drill_max, "this tool's largest drill"))
    d_lo, d_lo_by = max((d_lo, d_lo_by), (size_min, "this tool's smallest via"))
    d_hi, d_hi_by = min((d_hi, d_hi_by), (size_max, "this tool's largest via"))
    ring_most = f"{d_lo_by} with {r_hi_by}"  # a large via and a narrow ring ask for a large drill
    ring_least = f"{d_hi_by} with {r_lo_by}"  # and a small via with a wide ring for a small one
    if why := (clash("via diameter", d_lo, d_lo_by, d_hi, d_hi_by) or clash("via hole", h_lo, h_lo_by, h_hi, h_hi_by)
               or clash("annular width", r_lo, r_lo_by, r_hi, r_hi_by) or clash("via hole", d_lo - 2 * r_hi, ring_most, h_hi, h_hi_by)
               or clash("via hole", h_lo, h_lo_by, d_hi - 2 * r_lo, ring_least)):
        return why
    drill = min(max(zone_islands.DEFAULT_VIA_DRILL_MM, h_lo, d_lo - 2 * r_hi), h_hi, d_hi - 2 * r_lo)
    ring = min(max(r_lo, board_rules.KICAD_RULE_DEFAULTS["min_via_annular_width"]), r_hi)
    size = min(max(zone_islands.DEFAULT_VIA_SIZE_MM, d_lo, drill + 2 * ring), d_hi, drill + 2 * r_hi)
    return round(size, _DIGITS), round(drill, _DIGITS)


def _size_of(src: Path) -> Any:
    """``net -> (diameter, drill)`` of a through via that keeps the board's minimums and custom rules, or why there is none.
    Raises where the project or the custom rules are not read."""
    from boardproof import via_grid  # here: via_grid imports this module

    unread: list[str] = []
    board = changed_copper.PairClearances(src, unread)
    if unread:
        raise checkpoint.Failed("incomplete", "; ".join(unread))
    rules = [r for r in board.rules if r.severity not in ("ignore", "warning")]  # an exclusion is an error for kicad-cli

    def size_of(net: str) -> tuple[float, float] | str:
        ctx = board.ctx(net)[0]
        if ctx is None:
            return "; ".join(unread)
        held = [(r, via_grid._holds(r, ctx)) for r in rules]
        return _fitting_size({kind: _limit_of(kind, key, board.data, held) for kind, key in _VIA_LIMITS})

    return size_of


_PICK_CHUNK = 128


def _as_drc(board: Any) -> None:
    """A hole to hole or edge minimum of the custom rules counts in ``_Board`` whatever its condition, which can refuse more than the
    DRC of the confirm. Here only a rule without a condition counts; a conditioned one is left to that DRC."""
    for name, key, kind in (("hole_to_hole", "min_hole_to_hole", "hole_to_hole"), ("edge", "min_copper_edge_clearance", "edge_clearance")):
        stated = [c.min_mm for r in board.rules.rules if not r.condition and not r.layer and r.severity not in ("ignore", "warning")
                  for c in r.constraints if c.kind == kind and c.min_mm is not None]
        setattr(board, name, stated[-1] if stated else board._limit(key, kind, custom=False))


def _picker(src: Path) -> Any:
    """``pick`` of ``find_cut_off_zone_areas``: the first point whose via keeps what the confirm's DRC asks of it
    (``testpoint_placement._Board.copper_blocked``, rule areas that forbid vias, ``_as_drc``; copper of the via's own net is no obstacle, its
    holes are), which then counts as copper of the board."""
    import numpy as np

    from boardproof import pad_stitching_vias, testpoint_placement  # here: both import this module

    boards: list[Any] = []

    def pick(net: str, points: list[tuple[float, float]], size: float, drill: float) -> int | None:
        if not boards:
            boards.append(testpoint_placement._Board(src, write_layer.load(src), courtyards=False, need_outline=False, areas_against="vias"))
            _as_drc(boards[0])
        board = boards[0]
        via = pad_stitching_vias._via_item(f"proposed via {len(board.items)}", {"net": net, "x": 0.0, "y": 0.0, "size": size, "drill": drill}, board.layers)
        for start in range(0, len(points), _PICK_CHUNK):
            some = np.array(points[start: start + _PICK_CHUNK])
            free = np.nonzero(~board.copper_blocked(via, some, set(), same_net=False)[0])[0]
            if free.size:
                x, y = points[start + int(free[0])]
                placed = pad_stitching_vias._via_item(via.uuid, {"net": net, "x": x, "y": y, "size": size, "drill": drill}, board.layers)
                board.items[placed.uuid] = placed
                return start + int(free[0])
        return None

    return pick


def _vias(report: dict) -> list[dict]:
    return [r["proposed_via"] | {"area_layer": r["layer"], "area_mm2": r["area_mm2"]} for r in report["areas"] if r["proposed_via"]]


@drc_compare.names_checks_off(links=True)
@checkpoint.reads_before_issue
def propose_stitching_vias(
    pcb_path: str | Path,
    nets: list[str] | str | None = None,
    min_area_mm2: float = zone_islands.DEFAULT_MIN_AREA_MM2,
    output_dir: str | Path | None = None,
) -> dict:
    """Dry run: every via find_cut_off_zone_areas proposes for ``nets`` (None: every zone net). Writes nothing."""
    src = Path(pcb_path)
    if refused := rule_files.refusal(src, "stitching vias (they refill and save the zones)"):
        return {**refused, "revision_token": None}
    if not src.is_file():
        return {"status": "error", "reason": f"file not found: {pcb_path}"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, _OUT_SUFFIX)
    problem = checkpoint.output_dir_problem(src, out_dir, what="the stitching")
    if problem:
        return {"status": "error", "reason": problem}
    try:
        size_of = _size_of(src)
    except Exception as exc:  # noqa: BLE001 - what the board asks of a via is not known
        return {"status": "incomplete", "revision_token": None, "reason": f"the size a via needs on this board is not known: {exc}"}
    no_size: list[str] = []

    def noted(net: str) -> tuple[float, float] | str:
        size = size_of(net)
        if isinstance(size, str):
            no_size.append(size)
        return size

    try:
        found = zone_islands.find_cut_off_zone_areas(src, nets, min_area_mm2, size_of=noted, pick=_picker(src))
    except Exception as exc:  # noqa: BLE001 - a clearance the board asks for is not known
        return {"status": "incomplete", "revision_token": None, "reason": f"the vias could not be judged on this board: {exc}"}
    if found["status"] == "error":
        return found
    vias = _vias(found)
    base = {"vias": vias, "areas_without_via": [r for r in found["areas"] if not r["proposed_via"]],
            "coverage": found["summary"], "not_checked": found["not_checked"]}
    if not vias:
        if why := [r["reason"] for r in base["areas_without_via"] if r["reason"] in no_size]:
            return {"status": "incomplete", "revision_token": None, "reason": "; ".join(dict.fromkeys(why)), **base}
        return {"status": "nothing_to_do", "revision_token": None, "reason": f"no cut-off area with a via point (find status {found['status']})", **base}
    if refused := shared_uuid_trial(src, lambda tmp: _write(src, {"vias": vias}, tmp, None, None), _verify):
        return {**refused, **base}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "vias": vias})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
            "note": "creates a new board revision; the original is untouched. Call confirm_stitching_vias to apply.", **base}


class _Fills(NamedTuple):
    by_layer: dict[tuple, list[tuple[float, str]]]  # (zone, layer, net, identity) -> [(mm2, the fill's text)]; zone: _zone_key
    zones: Counter  # (zone, net, identity) -> how many zones, those without fill included


def _zone_key(node: Any, net: str) -> tuple[str, tuple]:
    """``(zone, identity)`` of a zone in ``_Fills``. A teardrop is told by type, layers, net and outline, as the gate tells it
    (``verify_board._teardrop_key``): KiCad 10 saves it without a uuid and the refill draws it anew (issue 895). Every other
    zone is told by its uuid. A zone that has neither cannot be followed through the refill: refused."""
    if verify_board._is_teardrop(node):
        if key := verify_board._teardrop_key(node):
            return "teardrop", key
    elif (uid := raw_geometry.direct_uuid(node)):
        return uid, verify_board._zone_identity(node)
    raise checkpoint.Failed("incomplete", f"a zone of net {net!r} has no uuid and no teardrop outline to tell it by, so its fill "
                                          "cannot be compared before and after: nothing was written")


def _zone_fills(root: Any) -> _Fills:
    """The stored fill of every zone (KiCad stores fractured rings, so the shoelace sum is the area). KiCad keeps a uuid that
    zones share: the identity (name, priority, layers, outline: ``verify_board._zone_identity``) tells them apart, their place
    in the file does not."""
    table = raw_geometry.net_table(root)
    out = _Fills({}, Counter())
    for node in root.children:
        if node.is_atom or node.name != "zone":
            continue
        fills: dict[str, tuple[float, str]] = {}
        for poly in node.find_all("filled_polygon"):
            pts = [(float(p.values[0]), float(p.values[1])) for p in poly.find("pts").find_all("xy")]
            area = abs(sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1], strict=True))) / 2
            so_far, text = fills.get(node_layer(poly), (0.0, ""))
            fills[node_layer(poly)] = so_far + area, text + write_layer.serialise(poly, compact=True)
        net = raw_geometry.net_name(node, table)
        zid, identity = _zone_key(node, net)
        out.zones[(zid, net, identity)] += 1
        for layer, fill in fills.items():
            out.by_layer.setdefault((zid, layer, net, identity), []).append(fill)
    return out


def _fill_changes(before: _Fills, after: _Fills) -> list[dict]:
    """``{zone, layer, net, before, after, loss_possible}`` of each zone layer whose stored fill changed. Zones alike in uuid, net
    and identity cannot be told apart: a fill that is there before and after is left out together with one zone, and the zones
    left, those without fill included, are one row with their sums. ``loss_possible``: that row holds several zones and its areas
    do not rule out that one of them lost fill to the gain of another (they do when the smallest after is no smaller than the
    largest before)."""
    rows = []
    for key in sorted({*before.by_layer, *after.by_layer}):
        old, new = Counter(before.by_layer.get(key, [])), Counter(after.by_layer.get(key, []))
        gone, came = ([area for area, _text in side.elements()] for side in (old - new, new - old))
        if not gone and not came:
            continue
        same = (key[0], *key[2:])
        n = max(before.zones[same], after.zones[same]) - (old & new).total()  # a zone without fill counts as 0
        gone, came = gone + [0.0] * (n - len(gone)), came + [0.0] * (n - len(came))
        rows.append({"zone": key[0], "layer": key[1], "net": key[2], "before": sum(gone), "after": sum(came),
                     "loss_possible": n > 1 and min(came) < max(gone) - _AREA_TOL_MM2})
    return rows


def _refuse_lost_fill(changes: list[dict], name: str) -> None:
    """Refuse when a row shrank, or when it holds zones of which one may have."""
    def listed(rows: list[dict]) -> list[dict]:
        return [checkpoint.mismatch(name, f"fill area {c['zone']} {c['layer']}", round(c["before"], 4), round(c["after"], 4)) for c in rows]
    if shrunk := [c for c in changes if c["after"] < c["before"] - _AREA_TOL_MM2]:
        raise checkpoint.NotVerified(f"CRITICAL: the fill area of {len(shrunk)} zone layer(s) shrank; refused", listed(shrunk))
    if unknown := [c for c in changes if c["loss_possible"]]:
        raise checkpoint.NotVerified(f"on {len(unknown)} layer(s) several zones share uuid, net, name, priority, layers and outline, so they cannot be "
                                     "told apart, and one of them may have lost fill while another gained; refused. Give each zone its own priority or name first", listed(unknown))


def _fill_areas(root: Any) -> dict[str, float]:
    """``"<zone uuid> <layer>" -> mm2`` of the stored fill; zones that share a uuid are summed, and so are all teardrops of a
    layer, under ``teardrop`` (``_zone_key``)."""
    out: dict[str, float] = {}
    for (zid, layer, *_), fills in _zone_fills(root).by_layer.items():
        out[f"{zid} {layer}"] = out.get(f"{zid} {layer}", 0.0) + sum(area for area, _text in fills)
    return out


def _measure(pcb: Path, drc: Any) -> dict:
    root = write_layer.load(pcb)
    report = (drc or kicad_cli.run_drc)(pcb)
    unconnected = pairs_per_net(report, net_of_uuids(root, raw_geometry.net_table(root)), pcb.name)
    return {"fills": _zone_fills(root), "errors": drc_compare.judged_run(report, pcb, root),
            "unconnected": unconnected, "groups": net_groups.groups_of(root, {n: len(p) for n, p in unconnected.items()}),
            "vias": sum(1 for n in root.children if not n.is_atom and n.name == "via")}


def _via_node(v: dict, net: SExp, uid: str) -> SExp:
    num = write_layer.number
    return SExp.list("via", SExp.list("at", num(v["x"]), num(v["y"])), SExp.list("size", num(v["size"])),
                     SExp.list("drill", num(v["drill"])), SExp.list("layers", *(write_layer.string(la) for la in v["layers"])),
                     net, SExp.list("uuid", write_layer.string(uid)))


def _write(src: Path, entry: dict, tmp: Path, fill: Any, drc: Any) -> dict:
    pcb = checkpoint.copy_project(src, tmp, outputs=(f"{src.parent.name}{_OUT_SUFFIX}",), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    refill = fill or kicad_cli.refill_and_save
    refill(pcb)  # the baseline: KiCad's own refill of the unchanged copy
    before = _measure(pcb, drc)
    root = write_layer.load(pcb)
    table = raw_geometry.net_table(root)
    numbers = {name: num for num, name in table.items()}  # KiCad 9 and older: (net N); KiCad 10 has no table: (net "name")
    zone_nets = {raw_geometry.net_name(n, table) for n in root.children if not n.is_atom and n.name == "zone"}
    planned = []
    for v in entry["vias"]:
        if v["net"] not in zone_nets or (table and v["net"] not in numbers):
            raise checkpoint.Failed("error", f"net {v['net']} has no zone in the copy: nothing was written")
        uid = str(uuid.uuid4())
        net = SExp.list("net", write_layer.number(numbers[v["net"]]) if table else write_layer.string(v["net"]))
        root.append(_via_node(v, net, uid))
        planned.append(v | {"uuid": uid})
    write_layer.save(root, pcb)
    refill(pcb)
    return {"pcb": pcb, "before": before, "planned": planned, "drc": drc}


def _read_via(node: Any, table: dict[int, str]) -> dict:
    x, y = node_xy(node, "at")
    return {"x": x, "y": y, "size": node_num(node, "size"), "drill": node_num(node, "drill"),
            "layers": [str(v) for v in raw_geometry.child(node, "layers").values], "net": raw_geometry.net_name(node, table)}


def _verify(tmp: Path, state: dict) -> dict:
    pcb: Path = state["pcb"]
    name = pcb.name
    mm = checkpoint.mismatch
    try:
        fresh = write_layer.load(pcb)
        table = raw_geometry.net_table(fresh)
        by_uuid = {str(n.find("uuid").values[0]): n for n in fresh.children if not n.is_atom and n.name == "via" and n.find("uuid") is not None}
        wrong = []
        for v in state["planned"]:
            want = {k: v[k] for k in ("x", "y", "size", "drill", "layers", "net")}
            got = _read_via(by_uuid[v["uuid"]], table) if v["uuid"] in by_uuid else None
            if got != want:
                wrong.append(mm(name, f"via {v['uuid']}", want, got))
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"CRITICAL: the written board failed to re-read: {exc}", [mm(name, "board", "a board that parses", str(exc))]) from exc
    if wrong:
        raise checkpoint.NotVerified(f"CRITICAL: {len(wrong)} via(s) do not read back as planned", wrong)
    try:
        after = _measure(pcb, state["drc"])
    except (checkpoint.NotVerified, checkpoint.Failed):
        raise
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"the check could not run on the written copy: {exc}", [mm(name, "kicad-cli DRC", "a report", str(exc))]) from exc
    before = state["before"]
    if after["vias"] != before["vias"] + len(state["planned"]):
        raise checkpoint.NotVerified("CRITICAL: the via count is not the baseline plus the planned vias",
                                     [mm(name, "vias", before["vias"] + len(state["planned"]), after["vias"])])
    fills = _fill_changes(before["fills"], after["fills"])
    _refuse_lost_fill(fills, name)
    new = drc_compare.new_findings(before["errors"], after["errors"], name)
    if new:
        raise checkpoint.NotVerified(f"CRITICAL: {drc_compare.new_finding_reason(new)}; refused",
                                     drc_compare.new_finding_mismatches(new, name))
    net_groups.refuse_opened(before["groups"], after["groups"], name)
    had_fill = {key[:2] for key in before["fills"].by_layer}
    gained: dict[str, float] = {}
    for c in fills:
        if (c["zone"], c["layer"]) in had_fill and c["after"] > c["before"] + _AREA_TOL_MM2:
            gained[f"{c['zone']} {c['layer']}"] = gained.get(f"{c['zone']} {c['layer']}", 0.0) + c["after"] - c["before"]
    return {"vias_added": [{k: v[k] for k in ("uuid", "x", "y", "net", "area_layer")} for v in state["planned"]],
            "fill_area_gained_mm2": {k: round(v, 4) for k, v in gained.items()},
            "unconnected_after": sum(len(v) for v in after["unconnected"].values())}


@drc_compare.names_checks_off(links=True)
def confirm_stitching_vias(pcb_path: str | Path, revision_token: str, *, fill: Any = None, drc: Any = None) -> dict:
    """Apply a proposal onto a new revision, refill, reload and verify before it is moved into place."""
    src = Path(pcb_path)
    if refused := rule_files.refusal(src, "stitching vias (they refill and save the zones)"):
        return refused
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the stitching")
    if problem:
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(out_dir, source_pcb=src, write=lambda tmp: _write(src, entry, tmp, fill, drc), verify=_verify,
                                      success="stitched", before_verified="stitching failed before a revision was verified", note=_KEPT)
    if built["status"] == "stitched":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["verified"] = "reloaded from disk after a kicad-cli refill: vias exact, no fill area shrank, no new DRC error, no new unconnected item"
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
    return built
