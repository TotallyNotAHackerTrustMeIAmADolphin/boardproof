"""report_sense_pairs (src/boardproof/sense_pairs.py; GitHub issue 309).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; copper F.Cu and B.Cu) plus hand-written
``(segment ...)``, ``(arc ...)`` and ``(via ...)`` nodes added through the write layer, as in tests/test_critical_nets.py.
"""

from __future__ import annotations

from pathlib import Path

from kicad_tools.sexp import parse_string

from boardproof import raw_geometry, sense_pairs, write_layer
from tests.test_critical_nets import arc, board, seg

PAIR = [["VCC", "LED_ANODE"]]


def rep(pcb: Path, pairs=PAIR, **kw) -> dict:
    return sense_pairs.report_sense_pairs(pcb, pairs, **kw)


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


def test_only_the_part_of_a_foreign_track_strictly_between_counts(tmp_path: Path) -> None:
    # GND crosses the centreline of LED_ANODE (the measured net on a tie of lengths) at x 7.5: between only from there on
    r = rep(board(tmp_path / "a", seg(0, 0, 10, 0, net=1), seg(0, 0.8, 10, 0.8, net=2), seg(0, 1.4, 10, 0.6, net=3)), parallel_tol_deg=5)
    assert r["pairs"][0]["foreign_between"] == [{"layer": "F.Cu", "net": "GND", "length_mm": 2.5}]
    # GND (0.4 + 0.08 x) passes the tilted LED_ANODE (0.8 + 0.02 x) at x 20/3
    r = rep(board(tmp_path / "b", seg(0, 0, 10, 0, net=1), seg(0, 0.8, 10, 1.0, net=2), seg(0, 0.4, 10, 1.2, net=3)), parallel_tol_deg=5)
    assert r["pairs"][0]["foreign_between"] == [{"layer": "F.Cu", "net": "GND", "length_mm": 6.6667}]


def test_bad_parameters_are_refused(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1))
    for pairs in ([], "VCC", [["VCC"]], [["VCC", "VCC"]], [["VCC", 1]], [["A", "B", "C"]]):
        assert rep(pcb, pairs=pairs)["status"] == "error", pairs
    for kw in ({"max_spacing_mm": 0}, {"max_spacing_mm": float("nan")}, {"max_spacing_mm": True}, {"max_spacing_mm": 21},
               {"parallel_tol_deg": 0}, {"parallel_tol_deg": 11}, {"min_parallel_fraction": 0}, {"min_parallel_fraction": 1.01}):
        assert rep(pcb, **kw)["status"] == "error", kw
    assert rep(tmp_path / "missing.kicad_pcb")["status"] == "error"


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


def test_the_other_net_on_two_other_layers_under_one_stretch_counts_once(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.2, 150, 80.2, layer="In1.Cu", net=2),
                 seg(140, 80.4, 150, 80.4, layer="B.Cu", net=2), seg(140, 100, 160, 100, net=2), inner=True)
    [p] = rep(pcb)["pairs"]
    assert p["broadside_mm"] == 20.0 and p["paired_mm"] == 10.0 and p["paired_fraction"] == 1.0
