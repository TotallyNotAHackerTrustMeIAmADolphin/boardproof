"""The collision report takes the board side into account as KiCad's courtyard rules do (issue 559, problem 3).

Measured with kicad-cli 10: courtyards_overlap compares front courtyards with front ones and back with back;
pth_inside_courtyard and npth_inside_courtyard look for a drilled pad in the other part's courtyard of either
side. An undrilled pad on the other layer is in no courtyard rule."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import placement_anchor, write_layer
from tests._table import pick
from tests.test_placement_toolset import _build_and_get_fns
from tests.two_sided_board import board, courtyard, drc_pairs, fp, npth, pth, smd

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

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


def test_a_courtyard_that_cannot_be_read_is_not_measured_never_free(tmp_path):
    item = '(fp_poly (pts (bogus 1 2)) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))'
    root = write_layer.load(Path(board(tmp_path / "b.kicad_pcb", fp("B", "F", 60, 60, courtyard("F", C), smd(0, 0)))))
    root.children.append(write_layer.parse_string(fp("A", "F", 30, 30, item, smd(0, 0))))
    report = placement_anchor.collision_report(root, root, {"B"})
    assert report["collision_check"] == "not_measured" and "collisions" not in report


def _chip(ref: str, x: float, y: float = 30, angle: float = 0) -> str:
    return fp(ref, "F", x, y, courtyard("F", C), smd(0, 0), angle=angle)


@pytest.mark.parametrize("ref", ["R1"])
@pytest.mark.parametrize("items, layer", [((courtyard("F", C), smd(0, 0)), "In1.Cu")])
def test_a_planned_move_leaves_the_namesakes_of_an_unmeasured_footprint_out(tmp_path, ref, items, layer):
    root = write_layer.load(Path(board(tmp_path / "b.kicad_pcb", fp(ref, "F", 70, 70, *items, layer=layer), _chip(ref, 34), _chip("Q1", 30))))
    report = placement_anchor.collision_report(root, lambda blind: placement_anchor.read_parts(root, unmeasured=blind), {ref})
    assert report["collisions"] == [] and len(report["collisions_not_measured"]) == 1


def test_planned_boxes_of_a_shared_reference_are_refused_never_ignored(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", *(fp("R1", "F", x, 30, courtyard("F", C), smd(0, 0)) for x in (30, 60)))
    parts = placement_anchor.read_parts(write_layer.load(Path(path)))
    with pytest.raises(ValueError, match="R1"):
        placement_anchor.collisions({"R1": parts[0].box}, parts)


def test_the_note_says_how_sides_count():
    note = " ".join(placement_anchor.COLLISION_NOTE.split())
    assert "front courtyards count against front ones, back against back" in note
    assert "drilled" in note and "side cannot be read" in note
    assert "also has a courtyard on the other's side" in note  # CASES "courtyards on both sides": no drilled pad there
