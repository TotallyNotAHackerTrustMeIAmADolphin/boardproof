"""Issue 839: a ``gr_rect`` or ``fp_rect`` on Edge.Cuts with ``(radius ...)`` is read with its real corners.

The shape is compared with what ``kicad-cli`` plots, not with what the reader says about itself.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
import subprocess
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer
from shapely.geometry import Point, Polygon
from shapely.ops import unary_union

from boardproof import (board_texts, copper_edge, edge_loops, placement_anchor, raw_geometry, silk_overlap, write_layer,
                        zone_outline_edit)
from boardproof.toolsets import placement, verification
from tests._fixture_copy import copy_fixture
from tests.test_board_texts import _add, _board, _part
from tests.test_reference_text_placement import _fp

A, C = (136, 77.5), (161, 97.5)
OUTSIDE = (137.0, 78.5)  # in the sharp corner, 7.07 mm from the centre of the 6 mm arc at (142, 83.5)
REAL = unary_union([Polygon([(142, 77.5), (155, 77.5), (155, 97.5), (142, 97.5)]),
                    Polygon([(136, 83.5), (161, 83.5), (161, 91.5), (136, 91.5)]),
                    *[Point(x, y).buffer(6, 256) for x in (142, 155) for y in (83.5, 91.5)]])


def _edge_rect(a, c, radius: str = "(radius 6)", kind: str = "gr_rect", n: int = 99) -> str:
    return (f'({kind} (start {a[0]} {a[1]}) (end {c[0]} {c[1]}) {radius} (stroke (width 0.05) (type solid)) (fill no)'
            f' (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-{n:012d}"))')


def _rounded(tmp_path: Path, items: list[str], edges: list[str] | None = None) -> Path:
    pcb = _board(tmp_path, items)
    root = write_layer.load(pcb)
    for node in [c for c in root.children if not c.is_atom and c.find("layer") is not None
                 and c.find("layer").values[:1] == ["Edge.Cuts"]]:
        root.remove(node)
    for text in [_edge_rect(A, C)] if edges is None else edges:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


def _plotted(pcb: Path, out: Path) -> Polygon:
    """The area inside KiCad's own Edge.Cuts plot, in the board file's frame: its lines and arcs, strung together."""
    subprocess.run(["kicad-cli", "pcb", "export", "gerbers", "--no-protel-ext", "-l", "Edge.Cuts", "-o", str(out), str(pcb)],
                   check=True, capture_output=True, timeout=60)
    text = next(out.glob("*Edge_Cuts*")).read_text()
    points: list[tuple[float, float]] = []
    code = "1"
    for mode, x, y, i, j in re.findall(r"^(?:G0([123])\*|X(-?\d+)Y(-?\d+)(?:I(-?\d+)J(-?\d+))?D01\*)", text, re.MULTILINE):
        if mode:
            code = mode
            continue
        end = (int(x) / 1e6, int(y) / 1e6)
        if code != "1" and points:
            start = points[-1]
            centre = (start[0] + int(i) / 1e6, start[1] + int(j) / 1e6)
            a0, a1 = (math.atan2(p[1] - centre[1], p[0] - centre[0]) for p in (start, end))
            sweep = -((a0 - a1) % math.tau) if code == "2" else (a1 - a0) % math.tau
            r = math.dist(centre, start)
            points += [(centre[0] + r * math.cos(a0 + sweep * k / 90), centre[1] + r * math.sin(a0 + sweep * k / 90))
                       for k in range(1, 90)]
        points.append(end)
    return Polygon([(x, -y) for x, y in points])


def _ours(pcb: Path) -> Polygon:
    outline = raw_geometry.read_board_outline(write_layer.load(pcb))
    assert outline.problems == ()
    (item,) = outline.items
    assert item.kind == "poly" and item.corner_radius_mm > 0
    points: list[tuple[float, float]] = []
    for a in item.contour.items:
        points += edge_loops.arc_points(a.start, a.mid, a.end)
    return Polygon(points)


def _same_shape(pcb: Path, tmp_path: Path) -> None:
    ours, kicad = _ours(pcb), _plotted(pcb, tmp_path / "g")
    assert kicad.is_valid and ours.hausdorff_distance(kicad) < 0.01
    assert ours.symmetric_difference(kicad).area < 0.005 * ours.length  # the chords of both


@pytest.mark.parametrize("radius", ["3", "10", "14", "100", "0.01"])
def test_the_corners_are_where_kicad_plots_them(tmp_path, radius):
    pcb = _rounded(tmp_path, [], [_edge_rect((100, 100), (130, 120), f"(radius {radius})")])
    _same_shape(pcb, tmp_path)


@pytest.mark.parametrize("angle", [0, 90, 30])
def test_a_footprints_rectangle_turns_with_it_as_kicad_plots_it(tmp_path, angle):
    footprint = (f'(footprint "T:E" (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000097") (at 100 100 {angle}) '
                 + _edge_rect((0, 0), (30, 20), "(radius 3)", "fp_rect") + ")")
    pcb = _rounded(tmp_path, [footprint], [])
    _same_shape(pcb, tmp_path)


@pytest.mark.parametrize("radius", ["", "(radius 0)", "(radius -3)", "(radius 0.0000005)"])
def test_without_a_radius_the_rectangle_stays_two_corners(tmp_path, radius):
    pcb = _rounded(tmp_path, [], [_edge_rect(A, C, radius)])
    (item,) = raw_geometry.read_board_outline(write_layer.load(pcb)).items
    assert (item.kind, item.points, item.corner_radius_mm) == ("rect", (A, C), 0.0)


def test_the_box_is_exactly_the_rectangles(tmp_path):
    a, c = (114.3, 80.01), (214.3, 160.01)  # here the circles fitted to the arcs are off in the last bits
    pcb = _rounded(tmp_path, [], [_edge_rect(a, c, "(radius 3.3)")])
    assert raw_geometry.read_board_outline(write_layer.load(pcb)).bbox_mm == (*a, *c)


@pytest.mark.parametrize("angle", [0, 30])
def test_a_radius_of_half_the_side_or_more_closes_on_any_coordinates(angle):
    """Where a straight side has no length two arcs meet, and they must meet exactly."""
    rng = random.Random(839)
    for _ in range(150):
        x, y = (round(rng.uniform(20, 200), 2) for _ in range(2))
        end = (round(x + rng.uniform(5, 100), 2), round(y + rng.uniform(5, 100), 2))
        rect = _edge_rect((x, y), end, "(radius 100)", "fp_rect")
        root = parse_string(f'(kicad_pcb (version 20260206) (footprint "T:E" (layer "F.Cu") (at 100 100 {angle}) {rect}))')
        area = copper_edge._board_area(root)
        assert area.geom_type == "Polygon" and area.is_valid, rect


def test_a_radius_just_under_half_the_side_closes():
    """Sides of almost no length: the arc ends computed from the two centres differ in the last bits."""
    rect = _edge_rect((-49.1, -349.9), (246.445168, -54.354832), "(radius 147.772584)")
    area = copper_edge._board_area(parse_string(f"(kicad_pcb (version 20260206) {rect})"))
    assert area.geom_type == "Polygon" and area.is_valid


def test_a_radius_beyond_what_kicad_holds_is_a_problem(tmp_path):
    root = write_layer.load(_rounded(tmp_path, [], []))
    root.append(parse_string(_edge_rect(A, C, "(radius 1e303)")))
    assert "radius" in raw_geometry.read_board_outline(root).problems[0]
    assert "radius" in edge_loops.classify(root).problems[0]


@pytest.mark.parametrize("radius", ["(radius 3) (radius 8)", "(radius 3 4)"])
def test_a_radius_that_cannot_be_read_is_a_problem(tmp_path, radius):
    root = write_layer.load(_rounded(tmp_path, [], []))
    root.append(parse_string(_edge_rect(A, C, radius)))  # not saved: KiCad's own reading of it is not the point
    assert "radius" in raw_geometry.read_board_outline(root).problems[0]
    assert "radius" in edge_loops.classify(root).problems[0]


def test_copper_past_a_round_corner_is_found(tmp_path):
    pcb = _rounded(tmp_path, [_fp("R9", (137.6, 78.6, 0))])
    out = copper_edge.find_copper_outside_edge(pcb)
    assert out["status"] == "complete" and out["finding_count"] > 0


def test_silk_past_a_round_corner_is_found(tmp_path):
    line = ('(fp_line (start 0 0) (end 4 4) (stroke (width 0.12) (type solid)) (layer "F.SilkS")'
            ' (uuid "00000000-0000-0000-0000-000000000013"))')
    part = _part("S1", 137.0, 78.5, line).replace('(layer "F.Fab")', '(layer "F.Fab") (hide yes)')
    out = silk_overlap.find_edge_clearance(_rounded(tmp_path, [part]), 0.0)
    assert out["status"] == "complete" and out["findings"]


def test_a_text_past_a_round_corner_covers_the_board_edge(tmp_path):
    pcb = _rounded(tmp_path, [])
    out = board_texts.propose_board_texts(pcb, [_add("X", *OUTSIDE)], tmp_path / "out")
    assert [c["kind"] for c in out["texts"][0]["covers"]] == ["board_edge"]


def test_the_shared_area_is_the_real_one(tmp_path):
    """The area behind the silk labels, the reference texts and the guided route."""
    area = copper_edge._board_area(write_layer.load(_rounded(tmp_path, [])))
    assert area.symmetric_difference(REAL).area < 0.05 and not area.contains(Point(*OUTSIDE))


def test_placement_takes_the_corners_as_obstacles(tmp_path):
    pcb = _rounded(tmp_path, [_fp("R9", (148, 87, 0))])
    outline, problem = placement_anchor.outline_rect(write_layer.load(pcb))
    assert problem is None and outline.box == (*A, *C) and outline.cutouts
    assert any(b[0] <= OUTSIDE[0] <= b[2] and b[1] <= OUTSIDE[1] <= b[3] for b in outline.cutouts)
    mcp = MCPServer("test")
    placement.build(mcp)
    out = mcp._tool_manager.get_tool("propose_autoplacement").fn(str(pcb), ["R9"])
    at = out["proposed_positions"]["R9"]
    for x, y in ((-1.5, -0.65), (1.5, -0.65), (-1.5, 0.65), (1.5, 0.65)):  # the pads' corners
        assert REAL.contains(Point(A[0] + at["x"] + x, A[1] + at["y"] + y))


@pytest.mark.parametrize("edge", [_edge_rect(A, (161, 77.5), ""), _edge_rect(A, (161, 77.5)), _edge_rect(A, (136, 97.5), "")])
def test_a_rectangle_without_area_is_refused(tmp_path, edge):
    outline, problem = placement_anchor.outline_rect(write_layer.load(_rounded(tmp_path, [], [edge])))
    assert outline is None and "no width or no height" in problem


def test_the_loop_reader_has_the_same_shape(tmp_path):
    for radius, real in (("(radius 6)", REAL), ("(radius 100)", None)):
        root = write_layer.load(_rounded(tmp_path, [], [_edge_rect(A, C, radius)]))
        loops = edge_loops.classify(root)
        assert not loops.problems
        ring = Polygon(loops.outer.points)
        assert ring.is_valid
        want = real if real is not None else copper_edge._board_area(root)
        assert ring.symmetric_difference(want).area < 0.5


def test_a_zone_may_reach_the_straight_side_but_not_the_corner(tmp_path):
    board, curved = zone_outline_edit._board_shape(write_layer.load(_rounded(tmp_path, [])))
    assert curved and board.covers(Polygon([(145, 77.5), (150, 77.5), (150, 80), (145, 80)]))
    assert not board.covers(Point(*OUTSIDE))


def test_the_placement_checks_judge_a_rounded_board(tmp_path):
    mcp = MCPServer("test")
    verification.build(mcp)
    pcb = _rounded(tmp_path, [_fp("R9", (137.6, 78.6, 0))])
    out = mcp._tool_manager.get_tool("pcb_check_placement").fn(str(pcb))
    assert out["status"] != "incomplete" and "off_board" in out["counts_by_kind"]


# the rows of the table measured for the plan (issue 839); a problem is a problem in both readers
TABLE = [("(radius 3)", A, C), ("(radius 10)", A, C), ("(radius 14)", A, C), ("(radius 100)", A, C), ("(radius 0)", A, C),
         ("", A, C), ("(radius -3)", A, C), ("(radius 0.000001)", A, C), ("(radius 0.0000005)", A, C), ("(radius 3)", C, A),
         ("(radius 3)", (161, 77.5), (136, 97.5)), ("(radius 3) (radius 8)", A, C), ("(radius)", A, C)]


@pytest.mark.parametrize(("radius", "start", "end"), TABLE)
def test_both_outline_readers_give_the_same_shape(tmp_path, radius, start, end):
    root = write_layer.load(_rounded(tmp_path, [], []))
    root.append(parse_string(_edge_rect(start, end, radius)))  # not saved: KiCad cannot load every row
    outline, loops = raw_geometry.read_board_outline(root), edge_loops.classify(root)
    assert bool(outline.problems) == bool(loops.problems)
    if not outline.problems:
        shared = Polygon(silk_overlap._edge_lines(outline)[0])
        assert shared.symmetric_difference(Polygon(loops.outer.points)).area < 0.005 * shared.length
    else:
        assert "radius" in outline.problems[0]


@pytest.mark.parametrize("radius", ["(radius 0.000001)", "(radius 0.0000005)"])
def test_a_radius_nobody_can_see_leaves_an_everyday_board(tmp_path, radius):
    pcb = _rounded(tmp_path, [_fp("R9", (148, 87, 0))], [_edge_rect(A, C, radius)])
    mcp = MCPServer("test")
    verification.build(mcp)
    assert mcp._tool_manager.get_tool("pcb_check_placement").fn(str(pcb))["status"] != "incomplete"
    outline, problem = placement_anchor.outline_rect(write_layer.load(pcb))
    assert problem is None and outline.cutouts == ()


# taken on origin/main before this change (kicad-cli 10.0.9 demos)
_BEFORE = {"pic_programmer/pic_programmer.kicad_pcb": "0a5f04148d54cfe3", "ecc83/ecc83-pp.kicad_pcb": "10298509b4e09f65"}


@pytest.mark.parametrize("name", _BEFORE)
def test_a_demo_without_a_radius_gives_byte_identical_answers(kicad_demos_dir, tmp_path, name):
    path = Path(copy_fixture(kicad_demos_dir / Path(name).parent, tmp_path / "demo")) / Path(name).name
    root = write_layer.load(path)
    o = raw_geometry.read_board_outline(root)
    loops = edge_loops.classify(root)
    answers = [[(i.kind, i.uuid, i.points, i.width_mm, repr(i.contour)) for i in o.items], o.bbox_mm, o.problems,
               repr(placement_anchor.outline_rect(root)), copper_edge.find_copper_outside_edge(path),
               silk_overlap.find_edge_clearance(path, 0.1), repr(loops.outer and loops.outer.points),
               [repr(s.points) for s in loops.slots], loops.problems]
    assert hashlib.sha256(json.dumps(answers, default=str).encode()).hexdigest()[:16] == _BEFORE[name]
