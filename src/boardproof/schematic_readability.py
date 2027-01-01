"""Grade a schematic sheet against stated readability rules (build ticket 10, spice-simulation).

A read-only checker. It never writes a file. Every position, size and extent here is read from
the sheet's own S-expression tokens (``(at ...)``, ``(pts (xy ...))``, ``(size ...)``,
``(effects (font (size ...)))``, the ``lib_symbols`` graphics and pins), never from a
``kicad_tools`` convenience property (CLAUDE.md hard rule 2; the parse is the low-level
``SExp`` tree from ``write_layer.load``). Frame: sheet millimetres, x right, y down; library
symbols are y up and are placed as ``X = ax + x'``, ``Y = ay - y'`` after the symbol's rotation
and mirror (rotate first, then mirror, KiCad's ``SCH_SYMBOL::SetOrientation`` composition; no
checked-in sheet has a mirrored symbol at 90 or 270 degrees, so that one case is unproven).

The rules (``RULES``), each reported per offender with its sheet, a position and a fix:

``symbol_overlap``
    The bodies of two placed symbols (or sheet symbols) overlap by more than ``OVERLAP_MM`` in
    both axes. A body is the symbol's own graphics plus the inner end of each pin for the placed
    unit and body style, so pin stubs that meet at a shared wire end are not an overlap. Power
    symbols are skipped (a power symbol sits on a pin by design).
``text_overlap``
    Two visible texts (symbol properties, net labels, free text) overlap, or a visible property
    text lies inside the body of another symbol. Text boxes are *estimates*: width is
    the sum of a per-character advance measured from the drawn text (``_ADVANCE``, issue 225, kicad-cli
    10.0.7 svg ``textLength``; markup such as ``{slash}`` and ``~{x}`` is resolved first, see
    ``_text_width``), height is ``size`` per line (every visible property, also Footprint, Datasheet and Description; a symbol's property is boxed as
    KiCad draws it on a turned or mirrored symbol, ``sheet_property_arrange.drawn_box``, as ``find_overlaps`` does); a pair is
    reported only when the boxes overlap by more than ``TEXT_OVERLAP_MM`` in both axes, so a
    near miss is not reported. Since issue 225 the width is the drawn width instead of the earlier flat 0.6 of the size per
    character, which was shorter than the drawn text and kept this check quiet: it now reports the pairs that really
    collide in the render and more of them.
``wire_not_orthogonal``
    A wire is neither horizontal nor vertical.
``wire_off_grid``
    A wire end is not on the grid (``grid_mm``, default 1.27 mm = 50 mil, origin at the sheet
    origin).
``net_unlabelled_between_blocks``
    A net joins pins of two or more different symbols (sheet symbols count), its pins span more
    than ``long_net_mm`` (Manhattan width plus height of their bounding box, default 50.8 mm)
    and it carries no label (local, global or hierarchical) and no power symbol. Such a net is
    "between blocks": it can only be followed by tracing wire. Connectivity here is wires,
    pins, labels and junctions by coordinates (a point on a wire segment is on that wire); it
    is a readability aid, not the netlist, which only ``kicad-cli`` exports.
``value_not_visible``
    A symbol's Value property is hidden or empty (power symbols and ``#`` references exempt).
``model_name_not_visible``
    A symbol carries a simulation model name (``Sim.Name`` or ``Spice_Model``) that is shown
    neither by that property nor by a visible Value with the same text.

Two further findings are warnings (``WARNING_RULES``, issue 923): they never change ``passed``.

``label_only_wiring``
    A "connected pin" is a pin of a part (not a power symbol, not on a supply net) that a wire or a label name joins to a pin of
    another part on the same sheet. It is "by label" when no wire does, and "near" when such a pin is at most
    ``LABEL_NEAR_MM`` away (Manhattan; the file holds no blocks, so distance stands for "the same block"). The sheet is warned
    with at least ``LABEL_MIN_PINS`` connected pins, ``LABEL_SHARE`` of them by label and ``LABEL_NEAR_SHARE`` of them near.
``poor_page_use``
    The page is larger than A4 and the box around symbols, sheet symbols, wires, labels and texts is under
    ``PAGE_SHARE`` of the page.

The limits were set on KiCad's demo sheets and this repository's schematics (numbers in issue 923). ``passed`` is: no
violation, and nothing the checker could not read or does not compare (``not_measured``). Run
``python -P -m boardproof.schematic_readability <root.kicad_sch | directory>``; the tool is ``check_schematic_readability``.
"""
from __future__ import annotations

import math
import re
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

Point = tuple[float, float]
Box = tuple[float, float, float, float]  # x0, y0, x1, y1 with x0 <= x1, y0 <= y1

RULES = (
    "symbol_overlap",
    "text_overlap",
    "wire_not_orthogonal",
    "wire_off_grid",
    "net_unlabelled_between_blocks",
    "value_not_visible",
    "model_name_not_visible",
)

WARNING_RULES = ("label_only_wiring", "poor_page_use")
LABEL_NEAR_MM = 50.8
LABEL_MIN_PINS = 10
LABEL_SHARE = 0.8
LABEL_NEAR_SHARE = 0.4
PAGE_SHARE = 0.10
NOT_CHECKED = (
    "pin names and numbers, texts inside a library symbol and sheet pin names (find_overlaps reads pin texts)",
    "graphic lines and shapes, buses and no-connect markers",
    "whether a block follows its data sheet, signal flow, supply on top and ground at the bottom: look at a render",
    "text boxes are estimates: a near miss is not reported",
)
# drawn items with a text or a picture that no rule compares: a sheet that holds one is not measured whole
_NOT_COMPARED_NODES = ("image", "text_box", "table", "rule_area", "netclass_flag", "directive_label")

DEFAULT_GRID_MM = 1.27
DEFAULT_LONG_NET_MM = 50.8
OVERLAP_MM = 0.1  # body boxes must overlap by more than this in both axes
TEXT_OVERLAP_MM = 0.5  # the same for text boxes (estimated, so more slack)
GRID_TOLERANCE_MM = 0.005
ORTHO_TOLERANCE_MM = 0.001
_POINT_KEY_MM = 0.01
# Advance of one character as a fraction of the font size (issue 225). Measured by one script with kicad-cli 10.0.7 `sch export svg`:
# a local label "A<c>A" for every printable ASCII c, the advance is textLength("A<c>A") - textLength("AA"), at font sizes 1.27 and 2.54
# (the two agree to 0.0002 after scaling; pairs and runs of up to 8 characters add up to within 0.21 mm, a constant that
# does not scale, so the sum of advances is the drawn width within 0.21 mm). Space 0.762, tab about 2.9; a character outside
# the table (non-ASCII) counts _DEFAULT_ADVANCE, unmeasured.
_ADVANCE = {
    "!": 0.476, "\"": 0.762, "#": 1.000, "$": 0.952, "%": 1.143, "&": 1.238, "'": 0.476, "(": 0.667, ")": 0.667,
    "*": 0.762, "+": 1.238, ",": 0.476, "-": 1.238, ".": 0.476, "/": 1.048, "0": 0.952, "1": 0.952, "2": 0.952,
    "3": 0.952, "4": 0.952, "5": 0.952, "6": 0.952, "7": 0.952, "8": 0.952, "9": 0.952, ":": 0.476, ";": 0.476,
    "<": 1.238, "=": 1.238, ">": 1.238, "?": 0.857, "@": 1.286, "A": 0.857, "B": 1.000, "C": 1.000, "D": 1.000,
    "E": 0.905, "F": 0.857, "G": 1.000, "H": 1.048, "I": 0.476, "J": 0.762, "K": 1.000, "L": 0.810, "M": 1.143,
    "N": 1.048, "O": 1.048, "P": 1.000, "Q": 1.048, "R": 1.000, "S": 0.952, "T": 0.762, "U": 1.048, "V": 0.857,
    "W": 1.143, "X": 0.952, "Y": 0.857, "Z": 0.952, "[": 0.667, "\\": 0.667, "]": 0.667, "^": 0.571, "_": 0.762,
    "`": 0.381, "a": 0.905, "b": 0.905, "c": 0.857, "d": 0.905, "e": 0.857, "f": 0.571, "g": 0.905, "h": 0.905,
    "i": 0.476, "j": 0.476, "k": 0.810, "l": 0.524, "m": 1.333, "n": 0.905, "o": 0.905, "p": 0.905, "q": 0.905,
    "r": 0.619, "s": 0.810, "t": 0.571, "u": 0.905, "v": 0.762, "w": 1.048, "x": 0.810, "y": 0.762, "z": 0.810,
    "{": 0.667, "|": 0.952, "}": 0.667, "~": 0.714, " ": 0.762, "\t": 2.9,
    # beyond ASCII: measured the same way for µ Ω ° ± ß ä Ü; ö ü Ä Ö are the advance of their base letter (not measured)
    "µ": 1.048, "Ω": 1.143, "°": 0.762, "±": 1.238, "ß": 1.095, "ä": 0.905, "ö": 0.905, "ü": 0.905, "Ä": 0.857, "Ö": 1.048, "Ü": 1.048,
}
_DEFAULT_ADVANCE = 1.0
# What KiCad 10.0.7 draws for the escapes it writes into a stored text (measured: the svg draws the resolved character), and the
# markup it resolves: ~{x} (overbar, x at full size), ^{x} and _{x} (super and subscript, measured at 0.8 of the size). A name that
# is not listed ({dot}, {semi}, {amp}, {bslash}) is drawn literally. ${VAR} is drawn literally here: a text variable that the
# project defines is drawn with its value, which the file does not give (a stated limit).
_ESCAPES = {"{slash}": "/", "{dblquote}": "\"", "{quote}": "'", "{lt}": "<", "{gt}": ">", "{backslash}": "\\", "{bar}": "|",
            "{comma}": ",", "{colon}": ":", "{brace}": "{", "{dollar}": "$", "{space}": " ", "{tab}": "\t"}
_SCRIPT_SCALE = 0.8
# find_overlaps and check_schematic_style leave these out by default; this checker grades every visible property
_QUIET_PROPERTIES = ("Footprint", "Datasheet", "Description")
_MODEL_NAME_PROPERTIES = ("Sim.Name", "Spice_Model")


class ReadabilityError(ValueError):
    """A token the checker needs is malformed; the message names it."""


@dataclass(frozen=True)
class Violation:
    rule: str
    message: str  # what is wrong, where, and what to change
    sheet: str  # the sheet file's name
    at_mm: Point | None  # sheet frame, y down
    refs: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "message": self.message,
            "sheet": self.sheet,
            "at_mm": list(self.at_mm) if self.at_mm is not None else None,
            "refs": list(self.refs),
        }


@dataclass(frozen=True)
class SheetReport:
    sheet: str
    violations: tuple[Violation, ...]
    symbols: int
    wires: int
    warnings: tuple[Violation, ...] = ()
    not_measured: tuple[str, ...] = ()  # why the sheet is not judged whole
    measured: dict[str, Any] = field(default_factory=dict)  # the figures behind the two warnings

    @property
    def passed(self) -> bool:
        return not self.violations and not self.not_measured

    def by_rule(self) -> dict[str, int]:
        counts = Counter(v.rule for v in self.violations)
        return {rule: counts.get(rule, 0) for rule in RULES}

    def as_dict(self) -> dict[str, Any]:
        return {
            "sheet": self.sheet,
            "passed": self.passed,
            "symbols": self.symbols,
            "wires": self.wires,
            "by_rule": self.by_rule(),
            "violations": [v.as_dict() for v in self.violations],
            "warnings": [v.as_dict() for v in self.warnings],
            "not_measured": list(self.not_measured),
            "measured": self.measured,
        }


@dataclass(frozen=True)
class ProjectReport:
    sheets: tuple[SheetReport, ...]
    problems: tuple[str, ...] = ()  # sheet-tree problems (a missing or unparseable sheet)

    @property
    def passed(self) -> bool:
        return not self.problems and all(s.passed for s in self.sheets)

    def by_rule(self) -> dict[str, int]:
        total: Counter[str] = Counter()
        for sheet in self.sheets:
            total.update(sheet.by_rule())
        return {rule: total.get(rule, 0) for rule in RULES}

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "problems": list(self.problems),
            "sheets": [s.as_dict() for s in self.sheets],
            "by_rule": self.by_rule(),
        }


# ---------------------------------------------------------------------------------------------
# Token readers
# ---------------------------------------------------------------------------------------------


def _is_node(value: Any) -> bool:
    return hasattr(value, "children") and hasattr(value, "name")


def _atoms(node: Any) -> list[Any]:
    """The atom values of ``node`` (its nested nodes left out), in order."""
    return [v for v in node.values if not _is_node(v)]


def _num(value: Any, what: str) -> float:
    try:
        number = float(value) if not isinstance(value, bool) else math.nan
    except (TypeError, ValueError):
        number = math.nan
    if not math.isfinite(number):
        raise ReadabilityError(f"{what}: {value!r} is not a finite number")
    return number


def _pair(node: Any, name: str, what: str) -> Point:
    child = node.find(name)
    values = _atoms(child) if child is not None else []
    if len(values) < 2:
        raise ReadabilityError(f"{what} has no ({name} x y)")
    return _num(values[0], f"{what} {name} x"), _num(values[1], f"{what} {name} y")


def _at(node: Any, what: str) -> tuple[float, float, float]:
    child = node.find("at")
    values = _atoms(child) if child is not None else []
    if len(values) < 2:
        raise ReadabilityError(f"{what} has no (at x y)")
    angle = _num(values[2], f"{what} angle") if len(values) > 2 else 0.0
    return _num(values[0], f"{what} x"), _num(values[1], f"{what} y"), angle


def _yes(node: Any, name: str, *, bare: bool = True) -> bool:
    """``(name yes)`` or a bare ``name`` atom directly in ``node`` (KiCad 6/7 wrote ``hide``)."""
    child = node.find(name)
    if child is not None:
        values = _atoms(child)
        return not values or str(values[0]) != "no"
    return bare and name in [v for v in _atoms(node) if isinstance(v, str)]


def _str(node: Any) -> str:
    values = _atoms(node)
    return str(values[0]) if values else ""


def _fmt(value: float) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".") if value else "0"


def _at_text(point: Point) -> str:
    return f"({_fmt(point[0])}, {_fmt(point[1])})"


# ---------------------------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------------------------


def _bbox(points: Iterable[Point]) -> Box | None:
    pts = list(points)
    if not pts:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def _penetration(a: Box, b: Box) -> tuple[float, float]:
    """How far the boxes overlap in x and y (negative or zero: they do not)."""
    return min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])


def _overlaps(a: Box, b: Box, tolerance: float) -> bool:
    px, py = _penetration(a, b)
    return px > tolerance and py > tolerance


def _rotate(x: float, y: float, angle_deg: float) -> Point:
    """Rotate CCW in a y-up frame."""
    angle = math.radians(angle_deg)
    c, s = round(math.cos(angle), 12), round(math.sin(angle), 12)
    return x * c - y * s, x * s + y * c


def _place(local: Point, at: tuple[float, float], angle: float, mirror: str) -> Point:
    """A library (y up) point on the sheet (y down): rotate, then mirror, then flip y."""
    x, y = _rotate(local[0], local[1], angle)
    if mirror == "x":
        y = -y
    elif mirror == "y":
        x = -x
    return at[0] + x, at[1] - y


def _on_segment(point: Point, a: Point, b: Point, tolerance: float = _POINT_KEY_MM) -> bool:
    (px, py), (ax, ay), (bx, by) = point, a, b
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    if length2 == 0:
        return math.hypot(px - ax, py - ay) <= tolerance
    t = ((px - ax) * dx + (py - ay) * dy) / length2
    if t < -tolerance or t > 1 + tolerance:
        return False
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy)) <= tolerance


def _key(point: Point) -> tuple[int, int]:
    return round(point[0] / _POINT_KEY_MM), round(point[1] / _POINT_KEY_MM)


# ---------------------------------------------------------------------------------------------
# Library symbols
# ---------------------------------------------------------------------------------------------


@dataclass
class _LibShape:
    graphics: list[Point] = field(default_factory=list)  # y up, library frame
    pins: list[tuple[str, Point]] = field(default_factory=list)  # (number, connection point)
    power: bool = False


def _unit_style(name: str) -> tuple[int, int] | None:
    parts = name.rsplit("_", 2)
    if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
        return int(parts[1]), int(parts[2])
    return None


def _graphic_points(item: Any) -> list[Point]:
    name = item.name
    try:
        if name == "rectangle":
            return [_pair(item, "start", "rectangle"), _pair(item, "end", "rectangle")]
        if name in ("polyline", "bezier"):
            pts = item.find("pts")
            return [(_num(_atoms(xy)[0], "xy x"), _num(_atoms(xy)[1], "xy y"))
                    for xy in (pts.find_children("xy") if pts is not None else [])]
        if name == "circle":
            cx, cy = _pair(item, "center", "circle")
            radius = _num(_atoms(item.find("radius"))[0], "circle radius")
            return [(cx - radius, cy - radius), (cx + radius, cy + radius)]
        if name == "arc":
            return [_pair(item, n, "arc") for n in ("start", "mid", "end")]
    except (IndexError, AttributeError) as exc:
        raise ReadabilityError(f"malformed library {name}: {exc}") from exc
    return []


def _lib_shape(lib: Any, unit: int, style: int) -> _LibShape:
    shape = _LibShape(power=lib.find("power") is not None)
    parts = [lib]
    for sub in lib.find_children("symbol"):
        us = _unit_style(_str(sub))
        if us is None or (us[0] in (0, unit) and us[1] in (0, style)):
            parts.append(sub)
    for part in parts:
        for item in part.children:
            if item.is_atom:
                continue
            shape.graphics.extend(_graphic_points(item))
            if item.name == "pin":
                ax, ay, ang = _at(item, "library pin")
                length_node = item.find("length")
                length = _num(_atoms(length_node)[0], "pin length") if length_node is not None else 0.0
                number_node = item.find("number")
                number = _str(number_node) if number_node is not None else ""
                shape.pins.append((number, (ax, ay)))
                inner = _rotate(length, 0.0, ang)  # the pin points from its end toward the body
                shape.graphics.append((ax + inner[0], ay + inner[1]))
    return shape


# ---------------------------------------------------------------------------------------------
# Sheet model
# ---------------------------------------------------------------------------------------------


@dataclass
class _Text:
    kind: str  # "property", "label", "text"
    owner: str  # the symbol reference, or ""
    text: str
    box: Box
    at: Point
    name: str = ""  # the property name


@dataclass
class _Body:
    ref: str
    lib_id: str
    box: Box | None
    at: Point
    power: bool


def _font_size(effects: Any | None) -> Point:
    font = effects.find("font") if effects is not None else None
    size = font.find("size") if font is not None else None
    values = _atoms(size) if size is not None else []
    if len(values) >= 2:
        return _num(values[0], "font width"), _num(values[1], "font height")
    return 1.27, 1.27


def _justify(effects: Any | None) -> tuple[str, str]:
    horizontal, vertical = "center", "center"
    justify = effects.find("justify") if effects is not None else None
    for word in (_atoms(justify) if justify is not None else []):
        if word in ("left", "right"):
            horizontal = word
        elif word in ("top", "bottom"):
            vertical = word
    return horizontal, vertical


def _text_width(text: str, size: Point) -> float:
    """The width KiCad draws for the widest line of ``text`` at font ``size`` (issue 225): the escapes and the markup resolved first
    (``_ESCAPES``, ``~{x}``, ``^{x}``, ``_{x}``; an unclosed brace is drawn literally), then the sum of ``_ADVANCE``."""
    return max(_line_width(line) for line in text.split("\n")) * size[0]


def _line_width(text: str, scale: float = 1.0) -> float:
    total, i = 0.0, 0
    while i < len(text):
        escape = next((e for e in _ESCAPES if text.startswith(e, i)), None)
        if escape is not None:
            total += _ADVANCE[_ESCAPES[escape]] * scale
            i += len(escape)
            continue
        if text[i] in "~^_" and text.startswith("{", i + 1):
            depth, j = 0, i + 1
            while j < len(text):
                depth += (text[j] == "{") - (text[j] == "}")
                if depth == 0:
                    break
                j += 1
            if j < len(text):
                total += _line_width(text[i + 2:j], scale * (1.0 if text[i] == "~" else _SCRIPT_SCALE))
                i = j + 1
                continue
        total += _ADVANCE.get(text[i], _DEFAULT_ADVANCE) * scale
        i += 1
    return total


def _text_box(text: str, at: tuple[float, float, float], size: Point, horizontal: str, vertical: str,
              *, above: bool = False) -> Box:
    """The estimated box of ``text``: see the module doc. ``above`` puts it on the upper side of
    its anchor (a label sits above the wire it names)."""
    lines = text.split("\n") or [""]
    width = _text_width(text, size)
    height = size[1] * len(lines)
    x, y, angle = at
    angle %= 360.0
    if angle >= 180.0:  # KiCad draws text upright: turn it half a turn and swap the justification
        angle -= 180.0
        horizontal = {"left": "right", "right": "left"}.get(horizontal, horizontal)
    u0, u1 = {"left": (0.0, width), "right": (-width, 0.0)}.get(horizontal, (-width / 2, width / 2))
    if above:
        v0, v1 = -height, 0.0
    else:
        v0, v1 = {"top": (0.0, height), "bottom": (-height, 0.0)}.get(vertical, (-height / 2, height / 2))
    c, s = round(math.cos(math.radians(angle)), 12), round(math.sin(math.radians(angle)), 12)
    corners = [(x + u * c + v * s, y - u * s + v * c) for u in (u0, u1) for v in (v0, v1)]
    box = _bbox(corners)
    assert box is not None
    return box


# Global and hierarchical labels, measured with kicad-cli 10.0.7 sch export svg (font size s = 1.27; every figure scales with s).
# Direction of the label from its anchor: the stored justify decides, the angle only by its axis (measured: left at 0, 90 and 270 and
# right at 180 as add_labels writes them, and right at all four: at 0 and 180 left runs right and right runs left; at 90 and 270
# left runs up and right runs down; left at 180 was not measured and follows the same rule). Global label: a frame 2 s high
# from the anchor to the text length plus a tail per shape; hierarchical label: a marker 1 s long and s high at the anchor, the text
# starts 1.15 s from the anchor and is s high.
_GLOBAL_TAIL = {"input": 2.242, "output": 2.242, "bidirectional": 3.354, "tri_state": 3.354, "passive": 1.131}  # mm at s = 1.27
_HIER_INSET = 1.15


def _label_direction(angle: float, justify: str) -> tuple[int, int]:
    a = round(angle) % 360
    if a in (0, 180):
        return (-1, 0) if justify == "right" else (1, 0)
    return (0, 1) if justify == "right" else (0, -1)


def _shape_label_box(node: Any, text: str, at: tuple[float, float, float], effects: Any) -> Box:
    """The box of a global or hierarchical label: its shape (frame or arrow marker) and its text, as KiCad draws them."""
    size = _font_size(effects)
    s = size[1]
    h, _v = _justify(effects)
    length = _text_width(text, size)
    if node.name == "global_label":
        shape_node = node.find("shape")
        shape = str(_atoms(shape_node)[0]) if shape_node is not None and _atoms(shape_node) else "bidirectional"
        reach, half = length + _GLOBAL_TAIL.get(shape, _GLOBAL_TAIL["bidirectional"]) * s / 1.27, s
    else:
        reach, half = _HIER_INSET * s + length, s / 2
    dx, dy = _label_direction(at[2], h)
    x, y = at[0], at[1]
    corners = [(x, y - half), (x + dx * reach, y + half)] if dx else [(x - half, y), (x + half, y + dy * reach)]
    return (min(c[0] for c in corners), min(c[1] for c in corners), max(c[0] for c in corners), max(c[1] for c in corners))


@dataclass
class _Sheet:
    name: str
    bodies: list[_Body] = field(default_factory=list)
    texts: list[_Text] = field(default_factory=list)
    wires: list[tuple[Point, Point]] = field(default_factory=list)
    pins: list[tuple[str, str, Point, bool]] = field(default_factory=list)  # ref, number, at, power
    labels: list[Point] = field(default_factory=list)
    junctions: list[Point] = field(default_factory=list)
    value_problems: list[Violation] = field(default_factory=list)
    model_problems: list[Violation] = field(default_factory=list)
    owners: list[int] = field(default_factory=list)  # per pin: which placed symbol or sheet symbol holds it
    names: list[tuple[str, Point]] = field(default_factory=list)  # label text and anchor
    bus_entries: list[Point] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)


def _properties(symbol: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for prop in symbol.find_children("property"):
        values = _atoms(prop)
        if len(values) >= 1:
            out[str(values[0])] = prop
    return out


def _prop_visible(prop: Any) -> bool:
    effects = prop.find("effects")
    return not (_yes(prop, "hide", bare=False) or (effects is not None and _yes(effects, "hide")))


def _prop_text(prop: Any) -> str:
    values = _atoms(prop)
    return str(values[1]) if len(values) > 1 else ""


def _read_sheet(root: Any, name: str) -> _Sheet:
    if getattr(root, "name", None) != "kicad_sch":
        raise ReadabilityError(f"not a kicad_sch root: {getattr(root, 'name', root)!r}")
    from boardproof.sheet_property_arrange import drawn_box

    sheet = _Sheet(name=name)
    libs: dict[str, Any] = {}
    lib_node = root.find("lib_symbols")
    for lib in (lib_node.find_children("symbol") if lib_node is not None else []):
        libs[_str(lib)] = lib
    shapes: dict[tuple[str, int, int], _LibShape] = {}

    for symbol in root.find_children("symbol"):
        lib_name = symbol.find("lib_name")
        lib_id_node = symbol.find("lib_id")
        lib_id = _str(lib_id_node) if lib_id_node is not None else ""
        key = _str(lib_name) if lib_name is not None else lib_id
        props = _properties(symbol)
        ref = _prop_text(props["Reference"]) if "Reference" in props else ""
        where = f"symbol {ref or lib_id}"
        at = _at(symbol, where)
        mirror_node = symbol.find("mirror")
        mirror = _str(mirror_node) if mirror_node is not None else ""
        unit_node, style_node = symbol.find("unit"), symbol.find("body_style")
        unit = int(_num(_atoms(unit_node)[0], f"{where} unit")) if unit_node is not None and _atoms(unit_node) else 1
        style = int(_num(_atoms(style_node)[0], f"{where} body_style")) if style_node is not None and _atoms(style_node) else 1
        lib = libs.get(key) or libs.get(lib_id)
        if lib is None:
            raise ReadabilityError(f"{where}: library symbol {key!r} is not in lib_symbols")
        shape = shapes.setdefault((key, unit, style), _lib_shape(lib, unit, style))
        power = shape.power or lib_id.startswith("power:") or ref.startswith("#")
        box = _bbox(_place(p, (at[0], at[1]), at[2], mirror) for p in shape.graphics)
        sheet.bodies.append(_Body(ref, lib_id, box, (at[0], at[1]), power))
        if box is None and not power:
            sheet.gaps.append(f"{where}: its library symbol draws nothing that can be compared")
        for number, local in shape.pins:
            sheet.pins.append((ref, number, _place(local, (at[0], at[1]), at[2], mirror), power))
            sheet.owners.append(len(sheet.bodies) - 1)
        for pname, prop in props.items():
            if not _prop_visible(prop) or not _prop_text(prop).strip():
                continue
            p_at = _at(prop, f"{where} property {pname}")
            sheet.texts.append(_Text("property", ref, _prop_text(prop), drawn_box(symbol, prop, _prop_text(prop)),
                                     (p_at[0], p_at[1]), pname))
        if not power:
            _check_value(sheet, ref or lib_id, at, props)
            _check_model(sheet, ref or lib_id, at, props)

    for node in root.find_children("sheet"):
        _read_sheet_symbol(sheet, node)

    for wire in root.find_children("wire"):
        pts = wire.find("pts")
        xy = pts.find_children("xy") if pts is not None else []
        if len(xy) != 2:
            raise ReadabilityError("a wire without exactly two (xy x y) points")
        a = (_num(_atoms(xy[0])[0], "wire x"), _num(_atoms(xy[0])[1], "wire y"))
        b = (_num(_atoms(xy[1])[0], "wire x"), _num(_atoms(xy[1])[1], "wire y"))
        sheet.wires.append((a, b))
    for junction in root.find_children("junction"):
        sheet.junctions.append(_at(junction, "junction")[:2])
    for tag in ("label", "global_label", "hierarchical_label"):
        for label in root.find_children(tag):
            text = _str(label)
            l_at = _at(label, f"{tag} {text!r}")
            sheet.labels.append((l_at[0], l_at[1]))
            sheet.names.append((text, (l_at[0], l_at[1])))
            effects = label.find("effects")
            h, v = _justify(effects)
            if tag == "label":
                # issue 271, as find_overlaps since issue 266: KiCad draws a local label with both stored justify words at the stored
                # angle modulo 180 (no half-turn flip), measured with kicad-cli 10.0.7 (tests/test_find_overlaps_label_justify.py)
                box = _text_box(text, (l_at[0], l_at[1], l_at[2] % 180.0), _font_size(effects), h, v)
            else:  # issue 272: shape and text as find_overlaps boxes them (issue 225)
                box = _shape_label_box(label, text, l_at, effects)
            sheet.texts.append(_Text("label", "", text, box, (l_at[0], l_at[1]), tag))
    for free in root.find_children("text"):
        text = _str(free)
        if not text.strip():
            continue
        f_at = _at(free, f"text {text!r}")
        effects = free.find("effects")
        h, v = _justify(effects)
        sheet.texts.append(_Text("text", "", text,
                                 _text_box(text, f_at, _font_size(effects), "left" if h == "center" else h,
                                           "bottom" if v == "center" else v), (f_at[0], f_at[1]), "text"))
    for entry in root.find_children("bus_entry"):
        x, y, _ = _at(entry, "bus entry")
        dx, dy = _pair(entry, "size", "bus entry")
        sheet.bus_entries += [(x, y), (x + dx, y + dy)]
    sheet.gaps += _gaps(root)
    return sheet


def _gaps(root: Any) -> list[str]:
    """What is drawn on the sheet and no rule can judge: unknown is never clean (issue 923)."""
    from boardproof import sheet_overlaps as so

    out: Counter[str] = Counter()
    for node in root.children:
        if node.is_atom or node.name in so._READ_OR_UNDRAWN or (node.name in so._LEFT_OUT and node.name not in _NOT_COMPARED_NODES):
            continue
        out[f"{node.name} is not compared"] += 1
    for owner, prop in so._fields(root):
        shown = _prop_visible(prop) and len(_atoms(prop)) > 1 and _prop_text(prop).strip()
        if shown and owner.name not in ("symbol", "sheet"):
            out[f"a visible field of a {owner.name} has no measured place"] += 1
        elif shown and ("${" in _prop_text(prop) or _yes(prop, "show_name")):
            out["a field is drawn with a text variable or its name, whose width is not known"] += 1
    for tag in ("text", "label", "global_label", "hierarchical_label"):
        for node in root.find_children(tag):
            if "${" in _str(node):
                out["a text holds a text variable, whose width is not known"] += 1
    return [f"{reason} ({count})" for reason, count in sorted(out.items())]


def _read_sheet_symbol(sheet: _Sheet, node: Any) -> None:
    at = _at(node, "sheet")
    size = _pair(node, "size", "sheet")
    props = _properties(node)
    name = _prop_text(props["Sheetname"]) if "Sheetname" in props else (
        _prop_text(props["Sheet name"]) if "Sheet name" in props else "")
    box = (at[0], at[1], at[0] + size[0], at[1] + size[1])
    sheet.bodies.append(_Body(name or "<sheet>", "sheet", box, (at[0], at[1]), False))
    for pin in node.find_children("pin"):
        p_at = _at(pin, f"sheet {name!r} pin")
        sheet.pins.append((name or "<sheet>", _str(pin), (p_at[0], p_at[1]), False))
        sheet.owners.append(len(sheet.bodies) - 1)
    for pname, prop in props.items():
        if not _prop_visible(prop) or not _prop_text(prop).strip():
            continue
        p_at = _at(prop, f"sheet {name!r} property {pname}")
        effects = prop.find("effects")
        h, v = _justify(effects)
        sheet.texts.append(_Text("property", name, _prop_text(prop),
                                 _text_box(_prop_text(prop), p_at, _font_size(effects), h, v),
                                 (p_at[0], p_at[1]), pname))


def _check_value(sheet: _Sheet, ref: str, at: tuple[float, float, float], props: dict[str, Any]) -> None:
    where = (at[0], at[1])
    value = props.get("Value")
    if value is None or not _prop_text(value).strip():
        sheet.value_problems.append(Violation(
            "value_not_visible",
            f"{ref} at {_at_text(where)} has no Value text; set one (for example 10k or the part "
            f"name) and show it, so the sheet says what the part is",
            sheet.name, where, (ref,)))
    elif not _prop_visible(value):
        sheet.value_problems.append(Violation(
            "value_not_visible",
            f"{ref} at {_at_text(where)} hides its Value '{_prop_text(value)}'; show the Value "
            f"property (clear 'Hide' in the symbol's property list), so the sheet says what the part is",
            sheet.name, where, (ref,)))


def _check_model(sheet: _Sheet, ref: str, at: tuple[float, float, float], props: dict[str, Any]) -> None:
    where = (at[0], at[1])
    value = props.get("Value")
    value_shown = value is not None and _prop_visible(value)
    for pname in _MODEL_NAME_PROPERTIES:
        prop = props.get(pname)
        if prop is None or not _prop_text(prop).strip():
            continue
        model = _prop_text(prop)
        if _prop_visible(prop) or (value_shown and _prop_text(value).strip() == model.strip()):
            continue
        sheet.model_problems.append(Violation(
            "model_name_not_visible",
            f"{ref} at {_at_text(where)} uses simulation model '{model}' ({pname}) but shows it "
            f"nowhere; show the {pname} property, or make the Value text '{model}', so a reader "
            f"can tell which model the simulation runs",
            sheet.name, where, (ref,)))
        return


# ---------------------------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------------------------


def _rule_wires(sheet: _Sheet, grid: float) -> list[Violation]:
    out: list[Violation] = []
    for a, b in sheet.wires:
        dx, dy = b[0] - a[0], b[1] - a[1]
        if abs(dx) > ORTHO_TOLERANCE_MM and abs(dy) > ORTHO_TOLERANCE_MM:
            corner = (b[0], a[1])
            out.append(Violation(
                "wire_not_orthogonal",
                f"wire {_at_text(a)} to {_at_text(b)} is diagonal (dx {_fmt(dx)} mm, dy {_fmt(dy)} mm); "
                f"redraw it as horizontal and vertical segments, for example through {_at_text(corner)}",
                sheet.name, a))
        off = [p for p in (a, b)
               if any(abs(c / grid - round(c / grid)) * grid > GRID_TOLERANCE_MM for c in p)]
        if off:
            nearest = ", ".join(_at_text((round(p[0] / grid) * grid, round(p[1] / grid) * grid)) for p in off)
            out.append(Violation(
                "wire_off_grid",
                f"wire {_at_text(a)} to {_at_text(b)} has "
                f"{'an end' if len(off) == 1 else 'both ends'} off the {_fmt(grid)} mm grid: "
                f"{', '.join(_at_text(p) for p in off)}; move to {nearest}",
                sheet.name, off[0]))
    return out


def _rule_symbol_overlap(sheet: _Sheet) -> list[Violation]:
    out: list[Violation] = []
    bodies = [b for b in sheet.bodies if b.box is not None and not b.power]
    for i, first in enumerate(bodies):
        for second in bodies[i + 1:]:
            assert first.box is not None and second.box is not None
            if _overlaps(first.box, second.box, OVERLAP_MM):
                px, py = _penetration(first.box, second.box)
                out.append(Violation(
                    "symbol_overlap",
                    f"{first.ref or first.lib_id} and {second.ref or second.lib_id} overlap by "
                    f"{_fmt(px)} x {_fmt(py)} mm near {_at_text(second.at)}; move one of them "
                    f"apart (their bodies are {_fmt_box(first.box)} and {_fmt_box(second.box)})",
                    sheet.name, second.at, (first.ref, second.ref)))
    return out


def _fmt_box(box: Box) -> str:
    return f"[{_fmt(box[0])},{_fmt(box[1])} .. {_fmt(box[2])},{_fmt(box[3])}]"


def _label_of(text: _Text) -> str:
    where = text.owner
    if text.kind == "property":
        return f"{where} {text.name} '{text.text}'" if where else f"{text.name} '{text.text}'"
    if text.kind == "label":
        return f"label '{text.text}'"
    return f"text '{text.text[:24]}'"


def _rule_text_overlap(sheet: _Sheet) -> list[Violation]:
    out: list[Violation] = []
    texts = sheet.texts
    for i, first in enumerate(texts):
        for second in texts[i + 1:]:
            if _overlaps(first.box, second.box, TEXT_OVERLAP_MM):
                out.append(Violation(
                    "text_overlap",
                    f"{_label_of(first)} overlaps {_label_of(second)} near {_at_text(second.at)}; "
                    f"move one of the two texts (the boxes are estimated from the font size, so "
                    f"a near miss is not reported)",
                    sheet.name, second.at, tuple(r for r in (first.owner, second.owner) if r)))
    for text in texts:
        if text.kind != "property":
            continue
        for body in sheet.bodies:
            if body.box is None or body.power or body.ref == text.owner:
                continue
            if _overlaps(text.box, body.box, TEXT_OVERLAP_MM):
                out.append(Violation(
                    "text_overlap",
                    f"{_label_of(text)} lies on top of {body.ref or body.lib_id} near "
                    f"{_at_text(text.at)}; move the text clear of that symbol",
                    sheet.name, text.at, tuple(r for r in (text.owner, body.ref) if r)))
    return out


_CELL_MM = 5.08


class _Nets:
    """Union-find over wires and the points that touch them. A point on a wire segment (within
    ``_POINT_KEY_MM``) is on that wire; wires are bucketed in ``_CELL_MM`` cells so a big sheet
    is not quadratic."""

    def __init__(self, sheet: _Sheet) -> None:
        self.parent = list(range(len(sheet.wires)))
        self.sheet = sheet
        self.cells: dict[tuple[int, int], list[int]] = {}
        for index, (a, b) in enumerate(sheet.wires):
            x0, x1 = sorted((a[0], b[0]))
            y0, y1 = sorted((a[1], b[1]))
            for cx in range(math.floor((x0 - _POINT_KEY_MM) / _CELL_MM), math.floor((x1 + _POINT_KEY_MM) / _CELL_MM) + 1):
                for cy in range(math.floor((y0 - _POINT_KEY_MM) / _CELL_MM), math.floor((y1 + _POINT_KEY_MM) / _CELL_MM) + 1):
                    self.cells.setdefault((cx, cy), []).append(index)
        # every wire end, pin, label and junction joins each wire it lies on (a wire end on
        # another wire's body joins the two, as KiCad connects them)
        probes = [(p, index) for index, (a, b) in enumerate(sheet.wires) for p in (a, b)]
        probes += [(p, None) for p in [q[2] for q in sheet.pins] + sheet.labels + sheet.junctions]
        for point, own in probes:
            for index in self.wires_at(point):
                if own is not None:
                    self.union(own, index)
        by_point: dict[tuple[int, int], int] = {}
        for point, _own in probes:  # points at one coordinate are one node
            on = self.wires_at(point)
            if on:
                for index in on:
                    self.union(by_point.setdefault(_key(point), on[0]), index)

    def wires_at(self, p: Point) -> list[int]:
        cell = (math.floor(p[0] / _CELL_MM), math.floor(p[1] / _CELL_MM))
        return [i for i in self.cells.get(cell, ()) if _on_segment(p, *self.sheet.wires[i])]

    def find(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra

    def wire_at(self, p: Point) -> int | None:
        on = self.wires_at(p)
        return self.find(on[0]) if on else None


def _rule_unlabelled(sheet: _Sheet, long_net: float) -> list[Violation]:
    nets = _Nets(sheet)
    members: dict[int, list[tuple[str, str, Point, bool]]] = {}
    for pin in sheet.pins:
        net = nets.wire_at(pin[2])
        if net is not None:
            members.setdefault(net, []).append(pin)
    labelled = {n for p in sheet.labels if (n := nets.wire_at(p)) is not None}
    wires_of: dict[int, list[tuple[Point, Point]]] = {}
    for index, wire in enumerate(sheet.wires):
        wires_of.setdefault(nets.find(index), []).append(wire)
    out: list[Violation] = []
    for net, pins in members.items():
        real = [p for p in pins if not p[3]]
        if net in labelled or len(real) != len(pins) or len({p[0] for p in real}) < 2:
            continue
        box = _bbox(p[2] for p in real)
        assert box is not None
        span = (box[2] - box[0]) + (box[3] - box[1])
        if span <= long_net:
            continue
        longest = max(wires_of[net], key=lambda w: abs(w[1][0] - w[0][0]) + abs(w[1][1] - w[0][1]))
        mid = ((longest[0][0] + longest[1][0]) / 2, (longest[0][1] + longest[1][1]) / 2)
        names = [f"{p[0]}.{p[1]}" if p[1] else p[0] for p in sorted(real)]
        shown = ", ".join(names[:4]) + (f" (+{len(names) - 4} more)" if len(names) > 4 else "")
        out.append(Violation(
            "net_unlabelled_between_blocks",
            f"the net joining {shown} runs {_fmt(span)} mm between "
            f"{len({p[0] for p in real})} symbols with no label, global label, hierarchical label "
            f"or power symbol; add a net label on it (for example on its wire at {_at_text(mid)}) "
            f"so a reader does not have to follow the wire",
            sheet.name, mid, tuple(sorted({p[0] for p in real}))))
    return out


def _label_wiring(sheet: _Sheet) -> tuple[list[Violation], dict[str, Any]]:
    """``label_only_wiring`` (module docstring)."""
    from boardproof import sheet_style

    supply = [re.compile(p, re.IGNORECASE) for p in sheet_style.DEFAULTS["power_patterns"]]
    nets = _Nets(sheet)

    def node(p: Point) -> Any:
        wire = nets.wire_at(p)
        return _key(p) if wire is None else wire

    pins: dict[Any, dict[tuple[int, int, int], tuple[int, str, Point]]] = {}
    supplied = {node(p) for p in sheet.bus_entries}
    for (ref, _number, at, power), owner in zip(sheet.pins, sheet.owners, strict=True):
        if not power:
            pins.setdefault(node(at), {})[(owner, *_key(at))] = (owner, ref, at)
        elif not ref.startswith("#FLG"):
            supplied.add(node(at))
    names: dict[Any, set[str]] = {}
    for text, at in sheet.names:
        names.setdefault(node(at), set()).add(text)
        if any(p.search(text) or p.search(text.replace("/", "_")) for p in supply):
            supplied.add(node(at))
    named: dict[str, set[Any]] = {}
    for net, texts in names.items():
        for text in texts:
            named.setdefault(text, set()).add(net)
    total, by_label, near = 0, 0, []
    for net, members in pins.items():
        if net in supplied:
            continue
        for owner, ref, at in members.values():
            if any(o != owner for o, _r, _a in members.values()):
                total += 1
                continue
            partners = [a for text in names.get(net, ()) for other in named[text] - {net}
                        for o, _r, a in pins.get(other, {}).values() if o != owner]
            if not partners:
                continue
            total += 1
            by_label += 1
            if min(abs(a[0] - at[0]) + abs(a[1] - at[1]) for a in partners) <= LABEL_NEAR_MM:
                near.append((ref, at))
    figures = {"connected_pins": total, "pins_by_label": by_label, "near_pins_by_label": len(near)}
    if total < LABEL_MIN_PINS or by_label < LABEL_SHARE * total or len(near) < LABEL_NEAR_SHARE * total:
        return [], figures
    refs = tuple(sorted({ref for ref, _at in near}))
    return [Violation(
        "label_only_wiring",
        f"{by_label} of {total} connected pins are joined by a label and no wire, {len(near)} of them to a pin within "
        f"{_fmt(LABEL_NEAR_MM)} mm ({', '.join(refs[:6])}{' ...' if len(refs) > 6 else ''}); draw real wires inside a block "
        f"and keep labels for nets between blocks and for supplies",
        sheet.name, min(at for _ref, at in near), refs)], figures


def _page_use(sheet: _Sheet, root: Any) -> tuple[list[Violation], dict[str, Any], list[str]]:
    """``poor_page_use`` (module docstring): warnings, figures, what could not be measured."""
    from boardproof import sheet_extents

    page = sheet_extents.page_size_mm(root)
    if page is None:
        return [], {}, ["the paper size cannot be read"]
    points = [p for wire in sheet.wires for p in wire] + sheet.labels
    for box in [b.box for b in sheet.bodies if b.box is not None] + [t.box for t in sheet.texts]:
        points += [box[:2], box[2:]]
    used = _bbox(points)
    if used is None:
        return [], {"page_mm": list(page)}, []
    share = (used[2] - used[0]) * (used[3] - used[1]) / (page[0] * page[1])
    figures = {"page_mm": list(page), "page_share": round(share, 3)}
    a4 = sheet_extents.PAPER_MM["A4"]
    if page[0] * page[1] <= a4[0] * a4[1] + 1 or share >= PAGE_SHARE:
        return [], figures, []
    return [Violation(
        "poor_page_use",
        f"the drawing covers {share:.1%} of a {_fmt(page[0])} x {_fmt(page[1])} mm page {_fmt_box(used)}; choose a smaller "
        f"paper (set_paper) or spread the blocks over the page",
        sheet.name, (used[0], used[1]))], figures, []


# ---------------------------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------------------------


def check_sheet(
    sheet: Any,
    *,
    name: str | None = None,
    grid_mm: float = DEFAULT_GRID_MM,
    long_net_mm: float = DEFAULT_LONG_NET_MM,
) -> SheetReport:
    """Grade one sheet: a path to a ``.kicad_sch`` or its parsed ``kicad_sch`` root
    (``write_layer.load``). Raises ``ReadabilityError`` for a token it cannot read."""
    if isinstance(sheet, (str, Path)):
        from boardproof import write_layer

        label = name or Path(sheet).name
        root = write_layer.load(sheet)
    else:
        label, root = name or "<sheet>", sheet
    model = _read_sheet(root, label)
    violations = [
        *_rule_symbol_overlap(model),
        *_rule_text_overlap(model),
        *_rule_wires(model, grid_mm),
        *_rule_unlabelled(model, long_net_mm),
        *model.value_problems,
        *model.model_problems,
    ]
    violations.sort(key=lambda v: (RULES.index(v.rule), v.at_mm or (0.0, 0.0), v.message))
    wiring, figures = _label_wiring(model)
    page, page_figures, page_gaps = _page_use(model, root)
    return SheetReport(label, tuple(violations), len(model.bodies), len(model.wires), tuple(wiring + page),
                       tuple(model.gaps + page_gaps), {**figures, **page_figures})


def check_project(root: str | Path, **options: Any) -> ProjectReport:
    """Grade every sheet reached from the root sheet (``sheet_tree.walk``: never a glob)."""
    from boardproof import sheet_tree

    return _check_tree(Path(root), sheet_tree.walk(root), **options)


def _check_tree(root_file: Path, tree: Any, **options: Any) -> ProjectReport:
    from boardproof import sheet_style, sheet_tree

    reports = []
    for path in tree.files:
        name = tree.rel(path)
        try:
            reports.append(check_sheet(sheet_tree.parsed_sheet(tree, path), name=name, **options))
        except Exception as exc:  # noqa: BLE001 - a sheet that cannot be read is reported, never read as clean
            reports.append(SheetReport(name, (), 0, 0, not_measured=(f"the sheet cannot be read ({type(exc).__name__}: {exc})",)))
    problems = list(tree.problems)
    if tree.files:
        problems += filter(None, [sheet_style._other_roots(root_file, tree), sheet_style._parent_project(root_file)])
    return ProjectReport(tuple(reports), tuple(problems))


def check_schematic_readability(sch_path: str, root_sch: str | None = None, detail: bool = False) -> dict[str, Any]:
    """The tool: every sheet of the project, from its root."""
    from boardproof import output_detail, sheet_authoring, sheet_style

    try:
        root_file, tree = sheet_style._tree(sch_path, root_sch)
    except sheet_authoring.SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)
    report = _check_tree(root_file, tree)
    gaps = [{"sheet": "", "reason": why} for why in report.problems]
    gaps += [{"sheet": s.sheet, "reason": why} for s in report.sheets for why in s.not_measured]
    found = [{"severity": severity, **v.as_dict()} for severity, part in (("error", "violations"), ("warning", "warnings"))
             for s in report.sheets for v in getattr(s, part)]
    listed = output_detail.capped("findings", found, detail, None)
    return {
        "status": "incomplete" if gaps else "ok", "ok": not gaps, "written": False, "root": tree.rel(root_file),
        **({"reason": f"{len(gaps)} thing(s) could not be measured (not_measured); the sheets are not judged readable"} if gaps else {}),
        "passed": report.passed, "counts": report.by_rule(),
        "warning_counts": {r: sum(1 for f in found if f["rule"] == r) for r in WARNING_RULES},
        "sheets": [{"sheet": s.sheet, "passed": s.passed and not report.problems, "violations": len(s.violations),
                    "warnings": len(s.warnings), **s.measured} for s in report.sheets],
        "not_measured": gaps, **listed,
        **({"detail_note": f"findings is cut to the first {output_detail.FINDINGS_LIMIT}; pass detail=true for every one."}
           if listed["findings_truncated"] else {}),
        "not_checked": list(NOT_CHECKED),
    }


_WORST_FIRST = (*WARNING_RULES, *RULES)
_WORST = 5


def readability_note(sch_path: str | Path) -> dict[str, Any]:
    """The check's result for another tool's answer (``sch_run_erc``, ``check_connectivity``; issue 923): over the sheet given and
    the sheets below it, the files those tools read. A warning beside their result: it changes no verdict of theirs. It never
    raises: what stops the check is ``incomplete``."""
    try:
        report = check_project(sch_path)
        found = [v for s in report.sheets for v in (*s.warnings, *s.violations)]
        gaps = list(report.problems) + [f"{s.sheet}: {why}" for s in report.sheets for why in s.not_measured]
    except Exception as exc:  # noqa: BLE001 - a check that stops is never a clean sheet
        return {"verdict": "incomplete", "not_measured": [f"{type(exc).__name__}: {exc}"], "note": _NOTE}
    found.sort(key=lambda v: _WORST_FIRST.index(v.rule))
    counts = Counter(v.rule for v in found)
    first = {v.rule: v for v in reversed(found)}  # one of each rule before a second of any
    worst = sorted(found, key=lambda v: (v is not first[v.rule], _WORST_FIRST.index(v.rule)))[:_WORST]
    return {
        "verdict": "incomplete" if gaps else "findings" if found else "no_findings",
        "counts": {rule: counts[rule] for rule in _WORST_FIRST if counts[rule]},
        "worst": [{"rule": v.rule, "sheet": v.sheet, "at_mm": list(v.at_mm) if v.at_mm else None, "what": v.message[:160]}
                  for v in worst],
        **({"not_measured": gaps[:_WORST]} if gaps else {}),
        "note": _NOTE,
    }


_NOTE = ("A warning on readability, not an electrical result: the drawing is not done until check_schematic_readability "
         "(schematic toolset) has no findings.")


def summarise(reports: Sequence[ProjectReport]) -> dict[str, Any]:
    """The baseline figures over projects: sheets, how many pass, violations per rule."""
    sheets = [s for r in reports for s in r.sheets]
    by_rule = Counter()
    failing = Counter()
    for s in sheets:
        for rule, count in s.by_rule().items():
            by_rule[rule] += count
            failing[rule] += 1 if count else 0
    return {
        "projects": len(reports),
        "sheets": len(sheets),
        "sheets_passing": sum(1 for s in sheets if s.passed),
        "violations_by_rule": {rule: by_rule.get(rule, 0) for rule in RULES},
        "sheets_failing_by_rule": {rule: failing.get(rule, 0) for rule in RULES},
    }


def main(argv: Sequence[str] | None = None) -> int:
    """``python -P -m boardproof.schematic_readability <root.kicad_sch | directory> ...``: print the
    figures (a directory is searched for ``*.kicad_sch`` roots, one per project: the
    sheet named like its ``.kicad_pro``). Exit 1 when a file given by name does not pass, or a directory
    holds no project; a directory is a baseline over many projects and exits 0 whatever it grades."""
    args = list(sys.argv[1:] if argv is None else argv)
    roots: list[tuple[Path, bool]] = []  # root, named as a file
    empty = not args
    for arg in args:
        path = Path(arg)
        if path.is_dir():
            found = sorted(p.with_suffix(".kicad_sch") for p in path.rglob("*.kicad_pro") if p.with_suffix(".kicad_sch").is_file())
            empty = empty or not found
            roots.extend((p, False) for p in found)
        else:
            roots.append((path, True))
    reports = [check_project(root) for root, _named in roots]
    for (root, _named), report in zip(roots, reports, strict=True):
        for sheet in report.sheets:
            verdict = "INCOMPLETE" if sheet.not_measured else "PASS" if sheet.passed else "FAIL"
            print(f"{root.parent.name}/{sheet.sheet}: {verdict} {sheet.by_rule()}")
            for why in sheet.not_measured:
                print(f"{root.parent.name}/{sheet.sheet}: not measured: {why}")
            for warning in sheet.warnings:
                print(f"{root.parent.name}/{sheet.sheet}: warning {warning.rule}: {warning.message}")
        for problem in report.problems:
            print(f"{root.parent.name}: sheet-tree problem: {problem}")
    summary = summarise(reports)
    print(f"{summary['sheets_passing']} of {summary['sheets']} sheets in {summary['projects']} projects pass")
    for rule in RULES:
        print(f"  {rule}: {summary['violations_by_rule'][rule]} violations on "
              f"{summary['sheets_failing_by_rule'][rule]} sheets")
    failed = any(named and not report.passed for (_root, named), report in zip(roots, reports, strict=True))
    return 1 if failed or empty else 0


if __name__ == "__main__":
    raise SystemExit(main())
