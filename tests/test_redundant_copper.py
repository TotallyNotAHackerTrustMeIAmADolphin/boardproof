"""find_redundant_copper (src/boardproof/redundant_copper.py; GitHub issue 301).

Fixture: the ``simple_led`` board (VCC: J1.1 rect 1.7 x 1.7 at (141, 86.23), R1.1 roundrect 1.0 x 1.3 at (147.5, 85.5);
GND net 3) with hand-written track nodes added through the write layer.
"""

from __future__ import annotations

import math
import os
from pathlib import Path

import pytest
from tests.test_track_jogs import _N, arc, board, via

from boardproof import raw_geometry, redundant_copper

J1, R1 = (141, 86.23), (147.5, 85.5)


def seg(x1, y1, x2, y2, width=0.25, layer="F.Cu", net=1) -> str:
    return (f'(segment (start {x1} {y1}) (end {x2} {y2}) (width {width}) (layer "{layer}") (net {net}) '
            f'(uuid "00000000-0000-4000-8000-{next(_N):012d}"))')


def find(pcb: Path, **kw) -> dict:
    return redundant_copper.find_redundant_copper(pcb, **kw)


def kinds(report: dict) -> list[str]:
    return [f["kind"] for f in report["findings"]]


def test_a_plain_connection_is_none_found(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(*R1, *J1)))
    assert report["status"] == "none_found", report
    assert report["summary"]["pieces_checked"] == 1 and report["summary"]["coverage_complete"] is True


def test_a_stub_inside_its_pad_with_a_free_end_off_centre_is_a_dead_end(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(*R1, *J1), seg(*J1, 141.5, 86.23)))
    assert report["status"] == "findings", report
    [f] = report["findings"]
    assert f["kind"] == "dead_end_in_pad" and f["net"] == "VCC" and f["layer"] == "F.Cu" and f["pad"] == "J1.1"
    assert f["free_end"] == [141.5, 86.23]
    assert [x["line"] for x in report["findings"]] == [f["line"]] and "uuid" not in f["line"]


def test_no_dead_end_when_the_free_end_is_at_the_pad_centre_or_the_piece_leaves_the_pad(tmp_path: Path) -> None:
    # a link that carries a neighbour's end to the pad centre stays (issue 301, trap)
    assert find(board(tmp_path / "c", seg(*R1, 141.3, 86.23), seg(141.3, 86.23, *J1)))["status"] == "none_found"
    # a track that enters the pad and stops off centre is the connection itself
    assert find(board(tmp_path / "e", seg(*R1, 141.3, 86.23)))["status"] == "none_found"


def test_an_end_held_by_a_via_or_another_track_is_not_free(tmp_path: Path) -> None:
    assert find(board(tmp_path / "v", seg(*R1, *J1), seg(*J1, 141.5, 86.23), via(141.5, 86.23)))["status"] == "none_found"
    report = find(board(tmp_path / "t", seg(*R1, *J1), seg(*J1, 141.5, 86.23), seg(141.5, 86.23, 141.5, 80)))
    assert report["status"] == "none_found", report


def test_a_piece_under_a_wider_piece_or_a_chain_is_fully_covered(tmp_path: Path) -> None:
    report = find(board(tmp_path / "w", seg(143, 80, 146, 80), seg(142, 80, 147, 80, width=0.5)))
    assert kinds(report) == ["fully_covered"], report
    f = report["findings"][0]
    assert f["start"] == [143.0, 80.0] and f["end"] == [146.0, 80.0] and f["exposed_mm2"] < 0.003
    assert f["ends_joined"] == 2 and "\tends joined 2" in f["line"]
    [hang] = find(board(tmp_path / "h", seg(147, 80, 147.1, 80), seg(142, 80, 147, 80, width=0.5)))["findings"]
    assert hang["ends_joined"] == 1
    chain = find(board(tmp_path / "c", seg(143, 80, 146, 80), seg(142, 80, 144.5, 80, width=0.5),
                       seg(144.5, 80, 147, 80, width=0.5)))
    assert kinds(chain) == ["fully_covered"]


def test_copper_of_another_net_or_layer_does_not_cover(tmp_path: Path) -> None:
    assert find(board(tmp_path / "n", seg(143, 80, 146, 80), seg(142, 80, 147, 80, width=0.5, net=3)))["status"] == "none_found"
    assert find(board(tmp_path / "l", seg(143, 80, 146, 80),
                      seg(142, 80, 147, 80, width=0.5, layer="B.Cu")))["status"] == "none_found"


def test_the_exposed_area_limit_is_a_parameter(tmp_path: Path) -> None:
    # the narrow piece sticks out 0.1 mm beyond the wide one's round end: exposed about 0.02 mm2
    pcb = board(tmp_path, seg(143, 80, 147.35, 80), seg(142, 80, 147, 80, width=0.5))
    assert "fully_covered" not in kinds(find(pcb))
    assert "fully_covered" in kinds(find(pcb, max_exposed_mm2=0.2))


def test_same_net_parallel_pieces_that_overlap_are_listed_with_overlap_and_gap(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(142, 90, 148, 90), seg(143, 90.1, 150, 90.1)))
    assert kinds(report) == ["parallel_overlap"], report
    f = report["findings"][0]
    assert f["overlap_mm"] == pytest.approx(5.0, abs=1e-4) and f["spacing_mm"] == pytest.approx(0.1, abs=1e-4)


def test_parallel_pieces_apart_short_overlap_or_other_net_are_not_listed(tmp_path: Path) -> None:
    assert find(board(tmp_path / "a", seg(142, 90, 148, 90), seg(143, 90.3, 150, 90.3)))["status"] == "none_found"
    assert find(board(tmp_path / "n", seg(142, 90, 148, 90), seg(143, 90.1, 150, 90.1, net=3)))["status"] == "none_found"
    assert find(board(tmp_path / "s", seg(142, 90, 148, 90), seg(147.8, 90.1, 150, 90.1)))["status"] == "none_found"
    pcb = board(tmp_path / "p", seg(142, 90, 148, 90), seg(143, 90.1, 150, 90.1))
    assert find(pcb, min_overlap_mm=5.5)["status"] == "none_found"
    # 2 degrees apart: over the default 1.0 tolerance, listed at 3.0
    tilt = board(tmp_path / "d", seg(142, 90, 148, 90), seg(143, 90.05, 146, 90.1548))
    assert find(tilt)["status"] == "none_found"
    assert kinds(find(tilt, parallel_tol_deg=3.0)) == ["parallel_overlap"]
    # a corner (90 degrees) shares copper at the joint but is not parallel
    assert find(board(tmp_path / "c", seg(142, 90, 148, 90), seg(148, 90, 148, 95)))["status"] == "none_found"


def test_a_net_with_an_arc_is_not_checked_and_the_result_is_incomplete(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(143, 80, 146, 80), seg(142, 80, 147, 80, width=0.5), arc((150, 80), (152, 82), (154, 80))))
    assert report["status"] == "incomplete" and report["findings"] == [] and "arc" in report["incomplete_reasons"][0]
    other = find(board(tmp_path / "o", seg(143, 80, 146, 80), seg(142, 80, 147, 80, width=0.5),
                       arc((150, 80), (152, 82), (154, 80), net=3)))
    assert other["status"] == "findings" and other["summary"]["coverage_complete"] is False


def test_an_unreadable_item_makes_it_incomplete(tmp_path: Path) -> None:
    bad = '(segment (start 1 1) (width 0.25) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-000000090002"))'
    u = find(board(tmp_path / "u", seg(*R1, *J1), bad))
    assert u["status"] == "incomplete" and len(u["unreadable"]) == 1
    bad_via = '(via (at 1 1) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "00000000-0000-4000-8000-000000090003"))'
    assert find(board(tmp_path / "v", seg(*R1, *J1), bad_via))["status"] == "incomplete"
    no_width = '(segment (start 1 1) (end 2 2) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-000000090004"))'
    assert find(board(tmp_path / "w", seg(*R1, *J1), no_width))["status"] == "incomplete"


def test_an_unproven_pad_at_a_free_end_makes_it_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = board(tmp_path, seg(*R1, 141.3, 86.23))
    monkeypatch.setattr(raw_geometry, "pad_covers", lambda pad, layer, point: None)
    report = find(pcb)
    assert report["status"] == "incomplete" and "not proven" in report["incomplete_reasons"][0]


def test_nets_filter_unknown_nets_and_parameters(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(143, 80, 146, 80), seg(142, 80, 147, 80, width=0.5))
    assert find(pcb, nets=["GND"])["status"] == "nothing_checked"
    r = find(pcb, nets=["VCC", "NOPE"])
    assert r["unknown_nets"] == ["NOPE"] and r["summary"]["coverage_complete"] is False
    for bad in ({"max_exposed_mm2": -1}, {"max_exposed_mm2": math.nan}, {"min_overlap_mm": -1},
                {"parallel_tol_deg": 46}, {"nets": []}, {"nets": "VCC"}):
        assert find(pcb, **bad)["status"] == "error", bad
    assert find(tmp_path / "missing.kicad_pcb")["status"] == "error"
    assert "coordinator proposal" in r["parameters"]["defaults"]


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(*R1, *J1), seg(*J1, 141.5, 86.23))
    before, mtime = pcb.read_bytes(), os.stat(pcb).st_mtime_ns
    find(pcb)
    assert pcb.read_bytes() == before and os.stat(pcb).st_mtime_ns == mtime


def test_kicad_demo_pic_programmer(kicad_demos_dir: Path) -> None:
    """Read from the install, never written. KiCad 10.0.7's demo (a baseline, not a target); figures in the module docs."""
    report = find(kicad_demos_dir / "pic_programmer" / "pic_programmer.kicad_pcb")
    assert [x["line"] for x in report["findings"]] == sorted([x["line"] for x in report["findings"]])
    s = report["summary"]
    assert (report["status"], s["pieces_checked"], s["dead_end_in_pad"], s["fully_covered"], s["parallel_overlap"],
            s["nets_not_checked"]) == ("findings", 370, 1, 8, 0, 2), s
    # raw tokens: segment (84.455 90.17) -> (84.455 89.535), width 0.5, B.Cu, Net-(D1-K); C2 at (84.582 90.17), pad 1
    # roundrect 2.4 x 2.4 at (0 0) on *.Cu: both ends inside, the free end 0.127 mm off the pad centre
    [d] = [f for f in report["findings"] if f["kind"] == "dead_end_in_pad"]
    assert (d["net"], d["layer"], d["pad"], d["free_end"], d["end"]) == ("Net-(D1-K)", "B.Cu", "C2.1", [84.455, 90.17],
                                                                         [84.455, 89.535])
