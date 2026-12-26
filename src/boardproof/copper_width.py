"""Narrowest copper width between two pads of a net (GitHub issue 537).

Read-only. The figure is the widest-path bottleneck: the largest ``w`` for which a disc of diameter ``w`` can travel
through the net's copper from one pad to the other. It is ONE corridor: parallel copper is not added up, so it is not a
cross-section, a resistance or a current rating. The width added over all parallel routes between two groups of pads is
the argument ``cuts`` (``copper_cut``, issue 703).

Method: per copper layer the copper (tracks, pads, via discs, stored zone fill) less every drill hole is one shapely
geometry. For a width ``w`` it is eroded by ``w/2`` (the boundary's segments are buffered and subtracted, which avoids
GEOS's input simplification of a polygon; the radius is raised so the inscribed arcs never fall short), and the pads are joined when
a chain of eroded pieces links them; vias and plated through pads link pieces of DIFFERENT layers only, each at most
once on one way (else a way could go down and up one barrel around its own drill); overlapping drills are one barrel.
``w`` is found by bisection. Every shape is drawn inside the real copper (discs as inscribed polygons, holes as circumscribed ones,
zone fill as stored AND refilled), so the reported width errs only downwards.

P9: unsupported copper on the net (arc tracks, custom/trapezoid/chamfered/padstack pads, via padstacks, footprint zones, copper
graphics), a backdrilled or post-machined hole, an unreadable drill, or a zone whose stored fill a kicad-cli refill of a scratch copy does not confirm makes
the net's paths ``incomplete`` with no width.
"""

from __future__ import annotations

import importlib
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from boardproof import decoupling_check as dc
from boardproof import output_detail, raw_geometry, spec_check, write_layer
from boardproof.copper_path_check import node_layer, node_num, node_xy

DEFAULT_RESOLUTION_MM = 0.005
MIN_RESOLUTION_MM = 0.001
MAX_RESOLUTION_MM = 0.5
MAX_PAIRS = 100
MAX_PATH_TRIES = 500  # searches for a way that uses no via or plated hole twice
_DISC_QUAD = 32  # segments per quarter circle of drawn copper (inscribed)
_ERODE_QUAD = 16
_ERODE_FACTOR = 1.0 / math.cos(math.pi / (4 * _ERODE_QUAD))
_TOUCH_MM = 0.002
_SPOT_STEPS = 4  # the bottleneck spot is within this many resolutions of the width
_JOIN_MM = 1e-6  # two bits of one eroded piece closer than this touch

NOT_CHECKED = [
    "paths is one corridor only: parallel copper is not added up there (cuts adds it). Not a cross-section, resistance, temperature or current figure; "
    "a wide narrowest point alone does not show that a power path is good (current crowding, length and vias are not seen).",
    "Via and plated-hole barrels are not widths: width_mm is copper on the layers. via_transitions lists the barrels of one "
    "widest path; how many vias share the current is not counted.",
    "Every drill is cut out of the copper, so a path going by a hole on the same layer runs round it (solder or a lead "
    "filling the hole is ignored). The two end pads are reached at their hole (drilled) or with the disc's centre on the pad.",
    "Copper beyond a board edge or slot is not cut off (DRC reports that). Copper graphics without a net are not drawn.",
    "The zone fill is the stored one, confirmed by one kicad-cli refill of a scratch copy and narrowed to what both hold.",
    "Not DRC, not a verdict on the board and not verify_board.",
]


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason}


def _refill_board(path: Path) -> None:
    """Refill the SCRATCH copy ``path`` with kicad-cli (a seam tests stub)."""
    from boardproof import verify_board as gate

    gate.kicad_refill_in_place(path, compare_only=True)


def _polygons(geom: Any) -> list[Any]:
    if geom.geom_type == "Polygon":
        return [] if geom.is_empty else [geom]
    return [p for g in getattr(geom, "geoms", []) for p in _polygons(g)]


def _fill_shapes(zone: Any) -> list[tuple[str, Any]]:
    from shapely import make_valid
    from shapely.geometry import Polygon

    out = []
    for fill in zone.find_all("filled_polygon"):
        pts = fill.find("pts")
        if pts is None or any(c.name != "xy" for c in pts.children):
            raise raw_geometry.RawGeometryError("a filled_polygon with a point that is not (xy x y)")
        ring = [(raw_geometry.num(p.values[0], "xy"), raw_geometry.num(p.values[1], "xy")) for p in pts.find_all("xy")]
        out.extend((node_layer(fill), p) for p in _polygons(make_valid(Polygon(ring))))
    return out


def _zone_fills(root: Any, nets: set[str], table: dict[int, str]) -> dict[tuple[str, str], list]:
    """(net, layer) -> [(label, polygon)] of the top-level zones of ``nets``."""
    out: dict[tuple[str, str], list] = {}
    for zone in root.children:
        if zone.name != "zone" or zone.find("keepout") is not None:
            continue
        net = raw_geometry.net_name(zone, table)
        if net not in nets:
            continue
        name = zone.find("name")
        label = f"zone {name.values[0] if name is not None and name.values else net}"
        for layer, poly in _fill_shapes(zone):
            out.setdefault((net, layer), []).append((label, poly))
    return out


def _disc(at: tuple[float, float], diameter: float) -> Any:
    from shapely.geometry import Point

    return Point(at).buffer(diameter / 2, quad_segs=_DISC_QUAD)


def _capsule(a: tuple[float, float], b: tuple[float, float], width: float, quad: int = _DISC_QUAD) -> Any:
    from shapely.geometry import LineString, Point

    return (Point(a) if a == b else LineString([a, b])).buffer(width / 2, quad_segs=quad)


def _pad_shape(pad: raw_geometry.PadGeometry, layer: str) -> Any:
    """The pad's copper on ``layer``, never larger than the real outline."""
    from shapely.geometry import Polygon

    copper = pad.copper_on(layer)
    w, h = copper.size_mm
    centre = raw_geometry.place(pad.at_mm, pad.angle_deg, copper.offset_mm)
    if copper.chamfered:  # its corners are cut, and KiCad can draw another shape than the one written
        raise raw_geometry.RawGeometryError("a chamfered pad outline is not supported")
    if copper.shape == "circle":
        return _disc(centre, w)
    if copper.shape == "oval":
        half = max(w, h) / 2 - min(w, h) / 2
        ends = [(half, 0.0), (-half, 0.0)] if w >= h else [(0.0, half), (0.0, -half)]
        a, b = (raw_geometry.place(centre, pad.angle_deg, p) for p in ends)
        return _capsule(a, b, min(w, h))
    if copper.shape == "rect":
        return Polygon(dc.rect(centre, (w, h), pad.angle_deg))
    if copper.shape == "roundrect" and copper.layer == "F.Cu" and not pad.chamfered:
        r = min(max(pad.rratio, 0.0), 0.5) * min(w, h)
        core = Polygon(dc.rect(centre, (max(w - 2 * r, 1e-6), max(h - 2 * r, 1e-6)), pad.angle_deg))
        return core.buffer(r, quad_segs=_DISC_QUAD)
    shape = "chamfered" if pad.chamfered else copper.shape
    raise raw_geometry.RawGeometryError(f"a {shape} pad outline is not supported")


def _drill_sizes(pad_node: Any) -> list[float]:
    drill = pad_node.find("drill")
    atoms = [c.value for c in drill.children if c.is_atom] if drill is not None else []
    return [raw_geometry.num(v, "drill") for v in atoms if v not in ("oval", "")]


def _pad_hole(pad_node: Any, pad: raw_geometry.PadGeometry) -> Any | None:
    """The pad's drill, never smaller than the real hole (circumscribed); None for a pad without one."""
    sizes = _drill_sizes(pad_node)
    if not sizes:
        if pad.kind in ("thru_hole", "np_thru_hole"):
            raise raw_geometry.RawGeometryError("a through-hole pad with no readable drill")
        return None
    dx, dy = sizes[0], sizes[1] if len(sizes) > 1 else sizes[0]
    half = abs(dx - dy) / 2
    ends = [(half, 0.0), (-half, 0.0)] if dx >= dy else [(0.0, half), (0.0, -half)]
    a, b = (raw_geometry.place(pad.at_mm, pad.angle_deg, p) for p in ends)
    return _capsule(a, b, min(dx, dy) / math.cos(math.pi / (4 * _DISC_QUAD)))


# What a pad or via may hold for its copper and hole to be read here. Anything else can take copper or barrel away: a second
# drilling (_WIDER), start_end_only (a via without inner rings), a token of a later KiCad. The item's own net is then incomplete.
_WIDER = frozenset(("backdrill", "tertiary_drill", "front_post_machining", "back_post_machining"))
_KNOWN_VIA = frozenset(
    "at size drill layers net uuid tstamp locked free status teardrops tenting covering plugging capping filling padstack "
    "remove_unused_layers keep_end_layers zone_layer_connections".split())
_KNOWN_PAD = frozenset(
    "at size drill layers net uuid tstamp locked property padstack options primitives rect_delta roundrect_rratio chamfer chamfer_ratio "
    "remove_unused_layers keep_end_layers zone_layer_connections pinfunction pintype die_length die_delay solder_mask_margin "
    "solder_paste_margin solder_paste_margin_ratio clearance zone_connect thermal_width thermal_bridge_width thermal_bridge_angle "
    "thermal_gap teardrops tenting".split())


def _unknown_tokens(node: Any, known: frozenset) -> str | None:
    found = sorted({str(c.name) for c in node.children if not c.is_atom} - known)
    return f"({', '.join(found)}) is not supported, so its copper or barrel is not known" if found else None


def _wide_hole(node: Any, known: frozenset, at: tuple[float, float]) -> Any | None:
    """The largest disc that second drillings take from the copper of any net round this pad or via; None without one.
    Raises when there is a token whose effect, or a drilling whose size, is not known."""
    extra = [c for c in node.children if not c.is_atom and str(c.name) not in known and str(c.name) != "start_end_only"]
    if not extra:
        return None
    if why := _unknown_tokens(node, known | _WIDER | {"start_end_only"}):
        raise raw_geometry.RawGeometryError(why)
    sizes = [node_num(c, "size") if c.find("size") is not None else 0.0 for c in extra]
    if min(sizes) <= 0:
        raise raw_geometry.RawGeometryError(f"({extra[0].name}) without a readable size")
    return _disc(at, max(sizes) / math.cos(math.pi / (4 * _DISC_QUAD)))


class _Unsettled(Exception):
    """No width can be stated for a pad pair; the message says why."""


def _distinct(options: list[list[int]]) -> tuple[list[int] | None, set[int]]:
    """One junction for each transition, all different: (choice, set()), or (None, the transitions that cannot
    all be served because they share too few junctions)."""
    taken: dict[int, int] = {}  # junction -> transition

    def assign(t: int, visited: set[int], tried: set[int]) -> bool:
        tried.add(t)
        for j in options[t]:
            if j not in visited:
                visited.add(j)
                if j not in taken or assign(taken[j], visited, tried):
                    taken[j] = t
                    return True
        return False

    for t in range(len(options)):
        tried: set[int] = set()
        if not assign(t, set(), tried):
            return None, tried
    by_transition = {t: j for j, t in taken.items()}
    return [by_transition[t] for t in range(len(options))], set()


def _largest(ok: Any, start: int) -> int:
    """The largest k >= 1 with ``ok(k)``, else 0, for a monotone ``ok``: gallop from ``start``, then bisect."""
    step = 1
    if ok(start):
        low = start
        while ok(low + step):
            low, step = low + step, step * 2
        high = low + step
    else:
        high = start
        while high - step > 0 and not ok(high - step):
            high, step = high - step, step * 2
        low = max(high - step, 0)
    while high - low > 1:
        mid = (low + high) // 2
        low, high = (mid, high) if ok(mid) else (low, mid)
    return low


class _Net:
    """One net's copper per layer, its holes, junctions (vias, plated through pads) and end pads."""

    def __init__(self, layers: list[str]) -> None:
        self.layers = layers
        self.parts: dict[str, list[tuple[str, Any]]] = {name: [] for name in layers}
        self.junctions: list[dict] = []  # hole, layers, label, at, drill
        self.terminals: dict[str, list[dict]] = {}  # "REF.n" -> [{shape per layer, hole}]
        self.reasons: list[str] = []
        self.copper: dict[str, Any] = {}
        self._pieces: dict[tuple, list] = {}
        self._touching: dict[tuple, tuple[dict, dict]] = {}
        self._segments: dict[str, Any] = {}

    def close(self, holes: list[Any]) -> None:
        from shapely.ops import unary_union

        merged: list[dict] = []
        for junction in self.junctions:  # drills that overlap AND share a layer are one barrel
            while other := next((m for m in merged if m["layers"] & junction["layers"]
                                 and m["hole"].intersects(junction["hole"])), None):
                merged.remove(other)  # the union spans more layers, so look again
                junction = {**other, "hole": unary_union([other["hole"], junction["hole"]]),
                            "layers": other["layers"] | junction["layers"], "drill": min(other["drill"], junction["drill"])}
            merged.append(junction)
        self.junctions = merged
        cut = unary_union(holes)
        for layer in self.layers:
            self.copper[layer] = unary_union([g for _l, g in self.parts[layer]]).difference(cut)

    def pieces(self, layer: str, width: float, exact: bool = True) -> list[Any]:
        """The connected places a disc of diameter ``width`` can be centred on ``layer``. ``exact=False`` is GEOS's
        polygon erosion: far faster but off by up to 1 percent, so only a starting guess, never a reported figure."""
        key = (layer, width, exact)
        if key not in self._pieces:
            import shapely

            copper = self.copper[layer]
            if not width:  # plain connectivity of the drawn copper
                self._pieces[key] = _polygons(copper)
                return self._pieces[key]
            if not exact:
                self._pieces[key] = _polygons(copper.buffer(-width / 2 * _ERODE_FACTOR, quad_segs=_ERODE_QUAD))
                return self._pieces[key]
            if layer not in self._segments:
                segments = []
                for poly in _polygons(copper):
                    for ring in (poly.exterior, *poly.interiors):
                        xy = list(ring.coords)
                        segments.extend(zip(xy, xy[1:], strict=False))
                self._segments[layer] = shapely.linestrings(segments) if segments else None
            lines = self._segments[layer]
            if lines is not None:
                # one buffer per segment, then union in batches: same exact geometry, faster than one flat union_all
                bufs = shapely.buffer(lines, width / 2 * _ERODE_FACTOR, quad_segs=_ERODE_QUAD)
                if len(bufs) > 32:
                    band = shapely.union_all([shapely.union_all(bufs[i:i + 32]) for i in range(0, len(bufs), 32)])
                else:
                    band = shapely.union_all(bufs)
                self._pieces[key] = _polygons(copper.difference(band))
            else:
                self._pieces[key] = []
        return self._pieces[key]

    def touching(self, layer: str, width: float, exact: bool = True) -> tuple[dict, dict]:
        """For one layer and width: piece index -> junction indexes it touches, and -> end pads it reaches."""
        key = (layer, width, exact)
        if key not in self._touching:
            import shapely

            tol = width / 2 * _ERODE_FACTOR + _TOUCH_MM  # a disc of this diameter touches a hole
            reach: dict[int, list[int]] = {}
            ends: dict[int, list[str]] = {}
            pieces = self.pieces(layer, width, exact)
            if pieces:
                tree = shapely.STRtree(pieces)
                for j, junction in enumerate(self.junctions):
                    if layer in junction["layers"]:
                        for i in tree.query(junction["hole"], predicate="dwithin", distance=tol):
                            reach.setdefault(int(i), []).append(j)
                for name, pads in self.terminals.items():
                    for pad in pads:
                        if layer not in pad["shapes"]:
                            continue
                        if pad["hole"] is None:
                            hits = tree.query(pad["shapes"][layer], predicate="intersects")
                        else:
                            hits = tree.query(pad["hole"], predicate="dwithin", distance=tol)
                        for i in hits:
                            ends.setdefault(int(i), []).append(name)
            self._touching[key] = (reach, ends)
        return self._touching[key]

    def graph(self, width: float, layers: list[str], transitions: bool, exact: bool = True) -> tuple[dict, dict]:
        """The pieces at ``width``: (piece -> the end pads it reaches, piece -> {piece of another layer: junctions that
        touch both}). A piece is (layer, index)."""
        ends: dict[tuple[str, int], list[str]] = {}
        at_junction: dict[int, list[tuple[str, int]]] = {}
        for layer in layers:
            touched, reached = self.touching(layer, width, exact)
            ends.update({(layer, i): names for i, names in reached.items()})
            for i, junctions in touched.items():
                for j in junctions if transitions else []:
                    at_junction.setdefault(j, []).append((layer, i))
        links: dict[tuple[str, int], dict[tuple[str, int], list[int]]] = {}
        for j, pieces in at_junction.items():
            for one in pieces:
                for two in pieces:
                    if one[0] != two[0]:
                        links.setdefault(one, {}).setdefault(two, []).append(j)
        return ends, links

    def route(self, a: str, b: str, width: float, layers: list[str], transitions: bool,
              exact: bool = True) -> tuple[list, list[int]] | None:
        """A way from pad ``a`` to pad ``b`` that uses no junction twice, as (pieces, junctions between them), or
        None when there is none. A shortest way whose transitions cannot each have their own junction is split into
        searches that each drop one of the clashing transitions: complete, and capped by ``MAX_PATH_TRIES``."""
        ends, links = self.graph(width, layers, transitions, exact)
        starts = sorted(n for n, names in ends.items() if a in names)
        todo: list[frozenset] = [frozenset()]
        done: set[frozenset] = set()
        while todo:
            banned = todo.pop()
            if banned in done:
                continue
            done.add(banned)
            if len(done) > MAX_PATH_TRIES:
                raise _Unsettled(f"the search for a way that uses no via twice did not end within {MAX_PATH_TRIES} tries")
            previous: dict = dict.fromkeys(starts)
            queue = deque(starts)
            goal = None
            while queue and goal is None:
                node = queue.popleft()
                if b in ends.get(node, []):
                    goal = node
                    break
                for other in links.get(node, {}):
                    if other not in previous and frozenset((node, other)) not in banned:
                        previous[other] = node
                        queue.append(other)
            if goal is None:
                continue
            nodes = [goal]
            while previous[nodes[-1]] is not None:
                nodes.append(previous[nodes[-1]])
            nodes.reverse()
            steps = list(zip(nodes, nodes[1:], strict=False))
            chosen, clash = _distinct([links[one][two] for one, two in steps])
            if chosen is not None:
                return nodes, chosen
            todo.extend(banned | {frozenset(steps[t])} for t in clash)
        return None

    def widest(self, a: str, b: str, layers: list[str], transitions: bool, resolution: float) -> int:
        """The largest k for which ``a`` reaches ``b`` at width k * resolution (0: not even at the resolution).
        A guess from the fast erosion, then settled with the exact one, which alone decides the figure."""

        def ok(k: int, exact: bool) -> bool:
            return self.route(a, b, k * resolution, layers, transitions, exact) is not None

        guess = _largest(lambda k: ok(k, False), 1)
        return _largest(lambda k: ok(k, True), max(guess, 1))

    def anchor(self, key: tuple, layer: str, width: float) -> tuple[Any, str]:
        """Where a way ends on ``layer``, as places a disc centre of diameter ``width`` may be, and its name."""
        kind, which = key
        holes_and_shapes = ([(self.junctions[which]["hole"], None, self.junctions[which]["label"])] if kind == "junction"
                            else [(p["hole"], p["shapes"].get(layer), f"pad {which}") for p in self.terminals[which]
                                  if layer in p["shapes"]])
        reach = width / 2 * _ERODE_FACTOR + _TOUCH_MM
        from shapely.ops import unary_union

        return unary_union([shape if hole is None else hole.buffer(reach) for hole, shape, _l in holes_and_shapes]), \
            holes_and_shapes[0][2]

    def bottleneck(self, stretch: tuple, k: int, resolution: float) -> dict:
        """A spot on one way between the two anchors of ``stretch`` (layer, piece index, anchor, anchor), a part of the
        chosen way whose own width is k * resolution, where no disc ``_SPOT_STEPS`` resolutions wider fits nearby. The way is a chain of
        touching bits of the piece: where a wider disc fits nearby, and the narrow stretches between them. Without such a
        stretch the neck is at an anchor that no wider disc reaches (a pad's rim in a wide lane); else it is not placed. (One step wider would leave gaps too small to stand apart.)"""
        import shapely
        from shapely.ops import unary_union

        layer, index, one, two = stretch
        width, over = k * resolution, (k + _SPOT_STEPS) * resolution
        piece = self.pieces(layer, width)[index]
        wide = self.pieces(layer, over)
        touched, reached = self.touching(layer, over)
        sides, between, necks = [], [], []
        for key in (one, two):
            region, label = self.anchor(key, layer, width)
            mine = {i for i in range(len(wide)) if key[1] in (touched if key[0] == "junction" else reached).get(i, [])}
            sides.append(unary_union([region, *(wide[i] for i in mine)]))
            between.append(label)
            if not mine:  # no wider disc reaches this end of the way, so the copper round it is the neck
                necks.extend(_polygons(region.intersection(piece)))
        near_wide = unary_union([g.buffer(3 * resolution) for g in wide])
        nodes = _polygons(piece.intersection(near_wide))  # touching bits of the piece: first those a wider disc is near,
        first_narrow = len(nodes)
        nodes += _polygons(piece.difference(near_wide))  # then the narrow stretches between them
        tree = shapely.STRtree(nodes)
        previous: dict = {int(n): None for n in tree.query(sides[0], predicate="dwithin", distance=_JOIN_MM)}
        goals = {int(n) for n in tree.query(sides[1], predicate="dwithin", distance=_JOIN_MM)}
        queue = deque(sorted(previous))
        way: list[int] = []
        while queue and not way:
            node = queue.popleft()
            if node in goals:
                way = [node]
                while previous[way[-1]] is not None:
                    way.append(previous[way[-1]])
                break
            for other in sorted(int(n) for n in tree.query(nodes[node], predicate="dwithin", distance=_JOIN_MM)):
                if other not in previous:
                    previous[other] = node
                    queue.append(other)
        narrow = [n for n in way if n >= first_narrow]
        point = nodes[narrow[len(narrow) // 2]].representative_point() if narrow else necks[0].representative_point() if necks else None
        spot: dict = {"x_mm": None, "y_mm": None, "layer": layer, "between": between, "on": []}
        if point is None:
            return {**spot, "note": "not located: it is on this layer between the two named items"}
        near = sorted({label for label, g in self.parts[layer] if g.distance(point) <= width / 2 + 3 * resolution})
        return {**spot, "x_mm": round(point.x, 3), "y_mm": round(point.y, 3), "on": near[:8]}

    def along(self, a: str, b: str, way: tuple[list, list[int]], k: int,
              resolution: float) -> tuple[dict[str, float], tuple]:
        """Per layer, the narrowest width of the parts of ``way`` that run on that layer; and the first part that is
        as narrow as the whole way, as (layer, piece index, anchor, anchor)."""
        nodes, junctions = way
        anchors = [("pad", a), *(("junction", j) for j in junctions), ("pad", b)]
        if len(nodes) == 1:
            layer, index = nodes[0]
            return {layer: round(k * resolution, 4)}, (layer, index, anchors[0], anchors[1])
        out: dict[str, int] = {}
        narrowest: tuple | None = None
        for (layer, index), one, two in zip(nodes, anchors, anchors[1:], strict=False):

            def ok(m: int, exact: bool = True, layer: str = layer, one: tuple = one, two: tuple = two) -> bool:
                touched, reached = self.touching(layer, m * resolution, exact)
                return any(all(key in (touched if kind == "junction" else reached).get(i, []) for kind, key in (one, two))
                           for i in set(touched) | set(reached))

            guess = _largest(lambda m, _ok=ok: _ok(m, False), k)
            widest = _largest(lambda m, _ok=ok: _ok(m, True), max(guess, k))
            out[layer] = min(widest, out.get(layer, widest))
            if narrowest is None and widest == k:
                narrowest = (layer, index, one, two)
        return {layer: round(m * resolution, 4) for layer, m in out.items()}, narrowest

    def path(self, a: str, b: str, resolution: float) -> dict:
        k = self.widest(a, b, self.layers, True, resolution)
        if not k and self.route(a, b, 0.0, self.layers, True):
            raise _Unsettled(f"the drawn copper joining them is narrower than resolution_mm ({resolution}): lower it")
        single: dict[str, float | str | None] = {}
        for layer in self.layers:
            if all(any(layer in p["shapes"] for p in self.terminals[n]) for n in (a, b)):
                on = self.widest(a, b, [layer], False, resolution)
                narrow = not on and self.route(a, b, 0.0, [layer], False)
                single[layer] = round(on * resolution, 4) if on else "below_resolution" if narrow else None
        row: dict = {"pads": [a, b], "single_layer": single}
        if not k:
            return {**row, "status": "no_path", "width_mm": None, "per_layer": {}, "bottleneck": None, "via_transitions": []}
        width = k * resolution
        way = self.route(a, b, width, self.layers, True)
        nodes, junctions = way
        changes = [{"item": self.junctions[j]["label"], "at_mm": [round(v, 4) for v in self.junctions[j]["at"]],
                    "from": one[0], "to": two[0], "barrel_circumference_mm": round(math.pi * self.junctions[j]["drill"], 3)}
                   for one, two, j in zip(nodes, nodes[1:], junctions, strict=False)]
        per_layer, stretch = self.along(a, b, way, k, resolution)
        return {**row, "status": "measured", "width_mm": round(width, 4), "per_layer": per_layer,
                "bottleneck": self.bottleneck(stretch, k, resolution), "via_transitions": changes,
                "barrels_narrower_than_width": sum(1 for c in changes if c["barrel_circumference_mm"] < width)}


def _read_nets(root: Any, table: dict[int, str], layers: list[str], names: list[str],
               fills: dict) -> dict[str, _Net]:
    """Draw every requested net. A hole that cannot be read makes every net incomplete: it is cut from all."""
    nets = {name: _Net(layers) for name in names}
    holes: list[Any] = []
    shared: list[str] = []
    wide: list[tuple[str, Any]] = []  # item, disc: holes of any net drilled wider after plating
    footprints = raw_geometry.read_footprints(root)
    nodes = [c for c in root.children if c.name == "footprint"]
    refs: dict[str, int] = {}
    for fp in footprints:
        refs[fp.reference] = refs.get(fp.reference, 0) + 1
    for fp, node in zip(footprints, nodes, strict=True):
        for child in node.children:
            if child.name == "zone" and child.find("keepout") is None and raw_geometry.net_name(child, table) in nets:
                nets[raw_geometry.net_name(child, table)].reasons.append(f"a zone inside footprint {fp.reference} is not supported")
        for pad, raw in zip(fp.pads, [c for c in node.children if c.name == "pad"], strict=True):
            label = f"pad {fp.reference or '?'}.{pad.number}"
            try:
                hole = _pad_hole(raw, pad)
                on = pad._on_copper(label)
                wider = _wide_hole(raw, _KNOWN_PAD, pad.at_mm)
            except (raw_geometry.RawGeometryError, ValueError) as exc:
                shared.append(f"{label}: {exc}")
                continue
            if hole is not None:
                holes.append(hole)
            if wider is not None:
                wide.append((label, wider))
            net = nets.get(dc.pad_net(raw, table))
            if net is None or pad.kind == "np_thru_hole" or not on:
                continue
            if why := _unknown_tokens(raw, _KNOWN_PAD):
                net.reasons.append(f"{label}: {why}")
            shapes = {}
            stacked = pad.stack_mode != "normal"
            if stacked:  # shape, size and offset can differ per layer
                net.reasons.append(f"{label}: a padstack is not supported")
            for layer in layers:
                if stacked or layer not in on:
                    continue
                try:
                    shapes[layer] = _pad_shape(pad, layer)
                except raw_geometry.RawGeometryError as exc:
                    kept = layer in pad.zone_layer_connections or (pad.keep_end_layers and layer in ("F.Cu", "B.Cu"))
                    if kept or not pad.remove_unused_layers:  # an unflashed layer is less copper, never more
                        net.reasons.append(f"{label}: {exc}")
                    continue
                net.parts[layer].append((label, shapes[layer]))
            if hole is not None:
                net.junctions.append({"hole": hole, "layers": set(on), "label": label, "at": pad.at_mm,
                                      "drill": min(_drill_sizes(raw))})
            if fp.reference and pad.number:
                if refs[fp.reference] > 1:
                    net.reasons.append(f"{refs[fp.reference]} footprints are called {fp.reference}")
                net.terminals.setdefault(f"{fp.reference}.{pad.number}", []).append({"shapes": shapes, "hole": hole})
    for node in root.children:
        if node.name == "via":
            try:
                at, size, drill = node_xy(node, "at"), node_num(node, "size"), node_num(node, "drill")
                span = raw_geometry.child(node, "layers")
                ends = [str(v) for v in span.values] if span is not None else []
                lo, hi = sorted((layers.index(ends[0]), layers.index(ends[1])))
                name = raw_geometry.net_name(node, table)
                wider = _wide_hole(node, _KNOWN_VIA, at)
                unused, keep_ends = (raw_geometry._yes_no(node, flag, "a via") for flag in ("remove_unused_layers", "keep_end_layers"))
            except (raw_geometry.RawGeometryError, ValueError, IndexError) as exc:
                shared.append(f"a via could not be read: {exc}")
                continue
            hole = _disc(at, drill / math.cos(math.pi / (4 * _DISC_QUAD)))
            holes.append(hole)
            label = f"via at ({at[0]:g}, {at[1]:g})"
            if wider is not None:
                wide.append((label, wider))
            net = nets.get(name)
            if net is None:
                continue
            if why := _unknown_tokens(node, _KNOWN_VIA):
                net.reasons.append(f"{label}: {why}")
                continue
            if node.find("padstack") is not None:
                net.reasons.append(f"{label}: a via padstack is not supported")
                continue
            span_layers = layers[lo: hi + 1]
            net.junctions.append({"hole": hole, "layers": set(span_layers), "label": label, "at": at, "drill": drill})
            kept: set[str] = set(span_layers)
            if unused:  # draw only the rings the file proves
                connected = node.find("zone_layer_connections")
                kept = {str(v) for v in connected.values} if connected is not None else set()
                if keep_ends:
                    kept |= {ends[0], ends[1]}
            for layer in span_layers:
                if layer in kept:
                    net.parts[layer].append((label, _disc(at, size)))
        elif node.name in ("segment", "arc") or (node.name.startswith("gr_") and node.find("net") is not None):
            name = raw_geometry.net_name(node, table)
            net = nets.get(name)
            if net is None:
                continue
            layer = node_layer(node)
            if node.find("layer") is None and raw_geometry.child(node, "layers") is not None:  # with a solder mask opening
                on = [str(v) for v in raw_geometry.child(node, "layers").values if str(v).endswith(".Cu")]
                layer = on[0] if len(on) == 1 else ""
            if node.name != "segment":
                if layer in layers:
                    what = "an arc track" if node.name == "arc" else f"a copper graphic ({node.name})"
                    net.reasons.append(f"{what} on {layer} is not supported")
                continue
            if layer not in layers:
                net.reasons.append(f"a track is on {layer!r}, which is not a copper layer of the board")
                continue
            net.parts[layer].append(("track", _capsule(node_xy(node, "start"), node_xy(node, "end"), node_num(node, "width"))))
    for name, net in nets.items():
        for layer in layers:
            net.parts[layer].extend(fills.get((name, layer), []))
        drawn = [g for layer in layers for _l, g in net.parts[layer]]  # with the zone fill: KiCad clears only some of these holes
        for label, disc in wide:
            if any(g.intersects(disc) for g in drawn):  # on any layer: more than needed, never less
                net.reasons.append(f"{label} is drilled wider after plating, over copper of this net: not supported")
        net.reasons.extend(shared)
        net.close(holes)
    return nets


def _confirmed_fills(src: Path, root: Any, table: dict[int, str], names: set[str]) -> tuple[dict, dict[str, list[str]]]:
    """The fill to measure per (net, layer), and per net why it is not confirmed. One refill of a scratch copy,
    and none when no requested net has a zone."""
    from shapely.ops import unary_union

    from boardproof import verify_board as gate

    reasons: dict[str, list[str]] = {}
    zones = [c for c in root.children if c.name == "zone" and c.find("keepout") is None
             and raw_geometry.net_name(c, table) in names]
    if not zones:
        return {}, reasons
    stored = _zone_fills(root, names, table)
    fresh: dict = {}

    def refill(scratch: Path) -> None:
        _refill_board(scratch)
        fresh.update(_zone_fills(write_layer.load(scratch), names, table))

    report = gate.stored_fill_report(src)
    summary = gate.stored_fill_comparison(src, report, refill)
    bad = [z for z in report.get("zones", []) if z.get("comparison") != "matches"]
    for net in {raw_geometry.net_name(z, table) for z in zones}:
        mine = [z for z in bad if z.get("net") in (net, None, "", "?")]
        if summary["status"] in ("not_compared", "no_copper_zones") or mine:
            why = "; ".join(f"zone {z.get('name') or z.get('uuid')}: " + ", ".join([str(z.get("comparison")), *z.get("differences", [])])
                            for z in mine[:5])
            reasons[net] = [f"the stored zone fill is not confirmed by a refill ({why or summary.get('reason') or summary['status']}); "
                            f"{gate.fill_repair(report.get('zones', []))} and ask again"]
    both: dict = {}
    for key, items in stored.items():
        now = unary_union([p for _l, p in fresh.get(key, [])])
        both[key] = [(label, part) for label, p in items for part in _polygons(p.intersection(now))]
    return both, reasons


def arguments_problem(nets: Any, pads: Any, resolution_mm: Any, detail: Any) -> str | None:
    """Why the arguments that the width tools share cannot be used, or None."""
    if not isinstance(nets, list) or not nets or not all(isinstance(n, str) and n for n in nets):
        return "nets must be a non-empty list of net names"
    if pads is not None and (not isinstance(pads, list) or not all(isinstance(p, str) for p in pads) or len(set(pads)) < 2):
        return 'pads must be a list of at least two different "REF.number" strings, or omitted'
    if isinstance(resolution_mm, bool) or not isinstance(resolution_mm, (int, float)) \
            or not MIN_RESOLUTION_MM <= resolution_mm <= MAX_RESOLUTION_MM:
        return f"resolution_mm must be a number in [{MIN_RESOLUTION_MM}, {MAX_RESOLUTION_MM}]"
    if not isinstance(detail, bool):
        return "detail must be true or false"
    return None


def read_board(src: Path, names: list[str]) -> tuple[Any, dict[str, _Net]]:
    """The board's tree and every named net drawn, with the reasons that forbid a width in its ``reasons``. Raises for a
    board that cannot be read."""
    root = write_layer.load(src)
    table = raw_geometry.net_table(root)
    board = raw_geometry.board_copper_layers(root)
    if not board:
        raise raw_geometry.RawGeometryError("the board has no (layers ...) table, so its copper layers are unknown")
    fills, unconfirmed = _confirmed_fills(src, root, table, set(names))
    read = _read_nets(root, table, [name for name, _user in board], names, fills)
    for name, why in unconfirmed.items():
        read[name].reasons.extend(why)
    return root, read


def measure_pairs(read: dict[str, _Net], jobs: list[tuple[str, str, str]], resolution_mm: float) -> tuple[list[dict], list[str]]:
    """One row per (net, pad, pad) of ``jobs``, and why single pairs were not settled. What forbids a whole net is in its
    ``reasons``, also when it is found here."""
    paths: list[dict] = []
    reasons: list[str] = []
    for name, a, b in jobs:
        net = read[name]
        row: dict = {"net": name, "pads": [a, b], "status": "incomplete", "width_mm": None, "per_layer": {},
                     "single_layer": {}, "bottleneck": None, "via_transitions": []}
        if not net.reasons:
            try:
                row = {"net": name, **net.path(a, b, resolution_mm)}
            except _Unsettled as exc:
                reasons.append(f"{name}: {a} to {b}: {exc}")
            except Exception as exc:  # noqa: BLE001 - a geometry failure is never a width
                net.reasons.append(f"the copper could not be measured: {exc}")
        paths.append(row)
    return paths, reasons


def _cuts_problem(cuts: Any, names: list[str]) -> str | None:
    from boardproof import copper_cut

    if cuts is None:
        return None
    if not isinstance(cuts, list) or not 1 <= len(cuts) <= copper_cut.MAX_CUTS:
        return f"cuts must be a list of 1 to {copper_cut.MAX_CUTS} objects, or omitted"
    for i, cut in enumerate(cuts):
        if not isinstance(cut, dict) or set(cut) != {"net", "source", "sink"}:
            return f"cuts[{i}] needs exactly the keys net, source and sink" + spec_check.hint(cut, ("net", "source", "sink"))
        if cut["net"] not in names:
            return f"cuts[{i}]: its net must be one of nets"
        for side in ("source", "sink"):
            if not isinstance(cut[side], list) or not cut[side] or not all(isinstance(p, str) and p for p in cut[side]):
                return f'cuts[{i}]: {side} must be a list of at least one "REF.number" string'
        if set(cut["source"]) & set(cut["sink"]):
            return f"cuts[{i}]: a pad is both source and sink"
    return None


def _measure_cuts(read: dict[str, _Net], cuts: list[dict]) -> tuple[list[dict], list[str]]:
    """One row per cut, and why single ones have no figure. A net's own ``reasons`` are listed with the paths."""
    from boardproof import copper_cut

    try:
        importlib.import_module("scipy.optimize")
        missing = None
    except ImportError:
        missing = "scipy is not installed, so no cut was calculated (it comes with the krt extra)"
    rows: list[dict] = []
    reasons: list[str] = []
    for i, cut in enumerate(cuts):
        net = read[cut["net"]]
        found: dict = {"status": "incomplete"}
        why = missing
        if not net.reasons and not missing:
            try:
                found = copper_cut.measure_cut(net, cut["source"], cut["sink"])
            except _Unsettled as exc:
                why = str(exc)
            except Exception as exc:  # noqa: BLE001 - a failed calculation is never a width
                why = f"the calculation failed: {type(exc).__name__}: {exc}"
        if why:
            reasons.append(f"cuts[{i}] {cut['net']}: {why}")
        elif net.reasons:
            reasons.append(f"cuts[{i}] {cut['net']}: no figure, see the reasons of this net")
        rows.append({**cut, "total_width_mm": None, "per_layer_mm": {}, "barrels_mm": None, "neck": [], **found})
    return rows, reasons


def report_copper_width(
    pcb_path: str | Path,
    nets: list[str],
    pads: list[str] | None = None,
    resolution_mm: float = DEFAULT_RESOLUTION_MM,
    detail: bool = False,
    cuts: list[dict] | None = None,
    *,
    cancel: threading.Event | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict:
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if problem := arguments_problem(nets, pads, resolution_mm, detail) or _cuts_problem(cuts, nets):
        return _error(problem)
    if cancel is not None:
        request = {
            "pcb_path": str(src.absolute()),
            "nets": list(nets),
            "pads": list(pads) if pads is not None else None,
            "resolution_mm": resolution_mm,
            "detail": detail,
            "cuts": cuts,
        }
        with tempfile.TemporaryDirectory(prefix="boardproof_width_") as tmp:
            return _limited(request, Path(tmp), cancel=cancel, progress=progress)
    names = list(dict.fromkeys(nets))
    try:
        _root, read = read_board(src, names)
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")

    for i, cut in enumerate(cuts or []):
        net = read[cut["net"]]
        if (unknown := sorted(set(cut["source"] + cut["sink"]) - set(net.terminals))) and not net.reasons:
            return _error(f"cuts[{i}]: pads not found on net {cut['net']!r}: {unknown}")

    reasons: list[str] = []
    jobs: list[tuple[str, str, str]] = []
    unnamed: list[str] = []  # nets holding none of the named pads: not asked about
    for name in names:
        net = read[name]
        chosen = sorted(net.terminals) if pads is None else sorted(set(pads) & set(net.terminals))
        if pads is not None and not chosen and net.terminals:
            unnamed.append(name)
            continue
        if len(chosen) < 2:
            reasons.append(f"{name}: fewer than two {'selected ' if pads else ''}pads on this net, nothing measured")
        jobs.extend((name, a, b) for i, a in enumerate(chosen) for b in chosen[i + 1:])
    if pads is not None:
        unknown = sorted(set(pads) - {t for n in read.values() for t in n.terminals})
        if unknown:
            return _error(f"pads not found on the nets {names}: {unknown}")
    if len(jobs) > MAX_PAIRS:
        return _error(f"{len(jobs)} pad pairs, over the cap of {MAX_PAIRS}: name the pads to compare in pads")

    paths, unsettled = measure_pairs(read, jobs, resolution_mm)
    reasons.extend(unsettled)
    rows, unsettled = _measure_cuts(read, cuts or [])
    reasons.extend(unsettled)
    cut_nets = {cut["net"] for cut in cuts or []}
    for name in names:
        if name not in unnamed or name in cut_nets:
            reasons.extend(f"{name}: {r}" for r in dict.fromkeys(read[name].reasons))
    status = "incomplete" if reasons else "measured" if paths or rows else "nothing_checked"
    paths.sort(key=lambda p: (p["width_mm"] is not None, p["width_mm"] or 0.0, p["net"], p["pads"]))
    return {
        "status": status,
        **output_detail.capped("paths", paths, detail, "status"),
        "incomplete_reasons": reasons,
        "nets_without_named_pads": unnamed,
        "parameters": {"resolution_mm": resolution_mm},
        "accuracy": (f"width_mm is one corridor of the drawn copper, at most {resolution_mm} mm and 0.2 percent under "
                     "its true width at the narrowest point, never over it (rounded copper is drawn slightly inside)"),
        "not_checked": NOT_CHECKED,
        "note": "Read-only; not a verdict on the board and not verify_board. A narrowest width alone does not prove a power path good.",
        **(_cut_texts(rows) if cuts else {}),
    }


def _cut_texts(rows: list[dict]) -> dict:
    from boardproof import copper_cut

    return {
        "cuts": rows,
        "figures": ("paths[].width_mm: the widest single path, parallel copper not added up. cuts[].total_width_mm: the minimum "
                    "cut between source and sink, the width added over all parallel routes. It is not an equal share of current."),
        "cuts_accuracy": copper_cut.ACCURACY,
        "cuts_not_checked": copper_cut.NOT_CHECKED,
    }


def _worker_command() -> list[str]:
    """The one place the child process is named (tests replace it)."""
    return [sys.executable, "-P", "-X", "utf8", "-m", "boardproof._width_worker"]


def _limited(
    request: dict,
    tmp: Path,
    *,
    cancel: threading.Event | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """``report_copper_width`` in a child process ended on ``cancel``. Its scratch files lie in ``tmp``."""
    from boardproof import _cancellable_child

    parts_file, errors_file = tmp / "parts.jsonl", tmp / "errors.txt"
    source = str(Path(__file__).resolve().parents[1])  # the same code as here
    env = {**os.environ, **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(tmp)),
           "PYTHONPATH": os.pathsep.join(filter(None, [source, os.environ.get("PYTHONPATH")]))}
    (tmp / "request.json").write_text(json.dumps(request), encoding="utf-8")
    if progress is not None:
        progress(f"report_copper_width: starting {len(request['nets'])} net(s)")
    with errors_file.open("wb") as errors, subprocess.Popen(
            [*_worker_command(), str(tmp)], stdin=subprocess.PIPE, stdout=errors, stderr=errors, env=env, start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0) as child:
        _late, cancelled = _cancellable_child.wait_child(child, cancel=cancel)
    if cancelled:
        return _error("cancelled")
    for line in (parts_file.read_text(encoding="utf-8") if parts_file.is_file() else "").splitlines(keepends=True):
        if not line.endswith("\n"):
            break
        part = json.loads(line)
        if "report" in part:
            return part["report"]
    tail = errors_file.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1:]
    return _error(f"the calculation ended early (exit code {child.returncode}{': ' + tail[0] if tail else ''})")
