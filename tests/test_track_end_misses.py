"""find_track_end_misses (src/boardproof/track_end_misses.py; GitHub issue 306).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; R1 pad 1 VCC is an F.Cu roundrect at (147.5, 85.5))
plus hand-written track nodes added through the write layer.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import raw_geometry, track_end_misses
from tests.test_track_jogs import arc, board, seg


def find(pcb: Path, **kw) -> dict:
    return track_end_misses.find_track_end_misses(pcb, **kw)


def test_a_missed_pad_centre_is_a_near_miss_only_on_a_layer_of_the_pad(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 85.5, 147.503, 85.5), seg(140, 85.5, 147.503, 85.5, layer="B.Cu")))
    [item] = report["findings"]
    assert item["target"] == "pad R1.1" and item["layer"] == "F.Cu"


def test_a_short_off_angle_piece_is_listed_and_a_long_one_or_an_on_grid_one_is_not(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 140.1, 80.02), seg(140, 82, 145, 83), seg(140, 84, 140.1, 84.1))
    report = find(pcb)
    [item] = report["findings"]
    assert item["kind"] == "short_off_angle" and item["length_mm"] == pytest.approx(0.102, abs=1e-3)
    assert find(pcb, short_piece_mm=6.0)["summary"]["short_off_angle"] == 2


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


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    assert find(tmp_path / "none.kicad_pcb")["status"] == "error"


# --- issue 366: a miss below ROUNDING_MM is copper KiCad connects (the track ends overlap): counted, not listed ---

def test_a_1_nm_miss_is_counted_not_listed(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 145, 80), seg(145.000001, 80, 150, 80)))
    assert report["findings"] == [] and report["summary"]["rounding_misses"] == 1, report
    assert report["parameters"]["rounding_mm"] == track_end_misses.ROUNDING_MM == 0.001
    assert report["status"] == "none_found"
