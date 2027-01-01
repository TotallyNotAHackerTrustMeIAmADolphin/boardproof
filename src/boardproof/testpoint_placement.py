"""Put test points onto the copper their nets already have (propose/confirm; GitHub issue 522).

Owner rule (2026-12-17): a test point may sit anywhere on the board. Its position is not planned or anchored at
placement time and test points are not arranged in blocks; the net is routed first, then each test point goes
somewhere on that net's track or pour. So the old position of a test point plays no part in the choice.

Propose reads the board from raw tokens (``changed_copper._read_items``, ``placement_anchor.read_parts``; never a
``kicad_tools`` convenience property) and writes nothing. For each test point, on the side it is on:

1. candidate spots: points along the centre lines of the net's tracks and arcs, and a grid over the net's stored
   zone fill where the fill covers the whole pad;
2. a spot is free when the pad keeps the board's own clearances (``changed_copper.PairClearances``: pad override,
   custom rule, net class, board minimum; hole, hole-to-hole and board-edge minimums of the project) from all other
   copper and holes, vias and pads of its own net included, stays out of every rule area that forbids pads, tracks, vias or
   footprints, its courtyard meets no other courtyard on the same side of the board, and no drilled pad hole of one lies in a courtyard
   of the other on either side (KiCad's pth_inside_courtyard and npth_inside_courtyard). Pour of another net is no obstacle:
   the refill moves it back, and the DRC of the confirm judges the result;
3. of the free spots those where nothing was seen within the two distances of ``check_testpoint_distances`` go first (``testpoint_places``: a probe that slips onto another
   net, solder that flows to a pad of the same net on another part), then those with nothing seen within the probe distance, and of these the one with
   the most room around it is taken. Where none does the test point is placed all the same and its row says what is near (issue 579); the confirm measures the result.

A test point with no free spot whose net has fill on another layer gets a spot over that fill with a through via beside the
pad and a track from pad to via (sizes: the net class of the net). A test point that finds none is reported and stays.
A side is never changed (issue 563).

Confirm copies the project into a new revision, refills the unchanged copy with kicad-cli as the baseline, moves the test
points through the write layer, refills, reloads and refuses (``write_not_verified``) unless ``CHECK_SENTENCE`` holds.
The search knows no silkscreen rule and not every other one, so a moved test point that a new error-level finding names is left
out and the smaller batch is built and proven again from a fresh copy, with every check (issue 579).

Test seam ``drc`` is a keyword of the Python confirm function only; the tool layer must not expose it.
"""

from __future__ import annotations

import math
import time
import uuid
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import board_groups, board_rules, changed_copper, checkpoint, copper_width_compare, courtyard_area, drc_compare, edge_loops, kicad_cli, net_groups, output_detail, placement_anchor, raw_geometry, rule_files, testpoint_distance, testpoint_places, write_layer, track_lock
from boardproof.alignment_offsets import is_test_point
from boardproof.copper_path_check import node_layer, node_num, node_xy
from boardproof.dangling_copper import net_of_uuids
from boardproof.stitching_vias import _fill_areas, _read_via, _via_node
from boardproof.net_groups import pairs_per_net
from boardproof.testpoint_places import shifted as _shifted

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_testpoint_placement"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_OUT_SUFFIX = "_testpoints"
_STEP_MM = 0.25  # search resolution along a track and over a fill; not a rule
_MAX_FILL_SPOTS = 20_000  # per zone fill piece: a larger one is searched on a coarser grid
_EPS = 1e-7
_SAG_MM = 5e-3  # courtyard arcs and circles are polylines, and a chain is closed on a grid
# KiCad's values when the project file does not hold the key (include/board_design_settings.h, 10.0.7)
_KICAD_DEFAULTS = {"min_hole_clearance": 0.25, "min_hole_to_hole": 0.25, "min_copper_edge_clearance": 0.5}

CHECK_SENTENCE = (
    "The confirm refills the unchanged copy with kicad-cli as the baseline, moves the test points, refills again, reloads and refuses (ok "
    "false, nothing written) unless: every test point, via and track reads back exactly as planned and nothing else "
    "but zone fill changed; each moved test point still fits by the same rules; there is no new error-level DRC finding; no "
    "unconnected item opened (" + net_groups.OPENED_CLAUSE + "), and each test point that touched no copper of its net before lowers its net's count by one; "
    "and no unconnected item names a moved test point's pad, via or track. A new error-level DRC finding (silkscreen, for example) that names a moved test point "
    "does not refuse the others: that one stays where it was, is listed in without_room with the finding, and the smaller batch is built and checked again from "
    "the start; so is one that no longer fits because another stayed. When none is left, when none of the new findings names a moved test point, or when those that do are on a uuid that two items of the board share, all is refused."
)


def _error(reason: str, **extra: Any) -> dict:
    return {"status": "error", "reason": reason, **extra}


class _Incomplete(Exception):
    """Something the decision needs is not readable."""


class _TestPoint:
    def __init__(self, part: placement_anchor.Part, item: Any, centre: tuple[float, float]) -> None:
        self.part, self.item = part, item
        self.uuid = raw_geometry.direct_uuid(part.node)
        self.centre = centre  # of the pad's copper, page mm

    @property
    def items(self) -> tuple[Any, ...]:
        """The copper that moves with the footprint: what ``courtyard_blocked`` takes (``passive_placement`` has several pads)."""
        return (self.item,)


class _Board:
    """The board as the search sees it; ``place`` keeps it current while test points are moved."""

    def __init__(self, pcb: Path, root: Any, *, courtyards: bool = True, need_outline: bool = True, areas_against: str | None = None) -> None:
        """Without ``courtyards`` none are read: for a caller that places no footprint (``pad_stitching_vias``). Without
        ``need_outline`` an outline that is not understood refuses nothing: ``no_outline`` says why, and ``copper_blocked``
        then judges no board edge (``via_fill_move``, which leaves the edge to its confirm's DRC). With ``areas_against`` only the
        rule areas that forbid that kind of item count (``vias``); else those that forbid anything but copper pour."""
        import shapely

        self.incomplete: list[str] = []
        self.notes: list[str] = []
        self.root, self.pcb = root, pcb
        self.read_places: Callable[[], testpoint_places.Places] | None = None  # set by the search
        self._places: testpoint_places.Places | None = None
        self.no_places = ""  # why the two distances are not known
        self.items, _named, self.layers = changed_copper._read_items(root, self.notes)
        self.members: dict[int, list[Any]] = {}  # by footprint node, not by uuid: footprints may share one (issue 575)
        for item in self.items.values():
            if item.parent is not None:
                self.members.setdefault(id(item.parent), []).append(item)
        self.rules = changed_copper.PairClearances(pcb, self.incomplete)
        self.reach = self.rules.reach(self.items.values())
        severities = self.rules.data.get("board", {}).get("design_settings", {}).get("rule_severities") or {}
        if severities.get("unconnected_items") == "ignore":
            self.incomplete.append("the project sets the severity of unconnected_items to ignore, so KiCad would not list an item that "
                                   "is not connected: set it to warning or error first")
        self.unmeasured: list[str] = []
        self.parts = placement_anchor.read_parts(root, unmeasured=self.unmeasured)
        hulls: list[str] = []
        self.uses = Counter(uid for n in root.children if not n.is_atom and n.name == "footprint" for uid in set(changed_copper._ids(n)))
        self.shared = drc_compare._uuids(root)[1]
        self.courtyards = {id(p): _courtyards(p, hulls) for p in self.parts} if courtyards else {}
        if hulls:
            more = f" and {len(hulls) - 20} more" if len(hulls) > 20 else ""
            self.notes.append(f"{len(hulls)} footprint(s) count with a convex hull because a courtyard of theirs is missing on their own side, does not close "
                              f"on a {courtyard_area._GRID_MM} mm grid, encloses no area, or has outlines that cross or come closer than {courtyard_area._COINCIDE_MM} mm: {', '.join(hulls[:20])}{more}")
        self.hole_floor = self._limit("min_hole_clearance", "hole_clearance", custom=False)
        self.hole_to_hole = self._limit("min_hole_to_hole", "hole_to_hole")
        self.edge = self._limit("min_copper_edge_clearance", "edge_clearance")
        self.courtyard_gap = self._custom("courtyard_clearance")
        self.reach = max(self.reach, self.hole_floor)
        outline = edge_loops.classify(root)
        self.no_outline = ""
        self.area = self.border = None
        if outline.outer is None or outline.problems:
            self.no_outline = "the board outline (Edge.Cuts) is not one closed outline: " + "; ".join(outline.problems)
            if need_outline:
                raise _Incomplete(self.no_outline)
        else:
            self.area = shapely.Polygon(outline.outer.points, [s.points for s in outline.slots])
            shapely.prepare(self.area)
            self.border = shapely.boundary(self.area)
        self.keepouts = self._keepouts(areas_against)
        if self.incomplete:
            raise _Incomplete("; ".join(self.incomplete))

    def _custom(self, kind: str) -> float:
        """The largest minimum any custom rule sets for ``kind``, whatever its condition: it can only keep more distance."""
        return max((c.min_mm for r in self.rules.rules for c in r.constraints if c.kind == kind and c.min_mm is not None), default=0.0)

    def _limit(self, key: str, kind: str, *, custom: bool = True) -> float:
        value = board_rules._constraint_before(self.rules.data, key)[0]
        return max(_KICAD_DEFAULTS[key] if value is None else value, self._custom(kind) if custom else 0.0)

    def _keepouts(self, against: str | None) -> list[tuple[set[str], Any]]:
        nodes = [z for z in self.root.children if not z.is_atom and z.name == "zone"]
        nodes += [z for fp in self.root.children if not fp.is_atom and fp.name == "footprint"
                  for z in fp.children if not z.is_atom and z.name == "zone"]
        out = []
        for node, geo in zip(nodes, raw_geometry.read_zones(self.root), strict=True):
            keep = node.find("keepout")
            if keep is None:
                continue
            if not any(c.values and str(c.values[0]) == "not_allowed" for c in keep.children
                       if not c.is_atom and (c.name == against if against else c.name != "copperpour")):
                continue
            on = set(raw_geometry.zone_copper_layers(geo.layers, self.layers))
            ring = courtyard_area.ring(geo.outline)
            area = courtyard_area.polygon(ring)  # its holes are not opened: that can only refuse more
            if area is None:
                area, crossed = _wound_area(ring)
                if crossed:
                    self.notes.append(f"the outline of rule area {raw_geometry.direct_uuid(node) or '?'} crosses itself: every part it goes round counts, in either direction, which can be more than KiCad forbids")
            out.append((on, area))
        return out

    # ---- test points

    def testpoint(self, part: placement_anchor.Part, grouped: dict[str, str]) -> tuple[_TestPoint | None, str]:
        """The test point ``part`` as this tool can move it, or why it cannot."""
        uid = raw_geometry.direct_uuid(part.node)
        if not uid:
            return None, "the footprint has no uuid"
        if (uses := max(self.uses[u] for u in changed_copper._ids(part.node))) > 1:
            return None, f"{uses} footprints share its uuid, so its pad cannot be told from theirs"
        if self.shared.intersection(changed_copper._ids(part.node)):
            return None, "it shares its uuid with another item of the board, so the DRC of the confirm could not tell the two apart"
        if part.locked:
            return None, "locked: unlock it with lock_footprints first"
        if uid in grouped:
            return None, f"member of group {grouped[uid]!r}: this tool does not take a footprint out of its group"
        mine = self.members.get(id(part.node), [])
        pads = [i for i in mine if i.kind == "pad" and i.shapes]
        if len(pads) != 1 or len(mine) != 1:
            return None, f"it has {len(pads)} copper pads and {len(mine) - len(pads)} other holes or zones; only a test point with exactly one pad is moved"
        if self.shared.intersection(changed_copper._ids(pads[0].node)):
            return None, "its pad shares its uuid with another item of the board, so the DRC of the confirm could not tell the two apart"
        if any(not c.is_atom and c.name == "zone" for c in part.node.children):
            return None, "it carries its own zone or rule area, which this tool does not move along"
        if not pads[0].net:
            return None, "its pad has no net"
        [pad] = [p for p in part.pads if p.carries_copper]
        if pad.chamfered or pad.remove_unused_layers or any(c.shape not in ("circle", "oval", "rect", "roundrect") for c in pad.copper):
            return None, "its pad is not a plain circle, oval, rectangle or rounded rectangle on all its layers, so its contact with copper cannot be measured"
        if raw_geometry.unsure_rings(pads[0].node, self.layers):
            return None, "its pad is backdrilled, counterbored or countersunk, so its contact with copper is not measured"
        return _TestPoint(part, pads[0], raw_geometry.place(pad.at_mm, pad.angle_deg, pad.offset_mm)), ""

    def touching(self, tp: _TestPoint) -> set[str]:
        """Kinds of the same-net items whose copper meets the pad where it is now; stored fill that connects no pads is none."""
        kinds = set()
        for other in self.items.values():
            if other is tp.item or other.net != tp.item.net or (other.kind == "zone" and not self.joins(tp, other)):
                continue
            gone = raw_geometry.unsure_rings(other.node, self.layers) if other.kind in ("pad", "via") and other.node is not None else set()
            for layer, core, r in other.shapes:
                if layer not in gone and any(la == layer and c.distance(core) <= r + ra for la, c, ra in tp.item.shapes):
                    kinds.add(other.kind)
                    break
        return kinds

    # ---- free or not

    def copper_blocked(self, item: Any, offsets: Any, own: set[str], *, same_net: bool = True) -> tuple[Any, Any]:
        """``(blocked, room)`` of ``item`` shifted by each offset: whether its copper or hole comes too close to other
        copper, a hole, the board edge or a rule area, and the distance to the nearest of them. Tracks and fill of its own net
        and every zone fill are no obstacle; vias and pads of its own net are, unless ``same_net`` is False."""
        import numpy as np
        import shapely
        from shapely import STRtree

        blocked, room = np.zeros(len(offsets), dtype=bool), np.full(len(offsets), np.inf)

        def need(other: Any, hole: bool) -> float:
            found = self.rules.candidates(item, other, hole)
            if found is None:
                raise _Incomplete("; ".join(self.incomplete))
            value = max(v for v, _source in found[0])
            return max(value, self.hole_floor) if hole and not (item.local_clearance or other.local_clearance) else value

        def against(geoms: Any, r: float, others: list[tuple[Any, float, float]]) -> None:
            nonlocal room
            if not others:
                return
            cores = np.array([o[0] for o in others], dtype=object)
            limit = np.array([o[1] + o[2] for o in others]) + r
            tree = STRtree(cores)
            gi, oi = tree.query(geoms, predicate="dwithin", distance=float(limit.max()) + _EPS)
            blocked[gi[shapely.distance(geoms[gi], cores[oi]) < limit[oi] - _EPS]] = True
            (gi, _oi), dist = tree.query_nearest(geoms, return_distance=True, all_matches=False)
            room[gi] = np.minimum(room[gi], dist)

        others = [i for u, i in self.items.items() if u not in own and i.kind != "zone"
                  and not (i.net == item.net and i.net and (not same_net or i.kind in ("track", "arc")))]
        arc = changed_copper._ARC_TOL
        for layer, core, r in item.shapes:
            geoms = _shifted(core, offsets)
            against(geoms, r, [(c, rb, need(i, False) + (arc if i.arc else 0.0)) for i in others for la, c, rb in i.shapes if la == layer])
            against(geoms, r, [(c, rb, need(i, True)) for i in others for on, c, rb in i.holes if on is None or layer in on])
            if self.area is not None:
                edge = shapely.distance(geoms, self.border)
                blocked |= ~shapely.covers(self.area, geoms) | (edge < r + self.edge - _EPS)
                room = np.minimum(room, edge)
            for on, poly in self.keepouts:
                if layer in on:
                    blocked |= shapely.distance(geoms, poly) < r + _EPS
        for on, core, r in item.holes:
            geoms = _shifted(core, offsets)
            against(geoms, r, [(c, rb, need(i, True)) for i in others for la, c, rb in i.shapes if on is None or la in on])
            against(geoms, r, [(c, rb, self.hole_to_hole) for u, i in self.items.items() if u not in own for _on, c, rb in i.holes])
        return blocked, room

    def courtyard_blocked(self, tp: _TestPoint, offsets: Any) -> tuple[Any, Any]:
        """``(blocked, room)`` of the test point's courtyard against every other one on the same side and the rule areas, and of
        the drilled pad holes of each against the courtyards of the other on both sides."""
        import numpy as np
        import shapely

        blocked, room = np.zeros(len(offsets), dtype=bool), np.full(len(offsets), np.inf)
        layers = {la for item in tp.items for la, _c, _r in item.shapes}
        foreign = [c for p in self.parts if p is not tp.part for c in self.courtyards[id(p)].values()]
        for _on, core, r in [h for item in tp.items for h in item.holes] if foreign else []:
            blocked[shapely.STRtree(foreign).query(_shifted(core, offsets), predicate="dwithin", distance=r + _SAG_MM)[0]] = True
        holes = [shapely.buffer(core, r, quad_segs=64) for i in self.items.values() if i.kind == "pad" and not any(i is own for own in tp.items) for _on, core, r in i.holes]
        for side, mine in self.courtyards[id(tp.part)].items():
            geoms = _shifted(mine, offsets)
            if holes:
                blocked[shapely.STRtree(holes).query(geoms, predicate="dwithin", distance=_SAG_MM)[0]] = True
            others = [c for c in (self.courtyards[id(p)].get(side) for p in self.parts if p is not tp.part) if c is not None]
            if others:
                tree = shapely.STRtree(others)
                blocked[tree.query(geoms, predicate="dwithin", distance=self.courtyard_gap + _SAG_MM)[0]] = True
                (near, _other), gap = tree.query_nearest(shapely.points(offsets + tp.centre), return_distance=True, all_matches=False)
                room[near] = np.minimum(room[near], gap)
            for on, poly in self.keepouts:
                if on & layers:
                    blocked |= shapely.intersects(geoms, poly)
        return blocked, room

    def fits(self, tp: _TestPoint, own: set[str]) -> bool:
        import numpy as np

        here = np.zeros((1, 2))
        return not self.copper_blocked(tp.item, here, own)[0][0] and not self.courtyard_blocked(tp, here)[0][0]

    def via_fits(self, tp: _TestPoint, via: str, track: str) -> bool:
        """Whether the via and the track of ``via_plan`` stand free by the rules they were planned with."""
        import numpy as np

        here, own = np.zeros((1, 2)), {tp.item.uuid, via, track}
        return not self.copper_blocked(self.items[via], here, own)[0][0] and not self.copper_blocked(self.items[track], here, own, same_net=False)[0][0]

    # ---- the two distances

    def places(self) -> testpoint_places.Places | None:
        """The distances round the places of the test points to move, read once and only when a place is free; None and ``no_places`` when that failed."""
        if self._places is None and not self.no_places:
            try:
                self._places = self.read_places()
            except Exception as exc:  # noqa: BLE001 - the distances guide the choice; without them it goes by the room alone and the row says so
                self.no_places = f"the distances could not be read: {exc}"
        return self._places

    def pick(self, tp: _TestPoint, offsets: Any, free: Any, room: Any) -> tuple[int, float] | None:
        """``(index, score)`` of the best free offset: its rank by the distances first, then the most room."""
        import numpy as np

        at = np.flatnonzero(free)
        if not len(at):
            return None
        rank = self._ask(lambda places: places.rank(tp.uuid, offsets[at]))
        rank = np.zeros(len(at)) if rank is None else rank
        score = rank * 1e6 + np.minimum(room[at], 1e5)
        i = int(score.argmax())
        return int(at[i]), float(score[i])

    def _ask(self, question: Callable[[testpoint_places.Places], Any]) -> Any:
        """The answer of ``places``; None without them, and from an error on for good: the distances guide the choice, they do not stop it."""
        places = self.places()
        try:
            return question(places) if places else None
        except Exception as exc:  # noqa: BLE001 - the search goes on by the room alone, and every row says that it is not known
            self._places, self.no_places = None, f"the distances could not be measured: {exc}"
            return None

    def distances(self, tp: _TestPoint) -> dict:
        """What was seen round the test point where it is now."""
        import numpy as np

        return self._ask(lambda places: places.row(tp.uuid, np.zeros(2))) or {"seen": "not_known"}

    # ---- candidate spots

    def joins(self, tp: _TestPoint, zone: Any) -> bool:
        """Whether KiCad lets the fill of ``zone`` meet the test point's pad: the pad's own setting wins, then the footprint's, then the zone's."""
        own = _own_connection(tp)
        return own != "0" if own else not _connects_no_pads(zone.node)

    def fills(self, net: str, layers: set[str], tp: _TestPoint | None = None) -> list[tuple[str, Any]]:
        """The stored fill of ``net`` that joins the pad of ``tp``, or without ``tp`` that of the zones that connect pads."""
        return [(la, poly) for i in self.items.values() if i.kind == "zone" and i.net == net and (self.joins(tp, i) if tp else not _connects_no_pads(i.node))
                for la, poly, _r in i.shapes if la in layers]

    def spots(self, tp: _TestPoint) -> Any:
        """Offsets that put the pad's centre on a track of its net, or the whole pad into its net's fill."""
        import numpy as np
        import shapely

        layers = {la for la, _c, _r in tp.item.shapes}
        found = []
        for item in self.items.values():
            if item.net == tp.item.net and item.kind in ("track", "arc"):
                for layer, core, _r in item.shapes:
                    if layer in layers:
                        length = core.length
                        along = np.unique(np.append(np.arange(0.0, length, _STEP_MM), [length / 2, length]))
                        found.append(shapely.get_coordinates(shapely.line_interpolate_point(core, along) if length else core))
        out = [np.concatenate(found) - tp.centre] if found else []
        for layer, poly in self.fills(tp.item.net, layers, tp):
            offsets = _grid(poly) - tp.centre
            for la, core, r in tp.item.shapes:
                if la == layer and len(offsets):
                    offsets = offsets[_covered(poly, core, r, offsets)]
            out.append(offsets)
        return _on_nm_grid(tp, np.concatenate(out)) if out else np.zeros((0, 2))

    def best(self, tp: _TestPoint, offsets: Any) -> tuple[int | None, Any, dict[str, int]]:
        """The free offset with the best rank by the distances and then the most room, the free mask and how many spots each check blocked."""
        import numpy as np

        copper, room_a = self.copper_blocked(tp.item, offsets, {tp.item.uuid})
        yard, room_b = self.courtyard_blocked(tp, offsets)
        free = ~copper & ~yard
        counts = {"spots": len(offsets), "blocked_by_clearance": int(copper.sum()), "blocked_by_courtyard": int(yard.sum())}
        found = self.pick(tp, offsets, free, np.minimum(room_a, room_b))
        return found[0] if found else None, free, counts

    # ---- via beside the pad

    def via_plan(self, tp: _TestPoint) -> tuple[dict | None, str]:
        """A spot over the net's fill on another layer with a via beside the pad: the plan, or why there is none."""
        import numpy as np
        import shapely

        net = tp.item.net
        mine = {la for la, _c, _r in tp.item.shapes}
        fills = self.fills(net, set(self.layers) - mine)
        if not fills:
            return None, "and the net has no stored fill that connects pads on another layer to reach with a via"
        sizes = [board_rules._net_value(self.rules.data, net, k)[0] for k in ("via_diameter", "via_drill", "track_width")]
        if any(v is None or v <= 0 for v in sizes) or sizes[1] >= sizes[0]:
            return None, "and its net class gives no usable via diameter, drill and track width for a via"
        size, drill, width = sizes
        layer, core, r = tp.item.shapes[0]
        origin = shapely.Point(tp.centre)
        reach = float(shapely.distance(shapely.points(shapely.get_coordinates(core)), origin).max()) + r  # pad centre to its farthest copper
        via = changed_copper._Item("new via", "via", net)
        via.shapes = [(la, origin, size / 2) for la in self.layers]
        via.holes = [(list(self.layers), origin, drill / 2)]
        gap = max(v for v, _s in self.rules.candidates(via, tp.item, False)[0])
        step = math.ceil((reach + gap + size / 2) * 100) / 100 + 0.01  # a hair more than needed, so rounding never eats the gap
        choice: tuple[float, dict] | None = None
        for fill_layer, poly in fills:
            offsets = _on_nm_grid(tp, _grid(poly) - tp.centre)
            if not len(offsets):
                continue
            copper, room_a = self.copper_blocked(tp.item, offsets, {tp.item.uuid})
            yard, room_b = self.courtyard_blocked(tp, offsets)
            free = ~copper & ~yard
            offsets, room = offsets[free], np.minimum(room_a, room_b)[free]
            for k in range(8):
                if not len(offsets):
                    break
                away = np.round(np.array([math.cos(k * math.pi / 4), math.sin(k * math.pi / 4)]) * step, 3)
                at = offsets + away
                stub = changed_copper._Item("new track", "track", net)
                stub.shapes = [(layer, shapely.LineString([tp.centre, np.array(tp.centre) + away]), width / 2)]
                ok = _covered(poly, origin, size / 2, at)
                ok &= ~self.copper_blocked(via, at, {tp.item.uuid})[0]
                ok &= ~self.copper_blocked(stub, offsets, {tp.item.uuid}, same_net=False)[0]
                if found := self.pick(tp, offsets, ok, room):
                    i, score = found
                    if choice is None or score > choice[0]:
                        centre = [round(float(v), 6) for v in offsets[i] + tp.centre]
                        end = [round(float(v), 6) for v in at[i] + tp.centre]
                        choice = (score, {
                            "offset": offsets[i],
                            "via": {"x": end[0], "y": end[1], "size": size, "drill": drill, "layers": [self.layers[0], self.layers[-1]],
                                    "net": net, "connects_to_layer": fill_layer},
                            "track": {"start": centre, "end": end, "width": width, "layer": layer, "net": net}})
        return (choice[1], "") if choice else (None, "and no spot over its fill on another layer has room for the pad with a via beside it")

    def place(self, tp: _TestPoint, offset: Any, extra: dict | None = None) -> None:
        """Make the move current, so the next test point sees it."""
        import shapely

        dx, dy = float(offset[0]), float(offset[1])
        if self._places is not None:
            self._ask(lambda places: places.move(tp.uuid, offset, extra))
        tp.item.shapes = [(la, _shifted(c, offset.reshape(1, 2))[0], r) for la, c, r in tp.item.shapes]
        tp.item.holes = [(on, _shifted(c, offset.reshape(1, 2))[0], r) for on, c, r in tp.item.holes]
        self.courtyards[id(tp.part)] = {side: _shifted(c, offset.reshape(1, 2))[0] for side, c in self.courtyards[id(tp.part)].items()}
        tp.centre = (tp.centre[0] + dx, tp.centre[1] + dy)
        if extra:
            v, t = extra["via"], extra["track"]
            via = changed_copper._Item(f"via of {tp.uuid}", "via", v["net"])
            at = shapely.Point(v["x"], v["y"])
            via.shapes = [(la, at, v["size"] / 2) for la in self.layers]
            via.holes = [(list(self.layers), at, v["drill"] / 2)]
            track = changed_copper._Item(f"track of {tp.uuid}", "track", t["net"])
            track.shapes = [(t["layer"], shapely.LineString([t["start"], t["end"]]), t["width"] / 2)]
            self.items |= {via.uuid: via, track.uuid: track}


def _connects_no_pads(zone: Any) -> bool:
    """Whether a zone keeps its fill off the pads (``connect_pads no``)."""
    node = zone.find("connect_pads")
    return node is not None and any(str(v) == "no" for v in node.values)


def _zone_connect(node: Any) -> str:
    """The own ``zone_connect`` of a pad or footprint, "" without one ("0" keeps fill off)."""
    return next((str(c.values[0]) for c in node.children if not c.is_atom and c.name == "zone_connect" and c.values), "")


def _own_connection(tp: _TestPoint) -> str:
    """The zone connection the pad or else its footprint sets, "" when both leave it to the zone."""
    [pad] = [c for c in tp.part.node.children if not c.is_atom and c.name == "pad"]
    return _zone_connect(pad) or _zone_connect(tp.part.node)


def _wound_area(points: list[tuple[float, float]]) -> tuple[Any, bool]:
    """The area an outline that touches or crosses itself goes round (winding number not 0), and whether it goes round parts of it in
    opposite directions. A ring drawn as one outline with a slit is the ring alone; an outline that goes round nothing is its line."""
    import shapely
    from shapely.ops import polygonize, unary_union

    outline = shapely.LineString([*points, *points[:1]])

    def winding(at: Any) -> int:
        turns = 0
        for (x0, y0), (x1, y1) in zip(points, points[1:] + points[:1], strict=True):
            if (y0 <= at.y) != (y1 <= at.y):
                left = (x1 - x0) * (at.y - y0) - (at.x - x0) * (y1 - y0)
                turns += (1 if left > 0 else 0) if y1 > y0 else (-1 if left < 0 else 0)
        return turns
    faces = [(f, winding(f.representative_point())) for f in polygonize(unary_union(outline))]
    area = shapely.union_all([f for f, n in faces if n])
    return outline if area.is_empty else area, len({n > 0 for _f, n in faces if n}) > 1


def _courtyards(part: placement_anchor.Part, hulls: list[str]) -> dict[str, Any]:
    """Side -> courtyard area (page mm) from the raw items on F.CrtYd and B.CrtYd. As in KiCad an outline strictly inside another is a
    hole in it. Where the part's own side has no courtyard, or an outline does not close, crosses itself or crosses or coincides with
    another, the convex hull of what is there stands in, and the part is named once in ``hulls``."""
    import shapely

    out: dict[str, Any] = {}
    hull = False
    for side, layer in (("front", "F.CrtYd"), ("back", "B.CrtYd")):
        area, broken, rings = courtyard_area.side_area(part.node, part.at, part.angle, layer)
        if broken:
            out[side] = shapely.convex_hull(shapely.GeometryCollection([*broken, *rings]))
            hull = True
        elif area is not None:
            out[side] = area
    if part.side not in out and part.pads:
        out[part.side] = shapely.convex_hull(shapely.MultiPoint(placement_anchor._pad_points(part.pads, part.side, placement_anchor._owner(part.node))))
        hull = True
    if hull:
        hulls.append(part.reference or raw_geometry.direct_uuid(part.node) or "?")
    return out


def _covered(poly: Any, core: Any, r: float, offsets: Any) -> Any:
    """Whether ``poly`` covers the whole shape (core plus radius) at each offset."""
    import shapely

    shapely.prepare(poly)
    geoms = _shifted(core, offsets)
    return shapely.covers(poly, geoms) & (shapely.distance(geoms, shapely.boundary(poly)) >= r)


def _grid(poly: Any) -> Any:
    import numpy as np
    import shapely

    x0, y0, x1, y1 = poly.bounds
    step = max(_STEP_MM, math.sqrt((x1 - x0) * (y1 - y0) / _MAX_FILL_SPOTS))
    points = np.stack(np.meshgrid(np.arange(x0 + step / 2, x1, step), np.arange(y0 + step / 2, y1, step)), axis=-1).reshape(-1, 2)
    return points[shapely.contains_xy(poly, points)] if len(points) else points


def _on_nm_grid(tp: _TestPoint, offsets: Any) -> Any:
    """Offsets for which the footprint's stored position is a whole number of nanometres, as it is written."""
    import numpy as np

    return np.round(offsets + tp.part.at, 6) - tp.part.at


# --------------------------------------------------------------------------- propose


def _select(board: _Board, testpoints: list[str] | None, nets: list[str] | None) -> tuple[list[_TestPoint], list[dict], list[str]]:
    """The test points to work on, the refused ones with reasons, and requested nets without a test point."""
    grouped = {raw_geometry.direct_uuid(f): g["name"] or g["uuid"] for g in board_groups.resolve(board.root) for f in g["footprint_nodes"]}
    known = [p for p in board.parts if is_test_point(p.node)]
    refused: list[dict] = []
    named = placement_anchor.namesakes(board.root)
    if testpoints is not None:
        chosen = []
        for ref in dict.fromkeys(testpoints):
            hits = [p for p in board.parts if p.reference == ref]
            if not hits:
                refused.append({"reference": ref, "reason": "no footprint with a pad or courtyard has this reference"})
            elif which := [w for w in named.values() if w["reference"] == ref]:
                refused.append({"reference": ref, "code": "ambiguous_reference", "reason": f"{len(which)} footprints share this reference", "which": which})
            elif not any(hits[0] is p for p in known):
                refused.append({"reference": ref, "reason": "not a test point (reference TP<digit> or a library id naming TestPoint)"})
            else:
                chosen.append(hits[0])
    else:
        chosen = known
    found: list[_TestPoint] = []
    seen: set[str] = set()
    for part in chosen:
        on = {i.net for i in board.members.get(id(part.node), [])}
        if nets is not None and not on & set(nets):
            continue
        seen |= on
        tp, reason = board.testpoint(part, grouped)
        if tp is None:
            refused.append(_named(part, named) | {"reason": reason})
        else:
            found.append(tp)
    return found, refused, [n for n in dict.fromkeys(nets or []) if n not in seen]


def _named(part: placement_anchor.Part, namesakes: dict[int, dict]) -> dict:
    """The test point in a row of the answer; ``which`` tells it apart when other footprints share its reference (issue 612)."""
    return {"reference": part.reference, **({"which": [namesakes[id(part.node)]]} if id(part.node) in namesakes else {})}


def _search(board: _Board, todo: list[_TestPoint]) -> tuple[list[dict], list[dict], list[dict]]:
    """``(moves, kept, without_room)``. A test point without room is tried again after the others left their old spots."""
    moves: list[dict] = []
    kept: list[dict] = []
    waiting: list[_TestPoint] = []
    placed: list[_TestPoint] = []
    failed: dict[str, dict] = {}
    named = placement_anchor.namesakes(board.root)
    for tp in todo:
        kinds = board.touching(tp)
        if kinds and board.fits(tp, {tp.item.uuid}):
            kept.append(_named(tp.part, named) | {"net": tp.item.net, "on": sorted(kinds)})
        elif kinds & {"track", "arc", "via"}:
            failed[tp.uuid] = _named(tp.part, named) | {"net": tp.item.net, "reason": "a track or via of its net already ends on it, but it does not fit where it "
                               "is (clearance, a via or pad of its own net, or a courtyard); moving it would leave that copper open: change that copper first"}
        else:
            waiting.append(tp)
    moving = [tp.uuid for tp in waiting]
    board.read_places = lambda: testpoint_places.read(board.pcb, moving)  # here and not in the class, so that the scan of the write sites sees it
    progress = True
    while waiting and progress:
        progress = False
        for tp in list(waiting):
            row = _named(tp.part, named) | {"net": tp.item.net}
            offsets = board.spots(tp)
            best, _free, counts = board.best(tp, offsets) if len(offsets) else (None, None, {"spots": 0})
            extra = None
            why = "no track of its net, and no stored fill that connects pads and holds the whole pad, is on its layer(s)" if not len(offsets) else "every spot on its net's copper is blocked"
            if not len(offsets) and _own_connection(tp) == "0":
                why = "no track of its net is on its layer(s), and its own zone connection setting (none) keeps zone fill off its pad"
            if best is None:
                extra, more = board.via_plan(tp)
                if extra is None:
                    failed[tp.uuid] = row | {"reason": f"{why}, {more}", **counts}
                    continue
            offset = extra["offset"] if extra else offsets[best]
            old = tp.part.at
            on = {la for la, _c, _r in tp.item.shapes}
            layer = min(on) if len(on) == 1 else "B.Cu" if tp.part.side == "back" else "F.Cu"
            to = [round(float(old[0] + offset[0]), 6), round(float(old[1] + offset[1]), 6)]
            board.place(tp, offset, extra)
            moves.append(row | {"uuid": tp.uuid, "layer": layer, "from": list(old), "to": to,
                                **({"via": extra["via"], "track": extra["track"]} if extra else {})})
            failed.pop(tp.uuid, None)
            waiting.remove(tp)
            placed.append(tp)
            progress = True
    for move, tp in zip(moves, placed, strict=True):  # now that every test point is where it stays
        move["distances"] = board.distances(tp)
    return moves, kept, list(failed.values())


def _names(value: Any, what: str) -> str | None:
    if value is not None and (not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value)):
        return f"{what} must be a non-empty list of names, or omitted"
    return None


@drc_compare.names_checks_off(links=True)
@checkpoint.reads_before_issue
def propose_testpoint_placement(
    pcb_path: str | Path,
    testpoints: list[str] | None = None,
    nets: list[str] | None = None,
    output_dir: str | Path | None = None,
    locked: bool = False,
) -> dict:
    """Dry run: a spot on its net's copper for every test point asked for (both None: every one). Writes nothing."""
    if not isinstance(locked, bool):
        return _error(f"locked must be true or false, got {locked!r}")
    src = Path(pcb_path)
    problem = _names(testpoints, "testpoints") or _names(nets, "nets")
    if testpoints is not None and nets is not None:
        problem = "give testpoints or nets, not both"
    if problem:
        return _error(problem)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if refused := rule_files.refusal(src, "placing test points"):
        return refused
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, _OUT_SUFFIX)
    problem = checkpoint.output_dir_problem(src, out_dir, what="the test point placement")
    if problem:
        return _error(problem)
    try:
        board = _Board(src, write_layer.load(src))
        todo, refused, empty = _select(board, testpoints, nets)
        moves, kept, without = _search(board, todo)
    except (_Incomplete, changed_copper.ProjectNotApplied) as exc:
        return {"status": "incomplete", "revision_token": None, "reason": f"no proposal: {exc}"}
    except Exception as exc:  # noqa: BLE001 - geometry not read is no proposal
        return _error(f"could not read the board: {exc}")
    not_measured = board.notes + [f"footprint {n} has neither courtyard nor pad: not an obstacle here" for n in board.unmeasured]
    base = {"summary": {"moved": len(moves), "with_via": sum(1 for m in moves if "via" in m), "already_on_net_copper": len(kept),
                        "without_room": len(without), "refused": len(refused),
                        "something_near": sum(1 for m in moves if m["distances"]["seen"] == "near"),
                        "distances_not_known": sum(1 for m in moves if m["distances"]["seen"] == "not_known")},
            "distances": testpoint_places.LIMITS | output_detail.listing("not_known", ([board.no_places] if board.no_places else board.places().unknown) if moves else [], False),
            "moves": moves, "already_on_net_copper": kept, "without_room": without, "refused": refused,
            "nets_without_testpoint": empty, "not_measured": not_measured}
    if not moves:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "no test point can be moved: see without_room, refused and already_on_net_copper", **base}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "moves": moves, "without_room": without, "refused": refused, "locked": locked})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "revision_token": None, "reason": str(exc)}
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
            "note": "creates a new board revision; the original is untouched. Call confirm_testpoint_placement to apply.", **base}


# --------------------------------------------------------------------------- confirm


def _footprints(root: Any) -> dict[str, Any]:
    return {raw_geometry.direct_uuid(n): n for n in root.children if not n.is_atom and n.name == "footprint"}


def _without(node: Any, names: set[str], deep: set[str] = frozenset()) -> SExp:
    """A copy of ``node`` without its direct children in ``names`` and, at any depth, those in ``deep``."""
    out = SExp(name=node.name)
    for child in node.children:
        if child.is_atom:
            out.children.append(child)
        elif child.name not in names and child.name not in deep:
            out.children.append(_without(child, set(), deep) if deep else child)
    return out


def _rest(root: Any, moved: set[str], added: set[str]) -> Counter:
    """Every top-level node as text, less what the confirm may change: zone fill, the position of a moved footprint (and the
    cached outline of its texts, which KiCad stores in page coordinates) and the added copper."""
    out: Counter = Counter()
    for node in root.children:
        if node.is_atom:
            out[str(node.value)] += 1
            continue
        uid = raw_geometry.direct_uuid(node)
        if uid in added:
            continue
        if node.name == "zone":
            node = _without(node, {"filled_polygon", "fill_segments"})
        elif node.name == "footprint" and uid in moved:
            angle = raw_geometry.at_of(node, "a test point")[2]
            out[f"at angle {angle}: " + write_layer.serialise(_without(node, {"at"}, {"render_cache"}), compact=True)] += 1
            continue
        out[write_layer.serialise(node, compact=True)] += 1
    return out


def _own_findings_moved_along(report: dict, root: Any, moved: set[str]) -> dict:
    """``report`` with the positions of a finding about one moved test point alone given relative to it, so that an error it had before
    the move (a drill below the board minimum) is the same finding after it."""
    owner: dict[str, tuple[str, float, float]] = {}
    for uid, node in _footprints(root).items():
        if uid in moved:
            x, y, _angle = raw_geometry.at_of(node, "a test point")
            stack = [node]
            while stack:
                child = stack.pop()
                owner[raw_geometry.direct_uuid(child)] = (uid, x, y)
                stack += [c for c in child.children if not c.is_atom]
    owner.pop("", None)

    def local(finding: Any) -> Any:
        try:
            mine = [owner[i["uuid"]] for i in finding["items"]]
            if not mine or len({m[0] for m in mine}) != 1:
                return finding
            return finding | {"items": [i | {"pos": {"x": i["pos"]["x"] - m[1], "y": i["pos"]["y"] - m[2]}} for i, m in zip(finding["items"], mine, strict=True)]}
        except (KeyError, TypeError):
            return finding  # not about a moved test point alone, or unreadable: the comparison judges it as it is
    found = report.get("violations")
    return report | {"violations": [local(v) for v in found]} if isinstance(found, list) else report


def _measure(pcb: Path, root: Any, drc: Any, moved: set[str]) -> dict:
    report = (drc or kicad_cli.run_drc)(pcb)
    errors = drc_compare.judged_run(_own_findings_moved_along(report, root, moved), pcb, root)
    unconnected = pairs_per_net(report, net_of_uuids(root, raw_geometry.net_table(root)), pcb.name)
    return {"areas": _fill_areas(root), "errors": errors, "unconnected": unconnected,
            "groups": net_groups.groups_of(root, {n: len(p) for n, p in unconnected.items()}),
            "open_uuids": {str(i.get("uuid")) for e in report["unconnected_items"] for i in e["items"]}}


def _track_node(t: dict, net: SExp, uid: str) -> SExp:
    num, text = write_layer.number, write_layer.string
    return SExp.list("segment", SExp.list("start", *map(num, t["start"])), SExp.list("end", *map(num, t["end"])),
                     SExp.list("width", num(t["width"])), SExp.list("layer", text(t["layer"])), net, SExp.list("uuid", text(uid)))


def _read_track(node: Any, table: dict[int, str]) -> dict:
    return {"start": list(node_xy(node, "start")), "end": list(node_xy(node, "end")), "width": node_num(node, "width"),
            "layer": node_layer(node), "net": raw_geometry.net_name(node, table)}


def _isolated(board: _Board, moves: list[dict]) -> Counter:
    """Per net, how many of the test points to move touch no copper of their net (each is an island of its own)."""
    parts = {raw_geometry.direct_uuid(p.node): p for p in board.parts}
    out: Counter = Counter()
    for m in moves:
        tp, reason = board.testpoint(parts[m["uuid"]], {}) if m["uuid"] in parts else (None, "it is gone")
        if tp is None:
            raise checkpoint.Failed("error", f"test point {m['reference']} cannot be moved in the refilled copy: {reason}", note=_KEPT)
        if not board.touching(tp):
            out[m["net"]] += 1
    return out


def _named_by(new: list[dict], root: Any, moves: list[dict]) -> dict[str, dict]:
    """The moved test points to leave out because of ``new`` findings: uuid -> the row's ``reason`` and ``findings``. Of several that one
    finding names, the last one goes. A uuid that two items share tells no test point, and its finding counts for none."""
    nodes, owner = _footprints(root), {}
    for i, m in enumerate(moves):
        ids = [raw_geometry.direct_uuid(n) for n in nodes[m["uuid"]].iter_all() if not n.is_atom]
        owner |= {drc_compare._as_one(u): i for u in (*ids, m.get("via_uuid"), m.get("track_uuid")) if u}
    out: dict[str, dict] = {}
    names = [(sorted({owner[u] for i in f["items"] if (u := drc_compare._as_one(str(i.get("uuid")))) in owner}), f) for f in new if not f.get("shared_uuid")]
    for named, finding in sorted((n for n in names if n[0]), key=lambda n: len(n[0])):  # those that leave no choice first
        uid = next((moves[i]["uuid"] for i in named if moves[i]["uuid"] in out), moves[named[-1]]["uuid"])
        row = out.setdefault(uid, {"reason": "left out by the confirm, it stays where it was: at its new place KiCad's DRC has a new error that names it (see findings)", "findings": []})
        row["findings"].append({"type": finding["type"], "description": finding["description"], "items": [i.get("description") for i in finding["items"]]})
    return out


def _write(src: Path, entry: dict, tmp: Path, drc: Any) -> dict:
    pcb = checkpoint.copy_project(src, tmp, outputs=(f"{src.parent.name}{_OUT_SUFFIX}",), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    refill = kicad_cli.refill_and_save
    refill(pcb)  # the baseline: KiCad's own refill of the unchanged copy
    root = write_layer.load(pcb)
    moves = [dict(m) for m in entry["moves"]]
    before = _measure(pcb, root, drc, {m["uuid"] for m in moves})
    before["isolated"] = _isolated(_Board(pcb, root), moves)
    table = raw_geometry.net_table(root)
    numbers = {name: num for num, name in table.items()}  # KiCad 9 and older: (net N); KiCad 10: (net "name")
    nodes = _footprints(root)
    before["rest"] = _rest(root, {m["uuid"] for m in moves}, set())
    for m in moves:
        placement_anchor._set_at(nodes[m["uuid"]], *m["to"])
        if "via" in m:
            def net(name: str = m["net"]) -> SExp:
                return SExp.list("net", write_layer.number(numbers[name]) if table else write_layer.string(name))
            m["via_uuid"], m["track_uuid"] = str(uuid.uuid4()), str(uuid.uuid4())
            root.append(_via_node(m["via"], net(), m["via_uuid"]))
            root.append(_track_node(m["track"], net(), m["track_uuid"]))
            if entry.get("locked"):
                m["locked"] = True
                for node in root.children[-2:]:
                    track_lock.set_lock(node, True)
    write_layer.save(root, pcb)
    refill(pcb)
    return {"pcb": pcb, "before": before, "moves": moves, "drc": drc, "entry": entry}


def _checked(name: str, what: str, run: Callable[[], Any]) -> Any:
    try:
        return run()
    except (checkpoint.NotVerified, checkpoint.Failed):
        raise
    except Exception as exc:  # noqa: BLE001 - a check that cannot run proves nothing
        raise checkpoint.NotVerified(f"{what} could not run on the written copy: {exc}", [checkpoint.mismatch(name, what, "a result", str(exc))]) from exc


def _read_back(name: str, root: Any, moves: list[dict], before: dict) -> list[dict]:
    """Every difference between the reloaded board and the plan."""
    mm = checkpoint.mismatch
    table = raw_geometry.net_table(root)
    nodes = _footprints(root)
    copper = {raw_geometry.direct_uuid(n): n for n in root.children if not n.is_atom and n.name in ("via", "segment")}
    wrong, added = [], set()
    for m in moves:
        got = list(raw_geometry.at_of(nodes[m["uuid"]], m["reference"])[:2]) if m["uuid"] in nodes else None
        if got != m["to"]:
            wrong.append(mm(name, f"{m['reference']} (at)", m["to"], got))
        if "via" in m:
            for key, read, uid in (("via", _read_via, m["via_uuid"]), ("track", _read_track, m["track_uuid"])):
                want = {k: v for k, v in m[key].items() if k != "connects_to_layer"}
                got = read(copper[uid], table) if uid in copper else None
                if got != want:
                    wrong.append(mm(name, f"{key} of {m['reference']}", want, got))
                elif placement_anchor.is_locked(copper[uid]) != m.get("locked", False):
                    wrong.append(mm(name, f"{key} of {m['reference']}", "locked" if m.get("locked") else "unlocked", "the other"))
                added.add(uid)
    rest = _rest(root, {m["uuid"] for m in moves}, added)
    wrong += [mm(name, "another node", "unchanged", text[:200]) for text in (rest - before["rest"]) + (before["rest"] - rest)]
    return wrong


def _distances(pcb: Path, moves: list[dict]) -> dict:
    """The two distances of the placed test points, measured on the written board by ``check_testpoint_distances``. Nothing is refused for them."""
    limits = testpoint_places.LIMITS
    uuids = {m["uuid"] for m in moves}

    def select(board: Any) -> tuple:
        known = [(fp, []) for fp in board.footprints if raw_geometry.direct_uuid(fp) in uuids]
        return known, known, []
    try:
        return limits | _by_testpoint(moves, *testpoint_distance._examine(pcb, limits["probe_mm"], limits["solder_mm"], False, select))
    except Exception as exc:  # noqa: BLE001 - the placement is proven; only the distances are not known
        return {**limits, "kept_count": 0, "not_kept": [], "unknown": [{"reference": m["reference"], "uuid": m["uuid"], "not_measured": [f"the distances could not be read: {exc}"]} for m in moves]}


def _by_testpoint(moves: list[dict], board: Any, _known: Any, _chosen: Any, _refused: Any, why: str, rows: list[dict], notes: list[tuple[str, dict]]) -> dict:
    out: dict[str, Any] = {"kept_count": 0, "not_kept": [], "unknown": []}
    gaps = [why] if why else [f"{testpoint_distance._what(u['item'])} is not measured: {u['reason']}" for u in board.unread][:output_detail.LIMIT]
    for m in moves:
        mine, flows = [r for r in rows if r["uuid"] == m["uuid"]], [n for uid, n in notes if uid == m["uuid"]]
        row = {k: m[k] for k in ("reference", "which", "uuid") if k in m} | {
            "under_probe_mm": [u for r in mine for u in r.get("under_probe_mm", [])], "under_solder_mm": flows}
        if flows or any(r["result"] == "finding" for r in mine):
            out["not_kept"].append(row)
        elif gaps or not mine or any(r["result"] != "clear" for r in mine):
            out["unknown"].append(row | {"not_measured": list(dict.fromkeys([*(g for r in mine for g in r.get("not_measured", [])), *gaps]))})
        else:
            out["kept_count"] += 1
    return out


def _verify(tmp: Path, state: dict) -> dict:
    pcb: Path = state["pcb"]
    name, moves, before = pcb.name, state["moves"], state["before"]
    mm = checkpoint.mismatch
    root = _checked(name, "the reload", lambda: write_layer.load(pcb))
    wrong = _checked(name, "the read-back", lambda: _read_back(name, root, moves, before))
    if wrong:
        raise checkpoint.NotVerified(f"CRITICAL: {len(wrong)} item(s) do not read back as planned", wrong)

    def refit() -> tuple[list[str], dict[str, str]]:
        board = _Board(pcb, root)
        parts = {raw_geometry.direct_uuid(p.node): p for p in board.parts}
        tight, pads = [], {}
        for m in moves:
            tp, reason = board.testpoint(parts[m["uuid"]], {})
            if tp is None:
                raise _Incomplete(reason)
            pads[m["uuid"]] = tp.item.uuid
            if not board.fits(tp, {tp.item.uuid}) or ("via" in m and not board.via_fits(tp, m["via_uuid"], m["track_uuid"])):
                tight.append(m)
        return tight, pads
    tight, pads = _checked(name, "the fit check", refit)
    if tight:
        why = "left out by the confirm, it stays where it was: its new place is no longer free, because another test point was left out and stays"
        raise checkpoint.NotVerified(f"CRITICAL: {len(tight)} moved test point(s) do not fit where they stand; refused",
                                     [mm(name, m["reference"], "clearance and courtyard free", "blocked") for m in tight],
                                     leave_out={m["uuid"]: {"reason": why} for m in tight} if state["entry"].get("left_out") else {})
    after = _checked(name, "kicad-cli DRC", lambda: _measure(pcb, root, state["drc"], {m["uuid"] for m in moves}))
    new = drc_compare.new_findings(before["errors"], after["errors"], name)
    if new:
        leave_out = _checked(name, "the search for the test points they name", lambda: _named_by(new, root, moves))
        who = ("They name every test point that was left to move" if leave_out else
               "None of them names a moved test point" if not any(v.get("shared_uuid") for v in new) else
               "With a shared uuid it cannot be told whom a finding is about, so nobody is left out for such a finding")
        raise checkpoint.NotVerified(f"CRITICAL: {drc_compare.new_finding_reason(new)}; refused. {who}",
                                     drc_compare.new_finding_mismatches(new, name), leave_out=leave_out)
    counts = {n: (len(before["unconnected"].get(n, [])) - before["isolated"][n], len(after["unconnected"].get(n, [])))
              for n in {*before["unconnected"], *after["unconnected"], *before["isolated"]}}
    rose = {n: c for n, c in sorted(counts.items()) if c[1] > c[0]}
    if rose:
        raise checkpoint.NotVerified(f"CRITICAL: {len(rose)} net(s) have more unconnected items than the move allows; refused",
                                     [mm(name, f"unconnected on {n} (moved: {', '.join(m['reference'] for m in moves if m['net'] == n) or 'none'})",
                                         f"at most {c[0]}", c[1]) for n, c in rose.items()])
    still = [m["reference"] for m in moves if after["open_uuids"] & {pads[m["uuid"]], m.get("via_uuid"), m.get("track_uuid")}]
    if still:
        raise checkpoint.NotVerified(f"CRITICAL: an unconnected item names {len(still)} moved test point(s), so their connection is not proven; refused. "
                                     "Finish the routing of these nets first or leave these test points out",
                                     [mm(name, ref, "in no unconnected item", "named") for ref in still])
    net_groups.refuse_opened(before["groups"], after["groups"], name)
    changed = {k: round(after["areas"].get(k, 0.0) - before["areas"].get(k, 0.0), 4) for k in sorted({*before["areas"], *after["areas"]})}
    placed = [{k: v for k, v in m.items() if k != "distances"} for m in moves]  # those were the proposal's
    return {"placed": placed, "distances": _distances(pcb, moves), "without_room": state["entry"]["without_room"] + state["entry"].get("left_out", []), "refused": state["entry"]["refused"],
            "fill_area_change_mm2": {k: v for k, v in changed.items() if v},
            "unconnected_after": {n: c[1] for n, c in sorted(counts.items()) if c[1]}}


@drc_compare.names_checks_off(links=True)
def confirm_testpoint_placement(pcb_path: str | Path, revision_token: str, width_paths: dict | None = None, *, drc: Any = None) -> dict:
    """Apply a proposal onto a new revision, refill, reload and verify before it is moved into place. ``width_paths``:
    ``copper_width_compare.revision_widths``."""
    src = Path(pcb_path)
    if problem := copper_width_compare.width_paths_problem(width_paths):
        return _error(problem, note=copper_width_compare.NOT_USED)
    if refused := rule_files.refusal(src, "placing test points"):
        return refused
    left_out: list[dict] = []
    while True:  # each round leaves out at least one test point
        entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)  # every round, because each copies the source again
        before = {"left_out_before": left_out} if left_out else {}
        if refused:
            return refused | before
        out_dir = Path(entry["out_dir"])
        problem = checkpoint.output_dir_problem(src, out_dir, what="the test point placement")
        if problem:
            return _error(problem, **before)
        gone = {row["uuid"] for row in left_out}
        batch = entry | {"moves": [m for m in entry["moves"] if m["uuid"] not in gone], "left_out": left_out}
        built = checkpoint.build_revision(out_dir, source_pcb=src, write=lambda tmp, batch=batch: _write(src, batch, tmp, drc), verify=_verify,
                                          success="placed", before_verified="the placement failed before a revision was verified", note=_KEPT)
        leave_out = built.pop("leave_out", None)
        if not leave_out or len(leave_out) == len(batch["moves"]):
            break
        left_out = left_out + [{k: m[k] for k in ("reference", "which", "net", "uuid") if k in m} | leave_out[m["uuid"]]
                               for m in batch["moves"] if m["uuid"] in leave_out]
    if built["status"] != "placed":
        built |= before
    if built["status"] == "placed":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
        built |= copper_width_compare.revision_widths(src, revision_token, out_dir / src.name, width_paths, kicad_cli.refill_and_save,
                                                      max_bytes=_MAX_COPY_BYTES)
    return built
