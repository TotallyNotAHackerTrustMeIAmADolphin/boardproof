"""report_critical_nets (src/boardproof/critical_nets.py; GitHub issue 299).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; copper F.Cu and B.Cu) plus hand-written
``(segment ...)``, ``(arc ...)`` and ``(via ...)`` nodes added through the write layer, as in tests/test_track_jogs.py.
"""

from __future__ import annotations

import math
import shutil
from pathlib import Path

from kicad_tools.sexp import parse_string

from boardproof import critical_nets, write_layer

FIXTURES = Path(__file__).parent / "fixtures"
_N = iter(range(1, 10_000))


def seg(x1, y1, x2, y2, layer="F.Cu", net=1, w=0.25) -> str:
    return (f'(segment (start {x1} {y1}) (end {x2} {y2}) (width {w}) (layer "{layer}") (net {net}) '
            f'(uuid "00000000-0000-4000-8000-{next(_N):012d}"))')


def arc(s, m, e, layer="F.Cu", net=1) -> str:
    return (f'(arc (start {s[0]} {s[1]}) (mid {m[0]} {m[1]}) (end {e[0]} {e[1]}) (width 0.25) (layer "{layer}") (net {net}) '
            f'(uuid "00000000-0000-4000-8000-{next(_N):012d}"))')


def via(x, y, net=1) -> str:
    return (f'(via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net {net}) '
            f'(uuid "00000000-0000-4000-8000-{next(_N):012d}"))')


def board(tmp_path: Path, *nodes: str, inner: bool = False) -> Path:
    dest = tmp_path / "board"
    dest.mkdir(parents=True)
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", dest / f"simple_led{suffix}")
    pcb = dest / "simple_led.kicad_pcb"
    root = write_layer.load(pcb)
    if inner:
        for at, text in ((1, '(4 "In1.Cu" signal)'), (2, '(6 "In2.Cu" signal)')):  # in KiCad's place, between F.Cu and B.Cu
            root.find("layers").children.insert(at, parse_string(text))
    for text in nodes:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


def report(pcb: Path, nets=("VCC",), **kw) -> dict:
    return critical_nets.report_critical_nets(pcb, list(nets), **kw)


def row(rep: dict, net: str) -> dict:
    return next(r for r in rep["nets"] if r["net"] == net)


def test_length_vias_and_segments_count_only_the_named_net(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(150, 80, 150, 85), seg(140, 90, 150, 90, net=3),
                via(150, 85), via(151, 85), via(160, 90, net=3))
    rep = report(pcb)
    assert rep["status"] == "listed" and rep["summary"]["rows_complete"] is True
    r = row(rep, "VCC")
    assert abs(r["length_mm"] - 15.0) < 1e-9 and r["vias"] == 2 and r["segments"] == 2
    assert rep["lines"][1] == "VCC\tF.Cu\tlength\tlength_mm=15.0000\tsegments=2"
    assert "VCC\ttotal\tlength_mm=15.0000\tvias=2\tsegments=2\tarcs=0" in rep["lines"]


def test_a_neighbour_has_its_parallel_run_and_gap_from_centreline_minus_half_widths(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(145, 80.6, 155, 80.6, net=3, w=0.35))
    rep = report(pcb)
    [n] = row(rep, "VCC")["neighbours"]
    assert n["net"] == "GND" and n["layer"] == "F.Cu"
    assert abs(n["parallel_mm"] - 5.0) < 1e-9
    assert abs(n["min_gap_mm"] - (0.6 - 0.125 - 0.175)) < 1e-9
    assert "VCC\tF.Cu\tneighbour\tGND\tparallel_mm=5.0000\tmin_gap_mm=0.3000" in rep["lines"]


def test_the_neighbour_cutoff_is_a_parameter(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(140, 80.6, 150, 80.6, net=3))  # gap 0.35
    assert row(report(pcb, neighbour_max_mm=0.3), "VCC")["neighbours"] == []
    assert len(row(report(pcb, neighbour_max_mm=0.4), "VCC")["neighbours"]) == 1


def test_a_far_neighbour_whose_bounding_box_overlaps_is_still_beyond_the_cutoff(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 90), seg(140, 84, 146, 90, net=3))  # lines 2.83 mm apart, boxes overlap
    assert row(report(pcb), "VCC")["neighbours"] == []
    [n] = row(report(pcb, neighbour_max_mm=3.0), "VCC")["neighbours"]
    assert abs(n["min_gap_mm"] - (4 / math.sqrt(2) - 0.25)) < 1e-9 and abs(n["parallel_mm"] - 6 * math.sqrt(2)) < 1e-9


def test_the_parallel_tolerance_is_a_parameter_and_a_slanted_neighbour_keeps_its_gap(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(140, 80.5, 150, 80.5524, net=3))  # 0.3 degrees
    assert abs(row(report(pcb), "VCC")["neighbours"][0]["parallel_mm"] - 10.0) < 1e-6
    n = row(report(pcb, parallel_tol_deg=0.1), "VCC")["neighbours"][0]
    assert n["parallel_mm"] == 0.0 and abs(n["min_gap_mm"] - 0.25) < 1e-9


def test_a_perpendicular_neighbour_has_gap_but_no_parallel_length(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(145, 80.5, 145, 90, net=3))
    [n] = row(report(pcb), "VCC")["neighbours"]
    assert n["parallel_mm"] == 0.0 and abs(n["min_gap_mm"] - 0.25) < 1e-9


def test_overlapping_neighbour_segments_count_the_shared_stretch_once(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(145, 80.6, 153, 80.6, net=3), seg(148, 80.6, 155, 80.6, net=3))
    [n] = row(report(pcb), "VCC")["neighbours"]
    assert abs(n["parallel_mm"] - 5.0) < 1e-9  # 145..150, not 5 + 2


def test_a_crossing_has_a_negative_gap_and_a_net_is_not_its_own_neighbour(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(145, 70, 145, 90, net=3), seg(140, 80.5, 150, 80.5))
    rep = report(pcb)
    assert [n["net"] for n in row(rep, "VCC")["neighbours"]] == ["GND"]
    assert row(rep, "VCC")["neighbours"][0]["min_gap_mm"] == -0.25


def test_copper_on_the_opposite_layer_is_listed_and_not_a_neighbour(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(147, 80, 152, 80, layer="B.Cu", net=3))
    rep = report(pcb)
    r = row(rep, "VCC")
    assert r["neighbours"] == []
    [o] = r["opposite"]
    assert o["net"] == "GND" and o["layer"] == "F.Cu" and o["opposite_layer"] == "B.Cu"
    assert abs(o["overlap_mm"] - 3.25) < 1e-9  # 146.75 .. 150: half widths 0.125 + 0.125 reach, round end cap
    assert "VCC\tF.Cu\topposite B.Cu\tGND\toverlap_mm=3.2500" in rep["lines"]


def test_a_crossing_on_the_opposite_layer_covers_both_copper_widths(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(145, 70, 145, 90, layer="B.Cu", net=3))
    assert abs(row(report(pcb), "VCC")["opposite"][0]["overlap_mm"] - 0.5) < 1e-9
    assert abs(row(report(pcb, opposite_margin_mm=0.5), "VCC")["opposite"][0]["overlap_mm"] - 1.5) < 1e-9


def test_opposite_copper_counts_the_shared_stretch_once_and_ignores_a_far_one(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(141, 80, 146, 80, layer="B.Cu", net=3), seg(144, 80, 149, 80, layer="B.Cu", net=3),
                seg(140, 85, 150, 85, layer="B.Cu", net=2))
    [o] = row(report(pcb), "VCC")["opposite"]
    assert abs(o["overlap_mm"] - 8.5) < 1e-9  # 140.75 .. 149.25, once


def test_an_arc_makes_the_result_incomplete_and_a_net_arc_adds_its_length(tmp_path: Path) -> None:
    pcb = board(tmp_path, arc((140, 80), (145, 75), (150, 80)))
    rep = report(pcb)
    assert rep["status"] == "incomplete" and rep["summary"]["rows_complete"] is False and rep["summary"]["arcs_not_analysed"] == 1
    assert abs(row(rep, "VCC")["length_mm"] - 5 * math.pi) < 1e-9 and row(rep, "VCC")["arcs"] == 1
    other = report(board(tmp_path / "o", seg(140, 80, 150, 80), arc((140, 90), (145, 85), (150, 90), net=3)))
    assert other["status"] == "incomplete" and "VCC	total	length_mm=10.0000	vias=0	segments=1	arcs=0" in other["lines"]


def test_an_arc_shorter_than_a_half_circle_has_its_own_sweep(tmp_path: Path) -> None:
    quarter = arc((150, 80), (145 + 5 * math.cos(math.pi / 4), 80 - 5 * math.sin(math.pi / 4)), (145, 75))
    assert abs(row(report(board(tmp_path, quarter)), "VCC")["length_mm"] - 5 * math.pi / 2) < 1e-9
    long_way = arc((150, 80), (145, 85), (145, 75))  # clockwise round the bottom: 270 degrees
    assert abs(row(report(board(tmp_path / "l", long_way)), "VCC")["length_mm"] - 7.5 * math.pi) < 1e-9


def test_a_collinear_arc_is_unreadable_and_incomplete(tmp_path: Path) -> None:
    rep = report(board(tmp_path, seg(140, 80, 150, 80), arc((140, 90), (145, 90), (150, 90))))
    assert rep["status"] == "incomplete" and len(rep["unreadable"]) == 1


def test_an_inner_layer_track_has_no_opposite_layer_and_is_incomplete(tmp_path: Path) -> None:
    rep = report(board(tmp_path, seg(140, 80, 150, 80, layer="In1.Cu"), inner=True))
    assert rep["status"] == "incomplete" and any("inner layer In1.Cu" in x for x in rep["incomplete_reasons"])
    assert row(rep, "VCC")["layers"][0]["layer"] == "In1.Cu"


def test_a_net_not_on_the_board_is_incomplete_and_named(tmp_path: Path) -> None:
    rep = report(board(tmp_path, seg(140, 80, 150, 80)), nets=("VCC", "NOPE"))
    assert rep["status"] == "incomplete" and rep["unknown_nets"] == ["NOPE"] and [r["net"] for r in rep["nets"]] == ["VCC"]
    assert report(board(tmp_path / "b"), nets=("NOPE",))["status"] == "nothing_checked"


def test_a_declared_net_without_track_or_via_is_incomplete_not_clean(tmp_path: Path) -> None:
    rep = report(board(tmp_path, seg(140, 80, 150, 80)), nets=("VCC", "LED_ANODE"))
    assert rep["status"] == "incomplete" and any("LED_ANODE" in x for x in rep["incomplete_reasons"])
    assert row(rep, "LED_ANODE")["length_mm"] == 0.0
    assert report(board(tmp_path / "b"), nets=("LED_ANODE",))["status"] == "nothing_checked"


def test_a_net_with_only_a_via_is_read(tmp_path: Path) -> None:
    rep = report(board(tmp_path, via(150, 85)))
    assert rep["status"] == "listed" and row(rep, "VCC")["vias"] == 1


def test_an_unreadable_item_is_listed_and_the_result_incomplete(tmp_path: Path) -> None:
    bad = f'(segment (start 140 90) (width 0.25) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-{next(_N):012d}"))'  # no end
    wrong_layer = seg(140, 95, 150, 95, layer="In9.Cu")
    rep = report(board(tmp_path, seg(140, 80, 150, 80), bad, wrong_layer))
    assert rep["status"] == "incomplete" and len(rep["unreadable"]) == 2 and rep["summary"]["rows_complete"] is False
    assert abs(row(rep, "VCC")["length_mm"] - 10.0) < 1e-9


def test_lines_do_not_depend_on_file_order_or_segment_direction(tmp_path: Path) -> None:
    items = [seg(140, 80, 150, 80), seg(150, 80, 150, 85), seg(143, 80.6, 153, 80.6, net=3), seg(147, 80, 152, 80, layer="B.Cu", net=3),
             seg(145, 70, 145, 90, layer="B.Cu", net=2), via(150, 85)]
    flipped = [seg(150, 80, 140, 80), seg(150, 85, 150, 80), seg(153, 80.6, 143, 80.6, net=3), seg(152, 80, 147, 80, layer="B.Cu", net=3),
               seg(145, 90, 145, 70, layer="B.Cu", net=2), via(150, 85)]
    first = report(board(tmp_path / "x", *items), nets=("VCC", "GND"))
    second = report(board(tmp_path / "y", *reversed(flipped)), nets=("GND", "VCC", "VCC"))
    assert first["lines"] == second["lines"] and len(first["lines"]) >= 7
    assert first["nets"] == second["nets"]  # the figures themselves, not only their rounded text
    assert first["lines"][1:] == sorted(first["lines"][1:])
    assert [r["net"] for r in first["nets"]] == ["GND", "VCC"]


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(140, 80.6, 150, 80.6, net=3))
    before = pcb.read_bytes()
    report(pcb, nets=("VCC", "GND"))
    assert pcb.read_bytes() == before


def test_bad_input_is_refused(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80))
    assert report(tmp_path / "missing.kicad_pcb")["status"] == "error"
    for bad in ([], "VCC", [1], None):
        assert critical_nets.report_critical_nets(pcb, bad)["status"] == "error"  # type: ignore[arg-type]
    for kw in ({"neighbour_max_mm": -1}, {"neighbour_max_mm": 21}, {"neighbour_max_mm": float("nan")}, {"neighbour_max_mm": True},
               {"parallel_tol_deg": 0}, {"parallel_tol_deg": 11}, {"opposite_margin_mm": -0.1}, {"opposite_margin_mm": 6}):
        assert report(pcb, **kw)["status"] == "error", kw


def test_a_missing_or_negative_width_is_refused_by_the_reader() -> None:
    import pytest

    from boardproof import raw_geometry

    for text in ('(segment (start 1 1) (end 2 2) (layer "F.Cu"))', "(segment (width -0.1))", "(segment (width x))"):
        with pytest.raises(raw_geometry.RawGeometryError):
            critical_nets._width(parse_string(text))
    assert critical_nets._width(parse_string("(segment (width 0.2))")) == 0.2


def test_kicad_demo_pic_programmer_figures_checked_against_the_raw_tokens(kicad_demos_dir: Path) -> None:
    """Read from the install, never written. Figures measured with KiCad 10.0.7's demo (a baseline, not a target)."""
    pcb = kicad_demos_dir / "pic_programmer" / "pic_programmer.kicad_pcb"
    rep = report(pcb, nets=("/DATA-RB7",))
    assert rep["status"] == "listed", rep["incomplete_reasons"]
    r = row(rep, "/DATA-RB7")
    assert (r["vias"], r["segments"]) == (3, 34) and abs(r["length_mm"] - 214.2284) < 1e-4
    assert [(x["layer"], round(x["length_mm"], 4)) for x in r["layers"]] == [("B.Cu", 119.9589), ("F.Cu", 94.2695)]
    assert "/DATA-RB7\tB.Cu\tneighbour\t/pic_sockets/VCC_PIC\tparallel_mm=7.6200\tmin_gap_mm=0.7700" in rep["lines"]
    assert "/DATA-RB7\tF.Cu\topposite B.Cu\t/pic_sockets/VCC_PIC\toverlap_mm=4.0355" in rep["lines"]
    # the same total from the raw (start)/(end) tokens of the net's segments, and its vias from the raw (via) nodes
    root = write_layer.load(pcb)
    total, vias = 0.0, 0
    for c in root.children:
        if c.is_atom or c.name not in ("segment", "via") or c.find("net").values != ["/DATA-RB7"]:
            continue
        if c.name == "via":
            vias += 1
        else:
            (x1, y1), (x2, y2) = (tuple(float(v) for v in c.find(k).values[:2]) for k in ("start", "end"))
            total += math.hypot(x2 - x1, y2 - y1)
    assert vias == r["vias"] and abs(total - r["length_mm"]) < 1e-9
    assert report(pcb, nets=("/DATA-RB7",))["lines"] == rep["lines"]


def test_a_pad_neighbour_is_not_measured_and_nothing_claims_the_neighbours_are_complete(tmp_path: Path) -> None:
    # simple_led: J1's GND pad lies 0.025 mm from the end of this VCC segment; pads are not read as neighbours
    rep = report(board(tmp_path, seg(135, 88.77, 140.0, 88.77)))
    assert row(rep, "VCC")["neighbours"] == []
    assert rep["neighbour_scope"] == "tracks_only" and rep["status"] == "listed"
    assert "coverage_complete" not in rep["summary"] and "coverage_complete" not in rep
    assert rep["lines"][0] == "# neighbour_scope=tracks_only (pads, vias and zones of other nets are not measured)"
    assert any("Pads, vias, zones and arcs of other nets are not measured" in x for x in rep["not_checked"])


def test_the_scope_header_is_on_every_result_that_has_lines(tmp_path: Path) -> None:
    for sub, nodes in (("a", ()), ("b", (seg(140, 80, 150, 80),)), ("c", (arc((140, 80), (145, 75), (150, 80)),))):
        rep = report(board(tmp_path / sub, *nodes))
        assert rep["neighbour_scope"] == "tracks_only" and rep["lines"][0].startswith("# neighbour_scope=tracks_only")


def test_a_tiny_negative_figure_is_written_without_a_minus_sign(tmp_path: Path) -> None:
    # the copper overlaps by 0.0000001 mm: the gap is -1e-7, which rounds to "-0.0000"
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(140, 80.2499999, 150, 80.2499999, net=3))
    lines = report(pcb, nets=("VCC",))["lines"]
    assert not any("-0.0000" in x for x in lines) and any("min_gap_mm=0.0000" in x for x in lines)
