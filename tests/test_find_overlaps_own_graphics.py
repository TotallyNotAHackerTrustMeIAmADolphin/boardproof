"""find_overlaps, issue 511: power-symbol texts are read, and a symbol's own text crossed by its own drawn lines.

The claim "drawn through the body" is checked against ink: the glyph strokes kicad-cli writes into the SVG (``g class="stroked-text"``)
against the other paths and circles it draws. The fixtures are built with the schematic tools only (kicad-cli 10.0.9).
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from itertools import pairwise
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_overlaps, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

KIND = "text_over_own_graphics"
_NS = "{http://www.w3.org/2000/svg}"


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _sheet(tmp_path: Path, specs: list[dict]) -> tuple[dict, Path]:
    tools = _tools()
    sch = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    return tools, sch


def _place(tools: dict, sch: Path, ref: str, prop: str, offset: list[float], angle: int = 0) -> None:
    out = tools["set_property_positions"](str(sch), [{"references": [ref], "properties": {prop: {"offset": offset, "angle": angle}}}])
    assert out["ok"], out


def _start(tools: dict, sch: Path, *refs: str) -> None:
    """Reference 5.08 mm and Value 2.54 mm above the origin, level and centred: the start these cases are drawn for. Since issue 721
    add_symbols puts the two texts at the library's place, angle and justification."""
    out = tools["set_property_positions"](str(sch), [{"references": list(refs), "properties": {
        "Reference": {"offset": [0, -5.08], "angle": 0, "justify": ""}, "Value": {"offset": [0, -2.54], "angle": 0, "justify": ""}}}])
    assert out["ok"], out


def _found(tools: dict, sch: Path, kind: str) -> list[dict]:
    out = tools["find_overlaps"](str(sch), [kind])
    assert out["status"] == "ok", out
    return out["findings"]


def _own(tools: dict, sch: Path) -> set[tuple[str, str]]:
    return {(f["items"][1]["reference"], f["items"][0]["text"]) for f in _found(tools, sch, KIND)}


# --------------------------------------------------------------------------- the ink KiCad draws


def _cross(a, b, c, d) -> bool:
    def side(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    return side(a, b, c) * side(a, b, d) <= 0 and side(c, d, a) * side(c, d, b) <= 0 and not (side(a, b, c) == 0 and side(a, b, d) == 0)


def _arc_points(d: str) -> list[tuple[float, float]]:
    """A ``M x y A r r rot large sweep x y`` path (KiCad's arcs) as 33 points."""
    x1, y1, r, _ry, _rot, large, sweep, x2, y2 = (float(v) for v in re.findall(r"-?[\d.]+", d))
    half = math.dist((x1, y1), (x2, y2)) / 2
    k = math.sqrt(max(r * r - half * half, 0.0)) / (2 * half) * (-1 if large == sweep else 1)
    cx, cy = (x1 + x2) / 2 - k * (y2 - y1), (y1 + y2) / 2 + k * (x2 - x1)
    start, end = math.atan2(y1 - cy, x1 - cx), math.atan2(y2 - cy, x2 - cx)
    turn = (end - start) % (2 * math.pi) if sweep else -((start - end) % (2 * math.pi))
    return [(cx + r * math.cos(start + turn * i / 32), cy + r * math.sin(start + turn * i / 32)) for i in range(33)]


def _ink(sch: Path, out: Path) -> tuple[list, list, list]:
    """(glyph groups as (text, segments), other segments, circles) of the SVG of the sheet."""
    kicad_cli.export_svg(sch, out)
    glyphs: list = []
    other: list = []
    circles: list = []

    def walk(el, group):
        if el.get("class") == "stroked-text":
            group = (el.find(_NS + "desc").text, [])
            glyphs.append(group)
        if el.tag == _NS + "path":
            d = el.get("d")
            assert "C" not in d and "Q" not in d
            if "A" in d:
                pts = _arc_points(d)
            else:
                pts = [(float(x), float(y)) for x, y in re.findall(r"(-?[\d.]+)[ ,]+(-?[\d.]+)", d)]
            segments = list(pairwise(pts)) + ([(pts[-1], pts[0])] if "Z" in d and pts else [])
            (group[1] if group else other).extend(segments)
        if el.tag == _NS + "rect":
            x, y, w, h = (float(el.get(k)) for k in ("x", "y", "width", "height"))
            corners = [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
            other.extend(pairwise(corners + corners[:1]))
        if el.tag == _NS + "circle":
            circles.append((float(el.get("cx")), float(el.get("cy")), float(el.get("r"))))
        for child in el:
            walk(child, group)

    walk(ET.parse(next(out.glob("*.svg"))).getroot(), None)
    return glyphs, other, circles


def _inked(sch: Path, out: Path, text: str, near: tuple[float, float]) -> bool:
    """A glyph stroke of the ``text`` drawn nearest to ``near`` crosses a drawn line or circle."""
    glyphs, other, circles = _ink(sch, out)
    segments = min((g for name, g in glyphs if name == text and g), key=lambda g: math.dist(g[0][0], near))
    for a, b in segments:
        if any(_cross(a, b, c, d) for c, d in other):
            return True
        if any((math.dist(a, (x, y)) - r) * (math.dist(b, (x, y)) - r) <= 0 for x, y, r in circles):
            return True
    return False


# --------------------------------------------------------------------------- the three reported cases


def test_the_value_of_a_fet_drawn_across_its_body_mirrored_or_not(tmp_path):
    tools, sch = _sheet(tmp_path, [{"lib_id": "Transistor_FET:2N7002", "x": 60, "y": 60, "ref": "Q1", "value": "2N7002"},
                                   {"lib_id": "Transistor_FET:2N7002", "x": 90, "y": 60, "ref": "Q2", "value": "BSS138"}])
    assert tools["mirror_items"](str(sch), [{"references": ["Q2"], "axis": "y"}])["ok"]
    _start(tools, sch, "Q1", "Q2")
    assert _inked(sch, tmp_path / "svg", "2N7002", (60, 57.5)) and _inked(sch, tmp_path / "svg", "BSS138", (90, 57.5))
    assert _own(tools, sch) == {("Q1", "2N7002"), ("Q2", "BSS138")}
    finding = next(f for f in _found(tools, sch, KIND) if f["items"][1]["reference"] == "Q2")
    assert finding["estimated"] is True and finding["length_inside"] > 0.5 and finding["items"][0]["property"] == "Value"
    # moved clear of the body, nothing is left
    for ref in ("Q1", "Q2"):
        _place(tools, sch, ref, "Value", [0, 9])
    assert _own(tools, sch) == set()


def test_the_lines_are_mirrored_with_the_symbol(tmp_path):
    """The FET's circle lies right of its anchor and, mirrored about y, left of it: the same text offset crosses it on one part only."""
    tools, sch = _sheet(tmp_path, [{"lib_id": "Transistor_FET:2N7002", "x": 60, "y": 60, "ref": "Q1", "value": "AB"},
                                   {"lib_id": "Transistor_FET:2N7002", "x": 90, "y": 60, "ref": "Q2", "value": "CD"}])
    assert tools["mirror_items"](str(sch), [{"references": ["Q2"], "axis": "y"}])["ok"]
    _start(tools, sch, "Q1", "Q2")
    for ref in ("Q1", "Q2"):
        _place(tools, sch, ref, "Value", [4.4, -1.8])  # above the gate pin line
    assert _inked(sch, tmp_path / "svg", "AB", (64.4, 58.2)) and not _inked(sch, tmp_path / "svg", "CD", (94.4, 58.2))
    assert _own(tools, sch) == {("Q1", "AB")}


def test_a_line_within_the_inset_of_the_box_edge_is_not_reported(tmp_path):
    """The estimated box may overlap a line by under 0.25 mm: the left edge of the resistor body (x 118.984) just inside the box."""
    tools, sch = _sheet(tmp_path, [{"lib_id": "Device:R", "x": 120, "y": 60, "ref": "R1", "value": "1k"}])
    _start(tools, sch, "R1")

    def box():
        return next(t.box for t in sheet_overlaps._read(write_layer.load(sch))[1] if t.text == "1k")

    half = (box()[2] - box()[0]) / 2
    for into, reported in ((0.15, False), (0.45, True)):
        _place(tools, sch, "R1", "Value", [round(118.984 + into - half - 120, 3), 0])
        assert box()[2] - 118.984 == pytest.approx(into, abs=0.01)
        assert _own(tools, sch) == ({("R1", "1k")} if reported else set())


def test_a_resistor_reference_over_the_text_of_a_power_symbol_is_text_text(tmp_path):
    tools, sch = _sheet(tmp_path, [{"lib_id": "Device:R", "x": 120, "y": 60, "ref": "R1", "value": "10k"},
                                   {"lib_id": "power:+3V3", "x": 150, "y": 60, "ref": "#PWR1"}])
    _place(tools, sch, "R1", "Reference", [30, -3.0])
    found = _found(tools, sch, "text_text")
    assert [{i["text"] for i in f["items"]} for f in found] == [{"R1", "+3V3"}]
    assert _found(tools, sch, "text_symbol") == []  # the arrow itself is not reached: only the power symbol's text shows it


def test_a_wire_through_the_text_of_a_power_symbol_is_text_wire(tmp_path):
    tools, sch = _sheet(tmp_path, [{"lib_id": "power:GND", "x": 150, "y": 60, "ref": "#PWR1"}])
    _place(tools, sch, "#PWR1", "Value", [0, 6])
    assert _found(tools, sch, "text_wire") == []
    assert tools["add_wires"](str(sch), [{"p1": [140, 66], "p2": [160, 66], "route": "direct", "snap": False}])["status"] == "ok"
    assert [f["items"][0]["text"] for f in _found(tools, sch, "text_wire")] == ["GND"]


POWER = [("power:+3V3", 0, [0, -2.54], True), ("power:+3V3", 0, [0, -3.556], False), ("power:+3V3", 90, [0, -2.54], False),
         ("power:+3V3", 180, [0, -2.54], False), ("power:GND", 0, [0, -2.54], False), ("power:GND", 0, [0, 3.81], False),
         ("power:GND", 180, [0, -2.54], True), ("power:GND", 0, [0, 1.9], True)]


@pytest.mark.parametrize("lib_id,rotation,offset,reported", POWER)
def test_the_value_of_a_power_symbol_over_its_own_graphics_as_drawn(tmp_path, lib_id, rotation, offset, reported):
    tools, sch = _sheet(tmp_path, [{"lib_id": lib_id, "x": 150, "y": 60, "ref": "#PWR1", "rotation": rotation}])
    _place(tools, sch, "#PWR1", "Value", offset)
    text = lib_id.split(":")[1]
    assert _inked(sch, tmp_path / "svg", text, (150 + offset[0], 60 + offset[1])) is reported
    assert _own(tools, sch) == ({("#PWR1", text)} if reported else set())


# --------------------------------------------------------------------------- inside the body but clear of its lines, and each shape


def test_a_value_inside_the_resistor_body_crossed_by_no_line_is_not_reported(tmp_path):
    tools, sch = _sheet(tmp_path, [{"lib_id": "Device:R", "x": 120, "y": 60, "ref": "R1", "value": "1k"}])
    _place(tools, sch, "R1", "Value", [0, 0], 90)  # where KiCad's own library puts it
    assert not _inked(sch, tmp_path / "svg", "1k", (120, 60))
    assert _own(tools, sch) == set()
    _place(tools, sch, "R1", "Value", [0, -2.54])  # across the top edge of the rectangle
    assert _inked(sch, tmp_path / "svg2", "1k", (120, 57.46))
    assert _own(tools, sch) == {("R1", "1k")}


@pytest.mark.parametrize("lib_id,value,offset", [
    ("Connector:TestPoint", "TPX", [0, -3.5]),   # the circle alone: the box is past the end of the pin line
    ("Device:L", "10u", [0, 0]),                 # arcs, the text across them
    ("Device:R", "WWW", [0, 3.0]),               # the lower pin line and the rectangle edge
])
def test_each_kind_of_drawn_line_counts(tmp_path, lib_id, value, offset):
    tools, sch = _sheet(tmp_path, [{"lib_id": lib_id, "x": 120, "y": 60, "ref": "X1", "value": value}])
    _place(tools, sch, "X1", "Value", offset)
    _place(tools, sch, "X1", "Reference", [12, 0])
    assert _inked(sch, tmp_path / "svg", value, (120 + offset[0], 60 + offset[1]))
    assert _own(tools, sch) == {("X1", value)}


def test_a_value_across_a_pin_line_alone_is_reported(tmp_path):
    tools, sch = _sheet(tmp_path, [{"lib_id": "Device:C", "x": 120, "y": 60, "ref": "C1", "value": "WWW"}])
    _start(tools, sch, "C1")
    _place(tools, sch, "C1", "Value", [0, -2.9])  # the pin line above the upper plate
    _place(tools, sch, "C1", "Reference", [12, 0])
    assert _inked(sch, tmp_path / "svg", "WWW", (120, 57.1))
    assert _own(tools, sch) == {("C1", "WWW")}


def test_the_strokes_of_every_library_shape_are_placed_with_the_symbol():
    """A bezier is in no symbol the tools can place here, so every shape is also pinned on a library node read from text (nothing is written)."""
    from kicad_tools.sexp import parse_sexp

    root = parse_sexp(
        '(kicad_sch (lib_symbols (symbol "x:S" (symbol "S_1_1"'
        ' (polyline (pts (xy 0 0) (xy 1 0)))'
        ' (rectangle (start 2 0) (end 3 1))'
        ' (circle (center 5 0) (radius 1))'
        ' (arc (start 7 0) (mid 8 1) (end 9 0))'
        ' (bezier (pts (xy 10 0) (xy 10 1) (xy 11 1) (xy 11 0)))'
        ' (pin passive line (at 12 0 90) (length 2) (name "~") (number "1"))'
        ' (pin passive line (at 13 0 90) (length 2) (hide yes) (name "~") (number "2")))))'
        ' (symbol (lib_id "x:S") (at 100 50 0) (unit 1)))')
    node = [c for c in root.children if not c.is_atom and c.name == "symbol"][0]
    segments = sheet_overlaps._own_strokes(root, node)

    def covered(x, y):  # library point (x, y up) lies on a stroke of the placed symbol (at 100, 50, y down)
        return any(sheet_overlaps.se._segment_contains(a, b, (100 + x, 50 - y)) for a, b in segments)

    for point in [(0.5, 0), (2.5, 0), (3, 0.5), (6, 0), (5, 1), (4, 0), (8, 1), (7, 0), (9, 0), (11, 0.5), (12, 1)]:
        assert covered(*point), point
    assert not covered(13, 1) and not covered(8, -1) and not covered(2.5, 0.5)  # hidden pin, the other half of the arc, an interior


def test_a_stem_ending_in_the_middle_of_the_name_is_reported(tmp_path):
    """Issue 809: the stem of +3V3 enters the lower half of a Value centred on the anchor, 0.39 mm lies in the shrunk box. Issue 511
    had left this out with the 0.5 mm limit."""
    tools, sch = _sheet(tmp_path, [{"lib_id": "power:+3V3", "x": 150, "y": 60, "ref": "#PWR1"}])
    _place(tools, sch, "#PWR1", "Value", [0, 0])
    assert _inked(sch, tmp_path / "svg", "+3V3", (150, 60))
    assert _own(tools, sch) == {("#PWR1", "+3V3")}


def test_the_stated_limit_a_line_in_the_outer_band_of_the_box_is_not_reported(tmp_path):
    """The stem enters 0.2 mm into the estimated box, less than the 0.25 mm it is shrunk by."""
    tools, sch = _sheet(tmp_path, [{"lib_id": "power:+3V3", "x": 150, "y": 60, "ref": "#PWR1"}])
    _place(tools, sch, "#PWR1", "Value", [0, 0.44])
    assert _own(tools, sch) == set()


# --------------------------------------------------------------------------- which lines are the symbol's own (review of issue 511)


def test_the_value_of_a_power_symbol_behind_a_part_is_text_hidden_behind_symbol(tmp_path):
    """Only the BODY of a power symbol is left out of this kind; its text is read like any other."""
    tools, sch = _sheet(tmp_path, [{"lib_id": "Device:R", "x": 120, "y": 60, "ref": "R1", "value": "10k"},
                                   {"lib_id": "power:+3V3", "x": 150, "y": 60, "ref": "#PWR1"}])
    _place(tools, sch, "#PWR1", "Value", [-30, 0])
    assert [(f["items"][0]["text"], f["items"][1]["reference"]) for f in _found(tools, sch, "text_hidden_behind_symbol")] == [("+3V3", "R1")]


def test_the_lines_of_another_unit_are_not_the_symbols_own(tmp_path):
    """LM358 unit 3 has vertical pin lines at x -2.54 above and below; units 1 and 2 are the amplifiers and draw nothing there."""
    tools, sch = _sheet(tmp_path, [{"lib_id": "Amplifier_Operational:LM358", "x": 120, "y": 80, "ref": "U1", "value": "AB"}])
    _place(tools, sch, "U1", "Value", [-2.54, -5.5])
    _place(tools, sch, "U1", "Reference", [20, 0])
    assert not _inked(sch, tmp_path / "svg", "AB", (117.46, 74.5))
    assert _own(tools, sch) == set()


def _parsed(text: str):
    from kicad_tools.sexp import parse_sexp

    return parse_sexp(text)


def _placed(root) -> list:
    return [c for c in root.children if not c.is_atom and c.name == "symbol"]


def _covered(segments, x: float, y: float) -> bool:
    return any(sheet_overlaps.se._segment_contains(a, b, (100 + x, 50 - y)) for a, b in segments)


def _bar(y: int) -> str:
    return f" (polyline (pts (xy 0 {y}) (xy 1 {y})))"


def test_only_the_placed_unit_and_body_style_count():
    root = _parsed(
        '(kicad_sch (lib_symbols (symbol "x:S"' + _bar(20) + ' (symbol "junk"' + _bar(22) + ")"
        + "".join(f' (symbol "S_{name}"{_bar(y)})' for name, y in (("0_0", 0), ("0_1", 2), ("1_1", 4), ("2_1", 6), ("1_2", 8), ("0_2", 10)))
        + '))  (symbol (lib_id "x:S") (at 100 50 0) (unit 1)) (symbol (lib_id "x:S") (at 100 50 0) (unit 2) (body_style 2)))')
    first, second = (sheet_overlaps._own_strokes(root, node) for node in _placed(root))
    assert {y for y in (0, 2, 4, 6, 8, 10, 20, 22) if _covered(first, 0.5, y)} == {0, 2, 4, 20}
    assert {y for y in (0, 2, 4, 6, 8, 10, 20, 22) if _covered(second, 0.5, y)} == {0, 10, 20}


def test_a_symbol_whose_library_symbol_is_not_in_the_sheet_has_no_lines():
    root = _parsed('(kicad_sch (lib_symbols) (symbol (lib_id "x:S") (at 100 50 0) (unit 1) (property "Value" "v" (at 100 50 0))))')
    assert sheet_overlaps._own_strokes(root, _placed(root)[0]) == []
    found, skipped = sheet_overlaps._findings("a.kicad_sch", root, None, False)
    assert found == [] and [s["reason"] for s in skipped] == ["no_library_data"]


def test_incomplete_shapes_are_passed_over_and_a_straight_arc_is_its_chords():
    root = _parsed(
        '(kicad_sch (lib_symbols (symbol "x:S" (symbol "S_1_1"'
        " (rectangle (start 0 0)) (rectangle (end 1 1)) (circle (center 0 0)) (circle (radius 1))"
        " (arc (start 0 0) (end 1 0)) (arc (mid 0 0) (end 1 0)) (arc (start 0 0) (mid 1 0))"
        ' (pin passive line (length 1) (name "~") (number "1")) (pin passive line (at 0 0 0) (name "~") (number "2"))'
        ' (pin passive line (at 0 4) (length 1) (name "~") (number "3"))'
        " (arc (start 0 2) (mid 1 2) (end 2 2)))))"
        ' (symbol (lib_id "x:S") (at 100 50 0) (unit 1)))')
    segments = sheet_overlaps._own_strokes(root, _placed(root)[0])
    assert len(segments) == 3  # the two chords of the straight arc and the pin without an angle
    assert _covered(segments, 0.5, 2) and _covered(segments, 1.5, 2) and _covered(segments, 0.5, 4)


def test_labels_free_texts_and_a_text_too_small_to_shrink_are_left_out():
    """Only property texts are compared with their own symbol; a box no higher than twice the inset cannot be shrunk."""
    root = _parsed(
        '(kicad_sch (lib_symbols (symbol "x:S" (symbol "S_1_1" (polyline (pts (xy -3 0) (xy 3 0))))))'
        ' (symbol (lib_id "x:S") (at 100 50 0) (unit 1) (property "Reference" "R1" (at 100 50 0) (effects (font (size 0.3 0.3))))'
        ' (property "Value" "V1" (at 100 50 0)))'
        ' (label "L" (at 100 50 0)) (text "T" (at 100 50 0)))')
    found, _skipped = sheet_overlaps._findings("a.kicad_sch", root, None, False)
    assert [f["items"][0]["text"] for f in found if f["kind"] == KIND] == ["V1"]


# --------------------------------------------------------------------------- wording


def test_the_kind_and_the_power_texts_are_named_in_the_tool_text():
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    text = " ".join(next(t.description for t in mcp._tool_manager.list_tools() if t.name == "find_overlaps").split())  # type: ignore[attr-defined]
    assert KIND in text and KIND in sheet_overlaps.KINDS
    for phrase in ("power symbols included", "a text inside the body that no line crosses is not reported",
                   "The part's own texts are not read by this kind", "A graze is not reported either",
                   "the bodies of power symbols are not compared (their texts are read)"):
        assert phrase in text, phrase


def test_the_schematic_skill_names_the_kind_and_the_power_texts():
    skill = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "kicad-schematic" / "checking.md"
    line = next(ln for ln in skill.read_text(encoding="utf-8").splitlines() if ln.startswith("11. "))
    for phrase in (KIND, "drawn lines of its own symbol", "inside the body that no line crosses", "a graze is not reported",
                   "power symbols' Values included"):
        assert phrase in line, phrase


def test_it_writes_nothing(tmp_path):
    tools, sch = _sheet(tmp_path, [{"lib_id": "Device:R", "x": 120, "y": 60, "ref": "R1", "value": "10k"}])
    _start(tools, sch, "R1")
    before = sch.read_bytes()
    assert _found(tools, sch, KIND)
    assert sch.read_bytes() == before
