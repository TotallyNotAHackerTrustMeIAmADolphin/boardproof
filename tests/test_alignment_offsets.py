"""find_alignment_offsets (src/boardproof/alignment_offsets.py; GitHub issue 307).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; pads near x 141 and 154) plus hand-written
``(via ...)``, ``(segment ...)`` and test-point ``(footprint ...)`` nodes added through the write layer, far from the pads.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import alignment_offsets, write_layer

FIXTURES = Path(__file__).parent / "fixtures"
_N = iter(range(1, 10_000))


def _uuid() -> str:
    return f'(uuid "00000000-0000-4000-8000-{next(_N):012d}")'


def via(x, y, net=1, size="0.6") -> str:
    size_tok = f"(size {size})" if size is not None else ""
    return f'(via (at {x} {y}) {size_tok} (drill 0.3) (layers "F.Cu" "B.Cu") (net {net}) {_uuid()})'


def seg(x1, y1, x2, y2, net=1) -> str:
    return f'(segment (start {x1} {y1}) (end {x2} {y2}) (width 0.25) (layer "F.Cu") (net {net}) {_uuid()})'


def tp(ref, x, y, angle=0, pad_at=(0, 0), lib="TestPoint:TestPoint_Pad_D1.0mm", shape="circle", size="1 1") -> str:
    return (f'(footprint "{lib}" (layer "F.Cu") {_uuid()} (at {x} {y} {angle}) '
            f'(property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS") {_uuid()}) '
            f'(pad "1" smd {shape} (at {pad_at[0]} {pad_at[1]}) (size {size}) (layers "F.Cu" "F.Mask") (net 1 "VCC") {_uuid()}))')


def board(tmp_path: Path, *nodes: str) -> Path:
    dest = tmp_path / "board"
    dest.mkdir(parents=True)
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", dest / f"simple_led{suffix}")
    pcb = dest / "simple_led.kicad_pcb"
    root = write_layer.load(pcb)
    for text in nodes:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


def find(pcb: Path, **kw) -> dict:
    return alignment_offsets.find_alignment_offsets(pcb, **kw)


def test_two_vias_just_off_one_column_are_listed_with_axis_and_offset(tmp_path: Path) -> None:
    report = find(board(tmp_path, via(150, 80), via(150.05, 81.5)))
    assert report["status"] == "findings", report
    [f] = report["findings"]
    assert f["kind"] == "neighbour" and f["axis"] == "x" and abs(f["offset_mm"] - 0.05) < 1e-9
    assert f["item"] == "via VCC (150.0000, 80.0000)" and f["other"] == "via VCC (150.0500, 81.5000)"
    assert [x["line"] for x in report["findings"]] == ["x\t0.0500\tneighbour\tvia VCC (150.0000, 80.0000)\tvia VCC (150.0500, 81.5000)"]


def test_a_row_offset_is_axis_y(tmp_path: Path) -> None:
    [f] = find(board(tmp_path, via(150, 80), via(151.5, 80.1)))["findings"]
    assert f["axis"] == "y" and abs(f["offset_mm"] - 0.1) < 1e-9


def test_tolerance_bounds_are_inclusive_above_and_exclusive_at_the_floor(tmp_path: Path) -> None:
    pcb = board(tmp_path, via(150, 80), via(150.15, 81.5), via(160, 80), via(160.001, 81.5))
    report = find(pcb)
    assert [f["offset_mm"] for f in report["findings"]] == [pytest.approx(0.15)]  # 0.001 is at the floor: aligned
    assert find(pcb, tol_mm=0.14)["status"] == "none_found"
    assert len(find(pcb, floor_mm=0.0005)["findings"]) == 2


def test_aligned_and_far_vias_are_none_found(tmp_path: Path) -> None:
    pcb = board(tmp_path, via(150, 80), via(150, 81.5), via(153.05, 80.05))  # 3.05 mm away: not a neighbour
    report = find(pcb)
    assert report["status"] == "none_found" and report["summary"] == {
        "vias_checked": 3, "test_point_pads_checked": 0, "coverage_complete": True, "neighbour": 0, "track": 0}
    assert find(pcb, neighbour_max_mm=4.0)["status"] == "findings"


def test_a_via_just_off_its_own_straight_track(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 150, 80), via(150, 80.08)))
    [f] = report["findings"]
    assert f["kind"] == "track" and f["axis"] == "y" and abs(f["offset_mm"] - 0.08) < 1e-9
    assert f["other"] == "track VCC (140.0000, 80.0000) -> (150.0000, 80.0000)"


def test_a_vertical_track_gives_axis_x_and_other_nets_or_far_tracks_do_not_count(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(150.1, 70, 150.1, 79.9), via(150, 80),
                        seg(140, 80.05, 149.95, 80.05, net=3), seg(150.05, 82, 150.05, 90)))
    [f] = report["findings"]
    assert f["kind"] == "track" and f["axis"] == "x" and abs(f["offset_mm"] - 0.1) < 1e-9


def test_a_diagonal_track_is_no_axis(tmp_path: Path) -> None:
    assert find(board(tmp_path, seg(140, 70, 150, 80.05), via(150, 80)))["status"] == "none_found"
    # a shallow diagonal whose far end is 0.05 mm off the via's row is still no axis
    assert find(board(tmp_path / "s", seg(145, 80.05, 150, 80), via(150, 80)))["status"] == "none_found"


def test_test_point_pads_use_the_footprint_transform(tmp_path: Path) -> None:
    # TP2's pad sits at local (1, 0) rotated by 90 degrees: page (150 + 0, 85 - 1) = (150, 84); TP1 at (150.04, 86)
    lib = "Connector_Pin:Pin_D1.0mm"  # known as a test point by its reference alone
    report = find(board(tmp_path, tp("TP1", 150.04, 86, lib=lib), tp("TP2", 150, 85, angle=90, pad_at=(1, 0), lib=lib)))
    [f] = report["findings"]
    assert f["axis"] == "x" and abs(f["offset_mm"] - 0.04) < 1e-9
    assert f["item"] == "TP1 pad 1 VCC (150.0400, 86.0000)" and f["other"] == "TP2 pad 1 VCC (150.0000, 84.0000)"
    assert report["summary"]["test_point_pads_checked"] == 2


def test_a_test_point_is_not_a_neighbour_of_a_via_and_other_footprints_are_ignored(tmp_path: Path) -> None:
    pcb = board(tmp_path, tp("TP1", 150.04, 86), via(150, 85), tp("R9", 150, 84, lib="Resistor_SMD:R_0603"))
    report = find(pcb)
    assert report["status"] == "none_found" and report["summary"]["test_point_pads_checked"] == 1


def test_a_test_point_is_known_by_its_library_name_too(tmp_path: Path) -> None:
    pcb = board(tmp_path, tp("X1", 150.04, 86), tp("X2", 150, 84))
    assert find(pcb)["status"] == "findings"


def test_lines_do_not_depend_on_file_order(tmp_path: Path) -> None:
    a = [x["line"] for x in find(board(tmp_path / "a", via(150, 80), via(150.05, 81.5), via(152, 80.1)))["findings"]]
    b = [x["line"] for x in find(board(tmp_path / "b", via(152, 80.1), via(150.05, 81.5), via(150, 80)))["findings"]]
    assert a == b and a == sorted(a) and len(a) == 2
    assert all("uuid" not in line and "0000-4000" not in line for line in a)


def test_a_track_end_in_the_corner_of_a_rect_pad_reaches_it(tmp_path: Path) -> None:
    # 1 x 3 pad at (150, 86): the end (150.45, 87.45) is 1.518 mm from the centre, inside the 1.581 mm bounding circle
    pcb = board(tmp_path, tp("TP1", 150, 86, shape="rect", size="1 3"), seg(150.45, 87.45, 150.45, 95))
    [f] = find(pcb, tol_mm=0.5)["findings"]
    assert f["kind"] == "track" and f["axis"] == "x" and abs(f["offset_mm"] - 0.45) < 1e-9


def test_a_zero_length_segment_inside_a_via_is_no_axis(tmp_path: Path) -> None:
    assert find(board(tmp_path, via(150, 80), seg(150.05, 80.03, 150.05, 80.03)))["status"] == "none_found"


def test_unreadable_is_sorted_not_in_file_order(tmp_path: Path) -> None:
    first, second = via(160, 80, size=None), via(170, 80, size=None)  # first has the lower uuid
    unreadable = find(board(tmp_path, second, first))["unreadable"]
    assert len(unreadable) == 2 and unreadable == sorted(unreadable) and first.split('"')[-2] in unreadable[0]


def test_lines_are_sorted_by_axis_first(tmp_path: Path) -> None:
    # the pair with the earlier labels has a y offset, the later pair an x offset
    report = find(board(tmp_path, via(150, 80), via(151.5, 80.1), via(155, 80), via(155.05, 81.5)))
    assert [line[0] for line in [x["line"] for x in report["findings"]]] == ["x", "y"]


def test_an_unreadable_via_without_findings_is_incomplete(tmp_path: Path) -> None:
    report = find(board(tmp_path, via(150, 80), via(160, 80, size=None)))
    assert report["status"] == "incomplete" and len(report["unreadable"]) == 1
    assert report["summary"]["coverage_complete"] is False


def test_an_unreadable_segment_makes_it_incomplete(tmp_path: Path) -> None:
    bad = '(segment (start 140 80) (width 0.25) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-999999999999"))'
    assert find(board(tmp_path, via(150, 80), bad))["status"] == "incomplete"


def test_an_unreadable_test_point_pad_makes_it_incomplete(tmp_path: Path) -> None:
    broken = tp("TP1", 150, 86).replace("(size 1 1) ", "")
    report = find(board(tmp_path, broken))
    assert report["status"] == "incomplete" and report["unreadable"][0].startswith("footprint ")


def test_findings_with_an_unreadable_item_say_coverage_is_incomplete(tmp_path: Path) -> None:
    report = find(board(tmp_path, via(150, 80), via(150.05, 81.5), via(160, 80, size=None)))
    assert report["status"] == "findings" and report["summary"]["coverage_complete"] is False
    assert report["incomplete_reasons"]


def test_no_via_and_no_test_point_is_nothing_checked(tmp_path: Path) -> None:
    assert find(board(tmp_path))["status"] == "nothing_checked"


@pytest.mark.parametrize("kw", [
    {"tol_mm": 0}, {"tol_mm": -1}, {"tol_mm": 1.01}, {"tol_mm": float("nan")}, {"tol_mm": True},
    {"floor_mm": -0.001}, {"floor_mm": 0.15}, {"neighbour_max_mm": 0}, {"neighbour_max_mm": 50.1},
])
def test_bad_parameters_are_refused(tmp_path: Path, kw: dict) -> None:
    assert find(board(tmp_path, via(150, 80)), **kw)["status"] == "error"


def test_a_missing_file_is_an_error(tmp_path: Path) -> None:
    assert find(tmp_path / "nope.kicad_pcb")["status"] == "error"


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = board(tmp_path, via(150, 80), via(150.05, 81.5))
    before = (pcb.read_bytes(), os.stat(pcb).st_mtime_ns)
    find(pcb)
    assert (pcb.read_bytes(), os.stat(pcb).st_mtime_ns) == before


def test_pic_programmer_matches_raw_via_tokens(kicad_demos_dir: Path) -> None:
    pcb = kicad_demos_dir / "pic_programmer" / "pic_programmer.kicad_pcb"
    report = find(pcb)
    root = write_layer.load(pcb)
    raw = [(float(n.find("at").values[0]), float(n.find("at").values[1]))
           for n in root.children if not n.is_atom and n.name == "via"]
    assert report["summary"]["vias_checked"] == len(raw)
    for f in report["findings"]:
        if f["kind"] == "neighbour" and f["item"].startswith("via"):
            assert f["item_at"] in [list(p) for p in raw] and f["other_at"] in [list(p) for p in raw]
            i = 0 if f["axis"] == "x" else 1
            assert abs(abs(f["item_at"][i] - f["other_at"][i]) - f["offset_mm"]) < 1e-9


def _seg_on(x1, y1, x2, y2, layer) -> str:
    return f'(segment (start {x1} {y1}) (end {x2} {y2}) (width 0.25) (layer "{layer}") (net 1) {_uuid()})'


def test_a_test_point_pad_reaches_only_tracks_on_its_own_layers(tmp_path: Path) -> None:
    # issue 315: the pad is on F.Cu only, so a B.Cu track ending over it is not its axis
    assert find(board(tmp_path / "f", tp("TP1", 150, 86), _seg_on(150.1, 86, 150.1, 95, "F.Cu")))["summary"]["track"] == 1
    assert find(board(tmp_path / "b", tp("TP1", 150, 86), _seg_on(150.1, 86, 150.1, 95, "B.Cu")))["status"] == "none_found"


def test_a_track_end_off_a_round_pad_but_inside_its_bounding_circle_does_not_reach_it(tmp_path: Path) -> None:
    # 1 mm circle at (150, 86): (150.45, 86.45) is 0.636 mm away, inside the old 0.707 mm circle, off the 0.5 mm pad
    assert find(board(tmp_path, tp("TP1", 150, 86), seg(150.45, 86.45, 150.45, 95)), tol_mm=0.5)["status"] == "none_found"


def test_a_test_point_pad_of_unproven_shape_makes_it_incomplete(tmp_path: Path) -> None:
    report = find(board(tmp_path, tp("TP1", 150, 86, shape="custom"), seg(150.1, 86, 150.1, 95)))
    assert report["status"] == "incomplete" and any("not proven" in r for r in report["incomplete_reasons"])


def test_a_segment_without_a_layer_is_unreadable(tmp_path: Path) -> None:
    nolayer = f'(segment (start 150.1 86) (end 150.1 95) (width 0.25) (net 1) {_uuid()})'
    report = find(board(tmp_path, tp("TP1", 150, 86), nolayer))
    assert report["status"] == "incomplete" and len(report["unreadable"]) == 1 and "layer" in report["unreadable"][0]
