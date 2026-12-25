"""find_track_detours (src/boardproof/track_detours.py; GitHub issue 308).

Fixture: the ``simple_led`` board (VCC: J1.1 at (141, 86.23) and R1.1 at (147.5, 85.5); LED_ANODE: R1.2 at (149.5, 85.5)
and D1.2 at (157.27, 87.5); GND: J1.2 and D1.1) with hand-written track nodes added through the write layer.
"""

from __future__ import annotations

import math
import os
from pathlib import Path

import pytest
from tests.test_track_jogs import arc, board, seg, via

from boardproof import track_detours

J1, R1 = (141, 86.23), (147.5, 85.5)
STRAIGHT = math.dist(J1, R1)
DIRECT = (seg(*J1, *R1),)
LOOP = (seg(*J1, 141, 95), seg(141, 95, 147.5, 95), seg(147.5, 95, *R1))  # 8.77 + 6.5 + 9.5
LOOP_LEN = 8.77 + 6.5 + 9.5


def find(pcb: Path, **kw) -> dict:
    return track_detours.find_track_detours(pcb, **kw)


def test_a_direct_connection_is_measured_and_not_listed(tmp_path: Path) -> None:
    report = find(board(tmp_path, *DIRECT))
    assert report["status"] == "none_found", report
    assert report["summary"]["connections_measured"] == 1 and report["summary"]["coverage_complete"] is True


def test_a_detour_is_listed_with_path_straight_ratio_and_excess(tmp_path: Path) -> None:
    report = find(board(tmp_path, *LOOP))
    assert report["status"] == "findings", report
    [d] = report["detours"]
    assert d["net"] == "VCC" and d["pads"] == ["J1.1", "R1.1"]
    assert d["path_mm"] == pytest.approx(LOOP_LEN, abs=1e-4) and d["straight_mm"] == pytest.approx(STRAIGHT, abs=1e-4)
    assert d["ratio"] == pytest.approx(LOOP_LEN / STRAIGHT, abs=1e-3)
    assert [x["line"] for x in report["detours"]] == [d["line"]] and "uuid" not in d["line"] and d["line"].startswith("VCC\tJ1.1 - R1.1\t")
    assert "coordinator proposal" in report["parameters"]["defaults"]


def test_both_thresholds_must_be_exceeded(tmp_path: Path) -> None:
    pcb = board(tmp_path, *LOOP)
    ratio, excess = LOOP_LEN / STRAIGHT, LOOP_LEN - STRAIGHT
    assert find(pcb, max_ratio=ratio + 0.01)["status"] == "none_found"
    assert find(pcb, max_ratio=ratio - 0.01)["status"] == "findings"
    assert find(pcb, min_excess_mm=excess + 0.01)["status"] == "none_found"
    assert find(pcb, min_excess_mm=excess - 0.01)["status"] == "findings"


def test_the_shortest_path_is_taken_and_direction_does_not_matter(tmp_path: Path) -> None:
    report = find(board(tmp_path, *LOOP, seg(*R1, *J1)))
    assert report["status"] == "none_found" and report["summary"]["connections_measured"] == 1


def test_an_arc_counts_by_its_length(tmp_path: Path) -> None:
    # half circle of radius 3 around (144.25, 95) from (141.25, 95) to (147.25, 95): 3 pi
    parts = (seg(*J1, 141.25, 86.23), seg(141.25, 86.23, 141.25, 95), arc((141.25, 95), (144.25, 98), (147.25, 95)),
             seg(147.25, 95, 147.25, 85.5), seg(147.25, 85.5, *R1))
    [d] = find(board(tmp_path, *parts))["detours"]
    # the 0.25 mm stubs lie inside the pads, whose copper already holds the inner ends: the path starts there
    assert d["path_mm"] == pytest.approx(8.77 + 3 * math.pi + 9.5, abs=1e-3)


def test_a_via_links_layers_and_a_track_on_the_other_layer_alone_does_not(tmp_path: Path) -> None:
    up = (seg(*J1, 141, 95), seg(141, 95, 147.5, 95, layer="B.Cu"), seg(147.5, 95, *R1))
    assert find(board(tmp_path / "n", *up))["summary"]["connections_measured"] == 0
    report = find(board(tmp_path / "v", *up, via(141, 95), via(147.5, 95)))
    assert report["status"] == "findings" and report["detours"][0]["path_mm"] == pytest.approx(LOOP_LEN, abs=1e-4)
    other = find(board(tmp_path / "o", *up, via(141, 95, net=3), via(147.5, 95, net=3)))
    assert other["summary"]["connections_measured"] == 0


def test_a_zone_a_t_junction_or_an_unreadable_item_makes_it_incomplete(tmp_path: Path) -> None:
    zone = ('(zone (net 1) (net_name "VCC") (layer "F.Cu") (uuid "00000000-0000-4000-8000-000000090001") '
            '(polygon (pts (xy 100 100) (xy 110 100) (xy 110 110))))')
    z = find(board(tmp_path / "z", *LOOP, zone))
    assert z["status"] == "incomplete" and z["detours"] == [] and "zone" in z["incomplete_reasons"][0]
    alone = find(board(tmp_path / "za", *DIRECT, zone.replace('(net 1) (net_name "VCC")', '(net 3) (net_name "GND")')))
    assert alone["status"] == "incomplete" and "GND" in alone["incomplete_reasons"][0]
    t = find(board(tmp_path / "t", *LOOP, seg(144, 95, 144, 100)))
    assert t["status"] == "incomplete" and "interior" in t["incomplete_reasons"][0]
    bad = '(segment (start 1 1) (width 0.25) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-000000090002"))'
    u = find(board(tmp_path / "u", *DIRECT, bad))
    assert u["status"] == "incomplete" and len(u["unreadable"]) == 1
    assert find(board(tmp_path / "f", *LOOP, bad))["status"] == "findings"


def test_nets_filter_unknown_nets_and_parameters(tmp_path: Path) -> None:
    pcb = board(tmp_path, *LOOP)
    assert find(pcb, nets=["GND"])["status"] == "nothing_checked"
    r = find(pcb, nets=["VCC", "NOPE"])
    assert r["unknown_nets"] == ["NOPE"] and r["summary"]["coverage_complete"] is False
    for bad in ({"max_ratio": 0.5}, {"max_ratio": math.nan}, {"min_excess_mm": -1}, {"nets": []}, {"nets": "VCC"}):
        assert find(pcb, **bad)["status"] == "error"
    assert find(tmp_path / "missing.kicad_pcb")["status"] == "error"


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = board(tmp_path, *LOOP)
    before, mtime = pcb.read_bytes(), os.stat(pcb).st_mtime_ns
    find(pcb)
    assert pcb.read_bytes() == before and os.stat(pcb).st_mtime_ns == mtime


def test_kicad_demo_pic_programmer_checked_against_the_raw_tokens(kicad_demos_dir: Path) -> None:
    """Read from the install, never written. KiCad 10.0.7's demo (a baseline, not a target). /DATA-RB7 U1.5 (186.69, 116.84)
    to U6.7 (186.69, 123.19), raw tokens: B.Cu 2.54 + 3.5921 to the via disc at (192.405, 114.3) (the 0.635 stub lies inside
    it), F.Cu 8.89, B.Cu 5.715."""
    report = find(kicad_demos_dir / "pic_programmer" / "pic_programmer.kicad_pcb")
    s = report["summary"]
    assert (report["status"], s["connections_measured"], s["detours"], s["nets_not_measured"]) == ("findings", 117, 32, 3)
    [d] = [d for d in report["detours"] if d["pads"] == ["U1.5", "U6.7"]]
    assert d["straight_mm"] == pytest.approx(6.35, abs=1e-4)
    assert d["path_mm"] == pytest.approx(2.54 + 3.5921 + 8.89 + 5.715, abs=2e-4)
    assert [x["line"] for x in report["detours"]] == sorted([x["line"] for x in report["detours"]])


def test_the_shortest_path_wins_over_the_first_one_found(tmp_path: Path) -> None:
    # a long arc reaches R1.1 after 1.23 mm of track, before the 8.77 + 11.52 mm straight route does
    longer = (seg(*J1, 141, 85), arc((141, 85), (130, 70), R1))
    shorter = (seg(*J1, 141, 95), seg(141, 95, *R1))
    [d] = find(board(tmp_path, *longer, *shorter))["detours"]
    assert d["path_mm"] == pytest.approx(8.77 + math.dist((141, 95), R1), abs=1e-4)


def test_a_track_end_on_an_arc_interior_makes_it_incomplete(tmp_path: Path) -> None:
    # reviewer's repro: the arc's midpoint carries the start of a segment, a T junction on the arc
    parts = (seg(*J1, 141, 95), arc((141, 95), (144.25, 98.25), (147.5, 95)), seg(147.5, 95, *R1))
    assert find(board(tmp_path / "a", *parts))["status"] == "findings"
    report = find(board(tmp_path / "t", *parts, seg(144.25, 98.25, 144.25, 104)))
    assert report["status"] == "incomplete" and "arc" in report["incomplete_reasons"][0]
    # the same circle on the side the arc does not cover, and a point off the circle, are no junction
    assert find(board(tmp_path / "o", *parts, seg(144.25, 91.75, 144.25, 80)))["status"] == "findings"
    assert find(board(tmp_path / "f", *parts, seg(144.25, 98.5, 144.25, 104)))["status"] == "findings"


def test_the_piece_count_is_the_segments_and_arcs_on_the_path(tmp_path: Path) -> None:
    [d] = find(board(tmp_path, *LOOP))["detours"]
    assert d["pieces"] == 3 and "\tpieces 3\t" in d["line"]
    up = (seg(*J1, 141, 95), seg(141, 95, 147.5, 95, layer="B.Cu"), seg(147.5, 95, *R1), via(141, 95), via(147.5, 95))
    assert find(board(tmp_path / "v", *up))["detours"][0]["pieces"] == 3  # via joins are not pieces


def test_detours_are_capped_by_default_and_all_listed_with_detail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # issue 364: a board with more than 50 detours needs many pad pairs; the cap is lowered here, in the test only
    from boardproof import output_detail

    monkeypatch.setattr(output_detail, "FINDINGS_LIMIT", 0)
    pcb = board(tmp_path, *LOOP)
    short, full = find(pcb), find(pcb, detail=True)
    assert short["detours"] == [] and short["detours_truncated"] is True and short["detours_count"] == 1
    assert len(full["detours"]) == 1 and full["detours_truncated"] is False and "lines" not in full
