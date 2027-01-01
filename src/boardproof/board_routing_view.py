"""render_board_routing (GitHub issue 635): the routing of a board without its pours, as PNGs.

``render_board_region`` crops KiCad's own plot, where the pours lie over doubled tracks and small steps. This view is
drawn here, with Pillow, from the raw tokens of the file (hard rule 2): tracks and arcs half transparent, so that two on
top of each other look darker, a dot at every track end, pads, vias with their holes, and net names.

What each reader gives: tracks, arcs and vias come from the top-level nodes, pads from ``raw_geometry.pad_drawing`` (every
shape and padstack layer it proves; a form it does not prove is drawn as the box that holds it, and named), layers from
``raw_geometry.board_copper_layers``. Via layers as KiCad's parser and ``pcbnew`` 10.0.9 have them: a through via is on every
copper layer whatever its ``(layers ...)`` says; a ``blind``, ``buried`` or ``micro`` one from the first to the second named
layer, in either order; a ``(padstack ...)`` has a size per layer, and an inner layer without one has the via's own.

Nothing is left out silently: an item that cannot be read makes the result ``incomplete`` and is listed with its reason, and so
does a token that KiCad 10's parser does not take on the board, in a footprint, a track, an arc or a via (not looked for inside a
pad, a zone or a via's padstack); pours, copper graphics and texts are counted.
With ``plan`` (issue 925) the picture is one to plan tracks on: pad names, a millimetre grid in the board-local frame of
``add_traces`` and the open connections of one ``kicad-cli`` DRC on a scratch copy.
With ``tile_mm`` (issue 690) the whole board is drawn in overlapping tiles of one size: ``_tiles`` lays them from edge to edge of the
board box and its margin, the answer lists every tile with its region, and one that could not be drawn or written is named.

A token is read as a direct child only: a ``(backdrill ...)`` has ``(size)`` and ``(layers)`` of its own. The strip under each picture says that the pours are not shown.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from boardproof import copper_path_check as cp
from boardproof import open_connections, output_detail, write_layer
from boardproof import raw_geometry as rg
from boardproof.board_region import _refuse, read_regions
from boardproof.render_region import DPI_MIN, MAX_PIXELS, png_size
from boardproof.schematic_readability import _ESCAPES

Point = tuple[float, float]
Box = tuple[float, float, float, float]
Colour = tuple[int, int, int]

DPI_MAX = 2400  # drawn from the file's own figures, so a small step can be enlarged as far as the pixel limit goes
NOTE = ("The routing only: the pours (zones) are NOT shown, so a gap in the picture does not show a missing connection. For "
        "looking, never evidence: it is no check and no verdict. pcb_run_drc lists problems; only verify_board gives a verdict on the board.")
_STRIP = "Pours NOT shown: a gap proves nothing. No check, no verdict."

# KiCad's default theme (builtin_color_themes.h): F.Cu, B.Cu, In1 to In12; from In13 on it repeats In5 to In8 and In10 to In12.
_FRONT, _BACK = (200, 52, 52), (77, 127, 196)
_INNER: tuple[Colour, ...] = ((127, 200, 127), (206, 125, 44), (79, 203, 203), (219, 98, 139), (167, 165, 198), (40, 204, 217), (232, 178, 167),
                              (242, 237, 161), (141, 203, 129), (237, 124, 51), (91, 195, 235), (247, 111, 142))  # fmt: skip
_REPEAT = (5, 6, 7, 8, 10, 11, 12)
_THROUGH, _EDGE, _WHITE, _INK = (150, 150, 150), (60, 60, 60), (255, 255, 255), (20, 20, 20)
_GRID, _OPEN = (215, 215, 215), (0, 150, 0)
_OLD = (200, 0, 160)  # the old place of a moved pad in a plan picture
_TRACK_ALPHA, _PAD_ALPHA = 0.5, 0.3
_MARGIN_MM = 1.0  # round the whole board
_ARC_SAG_MM = 0.001
_STRIP_MIN_PX = 480  # a narrow picture gets a grey field beside it, so that the strip can be read
_FONT_PX = 12
_LABEL_TRIES = 8  # longest pieces of a net tried for its name
_MASK_PIXELS = 4_000_000
DPI_DEFAULT = 300
AUTO_LONG_SIDE_PX = 2000  # dpi "auto": the longer side of a region, between DPI_DEFAULT and DPI_MAX
DEFAULT_TILE_OVERLAP_MM = 2.0
MAX_TILE_PICTURES = 200


@dataclasses.dataclass
class _Track:
    kind: str
    net: str
    layer: str
    points: list[Point]
    width: float


@dataclasses.dataclass
class _Copper:
    """A pad or via: per layer the shapes ``("poly", points)`` or ``("line", points, width)``. ``maybe``: layers whose ring
    KiCad may leave off (drawn as its outline). ``split``: the two end layers of a via that is not a through via."""

    kind: str
    net: str
    at: Point
    shapes: dict[str, list[tuple]]
    maybe: set[str]
    hole: list[tuple]
    hole_layers: set[str]
    through: bool
    split: tuple[str, str] | None = None
    pin: tuple[str, str] | None = None  # (reference, pad number) of a pad


@dataclasses.dataclass
class _Plan:
    """What ``plan`` adds: the board-local origin of ``add_traces`` and the open links as KiCad reports them (page mm)."""

    origin: Point
    links: list[tuple[Point, Point]] | None  # None: not asked for
    planned: list[_Track] = dataclasses.field(default_factory=list)  # tracks of a dry run, outlined
    marked: list[list[Point]] = dataclasses.field(default_factory=list)  # closed rings: where moved pads were


@dataclasses.dataclass
class _Board:
    layers: list[str]
    tracks: list[_Track]
    copper: list[_Copper]
    outline: list[list[Point]]
    zones: list[set[str]]
    graphics: list[tuple[str, set[str]]]
    not_read: list[dict[str, str]]
    boxed: list[str]
    outline_problems: list[str]
    box: Box | None


def _colour(layer: str) -> Colour:
    """The colour KiCad's default theme gives a copper layer."""
    if layer in ("F.Cu", "B.Cu"):
        return _FRONT if layer == "F.Cu" else _BACK
    n = int(layer[2:-3])
    return _INNER[(n if n <= 12 else _REPEAT[(n - 13) % 7]) - 1]


# --- reading -----------------------------------------------------------------------------------------------------------


def _disc(at: Point, diameter: float) -> list[tuple]:
    return [("line", [at], diameter)]


_COMMON = frozenset(("net", "uuid", "tstamp", "status", "locked"))
_TRACK_TOKENS = _COMMON | {"start", "end", "width", "layer", "layers", "solder_mask_margin"}
_VIA_TOKENS = _COMMON | {
    "at", "size", "drill", "layers", "remove_unused_layers", "keep_end_layers", "start_end_only", "zone_layer_connections", "padstack", "teardrops",
    "tenting", "covering", "plugging", "filling", "capping", "free", "backdrill", "tertiary_drill", "front_post_machining", "back_post_machining"}  # fmt: skip


def _point(node: Any, name: str) -> Point:
    return rg._pair(rg._one(node, name), name)


def _length(node: Any, name: str) -> float:
    child = rg._one(node, name)
    if child is None or not child.values:
        raise rg.RawGeometryError(f"it has no ({name} ...)")
    if (value := rg.num(child.values[0], f"({name})")) <= 0:
        raise rg.RawGeometryError(f"its ({name} {value:g}) is not above zero")
    return value


def _names_in(node: Any, name: str) -> list[str]:
    child = rg._one(node, name)
    return [str(v) for v in child.values] if child is not None else []


def _net(node: Any, table: dict[int, str]) -> str:
    rg._one(node, "net")  # refuses a repeated one
    return rg.net_name(node, table)


def _track(node: Any, table: dict[int, str], layers: list[str]) -> _Track:
    rg._only(node, _TRACK_TOKENS | {"mid"} if node.name == "arc" else _TRACK_TOKENS, "tokens, which this view does not know")
    named = _names_in(node, "layer") + _names_in(node, "layers")  # (layers "F.Cu" "F.Mask"): with a solder mask opening
    copper = [name for name in named if name in layers]
    if len(copper) != 1 or any(name.endswith(".Cu") and name not in layers for name in named):
        raise rg.RawGeometryError(f"its layers {named} do not name one copper layer of the board")
    points = [_point(node, "start"), _point(node, "end")]
    if node.name == "arc":
        start, mid, end = points[0], _point(node, "mid"), points[1]
        points = cp.arc_points(start, mid, end, _ARC_SAG_MM)
        if len({start, mid, end}) < 3 or (len(points) == 2 and math.dist(start, mid) + math.dist(mid, end) > math.dist(start, end) + 1e-6):
            raise rg.RawGeometryError(f"its points {start}, {mid}, {end} are not three points along an arc")
    return _Track(node.name, _net(node, table), copper[0], points, _length(node, "width"))


def _via(node: Any, table: dict[int, str], layers: list[str]) -> _Copper:
    rg._only(node, _VIA_TOKENS, "tokens, which this view does not know")
    words = {str(c.value) for c in node.children if c.is_atom}
    if unknown := sorted(words - {"blind", "buried", "micro", "locked"}):
        raise rg.RawGeometryError(f"a via of an unknown type: {unknown}")
    at, size, drill = _point(node, "at"), _length(node, "size"), _length(node, "drill")
    split = None
    span = layers
    if words & {"blind", "buried", "micro"}:
        ends = _names_in(node, "layers")
        if len(ends) != 2 or any(e not in layers for e in ends):
            raise rg.RawGeometryError(f"its layers {ends} are not two copper layers of the board")
        first, last = sorted(layers.index(e) for e in ends)
        span, split = layers[first : last + 1], (layers[first], layers[last])
    sizes = _via_sizes(node, size, layers)
    return _Copper("via", _net(node, table), at, {name: _disc(at, sizes[name]) for name in span},
                   _loose_rings(node, span), _disc(at, drill), set(span), split is None, split)


def _via_sizes(node: Any, size: float, layers: list[str]) -> dict[str, float]:
    stack = rg._one(node, "padstack")
    if stack is None:
        return dict.fromkeys(layers, size)
    kind = " ".join(_names_in(stack, "mode"))
    if kind not in ("front_inner_back", "custom"):
        raise rg.RawGeometryError(f"its padstack (mode {kind or '(none)'!r}) is not one that is read")
    own = {str(entry.values[0]): _length(entry, "size") for entry in stack.children if not entry.is_atom and entry.name == "layer"}
    if unknown := sorted(set(own) - ({"Inner", "B.Cu"} if kind == "front_inner_back" else set(layers) - {"F.Cu"})):
        raise rg.RawGeometryError(f"its {kind} padstack holds the layers {unknown}")
    return {name: own.get("Inner" if kind == "front_inner_back" and name not in ("F.Cu", "B.Cu") else name, size) for name in layers}


def _loose_rings(node: Any, span: list[str]) -> set[str]:
    """The layers on which KiCad flashes the ring of this pad or via only where something connects."""
    def flag(name: str) -> bool:
        return rg._yes_no(node, name, node.name)

    ends_only = flag("start_end_only")
    if not flag("remove_unused_layers") and not ends_only:
        return set()
    ends = {span[0], span[-1]} if ends_only or flag("keep_end_layers") else set()
    return set(span) - ends - set(_names_in(node, "zone_layer_connections"))


def _pad(node: Any, pad: rg.PadGeometry, net: str, layers: list[str], what: str, board: _Board) -> _Copper:
    plain = dataclasses.replace(pad.whole(), remove_unused_layers=False)  # the ring of such a layer is drawn as an outline; backdrills are not shown
    shapes: dict[str, list[tuple]] = {}
    reasons: dict[str, list[str]] = {}
    for layer in layers:
        if not pad.carries_copper or not pad.may_be_on(layer):
            continue
        try:
            sure, hold, exact = cp.pad_items(plain, layer, what)
        except rg.RawGeometryError as exc:
            reasons.setdefault(str(exc), []).append(layer)
            continue
        shapes[layer] = sure if exact else hold
        if not exact and what not in board.boxed:
            board.boxed.append(what)
    for reason, on in reasons.items():
        board.not_read.append({"item": what, "reason": f"not drawn on {', '.join(on)}: {reason}"})
    hole: list[tuple] = []
    if (drill := rg._one(node, "drill")) is not None:
        sizes = [float(v) for v in rg.drill_atoms(drill) if not isinstance(v, str)]
        if sizes:
            w, h = sizes[0], sizes[1] if len(sizes) > 1 else sizes[0]
            dx, dy = max(w - h, 0.0) / 2, max(h - w, 0.0) / 2
            hole = [("line", [rg.place(pad.at_mm, pad.angle_deg, (-dx, -dy)), rg.place(pad.at_mm, pad.angle_deg, (dx, dy))], min(w, h))]
    plated, on = pad.kind == "thru_hole", list(shapes)
    loose = _loose_rings(node, layers) & set(shapes) if plated else set()  # PAD::FlashLayer: of plated pads only
    return _Copper("pad", net, pad.at_mm, shapes, loose, hole, set(layers), plated, None if plated or len(on) < 2 else (on[0], on[-1]))


def _outline_points(item: rg.OutlineItem) -> list[Point]:
    p = item.points
    if item.kind == "line":
        return list(p)
    if item.kind == "arc":
        return cp.arc_points(p[0], p[1], p[2], _ARC_SAG_MM)
    if item.kind == "circle":
        r = math.dist(p[0], p[1])
        return [(p[0][0] + r * math.cos(math.pi * i / 90), p[0][1] + r * math.sin(math.pi * i / 90)) for i in range(181)]
    if item.kind == "rect":
        (x0, y0), (x1, y1) = p
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    if item.kind == "curve":
        return [rg._bezier(p[0], p[1], p[2], p[3], i / 60) for i in range(61)]
    out: list[Point] = []
    for part in item.contour.items if item.contour is not None else ():
        out += cp.arc_points(part.start, part.mid, part.end, _ARC_SAG_MM) if isinstance(part, rg.Arc) else [part]
    return [*out, *out[:1]]


def _other_copper(node: Any, layers: list[str]) -> set[str]:
    """The copper layers a node that this view does not draw (a graphic, a text, a dimension, an image) names."""
    effects = rg._one(node, "effects") if node.name in ("fp_text", "property") else None  # KiCad ignores it there in a gr_text
    for holder in (node, effects):
        if holder is not None and (hidden := rg._one(holder, "hide")) is not None and [str(v) for v in hidden.values] != ["no"]:
            return set()
    names = tuple(_names_in(node, "layer") + _names_in(node, "layers"))
    return {name for name in layers if rg.pad_on_layer("", names, name) is not False}


# What KiCad 10's parser takes on a board and in a footprint, besides tracks, vias, pads, zones and footprints.
_GRAPHICS = frozenset((*(f"{p}_{k}" for p in ("gr", "fp") for k in ("arc", "curve", "line", "poly", "circle", "rect", "text", "text_box")),
                       "image", "barcode", "table", "dimension", "target", "property"))  # fmt: skip
# "generated" is a tuning pattern and "group" a list: their members are nodes of their own.
_NO_COPPER = frozenset((
    "version", "host", "generator", "generator_version", "general", "paper", "title_block", "layers", "setup", "variants", "net", "net_class", "group",
    "generated", "point", "embedded_fonts", "embedded_files", "locked", "placed", "layer", "stackup", "tedit", "tstamp", "uuid", "at", "descr", "tags",
    "path", "sheetname", "sheetfile", "units", "autoplace_cost90", "autoplace_cost180", "private_layers", "net_tie_pad_groups",
    "duplicate_pad_numbers_are_jumpers", "jumper_pad_groups", "solder_mask_margin", "solder_paste_margin", "solder_paste_ratio",
    "solder_paste_margin_ratio", "clearance", "zone_connect", "thermal_width", "thermal_gap", "attr", "model", "component_classes", "variant"))  # fmt: skip


def read_board(root: Any) -> _Board:
    """Every track, arc, via and pad of the board, and what else lies on its copper. Raises for a board without a readable
    layer or net table; one item that cannot be read is listed in ``not_read``."""
    rows = rg.board_copper_layers(root)
    if not rows:
        raise rg.RawGeometryError("the board has no copper rows in its (layers ...) table")
    layers, table = [name for name, _ in rows], rg.net_table(root)
    outline = rg.read_board_outline(root)
    board = _Board(layers, [], [], [], [], [], [], [], list(outline.problems), None)

    def attempt(what: str, read: Callable[[], None]) -> None:
        try:
            read()
        except (rg.RawGeometryError, ValueError, IndexError, TypeError, AttributeError) as exc:
            board.not_read.append({"item": what, "reason": str(exc)})

    def zone(node: Any) -> None:
        if rg._one(node, "keepout") is None:
            if on := set(rg.zone_copper_layers(_names_in(node, "layer") + _names_in(node, "layers"), layers)):
                board.zones.append(on)

    def other(node: Any) -> None:
        if node.name in _GRAPHICS:
            if on := _other_copper(node, layers):
                board.graphics.append((node.name, on))
        elif node.name not in _NO_COPPER:
            raise rg.RawGeometryError(f"({node.name} ...) is not a token this view knows: what copper it holds is not drawn")

    def footprint(node: Any) -> None:
        ref = rg.reference_of(node)
        x, y, angle = rg.at_of(node, f"footprint {ref or '?'}")
        for child in (c for c in node.children if not c.is_atom):
            if child.name == "pad":
                number = str(child.values[0]) if child.values else ""
                what = f"{ref or '?'} pad {number or '?'}"
                attempt(what, lambda child=child, what=what, number=number: board.copper.append(dataclasses.replace(  # type: ignore[misc]
                    _pad(child, rg.read_pad(child, (x, y), angle, ref or "?", rows), rg.net_name(child, table), layers, what, board),
                    pin=(ref, number))))
            elif child.name == "zone":
                attempt(f"a zone of {ref or '?'}", lambda child=child: zone(child))  # type: ignore[misc]
            else:
                attempt(f"{child.name} of {ref or '?'}", lambda child=child: other(child))  # type: ignore[misc]

    for node in (c for c in root.children if not c.is_atom):
        what = f"{node.name} {rg.direct_uuid(node) or '(no uuid)'}"
        if node.name in ("segment", "arc"):
            attempt(what, lambda node=node: board.tracks.append(_track(node, table, layers)))  # type: ignore[misc]
        elif node.name == "via":
            attempt(what, lambda node=node: board.copper.append(_via(node, table, layers)))  # type: ignore[misc]
        elif node.name == "zone":
            attempt(what, lambda node=node: zone(node))  # type: ignore[misc]
        elif node.name == "footprint":
            attempt(what, lambda node=node: footprint(node))  # type: ignore[misc]
        else:
            attempt(what, lambda node=node: other(node))  # type: ignore[misc]
    for item in outline.items:
        attempt(f"outline {item.kind}", lambda item=item: board.outline.append(_outline_points(item)))  # type: ignore[misc]
    boxes = [_box_of([("line", t.points, t.width)]) for t in board.tracks]
    boxes += [_box_of(s) for c in board.copper for s in (*c.shapes.values(), c.hole) if s]
    boxes += [_box_of([("poly", ring)]) for ring in board.outline if ring]
    if boxes:
        board.box = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
    return board


def _box_of(shapes: list[tuple]) -> Box:
    grown = [(x, y, s[2] / 2 if s[0] == "line" else 0.0) for s in shapes for x, y in s[1]]
    return (min(x - r for x, _, r in grown), min(y - r for _, y, r in grown), max(x + r for x, _, r in grown), max(y + r for _, y, r in grown))


# --- drawing -----------------------------------------------------------------------------------------------------------


class _Canvas:
    """A white picture of one region; shapes are given in board millimetres."""

    def __init__(self, box: Box, dpi: int) -> None:
        self.x0, self.y0, self.scale = box[0], box[1], dpi / 25.4
        self.w, self.h = max(1, round((box[2] - box[0]) * self.scale)), max(1, round((box[3] - box[1]) * self.scale))
        self.image = Image.new("RGB", (self.w, self.h), _WHITE)

    def px(self, p: Point) -> Point:
        return (p[0] - self.x0) * self.scale, (p[1] - self.y0) * self.scale

    def _mask(self, shapes: list[tuple], least: float) -> tuple[Image.Image, tuple[int, int]] | None:
        """The union of ``shapes`` as an anti-aliased mask of its own box, or None outside the picture. ``least``: the
        smallest half width of a line in pixels, so that a thin track does not fade out."""
        lines = [(s[0], [self.px(p) for p in s[1]], max(s[2] / 2 * self.scale, least) if s[0] == "line" else 0.0) for s in shapes]
        if not lines:
            return None
        x0 = max(0, math.floor(min(x - r for _, pts, r in lines for x, _ in pts)) - 1)
        y0 = max(0, math.floor(min(y - r for _, pts, r in lines for _, y in pts)) - 1)
        x1 = min(self.w, math.ceil(max(x + r for _, pts, r in lines for x, _ in pts)) + 1)
        y1 = min(self.h, math.ceil(max(y + r for _, pts, r in lines for _, y in pts)) + 1)
        if x1 <= x0 or y1 <= y0:
            return None
        w, h = x1 - x0, y1 - y0
        fine = next((k for k in (4, 2) if w * h * k * k <= _MASK_PIXELS), 1)
        mask = Image.new("L", (w * fine, h * fine), 0)
        draw = ImageDraw.Draw(mask)

        def at(p: Point) -> Point:
            return (p[0] - x0) * fine - 0.5, (p[1] - y0) * fine - 0.5

        for kind, pts, r in lines:
            if kind == "poly":
                draw.polygon([at(p) for p in pts], fill=255)
                continue
            for a, b in zip(pts, pts[1:], strict=False):
                if (length := math.dist(a, b)) > 1e-9:
                    nx, ny = (a[1] - b[1]) / length * r, (b[0] - a[0]) / length * r
                    draw.polygon([at((a[0] + nx, a[1] + ny)), at((b[0] + nx, b[1] + ny)), at((b[0] - nx, b[1] - ny)), at((a[0] - nx, a[1] - ny))], fill=255)
            for p in pts:
                cx, cy = at(p)
                draw.ellipse((cx - r * fine, cy - r * fine, cx + r * fine, cy + r * fine), fill=255)
        return (mask.resize((w, h), Image.Resampling.BOX) if fine > 1 else mask), (x0, y0)

    def fill(self, shapes: list[tuple], colour: Colour, alpha: float = 1.0, *, edge: Colour | None = None, least: float = 0.0,
             clip: list[tuple] | None = None) -> None:
        """Lay ``shapes`` over the picture as one sheet of ``colour``; ``edge`` draws their rim, one pixel wide."""
        found = self._mask(shapes, least)
        if found is None:
            return
        mask, origin = found
        if clip is not None:  # the part inside ``clip`` only
            other = self._mask(clip, 0.0)
            if other is None:
                return
            sheet = Image.new("L", mask.size, 0)
            sheet.paste(other[0], (other[1][0] - origin[0], other[1][1] - origin[1]))
            mask = ImageChops.darker(mask, sheet)
        if alpha > 0:
            self.image.paste(colour, origin, mask.point(lambda v: round(v * alpha)))
        if edge is not None:
            padded = Image.new("L", (mask.width + 2, mask.height + 2), 0)
            padded.paste(mask, (1, 1))
            rim = ImageChops.subtract(padded, padded.filter(ImageFilter.MinFilter(3))).crop((1, 1, mask.width + 1, mask.height + 1))
            self.image.paste(edge, origin, rim)


def _darker(colour: Colour) -> Colour:
    return tuple(round(v * 0.45) for v in colour)  # type: ignore[return-value]


def _draw_copper(canvas: _Canvas, item: _Copper, shown: list[str], colours: dict[str, Colour]) -> None:
    done: list[tuple[list[tuple], bool]] = []
    for layer in shown:
        shapes = item.shapes.get(layer)
        if not shapes or (shapes, layer in item.maybe) in done:  # the same copper on several layers is drawn once
            continue
        done.append((shapes, layer in item.maybe))
        colour = _THROUGH if item.through else colours[layer]
        alpha = 0.0 if layer in item.maybe else _PAD_ALPHA
        if item.split is None:
            canvas.fill(shapes, colour, alpha, edge=_darker(colour))
            continue
        x0, y0, x1, y1 = _box_of(shapes)
        middle = (x0 + x1) / 2
        for half, end in zip(((x0, middle), (middle, x1)), item.split, strict=True):
            side = [("poly", [(half[0], y0), (half[1], y0), (half[1], y1), (half[0], y1)])]
            canvas.fill(shapes, colours[end], 0.0 if layer in item.maybe else 0.7 if item.kind == "via" else _PAD_ALPHA, clip=side)
        canvas.fill(shapes, _INK, 0.0, edge=_EDGE)
    if item.hole and item.hole_layers & set(shown):
        canvas.fill(item.hole, _WHITE, edge=_EDGE)


def _font(size: int = _FONT_PX) -> Any:
    return ImageFont.load_default(size)


def _unescaped(net: str) -> str:
    """A net name as KiCad shows it: ``{slash}`` in the file is a slash of the name."""
    return re.sub(r"\{\w+\}", lambda m: _ESCAPES.get(m.group(), m.group()), net)


def _missing_characters(font: Any, text: str) -> bool:
    """Whether the font draws a character of ``text`` as its empty box."""
    def drawn(c: str) -> tuple[Any, bytes]:
        mask = font.getmask(c)
        return mask.size, bytes(mask)

    return any(ord(c) > 126 and drawn(c) == drawn("\uffff") for c in set(text))


def _clipped(a: Point, b: Point, w: int, h: int) -> tuple[Point, Point] | None:
    """The part of the line from ``a`` to ``b`` inside the picture, in pixels."""
    t0, t1 = 0.0, 1.0
    for start, step, limit in ((a[0], b[0] - a[0], w), (a[1], b[1] - a[1], h)):
        if abs(step) < 1e-9:
            if not 0 <= start <= limit:
                return None
            continue
        near, far = sorted((-start / step, (limit - start) / step))
        t0, t1 = max(t0, near), min(t1, far)
    if t0 > t1:
        return None
    return (a[0] + (b[0] - a[0]) * t0, a[1] + (b[1] - a[1]) * t0), (a[0] + (b[0] - a[0]) * t1, a[1] + (b[1] - a[1]) * t1)


def _text_mask(font: Any, name: str) -> tuple[Image.Image, Image.Image]:
    """``name`` as a mask, and the mask of the pale field under it."""
    left, top, right, bottom = font.getbbox(name)
    text = Image.new("L", (math.ceil(right - left) + 4, math.ceil(bottom - top) + 4), 0)
    halo = text.copy()
    ImageDraw.Draw(text).text((2 - left, 2 - top), name, font=font, fill=255)
    ImageDraw.Draw(halo).rectangle((0, 0, *halo.size), fill=170)
    return text, halo


def _put(canvas: _Canvas, text: Image.Image, halo: Image.Image, centre: Point, angle: float, colour: Colour, taken: list[Box]) -> bool:
    """Write the text turned by ``angle`` around ``centre`` where it lies inside the picture and on no other text."""
    turned, back = (m.rotate(angle, expand=True, resample=Image.Resampling.BICUBIC) for m in (text, halo))
    x0, y0 = round(centre[0] - turned.width / 2), round(centre[1] - turned.height / 2)
    box = (x0, y0, x0 + turned.width, y0 + turned.height)
    if x0 < 0 or y0 < 0 or box[2] > canvas.w or box[3] > canvas.h:
        return False
    if any(box[0] < o[2] and o[0] < box[2] and box[1] < o[3] and o[1] < box[3] for o in taken):
        return False
    canvas.image.paste(_WHITE, (x0, y0), back)
    canvas.image.paste(colour, (x0, y0), turned)
    taken.append(box)
    return True


def _pin_names(canvas: _Canvas, copper: list[_Copper], shown: set[str], taken: list[Box]) -> tuple[list[str], list[str]]:
    """``U4.12 NET`` on every pad whose centre is in the picture, along the pad's longer side; without the net where that
    is too long. Returns the pad names that got no label, and the texts with a character the font lacks."""
    font = _font()
    labelled: set[str] = set()
    wanted: set[str] = set()
    texts: set[str] = set()
    for item in copper:
        if item.pin is None or not item.pin[1]:  # a pad without a number has no name
            continue
        x, y = canvas.px(item.at)
        shapes = [s for layer, found in item.shapes.items() if layer in shown for s in found]
        if not shapes or not (0 <= x <= canvas.w and 0 <= y <= canvas.h):
            continue
        name = f"{item.pin[0] or '?'}.{item.pin[1]}"
        net = "" if item.net.startswith("unconnected-(") else _unescaped(item.net)
        wanted.add(name)
        x0, y0, x1, y1 = _box_of(shapes)
        angle = 90.0 if y1 - y0 > 1.2 * (x1 - x0) else 0.0
        for text in dict.fromkeys((f"{name} {net}".rstrip(), name)):
            if _put(canvas, *_text_mask(font, text), (x, y), angle, _INK, taken):
                texts.add(text)
                if text != name or not net:
                    labelled.add(name)
                break
    return sorted(wanted - labelled), sorted(t for t in texts if _missing_characters(font, t))


def _grid_step(scale: float) -> int:
    return next((step for step in (1, 2, 5, 10, 20, 50, 100) if step * scale >= 30), 200)


def _grid(canvas: _Canvas, origin: Point) -> list[tuple[bool, float, int]]:
    """The lines of a grid on whole millimetres of the board-local frame; returns (is x, pixel, value) of each."""
    step, lines = _grid_step(canvas.scale), []
    draw = ImageDraw.Draw(canvas.image)
    for axis, length in ((0, canvas.w), (1, canvas.h)):
        start = (canvas.x0, canvas.y0)[axis] - origin[axis]
        value = math.ceil(start / step - 1e-9) * step
        while (at := (value - start) * canvas.scale) <= length:
            draw.line([(at, 0), (at, canvas.h)] if axis == 0 else [(0, at), (canvas.w, at)], fill=_GRID, width=1)
            lines.append((axis == 0, at, value))
            value += step
    return lines


def _grid_figures(canvas: _Canvas, origin: Point, lines: list[tuple[bool, float, int]], taken: list[Box]) -> None:
    """The values of the grid lines at the top and left edge, and ticks of 0.1 mm where there is room for them."""
    draw = ImageDraw.Draw(canvas.image)
    if canvas.scale >= 50:
        for axis, length in ((0, canvas.w), (1, canvas.h)):
            start = (canvas.x0, canvas.y0)[axis] - origin[axis]
            tenth = math.ceil(start * 10 - 1e-9)
            while (at := (tenth / 10 - start) * canvas.scale) <= length:
                size = 9 if tenth % 5 == 0 else 5
                draw.line([(at, 0), (at, size)] if axis == 0 else [(0, at), (size, at)], fill=_INK, width=1)
                tenth += 1
    font = _font()
    for is_x, at, value in lines:
        text, halo = _text_mask(font, str(value))
        centre = (at, text.height / 2 + 9) if is_x else (text.width / 2 + 9, at)
        _put(canvas, text, halo, centre, 0.0, _INK, taken)


def _names(canvas: _Canvas, tracks: list[_Track], copper: list[_Copper], colours: dict[str, Colour],
           taken: list[Box] | None = None) -> tuple[list[str], list[str]]:
    """Write one name per net and layer on its tracks, or on a pad or via of a net without a track in the picture.
    ``unconnected-(...)`` nets of pads get none. Returns the nets whose name found no room, and those with a character the font lacks."""
    font = _font()
    places: dict[tuple[str, str], list[tuple[float, Point, float, float]]] = {}
    for t in (t for t in tracks if t.net):
        found = places.setdefault((t.net, t.layer), [])  # stays empty when only the edge of the copper shows
        for a, b in zip(t.points, t.points[1:], strict=False):
            if (seen := _clipped(canvas.px(a), canvas.px(b), canvas.w, canvas.h)) is not None:
                (ax, ay), (bx, by) = seen
                angle = math.degrees(math.atan2(ay - by, bx - ax))  # counter-clockwise, as Pillow turns
                angle = angle - 180 if angle > 90 else angle + 180 if angle <= -90 else angle
                for share in (0.5, 0.25, 0.75):
                    found.append((math.dist(*seen), (ax + (bx - ax) * share, ay + (by - ay) * share), angle, t.width / 2 * canvas.scale))
    tracked = {net for (net, _), found in places.items() if found}
    for item in copper:
        if not item.net or item.net in tracked or item.net.startswith("unconnected-("):
            continue
        found, (x, y) = places.setdefault((item.net, ""), []), canvas.px(item.at)
        if 0 <= x <= canvas.w and 0 <= y <= canvas.h:
            found.append((0.0, (x, y), 0.0, max(y - canvas.px(_box_of(v)[:2])[1] for v in (*item.shapes.values(), item.hole) if v)))
    for key in [k for k, found in places.items() if k[1] and not found and (k[0], "") in places]:
        del places[key]  # only the edge of its track shows: the name goes to its pad or via
    taken = [] if taken is None else taken
    no_room: list[str] = []
    for (net, layer), found in sorted(places.items(), key=lambda kv: (max((p[0] for p in kv[1]), default=0.0), kv[0])):  # fewest places first
        name = _unescaped(net)
        text, halo = _text_mask(font, name)
        for length, (x, y), angle, aside in sorted(found, key=lambda p: -p[0])[: _LABEL_TRIES * 3]:
            if length < text.width:  # no room on the piece: beside it, so that the name does not hide the ends
                turn = math.radians(angle)
                x, y = x - math.sin(turn) * (text.height / 2 + aside), y - math.cos(turn) * (text.height / 2 + aside)
            if _put(canvas, text, halo, (x, y), angle, _darker(colours[layer]) if layer else _INK, taken):
                break
        else:
            no_room.append(f"{net} ({layer})" if layer else net)
    return no_room, sorted({net for net, _ in places if _missing_characters(font, _unescaped(net))})


def _with_strip(picture: Image.Image, legend: list[tuple[str, Colour | None]]) -> Image.Image:
    """The picture with a strip under it: the warning, then the legend. The region stays at the top left."""
    font, width, row = _font(13), max(picture.width, _STRIP_MIN_PX), 18
    spots, x, y = [], 6, 1
    for name, colour in legend:
        wide = (18 if colour else 0) + math.ceil(font.getlength(name)) + 12
        if x > 6 and x + wide > width:
            x, y = 6, y + 1
        spots.append((x, y, name, colour))
        x += wide
    out = Image.new("RGB", (width, picture.height + (y + 1) * row + 8), (225, 225, 225))
    out.paste(picture, (0, 0))
    draw = ImageDraw.Draw(out)
    draw.rectangle((0, picture.height, width, out.height), fill=(255, 248, 205))
    top = picture.height + 4
    draw.text((6, top), _STRIP, font=font, fill=_INK)
    for x, y, name, colour in spots:
        if colour:
            draw.rectangle((x, top + y * row + 2, x + 12, top + y * row + 14), fill=colour)
        draw.text((x + (18 if colour else 0), top + y * row), name, font=font, fill=_INK)
    return out


def _touches(shapes: list[tuple], box: Box) -> bool:
    x0, y0, x1, y1 = _box_of(shapes)
    return x0 <= box[2] and x1 >= box[0] and y0 <= box[3] and y1 >= box[1]


def _picture(board: _Board, box: Box, shown: list[str], dpi: int, net_names: bool, colours: dict[str, Colour], detail: bool,
             plan: _Plan | None = None) -> tuple[bytes, dict[str, Any]]:
    canvas, on = _Canvas(box, dpi), set(shown)
    lines = _grid(canvas, plan.origin) if plan else []
    for ring in board.outline:
        canvas.fill([("line", ring, 0.0)], _EDGE, least=0.75)
    copper = [c for c in board.copper if (c.hole_layers if c.hole else c.shapes.keys()) & on
              and any(_touches(s, box) for s in (*(v for k, v in c.shapes.items() if k in on), c.hole) if s)]
    tracks = [t for name in reversed(shown) for t in board.tracks if t.layer == name and _touches([("line", t.points, t.width)], box)]
    for item in copper:
        _draw_copper(canvas, item, shown, colours)
    for t in tracks:
        colour = colours[t.layer]
        pale = min(colour) > 150  # In5, In7, In8: hardly seen on white without a rim
        canvas.fill([("line", t.points, t.width)], colour, _TRACK_ALPHA, least=0.75, edge=tuple(round(v * 0.75) for v in colour) if pale else None)  # type: ignore[arg-type]
    for t in tracks:
        size = max(1.5, 0.25 * t.width * canvas.scale)
        for end in (t.points[0], t.points[-1]):
            canvas.fill([("line", [end], 2 * size / canvas.scale)], _darker(colours[t.layer]))
    taken: list[Box] = []
    unlabelled: list[str] = []
    pin_glyphs: list[str] = []
    if plan:
        for t in plan.planned:
            canvas.fill([("line", t.points, t.width)], _INK, 0.0, edge=_INK, least=1.5)
        for ring in plan.marked:
            canvas.fill([("line", ring, 0.0)], _OLD, least=1.5)
        for a, b in plan.links or ():
            canvas.fill([("line", [a, b], 0.0)], _OPEN, least=0.75)
        _grid_figures(canvas, plan.origin, lines, taken)
        unlabelled, pin_glyphs = _pin_names(canvas, copper, on, taken)
    named = [c for c in copper if plan is None or c.pin is None]  # in a plan a pad's net stands in its label
    no_room, no_glyph = _names(canvas, tracks, named, colours, taken) if net_names else ([], [])
    no_glyph = sorted({*no_glyph, *pin_glyphs})

    zones, graphics = sum(1 for z in board.zones if z & on), sum(1 for _, g in board.graphics if g & on)
    legend: list[tuple[str, Colour | None]] = [*((name, colours[name]) for name in shown), ("dot: track end", None)]
    if plan:
        legend.append((f"grid: board-local mm, every {_grid_step(canvas.scale)} mm", None))
        legend += [("open connection", _OPEN)] if plan.links is not None else []
        legend += [("black outline: planned track", None)] if plan.planned else []
        legend += [("old place of a moved pad", _OLD)] if plan.marked else []
    if board.not_read:
        legend.append((f"{len(board.not_read)} item(s) could not be read", None))
    data = io.BytesIO()
    _with_strip(canvas.image, legend).save(data, format="PNG")
    kinds = Counter([t.kind for t in tracks] + [c.kind for c in copper])
    info = {"region_mm": list(box), "layers": shown, "region_px": [canvas.w, canvas.h],
            "drawn": {"segments": kinds["segment"], "arcs": kinds["arc"], "vias": kinds["via"], "pads": kinds["pad"]},
            "not_drawn_on_these_layers": {"zones": zones, "copper_graphics": graphics},
            **output_detail.listing("names_without_room", no_room, detail), **output_detail.listing("names_with_missing_characters", no_glyph, detail)}
    if plan:
        info["region_local_mm"] = [round(v - plan.origin[i % 2], 6) for i, v in enumerate(box)]
        info |= output_detail.listing("pads_without_label", unlabelled, detail)
    return data.getvalue(), info


def changed_area(nodes: list[Any]) -> list[float]:
    """``[x1, y1, x2, y2]`` (page mm) of the copper of these track segments with ``_MARGIN_MM`` round it."""
    shapes = [("line", [_point(node, "start"), _point(node, "end")], _length(node, "width")) for node in nodes]
    x0, y0, x1, y1 = _box_of(shapes)
    return [round(x0 - _MARGIN_MM, 4), round(y0 - _MARGIN_MM, 4), round(x1 + _MARGIN_MM, 4), round(y1 + _MARGIN_MM, 4)]


def planned_picture(path: Path, root: Any, nodes: list[Any], origin: Point, output_dir: str, detail: bool = False, *,
                    marked: list[list[Point]] | None = None, corners: list[Point] | None = None) -> dict[str, Any]:
    """The plan picture of the area of ``nodes``, track segments that stand in ``root`` and not in the file, outlined.
    Raises where it cannot be drawn or written. Items of the board that could not be read are in ``not_read``.
    ``marked``: rings drawn as the old place of moved pads. ``corners``: points the area holds too."""
    board = read_board(root)
    table = rg.net_table(root)
    shown = [changed_area(nodes)] if nodes else []
    if corners:
        xs, ys = [p[0] for p in corners], [p[1] for p in corners]
        shown.append([round(min(xs) - _MARGIN_MM, 4), round(min(ys) - _MARGIN_MM, 4),
                      round(max(xs) + _MARGIN_MM, 4), round(max(ys) + _MARGIN_MM, 4)])
    box = (min(b[0] for b in shown), min(b[1] for b in shown), max(b[2] for b in shown), max(b[3] for b in shown))
    dpi = _auto_dpi(box)  # type: ignore[arg-type]
    if (box[2] - box[0]) * (box[3] - box[1]) * (dpi / 25.4) ** 2 > MAX_PIXELS:
        raise ValueError("the area of the planned tracks is too large for one picture")
    plan = _Plan(origin, None, [_track(node, table, board.layers) for node in nodes], marked or [])
    data, info = _picture(board, box, board.layers, dpi, False, {name: _colour(name) for name in board.layers}, detail, plan)  # type: ignore[arg-type]
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    # the content in the name: another plan of the same area does not replace the picture an earlier answer names
    target = out / f"{path.stem}-planned-{'-'.join(f'{v}' for v in box)}-{hashlib.sha256(data).hexdigest()[:8]}.png"
    target.write_bytes(data)
    return {"png": str(target), "region_mm": info["region_mm"], "region_local_mm": info["region_local_mm"],
            **{key: value for key, value in info.items() if key.startswith("pads_without_label")}, "not_read": board.not_read}


def _file_name(stem: str, box: Box, shown: Iterable[str], every: bool, net_names: bool, dpi: int, plan: bool = False) -> str:
    return (f"{stem}-routing-{'all' if every else '+'.join(shown)}-{'-'.join(f'{round(v, 4)}' for v in box)}-{dpi}dpi"
            f"{'' if net_names else '-no-names'}{'-plan' if plan else ''}.png")


def _auto_dpi(box: Box) -> int:
    longest = max(box[2] - box[0], box[3] - box[1])
    return max(DPI_DEFAULT, min(DPI_MAX, int(AUTO_LONG_SIDE_PX * 25.4 / longest)))


def _tile_size(tile_mm: Any, overlap: Any) -> tuple[float, float] | str:
    """The width and height of a tile, or why the two values are refused."""
    def number(v: Any) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    size = tile_mm if isinstance(tile_mm, (list, tuple)) else [tile_mm, tile_mm]
    if len(size) != 2 or not all(number(v) and v >= 1 for v in size):
        return f"tile_mm must be a number of millimetres from 1, or [width, height]; got {tile_mm!r}"
    if not number(overlap) or not 0 <= overlap < min(size):
        return f"tile_overlap_mm must be a number from 0 and below the tile's smaller side; got {overlap!r}"
    return float(size[0]), float(size[1])


def _spread(low: float, high: float, size: float, overlap: float) -> tuple[int, float]:
    """How many tiles of ``size`` reach from ``low`` to ``high`` with at least ``overlap``, and the step from one to the next."""
    span = high - low
    if size >= span - 1e-6:  # float noise in the box of the board
        return 1, 0.0
    count = max(2, math.ceil((span - overlap) / (size - overlap) - 1e-9))
    return count, (span - size) / (count - 1)


def _tiles(cover: Box, size: tuple[float, float], overlap: float) -> tuple[list[tuple[str, Box]], dict[str, Any]] | int:
    """The tiles over ``cover``, row by row from the top left, and their figures; the number of tiles when it is above the limit."""
    (columns, step_x), (rows, step_y) = _spread(cover[0], cover[2], size[0], overlap), _spread(cover[1], cover[3], size[1], overlap)
    if columns * rows > MAX_TILE_PICTURES:
        return columns * rows

    def edges(low: float, high: float, count: int, step: float, length: float) -> list[tuple[float, float]]:
        return [(low if k == 0 else round(low + k * step, 4), high if k == count - 1 else round(low + k * step + length, 4)) for k in range(count)]

    across, down = edges(cover[0], cover[2], columns, step_x, size[0]), edges(cover[1], cover[3], rows, step_y, size[1])
    tiles = [(f"r{r}c{c}", (x0, y0, x1, y1)) for r, (y0, y1) in enumerate(down, 1) for c, (x0, x1) in enumerate(across, 1)]
    return tiles, {"count": len(tiles), "rows": rows, "columns": columns, "tile_mm": [round(across[0][1] - across[0][0], 4), round(down[0][1] - down[0][0], 4)],
                   "overlap_mm": [round(size[0] - step_x, 4) if columns > 1 else None, round(size[1] - step_y, 4) if rows > 1 else None],
                   "covers_mm": list(cover)}


def render_board_routing(pcb_path: str, output_dir: str, regions: Any = None, layers: Any = None, one_picture_per_layer: bool = False,
                         net_names: bool = True, dpi: Any = None, detail: bool = False, tile_mm: Any = None,
                         tile_overlap_mm: Any = None, plan: bool = False) -> dict[str, Any]:
    """Read-only for the board: its routing without the pours, one PNG per region or tile (and per layer when asked)."""
    tiled = tile_mm is not None
    if tiled and regions is not None:
        return _refuse("invalid_spec", "give regions or tile_mm, not both: tiles always cover the whole board")
    if not tiled and tile_overlap_mm is not None:
        return _refuse("invalid_spec", "tile_overlap_mm needs tile_mm")
    if isinstance(dpi, str) and dpi != "auto":
        return _refuse("invalid_spec", f'dpi must be an integer from {DPI_MIN} to {DPI_MAX} or "auto"; got {dpi!r}')
    if not isinstance(plan, bool):
        return _refuse("invalid_spec", f"plan must be true or false, got {plan!r}")
    auto = dpi == "auto" or (dpi is None and (tiled or plan))
    dpi = DPI_DEFAULT if auto or dpi is None else dpi  # the lowest that auto takes, so the limits below hold for it
    boxes = read_regions([[0, 0, 1, 1]] if regions is None else regions, dpi, DPI_MAX)
    if isinstance(boxes, dict):
        return boxes
    size = _tile_size(tile_mm, overlap := DEFAULT_TILE_OVERLAP_MM if tile_overlap_mm is None else tile_overlap_mm) if tiled else None
    if isinstance(size, str):
        return _refuse("invalid_spec", size)
    path = Path(pcb_path)
    if not path.is_file() or path.suffix != ".kicad_pcb":
        return _refuse("file_not_found", f"board not found: {path}")
    try:
        board = read_board(write_layer.load(path))
    except Exception as exc:  # noqa: BLE001 -- an unreadable board is refused, never an empty picture
        return _refuse("board_unreadable", f"the board could not be read: {type(exc).__name__}: {exc}")
    if layers is not None and (not isinstance(layers, list) or not layers or any(name not in board.layers for name in layers)):
        return _refuse("invalid_spec", f"layers must be a non-empty list of copper layers of this board {board.layers}; got {layers!r}")
    if board.box is None:
        return _refuse("nothing_to_draw", "the board has no outline, track, via or pad that could be read", not_read=board.not_read)
    whole = board.box
    chosen = [name for name in board.layers if layers is None or name in layers]
    sheets = [[name] for name in chosen] if one_picture_per_layer else [chosen]
    margin = (whole[0] - _MARGIN_MM, whole[1] - _MARGIN_MM, whole[2] + _MARGIN_MM, whole[3] + _MARGIN_MM)
    names: list[str] = []
    tiles: dict[str, Any] = {}
    if size is not None:
        laid = _tiles(margin, size, overlap)
        many = laid if isinstance(laid, int) else len(laid[0])
        if many * len(sheets) > MAX_TILE_PICTURES:
            return _refuse("too_many_tiles", f"{many} tiles of {len(sheets)} picture(s) each are more than {MAX_TILE_PICTURES} pictures: take a larger tile_mm, "
                           "a smaller tile_overlap_mm or fewer layers", board_box_mm=list(whole))
        names, boxes, tiles = [name for name, _ in laid[0]], [box for _, box in laid[0]], laid[1]  # type: ignore[index]
    elif regions is None:
        boxes = [margin]
    if regions is None:
        pixels = max((b[2] - b[0]) * (b[3] - b[1]) for b in boxes) * (dpi / 25.4) ** 2
        if pixels > MAX_PIXELS:
            return _refuse("region_too_large", f"{'a tile' if tiled else 'the whole board'} would be about {pixels / 1e6:.0f} million pixels at {dpi} dpi; the limit is "
                          f"{MAX_PIXELS // 10**6} million: give {'smaller tiles' if tiled else 'regions'} or a lower dpi", board_box_mm=list(whole))
    for k, box in enumerate(boxes):
        if box[0] >= whole[2] or box[2] <= whole[0] or box[1] >= whole[3] or box[3] <= whole[1]:
            return _refuse("region_outside_board", f"region {k} {list(box)} mm does not touch the board {list(whole)} mm", board_box_mm=list(whole))
    colours = {name: _colour(name) for name in board.layers}
    planned: _Plan | None = None
    open_problem: str | None = None
    if plan:
        from boardproof import track_edit

        frame = track_edit.frame(path)
        if frame["origin_mm"] is None:
            return _refuse("frame_unknown", f"the board-local frame of add_traces cannot be told: {frame['origin_problem']}")
        links, open_problem = open_connections.lines(path)
        planned = _Plan((float(frame["origin_mm"][0]), float(frame["origin_mm"][1])), links)
    images: list[dict[str, Any]] = []
    not_drawn: list[dict[str, Any]] = []
    out_dir = Path(output_dir)
    if auto and tiled:  # one for all: the tiles have one size, up to the rounding of their edges
        auto, dpi = False, min(_auto_dpi(box) for box in boxes)
    for k, box in enumerate(boxes):
        at = _auto_dpi(box) if auto else dpi
        for shown in sheets:
            target = out_dir / _file_name(path.stem, box, shown, shown == board.layers, net_names, at, plan)
            try:
                data, info = _picture(board, box, shown, at, net_names, colours, detail, planned)
            except Exception as exc:  # noqa: BLE001 -- a tile that fails is named, the others are drawn
                if not tiled:
                    raise
                not_drawn.append({"tile": names[k], "region_mm": list(box), "layers": shown, "reason": f"not drawn: {type(exc).__name__}: {exc}"})
                continue
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            except OSError as exc:
                if not tiled:
                    return _refuse("output_dir_unusable", f"the PNG could not be written to {out_dir}: {exc}", images=images)
                not_drawn.append({"tile": names[k], "region_mm": list(box), "layers": shown, "reason": f"not written: {exc}"})
                continue
            width, height = png_size(data)
            image = {"png": str(target), "width_px": width, "height_px": height, **info, **({"dpi": at} if auto else {})}
            if tiled and not detail:
                image = {key: image[key] for key in ("png", "region_mm", "drawn", "names_without_room_count", *(["layers"] if one_picture_per_layer else []),
                                                     *(["region_local_mm", "pads_without_label_count"] if plan else []))}
            images.append({"tile": names[k], **image} if tiled else image)
    loose = [c for c in board.copper if c.maybe]
    kinds = Counter(kind for kind, _ in board.graphics)
    result: dict[str, Any] = {
        "status": "ok", "ok": True, "authoritative": False, "pours_shown": False, "images": images, "dpi": "auto" if auto else dpi, "board_box_mm": list(whole),
        "layer_colours": {name: "#{:02x}{:02x}{:02x}".format(*colours[name]) for name in chosen},
        "not_drawn_on_board": {"zones": len(board.zones), "copper_graphics": dict(sorted(kinds.items()))},
        "not_read": board.not_read, **output_detail.listing("pads_drawn_as_box", board.boxed, detail),
        "rings_drawn_as_outline": len(loose), "outline_problems": board.outline_problems, "note": NOTE}
    if tiled:
        missing = {row["tile"] for row in not_drawn}
        result["tiles"] = {**tiles, "drawn": len(names) - len(missing), "pictures": len(images), "not_drawn": not_drawn}
    elif not auto and any(image["names_without_room_count"] for image in images) and any(_auto_dpi(box) > dpi for box in boxes):
        result["dpi_hint"] = 'net names found no room: dpi="auto" follows the size of the region'
    problems = []
    if planned:
        result["plan"] = {"frame": "board-local", "origin_mm": list(planned.origin), "open_connections": len(planned.links),
                          "open_connections_complete": open_problem is None}
        if open_problem:
            result |= {"status": "incomplete", "ok": False, "code": "open_connections_unknown"}
            problems.append(f"the open connections are not all drawn: {open_problem}")
    if not_drawn:
        result |= {"status": "incomplete", "ok": False, "code": "tiles_not_drawn"}
        problems.append(f"{len(not_drawn)} picture(s) of {len(missing)} tile(s) are missing: see tiles.not_drawn")
    if board.not_read:
        result |= {"status": "incomplete", "ok": False, "code": "items_not_read"}
        problems.append(f"{len(board.not_read)} item(s) of the board could not be read and are missing in the pictures: see not_read")
    if problems:
        result["reason"] = "; ".join(problems)
    return result
