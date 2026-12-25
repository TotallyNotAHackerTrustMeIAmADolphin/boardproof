"""find_redundant_copper (src/boardproof/redundant_copper.py; GitHub issue 301).

Fixture: the ``simple_led`` board (VCC: J1.1 rect 1.7 x 1.7 at (141, 86.23), R1.1 roundrect 1.0 x 1.3 at (147.5, 85.5);
GND net 3) with hand-written track nodes added through the write layer.
"""

from __future__ import annotations

import os
import math
from pathlib import Path

import pytest
from tests.test_track_jogs import _N, arc, board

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
