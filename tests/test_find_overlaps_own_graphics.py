"""find_overlaps, issue 511: power-symbol texts are read, and a symbol's own text crossed by its own drawn lines.

The claim "drawn through the body" is checked against ink: the glyph strokes kicad-cli writes into the SVG (``g class="stroked-text"``)
against the other paths and circles it draws. The fixtures are built with the schematic tools only (kicad-cli 10.0.9).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli, sheet_overlaps
from boardproof.toolsets import schematic as schematic_toolset
from mcp.server.mcpserver import MCPServer

KIND = "text_over_own_graphics"


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


# --------------------------------------------------------------------------- inside the body but clear of its lines, and each shape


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


# --------------------------------------------------------------------------- which lines are the symbol's own (review of issue 511)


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
    assert found == [] and [s["reason"] for s in skipped] == ["no_geometry"]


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


def test_the_kind_and_the_power_texts_are_named_in_the_tool_text():
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    text = " ".join(next(t.description for t in mcp._tool_manager.list_tools() if t.name == "find_overlaps").split())  # type: ignore[attr-defined]
    assert KIND in text and KIND in sheet_overlaps.KINDS
    for phrase in ("power symbols included", "a text inside the body that no line crosses is not reported",
                   "The part's own texts are not read by this kind", "A graze is not reported either",
                   "the bodies of power symbols are not compared (their texts are read)"):
        assert phrase in text, phrase


# --------------------------------------------------------------------------- wording


def test_the_schematic_skill_names_the_kind_and_the_power_texts():
    skill = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "kicad-schematic" / "SKILL.md"
    line = next(ln for ln in skill.read_text(encoding="utf-8").splitlines() if ln.startswith("11. "))
    for phrase in (KIND, "drawn lines of its own symbol", "inside the body that no line crosses", "a graze is not reported",
                   "power symbols' Values included"):
        assert phrase in line, phrase
