"""report_sense_pairs (src/boardproof/sense_pairs.py; GitHub issue 309).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; copper F.Cu and B.Cu) plus hand-written
``(segment ...)``, ``(arc ...)`` and ``(via ...)`` nodes added through the write layer, as in tests/test_critical_nets.py.
"""

from __future__ import annotations

import math
from pathlib import Path

from kicad_tools.sexp import parse_string

from boardproof import raw_geometry, sense_pairs, write_layer
from tests.test_critical_nets import arc, board, seg, via

PAIR = [["VCC", "LED_ANODE"]]


def rep(pcb: Path, pairs=PAIR, **kw) -> dict:
    return sense_pairs.report_sense_pairs(pcb, pairs, **kw)


def test_a_pair_running_together_reports_lengths_stretch_and_spacing(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 152, 80.5, net=2), via(150, 80, net=1)))
    assert r["status"] == "none_found" and r["summary"]["coverage_complete"] is True
    [p] = r["pairs"]
    assert p["nets"] == ["LED_ANODE", "VCC"]
    assert (p["length_mm"], p["length_diff_mm"], p["vias"]) == ({"LED_ANODE": 12.0, "VCC": 10.0}, 2.0, {"LED_ANODE": 0, "VCC": 1})
    assert p["parallel_mm"] == 10.0 and p["parallel_fraction"] == 1.0
    assert p["layers"] == [{"layer": "F.Cu", "parallel_mm": 10.0, "spacing_min_mm": 0.5, "spacing_max_mm": 0.5}]
    assert p["foreign_between"] == [] and p["findings"] == []
    assert r["lines"] == sorted(r["lines"]) and all("uuid" not in line for line in r["lines"])


def test_spacing_min_and_max_differ_when_the_pair_widens(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.4, 145, 80.4, net=2), seg(145, 80.8, 150, 80.8, net=2)))
    [layer] = r["pairs"][0]["layers"]
    assert (layer["spacing_min_mm"], layer["spacing_max_mm"], layer["parallel_mm"]) == (0.4, 0.8, 10.0)


def test_a_pair_that_runs_apart_is_a_finding(tmp_path: Path) -> None:
    # parallel for 2 of 10 mm, then 3 mm apart
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 142, 80.5, net=2), seg(142, 83, 150, 83, net=2))
    r = rep(pcb)
    assert r["status"] == "findings"
    [p] = r["pairs"]
    assert p["parallel_mm"] == 2.0 and p["parallel_fraction"] == 0.2 and p["findings"] == ["apart"]
    assert any("\tapart\t" in line for line in r["lines"])
    assert rep(pcb, min_parallel_fraction=0.2)["status"] == "none_found"
    assert rep(pcb, max_spacing_mm=3.0)["pairs"][0]["parallel_mm"] == 10.0


def test_a_spacing_equal_to_max_spacing_counts_and_above_does_not(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 81, 150, 81, net=2))
    assert rep(pcb, max_spacing_mm=1.0)["status"] == "none_found"
    assert rep(pcb, max_spacing_mm=0.999)["status"] == "findings"


def test_a_pair_stacked_on_f_and_b_cu_is_broadside_not_apart(tmp_path: Path) -> None:
    # issue 365: the two lines stacked on the two outer layers, 0.5 mm lateral offset
    r = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, layer="B.Cu", net=2)))
    [p] = r["pairs"]
    assert p["parallel_mm"] == 0.0 and p["parallel_fraction"] == 0.0 and p["layers"] == []
    assert p["broadside_mm"] == 10.0 and p["broadside_fraction"] == 1.0
    assert p["broadside"] == [{"layers": ["B.Cu", "F.Cu"], "broadside_mm": 10.0, "offset_min_mm": 0.5, "offset_max_mm": 0.5}]
    assert p["findings"] == [] and r["status"] == "none_found"
    assert any("	broadside	broadside_mm=10" in line for line in r["lines"])


def test_a_same_layer_pair_has_no_broadside(tmp_path: Path) -> None:
    [p] = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=2)))["pairs"]
    assert p["parallel_mm"] == 10.0 and p["broadside_mm"] == 0.0 and p["broadside"] == []


def test_a_stacked_pair_offset_beyond_max_spacing_is_apart(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 81.2, 150, 81.2, layer="B.Cu", net=2))
    [p] = rep(pcb)["pairs"]
    assert p["broadside_mm"] == 0.0 and p["findings"] == ["apart"]
    assert rep(pcb, max_spacing_mm=1.2)["pairs"][0]["broadside_mm"] == 10.0


def test_not_parallel_tracks_do_not_count(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.3, 150, 80.6, net=2))  # about 1.7 degrees
    assert rep(pcb)["status"] == "findings"
    assert rep(pcb, parallel_tol_deg=2.0)["status"] == "none_found"


def test_a_foreign_track_between_the_pair_is_a_finding(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 81, 150, 81, net=2), seg(144, 80.5, 147, 80.5, net=3)))
    assert r["status"] == "findings"
    [p] = r["pairs"]
    assert p["foreign_between"] == [{"layer": "F.Cu", "net": "GND", "length_mm": 3.0}] and p["findings"] == ["foreign_between"]
    assert any("\tforeign_between\tGND\t" in line for line in r["lines"])


def test_a_foreign_track_outside_the_pair_or_outside_the_stretch_is_not_between(tmp_path: Path) -> None:
    for extra in (seg(140, 81.5, 150, 81.5, net=3), seg(140, 79.5, 150, 79.5, net=3), seg(151, 80.5, 155, 80.5, net=3),
                  seg(140, 80.5, 150, 80.5, layer="B.Cu", net=3)):
        r = rep(board(tmp_path / str(abs(hash(extra))), seg(140, 80, 150, 80, net=1), seg(140, 81, 150, 81, net=2), extra))
        assert r["status"] == "none_found", extra


def test_a_foreign_track_between_is_found_with_the_pair_on_either_side(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 81, 150, 81, net=1), seg(140, 80, 150, 80, net=2), seg(144, 80.5, 147, 80.5, net=3)))
    assert r["pairs"][0]["findings"] == ["foreign_between"]


def test_arc_lengths_count_and_an_arc_makes_the_result_incomplete(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=2), arc((150, 80), (151, 81), (152, 80), net=1)))
    assert r["status"] == "incomplete" and r["summary"]["arcs_not_checked"] == 1 and r["incomplete_reasons"]
    assert abs(r["pairs"][0]["length_mm"]["VCC"] - (10 + 3.1416)) < 1e-3


def test_an_unknown_net_is_incomplete_never_none_found(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=2)), pairs=[["VCC", "NOPE"]])
    assert r["status"] == "incomplete" and r["unknown_nets"] == ["NOPE"] and r["pairs"] == []


def test_a_pair_net_with_no_track_is_incomplete(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 150, 80, net=1)))  # LED_ANODE is on the board but unrouted
    assert r["status"] == "incomplete" and r["incomplete_reasons"]


def test_an_unreadable_item_makes_a_clean_result_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=2))
    root = write_layer.load(pcb)
    root.append(parse_string('(segment (start 140 90) (width 0.25) (layer "F.Cu") (net 3) (uuid "00000000-0000-4000-8000-999999999991"))'))
    write_layer.save(root, pcb)
    r = rep(pcb)
    assert r["status"] == "incomplete" and len(r["unreadable"]) == 1


def test_an_unreadable_item_keeps_findings_but_coverage_is_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 83, 150, 83, net=2))
    root = write_layer.load(pcb)
    root.append(parse_string('(via (size 0.6) (net 3) (uuid "00000000-0000-4000-8000-999999999992"))'))
    write_layer.save(root, pcb)
    r = rep(pcb)
    assert r["status"] == "findings" and r["summary"]["coverage_complete"] is False


def test_output_does_not_depend_on_file_order_direction_or_pair_order(tmp_path: Path) -> None:
    a = rep(board(tmp_path / "a", seg(140, 80, 150, 80, net=1), seg(140, 81, 150, 81, net=2), seg(144, 80.5, 147, 80.5, net=3)))
    b = rep(board(tmp_path / "b", seg(147, 80.5, 144, 80.5, net=3), seg(150, 81, 140, 81, net=2), seg(150, 80, 140, 80, net=1)),
            pairs=[["LED_ANODE", "VCC"], ["VCC", "LED_ANODE"]])
    assert a["lines"] == b["lines"] and a["pairs"] == b["pairs"]


def test_a_long_tilted_foreign_track_between_the_pair_is_found(tmp_path: Path) -> None:
    # its midpoint lies far out, but along the pair's stretch it runs between them (review of 1d1d03b)
    end_y = round(0.2 + 100 * math.tan(math.radians(0.9)), 6)
    r = rep(board(tmp_path, seg(0, 0, 10, 0, net=1), seg(0, 0.8, 10, 0.8, net=2), seg(0, 0.2, 100, end_y, net=3)))
    assert r["pairs"][0]["findings"] == ["foreign_between"]
    assert r["pairs"][0]["foreign_between"] == [{"layer": "F.Cu", "net": "GND", "length_mm": 10.0}]


def test_a_long_tilted_partner_counts_where_it_is_within_the_spacing(tmp_path: Path) -> None:
    end_y = round(0.3 + 20 * math.tan(math.radians(9)), 6)
    r = rep(board(tmp_path, seg(0, 0, 10, 0, net=1), seg(0, 0.3, 20, end_y, net=2)), parallel_tol_deg=10, min_parallel_fraction=0.4)
    [p] = r["pairs"]
    # the partner's offset is 0.3 + x tan 9 deg, up to 1.0 at x = 4.4196, measured along VCC, the shorter net (10 mm);
    # its midpoint (x 10) lies 1.88 away, which counted the whole stretch out before
    assert p["findings"] == [] and p["parallel_mm"] == 4.4196 and r["status"] == "none_found"
    assert (p["layers"][0]["spacing_min_mm"], p["layers"][0]["spacing_max_mm"]) == (0.3, 1.0)


def test_only_the_part_of_a_foreign_track_strictly_between_counts(tmp_path: Path) -> None:
    # GND crosses the centreline of LED_ANODE (the measured net on a tie of lengths) at x 7.5: between only from there on
    r = rep(board(tmp_path / "a", seg(0, 0, 10, 0, net=1), seg(0, 0.8, 10, 0.8, net=2), seg(0, 1.4, 10, 0.6, net=3)), parallel_tol_deg=5)
    assert r["pairs"][0]["foreign_between"] == [{"layer": "F.Cu", "net": "GND", "length_mm": 2.5}]
    # GND (0.4 + 0.08 x) passes the tilted LED_ANODE (0.8 + 0.02 x) at x 20/3
    r = rep(board(tmp_path / "b", seg(0, 0, 10, 0, net=1), seg(0, 0.8, 10, 1.0, net=2), seg(0, 0.4, 10, 1.2, net=3)), parallel_tol_deg=5)
    assert r["pairs"][0]["foreign_between"] == [{"layer": "F.Cu", "net": "GND", "length_mm": 6.6667}]


def test_two_partner_pieces_along_one_stretch_count_once(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=2), seg(140, 80.7, 150, 80.7, net=2)))
    assert r["pairs"][0]["parallel_mm"] == 10.0 and r["pairs"][0]["layers"][0]["parallel_mm"] == 10.0


def test_every_named_pair_is_reported_sorted(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=2), seg(140, 81, 150, 81, net=3)),
            pairs=[["VCC", "LED_ANODE"], ["GND", "LED_ANODE"]])
    assert [p["nets"] for p in r["pairs"]] == [["GND", "LED_ANODE"], ["LED_ANODE", "VCC"]] and r["status"] == "none_found"


def test_bad_parameters_are_refused(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1))
    for pairs in ([], "VCC", [["VCC"]], [["VCC", "VCC"]], [["VCC", 1]], [["A", "B", "C"]]):
        assert rep(pcb, pairs=pairs)["status"] == "error", pairs
    for kw in ({"max_spacing_mm": 0}, {"max_spacing_mm": float("nan")}, {"max_spacing_mm": True}, {"max_spacing_mm": 21},
               {"parallel_tol_deg": 0}, {"parallel_tol_deg": 11}, {"min_parallel_fraction": 0}, {"min_parallel_fraction": 1.01}):
        assert rep(pcb, **kw)["status"] == "error", kw
    assert rep(tmp_path / "missing.kicad_pcb")["status"] == "error"


def test_thresholds_are_stated_as_a_proposal(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=2)))
    assert "pending owner confirmation" in r["parameters"]["note"]
    assert r["parameters"]["min_parallel_fraction"] == 0.5 and r["parameters"]["max_spacing_mm"] == 1.0


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=2))
    before = pcb.read_bytes()
    rep(pcb)
    assert pcb.read_bytes() == before


def test_kicad_demo_pic_programmer_clock_and_data_checked_against_the_raw_tokens(kicad_demos_dir: Path) -> None:
    """Read from the install, never written. Lengths and vias re-measured from raw segment and via tokens."""
    pcb = kicad_demos_dir / "pic_programmer" / "pic_programmer.kicad_pcb"
    r = rep(pcb, pairs=[["/CLOCK-RB6", "/DATA-RB7"]], max_spacing_mm=2.0)
    assert r["status"] == "findings" and r["summary"]["coverage_complete"] is True
    [p] = r["pairs"]
    root = write_layer.load(pcb)
    table = raw_geometry.net_table(root)
    length = {"/CLOCK-RB6": 0.0, "/DATA-RB7": 0.0}
    vias = {"/CLOCK-RB6": 0, "/DATA-RB7": 0}
    for c in root.children:
        if c.is_atom or c.name not in ("segment", "via"):
            continue
        net = raw_geometry.net_name(c, table)
        if net not in length:
            continue
        if c.name == "via":
            vias[net] += 1
            continue
        (x1, y1), (x2, y2) = (tuple(float(v) for v in c.find(k).values[:2]) for k in ("start", "end"))
        length[net] += ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
    assert p["vias"] == vias
    for net, value in length.items():
        assert abs(p["length_mm"][net] - value) < 1e-3
    assert abs(p["length_diff_mm"] - abs(length["/CLOCK-RB6"] - length["/DATA-RB7"])) < 1e-3
    bcu = next(x for x in p["layers"] if x["layer"] == "B.Cu")
    # hand-checked on raw tokens: B.Cu y 127 against y 125.095 (1.905, 24.13 mm) plus the 45 degree pieces
    # (189.865 113.665)-(189.23 114.3) against (191.77 114.3)-(189.23 116.84): 2.54/sqrt(2) = 1.7961 apart, 0.898 mm along
    assert (bcu["spacing_min_mm"], bcu["spacing_max_mm"], bcu["parallel_mm"]) == (1.7961, 1.905, 25.028)
    assert p["findings"] == ["apart"] and p["parallel_fraction"] == 0.2045 and p["foreign_between"] == []


def test_a_foreign_track_on_a_pair_track_centreline_is_not_between(tmp_path: Path) -> None:
    for y in (0, 0.8):  # on VCC's or on LED_ANODE's centreline: strictly between only
        r = rep(board(tmp_path / str(y), seg(0, 0, 10, 0, net=1), seg(0, 0.8, 10, 0.8, net=2), seg(2, y, 8, y, net=3)))
        assert r["pairs"][0]["foreign_between"] == [], y


def test_one_stretch_paired_on_two_layers_counts_once_for_apart(tmp_path: Path) -> None:
    # review of issue 365: same-layer and broadside over the same 5 of 10 mm must not add up to 10
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 145, 80.5, net=2),
                seg(140, 80.3, 145, 80.3, layer="B.Cu", net=2), seg(140, 100, 150, 100, net=2))
    [p] = rep(pcb, min_parallel_fraction=0.6)["pairs"]
    assert (p["parallel_mm"], p["broadside_mm"], p["paired_mm"], p["paired_fraction"]) == (5.0, 5.0, 5.0, 0.5)
    assert p["findings"] == ["apart"]


def test_the_other_net_on_two_other_layers_under_one_stretch_counts_once(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.2, 150, 80.2, layer="In1.Cu", net=2),
                 seg(140, 80.4, 150, 80.4, layer="B.Cu", net=2), seg(140, 100, 160, 100, net=2), inner=True)
    [p] = rep(pcb)["pairs"]
    assert p["broadside_mm"] == 20.0 and p["paired_mm"] == 10.0 and p["paired_fraction"] == 1.0
