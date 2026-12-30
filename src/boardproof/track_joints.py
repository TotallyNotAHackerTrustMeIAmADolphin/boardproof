"""Where the tracks of a net meet, for the counts of ``find_track_width_changes`` (``all_joints``) and
``report_board_tidiness`` (``net_counts``); GitHub issue 690.

Read-only, and a measurement: nothing here says whether a joint, a width or a bend is right. Every figure comes from the raw tokens
of the top-level ``(segment)``, ``(arc)`` and ``(via)`` nodes and of the pads (page frame, mm), never from a ``kicad_tools``
convenience property.

A **joint** is a point of one net and layer where track ends lie (at most ``SAME_POINT_MM`` from one to the next) or where an end lies on
the body of another piece (within ``TOUCH_MM`` of its centreline, and farther than that from its ends: nearer it is a miss and no joint).
What meets there decides its kind:

* two segments and nothing else: ``bend``, or ``straight`` when the direction changes by at most ``angle_tol``;
* two segments that leave it in one direction (by the same tolerance), so that one lies on the other: ``doubled``;
* two pieces, at least one an arc: ``arc`` (its angle is not measured);
* three or more ends, or an end on the body of another piece: ``branch``.

Vias and pads of the net are places of their own for the width changes: every end on the copper of one via or pad belongs to it,
whatever its layer and also away from the centre, and so does a piece that passes over it. Vias and pads that share an end, or a
via with its centre in a pad, are one place.

A segment of at most ``SAME_POINT_MM`` is a piece without a direction: it is counted (``zero_length``) and takes part in no joint.
What cannot be read is named in ``Tracks.not_read``; nothing is left out silently.
"""

from __future__ import annotations

import dataclasses
import math
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable
from typing import Any

from boardproof import output_detail
from boardproof import raw_geometry as rg
from boardproof.board_routing_view import _track, _via
from boardproof.critical_nets import _arc_length, _point_seg
from boardproof.track_jogs import _fmt, _key

Point = tuple[float, float]
End = tuple[int, int]  # index of the piece, 0 for its start or 1 for its end

SAME_POINT_MM = 1e-4  # 0.1 micrometre, as the rounding of track_jogs, but measured from end to end
TOUCH_MM = 0.002  # as track_width_changes: a body this close to an end is there
NOISE_MM = 1e-10  # KiCad stores whole nanometres, so a distance of exactly a limit is a real value: it is inside wherever it lies
ANGLE_TOL_DEG = 0.5  # as the mini diagonals: a smaller change of direction is no bend
RIGHT_ANGLE_TOL_DEG = 0.05  # a right angle of short pieces, stored on the nanometre grid, is not exactly 90
DEFAULT_SHORT_STEP_MAX_MM = 1.0

_CROSSING = "Pieces that cross, or whose copper only overlaps side by side, without an end of one on the centreline of the other are no joint."
_MISS = "Two ends that miss each other by more than 0.0001 mm are no joint (find_track_end_misses), unless one lies on the body of the other piece (a branch)."
WIDTH_NOT_COUNTED = [
    _CROSSING,
    _MISS,
    "An end belongs to a via or pad when its point lies on that copper: an end beside it whose round cap overlaps it does not, and two vias or pads that only overlap are two places.",
    "Tracks joined only by a zone are not seen as joined.",
    "A piece that crosses a pad without an end on it is seen only where its point nearest to the pad's centre lies on the pad.",
]
NET_NOT_COUNTED = [
    "Arcs are pieces of their own (arcs): a joint with an arc end is in arc_joints, never a bend, and an arc is no short step.",
    "Where three or more ends meet, or an end lies on the body of another piece, is a branch and no bend, whatever the angles.",
    "Where two tracks leave a common end in one direction (within 0.5 degrees), so one lies on the other, is in doubled_ends and no bend.",
    _CROSSING,
    _MISS,
    "Two ends at different points of one via or pad are no joint.",
    "A bend on a via or a pad counts like any other.",
    "A chamfer of a corner is a short step too when it is short enough.",
]


@dataclasses.dataclass
class Piece:
    kind: str  # segment or arc
    net: str
    layer: str
    points: list[Point]  # an arc as a polyline
    width: float
    length: float

    @property
    def ends(self) -> tuple[Point, Point]:
        return self.points[0], self.points[-1]


@dataclasses.dataclass
class Tracks:
    pieces: list[Piece]  # without those of no length
    zero_length: list[Piece]
    vias: list[Any]  # board_routing_view._Copper
    pads: dict[str, list[tuple[str, rg.PadGeometry]]]  # net -> (name, pad)
    not_read: list[str]
    not_read_nodes: list[Any] = dataclasses.field(default_factory=list)  # the nodes of ``not_read``: ids can be absent or repeated


@dataclasses.dataclass
class Joint:
    net: str
    layer: str
    at: Point
    ends: list[End]
    through: list[int]  # pieces that pass it without an end there


def read_tracks(root: Any, nets: Iterable[str] | None = None) -> Tracks:
    """The tracks, arcs, vias and pads of ``nets`` (None: every net). Raises for a board without a readable layer or net table
    or with a footprint that cannot be read; a track or via that cannot be read is named in ``not_read``."""
    rows = rg.board_copper_layers(root)
    if not rows:
        raise rg.RawGeometryError("the board has no copper rows in its (layers ...) table")
    layers, table = [name for name, _ in rows], rg.net_table(root)
    wanted = None if nets is None else set(nets)
    out = Tracks([], [], [], {}, [])
    for node in (c for c in root.children if not c.is_atom and c.name in ("segment", "arc", "via")):
        try:
            if node.name == "via":
                via = _via(node, table, layers)
                if wanted is None or via.net in wanted:
                    out.vias.append(via)
                continue
            track = _track(node, table, layers)
            length = math.dist(track.points[0], track.points[-1])
            if node.name == "arc" and len(track.points) > 2:
                length = _arc_length(*(rg._pair(rg._one(node, n), n) for n in ("start", "mid", "end")))
        except (rg.RawGeometryError, ValueError, IndexError, TypeError, AttributeError) as exc:
            out.not_read.append(f"{node.name} {rg.direct_uuid(node) or '(no uuid)'}: {exc}")
            out.not_read_nodes.append(node)
            continue
        if wanted is not None and track.net not in wanted:
            continue
        piece = Piece(track.kind, track.net, track.layer, track.points, track.width, length)
        same = _same_point(*piece.ends)
        (out.zero_length if same and piece.kind == "segment" else out.pieces).append(piece)
    nodes = [n for n in root.children if not n.is_atom and n.name == "footprint"]
    for fp, node in zip(rg.read_footprints(root), nodes, strict=True):
        for pad, pad_node in zip(fp.pads, (c for c in node.children if not c.is_atom and c.name == "pad"), strict=True):
            net = rg.net_name(pad_node, table)
            if net and (wanted is None or net in wanted):
                out.pads.setdefault(net, []).append((f"{fp.reference or '?'}.{pad.number or '?'}", pad))
    return out


def _same_point(a: Point, b: Point) -> bool:
    return math.dist(a, b) <= SAME_POINT_MM + NOISE_MM


def _points(ends: list[tuple[Point, End]]) -> list[list[tuple[Point, End]]]:
    """The ends grouped by point: each at most ``SAME_POINT_MM`` from another one of its group."""
    cells: dict[tuple[int, int], list[int]] = {}
    group = list(range(len(ends)))

    def root(n: int) -> int:
        while group[n] != n:
            n = group[n]
        return n

    size = 2 * SAME_POINT_MM  # of a cell: two ends of one point lie in cells side by side
    for n, (at, _) in enumerate(ends):
        cx, cy = math.floor(at[0] / size), math.floor(at[1] / size)
        for cell in ((cx + dx, cy + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)):
            for other in cells.get(cell, ()):
                if _same_point(at, ends[other][0]):
                    group[root(n)] = root(other)
        cells.setdefault((cx, cy), []).append(n)
    out: dict[int, list[tuple[Point, End]]] = {}
    for n, end in enumerate(ends):
        out.setdefault(root(n), []).append(end)
    return list(out.values())


def joints(tracks: Tracks) -> list[Joint]:
    """Every point where an end lies, per net and layer."""
    groups: dict[tuple[str, str], list[int]] = {}
    for i, piece in enumerate(tracks.pieces):
        groups.setdefault((piece.net, piece.layer), []).append(i)
    out: list[Joint] = []
    near = TOUCH_MM + NOISE_MM
    for (net, layer), members in sorted(groups.items()):
        found = _points([(at, (i, side)) for i in members for side, at in enumerate(tracks.pieces[i].ends)])
        here = sorted((Joint(net, layer, min(at for at, _ in ends), [end for _, end in ends], []) for ends in found), key=lambda j: j.at)
        xs = [j.at[0] for j in here]
        for i in members:
            piece = tracks.pieces[i]
            for a, b in zip(piece.points, piece.points[1:], strict=False):
                y0, y1 = min(a[1], b[1]) - near, max(a[1], b[1]) + near
                for joint in here[bisect_left(xs, min(a[0], b[0]) - near) : bisect_right(xs, max(a[0], b[0]) + near)]:
                    if (y0 <= joint.at[1] <= y1 and i not in joint.through and _point_seg(joint.at, a, b) <= near
                            and all(math.dist(joint.at, end) > near for end in piece.ends) and all(i != k for k, _ in joint.ends)):
                        joint.through.append(i)
        out += here
    return out


def angle_deg(tracks: Tracks, joint: Joint) -> float:
    """The angle between the two segments of a joint: 180 is straight on, 90 a right angle, 0 back on itself."""
    (i, side_i), (k, side_k) = joint.ends
    p, r = tracks.pieces[i].ends[1 - side_i], tracks.pieces[k].ends[1 - side_k]
    q, s = tracks.pieces[i].ends[side_i], tracks.pieces[k].ends[side_k]
    (ax, ay), (bx, by) = (p[0] - q[0], p[1] - q[1]), (r[0] - s[0], r[1] - s[1])
    return math.degrees(abs(math.atan2(ax * by - ay * bx, ax * bx + ay * by)))


def kind_of(tracks: Tracks, joint: Joint) -> str:
    """``end`` (one end, nothing else), ``straight``, ``bend``, ``doubled``, ``arc`` or ``branch``."""
    if joint.through or len(joint.ends) > 2:
        return "branch"
    if len(joint.ends) == 1:
        return "end"
    if any(tracks.pieces[i].kind == "arc" for i, _ in joint.ends):
        return "arc"
    angle = angle_deg(tracks, joint)
    return "doubled" if angle <= ANGLE_TOL_DEG else "bend" if 180.0 - angle > ANGLE_TOL_DEG else "straight"


# --- width changes at every joint ---


def _on_via(via: Any, layer: str, at: Point) -> bool:
    shapes = via.shapes.get(layer)
    return bool(shapes) and math.dist(at, via.at) <= shapes[0][2] / 2 + NOISE_MM


def _nearest(points: list[Point], to: Point) -> Point:
    """The point of a polyline nearest to ``to``."""
    best = points[0]
    for a, b in zip(points, points[1:], strict=False):
        dx, dy = b[0] - a[0], b[1] - a[1]
        n2 = dx * dx + dy * dy
        t = 0.0 if n2 == 0 else max(0.0, min(1.0, ((to[0] - a[0]) * dx + (to[1] - a[1]) * dy) / n2))
        near = (a[0] + t * dx, a[1] + t * dy)
        if math.dist(near, to) < math.dist(best, to):
            best = near
    return best


@dataclasses.dataclass
class _Place:
    """One via or pad, or several that are one place."""

    kind: str
    at: Point
    name: str
    ends: set[End]
    pieces: set[int]


def _places(tracks: Tracks) -> tuple[list[_Place], set[int]]:
    """The vias and pads with the ends and pieces on them, joined where they are one place, and the pieces near a pad whose outline is
    not proven."""
    by_net: dict[str, list[int]] = {}
    for i, piece in enumerate(tracks.pieces):
        by_net.setdefault(piece.net, []).append(i)
    boxes = [(min(x for x, _ in p.points), min(y for _, y in p.points), max(x for x, _ in p.points), max(y for _, y in p.points)) for p in tracks.pieces]
    places: list[_Place] = []
    unproven: set[End] = set()

    def take(kind: str, at: Point, name: str, net: str, reach: float, covers: Any) -> None:
        place = _Place(kind, at, name, set(), set())
        for i in by_net.get(net, ()):
            x0, y0, x1, y1 = boxes[i]
            if not (x0 - reach <= at[0] <= x1 + reach and y0 - reach <= at[1] <= y1 + reach):
                continue
            piece = tracks.pieces[i]
            for side, end in enumerate(piece.ends):
                if (on := covers(piece.layer, end)) is None:
                    unproven.add((i, side))
                elif on:
                    place.ends.add((i, side))
                    place.pieces.add(i)
            if i not in place.pieces:
                if (over := covers(piece.layer, _nearest(piece.points, at))) is None:
                    unproven.add((i, 2))
                elif over:
                    place.pieces.add(i)
        places.append(place)

    pad_of: dict[str, list[tuple[rg.PadGeometry, int]]] = {}
    for net, pads in sorted(tracks.pads.items()):
        for name, pad in pads:
            pad_of.setdefault(net, []).append((pad, len(places)))
            take("pad", rg.front_centre(pad), name, net, rg.pad_reach(pad) + 1e-6, lambda layer, at, pad=pad: rg.pad_covers(pad, layer, at))
    parent: dict[int, int] = {}

    def root(n: int) -> int:
        while parent.setdefault(n, n) != n:
            n = parent[n]
        return n

    for via in tracks.vias:
        n = len(places)
        take("via", via.at, "", via.net, max(s[0][2] for s in via.shapes.values()) / 2 + 1e-6, lambda layer, at, via=via: _on_via(via, layer, at))
        for pad, k in pad_of.get(via.net, ()):
            if any(rg.pad_covers(pad, layer, via.at) for layer in via.shapes):
                parent[root(n)] = root(k)
    owner: dict[End, int] = {}
    for n, place in enumerate(places):
        for end in place.ends:
            parent[root(n)] = root(owner.setdefault(end, n))
    joined: dict[int, list[_Place]] = {}
    for n, place in enumerate(places):
        joined.setdefault(root(n), []).append(place)
    out = []
    for group in joined.values():
        first = min(group, key=lambda p: (p.kind != "pad", p.name, p.at))  # a pad gives the place its name
        out.append(_Place(first.kind, first.at, first.name, set().union(*(p.ends for p in group)), set().union(*(p.pieces for p in group))))
    return out, {i for i, _ in unproven - set(owner)}


def nets_near_unproven_pads(tracks: Tracks) -> set[str]:
    """The nets with a piece near a pad whose copper outline is not proven."""
    return {tracks.pieces[i].net for i in _places(tracks)[1]}


def _different(widths: Iterable[float]) -> list[float]:
    return sorted({round(w, 6) for w in widths})


def width_changes(root: Any, nets: list[str] | None, listed: list[dict], detail: bool) -> dict[str, Any]:
    """Every place where pieces of different width meet and that is not in ``listed`` (the findings on straight runs), and the
    length per width of each net."""
    tracks = read_tracks(root, nets)
    pieces = tracks.pieces
    known = {(f["net"], f["layer"], _key(tuple(f["joint"]))) for f in listed}
    places, unproven = _places(tracks)
    taken = {end: place for place in places for end in place.ends}
    points = joints(tracks)
    for joint in points:
        for end in joint.ends:
            if end in taken:
                taken[end].pieces.update(joint.through)
    rows: list[dict] = []

    def add(kind: str, net: str, at: Point, members: Iterable[int], pad: str = "") -> None:
        members = list(members)
        widths = _different(pieces[i].width for i in members)
        if len(widths) < 2:
            return
        layers = sorted({pieces[i].layer for i in members})
        rows.append({"kind": kind, "net": net, "layers": layers, "at": [round(v, 6) for v in at], "widths_mm": widths, **({"pad": pad} if pad else {}),
                     "line": f"{net or '(no net)'}\t{'+'.join(layers)}\t{kind}{' ' + pad if pad else ''}\t{_fmt(at)}\twidths {' / '.join(f'{w:.4f}' if w == round(w, 4) else f'{w:.6f}' for w in widths)} mm"})

    for place in places:
        if not place.pieces:
            continue
        first = pieces[min(place.pieces)]
        spots = {(pieces[i].net, pieces[i].layer, _key(pieces[i].ends[side])) for i, side in place.ends}
        if len(spots) == 1 and spots <= known and place.pieces == {i for i, _ in place.ends}:
            continue  # the straight joint of a finding, off the centre of this via
        add(place.kind, first.net, place.at, place.pieces, place.name)
    for joint in points:
        if any(end in taken for end in joint.ends) or (
                len(joint.ends) == 2 and any((joint.net, joint.layer, _key(pieces[i].ends[side])) in known for i, side in joint.ends)):
            continue
        add(kind_of(tracks, joint), joint.net, joint.at, [i for i, _ in joint.ends] + joint.through)
    rows.sort(key=lambda r: r["line"])

    lengths: dict[str, dict[float, float]] = {}
    for piece in pieces:
        per = lengths.setdefault(piece.net, {})
        width = round(piece.width, 6)
        per[width] = per.get(width, 0.0) + piece.length
    kinds: dict[str, Counter] = {}
    for piece in [*pieces, *tracks.zero_length]:
        kinds.setdefault(piece.net, Counter())[piece.kind] += 1
    table = [{"net": net, "segments": kinds[net]["segment"], "arcs": kinds[net]["arc"], "widths": len(lengths.get(net, {})),
              "length_mm_by_width": {f"{w:.6f}".rstrip("0").rstrip("."): round(mm, 4) for w, mm in sorted(lengths.get(net, {}).items())}} for net in kinds]
    table.sort(key=lambda r: (-r["widths"], r["net"]))
    reasons = []
    if tracks.not_read:
        reasons.append(f"{len(tracks.not_read)} track(s) or via(s) could not be read: they are in no figure here (see not_read)")
    if unproven:
        reasons.append(f"{len(unproven)} track piece(s) lie near a pad whose copper outline is not proven: a change across that pad may be missing, and one at an end there may have the wrong kind")
    return {
        **output_detail.capped("changes", rows, detail),
        **output_detail.listing("nets", table, detail),
        "nets_with_several_widths": sum(r["widths"] > 1 for r in table),
        "zero_length_segments": len(tracks.zero_length),
        **output_detail.listing("not_read", tracks.not_read, detail),
        "incomplete_reasons": reasons,
        "not_counted": WIDTH_NOT_COUNTED,
    }


# --- counts per net ---

COUNTS = ("segments", "arcs", "vias", "bends", "bends_90_or_less", "short_steps", "branches", "arc_joints", "doubled_ends", "zero_length")


_APART = {"branch": "branches", "arc": "arc_joints", "doubled": "doubled_ends"}


CORNER_TOL_DEG = 1.0  # a 45 degree corner drawn on the nanometre grid


def _turn_deg(a: Point, b: Point, c: Point) -> float:
    """The signed change of direction at ``b`` on the way from ``a`` over ``b`` to ``c``."""
    (ux, uy), (vx, vy) = (b[0] - a[0], b[1] - a[1]), (c[0] - b[0], c[1] - b[1])
    return math.degrees(math.atan2(ux * vy - uy * vx, ux * vx + uy * vy))


def short_pieces(tracks: Tracks, short_step_max_mm: float) -> list[tuple[str, str]]:
    """``(net, kind)`` of every short step of ``net_counts`` (a segment shorter than the limit with a bend at both ends), told apart by
    its two neighbours (issue 808): ``sideways_step``, they run in the same direction; ``corner_45``, the track turns by 45 degrees
    the same way at both ends, so by 90 in all; ``other``, neither (a chord of a curve drawn in segments, say)."""
    beyond: dict[int, dict[int, Point]] = {}  # piece -> end with a bend -> the far point of the neighbour there
    for joint in joints(tracks):
        if kind_of(tracks, joint) == "bend":
            (i, side_i), (k, side_k) = joint.ends
            beyond.setdefault(i, {})[side_i] = tracks.pieces[k].ends[1 - side_k]
            beyond.setdefault(k, {})[side_k] = tracks.pieces[i].ends[1 - side_i]
    out = []
    for i, sides in beyond.items():
        piece = tracks.pieces[i]
        if len(sides) != 2 or not round(piece.length, 6) < short_step_max_mm:
            continue
        first, last = _turn_deg(sides[0], *piece.ends), _turn_deg(*piece.ends, sides[1])
        corner = first * last > 0 and abs(abs(first) - 45.0) <= CORNER_TOL_DEG and abs(abs(last) - 45.0) <= CORNER_TOL_DEG
        out.append((piece.net, "corner_45" if corner else "sideways_step" if abs(first + last) <= ANGLE_TOL_DEG else "other"))
    return out


def net_counts(root: Any, short_step_max_mm: float) -> dict[str, Any]:
    """Per net and in total: pieces, bends, bends of 90 degrees or less, short steps, branches; and where the last three are."""
    tracks = read_tracks(root)
    pieces = tracks.pieces
    per: dict[str, Counter] = {}
    for piece in pieces:
        per.setdefault(piece.net, Counter())["segments" if piece.kind == "segment" else "arcs"] += 1
    for piece in tracks.zero_length:
        per.setdefault(piece.net, Counter()).update(("segments", "zero_length"))
    for via in tracks.vias:
        per.setdefault(via.net, Counter())["vias"] += 1
    bent: Counter = Counter()  # piece -> ends with a bend
    sharp, steps = [], []
    for joint in joints(tracks):
        kind = kind_of(tracks, joint)
        if kind in _APART:
            per[joint.net][_APART[kind]] += 1
        if kind != "bend":
            continue
        per[joint.net]["bends"] += 1
        bent.update(i for i, _ in joint.ends)
        if (angle := angle_deg(tracks, joint)) <= 90.0 + RIGHT_ANGLE_TOL_DEG:
            per[joint.net]["bends_90_or_less"] += 1
            sharp.append({"net": joint.net, "layer": joint.layer, "at": list(joint.at), "angle_deg": round(angle, 2)})
    for i, count in bent.items():
        piece = pieces[i]
        if count == 2 and round(piece.length, 6) < short_step_max_mm:
            per[piece.net]["short_steps"] += 1
            a, b = sorted(piece.ends)
            steps.append({"net": piece.net, "layer": piece.layer, "from": list(a), "to": list(b), "length_mm": round(piece.length, 4)})
    sharp.sort(key=lambda r: (r["net"], r["layer"], r["at"]))
    steps.sort(key=lambda r: (r["net"], r["layer"], r["from"], r["to"]))
    nets = [{"net": net, **{name: count[name] for name in COUNTS}} for net, count in per.items()]
    nets.sort(key=lambda r: (-r["short_steps"] - r["bends_90_or_less"], -r["bends"], r["net"]))
    return {
        "status": "incomplete" if tracks.not_read else "listed" if per else "nothing_checked",
        "total": {name: sum(r[name] for r in nets) for name in COUNTS},
        "nets": nets, "bends_90_or_less": sharp, "short_steps": steps, "not_read": tracks.not_read,
        "parameters": {"short_step_max_mm": short_step_max_mm, "bend_min_deg": ANGLE_TOL_DEG, "right_angle_tol_deg": RIGHT_ANGLE_TOL_DEG},
        "not_counted": NET_NOT_COUNTED,
    }
