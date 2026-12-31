"""Find what lies on top of what on the sheets of a project (GitHub issue 95, tool ``find_overlaps``).

Read-only: it writes nothing, makes no scratch copy and takes no lock. Every sheet file of the project's
sheet tree is read once from its raw S-expression tree (``sheet_tree.parsed_sheet``); no ``kicad_tools``
position or geometry property is read. Frame: sheet millimetres, x right, y down.

The kinds of finding (``KINDS``), each with its two (or one) items, their uuids, a position and the
numbers behind it:

``symbol_symbol``
    The boxes of two placed symbols (or hierarchical sheet symbols) overlap by more than ``BODY_MM`` in
    both axes. A symbol's box is the one ``sheet_align.symbol_box`` computes from the raw library geometry
    in the sheet file and the raw ``(at ...)``/``(mirror ...)`` of the placed symbol: its graphics plus the
    connection points and lines of its visible pins. A sheet symbol's box is its raw ``(at x y)`` and
    ``(size w h)``. Power symbols (a ``(power)`` library symbol, a ``#`` reference) are skipped: they sit
    on a pin by design. Boxes that only touch (two pins meeting at one wire end) are not an overlap.
``text_text``
    Two visible texts (symbol properties, every visible field, power symbols' Value included; labels, free text) whose boxes overlap by more than ``TEXT_MM`` in both axes.
``text_symbol``
    A visible text over the box of a symbol it does not belong to. A label is not reported against a
    symbol that has a pin on the label's anchor (a label on a pin sits next to its part).
``text_wire``
    A visible text whose box a wire crosses (more than ``TEXT_WIRE_MM`` of the wire inside the box,
    shrunk by ``TEXT_INSET_MM`` on every side). A label is not reported against a wire that touches its
    anchor (the wire it names).
``wire_through_pin``
    A wire whose interior (not an end) runs over a pin of a symbol or a sheet symbol, with no junction
    on that point. KiCad 10 joins a pin only to a wire END or a junction, so such a pin joins nothing: the
    pin looks wired and is not (KiCad 11 joins it unless the pin type is no_connect, ``version_reading``; measured with kicad-cli's netlist in tests/test_find_overlaps.py).

``label_over_own_symbol``
    A label whose anchor is on a visible pin of a symbol or sheet symbol S (the pin-attachment test of
    ``text_symbol``, which skips exactly these pairs) and whose estimated text box overlaps S's box by more
    than ``TEXT_MM`` in both axes: the text runs into its own part. The label box uses the label's raw
    stored justification and angle, and 180 is drawn as 0 and 270 as 90 (left runs right or up, right runs left or down); a label
    on a pin whose text runs away from the part is not reported.
``text_hidden_behind_symbol``
    A property text of another symbol (Reference, Value) or a free text whose box is partly or wholly
    behind the box of a symbol, DNP or not (``dnp`` in the finding, from the raw ``(dnp yes)``), with
    ``covered_fraction``: the part of the text box inside the symbol box. Own texts and labels are not
    read here (labels are ``label_over_own_symbol`` or ``text_symbol``). Every such pair is ALSO reported
    as ``text_symbol``; this kind adds the share and the DNP flag.
``pin_on_wire``
    A visible pin of a symbol or sheet symbol (not a power symbol) that has no stub of its own of at least ``MIN_STUB_MM``
    (1.27 mm) to the rail (issues 262 and 265): the pin lies on the interior of a wire, with or without a junction (the rail runs
    straight through it), or two or more wire ends meet on it (a rail split at the pin, ``split`` true; ``shape`` is branch for 3 or more ends, straight for two collinear ends, corner for two at an angle), or its only wire is
    shorter than 1.27 mm and ends on a rail (``stub`` in mm). ``junction`` says whether a junction sits on the pin. An interior pin
    with no junction is also a ``wire_through_pin``. A pin with a single wire of at least 1.27 mm and the pins of power symbols are
    not read (a power symbol on a short stub is ``short_stub_to_power``).
``short_stub_to_power``
    A visible pin of a symbol or sheet symbol (not a power symbol) joined to the pin of a power symbol (GND, +5V, ...) by wire
    shorter than ``MIN_STUB_MM`` (1.27 mm), or by no wire at all (the power symbol sits on the pin; ``length`` 0): ``length`` is the
    wire length along the connection, ``pin`` the part's pin. Wire length is summed along wires that meet end to end; a pin with
    no wire path to a power symbol is not read (issue 265).
``pin_on_pin``
    A visible pin of one symbol or sheet symbol (not a power symbol) on the very point of a visible pin of ANOTHER such part, with
    no wire touching the point (issue 265). One finding per point: ``items`` lists every part there and ``parts`` counts them (issue 270).
    Two pins of one part on one point are not read. A junction on the point is a
    ``pin_on_wire`` (the wires there), and a power symbol on a pin is ``short_stub_to_power`` with length 0.
``label_on_pin``
    A label (local, global or hierarchical) on a visible pin of a symbol or sheet symbol (not a power symbol), or joined to one by
    less than ``MIN_STUB_MM`` of wire (issue 523, ``label_stubs.nearest_pin``): ``length`` is that wire length, 0 on the pin, ``pin``
    the nearest pin. One finding per label. Hidden pins and the pins of power symbols are not read. The fix is ``propose_label_stubs``.
``outside_page``
    A symbol, sheet symbol, label, free text or visible property text whose box reaches beyond the drawing
    frame (``FRAME_MARGIN_MM`` inside the page edge) of the sheet's own page, with how many mm over the
    frame and over the paper edge in each direction. The page is the raw ``(paper ...)`` token read by
    ``sheet_extents.page_size_mm``, origin at the page's top left corner. Wires, junctions and graphic
    shapes are not checked. A custom drawing sheet (``page_layout_descr_file`` of the project) or an
    unreadable ``.kicad_pro`` makes the frame unknown: only the paper edge is checked and a
    ``frame_unknown`` entry is listed in ``skipped``. A paper token that cannot be read gives a
    ``paper_unreadable`` entry, never a clean sheet. A sheet symbol is a box on its PARENT sheet.

``text_over_own_graphics``
    A property text of a symbol, power symbols included, with more than ``OWN_LINE_MM`` of that symbol's OWN drawn
    lines inside its box shrunk by ``TEXT_INSET_MM`` (``_own_strokes``; issue 511). A text inside the body that no line
    crosses is not reported.

``wire_over_body``
    A wire with more than ``BODY_MM`` of itself inside the body of a part, ``BODY_MM`` in from the body's edge (issue 813). The
    body of a symbol is the convex hull of the drawn shapes of its placed unit and body style (``_bodies``), so a wire past the
    corner of a triangle is none; the body of a sheet symbol is its rectangle. Pins and texts are no part of it. A wire from
    one pin of a part to another of its pins that touches the body is one too, along the hull's edge as well. A wire that comes
    from outside to the part's own pin of length 0 inside the body, at most ``OWN_PIN_MM`` from its edge, is none
    (``_reaches_own_pin``): that much of a wire can be hidden.

``text_over_pin_text``
    A label, free text or visible property text whose box overlaps by more than ``TEXT_MM`` in both axes a
    visible pin number or pin name of a placed symbol (issue 225; boxes from ``_pin_text_boxes``: hidden
    pins, hidden numbers and names, empty and ``~`` names, names of a symbol whose offset is 0 and power
    symbols give none). A label on a pin whose text runs along the pin line over its number is one.

Global and hierarchical label boxes are their shape and text (``readability._shape_label_box``, issue 225).

Text boxes are ESTIMATES, because the stroke font's extent is not in the file: the same estimate as
``schematic_readability`` (the sum of a measured per-character advance after KiCad markup is resolved, a local label placed by both stored justify words at the stored angle modulo 180, issue 266) and
every finding that involves a text says ``estimated: true``. The box of a placed symbol's property text is put where
KiCad draws it (issue 223, ``sheet_property_arrange.drawn_box``, the rule measured in issue 221): the stored angle is
relative to the symbol, a turn of 90 or 180 degrees and a mirror swap the justify words as drawn. A near miss is not reported.
The answer lists the overlaps first and counts the ``WIRING_KINDS`` apart (issue 809). What cannot be judged (``_affected``) makes
it incomplete. What is compared is said in ``COMPARED``; items left out by design are counted per sheet in ``not_compared`` (``_unread``);
it does not change the status.

This is a layout aid: no finding is a verdict on the schematic, and an empty list says nothing about ERC.
"""

from __future__ import annotations

import json
import math
from itertools import pairwise
from pathlib import Path
from typing import Any

from boardproof import connectivity_check, field_check, label_stubs, output_detail, sheet_align, sheet_authoring, sheet_editing as se, sheet_extents, sheet_tree
from boardproof import schematic_readability as readability
from boardproof.sheet_authoring import SheetAuthoringError
from boardproof.sheet_property_arrange import drawn_box

KINDS = ("symbol_symbol", "text_text", "text_symbol", "text_wire", "wire_through_pin", "outside_page",
         "label_over_own_symbol", "text_hidden_behind_symbol", "text_over_pin_text", "pin_on_wire", "short_stub_to_power", "pin_on_pin",
         "text_over_own_graphics", "label_on_pin", "wire_over_body")
# One schematic grid pitch: the shortest wire the peer who asked for issue 265 accepts between a pin and its power symbol
# (KiCad's default schematic grid is 50 mil = 1.27 mm).
MIN_STUB_MM = 1.27
# The default drawing sheet's frame lies 10 mm inside the page on every side. Measured: the SVG that kicad-cli 10.0.7
# exports draws the outer frame line 10 mm from each edge of A4 landscape and A3 portrait
# (tests/test_find_overlaps_outside_page.py reads it back).
FRAME_MARGIN_MM = 10.0
BODY_MM = readability.OVERLAP_MM  # boxes must overlap by more than this in both axes
TEXT_MM = readability.TEXT_OVERLAP_MM  # the same for the (estimated) text boxes
TEXT_INSET_MM = 0.25
TEXT_WIRE_MM = 0.5
# issue 809: the length of a symbol's own lines inside its own text's shrunk box that counts. The box of one line of text is 0.77 mm
# high, so with TEXT_WIRE_MM a line ending in the middle of the text (0.39 mm, a power symbol's name over its own stem) never counted.
OWN_LINE_MM = 0.1
# issue 813: the longest way from a zero-length pin out of its own body that is no wire across it (a test point's circle)
OWN_PIN_MM = 1.27
# the kinds about how a pin is wired; they are counted apart from what a reader sees as one thing drawn over another
WIRING_KINDS = ("pin_on_wire", "short_stub_to_power", "pin_on_pin", "label_on_pin")
# the kinds that compare texts, so a text the finder does not read leaves them unjudged
_TEXT_KINDS = ("text_text", "text_symbol", "text_wire", "text_hidden_behind_symbol", "text_over_pin_text", "text_over_own_graphics",
               "outside_page")
# root nodes of a sheet that the finder reads, or that draw nothing
_READ_OR_UNDRAWN = frozenset((
    "version", "generator", "generator_version", "uuid", "paper", "title_block", "lib_symbols", "symbol", "sheet", "label",
    "global_label", "hierarchical_label", "text", "wire", "junction", "sheet_instances", "symbol_instances", "embedded_fonts",
    "embedded_files", "bus_alias", "group"))
# root nodes drawn on a sheet that no kind looks at by design: counted in not_compared (their property fields are walked like any)
_LEFT_OUT = frozenset(("polyline", "rectangle", "circle", "arc", "bezier", "rule_area", "image", "bus", "bus_entry", "no_connect",
                       "text_box", "table", "netclass_flag", "directive_label"))
# the two things each kind looks at, said in every answer (issue 809). A "part" is a symbol that is not a
# power symbol, or a sheet symbol; a "field" a visible property of a symbol or sheet symbol. What the readers leave out (an
# explanation, not a promise): hidden pins, numbers and names, empty and ~ pin texts, a symbol that draws nothing.
COMPARED = {
    "symbol_symbol": "the body of a part against the body of another part",
    "text_text": "a label, free text or field against another label, free text or field",
    "text_symbol": "a label, free text or field against the body of a part or power symbol it does not belong to (a label on a pin of that body excepted)",
    "text_wire": "a label, free text or field against a wire (a label not against a wire at its anchor)",
    "wire_through_pin": "a wire against a visible pin of a part or power symbol with no junction on it",
    "outside_page": "a part, power symbol, label, free text or field against the frame and the paper edge of its sheet",
    "label_over_own_symbol": "a label on a visible pin against the body of that part",
    "text_hidden_behind_symbol": "a field or free text against the body of a part it does not belong to",
    "text_over_pin_text": "a label, free text or field against a visible pin number, or a pin name drawn inside the body (name offset above 0), of a placed symbol that is not a power symbol",
    "pin_on_wire": "a visible pin of a part against the wires",
    "short_stub_to_power": "a visible pin of a part against the pin of a power symbol and the wire between them",
    "pin_on_pin": "a visible pin of a part against a visible pin of another part",
    "text_over_own_graphics": "a field of a symbol against the drawn lines of that same symbol",
    "label_on_pin": "a label against the visible pins of parts",
    "wire_over_body": "a wire against the body of a part (the convex hull of its drawn shapes, pins and texts left out; the last "
                      "1.27 mm or less of a wire coming from outside to the part's own visible pin of length 0 excepted; a wire from one of its pins to another counts along the edge too; a power symbol and a symbol whose shapes span no area have no body)",
}
MAX_MAX = 5000
NOT_PROOF = ("The search reads the usual visible items only; an empty result is no proof that nothing overlaps, so look at a picture "
             "of the sheet (render_schematic_diagnostic).")

Box = tuple[float, float, float, float]


# --------------------------------------------------------------------------- label shapes and pin texts (issue 225)

_NUMBER_GAP_MM = 0.36  # measured: a pin number sits this far from its pin line (above a horizontal pin, left of a vertical one)
_DEFAULT_NAME_OFFSET = 0.508


def _flag(node: Any, name: str) -> bool:
    """The library symbol carries ``(name (hide yes))`` or ``(name hide)`` (also inside ``pin_names`` beside an offset)."""
    for c in se._kids(node, name):
        if any(a.is_atom and a.value == "hide" for a in c.children):
            return True
        if any(not a.is_atom and a.name == "hide" and (not a.values or str(a.values[0]) != "no") for a in c.children):
            return True
    return False


def _pin_text_boxes(root: Any, node: Any) -> list[tuple[str, str, str, Box]]:
    """``(what, pin number, text, box)`` of the visible pin numbers and pin names of one placed symbol, as KiCad draws them
    (issue 225, kicad-cli svg over turns and mirrors). A pin number is centred on the middle of its pin line, 0.36 mm above a
    horizontal pin and left of a vertical one; a pin name starts ``offset`` (the library's pin_names offset, 0.508 mm when it names
    none) past the inner end of the line and runs into the body. Hidden pins, hidden numbers and names, and the names of a symbol
    whose offset is 0 (drawn outside the body: not measured) give nothing."""
    lib = se._lib_symbol(root, node)
    if lib is None:
        return []
    sx, sy, rot = se._at(node)
    mirror = se._mirror(node)
    unit = (node.find_children("unit")[0].get_int(0) if node.find_children("unit") else 1) or 1
    style = (node.find_children("body_style")[0].get_int(0) if node.find_children("body_style") else 1) or 1
    show_numbers = not _flag(lib, "pin_numbers")
    names_node = se._kids(lib, "pin_names")
    offset = _DEFAULT_NAME_OFFSET
    if names_node and names_node[0].find_children("offset"):
        offset = names_node[0].find_children("offset")[0].get_float(0)
    show_names = not _flag(lib, "pin_names") and offset > 0
    out: list[tuple[str, str, str, Box]] = []
    for sub in [lib, *se._kids(lib, "symbol")]:
        if sub is not lib:
            parts = (sub.get_string(0) or "").rsplit("_", 2)
            if len(parts) < 3 or not (parts[1].isdigit() and parts[2].isdigit()):
                continue
            if int(parts[1]) not in (0, unit) or int(parts[2]) not in (0, style):
                continue
        for pin in se._kids(sub, "pin"):
            at = pin.find_children("at")
            length = pin.find_children("length")
            if not at or not length or se._pin_hidden(pin):
                continue
            px, py = at[0].get_float(0), at[0].get_float(1)
            angle = math.radians(at[0].get_float(2) if len(at[0].children) > 2 else 0.0)
            ln = length[0].get_float(0)
            ox, oy = se.place(px, py, rot, mirror)
            ix, iy = se.place(px + ln * math.cos(angle), py + ln * math.sin(angle), rot, mirror)
            ox, oy, ix, iy = sx + ox, sy + oy, sx + ix, sy + iy
            horizontal = abs(ix - ox) >= abs(iy - oy)
            sign = (1 if ix > ox else -1) if horizontal else (1 if iy > oy else -1)
            number = pin.find_children("number")
            for what, shown in (("number", show_numbers), ("name", show_names)):
                child = pin.find_children(what)
                text = (child[0].get_string(0) or "") if child else ""
                if not shown or text in ("", "~"):
                    continue
                size = readability._font_size(child[0].find("effects"))
                width, height = readability._text_width(text, size), size[1]
                if what == "number":
                    mx, my = (ox + ix) / 2, (oy + iy) / 2
                    if horizontal:
                        box = (mx - width / 2, oy - _NUMBER_GAP_MM - height, mx + width / 2, oy - _NUMBER_GAP_MM)
                    else:
                        box = (ox - _NUMBER_GAP_MM - height, my - width / 2, ox - _NUMBER_GAP_MM, my + width / 2)
                elif horizontal:
                    x0 = ix + offset if sign > 0 else ix - offset - width
                    box = (x0, iy - height / 2, x0 + width, iy + height / 2)
                else:
                    y0 = iy + offset if sign > 0 else iy - offset - width
                    box = (ix - height / 2, y0, ix + height / 2, y0 + width)
                out.append((what, (number[0].get_string(0) or "") if number else "", text, box))
    return out


# --------------------------------------------------------------------------- the drawn lines of one symbol (issue 511)

_CURVE_STEPS = 32


def _xy(node: Any, name: str) -> tuple[float, float] | None:
    found = node.find_children(name)
    return (found[0].get_float(0), found[0].get_float(1)) if found else None


def _arc(start: tuple[float, float], mid: tuple[float, float], end: tuple[float, float]) -> list[tuple[float, float]]:
    """Points along the arc from ``start`` through ``mid`` to ``end``; the two chords when the three lie on a line."""
    (ax, ay), (bx, by), (cx, cy) = start, mid, end
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9:
        return [start, mid, end]
    a2, b2, c2 = ax * ax + ay * ay, bx * bx + by * by, cx * cx + cy * cy
    ox = (a2 * (by - cy) + b2 * (cy - ay) + c2 * (ay - by)) / d
    oy = (a2 * (cx - bx) + b2 * (ax - cx) + c2 * (bx - ax)) / d
    first, via, last = (math.atan2(y - oy, x - ox) for x, y in (start, mid, end))
    turn = (last - first) % (2 * math.pi)
    if (via - first) % (2 * math.pi) > turn:  # mid is on the other way round
        turn -= 2 * math.pi
    radius = math.hypot(ax - ox, ay - oy)
    return [(ox + radius * math.cos(first + turn * i / _CURVE_STEPS), oy + radius * math.sin(first + turn * i / _CURVE_STEPS))
            for i in range(_CURVE_STEPS + 1)]


def _shape_lines(sub: Any) -> list[list[tuple[float, float]]]:
    """The drawn lines of one library sub-symbol, each a point list in library coordinates: polylines, beziers (their control
    polygon), rectangles, circles, arcs and the lines of the visible pins."""
    out: list[list[tuple[float, float]]] = []
    for node in se._kids(sub, "polyline") + se._kids(sub, "bezier"):
        for pts in node.find_children("pts"):
            out.append([(p.get_float(0), p.get_float(1)) for p in pts.find_children("xy")])
    for node in se._kids(sub, "rectangle"):
        a, b = _xy(node, "start"), _xy(node, "end")
        if a and b:
            out.append([a, (b[0], a[1]), b, (a[0], b[1]), a])
    for node in se._kids(sub, "circle"):
        centre, radius = _xy(node, "center"), node.find_children("radius")
        if centre and radius:
            r = radius[0].get_float(0)
            out.append([(centre[0] + r * math.cos(2 * math.pi * i / _CURVE_STEPS), centre[1] + r * math.sin(2 * math.pi * i / _CURVE_STEPS))
                        for i in range(_CURVE_STEPS + 1)])
    for node in se._kids(sub, "arc"):
        a, m, b = _xy(node, "start"), _xy(node, "mid"), _xy(node, "end")
        if a and m and b:
            out.append(_arc(a, m, b))
    for pin in se._kids(sub, "pin"):
        at, length = pin.find_children("at"), pin.find_children("length")
        if at and length and not se._pin_hidden(pin):
            x, y, ln = at[0].get_float(0), at[0].get_float(1), length[0].get_float(0)
            angle = math.radians(at[0].get_float(2) if len(at[0].children) > 2 else 0.0)
            out.append([(x, y), (x + ln * math.cos(angle), y + ln * math.sin(angle))])
    return out


def _own_strokes(root: Any, node: Any) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """The segments, on the sheet, of the lines KiCad draws for one placed symbol (its unit and body style, turned and mirrored)."""
    lib = se._lib_symbol(root, node)
    if lib is None:
        return []
    sx, sy, rot = se._at(node)
    mirror = se._mirror(node)
    unit = (node.find_children("unit")[0].get_int(0) if node.find_children("unit") else 1) or 1
    style = (node.find_children("body_style")[0].get_int(0) if node.find_children("body_style") else 1) or 1
    segments = []
    for sub in [lib, *se._kids(lib, "symbol")]:
        if sub is not lib:
            parts = (sub.get_string(0) or "").rsplit("_", 2)
            if len(parts) < 3 or not (parts[1].isdigit() and parts[2].isdigit()):
                continue
            if int(parts[1]) not in (0, unit) or int(parts[2]) not in (0, style):
                continue
        for line in _shape_lines(sub):
            placed = [(sx + p[0], sy + p[1]) for p in (se.place(x, y, rot, mirror) for x, y in line)]
            segments += list(pairwise(placed))
    return segments


# --------------------------------------------------------------------------- the body of one part (issue 813)

_SHAPES = frozenset(("polyline", "bezier", "rectangle", "circle", "arc"))
_SUB_NODES = _SHAPES | {"pin", "text", "text_box", "unit_name"}
# what a library symbol holds beside its shapes and units; anything else may be drawn and is not known
_LIB_NODES = _SUB_NODES | {"symbol", "property", "pin_names", "pin_numbers", "power", "exclude_from_sim", "in_bom", "on_board",
                           "in_pos_files", "embedded_fonts", "embedded_files", "duplicate_pin_numbers_are_jumpers",
                           "jumper_pin_groups", "body_styles"}


def _hull(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """The convex hull of ``points``, counter-clockwise (monotone chain); empty when they span no area."""
    pts = sorted(set(points))

    def half(seq: list) -> list:
        out: list = []
        for p in seq:
            while len(out) > 1 and (out[-1][0] - out[-2][0]) * (p[1] - out[-2][1]) - (out[-1][1] - out[-2][1]) * (p[0] - out[-2][0]) <= 1e-9:
                out.pop()
            out.append(p)
        return out[:-1]

    hull = half(pts) + half(pts[::-1])
    return hull if len(hull) > 2 else []


def _shape_points(shape: Any) -> list[tuple[float, float]] | None:
    """Points of one library shape in library coordinates, None when its geometry cannot be read."""
    if shape.name in ("polyline", "bezier"):
        pts = [(p.get_float(0), p.get_float(1)) for n in shape.find_children("pts") for p in n.find_children("xy")]
        return pts if pts and all(None not in p for p in pts) else None
    if shape.name == "rectangle":
        a, b = _xy(shape, "start"), _xy(shape, "end")
        return [a, (b[0], a[1]), b, (a[0], b[1])] if a and b and None not in a + b else None
    if shape.name == "circle":
        centre, radius = _xy(shape, "center"), shape.find_children("radius")
        r = radius[0].get_float(0) if radius else None
        if not centre or None in centre or r is None:
            return None
        return [(centre[0] + r * math.cos(2 * math.pi * i / _CURVE_STEPS), centre[1] + r * math.sin(2 * math.pi * i / _CURVE_STEPS))
                for i in range(_CURVE_STEPS)]
    a, m, b = _xy(shape, "start"), _xy(shape, "mid"), _xy(shape, "end")
    return _arc(a, m, b) if a and m and b and None not in a + m + b else None


def _units(node: Any, use_keys: tuple[Any, ...]) -> set[int]:
    """The units KiCad may draw for a placed symbol on a sheet used under ``use_keys`` (``sheet_tree.path_key``): those of its
    instance entries at such a path, whatever project name they carry, as kicad-cli reads them. For a use with no entry at its
    path nothing is proven, so the symbol's own unit and the units of all its entries count."""
    own = (node.find_children("unit")[0].get_int(0) if node.find_children("unit") else 1) or 1
    entries = [(sheet_tree.path_key(path.get_string(0) or ""), path.find_children("unit"))
               for instances in node.find_children("instances") for project in instances.find_children("project")
               for path in project.find_children("path")]
    named = [(key, unit[0].get_int(0) or 1) for key, unit in entries if unit]
    out: set[int] = set()
    for use in use_keys or (None,):
        out |= {unit for key, unit in named if use is not None and key == use} or {own, *(unit for _key, unit in named)}
    return out


_Drawn = tuple[list[tuple[float, float]], list[tuple[float, float]], list[tuple[float, float]]]  # hull, pins, zero-length pins


def _bodies(root: Any, node: Any, use_keys: tuple[Any, ...]) -> tuple[list[_Drawn], bool]:
    """(per unit a placed symbol may show: the body polygon on the sheet (empty: no area), its pin points and those of its visible
    pins of length 0; False when something in its library symbol cannot be read, so the bodies are not to be trusted)."""
    lib = se._lib_symbol(root, node)
    if lib is None:
        return [], True  # listed as no_library_data by _read
    sx, sy, rot = se._at(node)
    mirror = se._mirror(node)
    style_node = node.find_children("body_style") or node.find_children("convert")
    style = (style_node[0].get_int(0) if style_node else 1) or 1

    def on_sheet(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
        return [(sx + p[0], sy + p[1]) for p in (se.place(x, y, rot, mirror) for x, y in points)]

    readable = True
    drawn: list[_Drawn] = []
    for unit in sorted(_units(node, use_keys)):
        points: list[tuple[float, float]] = []
        pins: list[tuple[float, float]] = []
        bare: list[tuple[float, float]] = []
        for sub in [lib, *se._kids(lib, "symbol")]:
            if sub is not lib:
                parts = (sub.get_string(0) or "").rsplit("_", 2)
                if len(parts) < 3 or not (parts[1].isdigit() and parts[2].isdigit()):
                    readable = False
                    continue
                if int(parts[1]) not in (0, unit) or int(parts[2]) not in (0, style):
                    continue
            for child in sub.children:
                if child.is_atom:
                    continue
                if child.name not in (_LIB_NODES if sub is lib else _SUB_NODES):
                    readable = False
                elif child.name in _SHAPES:
                    found = _shape_points(child)
                    if found is None:
                        readable = False
                    else:
                        points += found
                elif child.name == "pin" and child.find_children("at"):
                    at, length = child.find_children("at")[0], child.find_children("length")
                    point = (at.get_float(0), at.get_float(1))
                    pins.append(point)
                    if length and length[0].get_float(0) == 0 and not se._pin_hidden(child):
                        bare.append(point)
        one = (_hull(on_sheet(points)), on_sheet(pins), on_sheet(bare))
        if one not in drawn:
            drawn.append(one)
    return drawn, readable


def _inside_polygon(a: tuple[float, float], b: tuple[float, float], hull: list[tuple[float, float]], inset: float) -> tuple[float, float] | None:
    """The part (t0, t1 of a to b) of the segment at least ``inset`` inside the convex polygon (Cyrus-Beck)."""
    t0, t1 = 0.0, 1.0
    for p, q in zip(hull, hull[1:] + hull[:1], strict=True):
        ex, ey = q[0] - p[0], q[1] - p[1]
        length = math.hypot(ex, ey)
        if length < 1e-9:
            continue
        nx, ny = -ey / length, ex / length  # the inward normal of a counter-clockwise polygon
        at = nx * (a[0] - p[0]) + ny * (a[1] - p[1]) - inset
        slope = nx * (b[0] - a[0]) + ny * (b[1] - a[1])
        if abs(slope) < 1e-12:
            if at < 0:
                return None
            continue
        if slope > 0:
            t0 = max(t0, -at / slope)
        else:
            t1 = min(t1, -at / slope)
        if t0 >= t1:
            return None
    return t0, t1


def _reaches_own_pin(a: tuple[float, float], b: tuple[float, float], hull: list[tuple[float, float]], bare: list[tuple[float, float]]) -> bool:
    """The wire a-b comes from outside to one of the part's ``bare`` pins (length 0: no pin line is drawn, so the wire has to
    enter the outline to reach it) that lies in the body, at most ``OWN_PIN_MM`` from the body's edge along the wire."""
    for start, far in ((a, b), (b, a)):
        length = math.hypot(far[0] - start[0], far[1] - start[1])
        if not length or not any(se._same(start, p) for p in bare):
            continue
        reach = 1000.0  # longer than any symbol is across
        ahead = _inside_polygon(start, (start[0] + (far[0] - start[0]) / length * reach, start[1] + (far[1] - start[1]) / length * reach),
                                hull, -se.TOL)
        if ahead and ahead[0] * reach <= se.TOL and ahead[1] * reach < length and ahead[1] * reach <= OWN_PIN_MM + 2 * se.TOL:
            return True
    return False


def _wires_over_bodies(root: Any, bodies: list[_Body], wires: list, use_keys: tuple[Any, ...]) -> tuple[list[tuple[_Body, Any, float, tuple[float, float]]], list[dict[str, Any]]]:
    """((body, wire, length inside, middle of that part) of every wire across a body, skipped entries)."""
    found, skipped = [], []
    for body in bodies:
        if body.power:
            continue
        if body.kind == "sheet":
            x0, y0, x1, y1 = body.box
            drawn: list[_Drawn] = [(_hull([(x0, y0), (x1, y0), (x1, y1), (x0, y1)]), body.pins, [])]
        else:
            drawn, readable = _bodies(root, body.node, use_keys)
            if not readable:
                skipped.append({"reason": "body_not_read", "reference": body.name, "uuid": body.uuid})
        for wire in wires:
            _node, a, b = wire
            for hull, pins, bare in drawn:
                if not hull:
                    continue
                # from one pin of the part to another: across the part, also along an edge of the hull where no line is drawn
                # (the two pins of a coil)
                joins = not se._same(a, b) and all(any(se._same(end, p) for p in pins) for end in (a, b))
                span = _inside_polygon(a, b, hull, -se.TOL if joins else BODY_MM)
                if span is None:
                    continue
                inside = (span[1] - span[0]) * math.hypot(b[0] - a[0], b[1] - a[1])
                if inside <= BODY_MM or (not joins and _reaches_own_pin(a, b, hull, bare)):
                    continue
                t = (span[0] + span[1]) / 2
                found.append((body, wire, inside, (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))))
                break
    return found, skipped


# --------------------------------------------------------------------------- reading one sheet


def _is_power(root: Any, node: Any) -> bool:
    lib = se._lib_symbol(root, node)
    return se._ref(node).startswith("#") or (lib is not None and bool(lib.find_children("power")))


def _box_dict(box: Box) -> list[float]:
    return [se._r(v) for v in box]


class _Body:
    def __init__(self, kind: str, node: Any, name: str, box: Box, pins: list[tuple[float, float]], power: bool) -> None:
        self.kind, self.node, self.name, self.box, self.pins, self.power = kind, node, name, box, pins, power
        self.uuid = se._uuid(node)

    def item(self) -> dict[str, Any]:
        out = {"kind": self.kind, "uuid": self.uuid, "box": _box_dict(self.box)}
        out["reference" if self.kind == "symbol" else "name"] = self.name
        return out


class _Text:
    def __init__(self, kind: str, node: Any, owner: Any, label: str, text: str, at: tuple[float, float], box: Box) -> None:
        self.kind, self.node, self.owner, self.label, self.text, self.at, self.box = kind, node, owner, label, text, at, box
        self.uuid = se._uuid(node)

    def item(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "uuid": self.uuid, "text": self.text, "at": se._round_pt(*self.at), "box": _box_dict(self.box)}
        if self.kind == "property":
            out["owner_uuid"] = se._uuid(self.owner)
            out["property"] = self.label
        return out


def _text_of(prop: Any) -> str:
    return prop.get_string(1) or ""


def _property_texts(owner: Any, skip: tuple[str, ...], library_fields: bool = False) -> list[_Text]:
    out = []
    for prop in se._kids(owner, "property"):
        name = prop.get_string(0) or ""
        text = _text_of(prop)
        if name in skip or (name.startswith("ki_") and not library_fields) or not text.strip() or not readability._prop_visible(prop) or not prop.find_children("at"):
            continue
        at = se._at(prop)
        effects = prop.find("effects")
        h, v = readability._justify(effects)
        # a placed symbol's text is drawn with the symbol's turn and mirror applied (issue 223); a sheet symbol's is not turned
        box = drawn_box(owner, prop, text) if owner.name == "symbol" else readability._text_box(text, at, readability._font_size(effects), h, v)
        out.append(_Text("property", prop, owner, name, text, (at[0], at[1]), box))
    return out


def _read(root: Any, every_field: bool = False) -> tuple[list[_Body], list[_Text], list[tuple[Any, tuple, tuple]], list[dict[str, Any]], list[tuple[float, float]]]:
    """Bodies, texts, wires (node, end, end), skipped symbols and junction points of one sheet. ``every_field`` (find_overlaps,
    issue 809): also the visible Footprint, Datasheet, Description and ``ki_`` fields of a symbol, which KiCad draws."""
    bodies: list[_Body] = []
    texts: list[_Text] = []
    skipped: list[dict[str, Any]] = []
    for node in se._kids(root, "symbol"):
        if not node.find_children("lib_id"):
            continue
        ref = se._ref(node)
        power = _is_power(root, node)
        box = sheet_align.symbol_box(root, node)
        if box is None:
            reason = "no_library_data" if se._lib_symbol(root, node) is None else "no_geometry"
            skipped.append({"reference": ref, "uuid": se._uuid(node), "reason": reason})
        else:
            pins = [(p["x"], p["y"]) for p in se.pin_positions(root, node, with_hidden=True) if not p["hidden"]]
            bodies.append(_Body("symbol", node, ref, box, pins, power))
        # power symbols too: their Value is drawn (issue 511)
        texts += _property_texts(node, () if every_field else readability._QUIET_PROPERTIES, every_field)
    for node in se._kids(root, "sheet"):
        if not (node.find_children("at") and node.find_children("size")):
            continue
        x, y, _a = se._at(node)
        size = node.find_children("size")[0]
        name = next((_text_of(p) for p in se._kids(node, "property") if p.get_string(0) in ("Sheetname", "Sheet name")), "")
        pins = [se._at(p)[:2] for p in se._kids(node, "pin")]
        bodies.append(_Body("sheet", node, name or "<sheet>", (x, y, x + size.get_float(0), y + size.get_float(1)), pins, False))
        texts += _property_texts(node, ())
    for node in se._kids(root, "label") + se._kids(root, "global_label") + se._kids(root, "hierarchical_label"):
        text = node.get_string(0) or ""
        at = se._at(node)
        effects = node.find("effects")
        h, v = readability._justify(effects)
        # KiCad draws a label with BOTH stored justify words at the stored angle taken modulo 180 (180 as 0, 270 as 90), no half-turn
        # flip (measured with kicad-cli 10.0.7, tests/test_find_overlaps_label_justify.py and _label_hidden.py): in the text frame left
        # starts at the anchor, right ends there, none centres on it; bottom lies above the anchor, top below, none centred (turned 90:
        # up is the page's left). The rule is the measured one (36 cases); the KiCad source (eeschema/sch_label.cpp, SCH_LABEL_BASE, at
        # https://gitlab.com/kicad/code/kicad/-/blob/master/eeschema/sch_label.cpp) is not installed here and was not read.
        # _text_box flips from 180 on, so hand it angle % 180.
        if node.name == "label":
            box = readability._text_box(text, (at[0], at[1], at[2] % 180.0), readability._font_size(effects), h, v)
        else:  # issue 225: a global or hierarchical label is its shape and its text, which KiCad places by other rules
            box = readability._shape_label_box(node, text, at, effects)
        texts.append(_Text("label", node, None, node.name, text, (at[0], at[1]), box))
    for node in se._kids(root, "text"):
        text = node.get_string(0) or ""
        if not text.strip():
            continue
        at = se._at(node)
        effects = node.find("effects")
        h, v = readability._justify(effects)
        # a free text with no (justify) is drawn centred on its anchor (measured: kicad-cli svg draws it text-anchor middle), so centre stays centre
        box = readability._text_box(text, at, readability._font_size(effects), h, v)
        texts.append(_Text("text", node, None, "text", text, (at[0], at[1]), box))
    wires = []
    for node in se._kids(root, "wire"):
        ends = se._wire_ends(node)
        if len(ends) >= 2:
            wires.append((node, ends[0], ends[-1]))
    junctions = [se._at(j)[:2] for j in se._kids(root, "junction")]
    return bodies, texts, wires, skipped, junctions


# --------------------------------------------------------------------------- geometry


def _shrink(box: Box, by: float) -> Box | None:
    out = (box[0] + by, box[1] + by, box[2] - by, box[3] - by)
    return out if out[0] < out[2] and out[1] < out[3] else None


def _length_inside(a: tuple[float, float], b: tuple[float, float], box: Box) -> float:
    """The length of the segment a-b inside ``box`` (Liang-Barsky clipping)."""
    t0, t1 = 0.0, 1.0
    for p, q in ((-(b[0] - a[0]), a[0] - box[0]), (b[0] - a[0], box[2] - a[0]),
                 (-(b[1] - a[1]), a[1] - box[1]), (b[1] - a[1], box[3] - a[1])):
        if abs(p) < 1e-12:
            if q < 0:
                return 0.0
            continue
        r = q / p
        if p < 0:
            t0 = max(t0, r)
        else:
            t1 = min(t1, r)
        if t0 > t1:
            return 0.0
    return (t1 - t0) * math.hypot(b[0] - a[0], b[1] - a[1])


def _strictly_inside(a: tuple[float, float], b: tuple[float, float], p: tuple[float, float]) -> bool:
    """``p`` lies on the segment a-b but is not one of its ends."""
    return se._segment_contains(a, b, p) and not se._same(a, p) and not se._same(b, p)


# --------------------------------------------------------------------------- the finder


def _wire_item(w: tuple[Any, tuple, tuple]) -> dict[str, Any]:
    return {"kind": "wire", "uuid": se._uuid(w[0]), "points": [se._round_pt(*w[1]), se._round_pt(*w[2])]}


def _is_flag(node: Any) -> bool:
    """The power flag (``power:PWR_FLAG``) marks a net as driven; it is not a power symbol to draw a stub to."""
    lib = node.find_children("lib_id")
    return bool(lib) and (lib[0].get_string(0) or "").split(":")[-1] == "PWR_FLAG"


def _split_shape(pin: tuple[float, float], ends: list) -> str:
    """How the wire ends meeting on ``pin`` lie: branch (3 or more), straight (two collinear) or corner (two at an angle)."""
    if len(ends) >= 3:
        return "branch"
    vecs = [(far[0] - pin[0], far[1] - pin[1]) for _n, a, b in ends for far in [b if se._same(a, pin) else a]]
    (x1, y1), (x2, y2) = vecs
    norm = math.hypot(x1, y1) * math.hypot(x2, y2)
    return "straight" if norm == 0 or abs(x1 * y2 - x2 * y1) / norm < 1e-3 else "corner"


def _stub_length(pin: tuple[float, float], wires: list, power_pins: list[tuple[float, float]]) -> tuple[float, tuple[float, float]] | None:
    """Shortest wire length (below MIN_STUB_MM) from ``pin`` along wires meeting end to end to a power pin, with that power pin."""
    best: tuple[float, tuple[float, float]] | None = None
    todo = [(pin, 0.0)]
    while todo:
        at, length = todo.pop()
        for pp in power_pins:
            if se._same(at, pp) and (best is None or length < best[0]):
                best = (length, pp)
        for _node, a, b in wires:
            for near, far in ((a, b), (b, a)):
                step = math.hypot(far[0] - near[0], far[1] - near[1])
                if se._same(at, near) and step > 0 and length + step < (best[0] if best else MIN_STUB_MM - se.TOL):
                    todo.append((far, length + step))
    return best


def _frame_margin(root_file: Path) -> float | None:
    """The frame margin of the default drawing sheet unless the project names its own one; None
    (unknown) when it does, or when the project file cannot be read as that."""
    pro = root_file.with_suffix(".kicad_pro")
    if not pro.exists():
        return FRAME_MARGIN_MM
    try:
        named = json.loads(pro.read_text(encoding="utf-8"))["schematic"].get("page_layout_descr_file", "")
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return None
    return FRAME_MARGIN_MM if named == "" else None


def _sides(box: Box, w: float, h: float, inset: float, tol: float) -> dict[str, float]:
    """How far ``box`` reaches past the rectangle ``inset`` inside the page, per side, for the sides over by more than ``tol``."""
    over = {"left": inset - box[0], "right": box[2] - (w - inset), "top": inset - box[1], "bottom": box[3] - (h - inset)}
    return {k: se._r(v) for k, v in over.items() if v > tol}


def _outside_page(root: Any, margin: float | None, bodies: list[_Body], texts: list[_Text]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(findings without the sheet name, skipped entries) of the outside_page kind for one sheet."""
    page = sheet_extents.page_size_mm(root)
    if page is None:
        return [], [{"kind": "outside_page", "reason": "paper_unreadable"}]
    skipped = [{"kind": "outside_page", "reason": "frame_unknown"}] if margin is None else []
    w, h = page
    out = []
    boxes = [(b.item(), b.box, (b.box[0], b.box[1]), BODY_MM, False) for b in bodies] + [(t.item(), t.box, t.at, TEXT_MM, True) for t in texts]
    for item, box, at, tol, estimated in boxes:
        over_paper = _sides(box, w, h, 0.0, tol)
        over_frame = _sides(box, w, h, margin, tol) if margin is not None else {}
        if over_paper or over_frame:
            out.append({"kind": "outside_page", "at": se._round_pt(*at), "items": [item], "estimated": estimated,
                        "fix": "move the item inside the frame (move_symbols, move_labels, move_text or set_property_positions), or set a larger paper with set_paper",
                        "page_mm": [w, h], "frame_margin_mm": margin, "over_frame_mm": over_frame, "over_paper_mm": over_paper})
    return out, skipped


def _findings(sheet: str, root: Any, margin: float | None, page_check: bool,
              every_field: bool = False, use_keys: tuple[Any, ...] = ()) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    bodies, texts, wires, skipped, junctions = _read(root, every_field)
    found: list[dict[str, Any]] = []

    def add(kind: str, at: tuple[float, float], items: list[dict[str, Any]], fix: str, estimated: bool, **extra: Any) -> None:
        found.append({"kind": kind, "sheet": sheet, "at": se._round_pt(*at), "items": items, "estimated": estimated, "fix": fix, **extra})

    solid = [b for b in bodies if not b.power]
    for i, first in enumerate(solid):
        for second in solid[i + 1:]:
            if readability._overlaps(first.box, second.box, BODY_MM):
                px, py = readability._penetration(first.box, second.box)
                add("symbol_symbol", (max(first.box[0], second.box[0]), max(first.box[1], second.box[1])), [first.item(), second.item()],
                    "move one of the two symbols (move_symbols)", False,
                    overlap=[se._r(px), se._r(py)])
    for i, first in enumerate(texts):
        for second in texts[i + 1:]:
            if readability._overlaps(first.box, second.box, TEXT_MM):
                add("text_text", second.at, [first.item(), second.item()],
                    "move one of the two texts (set_property_positions for symbol texts, move_labels for labels)", True)
    for text in texts:
        for body in bodies:
            if text.owner is body.node or not readability._overlaps(text.box, body.box, TEXT_MM):
                continue
            items = [text.item(), body.item()]
            if body.power:  # issue 262: a text over a power symbol is a text_symbol; a label on its pin names that net and is not
                if not (text.kind == "label" and any(se._same(text.at, pin) for pin in body.pins)):
                    add("text_symbol", text.at, items, "move the text clear of the power symbol", True)
                continue
            if text.kind == "label" and any(se._same(text.at, pin) for pin in body.pins):
                px, py = readability._penetration(text.box, body.box)
                add("label_over_own_symbol", text.at, items, "turn the label (move_labels) or move it to the far side of the pin so its text runs away from the part",
                    True, overlap=[se._r(px), se._r(py)])
                continue
            add("text_symbol", text.at, items, "move the text clear of the symbol", True)
            if text.kind != "label":
                area = (text.box[2] - text.box[0]) * (text.box[3] - text.box[1])
                px, py = readability._penetration(text.box, body.box)
                dnp = body.kind == "symbol" and connectivity_check._dnp(body.node)
                add("text_hidden_behind_symbol", text.at, items, "move the text clear of the symbol (set_property_positions for a symbol text, move_text for a free text)", True,
                    covered_fraction=se._r(min(px, text.box[2] - text.box[0]) * min(py, text.box[3] - text.box[1]) / area), dnp=dnp)
        inner = _shrink(text.box, TEXT_INSET_MM)
        if inner is None:
            continue
        for node, a, b in wires:
            if text.kind == "label" and se._segment_contains(a, b, text.at):
                continue
            inside = _length_inside(a, b, inner)
            if inside > TEXT_WIRE_MM:
                add("text_wire", text.at, [text.item(), {"kind": "wire", "uuid": se._uuid(node), "points": [se._round_pt(*a), se._round_pt(*b)]}],
                    "move the text off the wire", True, length_inside=se._r(inside))
    strokes: dict[int, list] = {}  # issue 511: a symbol's own text drawn through its own lines, per placed symbol node
    for text in texts:
        inner = _shrink(text.box, TEXT_INSET_MM)
        if inner is None or text.kind != "property":  # a sheet symbol has no library symbol, so no lines below
            continue
        if id(text.owner) not in strokes:
            strokes[id(text.owner)] = _own_strokes(root, text.owner)
        inside = sum(_length_inside(a, b, inner) for a, b in strokes[id(text.owner)])
        if inside > OWN_LINE_MM:
            body = next(b for b in bodies if b.node is text.owner)  # lines exist only where symbol_box gave a box
            add("text_over_own_graphics", text.at, [text.item(), body.item()],
                "move the text clear of the symbol's own lines (set_property_positions; its arrange skips power symbols)", True,
                length_inside=se._r(inside))
    for body in solid:
        if body.kind != "symbol":
            continue
        for what, number, pin_text, pbox in _pin_text_boxes(root, body.node):
            for text in texts:
                if readability._overlaps(text.box, pbox, TEXT_MM):
                    px, py = readability._penetration(text.box, pbox)
                    add("text_over_pin_text", text.at,
                        [text.item(), {"kind": "pin_text", "what": what, "pin": number, "text": pin_text, "reference": body.name, "uuid": body.uuid, "box": _box_dict(pbox)}],
                        "move the text clear of the pin " + what + " (move_labels, move_text or set_property_positions), or turn the label so it runs away from the part",
                        True, overlap=[se._r(px), se._r(py)])
    for body in solid:  # issue 262: a pin on the middle of a wire has no stub of its own, with or without a junction
        for pin in body.pins:
            on_junction = any(se._same(pin, j) for j in junctions)
            inside = False
            for node, a, b in wires:
                if _strictly_inside(a, b, pin):
                    add("pin_on_wire", pin, [body.item(), {"kind": "wire", "uuid": se._uuid(node), "points": [se._round_pt(*a), se._round_pt(*b)]}],
                        "give the pin a stub: end the rail's wire at a short wire from the pin (at least 1.27 mm), or move the part off the rail",
                        False, pin=se._round_pt(*pin), junction=on_junction)
                    inside = True
            if inside:
                continue
            # issue 265: a rail split at the pin (two or more wire ends meet on it) is the same case, and so is a single stub
            # shorter than MIN_STUB_MM that ends on a rail (the middle of another wire, or a node of two or more other wire ends)
            ends = [(node, a, b) for node, a, b in wires if se._same(a, pin) or se._same(b, pin)]
            if len(ends) >= 2:
                add("pin_on_wire", pin, [body.item(), _wire_item(ends[0])],
                    "give the pin a stub: a wire of at least 1.27 mm from the pin to the rail, or move the part off the rail",
                    False, pin=se._round_pt(*pin), junction=on_junction, split=True, shape=_split_shape(pin, ends))
            elif len(ends) == 1:
                _n, a, b = ends[0]
                far = b if se._same(a, pin) else a
                length = math.hypot(far[0] - pin[0], far[1] - pin[1])
                others = [w for w in wires if w is not ends[0]]
                on_rail = any(_strictly_inside(w[1], w[2], far) for w in others) or sum(1 for w in others if se._same(w[1], far) or se._same(w[2], far)) >= 2
                if length < MIN_STUB_MM - se.TOL and on_rail:
                    add("pin_on_wire", pin, [body.item(), _wire_item(ends[0])],
                        "lengthen the pin's stub to at least 1.27 mm before it meets the rail",
                        False, pin=se._round_pt(*pin), junction=on_junction, stub=se._r(length))
    power_pins = [(b, (p["x"], p["y"])) for b in bodies if b.power and b.kind == "symbol" and not _is_flag(b.node)
                  for p in se.pin_positions(root, b.node, with_hidden=True)]  # power pins are usually hidden
    for body in solid:  # issue 265: the wire between a pin and its power symbol is shorter than one grid pitch
        for pin in body.pins:
            hit = _stub_length(pin, wires, [pt for _b, pt in power_pins])
            if hit is not None:
                power = next(b for b, pt in power_pins if se._same(pt, hit[1]))
                add("short_stub_to_power", pin, [body.item(), power.item()],
                    "draw the power symbol at least 1.27 mm from the pin (move_items on the power symbol, then connect_pins), so the pin has a visible stub",
                    False, pin=se._round_pt(*pin), length=se._r(hit[0]))
    part_pins = [(body, pin) for body in solid for pin in body.pins]
    pin_points, segments = [pin for _b, pin in part_pins], [(a, b) for _n, a, b in wires]
    for text in (t for t in texts if t.kind == "label"):  # issue 523: at least one grid pitch of wire between a pin and a label
        near = label_stubs.nearest_pin(text.at, pin_points, segments, junctions)
        if near is not None:
            body, pin = part_pins[near[1]]
            add("label_on_pin", text.at, [text.item(), body.item()],
                "move the label out along the pin axis on a wire of at least 1.27 mm (propose_label_stubs does it for a whole sheet and says which labels it cannot move)",
                False, pin=se._round_pt(*pin), length=se._r(near[0]))
    spots: list[tuple[tuple[float, float], list[Any]]] = []  # issue 270: one finding per point, whatever the number of parts there
    for body in solid:
        for pin in body.pins:
            spot = next((s for s in spots if se._same(pin, s[0])), None)
            if spot is None:
                spots.append((pin, [body]))
            elif body not in spot[1]:
                spot[1].append(body)
    for pin, parts in spots:  # issue 265: pins of two or more parts on one point with no wire (a junction there is a pin_on_wire)
        if len(parts) > 1 and not any(se._same(pin, a) or se._same(pin, b) or _strictly_inside(a, b, pin) for _n, a, b in wires):
            add("pin_on_pin", pin, [p.item() for p in parts],
                "move all but one of the parts so that their pins do not lie on one point, or join them with a wire of at least 1.27 mm",
                False, pin=se._round_pt(*pin), parts=len(parts))
    for body in bodies:
        for pin in body.pins:
            if any(se._same(pin, j) for j in junctions):
                continue
            for node, a, b in wires:
                if _strictly_inside(a, b, pin):
                    add("wire_through_pin", pin, [body.item(), {"kind": "wire", "uuid": se._uuid(node), "points": [se._round_pt(*a), se._round_pt(*b)]}],
                        "split the wire at the pin (delete_wires and add_wires with an end on the pin) or move it clear: "
                        "KiCad 10 joins a pin only to a wire end or a junction, KiCad 11 also one under the wire unless its type is no_connect", False, pin=se._round_pt(*pin))
    over, unread = _wires_over_bodies(root, bodies, wires, use_keys)
    skipped += unread
    for body, wire, inside, middle in over:
        add("wire_over_body", middle, [body.item(), _wire_item(wire)],
            "take the wire around the body (delete_wires and add_wires) or move the part (move_symbols)", False, length_inside=se._r(inside))
    if page_check:
        page_found, page_skipped = _outside_page(root, margin, bodies, texts)
        found += [{"sheet": sheet, **f} for f in page_found]
        skipped += page_skipped
    return found, skipped


def _fields(node: Any) -> Any:
    """``(owner, property)`` of every property node below ``node``, whatever owns it; the library symbols are not walked."""
    for child in node.children:
        if child.is_atom or child.name == "lib_symbols":
            continue
        if child.name == "property":
            yield node, child
        yield from _fields(child)


def _unread(root: Any) -> tuple[dict[str, int], list[dict[str, Any]]]:
    """(what is drawn on the sheet and left out by design, by name and number; what should have been compared and could not)."""
    not_compared: dict[str, int] = {}
    unknown: dict[str, int] = {}

    def count(into: dict[str, int], name: str, number: int = 1) -> None:
        if number:
            into[name] = into.get(name, 0) + number

    for node in root.children:
        if node.is_atom or node.name in _READ_OR_UNDRAWN:
            continue
        count(not_compared if node.name in _LEFT_OUT else unknown, node.name)
    unjudged: list[dict[str, Any]] = [{"reason": "item_not_read", "item": name, "count": number} for name, number in sorted(unknown.items())]
    for node in se._kids(root, "sheet"):
        count(not_compared, "sheet_pin_name", len(se._kids(node, "pin")))
    for node in se._kids(root, "symbol"):
        lib = se._lib_symbol(root, node)
        if lib is not None:
            count(not_compared, "library_symbol_text",
                  sum(len(se._kids(sub, kind)) for sub in [lib, *se._kids(lib, "symbol")] for kind in ("text", "text_box")))
    # every visible field must be one the finder compared; the others (a label's own fields) have no measured place
    compared = {id(t.node) for t in _read(root, True)[1] if t.kind == "property"}
    missed: dict[tuple[str, str], int] = {}
    for owner, prop in _fields(root):
        name, text = prop.get_string(0) or "", _text_of(prop)
        if not text.strip() or not readability._prop_visible(prop):
            continue
        if id(prop) not in compared:
            missed[(owner.name, name)] = missed.get((owner.name, name), 0) + 1
        elif "${" in text or readability._yes(prop, "show_name"):
            unjudged.append({"reason": "drawn_text_unknown", "property": name, "uuid": se._uuid(owner)})
    unjudged += [{"reason": "field_not_placed", "owner": owner, "property": name, "count": number}
                 for (owner, name), number in sorted(missed.items())]
    for node in se._kids(root, "text") + se._kids(root, "label") + se._kids(root, "global_label") + se._kids(root, "hierarchical_label"):
        if "${" in (node.get_string(0) or ""):
            unjudged.append({"reason": "drawn_text_unknown", "uuid": se._uuid(node)})
    return not_compared, unjudged


def _affected(entry: dict[str, Any]) -> tuple[str, ...]:
    """The kinds a ``skipped`` entry leaves unjudged."""
    reason = entry["reason"]
    if reason == "no_library_data":
        return KINDS
    if reason in ("paper_unreadable", "frame_unknown"):
        return ("outside_page",)
    if reason == "body_not_read":
        return ("wire_over_body",)
    if reason == "item_not_read":  # an unknown item may be a part or a wire
        return (*_TEXT_KINDS, "wire_over_body")
    return () if reason == "no_geometry" else _TEXT_KINDS


def _shared_out(findings: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """At most ``limit`` of ``findings``, in their order: the places go round the kinds, one finding of each in turn, so a
    frequent kind (issue 512: 766 of 920 findings were two kinds) cannot push a rare one out of a cut list."""
    if len(findings) <= limit:
        return findings
    turn: dict[str, int] = {}
    ranked = []
    for i, finding in enumerate(findings):
        turn[finding["kind"]] = turn.get(finding["kind"], 0) + 1
        ranked.append((turn[finding["kind"]], finding["kind"] in WIRING_KINDS, KINDS.index(finding["kind"]), i))
    return [findings[i] for i in sorted(i for *_rank, i in sorted(ranked)[:limit])]


def find_overlaps(sch_path: str, kinds: Any = None, root_sch: str | None = None, max_findings: Any = None, detail: Any = False) -> dict[str, Any]:
    """Read-only: the overlaps of every sheet file of the project (see the module docstring). At most
    ``output_detail.FINDINGS_LIMIT`` findings are listed, every one with ``detail``; ``max_findings`` sets another limit (issue 512)."""
    try:
        chosen = _kinds(kinds)
        if not isinstance(detail, bool):
            raise SheetAuthoringError("invalid_spec", "detail must be true or false")
        if max_findings is not None and (not isinstance(max_findings, int) or isinstance(max_findings, bool) or not 1 <= max_findings <= MAX_MAX):
            raise SheetAuthoringError("invalid_spec", f"max_findings must be a whole number from 1 to {MAX_MAX}, got {max_findings!r}")
        root_file, project = field_check._resolve_project(sch_path, root_sch)
        tree = project.tree
        page_check = "outside_page" in chosen
        margin = _frame_margin(root_file) if page_check else None
        everything: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        not_compared: list[dict[str, Any]] = []
        for path in tree.files:
            rel = tree.rel(path)
            root = sheet_tree.parsed_sheet(tree, path)
            found, skip = _findings(rel, root, margin, page_check, every_field=True,
                                    use_keys=tuple(sheet_tree.path_key(use) for sheet, use in tree.uses if sheet == path))
            everything += [f for f in found if f["kind"] in chosen]
            left, unjudged = _unread(root)
            skipped += [{**s, "sheet": rel} for s in skip + [u for u in unjudged if chosen.intersection(_affected(u))]]
            not_compared += [{"sheet": rel, "item": name, "count": number} for name, number in sorted(left.items())]
        order = {k: i for i, k in enumerate(KINDS)}
        everything.sort(key=lambda f: (f["kind"] in WIRING_KINDS, f["sheet"], order[f["kind"]], f["at"], [i["uuid"] for i in f["items"]]))
        counts = {k: sum(1 for f in everything if f["kind"] == k) for k in KINDS if k in chosen}
        seen = {k: n for k, n in counts.items() if k not in WIRING_KINDS}
        wiring = {k: n for k, n in counts.items() if k in WIRING_KINDS}
        limit = max_findings if max_findings is not None else len(everything) if detail else output_detail.FINDINGS_LIMIT
        overlaps = [f for f in everything if f["kind"] not in WIRING_KINDS]
        shown = _shared_out(everything, limit)
        cut = len(shown) < len(everything)
        unjudged_kinds = [k for k in KINDS if k in chosen and any(k in _affected(s) for s in skipped)]
        reasons = [f"not every item could be compared (see skipped), so these kinds may miss findings: {', '.join(unjudged_kinds)}"] if unjudged_kinds else []
        reasons += [project.unread_reason] if project.not_read else []
        return {
            "status": "incomplete" if reasons else "ok", "ok": not reasons,
            **({"reason": "; ".join(reasons)} if reasons else {}),
            "written": False, "root": tree.rel(root_file), "kinds": [k for k in KINDS if k in chosen],
            "kinds_not_run": [k for k in KINDS if k not in chosen],
            "sheets_read": len(tree.files), "found": len(everything),
            "found_overlaps": len(overlaps), "found_wiring": len(everything) - len(overlaps),
            "counts": seen, "wiring_counts": wiring,
            "truncated": cut,
            **({"listed_by_kind": {k: sum(1 for f in shown if f["kind"] == k) for k in counts},
                "detail_note": f"findings is cut: {len(shown)} of {len(everything)} are listed (counts has the full number of each kind, "
                               "listed_by_kind the listed ones). For the rest pass detail=true without max_findings, "
                               "best with kinds set to the ones wanted."} if cut else {}),
            "findings": shown,
            "skipped": skipped,
            "not_compared": not_compared,
            "compared": {k: COMPARED[k] for k in KINDS if k in chosen},
            "note": NOT_PROOF + " compared says what each kind looks at. A layout aid, not a verdict: symbol boxes are the raw library geometry of the sheet file (graphics plus visible pins), "
                    "text boxes are estimates from the font size (a finding with estimated true), power symbols are not compared as bodies of symbol_symbol and text_hidden_behind_symbol (their texts are read; a text over one is a text_symbol)",
            **{k: v for k, v in tree.report().items() if k != "sheets"},
            **project.keys(),
        }
    except SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)


def _kinds(value: Any) -> set[str]:
    if value is None:
        return set(KINDS)
    if not isinstance(value, list) or not value or not all(isinstance(k, str) for k in value) or len(set(value)) != len(value):
        raise SheetAuthoringError("invalid_spec", f"kinds must be a non-empty list of distinct names from {list(KINDS)}")
    bad = [k for k in value if k not in KINDS]
    if bad:
        raise SheetAuthoringError("invalid_spec", f"unknown kinds {bad}; the kinds are {list(KINDS)}")
    return set(value)
