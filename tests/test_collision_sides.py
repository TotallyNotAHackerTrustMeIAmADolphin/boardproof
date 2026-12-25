"""The collision report takes the board side into account as KiCad's courtyard rules do (issue 559, problem 3).

Measured with kicad-cli 10: courtyards_overlap compares front courtyards with front ones and back with back;
pth_inside_courtyard and npth_inside_courtyard look for a drilled pad in the other part's courtyard of either
side. An undrilled pad on the other layer is in no courtyard rule."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import placement_anchor, write_layer
from tests.test_placement_toolset import _build_and_get_fns
from tests.two_sided_board import board, courtyard, drc_pairs, fp, npth, pth, smd
from tests._table import pick

C = (-3.0, -3.0, 3.0, 3.0)
BACK = (courtyard("B", C), smd(0, 2, side="B"))
OFFSET = '(pad "1" thru_hole rect (at 0 0) (size 2 1.6) (drill 0.8 (offset 0.5 0)) (layers "*.Cu" "*.Mask"))'
SLOT = '(pad "" np_thru_hole circle (at 0 0) (size 1 1) (drill oval 3 1) (layers "*.Cu" "*.Mask"))'

# name: (footprint A, footprint B, the KiCad rule that reports the pair or None)
CASES = {
    "smd front, smd front": (fp("A", "F", 30, 30, courtyard("F", C), smd(0, 0)),
                             fp("B", "F", 31, 30, courtyard("F", C), smd(0, 2)), "courtyards_overlap"),
    "smd front, smd back": (fp("A", "F", 30, 30, courtyard("F", C), smd(0, 0)), fp("B", "B", 31, 30, *BACK), None),
    "smd back, smd back": (fp("A", "B", 30, 30, *BACK), fp("B", "B", 31, 30, *BACK), "courtyards_overlap"),
    "plated pad in the back courtyard": (fp("A", "F", 30, 30, courtyard("F", C), pth(0, 0)),
                                         fp("B", "B", 31, 30, *BACK), "pth_inside_courtyard"),
    "unplated hole in the back courtyard": (fp("A", "F", 30, 30, courtyard("F", C), npth(0, 0)),
                                            fp("B", "B", 31, 30, *BACK), "npth_inside_courtyard"),
    "plated pad beside the back courtyard": (fp("A", "F", 30, 30, courtyard("F", C), pth(-2, 0)),
                                             fp("B", "B", 33, 30, *BACK), None),
    "back part between two pin rows": (fp("A", "F", 30, 30, courtyard("F", (-6, -6, 6, 6)), pth(-5, 0), pth(5, 0)),
                                       fp("B", "B", 30, 30, *BACK), None),
    "both plated, opposite sides": (fp("A", "F", 30, 30, courtyard("F", C), pth(0, 0)),
                                    fp("B", "B", 31, 30, courtyard("B", C), pth(0, 2)), "pth_inside_courtyard"),
    "courtyards on both sides": (fp("A", "F", 30, 30, courtyard("F", C), courtyard("B", C), smd(0, 0)),
                                 fp("B", "B", 31, 30, *BACK), "courtyards_overlap"),
    "a smaller back courtyard": (fp("A", "F", 30, 30, courtyard("F", C), courtyard("B", (-1, -1, 1, 1)), smd(0, 0)),
                                 fp("B", "B", 34.5, 30, *BACK), None),
    "undrilled back pad of a front part": (fp("A", "F", 30, 30, courtyard("F", C), smd(0, 0, side="B")),
                                           fp("B", "B", 31, 30, *BACK), None),
    "back layer, front items": (fp("A", "B", 30, 30, courtyard("F", C), smd(0, 0)),
                                fp("B", "F", 31, 30, courtyard("F", C), smd(0, 2)), "courtyards_overlap"),
    "a drill with an offset": (fp("A", "F", 30, 30, courtyard("F", C), OFFSET), fp("B", "B", 31, 30, *BACK), "pth_inside_courtyard"),
    # a rectangle turned off the axes reaches 4.24 mm, not the box of two of its corners
    "a turned courtyard rectangle": (fp("A", "F", 30, 30, courtyard("F", C), smd(0, 0), angle=45),
                                     fp("B", "F", 30, 36, courtyard("F", C), smd(0, 2)), "courtyards_overlap"),
    "a turned back rectangle over a pin": (fp("A", "B", 30, 30, courtyard("B", C), smd(0, 0, side="B"), angle=45),
                                           fp("B", "F", 30, 33.5, courtyard("F", (-1, -1, 1, 1)), pth(0, 0)), "pth_inside_courtyard"),
    "a hole wider than its pad, same side": (fp("A", "F", 30, 30, courtyard("F", (-1, -1, 1, 1)), SLOT),
                                             fp("B", "F", 34.2, 30, courtyard("F", C), smd(0, 2)), "npth_inside_courtyard"),
}


def _tools() -> dict:
    return _build_and_get_fns(MCPServer("test"))


def _report(path: str, moved: set[str]) -> dict:
    root = write_layer.load(Path(path))
    return placement_anchor.collision_report(root, root, moved)


@pytest.mark.parametrize("name", pick(CASES, 15))
@pytest.mark.parametrize("moved", ["B"])
def test_the_report_agrees_with_kicads_courtyard_rules(tmp_path, name, moved):
    a, b, rule = CASES[name]
    path = board(tmp_path / "b.kicad_pcb", a, b)
    assert drc_pairs(path) == ({rule: {("A", "B")}} if rule else {})
    report = _report(path, {moved})
    assert [c["between"] for c in report["collisions"]] == ([["A", "B"]] if rule else []), report
    assert "collisions_not_measured" not in report


def test_place_footprints_moves_a_back_part_under_front_smd_parts_without_a_collision(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", fp("Q1", "F", 30, 30, courtyard("F", C), smd(0, 0)),
                 fp("J1", "F", 50, 30, courtyard("F", C), pth(0, 0)), fp("R1", "B", 70, 70, *BACK))
    origin = placement_anchor.outline_rect(write_layer.load(Path(path)))[0].origin

    def move(x: float) -> dict:
        return _tools()["place_footprints"](path, [{"reference": "R1", "x": x - origin[0], "y": 30 - origin[1], "layer": "B.Cu"}])

    under_smd = move(31)
    assert under_smd["status"] == "ok" and under_smd["collisions"] == [], under_smd
    under_pin = move(51)
    assert [c["between"] for c in under_pin["collisions"]] == [["J1", "R1"]], under_pin
    assert under_pin["collisions"][0]["existed_before"] is False


@pytest.mark.parametrize("layer", ["", "In1.Cu", "F.SilkS"])
@pytest.mark.parametrize("moved", ["A", "B"])
def test_a_part_whose_side_cannot_be_read_is_named_as_not_checked(tmp_path, layer, moved):
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, courtyard("F", C), smd(0, 0), layer=layer),
                 fp("B", "F", 31, 30, courtyard("F", C), smd(0, 2)))
    report = _report(path, {moved})
    assert report["collision_check"] == "measured" and report["collisions"] == []
    assert report["collisions_not_measured"] == ["A"], report


def test_an_unknown_side_still_blocks_a_planned_position(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, courtyard("F", C), smd(0, 0), layer="In1.Cu"), fp("B", "B", 31, 30, *BACK))
    parts = placement_anchor.read_parts(write_layer.load(Path(path)))
    assert placement_anchor.collisions({"B": parts[1].box}, parts) == [{"between": ["A", "B"]}]


@pytest.mark.parametrize("item", [
    "(fp_poly (pts (xy -1 -3) (arc (start -1 -3) (mid 5 0) (end -1 3))) (stroke (width 0.05) (type solid)) (fill no) (layer \"F.CrtYd\"))",
    "(fp_curve (pts (xy -1 -3) (xy 7 -3) (xy 7 3) (xy -1 3)) (stroke (width 0.05) (type solid)) (layer \"F.CrtYd\"))",
])
def test_an_arc_in_a_polygon_and_a_curve_count_in_the_courtyard(tmp_path, item):
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, item, smd(0, 0)))
    part = placement_anchor.read_parts(write_layer.load(Path(path)))[0]
    assert part.box[2] == pytest.approx(35.0, abs=1e-6) and part.box_source == "courtyard"


def test_a_courtyard_that_cannot_be_read_is_not_measured_never_free(tmp_path):
    item = '(fp_poly (pts (bogus 1 2)) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))'
    root = write_layer.load(Path(board(tmp_path / "b.kicad_pcb", fp("B", "F", 60, 60, courtyard("F", C), smd(0, 0)))))
    root.children.append(write_layer.parse_string(fp("A", "F", 30, 30, item, smd(0, 0))))
    report = placement_anchor.collision_report(root, root, {"B"})
    assert report["collision_check"] == "not_measured" and "collisions" not in report


@pytest.mark.parametrize("angle", [0.0, 90.0])
def test_a_reposed_part_carries_its_pins_along(tmp_path, angle):
    path = board(tmp_path / "b.kicad_pcb", fp("J", "F", 30, 30, courtyard("F", (-6, -6, 6, 6)), pth(-5, 0), pth(5, 0)),
                 fp("X", "B", 60, 60, *BACK), fp("Y", "B", 60, 65, courtyard("B", (-1, -1, 1, 1)), smd(0, 0, side="B")))
    parts = {p.reference: p for p in placement_anchor.read_parts(write_layer.load(Path(path)))}
    moved = placement_anchor.posed(parts["J"], (60.0, 60.0), angle)
    found = placement_anchor.collisions({"J": moved.box}, [moved, parts["X"], parts["Y"]])
    # upright, a pin stands at (60, 65) in Y's courtyard; flat, both pins miss both back parts
    assert found == ([{"between": ["J", "Y"]}] if angle else [])


def test_a_box_that_is_no_translation_counts_whole_on_every_side(tmp_path):
    """A turned box given without its re-posed part: nothing says where the pins went, so the whole box counts."""
    path = board(tmp_path / "b.kicad_pcb", fp("J", "F", 30, 30, courtyard("F", (-8, -6, 8, 6)), pth(-5, 0), pth(5, 0)), fp("X", "B", 30, 30, *BACK))
    parts = placement_anchor.read_parts(write_layer.load(Path(path)))
    assert placement_anchor.collisions({"J": parts[0].box}, parts) == []
    assert placement_anchor.collisions({"J": (22.0, 24.0, 36.0, 38.0)}, parts) == [{"between": ["J", "X"]}]


def test_a_hole_wider_than_its_pad_counts_by_the_hole(tmp_path):
    slot = '(pad "" np_thru_hole circle (at -1 0) (size 0.5 0.5) (drill oval 3 1) (layers "*.Cu" "*.Mask"))'
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, courtyard("F", (-4, -4, 4, 4)), slot), fp("B", "B", 33.2, 30, *BACK))
    assert [c["between"] for c in _report(path, {"B"})["collisions"]] == [["A", "B"]]


def test_every_footprint_that_shares_a_reference_is_measured(tmp_path):
    """place_footprints moves the first R1; only the last one's box was compared, so its collision was missed."""
    yard = courtyard("F", C)
    path = board(tmp_path / "b.kicad_pcb", fp("R1", "F", 70, 70, yard, smd(0, 0)), fp("Q1", "F", 30, 30, yard, smd(0, 0)),
                 fp("R1", "F", 70, 80, yard, smd(0, 0)))
    origin = placement_anchor.outline_rect(write_layer.load(Path(path)))[0].origin

    def move(x: float, y: float) -> list[dict]:
        result = _tools()["place_footprints"](path, [{"reference": "R1", "x": x - origin[0], "y": y - origin[1]}])
        assert result["status"] == "ok" and result["collision_check"] == "measured", result
        return _entries(result["collisions"])

    assert move(31, 30) == [("Q1", "R1", [1], False)]
    assert move(71, 80) == [("R1", "R1", [1, 2], False)]


def test_a_shared_reference_does_not_hide_a_new_collision_nor_list_the_part_that_stayed(tmp_path):
    """The second R1 overlaps Q1 from the start; the first one, which the tool moves, is free."""
    yard = courtyard("F", C)
    path = board(tmp_path / "b.kicad_pcb", fp("R1", "F", 70, 70, yard, smd(0, 0)), fp("Q1", "F", 30, 30, yard, smd(0, 0)),
                 fp("R1", "F", 34, 30, yard, smd(0, 0)))
    origin = placement_anchor.outline_rect(write_layer.load(Path(path)))[0].origin

    def move(x: float, y: float) -> list[dict]:
        return _entries(_tools()["place_footprints"](path, [{"reference": "R1", "x": x - origin[0], "y": y - origin[1]}])["collisions"])

    assert move(80, 80) == []
    assert move(26, 30) == [("Q1", "R1", [1], False)]
    assert move(26.5, 30) == [("Q1", "R1", [1], True)]


def test_moving_from_one_namesake_onto_the_other_is_a_new_collision(tmp_path):
    yard = courtyard("F", C)

    def root(x: float):
        path = board(tmp_path / f"b{x}.kicad_pcb", fp("R1", "F", 30, 30, yard, smd(0, 0)), fp("R1", "F", 60, 30, yard, smd(0, 0)),
                     fp("Q1", "F", x, 30, yard, smd(0, 0)))
        return write_layer.load(Path(path))

    for to, copy, existed in ((61, 2, False), (31, 1, True)):
        report = placement_anchor.collision_report(root(32), root(to), {"Q1"})
        assert _entries(report["collisions"]) == [("Q1", "R1", [copy], existed)]


def _entries(collisions: list[dict]) -> list[tuple]:
    """(references, {the number of each footprint whose reference is shared}, existed_before) of every overlap (issue 568)."""
    return [(*c["between"], [w["copy"] for w in c.get("which", [])], c["existed_before"]) for c in collisions]


def _moves(tmp_path, before: list[str], after: list[str], moved: str) -> dict:
    roots = [write_layer.load(Path(board(tmp_path / f"{i}.kicad_pcb", *fps))) for i, fps in enumerate((before, after))]
    return placement_anchor.collision_report(*roots, {moved})


def _chip(ref: str, x: float, y: float = 30, angle: float = 0) -> str:
    return fp(ref, "F", x, y, courtyard("F", C), smd(0, 0), angle=angle)


def test_a_new_overlap_beside_an_old_one_with_a_namesake_is_new(tmp_path):
    r1 = [_chip("R1", 30), _chip("R1", 35)]
    report = _moves(tmp_path, [*r1, _chip("Q1", 37)], [*r1, _chip("Q1", 33)], "Q1")
    assert _entries(report["collisions"]) == [("Q1", "R1", [1], False), ("Q1", "R1", [2], True)]


def test_a_turn_in_place_tells_the_moved_namesake(tmp_path):
    rest = [_chip("R1", 34), _chip("Q1", 30)]
    assert _moves(tmp_path, [_chip("R1", 70, 70), *rest], [_chip("R1", 70, 70, angle=90), *rest], "R1")["collisions"] == []


def test_a_shared_reference_that_did_not_change_counts_every_namesake(tmp_path):
    same = [_chip("R1", 70, 70), _chip("R1", 34), _chip("Q1", 30)]
    assert _entries(_moves(tmp_path, same, same, "R1")["collisions"]) == [("Q1", "R1", [2], True)]


def test_each_of_three_namesakes_is_measured(tmp_path):
    r1 = [_chip("R1", 30), _chip("R1", 50), _chip("R1", 80)]
    report = _moves(tmp_path, [*r1, _chip("Q1", 65)], [*r1, _chip("Q1", 51)], "Q1")
    assert _entries(report["collisions"]) == [("Q1", "R1", [2], False)]


@pytest.mark.parametrize("items, layer", [((), None), ((courtyard("F", C), smd(0, 0)), "In1.Cu")])
@pytest.mark.parametrize("namesakes", [1, 2])
def test_a_moved_namesake_that_cannot_be_measured_is_named_and_the_others_did_not_move(tmp_path, items, layer, namesakes):
    rest = [_chip("R1", 34), _chip("R1", 90, 90)][:namesakes] + [_chip("Q1", 30)]
    report = _moves(tmp_path, [fp("R1", "F", 70, 70, *items, layer=layer), *rest], [fp("R1", "F", 80, 80, *items, layer=layer), *rest], "R1")
    assert report["collisions"] == [] and report["collisions_not_measured"] == ["R1"]


@pytest.mark.parametrize("angle, box", [(0, (33.5, 29.5, 34.5, 30.5)), (90, (29.5, 25.5, 30.5, 26.5))])
def test_offset_copper_of_an_smd_pad_counts_where_it_is(tmp_path, angle, box):
    pad = f'(pad "1" smd rect (at 0 0 {angle}) (size 1 1) (drill (offset 4 0)) (layers "F.Cu" "F.Mask"))'
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, pad, angle=angle), fp("B", "F", *((34, 30) if not angle else (30, 26)), smd(0, 0)))
    part = placement_anchor.read_parts(write_layer.load(Path(path)))[0]
    assert part.box == pytest.approx(box)
    assert [c["between"] for c in _report(path, {"A"})["collisions"]] == [["A", "B"]]


@pytest.mark.parametrize("pad, box", [
    ('(pad "1" smd rect (at 0 0) (size 1 1) (drill (offset 0 4)) (layers "F.Cu" "F.Mask"))', (29.5, 33.5, 30.5, 34.5)),
    ('(pad "1" smd custom (at 0 0) (size 0.5 0.5) (drill (offset 4 0)) (layers "F.Cu" "F.Mask") (options (clearance outline) (anchor rect)) '
     '(primitives (gr_poly (pts (xy 0 0) (xy 3 0) (xy 3 1) (xy 0 1)) (width 0) (fill yes))))', (33.75, 29.75, 37.0, 31.0)),
])
def test_an_offset_shifts_both_axes_and_the_primitives_of_a_custom_pad(tmp_path, pad, box):
    part = placement_anchor.read_parts(write_layer.load(Path(board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, pad)))))[0]
    assert part.box == pytest.approx(box)


@pytest.mark.parametrize("items, layer", [((), None), ((courtyard("F", C), smd(0, 0)), "In1.Cu")])
def test_a_moved_footprint_without_reference_that_cannot_be_measured_leaves_its_namesakes_out(tmp_path, items, layer):
    rest = [_chip("", 34), _chip("Q1", 30)]
    report = _moves(tmp_path, [fp("", "F", 70, 70, *items, layer=layer), *rest], [fp("", "F", 80, 80, *items, layer=layer), *rest], "")
    assert report["collisions"] == [] and len(report["collisions_not_measured"]) == 1


def test_an_added_namesake_is_the_one_that_moved(tmp_path):
    old = [_chip("R1", 34), _chip("Q1", 30)]
    assert _moves(tmp_path, old, [*old, _chip("R1", 70, 70)], "R1")["collisions"] == []
    assert _entries(_moves(tmp_path, old, [*old, _chip("R1", 26)], "R1")["collisions"]) == [("Q1", "R1", [2], False)]


@pytest.mark.parametrize("ref", ["R1", ""])
@pytest.mark.parametrize("items, layer", [((), None), ((courtyard("F", C), smd(0, 0)), "In1.Cu")])
def test_an_added_namesake_that_cannot_be_measured_leaves_the_others_out(tmp_path, ref, items, layer):
    old = [_chip(ref, 34), _chip("Q1", 30)]
    report = _moves(tmp_path, old, [*old, fp(ref, "F", 70, 70, *items, layer=layer)], ref)
    assert report["collisions"] == [] and len(report["collisions_not_measured"]) == 1


def test_a_namesake_that_only_the_call_made_unmeasurable_leaves_the_others_out(tmp_path):
    rest = [_chip("R1", 34), _chip("Q1", 30)]
    report = _moves(tmp_path, [*rest, _chip("R1", 70, 70)], [*rest, fp("R1", "F", 80, 80, courtyard("F", C), smd(0, 0), layer="In1.Cu")], "R1")
    assert report["collisions"] == [] and len(report["collisions_not_measured"]) == 1


@pytest.mark.parametrize("ref", ["R1", ""])
@pytest.mark.parametrize("items, layer", [((), None), ((courtyard("F", C), smd(0, 0)), "In1.Cu")])
def test_a_planned_move_leaves_the_namesakes_of_an_unmeasured_footprint_out(tmp_path, ref, items, layer):
    root = write_layer.load(Path(board(tmp_path / "b.kicad_pcb", fp(ref, "F", 70, 70, *items, layer=layer), _chip(ref, 34), _chip("Q1", 30))))
    report = placement_anchor.collision_report(root, lambda blind: placement_anchor.read_parts(root, unmeasured=blind), {ref})
    assert report["collisions"] == [] and len(report["collisions_not_measured"]) == 1


def test_an_offset_drilled_pad_is_its_copper_and_its_hole_only(tmp_path):
    pad = '(pad "1" thru_hole rect (at 0 0) (size 1 1) (drill 0.6 (offset 4 0)) (layers "*.Cu" "*.Mask"))'
    part = placement_anchor.read_parts(write_layer.load(Path(board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, pad)))))[0]
    assert part.box == pytest.approx((29.7, 29.5, 34.5, 30.5))


def test_planned_boxes_of_a_shared_reference_are_refused_never_ignored(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", *(fp("R1", "F", x, 30, courtyard("F", C), smd(0, 0)) for x in (30, 60)))
    parts = placement_anchor.read_parts(write_layer.load(Path(path)))
    with pytest.raises(ValueError, match="R1"):
        placement_anchor.collisions({"R1": parts[0].box}, parts)


def test_confirm_refuses_a_reference_that_became_shared_since_the_proposal(tmp_path):
    yard = courtyard("F", C)
    path = board(tmp_path / "b.kicad_pcb", fp("R1", "F", 70, 70, yard, smd(0, 0)), fp("R2", "F", 80, 70, yard, smd(0, 0)))
    tools = _tools()
    token = tools["propose_autoplacement"](path)["revision_token"]
    root = write_layer.load(Path(path))
    root.children.append(write_layer.parse_string(fp("R1", "F", 100, 100, yard, smd(0, 0))))
    write_layer.save(root, Path(path))
    before = Path(path).read_bytes()
    result = tools["confirm_autoplacement"](token)
    assert result["status"] == "error" and result["code"] == "proposal_stale", result
    assert "several footprints carry the reference R1" in result["reason"] and Path(path).read_bytes() == before


def test_a_part_without_any_courtyard_counts_by_its_pads_on_both_sides(tmp_path):
    """More than KiCad reports (it has no courtyard rule for such a part); the note and the skill say so."""
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, smd(0, 0), smd(0, 2, side="B")), fp("B", "B", 31, 30, *BACK))
    assert drc_pairs(path) == {}
    assert [c["between"] for c in _report(path, {"A"})["collisions"]] == [["A", "B"]]
    skill = (Path(__file__).parents[1] / ".claude/skills/kicad-pcb/SKILL.md").read_text(encoding="utf-8")
    for text in (skill, placement_anchor.COLLISION_NOTE):
        assert "with no courtyard at all, pads there" in text


def test_copper_shifted_by_a_drill_offset_counts_where_it_is(tmp_path):
    pad = '(pad "1" thru_hole rect (at 0 0) (size 2 1.6) (drill 0.8 (offset 2 0)) (layers "*.Cu" "*.Mask"))'
    path = board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, courtyard("F", (-4, -4, 4, 4)), pad), fp("B", "B", 35, 30, *BACK))
    assert [c["between"] for c in _report(path, {"B"})["collisions"]] == [["A", "B"]]


@pytest.mark.parametrize("angle", [0.0, 90.0])
def test_the_whole_box_holds_every_side_box(tmp_path, angle):
    """Packing and the outline check use the whole box: a hole wider than its pad is in it."""
    part = placement_anchor.read_parts(write_layer.load(Path(board(tmp_path / "b.kicad_pcb", fp("A", "F", 30, 30, SLOT)))))[0]
    assert part.box == pytest.approx((28.5, 29.5, 31.5, 30.5))
    turned = placement_anchor.posed(part, (30.0, 30.0), angle)
    assert turned.box == pytest.approx((29.5, 28.5, 30.5, 31.5) if angle else part.box)
    assert all(placement_anchor.inside(b, turned.box) for boxes in turned.extents[1].values() for b in boxes)


def test_the_note_says_how_sides_count():
    note = " ".join(placement_anchor.COLLISION_NOTE.split())
    assert "front courtyards count against front ones, back against back" in note
    assert "drilled" in note and "side cannot be read" in note
    assert "also has a courtyard on the other's side" in note  # CASES "courtyards on both sides": no drilled pad there
