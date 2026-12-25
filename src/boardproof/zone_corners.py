"""The corners of the copper zones round holes and round pads that moved (read-only; GitHub issue 630).

Two readings of the raw tokens, both measurements and no verdict that a zone is right or wrong:

- round each hole that stands for itself (``_holes``): how near and how far the outline of each zone of another net lies that is
  cut out there. Copper drawn round a hole with a few straight lines shows as a difference between the two;
- round the old pads of a footprint that moved: the zone corners that still lie there.

KiCad's DRC reports neither: such copper keeps every clearance. ``smallest_mm`` is taken from the whole outline, not from its
corners, because the middle of a straight line lies nearer than its ends. An arc in an outline is read as chords that lie at most
``edge_loops.SAMPLING_TOL_MM`` off it.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

from boardproof import edge_loops, output_detail, raw_geometry, spec_check, write_layer
from boardproof import zone_outline_edit as zo

Point = tuple[float, float]

WITHIN_MM, TOLERANCE_MM, PAD_DISTANCE_MM = 6.0, 0.1, 2.0
_NOISE_MM = 1e-6
_CORNERS_LISTED = 20  # per footprint and zone in the short answer
_MOVED = {"reference": spec_check.need(spec_check.text), "x": spec_check.need(spec_check.number), "y": spec_check.need(spec_check.number),
          "rotation": spec_check.may(spec_check.number)}
NOTE = ("measurements of zone outlines, no verdict that a zone is right or wrong. Not read: vias, holes drawn on Edge.Cuts, holes on the zone's own net, "
        "rule areas, teardrops and the zone fill.")


DESCRIPTION = (
    "Read-only: two measurements of the outlines of the copper zones that DRC does not make, because the copper keeps its clearances; writes nothing. "
    "round_holes: for each unplated hole, each plated one that is not connected (no net, or KiCad's unconnected-(...)) and each hole of a MountingHole footprint (but not the small plated holes "
    "in the copper of its larger pad: small_holes_of_mounting_holes_left_out), every zone of another net whose "
    "outline comes within within_mm (default 6) of its middle: smallest_mm (the whole outline, so the middle of a straight line counts) and "
    "largest_mm (its corners in range). not_concentric lists those that differ by more than tolerance_mm (default 0.1), for example a cut-out drawn "
    "with a few straight lines; the smallest difference first (a crude cut-out is nearly round, a zone that only ends near the hole is not). A corner of the zone that does not belong to the cut-out counts too: corners_off_count says how many corners "
    "in range are off, next_corner_mm how far the next one beyond the range is; choose within_mm so that it holds the cut-out only. The other pairs of a hole and a zone are "
    "counted (pairs_out_of_range, pairs_on_the_same_net, within_tolerance, no_corner_in_range, not_cut_out: the zone covers the hole), detail=true lists the last three and every corner. "
    f"has_arcs: the outline is read as chords there, so a distance may be up to {edge_loops.SAMPLING_TOL_MM} mm off. "
    "left_behind, with moved ([{reference, x, y, rotation}], the OLD place in page millimetres as the raw (at ...) token stores it, not the board-local ones of place_footprints; "
    "rotation only when it changed) or before_pcb_path (the board before; then every footprint that moved, turned, changed side or is gone): the zone corners within pad_distance_mm (default 2) of the "
    "copper of an old pad, on any layer, each with its offset from that pad and its distance from the nearest old and present pad of the part (old_mm, now_mm; old_at_least or now_at_least: the pad is only known by a box, so its copper is at least that far away). "
    "With before_pcb_path only corners that the board before had too; corners_new_since_before counts the others. A side "
    "changed since cannot be given in moved: use before_pcb_path. To correct an outline: propose_zone_outline_edits (cut_circle, move_corners). "
    "Not read: vias, holes drawn on Edge.Cuts, rule areas, teardrops, the zone fill. These are measurements, no verdict that a zone is right."
)


class _Bad(ValueError):
    """An argument that cannot be used; the message is the reason."""


# --------------------------------------------------------------------------- reading


def _nodes(node: Any, name: str) -> list[Any]:
    return [c for c in node.children if not c.is_atom and c.name == name]


def _zones(root: Any) -> tuple[list[dict], dict[str, int]]:
    """The copper zones, footprint zones included, with the corners as stored, and how many were left out by kind."""
    out, left = [], Counter({"rule_areas": 0, "teardrops": 0, "zones_on_no_copper_layer": 0})
    for zone, geo in zip(zo._read_zones(root), raw_geometry.read_zones(root), strict=True):
        if kind := ("rule_areas" if zone["keepout"] else "teardrops" if zone["teardrop"] else "" if zone["layers"] else "zones_on_no_copper_layer"):
            left[kind] += 1
            continue
        out.append(zone | {"corners": [p for c in (geo.outline, *geo.holes) for p in c.corners()], "contours": [zone["ring"], *zone["holes"]]})
    return out, dict(left)


def _named(zone: dict) -> dict:
    return {"zone": zone["uuid"], "name": zone["name"], "net": zone["net"], "layers": zone["layers"]}


def _drill_mm(pad: Any) -> float:
    drill = raw_geometry.child(pad, "drill")
    sizes = [float(v) for v in (drill.values if drill is not None else ()) if isinstance(v, (int, float))]
    return max(sizes, default=0.0)


def _open(net: str) -> bool:
    """No net, or the net of its own that KiCad gives an unconnected pin: ``unconnected-(J8-Pad7)``."""
    return not net or net.startswith("unconnected-(") or "/unconnected-(" in net


def _holes(root: Any) -> tuple[list[dict], int]:
    """The holes that stand for themselves: unplated ones, plated ones that are not connected, and those of a mounting hole footprint, on
    a net or not. Left out, and counted in the second value: a plated hole of a mounting hole footprint whose middle lies in the copper of a
    pad with a larger plated hole, as the ring of small holes some of them have in the pad."""
    table, out, small = raw_geometry.net_table(root), [], 0
    for fp, node in zip(raw_geometry.read_footprints(root), _nodes(root, "footprint"), strict=True):
        pads = [(p, n) for p, n in zip(fp.pads, _nodes(node, "pad"), strict=True) if p.kind in ("thru_hole", "np_thru_hole")]
        mounting = "mountinghole" in fp.lib_id.lower()
        plated = [(p, _drill_mm(n)) for p, n in pads if p.kind == "thru_hole"] if mounting else []
        for pad, raw in pads:
            net = raw_geometry.net_name(raw, table)
            larger = tuple(p for p, d in plated if d > _drill_mm(raw) + _NOISE_MM) if pad.kind == "thru_hole" else ()
            if larger and (hit := _nearest(_shapes(replace(fp, pads=larger)), pad.at_mm, 0.0)) is not None and hit[2]:
                small += 1
            elif mounting or _open(net) or pad.kind == "np_thru_hole":
                out.append({"hole": f"{fp.reference or fp.uuid or '?'}{'.' + pad.number if pad.number else ''}", "middle": pad.at_mm, "net": net})
    return out, small


# --------------------------------------------------------------------------- round a hole


def _cut_out(hole: dict, zone: dict, within: float, tolerance: float) -> tuple[str, dict] | None:
    """What the zone's outline does round the hole, as ``(kind, row)``; None when it stays further away than ``within``."""
    from shapely import make_valid
    from shapely.geometry import Point as Dot
    from shapely.geometry import Polygon

    middle = hole["middle"]
    nearest = min(edge_loops.point_segment_distance(middle, a, b) for ring in zone["contours"] for a, b in zip(ring, ring[1:] + ring[:1], strict=True))
    if nearest > within:
        return None
    reached = [d for ring in zone["contours"] for p in ring if (d := math.dist(p, middle)) <= within]
    corners = [(p, math.dist(p, middle)) for p in zone["corners"]]
    row = {"hole": hole["hole"], "middle": _mm(middle), **_named(zone), "corner_count": sum(d <= within for _p, d in corners),
           "corners_off_count": sum(nearest + tolerance + _NOISE_MM < d <= within for _p, d in corners), "smallest_mm": round(nearest, 4)}
    if not reached:
        kind = "no_corner_in_range"
    else:
        row["largest_mm"] = round(max(reached), 4)
        kind = "not_concentric" if max(reached) - nearest > tolerance + _NOISE_MM else "within_tolerance"
    if beyond := [d for _p, d in corners if d > within]:
        row["next_corner_mm"] = round(min(beyond), 4)
    if zone["arcs"]:
        row["has_arcs"] = True
    if make_valid(Polygon(zone["ring"], zone["holes"])).covers(Dot(middle)):
        kind = "not_cut_out"  # the zone covers the hole: its fill keeps the clearance, whatever the outline does near by
    return kind, row | {"corners": [[*_mm(p), round(d, 4)] for p, d in corners if d <= within]}


def _mm(p: Point) -> list[float]:
    return [round(p[0], 6), round(p[1], 6)]


def _round_holes(root: Any, zones: list[dict], within: float, tolerance: float, detail: bool) -> dict:
    holes, small = _holes(root)
    found: dict[str, list[dict]] = {k: [] for k in ("not_concentric", "within_tolerance", "no_corner_in_range", "not_cut_out")}
    same_net = far = 0
    for hole in holes:
        for zone in zones:
            if hole["net"] and hole["net"] == zone["net"]:
                same_net += 1
            elif (read := _cut_out(hole, zone, within, tolerance)) is not None:
                kind, row = read
                found[kind].append(row if detail else {k: v for k, v in row.items() if k != "corners"})
            else:
                far += 1
    found["not_concentric"].sort(key=lambda r: r["largest_mm"] - r["smallest_mm"])  # a crude cut-out is nearly round, a zone that only ends near by is not
    return {"holes": len(holes), **({"small_holes_of_mounting_holes_left_out": small} if small else {}), "pairs_on_the_same_net": same_net, "pairs_out_of_range": far,
            **output_detail.capped("not_concentric", found.pop("not_concentric"), detail, None),
            **{k: v for name, rows in found.items() for k, v in output_detail.counted(name, rows, detail).items()}}


# --------------------------------------------------------------------------- round pads that moved


def _with_old_place(fp: raw_geometry.FootprintGeometry, at: Point, angle: float) -> raw_geometry.FootprintGeometry:
    pads = tuple(replace(p, at_mm=raw_geometry.place(at, angle, p.local_mm), angle_deg=p.local_angle_deg + angle) for p in fp.pads)
    return replace(fp, at_mm=at, angle_deg=angle, pads=pads)


def _given_moves(root: Any, moved: list[dict]) -> list[tuple[Any, Any]]:
    now = raw_geometry.read_footprints(root)
    out, problems = [], []
    if repeated := sorted(r for r, n in Counter(m["reference"] for m in moved).items() if n > 1):
        problems.append(f"named twice in moved: {', '.join(repeated)}")
    for m in moved:
        hits = [f for f in now if f.reference == m["reference"]]
        if len(hits) != 1:
            problems.append(f"{len(hits)} footprints have the reference {m['reference']!r}; exactly one is needed")
            continue
        old = _with_old_place(hits[0], (float(m["x"]), float(m["y"])), float(m.get("rotation", hits[0].angle_deg)))
        if not _moved(old, hits[0]):
            problems.append(f"{m['reference']} is at the place given as its old one (page millimetres, as the raw (at ...) token stores them)")
        out.append((old, hits[0]))
    if problems:
        raise _Bad("; ".join(problems))
    return out


def _moved(old: Any, new: Any) -> bool:
    turned = (new.angle_deg - old.angle_deg + 180) % 360 - 180
    return math.dist(old.at_mm, new.at_mm) > _NOISE_MM or abs(turned) > _NOISE_MM or old.side != new.side


def _moves_between(before: Any, root: Any) -> tuple[list[tuple[Any, Any]], list[str]]:
    """The footprints of ``before`` that moved, turned, changed the side or are gone (the second of the pair is None), and those that
    cannot be told apart. A footprint is known by its uuid, without a match by its reference."""
    old, new = raw_geometry.read_footprints(before), raw_geometry.read_footprints(root)
    out, unclear, taken = [], [], set()
    for fp in old:
        for key in ("uuid", "reference"):
            mine = getattr(fp, key)
            hits = [f for f in new if mine and getattr(f, key) == mine]
            if hits:
                break
        if len(hits) > 1 or (hits and sum(getattr(f, key) == mine for f in old) > 1):
            unclear.append(fp.reference or fp.uuid or "?")
        elif not hits:
            out.append((fp, None))
        elif id(hits[0]) in taken:
            unclear.append(fp.reference or fp.uuid or "?")
        else:
            taken.add(id(hits[0]))
            if _moved(fp, hits[0]):
                out.append((fp, hits[0]))
    return out, unclear


def _shapes(fp: Any) -> list[tuple[Any, float, list[tuple[Any, float]], bool]]:
    """Each pad of the footprint with copper or a hole: the pad, its reach, all copper it may have on any layer, and whether that is
    exactly its copper (False: a box round a part of it, so the copper is at least as far away as the box)."""
    from shapely.geometry import LineString, Polygon
    from shapely.geometry import Point as Dot

    out = []
    for pad in fp.pads:
        if pad.kind not in ("thru_hole", "np_thru_hole") and pad.layers_stated and not any(la.endswith(".Cu") for la in pad.layers):
            continue  # an opening of the paste or the mask
        drawings = [raw_geometry.pad_drawing(pad, entry, fp.reference) for entry in pad.copper]
        pieces = [p for d in drawings for p in d.hold]
        cores = [(Polygon(p.points) if p.filled else Dot(p.points[0]) if len(p.points) == 1 else LineString(p.points), p.radius) for p in pieces]
        out.append((pad, raw_geometry.pad_reach(pad), cores, all(d.exact for d in drawings)))
    return out


def _nearest(shapes: list, corner: Point, limit: float = math.inf) -> tuple[float, Any, bool] | None:
    """The distance from the corner to the nearest pad's copper, 0 inside it, with the pad and whether the distance is exact (else the
    copper is at least that far away); None when none lies within ``limit``."""
    from shapely.geometry import Point as Dot

    best = None
    for pad, reach, cores, exact in shapes:
        if math.dist(corner, raw_geometry.front_centre(pad)) - reach > limit:
            continue
        gap = min(max(core.distance(Dot(corner)) - radius, 0.0) for core, radius in cores)
        if gap <= limit and (best is None or gap < best[0]):
            best = (gap, pad, exact)
    return best


def _corner_key(zone: dict, corner: Point) -> tuple:
    return (round(corner[0], 5), round(corner[1], 5), zone["net"], tuple(zone["layers"]))


def _left_behind(zones: list[dict], moves: list[tuple[Any, Any]], old_corners: set[tuple] | None, distance: float, detail: bool) -> dict:
    groups, total, changed = [], 0, 0
    for old, new in moves:
        before, now = _shapes(old), _shapes(new) if new is not None else []
        for zone in zones:
            rows = []
            for corner in dict.fromkeys(zone["corners"]):
                hit = _nearest(before, corner, distance)
                if hit is None:
                    continue
                if old_corners is not None and _corner_key(zone, corner) not in old_corners:
                    changed += 1
                    continue
                gap, pad, exact = hit
                present = _nearest(now, corner)
                rows.append({"at": _mm(corner), "pad": pad.number, "offset": _mm((corner[0] - pad.at_mm[0], corner[1] - pad.at_mm[1])),
                             "old_mm": round(gap, 4), "now_mm": round(present[0], 4) if present else None,
                             **({} if exact else {"old_at_least": True}), **({"now_at_least": True} if present and not present[2] else {})})
            if rows:
                total += len(rows)
                shown = rows if detail else rows[:_CORNERS_LISTED]
                groups.append({"reference": old.reference, **_named(zone), "corner_count": len(rows), "corners": shown})
    return {"footprints": [{"reference": o.reference, "from": [*_mm(o.at_mm), o.angle_deg], "to": [*_mm(n.at_mm), n.angle_deg] if n else None,
                            **({"flipped": True} if n and n.side != o.side else {})} for o, n in moves],
            "corner_count": total, **({"corners_new_since_before": changed} if old_corners is not None else {}),
            **output_detail.capped("zones", groups, detail, None)}


# --------------------------------------------------------------------------- the tool


def _arguments(within_mm: Any, tolerance_mm: Any, pad_distance_mm: Any, moved: Any, before: Any) -> None:
    for name, value, kind in (("within_mm", within_mm, spec_check.positive), ("pad_distance_mm", pad_distance_mm, spec_check.positive),
                              ("tolerance_mm", tolerance_mm, spec_check.number)):
        if (wanted := kind(value)) is not None or value < 0:
            raise _Bad(f"{name} must be {wanted or 'a number from 0'}, got {value!r}")
    if moved is not None and before is not None:
        raise _Bad("give moved or before_pcb_path, not both")
    if moved is not None and (problem := spec_check.problems(moved, _MOVED, "moved")):
        raise _Bad(problem)


def report_zone_corners(
    pcb_path: str | Path, within_mm: float = WITHIN_MM, tolerance_mm: float = TOLERANCE_MM, moved: list[dict] | None = None,
    before_pcb_path: str | Path | None = None, pad_distance_mm: float = PAD_DISTANCE_MM, detail: bool = False,
) -> dict:
    """Read-only: zone outlines that do not lie evenly round a hole, and zone corners that lie round the old pads of moved footprints."""
    try:
        _arguments(within_mm, tolerance_mm, pad_distance_mm, moved, before_pcb_path)
    except _Bad as exc:
        return {"status": "error", "reason": str(exc)}
    for path in (pcb_path, before_pcb_path):
        if path is not None and not Path(path).is_file():
            return {"status": "incomplete", "reason": f"file not found: {path}"}
    unclear: list[str] = []
    try:
        root = write_layer.load(Path(pcb_path))
        zones, left_out = _zones(root)
        out = {"status": "measured", "zones": len(zones), "left_out": left_out, "within_mm": within_mm, "tolerance_mm": tolerance_mm,
               "round_holes": _round_holes(root, zones, within_mm, tolerance_mm, detail)}
        if moved is not None:
            out["left_behind"] = {"pad_distance_mm": pad_distance_mm} | _left_behind(zones, _given_moves(root, moved), None, pad_distance_mm, detail)
        elif before_pcb_path is not None:
            before = write_layer.load(Path(before_pcb_path))
            moves, unclear = _moves_between(before, root)
            corners = {_corner_key(z, c) for z in _zones(before)[0] for c in z["corners"]}
            out["left_behind"] = {"pad_distance_mm": pad_distance_mm} | _left_behind(zones, moves, corners, pad_distance_mm, detail)
    except _Bad as exc:
        return {"status": "error", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - a board that is not read whole is never reported as measured
        return {"status": "incomplete", "reason": f"could not read the board: {exc}"}
    if unclear:
        out |= {"status": "incomplete", "reason": f"these footprints cannot be told apart between the two boards, so whether they moved is unknown: {', '.join(unclear)}"}
    return out | {"note": NOTE}
