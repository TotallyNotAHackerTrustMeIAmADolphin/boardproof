"""The two distances of ``testpoint_distance`` for the places a test point could move to (GitHub issue 579).

``propose_testpoint_placement`` asks for thousands of places, so nothing here plots per place: KiCad plots a scratch copy once,
in which every test point that is to move is parked beside the board. There its own mask opening is apart from all others, and
what is plotted on the board is there without it. The outlines, openings and exposed copper are those of ``testpoint_distance``; per
place only the distances to them are asked, for all places of one test point at once.

A place is judged on the board as it is stored. The fill of another net counts where the mask is open already; under the test
point itself it does not, because the refill moves it back. The via that comes with a test point counts as exposed for the others
(whether the mask covers it is not known before the plot). So the answer guides the choice and is no measurement of the result: not seen
are, for example, a track that the opening of another moved test point lays bare, a drawing in the test point itself, and what the refill
does. No row says that a distance is kept; the confirm measures that on the written board.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from boardproof import output_detail, placement_anchor, raw_geometry, write_layer
from boardproof import testpoint_distance as td

LIMITS = {"probe_mm": td.DEFAULT_PROBE_MM, "solder_mm": td.DEFAULT_SOLDER_MM}
_CELL_MM = 1.0  # the places of a test point are gathered in squares of this size to say which part of the board matters
_PARK_MM = 100.0  # from the last item of the board to the first parked test point
_ROW = 20  # parked test points side by side


def shifted(core: Any, offsets: Any) -> Any:
    """``core`` moved by each of ``offsets``."""
    import numpy as np
    import shapely

    count = int(shapely.get_num_coordinates(core))
    copies = np.full(len(offsets), core, dtype=object)
    return shapely.transform(copies, lambda c: c + np.repeat(offsets, count, axis=0))


class _Pad:
    """One pad side of a test point that moves: its copper and mask openings where it was parked, and ``at``, its way from there
    to where it is now."""

    def __init__(self, copper: td._Copper, openings: list[Any], at: Any) -> None:
        self.copper, self.openings, self.at = copper, openings, at

    def moved(self, core: Any, offsets: Any) -> Any:
        return shifted(core, offsets + self.at)

    def here(self, offset: Any = 0.0) -> td._Copper:
        import numpy as np

        way = np.zeros((1, 2)) + offset
        hold, sure = ((self.moved(s[0], way)[0], s[1]) if s else None for s in (self.copper.hold, self.copper.sure))
        c = self.copper
        return td._Copper(c.kind, c.label, c.net, c.layer, hold, sure, c.owner)


def _last_x(root: Any) -> float:
    """At least the x of every point the file states."""
    found = [0.0]
    for node in root.iter_all():
        if not node.is_atom and node.name in ("at", "xy", "start", "end", "center", "mid") and node.children and node.children[0].is_atom:
            found.append(raw_geometry.num(node.values[0], node.name))
    return max(found)


class Places:
    """The board without the test points ``moving`` (footprint uuids) and where each of them is now. Offsets count from there. ``read`` makes one."""

    def __init__(self, board: td._Board, openings: Any, plotted: Any, why: str, away: dict[int, tuple[str, Any]], moving: list[str]) -> None:
        import shapely

        self.board = board
        self.unknown = [why] if why else []
        self.unknown += [f"{td._what(u['item'])} is not measured: {u['reason']}" for u in self.board.unread]
        self.bare = td._Bare(self.board, openings, plotted) if openings is not None else None
        self.pads: dict[str, list[_Pad]] = {uid: [] for uid in moving}
        self.still: dict[str, list[td._Copper]] = {side: [] for side in td.SIDES}
        self.by_opening: dict[str, dict[int, list[td._Copper]]] = {side: {} for side in td.SIDES}
        for pad in self.board.pads:
            over = openings[pad.layer].over(pad.area()) if openings is not None else {}
            if pad.owner in away:
                uid, back = away[pad.owner]
                self.pads[uid].append(_Pad(pad, [openings[pad.layer].parts[i] for i in over], back))
                if openings is not None and not td._solid(shapely.difference(pad.area(sure=True), plotted[pad.layer][0])).is_empty:
                    self.unknown.append(f"KiCad's plot does not show the copper of {td._what(pad.label)} where it was put for it")
                continue
            self.still[pad.layer].append(pad)
            for i in over:
                self.by_opening[pad.layer].setdefault(i, []).append(pad)
        self.added: dict[str, list[td._Copper]] = {side: [] for side in td.SIDES}  # the vias and tracks of the proposal
        self._bare_round: dict[tuple[str, str], tuple[Any, list[td._Copper], Any]] = {}

    # ---- what lies round the places

    def _exposed(self, pad: _Pad, offsets: Any) -> tuple[list[td._Copper], Any]:
        """The exposed copper of other nets round every place, and the plotted copper whose net is not known."""
        import numpy as np
        import shapely

        x0, y0, x1, y1 = shapely.union_all([pad.copper.area(), *pad.openings]).bounds
        cells = np.unique(np.floor((offsets + pad.at) / _CELL_MM), axis=0) * _CELL_MM
        slack = LIMITS["probe_mm"] + 10 * td._SLIVER_MM
        window = shapely.union_all(shapely.box(cells[:, 0] + x0 - slack, cells[:, 1] + y0 - slack, cells[:, 0] + _CELL_MM + x1 + slack, cells[:, 1] + _CELL_MM + y1 + slack))
        key = (pad.copper.net, pad.copper.layer)
        seen = self._bare_round.get(key)
        if seen is None or not shapely.covers(seen[0], window):
            window = window if seen is None else shapely.union(seen[0], window)
            seen = self._bare_round[key] = (window, *self.bare.exposed(*key, window))
        return seen[1], seen[2]

    @staticmethod
    def _pairs(core: Any, r: float, places: Any, items: list[td._Copper], limit: float) -> Any:
        """``(place, item, distance)`` for each item closer than ``limit`` to ``core`` (radius ``r``), moved to each of ``places``."""
        import numpy as np
        import shapely

        if not items or not len(places):
            return np.zeros(0, int), np.zeros(0, int), np.zeros(0)
        cores, radii = np.array([i.hold[0] for i in items], dtype=object), np.array([i.hold[1] for i in items])
        geoms = shifted(core, places)
        gi, oi = shapely.STRtree(cores).query(geoms, predicate="dwithin", distance=limit + r + float(radii.max()))
        gap = np.maximum(shapely.distance(geoms[gi], cores[oi]) - r - radii[oi], 0.0)
        near = gap < limit - td._EPS
        return gi[near], oi[near], gap[near]

    def _probe(self, uid: str, offsets: Any) -> Iterator[tuple[_Pad, list[td._Copper], Any, Any]]:
        """Per pad side the items of other nets a probe could reach, as ``(pad, items, place, item)``."""
        import numpy as np
        import shapely

        limit = LIMITS["probe_mm"]
        for pad in self.pads[uid]:
            layer, net = pad.copper.layer, pad.copper.net
            (core, r), places = pad.copper.hold, offsets + pad.at
            pads = self.still[layer] + [p.here() for u, on in self.pads.items() if u != uid for p in on if p.copper.layer == layer]
            items = [p for p in pads if not td._same_net(p.net, net)] + [v for v in self.added[layer] if v.kind == "via" and not td._same_net(v.net, net)]
            if self.bare is not None:
                bare, rest = self._exposed(pad, offsets)
                items += bare
                # what the opening of the test point itself lays bare; the refill keeps other fill away from it
                covered = [o for o in self.board.others + self.added[layer] if o.layer == layer and o.kind != "zone" and not td._same_net(o.net, net)]
                if not rest.is_empty:
                    covered.append(td._Copper("copper", {"kind": "copper", "note": "copper that is no pad, track, via or stored fill: a graphic or a text"}, "", layer, (rest, 0.0), None))
                    touched = self._pairs(core, r, places, covered[-1:], 2 * td._SLIVER_MM)
                    yield pad, covered[-1:], touched[0], touched[1]
                for opening in pad.openings:
                    gi, oi, _gap = self._pairs(opening, 0.0, places, covered, 2 * td._EPS)
                    if len(gi):
                        cores, radii = np.array([c.hold[0] for c in covered], dtype=object), np.array([c.hold[1] for c in covered])
                        near = shapely.distance(shifted(core, places[gi]), cores[oi]) - r - radii[oi] < limit - td._EPS
                        yield pad, covered, gi[near], oi[near]
            gi, oi, _gap = self._pairs(core, r, places, items, limit)
            yield pad, items, gi, oi

    def _solder(self, uid: str, offsets: Any) -> Iterator[tuple[_Pad, list[td._Copper], Any, Any, Any]]:
        """Per pad side the same-net pads of other footprints solder could reach, as ``(pad, pads, place, pad, mask between)``."""
        limit = LIMITS["solder_mm"]
        for pad in self.pads[uid] if self.bare is not None else []:
            layer, net = pad.copper.layer, pad.copper.net
            side = self.bare.openings[layer]
            pads, areas = [], []
            for i, on in self.by_opening[layer].items():
                mine = [p for p in on if td._same_net(p.net, net)]
                pads += mine
                areas += [side.parts[i]] * len(mine)
            for other, on in self.pads.items():
                for p in on if other != uid else []:
                    if p.copper.layer == layer and td._same_net(p.copper.net, net):
                        areas += [shifted(o, p.at.reshape(1, 2))[0] for o in p.openings]
                        pads += [p.here()] * len(p.openings)
            shapes = [td._Copper("opening", {}, net, layer, (a, 0.0), None) for a in areas]
            for opening in pad.openings:
                yield pad, pads, *self._pairs(opening, 0.0, offsets + pad.at, shapes, limit)

    # ---- answers

    def rank(self, uid: str, offsets: Any) -> Any:
        """Per place 2 when nothing is seen within the probe distance, plus 1 when nothing is within the solder distance: copper of unknown net or shape counts as near."""
        import numpy as np

        probe, solder = np.ones(len(offsets), dtype=bool), np.ones(len(offsets), dtype=bool)
        for _pad, _items, place, _item in self._probe(uid, offsets):
            probe[place] = False
        for _pad, _pads, place, _item, _web in self._solder(uid, offsets):
            solder[place] = False
        return 2 * probe + solder

    def row(self, uid: str, offset: Any) -> dict:
        """What was seen round the place ``offset``: ``seen`` is "near" (something closer than a limit), "not_known" or "nothing"."""
        at = offset.reshape(1, 2)
        near, sure = {}, False
        for pad, items, _place, item in self._probe(uid, at):
            for i in item:
                [(low, high)] = td._gaps(pad.here(offset), [items[i]])
                sure = sure or high < LIMITS["probe_mm"] - td._EPS
                named = td._named(items[i], low, high)
                near[str(items[i].label)] = min(named, near.get(str(items[i].label), named), key=lambda n: n["distance_mm"])
        flows = {}
        for pad, pads, _place, item, web in self._solder(uid, at):
            for i, between in zip(item, web, strict=True):
                [(low, high)] = td._gaps(pad.here(offset), [pads[i]])
                named = td._named(pads[i], low, high) | {"mask_between_mm": round(float(between), 4)}
                flows[str(pads[i].label), pad.copper.layer] = min(named, flows.get((str(pads[i].label), pad.copper.layer), named), key=lambda n: n["mask_between_mm"])
        out: dict[str, Any] = {"seen": "near" if sure or flows else "not_known" if near or self.unknown or not self.pads[uid] else "nothing"}
        if near:
            out |= output_detail.listing("under_probe_mm", sorted(near.values(), key=lambda n: n["distance_mm"]), False)
        if flows:
            out |= output_detail.listing("under_solder_mm", sorted(flows.values(), key=lambda n: n["mask_between_mm"]), False)
        if not self.pads[uid]:
            out["not_known"] = ["the test point has no copper pad on F.Cu or B.Cu"]
        return out

    def move(self, uid: str, offset: Any, extra: dict | None) -> None:
        """Make the move current, so the next test point sees it."""
        import shapely

        for pad in self.pads[uid]:
            pad.at = pad.at + offset
        if extra:
            v, t = extra["via"], extra["track"]
            shape = (shapely.Point(v["x"], v["y"]), v["size"] / 2)
            for side in td.SIDES:
                self.added[side].append(td._Copper("via", {"kind": "via", "at": [v["x"], v["y"]], "note": "added by this proposal"}, v["net"], side, shape, None))
            shape = (shapely.LineString([t["start"], t["end"]]), t["width"] / 2)
            self.added.setdefault(t["layer"], []).append(td._Copper("track", {"kind": "track", "note": "added by this proposal"}, t["net"], t["layer"], shape, shape))


def read(src: Path, moving: list[str]) -> Places:
    """``Places`` of the board file ``src`` for the test points ``moving`` (footprint uuids). Works on scratch copies only."""
    import numpy as np

    root = write_layer.load(src)
    nodes = {raw_geometry.direct_uuid(n): n for n in td._kids(root, "footprint")}
    spots = [raw_geometry.at_of(nodes[uid], "a test point")[:2] for uid in moving]
    first = max(_last_x(root), 0.0) + _PARK_MM
    size = max([max(p.box[2] - p.box[0], p.box[3] - p.box[1]) for p in placement_anchor.read_parts(root, unmeasured=[]) if any(p.node is nodes[u] for u in moving)], default=0.0)
    away = {}
    for i, (uid, (x, y)) in enumerate(zip(moving, spots, strict=True)):
        to = (first + (i % _ROW) * (size + 10.0), (i // _ROW) * (size + 10.0))
        placement_anchor._set_at(nodes[uid], *to)
        away[id(nodes[uid])] = uid, np.array([x - to[0], y - to[1]])
    with tempfile.TemporaryDirectory(prefix="boardproof_places_") as scratch:
        parked = Path(scratch) / src.name
        write_layer.save(root, parked)
        for file in (src.with_suffix(".kicad_pro"), src.with_suffix(".kicad_dru")):
            if file.is_file():
                shutil.copyfile(file, parked.with_suffix(file.suffix))
        board = td._Board(root)
        td._refuse_variables(board, parked)
        openings, plotted, why = td._plots(parked, root)
    return Places(board, openings, plotted, why, away, moving)
