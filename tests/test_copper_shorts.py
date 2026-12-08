"""find_copper_shorts (src/boardproof/copper_shorts.py; GitHub issue 409).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; Default clearance 0.2 mm; no zone). Pads: J1.1 VCC
rect 1.7 at (141, 86.23), J1.2 GND oval at (141, 88.77), R1.1 VCC roundrect 1.0 x 1.3 at (147.5, 85.5), R1.2 LED_ANODE
at (149.5, 85.5), D1.1 GND at (154.73, 87.5), D1.2 LED_ANODE at (157.27, 87.5). Track width 0.25, via size 0.6.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from boardproof import copper_shorts
from tests.test_track_jogs import arc, board, seg, via

RUNG1 = Path(__file__).resolve().parent / "fixtures" / "uw" / "r1krt" / "out" / "rung1_usbc_attiny1616.kicad_pcb"  # routed


def find(pcb: Path, **kw) -> dict:
    return copper_shorts.find_copper_shorts(pcb, **kw)


def test_a_track_onto_a_foreign_pad_and_a_via_on_a_foreign_pad_are_shorts(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(147.5, 80, 147.5, 85.5, net=3), via(141, 86.23, net=3)))
    assert report["status"] == "findings", report
    shorts = sorted((f["a"]["kind"], f["b"]["kind"], f["a"]["net"], f["b"]["net"]) for f in report["findings"])
    assert shorts == [("track", "pad", "GND", "VCC"), ("via", "pad", "GND", "VCC")]
    for f in report["findings"]:
        assert f["kind"] == "short" and f["gap_mm"] == 0.0 and f["layer"] in ("F.Cu", "B.Cu")
    track = next(f for f in report["findings"] if f["a"]["kind"] == "track")
    assert track["a"]["start"] == [147.5, 80.0] and track["a"]["end"] == [147.5, 85.5] and track["b"]["ref"] == "R1.1"
    assert "not a DRC" in report["note"] and "verify_board" in report["note"]


def test_a_clean_board_reports_none_found(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(141, 86.23, 147.5, 85.5)))
    assert report["status"] == "none_found", report
    assert report["findings"] == []


def test_a_foreign_track_closer_than_the_clearance_is_a_clearance_finding(tmp_path: Path) -> None:
    # edges 0.1 mm apart (centres 0.35, half widths 0.125 each)
    report = find(board(tmp_path, seg(160, 80, 170, 80), seg(160, 80.35, 170, 80.35, net=3)))
    [item] = report["findings"]
    assert item["kind"] == "clearance" and item["gap_mm"] == pytest.approx(0.1, abs=1e-6) and item["required_mm"] == 0.2


def test_tracks_at_the_clearance_or_on_other_layers_are_clean(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(160, 80, 170, 80), seg(160, 80.45, 170, 80.45, net=3), seg(160, 80, 170, 80, layer="B.Cu", net=2))
    assert find(pcb)["status"] == "none_found"


def test_an_arc_crossing_a_foreign_track_is_a_short(tmp_path: Path) -> None:
    report = find(board(tmp_path, arc((160, 80), (165, 75), (170, 80)), seg(165, 70, 165, 78, net=3)))
    [item] = report["findings"]
    assert item["kind"] == "short" and {item["a"]["kind"], item["b"]["kind"]} == {"arc", "track"}


def test_a_via_and_a_track_of_two_nets_overlap(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(160, 80, 170, 80, layer="B.Cu"), via(165, 80.2, net=3)))
    [item] = report["findings"]
    assert item["kind"] == "short" and item["layer"] == "B.Cu"


def test_an_unreadable_via_makes_the_result_incomplete_never_none_found(tmp_path: Path) -> None:
    bad = '(via (at 165 80) (drill 0.3) (layers "F.Cu" "B.Cu") (net 3) (uuid "00000000-0000-4000-8000-999999999999"))'
    report = find(board(tmp_path, bad))
    assert report["status"] == "incomplete" and report["unreadable"], report


def test_nets_filter_limits_the_moving_side(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(147.5, 80, 147.5, 85.5, net=3))
    assert find(pcb, nets=["LED_ANODE"])["status"] == "nothing_checked"  # no track of that net
    assert find(pcb, nets=["GND"])["status"] == "findings"
    assert find(pcb, nets=["NOPE"])["status"] == "incomplete"


def test_unconnected_estimate_counts_pad_clusters_and_is_marked_not_gate_evidence(tmp_path: Path) -> None:
    bare = find(board(tmp_path / "a"))["unconnected_estimate"]
    assert bare["total"] == 3 and bare["by_net"] == {"GND": 1, "LED_ANODE": 1, "VCC": 1}
    joined = find(board(tmp_path / "b", seg(141, 86.23, 147.5, 85.5)))["unconnected_estimate"]
    assert joined["total"] == 2 and "VCC" not in joined["by_net"]
    assert "not gate evidence" in joined["note"]


def test_a_clearance_above_the_search_margin_is_still_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(copper_shorts, "_clearance_reader", lambda _pcb: lambda _a, _b: (1.5, None))
    # centres 1.5 mm apart, edges 1.25 mm apart: below a 1.5 mm clearance and above the 1 mm search margin
    report = find(board(tmp_path, seg(160, 80, 170, 80), seg(160, 81.5, 170, 81.5, net=3)))
    [item] = report["findings"]
    assert item["kind"] == "clearance" and item["gap_mm"] == pytest.approx(1.25, abs=1e-6)


def test_a_custom_dru_clearance_makes_the_result_incomplete_whatever_the_distance(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(160, 80, 170, 80), seg(160, 81.5, 170, 81.5, net=3))  # edges 1.25 mm apart
    pcb.with_suffix(".kicad_dru").write_text("(version 1)\n(rule big (constraint clearance (min 2mm)))\n")  # test-local, P2
    report = find(pcb)
    assert report["status"] == "incomplete", report
    assert any("clearance is not resolved" in r for r in report["incomplete_reasons"])


TRAPEZOID_FP = ('(footprint "T:Trap" (layer "F.Cu") (uuid "00000000-0000-4000-8000-777777777777") (at 165 90) '
                '(property "Reference" "U9" (at 0 0) (layer "F.SilkS")) '
                '(pad "1" smd trapezoid (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "LED_ANODE") '
                '(uuid "00000000-0000-4000-8000-777777777778")))')


def test_an_unproven_pad_outline_alone_makes_the_result_incomplete(tmp_path: Path) -> None:
    report = find(board(tmp_path, TRAPEZOID_FP, seg(160, 91, 170, 91, net=3)))  # track edge 0.375 mm from the pad box
    assert report["status"] == "incomplete", report
    assert report["incomplete_reasons"] == ["1 item(s) lie near a pad whose outline is not proven (see unproven)"]
    assert report["unproven"] and "pad U9.1" in report["unproven"][0]


def test_a_net_with_only_pads_widens_the_search_on_a_board_without_a_net_table(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # KiCad 10 writes no net table and names every net inline; pads here carry their names, the track (net "VCC")
    monkeypatch.setattr(copper_shorts.raw_geometry, "net_table", lambda _root: {})
    monkeypatch.setattr(copper_shorts, "_clearance_reader",
                        lambda _pcb: lambda a, b: (2.0 if "GND" in (a, b) else 0.2, None))
    track = ('(segment (start 151 85) (end 160 85) (width 0.25) (layer "F.Cu") (net "VCC") '
             '(uuid "00000000-0000-4000-8000-666666666666"))')
    report = find(board(tmp_path, track))
    assert report["parameters"]["search_margin_mm"] == 2.0, report["parameters"]
    [item] = report["findings"]
    assert item["kind"] == "clearance" and item["b"]["ref"] == "D1.1"
    assert item["gap_mm"] == pytest.approx(1.475, abs=1e-6)


def test_an_unreadable_item_beside_a_readable_track_makes_the_result_incomplete(tmp_path: Path) -> None:
    bad = '(via (at 165 80) (drill 0.3) (layers "F.Cu" "B.Cu") (net 3) (uuid "00000000-0000-4000-8000-999999999998"))'
    report = find(board(tmp_path, seg(140, 70, 145, 70), bad))
    assert report["status"] == "incomplete" and len(report["unreadable"]) == 1, report


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(147.5, 80, 147.5, 85.5, net=3))
    before = pcb.read_bytes()
    find(pcb)
    assert pcb.read_bytes() == before


def test_runtime_on_the_rung1_board_is_reported() -> None:
    if not RUNG1.is_file():
        pytest.skip("rung-1 board not in this tree")
    t0 = time.perf_counter()
    report = find(RUNG1)
    took = time.perf_counter() - t0
    print(f"find_copper_shorts on rung-1: {took:.2f} s, status {report['status']}, findings {report['findings_count']}")
    # pinned: U1 and U2 pad outlines are not proven, so the check is incomplete and names them
    assert report["status"] == "incomplete" and report["unproven"], report["incomplete_reasons"]
    assert {u.split(" near pad ")[1].split(".")[0] for u in report["unproven"]} == {"U1", "U2"}
    assert took < 30


def _fp(pad_extra: str = "", fp_extra: str = "") -> str:
    return ('(footprint "T:Sq" (layer "F.Cu") (uuid "00000000-0000-4000-8000-555555555555") (at 165 90) ' + fp_extra
            + '(property "Reference" "U8" (at 0 0) (layer "F.SilkS")) '
            '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "LED_ANODE") ' + pad_extra
            + '(uuid "00000000-0000-4000-8000-555555555556")))')


@pytest.mark.parametrize("where", ["pad", "footprint"])
def test_a_local_clearance_on_a_pad_or_footprint_makes_the_result_incomplete(tmp_path: Path, where: str) -> None:
    extra = {"pad": ("(clearance 0.6) ", ""), "footprint": ("", "(clearance 0.6) ")}[where]
    # track edge 0.3 mm below the pad edge: clean for the 0.2 mm net class, a violation of the 0.6 mm local clearance
    report = find(board(tmp_path, _fp(*extra), seg(160, 90.925, 170, 90.925, net=3)))
    assert report["status"] == "incomplete", report
    assert any("local clearance" in r and "U8.1" in r for r in report["incomplete_reasons"]), report
    assert find(board(tmp_path / "b", _fp(), seg(160, 90.925, 170, 90.925, net=3)))["status"] == "none_found"


def test_an_incomplete_reason_wins_over_nothing_checked(tmp_path: Path) -> None:
    # no LED_ANODE track; the foreign GND track is measured against U8.1, whose local clearance is not read
    pcb = board(tmp_path, _fp("(clearance 0.6) "), seg(160, 90.925, 170, 90.925, net=3))
    report = find(pcb, nets=["LED_ANODE"])
    assert report["status"] == "incomplete", report


def test_a_board_without_tracks_arcs_or_vias_is_nothing_checked(tmp_path: Path) -> None:
    assert find(board(tmp_path))["status"] == "nothing_checked"


def test_a_listed_short_wins_over_nothing_checked(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(149.5, 80, 149.5, 85.5, net=3)), nets=["LED_ANODE"])  # GND onto R1.2
    assert report["status"] == "findings" and report["findings_count"] == 1, report


def test_a_via_padstack_with_per_layer_sizes_is_unreadable(tmp_path: Path) -> None:
    v = ('(via (at 165 80) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (padstack (mode front_inner_back) '
         '(layer "Inner" (size 1.2)) (layer "B.Cu" (size 2))) (net 3) (uuid "00000000-0000-4000-8000-444444444444"))')
    report = find(board(tmp_path, v))
    assert report["status"] == "incomplete" and "padstack" in report["unreadable"][0], report
