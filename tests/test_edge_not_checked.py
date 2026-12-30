"""Issue 838: the placement checks judge the edge rules against the board's real area, and do not answer as if an
edge they never looked at had passed. ``placement_edge`` holds the rules.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from kicad_tools.placement import DesignRules, PlacementAnalyzer
from mcp.server.mcpserver import MCPServer
from shapely.affinity import translate

from boardproof import copper_edge, placement_edge, write_layer
from boardproof.toolsets import verification

FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"
EDGE_RULES = ["edge_clearance", "off_board", "edge_connector_placement"]
A, B, C, D = (136, 77.5), (161, 77.5), (161, 97.5), (136, 97.5)


def _tool(name: str):
    mcp = MCPServer("test")
    verification.build(mcp)
    return mcp._tool_manager.get_tool(name).fn


def _line(a, b, n):
    return (f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.05) (type solid))'
            f' (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-{n:012d}"))')


def _loop(*pts, n=0):
    return [_line(pts[i], pts[(i + 1) % len(pts)], n + i + 1) for i in range(len(pts))]


def _rect(a, c, extra=""):
    return (f'(gr_rect (start {a[0]} {a[1]}) (end {c[0]} {c[1]}) {extra} (stroke (width 0.05) (type solid))'
            ' (fill no) (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-000000000099"))')


def _board(tmp_path: Path, edges: list[str]) -> str:
    pcb = tmp_path / "b.kicad_pcb"
    shutil.copy(FIXTURE, pcb)
    root = write_layer.load(pcb)
    for node in [c for c in root.children if not c.is_atom and c.find("layer") is not None
                 and c.find("layer").values[:1] == ["Edge.Cuts"]]:
        root.remove(node)
    for text in edges:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return str(pcb)


def _answers(pcb: str):
    return (_tool("pcb_check_placement")(pcb), _tool("pcb_validate_proposed_placements")(pcb, {"R1": [500.0, 500.0, 0.0]}),
            _tool("pcb_check_collisions")(pcb))


def _assert_not_checked(pcb: str, why: str) -> None:
    placement, proposed, collisions = _answers(pcb)
    for out in (placement, proposed, collisions):
        assert out["status"] == "incomplete"
        assert why in out["reason"]
        assert out["not_checked"] == EDGE_RULES
    assert placement["passed"] is not True and proposed["is_valid"] is not True
    assert not {c["violation_type"] for c in proposed["collisions"]} & set(EDGE_RULES)


@pytest.mark.parametrize(("edges", "why"), [
    ([], "no Edge.Cuts outline"),
    (_loop(A, B, C, D)[:3], "not closed"),
    (_loop(A, C, B, D), "crosses, branches or lies on itself"),
    ([*_loop(A, B, C, D), _line(A, B, 31)], "crosses, branches or lies on itself"),
    ([_rect(A, C, "(radius 5)")], "corner radius"),
    ([_rect(A, B)], "not closed"),
    ([*_loop(A, B, C, D)[:3], '(gr_curve (pts (xy 136 97.5) (xy 135 90) (xy 135 85) (xy 136 77.5))'
      ' (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))'], "curve"),
], ids=["empty", "open", "bowtie", "doubled", "corner_radius", "flat", "bezier"])
def test_an_outline_without_a_reliable_area_is_not_passed(tmp_path, edges, why):
    _assert_not_checked(_board(tmp_path, edges), why)


def test_a_failing_area_reader_is_not_a_check(tmp_path, monkeypatch):
    pcb = _board(tmp_path, _loop(A, B, C, D))

    def boom(root):
        raise RuntimeError("boom")

    monkeypatch.setattr(copper_edge, "_board_area", boom)
    _assert_not_checked(pcb, "boom")


def test_a_corner_radius_inside_a_footprint_is_not_passed(tmp_path):
    pcb = _board(tmp_path, _loop(A, B, C, D))
    root = write_layer.load(pcb)
    footprint = next(c for c in root.children if not c.is_atom and c.name == "footprint")
    footprint.append(parse_string('(fp_rect (start -1 -1) (end 1 1) (radius 0.8) (stroke (width 0.05) (type solid))'
                                  ' (fill no) (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-000000000098"))'))
    write_layer.save(root, pcb)
    _assert_not_checked(pcb, "corner radius")


def test_the_other_checks_keep_their_results(tmp_path):
    """Two footprints on top of each other are still reported on a board without an outline."""
    pcb = _board(tmp_path, [])
    out = _tool("pcb_validate_proposed_placements")(pcb, {"R1": [20.0, 20.0, 0.0], "D1": [20.0, 20.0, 0.0]})
    assert out["collision_count"] > 0 and out["is_valid"] is False and out["status"] == "incomplete"


def _arc(start, mid, end, n):
    return (f'(gr_arc (start {start[0]} {start[1]}) (mid {mid[0]} {mid[1]}) (end {end[0]} {end[1]})'
            f' (stroke (width 0.05) (type solid)) (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-{n:012d}"))')


# a 6 mm radius on every corner
_K = 6 * (1 - 0.5 ** 0.5)
ROUNDED = [
    _line((142, 77.5), (155, 77.5), 1), _arc((155, 77.5), (161 - _K, 77.5 + _K), (161, 83.5), 2),
    _line((161, 83.5), (161, 91.5), 3), _arc((161, 91.5), (161 - _K, 97.5 - _K), (155, 97.5), 4),
    _line((155, 97.5), (142, 97.5), 5), _arc((142, 97.5), (136 + _K, 97.5 - _K), (136, 91.5), 6),
    _line((136, 91.5), (136, 83.5), 7), _arc((136, 83.5), (136 + _K, 77.5 + _K), (142, 77.5), 8),
]
SHAPES = {
    # name: (outline, a place (board-local) inside the bounding box and off the board)
    "l_shape": (_loop(A, B, (161, 87), (150, 87), (150, 97.5), D), (20.0, 15.0)),
    "rounded": (ROUNDED, (1.5, 1.5)),
    "slot": ([*_loop(A, B, C, D), *_loop((140, 80), (145, 80), (145, 85), (140, 85), n=20)], (6.5, 5.0)),
    "two_boards": ([*_loop(A, B, C, D), *_loop((170, 80), (180, 80), (180, 90), (170, 90), n=40)], (29.0, 5.0)),
}


@pytest.mark.parametrize("name", SHAPES)
def test_a_part_off_the_real_board_inside_the_box_is_found(tmp_path, name):
    edges, (x, y) = SHAPES[name]
    check = _tool("pcb_validate_proposed_placements")
    pcb = _board(tmp_path, edges)
    out = check(pcb, {"R1": [x, y, 0.0]})
    assert out["status"] == "complete" and "not_checked" not in out and out["is_valid"] is False
    assert ("R1", "off_board") in {(c["ref1"], c["violation_type"]) for c in out["collisions"]}
    clear = check(pcb, {"R1": [12.0, 5.0, 0.0]})
    assert not [c for c in clear["collisions"] if c["ref1"] == "R1" and c["violation_type"] in EDGE_RULES]


def test_a_connector_deep_inside_a_shaped_board_is_listed(tmp_path):
    out = _tool("pcb_validate_proposed_placements")(
        _board(tmp_path, SHAPES["l_shape"][0]), {"J1": [8.0, 9.0, 0.0]})
    assert ("J1", "edge_connector_placement") in {(c["ref1"], c["violation_type"]) for c in out["collisions"]}


def test_an_overhang_and_a_near_edge_on_a_shaped_board(tmp_path):
    """R1 (an 0805, courtyard 3.36 x 1.9 mm) by the L's notch, whose edges are x = 14 and y = 9.5 (board-local)."""
    check = _tool("pcb_validate_proposed_placements")
    pcb = _board(tmp_path, SHAPES["l_shape"][0])

    def edge_rows(x, y):
        return {(c["violation_type"], c["message"]) for c in check(pcb, {"R1": [x, y, 0.0]})["collisions"]
                if c["ref1"] == "R1" and c["violation_type"] in EDGE_RULES}

    assert edge_rows(12.4, 15.0) == {("off_board", "courtyard overhangs the board edge but all pads are on the board")}  # courtyard over the notch, pads on the board
    assert edge_rows(13.5, 15.0) == {("off_board", "courtyard partially outside the board")}  # a pad over the notch
    assert edge_rows(12.2, 15.0) == {("edge_clearance", "board edge clearance 0.050mm (min 0.300mm)")}


@pytest.mark.parametrize(("x", "severity"), [(12.4, "warning"), (13.5, "error")])
def test_an_overhang_is_a_warning_and_a_pad_off_the_board_an_error(tmp_path, x, severity):
    pcb = _board(tmp_path, SHAPES["l_shape"][0])
    root = write_layer.load(pcb)
    r1 = [c for c in root.children if not c.is_atom and c.name == "footprint"][1]  # the fixture's R1
    write_layer.set_number(r1.find("at"), 0, 136 + x)
    write_layer.set_number(r1.find("at"), 1, 77.5 + 15)
    write_layer.save(root, pcb)
    rows = _tool("pcb_check_placement")(pcb, detail=True)["violations"]
    assert [v["severity"] for v in rows if v["type"] == "off_board" and v["components"][0] == "R1"] == [severity]


def test_validate_uses_the_boards_own_edge_and_hole_values(tmp_path):
    pcb = _board(tmp_path, _loop(A, B, C, D))
    write_layer.save_project({
        "board": {"design_settings": {"rules": {"min_copper_edge_clearance": 2.0, "min_hole_to_hole": 0.25}}},
        "net_settings": {"meta": {"version": 4}, "classes": [{"name": "Default", "clearance": 0.2}]},
    }, Path(pcb).with_suffix(".kicad_pro"))
    out = _tool("pcb_validate_proposed_placements")(pcb, {"R1": [12.5, 2.0, 0.0]})
    assert out["rules_applied"]["edge_clearance_mm"]["value_mm"] == 2.0
    assert out["rules_applied"]["hole_to_hole_mm"]["value_mm"] == 0.25
    assert ("R1", "edge_clearance") in {(c["ref1"], c["violation_type"]) for c in out["collisions"]}


@pytest.mark.parametrize("name", ["ecc83/ecc83-pp.kicad_pcb", "pic_programmer/pic_programmer.kicad_pcb"])
def test_a_rectangular_demo_gives_the_same_findings_as_the_library(kicad_demos_dir, name):
    """The library's own rows stay on a plain rectangle, and the measurement used on other shapes agrees with them."""
    board = write_layer.load_pcb(kicad_demos_dir / name)
    rules = DesignRules(min_edge_clearance=0.5)
    library = PlacementAnalyzer()
    library._load_pcb_from_instance(board, rules.courtyard_margin)
    expected = library._find_conflicts_internal(rules)
    found, doubt = placement_edge.conflicts(board, rules)
    assert doubt is None and [str(c) for c in found] == [str(c) for c in expected]
    area = translate(placement_edge._board_area(board._sexp), -board.board_origin[0], -board.board_origin[1])
    own = placement_edge._edge_rows(library.get_components(), area, rules)
    kinds = {(c.type, c.component1) for c in expected if c.type in placement_edge.EDGE_TYPES}
    assert kinds and {(c.type, c.component1) for c in own} == kinds
