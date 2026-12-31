"""Move named passives to the nearest free spot by the pin they serve (propose/confirm; GitHub issue 551).

The pin and the distances are those of ``check_passive_distance``. The search reads the board's constraints with the
reader of ``testpoint_placement`` (copper and holes, net class, pad and custom clearances, board edge and slots, rule
areas, courtyards); ``placement_drc_gate`` then has KiCad judge the result. What is not read or not known refuses:

- a custom rule of a kind that is neither modelled (``_MODELLED``) nor unable to limit where a footprint stands
  (``_NO_PLACEMENT``), and a negative minimum;
- a token of a board or footprint this module does not know (net ties among them);
- copper that is no pad, track, via or zone (text, graphics, dimensions on a copper layer);
- an unreadable outline, a footprint on neither side, an unresolved project.

The old place of every footprint stays occupied for the whole search, so a part that is not moved, for whatever
reason, is never overlapped. Only translation: side and angle stay.
"""

from __future__ import annotations

import copy
import math
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from boardproof import changed_copper, checkpoint, decoupling_copper, drc_compare, dru, edge_loops, kicad_cli, passive_distance, placement_anchor, placement_drc_gate, raw_geometry, write_layer
from boardproof import testpoint_placement as tpp

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "drift_detected: the project changed since the proposal; propose again"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_OUT_SUFFIX = "_passives"
_EPS = 1e-7

DEFAULT_CLEARANCE_MM = 0.25

_MODELLED = frozenset({"clearance", "hole_clearance", "hole_to_hole", "edge_clearance", "courtyard_clearance"})
_NO_PLACEMENT = frozenset({
    "track_width", "track_angle", "track_segment_length", "via_diameter", "via_count", "annular_width", "hole_size",
    "text_height", "text_thickness", "silk_clearance", "diff_pair_gap", "diff_pair_uncoupled", "length", "skew",
    "connection_width",
})
_BOARD_TOKENS = frozenset({
    "version", "generator", "generator_version", "general", "paper", "title_block", "layers", "setup", "property", "net",
    "footprint", "gr_line", "gr_rect", "gr_circle", "gr_arc", "gr_poly", "gr_curve", "gr_text", "gr_text_box", "segment",
    "arc", "via", "zone", "group", "dimension", "target", "image", "table", "generated", "embedded_fonts",
    "embedded_files", "point",
})
_FOOTPRINT_TOKENS = frozenset({
    "layer", "uuid", "tstamp", "tedit", "at", "locked", "placed", "descr", "tags", "path", "sheetname", "sheetfile",
    "attr", "model", "property", "pad", "zone", "group", "point", "dimension", "image", "table", "units", "version",
    "generator", "generator_version", "embedded_fonts", "embedded_files", "component_classes", "fp_line", "fp_rect",
    "fp_circle", "fp_arc", "fp_poly", "fp_curve", "fp_text", "fp_text_box", "fp_text_private", "clearance",
    "zone_connect", "thermal_width", "thermal_gap", "solder_mask_margin", "solder_paste_margin",
    "solder_paste_margin_ratio", "solder_paste_ratio", "duplicate_pad_numbers_are_jumpers", "jumper_pad_groups",
})
_OWN_COPPER = frozenset({"pad", "segment", "arc", "via", "zone", "generated"})

SENTENCE = (
    "Moves only the passives named (R, RN, RV, RT, C, L and FB references), each to the free spot nearest (on a search grid "
    "of 0.25 mm or coarser) the pin check_passive_distance pairs it with, on its side and at its angle, within "
    "max_distance_mm of that pin; a named part "
    "that stays is listed in not_moved with why. The search keeps the board's clearances (pad, net class, custom rules, "
    "holes, board edge and slots), rule areas, courtyards (a part without one counts by its pads) and clearance_mm "
    "between courtyards and to the edge, and treats the old place of every footprint as occupied. It refuses what it does "
    "not read: a custom rule of another kind (disallow among them, and physical_clearance, also written mechanical_clearance) or with a negative minimum, a "
    "net tie, an unknown token, copper that is no pad, track, via or zone. A locked or grouped footprint is not moved. "
    "KiCad's DRC then judges the move on a scratch copy before and after: a part it names at its new place is not moved, "
    "a new error that names no moved part refuses the call, and a project that hides such findings is refused. No track "
    "is moved: connections_lost names, item by item, what was joined and is not any more, and connections says "
    "incomplete when a net cannot be compared."
)

NOT_CHECKED = [
    "Not a verdict on layout quality, routing or the board: only a verify_board PASS is one.",
    "No electrical or thermal judgement: which pin a passive should serve is the pairing by net of check_passive_distance.",
    "Body outlines on fabrication layers are not read: a part without a courtyard counts by its pads.",
    "Translation only, one pass in the order named: parts are not turned, swapped or moved to the other side, and no spot "
    "is taken that a footprint stands on now.",
]


class _Refused(Exception):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code


_UNREAD = {"coverage_gaps": None, "not_measured": None}  # null: the call was refused before the passives were measured


def _error(code: str, reason: str, **extra: Any) -> dict:
    return {"status": "error", "code": code, "reason": reason, "summary": "Nothing is proposed.", "not_checked": NOT_CHECKED, **extra}


def _finite(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value >= 0


# --- what refuses the whole call -----------------------------------------------------------------


def _check_rules(src: Path) -> None:
    path = src.with_suffix(dru.DRU_SUFFIX)
    if not path.is_file():
        return
    rules, _version, problems = dru.parse(path.read_bytes().decode("utf-8"))
    if problems:
        raise _Refused("unread_rules", f"the custom rules file is not readable as KiCad loads it: {'; '.join(problems)}")
    for node in dru.tokenize(path.read_bytes().decode("utf-8")):
        for kind in dru.constraints_in(node):
            if kind not in _MODELLED | _NO_PLACEMENT:
                raise _Refused("unknown_constraint", f"the custom rules use the constraint {kind}, which the placement search does not know")
    for rule in rules:
        for c in rule.constraints:
            if c.kind in _MODELLED and c.min_mm is not None and c.min_mm < 0:
                raise _Refused("unknown_constraint", f"rule {rule.name!r} sets a negative {c.kind}, which the placement search does not model")


def _on_copper(node: Any) -> bool:
    return any(not c.is_atom and c.name in ("layer", "layers") and any(str(v).endswith(".Cu") for v in c.values) for c in node.children)


def _check_content(root: Any) -> None:
    """Unknown tokens and copper this module does not read as an obstacle."""
    stack: list[tuple[Any, str]] = []
    for node in root.children:
        if node.is_atom:
            continue
        if node.name not in _BOARD_TOKENS:
            raise _Refused("unknown_content", f"the board holds {node.name!r}, which the placement search does not know")
        if node.name == "footprint":
            for child in node.children:
                if child.is_atom:
                    continue
                if child.name not in _FOOTPRINT_TOKENS:
                    raise _Refused("unknown_content", f"footprint {raw_geometry.reference_of(node) or '?'} holds {child.name!r}, "
                                                      "which the placement search does not know")
                stack.append((child, f"footprint {raw_geometry.reference_of(node) or '?'}"))
        elif node.name not in ("layers", "setup"):
            stack.append((node, "the board"))
    while stack:
        node, where = stack.pop()
        if node.name in _OWN_COPPER:
            continue
        if _on_copper(node):
            raise _Refused("unread_copper", f"{where} has a {node.name} on a copper layer (text, graphic or dimension), which the "
                                            "placement search does not read as an obstacle")
        stack += [(c, where) for c in node.children if not c.is_atom]


def _grouped(root: Any) -> dict[str, str]:
    """uuid (in one spelling) -> the name of a group that lists it, at any depth."""
    out: dict[str, str] = {}
    for node in root.children:  # a group is a top-level node; one inside a footprint groups that footprint's own items
        if node.is_atom or node.name != "group":
            continue
        name = str(node.values[0]) if node.values else ""
        for members in [c for c in node.children if not c.is_atom and c.name == "members"]:
            for atom in members.children:
                if atom.is_atom:
                    out[drc_compare._as_one(atom.to_string().strip('"'))] = name
    return out


def _zone_nodes(root: Any) -> list[Any]:
    nodes = [z for z in root.children if not z.is_atom and z.name == "zone"]
    nodes += [z for fp in root.children if not fp.is_atom and fp.name == "footprint" for z in fp.children if not z.is_atom and z.name == "zone"]
    return [z for z in nodes if z.find("keepout") is None]


def _board_zones(root: Any) -> list[Any]:
    """The board's own copper zones: those KiCad refills (it stored no fill for one inside a footprint, measured with 10.0.9)."""
    return [z for z in root.children if not z.is_atom and z.name == "zone" and z.find("keepout") is None]


def _zones(root: Any) -> list[dict]:
    table = raw_geometry.net_table(root)
    return [{"net": raw_geometry.net_name(z, table), "uuid": raw_geometry.direct_uuid(z)} for z in _board_zones(root)]


# --- the parts -----------------------------------------------------------------------------------


class _Mover:
    """A named passive as the search moves it; ``items`` and ``part`` are what ``_Board.courtyard_blocked`` takes."""

    def __init__(self, part: placement_anchor.Part, items: tuple[Any, ...], keys: set[str]) -> None:
        self.part, self.items, self.keys = part, items, keys
        self.centre = part.at


def _mover(board: tpp._Board, part: placement_anchor.Part, grouped: dict[str, str], teardrops: set[str]) -> tuple[_Mover | None, str]:
    uid = raw_geometry.direct_uuid(part.node)
    ids = changed_copper._ids(part.node)
    if not uid:
        return None, "the footprint has no uuid"
    if max(board.uses[u] for u in ids) > 1 or board.shared.intersection(ids):
        return None, "it shares its uuid with another item of the board"
    if part.locked:
        return None, "locked: unlock it with lock_footprints first"
    if member := [grouped[u] for u in ids if u in grouped]:
        return None, f"member of group {member[0]!r}"
    if any(not c.is_atom and c.name == "zone" for c in part.node.children):
        return None, "it carries its own zone or rule area, which is not moved along"
    mine = {key: i for key, i in board.items.items() if i.parent is part.node}
    for item in mine.values():
        if board.shared.intersection(changed_copper._ids(item.node)):
            return None, "a pad of it shares its uuid with another item of the board"
        if raw_geometry.unsure_rings(item.node, board.layers):
            return None, "a pad of it is backdrilled, counterbored or countersunk"
    for pad in part.pads:
        if pad.carries_copper and (pad.chamfered or pad.remove_unused_layers or any(c.shape not in ("circle", "oval", "rect", "roundrect") for c in pad.copper)):
            return None, "a pad of it is not a plain circle, oval, rectangle or rounded rectangle on all its layers"
    if teardrops & {i.net for i in mine.values() if i.net}:
        return None, "a net of it has teardrops, which would stay at the old place"
    return _Mover(part, tuple(mine.values()), set(mine)), ""


def _pin_places(root: Any) -> dict[tuple[str, str, str], list[tuple[float, float]]]:
    """(reference, pad number, net) -> the pad centres, numbered and netted as ``check_passive_distance`` names them."""
    table = raw_geometry.net_table(root)
    nodes = [c for c in root.children if not c.is_atom and c.name == "footprint"]
    out: dict[tuple[str, str, str], list[tuple[float, float]]] = {}
    for node, fp in zip(nodes, raw_geometry.read_footprints(root), strict=True):
        pads = [c for c in node.children if not c.is_atom and c.name == "pad"]
        for pad_node, pad in zip(pads, fp.pads, strict=True):
            if pad.kind != "np_thru_hole":
                key = (fp.reference, pad.number or "(unnumbered)", raw_geometry.net_name(pad_node, table))
                out.setdefault(key, []).append(passive_distance._centre(pad))
    return out


def _ends(row: dict, ref: str, places: dict, bound: float) -> tuple[list[tuple[list, list]], tuple[list, list], float] | None:
    """``(others, target, distance)``: each end as (the passive's pad centres, the pin centres). ``target`` is the pair to
    bring near: the row's where it is over the bound, else its farther one. ``others`` are the ends within the bound now,
    which must stay so. None: nothing is over the bound."""
    def end(pad: str, net: str, pin: str) -> tuple[list, list]:
        part, number = pin.rsplit(".", 1)
        return places.get((ref, pad or "(unnumbered)", net), []), places.get((part, number, net), [])

    if row["over_threshold"]:
        chosen = {"pad": row["pad"], "net": row["net"], "pin": row["pin"], "distance_mm": row["distance_mm"]}
    elif "farther" in row:
        chosen = row["farther"]
    else:
        return None
    others = [end(p["pad"], p["net"], p["pin"]) for p in row["pads"]
              if p["distance_mm"] <= bound and (p["pad"], p["net"]) != (chosen["pad"], chosen["net"])]
    return others, end(chosen["pad"], chosen["net"], chosen["pin"]), chosen["distance_mm"]


def _reach(end: tuple[list, list], offsets: Any) -> Any:
    """Per offset the distance of the end's nearest passive pad to its nearest pin, the footprint moved by it."""
    import numpy as np

    pads, pins = end
    return np.min([np.hypot(*(offsets + np.array(pad) - np.array(pin)).T) for pad in pads for pin in pins], axis=0)


def _search(board: tpp._Board, mover: _Mover, others: list, target: tuple, bound: float) -> tuple[Any, float, float, str]:
    """``(offset, distance, step, "")`` of the free spot nearest the pin, or ``(None, 0, step, why)``."""
    import numpy as np
    import shapely

    pads, pins = target
    disc = shapely.union_all([shapely.Point(pin[0] - pad[0], pin[1] - pad[1]).buffer(bound) for pad in pads for pin in pins])
    offsets = tpp._grid(disc) if not disc.is_empty else np.zeros((0, 2))
    x0, y0, x1, y1 = disc.bounds if not disc.is_empty else (0, 0, 0, 0)
    step = max(tpp._STEP_MM, math.sqrt((x1 - x0) * (y1 - y0) / tpp._MAX_FILL_SPOTS))
    at = np.array(mover.part.at)
    offsets = np.round(np.round(offsets + at, 6) - at, 9)  # the places as they are written, on the nm grid
    if len(offsets):
        distance = np.round(_reach(target, offsets), 4)
        keep = distance <= bound
        for end in others:
            keep &= np.round(_reach(end, offsets), 4) <= bound
        offsets, distance = offsets[keep], distance[keep]
    if not len(offsets):
        return None, 0.0, step, f"no spot of the {step:g} mm grid brings it within {bound:g} mm of the pin and keeps its other ends within"
    blocked = np.zeros(len(offsets), dtype=bool)
    for item in mover.items:
        blocked |= board.copper_blocked(item, offsets, mover.keys)[0]
        for _on, core, r in item.holes:  # copper_blocked asks neither the edge nor the rule areas about a hole
            holes = tpp._shifted(core, offsets)
            blocked |= ~shapely.covers(board.area, holes) | (shapely.distance(holes, board.border) < r + board.edge - _EPS)
            for _layers, poly in board.keepouts:
                blocked |= shapely.distance(holes, poly) < r + _EPS
    blocked |= board.courtyard_blocked(mover, offsets)[0]
    for yard in board.courtyards[id(mover.part)].values():
        yards = tpp._shifted(yard, offsets)
        blocked |= ~shapely.covers(board.area, yards) | (shapely.distance(yards, board.border) < board.edge - _EPS)
    free = np.flatnonzero(~blocked)
    if not len(free):
        return None, 0.0, step, f"every spot of the {step:g} mm grid within {bound:g} mm of the pin is blocked"
    i = min(free, key=lambda k: (distance[k], offsets[k][0], offsets[k][1]))
    return offsets[i], float(distance[i]), step, ""


def _occupy(board: tpp._Board, mover: _Mover, offset: Any) -> None:
    """The new place as one more obstacle; the old one stays."""
    at = offset.reshape(1, 2)
    for n, item in enumerate(mover.items):
        ghost = copy.copy(item)
        ghost.shapes = [(la, tpp._shifted(c, at)[0], r) for la, c, r in item.shapes]
        ghost.holes = [(on, tpp._shifted(c, at)[0], r) for on, c, r in item.holes]
        board.items[f"moved {raw_geometry.direct_uuid(mover.part.node)} {n}"] = ghost
    part = replace(mover.part)
    board.parts.append(part)
    board.courtyards[id(part)] = {side: tpp._shifted(c, at)[0] for side, c in board.courtyards[id(mover.part)].items()}


# --- propose -------------------------------------------------------------------------------------


def _plan(src: Path, root: Any, names: list[str], bound: float, clearance: float, power_nets: list[str] | None,
          measured: dict) -> dict:
    """The moves and the parts that stay; ``measured`` takes the check's coverage as soon as it is known."""
    import numpy as np

    _check_content(root)
    _check_rules(src)
    board = tpp._Board(src, root)
    if unknown := sorted(p.reference or "?" for p in board.parts if not p.side_known):
        raise _Refused("unread_board", f"the side of footprint(s) {', '.join(unknown)} is neither F.Cu nor B.Cu")
    board.courtyard_gap = max(board.courtyard_gap, clearance)
    board.edge = max(board.edge, clearance) + edge_loops.SAMPLING_TOL_MM

    passive = [r for r in names if passive_distance._PASSIVE_REF.match(r)]
    report = passive_distance.check_passive_distance(
        src, passives=passive or None, max_distance_mm=bound, power_nets=power_nets, detail=True)
    if "summary" not in report:
        raise _Refused("check_failed", f"check_passive_distance: {report.get('reason')}")
    if rails := report["classification"]["unknown_power_nets"]:
        raise _Refused("unknown_power_nets", f"power_nets names no net of the board: {', '.join(rails)}")
    measured |= {"coverage_gaps": report["summary"]["coverage_gaps"], "not_measured": report["not_measured"]}
    rows = {r["reference"]: r for r in report["passives"]}
    unmeasured_why = {ref: why for why, refs in report["not_measured"]["by_reason"].items() for ref in refs}

    every = [raw_geometry.reference_of(n) or "" for n in root.children if not n.is_atom and n.name == "footprint"]
    parts = {p.reference: p for p in board.parts}
    grouped = _grouped(root)
    teardrops = {raw_geometry.net_name(z, raw_geometry.net_table(root)) for z in _zone_nodes(root)
                 if (attr := raw_geometry.child(z, "attr")) is not None and raw_geometry.child(attr, "teardrop") is not None}
    places = _pin_places(root)
    moves: list[dict] = []
    not_moved: list[dict] = []
    for ref in names:
        def stays(why: str, ref: str = ref) -> None:
            not_moved.append({"reference": ref, "reason": why})

        if not passive_distance._PASSIVE_REF.match(ref):
            stays("not a passive reference (R, RN, RV, RT, C, L or FB and a number)")
        elif every.count(ref) != 1:
            stays("no footprint has this reference" if not every.count(ref) else "several footprints have this reference")
        elif ref not in rows:
            stays(f"check_passive_distance did not measure it: {unmeasured_why.get(ref, 'no reason given')}")
        elif (ends := _ends(rows[ref], ref, places, bound)) is None:
            stays(f"every measured end is within {bound:g} mm of its pin already")
        elif ref not in parts:
            stays("it has no courtyard and no pad to measure")
        else:
            others, target, was = ends
            mover, why = _mover(board, parts[ref], grouped, teardrops)
            if mover is None:
                stays(why)
                continue
            if not all(pads and pins for pads, pins in (target, *others)):
                stays("a pad or pin that check_passive_distance names was not found on the board")
                continue
            here = np.zeros((1, 2))
            if abs(float(_reach(target, here)[0]) - was) > 1e-3:
                stays("its distance to the pin does not read as check_passive_distance measured it")
                continue
            offset, value, step, why = _search(board, mover, others, target, bound)
            if offset is None:
                stays(why)
                continue
            _occupy(board, mover, offset)
            old = mover.part.at
            row = rows[ref]
            chosen = row if row["over_threshold"] else row["farther"]
            moves.append({"reference": ref, "from": list(old), "to": [round(float(old[0] + offset[0]), 6), round(float(old[1] + offset[1]), 6)],
                          "angle": mover.part.angle, "pad": chosen["pad"], "net": chosen["net"], "pin": chosen["pin"],
                          "distance_before_mm": was, "distance_after_mm": value, "search_step_mm": step,
                          "nets": sorted({i.net for i in mover.items if i.net})})
    return {
        "moves": moves, "not_moved": not_moved,
        **measured,
        "footprints_without_courtyard_and_pad": sorted(board.unmeasured),
        "notes": board.notes,
    }


def _proof(src: Path, plan: dict, out_dir: Path) -> dict:
    """Has KiCad judge ``plan``'s moves and takes out those it names, until none is named."""
    moves = plan["moves"]
    with placement_drc_gate.Gate(src, outputs=(out_dir.name,)) as gate:
        while moves:
            judged = gate.check({m["reference"]: tuple(m["to"]) for m in moves})
            refused = {ref: "KiCad's DRC names it at its new place: " + "; ".join(found) for ref, found in judged["blocked"].items()}
            for net, why in judged["nets_not_compared"].items():
                for m in moves:
                    if net in m["nets"]:
                        refused.setdefault(m["reference"], f"what it would disconnect on net {net} cannot be told: {why}")
            if not refused:
                return judged
            plan["not_moved"] += [{"reference": m["reference"], "reason": refused[m["reference"]]} for m in moves if m["reference"] in refused]
            kept = [m for m in moves if m["reference"] not in refused]
            if len(kept) == len(moves):
                raise placement_drc_gate.Refused(f"KiCad's DRC names footprint(s) {', '.join(refused)} that are not moved")
            moves = plan["moves"] = kept
    return _nothing_judged()


def _nothing_judged() -> dict:
    return {"warnings": {}, "other_warnings_rose": {}, "warnings_cut_off": [], "connections_lost": [], "nets_not_compared": {}}


def _breaks(out: dict) -> bool:
    """Whether the move may not be read as all is well (issue 894)."""
    return bool(out["connections_lost"]) or out["connections"] == "incomplete"


def _summary(out: dict) -> str:
    text = [f"{len(out['moves'])} passive(s) to move, {len(out['not_moved'])} named stay."]
    if not out["moves"]:
        text.append("Nothing moves.")
    else:
        lost = len(out["connections_lost"])
        text.append(f"{lost} connection(s) lost (connections_lost)." if lost else "No lost connection was found among what was compared.")
    if out["connections"] == "incomplete":
        text.append(f"The connection check is INCOMPLETE: {len(out['nets_not_compared'])} net(s) could not be compared.")
    if out["zones_refilled_on_confirm"]:
        text.append(f"The board has {len(out['zones_refilled_on_confirm'])} zone(s); their stored fill is stale until the confirm refills them.")
    if out["coverage_gaps"]:
        text.append(f"check_passive_distance did not cover everything: {', '.join(out['coverage_gaps'])}.")
    return " ".join(text)


@drc_compare.names_checks_off(warnings=True, links=True)
@checkpoint.reads_before_issue
def propose_passive_placement(
    pcb_path: str | Path,
    passives: list[str],
    max_distance_mm: float = passive_distance.DEFAULT_MAX_DISTANCE_MM,
    clearance_mm: float = DEFAULT_CLEARANCE_MM,
    power_nets: list[str] | None = None,
    output_dir: str | Path | None = None,
) -> dict:
    """Dry run: where each named passive would go. Writes nothing to the board."""
    src = Path(pcb_path)
    for name, value in (("max_distance_mm", max_distance_mm), ("clearance_mm", clearance_mm)):
        if not _finite(value):
            return _error("invalid_argument", f"{name} must be a finite number of at least 0")
    for name, value, optional in (("passives", passives, False), ("power_nets", power_nets, True)):
        if optional and value is None:
            continue
        if not (isinstance(value, list) and value and all(isinstance(v, str) and v for v in value)):
            return _error("invalid_argument", f"{name} must be a non-empty list of names")
    if odd := sorted(r for r in passives if set(r) & set("*?[")):
        return _error("invalid_argument", f"passives takes exact references, not patterns: {', '.join(odd)}")
    if not src.is_file():
        return _error("file_not_found", f"file not found: {pcb_path}")
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(src.resolve(), _OUT_SUFFIX)
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the passive placement"):
        return _error("invalid_output_dir", problem)
    plan: dict = {}
    measured: dict = {}
    try:
        root = write_layer.load(src)
        plan = _plan(src, root, list(dict.fromkeys(passives)), float(max_distance_mm), float(clearance_mm), power_nets, measured)
        judged = _proof(src, plan, out_dir) if plan["moves"] else _nothing_judged()
        zones = _zones(root) if plan["moves"] else []
    except _Refused as exc:
        return _error(exc.code, str(exc), **(_UNREAD | measured))
    except placement_drc_gate.Refused as exc:
        return _error("not_proven", str(exc), **(_UNREAD | measured))
    except Exception as exc:  # noqa: BLE001 - what cannot be read is never free
        return _error("unread_board", f"the board could not be read: {exc}", **(_UNREAD | measured))
    moved = {m["reference"] for m in plan["moves"]}
    out = {
        **plan,
        "moves": [{k: v for k, v in m.items() if k != "nets"} for m in plan["moves"]],
        "connections_lost": judged["connections_lost"],
        "connections": "nothing_moves" if not moved else "incomplete" if judged["nets_not_compared"] else "compared",
        "nets_not_compared": judged["nets_not_compared"],
        "new_warnings": {ref: rows for ref, rows in judged["warnings"].items() if ref in moved},
        "other_warnings_rose": judged["other_warnings_rose"],
        "warnings_cut_off": judged["warnings_cut_off"],
        "zones_refilled_on_confirm": zones,
        "threshold_mm": max_distance_mm,
        "clearance_mm": clearance_mm,
        "not_checked": NOT_CHECKED,
    }
    out["summary"] = _summary(out)
    if not moved:
        return {"status": "nothing_to_do", "revision_token": None, **out}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "findings": out})
    except checkpoint.Refused as exc:
        return _error("not_proven", str(exc), **measured)
    return {"status": decoupling_copper.INCOMPLETE if _breaks(out) else "proposed", "revision_token": token,
            "output_pcb": str(out_dir / src.name), **out,
            "note": "Positions are page (at x y). Call confirm_passive_placement to write a new revision; the source stays untouched."}


# --- confirm -------------------------------------------------------------------------------------


def _write(src: Path, entry: dict, tmp: Path) -> dict:
    """The revision: the copy with the footprints moved. A board with zones is refilled and saved by KiCad before the move
    (the ``baseline`` it may differ from in the moved footprints' x y alone) and again after it."""
    pcb = checkpoint.copy_project(src, tmp, outputs=(Path(entry["out_dir"]).name,), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    zoned = bool(_board_zones(write_layer.load(pcb)))
    if zoned:
        kicad_cli.refill_and_save(pcb)
    baseline = write_layer.load(pcb)
    try:
        placement_anchor.write_positions(pcb, {m["reference"]: tuple(m["to"]) for m in entry["findings"]["moves"]})
    except placement_anchor.NotVerified as exc:
        raise checkpoint.Failed("error", f"the written copy is not the intended change: {exc}", ok=False, code=checkpoint.WRITE_NOT_VERIFIED) from exc
    if zoned:
        kicad_cli.refill_and_save(pcb)
    return {"pcb": pcb, "baseline": baseline}


def _verify(src: Path, entry: dict):
    moves = {m["reference"]: m for m in entry["findings"]["moves"]}

    def verify(_tmp: Path, state: dict) -> dict:
        pcb, baseline = state["pcb"], state["baseline"]
        mm = checkpoint.mismatch
        try:
            root = write_layer.load(pcb)
            uids = {raw_geometry.direct_uuid(n) for n in baseline.children
                    if not n.is_atom and n.name == "footprint" and raw_geometry.reference_of(n) in moves}
            was, now = tpp._rest(baseline, uids, set()), tpp._rest(root, uids, set())
            bad = [mm(pcb.name, "another node", "unchanged", text[:200]) for text in (now - was) + (was - now)]
            at = {raw_geometry.reference_of(n): list(raw_geometry.at_of(n, "a moved footprint")[:2])
                  for n in root.children if not n.is_atom and n.name == "footprint" and raw_geometry.direct_uuid(n) in uids}
        except Exception as exc:  # noqa: BLE001
            raise checkpoint.NotVerified(f"the revision cannot be read back: {exc}", [mm(pcb.name, "board", "readable", str(exc))]) from exc
        bad += [mm(pcb.name, f"{ref} (at)", m["to"], at.get(ref)) for ref, m in moves.items()
                if ref not in at or math.dist(at[ref], m["to"]) > 1e-6]
        if bad:
            raise checkpoint.NotVerified(f"{len(bad)} mismatch(es) found after reloading the revision", bad)
        try:
            with placement_drc_gate.Gate(src, outputs=(Path(entry["out_dir"]).name,)) as gate:
                judged = gate.judge(pcb, set(moves))
        except placement_drc_gate.Refused as exc:
            raise checkpoint.NotVerified(f"the written board is not proven: {exc}", [mm(pcb.name, "DRC and link proof", "proven", str(exc))]) from exc
        proposed = [(r["net"], r["text"]) for r in entry["findings"]["connections_lost"]]
        bad = [mm(pcb.name, f"DRC on {ref}", "no finding", "; ".join(found)) for ref, found in judged["blocked"].items()]
        bad += [mm(pcb.name, f"connections on {r['net']}", "only those the proposal named", r["text"])
                for r in judged["connections_lost"] if (r["net"], r["text"]) not in proposed]
        bad += [mm(pcb.name, f"connections on {net}", "compared", why) for net, why in judged["nets_not_compared"].items()
                if net not in entry["findings"]["nets_not_compared"]]
        if bad:
            raise checkpoint.NotVerified(f"{len(bad)} finding(s) on the written board that the proposal did not have", bad)
        return {"verified": "reloaded from disk: apart from zone fill only the moved passives' (at x y) differ, and KiCad's DRC and "
                            "the link comparison of the written board find nothing the proposal did not"}

    return verify


@drc_compare.names_checks_off(warnings=True, links=True)
def confirm_passive_placement(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a propose_passive_placement proposal onto a new board revision, verified before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        if refused["reason"] == _DRIFT:
            refused["code"] = "drift_detected"
        return refused
    out_dir = Path(entry["out_dir"])
    findings = entry["findings"]
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the passive placement"):
        return _error("invalid_output_dir", problem)
    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=lambda tmp: _write(src, entry, tmp), verify=_verify(src, entry), success="placed",
        before_verified="the passive placement failed before a revision was verified", note=_KEPT)
    built |= {k: findings[k] for k in ("coverage_gaps", "not_measured", "not_checked", "not_moved")}
    if built["status"] != "placed":
        built["summary"] = "Nothing was written."
        return built
    _PENDING.spend(revision_token)
    built |= findings
    built["output_pcb"] = str(out_dir / src.name)
    zones = built.pop("zones_refilled_on_confirm")
    built["zones_refilled"] = zones
    built["summary"] = _summary(findings | {"zones_refilled_on_confirm": []}).replace("to move", "moved") + (
        f" {len(zones)} zone(s) were refilled." if zones else "")
    built["note"] = "This is not a routing or done claim: only verify_board produces one."
    if _breaks(findings):
        built["status"] = decoupling_copper.INCOMPLETE  # written all the same: output_pcb says so
    return built
