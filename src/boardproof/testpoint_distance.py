"""How far each test point is from copper a slipping probe or flowing solder can reach (GitHub issue 641).

Read-only. A 1.5 mm test point of net GND lay 0.03 mm from another part's GND pin and beside pins of other nets, and the
acceptance gate passed it, rightly by its rules: KiCad does not check the clearance between pads of one net, and the
clearance rules know nothing of a probe. Two questions per test point pad, on each outer side it has copper on:

* **Probe.** The distance between copper outlines to the nearest pad of another net, and to the nearest other copper of
  another net that no mask covers (via, track, zone fill). Below ``probe_mm`` it is a finding.
* **Solder.** The strip of solder mask between its opening and the opening of a same-net pad of another footprint. Below
  ``solder_mm``, or with no mask between them, it is a note, never a finding.

Pad copper comes from ``raw_geometry.pad_drawing`` (never a ``kicad_tools`` convenience property). A pad has two outlines:
``hold`` covers all it may be, ``sure`` lies inside it. A distance below the limit between sure outlines is a finding; one
between hold outlines only makes the test point ``unknown``.

What is exposed comes from the mask and copper plots kicad-cli makes of the board (``gerber_openings``), so margins, tenting,
padstacks, graphics and text count as KiCad plots them. The tokens of tracks, vias and stored fills only say whose copper
it is. Graphics and texts are plotted once more on their own, because one can lie inside other copper. They, and plotted copper
that no pad, track, via or stored fill explains, have no known net here: where it is exposed within the limit, or touches the test point, the result is ``unknown``. So are the test points of a
side with an item that cannot be read at all. ``clear`` needs all of it read.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from boardproof import changed_copper, courtyard_area, gerber_openings, kicad_cli, output_detail, placement_anchor, raw_geometry, write_layer
from boardproof.alignment_offsets import basis_as_test_point

DEFAULT_PROBE_MM = 0.5
DEFAULT_SOLDER_MM = 0.2
MAX_LIMIT_MM = 10.0
SIDES = {"F.Cu": "F.Mask", "B.Cu": "B.Mask"}
_EPS = 1e-6
_SAME_VARIABLES = {"FILENAME", "LAYER", "TITLE", "REVISION", "ISSUE_DATE", "COMPANY", *(f"COMMENT{i}" for i in range(1, 10))}
_SLIVER_MM = 0.005  # KiCad draws round outlines to 5 um: an area narrower than twice this is the difference of two drawings

NOT_CHECKED = [
    "Only the distances are measured, not whether a probe, a fixture pin or a clip has room: part bodies are not looked at.",
    "Zone fill is the stored fill: refill the zones first. A copper zone without one on the side counts with its whole outline.",
    "Fills of zones inside a footprint are left out: KiCad shows them but plots no copper for them.",
    f"Exposed copper narrower than {2 * _SLIVER_MM:g} mm is not seen.",
    "Pads of another net count whether or not the mask covers them (exposed says which); other copper only where it is exposed.",
    "Not a verdict on the board and not verify_board.",
]


def _error(reason: str, **extra: Any) -> dict:
    return {"status": "error", "reason": reason, **extra}


class _Copper:
    """One item of copper on one outer side: ``hold`` and ``sure`` as (core, radius), ``sure`` None when nothing is."""

    def __init__(self, kind: str, label: dict, net: str, layer: str, hold: tuple[Any, float], sure: tuple[Any, float] | None, owner: int = 0) -> None:
        self.kind, self.label, self.net, self.layer, self.hold, self.sure, self.owner = kind, label, net, layer, hold, sure, owner

    def area(self, sure: bool = False) -> Any:
        import shapely

        shape = self.sure if sure else self.hold
        if shape is None:
            return shapely.Polygon()
        return shapely.buffer(shape[0], shape[1], quad_segs=64) if shape[1] else shape[0]


def _same_net(a: str, b: str) -> bool:
    """Two items without a net are not on one net."""
    return bool(a) and a == b


def _solid(area: Any) -> Any:
    """``area`` without parts narrower than twice ``_SLIVER_MM``."""
    import shapely

    kept = shapely.buffer(area, -_SLIVER_MM)
    return shapely.Polygon() if kept.is_empty else shapely.intersection(area, shapely.buffer(kept, 2 * _SLIVER_MM, join_style="mitre"))


def _one_shape(pieces: list[raw_geometry.Piece], hold: bool) -> tuple[Any, float] | None:
    if not pieces:
        return None
    return (changed_copper.piece_core(pieces[0]), pieces[0].radius) if len(pieces) == 1 else (changed_copper.pieces_area(pieces, hold=hold), 0.0)


def _kids(node: Any, *names: str) -> list[Any]:
    """The direct children of these names: ``find`` can also give one from deeper down."""
    return [c for c in node.children if not c.is_atom and c.name in names]


class _Board:
    """The copper of both outer sides, from raw tokens. ``unread`` holds what could not be measured: ``item``, ``reason``,
    ``net`` (None when that is not known either) and ``layers`` it may lie on."""

    def __init__(self, root: Any, footprint_zones: bool = False) -> None:
        self.root, self.footprint_zones = root, footprint_zones
        self.table = raw_geometry.net_table(root)
        self.copper = raw_geometry.board_copper_layers(root)
        if self.copper is None:
            raise raw_geometry.RawGeometryError("the board has no (layers ...) table")
        self.stack = raw_geometry.copper_stack(root)
        self.pads: list[_Copper] = []
        self.others: list[_Copper] = []
        self.unread: list[dict] = []
        self.footprints = [c for c in root.children if not c.is_atom and c.name == "footprint"]
        for fp in self.footprints:
            self._pads_of(fp)
        for node in root.children:
            if not node.is_atom and node.name in ("segment", "arc", "via"):
                self._try(node, node.name, self._track_or_via)
        self._zones()

    def _miss(self, item: dict, reason: Any, net: str | None, layers: Any = tuple(SIDES), owner: int = 0) -> None:
        self.unread.append({"item": item, "reason": str(reason), "net": net, "layers": list(layers), "owner": owner})

    def _try(self, node: Any, kind: str, read: Any) -> None:
        label = {"kind": "track" if kind == "segment" else kind, "uuid": raw_geometry.direct_uuid(node)}
        net = None
        try:
            net = raw_geometry.net_name(node, self.table)
            read(node, label, net)
        except (ValueError, TypeError, IndexError, AttributeError) as exc:  # AttributeError: a token that is not there
            self._miss(label, exc, net)

    def _pads_of(self, fp: Any) -> None:
        ref, owner = raw_geometry.reference_of(fp), id(fp)
        for node in [c for c in fp.children if not c.is_atom and c.name == "pad"]:
            number = next((str(c.value) for c in node.children if c.is_atom), "")
            label, net = {"kind": "pad", "part": ref, "pad": number}, None
            try:
                net = raw_geometry.net_name(node, self.table)
                x, y, angle = raw_geometry.at_of(fp, f"footprint {ref}")
                pad = raw_geometry.read_pad(node, (x, y), angle, f"footprint {ref}", self.copper).whole()  # as KiCad plots it
                if not pad.carries_copper:
                    continue
                for layer in SIDES:
                    if not pad.may_be_on(layer):
                        continue
                    try:
                        entries, known = (pad.copper_on(layer),), True
                    except raw_geometry.UnmeasuredCopper:
                        raise
                    except raw_geometry.RawGeometryError:  # the file does not say which of them is there, or whether any is
                        entries, known = pad.copper, False
                    drawings = [raw_geometry.pad_drawing(pad, e, ref) for e in entries]
                    hold = _one_shape(list(dict.fromkeys(p for d in drawings for p in d.hold)), True)
                    sure = _one_shape(list(drawings[0].sure), False) if known else None
                    self.pads.append(_Copper("pad", label, net, layer, hold, hold if known and drawings[0].exact and len(drawings[0].hold) == 1 else sure, owner))
            except (ValueError, TypeError, IndexError) as exc:
                self._miss(label, exc, net, owner=owner)

    def _track_or_via(self, node: Any, label: dict, net: str) -> None:
        from shapely.geometry import LineString, Point

        names = [str(v) for found in _kids(node, "layer", "layers") for v in found.values]
        if node.name == "via":
            at, size = changed_copper._xy(node, "at"), raw_geometry.num(_kids(node, "size")[0].values[0], "via size")
            span = names or [self.stack[0], self.stack[-1]]
            if not {span[0], span[-1]} <= set(self.stack):
                raise raw_geometry.RawGeometryError(f"it names layers {span} that the board lacks")
            own = {str(entry.values[0]): _kids(entry, "size") for stack in _kids(node, "padstack") for entry in _kids(stack, "layer")}
            for layer in SIDES:
                if layer in (span[0], span[-1]):  # whether KiCad flashes it there is asked of the plot
                    across = raw_geometry.num(own[layer][0].values[0], "via size") if own.get(layer) else size
                    shape = (Point(at), across / 2)
                    self.others.append(_Copper("via", label | {"at": list(at)}, net, layer, shape, shape))
            return
        on = [n for n in names if n in self.stack]
        if not on:
            raise raw_geometry.RawGeometryError(f"it names no copper layer of the board: {names}")
        points = [changed_copper._xy(node, "start"), changed_copper._xy(node, "end")]
        if node.name == "arc":
            points = changed_copper._arc_points(points[0], changed_copper._xy(node, "mid"), points[1])
        shape = (Point(points[0]) if len(set(points)) == 1 else LineString(points), changed_copper._num(node, "width") / 2)
        self.others += [_Copper(label["kind"], label, net, layer, shape, shape) for layer in on if layer in SIDES]

    def _zones(self) -> None:
        import shapely

        # not those in a footprint unless asked: KiCad plots none, and one that it did would be copper nothing explains
        nodes = _kids(self.root, "zone")
        if self.footprint_zones:
            nodes += [zone for fp in self.footprints for zone in _kids(fp, "zone")]
        for node, geometry in zip(nodes, raw_geometry.read_zones(self.root), strict=False):  # the board's own come first
            if _kids(node, "keepout"):
                continue
            stated = {str(v) for found in _kids(node, "layer", "layers") for v in found.values}
            plotted = {str(v) for fill in _kids(node, "filled_polygon") for found in _kids(fill, "layer") for v in found.values}
            for copper, mask in SIDES.items():
                if stated & {mask, "*.Mask", "F&B.Mask"} and mask not in plotted:
                    label = {"kind": "zone", "uuid": raw_geometry.direct_uuid(node)}
                    self._miss(label, f"a zone on {mask} without a stored fill, so its mask opening is not known: refill the zones", None, [copper])

            def read(node: Any, label: dict, net: str, geometry: Any = geometry) -> None:
                wider = raw_geometry.fill_read_wider_mm(self.root, node)
                filled = set()
                for fill in [c for c in node.children if not c.is_atom and c.name == "filled_polygon"]:
                    layer = str(fill.find("layer").values[0])
                    filled.add(layer)
                    ring = [(raw_geometry.num(p.values[0], "fill x"), raw_geometry.num(p.values[1], "fill y")) for p in fill.find("pts").children if not p.is_atom]
                    if layer in SIDES and len(ring) >= 3:
                        shape = (shapely.buffer(shapely.Polygon(ring), wider), 0.0)
                        self.others.append(_Copper("zone", label, net, layer, shape, shape))
                for layer in raw_geometry.zone_copper_layers(geometry.layers, self.stack):
                    if layer in SIDES and layer not in filled:
                        ring = courtyard_area.ring(geometry.outline)
                        area = courtyard_area.polygon(ring)
                        outline = shapely.convex_hull(shapely.MultiPoint(ring)) if area is None else area
                        self.others.append(_Copper("zone", label | {"note": "no stored fill on this side: refill the zones"}, net, layer, (outline, 0.0), None))

            self._try(node, "zone", read)


class _Openings:
    """The mask openings of one side as separate areas."""

    def __init__(self, area: Any) -> None:
        import shapely

        self.parts = [p for p in shapely.get_parts(area) if p.geom_type == "Polygon" and not p.is_empty]
        self.tree = shapely.STRtree(self.parts)

    def over(self, area: Any) -> dict[int, Any]:
        """The parts of ``area`` that are open, by the number of the opening."""
        import shapely

        found = {int(i): _solid(shapely.intersection(area, self.parts[i])) for i in self.tree.query(area, predicate="intersects")}
        return {i: part for i, part in found.items() if not part.is_empty}


def _drawings_only(root: Any, target: Path) -> None:
    """``target``: the board without its pads, tracks, vias and zones, so that what copper is left are graphics and texts."""
    from kicad_tools.sexp import SExp

    def rest(node: Any, *without: str) -> list[Any]:
        return [c for c in node.children if c.is_atom or c.name not in without]

    kept = [SExp(name="footprint", children=rest(c, "pad", "zone", "group", "net_tie_pad_groups")) if not c.is_atom and c.name == "footprint" else c
            for c in rest(root, "segment", "arc", "via", "zone", "group", "generated")]
    write_layer.save(SExp(name=root.name, children=kept), target)


def _strings(node: Any) -> list[str]:
    """Every value in ``node``, at any depth, as text."""
    return [str(c.value) if c.is_atom else text for c in node.children for text in ([""] if c.is_atom else _strings(c))]


def _fixed(texts: list[str], allowed: set[str] = frozenset()) -> bool:
    """Whether KiCad draws ``texts`` as they stand but for the whole variables ``allowed``: nothing else in them can start or
    end a variable, an expression or an escape such as ``{dollar}``. An overbar ``~{...}`` round plain text is no variable."""
    def taken(found: re.Match) -> str:
        return "?" if found[1] is None or found[1] in allowed else found[0]

    return not any(re.search(r"[$@{}]", re.sub(r"\$\{([A-Za-z0-9_]+)\}|~\{[^$@{}]*\}", taken, text)) for text in texts)


def _refuse_variables(board: _Board, src: Path) -> None:
    """Record as unread each copper text that is not proven to be drawn the same in ``_drawings_only``: KiCad resolves the net
    and the pin of a pad through the pad, which is not there. Proven (kicad-cli 10.0.9) are ``_SAME_VARIABLES``, the project's own
    variables and, in a footprint, REFERENCE and VALUE, as long as everything a variable can stand for is ``_fixed`` text."""
    try:
        own = json.loads(src.with_suffix(".kicad_pro").read_text(encoding="utf-8")).get("text_variables") or {}
        fixed = {name for name, value in own.items() if _fixed([str(value)])}
    except (OSError, ValueError, AttributeError):  # then none of them is proven
        own, fixed = {}, set()
    shared = _fixed([text for node in _kids(board.root, "title_block", "property") for text in _strings(node)])
    for owner in [board.root, *board.footprints]:
        inside = owner is not board.root
        fields = [f for f in _kids(owner, "property", "fp_text") if f.name == "property" or (f.values and str(f.values[0]) in ("reference", "value"))]
        known = shared and _fixed([text for field in fields for text in _strings(field)])
        allowed = ((_SAME_VARIABLES | ({"REFERENCE", "VALUE"} if inside else set())) - set(own)) | fixed if known else set()
        for node in owner.children:
            if node.is_atom or node.name in ("footprint", "pad", "zone", "segment", "arc", "via", "setup", "title_block", "layers", "group", "generated"):
                continue  # a group and a tuning pattern only list items, which stand in the board themselves
            texts = [text for c in node.children if c.is_atom or c.name != "net" for text in ([str(c.value)] if c.is_atom else _strings(c))]  # a net name is not drawn
            on = [layer for layer in SIDES if {layer, "*.Cu", "F&B.Cu"} & set(texts)]
            if on and not _fixed(texts, allowed):
                board._miss({"kind": node.name, "uuid": raw_geometry.direct_uuid(node)}, "a text on copper with a variable whose drawn form is not proven", None, on)


def _plots(src: Path, root: Any) -> tuple[dict[str, _Openings] | None, dict[str, tuple[Any, Any]], str]:
    """Per copper side the openings, and the plotted copper as (all of it, graphics and texts alone); None and why where they are not known."""
    import shapely

    rules = src.with_suffix(".kicad_dru")
    try:
        if rules.is_file() and "solder_mask_expansion" in rules.read_text(encoding="utf-8", errors="replace"):
            return None, {}, f"{rules.name} names solder_mask_expansion, so the size of the mask openings is not known"
        plotted = gerber_openings.read_openings(src, (*SIDES, *SIDES.values()))
        with tempfile.TemporaryDirectory(prefix="boardproof_testpoints_") as scratch:
            alone = Path(scratch) / src.name
            _drawings_only(root, alone)
            if src.with_suffix(".kicad_pro").is_file():  # a text can show a variable of the project
                shutil.copyfile(src.with_suffix(".kicad_pro"), alone.with_suffix(".kicad_pro"))
            drawn = gerber_openings.read_openings(alone, tuple(SIDES))
    except (gerber_openings.GerberError, kicad_cli.KicadCliError, write_layer.WriteLayerError, OSError) as exc:
        return None, {}, f"the mask openings and the copper could not be read from KiCad's plot: {exc}"
    for layer in SIDES:
        shapely.prepare(plotted[layer])
    return {copper: _Openings(plotted[mask]) for copper, mask in SIDES.items()}, {layer: (plotted[layer], drawn[layer]) for layer in SIDES}, ""


class _Bare:
    """The copper that is no pad where no mask covers it, looked at round one test point pad at a time."""

    def __init__(self, board: _Board, openings: dict[str, _Openings], plotted: dict[str, tuple[Any, Any]]) -> None:
        import shapely

        self.openings, self.plotted = openings, plotted
        self.items = {layer: [o for o in board.others if o.layer == layer] for layer in SIDES}
        self.pads = {layer: [p for p in board.pads if p.layer == layer] for layer in SIDES}
        self.trees = {id(group): shapely.STRtree([o.area() for o in group]) for by_layer in (self.items, self.pads) for group in by_layer.values()}

    def _near(self, group: list[_Copper], window: Any) -> list[_Copper]:
        return [group[i] for i in self.trees[id(group)].query(window, predicate="intersects")]

    def round(self, tp: _Copper, reach: float) -> tuple[list[_Copper], bool]:
        """The exposed copper of other nets within ``reach``, and whether copper of no known net touches the pad."""
        import shapely

        found, rest = self.exposed(tp.net, tp.layer, shapely.buffer(tp.area(), reach + 4 * _SLIVER_MM))
        return found, not rest.is_empty and bool(shapely.distance(rest, tp.area()) <= 2 * _SLIVER_MM)

    def exposed(self, net: str, layer: str, window: Any) -> tuple[list[_Copper], Any]:
        """In ``window``: the exposed copper of other nets than ``net``, and the copper of no known net, exposed or not."""
        import shapely

        def cut(area: Any, *others: Any) -> Any:
            return shapely.intersection_all([area, *others])

        def without(area: Any, taken: list[Any]) -> Any:
            return shapely.difference(area, shapely.union_all(taken)) if taken else area

        def item(source: _Copper, area: Any, sure: bool) -> list[_Copper]:
            area = _solid(area)
            return [] if area.is_empty else [_Copper(source.kind, source.label, source.net, layer, (area, 0.0), (area, 0.0) if sure else None)]

        side = self.openings[layer]
        opened = shapely.intersection(shapely.union_all([side.parts[i] for i in side.tree.query(window, predicate="intersects")]), window)
        copper, drawn = (shapely.intersection(area, window) for area in self.plotted[layer])
        pads = [(p, p.area(sure=True)) for p in self._near(self.pads[layer], window)]
        found, known = [], [area for _p, area in pads]
        for other in self._near(self.items[layer], window):
            area = shapely.intersection(other.area(), window)
            if other.sure is None:  # a zone without a stored fill, which would keep off every pad
                found += [] if _same_net(other.net, net) else item(other, without(cut(area, opened), [a for _p, a in pads]), False)
                continue
            known.append(area)
            if not _same_net(other.net, net):  # what lies on a pad of its own net is measured as that pad
                found += item(other, without(cut(area, opened, copper), [a for p, a in pads if _same_net(p.net, other.net)]), True)
        rest = shapely.union(_solid(without(copper, known)), drawn)  # a drawing can lie inside the known copper
        nobody = _Copper("copper", {"kind": "copper", "note": "exposed copper that is no pad, track, via or stored fill: a graphic or a text"}, "", layer, (window, 0.0), None)
        return found + item(nobody, cut(rest, opened), False), rest


def _gaps(tp: _Copper, others: list[_Copper]) -> list[tuple[float, float]]:
    """``(at least, at most)`` from ``tp`` to each of ``others``; at most is infinite where no copper is sure."""
    import numpy as np
    import shapely

    def far(own: tuple[Any, float] | None, shapes: list[tuple[Any, float] | None]) -> Any:
        if own is None:
            return np.full(len(shapes), np.inf)
        cores = np.array([None if s is None else s[0] for s in shapes], dtype=object)
        found = shapely.distance(own[0], cores) - own[1] - np.array([0.0 if s is None else s[1] for s in shapes])
        return np.where(np.isnan(found), np.inf, np.maximum(found, 0.0))

    if not others:
        return []
    return list(zip(far(tp.hold, [o.hold for o in others]).tolist(), far(tp.sure, [o.sure for o in others]).tolist(), strict=True))


def _named(item: _Copper, low: float, high: float) -> dict:
    return {**item.label, "net": item.net, "layer": item.layer, "distance_mm": round(low, 4),
            "distance_is": "exact" if high - low <= 2 * changed_copper._ARC_TOL + _EPS else "at_least"}


def _judge(tps: list[_Copper], board: _Board, bare: _Bare | None, why: str, probe: float, detail: bool) -> dict:
    """The probe part of one test point pad, over the sides it is on."""
    pads: list[tuple[float, float, _Copper]] = []
    others: list[tuple[float, float, _Copper]] = []
    reasons = []
    for tp in tps:
        near = [p for p in board.pads if p.layer == tp.layer and not _same_net(p.net, tp.net) and p.label is not tp.label]
        pads += [(*g, p) for g, p in zip(_gaps(tp, near), near, strict=True)]
        if bare is not None:
            near, touched = bare.round(tp, probe)
            others += [(*g, o) for g, o in zip(_gaps(tp, near), near, strict=True)]
            reasons += [f"copper on {tp.layer} that is no pad, track, via or stored fill touches the test point: its net is not known"] if touched else []
        reasons += [f"{_what(u['item'])} is not measured: {u['reason']}" for u in board.unread
                    if tp.layer in u["layers"] and not _same_net(u["net"] or "", tp.net)]
    pads.sort(key=lambda g: g[:2])
    under = sorted([g for g in pads + others if g[0] < probe - _EPS], key=lambda g: g[:2])
    sure = [g for g in under if g[1] < probe - _EPS]
    if bare is None:
        reasons.append(why)
    reasons += [f"{_what(o.label)} may be closer than probe_mm: {o.label.get('note', 'its exact copper is not known')}" for low, high, o in under if high >= probe - _EPS]
    row: dict[str, Any] = {"result": "finding" if sure else "unknown" if reasons else "clear"}
    row["nearest_pad"] = _named(pads[0][2], *pads[0][:2]) if pads else None
    if pads and bare is not None:
        row["nearest_pad"]["exposed"] = bool(bare.openings[pads[0][2].layer].over(pads[0][2].area()))
    row |= output_detail.listing("under_probe_mm", [_named(o, low, high) for low, high, o in under], detail)
    if reasons:
        row |= output_detail.listing("not_measured", list(dict.fromkeys(reasons)), detail)
    return row


def _what(label: dict) -> str:
    if label["kind"] == "pad":
        return f"{label['part'] or 'a footprint without a reference'} pad {label['pad'] or '(no number)'}"
    return f"{label['kind']} {label.get('uuid', '')}".rstrip()


def _solder(tps: list[_Copper], board: _Board, openings: dict[str, _Openings], by_opening: dict[str, dict[int, list[_Copper]]], limit: float) -> list[dict]:
    """The same-net pads of other footprints whose mask opening is closer than ``limit`` to that of the test point pad."""
    import shapely

    notes = []
    for tp in tps:
        side = openings[tp.layer]
        near: dict[int, tuple[float, _Copper]] = {}
        for i in side.over(tp.area()):
            for j in side.tree.query(side.parts[i], predicate="dwithin", distance=limit):
                web = 0.0 if i == j else float(shapely.distance(side.parts[i], side.parts[j]))
                for pad in by_opening[tp.layer].get(int(j), []):
                    if pad.owner != tp.owner and _same_net(pad.net, tp.net) and web < limit - _EPS and web < near.get(id(pad), (math.inf,))[0]:
                        near[id(pad)] = (web, pad)
        for web, pad in near.values():
            [(low, high)] = _gaps(tp, [pad])
            gap = _named(pad, low, high)
            notes.append({"testpoint": tp.label["part"], "testpoint_pad": tp.label["pad"], "part": pad.label["part"], "pad": pad.label["pad"], "net": tp.net,
                          "layer": tp.layer, "mask_between_mm": round(web, 4), "copper_gap_mm": gap["distance_mm"], "copper_gap_is": gap["distance_is"]})
    return notes


def _select(board: _Board, wanted: list[str] | None) -> tuple[list[tuple[Any, list[str]]], list[tuple[Any, list[str]]], list[dict]]:
    """Every test point of the board, those to check, and the refused names with reasons."""
    known = [(fp, basis) for fp in board.footprints if (basis := basis_as_test_point(fp))]
    if wanted is None:
        return known, known, []
    refused, chosen = [], []
    shared = placement_anchor.namesakes(board.root)
    for ref in dict.fromkeys(wanted):
        hits = [fp for fp in board.footprints if raw_geometry.reference_of(fp) == ref]
        mine = [k for k in known if any(k[0] is fp for fp in hits)]
        if not hits:
            refused.append({"reference": ref, "reason": "no footprint has this reference"})
        elif len(hits) > 1:
            refused.append({"reference": ref, "code": "ambiguous_reference", "reason": f"{len(hits)} footprints share this reference",
                            "which": [shared[id(fp)] for fp in hits if id(fp) in shared]})
        elif not mine:
            refused.append({"reference": ref, "reason": "not a test point (reference TP<digit> or a library id naming TestPoint)"})
        else:
            chosen += mine
    return known, chosen, refused


def _examine(src: Path, probe_mm: float, solder_mm: float, detail: bool, select: Any) -> tuple:
    """``(board, known, chosen, refused, why, rows, notes)``: the measurement. ``select(board)`` gives the test points; ``why`` says why the
    openings are not known; each note comes with the uuid of its test point's footprint. Raises when the board cannot be read."""
    root = write_layer.load(src)
    board = _Board(root)
    _refuse_variables(board, src)
    known, chosen, refused = select(board)
    openings, plotted, why = _plots(src, root) if chosen else (None, {}, "")
    bare = _Bare(board, openings, plotted) if openings is not None else None
    by_opening: dict[str, dict[int, list[_Copper]]] = {layer: {} for layer in SIDES}
    for pad in board.pads if openings is not None else []:
        for i in openings[pad.layer].over(pad.area()):
            by_opening[pad.layer].setdefault(i, []).append(pad)
    rows, notes = [], []
    for fp, basis in chosen:
        head = {"testpoint": raw_geometry.reference_of(fp), "uuid": raw_geometry.direct_uuid(fp), "found_by": basis}
        groups: dict[int, list[_Copper]] = {}
        for pad in board.pads:
            if pad.owner == id(fp):
                groups.setdefault(id(pad.label), []).append(pad)
        for tps in groups.values():
            row = {**head, "pad": tps[0].label["pad"], "net": tps[0].net, "layers": [t.layer for t in tps]}
            if openings is not None:
                row["exposed_on"] = [t.layer for t in tps if openings[t.layer].over(t.area())]
                notes += [(head["uuid"], note) for note in _solder(tps, board, openings, by_opening, solder_mm)]
            rows.append(row | _judge(tps, board, bare, why, probe_mm, detail))
        lost = [u for u in board.unread if u["owner"] == id(fp)]
        rows += [{**head, "pad": u["item"]["pad"], "net": u["net"], "layers": u["layers"], "result": "unknown", "not_measured": [u["reason"]], "not_measured_count": 1} for u in lost]
        if not groups and not lost:
            rows.append({**head, "pad": None, "net": None, "layers": [], "result": "unknown", "not_measured": ["it has no copper pad on F.Cu or B.Cu"], "not_measured_count": 1})
    return board, known, chosen, refused, why, rows, notes


def check_testpoint_distances(
    pcb_path: str | Path,
    testpoints: list[str] | None = None,
    probe_mm: float = DEFAULT_PROBE_MM,
    solder_mm: float = DEFAULT_SOLDER_MM,
    detail: bool = False,
) -> dict:
    src = Path(pcb_path)
    if testpoints is not None and (not isinstance(testpoints, list) or not testpoints or not all(isinstance(v, str) and v for v in testpoints)):
        return _error("testpoints must be a non-empty list of references, or omitted for every test point")
    for name, value in (("probe_mm", probe_mm), ("solder_mm", solder_mm)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= MAX_LIMIT_MM:
            return _error(f"{name} must be a number above 0 and at most {MAX_LIMIT_MM:g}")
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    try:
        board, known, chosen, refused, why, rows, found = _examine(src, probe_mm, solder_mm, detail, lambda board: _select(board, testpoints))
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    notes = [note for _uuid, note in found]

    order = {"finding": 0, "unknown": 1, "clear": 2}
    rows.sort(key=lambda r: (order[r["result"]], min([n["distance_mm"] for n in (r.get("nearest_pad"), *r.get("under_probe_mm", [])) if n] or [math.inf]), r["testpoint"], str(r["pad"])))
    notes.sort(key=lambda n: (n["mask_between_mm"], n["copper_gap_mm"], n["testpoint"], n["part"], n["pad"]))
    gaps = [why] if why else []
    gaps += [f"{len(board.unread)} item(s) of copper could not be measured (see unread)"] if board.unread and chosen else []
    gaps += [f"{len(refused)} name(s) of testpoints were not checked (see refused)"] if refused else []
    results = {r["result"] for r in rows}
    if "finding" in results:
        status = "findings"
    elif "unknown" in results or refused:
        status = "incomplete"
    else:
        status = "none_found" if rows else "nothing_checked"
    unread = [{k: v for k, v in u.items() if k != "owner"} for u in board.unread]
    return {
        "status": status,
        "testpoints_found": {"count": len(known), "by_reference": sum("reference" in b for _f, b in known),
                             "by_library_id": sum("library_id" in b for _f, b in known), "by_both": sum(len(b) == 2 for _f, b in known)},
        "testpoints_checked": len(chosen),
        **output_detail.capped("rows", rows, detail, "result"),
        **output_detail.capped("solder_notes", notes, detail, None),
        "solder_judged": bool(chosen) and not why and not board.unread,
        "refused": refused,
        "incomplete_reasons": gaps,
        **output_detail.listing("unread", unread, detail),
        "parameters": {"probe_mm": probe_mm, "solder_mm": solder_mm},
        "not_checked": NOT_CHECKED,
        "note": "Read-only; distances between copper outlines in mm. Not a verdict on the board and not verify_board.",
    }
