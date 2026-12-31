"""The Eurocircuits pattern and drill class a board reaches (issue 477).

A strict allowlist over the raw board tree. Every node has a fixed set of children, each at most once
(KiCad takes the last of a repeated token); any other node, child or word is named in ``unread`` and the
board gets no class. The class comes from what is on the board: track widths, the width and spacing of the
merged copper of each layer, annular rings, holes, thickness.
Declared rules (``.kicad_pro``, ``.kicad_dru``) put no copper on a board and are not read.

Read as copper: ``segment``, ``arc``, through ``via``, round, rect, oval and roundrect pads, drawings and
texts on copper (KiCad's own plot of them, ``eurocircuits_drawings``), and the stored fill of board zones, which ``verify_board``'s comparison must confirm; the refilled fill is measured too and
the class holds for both. Width and spacing are measured on the merged copper of each layer
(``eurocircuits_narrow``). Drill holes are not cut from it: a ring is a value of its own.
"""

from __future__ import annotations

import math
from itertools import pairwise
from pathlib import Path
from typing import Any

import shapely
from shapely.geometry import Point

from boardproof import edge_loops, raw_geometry, write_layer
from boardproof import verify_board as gate

from .compare import heavier_than_named
from . import eurocircuits_drawings, eurocircuits_narrow as geometry
from .eurocircuits import COPPER_OZ, DRILL, DRILL_MAX_THICKNESS_MM, EUROCIRCUITS_PROFILE, PATTERN, SLOT_MIN_WIDTH_MM

COPPER_LAYERS = ("F.Cu", "B.Cu")
OLDEST_VERSION = 20240108
EPS = 1e-6
ARC_SAGITTA_MM = 1e-5
LIST_CAP = 20
PROTO_MIN_BOARD_MM = 20.0
PROTO_MAX_PATTERN = 6
PROTO_DRILLS = ("A", "B", "C")
PROTO_THICKNESS_MM = (1.0, 1.55, 1.6)
STANDARD_BOARD_MM = (5.0, 580.0, 425.0)  # min side, max long side, max short side

NOT_MEASURED = [
    "copper to board edge",
    "copper to NPTH hole",
    "slot length and tolerances; a slot's tool size is taken as a hole's",
    "silkscreen and solder mask",
    "inside one connected piece of copper: very small narrow places (a short dead end, a nub, a very short neck) "
    "that reach less far and are smaller than a 45 degree corner, or are under 0.0001 mm2 (those reaching past a "
    "right angle are counted in filtered)",
]

_NON_COPPER = frozenset(
    [f"{s}.{n}" for s in ("F", "B") for n in ("Adhes", "Paste", "SilkS", "Mask", "Fab", "CrtYd")]
    + [f"{s}.{n}" for s in ("*", "F&B") for n in ("Adhes", "Paste", "SilkS", "Mask", "Fab", "CrtYd")]
    + ["Dwgs.User", "Cmts.User", "Eco1.User", "Eco2.User", "Margin"]
    + [f"User.{n}" for n in range(1, 46)]
)

_ROOT_SKIPPED = frozenset(
    ("version", "generator", "generator_version", "paper", "title_block", "property", "group",
     "embedded_files", "embedded_fonts")
)
# Items that are only a drawing; each must say a layer, and every layer it says must be non-copper.
_DRAWINGS = frozenset(
    ("gr_text", "gr_text_box", "gr_curve", "gr_vector", "dimension", "target", "table", "barcode", "point", "image")
)
_SHAPES = ("gr_line", "gr_arc", "gr_rect", "gr_circle", "gr_poly")
_OUTLINE_FIELDS = frozenset(("start", "mid", "end", "center", "pts", "stroke", "width", "fill", "layer", "uuid", "locked"))
_FP_DRAWINGS = frozenset(
    ("property", "fp_text", "fp_text_box", "fp_line", "fp_arc", "fp_circle", "fp_rect", "fp_poly", "fp_curve",
     "dimension", "table", "barcode", "point", "image")
)
_FP_FIELDS = frozenset(
    ("layer", "uuid", "at", "descr", "tags", "path", "sheetname", "sheetfile", "attr", "model", "group",
     "embedded_files", "embedded_fonts", "component_classes", "duplicate_pad_numbers_are_jumpers",
     "jumper_pad_groups", "locked", "placed", "units", "private_layers", "solder_mask_margin",
     "solder_paste_margin", "solder_paste_ratio", "solder_paste_margin_ratio", "zone_connect",
     "thermal_gap", "thermal_width")
)
_FP_REPEATED = _FP_DRAWINGS | {"pad", "model", "group", "point"}
_PAD_FIELDS = frozenset(
    ("at", "size", "drill", "layers", "net", "uuid", "pinfunction", "pintype", "roundrect_rratio",
     "remove_unused_layers", "keep_end_layers", "zone_layer_connections", "property", "solder_mask_margin",
     "solder_paste_margin", "solder_paste_margin_ratio", "zone_connect", "thermal_bridge_width",
     "thermal_bridge_angle", "thermal_gap", "die_length", "tenting", "teardrops", "locked")
)
_VIA_FIELDS = frozenset(
    ("at", "size", "drill", "layers", "net", "uuid", "free", "locked", "tenting", "capping", "covering",
     "plugging", "filling", "teardrops", "remove_unused_layers", "keep_end_layers", "zone_layer_connections")
)
_ZONE_FIELDS = gate._READ_ZONE_TOKENS - {"tstamp"}
_ZONE_REPEATED = frozenset(("filled_polygon", "polygon", "property"))
_TRACK_FIELDS = frozenset(("start", "mid", "end", "width", "layer", "net", "uuid", "locked"))


class _Unread(Exception):
    """This item is not one that is proven read."""


def _nodes(node: Any) -> list[Any]:
    return [c for c in node.children if not c.is_atom]


def _words(node: Any) -> list[str]:
    return [str(c.value) for c in node.children if c.is_atom]


def _fields(node: Any, allowed: frozenset[str], repeated: frozenset[str] = frozenset()) -> dict[str, Any]:
    """The children of ``node`` by name; raises for one outside ``allowed`` or written twice."""
    found: dict[str, Any] = {}
    for c in _nodes(node):
        if c.name not in allowed:
            raise _Unread(f"({c.name} ...) is not read")
        if c.name in found and c.name not in repeated:
            raise _Unread(f"({c.name} ...) is written twice")
        found[c.name] = c
    return found


def _numbers(fields: dict[str, Any], name: str, *counts: int) -> list[float]:
    node = fields.get(name)
    if node is None:
        raise _Unread(f"it has no ({name} ...)")
    words = _words(node)
    if len(words) not in (counts or (1,)) or _nodes(node):
        raise _Unread(f"({name} ...) is not in a form that is read")
    try:
        return [raw_geometry.num(w, name) for w in words]
    except raw_geometry.RawGeometryError as exc:
        raise _Unread(str(exc)) from exc


def _positive(fields: dict[str, Any], name: str) -> float:
    value = _numbers(fields, name)[0]
    if value <= 0:
        raise _Unread(f"({name} {value}) is not above zero")
    return value


def _values(fields: dict[str, Any], name: str) -> list[str]:
    node = fields.get(name)
    return [] if node is None else _words(node)


def _layers_under(node: Any) -> list[str]:
    """Every layer name any ``(layer)`` or ``(layers)`` at or below ``node`` states."""
    out: list[str] = []
    for c in _nodes(node):
        if c.name in ("layer", "layers"):
            out += [w for w in _words(c) if w != "knockout"]
        out += _layers_under(c)
    return out


def _drawing(board: _Board, node: Any) -> None:
    """A drawing or text: off the copper it is nothing; on F.Cu or B.Cu it is kept for KiCad's plot."""
    layers = _layers_under(node)
    if not layers:
        raise _Unread("it states no layer")
    for name in layers:
        if name not in _NON_COPPER and name not in COPPER_LAYERS:
            raise _Unread(f"it draws on {name}")
    if any(name in COPPER_LAYERS for name in layers):
        nets = [c for c in _nodes(node) if c.name == "net"]
        if len(nets) > 1:
            raise _Unread("(net ...) is written twice")
        board.drawings.append((node, board.net_of({"net": nets[0]}) if nets else ""))


# --------------------------------------------------------------------------- shapes


def _segment_distance(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> float:
    return edge_loops.shape_distance(a, len(a) > 2, b, len(b) > 2)


def _box(core: list[tuple[float, float]], r: float) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = edge_loops.bbox(core)
    return (x0 - r, y0 - r, x1 + r, y1 + r)


class _Board:
    """What the walk collected: copper primitives, holes, measured values and what was not read."""

    def __init__(self) -> None:
        self.copper: list[dict] = []  # layer, core, r, item, net, what
        self.holes: list[dict] = []  # core, r, what
        self.values: list[dict] = []  # kind ("width", "gap", "ring", "drill", "npth"), mm, what
        self.unread: list[str] = []
        self.nets: dict[str, str] = {}
        self.zones = False
        self.drawings: list[tuple[Any, str]] = []  # (node, net) of the drawings on copper
        self.drawn: dict[str, list] = {layer: [] for layer in COPPER_LAYERS}  # their plot: (net, geometry)

    def value(self, kind: str, mm: float, what: str) -> None:
        self.values.append({"kind": kind, "mm": mm, "what": what})

    def net_of(self, fields: dict[str, Any]) -> str:
        words = _values(fields, "net")
        if not words:
            return ""
        if len(words) == 2:
            return words[1]
        name = self.nets.get(words[0], "") if self.nets else words[0]
        if self.nets and words[0] not in self.nets:
            raise _Unread(f"(net {words[0]}) is not declared")
        return name

    def add(self, layer: str, core: list, r: float, net: str, what: str, sagitta: float = 0.0) -> None:
        self.copper.append({"layer": layer, "core": core, "r": r, "sagitta": sagitta, "net": net, "what": what})


def _what(node: Any, at: tuple[float, float] | None = None) -> str:
    uuid = raw_geometry.child(node, "uuid")
    text = str(node.name)
    if uuid is not None and uuid.values:
        text += f" {uuid.values[0]}"
    if at is not None:
        text += f" at ({at[0]:g}, {at[1]:g})"
    return text


def _track(board: _Board, node: Any) -> None:
    fields = _fields(node, _TRACK_FIELDS)
    if _words(node) or (node.name == "segment" and "mid" in fields):
        raise _Unread("it has a form that is not read")
    start = tuple(_numbers(fields, "start", 2))
    end = tuple(_numbers(fields, "end", 2))
    width = _positive(fields, "width")
    layer = _values(fields, "layer")
    if len(layer) != 1 or layer[0] not in COPPER_LAYERS:
        raise _Unread(f"it is on {layer}, not on F.Cu or B.Cu")
    net = board.net_of(fields)
    what = _what(node, start)
    board.value("width", width, what)
    if node.name == "segment":
        board.add(layer[0], [start, end], width / 2, net, what)
        return
    mid = tuple(_numbers(fields, "mid", 2))
    a, m, b = start, mid, end
    d = 2 * (a[0] * (m[1] - b[1]) + m[0] * (b[1] - a[1]) + b[0] * (a[1] - m[1]))
    if abs(d) < 1e-9 or math.dist(a, b) <= EPS:
        raise _Unread("its three points do not make an arc that is read")
    ux = sum((p[0] ** 2 + p[1] ** 2) * (q[1] - s[1]) for p, q, s in ((a, m, b), (m, b, a), (b, a, m))) / d
    uy = sum((p[0] ** 2 + p[1] ** 2) * (s[0] - q[0]) for p, q, s in ((a, m, b), (m, b, a), (b, a, m))) / d
    radius = math.dist(a, (ux, uy))
    first, through, last = (math.atan2(p[1] - uy, p[0] - ux) for p in (a, m, b))
    tau = 2 * math.pi
    to_mid, sweep = (through - first) % tau, (last - first) % tau
    if to_mid > sweep:
        sweep -= tau
    if abs(sweep) > math.pi + 1e-9:
        raise _Unread("it turns through more than 180 degrees")
    steps = max(1, math.ceil(abs(sweep) * math.sqrt(radius / (8 * ARC_SAGITTA_MM))))
    sagitta = radius * (1 - math.cos(abs(sweep) / (2 * steps)))
    points = [
        (ux + radius * math.cos(first + sweep * k / steps), uy + radius * math.sin(first + sweep * k / steps))
        for k in range(steps + 1)
    ]
    points[0], points[-1] = a, b
    for p, q in pairwise(points):
        board.add(layer[0], [p, q], width / 2, net, what, sagitta)


def _rings_kept(fields: dict[str, Any]) -> None:
    if "remove_unused_layers" in fields and _values(fields, "remove_unused_layers") != ["no"]:
        if _values(fields, "keep_end_layers") != ["yes"]:
            raise _Unread("its outer rings are removed where unconnected (remove_unused_layers)")


def _via(board: _Board, node: Any) -> None:
    fields = _fields(node, _VIA_FIELDS)
    if _words(node):
        raise _Unread(f"a {' '.join(_words(node))} via is not read")
    _rings_kept(fields)
    if sorted(_values(fields, "layers")) != sorted(COPPER_LAYERS):
        raise _Unread("its layers are not F.Cu and B.Cu")
    at = tuple(_numbers(fields, "at", 2))
    size, drill = _positive(fields, "size"), _positive(fields, "drill")
    net = board.net_of(fields)
    what = _what(node, at)
    board.value("ring", (size - drill) / 2, what)
    board.value("drill", drill, what)
    board.holes.append({"core": [at, at], "r": drill / 2, "what": what, "box": _box([at], drill / 2)})
    for layer in COPPER_LAYERS:
        board.add(layer, [at, at], size / 2, net, what)


def _rect(hx: float, hy: float) -> list[tuple[float, float]]:
    if hx <= EPS or hy <= EPS:
        return [(-hx, -hy), (hx, hy)]  # a line or a point
    return [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]


def _pad(board: _Board, pad: Any, origin: tuple[float, float], turn: float, ref: str) -> None:
    fields = _fields(pad, _PAD_FIELDS, frozenset(("property",)))
    words = _words(pad)
    if words and words[-1] == "locked":
        words = words[:-1]
    if len(words) != 3:
        raise _Unread("its number, type and shape are not in a form that is read")
    number, kind, shape = words
    if kind not in ("smd", "connect", "thru_hole", "np_thru_hole"):
        raise _Unread(f"pad type {kind} is not read")
    if shape not in ("circle", "rect", "oval", "roundrect"):
        raise _Unread(f"pad shape {shape} is not read")
    place = _numbers(fields, "at", 2, 3)
    angle = place[2] if len(place) > 2 else 0.0
    w, h = _numbers(fields, "size", 2)
    if w <= 0 or h <= 0 or (shape == "circle" and abs(w - h) > EPS):
        raise _Unread(f"size {w:g} x {h:g} is not read for a {shape} pad")
    layers = _values(fields, "layers")
    if not layers:
        raise _Unread("it has no (layers ...)")
    for name in layers:
        if name not in _NON_COPPER and name not in (*COPPER_LAYERS, "*.Cu", "F&B.Cu"):
            raise _Unread(f"pad layer {name} is not read")
    every = "*.Cu" in layers or "F&B.Cu" in layers
    on = [c for c in COPPER_LAYERS if every or c in layers]

    drill, slot, offset = None, None, (0.0, 0.0)
    if "drill" in fields:
        node = fields["drill"]
        extra = _fields(node, frozenset(("offset",)))
        sizes = _words(node)
        if not sizes:
            raise _Unread("its drill states no size")
        oval = sizes[0] == "oval"
        if len(sizes) != (3 if oval else 1):
            raise _Unread("a malformed drill is not read")
        extents = [raw_geometry.num(v, "drill") for v in sizes[1 if oval else 0:]]
        if min(extents) <= 0:
            raise _Unread("its drill is not above zero")
        drill = min(extents)
        if oval:
            slot = (extents[0], extents[1])
        if "offset" in extra:
            offset = tuple(_numbers(extra, "offset", 2))
    if (drill is not None) != (kind in ("thru_hole", "np_thru_hole")):
        raise _Unread(f"a {kind} pad with{'out' if drill is None else ''} a drill is not read")

    hole_at = raw_geometry.place(origin, turn, (place[0], place[1]))
    what = f"pad {ref}.{number} at ({hole_at[0]:.6g}, {hole_at[1]:.6g})"
    cos, sin = raw_geometry.angle_cos_sin(angle)
    ends = [(0.0, 0.0), (0.0, 0.0)]  # the hole's axis in the pad's frame
    if slot is not None:
        along = abs(slot[0] - slot[1]) / 2
        ends = [(-along, 0.0), (along, 0.0)] if slot[0] > slot[1] else [(0.0, -along), (0.0, along)]
        if drill < SLOT_MIN_WIDTH_MM - EPS:
            board.value("drill slot", drill, what)
    if drill is not None:
        axis = [(hole_at[0] + x * cos + y * sin, hole_at[1] - x * sin + y * cos) for x, y in ends]
        board.holes.append({"core": axis, "r": drill / 2, "what": what, "box": _box(axis, drill / 2)})
    if kind == "np_thru_hole":
        extents = slot or (drill, drill)
        if offset != (0.0, 0.0) or w > extents[0] + EPS or h > extents[1] + EPS:
            raise _Unread("an np_thru_hole pad with copper around its hole is not read")
        if slot is None:
            board.value("npth", drill, what)
        return

    _rings_kept(fields)
    if kind == "thru_hole" and len(on) != 2:
        raise _Unread("a thru_hole pad not on both copper layers is not read")
    if not on:
        return  # a paste or mask aperture
    half = min(w, h) / 2
    if shape == "circle":
        core, r = [(0.0, 0.0), (0.0, 0.0)], half
    elif shape == "oval":
        core, r = _rect(w / 2 - half, h / 2 - half), half
        if len(core) == 4:
            raise _Unread("its oval size is not read")
    elif shape == "rect":
        core, r = _rect(w / 2, h / 2), 0.0
    else:
        ratio = _numbers(fields, "roundrect_rratio")[0]
        if not 0 <= ratio <= 0.5:
            raise _Unread(f"roundrect_rratio {ratio:g} is not read")
        r = ratio * min(w, h)
        core = _rect(w / 2 - r, h / 2 - r)
    board.value("width", min(w, h), what)

    def turned(p: tuple[float, float]) -> tuple[float, float]:
        x, y = p[0] + offset[0], p[1] + offset[1]
        return (hole_at[0] + x * cos + y * sin, hole_at[1] - x * sin + y * cos)

    if slot is not None:
        outline = geometry.shape(core, r, 0.0, False)  # no larger than the pad
        hole = geometry.shape([(x - offset[0], y - offset[1]) for x, y in ends], drill / 2, 0.0, True)
        away = outline.boundary.distance(hole)
        board.value("ring", away + 2 * geometry.CURVE_ERROR_MM if outline.contains(hole) else -away, what)
    elif drill is not None:
        hole = (-offset[0], -offset[1])  # in the frame of the pad's copper
        ends = [hole, hole]
        inside = len(core) == 4 and abs(hole[0]) <= core[2][0] and abs(hole[1]) <= core[2][1]
        if inside:
            depth = min(core[2][0] - abs(hole[0]), core[2][1] - abs(hole[1]))
        else:
            depth = -_segment_distance(ends, core)
        board.value("ring", r + depth - drill / 2, what)
        board.value("drill", drill, what)
    net = board.net_of(fields)
    for layer in on:
        board.add(layer, [turned(p) for p in core], r, net, what)


def _footprint(board: _Board, footprint: Any) -> None:
    fields = _fields(footprint, _FP_FIELDS | _FP_DRAWINGS | {"pad"}, frozenset(_FP_REPEATED))
    ref = raw_geometry.reference_of(footprint) or "?"
    if any(w not in ("locked", "placed") for w in _words(footprint)[1:]):
        raise _Unread("it has a word that is not read")
    at = _numbers(fields, "at", 2, 3)
    turn = at[2] if len(at) > 2 else 0.0
    for c in _nodes(footprint):
        try:
            if c.name == "pad":
                _pad(board, c, (at[0], at[1]), turn, ref)
            elif c.name == "property" and _words(c)[:1] == ["ki_fp_filters"] and len(c.children) == 2:
                continue  # a symbol's footprint filter: two words, never drawn
            elif c.name in _FP_DRAWINGS:
                _drawing(board, c)
        except (_Unread, raw_geometry.RawGeometryError) as exc:
            board.unread.append(f"footprint {ref}: {_what(c)}: {exc}")


def _zone(board: _Board, node: Any) -> None:
    """A rule area without fill, or a zone off the copper, is no copper; a copper zone is its stored fill."""
    fields = _fields(node, _ZONE_FIELDS, _ZONE_REPEATED)
    fills = [c for c in _nodes(node) if c.name == "filled_polygon"]
    if "keepout" in fields:
        if fills:
            raise _Unread("a rule area with a fill is not read")
        return
    layers = _layers_under(node)
    if layers and all(name in _NON_COPPER for name in layers):
        return
    named = _values(fields, "layers") + _values(fields, "layer")
    if not named or any(name not in (*COPPER_LAYERS, "*.Cu", "F&B.Cu") for name in named):
        raise _Unread(f"a zone on {named} is not read")
    if "filled_areas_thickness" in fields and _values(fields, "filled_areas_thickness") != ["no"]:
        raise _Unread("a fill drawn with an outline width (filled_areas_thickness) is not read")
    board.zones = True
    net = board.net_of(fields)
    for fill in fills:
        inner = _fields(fill, frozenset(("layer", "island", "pts")))
        layer = _values(inner, "layer")
        if len(layer) != 1 or layer[0] not in COPPER_LAYERS or "pts" not in inner:
            raise _Unread(f"a filled_polygon on {layer} is not read")
        points = _nodes(inner["pts"])
        if len(points) < 3 or any(p.name != "xy" or len(_words(p)) != 2 for p in points):
            raise _Unread("a filled_polygon that is not three or more (xy x y) is not read")
        ring = [(raw_geometry.num(x, "xy"), raw_geometry.num(y, "xy")) for x, y in map(_words, points)]
        board.add(layer[0], ring, 0.0, net, _what(node, ring[0]))


def _stackup(board: _Board, setup: Any, copper: str) -> float:
    """The stackup's total thickness (0 without one); a copper layer thicker than ``copper`` is named."""
    stackups = [c for c in _nodes(setup) if c.name == "stackup"]
    if len(stackups) > 1:
        raise _Unread("two stackups")
    total = 0.0
    for layer in _nodes(stackups[0]) if stackups else []:
        if layer.name != "layer":
            continue
        kind = raw_geometry.child(layer, "type")
        for c in _nodes(layer):
            if c.name != "thickness":
                continue
            value = raw_geometry.num(_words(c)[0] if _words(c) else None, "stackup thickness")
            total += value
            is_copper = _words(layer)[:1] in (["F.Cu"], ["B.Cu"]) or (kind is not None and _words(kind) == ["copper"])
            if is_copper and heavier_than_named(value, COPPER_OZ[copper]):
                board.unread.append(f"stackup: {value:g} mm copper is thicker than the asked {copper}")
    return total


def _walk(board: _Board, root: Any, copper: str) -> float | None:
    """Read every child of the root into ``board``; returns the board thickness in mm, None when not read."""
    version = [c for c in _nodes(root) if c.name == "version"]
    if len(version) != 1 or raw_geometry.num(_words(version[0])[0], "version") < OLDEST_VERSION:
        board.unread.append(f"version: a board older than {OLDEST_VERSION} is not read")
    if raw_geometry.copper_stack(root) != list(COPPER_LAYERS):
        board.unread.append(f"layers: the copper layers are {raw_geometry.copper_stack(root)}, not F.Cu and B.Cu")
    for c in _nodes(root):
        if c.name == "net" and len(_words(c)) == 2:
            board.nets[_words(c)[0]] = _words(c)[1]
    thickness, stack, seen = None, 0.0, set()
    for node in _nodes(root):
        name = node.name
        try:
            if name in ("general", "layers", "setup"):
                if name in seen:
                    raise _Unread("it is written twice")
                seen.add(name)
            if name in _ROOT_SKIPPED or name in ("layers", "net"):
                continue
            if name == "general":
                thickness = _positive(_fields(node, frozenset(("thickness", "legacy_teardrops"))), "thickness")
            elif name == "setup":
                stack = _stackup(board, node, copper)
            elif name in ("segment", "arc"):
                _track(board, node)
            elif name == "via":
                _via(board, node)
            elif name == "footprint":
                _footprint(board, node)
            elif name == "zone":
                _zone(board, node)
            elif name in _SHAPES and "Edge.Cuts" in _layers_under(node):
                if _layers_under(node) != ["Edge.Cuts"]:
                    raise _Unread("an outline item on a second layer")
                # a rectangle's corner radius: edge_loops reads the real shape below
                points = _fields(node, _OUTLINE_FIELDS | ({"radius"} if name == "gr_rect" else set())).get("pts")
                if points is not None and any(p.name != "xy" for p in _nodes(points)):
                    raise _Unread("an outline polygon with arcs is not read")
            elif name in _SHAPES or name in _DRAWINGS:
                _drawing(board, node)
            else:
                raise _Unread(f"({name} ...) is not read")
        except (_Unread, raw_geometry.RawGeometryError) as exc:
            board.unread.append(f"{_what(node)}: {exc}")
    if thickness is None:
        board.unread.append("general: the board thickness is not read")
        return None
    return max(thickness, round(stack, 6))


def _pairs(items: list[dict], reach: float):
    """Every pair whose boxes are closer than ``reach``."""
    ordered = sorted(items, key=lambda i: i["box"][0])
    for n, a in enumerate(ordered):
        for b in ordered[n + 1:]:
            if b["box"][0] > a["box"][2] + reach:
                break
            if b["box"][1] <= a["box"][3] + reach and a["box"][1] <= b["box"][3] + reach:
                yield a, b


def _gap(a: dict, b: dict) -> float:
    return _segment_distance(a["core"], b["core"]) - a["r"] - b["r"]


def _holes(board: _Board, hole_to_hole: float) -> None:
    for a, b in _pairs(board.holes, hole_to_hole):
        gap = _gap(a, b)
        if gap < hole_to_hole - EPS:
            board.unread.append(f"holes: {a['what']} and {b['what']} are {max(gap, 0):.3f} mm apart, under {hole_to_hole}")


def _capped(entries: list) -> dict:
    return {"count": len(entries), "first": entries[:LIST_CAP]}


def _limits(kind: str, copper: str) -> list[tuple[Any, float]]:
    """(class, smallest value it allows) for one measured kind, loosest class first."""
    if kind == "drill slot":
        return []  # recorded only when under SLOT_MIN_WIDTH_MM, which no class goes below
    if kind in ("drill", "npth"):
        return [(d, DRILL[d][kind == "npth"]) for d in DRILL]
    field = {"width": "min_trace_width_mm", "gap": "min_trace_spacing_mm", "ring": "min_annular_ring_mm"}[kind]
    out = []
    for p in PATTERN:
        config = EUROCIRCUITS_PROFILE.configs.get(f"2layer_{copper}_pattern{p}_drillA")
        if config is not None:
            out.append((p, getattr(config, field)))
    return out


def _confirmed_fill(path: Path, board: _Board) -> Any:
    """The tree of a refilled scratch copy, once ``verify_board``'s comparison finds every stored fill equal to it;
    else None, and ``board.unread`` says why."""
    fresh: list[Any] = []

    def refill(scratch: Path) -> None:
        gate.kicad_refill_in_place(scratch, compare_only=True)
        fresh.append(write_layer.load(scratch))

    report = gate.stored_fill_report(path)
    summary = gate.stored_fill_comparison(path, report, refill)
    bad = [z for z in report.get("zones", []) if z.get("comparison") != "matches"]
    if summary["status"] == "matches" and not bad and fresh:
        return fresh[0]
    for z in bad:
        why = ", ".join([str(z.get("comparison")), *z.get("differences", [])])
        board.unread.append(f"zone {z.get('name') or z.get('uuid')}: the stored fill is not confirmed by a refill ({why})")
    if not bad:
        board.unread.append(f"zones: the stored fill is not confirmed by a refill ({summary.get('reason') or summary['status']})")
    return None


def _entry(kind: str, mm: float, item: str, cls: Any) -> dict:
    return {"kind": kind, "mm": round(mm, 4), "item": item, "class": cls}


def _pour_note(items: list[dict], shapes: list, x: float, y: float, reach: float) -> str:
    """What to say about a narrow place that lies between a pour and copper of the pour's own net."""
    place = Point(x, y)
    near = [item for item, drawn in zip(items, shapes, strict=True) if drawn.distance(place) <= reach]
    nets = {item["net"] for item in near}
    if len(nets) != 1 or nets == {""} or not any(item["what"].startswith("zone") for item in near):
        return ""
    return (f"; between a pour and copper of the same net ({nets.pop()}): a larger clearance or minimum width "
            "of that pour, then a refill, removes it")


def _merged(board: _Board, copper: str, needed: int, too_tight: list, needs: list, filtered: dict) -> None:
    """Width and spacing of the merged copper of each layer, and no two nets in one connected part."""
    for layer in COPPER_LAYERS:
        items = [i for i in board.copper if i["layer"] == layer]
        shapes = [geometry.shape(i["core"], i["r"], i["sagitta"], True) for i in items]
        inner_shapes = [geometry.shape(i["core"], i["r"], i["sagitta"], False) for i in items]
        for net, area in board.drawn[layer]:  # KiCad's plot: the same for both measures
            for part in geometry.parts(area):
                items.append({"net": net, "what": f"a copper drawing of net {net}" if net else "a copper drawing"})
                shapes.append(part)
                inner_shapes.append(part)
        outer = geometry.merge(shapes)
        connected = geometry.parts(outer)
        if not connected:
            continue
        tree = shapely.STRtree(connected)
        nets: dict[int, dict[str, str]] = {}
        for item, drawn in zip(items, shapes, strict=True):
            if drawn.is_empty or (item["what"] == "a copper drawing"):  # a drawing on no net names none
                continue
            for k in tree.query(drawn.representative_point(), predicate="intersects").tolist():
                nets.setdefault(k, {}).setdefault(item["net"], item["what"])
        for found in nets.values():
            if len(found) > 1:
                (_, a), (_, b) = list(found.items())[:2]
                board.unread.append(f"short: {a} and {b} on {layer} touch and are on different nets")

        def where(x: float, y: float, reach: float, layer: str = layer, items: list = items, shapes: list = shapes) -> str:
            return f"{layer} at ({x:.3f}, {y:.3f}){_pour_note(items, shapes, x, y, reach)}"

        widest = max(space for _, space, _ in PATTERN.values())
        for gap, (x, y) in geometry.part_gaps(outer, widest):
            cls = next((c for c, limit in _limits("gap", copper) if gap >= limit - geometry.TOL_MM), None)
            (too_tight if cls is None else needs).append(_entry("gap", gap, where(x, y, widest), cls))
        for kind, name, region in (("width", "neck", geometry.merge(inner_shapes)), ("gap", "slot", geometry.free_area(outer))):
            _narrow_class(copper, kind, name, region, where, needed, too_tight, needs, filtered, layer)


def _narrow_class(copper: str, kind: str, name: str, region: Any, where: Any, needed: int, too_tight: list, needs: list,
                  filtered: dict, layer: str) -> None:
    """Every limit from the tightest up, so nothing rests on a looser limit finding what a tighter one finds: the
    first that finds a place excludes its class and every looser one."""
    limits = _limits(kind, copper)
    tighter = None  # the loosest class whose limit found nothing
    for value in sorted({limit for _, limit in limits}):
        same = [c for c, limit in limits if limit == value]
        if tighter is not None and tighter <= needed:
            return  # another value of this board needs a tighter class than any left to try
        found, dropped = geometry.narrow(region, value)
        if not found:
            for x, y in dropped:
                filtered[f"{layer} at ({x:.3f}, {y:.3f})"] = name
            tighter = min(same)
            continue
        entries = [{"kind": name, "narrower_than_mm": value, "item": where(x, y, value), "class": tighter}
                   for x, y in found]
        (too_tight if tighter is None else needs).extend(entries)
        return


def derive_eurocircuits_class(pcb_path: str | Path, copper: str) -> dict[str, Any]:
    """``status`` "complete" with the class, or "incomplete" with ``reason`` and no class at all."""

    def incomplete(reason: str, **extra: Any) -> dict[str, Any]:
        return {"status": "incomplete", "reason": reason, **extra}

    if copper not in COPPER_OZ:
        return incomplete(f"copper {copper!r} is not one of {sorted(COPPER_OZ)}")
    path = Path(pcb_path)
    board = _Board()
    try:
        root = write_layer.load(path)
        if root.name != "kicad_pcb":
            return incomplete(f"{path.name} is not a board file")
        thickness = _walk(board, root, copper)
        outline = edge_loops.classify(root)
        boards = [board]
        if not board.unread and board.drawings:
            board.drawn, differ = eurocircuits_drawings.plot(path, root, board.drawings)
            board.unread += differ
        if not board.unread:  # nothing below is worth its time on a board that gets no class anyway
            _holes(board, EUROCIRCUITS_PROFILE.configs[f"2layer_{copper}_pattern3_drillA"].min_via_hole_to_hole_mm)
        if not board.unread and board.zones:
            refilled = _confirmed_fill(path, board)
            if refilled is not None:
                boards.append(_Board())
                _walk(boards[1], refilled, copper)
                boards[1].drawn = board.drawn
    except Exception as exc:  # noqa: BLE001 - whatever stops the reading, there is no class
        return incomplete(f"{path.name} could not be read: {type(exc).__name__}: {exc}")

    board.unread += [f"outline: {p}" for p in outline.problems]
    size = None
    if outline.outer is None or outline.problems:
        board.unread.append("outline: the board size is not known")
    else:
        x0, y0, x1, y1 = outline.outer.box
        size = (round(x1 - x0, 3), round(y1 - y0, 3))

    needs: dict[str, list[dict]] = {"pattern": [], "drill": []}
    too_tight = []
    filtered: dict[str, str] = {}
    for v in board.values:
        family = "drill" if v["kind"] in ("drill", "npth") else "pattern"
        cls = next((c for c, limit in _limits(v["kind"], copper) if v["mm"] >= limit - EPS), None)
        entry = {"kind": v["kind"], "mm": round(v["mm"], 4), "item": v["what"], "class": cls}
        (too_tight if cls is None else needs[family]).append(entry)
    if not board.unread and not too_tight:
        needed = max((e["class"] for e in needs["pattern"]), default=min(PATTERN))
        try:
            for measured in boards:
                _merged(measured, copper, needed, too_tight, needs["pattern"], filtered)
        except Exception as exc:  # noqa: BLE001 - a geometry that cannot be built gives no class
            return incomplete(f"the copper could not be measured: {type(exc).__name__}: {exc}")
        board.unread += [u for u in boards[-1].unread if u not in board.unread]

    if board.unread:
        return incomplete(
            f"{len(board.unread)} item(s) of the board are not read or not allowed, so no class is given",
            unread=_capped(board.unread),
        )
    if too_tight:
        return incomplete(
            f"{len(too_tight)} value(s) are tighter than any class Eurocircuits makes with {copper} copper",
            too_tight={"count": len(too_tight), "first": sorted(too_tight, key=lambda e: e.get("mm", e.get("narrower_than_mm")))},  # every place is named
        )
    pattern = max((e["class"] for e in needs["pattern"]), default=min(PATTERN))
    drill = max((e["class"] for e in needs["drill"]), default=min(DRILL))
    if thickness > DRILL_MAX_THICKNESS_MM[drill] + EPS:
        return incomplete(
            f"the board is {thickness:g} mm thick; drill class {drill} allows at most {DRILL_MAX_THICKNESS_MM[drill]} mm"
        )
    short, long = sorted(size)
    low, max_long, max_short = STANDARD_BOARD_MM
    if short < low - EPS or long > max_long + EPS or short > max_short + EPS:
        return incomplete(f"the board is {size[0]:g} x {size[1]:g} mm; Eurocircuits makes 5 x 5 to 580 x 425 mm")

    blockers = []
    if copper != "18um":
        blockers.append(f"{copper} copper (PCB proto: 18um)")
    if pattern > PROTO_MAX_PATTERN:
        blockers.append(f"pattern class {pattern} (PCB proto: at most {PROTO_MAX_PATTERN})")
    if drill not in PROTO_DRILLS:
        blockers.append(f"drill class {drill} (PCB proto: A to C)")
    if short < PROTO_MIN_BOARD_MM - EPS:
        blockers.append(f"board {size[0]:g} x {size[1]:g} mm (PCB proto: at least 20 x 20 mm)")
    if not any(abs(thickness - t) <= EPS for t in PROTO_THICKNESS_MM):
        blockers.append(f"thickness {thickness:g} mm (PCB proto: 1.0, 1.55 or 1.6 mm)")
    return {
        "status": "complete",
        "config_id": f"2layer_{copper}_pattern{pattern}_drill{drill}",
        "pattern_class": pattern,
        "drill_class": drill,
        "board_size_mm": list(size),
        "thickness_mm": thickness,
        "pcb_proto": {"eligible": not blockers, "blockers": blockers},
        "causes": {
            "pattern": _capped([e for e in needs["pattern"] if e["class"] == pattern]),
            "drill": _capped([e for e in needs["drill"] if e["class"] == drill]),
        },
        "filtered": _capped([f"{kind} {place}" for place, kind in filtered.items()]),
        "not_measured": NOT_MEASURED,
    }
