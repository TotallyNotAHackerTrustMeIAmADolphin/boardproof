"""Silk-to-silk overlap between footprints (issue 344), checked against KiCad's own DRC.

Boards are a copy of the simple_led fixture with small silk-only footprints appended through the write
layer (never a hand edit). Every overlap case is compared with ``kicad-cli pcb drc``: the item uuids
of its ``silk_overlap`` findings must be the uuids this check reports.
"""

from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, raw_geometry, silk_overlap, write_layer
from boardproof.toolsets import verification

FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"  # outline 136..161 x 77.5..97.5


def _uid(tag: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"issue-344/{tag}"))


def _fp(ref: str, at: tuple, side: str, shapes: list[str]) -> str:
    silk = "F.SilkS" if side == "front" else "B.SilkS"
    fab = "F.Fab" if side == "front" else "B.Fab"
    cu = "F.Cu" if side == "front" else "B.Cu"
    body = "".join(s.format(layer=silk) for s in shapes)
    return (
        f'(footprint "T:{ref}" (layer "{cu}") (uuid "{_uid(ref)}") (at {at[0]} {at[1]} {at[2]})'
        f' (property "Reference" "{ref}" (at 0 0 0) (layer "{fab}") (uuid "{_uid(ref + "/ref")}")'
        f" (effects (font (size 1 1) (thickness 0.15)){' (justify mirror)' if side == 'back' else ''}))"
        f"{body})"
    )


def _line(tag: str, a: tuple, b: tuple, w: float = 0.12) -> str:
    return (f'(fp_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width {w}) (type solid))'
            f' (layer "{{layer}}") (uuid "{_uid(tag)}"))')


def _board(tmp_path: Path, name: str, footprints: list[str]) -> Path:
    pcb = tmp_path / f"{name}.kicad_pcb"
    shutil.copy(FIXTURE, pcb)
    root = write_layer.load(pcb)
    # issue 351: the fixture's own silk references sit among the test shapes, and a text is measured as an
    # over-approximating box; they are dropped (through the write layer) so each test compares only its shapes
    for fp in [c for c in root.children if not c.is_atom and c.name == "footprint"]:
        for text in [c for c in fp.children if not c.is_atom and c.name == "fp_text" and silk_overlap._layer(c) in silk_overlap.SILK]:
            fp.remove(text)
    for text in footprints:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


def _kicad_pairs(pcb: Path) -> set[frozenset]:
    report = kicad_cli.run_drc(pcb)
    return {frozenset(i["uuid"] for i in v["items"]) for v in report["violations"] if v["type"] == "silk_overlap"}


def _measured(result: dict) -> bool:
    """The fixture's own reference texts sit on F.SilkS and are listed as not checked; nothing else."""
    return result["status"] in ("complete", "partial") and all(n["kind"] == "fp_text" for n in result["not_checked"])


def _pairs(result: dict) -> set[frozenset]:
    return {frozenset(o["items"]) for o in result["overlaps"]}


# Front: S1's line runs along y=85.5 from x 150.5 to 155; S2's runs down x=153 from y 84.5 to 87.5. They cross.
FRONT_CROSS = [
    _fp("S1", (148.5, 85.5, 0), "front", [_line("s1a", (2, 0), (6.5, 0))]),
    _fp("S2", (156, 87.5, 0), "front", [_line("s2a", (-3, -3), (-3, 0))]),
]


def test_front_overlap_matches_kicad_drc(tmp_path):
    pcb = _board(tmp_path, "front", FRONT_CROSS)
    result = silk_overlap.find_overlaps(pcb, clearance_mm=0.0)
    assert _measured(result)
    assert [(o["footprints"], o["layer"]) for o in result["overlaps"]] == [(["S1", "S2"], "F.SilkS")]
    assert _pairs(result) == {frozenset({_uid("s1a"), _uid("s2a")})} == _kicad_pairs(pcb)


def test_control_without_overlap_reports_none_and_kicad_agrees(tmp_path):
    pcb = _board(tmp_path, "control", [
        FRONT_CROSS[0],
        _fp("S2", (156, 87.5, 0), "front", [_line("s2a", (2, -3), (2, 0))]),  # x=158, 3 mm clear
    ])
    result = silk_overlap.find_overlaps(pcb, clearance_mm=0.0)
    assert _measured(result) and result["overlaps"] == []
    assert _kicad_pairs(pcb) == set()


def test_stroke_width_counts(tmp_path):
    # centre lines 0.3 mm apart; widths 0.4 make the strokes overlap by 0.1 mm, widths 0.12 leave 0.18 mm
    def board(name, w):
        return _board(tmp_path, name, [
            _fp("S1", (145, 85, 0), "front", [_line("w1", (0, 0), (4, 0), w)]),
            _fp("S2", (145, 85.3, 0), "front", [_line("w2", (0, 0), (4, 0), w)]),
        ])
    wide, thin = board("wide", 0.4), board("thin", 0.12)
    assert _pairs(silk_overlap.find_overlaps(wide, 0.0)) == {frozenset({_uid("w1"), _uid("w2")})} == _kicad_pairs(wide)
    assert silk_overlap.find_overlaps(thin, 0.0)["overlaps"] == [] and _kicad_pairs(thin) == set()


def test_clearance_applies(tmp_path):
    pcb = _board(tmp_path, "clr", [
        _fp("S1", (145, 85, 0), "front", [_line("c1", (0, 0), (4, 0))]),
        _fp("S2", (145, 85.3, 0), "front", [_line("c2", (0, 0), (4, 0))]),
    ])  # gap 0.18 mm
    assert silk_overlap.find_overlaps(pcb, 0.0)["overlaps"] == []
    [hit] = silk_overlap.find_overlaps(pcb, 0.2)["overlaps"]
    assert hit["gap_mm"] == pytest.approx(0.18)


def test_touching_strokes_at_clearance_zero_match_kicad(tmp_path):
    # widths 0.2, centre lines 0.2 apart: the strokes touch, gap exactly 0
    pcb = _board(tmp_path, "touch", [
        _fp("S1", (145, 85, 0), "front", [_line("t1", (0, 0), (4, 0), 0.2)]),
        _fp("S2", (145, 85.2, 0), "front", [_line("t2", (0, 0), (4, 0), 0.2)]),
    ])
    assert _pairs(silk_overlap.find_overlaps(pcb, 0.0)) == _kicad_pairs(pcb)


def test_gap_exactly_at_a_positive_clearance_matches_kicad(tmp_path):
    # widths 0.2, centre lines 0.3 apart: gap exactly 0.1, the custom rule's limit
    pcb = _board(tmp_path, "limit", [
        _fp("S1", (145, 85, 0), "front", [_line("l1", (0, 0), (4, 0), 0.2)]),
        _fp("S2", (145, 85.3, 0), "front", [_line("l2", (0, 0), (4, 0), 0.2)]),
    ])
    shutil.copy(FIXTURE.with_suffix(".kicad_pro"), pcb.with_suffix(".kicad_pro"))
    # a test-local .kicad_dru under tmp_path is the one tolerated hand-written KiCad file (CLAUDE.md P2)
    pcb.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "silk" (layer "F.SilkS") (constraint silk_clearance (min 0.1mm)))\n', encoding="utf-8")
    kicad = _kicad_pairs(pcb)
    assert _pairs(silk_overlap.find_overlaps(pcb, 0.1)) == kicad
    # and just inside the limit both report it
    assert _pairs(silk_overlap.find_overlaps(pcb, 0.1001)) == {frozenset({_uid("l1"), _uid("l2")})}


def test_arc_pair_near_the_limit_is_not_over_reported(tmp_path):
    # A circle of radius 1 (stroke 0.1) is compared as a polygon whose chords cut inside it by up to
    # 0.5 um. A short line inside the circle, 0.2 um clear of the stroke's inner edge, placed where a
    # chord is farthest from the arc (the polygon has 100 sides here, so at angle pi/100): the true gap
    # is positive, so KiCad reports nothing, and the check must not report it either.
    import math
    circle = (f'(fp_circle (center 0 0) (end 1 0) (stroke (width 0.1) (type solid)) (fill none)'
              f' (layer "{{layer}}") (uuid "{_uid("c1")}"))')
    theta, d = math.pi / 100, 1 - 0.05 - 0.0002 - 0.05
    px, py, tx, ty = d * math.cos(theta), d * math.sin(theta), -math.sin(theta) * 0.005, math.cos(theta) * 0.005
    a, b = (round(px + tx, 6), round(py + ty, 6)), (round(px - tx, 6), round(py - ty, 6))
    pcb = _board(tmp_path, "arc", [
        _fp("S1", (145, 85, 0), "front", [circle]),
        _fp("S2", (145, 85, 0), "front", [_line("c2", a, b, 0.1)]),
    ])
    assert silk_overlap.find_overlaps(pcb, 0.0)["overlaps"] == []
    assert _kicad_pairs(pcb) == set()


def test_board_level_silk_items_other_than_gr_are_not_checked(tmp_path):
    dim = ('(dimension (type aligned) (layer "F.SilkS") (uuid "' + _uid("d1") + '")'
           ' (pts (xy 140 80) (xy 150 80)) (height 2)'
           ' (gr_text "10 mm" (at 145 78 0) (layer "F.SilkS") (uuid "' + _uid("d1t") + '")'
           ' (effects (font (size 1 1) (thickness 0.15))))'
           ' (format (prefix "") (suffix "") (units 3) (units_format 1) (precision 4))'
           ' (style (thickness 0.15) (arrow_length 1.27) (text_position_mode 0) (extension_height 0.58642)'
           ' (extension_offset 0.5) (keep_text_aligned yes)))')
    pcb = _board(tmp_path, "dim", [dim])
    result = silk_overlap.find_overlaps(pcb, 0.0)
    assert result["status"] == "partial"
    assert ("", "dimension") in {(n["footprint"], n["kind"]) for n in result["not_checked"]}


def test_rotation_and_back_side_placement_match_kicad(tmp_path):
    # Back footprints as KiCad stores them (local coordinates already mirrored), rotated 90 degrees.
    # S3 at (145, 90) angle 90: local (0,0)-(4,0) lands on x=145 from y 90 to 86. S4's line crosses it at y=88.
    pcb = _board(tmp_path, "back", [
        _fp("S3", (145, 90, 90), "back", [_line("b3", (0, 0), (4, 0))]),
        _fp("S4", (143, 88, 0), "back", [_line("b4", (0, 0), (4, 0))]),
        _fp("S5", (143, 88, 0), "front", [_line("f5", (0, 0), (4, 0))]),  # same place, other side: no overlap
    ])
    result = silk_overlap.find_overlaps(pcb, 0.0)
    assert [(o["footprints"], o["layer"]) for o in result["overlaps"]] == [(["S3", "S4"], "B.SilkS")]
    assert _pairs(result) == {frozenset({_uid("b3"), _uid("b4")})} == _kicad_pairs(pcb)


def test_shapes_of_one_footprint_are_skipped(tmp_path):
    pcb = _board(tmp_path, "same", [
        _fp("S1", (145, 85, 0), "front", [_line("x1", (0, 0), (4, 0)), _line("x2", (2, -1), (2, 1))]),
    ])
    assert silk_overlap.find_overlaps(pcb, 0.0)["overlaps"] == [] and _kicad_pairs(pcb) == set()


def test_filled_poly_containing_a_line_overlaps(tmp_path):
    poly = ('(fp_poly (pts (xy 0 0) (xy 4 0) (xy 4 4) (xy 0 4)) (stroke (width 0) (type solid)) (fill solid)'
            f' (layer "{{layer}}") (uuid "{_uid("p1")}"))')
    pcb = _board(tmp_path, "poly", [
        _fp("S1", (145, 85, 0), "front", [poly]),
        _fp("S2", (146, 86, 0), "front", [_line("p2", (0, 0), (1, 1))]),  # wholly inside the filled square
    ])
    assert _pairs(silk_overlap.find_overlaps(pcb, 0.0)) == {frozenset({_uid("p1"), _uid("p2")})} == _kicad_pairs(pcb)


def test_unreadable_shapes_are_reported_not_checked_and_text_is_measured(tmp_path, monkeypatch):
    text = (f'(fp_text user "X" (at 0 0 0) (layer "{{layer}}") (uuid "{_uid("t1")}")'
            " (effects (font (size 1 1) (thickness 0.15))))")
    pcb = _board(tmp_path, "text", [_fp("S1", (145, 85, 0), "front", [text, _line("u1", (0, 0), (1, 0))])])
    real = silk_overlap.footprint_silk._points

    def unreadable(node):
        if raw_geometry.direct_uuid(node) == _uid("u1"):
            raise silk_overlap.footprint_silk.SilkError("unreadable")
        return real(node)

    monkeypatch.setattr(silk_overlap.footprint_silk, "_points", unreadable)
    result = silk_overlap.find_overlaps(pcb, 0.0)
    assert result["status"] == "partial"
    listed = {(n["footprint"], n["kind"]) for n in result["not_checked"]}
    assert ("S1", "fp_line") in listed and ("S1", "fp_text") not in listed  # issue 351: text is measured


def test_hidden_text_is_not_listed(tmp_path):
    text = (f'(fp_text user "X" (at 0 0 0) (layer "{{layer}}") (hide yes) (uuid "{_uid("h1")}")'
            " (effects (font (size 1 1) (thickness 0.15))))")
    pcb = _board(tmp_path, "hidden", [_fp("S1", (145, 85, 0), "front", [text])])
    assert "S1" not in {n["footprint"] for n in silk_overlap.find_overlaps(pcb, 0.0)["not_checked"]}


def test_unreadable_board_is_incomplete(tmp_path):
    missing = tmp_path / "nope.kicad_pcb"
    assert silk_overlap.find_overlaps(missing, 0.0)["status"] == "incomplete"


async def _collisions(pcb: Path) -> dict:
    server = MCPServer("test")
    verification.build(server)
    return json.loads((await server.call_tool("pcb_check_collisions", {"pcb_path": str(pcb)})).content[0].text)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [RuntimeError("boom"), {"project_rules_raw": {"min_silk_clearance": "x"}}])
async def test_unreadable_min_silk_clearance_makes_silk_incomplete(tmp_path, monkeypatch, raw):
    pcb = _board(tmp_path, "rules", FRONT_CROSS)

    def silk_read_fails(_path):  # the collision rules come from read_board_design_rules
        if isinstance(raw, Exception):
            raise raw
        return {"status": "complete", **raw}

    monkeypatch.setattr(verification, "read_board_project_rules", silk_read_fails)
    silk = (await _collisions(pcb))["silk_overlaps"]
    assert silk["status"] == "incomplete" and "min_silk_clearance" in silk["reason"] and silk["overlaps"] == []


@pytest.mark.asyncio
async def test_severity_missing_project_is_said_not_assumed(tmp_path):
    silk = (await _collisions(_board(tmp_path, "nopro", FRONT_CROSS)))["silk_overlaps"]
    assert silk["kicad_severity"] is None and "no .kicad_pro" in silk["kicad_severity_note"]


@pytest.mark.asyncio
async def test_severity_unset_in_project_is_kicad_default(tmp_path):
    pcb = _board(tmp_path, "pro", FRONT_CROSS)
    shutil.copy(FIXTURE.with_suffix(".kicad_pro"), pcb.with_suffix(".kicad_pro"))
    silk = (await _collisions(pcb))["silk_overlaps"]
    assert silk["kicad_severity"] is None
    assert silk["kicad_severity_note"] == ("silk_overlap is not set in the .kicad_pro's rule_severities: KiCad's "
                                           "built-in default applies, which is warning in KiCad 10.0")


@pytest.mark.asyncio
async def test_severity_ignore_is_returned_on_stickhub(kicad_demo):
    board = kicad_demo("stickhub") / "StickHub.kicad_pcb"
    silk = (await _collisions(board))["silk_overlaps"]
    # a short answer (issue 868): what the section says beside its counts stands under of_the_file, in the answer itself
    assert silk["of_the_file"]["kicad_severity"] == "ignore" and silk["overlap_count"] > 0
    assert "KiCad's DRC does not report these" in silk["of_the_file"]["kicad_severity_note"]
    assert _kicad_pairs(board) == set()


@pytest.mark.asyncio
async def test_pcb_check_collisions_reports_silk_overlaps(tmp_path):
    pcb = _board(tmp_path, "tool", FRONT_CROSS)
    server = MCPServer("test")
    verification.build(server)
    out = json.loads((await server.call_tool("pcb_check_collisions", {"pcb_path": str(pcb)})).content[0].text)
    silk = out["silk_overlaps"]
    assert _measured(silk) and silk["clearance_mm"] == 0.0
    assert [o["footprints"] for o in silk["overlaps"]] == [["S1", "S2"]]


def _all_pairs(shapes, clearance_mm):
    """The pre-issue-350 loop's pairs: every i < j, the test oracle for the spatial prefilter."""
    return [(i, j) for i in range(len(shapes)) for j in range(i + 1, len(shapes))]


@pytest.mark.parametrize("board", ["pic_programmer/pic_programmer.kicad_pcb", "stickhub/StickHub.kicad_pcb",
                                   "ecc83/ecc83-pp.kicad_pcb", "video/video.kicad_pcb"])
@pytest.mark.parametrize("clearance", [0.0, 0.15, 1.0])
def test_prefilter_gives_the_same_result_as_every_pair(kicad_demos_dir, monkeypatch, board, clearance):
    """Issue 350: the STRtree prefilter keeps every overlap the all-pairs loop finds, and no other."""
    path = kicad_demos_dir / board
    new = silk_overlap.find_overlaps(path, clearance)
    monkeypatch.setattr(silk_overlap, "_candidate_pairs", _all_pairs)
    assert new == silk_overlap.find_overlaps(path, clearance)
    assert new["status"] != "incomplete"


def test_a_shape_without_a_finite_box_pairs_with_every_shape():
    inf = float("inf")
    shapes = [{"box": (0, 0, 1, 1)}, {"box": (50, 50, 51, 51)}, {"box": (0, 0, inf, 1)}, {"box": (90, 90, 91, 91)}]
    assert silk_overlap._candidate_pairs(shapes, 0.0) == [(0, 2), (1, 2), (2, 3)]


def test_prefilter_keeps_boxes_within_the_clearance_only():
    shapes = [{"box": (0, 0, 1, 1)}, {"box": (1.5, 0, 2, 1)}, {"box": (2.6, 0, 4, 1)}, {"box": (5, 0, 6, 1)}]
    assert silk_overlap._candidate_pairs(shapes, 0.6) == [(0, 1), (1, 2)]


# --- issue 351: footprint silk text, measured as an over-approximating box ---------------------------


def _text(tag: str, value: str, at: tuple, extra: str = "", font: str = "(size 1 1) (thickness 0.15)") -> str:
    return (f'(fp_text user "{value}" (at {at[0]} {at[1]} {at[2]}) (layer "{{layer}}") (uuid "{_uid(tag)}")'
            f" (effects (font {font}){extra}))")


@pytest.mark.parametrize(("text_angle", "kicad_hits"), [(0, True), (90, False)])
def test_text_angle_is_board_absolute_and_matches_kicad(tmp_path, text_angle, kicad_hits):
    # S1 is rotated 90; its text is stored with a board-absolute angle. At 0 the text runs along board x
    # and crosses S2's vertical line 3 mm right of the anchor (145, 85); at 90 it runs along y and clears it.
    pcb = _board(tmp_path, f"angle{text_angle}", [
        _fp("S1", (145, 85, 90), "front", [_text("t1", "WWWWWWWW", (0, 0, text_angle))]),
        _fp("S2", (148, 87, 0), "front", [_line("l2", (0, -4), (0, 0))]),
    ])
    result = silk_overlap.find_overlaps(pcb, 0.0)
    want = {frozenset({_uid("t1"), _uid("l2")})} if kicad_hits else set()
    assert _pairs(result) == want == _kicad_pairs(pcb)
    assert all(o["over_approximated"] for o in result["overlaps"])


def test_text_far_from_other_silk_reports_none_and_kicad_agrees(tmp_path):
    pcb = _board(tmp_path, "textclear", [
        _fp("S1", (145, 85, 0), "front", [_text("t1", "R1", (0, 0, 0))]),
        _fp("S2", (150, 85, 0), "front", [_line("l2", (0, -1), (0, 1))]),
    ])
    result = silk_overlap.find_overlaps(pcb, 0.0)
    assert result["overlaps"] == [] and _kicad_pairs(pcb) == set()
    assert ("S1", "fp_text") not in {(n["footprint"], n["kind"]) for n in result["not_checked"]}


def test_text_on_the_other_side_is_not_compared(tmp_path):
    pcb = _board(tmp_path, "textside", [
        _fp("S1", (145, 85, 0), "back", [_text("t1", "R1", (0, 0, 0), " (justify mirror)")]),
        _fp("S2", (145, 85, 0), "front", [_line("l2", (-1, 0), (1, 0))]),
    ])
    assert silk_overlap.find_overlaps(pcb, 0.0)["overlaps"] == [] and _kicad_pairs(pcb) == set()


@pytest.mark.parametrize(("value", "font", "why"), [
    ("${{VALUE}}", "(size 1 1) (thickness 0.15)", "variable"),
    ("X", '(face "Arial") (size 1 1) (thickness 0.15)', "TrueType"),
    ("X", "(size 1 1)", "thickness"),
])
def test_unmeasurable_text_is_not_checked(tmp_path, value, font, why):
    pcb = _board(tmp_path, "unmeasured", [
        _fp("S1", (145, 85, 0), "front", [_text("t1", value, (0, 0, 0), font=font)]),
        _fp("S2", (145, 85, 0), "front", [_line("l2", (-1, 0), (1, 0))]),
    ])
    result = silk_overlap.find_overlaps(pcb, 0.0)
    assert result["status"] == "partial" and result["overlaps"] == []
    assert [n for n in result["not_checked"] if n["footprint"] == "S1" and why in n["reason"]]


def test_reference_variable_expands_to_the_reference():
    node = parse_string('(fp_text user "${REFERENCE}" (at 0 0 0) (layer "F.SilkS")'
                        " (effects (font (size 1 1) (thickness 0.2))))")
    corners, angle, half = silk_overlap._text_outline(node, "R12")
    assert (corners[2], angle, half) == ((3 * 1.37 / 2, 1.91 / 2), 0.0, 0.1)


def test_justified_text_box_spans_both_sides():
    """Left/right and top/bottom may be flipped by mirroring or keep-upright: the box covers both sides."""
    node = parse_string('(fp_text user "AB" (at 0 0 0) (layer "F.SilkS")'
                        " (effects (font (size 1 1) (thickness 0.2)) (justify left bottom mirror)))")
    assert silk_overlap._text_outline(node, "S1")[0][2] == (2 * 1.37, 1.91)


def _extent(value: str, font: str = "(size 1 1) (thickness 0.01)") -> tuple[float, float]:
    """The text box's half-width and half-height, stroke included, for centred text of 1 mm."""
    node = parse_string(f'(fp_text user "{value}" (at 0 0 0) (layer "F.SilkS") (effects (font {font})))')
    corners, _, half = silk_overlap._text_outline(node, "S1")
    return corners[2][0] + half, corners[2][1] + half


# Figures KiCad 10's pcbnew draws (review of issue 351, measured with KiCad's bundled Python).
@pytest.mark.parametrize(("value", "half_width"), [("mmmmmmmmmm", 12.923 / 2), ("m", 0.643), ("@@@@@@@@@@", 12.476 / 2)])
def test_text_box_covers_the_widest_glyphs_kicad_draws(value, half_width):
    assert _extent(value)[0] >= half_width


def test_text_box_scales_with_line_spacing():
    value = "A\\nB\\nC"
    assert _extent(value, "(size 1 1) (thickness 0.01) (line_spacing 3)")[1] * 2 >= 10.99
    assert _extent(value, "(size 1 1) (thickness 0.01) (line_spacing 3)")[1] > _extent(value)[1]


@pytest.mark.parametrize("spacing", ["0", "-1", "abc"])
def test_unreadable_line_spacing_is_not_measured(spacing):
    with pytest.raises((ValueError, raw_geometry.RawGeometryError)):
        _extent("A", f"(size 1 1) (thickness 0.1) (line_spacing {spacing})")


def test_text_box_is_measured_by_its_corners():
    node = parse_string('(fp_text_box "AB" (start 0 0) (end 4 2) (layer "F.SilkS")'
                        " (effects (font (size 1 1) (thickness 0.15))))")
    assert silk_overlap._text_outline(node, "S1") == ([(0, 0), (4, 0), (4, 2), (0, 2)], 0.0, 0.0)


def test_cm5_minima_text_overlap_found_as_kicad_reports_it(kicad_demos_dir):
    """kicad-cli 10.0.7 reports one silk_overlap with a text item on cm5_minima: the reference field of
    kibuzzard-67795592 against a polygon of kibuzzard-67EBAC4C on B.SilkS."""
    result = silk_overlap.find_overlaps(kicad_demos_dir / "cm5_minima" / "CM5_MINIMA_3.kicad_pcb", 0.0)
    assert frozenset({"81af470a-276f-4ca2-a8b1-3fcbef9f4bc2", "ee92ab5d-e84d-4027-aeee-0ea26da54e87"}) in _pairs(result)
    assert not [n for n in result["not_checked"] if n["kind"] in ("fp_text", "property")]


def test_edge_snap_joins_only_onto_an_unmoved_end():
    # issue 425: ends at 0, 8 and 16 um along one line; 8 joins 0, while 16 is 16 um from that anchor and stays
    from types import SimpleNamespace
    items = [SimpleNamespace(kind="line", uuid=str(i), points=((x, 0.0), (x, 5.0 + i)))
             for i, x in enumerate((0.0, 0.008, 0.016))]
    starts = [line.coords[0] for line in silk_overlap._edge_lines(SimpleNamespace(items=items))]
    assert starts == [(0.0, 0.0), (0.0, 0.0), (0.016, 0.0)]
