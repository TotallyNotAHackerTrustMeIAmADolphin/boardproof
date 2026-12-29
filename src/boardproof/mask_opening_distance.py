"""The distance of tracks, vias and zone fills of other nets to every solder mask opening (GitHub issue 740). Read-only.

Sources, so that nothing is guessed (hard rule 2):
  * openings of pads, vias and tracks: the raw tokens (copper shape grown by the mask margin), which give the item and its
    net. They are proven against KiCad's own plot of the board without its mask drawings (``gerber_openings``);
  * openings of mask drawings (graphics, texts, tables, mask zones): KiCad's plot of the board without its pads, tracks,
    vias and copper zones, taken as it is. A drawing is on no net;
  * both plots together are compared with the plot of the whole board;
  * copper: tracks, arcs, vias and stored zone fills (``testpoint_distance``'s reader);
  * a stored fill can be stale, so the zones of a scratch copy are refilled and what the refill adds is measured too: copper
    that the stored fill or the refill has is never left out. kicad-cli refills no mask zone, so one whose stored fill does not
    cover its outline is not read.

Anything that is not read, or a difference between what is read and what is plotted, makes the result ``incomplete``.
"""

from __future__ import annotations

import math
import shutil
import tempfile
from pathlib import Path
from typing import Any

from boardproof import changed_copper, gerber_openings, kicad_cli, output_detail, raw_geometry, testpoint_distance, write_layer
from boardproof.connector_pin_labels import effective_mask_margin

SIDES = testpoint_distance.SIDES  # copper layer: mask layer
_MASKS = tuple(SIDES.values())
_SIDE_NAME = {"F.Cu": "front", "B.Cu": "back"}
TOLERANCE_MM = 2 * testpoint_distance._SLIVER_MM  # KiCad draws round outlines to 5 um
_QUAD = 64
_FOOTPRINT_KEEPS = ("layer", "uuid", "at", "attr", "solder_mask_margin", "pad")  # for the plot without mask drawings
_BOARD_KEEPS = ("version", "generator", "generator_version", "general", "paper", "layers", "setup", "net", "segment", "arc", "via", "footprint")
_COPPER_ITEMS = ("segment", "arc", "via", "zone")
_NO_DRAWING = ("version", "generator", "generator_version", "general", "paper", "layers", "setup", "net", "footprint", "title_block", *_COPPER_ITEMS)
# every other top-level node KiCad 10 writes; a kind outside both lists (a legacy (module ...)) is not read
_DRAWINGS = ("gr_line", "gr_rect", "gr_circle", "gr_arc", "gr_poly", "gr_curve", "gr_bbox", "gr_text", "gr_text_box", "table", "dimension",
             "target", "image", "barcode", "point", "variants", "group", "generated", "property", "embedded_fonts", "embedded_files")

NOT_CHECKED = [
    "Only tracks, arcs, vias and stored zone fills are compared with the openings: not pads, and not copper graphics or texts.",
    "The KiCad plot proves the open area, not which pad, via or track an opening belongs to; that is read from the file.",
    f"Distances and the comparison with the plot are good to {TOLERANCE_MM:g} mm.",
    "A zone inside a footprint counts with its stored fill, which kicad-cli 10.0.9 neither refills nor plots.",
    "Where the fab moves the mask (registration) is not looked at.",
    "Not a verdict on the board, not DRC and not verify_board.",
]


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason}


def _kids(node: Any, *names: str) -> list[Any]:
    return [c for c in node.children if not c.is_atom and c.name in names]


def _strings(node: Any) -> list[str]:
    """Every value in ``node``, at any depth."""
    return [str(c.value) for c in node.children if c.is_atom] + [s for c in node.children if not c.is_atom for s in _strings(c)]


def _layers(node: Any) -> set[str]:
    return {str(v) for found in _kids(node, "layer", "layers") for v in found.values}


def _on_mask(names: set[str], mask: str) -> bool:
    return bool(names & {mask, "*.Mask", "F&B.Mask"})


def _copper_of(piece: tuple[Any, float]) -> Any:
    core, radius = piece
    return core.buffer(radius, quad_segs=_QUAD) if radius else core


def _grown(piece: tuple[Any, float], margin: float) -> Any:
    """The copper ``piece`` (core, radius) grown by ``margin``; corners round as KiCad plots them, sharp when it shrinks."""
    core, radius = piece
    if radius + margin >= 0 and radius and core.geom_type != "Polygon":
        return core.buffer(radius + margin, quad_segs=_QUAD)
    return _copper_of(piece).buffer(margin, quad_segs=_QUAD) if margin else _copper_of(piece)


# --- openings read from tokens ------------------------------------------------------------------


def _tented(via: Any, setup: Any, side: str) -> bool:
    """Whether the mask covers ``via`` on ``side`` ("front"/"back"): its own yes or no, else the board's, else covered.
    Per side ``(tenting (front yes|no|none) ...)`` as KiCad 10 writes, or the older word list, which covers the named sides."""

    def read(node: Any, what: str, board: bool) -> bool | None:
        found = _kids(node, "tenting") if node is not None else []
        if not found:
            return None
        words = [str(c.value) for c in found[0].children if c.is_atom]
        parts = [c for c in found[0].children if not c.is_atom]
        if len(found) > 1 or (words and parts) or any(c.name not in ("front", "back") for c in parts) or set(words) - {"front", "back", "none"}:
            raise raw_geometry.RawGeometryError(f"{what}: a (tenting ...) that is not read")
        if parts:
            values = [str(v) for c in parts if c.name == side for v in c.values]
            if not values or values == ["none"]:
                return None
            if values not in (["yes"], ["no"]):
                raise raw_geometry.RawGeometryError(f"{what}: (tenting ({side} {' '.join(values)})) is not one yes, no or none")
            return values == ["yes"]
        if side in words:
            return True
        return False if board else None

    own = read(via, "via", False)
    if own is None:
        own = read(setup, "board setup", True)
    return True if own is None else own


class _Opening:
    def __init__(self, label: dict, net: str, area: Any, copper: tuple[Any, float] | None, margin: float | None) -> None:
        self.label, self.net, self.area, self.copper, self.margin = label, net, area, copper, margin


def _read_openings(root: Any, board: Any) -> tuple[dict[str, list[_Opening]], list[dict]]:
    """Per copper side the openings of pads, vias and tracks, and what could not be read."""
    from shapely.geometry import LineString, Point

    out: dict[str, list[_Opening]] = {side: [] for side in SIDES}
    unread: list[dict] = []
    setup = next(iter(_kids(root, "setup")), None)

    def miss(label: dict, reason: Any) -> None:
        unread.append({**label, "reason": str(reason)})

    for fp in board.footprints:
        ref = raw_geometry.reference_of(fp)
        if _kids(fp, "via", "segment", "arc"):
            miss({"kind": "footprint", "reference": ref}, "a via or track inside a footprint is not read")
        for node in _kids(fp, "pad"):
            sides = [s for s, mask in SIDES.items() if _on_mask(_layers(node), mask)]
            if not sides:
                continue
            number = next((str(c.value) for c in node.children if c.is_atom), "")
            label = {"kind": "pad", "reference": ref, "pad": number, "uuid": raw_geometry.direct_uuid(node)}
            try:
                x, y, angle = raw_geometry.at_of(fp, f"footprint {ref}")
                pad = raw_geometry.read_pad(node, (x, y), angle, f"footprint {ref}", board.copper).whole()
                net = raw_geometry.net_name(node, board.table)
                # a pad without a copper layer gets no margin (kicad-cli 10.0.9)
                margin = effective_mask_margin(node, fp, setup) if any(n.endswith(".Cu") for n in pad.layers) else 0.0
                for side in sides:
                    shape = changed_copper._pad_shape(pad, raw_geometry.side_copper(pad, _SIDE_NAME[side], f"footprint {ref}")[0])
                    copper = shape if pad.carries_copper and pad.may_be_on(side) else None
                    out[side].append(_Opening(label | {"at": [round(v, 4) for v in pad.at_mm]}, net, _grown(shape, margin), copper, margin))
            except (ValueError, TypeError, IndexError, AttributeError) as exc:
                miss(label, exc)

    for node in _kids(root, "via"):
        label = {"kind": "via", "uuid": raw_geometry.direct_uuid(node)}
        try:
            at = changed_copper._xy(node, "at")
            net = raw_geometry.net_name(node, board.table)
            span = [str(v) for found in _kids(node, "layers") for v in found.values] or [board.stack[0], board.stack[-1]]
            if not {span[0], span[-1]} <= set(board.stack):
                raise raw_geometry.RawGeometryError(f"it names layers {span} that the board lacks")
            own = {str(entry.values[0]): _kids(entry, "size") for stack in _kids(node, "padstack") for entry in _kids(stack, "layer")}
            for side in SIDES:
                if side not in (span[0], span[-1]) or _tented(node, setup, _SIDE_NAME[side]):
                    continue
                size = raw_geometry.num((own.get(side) or _kids(node, "size"))[0].values[0], "via size")
                margin = effective_mask_margin(setup)
                shape = (Point(at), size / 2)
                out[side].append(_Opening(label | {"at": list(at)}, net, _grown(shape, margin), shape, margin))
        except (ValueError, TypeError, IndexError, AttributeError) as exc:
            miss(label, exc)

    for node in _kids(root, "segment", "arc"):
        sides = [s for s, mask in SIDES.items() if _on_mask(_layers(node), mask)]
        if not sides:
            continue
        label = {"kind": "track" if node.name == "segment" else "arc", "uuid": raw_geometry.direct_uuid(node)}
        try:
            points = [changed_copper._xy(node, "start"), changed_copper._xy(node, "end")]
            if node.name == "arc":
                points = changed_copper._arc_points(points[0], changed_copper._xy(node, "mid"), points[1])
            shape = (Point(points[0]) if len(set(points)) == 1 else LineString(points), changed_copper._num(node, "width") / 2)
            margin = effective_mask_margin(node, setup)
            net = raw_geometry.net_name(node, board.table)
            for side in sides:
                copper = shape if side in _layers(node) else None
                out[side].append(_Opening(label | {"at": list(points[0])}, net, _grown(shape, margin), copper, margin))
        except (ValueError, TypeError, IndexError, AttributeError) as exc:
            miss(label, exc)
    return out, unread


def _unknown_nodes(root: Any) -> list[dict]:
    return [{"kind": c.name, "uuid": raw_geometry.direct_uuid(c), "reason": f"a ({c.name} ...) node is not read"}
            for c in root.children if not c.is_atom and c.name not in (*_NO_DRAWING, *_DRAWINGS)]


def _unread_drawings(root: Any) -> tuple[list[dict], int]:
    """Copper drawings and texts: those with a net (unread), and how many there are without one."""
    unread, plain = [], 0
    owners = [root, *_kids(root, "footprint")]
    for owner in owners:
        for node in [c for c in owner.children if not c.is_atom]:
            if node.name in (*_NO_DRAWING, "pad", "group", "generated") or not set(_strings(node)) & {*SIDES, "*.Cu", "F&B.Cu"}:
                continue
            if _kids(node, "net"):
                unread.append({"kind": node.name, "uuid": raw_geometry.direct_uuid(node), "reason": "a copper drawing with a net is not compared"})
            else:
                plain += 1
    return unread, plain


# --- KiCad's plots -----------------------------------------------------------------------------


def _without_drawings(root: Any) -> Any:
    """The board with its pads, tracks and vias only: every mask opening left is one of theirs."""
    from kicad_tools.sexp import SExp

    def trimmed(node: Any) -> Any:
        return SExp(name="footprint", children=[c for c in node.children if c.is_atom or c.name in _FOOTPRINT_KEEPS])

    kept = [trimmed(c) if not c.is_atom and c.name == "footprint" else c for c in root.children if c.is_atom or c.name in _BOARD_KEEPS]
    return SExp(name=root.name, children=kept)


def _drawings_alone(root: Any) -> Any:
    """The board without its pads, tracks, vias and copper zones: every mask opening left is a drawing's."""
    from kicad_tools.sexp import SExp

    def keep(node: Any) -> bool:
        if node.is_atom:
            return True
        if node.name == "zone":
            return any(name.endswith(".Mask") for name in _layers(node))
        return node.name not in ("pad", "segment", "arc", "via", "group", "generated", "net_tie_pad_groups")

    kept = [SExp(name="footprint", children=[g for g in c.children if keep(g)]) if not c.is_atom and c.name == "footprint" else c
            for c in root.children if keep(c)]
    return SExp(name=root.name, children=kept)


def _plot(src: Path, root: Any) -> tuple[dict, dict, dict]:
    """The mask openings KiCad plots: (of the whole board, without mask drawings, of the drawings alone)."""
    whole = gerber_openings.read_openings(src, _MASKS)
    out = [whole]
    with tempfile.TemporaryDirectory(prefix="boardproof_mask_") as scratch:
        for name, tree in (("items", _without_drawings(root)), ("drawings", _drawings_alone(root))):
            board = Path(scratch) / name / src.name
            board.parent.mkdir()
            write_layer.save(tree, board)
            if src.with_suffix(".kicad_pro").is_file():  # a text can show a variable of the project
                shutil.copyfile(src.with_suffix(".kicad_pro"), board.with_suffix(".kicad_pro"))
            out.append(gerber_openings.read_openings(board, _MASKS))
    return out[0], out[1], out[2]


def _differences(mask: str, one: Any, other: Any, one_only: str, other_only: str) -> list[dict]:
    """Where the two areas differ by more than the tolerance."""
    import shapely

    out = []
    for area, what in ((shapely.difference(one, other), one_only), (shapely.difference(other, one), other_only)):
        for part in shapely.get_parts(area):
            if part.geom_type == "Polygon" and not part.buffer(-TOLERANCE_MM / 2).is_empty:
                x0, y0, x1, y1 = part.bounds
                out.append({"kind": "difference", "layer": mask, "at": [round((x0 + x1) / 2, 3), round((y0 + y1) / 2, 3)],
                            "size_mm": [round(x1 - x0, 3), round(y1 - y0, 3)], "reason": what})
    return out


def _proof(read: dict[str, list[_Opening]], plots: tuple[dict, dict, dict]) -> list[dict]:
    import shapely

    whole, items, drawings = plots
    out = []
    for side, mask in SIDES.items():
        tokens = shapely.union_all([o.area for o in read[side]]) if read[side] else shapely.Polygon()
        out += _differences(mask, items[mask], tokens, "KiCad plots an opening here that the read pads, vias and tracks lack",
                            "the read pads, vias and tracks have an opening here that KiCad does not plot")
        out += _differences(mask, whole[mask], shapely.union(items[mask], drawings[mask]),
                            "the plot of the whole board is open here, its two parts are not",
                            "a part of the board is open here, the plot of the whole board is not")
    return out


# --- distances ---------------------------------------------------------------------------------


class _Items:
    """The copper of one side, one entry per track, via or zone (a zone can have several fill pieces)."""

    def __init__(self, copper: list[Any]) -> None:
        import shapely

        self.all = copper
        self.pieces: dict[int, list[tuple[Any, float]]] = {}  # per item (its label object: a uuid can be shared)
        for c in copper:
            self.pieces.setdefault(id(c.label), []).append(c.hold)
        self.tree = shapely.STRtree([c.hold[0] for c in copper]) if copper else None
        self.widest = max((c.hold[1] for c in copper), default=0.0)

    def own(self, opening: _Opening) -> set[int]:
        """The netless items that touch the netless owner's own copper, directly or through other netless copper."""
        if opening.net or opening.copper is None or self.tree is None:
            return set()
        found: set[int] = set()
        todo = [_copper_of(opening.copper)]
        while todo:
            shape = todo.pop()
            for i in self.tree.query(shape, predicate="dwithin", distance=self.widest + 1e-6):
                copper = self.all[int(i)]
                key = id(copper.label)
                if key not in found and not copper.net and _copper_of(copper.hold).distance(shape) <= 1e-6:
                    found.add(key)
                    todo += [_copper_of(piece) for piece in self.pieces[key]]
        return found

    def near(self, opening: _Opening) -> list[tuple[float, bool, Any]]:
        """``(distance to the opening, inside it, copper item)``: every foreign item inside the opening, then the nearest
        other one."""
        if self.tree is None:
            return []
        own = self.own(opening)
        reach = 1.0
        while True:
            found: dict[int, tuple[float, Any]] = {}
            for i in self.tree.query(opening.area, predicate="dwithin", distance=reach + self.widest):
                copper = self.all[int(i)]
                key = id(copper.label)
                if key in own or key in found or (opening.net and copper.net == opening.net):
                    continue
                distance = min(max(opening.area.distance(core) - radius, 0.0) for core, radius in self.pieces[key])
                found[key] = (distance, copper)
            rows = sorted(((d, d == 0 and _inside(opening, self.pieces[id(c.label)]), c) for d, c in found.values() if d <= reach),
                          key=lambda r: (r[0], r[2].label.get("uuid", "")))  # fmt: skip
            clear = [r for r in rows if not r[1]]
            if clear or reach > 1000:
                return [r for r in rows if r[1]] + clear[:1]
            reach *= 4


def _inside(opening: _Opening, pieces: list[tuple[Any, float]]) -> bool:
    """Whether copper lies in the opening, not only against its edge."""
    return any(not opening.area.intersection(_copper_of(piece)).buffer(-testpoint_distance._SLIVER_MM).is_empty for piece in pieces)


def _row(mask: str, opening: _Opening, items: _Items, found: tuple[float, bool, Any], min_mm: float | None) -> dict:
    distance, bare, copper = found
    to_copper = None
    if opening.copper is not None:
        core, radius = opening.copper
        to_copper = round(max(min(core.distance(c) - r for c, r in items.pieces[id(copper.label)]) - radius, 0.0), 4)
    row = {
        "layer": mask, "opening": opening.label, "net": opening.net, "copper": {**copper.label, "net": copper.net},
        "bare": bare, "distance_to_opening_mm": 0.0 if bare else round(distance, 4), "distance_to_copper_mm": to_copper,
    }  # fmt: skip
    if opening.margin is not None:
        row["margin_mm"] = opening.margin
    if min_mm is not None:
        row["below_min"] = bare or distance < min_mm - 1e-6
    return row


def report_mask_opening_distances(pcb_path: str | Path, min_mm: float | None = None, detail: bool = False) -> dict:
    import shapely

    src = Path(pcb_path)
    if not src.is_file() or src.suffix != ".kicad_pcb":
        return _error(f"no .kicad_pcb file at {pcb_path}")
    if min_mm is not None and (isinstance(min_mm, bool) or not isinstance(min_mm, (int, float)) or not math.isfinite(min_mm) or min_mm <= 0):
        return _error("min_mm must be a number above 0")
    if not isinstance(detail, bool):
        return _error("detail must be true or false")
    try:
        root = write_layer.load(src)
        if root.name != "kicad_pcb":
            return _error(f"{pcb_path} is not a board")
        board = testpoint_distance._Board(root, footprint_zones=True)
        openings, unread = _read_openings(root, board)
        drawing_unread, plain_drawings = _unread_drawings(root)
        unread += drawing_unread + _unknown_nodes(root)
        rules = src.with_suffix(".kicad_dru")
        if rules.is_file() and "solder_mask_expansion" in rules.read_text(encoding="utf-8", errors="replace"):
            unread.append({"kind": "rules", "reason": f"{rules.name} names solder_mask_expansion, so the size of the mask openings is not known"})
        unread += _mask_zones(root)
        fresh = _refilled(src, root)
    except Exception as exc:  # noqa: BLE001 - a board that is not read is never a clean answer
        return {"status": "incomplete", "reason": f"the board could not be read, so nothing is measured: {type(exc).__name__}: {exc}",
                "coverage_complete": False, "not_checked": NOT_CHECKED}  # fmt: skip
    try:
        refilled = testpoint_distance._Board(fresh, footprint_zones=True) if fresh is not None else None
        copper_added = _added_by_refill(board.others, refilled.others if refilled else [])
    except Exception as exc:  # noqa: BLE001 - as above
        return {"status": "incomplete", "reason": f"the refilled zones could not be read, so nothing is measured: {type(exc).__name__}: {exc}",
                "coverage_complete": False, "not_checked": NOT_CHECKED}  # fmt: skip
    # the refill empties every mask zone (``_mask_zones`` judges those), so what the refilled board says about one is nothing new
    emptied = {raw_geometry.direct_uuid(z) for z in _kids(root, "zone") if any(_on_mask(_layers(z), m) for m in _MASKS)}
    again = [i for i in (refilled.unread if refilled else []) if not (i["item"]["kind"] == "zone" and i["item"].get("uuid") in emptied)]
    for item in [*board.unread, *again]:
        entry = {**item["item"], "reason": item["reason"]}
        if item["item"]["kind"] != "pad" and set(item["layers"]) & set(SIDES) and entry not in unread:
            unread.append(entry)
    copper = list(copper_added)
    for item in board.others:
        if item.sure is None:
            unread.append({**item.label, "reason": f"a zone without a stored fill on {item.layer}: refill the zones"})
        else:
            copper.append(item)
    try:
        plots = _plot(src, root)
    except (gerber_openings.GerberError, kicad_cli.KicadCliError, write_layer.WriteLayerError, OSError) as exc:
        return {"status": "incomplete", "reason": f"the mask openings could not be read from KiCad's plot, so nothing is measured: {exc}",
                "coverage_complete": False, "not_checked": NOT_CHECKED}  # fmt: skip
    unread += _proof(openings, plots)

    rows: list[dict] = []
    count = 0
    for side, mask in SIDES.items():
        items = _Items([c for c in copper if c.layer == side])
        drawn = [
            _Opening({"kind": "drawing", "at": [round(v, 3) for v in part.representative_point().coords[0]]}, "", part, None, None)
            for part in shapely.get_parts(plots[2][mask]) if part.geom_type == "Polygon" and not part.is_empty
        ]
        count += len(openings[side]) + len(drawn)
        for opening in [*openings[side], *drawn]:
            rows += [_row(mask, opening, items, found, min_mm) for found in items.near(opening)]
    rows.sort(key=lambda r: (not r["bare"], r["distance_to_opening_mm"], r["layer"], r["opening"]["at"]))

    marked = sum(1 for r in rows if r["bare"] or r.get("below_min"))
    status = "incomplete" if unread else "findings" if marked else "measured" if min_mm is None else "none_found"
    return {
        "status": status, "coverage_complete": not unread, "openings_checked": count,
        "bare_count": sum(1 for r in rows if r["bare"]), "marked_count": marked,
        "copper_drawings_not_compared": plain_drawings,
        **output_detail.capped("rows", rows, detail, kind_key=None),
        **output_detail.listing("unread", unread, detail),
        "not_checked": NOT_CHECKED,
    }  # fmt: skip


def _mask_zones(root: Any) -> list[dict]:
    """The board's mask zones whose stored fill does not cover the outline: what a refill would open there is not known."""
    import shapely

    def ring(node: Any) -> Any:
        points = [c for found in _kids(node, "pts") for c in found.children if not c.is_atom]
        if len(points) < 3 or any(p.name != "xy" for p in points):
            raise raw_geometry.RawGeometryError("a polygon that is not three or more (xy x y) points")
        return shapely.buffer(shapely.Polygon([(raw_geometry.num(p.values[0], "x"), raw_geometry.num(p.values[1], "y")) for p in points]), 0)

    out = []
    for zone in _kids(root, "zone"):
        if _kids(zone, "keepout"):
            continue
        for mask in _MASKS:
            if not _on_mask(_layers(zone), mask):
                continue
            label = {"kind": "zone", "uuid": raw_geometry.direct_uuid(zone), "layer": mask}
            try:
                outline = shapely.union_all([ring(p) for p in _kids(zone, "polygon")])
                fill = [ring(f) for f in _kids(zone, "filled_polygon") if str(_kids(f, "layer")[0].values[0]) == mask]
                missing = shapely.difference(outline, shapely.union_all(fill) if fill else shapely.Polygon())
                if outline.is_empty or not missing.buffer(-TOLERANCE_MM / 2).is_empty:
                    out.append(label | {"reason": "a mask zone whose stored fill does not cover its outline: kicad-cli refills no mask zone"})
            except (ValueError, TypeError, IndexError) as exc:
                out.append(label | {"reason": str(exc)})
    return out


def _refilled(src: Path, root: Any) -> Any | None:
    """The board with its zones refilled in a scratch copy of the project; None when it has no zone."""
    from boardproof import verify_board as gate

    if not any(_kids(owner, "zone") for owner in [root, *_kids(root, "footprint")]):
        return None
    with gate._graded_copy(src) as scratch:
        before = (scratch.read_bytes(), scratch.stat().st_mtime_ns)
        gate.kicad_refill_in_place(scratch, compare_only=True)
        if (scratch.read_bytes(), scratch.stat().st_mtime_ns) == before:
            raise kicad_cli.KicadCliError("the refill of the scratch copy saved nothing")
        return write_layer.load(scratch)


def _added_by_refill(stored: list[Any], fresh: list[Any]) -> list[Any]:
    """The zone copper of ``fresh`` that the stored fill lacks, one item per layer and net."""
    import shapely

    def areas(items: list[Any]) -> dict[tuple[str, str], Any]:
        found: dict[tuple[str, str], list[Any]] = {}
        for item in items:
            if item.kind == "zone" and item.sure is not None:
                found.setdefault((item.layer, item.net), []).append(item.hold[0])
        return {key: shapely.union_all(shapes) for key, shapes in found.items()}

    have, out = areas(stored), []
    for (layer, net), area in sorted(areas(fresh).items()):
        extra = shapely.difference(area, have.get((layer, net), shapely.Polygon()))
        label = {"kind": "zone", "note": "only in a refill of the zones: the stored fill is not current here"}
        out += [testpoint_distance._Copper("zone", label, net, layer, (part, 0.0), (part, 0.0))
                for part in shapely.get_parts(extra) if part.geom_type == "Polygon" and not part.is_empty]
    return out
