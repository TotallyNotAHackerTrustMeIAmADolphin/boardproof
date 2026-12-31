"""``place_footprints`` on every outline that is proven closed and simple (GitHub issue 862).

Boards are the golden board with its Edge.Cuts replaced through the write layer's tree API on a ``tmp_path`` copy.
The second opinion on "inside" and "outside" is KiCad's own: ``pcbnew``'s board polygon against its courtyard
polygon, and ``kicad-cli pcb drc`` (``copper_edge_clearance``) for a part across the edge.
"""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

import pytest
import shapely
from mcp.server.mcpserver import MCPServer

from boardproof import edge_loops, kicad_cli, outline_shape, placement_anchor, write_layer
from boardproof.toolsets import placement as placement_toolset
from tests._fixture_copy import copy_fixture
from tests._kicad_oracle import _quiet_env, kicad_python
from tests.test_placement_rounded_outline import (BOX, H, W, _arc, _circle_node, _golden, _line, _poly, _rect_loop,
                                                  _replace_outline, _rounded)

X0, Y0, X1, Y1 = BOX
XM, YM = X0 + W / 2, Y0 + H / 2
GAP = 0.02  # "just inside" and "just outside"

_ORACLE = """
import json, sys
import pcbnew
board = pcbnew.LoadBoard(sys.argv[1])
outline = pcbnew.SHAPE_POLY_SET()
ok = board.GetBoardPolygonOutlines(outline, False)
part = board.FindFootprintByReference(sys.argv[2])
part.BuildCourtyardCaches()
yard = pcbnew.SHAPE_POLY_SET(part.GetCourtyard(pcbnew.F_CrtYd))
area = yard.Area()
yard.BooleanSubtract(outline)
print(json.dumps({"ok": bool(ok), "area": area, "outside": yard.Area()}))
"""


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer("test")
    placement_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _pcbnew_outside(pcb: Path, ref: str, tmp_path: Path) -> bool:
    """Whether KiCad says part of ``ref``'s front courtyard is off the board."""
    script = tmp_path / "oracle" / "outside.py"
    script.parent.mkdir(exist_ok=True)
    script.write_text(_ORACLE, encoding="utf-8")
    done = subprocess.run([str(kicad_python()), "-I", str(script), str(pcb), ref], capture_output=True, text=True,
                          timeout=300, env=_quiet_env(script.parent))
    answer = json.loads(done.stdout.strip().splitlines()[-1])
    assert answer["ok"] and answer["area"] > 0, answer
    return answer["outside"] > 0


def _loop(*points) -> list:
    return [_line(p, points[(i + 1) % len(points)]) for i, p in enumerate(points)]


def _offsets(pcb: Path, ref: str = "R1") -> tuple[float, float, float, float]:
    """The part's box relative to its footprint position, from the raw tokens."""
    part = placement_anchor.read_parts(write_layer.load(pcb), {ref})[0]
    return (part.box[0] - part.at[0], part.box[1] - part.at[1], part.box[2] - part.at[0], part.box[3] - part.at[1])


def _spec(at, ref: str = "R1") -> dict:
    return {"reference": ref, "x": round(at[0] - X0, 6), "y": round(at[1] - Y0, 6)}


def _l_shape():  # the top right quadrant is missing
    return _loop((X0, Y0), (XM, Y0), (XM, YM), (X1, YM), (X1, Y1), (X0, Y1))


def _notch_points():
    return [(X0, Y0), (X0 + 20, Y0), (X0 + 20, Y0 + 10), (X0 + 30, Y0 + 10), (X0 + 30, Y0), (X1, Y0), (X1, Y1), (X0, Y1)]


def _slanted():  # the right side runs from (X1 - 20, Y0) to (X1, Y1)
    return _loop((X0, Y0), (X1 - 20, Y0), (X1, Y1), (X0, Y1))


def _arc_side():  # the top side dips 2 mm into the board in an arc
    return [_line((X0, Y0), (XM - 3, Y0)), _arc((XM - 3, Y0), (XM, Y0 + 2), (XM + 3, Y0)), _line((XM + 3, Y0), (X1, Y0)),
            _line((X1, Y0), (X1, Y1)), _line((X1, Y1), (X0, Y1)), _line((X0, Y1), (X0, Y0))]


def _inside_and_outside(name: str, off) -> tuple[tuple[float, float], tuple[float, float]]:
    """Footprint positions that put the box ``GAP`` inside and ``GAP`` past one edge of the shape."""
    bx0, by0, bx1, by1 = off
    y = Y0 + 10.0
    if name == "l":  # the upright side of the missing quadrant
        return (XM - GAP - bx1, y), (XM + GAP - bx1, y)
    if name in ("notch", "gr_poly"):  # the floor of the notch
        return (X0 + 25, Y0 + 10 + GAP - by0), (X0 + 25, Y0 + 10 - GAP - by0)
    if name == "slanted":  # the box's top right corner against the slanted side
        edge = X1 - 20 + 20 * (y + by0 - Y0) / H
        return (edge - GAP - bx1, y), (edge + GAP - bx1, y)
    lowest = Y0 + 2  # "arc": the middle of the dip
    return (XM, lowest + GAP - by0), (XM, lowest - GAP - by0)


SHAPES = {"l": _l_shape, "notch": lambda: _loop(*_notch_points()), "slanted": _slanted, "arc": _arc_side,
          "gr_poly": lambda: [_poly(_notch_points())]}


@pytest.mark.parametrize("name", sorted(SHAPES))
def test_a_part_just_inside_is_taken_and_just_outside_is_refused_as_kicad_judges_it(tmp_path, tools, name):
    pcb = _replace_outline(_golden(tmp_path, name), SHAPES[name]())
    inside, outside = _inside_and_outside(name, _offsets(pcb))
    result = tools["place_footprints"](str(pcb), [_spec(inside)])
    assert result["status"] == "ok" and "over_edge" not in result, result
    assert not _pcbnew_outside(pcb, "R1", tmp_path)
    before = pcb.read_bytes()
    refused = tools["place_footprints"](str(pcb), [_spec(outside)])
    assert refused["status"] == "error" and refused["code"] in ("outside_outline", "in_cutout"), refused
    assert pcb.read_bytes() == before
    placement_anchor.write_positions(pcb, {"R1": outside})  # past the tool, so KiCad judges the refused place
    assert _pcbnew_outside(pcb, "R1", tmp_path)


def test_kicad_drc_reports_copper_at_the_edge_for_a_refused_place(tmp_path, tools):
    pcb = _replace_outline(_golden(tmp_path), _l_shape())
    across = (XM - (_offsets(pcb)[2] - 0.5), Y0 + 10.0)  # one pad lies on the notch side
    refused = tools["place_footprints"](str(pcb), [_spec(across)])
    assert refused["status"] == "error", refused
    placement_anchor.write_positions(pcb, {"R1": across})
    report = kicad_cli.run_drc(pcb)
    hits = [v for v in report["violations"] if v["type"] == "copper_edge_clearance" and "R1" in json.dumps(v["items"])]
    assert hits, report["violations"][:5]


@pytest.mark.parametrize("name", sorted(SHAPES))
def test_a_part_flush_with_a_straight_edge_is_taken(tmp_path, tools, name):
    pcb = _replace_outline(_golden(tmp_path, name), SHAPES[name]())
    bx0, by0, *_ = _offsets(pcb)
    result = tools["place_footprints"](str(pcb), [_spec((X0 - bx0, Y0 + 30))])
    assert result["status"] == "ok", result


def test_a_part_wholly_off_the_board_is_refused_on_a_plain_rectangle(tmp_path, tools):
    pcb = _golden(tmp_path)
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [_spec((X1 + 30, YM))])
    assert result["status"] == "error" and result["code"] == "outside_outline", result
    assert pcb.read_bytes() == before


def test_one_part_outside_refuses_the_whole_call(tmp_path, tools):
    pcb = _golden(tmp_path)
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [_spec((XM, YM)), _spec((X0 - 10, YM), "C1")])
    assert result["status"] == "error" and [e["reference"] for e in result["errors"]] == ["C1"], result
    assert pcb.read_bytes() == before


def test_an_added_footprint_is_checked(tmp_path, tools):
    pcb = _replace_outline(_golden(tmp_path), _l_shape())
    before = pcb.read_bytes()
    add = {"library_id": "Resistor_SMD:R_0402_1005Metric", "reference": "R99"}
    result = tools["place_footprints"](str(pcb), [{**add, "x": 40.0, "y": 5.0}])  # in the missing quadrant
    assert result["status"] == "error" and result["code"] == "in_cutout", result
    assert pcb.read_bytes() == before
    result = tools["place_footprints"](str(pcb), [{**add, "x": 10.0, "y": 5.0}])
    assert result["status"] == "ok", result


def test_a_round_board_refuses_the_corner_of_its_box(tmp_path, tools):
    pcb = _replace_outline(_golden(tmp_path), [_circle_node(XM, YM, 19.0)])
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [{"reference": "R1", "x": 3.0, "y": 3.0}])
    assert result["status"] == "error" and result["code"] == "in_cutout", result
    assert pcb.read_bytes() == before


def test_an_arc_of_more_than_180_degrees_is_measured_the_long_way(tmp_path, tools):
    """A round bulge of radius 10 on the right side of a 30 x 16 mm rectangle: the arc runs the long way round."""
    cx, cy = X0 + 36, Y0 + 20
    nodes = [_line((X0, cy - 8), (X0 + 30, cy - 8)), _arc((X0 + 30, cy - 8), (cx + 10, cy), (X0 + 30, cy + 8)),
             _line((X0 + 30, cy + 8), (X0, cy + 8)), _line((X0, cy + 8), (X0, cy - 8))]
    pcb = _replace_outline(_golden(tmp_path), nodes)
    area = edge_loops.proven_area(write_layer.load(pcb))
    assert area.covers((cx + 8, cy - 1, cx + 9.9, cy + 1))  # in the bulge
    assert area.covers((cx - 1, cy - 9.8, cx + 1, cy - 9))  # above the straight sides, inside the circle
    assert not area.covers((cx + 9, cy - 1, cx + 10.1, cy + 1))
    assert not area.covers((X0 + 1, cy - 9, X0 + 2, cy - 7))


# ---- a part that already hangs over ---------------------------------------------------------------------


def test_a_connector_that_hangs_over_may_move_along_the_edge_but_not_off_the_board(tmp_path, tools):
    pcb = _golden(tmp_path)
    placement_anchor.write_positions(pcb, {"R1": (X0, Y0 + 10)})  # across the left edge
    result = tools["place_footprints"](str(pcb), [_spec((X0, Y0 + 20))])
    assert result["status"] == "ok" and result["over_edge"] == ["R1"], result
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [_spec((X0 - 20, Y0 + 20))])
    assert result["status"] == "error" and result["code"] == "outside_outline", result
    assert pcb.read_bytes() == before


@pytest.mark.parametrize("name", ["touching from outside", "one pad wholly off"])
def test_a_hanging_part_may_not_push_a_pad_that_was_on_the_board_off_it(tmp_path, tools, name):
    pcb = _golden(tmp_path)
    bx0, _by0, bx1, _by1 = _offsets(pcb)
    placement_anchor.write_positions(pcb, {"R1": (X0, Y0 + 10)})
    before = pcb.read_bytes()
    x = X0 - bx1 if name == "touching from outside" else X0 - bx1 + 0.1
    result = tools["place_footprints"](str(pcb), [_spec((x, Y0 + 20))])
    assert result["status"] == "error" and result["code"] == "outside_outline", result
    assert pcb.read_bytes() == before


def test_a_part_parked_off_the_board_gets_no_pass(tmp_path, tools):
    pcb = _golden(tmp_path)
    placement_anchor.write_positions(pcb, {"R1": (X0 - 30, Y0 + 10)})
    result = tools["place_footprints"](str(pcb), [_spec((X0, Y0 + 20))])
    assert result["status"] == "error", result


def test_a_hanging_part_may_not_move_into_a_slot(tmp_path, tools):
    pcb = _replace_outline(_golden(tmp_path), _rect_loop(X0, Y0, W, H) + _rect_loop(X0 + 20, Y0 + 18, 10, 4))
    placement_anchor.write_positions(pcb, {"R1": (X0, Y0 + 10)})
    result = tools["place_footprints"](str(pcb), [_spec((X0 + 25, Y0 + 20))])
    assert result["status"] == "error" and result["code"] == "in_cutout", result


# ---- hostile outlines: each is refused by name --------------------------------------------------------


def _hostile() -> dict:
    rect = _rect_loop(X0, Y0, W, H)
    nearly = _loop((X0, Y0), (X1, Y0), (X1, Y1), (X0, Y1))[:-1] + [_line((X0, Y1), (X0, Y0 + 0.005))]
    return {
        "nearly_closed": nearly,
        "open": rect[:-1],
        "pinched_loop": _loop((X0, Y0), (XM, YM), (X1, Y0), (X1, Y1), (XM, YM), (X0, Y1)),
        "bow_tie": _loop((X0, Y0), (X1, Y1), (X1, Y0), (X0, Y1)),
        "two_boards": _rect_loop(X0, Y0, 20, H) + _rect_loop(X0 + 25, Y0, 20, H),
        "slot_shares_the_edge": rect + _rect_loop(X0, Y0 + 5, 4, 4),
        "round_slot_touches_the_edge": rect + [_circle_node(X0 + 3, YM, 3.0)],
        # tangent to the slanted side between two sample points, where the sampled circle does not reach the line
        "round_slot_touches_a_slanted_side": _slanted() + [_circle_node(X1 - 10 - 6 / 5 ** 0.5, Y0 + 20 + 3 / 5 ** 0.5, 3.0)],
        "arc_touches_the_other_side": [_line((X0, Y0), (XM - 6, Y0)), _arc((XM - 6, Y0), (XM, Y1), (XM + 6, Y0)),
                                       _line((XM + 6, Y0), (X1, Y0)), _line((X1, Y0), (X1, Y1)),
                                       _line((X1, Y1), (X0, Y1)), _line((X0, Y1), (X0, Y0))],
        "island_in_a_slot": rect + _rect_loop(X0 + 5, Y0 + 5, 20, 20) + _rect_loop(X0 + 10, Y0 + 10, 5, 5),
        "slot_across_the_edge": rect + _rect_loop(X1 - 3, YM, 8, 4),
        "duplicate_outline": rect + _rect_loop(X0, Y0, W, H),
        "stray_line": rect + [_line((X0 + 3, Y0 + 30), (X0 + 8, Y0 + 31))],
        "huge_radius": [_arc((X0, Y0), (XM, Y0 - 0.01), (X1, Y0)), _line((X1, Y0), (X1, Y1)), _line((X1, Y1), (X0, Y1)),
                        _line((X0, Y1), (X0, Y0))],
    }


@pytest.mark.parametrize("name", sorted(_hostile()))
def test_an_outline_that_is_not_proven_is_refused_by_name_and_nothing_is_written(tmp_path, tools, name):
    pcb = _replace_outline(_golden(tmp_path, name), _hostile()[name])
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [{"reference": "R1", "x": 40.0, "y": 30.0}])
    assert result["status"] == "error" and result.get("reason"), result
    assert result.get("code") == "outline_unproven", result
    assert pcb.read_bytes() == before


def test_a_polygon_with_an_arc_is_never_read_as_its_chords():
    from kicad_tools.sexp import SExp

    arc = SExp.list("arc", SExp.list("start", 0, 0), SExp.list("mid", 5, 3), SExp.list("end", 10, 0))
    poly = SExp.list("gr_poly", SExp.list("pts", arc, SExp.list("xy", 10, 10), SExp.list("xy", 0, 10), SExp.list("xy", 0, 5)),
                     SExp.list("layer", "Edge.Cuts"))
    edges = edge_loops.read_edges(SExp.list("kicad_pcb", poly))
    assert not edges.loops and "(arc ...)" in edges.problems[0]


# ---- the autoplacement tools name the way ---------------------------------------------------------------


def test_autoplacement_names_place_footprints_on_a_board_it_refuses(tmp_path, tools):
    pcb = _replace_outline(_golden(tmp_path), _l_shape())
    result = tools["propose_autoplacement"](str(pcb), ["R1"])
    assert result["code"] == "outline_not_rectangular", result
    assert "place_footprints places parts on this outline" in result["reason"], result


def test_autoplacement_does_not_promise_it_for_an_unproven_outline(tmp_path, tools):
    pcb = _replace_outline(_golden(tmp_path), _l_shape()[:-1])
    result = tools["propose_autoplacement"](str(pcb), ["R1"])
    assert "place_footprints refuses this outline too" in result["reason"], result


# ---- the board of issue 814 ------------------------------------------------------------------------------


def test_three_new_parts_go_into_free_room_on_the_pic_programmer_demo(tmp_path, tools, kicad_demos_dir):
    """Its outline is a rectangle with a step, which was refused as outline_not_rectangular."""
    copy_fixture(kicad_demos_dir / "pic_programmer", tmp_path / "demo")
    pcb = tmp_path / "demo" / "pic_programmer.kicad_pcb"
    refs = ["R901", "R902", "R903"]
    specs = [{"reference": ref, "library_id": "Resistor_SMD:R_0805_2012Metric", "x": x, "y": 4.0}
             for ref, x in zip(refs, (12.0, 18.0, 24.0), strict=True)]
    result = tools["place_footprints"](str(pcb), specs)
    assert result["status"] == "incomplete" and result["collisions"] == [], result
    report = kicad_cli.run_drc(pcb)
    named = [v for v in report["violations"] if v["type"] in ("copper_edge_clearance", "courtyards_overlap")
             and any(ref in json.dumps(v["items"]) for ref in refs)]
    assert not named, named
    assert all(not _pcbnew_outside(pcb, ref, tmp_path) for ref in refs)


# ---- review round 1 ---------------------------------------------------------------------------------------


def _round_shapes() -> dict:
    r = H / 2
    stadium = [_line((X0 + r, Y0), (X1 - r, Y0)), _line((X1 - r, Y1), (X0 + r, Y1)),
               _arc((X1 - r, Y0), (X1, YM), (X1 - r, Y1)), _arc((X0 + r, Y1), (X0, YM), (X0 + r, Y0))]
    d = 19.0 / 2 ** 0.5
    return {"circle, leftmost": ([_circle_node(XM, YM, 19.0)], (XM - 19.0, YM)),
            "circle, at 45 degrees": ([_circle_node(XM, YM, 19.0)], (XM - d, YM - d)),
            "stadium end": (stadium, (X0, YM))}


@pytest.mark.parametrize("name", sorted(_round_shapes()))
def test_a_part_hanging_over_a_curved_edge_may_be_written_again(tmp_path, tools, name):
    nodes, at = _round_shapes()[name]
    pcb = _replace_outline(_golden(tmp_path), nodes)
    placement_anchor.write_positions(pcb, {"R1": at})
    ox, oy = placement_anchor.raw_geometry.read_board_outline(write_layer.load(pcb)).bbox_mm[:2]  # board-local (0, 0)
    result = tools["place_footprints"](str(pcb), [{"reference": "R1", "x": at[0] - ox, "y": at[1] - oy}])
    assert result["status"] == "ok" and result["over_edge"] == ["R1"], result


def test_a_hanging_part_may_not_move_into_a_rounded_corner(tmp_path, tools):
    """As before issue 862: what a rounded corner cuts away takes no part, hanging elsewhere or not."""
    pcb = _rounded(tmp_path, 10.0)
    placement_anchor.write_positions(pcb, {"R1": (X0, YM)})
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [_spec((X0 + 3.0, Y0 + 2.0))])
    assert result["status"] == "error" and result["code"] == "in_cutout", result
    assert pcb.read_bytes() == before


def test_a_hanging_part_may_leave_a_rounded_corner_for_a_straight_edge(tmp_path, tools):
    pcb = _rounded(tmp_path, 10.0)
    placement_anchor.write_positions(pcb, {"R1": (X0, Y0 + 7)})  # over the left edge, partly on the board, into the corner cut
    result = tools["place_footprints"](str(pcb), [_spec((X0, YM))])
    assert result["status"] == "ok" and result["over_edge"] == ["R1"], result


def test_a_part_only_within_the_band_of_a_curve_does_not_count_as_hanging(tmp_path):
    pcb = _replace_outline(_golden(tmp_path), _arc_side())
    area = edge_loops.proven_area(write_layer.load(pcb))
    box = (XM - 1e-4, Y0 + 2 + 5e-4, XM + 1e-4, Y0 + 3)  # 0.5 um inside the true curve
    assert not area.covers(box) and not area.hangs_over(box)
    assert area.hangs_over((XM - 1e-4, Y0 + 1.9, XM + 1e-4, Y0 + 3))


def test_a_part_between_a_chord_and_a_round_edge_does_not_count_as_hanging(tmp_path):
    """The outer side of the band: a circle's sampled chords lie inside the true curve."""
    pcb = _replace_outline(_golden(tmp_path), [_circle_node(XM, YM, 19.0)])
    area = edge_loops.proven_area(write_layer.load(pcb))
    half = math.pi / max(8, edge_loops._steps(19.0, 2 * math.pi))  # half the angle of one chord
    r = (19.0 * math.cos(half) + 19.0) / 2  # past the first chord, short of the circle
    x, y = XM + r * math.cos(half), YM + r * math.sin(half)
    assert not area.covers((x - 1, y - 1, x, y))
    assert not area.hangs_over((x - 1, y - 1, x, y))


def test_a_box_between_a_chord_and_its_arc_is_outside(tmp_path):
    """The dip in the top side: its sampled chords lie up to 5 um on the far side of the true curve."""
    pcb = _replace_outline(_golden(tmp_path), _arc_side())
    area = edge_loops.proven_area(write_layer.load(pcb))
    points = edge_loops.arc_points((XM - 3, Y0), (XM, Y0 + 2), (XM + 3, Y0))
    k = len(points) // 2
    (ax, ay), (bx, by) = points[k], points[k + 1]
    mx, my = (ax + bx) / 2, (ay + by) / 2
    radius = (3 ** 2 + 2 ** 2) / 4
    true_y = Y0 + 2 - radius + (radius ** 2 - (mx - XM) ** 2) ** 0.5
    assert true_y - my > 1e-3, (true_y, my)
    top = (my + true_y) / 2  # past the chord, short of the arc
    assert not area.covers((mx - 1e-4, top, mx + 1e-4, top + 1))
    assert area.covers((mx - 1e-4, true_y + 0.01, mx + 1e-4, true_y + 1))


def test_an_added_footprint_with_its_own_edge_cuts_writes_nothing(tmp_path, tools):
    part = write_layer.parse_string(
        '(footprint "NOTCH" (version 20241229) (generator "pcbnew") (layer "F.Cu") '
        '(fp_rect (start -1 -1) (end 1 1) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd")) '
        '(fp_line (start -1 0) (end 1 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts")))')
    library = tmp_path / "NOTCH.kicad_mod"
    write_layer.save(part, library)
    pcb = _golden(tmp_path)
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [{"reference": "J9", "library_id": str(library), "x": 20.0, "y": 20.0}])
    assert result["status"] == "error" and result["code"] == "outline_unproven", result
    assert pcb.read_bytes() == before


@pytest.mark.parametrize("extra", [
    '(gr_curve (pts (xy 130 90) (xy 135 85) (xy 140 95) (xy 145 90)) (stroke (width 0.1) (type default)) (layer "Edge.Cuts"))',
    '(gr_text "x" (at 130 90 0) (layer "Edge.Cuts") (effects (font (size 1 1) (thickness 0.15))))',
    '(gr_poly (pts (arc (start 130 90) (mid 135 87) (end 140 90)) (xy 140 100) (xy 130 100)) (stroke (width 0.1) (type default)) '
    '(fill no) (layer "Edge.Cuts"))'], ids=["curve", "text", "polygon with an arc"])
def test_an_outline_without_an_exact_frame_is_refused_without_a_code_as_the_text_says(tmp_path, tools, extra):
    pcb = _golden(tmp_path)
    root = write_layer.load(pcb)
    root.append(write_layer.parse_string(extra))
    write_layer.save(root, pcb)
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [_spec((XM, YM))])
    assert result["status"] == "error" and "code" not in result and result["reason"], result
    assert pcb.read_bytes() == before
    assert "is refused with a reason and no code" in placement_toolset._EDGE_RULE


# ---- the manager's two points: turned courtyards by their shape, graphic footprints by what they draw ----------

_RING = """
import json, sys
import pcbnew
board = pcbnew.LoadBoard(sys.argv[1])
outline = pcbnew.SHAPE_POLY_SET()
assert board.GetBoardPolygonOutlines(outline, False)
out = {}
for ref in sys.argv[2:]:
    part = board.FindFootprintByReference(ref)
    part.BuildCourtyardCaches()
    yard = pcbnew.SHAPE_POLY_SET(part.GetCourtyard(pcbnew.F_CrtYd))
    assert yard.Area() > 0, ref
    yard.BooleanSubtract(outline)
    out[ref] = yard.Area() > 0
print(json.dumps(out))
"""


def _kicad_outside(pcb: Path, refs: list[str], tmp_path: Path) -> dict:
    script = tmp_path / "oracle" / "ring.py"
    script.parent.mkdir(exist_ok=True)
    script.write_text(_RING, encoding="utf-8")
    done = subprocess.run([str(kicad_python()), "-I", str(script), str(pcb), *refs], capture_output=True, text=True,
                          timeout=300, env=_quiet_env(script.parent))
    return json.loads(done.stdout.strip().splitlines()[-1])


def _courtyard_reach(pcb: Path, ref: str, x: float, y: float, angle: float) -> float:
    """The farthest point of ``ref``'s courtyard from the board centre with the footprint at ``(x, y, angle)``."""
    part = placement_anchor.read_parts(write_layer.load(pcb), {ref})[0]
    local = placement_anchor._courtyard_points(part.node, (0.0, 0.0), 0.0)
    if any(n.name == "fp_circle" for n in part.node.children if not n.is_atom and n.find("layer") is not None
           and n.find("layer").values[:1] == ["F.CrtYd"]):
        return math.dist((x, y), (XM, YM)) + (max(p[0] for p in local) - min(p[0] for p in local)) / 2
    return max(math.dist(placement_anchor.raw_geometry.place((x, y), angle, p), (XM, YM)) for p in local)


def test_a_ring_of_turned_parts_at_a_round_edge_is_judged_by_their_courtyards(tmp_path, tools):
    radius = 19.0
    pcb = _replace_outline(_golden(tmp_path), [_circle_node(XM, YM, radius)])
    refs = [f"R9{k:02d}" for k in range(12)]
    ids = ["Resistor_SMD:R_1206_3216Metric"] * 10 + ["TestPoint:TestPoint_Pad_D2.0mm"] * 2  # two round courtyards
    turns = [k * 30.0 + 7.0 for k in range(12)]
    park = [{"reference": r, "library_id": i, "x": 19.0, "y": 19.0, "rotation": (t + 90.0) % 360}
            for r, i, t in zip(refs, ids, turns, strict=True)]
    assert tools["place_footprints"](str(pcb), park)["status"] == "incomplete"

    def pose(ref: str, turn: float, spare: float) -> dict:
        """Radially turned at ``turn`` degrees, the courtyard's farthest point ``spare`` mm inside the edge."""
        angle, low, high = (turn + 90.0) % 360, 0.0, radius
        for _ in range(50):
            mid = (low + high) / 2
            at = (XM + mid * math.cos(math.radians(turn)), YM - mid * math.sin(math.radians(turn)))
            low, high = (mid, high) if _courtyard_reach(pcb, ref, *at, angle) < radius - spare else (low, mid)
        at = (XM + low * math.cos(math.radians(turn)), YM - low * math.sin(math.radians(turn)))
        return {"reference": ref, "x": round(at[0] - (XM - radius), 6), "y": round(at[1] - (YM - radius), 6), "rotation": angle}

    fits = [pose(r, t, 0.05) for r, t in zip(refs, turns, strict=True)]
    result = tools["place_footprints"](str(pcb), fits)
    assert result["status"] == "incomplete" and "over_edge" not in result, result
    assert not any(_kicad_outside(pcb, refs, tmp_path).values())
    sticks = [pose(r, t, -0.05) for r, t in zip(refs, turns, strict=True)]
    before = pcb.read_bytes()
    for spec in sticks:
        refused = tools["place_footprints"](str(pcb), [spec])
        assert refused["status"] == "error", (spec, refused)
    assert pcb.read_bytes() == before
    placement_anchor.write_poses(pcb, {s["reference"]: (s["x"] + XM - radius, s["y"] + YM - radius, s["rotation"]) for s in sticks})
    assert all(_kicad_outside(pcb, refs, tmp_path).values())


def test_a_turned_part_fits_beside_a_slanted_side(tmp_path, tools):
    pcb = _replace_outline(_golden(tmp_path), _slanted())
    turn = math.degrees(math.atan2(H, 20.0))  # the side's own direction on screen
    part = placement_anchor.read_parts(write_layer.load(pcb), {"R1"})[0]
    local = placement_anchor._courtyard_points(part.node, (0.0, 0.0), 0.0)
    angle = -turn % 360
    normal = (H / math.hypot(H, 20.0), -20.0 / math.hypot(H, 20.0))  # outward
    reach = max(sum(a * b for a, b in zip(placement_anchor.raw_geometry.place((0, 0), angle, p), normal, strict=True)) for p in local)
    on_side = (X1 - 10.0, YM)
    for spare, status in ((0.05, "ok"), (-0.05, "error")):
        at = (on_side[0] - (reach + spare) * normal[0], on_side[1] - (reach + spare) * normal[1])
        result = tools["place_footprints"](str(pcb), [{**_spec(at), "rotation": angle}])
        assert result["status"] == status, (spare, result)


def _library(tmp_path: Path, name: str, body: str) -> str:
    library = tmp_path / f"{name}.kicad_mod"
    write_layer.save(write_layer.parse_string(
        f'(footprint "{name}" (version 20241229) (generator "pcbnew") (layer "F.Cu") {body})'), library)
    return str(library)


_LOGO = ('(fp_line (start -3 0) (end 3 0) (stroke (width 0.2) (type solid)) (layer "F.SilkS")) '
         '(fp_circle (center 0 0) (end 2 0) (stroke (width 0.2) (type solid)) (fill no) (layer "F.Cu"))')
_WORDS = '(fp_text user "HELLO" (at 0 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))'


@pytest.mark.parametrize("body, inside, across, taken", [(_LOGO, (10.0, 10.0), (1.0, 10.0), "incomplete"),
                                                         (_WORDS, (15.0, 10.0), (1.0, 10.0), "ok")],
                         ids=["shapes", "text only"])
def test_a_footprint_without_courtyard_and_pads_moves_and_is_measured_by_what_it_draws(tmp_path, tools, body, inside, across, taken):
    pcb = _golden(tmp_path)
    spec = {"reference": "G1", "library_id": _library(tmp_path, "LOGO", body)}
    result = tools["place_footprints"](str(pcb), [{**spec, "x": inside[0], "y": inside[1]}])
    # the shapes hold a copper circle, which the copper check does not measure (issue 894)
    assert result["status"] == taken and "not_checked_against_outline" not in result, result
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [{"reference": "G1", "x": across[0], "y": across[1]}])
    assert result["status"] == "error" and result["code"] == "outside_outline", result
    assert pcb.read_bytes() == before


def test_a_footprint_with_nothing_to_measure_moves_and_is_named(tmp_path, tools):
    pcb = _golden(tmp_path)
    root = write_layer.load(pcb)
    root.append(write_layer.parse_string(
        '(footprint "EMPTY" (layer "F.Cu") (uuid "0c000000-0000-4000-8000-000000000001") (at 130 90) '
        '(property "Reference" "G1" (at 0 0) (layer "F.SilkS") (hide yes) (effects (font (size 1 1) (thickness 0.15)))))'))
    write_layer.save(root, pcb)
    result = tools["place_footprints"](str(pcb), [{"reference": "G1", "x": 10.0, "y": 10.0}])
    assert result["status"] == "ok" and result["not_checked_against_outline"] == ["G1"], result


def test_copper_zone_of_a_footprint_counts_to_what_it_draws(tmp_path, tools):
    pcb = _golden(tmp_path)
    root = write_layer.load(pcb)
    root.append(write_layer.parse_string(
        '(footprint "ZONED" (layer "F.Cu") (uuid "0c000000-0000-4000-8000-000000000002") (at 130 90) '
        '(property "Reference" "G1" (at 0 0) (layer "F.SilkS") (hide yes) (effects (font (size 1 1) (thickness 0.15)))) '
        '(zone (net "") (layer "F.Cu") (uuid "0c000000-0000-4000-8000-000000000003") (hatch edge 0.5) '
        '(polygon (pts (xy 100 90) (xy 110 90) (xy 110 95)))))'))
    write_layer.save(root, pcb)
    result = tools["place_footprints"](str(pcb), [{"reference": "G1", "x": 10.0, "y": 10.0}])
    assert result["status"] == "error" and result["code"] == "outside_outline", result  # its copper stays at x = 100


_BOXED = ('(fp_text_box "x" (start -1 -1) (end 1 1) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))) '
          '(border yes) (stroke (width 0.1) (type solid)))')


def _unmeasurable(tmp_path: Path, tools: dict, nodes: list | None, x: float, y: float) -> tuple[dict, bool]:
    """Adding a part that cannot be measured, at board-local ``(x, y)``: the answer and whether nothing was written."""
    pcb = _golden(tmp_path) if nodes is None else _replace_outline(_golden(tmp_path), nodes)
    before = pcb.read_bytes()
    spec = {"reference": "G1", "library_id": _library(tmp_path, "BOXED", _BOXED), "x": x, "y": y}
    return tools["place_footprints"](str(pcb), [spec]), pcb.read_bytes() == before


def _outlines() -> dict:
    return {"rectangle": None, "circle": [_circle_node(XM, YM, 19.0)], "slot": _rect_loop(X0, Y0, W, H) + _rect_loop(X0 + 20, Y0 + 18, 10, 4),
            "notch": _loop(*_notch_points()), "slanted": _slanted()}


@pytest.mark.parametrize("name", sorted(_outlines()))
def test_a_footprint_with_an_item_that_cannot_be_read_is_refused_on_any_outline(tmp_path, tools, name):
    result, same = _unmeasurable(tmp_path, tools, _outlines()[name], *((16.0, 24.0) if name == "circle" else (12.0, 30.0)))
    assert result["status"] == "error" and result["code"] == "footprint_unmeasurable" and same, result
    assert "fp_text_box" in result["errors"][0]["reason"], result


@pytest.mark.parametrize("body, kind", [
    ('(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")) (fp_arc (start 0 0) (mid 1 0) (end 2 0) (stroke (width 0.1) (type solid)) '
     '(layer "F.CrtYd"))', "fp_arc"),
    ('(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")) (fp_text_box "x" (start -1 -1) (end 1 1) (layer "F.Cu") '
     '(effects (font (size 1 1) (thickness 0.15))) (border yes) (stroke (width 0.1) (type solid)))', "fp_text_box")],
    ids=["courtyard arc", "copper text box beside a pad"])
def test_an_unread_item_beside_readable_ones_refuses_the_footprint(tmp_path, tools, body, kind):
    pcb = _golden(tmp_path)
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [{"reference": "G1", "library_id": _library(tmp_path, "P", body), "x": 20.0, "y": 20.0}])
    assert result["status"] == "error" and result["code"] == "footprint_unmeasurable", result
    assert kind in result["errors"][0]["reason"] and pcb.read_bytes() == before, result


def test_a_pad_that_cannot_be_read_refuses_the_footprint(tmp_path, tools, monkeypatch):
    pcb = _golden(tmp_path)
    before = pcb.read_bytes()

    def unread(*args):
        raise placement_anchor.RawGeometryError("synthetic")

    monkeypatch.setattr(outline_shape.raw_geometry, "pad_drawing", unread)
    result = tools["place_footprints"](str(pcb), [_spec((XM, YM))])
    assert result["status"] == "error" and result["code"] == "footprint_unmeasurable", result
    assert "pad" in result["errors"][0]["reason"] and pcb.read_bytes() == before, result


@pytest.mark.parametrize("beside", ['(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))', ""], ids=["beside a pad", "alone"])
def test_copper_named_by_a_layer_list_counts(tmp_path, tools, beside):
    body = (beside + ' (fp_rect (start -40 -1) (end 0 1) (stroke (width 0.1) (type solid)) (fill yes) (layers "F.Cu" "F.Mask"))')
    _refused_at(tmp_path, tools, body, 10.0, ok_x=45.0)


@pytest.mark.parametrize("text", ['(fp_text user "A" (at 0 0) (layer "F.CrtYd") (effects (font (size 1 1) (thickness 0.15))))',
                                  '(fp_text user "A" (at 0 0) (layer "B.CrtYd") (effects (font (size 1 1) (thickness 0.15))))'],
                         ids=["front", "back"])
def test_a_text_on_a_courtyard_layer_is_no_courtyard(tmp_path, tools, text):
    body = text + ' (fp_rect (start -2 -1) (end 2 1) (stroke (width 0.1) (type solid)) (fill no) (layer "F.SilkS"))'
    _refused_at(tmp_path, tools, body, W + 30.0)


# ---- review of the shape measurement ---------------------------------------------------------------------


def test_a_part_flush_against_the_edge_from_outside_is_not_hanging(tmp_path, tools):
    pcb = _golden(tmp_path)
    bx0, _by0, bx1, _by1 = _offsets(pcb)
    placement_anchor.write_positions(pcb, {"R1": (X0 - bx1, YM)})  # parked: its right side is the edge
    before = pcb.read_bytes()
    for at in ((X1 - bx0, YM), (X0 - bx1, YM + 5)):
        result = tools["place_footprints"](str(pcb), [_spec(at)])
        assert result["status"] == "error" and result["code"] == "outside_outline", result
        assert pcb.read_bytes() == before


def test_a_hanging_graphic_footprint_may_not_move_flush_outside(tmp_path, tools):
    pcb = _golden(tmp_path)
    spec = {"reference": "G1", "library_id": _library(tmp_path, "LOGO", _LOGO), "x": 10.0, "y": 20.0}
    assert tools["place_footprints"](str(pcb), [spec])["status"] == "incomplete"
    root = write_layer.load(pcb)  # across the left edge
    node = next(c for c in root.children if not c.is_atom and c.name == "footprint" and placement_anchor.raw_geometry.reference_of(c) == "G1")
    write_layer.set_number(node.find("at"), 0, X0)
    write_layer.set_number(node.find("at"), 1, YM)
    write_layer.save(root, pcb)
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [{"reference": "G1", "x": -3.1, "y": 20.0}])  # 3 mm line, 0.1 mm half width
    assert result["status"] == "error", result
    assert pcb.read_bytes() == before


def _refused_at(tmp_path, tools, body: str, x: float, ok_x: float = 20.0) -> None:
    """A part of ``body`` is taken in free room and refused at board-local ``x``."""
    pcb = _golden(tmp_path)
    spec = {"reference": "G1", "library_id": _library(tmp_path, "PART", body), "y": 20.0}
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [{**spec, "x": x}])
    assert result["status"] == "error" and result["code"] == "outside_outline", result
    assert pcb.read_bytes() == before
    result = tools["place_footprints"](str(pcb), [{**spec, "x": ok_x}])
    assert result["status"] in ("ok", "incomplete") and not result["errors"], result  # taken; copper text is incomplete


def test_copper_text_counts_beside_a_drawn_shape(tmp_path, tools):
    body = ('(fp_rect (start -2 -1) (end 2 1) (stroke (width 0.1) (type solid)) (fill no) (layer "F.SilkS")) '
            '(fp_text user "A" (at 10 0) (layer "F.Cu") (effects (font (size 1 1) (thickness 0.15))))')
    _refused_at(tmp_path, tools, body, W - 3.0)


def test_a_drill_wider_than_its_copper_counts(tmp_path, tools):
    body = '(pad "1" thru_hole circle (at 0 0) (size 0.5 0.5) (drill 4) (layers "*.Cu" "*.Mask"))'
    _refused_at(tmp_path, tools, body, 1.0)


def test_the_copper_of_every_padstack_layer_counts(tmp_path, tools):
    body = ('(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu" "*.Mask") (padstack (mode front_inner_back) '
            '(layer "Inner" (shape circle) (size 1 1)) (layer "B.Cu" (shape rect) (size 8 8))))')
    _refused_at(tmp_path, tools, body, 2.0)


def test_an_open_courtyard_counts_as_its_box(tmp_path, tools):
    body = ('(fp_line (start -1 -1) (end 6 -1) (stroke (width 0.05) (type solid)) (layer "F.CrtYd")) '
            '(fp_line (start 6 -1) (end 6 1) (stroke (width 0.05) (type solid)) (layer "F.CrtYd")) '
            '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))')
    _refused_at(tmp_path, tools, body, W - 3.0)


@pytest.mark.parametrize("body", [
    '(fp_circle (center 0 0) (end 7 0) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))',
    '(fp_arc (start -7 0) (mid 0 -7) (end 7 0) (stroke (width 0.05) (type solid)) (layer "F.CrtYd")) '
    '(fp_line (start 7 0) (end -7 0) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))'], ids=["circle", "arc"])
def test_a_round_courtyard_holds_every_point_of_its_true_curve(tmp_path, body):
    root = write_layer.load(_golden(tmp_path))
    root.append(write_layer.parse_string(
        '(footprint "ROUND" (layer "F.Cu") (uuid "0c000000-0000-4000-8000-000000000004") (at 140 100) '
        '(property "Reference" "G1" (at 0 0) (layer "F.SilkS") (hide yes) (effects (font (size 1 1) (thickness 0.15)))) '
        f'{body})'))
    shape, _pads = outline_shape.footprint(root, "G1")
    angles = [math.pi + math.pi * k / 4999 for k in range(5000)]  # the upper half, on the page
    assert all(shape.covers(shapely.Point(140 + 7 * math.cos(a), 100 + 7 * math.sin(a))) for a in angles[1:-1])


def test_a_text_whose_width_is_not_known_is_refused(tmp_path, tools):
    body = '(fp_text user "HELLO" (at 0 0) (layer "F.SilkS") (effects (font (face "Arial") (size 1 1))))'
    result = tools["place_footprints"](str(_golden(tmp_path)), [{"reference": "G1", "library_id": _library(tmp_path, "T", body), "x": 10.0, "y": 30.0}])
    assert result["status"] == "error" and result["code"] == "footprint_unmeasurable", result


@pytest.mark.parametrize("variable", ["%R", "${REFERENCE}"])
def test_a_text_that_shows_the_reference_is_sized_by_the_reference(tmp_path, tools, variable):
    pcb = _golden(tmp_path)
    root = write_layer.load(pcb)
    root.append(write_layer.parse_string(
        '(footprint "REF" (layer "F.Cu") (uuid "0c000000-0000-4000-8000-000000000005") (at 143 105) '
        '(property "Reference" "G1234567" (at 0 0) (layer "F.SilkS") (hide yes) (effects (font (size 1 1) (thickness 0.15)))) '
        f'(fp_text user "{variable}" (at 0 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15)))))'))
    write_layer.save(root, pcb)
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [{"reference": "G1234567", "x": 10.0, "y": 20.0}])  # fits two characters only
    assert result["status"] == "error" and result["code"] == "outside_outline", result
    assert pcb.read_bytes() == before
    assert tools["place_footprints"](str(pcb), [{"reference": "G1234567", "x": 20.0, "y": 20.0}])["status"] == "ok"


def test_a_table_on_copper_beside_a_pad_is_refused(tmp_path, tools):
    """A table carries its layer in its cells, not on itself: what states no layer is not proven to be no copper."""
    table = ('(table (column_count 1) (border (external yes) (header yes) (stroke (width 0.1) (type solid))) '
             '(separators (rows yes) (cols yes) (stroke (width 0.1) (type solid))) (column_widths 40) (row_heights 2) '
             '(cells (table_cell "x" (start -40 -1) (end 0 1) (margins 0.5 0.5 0.5 0.5) (span 1 1) (layer "F.Cu") '
             '(effects (font (size 1 1) (thickness 0.15))))))')
    pcb = _golden(tmp_path)
    root = write_layer.load(pcb)
    root.append(write_layer.parse_string(
        '(footprint "TABLE" (layer "F.Cu") (uuid "0c000000-0000-4000-8000-000000000007") (at 143 105) '
        '(property "Reference" "G1" (at 0 0) (layer "F.SilkS") (hide yes) (effects (font (size 1 1) (thickness 0.15)))) '
        f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (uuid "0c000000-0000-4000-8000-000000000008")) {table})'))
    write_layer.save(root, pcb)
    before = pcb.read_bytes()
    result = tools["place_footprints"](str(pcb), [{"reference": "G1", "x": 10.0, "y": 20.0}])
    assert result["status"] == "error" and result["code"] == "footprint_unmeasurable", result
    assert "table" in result["errors"][0]["reason"] and pcb.read_bytes() == before, result


@pytest.mark.parametrize("pad", ['(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))', ""], ids=["with a pad", "graphic only"])
def test_a_footprint_with_a_design_variant_moves(tmp_path, tools, pad):
    """KiCad writes a footprint's variants as its own children; they draw nothing."""
    pcb = _golden(tmp_path)
    root = write_layer.load(pcb)
    root.append(write_layer.parse_string(
        '(footprint "VARIED" (layer "F.Cu") (uuid "0c000000-0000-4000-8000-000000000009") (at 143 105) '
        '(property "Reference" "G1" (at 0 0) (layer "F.SilkS") (hide yes) (effects (font (size 1 1) (thickness 0.15)))) '
        '(fp_rect (start -1 -1) (end 1 1) (stroke (width 0.1) (type solid)) (fill no) (layer "F.SilkS")) '
        f'(variant (name "A") (dnp yes)) {pad})'))
    write_layer.save(root, pcb)
    result = tools["place_footprints"](str(pcb), [{"reference": "G1", "x": 20.0, "y": 20.0}])
    assert result["status"] == "ok", result
