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
    # issue 538: a zone that stays away from the net's copper no longer blocks it, so this one is laid over the loop
    z = find(board(tmp_path / "z", *LOOP, zone.replace("(xy 100 100) (xy 110 100) (xy 110 110)", "(xy 143 93) (xy 145 93) (xy 145 97)")))
    assert z["status"] == "incomplete" and z["detours"] == [] and "zone" in z["incomplete_reasons"][0]
    alone = find(board(tmp_path / "za", *DIRECT, zone.replace('(net 1) (net_name "VCC")', '(net 3) (net_name "GND")')))
    assert alone["status"] == "incomplete" and "GND" in alone["incomplete_reasons"][0]
    # issue 538: a T junction on the centreline is split and the net is measured
    t = find(board(tmp_path / "t", *LOOP, seg(144, 95, 144, 100)))
    assert t["status"] == "findings" and t["detours"][0]["path_mm"] == pytest.approx(LOOP_LEN, abs=1e-4)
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


def test_a_track_end_on_an_arc_interior_splits_the_arc(tmp_path: Path) -> None:
    # reviewer's repro: the arc's midpoint carries the start of a segment, a T junction on the arc
    parts = (seg(*J1, 141, 95), arc((141, 95), (144.25, 98.25), (147.5, 95)), seg(147.5, 95, *R1))
    assert find(board(tmp_path / "a", *parts))["status"] == "findings"
    report = find(board(tmp_path / "t", *parts, seg(144.25, 98.25, 144.25, 104)))
    assert report["status"] == "findings" and report["summary"]["coverage_complete"] is True  # issue 538: measured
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


def test_a_path_through_a_t_junction_has_the_exact_length_and_counts_a_split_track_once(tmp_path: Path) -> None:
    [d] = find(board(tmp_path, seg(*J1, 141, 95), seg(141, 95, 150, 95), seg(147.5, 95, *R1)))["detours"]
    assert d["path_mm"] == pytest.approx(LOOP_LEN, abs=1e-4) and d["pieces"] == 3
    # two branches cut one track in three: still one piece
    cut = (seg(*J1, 141, 95), seg(141, 95, 150, 95), seg(147.5, 95, *R1), seg(143, 95, 143, 99))
    assert find(board(tmp_path / "two", *cut))["detours"][0]["pieces"] == 3


def test_a_t_junction_on_an_arc_counts_the_arc_up_to_it(tmp_path: Path) -> None:
    # half circle of radius 3.25 round (144.25, 95); the branch leaves at its middle
    parts = (seg(*J1, 141, 95), arc((141, 95), (144.25, 98.25), (147.5, 95)), seg(144.25, 98.25, *R1))
    [d] = find(board(tmp_path, *parts), max_ratio=1.0)["detours"]
    assert d["path_mm"] == pytest.approx(8.77 + 3.25 * math.pi / 2 + math.dist((144.25, 98.25), R1), abs=1e-3)


def test_a_via_or_a_pad_in_the_middle_of_a_track_joins_it(tmp_path: Path) -> None:
    parts = (seg(*J1, 141, 95), seg(141, 95, 150, 95), seg(147.5, 95, 147.5, 90, layer="B.Cu"), seg(147.5, 90, *R1),
             via(147.5, 95), via(147.5, 90))
    [d] = find(board(tmp_path / "via", *parts))["detours"]
    assert d["path_mm"] == pytest.approx(LOOP_LEN, abs=1e-4)
    through = (seg(*J1, 141, 95), seg(141, 95, 147.5, 95), seg(147.5, 95, 147.5, 80))  # runs over R1.1
    [d] = find(board(tmp_path / "pad", *through))["detours"]
    assert d["pads"] == ["J1.1", "R1.1"] and d["path_mm"] == pytest.approx(LOOP_LEN, abs=1e-4)


def test_a_free_end_that_touches_off_the_centreline_and_shortens_nothing_leaves_the_figure(tmp_path: Path) -> None:
    report = find(board(tmp_path, *LOOP, seg(144, 95.1, 144, 100)))
    assert report["status"] == "findings" and report["summary"]["coverage_complete"] is True, report


def test_a_zone_that_does_not_reach_the_net_leaves_it_measured(tmp_path: Path) -> None:
    zone = ('(zone (net 1) (net_name "VCC") (layer "F.Cu") (uuid "00000000-0000-4000-8000-000000090001") '
            '(polygon (pts (xy 100 100) (xy 110 100) (xy 110 110))) (filled_polygon (layer "F.Cu") (pts (xy 101 101) (xy 109 101) (xy 109 109))))')
    assert find(board(tmp_path / "far", *LOOP, zone))["status"] == "findings"
    # the stored fill reaches the loop though the outline does not
    stale = zone.replace("(xy 101 101) (xy 109 101) (xy 109 109)", "(xy 143 94) (xy 145 94) (xy 145 96)")
    assert find(board(tmp_path / "fill", *LOOP, stale))["status"] == "incomplete"
    other_layer = zone.replace('"F.Cu"', '"B.Cu"').replace("(xy 100 100) (xy 110 100) (xy 110 110)", "(xy 143.5 80) (xy 150 80) (xy 150 99)")  # clear of the through-hole J1
    assert find(board(tmp_path / "back", *LOOP, other_layer))["status"] == "findings"


def test_unmeasured_nets_are_grouped_by_reason_with_one_line_each(tmp_path: Path) -> None:
    zone = ('(zone (net 3) (net_name "GND") (layer "F.Cu") (uuid "00000000-0000-4000-8000-000000090001") '
            '(polygon (pts (xy 100 100) (xy 110 100) (xy 110 110))))')
    report = find(board(tmp_path, *CONTACTS["two_tracks_crossing_without_a_joint"], zone))
    groups = {g["reason"]: g for g in report["not_measured"]}
    assert len(groups) == 2 and report["summary"]["nets_not_measured"] == report["summary"]["nets_measured_in_part"] == 1
    assert sorted(g["lines"][0].split(":")[0] for g in groups.values()) == ["GND", "VCC"]


# review 1: contact of the net's own copper that the graph does not join makes the net unmeasured
CONTACTS = {
    "a_track_beside_the_inside_of_an_arc": (seg(*J1, 141, 90), arc((141, 90), (144, 92), (147, 90)), seg(147, 90, 146, 87),
                                            seg(146, 87, 146, 78), seg(146, 78, 147.5, 78), seg(147.5, 78, *R1),
                                            seg(*R1, 147.5, 92.1), seg(147.5, 92.1, 142, 92.1)),
    "a_pad_corner_clipped_within_the_pad_size": (seg(*J1, 141.4, 87.58), seg(141.4, 87.58, 142.3, 86.08),
                                                 seg(142.3, 86.08, 144, 83.5), seg(144, 83.5, *R1)),
    "a_track_crossing_a_pad_beside_its_centre": (*LOOP, seg(141.4, 87.58, 142.3, 86.08), seg(142.3, 86.08, *R1)),
    "an_off_centre_overlap_at_shared_ends": (*LOOP, seg(*J1, 144, 86.23), seg(144, 86.23, 144, 85), seg(144, 86.33, 147.5, 86.33),
                                             seg(147.5, 86.33, *R1), seg(144, 86.33, 144, 87)),
    "two_tracks_crossing_without_a_joint": (*LOOP, seg(*J1, 141, 90), seg(141, 90, 146, 90), seg(144, 88, 144, 95),
                                           seg(144, 88, *R1)),
}


@pytest.mark.parametrize("case", sorted(CONTACTS))
def test_contact_that_no_joint_states_is_not_measured(tmp_path: Path, case: str) -> None:
    report = find(board(tmp_path, *CONTACTS[case]))
    assert report["status"] == "incomplete" and report["detours"] == [] and report["summary"]["coverage_complete"] is False, report


def _zone_at(*points: tuple[float, float]) -> str:
    pts = " ".join(f"(xy {x} {y})" for x, y in points)
    return f'(zone (net 1) (net_name "VCC") (layer "F.Cu") (uuid "00000000-0000-4000-8000-000000090001") (polygon (pts {pts})))'


def test_a_zone_that_reaches_only_a_pad_or_only_an_arc_bulge_blocks_the_net(tmp_path: Path) -> None:
    pad_only = _zone_at((148.2, 83), (150, 83), (150, 85))  # reaches R1.1 by its pad alone
    assert find(board(tmp_path / "pad", *LOOP, pad_only))["status"] == "incomplete"
    parts = (seg(*J1, 141, 95), arc((141, 95), (144.25, 98.25), (147.5, 95)), seg(147.5, 95, *R1))
    bulge = _zone_at((144, 99), (145, 99), (145, 100))  # beyond the ends of the arc, at its bulge
    assert find(board(tmp_path / "arc", *parts, bulge))["status"] == "incomplete"


def test_a_track_without_a_width_is_not_measured(tmp_path: Path) -> None:
    bare = seg(144, 95, 144, 99).replace("(width 0.25) ", "")
    report = find(board(tmp_path, *LOOP, bare))
    assert report["status"] == "incomplete" and "width" in report["incomplete_reasons"][0]


def test_a_via_ring_that_may_be_gone_in_mid_track_is_not_measured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof import raw_geometry

    monkeypatch.setattr(raw_geometry, "unsure_rings", lambda *_a: {"F.Cu"})
    report = find(board(tmp_path, *LOOP, via(144, 95)))
    assert report["status"] == "incomplete" and "crosses the via" in report["incomplete_reasons"][0]


def test_an_unproven_pad_beside_a_mid_track_is_not_measured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof import raw_geometry

    real = raw_geometry.pad_covers
    ends = {J1, R1, (141, 95), (147.5, 95), (147.5, 80)}
    monkeypatch.setattr(raw_geometry, "pad_covers", lambda pad, layer, q: real(pad, layer, q) if q in ends else None)
    report = find(board(tmp_path, seg(*J1, 141, 95), seg(141, 95, 147.5, 95), seg(147.5, 95, 147.5, 80)))
    assert report["status"] == "incomplete" and "beside a track" in report["incomplete_reasons"][0]


def test_a_contact_leaves_out_only_the_connections_it_could_shorten(tmp_path: Path) -> None:
    # R1.1 is reached twice from J1.1 by nothing but the loop; a hairpin far out on a branch shortens no pad connection
    hairpin = (seg(144, 95, 144, 99), seg(144, 99, 148, 99), seg(148, 99, 148, 99.1), seg(148, 99.1, 144.5, 99.1))
    report = find(board(tmp_path, *LOOP, *hairpin))
    assert report["status"] == "findings" and report["summary"]["coverage_complete"] is True, report
    crossed = find(board(tmp_path / "cross", *CONTACTS["two_tracks_crossing_without_a_joint"]))
    assert crossed["summary"]["connections_not_measured_of_partly_measured_nets"] == 1
    assert crossed["incomplete_reasons"][0].startswith("net not measured in full: VCC")
