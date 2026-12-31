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

from kicad_tools.sexp import parse_string

from boardproof import raw_geometry, redundant_copper, write_layer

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
    # the stub's far end (141.5, 86.23) also lies 0.056 mm off the long piece's body
    assert kinds(report) == ["dead_end_in_pad", "t_end"]
    [f] = [x for x in report["findings"] if x["kind"] == "dead_end_in_pad"]
    assert f["kind"] == "dead_end_in_pad" and f["net"] == "VCC" and f["layer"] == "F.Cu" and f["pad"] == "J1.1"
    assert f["free_end"] == [141.5, 86.23]
    assert all("uuid" not in x["line"] for x in report["findings"])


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
    assert kinds(report) == ["fully_covered", "t_end", "t_end"], report  # the covered piece's ends lie on the wide body
    f = [x for x in report["findings"] if x["kind"] == "fully_covered"][0]
    assert f["start"] == [143.0, 80.0] and f["end"] == [146.0, 80.0] and f["exposed_mm2"] < 0.003
    assert f["ends_joined"] == 2 and "\tends joined 2" in f["line"]
    [hang] = find(board(tmp_path / "h", seg(147, 80, 147.1, 80), seg(142, 80, 147, 80, width=0.5)))["findings"]
    assert hang["ends_joined"] == 1
    chain = find(board(tmp_path / "c", seg(143, 80, 146, 80), seg(142, 80, 144.5, 80, width=0.5),
                       seg(144.5, 80, 147, 80, width=0.5)))
    assert kinds(chain) == ["fully_covered", "t_end", "t_end"]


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
    assert kinds(report) == ["parallel_overlap", "t_end", "t_end"], report
    f = [x for x in report["findings"] if x["kind"] == "parallel_overlap"][0]
    assert f["overlap_mm"] == pytest.approx(5.0, abs=1e-4) and f["spacing_mm"] == pytest.approx(0.1, abs=1e-4)


def test_parallel_pieces_apart_short_overlap_or_other_net_are_not_listed(tmp_path: Path) -> None:
    assert find(board(tmp_path / "a", seg(142, 90, 148, 90), seg(143, 90.3, 150, 90.3)))["status"] == "none_found"
    assert find(board(tmp_path / "n", seg(142, 90, 148, 90), seg(143, 90.1, 150, 90.1, net=3)))["status"] == "none_found"
    # the overlapping ends lie on each other's bodies: two t_end findings, no parallel_overlap
    assert kinds(find(board(tmp_path / "s", seg(142, 90, 148, 90), seg(147.8, 90.1, 150, 90.1)))) == ["t_end", "t_end"]
    pcb = board(tmp_path / "p", seg(142, 90, 148, 90), seg(143, 90.1, 150, 90.1))
    assert kinds(find(pcb, min_overlap_mm=5.5)) == ["t_end", "t_end"]
    # 2 degrees apart: over the default 1.0 tolerance, listed at 3.0
    tilt = board(tmp_path / "d", seg(142, 90, 148, 90), seg(143, 90.05, 146, 90.1548))
    assert kinds(find(tilt)) == ["t_end"]
    assert kinds(find(tilt, parallel_tol_deg=3.0)) == ["parallel_overlap", "t_end"]
    # a corner (90 degrees) shares copper at the joint but is not parallel
    assert find(board(tmp_path / "c", seg(142, 90, 148, 90), seg(148, 90, 148, 95)))["status"] == "none_found"


def test_an_end_on_the_body_of_another_piece_with_no_node_is_a_t_end(tmp_path: Path) -> None:
    # abzweig.py port (issue 491): the vertical piece ends 0.1 mm beside the centreline of the 0.25 wide horizontal one
    report = find(board(tmp_path, seg(142, 80, 148, 80), seg(144, 80.1, 144, 85)))
    assert kinds(report) == ["t_end"], report
    f = report["findings"][0]
    assert f["end"] == [144.0, 85.0] and f["start"] == [144.0, 80.1] and f["t_end"] == [144.0, 80.1]
    assert f["piece_mm"] == pytest.approx(4.9) and f["to_hit_end_mm"] == pytest.approx(2.0)
    assert f["cross_mm"] == pytest.approx(0.1) and f["pad"] == "" and "\tt_end\t" in f["line"]
    assert report["summary"]["t_end"] == 1 and report["counts_by_kind"]["t_end"] == 1
    # exactly on the centreline is still a T without a node
    assert kinds(find(board(tmp_path / "c", seg(142, 80, 148, 80), seg(144, 80, 144, 85)))) == ["t_end"]


def test_no_t_end_with_a_node_a_via_a_wider_gap_another_net_or_layer(tmp_path: Path) -> None:
    body, stub = seg(142, 80, 148, 80), seg(144, 80.1, 144, 85)
    # a third piece ends there: a node of three ends
    assert find(board(tmp_path / "n", body, stub, seg(144, 80.1, 143, 79)))["status"] == "none_found"
    assert find(board(tmp_path / "v", body, stub, via(144, 80.1)))["status"] == "none_found"
    assert find(board(tmp_path / "g", body, seg(144, 80.2, 144, 85)))["status"] == "none_found"  # 0.2 off, body half width 0.125
    assert find(board(tmp_path / "o", body, seg(144, 80.1, 144, 85, net=3)))["status"] == "none_found"
    assert find(board(tmp_path / "l", body, seg(144, 80.1, 144, 85, layer="B.Cu")))["status"] == "none_found"
    # neither end is on the other piece's body: the stub's end (148.05, 80) is beyond the body's end (fraction above 1), the
    # body's end (148, 80) is at fraction 0 of the stub
    assert find(board(tmp_path / "e", body, seg(148.05, 80, 148.05, 85)))["status"] == "none_found"


def test_a_t_end_inside_a_pad_names_the_pad(tmp_path: Path) -> None:
    # J1.1 is a 1.7 x 1.7 rect at (141, 86.23); the stub's end (141.5, 86.2) lies about 0.026 mm off the long piece, inside the pad
    report = find(board(tmp_path, seg(*R1, *J1), seg(141.5, 86.2, 141.5, 88)))
    assert kinds(report) == ["t_end"], report
    [f] = report["findings"]
    assert f["pad"] == "J1.1" and f["t_end"] == [141.5, 86.2]


def test_an_end_on_two_bodies_reports_the_nearer_one(tmp_path: Path) -> None:
    # the stub's end (144, 80.06) is 0.06 off the horizontal body and 0.1 off the vertical one, both inside half width 0.125
    report = find(board(tmp_path, seg(142, 80, 148, 80), seg(144.1, 79, 144.1, 81), seg(144, 80.06, 144, 85)))
    # the vertical piece's end (144.1, 81) lies on the stub (144, 80.06) -> (144, 85), 0.1 mm off its centreline
    assert kinds(report) == ["t_end", "t_end"], report
    assert any(x["t_end"] == [144.1, 81.0] and "on (144.0000, 80.0600) -> (144.0000, 85.0000)" in x["line"] for x in report["findings"])
    [f] = [x for x in report["findings"] if x["t_end"] == [144.0, 80.06]]
    assert f["cross_mm"] == pytest.approx(0.06) and f["to_hit_end_mm"] == pytest.approx(2.0)


def test_a_zero_length_stub_on_a_body_is_listed_once(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(142, 80, 148, 80), seg(144, 80.1, 144, 80.1)))
    assert kinds(report) == ["t_end"], report


def _chamfer_pad(pcb: Path, ref: str, number: str) -> None:
    """Gives one pad a chamfer, which pad_covers does not prove (through the write layer, never a text edit)."""
    root = write_layer.load(pcb)
    for fp in (n for n in root.children if not n.is_atom and n.name == "footprint"):
        if raw_geometry.reference_of(fp) != ref:
            continue
        for pad in (c for c in fp.children if not c.is_atom and c.name == "pad" and str(c.values[0]) == number):
            pad.append(parse_string("(chamfer_ratio 0.2)"))
            pad.append(parse_string("(chamfer top_left)"))
    write_layer.save(root, pcb)


def test_a_t_end_at_a_pad_whose_outline_is_not_proven_makes_it_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(146, 85.5, 149, 85.5), seg(147.5, 85.5, 147.5, 88))
    assert find(pcb)["summary"]["coverage_complete"] is True
    _chamfer_pad(pcb, "R1", "1")
    report = find(pcb)
    assert report["summary"]["coverage_complete"] is False and "R1.1" in " ".join(report["incomplete_reasons"]), report
    assert report["status"] == "findings" and kinds(report) == ["t_end"], report


def test_a_short_piece_at_a_node_of_three_or_more_ends_is_listed(tmp_path: Path) -> None:
    node = (145, 80)
    report = find(board(tmp_path, seg(140, 80, *node), seg(*node, 145, 85), seg(*node, 145.2, 80.2)))
    assert kinds(report) == ["short_at_node"], report
    [f] = report["findings"]
    assert f["node"] == [145.0, 80.0] and f["node_ends"] == 3 and f["length_mm"] == pytest.approx(0.2828, abs=1e-4)
    assert report["summary"]["short_at_node"] == 1 and "\tshort_at_node\t" in f["line"]
    # two ends only is not a node
    assert find(board(tmp_path / "t", seg(140, 80, *node), seg(*node, 145.2, 80.2)))["status"] == "none_found"
    assert report["parameters"]["short_at_node_mm"] == 0.6


def test_the_short_piece_limit_is_strict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 145 -> 145.5 is exactly 0.5 in floating point, so the limit can be set to the piece's own length
    pieces = (seg(140, 80, 145, 80), seg(145, 80, 145, 85), seg(145, 80, 145.5, 80))
    monkeypatch.setattr(redundant_copper, "SHORT_AT_NODE_MM", 0.5)
    assert "short_at_node" not in kinds(find(board(tmp_path / "eq", *pieces)))
    monkeypatch.setattr(redundant_copper, "SHORT_AT_NODE_MM", 0.5001)
    assert "short_at_node" in kinds(find(board(tmp_path / "lt", *pieces)))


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
            s["t_end"], s["short_at_node"], s["nets_not_checked"]) == ("findings", 370, 1, 8, 0, 4, 0, 2), s
    # raw tokens: segment (84.455 90.17) -> (84.455 89.535), width 0.5, B.Cu, Net-(D1-K); C2 at (84.582 90.17), pad 1
    # roundrect 2.4 x 2.4 at (0 0) on *.Cu: both ends inside, the free end 0.127 mm off the pad centre
    [d] = [f for f in report["findings"] if f["kind"] == "dead_end_in_pad"]
    assert (d["net"], d["layer"], d["pad"], d["free_end"], d["end"]) == ("Net-(D1-K)", "B.Cu", "C2.1", [84.455, 90.17],
                                                                         [84.455, 89.535])


def test_a_piece_covered_only_by_two_others_together_is_found_beside_far_pieces(tmp_path: Path) -> None:
    # issue 877: the union takes the pieces whose boxes meet this one
    pcb = board(tmp_path, seg(140, 80, 144, 80), seg(139, 80, 142, 80, width=0.3), seg(142, 80, 145, 80, width=0.3),
                seg(160, 90, 170, 90), seg(140, 95, 150, 95))
    covered = [f for f in find(pcb, detail=True)["findings"] if f["kind"] == "fully_covered"]
    assert [(f["start"], f["end"]) for f in covered] == [([140.0, 80.0], [144.0, 80.0])]


def test_an_exactly_covered_piece_is_listed_at_an_exposed_limit_of_zero(tmp_path: Path) -> None:
    # issue 877: the union of the meeting pieces alone left 4e-15 mm2 of the sixth piece, the union of all leaves 0
    pieces = (((272.6, 100.6), (273.1, 101.1), 0.5), ((270.2, 100.6), (270.2, 101.6), 0.5), ((271.6, 101.6), (273.6, 103.6), 0.5),
              ((273.0, 101.2), (275.0, 103.2), 0.5), ((273.4, 101.2), (275.4, 101.2), 0.25), ((271.8, 101.8), (272.3, 102.3), 0.5),
              ((271.3, 103.3), (272.3, 104.3), 0.5), ((272.2, 103.2), (272.2, 105.2), 0.5), ((273.3, 103.6), (274.05, 103.6), 0.25),
              ((273.4, 103.7), (274.4, 103.7), 0.25), ((271.3, 103.8), (271.3, 104.8), 0.5))
    pcb = board(tmp_path, *(seg(*a, *b, width=w) for a, b, w in pieces))
    covered = [f["start"] for f in find(pcb, max_exposed_mm2=0, detail=True)["findings"] if f["kind"] == "fully_covered"]
    assert [271.8, 101.8] in covered


def test_an_area_near_a_rounding_step_is_taken_from_the_union_of_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # issue 877: with a doubt as wide as half a step every area is near one; none is near the limit
    import shapely.ops

    calls = []
    real = shapely.ops.unary_union
    monkeypatch.setattr(shapely.ops, "unary_union", lambda shapes: calls.append(1) or real(shapes))
    pcb = board(tmp_path, seg(140, 80, 144, 80), seg(160, 90, 170, 90))
    for doubt, unions in ((0.0, 2), (0.5e-4, 4)):
        calls.clear()
        monkeypatch.setattr(redundant_copper, "_AREA_DOUBT_MM2", doubt)
        find(pcb)
        assert len(calls) == unions
