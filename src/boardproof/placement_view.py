"""render_board_placement (GitHub issue 926): a picture to judge a placement, as PNGs.

Drawn with Pillow from the raw tokens of the file (hard rule 2), one picture per board side: outline and cut-outs, keepouts,
courtyards, pads, pin 1, references, and the connections of each net as straight lines (``ratsnest``). Tracks, vias and pours
are not drawn. Marked in red: the supply pads of chips with no judged capacitor near enough (the gaps of
``check_decoupling_placement``, seen from the pin), the other passives ``check_passive_distance`` reports far from their pin (no
second measure) and the courtyard overlaps of ``placement_anchor.collisions``, the measure of ``place_footprints``.

Positions are board-local, as ``place_footprints`` takes them. Nothing is left out silently: what cannot be read or judged is
listed and makes the answer ``incomplete``.
"""

from __future__ import annotations

import io
import math
import zlib
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image, ImageDraw

from boardproof import board_frame, board_routing_view as view, courtyard_area, decoupling_check, output_detail
from boardproof import passive_distance, placement_anchor, ratsnest, write_layer
from boardproof import raw_geometry as rg
from boardproof.board_region import _refuse, read_regions
from boardproof.copper_path_check import arc_points
from boardproof.render_region import DPI_MIN, MAX_PIXELS

Point = tuple[float, float]
Box = tuple[float, float, float, float]

SIDES = ("front", "back")
_LAYER = {"front": "F.Cu", "back": "B.Cu"}
_COURTYARD = {"front": "F.CrtYd", "back": "B.CrtYd"}
NOTE = ("A picture to judge a placement, never evidence: it is no check and proves nothing about correctness. The lines are straight "
        "connections between pad centres, whether a track is there or not; crossings and lengths are counted on the board plane, both sides together. "
        "A part with no red mark is not proven to be placed well. Only verify_board gives a verdict on the board.")
_STRIP = "No check, no verdict. Seen from the front, also the back side (not mirrored). mm, board-local."

_INK, _WHITE = (20, 20, 20), (255, 255, 255)
_GRID, _EDGE, _YARD = (222, 222, 222), (0, 0, 0), (110, 110, 110)
_PADS = {"front": (214, 170, 120), "back": (150, 178, 214)}
_RED, _MOVED, _KEEPOUT = (215, 0, 0), (90, 200, 0), (130, 0, 160)
_SUPPLY, _GROUND = (225, 110, 0), (150, 150, 150)
_SIGNALS = ((0, 90, 220), (0, 140, 60), (0, 140, 150), (110, 60, 200), (140, 90, 30), (120, 130, 0), (0, 60, 110), (190, 0, 150),
            (70, 110, 80), (60, 60, 160))
_LEFT, _TOP, _STRIP_PX, _MIN_WIDTH = 46, 20, 80, 670  # the margins of the grid figures and the strip
_GRID_STEPS = (0.5, 1, 2, 5, 10, 20, 25, 50, 100, 200, 500)
_MOVE_MM = 1e-3
_BARE = "supply_pads_without_a_capacitor_to_measure"
_CAPACITOR_LINE = (60, 60, 60)
_LEGEND_CAPACITORS = "capacitor lines (thin, dark): nearest pad, not necessarily the one it is meant for. purple: keepout; green: moved"


@dataclass
class _Pad:
    part: int
    number: str
    net: str
    at: Point  # the copper centre, board-local
    shapes: dict[str, list[tuple]]  # side -> shapes
    hole: list[tuple]
    sides: set[str] = field(default_factory=set)  # where its lines are drawn: its copper, else its footprint's side


@dataclass
class _Part:
    reference: str
    side: str
    at: Point
    angle: float
    yards: dict[str, list[list[Point]]] = field(default_factory=dict)
    pads: list[int] = field(default_factory=list)
    box: Box | None = None


@dataclass
class _Scene:
    origin: Point
    parts: list[_Part] = field(default_factory=list)
    pads: list[_Pad] = field(default_factory=list)
    outline: list[list[Point]] = field(default_factory=list)
    keepouts: list[tuple[list[Point], set[str]]] = field(default_factory=list)
    box: Box | None = None
    unread: list[dict[str, str]] = field(default_factory=list)  # what is missing in the picture or the numbers
    boxed: list[str] = field(default_factory=list)
    no_courtyard: list[str] = field(default_factory=list)
    no_pin_1: list[str] = field(default_factory=list)


def _shift(shapes: list[tuple], origin: Point) -> list[tuple]:
    return [(s[0], [(x - origin[0], y - origin[1]) for x, y in s[1]], *s[2:]) for s in shapes]


def _hull(points: list[Point]) -> Box | None:
    if not points:
        return None
    return min(x for x, _ in points), min(y for _, y in points), max(x for x, _ in points), max(y for _, y in points)


def _zone_rings(node: Any) -> list[list[Point]]:
    """The outlines of a zone's ``(polygon (pts ...))`` nodes, in page millimetres."""
    rings = []
    for polygon in (c for c in node.children if not c.is_atom and c.name == "polygon"):
        pts = rg.child(polygon, "pts")
        points: list[Point] = []
        for item in (c for c in (pts.children if pts is not None else []) if not c.is_atom):
            if item.name == "xy":
                points.append((rg.num(item.values[0], "(xy) x"), rg.num(item.values[1], "(xy) y")))
            elif item.name == "arc":
                points += arc_points(*(rg._pair(rg._one(item, name), name) for name in ("start", "mid", "end")), 0.01)
            else:
                raise rg.RawGeometryError(f"({item.name} ...) among the points of a zone is not read")
        if len(points) < 3:
            raise rg.RawGeometryError("a zone outline of fewer than 3 points")
        rings.append([*points, points[0]])
    if not rings:
        raise rg.RawGeometryError("a rule area without an outline")
    return rings


def read_scene(root: Any, origin: Point) -> _Scene:
    rows = rg.board_copper_layers(root)
    if not rows:
        raise rg.RawGeometryError("the board has no copper rows in its (layers ...) table")
    layers, table = [name for name, _ in rows], rg.net_table(root)
    scene = _Scene(origin)
    index_of: dict[int, int] = {}

    def attempt(what: str, read: Any) -> None:
        try:
            read()
        except (rg.RawGeometryError, ValueError, IndexError, TypeError, AttributeError) as exc:
            scene.unread.append({"item": what, "reason": str(exc) or type(exc).__name__})

    def keepout(node: Any) -> None:
        if rg._one(node, "keepout") is None:
            return
        names = view._names_in(node, "layer") + view._names_in(node, "layers")
        on = set(rg.zone_copper_layers(names, layers))
        sides = {side for side in SIDES if _LAYER[side] in on} or set(SIDES)  # inner layers only: shown on both
        for ring in _zone_rings(node):
            scene.keepouts.append(([(x - origin[0], y - origin[1]) for x, y in ring], sides))

    def pad(node: Any, part: _Part, at: tuple[float, float, float], what: str) -> None:
        geometry = rg.read_pad(node, at[:2], at[2], part.reference or "?", rows)
        net = rg.net_name(node, table)
        holder = SimpleNamespace(boxed=scene.boxed, not_read=scene.unread)
        copper = view._pad(node, geometry, net, layers, what, holder)  # type: ignore[arg-type]
        centre = rg.place(geometry.at_mm, geometry.angle_deg, geometry.offset_mm)
        shapes = {side: _shift(copper.shapes[_LAYER[side]], origin) for side in SIDES if copper.shapes.get(_LAYER[side])}
        number = str(node.values[0]) if node.values else ""
        part.pads.append(len(scene.pads))
        scene.pads.append(_Pad(index_of[id(part)], number, "" if geometry.kind == "np_thru_hole" else net,
                               (centre[0] - origin[0], centre[1] - origin[1]), shapes, _shift(copper.hole, origin), set(shapes) or {part.side}))

    def courtyard(node: Any, part: _Part, at: tuple[float, float, float], side: str, name: str) -> None:
        area, broken, rings = courtyard_area.side_area(node, at[:2], at[2], _COURTYARD[side])
        shapes = [area] if area is not None else [*rings, *broken]  # of a broken courtyard, what there is of it
        outlines = []
        for shape in shapes:
            for one in getattr(shape, "geoms", [shape]):
                if hasattr(one, "exterior"):
                    outlines += [list(r.coords) for r in (one.exterior, *one.interiors)]
                elif len(one.coords) > 1:
                    outlines.append(list(one.coords))
        if broken:
            scene.unread.append({"item": f"{name} {_COURTYARD[side]}", "reason": "the courtyard outline is open, crossing or not usable"})
        if outlines:
            part.yards[side] = [[(x - origin[0], y - origin[1]) for x, y in ring] for ring in outlines]

    def footprint(node: Any) -> None:
        reference = rg.reference_of(node)
        name = reference or f"a footprint without reference ({rg.direct_uuid(node) or 'no uuid'})"
        at = rg.at_of(node, f"footprint {name}")
        layer = rg.child(node, "layer")
        if layer is None or str(layer.values[0]) not in ("F.Cu", "B.Cu"):
            raise rg.RawGeometryError("its (layer ...) is neither F.Cu nor B.Cu")
        part = _Part(reference, "back" if str(layer.values[0]) == "B.Cu" else "front", (at[0] - origin[0], at[1] - origin[1]), at[2])
        index_of[id(part)] = len(scene.parts)
        scene.parts.append(part)
        for child in (c for c in node.children if not c.is_atom):
            if child.name == "pad":
                number = child.values[0] if child.values and child.values[0] != "" else "?"
                what = f"{name} pad {number}"
                attempt(what, lambda child=child, what=what: pad(child, part, at, what))  # type: ignore[misc]
            elif child.name == "zone":
                attempt(f"a zone of {name}", lambda child=child: keepout(child))  # type: ignore[misc]
        for side in SIDES:
            attempt(f"{name} {_COURTYARD[side]}", lambda side=side: courtyard(node, part, at, side, name))  # type: ignore[misc]
        if not part.yards:
            scene.no_courtyard.append(name)
        numbers = {scene.pads[i].number for i in part.pads} - {""}
        if len(numbers) > 1 and not numbers & {"1", "A1"}:
            scene.no_pin_1.append(name)
        points = [p for rings in part.yards.values() for ring in rings for p in ring]
        for i in part.pads:
            for shapes in (*scene.pads[i].shapes.values(), scene.pads[i].hole):
                if shapes:
                    x0, y0, x1, y1 = view._box_of(shapes)
                    points += [(x0, y0), (x1, y1)]
        part.box = _hull(points) or (part.at[0], part.at[1], part.at[0], part.at[1])

    for node in (c for c in root.children if not c.is_atom):
        if node.name == "module":
            scene.unread.append({"item": "a legacy (module ...)", "reason": "a footprint in the old form is not read"})
        elif node.name == "footprint":
            attempt(f"footprint {rg.reference_of(node) or rg.direct_uuid(node)}", lambda node=node: footprint(node))  # type: ignore[misc]
        elif node.name == "zone":
            attempt(f"zone {rg.direct_uuid(node)}", lambda node=node: keepout(node))  # type: ignore[misc]
    outline = rg.read_board_outline(root)
    scene.unread += [{"item": "outline", "reason": problem} for problem in outline.problems]
    for item in outline.items:
        attempt(f"outline {item.kind}", lambda item=item: scene.outline.append(  # type: ignore[misc]
            [(x - origin[0], y - origin[1]) for x, y in view._outline_points(item)]))
    points = [p for ring in scene.outline for p in ring]
    for part in scene.parts:
        if part.box is not None:
            points += [(part.box[0], part.box[1]), (part.box[2], part.box[3])]
    scene.box = _hull(points)
    return scene


# --- the connections -------------------------------------------------------------------------------------------------


def _nets(scene: _Scene) -> dict[str, list[tuple[int, Point]]]:
    nets: dict[str, list[tuple[int, Point]]] = {}
    for i, pad in enumerate(scene.pads):
        if pad.net and not pad.net.startswith("unconnected-("):
            nets.setdefault(pad.net, []).append((i, pad.at))
    return nets


def _connections(scene: _Scene, nets: list[str] | None, parts: list[str] | None, include_ground: bool,
                 power_nets: set[str]) -> tuple[list[ratsnest.Line], list[ratsnest.Line], dict[str, str], list[str]]:
    """``(lines to draw, lines the numbers count, kind per net, ground nets left out of the picture)``."""
    every = _nets(scene)
    kinds = {net: decoupling_check.classify_net(net, power_nets, True)[0] for net in every}
    drawn: list[ratsnest.Line] = []
    counted: list[ratsnest.Line] = []
    left_out: list[str] = []
    for net, pads in sorted(every.items()):
        named = nets is not None and _matches(net, nets)
        if nets is not None and not named:
            continue
        lines = ratsnest.tree(net, pads)
        if parts is not None:
            lines = [line for line in lines
                     if any(_matches(scene.parts[scene.pads[i].part].reference, parts) for i in (line.a, line.b))]
        if kinds[net] == "ground":
            if not (include_ground or named):
                left_out.append(net)
                continue
        else:
            counted += lines
        drawn += lines
    return drawn, counted, kinds, left_out


# --- what needs attention --------------------------------------------------------------------------------------------


@dataclass
class _Marks:
    """Every flagged thing is an entry of ``pads``, ``capacitors`` or ``passives``, which the pictures draw from, or of
    ``no_line`` with its reason. ``_pads``: a ring at these pads; ``_ends``: a red line; ``_thin``: the capacitor line of this pad."""

    pads: list[dict] = field(default_factory=list)  # supply pads with no capacitor near enough
    capacitors: list[dict] = field(default_factory=list)  # the decoupling check's flagged rows
    passives: list[dict] = field(default_factory=list)
    no_line: list[dict] = field(default_factory=list)
    overlaps: list[dict] = field(default_factory=list)
    gaps: dict[str, list[str]] = field(default_factory=dict)  # check -> why it did not judge everything


def _pads_of(scene: _Scene, reference: str, number: str, net: str) -> list[int]:
    return [i for i, p in enumerate(scene.pads) if p.number == number and p.net == net and scene.parts[p.part].reference == reference]


def _capacitor_lines(scene: _Scene, power_nets: set[str]) -> dict[int, int]:
    """Capacitor pad -> the nearest pad of its net on another footprint. Ground has none."""
    lines = {}
    for net, pads in _nets(scene).items():
        if decoupling_check.classify_net(net, power_nets, True)[0] == "ground":
            continue
        for i, at in pads:
            part = scene.pads[i].part
            others = [(math.dist(at, there), j) for j, there in pads if scene.pads[j].part != part]
            if others and decoupling_check._CAP_REF.match(scene.parts[part].reference):
                lines[i] = min(others)[1]
    return lines


def _supply_pads(scene: _Scene, every: dict, marks: _Marks) -> None:
    """The decoupling check's gaps seen from the supply pad: its nearest capacitor, and a mark where that one is too far."""
    bound = every["threshold_mm"]
    pins: dict[tuple[str, str, str], list[tuple[str, dict]]] = {}
    for row in every["capacitors"]["items"]:
        for pair in row["pairs"]:
            pins.setdefault((pair["ic"], pair["pin"], row["net"]), []).append((row["capacitor"], pair))
    unmeasured: set[str] | None = set()  # nets with a capacitor the check did not measure; None: any net may have one
    if not every["capacitors"]["all_listed"]:
        unmeasured = None
    for skip in every["skipped"]:
        if unmeasured is None or skip["reason"] in (decoupling_check.BULK, "both_pads_on_one_net", "no_supply_pin_on_net"):
            continue
        nets = [skip["net"]] if "net" in skip else skip.get("nets")
        unmeasured = None if nets is None else unmeasured | set(nets)
    for (ic, number, net), found in sorted(pins.items()):
        same = [f for f in found if f[1]["same_side"]]
        close = [f for f in same if f[1]["gap_mm"] <= bound]
        if any(not f[1].get("outline_not_exact") for f in close):
            continue
        # "judged": a capacitor the check skips or leaves out by its reference may be nearer than this one
        capacitor, pair = min(close or same or found, key=lambda f: (f[1]["gap_mm"], f[0]))
        entry = {"pad": f"{ic}.{number}", "net": net, "nearest_judged_capacitor": capacitor, "gap_mm": pair["gap_mm"], "same_side": bool(same)}
        if close:
            marks.no_line.append({**entry, "reason": "the pad outlines are not exact: whether the capacitor is near enough is not known"})
        elif unmeasured is None or net in unmeasured:
            marks.no_line.append({**entry, "reason": "a capacitor the check did not measure may be the near one"})
        elif not (pads := _pads_of(scene, ic, number, net)):
            marks.no_line.append({**entry, "reason": "the pad was not found in the picture's reading"})
        else:
            label = f"{ic}.{number}: judged {capacitor} {'' if same else 'other side, '}{pair['gap_mm']:.1f} mm"
            marks.pads.append({**entry, "_pads": pads, "_label": label})
    # a supply pad the check has no capacitor for: named, not marked
    power = {row["net"] for row in every["classification"]["power_nets"]}
    chips = set(every["classification"]["ics"])
    bare = sorted({f"{scene.parts[p.part].reference}.{p.number}" for p in scene.pads
                   if p.net in power and scene.parts[p.part].reference in chips and (scene.parts[p.part].reference, p.number, p.net) not in pins})
    if bare:
        marks.gaps[_BARE] = bare


def _marks(path: Path, root: Any, scene: _Scene, power_nets: list[str] | None) -> _Marks:
    marks = _Marks()

    def run(check: Any, **kwargs: Any) -> dict:
        try:
            return check(path, power_nets=power_nets, board_root=root, **kwargs)
        except Exception as exc:  # noqa: BLE001 - said in not_judged, never counted as nothing far
            return {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}

    def capacitor_line(entry: dict, ref: str, number: str, net: str) -> None:
        pads = _pads_of(scene, ref, number, net)
        if pads:
            into = marks.capacitors if "capacitor" in entry else marks.passives
            into.append({**entry, "shown_as": "capacitor line", "_thin": pads})
        else:
            marks.no_line.append({**entry, "reason": "the pad was not found in the picture's reading"})

    every: dict = {}
    report = run(decoupling_check.check_decoupling_placement, every=every)
    if report.get("status") == "error":
        marks.gaps["check_decoupling_placement"] = [f"not run: {report.get('reason')}"]
    else:
        gaps = [*every["summary"]["coverage_gaps"], *([] if every["capacitors"]["all_listed"] else ["not_all_rows_listed"])]
        if gaps:
            marks.gaps["check_decoupling_placement"] = gaps
        for row in every["capacitors"]["items"]:
            if row["status"] != "ok":
                near = row["nearest"]
                capacitor_line({"capacitor": row["capacitor"], "pin": f"{near['ic']}.{near['pin']}", "gap_mm": near["gap_mm"],
                                "status": row["status"]}, row["capacitor"], row["supply_pad"], row["net"])
        _supply_pads(scene, every, marks)
    report = run(passive_distance.check_passive_distance, detail=True)
    if report.get("status") == "error":
        marks.gaps["check_passive_distance"] = [f"not run: {report.get('reason')}"]
    else:
        if gaps := report["summary"]["coverage_gaps"]:
            marks.gaps["check_passive_distance"] = gaps
        for row in report["passives"]:
            if not row["over_threshold"]:
                continue
            entry = {"passive": row["reference"], "pin": row["pin"], "distance_mm": row["distance_mm"]}
            if decoupling_check._CAP_REF.match(row["reference"]):  # no red line from a capacitor: which pin it is for is not known
                capacitor_line(entry, row["reference"], row["pad"], row["net"])
                continue
            ref, _, number = row["pin"].rpartition(".")
            ends = [_pads_of(scene, row["reference"], row["pad"], row["net"]),
                    _pads_of(scene, ref, "" if number == "(unnumbered)" else number, row["net"])]
            if not ends[0] or not ends[1]:
                marks.no_line.append({**entry, "reason": "a pad was not found in the picture's reading"})
                continue
            pair = min(((i, j) for i in ends[0] for j in ends[1]), key=lambda ij: math.dist(scene.pads[ij[0]].at, scene.pads[ij[1]].at))
            marks.passives.append({**entry, "shown_as": "red line", "_ends": pair, "_label": f"{row['reference']} to {row['pin']}: {row['distance_mm']:.1f} mm"})
    try:
        unmeasured: list[str] = []
        parts = placement_anchor.read_parts(root, unmeasured=unmeasured)
        references = [p.reference for p in parts]
        shared = sorted({r for r in references if references.count(r) > 1})
        boxes = {p.reference: p.box for p in parts if p.reference not in shared}
        marks.overlaps = placement_anchor.collisions(boxes, parts, path)
        why = []
        if unmeasured:
            why.append(f"no courtyard and no pad to measure: {', '.join(sorted(unmeasured))}")
        if shared:
            why.append(f"overlaps among footprints that share a reference are not looked for: {', '.join(r or '(none)' for r in shared)}")
        if any("boxes_only" in pair for pair in marks.overlaps) or placement_anchor.courtyard_gap(path) is None:
            why.append("the custom rules cannot be read, so the courtyard distance they ask for is not known")
        if why:
            marks.gaps["courtyard_overlaps"] = why
    except Exception as exc:  # noqa: BLE001 - what was not measured is said, never counted as none
        marks.gaps["courtyard_overlaps"] = [f"not measured: {exc}"]
    return marks


def _public(rows: list[dict]) -> list[dict]:
    return [{k: v for k, v in row.items() if not k.startswith("_")} for row in rows]


# --- drawing ---------------------------------------------------------------------------------------------------------


def _net_colour(net: str, kind: str) -> tuple[int, int, int]:
    return _SUPPLY if kind == "power" else _GROUND if kind == "ground" else _SIGNALS[zlib.crc32(net.encode()) % len(_SIGNALS)]


def _overlap_rings(a: _Part, b: _Part, side: str) -> list[list[Point]]:
    """Where two parts that overlap do so on ``side``: the common area of their courtyard outlines, else of their boxes."""
    import shapely

    def areas(part: _Part) -> Any:
        return shapely.union_all([shapely.make_valid(shapely.Polygon(r)) for r in part.yards.get(side, []) if len(r) > 3])

    common = areas(a).intersection(areas(b))
    rings = [list(g.exterior.coords) for g in getattr(common, "geoms", [common]) if hasattr(g, "exterior") and not g.is_empty]
    if rings:  # else they meet at their pads or count by their boxes: the overlap is listed, so it is marked
        return rings
    x0, y0, x1, y1 = (max(a.box[0], b.box[0]), max(a.box[1], b.box[1]),  # type: ignore[index]
                      min(a.box[2], b.box[2]), min(a.box[3], b.box[3]))  # type: ignore[index]
    return [[(x0, y0), (x1, y0), (x1, y1), (x0, y1)]] if x1 > x0 and y1 > y0 else []


def _on_side(pad: _Pad, side: str) -> bool:
    return side in pad.sides


def _matches(name: str, patterns: list[str]) -> bool:
    """A name as the file or KiCad writes it, or a * ? pattern; a name with [ ] matches itself."""
    return any(one == p or fnmatchcase(one, p) for one in (name, view._unescaped(name)) for p in patterns)


class _Labels:
    """Texts at places where no other text is; what finds none is reported."""

    def __init__(self, image: Image.Image) -> None:
        self.image, self.draw, self.taken = image, ImageDraw.Draw(image), []

    def put(self, text: str, spots: list[Point], colour: tuple[int, int, int], size: int) -> bool:
        font = view._font(size)
        left, top, right, bottom = font.getbbox(text)
        w, h = math.ceil(right - left) + 2, math.ceil(bottom - top) + 2
        for x, y in spots:
            left_x = min(max(round(x - w / 2), 0), self.image.width - w)  # a spot over the edge moves into the picture
            top_y = min(max(round(y - h / 2), 0), self.image.height - h)
            box = (left_x, top_y, left_x + w, top_y + h)
            if box[0] < 0 or box[1] < 0:  # the text is larger than the picture
                continue
            if any(box[0] < o[2] and o[0] < box[2] and box[1] < o[3] and o[1] < box[3] for o in self.taken):
                continue
            self.draw.rectangle(box, fill=_WHITE)
            self.draw.text((box[0] + 1 - left, box[1] + 1 - top), text, font=font, fill=colour)
            self.taken.append(box)
            return True
        return False


def _dashed(draw: Any, a: Point, b: Point, colour: tuple[int, int, int], width: int, dash: float = 7.0) -> None:
    length = math.dist(a, b)
    for k in range(int(length / (2 * dash)) + 1):
        t0, t1 = 2 * k * dash / max(length, 1e-9), min((2 * k + 1) * dash / max(length, 1e-9), 1.0)
        draw.line([(a[0] + (b[0] - a[0]) * t0, a[1] + (b[1] - a[1]) * t0), (a[0] + (b[0] - a[0]) * t1, a[1] + (b[1] - a[1]) * t1)],
                  fill=colour, width=width)


def _draw_line(canvas: Any, draw: Any, a: Point, b: Point, colour: tuple[int, int, int], width: int, dashed: bool = False) -> None:
    seen = view._clipped(canvas.px(a), canvas.px(b), canvas.w, canvas.h)
    if seen is None:
        return
    if dashed:
        _dashed(draw, seen[0], seen[1], colour, width)
    else:
        draw.line(list(seen), fill=colour, width=width)


def _step(scale: float) -> float:
    return next((s for s in _GRID_STEPS if s * scale >= 48), _GRID_STEPS[-1])


def _ticks(low: float, high: float, step: float) -> list[float]:
    return [round(k * step, 6) for k in range(math.ceil(low / step - 1e-9), math.floor(high / step + 1e-9) + 1)]


def _picture(scene: _Scene, side: str, box: Box, dpi: int, lines: list[ratsnest.Line], kinds: dict[str, str], marks: _Marks,
             moved: dict[str, Point | None], capacitor_lines: dict[int, int], drawn: set[int]) -> tuple[bytes, dict[str, Any]]:
    """``drawn`` gets the ``id`` of every entry of ``marks`` that is in this picture."""
    unwritten: list[str] = []  # distances that found no room
    canvas = view._Canvas(box, dpi)
    draw = ImageDraw.Draw(canvas.image)
    step = _step(canvas.scale)
    for x in _ticks(box[0], box[2], step):
        draw.line([canvas.px((x, box[1])), canvas.px((x, box[3]))], fill=_GRID)
    for y in _ticks(box[1], box[3], step):
        draw.line([canvas.px((box[0], y)), canvas.px((box[2], y))], fill=_GRID)
    for ring, sides in scene.keepouts:
        if side in sides:
            canvas.fill([("poly", ring)], _KEEPOUT, 0.15)
            for a, b in zip(ring, ring[1:], strict=False):
                _draw_line(canvas, draw, a, b, _KEEPOUT, 2, dashed=True)
    for ring in scene.outline:
        for a, b in zip(ring, ring[1:], strict=False):
            _draw_line(canvas, draw, a, b, _EDGE, 2)

    shown = [p for p in scene.parts if p.box is not None and (p.side == side or any(_on_side(scene.pads[i], side) for i in p.pads) or side in p.yards)]
    for pad in scene.pads:
        if shapes := pad.shapes.get(side):
            canvas.fill(shapes, _PADS[side], 0.9, edge=view._darker(_PADS[side]))
        if pad.hole:
            canvas.fill(pad.hole, _WHITE, edge=_YARD)
    for part in scene.parts:
        for ring in part.yards.get(side, []):
            for a, b in zip(ring, ring[1:], strict=False):
                _draw_line(canvas, draw, a, b, _YARD, 1)
    by_reference = {p.reference: p for p in shown}
    for pair in marks.overlaps:
        a, b = (by_reference.get(r) for r in pair["between"])
        if a is None or b is None:
            continue
        for ring in _overlap_rings(a, b, side):
            canvas.fill([("poly", ring)], _RED, 0.4, edge=_RED)

    for line in sorted(lines, key=lambda ln: kinds[ln.net] == "power"):
        a, b = scene.pads[line.a], scene.pads[line.b]
        if _on_side(a, side) or _on_side(b, side):
            _draw_line(canvas, draw, line.at_a, line.at_b, _net_colour(line.net, kinds[line.net]), 2,
                       dashed=not (_on_side(a, side) and _on_side(b, side)))
    lined: set[int] = set()
    for i, j in capacitor_lines.items():
        a, b = scene.pads[i], scene.pads[j]
        if (_on_side(a, side) or _on_side(b, side)) and view._clipped(canvas.px(a.at), canvas.px(b.at), canvas.w, canvas.h) is not None:
            _draw_line(canvas, draw, a.at, b.at, _CAPACITOR_LINE, 1)
            lined.add(i)
    for part in shown:
        for i in part.pads:
            pad = scene.pads[i]
            if pad.number in ("1", "A1") and side in pad.shapes:
                x, y = canvas.px(pad.at)
                draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill=_INK, outline=_WHITE)

    labels = _Labels(canvas.image)
    for row in (*marks.capacitors, *marks.passives):
        if lined & set(row.get("_thin", ())):
            drawn.add(id(row))
    for row in marks.pads:
        for i in row["_pads"]:
            pad = scene.pads[i]
            x, y = canvas.px(pad.at)
            if not (_on_side(pad, side) and 0 <= x <= canvas.w and 0 <= y <= canvas.h):
                continue
            draw.ellipse((x - 9, y - 9, x + 9, y + 9), outline=_RED, width=3)
            drawn.add(id(row))
            spots = [(x + dx, y + dy) for dy in (-18, 18, -34, 34, -50, 50) for dx in (0, -60, 60)]
            if not labels.put(row["_label"], spots, _RED, 13):
                unwritten.append(row["_label"])
    for row in marks.passives:
        if "_ends" not in row:
            continue
        a, b = (scene.pads[i] for i in row["_ends"])
        if not (_on_side(a, side) or _on_side(b, side)):
            continue
        seen = view._clipped(canvas.px(a.at), canvas.px(b.at), canvas.w, canvas.h)
        if seen is None:
            continue
        _draw_line(canvas, draw, a.at, b.at, _RED, 3, dashed=not (_on_side(a, side) and _on_side(b, side)))
        drawn.add(id(row))
        (ax, ay), (bx, by) = seen
        spots = [(ax + (bx - ax) * t, ay + (by - ay) * t + off) for off in (0, -14, 14) for t in (0.5, 0.35, 0.65, 0.2, 0.8)]
        if not labels.put(row["_label"], spots, _RED, 13):
            unwritten.append(row["_label"])

    no_room: list[str] = []
    for part in sorted(shown, key=lambda p: (not p.pads, p.reference)):  # a logo gives up the middle to a part with pads
        x0, y0, x1, y1 = part.box  # type: ignore[misc]
        if x1 < box[0] or x0 > box[2] or y1 < box[1] or y0 > box[3] or not (part.side == side or side in part.yards):
            continue
        if part.reference in moved:
            draw.rectangle([*canvas.px((x0, y0)), *canvas.px((x1, y1))], outline=_MOVED, width=3)
            if (was := moved[part.reference]) is not None:
                _draw_line(canvas, draw, was, part.at, _MOVED, 1, dashed=True)
                x, y = canvas.px(was)  # a cross where it stood: the line from there is no connection
                draw.line([(x - 5, y - 5), (x + 5, y + 5)], fill=_MOVED, width=3)
                draw.line([(x - 5, y + 5), (x + 5, y - 5)], fill=_MOVED, width=3)
        if not part.reference:
            continue
        (left, top), (right, bottom) = canvas.px((x0, y0)), canvas.px((x1, y1))
        cx, cy = (left + right) / 2, (top + bottom) / 2
        spots = [(cx, cy), (cx, top - 8), (cx, bottom + 8), (left - 16, cy), (right + 16, cy)]
        # a part whose middle lies outside this region or tile is named in the picture that holds its middle
        middle_here = 0 <= cx <= canvas.w and 0 <= cy <= canvas.h
        if not labels.put(part.reference, spots, _INK, 12) and middle_here:
            no_room.append(part.reference)

    strip_width = max(_LEFT + canvas.w + 10, _MIN_WIDTH)
    out = Image.new("RGB", (strip_width, _TOP + canvas.h + _STRIP_PX), _WHITE)
    out.paste(canvas.image, (_LEFT, _TOP))
    draw = ImageDraw.Draw(out)
    font = view._font(11)
    for x in _ticks(box[0], box[2], step):
        px = _LEFT + canvas.px((x, box[1]))[0]
        draw.line([(px, _TOP - 4), (px, _TOP)], fill=_INK)
        draw.text((px - font.getlength(f"{x:g}") / 2, 3), f"{x:g}", font=font, fill=_INK)
    for y in _ticks(box[1], box[3], step):
        py = _TOP + canvas.px((box[0], y))[1]
        draw.line([(_LEFT - 4, py), (_LEFT, py)], fill=_INK)
        draw.text((_LEFT - 7 - font.getlength(f"{y:g}"), py - 6), f"{y:g}", font=font, fill=_INK)
    top = _TOP + canvas.h + 4
    draw.rectangle((0, top, strip_width, out.height), fill=(255, 248, 205))
    font = view._font(13)
    draw.text((6, top + 2), f"{side.upper()} side. {_STRIP}", font=font, fill=_INK)
    draw.text((6, top + 20), "lines: orange supply, other colours signals (dashed: one end on the other side); ground left out unless asked",
              font=font, fill=_INK)
    draw.text((6, top + 38), "red: ring = supply pad, no judged capacitor near; line = passive far; area = courtyards overlap. black dot: pin 1",
              font=font, fill=_INK)
    draw.text((6, top + 56), _LEGEND_CAPACITORS,
              font=font, fill=_INK)
    data = io.BytesIO()
    out.save(data, format="PNG")
    return data.getvalue(), {"side": side, "region_mm": [round(v, 4) for v in box], "width_px": out.width, "height_px": out.height,
                             "region_origin_px": [_LEFT, _TOP], "px_per_mm": round(canvas.scale, 4), "grid_mm": step, "dpi": dpi,
                             "no_room_for_reference": no_room, "no_room_for_distance": unwritten}


# --- the call --------------------------------------------------------------------------------------------------------


def _load(path: Path, tree: Any = None) -> tuple[Any, _Scene] | dict[str, Any]:
    if not path.is_file() or path.suffix != ".kicad_pcb":
        return _refuse("file_not_found", f"board not found: {path}")
    try:
        root = write_layer.load(path) if tree is None else tree
        frame = board_frame.fields(root, "board-local")
        if frame["origin_mm"] is None:  # place_footprints refuses such a board too
            return _refuse("outline_unknown", f"board-local positions are not known for {path.name}: {frame['origin_problem']}")
        scene = read_scene(root, tuple(frame["origin_mm"]))
    except Exception as exc:  # noqa: BLE001 - an unreadable board is refused, never an empty picture
        return _refuse("board_unreadable", f"{path.name} could not be read: {type(exc).__name__}: {exc}")
    if scene.box is None:
        return _refuse("nothing_to_draw", f"{path.name} has no outline and no footprint that could be read", not_read=scene.unread)
    return root, scene


def _moves(new: _Scene, old: _Scene) -> tuple[list[dict], list[str], list[str], list[str]]:
    """``(moved rows, added, removed, references that cannot be paired)`` from ``old`` to ``new``."""
    def unique(scene: _Scene) -> tuple[dict[str, _Part], set[str]]:
        names = [p.reference for p in scene.parts]
        shared = {n for n in names if not n or names.count(n) > 1}
        return {p.reference: p for p in scene.parts if p.reference not in shared}, shared

    (here, shared_here), (there, shared_there) = unique(new), unique(old)
    shared = shared_here | shared_there
    moved = []
    for ref in sorted((here.keys() & there.keys()) - shared):
        a, b = there[ref], here[ref]
        turned = abs((a.angle - b.angle + 180) % 360 - 180) > _MOVE_MM
        if math.dist(a.at, b.at) > _MOVE_MM or turned or a.side != b.side:
            moved.append({"reference": ref, "from": {"x": round(a.at[0], 4), "y": round(a.at[1], 4), "rotation": a.angle, "side": a.side},
                          "to": {"x": round(b.at[0], 4), "y": round(b.at[1], 4), "rotation": b.angle, "side": b.side}})
    return moved, sorted(here.keys() - there.keys() - shared), sorted(there.keys() - here.keys() - shared), sorted(r or "(none)" for r in shared)


def _netlist(scene: _Scene) -> set[tuple[str, str, str]]:
    return {(scene.parts[p.part].reference, p.number, p.net) for p in scene.pads if p.net and not p.net.startswith("unconnected-(")}


def _strings(value: Any) -> bool:
    return value is None or (isinstance(value, list) and bool(value) and all(isinstance(v, str) and v for v in value))


def _summary(versions: list[dict], images: list[dict], not_drawn: list[dict], problems: list[str]) -> str:
    """The first line of the answer: whether the pictures are whole, and what is missing."""
    lacking = []
    if not_drawn:
        lacking.append(f"{len(not_drawn)} picture(s)")
    if count := sum(len(v["not_read"]) for v in versions):
        lacking.append(f"{count} item(s) that could not be read")
    if count := sum(v["pin_1_not_marked_count"] for v in versions):
        lacking.append(f"the pin 1 mark of {count} footprint(s)")
    for key, what in (("no_room_for_reference_count", "reference(s)"), ("no_room_for_distance_count", "distance(s)")):
        if count := sum(image[key] for image in images):
            lacking.append(f"{count} {what} without room (take regions or tile_mm)")
    picture = f"The pictures lack {', '.join(lacking)}." if lacking else "The pictures are good to use."
    bare = len(versions[0]["not_judged"].get(_BARE, []))  # of the board drawn, not added to the one compared
    if bare:
        picture += f" {bare} supply pad(s) have no capacitor to measure and no mark (see not_judged)."
    unjudged = sorted({check for v in versions for check in v["not_judged"] if check != _BARE})
    if unjudged:
        picture += f" Red marks may be missing: {', '.join(unjudged)} did not judge everything (see not_judged)."
    if compare := [p for p in problems if "compare" in p or "paired" in p]:
        picture += f" {'; '.join(compare)}."
    return picture


def render_board_placement(pcb_path: str, output_dir: str, *, sides: Any = None, nets: Any = None, parts: Any = None,
                           include_ground: bool = False, power_nets: Any = None, regions: Any = None, tile_mm: Any = None,
                           tile_overlap_mm: Any = None, dpi: Any = None, compare_to: str | None = None, detail: bool = False,
                           proposed_root: Any = None) -> dict[str, Any]:
    """Read-only for the board. ``proposed_root``: the tree of ``pcb_path`` with a pending proposal posed in memory; it is then
    drawn and compared with the board as it is (or ``compare_to``)."""
    for name, value in (("nets", nets), ("parts", parts), ("power_nets", power_nets)):
        if not _strings(value):
            return _refuse("invalid_spec", f"{name} must be a non-empty list of names, or omitted")
    if sides is not None and (not isinstance(sides, list) or not sides or any(s not in SIDES for s in sides)):
        return _refuse("invalid_spec", f"sides must be a non-empty list of {list(SIDES)}; got {sides!r}")
    if not isinstance(include_ground, bool) or not isinstance(detail, bool):
        return _refuse("invalid_spec", "include_ground and detail must be true or false")
    tiled = tile_mm is not None
    if tiled and regions is not None:
        return _refuse("invalid_spec", "give regions or tile_mm, not both: tiles always cover the whole board")
    if not tiled and tile_overlap_mm is not None:
        return _refuse("invalid_spec", "tile_overlap_mm needs tile_mm")
    if isinstance(dpi, str) and dpi != "auto":
        return _refuse("invalid_spec", f'dpi must be an integer from {DPI_MIN} to {view.DPI_MAX} or "auto"; got {dpi!r}')
    auto = dpi is None or dpi == "auto"
    boxes = read_regions([[0, 0, 1, 1]] if regions is None else regions, view.DPI_DEFAULT if auto else dpi, view.DPI_MAX)
    if isinstance(boxes, dict):
        return boxes
    size = view._tile_size(tile_mm, view.DEFAULT_TILE_OVERLAP_MM if tile_overlap_mm is None else tile_overlap_mm) if tiled else None
    if isinstance(size, str):
        return _refuse("invalid_spec", size)

    path = Path(pcb_path)
    if proposed_root is not None:
        versions = [("proposal", path, proposed_root), ("compare", Path(compare_to), None) if compare_to else ("before", path, None)]
    else:
        versions = [("", path, None), *([("compare", Path(compare_to), None)] if compare_to is not None else [])]
    loaded = []
    for label, file, tree in versions:
        found = _load(file, tree)
        if isinstance(found, dict):
            return found
        loaded.append((label, file, *found))
    scenes = [scene for *_, scene in loaded]
    for name, patterns, known in (("nets", nets, {n for s in scenes for n in _nets(s)}),
                                  ("parts", parts, {p.reference for s in scenes for p in s.parts})):
        if unknown := [p for p in patterns or [] if not any(_matches(k, [p]) for k in known)]:
            return _refuse("invalid_spec", f"{name}: nothing on the board matches {unknown}")

    whole = _hull([p for s in scenes for p in ((s.box[0], s.box[1]), (s.box[2], s.box[3]))])  # type: ignore[index]
    assert whole is not None
    margin = (whole[0] - view._MARGIN_MM, whole[1] - view._MARGIN_MM, whole[2] + view._MARGIN_MM, whole[3] + view._MARGIN_MM)
    tile_names: list[str] = []
    tiles: dict[str, Any] = {}
    chosen = [s for s in SIDES if s in sides] if sides else [
        s for s in SIDES if any(p.side == s or s in p.yards for scene in scenes for p in scene.parts)] or ["front"]
    if size is not None:
        laid = view._tiles(margin, size, view.DEFAULT_TILE_OVERLAP_MM if tile_overlap_mm is None else tile_overlap_mm)
        many = (laid if isinstance(laid, int) else len(laid[0])) * len(chosen) * len(loaded)
        if isinstance(laid, int) or many > view.MAX_TILE_PICTURES:
            return _refuse("too_many_tiles", f"more than {view.MAX_TILE_PICTURES} pictures: take a larger tile_mm", board_box_mm=list(whole))
        tile_names, boxes, tiles = [n for n, _ in laid[0]], [b for _, b in laid[0]], laid[1]
    elif regions is None:
        boxes = [margin]
    for k, box in enumerate(boxes):
        if box[0] >= whole[2] or box[2] <= whole[0] or box[1] >= whole[3] or box[3] <= whole[1]:
            return _refuse("region_outside_board", f"region {k} {list(box)} mm (board-local) does not touch the board {list(whole)} mm",
                           board_box_mm=list(whole))
    dpis = [view._auto_dpi(box) if auto else dpi for box in boxes]
    if tiled:
        dpis = [min(dpis)] * len(boxes)
    if max((b[2] - b[0]) * (b[3] - b[1]) * (d / 25.4) ** 2 for b, d in zip(boxes, dpis, strict=True)) > MAX_PIXELS:
        return _refuse("region_too_large", f"a picture would be more than {MAX_PIXELS // 10**6} million pixels: give regions, tiles or a lower dpi",
                       board_box_mm=list(whole))

    old_to_new = _moves(scenes[0], scenes[1]) if len(scenes) > 1 else None
    versions_out = []
    images: list[dict[str, Any]] = []
    not_drawn: list[dict[str, Any]] = []
    out_dir = Path(output_dir)
    for label, file, root, scene in loaded:
        lines, counted, kinds, left_out = _connections(scene, nets, parts, include_ground, set(power_nets or []))
        marks = _marks(file, root, scene, power_nets)
        capacitor_lines = _capacitor_lines(scene, set(power_nets or []))
        if parts is not None or nets is not None:
            # the marks follow the choice: a part, or a pad on a chosen net, is in it
            def picked(refs: tuple[str, ...], scene: _Scene = scene) -> bool:
                of_part = parts is None or any(_matches(ref, parts) for ref in refs)
                of_net = nets is None or any(_matches(pad.net, nets) for pad in scene.pads if scene.parts[pad.part].reference in refs)
                return of_part and of_net

            def of_row(row: dict) -> bool:
                if "pad" in row:
                    return (parts is None or any(_matches(ref, parts) for ref in (row["pad"].rpartition(".")[0], row["nearest_judged_capacitor"]))) and (
                        nets is None or _matches(row["net"], nets))
                return picked((row.get("capacitor") or row.get("passive"),))

            marks.pads = [r for r in marks.pads if of_row(r)]
            marks.capacitors = [r for r in marks.capacitors if of_row(r)]
            marks.passives = [r for r in marks.passives if of_row(r)]
            marks.no_line = [r for r in marks.no_line if of_row(r)]
            marks.overlaps = [pair for pair in marks.overlaps if any(picked((ref,)) for ref in pair["between"])]
            capacitor_lines = {i: j for i, j in capacitor_lines.items() if picked((scene.parts[scene.pads[i].part].reference,))}
        drawn: set[int] = set()
        moved: dict[str, Point | None] = {}
        if old_to_new is not None:
            for row in old_to_new[0]:
                was = row["from"] if label in ("proposal", "") else None
                moved[row["reference"]] = (was["x"], was["y"]) if was else None
        for k, (box, at) in enumerate(zip(boxes, dpis, strict=True)):
            for side in chosen:
                name = f"{path.stem}-placement-{side}-{'-'.join(f'{round(v, 4)}' for v in box)}-{at}dpi{'-' + label if label else ''}.png"
                target = out_dir / name
                where = {"side": side, **({"version": label} if label else {}), **({"tile": tile_names[k]} if tiled else {})}
                try:
                    seen: set[int] = set()
                    data, info = _picture(scene, side, box, at, lines, kinds, marks, moved, capacitor_lines, seen)
                    out_dir.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                    drawn |= seen  # only what is in a written picture counts as shown
                except Exception as exc:  # noqa: BLE001 - a picture that fails is named, the others are drawn
                    not_drawn.append({**where, "region_mm": list(box), "reason": f"{type(exc).__name__}: {exc}"})
                    continue
                no_room, unwritten = info.pop("no_room_for_reference"), info.pop("no_room_for_distance")
                images.append({"png": str(target), **where, **info, **output_detail.listing("no_room_for_reference", no_room, detail),
                               **output_detail.listing("no_room_for_distance", unwritten, detail)})
        for listed in (marks.pads, marks.capacitors, marks.passives):
            marks.no_line += [{**row, "reason": "in no picture of this call (sides, regions, tiles or a picture that failed)"}
                              for row in listed if id(row) not in drawn]
            listed[:] = [row for row in listed if id(row) in drawn]
        versions_out.append({
            "version": label or "board", "file": str(file), "numbers": ratsnest.figures(counted),
            "ground_left_out": left_out,
            "attention": {**output_detail.listing("supply_pads_without_near_capacitor", _public(marks.pads), detail),
                          **output_detail.listing("far_capacitors", _public(marks.capacitors), detail),
                          **output_detail.listing("far_passives", _public(marks.passives), detail),
                          **output_detail.listing("no_line", _public(marks.no_line), detail),
                          **output_detail.listing("overlapping_courtyards", marks.overlaps, detail)},
            "not_judged": marks.gaps,
            "not_read": scene.unread,
            **output_detail.listing("without_courtyard", scene.no_courtyard, detail),
            **output_detail.listing("pin_1_not_marked", scene.no_pin_1, detail),
            **output_detail.listing("pads_drawn_as_box", scene.boxed, detail),
        })

    first = versions_out[0]
    result: dict[str, Any] = {
        "status": "ok", "ok": True, "authoritative": False, "images": images, "frame": "board-local, as place_footprints takes it",
        "origin_mm": list(scenes[0].origin), "board_box_mm": [round(v, 4) for v in whole],
        **{k: v for k, v in first.items() if k not in ("version", "file")}, "note": NOTE}
    if tiled:
        result["tiles"] = {**tiles, "pictures": len(images)}
    problems = []
    if old_to_new is not None:
        other = versions_out[1]
        moved_rows, added, removed, unpaired = old_to_new
        # a proposal is drawn as the new state; compare_to is the other board, whichever is older
        difference = {key: round(first["numbers"][key] - other["numbers"][key], 3) for key in ("crossings", "length_mm")}
        differs = sorted({f"{r}.{n}" for r, n, _ in _netlist(scenes[0]) ^ _netlist(scenes[1])})
        result["compare"] = {
            "to": other, "difference": difference, "difference_is": "this minus the other: below zero is fewer crossings, shorter lines",
            **output_detail.listing("moved", moved_rows, detail), **output_detail.listing("added", added, detail),
            **output_detail.listing("removed", removed, detail), "not_paired": unpaired,
            **output_detail.listing("pads_with_other_nets", differs, detail)}
        if differs:
            problems.append("the two boards do not connect the same pads, so their numbers do not compare the placement alone")
        if unpaired:
            problems.append("footprints without a unique reference are not paired: see compare.not_paired")
    for one in versions_out:
        of = f" ({one['version']})" if one["version"] != "board" else ""
        if one["not_read"]:
            problems.append(f"{len(one['not_read'])} item(s) could not be read and may be missing in picture and numbers{of}: see not_read")
        if one["not_judged"]:
            problems.append(f"not everything was judged{of}, so no red mark proves nothing there: see not_judged")
        if one["pin_1_not_marked_count"]:
            problems.append(f"pin 1 is not known for some footprints{of}: see pin_1_not_marked")
    for key, what in (("no_room_for_reference", "references"), ("no_room_for_distance", "distances")):
        if any(image[f"{key}_count"] for image in images):
            problems.append(f"{what} found no room in a picture, see {key} of images: take regions, tile_mm or a higher dpi")
    if not_drawn:
        result["not_drawn"] = not_drawn
        problems.append(f"{len(not_drawn)} picture(s) are missing: see not_drawn")
    if problems:
        result |= {"status": "incomplete", "ok": False, "code": "incomplete", "reason": "; ".join(problems)}
    return {"summary": _summary(versions_out, images, not_drawn, problems), **result}
