"""Move a footprint to the other side of the board as KiCad's own flip does (GitHub issue 563).

``flip`` changes one footprint node in place to what KiCad 10's ``FOOTPRINT::Flip(pos, FLIP_DIRECTION_LEFT_RIGHT)``
stores, followed by ``SetOrientation`` (when an angle is given) and ``SetPosition``. The rules are measured, not
taken from documentation: ``tests/test_footprint_flip.py`` compares the raw tokens with KiCad's own ``pcbnew`` on
synthetic footprints, on parts from KiCad's libraries and on four of its demo boards. What KiCad stores (``a`` is a stored angle):

* The footprint: ``(at x y a)`` becomes ``180 - a``, position kept; F.Cu and B.Cu change places.
* Everything in the footprint's own frame (pads, graphics, texts, custom pad primitives): ``y`` is negated. An arc
  item also swaps start and end; an arc inside a polygon does not.
* A pad: angle ``180 - a``, drill offset and trapezoid delta with a negated second value, chamfered corners top for
  bottom, tenting and post machining front for back. A padstack's front and back properties change places and its
  inner layers count from the other side.
* A text: angle ``-a``. One that is kept upright (no ``unlocked``) and lands at 180 degrees or more is turned by 180
  and its justification swaps left/right and top/bottom; the turn to a requested angle that follows only adds to
  the angle. ``mirror`` toggles, except on a layer that has no side.
* A zone, rule area or point inside a footprint is stored in page coordinates: ``x`` is mirrored about the footprint.
* The 3D model, attributes, lock, groups, nets, clearances and teardrops stay as they are.

The module knows its tokens by name. A token outside these tables is not passed over: the footprint is refused
(``FlipRefused`` names the token), because nothing proves what KiCad's flip would do to it. The tests check that
every token in the ``*_KEEPS`` tables occurs in a comparison with KiCad. What stands inside a token that is kept as it
is (the settings of ``teardrops``, the files of ``embedded_files``) is copied and not looked at.

``pad_mismatches`` is the self-check: it compares the pads of the written file with the original ones, mirrored by
its own arithmetic on the raw positions; it shares only small token readers with ``flip``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from boardproof import raw_geometry, write_layer
from boardproof.raw_geometry import Point

SExp = write_layer.SExp


class FlipRefused(ValueError):
    """The footprint holds something whose flip is not proven; nothing may be written."""


# Tokens KiCad's flip leaves exactly as they are, by the node they stand in.
FOOTPRINT_KEEPS = frozenset({
    "attr", "clearance", "component_classes", "descr", "duplicate_pad_numbers_are_jumpers", "embedded_files",
    "embedded_fonts", "generator", "generator_version", "group", "jumper_pad_groups", "locked", "net_tie_pad_groups", "path", "placed", "sheetfile",
    "sheetname", "solder_mask_margin", "solder_paste_margin", "solder_paste_margin_ratio", "tags", "tedit", "tstamp",
    "units", "uuid", "version", "zone_connect",
})
MODEL_KEEPS = frozenset({"hide", "offset", "opacity", "rotate", "scale"})
PAD_KEEPS = frozenset({
    "chamfer_ratio", "clearance", "die_delay", "die_length", "keep_end_layers", "net", "options", "pinfunction", "pintype",
    "property", "remove_unused_layers", "roundrect_rratio", "size", "solder_mask_margin", "solder_paste_margin",
    "solder_paste_margin_ratio", "teardrops", "thermal_bridge_angle", "thermal_bridge_width", "thermal_gap", "tstamp",
    "uuid", "zone_connect",
})
GRAPHIC_KEEPS = frozenset({"fill", "solder_mask_margin", "stroke", "tstamp", "uuid", "width"})
TEXT_KEEPS = frozenset({"hide", "tstamp", "unlocked", "uuid"})
FONT_KEEPS = frozenset({"bold", "italic", "line_spacing", "size", "thickness"})
ZONE_KEEPS = frozenset({
    "connect_pads", "filled_areas_thickness", "hatch", "keepout", "min_thickness", "name", "net", "net_name", "placement", "priority", "tstamp", "uuid",
})
FILL_KEEPS = frozenset({
    "hatch_border_algorithm", "hatch_gap", "hatch_min_hole_area", "hatch_orientation", "hatch_thickness",
    "island_area_min", "island_removal_mode", "mode", "radius", "smoothing", "thermal_bridge_width", "thermal_gap",
})
POINT_KEEPS = frozenset({"size", "uuid"})
FILLED_KEEPS = frozenset({"island"})
DRILLED_LAYERS_KEEPS = frozenset({"size"})  # of a (backdrill ...) or (tertiary_drill ...)
POST_MACHINING_KEEPS = frozenset({"size", "angle", "depth"})
# A padstack entry's, which move to the pad's own place and back. The spoke angle is not one of them: KiCad drops it
# when it reads an entry, and writes one of its own for a trapezoid.
STACK_KEEPS = frozenset({"size", "roundrect_rratio", "chamfer_ratio"})

GRAPHICS = frozenset({"line", "rect", "circle", "arc", "poly", "curve"})
_CORNERS = {"top_left": "bottom_left", "top_right": "bottom_right", "bottom_left": "top_left", "bottom_right": "top_right"}
_OPPOSITE = {"left": "right", "right": "left", "top": "bottom", "bottom": "top"}
_SIDED = re.compile(r"[FB]\.(Cu|Mask|Paste|SilkS|Adhes|CrtYd|Fab)")
_BOTH_SIDES = frozenset({"F&B.Cu", "*.Cu", "*.Mask", "*.Paste"})
_NO_SIDE = frozenset({"Dwgs.User", "Cmts.User", "Eco1.User", "Eco2.User", "Edge.Cuts", "Margin"})
_STACK_TOKENS = STACK_KEEPS | {"chamfer"}
_STACK_SHAPES = frozenset({"circle", "rect", "oval", "roundrect"})
# What KiCad holds per copper layer too, so that beside a padstack its flip is not proven.
_STACK_UNPROVEN = frozenset({"clearance", "options", "primitives", "rect_delta", "thermal_bridge_angle",
                             "thermal_bridge_width", "thermal_gap", "zone_connect"})


@dataclass(frozen=True)
class Layers:
    """What the board's layer table says about flipping a layer."""

    copper: tuple[str, ...]  # canonical names in stack order, () without a table
    paired_user: bool  # a User.N layer is typed front or back, and KiCad then pairs some of them

    @classmethod
    def of(cls, root: Any) -> Layers:
        rows = [r.values for t in _all(root, "layers") for r in t.children if not r.is_atom]
        paired = any(len(v) > 1 and str(v[0]).startswith("User.") and v[1] in ("front", "back") for v in rows)
        return cls(tuple(name for name, _ in raw_geometry.board_copper_layers(root) or ()), paired)

    def other(self, name: str) -> str:
        """The layer KiCad's flip moves an item on ``name`` to."""
        if _SIDED.fullmatch(name):
            return ("B" if name[0] == "F" else "F") + name[1:]
        if name in _BOTH_SIDES or name in _NO_SIDE:
            return name
        if inner := re.fullmatch(r"In(\d+)\.Cu", name):
            if name not in self.copper:
                raise FlipRefused(f"layer {name!r}, which the board's layer table does not hold")
            return f"In{len(self.copper) - 1 - int(inner[1])}.Cu"
        if re.fullmatch(r"User\.\d+", name):
            if self.paired_user:
                raise FlipRefused(f"layer {name!r} on a board that types user layers as front or back")
            return name
        raise FlipRefused(f"layer {name!r}")


def has_side(layer: str) -> bool:
    return layer not in _NO_SIDE and not layer.startswith("User.")


# --------------------------------------------------------------------------- raw tokens


def _all(node: Any, name: str) -> list[Any]:
    return [c for c in node.children if not c.is_atom and c.name == name]


def _one(node: Any, name: str) -> Any:
    found = _all(node, name)
    if len(found) != 1:
        raise FlipRefused(f"({node.name} ...) with {len(found)} ({name} ...) tokens")
    return found[0]


def _atoms(node: Any) -> list[Any]:
    return [c.value for c in node.children if c.is_atom]


def _numbers(node: Any, count: tuple[int, ...]) -> list[float]:
    values = _atoms(node)
    if len(values) not in count or len(values) != len(node.children):
        raise FlipRefused(f"({node.name} ...) with {len(node.children)} values")
    try:
        return [raw_geometry.num(v, node.name) for v in values]
    except raw_geometry.RawGeometryError as exc:
        raise FlipRefused(str(exc)) from exc


def _known(node: Any, keeps: frozenset[str], changes: frozenset[str] | set[str] = frozenset(), words: int = 0,
           flags: frozenset[str] = frozenset()) -> None:
    """Refuse ``node`` unless its first ``words`` children are atoms, any further atom is in ``flags`` and every
    child list is in ``keeps`` or ``changes``."""
    for i, child in enumerate(node.children):
        if child.is_atom:
            if i >= words and child.value not in flags:
                raise FlipRefused(f"({node.name} ... {child.value})")
        elif child.name not in keeps and child.name not in changes:
            raise FlipRefused(f"({child.name} ...) in ({node.name} ...)")


def _negate(node: Any, index: int) -> None:
    value = float(node.children[index].value)
    if value:
        write_layer.set_number(node, index, -value)


def _set_angle(at: Any, angle: float, *, keep_zero: bool) -> None:
    """Write the third value of an ``(at x y angle)``; KiCad leaves a zero out for a footprint and a pad."""
    if angle or keep_zero:
        write_layer.set_number(at, 2, angle)
    elif len(at.children) > 2:
        del at.children[2]


def turn(angle: float) -> float:
    """``angle`` in [0, 360), as KiCad stores the angle of a pad or a text."""
    return round(angle % 360.0, 9) % 360.0 + 0.0


def signed(angle: float) -> float:
    """``angle`` in (-180, 180], as KiCad stores the angle of a footprint."""
    a = turn(angle)
    return round(a - 360.0, 9) if a > 180.0 else a


def _flip_layers(node: Any, layers: Layers, flags: frozenset[str] = frozenset(), count: int | None = None,
                 wildcards: bool = False) -> None:
    """Every layer name of a ``(layer ...)`` or ``(layers ...)`` node; ``count`` names, then only ``flags``. A name for
    several layers is proven only where ``wildcards`` says so (a pad, a zone)."""
    for i, child in enumerate(list(node.children)):
        if not child.is_atom:
            raise FlipRefused(f"({child.name} ...) in ({node.name} ...)")
        if count is not None and i >= count:
            if child.value not in flags:
                raise FlipRefused(f"({node.name} ... {child.value})")
            continue
        if child.value in _BOTH_SIDES and not wildcards:
            raise FlipRefused(f"layer {child.value!r} on ({node.name} ...) of an item that is no pad and no zone")
        new = layers.other(str(child.value))
        if new != child.value:
            write_layer.set_string(node, i, new)


# --------------------------------------------------------------------------- the parts of a footprint


def _points(pts: Any, change: Callable[[Any], None]) -> None:
    for item in pts.children:
        if not item.is_atom and item.name == "xy":
            change(item)
        elif not item.is_atom and item.name == "arc":
            _known(item, frozenset(), {"start", "mid", "end"})
            for name in ("start", "mid", "end"):
                change(_one(item, name))
        else:
            raise FlipRefused(f"({item.value if item.is_atom else item.name} ...) in (pts ...)")


def _mirror_y(node: Any) -> None:
    _numbers(node, (2,))
    _negate(node, 1)


def _graphic(node: Any, kind: str, layers: Layers | None) -> None:
    """One ``fp_*`` item, or one custom pad primitive (``layers`` None: it has no layer of its own)."""
    names = {"line": ("start", "end"), "rect": ("start", "end"), "circle": ("center", "end"),
             "arc": ("start", "mid", "end"), "poly": ("pts",), "curve": ("pts",)}[kind]
    own_layers = _all(node, "layer") + _all(node, "layers") if layers is not None else []
    _known(node, GRAPHIC_KEEPS, {*names, *(("layer", "layers") if layers is not None else ())})
    if layers is not None:
        if len(own_layers) != 1:
            raise FlipRefused(f"({node.name} ...) with {len(own_layers)} layer tokens")
        _flip_layers(own_layers[0], layers, count=1 if own_layers[0].name == "layer" else None)
    for name in names:
        child = _one(node, name)
        if name == "pts":
            _points(child, _mirror_y)
        else:
            _mirror_y(child)
    if kind == "arc":
        start, end = _one(node, "start"), _one(node, "end")
        start.children[:], end.children[:] = list(end.children), list(start.children)


def _text(node: Any, layers: Layers, delta: float) -> None:
    """A field or text: ``delta`` is the turn that follows the flip."""
    _known(node, TEXT_KEEPS, {"at", "layer", "effects"}, words=2, flags=frozenset({"hide"}))
    at, layer, effects = _one(node, "at"), _one(node, "layer"), _one(node, "effects")
    unlocked = _all(node, "unlocked")
    if any(u.values not in (["yes"], ["no"]) for u in unlocked) or len(unlocked) > 1:
        raise FlipRefused(f"an unlocked token in ({node.name} ...) that is not one yes or no")
    upright = not (unlocked and unlocked[0].values == ["yes"])
    if len(at.children) == 4 and at.children[3].is_atom and at.children[3].value == "unlocked":  # KiCad 7 and earlier
        upright = False
        x_y_a = [raw_geometry.num(v, "at") for v in _atoms(at)[:3]]
    else:
        x_y_a = _numbers(at, (2, 3))
    _known(effects, frozenset(), {"font", "justify"}, flags=frozenset({"hide"}))
    _known(_one(effects, "font"), FONT_KEEPS, flags=frozenset({"bold", "italic"}))
    found = _all(effects, "justify")
    words = [str(v) for j in found for v in _atoms(j)]
    if len(found) > 1 or set(words) - {*_OPPOSITE, "mirror"} or len(set(words)) != len(words):
        raise FlipRefused(f"(justify {' '.join(words)})")

    sided = has_side(str(layer.values[0])) if layer.values else False
    _flip_layers(layer, layers, flags=frozenset({"knockout"}), count=1)
    _negate(at, 1)
    angle = x_y_a[2] if len(x_y_a) > 2 else 0.0
    flipped = turn(-angle)
    if upright and flipped >= 180.0:
        flipped -= 180.0
        words = [_OPPOSITE.get(w, w) for w in words]
    _set_angle(at, turn(flipped + delta), keep_zero=True)  # the turn after the flip keeps nothing upright
    if sided:
        words = [w for w in words if w != "mirror"] if "mirror" in words else [*words, "mirror"]
    order = [w for w in ("left", "right", "top", "bottom", "mirror") if w in words]
    if found:
        effects.children.remove(found[0])
    if order:
        effects.children.append(SExp.list("justify", *map(write_layer.symbol, order)))


def _chamfer(node: Any) -> None:
    corners = [str(v) for v in _atoms(node)]
    if len(corners) != len(node.children) or set(corners) - set(_CORNERS):
        raise FlipRefused(f"(chamfer {' '.join(corners)})")
    flipped = {_CORNERS[c] for c in corners}
    node.children[:] = [write_layer.symbol(c) for c in _CORNERS if c in flipped]


def _mirror_shape(node: Any) -> None:
    """What a pad and a padstack entry both hold and the flip mirrors."""
    for name in ("rect_delta", "offset"):
        for child in _all(node, name):
            _mirror_y(child)
    for child in _all(node, "chamfer"):
        _chamfer(child)


def _swap_names(node: Any, front: str, back: str) -> None:
    for child in node.children:
        if not child.is_atom and child.name in (front, back):
            child.name = back if child.name == front else front


def _pad(pad: Any, layers: Layers, delta: float) -> None:
    changes = {"at", "layers", "drill", "rect_delta", "chamfer", "primitives", "tenting", "backdrill", "tertiary_drill",
               "front_post_machining", "back_post_machining", "padstack", "zone_layer_connections"}
    _known(pad, PAD_KEEPS, changes, words=3)
    at = _one(pad, "at")
    values = _numbers(at, (2, 3))
    _negate(at, 1)
    _set_angle(at, turn(180.0 - (values[2] if len(values) > 2 else 0.0) + delta), keep_zero=False)
    _flip_layers(_one(pad, "layers"), layers, wildcards=True)
    for drill in _all(pad, "drill"):
        _known(drill, frozenset(), {"offset"}, words=3)
        _mirror_shape(drill)
    _mirror_shape(pad)
    for primitives in _all(pad, "primitives"):
        for item in primitives.children:
            kind = "" if item.is_atom else (item.name or "").removeprefix("gr_")
            if kind not in GRAPHICS:
                raise FlipRefused(f"({item.value if item.is_atom else item.name} ...) in (primitives ...)")
            _graphic(item, kind, None)
    for tenting in _all(pad, "tenting"):
        _known(tenting, frozenset(), {"front", "back"})
        _swap_names(tenting, "front", "back")
        tenting.children.sort(key=lambda c: c.name != "front")
    for name in ("backdrill", "tertiary_drill"):
        for child in _all(pad, name):
            _known(child, DRILLED_LAYERS_KEEPS, {"layers"})
            _flip_layers(_one(child, "layers"), layers)
    for name in ("front_post_machining", "back_post_machining"):
        for child in _all(pad, name):
            _known(child, POST_MACHINING_KEEPS, words=1)
    _swap_names(pad, "front_post_machining", "back_post_machining")
    if any(c.children for c in _all(pad, "zone_layer_connections")):
        raise FlipRefused("(zone_layer_connections ...) naming layers, which KiCad's own flip leaves on the old ones")
    if _all(pad, "padstack"):
        _padstack(pad, _one(pad, "padstack"), layers)


def _padstack(pad: Any, stack: Any, layers: Layers) -> None:
    """Swap the pad's own (front) shape with the B.Cu entry and reverse the inner entries. The pad's own tokens are
    mirrored already."""
    _known(stack, frozenset(), {"mode", "layer"})
    mode = _one(stack, "mode").values
    entries = {str(e.children[0].value): e for e in _all(stack, "layer") if e.children and e.children[0].is_atom}
    inner = [n for n in layers.copper if n.startswith("In")]
    wanted = {"front_inner_back": ["Inner", "B.Cu"], "custom": [*inner, "B.Cu"]}.get(str(mode[0]) if mode else "")
    if wanted is None or sorted(entries) != sorted(wanted) or len(entries) != len(_all(stack, "layer")):
        raise FlipRefused(f"a padstack of mode {mode} with entries {sorted(entries)}")
    if unproven := sorted(c.name for c in pad.children if not c.is_atom and c.name in _STACK_UNPROVEN):
        raise FlipRefused(f"a padstack beside ({unproven[0]} ...)")
    for entry in entries.values():
        _known(entry, STACK_KEEPS, {"shape", "chamfer", "offset", "zone_connect"}, words=1)
        if any(z.values != [-1] for z in _all(entry, "zone_connect")):
            raise FlipRefused("a padstack entry with its own (zone_connect ...)")
        _mirror_shape(entry)
    shapes = [str(pad.children[2].value), *(str(_one(e, "shape").children[0].value) for e in entries.values())]
    if odd := sorted(set(shapes) - _STACK_SHAPES):
        raise FlipRefused(f"a padstack with a {odd[0]} shape")
    for shape, holder in zip(shapes, [pad, *entries.values()], strict=True):  # a default for what is left out is not proven
        ratios = [len(_all(holder, name)) for name in ("roundrect_rratio", "chamfer_ratio", "chamfer")]
        if ratios[0] != (shape == "roundrect") or ratios[1] != ratios[2] or ratios[1] > ratios[0]:
            raise FlipRefused(f"a padstack whose {shape} shape has not just its own ratio tokens")

    back, drill = entries["B.Cu"], _one(pad, "drill") if _all(pad, "drill") else None
    old_front = [c for c in pad.children if not c.is_atom and c.name in _STACK_TOKENS]
    old_back = [c for c in back.children if not c.is_atom and c.name in _STACK_TOKENS]
    front_offset = [c for c in (_all(drill, "offset") if drill is not None else []) if any(float(v) for v in c.values)]
    back_offset = _all(back, "offset")
    if back_offset and drill is None:
        raise FlipRefused("a padstack offset on a pad without a drill")
    pad.children[:] = [c for c in pad.children if c.is_atom or c.name not in _STACK_TOKENS]
    at = pad.children.index(_one(pad, "at")) + 1
    pad.children[at:at] = old_back
    if drill is not None:  # KiCad writes a zero front offset when only the back has one
        zero = [SExp.list("offset", write_layer.number(0), write_layer.number(0))] if front_offset else []
        drill.children[:] = [c for c in drill.children if c.is_atom] + (back_offset or zero)
    write_layer.set_symbol(pad, 2, str(_one(back, "shape").children[0].value))
    back.children[:] = [back.children[0], SExp.list("shape", write_layer.symbol(shapes[0])), *old_front, *front_offset,
                        SExp.list("zone_connect", write_layer.number(-1))]  # KiCad writes "as the pad" there
    if "Inner" not in entries:
        for entry in entries.values():
            if entry is not back:
                write_layer.set_string(entry, 0, layers.other(str(entry.children[0].value)))
        order = {name: i for i, name in enumerate([*inner, "B.Cu"])}
        rows = sorted(entries.values(), key=lambda e: order[str(e.children[0].value)])
        stack.children[:] = [_one(stack, "mode"), *rows]


def _zone(zone: Any, layers: Layers, move: Callable[[Any], None]) -> None:
    _known(zone, ZONE_KEEPS, {"layer", "layers", "fill", "polygon", "filled_polygon"})
    own = _all(zone, "layer") + _all(zone, "layers")
    if len(own) != 1:
        raise FlipRefused(f"a zone with {len(own)} layer tokens")
    names = {str(v) for v in _atoms(own[0])}
    # A library keepout lists 30 inner layers. Those the board lacks are left out: KiCad drops them when it saves a
    # zone on several real layers, but can store one that has a single real layer on an absent one.
    absent = frozenset(n for n in names if re.fullmatch(r"In([1-9]|[12]\d|30)\.Cu", n) and n not in layers.copper)
    if names and names == absent:
        raise FlipRefused(f"a zone only on layers {sorted(absent)}, which the board's layer table does not hold")
    own[0].children[:] = [c for c in own[0].children if not c.is_atom or c.value not in absent]
    _flip_layers(own[0], layers, count=1 if own[0].name == "layer" else None, wildcards=True)
    for fill in _all(zone, "fill"):
        _known(fill, FILL_KEEPS, flags=frozenset({"yes"}))
        fill.children[:] = [c for c in fill.children if not c.is_atom]  # KiCad's flip marks the zone as not filled
    for polygon in _all(zone, "polygon"):
        _known(polygon, frozenset(), {"pts"})
        _points(_one(polygon, "pts"), move)
    for polygon in _all(zone, "filled_polygon"):
        _known(polygon, FILLED_KEEPS, {"layer", "pts"})
        _flip_layers(_one(polygon, "layer"), layers, count=1)
        _points(_one(polygon, "pts"), move)


def flip(footprint: Any, layers: Layers, to: Point | None = None, angle: float | None = None) -> None:
    """Flip ``footprint`` in place; then turn it to ``angle`` (None: keep what the flip gives) and put it at the page
    point ``to`` (None: where it is). Raises ``FlipRefused`` for anything not proven; the node may then be half
    changed, so call it on a copy first (``flipped_copy``)."""
    changes = {"at", "layer", "model", "pad", "point", "property", "fp_text", "zone", *(f"fp_{g}" for g in GRAPHICS)}
    _known(footprint, FOOTPRINT_KEEPS, changes, words=1)
    at, layer = _one(footprint, "at"), _one(footprint, "layer")
    x, y, *own = _numbers(at, (2, 3))
    if layer.values not in (["F.Cu"], ["B.Cu"]):
        raise FlipRefused(f"a footprint on layer {layer.values}")
    flipped = 180.0 - (own[0] if own else 0.0)
    final = flipped if angle is None else angle
    delta = final - flipped
    target = (x, y) if to is None else to

    def move(point: Any) -> None:
        px, py = _numbers(point, (2,))
        new = raw_geometry.place(target, delta, (x - px, py - y))  # mirrored about the footprint, turned, moved along
        for i in (0, 1):
            write_layer.set_number(point, i, round(new[i], 6) + 0.0)

    for child in footprint.children:
        if child.is_atom:
            continue
        if child.name == "pad":
            _pad(child, layers, delta)
        elif child.name == "fp_text" or (child.name == "property" and any(not c.is_atom for c in child.children)):
            _text(child, layers, delta)
        elif child.name.startswith("fp_"):
            _graphic(child, child.name.removeprefix("fp_"), layers)
        elif child.name == "zone":
            _zone(child, layers, move)
        elif child.name == "point":
            _known(child, POINT_KEEPS, {"at", "layer"})
            _flip_layers(_one(child, "layer"), layers, count=1)
            move(_one(child, "at"))
        elif child.name == "model":
            _known(child, MODEL_KEEPS, words=1)
    _flip_layers(layer, layers, count=1)
    write_layer.set_number(at, 0, target[0])
    write_layer.set_number(at, 1, target[1])
    _set_angle(at, signed(final), keep_zero=False)


def flipped_copy(footprint: Any, layers: Layers, to: Point | None = None, angle: float | None = None) -> Any:
    copy = write_layer.parse_string(write_layer.serialise(footprint, compact=True))
    flip(copy, layers, to, angle)
    return copy


# --------------------------------------------------------------------------- the self-check


def _net(pad: Any) -> list[str]:
    return [write_layer.serialise(c, compact=True) for c in _all(pad, "net")]


def _from_the_other_side(pad: raw_geometry.PadGeometry) -> set[str]:
    """The layers of ``pad`` with front and back exchanged and the inner ones counted from the back."""
    last = len(pad.board_copper or ()) - 1
    swapped = {"F": "B", "B": "F"}
    return {f"In{last - int(n[2:-3])}.Cu" if n.startswith("In") else swapped[n[0]] + n[1:] if n[:2] in ("F.", "B.") else n for n in pad.layers}


def pad_mismatches(before: Any, after: Any, reference: str, to: Point, angle: float | None) -> list[str]:
    """What is wrong with the pads of footprint ``reference`` in the board root ``after``, against the board root
    ``before`` seen from the other side: number, type, page position, copper centre, angle, layers and net of every
    pad, and the footprint's own side, position and angle. Empty when it is as intended."""
    found = []
    for root in (before, after):
        nodes = [n for n in _all(root, "footprint") if raw_geometry.reference_of(n) == reference]
        if len(nodes) != 1:
            return [f"{reference}: {len(nodes)} footprints carry this reference"]
        found.append((nodes[0], raw_geometry.read_footprints(root, {reference})[0]))
    (old_node, old), (new_node, new) = found
    out = []
    turned = 0.0 if angle is None else angle - (180.0 - old.angle_deg)  # the turn that follows the flip
    layer = {"front": "B.Cu", "back": "F.Cu"}[old.side]
    if _one(new_node, "layer").values != [layer]:
        out.append(f"{reference} is on {_one(new_node, 'layer').values}, intended {layer}")
    if math.dist(new.at_mm, to) > 1e-6 or not _same_angle(new.angle_deg, 180.0 - old.angle_deg + turned):
        out.append(f"{reference} is at {list(new.at_mm)} angle {new.angle_deg}, intended {list(to)}")
    if len(old.pads) != len(new.pads):
        return [*out, f"{reference} has {len(new.pads)} pads, had {len(old.pads)}"]
    cos, sin = math.cos(math.radians(turned)), math.sin(math.radians(turned))

    def seen(point: Point) -> Point:
        """A page point of the original: its x mirrored about the footprint, turned, moved to the new place."""
        dx, dy = old.at_mm[0] - point[0], point[1] - old.at_mm[1]
        return (to[0] + dx * cos + dy * sin, to[1] - dx * sin + dy * cos)

    def copper(pad: raw_geometry.PadGeometry) -> Point:
        c, s = math.cos(math.radians(pad.angle_deg)), math.sin(math.radians(pad.angle_deg))
        ox, oy = pad.offset_mm
        return (pad.at_mm[0] + ox * c + oy * s, pad.at_mm[1] - ox * s + oy * c)

    for p, q, p_node, q_node in zip(old.pads, new.pads, _all(old_node, "pad"), _all(new_node, "pad"), strict=True):
        name = f"{reference} pad {p.number or '(no number)'}"
        if p.number != q.number or p.kind != q.kind:
            out.append(f"{name} is now pad {q.number!r} of type {q.kind}")
        if math.dist(seen(p.at_mm), q.at_mm) > 3e-6:
            out.append(f"{name} is at {list(q.at_mm)}, expected {list(seen(p.at_mm))}")
        # with a padstack the front offset can differ from the back one: only the pad's own place is compared
        if p.stack_mode == "normal" and math.dist(seen(copper(p)), copper(q)) > 3e-6:
            out.append(f"{name} has its copper at {list(copper(q))}, expected {list(seen(copper(p)))}")
        if not _same_angle(q.angle_deg, 180.0 - p.angle_deg + turned):
            out.append(f"{name} has angle {q.angle_deg}, expected {turn(180.0 - p.angle_deg + turned)}")
        if set(q.layers) != _from_the_other_side(p):
            out.append(f"{name} is on {list(q.layers)}, was on {list(p.layers)}")
        if _net(p_node) != _net(q_node):
            out.append(f"{name} changed its net from {_net(p_node)} to {_net(q_node)}")
    return out


def _same_angle(a: float, b: float) -> bool:
    d = (a - b) % 360.0
    return min(d, 360.0 - d) < 1e-6
