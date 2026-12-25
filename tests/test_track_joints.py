"""The counts of issue 690 (src/boardproof/track_joints.py): ``all_joints`` of find_track_width_changes and ``net_counts`` of
report_board_tidiness. Boards as in tests/test_track_width_changes.py; every expected figure follows from the coordinates given here."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from tests.test_board_tidiness import part
from tests.test_track_jogs import arc, board, via
from tests.test_track_width_changes import STEP, seg

from boardproof import board_tidiness, track_width_changes


def widths(pcb: Path, **kw) -> dict:
    """The new field; everything else in the answer is what a call without the option gives."""
    more = track_width_changes.find_track_width_changes(pcb, all_joints=True, **kw)
    found = more.pop("all_joints")
    assert more == track_width_changes.find_track_width_changes(pcb, **kw)
    return found


def rows(found: dict) -> list[tuple]:
    return [(r["kind"], r["layers"], r["at"], r["widths_mm"]) for r in found["changes"]]


def counts(pcb: Path, **kw) -> dict:
    out = board_tidiness.report_board_tidiness(pcb, checks=[], net_counts=True, **kw)
    assert out["status"] == "incomplete" and out["findings_count"] == 0 and len(out["checks_left_out"]) == len(board_tidiness.CHECKS)
    return out["net_counts"]


def of_net(found: dict, net: str = "VCC") -> dict:
    return next(r for r in found["nets"] if r["net"] == net)


# --- width changes ---


def test_a_change_at_a_bend_and_a_branch_is_listed_and_a_straight_one_stays_a_finding(tmp_path: Path) -> None:
    bend = (seg(140, 90, 145, 90, 0.25), seg(145, 90, 145, 95, 0.45))
    tee = (seg(160, 80, 170, 80, 0.3), seg(165, 80, 165, 85, 0.2))  # an end on the body of another piece
    star = (seg(160, 90, 165, 90, 0.3), seg(165, 90, 170, 90, 0.3), seg(165, 90, 165, 95, 0.5))
    found = widths(board(tmp_path, *STEP, *bend, *tee, *star))
    assert rows(found) == [("bend", ["F.Cu"], [145.0, 90.0], [0.25, 0.45]), ("branch", ["F.Cu"], [165.0, 80.0], [0.2, 0.3]),
                           ("branch", ["F.Cu"], [165.0, 90.0], [0.3, 0.5])]
    assert found["counts_by_kind"] == {"bend": 1, "branch": 2} and found["changes"][0]["line"] == "VCC\tF.Cu\tbend\t(145.0000, 90.0000)\twidths 0.2500 / 0.4500 mm"


def test_a_change_across_a_via_is_seen_on_all_layers_and_away_from_its_centre(tmp_path: Path) -> None:
    pcb = board(tmp_path, via(145, 80), seg(140, 80, 144.8, 80, 0.25), seg(145, 80, 150, 80, 0.4, layer="B.Cu"),
                via(145, 90), seg(140, 90, 150, 90, 0.25), seg(145, 90, 145, 95, 0.4, layer="B.Cu"),  # the first piece passes over it
                via(160, 80), seg(155, 80, 160, 80, 0.25), seg(160, 80, 165, 80, 0.25, layer="B.Cu"))
    assert rows(widths(pcb)) == [("via", ["B.Cu", "F.Cu"], [145.0, 80.0], [0.25, 0.4]), ("via", ["B.Cu", "F.Cu"], [145.0, 90.0], [0.25, 0.4])]


def _pad(net: int, x: float, y: float) -> str:
    return part("P1", x, y, pads=((0, 0),)).replace('(layers "F.Cu") ', f'(layers "F.Cu") (net {net} "{ {1: "VCC", 3: "GND"}[net] }") ', 1)


def test_a_change_across_a_pad_names_the_pad_and_a_via_in_it_is_the_same_place(tmp_path: Path) -> None:
    pcb = board(tmp_path, _pad(1, 145, 80), seg(140, 80, 144.8, 80, 0.25), seg(145.2, 80, 150, 80, 0.4), via(145, 80), seg(145, 80, 145, 85, 0.6, layer="B.Cu"))
    [row] = widths(pcb)["changes"]
    assert (row["kind"], row["pad"], row["at"], row["widths_mm"], row["layers"]) == ("pad", "P1.1", [145.0, 80.0], [0.25, 0.4, 0.6], ["B.Cu", "F.Cu"])


def test_a_straight_joint_beside_the_centre_of_a_via_is_listed_once(tmp_path: Path) -> None:
    pcb = board(tmp_path, *STEP, via(145.1, 80))
    assert track_width_changes.find_track_width_changes(pcb)["findings_count"] == 1 and widths(pcb)["changes"] == []


def test_two_widths_at_a_via_of_one_layer_give_one_row(tmp_path: Path) -> None:
    found = widths(board(tmp_path, via(145, 80), seg(140, 80, 145, 80, 0.25), seg(145, 80, 145, 85, 0.4)))
    assert rows(found) == [("via", ["F.Cu"], [145.0, 80.0], [0.25, 0.4])]


def test_a_third_width_over_the_via_beside_a_straight_joint_is_listed(tmp_path: Path) -> None:
    found = widths(board(tmp_path, *STEP, via(145.1, 80), seg(140, 82, 150, 78.04, 0.6, layer="B.Cu")))  # passes over the via without an end
    assert rows(found) == [("via", ["B.Cu", "F.Cu"], [145.1, 80.0], [0.25, 0.45, 0.6])]


def test_a_via_centred_in_a_pad_is_one_place_without_a_shared_end(tmp_path: Path) -> None:
    pcb = board(tmp_path, _pad(1, 145, 80), via(145, 80), seg(140, 80, 144.65, 80, 0.25), seg(145, 80, 145, 85, 0.6, layer="B.Cu"))
    assert rows(widths(pcb)) == [("pad", ["B.Cu", "F.Cu"], [145.0, 80.0], [0.25, 0.6])]


def test_a_body_that_passes_an_end_on_a_long_pad_belongs_to_it(tmp_path: Path) -> None:
    pad = _pad(1, 145, 80).replace("(size 0.8 0.9)", "(size 4 0.4)")
    pcb = board(tmp_path, pad, seg(145.9, 79.1, 147.9, 81.1, 0.25), seg(146.9, 80.1, 146.9, 85, 0.4))  # nearest to the centre it is off the pad
    assert rows(widths(pcb)) == [("pad", ["F.Cu"], [145.0, 80.0], [0.25, 0.4])]


def test_widths_that_differ_by_nanometres_keep_their_own_length(tmp_path: Path) -> None:
    [net] = widths(board(tmp_path, seg(140, 80, 145, 80, 1.016), seg(140, 90, 147, 90, 1.016002)))["nets"]
    assert net["length_mm_by_width"] == {"1.016": 5.0, "1.016002": 7.0} and net["widths"] == 2


def test_a_crossing_without_an_end_is_named_as_not_counted(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, 0.25), seg(145, 75, 145, 85, 0.4))
    assert widths(pcb)["changes"] == [] and any("cross" in t for t in widths(pcb)["not_counted"])
    assert counts(pcb)["total"]["branches"] == 0 and any("cross" in t for t in counts(pcb)["not_counted"])


def test_the_length_per_width_holds_arcs_and_a_change_at_an_arc_end_is_listed(tmp_path: Path) -> None:
    s = math.sqrt(0.5) * 2
    quarter = arc((145, 80), (145 + s, 82 - s), (147, 82))  # radius 2 round (145, 82), width 0.25
    found = widths(board(tmp_path, seg(140, 80, 145, 80, 0.4), quarter, seg(150, 90, 153, 94, 0.4), seg(150, 95, 151, 95, 0.4, net=3)))
    assert rows(found) == [("arc", ["F.Cu"], [145.0, 80.0], [0.25, 0.4])]
    assert found["nets"][0] == {"net": "VCC", "segments": 2, "arcs": 1, "widths": 2, "length_mm_by_width": {"0.25": round(math.pi, 4), "0.4": 10.0}}
    assert found["nets"][1]["length_mm_by_width"] == {"0.4": 1.0} and found["nets_with_several_widths"] == 1 and found["incomplete_reasons"] == []


def test_the_net_filter_and_what_cannot_be_read_hold_for_the_new_field_too(tmp_path: Path) -> None:
    nowidth = '(segment (start 140 80) (end 145 80) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-0000000fffff"))'
    found = widths(board(tmp_path, nowidth, seg(140, 90, 145, 90, 0.2), seg(140, 95, 145, 95, 0.2, net=3)), nets=["GND"])
    assert [n["net"] for n in found["nets"]] == ["GND"]
    assert found["not_read_count"] == 1 and "0000000fffff" in found["not_read"][0] and "1 track(s)" in found["incomplete_reasons"][0]


def test_a_pad_of_an_unproven_outline_is_named(tmp_path: Path) -> None:
    pad = _pad(1, 145, 80).replace("smd rect", "smd trapezoid")
    found = widths(board(tmp_path, pad, seg(140, 80, 145, 80, 0.25), seg(145, 80, 150, 80, 0.4)))
    assert rows(found) == [("straight", ["F.Cu"], [145.0, 80.0], [0.25, 0.4])] and "2 track piece(s)" in found["incomplete_reasons"][0]


def test_all_joints_must_be_a_boolean(tmp_path: Path) -> None:
    assert track_width_changes.find_track_width_changes(board(tmp_path), all_joints="yes")["status"] == "error"


# --- counts per net ---


def test_bends_sharp_bends_and_short_steps_are_counted_with_their_places(tmp_path: Path) -> None:
    # 45 degrees twice round a step of 0.5 * sqrt(2) mm, then a right angle, then an acute one back
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145, 80, 145.5, 80.5), seg(145.5, 80.5, 150, 80.5), seg(150, 80.5, 150, 85), seg(150, 85, 148, 81))
    found = counts(pcb)
    assert {k: v for k, v in of_net(found).items() if v} == {"net": "VCC", "segments": 5, "bends": 4, "bends_90_or_less": 2, "short_steps": 1}
    assert [(r["at"], r["angle_deg"]) for r in found["bends_90_or_less"]] == [([150.0, 80.5], 90.0), ([150.0, 85.0], 26.57)]
    assert found["short_steps"] == [{"net": "VCC", "layer": "F.Cu", "from": [145.0, 80.0], "to": [145.5, 80.5], "length_mm": 0.7071}]
    assert found["status"] == "listed" and found["total"] == {k: v for k, v in of_net(found).items() if k != "net"}
    assert counts(pcb, short_step_max_mm=0.7)["short_steps_count"] == 0


def test_a_piece_of_exactly_the_limit_and_one_with_a_free_end_are_no_short_step(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145, 80, 145, 81), seg(145, 81, 150, 81), seg(150, 81, 150.3, 81.3))
    found = of_net(counts(pcb))
    assert found["short_steps"] == 0 and found["bends"] == 3 and of_net(counts(pcb, short_step_max_mm=1.01))["short_steps"] == 1


def test_a_miss_is_no_joint_and_a_tiny_step_is_two_bends(tmp_path: Path) -> None:
    miss = board(tmp_path, seg(140, 80, 145, 80, 0.25), seg(145.001, 80, 145.5, 85, 0.4))
    assert {k: v for k, v in counts(miss)["total"].items() if v} == {"segments": 2} and widths(miss)["changes"] == []
    step = board(tmp_path / "s", seg(140, 80, 145, 80), seg(145, 80, 145.001, 80.001), seg(145.001, 80.001, 150, 80.001))
    assert {k: v for k, v in counts(step)["total"].items() if v} == {"segments": 3, "bends": 2, "short_steps": 1}


def test_ends_a_nanometre_apart_are_one_point_wherever_they_lie(tmp_path: Path) -> None:
    for i, x in enumerate((145.000049, 145.00005, 145.0001)):
        pcb = board(tmp_path / str(i), seg(140, 80, x, 80), seg(round(x + 1e-6, 6), 80, 145, 85))
        assert {k: v for k, v in counts(pcb)["total"].items() if v} == {"segments": 2, "bends": 1, "bends_90_or_less": 1}, x


def test_doubled_tracks_are_no_bends(tmp_path: Path) -> None:
    found = counts(board(tmp_path, seg(140, 80, 140.5, 80), seg(140.5, 80, 140, 80)))["total"]
    assert {k: v for k, v in found.items() if v} == {"segments": 2, "doubled_ends": 2}


def test_a_branch_a_via_an_arc_and_a_piece_without_length_are_counted_apart(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(145, 80, 145, 85), seg(145, 85, 150, 85), via(145, 85),  # a branch and a bend on a via
                seg(160, 80, 165, 80), arc((165, 80), (166.414214, 80.585786), (167, 82)), seg(170, 80, 175, 80), seg(175, 80, 175, 80))
    found = of_net(counts(pcb))
    assert found == {"net": "VCC", "segments": 6, "arcs": 1, "vias": 1, "bends": 1, "bends_90_or_less": 1, "short_steps": 0, "branches": 1, "arc_joints": 1, "doubled_ends": 0, "zero_length": 1}


def test_a_straight_joint_is_no_bend_and_other_nets_and_layers_do_not_meet(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145, 80, 150, 80.02), seg(140, 90, 145, 90), seg(145, 90, 145, 95, net=3), seg(145, 90, 145, 85, layer="B.Cu"))
    assert counts(pcb)["total"]["bends"] == 0 and counts(pcb)["total"]["segments"] == 5


def test_an_item_that_cannot_be_read_makes_the_counts_incomplete(tmp_path: Path) -> None:
    found = counts(board(tmp_path, seg(140, 80, 145, 80, layer="In9.Cu")))
    assert found["status"] == "incomplete" and found["not_read_count"] == 1 and found["total"]["segments"] == 0
    assert counts(board(tmp_path / "e"))["status"] == "nothing_checked"


def test_the_checks_answer_the_same_beside_the_counts_and_the_size_cap_holds(tmp_path: Path) -> None:
    zigzag = [seg(140 + i * 0.5, 80 + (i % 2) * 0.5, 140.5 + i * 0.5, 80 + ((i + 1) % 2) * 0.5) for i in range(60)]
    pcb = board(tmp_path, *zigzag)
    ask = ["mini_diagonals", "part_rows"]
    plain, more = (board_tidiness.report_board_tidiness(pcb, ask, **kw) for kw in ({}, {"net_counts": True}))
    found = more.pop("net_counts")
    assert plain == more and found["bends_90_or_less_count"] == 59 and found["bends_90_or_less_truncated"] is True and len(found["bends_90_or_less"]) == 3
    assert len(json.dumps({**more, "net_counts": found}, indent=2)) <= board_tidiness.SIZE_CAP_BYTES
    assert len(counts(pcb, detail=True)["short_steps"]) == 58


@pytest.mark.parametrize("kw", [{"checks": []}, {"net_counts": 1}, {"short_step_max_mm": 0}, {"short_step_max_mm": True}])
def test_bad_parameters_are_refused(tmp_path: Path, kw: dict) -> None:
    assert board_tidiness.report_board_tidiness(board(tmp_path), **kw)["status"] == "error"


@pytest.mark.parametrize("x", [1.0, 33.3, 140.0, 145.0, 150.1, 299.7])
def test_the_limits_hold_wherever_the_piece_lies(x: float) -> None:
    """KiCad stores whole nanometres, so a distance of exactly the limit is a real value (review round 2)."""
    from boardproof import track_joints as tj

    def met(gap: float) -> int:
        return len(tj._points([((x, 80.0), (0, 1)), ((round(x + gap, 6), 80.0), (1, 0))]))

    assert (met(0.0001), met(0.000101)) == (1, 2) and tj._same_point((x, 80.0), (round(x + 0.0001, 6), 80.0))
    lines = [tj.Piece("segment", "N", "F.Cu", [(x, 70.0), (x, 90.0)], 0.2, 20.0)]
    for off, kinds in ((0.002, ["branch"]), (0.002001, ["end"])):  # an end beside the body
        tracks = tj.Tracks([*lines, tj.Piece("segment", "N", "F.Cu", [(round(x + off, 6), 80.0), (x + 5, 80.0)], 0.2, 5.0)], [], [], {}, [])
        assert [tj.kind_of(tracks, j) for j in tj.joints(tracks) if j.at[1] == 80.0 and j.at[0] < x + 1] == kinds
    assert tj._different([round(x + 0.000001, 6), x]) == [x, round(x + 0.000001, 6)] and tj._different([x, x]) == [x]


def test_the_line_shows_widths_a_nanometre_apart(tmp_path: Path) -> None:
    [row] = widths(board(tmp_path, seg(140, 90, 145, 90, 1.016), seg(145, 90, 145, 95, 1.016001)))["changes"]
    assert row["line"].endswith("widths 1.0160 / 1.016001 mm")


@pytest.mark.parametrize("x", [1.0, 33.3, 145.0, 150.1, 299.7])
def test_an_end_on_the_rim_of_a_via_is_on_it_wherever_it_lies(x: float) -> None:
    from boardproof import track_joints as tj
    from boardproof.board_routing_view import _Copper, _disc

    rim = _Copper("via", "N", (x, 80.0), {"F.Cu": _disc((x, 80.0), 0.6)}, set(), [], set(), True)
    assert [tj._on_via(rim, "F.Cu", (round(x + r, 6), 80.0)) for r in (0.3, 0.300001)] == [True, False]
