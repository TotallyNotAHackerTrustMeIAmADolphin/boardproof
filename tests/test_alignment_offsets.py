"""find_alignment_offsets (src/boardproof/alignment_offsets.py; GitHub issue 307).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; pads near x 141 and 154) plus hand-written
``(via ...)``, ``(segment ...)`` and test-point ``(footprint ...)`` nodes added through the write layer, far from the pads.
"""

from __future__ import annotations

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


def test_tolerance_bounds_are_inclusive_above_and_exclusive_at_the_floor(tmp_path: Path) -> None:
    pcb = board(tmp_path, via(150, 80), via(150.15, 81.5), via(160, 80), via(160.001, 81.5))
    report = find(pcb)
    assert [f["offset_mm"] for f in report["findings"]] == [pytest.approx(0.15)]  # 0.001 is at the floor: aligned
    assert find(pcb, tol_mm=0.14)["status"] == "none_found"
    assert len(find(pcb, floor_mm=0.0005)["findings"]) == 2


def test_a_vertical_track_gives_axis_x_and_other_nets_or_far_tracks_do_not_count(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(150.1, 70, 150.1, 79.9), via(150, 80),
                        seg(140, 80.05, 149.95, 80.05, net=3), seg(150.05, 82, 150.05, 90)))
    [f] = report["findings"]
    assert f["kind"] == "track" and f["axis"] == "x" and abs(f["offset_mm"] - 0.1) < 1e-9


def test_a_zero_length_segment_inside_a_via_is_no_axis(tmp_path: Path) -> None:
    assert find(board(tmp_path, via(150, 80), seg(150.05, 80.03, 150.05, 80.03)))["status"] == "none_found"


def test_unreadable_is_sorted_not_in_file_order(tmp_path: Path) -> None:
    first, second = via(160, 80, size=None), via(170, 80, size=None)  # first has the lower uuid
    unreadable = find(board(tmp_path, second, first))["unreadable"]
    assert len(unreadable) == 2 and unreadable == sorted(unreadable) and first.split('"')[-2] in unreadable[0]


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


@pytest.mark.parametrize("kw", [
    {"tol_mm": float("nan")},
    {"floor_mm": -0.001},
])
def test_bad_parameters_are_refused(tmp_path: Path, kw: dict) -> None:
    assert find(board(tmp_path, via(150, 80)), **kw)["status"] == "error"


def test_a_missing_file_is_an_error(tmp_path: Path) -> None:
    assert find(tmp_path / "nope.kicad_pcb")["status"] == "error"


def test_a_test_point_pad_of_unproven_shape_makes_it_incomplete(tmp_path: Path) -> None:
    report = find(board(tmp_path, tp("TP1", 150, 86, shape="custom"), seg(150.1, 86, 150.1, 95)))
    assert report["status"] == "incomplete" and any("not proven" in r for r in report["incomplete_reasons"])


def test_a_segment_without_a_layer_is_unreadable(tmp_path: Path) -> None:
    nolayer = f'(segment (start 150.1 86) (end 150.1 95) (width 0.25) (net 1) {_uuid()})'
    report = find(board(tmp_path, tp("TP1", 150, 86), nolayer))
    assert report["status"] == "incomplete" and len(report["unreadable"]) == 1 and "layer" in report["unreadable"][0]
