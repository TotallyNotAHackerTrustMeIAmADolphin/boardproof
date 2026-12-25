"""find_track_end_misses (src/boardproof/track_end_misses.py; GitHub issue 306).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; R1 pad 1 VCC is an F.Cu roundrect at (147.5, 85.5))
plus hand-written track nodes added through the write layer.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import raw_geometry, track_end_misses
from tests.test_track_jogs import arc, board, seg, via


def find(pcb: Path, **kw) -> dict:
    return track_end_misses.find_track_end_misses(pcb, **kw)


def kinds(report: dict) -> list[str]:
    return [f["kind"] for f in report["findings"]]


def test_an_end_missing_another_track_end_by_5_micrometres_is_a_near_miss(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 150, 80)))
    assert report["status"] == "findings", report
    [item] = report["findings"]
    assert item["kind"] == "near_miss" and item["target"] == "track_end" and item["net"] == "VCC"
    assert item["distance_mm"] == pytest.approx(0.005, abs=1e-6)
    assert item["line"] == "VCC\tF.Cu\tnear_miss\t(145.0000, 80.0000) -> (145.0050, 80.0000)\ttrack_end, 0.005000 mm"


def test_ends_that_meet_exactly_are_clean(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 145, 80), seg(145, 80, 150, 80)))
    assert report["status"] == "none_found", report


def test_a_miss_above_max_miss_mm_is_not_listed_unless_the_limit_is_raised(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.02, 80, 150, 80))
    assert find(pcb)["status"] == "none_found"
    assert kinds(find(pcb, max_miss_mm=0.03)) == ["near_miss"]


def test_the_limit_itself_is_included(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.01, 80, 150, 80))
    assert kinds(find(pcb)) == ["near_miss"]


def test_a_missed_via_centre_is_a_near_miss(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 145.004, 80), via(145, 80)))
    [item] = report["findings"]
    assert item["target"] == "via" and item["distance_mm"] == pytest.approx(0.004, abs=1e-6)


def test_a_missed_pad_centre_is_a_near_miss_only_on_a_layer_of_the_pad(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 85.5, 147.503, 85.5), seg(140, 85.5, 147.503, 85.5, layer="B.Cu")))
    [item] = report["findings"]
    assert item["target"] == "pad R1.1" and item["layer"] == "F.Cu"


def test_targets_of_another_net_or_layer_are_ignored(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 150, 80, net=3), seg(145.005, 80, 150, 81, layer="B.Cu"),
                via(140.005, 80, net=3), seg(140, 85.5, 147.503, 85.5, net=3))
    assert find(pcb)["status"] == "none_found"


def test_a_pair_of_ends_missing_each_other_is_listed_once(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 145, 80), seg(150, 80, 145.005, 80)))
    assert kinds(report) == ["near_miss"]


def test_several_segments_sharing_the_missed_points_give_one_line_with_all_uuids(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 145, 80), seg(145, 80, 145, 85), seg(145.005, 80, 150, 80)))
    [item] = report["findings"]
    assert len(item["uuids"]) == 3


def test_kicad_demo_pic_programmer_checked_against_the_raw_tokens(kicad_demos_dir: Path) -> None:
    """Read from the install, never written. KiCad 10.0.7's demo: 370 segments, no arc. VCC's B.Cu end (125.73, 67.31) is
    0.08 mm from pad L1.2's (at) (125.73, 67.23) from the raw tokens; the 45 degree piece (208.839207, 119.38) to
    (208.829197, 119.39001) on /pic_sockets/VCC_PIC B.Cu is joined, not a miss; JP1.1 near a VCC end is not proven."""
    pcb = kicad_demos_dir / "pic_programmer" / "pic_programmer.kicad_pcb"
    report = find(pcb)
    assert (report["status"], report["summary"]["segments_checked"]) == ("none_found", 370)
    wide = find(pcb, max_miss_mm=0.1)
    assert wide["status"] == "findings" and not wide["summary"]["coverage_complete"]
    assert [x["line"] for x in wide["findings"]] == ["VCC\tB.Cu\tnear_miss\t(125.7300, 67.3100) -> (125.7300, 67.2300)\tpad L1.2, 0.080000 mm"]
    assert len(wide["incomplete_reasons"]) == 1 and "pad JP1.1" in wide["incomplete_reasons"][0]


def test_a_short_off_angle_piece_is_listed_and_a_long_one_or_an_on_grid_one_is_not(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 140.1, 80.02), seg(140, 82, 145, 83), seg(140, 84, 140.1, 84.1))
    report = find(pcb)
    [item] = report["findings"]
    assert item["kind"] == "short_off_angle" and item["length_mm"] == pytest.approx(0.102, abs=1e-3)
    assert find(pcb, short_piece_mm=6.0)["summary"]["short_off_angle"] == 2


def test_the_angle_tolerance_decides(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 140.1, 80.0005))  # about 0.29 degrees off
    assert find(pcb)["status"] == "none_found"
    assert kinds(find(pcb, angle_tol_deg=0.1)) == ["short_off_angle"]


def test_an_arc_makes_the_result_incomplete(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 145, 80), arc((145, 80), (146, 80.5), (147, 80))))
    assert report["status"] == "incomplete" and report["summary"]["arcs_not_checked"] == 1


def test_an_unreadable_track_makes_the_result_incomplete(tmp_path: Path) -> None:
    bad = '(segment (start 140 80) (width 0.25) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-999999999999"))'
    report = find(board(tmp_path, seg(140, 80, 145, 80), bad))
    assert report["status"] == "incomplete" and report["unreadable"]


def test_an_unknown_net_makes_the_result_incomplete(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 145, 80)), nets=["VCC", "NOPE"])
    assert report["status"] == "incomplete" and report["unknown_nets"] == ["NOPE"]


def test_an_unproven_pad_near_an_end_makes_the_result_incomplete(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(raw_geometry, "pad_covers", lambda pad, layer, point: None)
    report = find(board(tmp_path, seg(140, 85.5, 147.503, 85.5)))
    assert report["status"] == "incomplete" and report["findings"] == []


def test_a_finding_beside_an_incomplete_reason_keeps_status_findings_and_says_so(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 150, 80), arc((150, 80), (151, 80.5), (152, 80))))
    assert report["status"] == "findings" and not report["summary"]["coverage_complete"] and report["incomplete_reasons"]


def test_nets_filter_and_nothing_checked(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 150, 80))
    assert find(pcb, nets=["GND"])["status"] == "nothing_checked"


@pytest.mark.parametrize("kw", [{"max_miss_mm": 0}, {"max_miss_mm": 0.2}, {"short_piece_mm": 0}, {"short_piece_mm": True},
                                {"angle_tol_deg": 6}, {"nets": []}, {"nets": "VCC"}])
def test_bad_parameters_are_refused(tmp_path: Path, kw) -> None:
    assert find(board(tmp_path, seg(140, 80, 145, 80)), **kw)["status"] == "error"


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    assert find(tmp_path / "none.kicad_pcb")["status"] == "error"


def test_the_two_ends_of_one_tiny_segment_are_not_a_miss(tmp_path: Path) -> None:
    assert find(board(tmp_path, seg(140, 80, 140.005, 80)))["status"] == "none_found"


def test_two_points_joined_by_a_tiny_segment_are_not_a_miss_whichever_segments_carry_them(tmp_path: Path) -> None:
    chain = (seg(140, 80, 145, 80), seg(145, 80, 145.005, 80.005), seg(145.005, 80.005, 150, 80.005))
    assert find(board(tmp_path, *chain))["status"] == "none_found"


def test_a_miss_exactly_at_max_miss_mm_is_listed(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.0625, 80, 150, 80))  # 0.0625 is exact in binary
    assert kinds(find(pcb, max_miss_mm=0.0625)) == ["near_miss"]


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 150, 80))
    before = pcb.read_bytes()
    find(pcb)
    assert pcb.read_bytes() == before


# --- issue 366: a miss below ROUNDING_MM is copper KiCad connects (the track ends overlap): counted, not listed ---

def test_a_1_nm_miss_is_counted_not_listed(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 145, 80), seg(145.000001, 80, 150, 80)))
    assert report["findings"] == [] and report["summary"]["rounding_misses"] == 1, report
    assert report["parameters"]["rounding_mm"] == track_end_misses.ROUNDING_MM == 0.001
    assert report["status"] == "none_found"


def test_a_miss_above_the_rounding_threshold_is_listed(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 150, 80)))
    assert kinds(report) == ["near_miss"] and report["summary"]["rounding_misses"] == 0
