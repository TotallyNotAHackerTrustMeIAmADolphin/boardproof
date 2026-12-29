"""Rotation score of a many-pin part before routing (GitHub issue 545).

Read-only and batch: for every named part, and for every candidate placement of other parts, each rotation is scored by
the straight connections of the part's nets, the picture a ratsnest gives:

* **Connections.** A net is joined by its minimum spanning tree over the pad centres, computed again for every pose. A
  star or all-pairs picture would count a net with many pads many times over, and a tree kept from the current pose
  would charge the new pose with lines nobody would route. Equal distances are settled by the pads' file order.
* **Crossings.** Two connections of different nets that meet in any point, touching and overlap included, tested
  exactly in integer nanometres. Counted: every such pair with at least one connection of a net of the scored part.
* **Planes.** Pads inside the outline of one board zone of their net are joined by it, without a connection (teardrops
  are not zones here). A net named like ground that has no board zone yet is left out whole, because it normally gets a plane; ``plane_nets``
  replaces that name rule. A supply rail that no zone joins counts like any other net and is named in the output.
* **Geometry.** Pad centres come from the raw ``(at)`` and drill offset tokens (``raw_geometry``), turned about the
  footprint's own anchor as KiCad does (compared with ``pcbnew`` in ``tests/test_part_rotation_score.py``).

Nothing is moved and nothing here says that a pose fits: overlaps are not looked at.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import numpy as np
import shapely
from shapely.geometry import Polygon

from boardproof import alignment_offsets, edge_loops, output_detail, raw_geometry, spec_check, write_layer
from boardproof.decoupling_check import classify_net, is_voltage_name

MANY_PINS = 16  # connected pads that make a part "many-pin" when the caller names none
MAX_ROTATIONS = 36
MAX_PLACEMENTS = 50
AS_IS = "as_is"  # the placement name of the board as it stands
_NM = 1_000_000
_MAX_SPAN_NM = 2_100_000_000  # beyond it the products of the crossing test leave int64
_CHUNK = 256

TEST_POINTS_NOT_WEIGHED = (
    "a test point (reference TP<digit> or a library id naming TestPoint) is neither scored nor weighed: it is put onto its "
    "net after routing (propose_testpoint_placement)"
)

NOT_CHECKED = [
    "Whether a pose fits: overlaps, courtyards, keepouts, the board edge and locks are not looked at. Check the chosen "
    "pose with pcb_validate_proposed_placements before place_footprints.",
    "Everything not named in a placement stays where it is, so decoupling capacitors and a crystal beside the part do "
    "not turn with it although they would in practice.",
    "Straight lines only: no tracks, vias, layers, obstacles, clearances or pin swaps. Copper already on the board is ignored.",
    "A zone joins the pads inside its outline; whether its fill reaches them is not read.",
    "Fewer crossings make routing easier as a rule; it is not a verdict on the layout and not verify_board.",
]

SENTENCE = (
    "Read-only: score the rotation of many-pin parts before routing, by the crossings and the total length of the straight "
    "pad-to-pad connections (the ratsnest) of the part's nets. Use it before routing an MCU, a module or a large connector: a "
    "bad rotation costs vias and bottom-layer track. It moves nothing.\n\n"
    "parts: references or patterns (\"U1\", \"U*\"); omitted, every part with at least 16 connected pads. rotations: absolute "
    "angles in degrees; omitted, the current angle and its three quarter turns. The current angle is always scored too. "
    "placements: candidate positions to try with every rotation, for example for connectors: [{\"name\": \"usb_left\", \"moves\": "
    "[{\"reference\": \"J1\", \"x\": 5, \"y\": 20, \"rotation\": 90}]}], rotation optional, all other parts stay; the board as "
    "it stands is always scored as as_is. A move may name the scored part itself: its x and y are used and its rotation is "
    "replaced by the scored ones. With an outline the tool cannot read exactly only a call with placements is refused; else "
    "frame in the result says what x and y are relative to. plane_nets: nets left out because a plane will join them; omitted, nets named like ground "
    "(GND, AGND, VSS, 0V ...) that have no zone yet; [] leaves none out. Pads inside one zone outline of their net are "
    "joined by the zone and need no connection.\n\n"
    "Result per part: current, best (fewest crossings, then shortest; the current pose wins a tie), shortest when that is "
    "another pose, and poses, best first (20 listed, detail=true for all). Each net is a minimum spanning tree over pad "
    "centres, computed again per pose. crossings counts pairs of connections of different nets with at least one on a net "
    "of the part (with_own_nets plus with_other_nets). length_mm is the sum over all nets of the part, connections between "
    "other parts of those nets included. Rotation is about the footprint anchor, as place_footprints turns it; "
    "anchor_off_centre_mm says how far the pads' centre lies from it, and with a large value the body moves when it turns. "
    "connected_pads counts the pads with a net, without pads on unconnected-(...) nets and np_thru_hole pads; a net with no second weighed pad on the board has no connection and is in "
    "single_pad_nets. A test point (reference TP<digit> or a library id naming TestPoint) is not scored, its pads join no "
    "connection, and it is named in test_points_left_out, also one you name in parts. nets lists, for all nets of the board as it stands, what was left out (left_out_as_plane), what a zone joins (joined_by_zone, with "
    "the connections_left that still count) and the supply- or ground-named nets no zone joins that were counted "
    "(supply_nets_counted: pass them in plane_nets if they get a plane), and in unrecognised_voltage_nets_counted the "
    "counted nets that start with a voltage and are not recognised as a supply. "
    "Zones stored inside a footprint are not read: their footprints are in footprints_with_unread_zones, and the "
    "connections such a zone would save are counted unless the net is left out as a plane.\n\n"
    "status scored: every part asked for that is no test point was scored. incomplete: something was not, see coverage_gaps, not_scored "
    "(duplicate_reference, no_connections, no_reference) and unknown_names; nothing_scored also when no part has 16 "
    "connected pads. error: nothing was scored, with the reason. Whether a pose fits is not checked: use "
    "pcb_validate_proposed_placements. Not a layout verdict and not verify_board.\n\n"
    "Coordinates in and out are BOARD-LOCAL millimetres as in place_footprints: (0,0) is the top-left corner of the "
    "bounding box of the Edge.Cuts outline; without any outline they are page coordinates. The result carries origin_mm, "
    "origin_rule and frame."
)


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason}


class _Invalid(ValueError):
    """An argument the caller has to correct."""


@dataclass(frozen=True)
class _Pose:
    at: tuple[float, float]  # page mm
    angle: float


@dataclass(frozen=True)
class _Pad:
    owner: int  # index of the footprint
    net: str
    geometry: Any


@dataclass
class _Net:
    pads: list[_Pad]
    regions: list[Any]  # one simple polygon per connected zone area


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _names(value: Any, what: str, *, empty_ok: bool = False) -> None:
    if value is None:
        return
    if not isinstance(value, list) or not (value or empty_ok) or not all(isinstance(v, str) and v for v in value):
        raise _Invalid(f"{what} must be a {'' if empty_ok else 'non-empty '}list of names, or omitted")


def _rotations(value: Any) -> list[float] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_ROTATIONS or not all(_finite(v) for v in value):
        raise _Invalid(f"rotations must be a list of 1 to {MAX_ROTATIONS} finite angles in degrees, or omitted")
    return [float(v) for v in value]


def _angle(value: float) -> float:
    return round(value % 360.0, 6) % 360.0


def centre(pad: raw_geometry.PadGeometry, footprint: raw_geometry.FootprintGeometry, at: tuple[float, float],
           angle: float) -> tuple[float, float]:
    """The pad's copper centre with its footprint at ``at`` and ``angle`` (page mm): the raw footprint-local ``(at)`` turned
    about the anchor, plus the drill offset turned with the pad (its stored angle is board-absolute, so it turns by the
    difference)."""
    hole = raw_geometry.place(at, angle, pad.local_mm)
    return raw_geometry.place(hole, pad.angle_deg + angle - footprint.angle_deg, pad.offset_mm)


def tree(points: np.ndarray, regions: np.ndarray) -> list[tuple[int, int]]:
    """The minimum spanning tree of integer ``points`` (n, 2) as index pairs, without the links a region gives: two points
    with a common True in ``regions`` (r, n) are joined at no cost (Prim; equal costs go to the lower index)."""
    n = len(points)
    todo = np.ones(n, dtype=bool)
    todo[0] = False
    best = np.full(n, np.iinfo(np.int64).max, dtype=np.int64)
    link = np.zeros(n, dtype=np.int64)
    edges = []
    last = 0
    for _ in range(n - 1):
        d = points - points[last]
        cost = d[:, 0] ** 2 + d[:, 1] ** 2
        if len(regions):
            cost[(regions & regions[:, last][:, None]).any(axis=0)] = -1
        closer = todo & (cost < best)
        best[closer] = cost[closer]
        link[closer] = last
        candidates = np.flatnonzero(todo)
        last = int(candidates[np.argmin(best[candidates])])
        todo[last] = False
        if best[last] >= 0:
            edges.append((int(link[last]), last))
    return edges


def meets(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """(m, n) booleans: does segment ``a[i]`` share a point with segment ``b[j]`` (integer rows x0, y0, x1, y1; exact)?"""
    a = a[:, None, :]
    b = b[None, :, :]

    def side(p: np.ndarray, x: Any, y: Any) -> np.ndarray:
        return np.sign((p[..., 2] - p[..., 0]) * (y - p[..., 1]) - (p[..., 3] - p[..., 1]) * (x - p[..., 0]))

    a0, a1 = side(b, a[..., 0], a[..., 1]), side(b, a[..., 2], a[..., 3])
    b0, b1 = side(a, b[..., 0], b[..., 1]), side(a, b[..., 2], b[..., 3])
    # The box test decides collinear pairs and changes nothing for the others.
    boxes = np.ones(a0.shape, dtype=bool)
    for k in (0, 1):
        boxes &= np.maximum(a[..., k], a[..., k + 2]) >= np.minimum(b[..., k], b[..., k + 2])
        boxes &= np.maximum(b[..., k], b[..., k + 2]) >= np.minimum(a[..., k], a[..., k + 2])
    return (a0 * a1 <= 0) & (b0 * b1 <= 0) & boxes


def _segments(points: np.ndarray, edges: list[tuple[int, int]]) -> np.ndarray:
    pairs = np.array(edges, dtype=np.int64).reshape(-1, 2)
    return np.concatenate([points[pairs[:, 0]], points[pairs[:, 1]]], axis=1)


def _crossings(own: list[np.ndarray], other: list[np.ndarray]) -> tuple[int, int]:
    """(pairs of different nets inside ``own``, pairs of ``own`` with ``other``); one array per net. A connection of no
    length (two pads on one spot) crosses nothing."""
    def stack(nets: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
        lines = np.concatenate(nets) if nets else np.empty((0, 4), dtype=np.int64)
        ids = np.repeat(np.arange(len(nets)), [len(n) for n in nets]) if nets else np.empty(0, dtype=np.int64)
        real = (lines[:, 0] != lines[:, 2]) | (lines[:, 1] != lines[:, 3])
        return lines[real], ids[real]

    mine, net = stack(own)
    rest, _ = stack(other)
    inside = outside = 0
    for i in range(0, len(mine), _CHUNK):
        part, ids = mine[i:i + _CHUNK], net[i:i + _CHUNK]
        inside += int((meets(part, mine) & (ids[:, None] < net[None, :])).sum())
        outside += int(meets(part, rest).sum())
    return inside, outside


def _regions(contour: raw_geometry.Contour, holes: Iterable[raw_geometry.Contour], what: str) -> list[Any]:
    def ring(c: raw_geometry.Contour) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for item in c.items:
            if isinstance(item, raw_geometry.Arc):
                points = edge_loops.arc_points(item.start, item.mid, item.end)
                if points is None:
                    raise raw_geometry.RawGeometryError(f"{what}: an arc of the outline cannot be read")
                out += points
            else:
                out.append(item)
        if len(out) < 3:
            raise raw_geometry.RawGeometryError(f"{what}: the outline has fewer than 3 points")
        return out

    shape = shapely.make_valid(Polygon(ring(contour)))
    for hole in holes:
        shape = shape.difference(shapely.make_valid(Polygon(ring(hole))))
    return [g for g in getattr(shape, "geoms", [shape]) if g.geom_type == "Polygon" and g.area > 0]


class _Board:
    """The connected pads of a board by net, with the zones that join them."""

    def __init__(self, path: Path, plane_nets: list[str] | None) -> None:
        root = write_layer.load(path)
        table = raw_geometry.net_table(root)
        self.footprints = raw_geometry.read_footprints(root)
        nodes = [c for c in root.children if c.name == "footprint"]
        self.nets: dict[str, _Net] = {}
        point_nets: set[str] = set()  # nets of test points: not weighed, but no unknown name in plane_nets
        # a test point is put on its net after routing, so neither its pads nor its pose say anything here (issue 573)
        self.test_points = {i for i, node in enumerate(nodes) if alignment_offsets.is_test_point(node)}
        for index, (footprint, node) in enumerate(zip(self.footprints, nodes, strict=True)):
            pads = [c for c in node.children if c.name == "pad"]
            for geometry, raw in zip(footprint.pads, pads, strict=True):
                net = raw_geometry.net_name(raw, table)
                if net and not net.startswith("unconnected-(") and geometry.kind != "np_thru_hole":
                    if index in self.test_points:
                        point_nets.add(net)
                        continue
                    self.nets.setdefault(net, _Net([], [])).pads.append(_Pad(index, net, geometry))
        self.unknown_planes = sorted(set(plane_nets or []) - set(self.nets) - point_nets)

        self.footprint_zones: set[str] = set()
        zone_nodes = [c for c in root.children if c.name == "zone"]
        zones = raw_geometry.read_zones(root)
        for zone, node in zip(zones[:len(zone_nodes)], zone_nodes, strict=True):
            net = raw_geometry.net_name(node, table)
            attr = node.find("attr")
            teardrop = attr is not None and any(c.name == "teardrop" for c in attr.children)
            if not zone.keepout and not teardrop and net in self.nets:
                self.nets[net].regions += _regions(zone.outline, zone.holes, f"zone {zone.name or zone.uuid or '?'}")
        for zone in zones[len(zone_nodes):]:
            if not zone.keepout and zone.net:
                self.footprint_zones.add(zone.footprint_reference or "?")

        self.kinds = {net: classify_net(net, set(), True)[0] for net in self.nets}
        self.planes: dict[str, str] = {}
        for net, entry in self.nets.items():
            if plane_nets is not None:
                if net in plane_nets:
                    self.planes[net] = "plane_nets"
            elif self.kinds[net] == "ground" and not entry.regions:
                self.planes[net] = "ground_name_without_zone"
        self.scored = {n: e for n, e in self.nets.items() if n not in self.planes and len(e.pads) > 1}
        self.by_owner: dict[int, set[str]] = {}
        self.pad_count: dict[int, int] = {}
        for net, entry in self.nets.items():
            for pad in entry.pads:
                self.pad_count[pad.owner] = self.pad_count.get(pad.owner, 0) + 1
                self.by_owner.setdefault(pad.owner, set()).add(net)

    def lines(self, nets: Iterable[str], poses: dict[int, _Pose]) -> list[np.ndarray]:
        """The straight connections per net, integer nm, with the footprints in ``poses`` moved there."""
        out = []
        for net in nets:
            entry = self.scored[net]
            places = []
            for pad in entry.pads:
                fp = self.footprints[pad.owner]
                pose = poses.get(pad.owner) or _Pose(fp.at_mm, fp.angle_deg)
                places.append(centre(pad.geometry, fp, pose.at, pose.angle))
            mm = np.array(places)
            if np.abs(mm).max() * _NM * 2 > _MAX_SPAN_NM:
                raise _Invalid(f"net {net}: a pad lies more than {_MAX_SPAN_NM / _NM / 2:g} mm from the page origin")
            inside = np.array([shapely.contains_xy(r, mm[:, 0], mm[:, 1]) for r in entry.regions], dtype=bool)
            points = np.rint(mm * _NM).astype(np.int64)
            out.append(_segments(points, tree(points, inside.reshape(-1, len(points)))))
        return out


def _length(lines: list[np.ndarray]) -> float:
    return sum(float(np.hypot(n[:, 2] - n[:, 0], n[:, 3] - n[:, 1]).sum()) for n in lines) / _NM


def _placements(value: Any, board: _Board, origin: tuple[float, float]) -> dict[str, dict[int, _Pose]]:
    """name -> footprint index -> pose (page mm); ``as_is`` first."""
    out: dict[str, dict[int, _Pose]] = {AS_IS: {}}
    if value is None:
        return out
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_PLACEMENTS:
        raise _Invalid(f"placements must be a list of 1 to {MAX_PLACEMENTS} entries, or omitted")
    index: dict[str, list[int]] = {}
    for i, fp in enumerate(board.footprints):
        index.setdefault(fp.reference, []).append(i)
    for n, entry in enumerate(value):
        if not isinstance(entry, dict) or set(entry) != {"name", "moves"}:
            raise _Invalid(f"placements[{n}] must be {{\"name\": str, \"moves\": [...]}}{spec_check.hint(entry, ('name', 'moves'))}")
        name, moves = entry["name"], entry["moves"]
        if not isinstance(name, str) or not name or name in out:
            raise _Invalid(f"placements[{n}]: name must be a non-empty text used once, and not {AS_IS!r}")
        if not isinstance(moves, list) or not moves:
            raise _Invalid(f"placement {name!r}: moves must be a non-empty list")
        poses: dict[int, _Pose] = {}
        for move in moves:
            if not isinstance(move, dict) or not {"reference", "x", "y"} <= set(move) <= {"reference", "x", "y", "rotation"}:
                raise _Invalid(f"placement {name!r}: a move is {{\"reference\", \"x\", \"y\"}} with an optional \"rotation\"{spec_check.hint(move, ('reference', 'x', 'y', 'rotation'))}")
            ref = move["reference"]
            found = index.get(ref, []) if isinstance(ref, str) and ref else []
            if len(found) != 1:
                raise _Invalid(f"placement {name!r}: {ref!r} names {len(found)} footprints on the board, it must name one")
            if found[0] in poses:
                raise _Invalid(f"placement {name!r}: {ref!r} is moved twice")
            angle = move.get("rotation", board.footprints[found[0]].angle_deg)
            if not all(_finite(v) for v in (move["x"], move["y"], angle)):
                raise _Invalid(f"placement {name!r}: x, y and rotation of {ref!r} must be finite numbers")
            poses[found[0]] = _Pose((move["x"] + origin[0], move["y"] + origin[1]), float(angle))
        out[name] = poses
    return out


def _score_part(board: _Board, owner: int, rotations: list[float] | None, placements: dict[str, dict[int, _Pose]],
                fixed: dict[str, dict[str, np.ndarray]], origin: tuple[float, float], detail: bool) -> dict | None:
    """The scores of one part, or None when it has no connection to score."""
    fp = board.footprints[owner]
    own = sorted(n for n in board.by_owner.get(owner, ()) if n in board.scored)
    rest = [n for n in board.scored if n not in set(own)]
    now = _angle(fp.angle_deg)
    wanted = [now + 90 * k for k in range(4)] if rotations is None else rotations
    # the current angle keeps its stored value, so its pose is exactly the board's
    angles = [fp.angle_deg, *dict.fromkeys(a for a in map(_angle, wanted) if a != now)]
    rows = []
    for order, (name, moved) in enumerate(placements.items()):
        others = [fixed[name][n] for n in rest]
        at = moved[owner].at if owner in moved else fp.at_mm
        for angle in angles:
            lines = board.lines(own, {**moved, owner: _Pose(at, angle)})
            inside, outside = _crossings(lines, others)
            rows.append((order, {
                "placement": name,
                "rotation": _angle(angle),
                "x": round(at[0] - origin[0], 6),
                "y": round(at[1] - origin[1], 6),
                "crossings": inside + outside,
                "with_own_nets": inside,
                "with_other_nets": outside,
                "length_mm": round(_length(lines), 3),
                "connections": sum(len(n) for n in lines),
            }))
    if not any(row["connections"] for _o, row in rows):
        return None
    current = rows[0][1]
    ranked = [r for _o, r in sorted(rows, key=lambda r: (r[1]["crossings"], r[1]["length_mm"], r[1] is not current,
                                                         r[0], r[1]["rotation"]))]
    shortest = min(ranked, key=lambda r: r["length_mm"])
    pads = np.array([centre(p, fp, fp.at_mm, fp.angle_deg) for p in fp.pads if p.kind != "np_thru_hole"])
    middle = (pads.min(axis=0) + pads.max(axis=0)) / 2
    return {
        "reference": fp.reference,
        "connected_pads": board.pad_count[owner],
        "nets_scored": len(own),
        "single_pad_nets": sorted(n for n in board.by_owner[owner] if len(board.nets[n].pads) == 1),
        "anchor_off_centre_mm": round(math.dist(middle, fp.at_mm), 3),
        "current": current,
        "best": ranked[0],
        **({"shortest": shortest} if shortest["length_mm"] < ranked[0]["length_mm"] else {}),
        **output_detail.listing("poses", ranked, detail),
    }


def score_part_rotations(
    pcb_path: str | Path,
    parts: list[str] | None = None,
    rotations: list[float] | None = None,
    placements: list[dict] | None = None,
    plane_nets: list[str] | None = None,
    detail: bool = False,
    *,
    origin_mm: tuple[float, float] = (0.0, 0.0),
) -> dict:
    """See ``SENTENCE``. ``origin_mm`` is the page point the coordinates in and out are relative to."""
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    try:
        _names(parts, "parts")
        _names(plane_nets, "plane_nets", empty_ok=True)
        angles = _rotations(rotations)
        if not isinstance(detail, bool):
            raise _Invalid("detail must be true or false")
        try:
            board = _Board(src, plane_nets)
        except Exception as exc:  # noqa: BLE001 - the message names the file or token
            return _error(f"could not read the board: {exc}")
        candidates = _placements(placements, board, origin_mm)

        references = [fp.reference for fp in board.footprints]
        if parts is None:
            chosen = [i for i in range(len(references)) if board.pad_count.get(i, 0) >= MANY_PINS]
        else:
            chosen = [i for i, r in enumerate(references) if r and any(fnmatchcase(r, p) for p in parts)]
        # by reference where that names one footprint, else by uuid
        left_out = sorted(references[i] if references[i] and references.count(references[i]) == 1
                          else board.footprints[i].uuid or board.footprints[i].lib_id for i in board.test_points)
        chosen = [i for i in chosen if i not in board.test_points]
        unknown = sorted({p for p in parts or [] if not any(r and fnmatchcase(r, p) for r in references)})

        fixed = {name: dict(zip(board.scored, board.lines(board.scored, moved), strict=True))
                 for name, moved in candidates.items()}
        not_scored: dict[str, set[str]] = {}
        scored = []
        for i in chosen:
            if not references[i]:
                not_scored.setdefault("no_reference", set()).add(board.footprints[i].uuid or board.footprints[i].lib_id)
            elif references.count(references[i]) > 1:
                not_scored.setdefault("duplicate_reference", set()).add(references[i])
            else:
                row = _score_part(board, i, angles, candidates, fixed, origin_mm, detail)
                if row is None:
                    not_scored.setdefault("no_connections", set()).add(references[i])
                else:
                    scored.append((i, row))
    except _Invalid as exc:
        return _error(str(exc))

    # every net of the board: one on no scored part still crosses the part's connections, or no longer does
    left = {n: len(lines) for n, lines in fixed[AS_IS].items()}
    gaps = [name for name, hit in (("nothing_scored", not scored), ("not_scored", not_scored),
                                   ("unknown_names", unknown or board.unknown_planes)) if hit]
    return {
        "status": "incomplete" if gaps else "scored",
        "coverage_gaps": gaps,
        "parts_scored": len(scored),
        **({"test_points_left_out": {"references": left_out, "reason": TEST_POINTS_NOT_WEIGHED}} if left_out else {}),
        # complete, never cut
        "not_scored": {k: sorted(v) for k, v in sorted(not_scored.items())},
        "unknown_names": {"parts": unknown, "plane_nets": board.unknown_planes},
        "parts": [row for _i, row in scored],
        "nets": {
            "left_out_as_plane": [{"net": n, "reason": r} for n, r in sorted(board.planes.items())
                                  if len(board.nets[n].pads) > 1],
            # as the board stands; a pose can bring a pad into a zone or out of it
            "joined_by_zone": [{"net": n, "pads": len(board.nets[n].pads), "connections_left": left[n]}
                               for n in sorted(left) if left[n] < len(board.nets[n].pads) - 1],
            "supply_nets_counted": sorted(n for n in left if left[n] == len(board.nets[n].pads) - 1
                                          and board.kinds[n] != "other"),
            "unrecognised_voltage_nets_counted": sorted(n for n in left if left[n] == len(board.nets[n].pads) - 1
                                                        and board.kinds[n] == "other" and is_voltage_name(n)),
            "footprints_with_unread_zones": sorted(board.footprint_zones),
        },
        "measure": "minimum spanning tree per net over copper pad centres (raw (at) plus drill offset), per pose",
        "not_checked": NOT_CHECKED,
    }
