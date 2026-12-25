"""The coordinate frame of the placement tools (tickets 24 and its review).

kicad_tools reports and accepts footprint positions relative to an "origin" it
detects. Since 0.23.0 (build ticket 42) that is the min corner of the bounding box of
every top-level Edge.Cuts ``gr_*`` item, arc bulges and circles included, or (0, 0) when
there is none or one it cannot read (0.20.0 used the first ``gr_rect`` start, else the
min over ``gr_line`` endpoints, which is not the top-left corner of a reversed rect, a
polygon or a second rect). The tools read the origin from the RAW Edge.Cuts nodes with
their own arithmetic, cross-check it against the library, return it numerically, and
refuse to place or snap when the outline cannot be read exactly (a curve, an item the
library cannot read). Raw (at) nodes are always what the tests read back.
"""

from __future__ import annotations

import math
import shutil
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import write_layer
from boardproof.toolsets import placement as placement_toolset

REPO = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"
# simple_led: (gr_rect (start 136 77.5) (end 161 97.5)) on Edge.Cuts; R1 at raw (148.5 85.5).
RULE_BBOX = "min corner of the Edge.Cuts bounding box (arc bulges and circles included)"
RULE_NONE = "none: page origin (0,0)"

COORDINATE_TOOLS = [
    "place_footprints", "snap_footprints_to_grid", "propose_autoplacement",
]

RELATIVE_TOOLS = ["align_footprints", "distribute_footprints", "confirm_autoplacement"]
REFUSAL = "the Edge.Cuts outline cannot be read exactly: use propose_board_outline to normalise the outline"


@pytest.fixture
def fns() -> dict:
    mcp = MCPServer("test")
    placement_toolset.build(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def board(tmp_path: Path) -> Path:
    dest = tmp_path / "simple_led.kicad_pcb"
    shutil.copy(FIXTURE, dest)
    return dest


# -- fixtures built through kicad_tools nodes ------------------------------------------


def _edit(pcb: Path, mutate) -> None:
    from kicad_tools.schema import PCB

    board = PCB.load(pcb)
    mutate(board._sexp)
    write_layer.save_pcb(board, pcb)


def _drop_outline(root) -> None:
    for node in [n for n in root.children if n.name == "gr_rect"]:
        root.remove(node)


def _add_rect(root, start, end) -> None:
    from kicad_tools.sexp import parse_string

    root.append(parse_string(
        f'(gr_rect (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) '
        '(stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))'
    ))


def two_rects_outline_second(board: Path) -> None:
    def mutate(root):
        _drop_outline(root)
        _add_rect(root, (150, 85), (155, 90))
        _add_rect(root, (136, 77.5), (161, 97.5))

    _edit(board, mutate)


def poly_outline(board: Path) -> None:
    from kicad_tools.sexp import parse_string

    def mutate(root):
        _drop_outline(root)
        root.append(parse_string(
            '(gr_poly (pts (xy 136 77.5) (xy 161 77.5) (xy 161 97.5) (xy 136 97.5)) '
            '(stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))'
        ))

    _edit(board, mutate)


def no_outline(board: Path) -> None:
    _edit(board, _drop_outline)


def _raw_at(pcb: Path, ref: str) -> tuple[float, ...]:
    from kicad_tools.sexp import parse_file

    for fp in parse_file(pcb).find_all("footprint"):
        if any(
            t.values and t.values[0] == "reference" and t.values[1] == ref
            for t in fp.find_all("fp_text")
        ):
            return tuple(float(v) for v in fp.find("at").values)
    raise AssertionError(f"{ref} not found")


def _place(fns: dict, board: Path, **spec) -> dict:
    return fns["place_footprints"].fn(
        pcb_path=str(board), specs=[{"reference": "R1", "x": 10.0, "y": 5.0, **spec}]
    )


# -- descriptions -----------------------------------------------------------------------

RULE_TEXT = (
    "local (0,0) is the top-left corner of the bounding box of the Edge.Cuts outline (arc "
    "bulges and circles included); the tool refuses an outline it cannot read exactly (a "
    "curve, an arc inside a polygon, a legacy arc without a mid point, Edge.Cuts graphics "
    "inside a footprint, a malformed or unsupported Edge.Cuts item); without any outline "
    "coordinates are page coordinates"
)


def _flat(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.parametrize("name", COORDINATE_TOOLS)
def test_coordinate_taking_tools_state_the_rule_exactly(fns: dict, name: str) -> None:
    assert RULE_TEXT in _flat(fns[name].description)


@pytest.mark.parametrize("name", RELATIVE_TOOLS)
def test_relative_tools_do_not_tell_the_caller_to_pass_coordinates(fns: dict, name: str) -> None:
    text = _flat(fns[name].description)
    assert "never pass page" not in text
    assert "relative" in text and "local positions" in text


def test_snap_description_says_the_grid_is_anchored_at_the_outline_corner(fns: dict) -> None:
    text = _flat(fns["snap_footprints_to_grid"].description)
    assert "anchored at the outline corner" in text
    assert "not on the editor's absolute grid unless the corner is" in text


def test_the_skill_states_the_rule() -> None:
    text = _flat((REPO / ".claude" / "skills" / "kicad-pcb" / "SKILL.md").read_text(encoding="utf-8"))
    assert RULE_TEXT in text


# -- behaviour: raw file checked ----------------------------------------------------------


@pytest.mark.parametrize(
    "build", [two_rects_outline_second, poly_outline],
    ids=["two-rects", "poly-outline"],
)
def test_outlines_0_20_refused_are_read_at_their_top_left_corner(fns: dict, board: Path, build) -> None:
    """0.20.0's origin was not the top-left corner of these outlines, so they were refused.
    0.23.0's is, and the raw reader agrees: local coordinates land at corner + local."""
    build(board)
    result = _place(fns, board)
    assert result["status"] == "ok", result
    assert result["origin_mm"] == [136.0, 77.5]
    assert result["origin_rule"] == RULE_BBOX
    assert _raw_at(board, "R1")[:2] == (146.0, 82.5)


def text_on_edge_cuts(board: Path) -> None:
    from kicad_tools.sexp import parse_string

    def mutate(root):
        root.append(parse_string(
            '(gr_text "EDGE" (at 150 90 0) (layer "Edge.Cuts") '
            '(effects (font (size 1 1) (thickness 0.15))))'
        ))

    _edit(board, mutate)


@pytest.mark.parametrize(
    "build", [text_on_edge_cuts], ids=["unsupported-item"]
)
def test_outlines_the_reader_cannot_read_exactly_are_refused_and_move_nothing(
    fns: dict, board: Path, build
) -> None:
    build(board)
    before = board.read_bytes()
    for name, kwargs in (
        ("place_footprints", {"specs": [{"reference": "R1", "x": 10.0, "y": 5.0}]}),
        ("snap_footprints_to_grid", {"refs": ["R1"], "grid_mm": 1.0}),
        ("propose_autoplacement", {"refs": ["R1"]}),
    ):
        result = fns[name].fn(pcb_path=str(board), **kwargs)
        assert result["status"] == "error", (name, result)
        assert REFUSAL in result["reason"]
        assert "origin_mm" in result and "origin_rule" in result and "frame" in result
    assert board.read_bytes() == before


def test_no_outline_at_all_places_in_page_coordinates(fns: dict, board: Path) -> None:
    no_outline(board)
    result = _place(fns, board)
    assert result["status"] == "ok", result
    assert result["origin_mm"] == [0.0, 0.0]
    assert result["origin_rule"] == RULE_NONE
    assert result["frame"].startswith("page coordinates (no outline yet)")
    assert _raw_at(board, "R1")[:2] == (10.0, 5.0)


def test_disagreement_with_the_library_is_an_error_and_moves_nothing(
    fns: dict, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_tools.schema import PCB

    def wrong(self) -> None:
        self._board_origin = (1.0, 1.0)

    monkeypatch.setattr(PCB, "_detect_board_origin", wrong)
    before = board.read_bytes()
    result = _place(fns, board)
    assert result["status"] == "error"
    assert "disagree" in result["reason"]
    assert board.read_bytes() == before


# -- results of every coordinate-taking tool carry the computed frame ------------------------


def _assert_frame(result: dict) -> None:
    assert result["origin_mm"] == [136.0, 77.5], result
    assert result["origin_rule"] == RULE_BBOX
    assert "136" in result["frame"]


def test_error_and_incomplete_results_carry_the_frame_too(fns: dict, board: Path) -> None:
    for result in (
        fns["align_footprints"].fn(pcb_path=str(board), refs=["R1", "NOPE"], axis="x", edge="min"),
        fns["distribute_footprints"].fn(pcb_path=str(board), refs=["J1", "R1", "NOPE"], axis="x"),
        fns["snap_footprints_to_grid"].fn(pcb_path=str(board), refs=["NOPE"], grid_mm=1.0),
    ):
        assert result["status"] == "error"
        _assert_frame(result)


# -- rotation -----------------------------------------------------------------------------


# -- fix round 1 of build ticket 42: outlines the reader cannot read exactly are refused -------
# The review found two outlines KiCad loads whose exact bounding box differs from what both
# this reader and kicad_tools computed, with no problem reported. Coordinator decision: fail
# closed and name the item.

COORDINATE_CALLS = (
    ("place_footprints", lambda ref: {"specs": [{"reference": ref, "x": 10.0, "y": 5.0}]}),
    ("snap_footprints_to_grid", lambda ref: {"refs": [ref], "grid_mm": 1.0}),
    ("propose_autoplacement", lambda ref: {"refs": [ref]}),
)


def _assert_refused(
    fns: dict, board: Path, ref: str, *names: str, hints: tuple = (REFUSAL,), absent: tuple = ()
) -> None:
    before = board.read_bytes()
    for tool, kwargs in COORDINATE_CALLS:
        result = fns[tool].fn(pcb_path=str(board), **kwargs(ref))
        assert result["status"] == "error", (tool, result)
        for text in hints + names:
            assert text in result["reason"], (tool, text, result["reason"])
        for text in absent + ("the library cannot read",):
            assert text not in result["reason"], (tool, text, result["reason"])
        assert "NOT board-local" in result["frame"]
    assert board.read_bytes() == before


def poly_with_an_arc(board: Path) -> None:
    """A gr_poly whose points end with an (arc ...) bulging 10 mm left of every xy point
    (KiCad loads it: the save below is parse-checked)."""
    from kicad_tools.sexp import parse_string

    def mutate(root):
        _drop_outline(root)
        root.append(parse_string(
            '(gr_poly (pts (xy 136 77.5) (xy 161 77.5) (xy 161 97.5) (xy 136 97.5) '
            '(arc (start 136 97.5) (mid 126 87.5) (end 136 77.5))) '
            '(stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))'
        ))

    _edit(board, mutate)


def test_a_polygon_with_an_arc_among_its_points_is_refused_by_name(fns: dict, board: Path) -> None:
    """KiCad's bounding box includes the arc's bulge (left edge 126 here); this reader and
    kicad_tools read only the xy points (136). Was: placed at origin x 136 with no problem."""
    poly_with_an_arc(board)
    fields, problem = placement_toolset._outline_frame(board)
    assert problem is not None and "gr_poly" in problem and "(arc ...)" in problem
    assert fields["origin_mm"] == [136.0, 77.5]
    _assert_refused(fns, board, "R1", "gr_poly", "(arc ...)")


def legacy_arc(board: Path) -> None:
    """A legacy gr_arc (start = centre, end = arc start, angle), on a board whose version
    header is KiCad 5's, so KiCad loads it (parse-checked save). KiCad reads it as the arc
    (start 136 97.5) (mid 126 87.5) (end 136 77.5) (its own upgrade writes that), and
    kicad_tools agrees: origin (126, 77.5)."""
    from kicad_tools.sexp import parse_string

    def mutate(root):
        write_layer.set_number(root.find("version"), 0, 20171130)
        root.append(parse_string(
            '(gr_arc (start 136 87.5) (end 136 77.5) (angle -180) (layer Edge.Cuts) (width 0.1))'
        ))

    _edit(board, mutate)


def test_a_legacy_arc_is_refused_with_a_true_reason(fns: dict, board: Path) -> None:
    """Was: "Edge.Cuts holds gr_arc without (mid ...), which the library cannot read as
    outline, so it uses the page origin", with origin_mm (0, 0), while the library read the
    arc and applied (126, 77.5)."""
    from kicad_tools.schema import PCB

    legacy_arc(board)
    assert tuple(PCB.load(board)._board_origin) == (126.0, 77.5)
    fields, problem = placement_toolset._outline_frame(board)
    assert problem is not None and "gr_arc without (mid ...)" in problem
    assert "cannot read" not in problem and "page origin" not in problem
    assert fields["origin_mm"] != [0.0, 0.0]
    before = board.read_bytes()
    for tool, kwargs in COORDINATE_CALLS:
        result = fns[tool].fn(pcb_path=str(board), **kwargs("R1"))
        assert result["status"] == "error", (tool, result)
        assert "gr_arc without (mid ...)" in result["reason"], (tool, result["reason"])
        assert "cannot read" not in result["reason"]
    assert board.read_bytes() == before


def test_the_library_origin_in_a_disagreement_is_rounded_too(
    fns: dict, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_tools.schema import PCB

    def noisy(self) -> None:
        self._board_origin = (1.0000000000000002, 0.9999999999999998)

    monkeypatch.setattr(PCB, "_detect_board_origin", noisy)
    result = _place(fns, board)
    assert result["status"] == "error" and "disagree" in result["reason"]
    assert "[1.0, 1.0]" in result["reason"]


R_ARC = math.sqrt(4.475**2 + 10**2)  # radius of the circle through (136, 77.5), (131, 82), (136, 97.5), centre (140.475, 87.5)


@pytest.mark.parametrize("name,points,axis,pick,expected", [
    # by hand: equal distance to start and end gives y = 87.5; to start and mid: 136^2 - 272 cx + 100 = 131^2 - 262 cx + 30.25,
    # so cx = 140.475 and r = sqrt(4.475^2 + 10^2) = 10.9556; the leftmost point cx - r = 129.519 is none of the three points
    ("left", ((136.0, 77.5), (131.0, 82.0), (136.0, 97.5)), 0, min, 140.475 - R_ARC),
    # the same arc mirrored in x (x -> -x): centre (-140.475, 87.5), the rightmost point -140.475 + r = -129.519
    ("right", ((-136.0, 77.5), (-131.0, 82.0), (-136.0, 97.5)), 0, max, -140.475 + R_ARC),
    # x and y swapped: centre (87.5, 140.475), the topmost (smallest y) point 140.475 - r = 129.519
    ("top", ((77.5, 136.0), (82.0, 131.0), (97.5, 136.0)), 1, min, 140.475 - R_ARC),
    # swapped and y negated: centre (87.5, -140.475), the bottom (largest y) point -140.475 + r = -129.519
    ("bottom", ((77.5, -136.0), (82.0, -131.0), (97.5, -136.0)), 1, max, -140.475 + R_ARC),
])
def test_arc_extent_includes_the_axis_extreme_that_is_none_of_start_mid_end(name, points, axis, pick, expected) -> None:
    """Each arc is the bulge of a circle whose axis extreme (named by ``name``) is none of start, mid and end.
    The two copies of the arc-extent code must agree."""
    from boardproof import raw_geometry

    given = [p[axis] for p in points]
    assert (expected < min(given) if pick is min else expected > max(given)), name  # really beyond the three points
    for fn in (placement_toolset._arc_extent, raw_geometry.arc_extent):
        extent = [p[axis] for p in fn(*points)]
        assert pick(extent) == pytest.approx(expected, abs=1e-9), (name, fn)
