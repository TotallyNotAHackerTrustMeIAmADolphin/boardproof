"""The box of a placed symbol on a schematic sheet (GitHub issue 90).

``symbol_box`` is computed from the raw geometry of the library symbol in the sheet file
(``lib_symbols``): the graphics of the placed unit and body style (rectangle, polyline, bezier
control points, circle, arc with its axis extremes) and the pins that are not hidden, transformed
with the raw ``(at x y angle)`` and ``(mirror ...)`` of the placed symbol (``sheet_editing.place``,
measured against kicad-cli's netlist). The box is therefore the symbol's graphics plus its pin
connection points and pin lines. It is NOT KiCad's graphics-only body box
(``LIB_SYMBOL::GetBodyBoundingBox`` with ``aIncludePins`` false, eeschema/lib_symbol.cpp), which
skips pins; it corresponds to ``aIncludePins`` true for the pin lines, without the pin name and
number texts that KiCad's pin box adds. Like KiCad's, it skips fields and hidden pins. Texts and
text boxes inside the library symbol and the stroke width are not counted either (centre lines).
Bezier curves contribute their control points, so a box around a curved part can be slightly too
large. Only the box "pins" exists. No ``kicad_tools`` position property is read.
"""

from __future__ import annotations

import math

from kicad_tools.sexp import SExp

from boardproof import sheet_editing as se
from boardproof.raw_geometry import arc_extent

Box = tuple[float, float, float, float]


def _hidden(pin: SExp) -> bool:
    for child in pin.children:
        if child.is_atom and str(child.value) == "hide":
            return True
        if not child.is_atom and child.name == "hide":
            return not (child.children and str(child.children[0].value) == "no")
    return False


def _geometry_points(sub: SExp) -> list[tuple[float, float]]:
    """Library-frame points (Y up) whose bounding box is that of the graphics and visible pins of one sub-symbol."""
    pts: list[tuple[float, float]] = []

    def xy(node: SExp, tag: str) -> tuple[float, float] | None:
        found = node.find_children(tag)
        return (found[0].get_float(0), found[0].get_float(1)) if found else None

    for item in sub.children:
        if item.is_atom:
            continue
        if item.name == "rectangle":
            a, b = xy(item, "start"), xy(item, "end")
            pts += [p for p in (a, b) if p]
        elif item.name in ("polyline", "bezier"):
            holder = item.find_children("pts")
            if holder:
                pts += [(p.get_float(0), p.get_float(1)) for p in holder[0].find_children("xy")]
        elif item.name == "circle":
            c, r = xy(item, "center"), item.find_children("radius")
            if c and r:
                rad = r[0].get_float(0)
                pts += [(c[0] - rad, c[1] - rad), (c[0] + rad, c[1] + rad)]
        elif item.name == "arc":
            a, m, b = xy(item, "start"), xy(item, "mid"), xy(item, "end")
            if a and m and b:
                pts += arc_extent(a, m, b) or [a, m, b]
        elif item.name == "pin" and not _hidden(item):
            at = item.find_children("at")
            if not at:
                continue
            px, py = at[0].get_float(0), at[0].get_float(1)
            pts.append((px, py))
            angle = math.radians(at[0].get_float(2) if len(at[0].children) > 2 else 0.0)
            length = item.find_children("length")
            reach = length[0].get_float(0) if length else 0.0
            pts.append((px + reach * math.cos(angle), py + reach * math.sin(angle)))
    return pts


def symbol_box(root: SExp, symbol: SExp) -> Box | None:
    """``(x0, y0, x1, y1)`` on the sheet (Y down) of one placed symbol, from the raw ``(at ...)`` of the
    symbol and the raw geometry of its library symbol; None when the sheet holds no geometry for it."""
    lib = se._lib_symbol(root, symbol)
    if lib is None:
        return None
    sx, sy, rot = se._at(symbol)
    mirror = se._mirror(symbol)
    unit = (symbol.find_children("unit")[0].get_int(0) if symbol.find_children("unit") else 1) or 1
    style = (symbol.find_children("body_style")[0].get_int(0) if symbol.find_children("body_style") else 1) or 1
    points: list[tuple[float, float]] = []
    for sub in [lib, *se._kids(lib, "symbol")]:
        if sub is not lib:
            parts = (sub.get_string(0) or "").rsplit("_", 2)
            if len(parts) < 3 or not (parts[1].isdigit() and parts[2].isdigit()):
                continue
            if int(parts[1]) not in (0, unit) or int(parts[2]) not in (0, style):
                continue
        points += _geometry_points(sub)
    if not points:
        return None
    # rectangles, circles and arcs are given as corner or extreme points: transform every point, take the box
    placed = [se.place(px, py, rot, mirror) for px, py in points]
    xs, ys = [sx + p[0] for p in placed], [sy + p[1] for p in placed]
    return (min(xs), min(ys), max(xs), max(ys))


# --------------------------------------------------------------------------- items


# --------------------------------------------------------------------------- planning


# --------------------------------------------------------------------------- entry points
