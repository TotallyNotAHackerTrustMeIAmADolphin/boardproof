"""Move passives that sit far from the pin they serve to the nearest free spot (propose/confirm; GitHub issue 551).

Follow-up to ``check_passive_distance`` (issue 536). Reuses:
- ``passive_distance.check_passive_distance`` to find flagged passives and their serving pin;
- ``raw_geometry`` for every pad and pin centre (never ``kicad_tools`` convenience properties);
- ``edge_loops.classify`` for the raw Edge.Cuts outer outline and slots;
- ``placement_anchor.read_parts`` / ``write_positions`` / ``posed_tree`` for bounding boxes, lock checks and saves;
- ``decoupling_copper.report`` for copper hits, lost connections and zones needing a refill;
- ``checkpoint.Pending`` / ``build_revision`` for the revision token, drift guard, lock guard and verify-before-replace.

The caller can choose which flagged passives to move via ``passives``: rows whose two ends disagree about the bound
(``ends_disagree``) are often pull-ups fed by a power plane and need no move, so by default only ``over_threshold`` rows
are selected and ``ends_disagree`` rows are listed under ``ends_disagree_skipped`` unless named in ``passives`` or
``include_ends_disagree=True``.

Propose and confirm both put the move to KiCad's DRC (``placement_drc_gate``): a part named by a finding there is not
placed. Confirm writes a NEW revision (never in place), reloads both source and written board, and refuses with
``write_not_verified`` if any footprint was added, removed, or sits anywhere other than its planned raw ``(at x y angle)``,
or the DRC names a moved part.
"""

from __future__ import annotations

import math
import time
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from boardproof import (
    board_groups,
    checkpoint,
    decoupling_copper,
    edge_loops,
    passive_distance,
    placement_anchor,
    placement_drc_gate,
    raw_geometry,
    write_layer,
)

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "drift_detected: the project changed since the proposal; propose again"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_OUT_SUFFIX = "_passives"
_POS_TOL = 1e-6
_MIN_IMPROVE_MM = 1e-6
_MAX_GRID_POINTS = 250_000

DEFAULT_GRID_STEP_MM = 0.5
DEFAULT_CLEARANCE_MM = 0.25

SENTENCE = (
    "Moves passives reported far from the pin they serve by check_passive_distance to the nearest free spot on the same "
    "board side (translation only; angle stays). By default selects only over_threshold rows and leaves ends_disagree rows "
    "(for example pull-ups fed by a power plane) under ends_disagree_skipped so the caller can choose them via passives or "
    "include_ends_disagree=true. Writes nothing on propose; returns a revision_token for confirm_passive_placement. "
    "Checks board outline (with cutout slots), same-side part boxes plus clearance_mm, and reports copper impact via "
    "copper_hits, lost_connections and zone_refill (nothing is rerouted). Refuses on any parse gap, unknown pattern, "
    "shared reference, unmeasurable target, a target locked itself or by its group, or a target carrying its own zone. "
    "coverage_gaps and not_measured name what the check could not judge. KiCad's DRC (zones refilled in memory) judges "
    "the move on a scratch copy, before and after: a part named by an error-level or a copper, courtyard, edge, hole or "
    "rule-area finding at its new place, or touching copper of another net, is listed under not_placed and not moved (no "
    "second spot is tried); warnings and unconnected_new list the rest. The call refuses where the project hides such "
    "findings, the DRC fails or a new finding names no moved part."
)

NOT_CHECKED = [
    "Not a verdict on layout quality and not verify_board.",
    "Translation only: rotation is kept unchanged, and a side is never changed.",
    "Free spots are searched with part boxes (courtyard and pads) and the board outline on a grid of grid_step_mm; "
    "each found spot is then judged by KiCad's DRC, and a refused part gets no second spot.",
    "Copper impact is read from the board as it is; moved tracks and vias are not rerouted and the zone fill of the revision is not made anew (the DRC refills in memory only).",
]


def _error(code: str, reason: str, **extra: Any) -> dict:
    return {"status": "error", "code": code, "reason": reason, **extra}


def _finite_number(value: Any, *, allow_zero: bool) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return False
    return value >= 0 if allow_zero else value > 0


def _pad_centre(pad: raw_geometry.PadGeometry) -> tuple[float, float]:
    return raw_geometry.place(pad.at_mm, pad.angle_deg, pad.offset_mm)


def _split_pin(pin_label: str) -> tuple[str, str] | None:
    if "." not in pin_label:
        return None
    ref, pin_num = pin_label.rsplit(".", 1)
    if not ref:
        return None
    return ref, pin_num


def _find_free_spot(
    part: placement_anchor.Part,
    pad_dx: float,
    pad_dy: float,
    pin_xy: tuple[float, float],
    cur_dist: float,
    occupied: dict[int, tuple[placement_anchor.Part, dict[str, tuple[placement_anchor.Box, ...]]]],
    inner_area: Any,
    area_bounds: tuple[float, float, float, float],
    grid_step_mm: float,
    search_radius_mm: float,
    clearance_mm: float,
) -> tuple[tuple[float, float], float] | None:
    """Return ``((x, y), new_dist_mm)`` for the closest free spot strictly closer than ``cur_dist``, or ``None``."""
    import shapely

    ideal_x = pin_xy[0] - pad_dx
    ideal_y = pin_xy[1] - pad_dy
    min_bx, min_by, max_bx, max_by = area_bounds
    n = max(1, int(math.ceil(search_radius_mm / grid_step_mm)))

    candidates: list[tuple[float, float, float]] = []
    for ix in range(-n, n + 1):
        cx = ideal_x + ix * grid_step_mm
        if cx < min_bx or cx > max_bx:
            continue
        for iy in range(-n, n + 1):
            cy = ideal_y + iy * grid_step_mm
            if cy < min_by or cy > max_by:
                continue
            dx = cx - ideal_x
            dy = cy - ideal_y
            dist = math.hypot(dx, dy)
            if dist <= search_radius_mm + 1e-9 and dist < cur_dist - _MIN_IMPROVE_MM:
                candidates.append((dist, round(cx, 6), round(cy, 6)))

    candidates.sort(key=lambda c: (round(c[0], 6), c[1], c[2]))
    part_id = id(part)
    moving_sides = part.sides()
    other_boxes = [
        (side, ob)
        for oid, (_opart, ob_by_side) in occupied.items()
        if oid != part_id
        for side in moving_sides
        for ob in ob_by_side.get(side, ())
    ]

    for dist, cx, cy in candidates:
        dx = cx - part.at[0]
        dy = cy - part.at[1]
        cand_box = placement_anchor.shift(part.box, dx, dy)
        box_poly = shapely.box(cand_box[0], cand_box[1], cand_box[2], cand_box[3])
        if not inner_area.covers(box_poly):
            continue
        cand_by_side = {side: part.boxes_on(side, cand_box) for side in moving_sides}
        blocked = False
        for side, ob in other_boxes:
            for cb in cand_by_side[side]:
                inflated = (cb[0] - clearance_mm, cb[1] - clearance_mm, cb[2] + clearance_mm, cb[3] + clearance_mm)
                if placement_anchor.overlap(inflated, ob):
                    blocked = True
                    break
            if blocked:
                break
        if not blocked:
            return (cx, cy), round(dist, 4)
    return None


def _centres(
    fp_geos: dict[str, raw_geometry.FootprintGeometry],
    fp_nets: dict[str, dict[int, str]],
    ref: str,
    pad_number: str,
    net: str,
) -> list[tuple[float, float]]:
    """The centres of every pad of ``ref`` with this number on this net: several pads can share both."""
    fp = fp_geos.get(ref)
    if fp is None:
        return []
    want = "" if pad_number == "(unnumbered)" else pad_number
    nets = fp_nets.get(ref, {})
    return [
        _pad_centre(pad)
        for idx, pad in enumerate(fp.pads)
        if pad.kind != "np_thru_hole" and pad.number == want and nets.get(idx) == net
    ]


def _locked_group_keys(root: Any) -> set[str]:
    """The member keys of every locked group, through nested groups (KiCad treats a member as locked)."""
    groups = [c for c in root.children if not c.is_atom and c.name == "group"]
    by_key = {key: g for g in groups for key in board_groups.node_keys(g)}
    todo = [g for g in groups if placement_anchor.is_locked(g)]
    keys: set[str] = set()
    while todo:
        for member in board_groups._members(todo.pop()):
            key = board_groups.member_key(member)
            if key not in keys:
                keys.add(key)
                if key in by_key:
                    todo.append(by_key[key])
    return keys


def _normalise_copper(copper: dict[str, Any]) -> dict[str, Any]:
    """Rename decoupling_copper's capacitor-specific keys to reference/references for general passives."""
    out = dict(copper)
    lost = out.get("lost_connections")
    if isinstance(lost, list):
        out["lost_connections"] = [
            {("reference" if k == "capacitor" else k): v for k, v in row.items()}
            for row in lost
        ]
    zones = out.get("zone_refill")
    if isinstance(zones, list):
        out["zone_refill"] = [
            {("references" if k == "capacitors" else k): v for k, v in row.items()}
            for row in zones
        ]
    return out


def _summary(findings: dict) -> str:
    moved = findings["moved"]
    hits = findings["copper_hits"]
    lost = findings["lost_connections"]
    zones = findings["zone_refill"]
    if hits is None or lost is None or zones is None:
        return f"Proposed {len(moved)} passive move(s); copper impact could not be fully read (see copper_check)."
    hit_count = sum(len(v) for v in hits.values())
    lost_count = sum(len(row["items"]) for row in lost)
    incomplete = "" if findings["copper_check"]["status"] == "complete" else " The copper check is incomplete (see copper_check)."
    return (
        f"Proposed {len(moved)} passive move(s); {hit_count} copper hit(s), {lost_count} lost connection(s), "
        f"{len(zones)} zone(s) needing refill.{incomplete}"
    )


def propose_passive_placement(
    pcb_path: str | Path,
    passives: list[str] | None = None,
    *,
    parts: list[str] | None = None,
    max_distance_mm: float = passive_distance.DEFAULT_MAX_DISTANCE_MM,
    power_nets: list[str] | None = None,
    use_name_patterns: bool = True,
    include_ends_disagree: bool = False,
    grid_step_mm: float = DEFAULT_GRID_STEP_MM,
    search_radius_mm: float | None = None,
    clearance_mm: float = DEFAULT_CLEARANCE_MM,
    output_dir: str | Path | None = None,
) -> dict:
    """Propose moving flagged far passives to the nearest free spot on the same board side."""
    src = Path(pcb_path)
    if not src.is_file():
        return _error("file_not_found", f"file not found: {pcb_path}")
    if not _finite_number(max_distance_mm, allow_zero=True):
        return _error("invalid_argument", "max_distance_mm must be a finite number of at least 0")
    if not _finite_number(grid_step_mm, allow_zero=False):
        return _error("invalid_argument", "grid_step_mm must be a finite number greater than 0")
    if search_radius_mm is not None and not _finite_number(search_radius_mm, allow_zero=False):
        return _error("invalid_argument", "search_radius_mm must be a finite number greater than 0, or omitted")
    if not _finite_number(clearance_mm, allow_zero=True):
        return _error("invalid_argument", "clearance_mm must be a finite number of at least 0")
    if not isinstance(use_name_patterns, bool):
        return _error("invalid_argument", "use_name_patterns must be true or false")
    if not isinstance(include_ends_disagree, bool):
        return _error("invalid_argument", "include_ends_disagree must be true or false")
    for name, value in (("passives", passives), ("parts", parts), ("power_nets", power_nets)):
        if not (value is None or (isinstance(value, list) and bool(value) and all(isinstance(v, str) for v in value))):
            return _error("invalid_argument", f"{name} must be a non-empty list of strings, or omitted")

    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, _OUT_SUFFIX)
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the passive placement"):
        return _error("invalid_output_dir", problem)

    report = passive_distance.check_passive_distance(
        src,
        passives=passives,
        parts=parts,
        max_distance_mm=max_distance_mm,
        power_nets=power_nets,
        use_name_patterns=use_name_patterns,
        detail=True,
    )
    if "summary" not in report:
        return _error("parse_gap", f"check_passive_distance failed: {report.get('reason')}")

    unknown = report["classification"]["unknown_patterns"]
    if unknown:
        return _error("parse_gap", f"unknown pattern(s): {', '.join(unknown)}", unknown_patterns=unknown)
    unknown_rails = report["classification"]["unknown_power_nets"]
    if unknown_rails:
        return _error("parse_gap", f"unknown power net(s): {', '.join(unknown_rails)}", unknown_power_nets=unknown_rails)

    try:
        root = write_layer.load(src)
        unmeasured: list[str] = []
        parts_list = placement_anchor.read_parts(root, unmeasured=unmeasured)
        fp_list = raw_geometry.read_footprints(root)
        table = raw_geometry.net_table(root)
    except Exception as exc:  # noqa: BLE001
        return _error("parse_gap", f"could not read the board: {exc}")

    fp_nodes = [n for n in root.children if not n.is_atom and n.name == "footprint"]
    references = [raw_geometry.reference_of(n) or "" for n in fp_nodes]
    duplicates = {r for r in references if r and references.count(r) > 1}
    parts_by_ref = {p.reference: p for p in parts_list if p.reference}
    fp_geos = {fp.reference: fp for fp in fp_list if fp.reference and fp.reference not in duplicates}
    fp_nets: dict[str, dict[int, str]] = {}
    for fp_node, fp_geo in zip(fp_nodes, fp_list, strict=True):
        if fp_geo.reference and fp_geo.reference not in duplicates:
            pad_nodes = [c for c in fp_node.children if not c.is_atom and c.name == "pad"]
            fp_nets[fp_geo.reference] = {
                idx: raw_geometry.net_name(pnode, table) for idx, pnode in enumerate(pad_nodes)
            }

    dup_passives = report["not_measured"]["by_reason"].get("duplicate_reference", [])
    if passives is not None:
        matched_dups = sorted(r for r in duplicates if any(fnmatchcase(r, pat) for pat in passives))
        if matched_dups:
            return _error(
                "ambiguous_reference",
                f"target reference(s) shared by multiple footprints: {matched_dups}",
            )
        skipped_matches: list[dict[str, str]] = []
        for reason, refs in report["not_measured"]["by_reason"].items():
            for ref in refs:
                if any(fnmatchcase(ref, pat) for pat in passives):
                    skipped_matches.append({"reference": ref, "reason": reason})
        if skipped_matches:
            return _error(
                "parse_gap",
                "check_passive_distance could not measure one or more selected passives",
                not_measured=skipped_matches,
            )
    elif dup_passives:
        return _error(
            "ambiguous_reference",
            f"duplicate passive reference(s) on board: {sorted(dup_passives)}",
        )

    coverage = {
        "coverage_gaps": report["summary"]["coverage_gaps"],
        "not_measured": report["not_measured"],
        "partly_measured": report["partly_measured"],
        "unreferenced_footprints": report["unreferenced_footprints"],
    }
    rows_by_ref = {r["reference"]: r for r in report["passives"]}
    targets: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    ends_disagree_skipped: list[str] = []

    if passives is not None:
        for ref, row in sorted(rows_by_ref.items()):
            if row["over_threshold"]:
                targets.append({
                    "reference": ref,
                    "pad": row["pad"],
                    "net": row["net"],
                    "pin": row["pin"],
                    "distance_mm": row["distance_mm"],
                    "trigger": "over_threshold",
                })
            elif "farther" in row:
                far = row["farther"]
                targets.append({
                    "reference": ref,
                    "pad": far["pad"],
                    "net": far["net"],
                    "pin": far["pin"],
                    "distance_mm": far["distance_mm"],
                    "trigger": "ends_disagree",
                })
            else:
                skipped.append({"reference": ref, "reason": "already_within_threshold"})
    else:
        for ref, row in sorted(rows_by_ref.items()):
            if row["over_threshold"]:
                targets.append({
                    "reference": ref,
                    "pad": row["pad"],
                    "net": row["net"],
                    "pin": row["pin"],
                    "distance_mm": row["distance_mm"],
                    "trigger": "over_threshold",
                })
            elif "farther" in row:
                if include_ends_disagree:
                    far = row["farther"]
                    targets.append({
                        "reference": ref,
                        "pad": far["pad"],
                        "net": far["net"],
                        "pin": far["pin"],
                        "distance_mm": far["distance_mm"],
                        "trigger": "ends_disagree",
                    })
                else:
                    ends_disagree_skipped.append(ref)

    if not targets:
        return {
            "status": "nothing_to_do",
            "revision_token": None,
            "reason": "no passives selected to move",
            "skipped": skipped,
            "ends_disagree_skipped": sorted(ends_disagree_skipped),
            **coverage,
        }

    target_refs = [t["reference"] for t in targets]
    if dup_targets := sorted(set(target_refs) & duplicates):
        return _error("ambiguous_reference", f"target reference(s) shared by multiple footprints: {dup_targets}")
    if bad := sorted(r for r in target_refs if r in unmeasured or r not in parts_by_ref):
        return _error("parse_gap", f"target passive(s) have no measurable courtyard or pad: {bad}")
    grouped = _locked_group_keys(root)
    if locked := sorted(r for r in target_refs if parts_by_ref[r].locked or board_groups.node_keys(parts_by_ref[r].node) & grouped):
        return _error("locked_footprint", f"target passive(s) are locked, themselves or by their group: {locked}")
    if zoned := sorted(r for r in target_refs if any(not c.is_atom and c.name == "zone" for c in parts_by_ref[r].node.children)):
        return _error("parse_gap", f"target passive(s) carry their own zone or rule area, which this tool does not move along: {zoned}")

    import shapely

    outline = edge_loops.classify(root)
    if outline.outer is None or outline.problems:
        return _error(
            "parse_gap",
            "the board outline (Edge.Cuts) is not one closed outline: " + "; ".join(outline.problems),
        )
    area = shapely.Polygon(outline.outer.points, [s.points for s in outline.slots])
    inner_area = area.buffer(-clearance_mm) if clearance_mm > 0 else area
    if inner_area.is_empty:
        return _error("parse_gap", f"board outline is empty after applying clearance_mm={clearance_mm}")
    area_bounds = area.bounds

    radius = search_radius_mm if search_radius_mm is not None else max(max_distance_mm, 5.0)
    n_grid = max(1, int(math.ceil(radius / grid_step_mm)))
    grid_points = (2 * n_grid + 1) ** 2
    if grid_points > _MAX_GRID_POINTS:
        return _error(
            "invalid_argument",
            f"search grid too large ({grid_points} points > {_MAX_GRID_POINTS}); increase grid_step_mm or reduce search_radius_mm",
        )

    # Validate pad and pin geometry for every target before searching.
    resolved_targets: list[dict[str, Any]] = []
    for t in sorted(targets, key=lambda item: (-item["distance_mm"], item["reference"])):
        ref = t["reference"]
        own = _centres(fp_geos, fp_nets, ref, t["pad"], t["net"])
        if not own:
            return _error("parse_gap", f"could not read pad {t['pad']!r} of {ref}")
        split = _split_pin(t["pin"])
        pins = _centres(fp_geos, fp_nets, split[0], split[1], t["net"]) if split else []
        if not pins:
            return _error("parse_gap", f"could not read pin {t['pin']!r} served by {ref}")
        part = parts_by_ref[ref]
        # the nearest pair, as check_passive_distance measures it
        raw_dist, pad_xy, pin_xy = min((math.dist(a, b), a, b) for a in own for b in pins)
        resolved_targets.append({
            **t,
            "part": part,
            "pad_dx": pad_xy[0] - part.at[0],
            "pad_dy": pad_xy[1] - part.at[1],
            "pin_xy": pin_xy,
            "raw_distance_mm": raw_dist,
        })

    occupied: dict[int, tuple[placement_anchor.Part, dict[str, tuple[placement_anchor.Box, ...]]]] = {
        id(p): (p, {side: p.boxes_on(side, p.box) for side in p.sides()}) for p in parts_list
    }

    positions: dict[str, tuple[float, float]] = {}
    moved: dict[str, dict[str, Any]] = {}
    no_free_spot: list[dict[str, Any]] = []

    for item in resolved_targets:
        ref = item["reference"]
        part: placement_anchor.Part = item["part"]
        found = _find_free_spot(
            part=part,
            pad_dx=item["pad_dx"],
            pad_dy=item["pad_dy"],
            pin_xy=item["pin_xy"],
            cur_dist=item["raw_distance_mm"],
            occupied=occupied,
            inner_area=inner_area,
            area_bounds=area_bounds,
            grid_step_mm=grid_step_mm,
            search_radius_mm=radius,
            clearance_mm=clearance_mm,
        )
        if found is None:
            no_free_spot.append({
                "reference": ref,
                "pin": item["pin"],
                "distance_mm": round(item["raw_distance_mm"], 4),
                "reason": "no free spot strictly closer to target pin inside board outline and clearance",
            })
            continue
        new_xy, new_dist = found
        dx = new_xy[0] - part.at[0]
        dy = new_xy[1] - part.at[1]
        new_box = placement_anchor.shift(part.box, dx, dy)
        occupied[id(part)] = (part, {side: part.boxes_on(side, new_box) for side in part.sides()})
        positions[ref] = new_xy
        moved[ref] = {
            "from": [round(part.at[0], 6), round(part.at[1], 6)],
            "to": [round(new_xy[0], 6), round(new_xy[1], 6)],
            "angle": part.angle,
            "pad": item["pad"],
            "net": item["net"],
            "pin": item["pin"],
            "trigger": item["trigger"],
            "distance_before_mm": round(item["raw_distance_mm"], 4),
            "distance_after_mm": new_dist,
        }

    if not positions:
        return {
            "status": "nothing_to_do",
            "revision_token": None,
            "reason": "no free spot found for any selected passive",
            "no_free_spot": no_free_spot,
            "skipped": skipped,
            "ends_disagree_skipped": sorted(ends_disagree_skipped),
            **coverage,
        }

    routed = decoupling_copper.routed_copper(root)
    not_placed: list[dict[str, Any]] = []
    try:
        with placement_drc_gate.Gate(src, outputs=(out_dir.name,)) as gate:
            while positions:
                poses = {r: (xy[0], xy[1], parts_by_ref[r].angle) for r, xy in positions.items()}
                placed_tree = placement_anchor.posed_tree(src, poses)
                copper = _normalise_copper(decoupling_copper.report(src, root, placed_tree, set(positions)))
                if copper["copper_hits"] is None:
                    return _error("parse_gap", f"the copper could not be judged: {copper['copper_check']['reasons']}")
                judged = gate.check(positions)
                blocked = dict(judged["blocked"])
                for ref, hits in copper["copper_hits"].items():
                    if touching := sorted({f"touches {h['kind']} of net {h['net']!r}" for h in hits if h["touches"]}):
                        blocked[ref] = blocked.get(ref, []) + touching
                if not blocked:
                    break
                for ref, found in sorted(blocked.items()):
                    not_placed.append({"reference": ref, "to": moved.pop(ref)["to"], "findings": found})
                    del positions[ref]
    except placement_drc_gate.Refused as exc:
        return {"status": "incomplete", "revision_token": None, "reason": str(exc), "not_placed": not_placed, **coverage}
    except Exception as exc:  # noqa: BLE001 - nothing is proposed that was not judged
        return {"status": "incomplete", "revision_token": None, "reason": f"the move could not be judged: {exc}", **coverage}

    if not positions:
        return {
            "status": "nothing_to_do",
            "revision_token": None,
            "reason": "every free spot found is refused by KiCad's DRC or the copper check",
            "not_placed": not_placed,
            "no_free_spot": no_free_spot,
            "skipped": skipped,
            "ends_disagree_skipped": sorted(ends_disagree_skipped),
            **coverage,
        }

    findings = {
        "board_routed": any(routed.values()),
        "routed_copper": routed,
        **copper,
        "moved": moved,
        "not_placed": not_placed,
        "warnings": judged["warnings"],
        "warnings_cut_off": judged["warnings_cut_off"],
        "unconnected_new": judged["unconnected_new"],
        "no_free_spot": no_free_spot,
        "skipped": skipped,
        "ends_disagree_skipped": sorted(ends_disagree_skipped),
        **coverage,
        "threshold_mm": max_distance_mm,
        "grid_step_mm": grid_step_mm,
        "search_radius_mm": radius,
        "clearance_mm": clearance_mm,
    }
    findings["summary"] = _summary(findings)

    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "positions": positions, "findings": findings})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}

    return {
        "status": "proposed",
        "revision_token": token,
        "output_pcb": str(out_dir / src.name),
        **findings,
        "not_checked": NOT_CHECKED,
        "note": (
            "Positions are page (at x y) of the board file; angles stay unchanged. "
            "Call confirm_passive_placement to write a new revision; the source board stays untouched. "
            "Only a verify_board PASS is a verdict on a board."
        ),
    }


def _strip_at(fp_node: Any) -> str:
    """Serialise a footprint node with its top-level ``(at ...)`` child removed."""
    keep = [c for c in fp_node.children if c.is_atom or c.name != "at"]
    return write_layer.serialise(write_layer.SExp.list(fp_node.name, *keep), compact=True)


def _write(src: Path, entry: dict, tmp: Path) -> Path:
    pcb = checkpoint.copy_project(
        src,
        tmp,
        outputs=(Path(entry["out_dir"]).name,),
        skip_suffixes=(".kicad_net",),
        max_bytes=_MAX_COPY_BYTES,
    )
    positions = {r: tuple(xy) for r, xy in entry["positions"].items()}
    try:
        placement_anchor.write_positions(pcb, positions)
    except placement_anchor.NotVerified as exc:
        raise checkpoint.Failed(
            "error",
            f"the written copy is not the intended change: {exc}",
            ok=False,
            code=checkpoint.WRITE_NOT_VERIFIED,
        ) from exc
    return pcb


def _judge(src: Path, positions: dict[str, tuple[float, float]], out_name: str) -> dict:
    """The DRC gate again, on the positions read back into ``positions``."""
    try:
        with placement_drc_gate.Gate(src, outputs=(out_name,)) as gate:
            return gate.check(positions)
    except placement_drc_gate.Refused as exc:
        raise checkpoint.Failed("incomplete", str(exc), ok=False) from exc


def _verify(src: Path, positions: dict[str, tuple[float, float]], out_name: str):
    def verify(tmp: Path, pcb: Path) -> dict:
        try:
            old_root = write_layer.load(src)
            new_root = write_layer.load(pcb)
        except Exception as exc:  # noqa: BLE001
            raise checkpoint.NotVerified(
                f"the revision does not parse: {exc}",
                [checkpoint.mismatch(pcb.name, "board", "a board that parses", str(exc))],
            ) from exc

        bad: list[dict] = []
        old_other = [write_layer.serialise(c, compact=True) for c in old_root.children if c.is_atom or c.name != "footprint"]
        new_other = [write_layer.serialise(c, compact=True) for c in new_root.children if c.is_atom or c.name != "footprint"]
        if old_other != new_other:
            bad.append(
                checkpoint.mismatch(
                    pcb.name,
                    "non_footprint_nodes",
                    f"{len(old_other)} unchanged non-footprint node(s)",
                    f"{len(new_other)} non-footprint node(s) (content differs)",
                )
            )

        old_fps = [c for c in old_root.children if not c.is_atom and c.name == "footprint"]
        new_fps = [c for c in new_root.children if not c.is_atom and c.name == "footprint"]
        if len(old_fps) != len(new_fps):
            bad.append(checkpoint.mismatch(pcb.name, "footprint_count", len(old_fps), len(new_fps)))
        else:
            for old_fp, new_fp in zip(old_fps, new_fps, strict=True):
                oref = raw_geometry.reference_of(old_fp) or ""
                nref = raw_geometry.reference_of(new_fp) or ""
                if oref != nref:
                    bad.append(checkpoint.mismatch(pcb.name, f"footprint {oref}", oref, nref))
                    continue
                if oref not in positions:
                    if write_layer.serialise(old_fp, compact=True) != write_layer.serialise(new_fp, compact=True):
                        bad.append(checkpoint.mismatch(pcb.name, f"footprint {oref}", "unchanged", "modified"))
                    continue
                ox, oy, oang = raw_geometry.at_of(old_fp, f"footprint {oref}")
                nx, ny, nang = raw_geometry.at_of(new_fp, f"footprint {nref}")
                wx, wy = positions[oref]
                ang_diff = min((nang - oang) % 360.0, (oang - nang) % 360.0)
                if abs(nx - wx) > _POS_TOL or abs(ny - wy) > _POS_TOL or ang_diff > _POS_TOL:
                    bad.append(
                        checkpoint.mismatch(
                            pcb.name,
                            f"{oref} (at x y angle)",
                            [round(wx, 6), round(wy, 6), oang],
                            [round(nx, 6), round(ny, 6), nang],
                        )
                    )
                if _strip_at(old_fp) != _strip_at(new_fp):
                    bad.append(checkpoint.mismatch(pcb.name, f"footprint {oref} (non-at children)", "unchanged", "modified"))
        if bad:
            raise checkpoint.NotVerified(
                f"{len(bad)} mismatch(es) found after reloading the revision",
                bad,
            )
        judged = _judge(src, positions, out_name)
        if judged["blocked"]:
            raise checkpoint.NotVerified(
                "KiCad's DRC reports findings on moved passives in the revision",
                [checkpoint.mismatch(pcb.name, ref, "no finding", found) for ref, found in judged["blocked"].items()],
            )
        return {
            "warnings": judged["warnings"],
            "unconnected_new": judged["unconnected_new"],
            "verified": "reloaded from disk: only the selected passives' (at x y) changed, each to its proposed position with angle unchanged"
        }

    return verify


def confirm_passive_placement(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a propose_passive_placement proposal onto a new board revision, verified before replacing."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        if refused["reason"] == _DRIFT:
            refused["code"] = "drift_detected"
        return refused
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the passive placement"):
        return _error("invalid_output_dir", problem)
    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=lambda tmp: _write(src, entry, tmp),
        verify=_verify(src, entry["positions"], out_dir.name),
        success="placed",
        before_verified="the passive placement failed before a revision was verified",
        note=_KEPT,
    )
    if built["status"] == "placed":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["applied"] = sorted(entry["positions"])
        built = entry["findings"] | built
        built["not_checked"] = NOT_CHECKED
        built["note"] = (
            "Run check_passive_distance and pcb_check_placement on output_pcb. "
            "This is not a routing or done claim: only verify_board produces one."
        )
    return built
