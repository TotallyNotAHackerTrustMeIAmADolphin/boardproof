"""find_track_jogs (src/boardproof/track_jogs.py; GitHub issue 297).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; copper F.Cu and B.Cu, pads near x 141 and 154) plus
hand-written ``(segment ...)`` and ``(arc ...)`` nodes added through the write layer. Coordinates are far from the pads.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from kicad_tools.sexp import parse_string

from boardproof import raw_geometry, track_jogs, write_layer

FIXTURES = Path(__file__).parent / "fixtures"
_N = iter(range(1, 10_000))


def seg(x1, y1, x2, y2, layer="F.Cu", net=1) -> str:
    return (f'(segment (start {x1} {y1}) (end {x2} {y2}) (width 0.25) (layer "{layer}") (net {net}) '
            f'(uuid "00000000-0000-4000-8000-{next(_N):012d}"))')


def arc(s, m, e, layer="F.Cu", net=1) -> str:
    return (f'(arc (start {s[0]} {s[1]}) (mid {m[0]} {m[1]}) (end {e[0]} {e[1]}) (width 0.25) (layer "{layer}") (net {net}) '
            f'(uuid "00000000-0000-4000-8000-{next(_N):012d}"))')


def via(x, y, net=1) -> str:
    return (f'(via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net {net}) '
            f'(uuid "00000000-0000-4000-8000-{next(_N):012d}"))')


def board(tmp_path: Path, *nodes: str) -> Path:
    dest = tmp_path / "board"
    dest.mkdir(parents=True)
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", dest / f"simple_led{suffix}")
    pcb = dest / "simple_led.kicad_pcb"
    root = write_layer.load(pcb)
    for text in nodes:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


def find(pcb: Path, **kw) -> dict:
    return track_jogs.find_track_jogs(pcb, **kw)


# a 0.5 mm sideways step made of a horizontal run, a 45 degree diagonal and a horizontal run (all multiples of 45 degrees)
JOG = (seg(140, 80, 145, 80), seg(145, 80, 145.5, 80.5), seg(145.5, 80.5, 150, 80.5))


def test_a_small_sideways_step_is_a_jog_with_its_offset(tmp_path: Path) -> None:
    report = find(board(tmp_path, *JOG))
    assert report["status"] == "findings", report
    [item] = report["findings"]
    assert item["kind"] == "jog" and item["net"] == "VCC" and item["layer"] == "F.Cu"
    assert abs(item["offset_mm"] - 0.5) < 1e-6
    assert item["from"] == [145.0, 80.0] and item["to"] == [145.5, 80.5]
    assert [x["line"] for x in report["findings"]] == ["VCC\tF.Cu\tjog\t(145.0000, 80.0000) -> (145.5000, 80.5000)\toffset 0.5000 mm"]


def test_the_threshold_is_a_parameter_and_a_larger_step_is_not_a_jog(tmp_path: Path) -> None:
    pcb = board(tmp_path, *JOG)
    assert find(pcb, jog_max_mm=0.4)["status"] == "none_found"
    assert find(pcb, jog_max_mm=0.6)["status"] == "findings"


def test_a_straight_run_and_a_clean_corner_are_none_found(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145, 80, 145, 85), seg(145, 85, 150, 90))
    report = find(pcb)
    assert report["status"] == "none_found" and report["findings"] == [] and report["summary"]["coverage_complete"] is True
    assert report["summary"]["segments_checked"] == 3


def test_a_segment_off_the_45_degree_grid_is_listed_with_its_angle(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 150, 83), seg(140, 90, 150, 90), seg(140, 95, 145, 100)))
    [item] = report["findings"]
    assert item["kind"] == "off_angle" and abs(item["angle_deg"] - 16.699) < 0.01 and abs(item["off_grid_deg"] - 16.699) < 0.01
    assert item["from"] == [140.0, 80.0] and item["to"] == [150.0, 83.0]


def test_the_angle_tolerance_is_a_parameter(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80.1))  # 0.57 degrees
    assert find(pcb)["status"] == "findings"
    assert find(pcb, angle_tol_deg=1.0)["status"] == "none_found"


def test_a_u_turn_with_a_small_gap_is_a_hook(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145, 80, 145, 80.6), seg(145, 80.6, 141, 80.6))
    [item] = find(pcb)["findings"]
    assert item["kind"] == "hook" and abs(item["offset_mm"] - 0.6) < 1e-6


def test_a_junction_with_a_third_item_is_not_a_jog(tmp_path: Path) -> None:
    # a via on the middle joint, a branch on another: the track is not one continuing run there
    assert find(board(tmp_path, *JOG, via(145.5, 80.5)))["status"] == "none_found"
    assert find(board(tmp_path / "b", *JOG, seg(145, 80, 145, 86)))["status"] == "none_found"


def test_a_different_net_or_layer_at_the_same_point_does_not_join(tmp_path: Path) -> None:
    other_layer = (seg(140, 80, 145, 80), seg(145, 80, 145.5, 80.5, layer="B.Cu"), seg(145.5, 80.5, 150, 80.5))
    assert find(board(tmp_path, *other_layer))["status"] == "none_found"


def test_results_are_sorted_and_independent_of_file_order(tmp_path: Path) -> None:
    a = (seg(140, 80, 145, 80, net=2), seg(145, 80, 145.5, 80.5, net=2), seg(145.5, 80.5, 150, 80.5, net=2))
    first = find(board(tmp_path / "x", *JOG, *a, seg(140, 90, 150, 93, layer="B.Cu", net=3)))
    second = find(board(tmp_path / "y", seg(140, 90, 150, 93, layer="B.Cu", net=3), *reversed(a), *reversed(JOG)))
    assert [x["line"] for x in first["findings"]] == [x["line"] for x in second["findings"]] and len([x["line"] for x in first["findings"]]) == 3
    assert [x["line"] for x in first["findings"]] == sorted([x["line"] for x in first["findings"]])
    assert [i["net"] for i in first["findings"]] == ["GND", "LED_ANODE", "VCC"]


def test_the_net_filter_checks_only_the_named_nets(tmp_path: Path) -> None:
    pcb = board(tmp_path, *JOG, seg(140, 90, 150, 93, net=3))
    assert [i["net"] for i in find(pcb, nets=["GND"])["findings"]] == ["GND"]
    report = find(pcb, nets=["NOPE"])
    assert report["status"] == "nothing_checked" and report["unknown_nets"] == ["NOPE"]


def test_arcs_are_not_analysed_and_a_clean_result_beside_one_is_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), arc((145, 80), (146, 81), (147, 82)), seg(147, 82, 150, 85))
    report = find(pcb)
    assert report["status"] == "incomplete" and report["findings"] == []
    assert report["summary"]["arcs_not_checked"] == 1 and report["summary"]["coverage_complete"] is False
    assert "arc" in report["incomplete_reasons"][0]


def test_an_arc_ends_a_run_so_no_jog_is_read_across_it(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145, 80, 145.5, 80.5), arc((145.5, 80.5), (146, 80.7), (146.5, 80.5)))
    report = find(pcb)
    assert report["findings"] == [] and report["status"] == "incomplete"


def test_an_unreadable_track_is_incomplete_never_none_found(tmp_path: Path) -> None:
    broken = '(segment (start 140 80) (width 0.25) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-0000000fffff"))'
    report = find(board(tmp_path, broken))
    assert report["status"] == "incomplete" and report["unreadable"] and report["summary"]["coverage_complete"] is False
    ghost = seg(140, 80, 145, 80, layer="In9.Cu")
    assert find(board(tmp_path / "g", ghost))["status"] == "incomplete"


def test_findings_stay_listed_when_something_else_is_unreadable(tmp_path: Path) -> None:
    broken = '(segment (start 140 80) (width 0.25) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-0000000fffff"))'
    report = find(board(tmp_path, *JOG, broken))
    assert report["status"] == "findings" and len(report["findings"]) == 1  # findings win; coverage says what is missing
    assert report["summary"]["coverage_complete"] is False and report["unreadable"] and report["incomplete_reasons"]


def test_a_board_with_no_track_is_nothing_checked(tmp_path: Path) -> None:
    assert find(board(tmp_path))["status"] == "nothing_checked"


def test_bad_parameters_and_missing_file_are_errors(tmp_path: Path) -> None:
    pcb = board(tmp_path, *JOG)
    for kw in ({"jog_max_mm": 0}, {"jog_max_mm": float("nan")}, {"jog_max_mm": True}, {"angle_tol_deg": -1}, {"angle_tol_deg": 0}, {"angle_tol_deg": 20},
               {"nets": []}, {"nets": [1]}):
        assert find(pcb, **kw)["status"] == "error", kw
    assert find(tmp_path / "missing.kicad_pcb")["status"] == "error"


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = board(tmp_path, *JOG)
    before = pcb.read_bytes()
    find(pcb)
    assert pcb.read_bytes() == before


def test_the_reported_points_are_the_raw_tokens(tmp_path: Path) -> None:
    pcb = board(tmp_path, *JOG)
    root = write_layer.load(pcb)
    ends = {(float(c.find("end").values[0]), float(c.find("end").values[1])) for c in root.children if not c.is_atom and c.name == "segment"}
    [item] = find(pcb)["findings"]
    assert tuple(item["from"]) in ends and tuple(item["to"]) in ends


def test_kicad_demo_pic_programmer_figures_and_a_jog_checked_against_the_raw_tokens(kicad_demos_dir: Path) -> None:
    """Read from the install, never written. Figures measured with KiCad 10.0.7's demo (a baseline, not a target)."""
    pcb = kicad_demos_dir / "pic_programmer" / "pic_programmer.kicad_pcb"
    report = find(pcb)
    s = report["summary"]
    assert (report["status"], s["segments_checked"], s["jog"], s["hook"], s["off_angle"], s["arcs_not_checked"]) == ("findings", 370, 13, 0, 8, 0)
    assert s["coverage_complete"] is True
    jog = next(f for f in report["findings"] if f["kind"] == "jog" and f["net"] == "/DATA-RB7" and abs(f["offset_mm"] - 0.898) < 1e-6)
    root = write_layer.load(pcb)
    ends = {}
    for c in root.children:
        if not c.is_atom and c.name == "segment":
            ends[(tuple(float(v) for v in c.find("start").values[:2]), tuple(float(v) for v in c.find("end").values[:2]))] = str(c.find("layer").values[0])
    assert ends[(tuple(jog["from"]), tuple(jog["to"]))] == jog["layer"] == "B.Cu"
    again = find(pcb)
    assert [x["line"] for x in again["findings"]] == [x["line"] for x in report["findings"]]


def test_a_joint_on_a_pad_is_not_a_jog(tmp_path: Path) -> None:
    pcb = board(tmp_path)
    pad = next(p for fp in raw_geometry.read_footprints(write_layer.load(pcb)) for p in fp.pads if p.number == "1")
    x, y = pad.at_mm
    nodes = (seg(x - 5, y, x, y), seg(x, y, x + 0.5, y + 0.5), seg(x + 0.5, y + 0.5, x + 5, y + 0.5))
    assert find(board(tmp_path / "p", *nodes))["status"] == "none_found"


def test_an_arc_ending_at_a_joint_ends_the_run(tmp_path: Path) -> None:
    pcb = board(tmp_path, *JOG, arc((145.5, 80.5), (145.7, 82), (146.5, 83)))
    report = find(pcb)
    assert report["findings"] == [] and report["summary"]["arcs_not_checked"] == 1


def test_lines_do_not_depend_on_file_order_or_segment_direction(tmp_path: Path) -> None:
    second = (seg(140, 90, 145, 90), seg(145, 90, 145.5, 90.5), seg(145.5, 90.5, 150, 90.5))
    first = find(board(tmp_path / "x", *JOG, *second))
    swapped = find(board(tmp_path / "y", *second, *JOG))
    reversed_dir = find(board(tmp_path / "z", seg(150, 80.5, 145.5, 80.5), seg(145.5, 80.5, 145, 80), seg(145, 80, 140, 80), *second))
    assert len([x["line"] for x in first["findings"]]) == 2 and [x["line"] for x in first["findings"]] == sorted([x["line"] for x in first["findings"]])
    assert [x["line"] for x in swapped["findings"]] == [x["line"] for x in first["findings"]] == [x["line"] for x in reversed_dir["findings"]]


def test_an_offset_equal_to_the_threshold_is_not_a_jog(tmp_path: Path) -> None:
    pcb = board(tmp_path, *JOG)
    assert find(pcb, jog_max_mm=0.5)["status"] == "none_found"
    assert find(pcb, jog_max_mm=0.5001)["status"] == "findings"


def _jog_at(x: float, y: float, layer: str = "F.Cu") -> tuple[str, ...]:
    return (seg(x - 5, y, x, y, layer), seg(x, y, x + 0.5, y + 0.5, layer), seg(x + 0.5, y + 0.5, x + 5, y + 0.5, layer))


def test_a_pad_cuts_a_joint_only_on_its_own_layers(tmp_path: Path) -> None:
    # R1 pad 1: smd roundrect 1.0 x 1.3 at (147.5, 85.5) on F.Cu only (issue 315)
    assert find(board(tmp_path / "f", *_jog_at(147.5, 85.5)))["status"] == "none_found"
    report = find(board(tmp_path / "b", *_jog_at(147.5, 85.5, "B.Cu")))
    assert report["status"] == "findings" and report["summary"]["jog"] == 1


def test_a_pad_cuts_a_joint_by_its_real_outline_not_a_circle(tmp_path: Path) -> None:
    # beside R1 pad 1 (half width 0.5) but inside the old 0.65 mm circle: not on the pad, so a jog
    assert find(board(tmp_path / "r", *_jog_at(148.05, 85.5)))["summary"]["jog"] == 1
    # J1 pad 1: rect 1.7 at (141, 86.23); its corner is outside the old 0.85 mm circle but on the pad: cut
    assert find(board(tmp_path / "j", *_jog_at(141.8, 87.03)))["status"] == "none_found"


def test_a_joint_near_a_pad_of_unproven_shape_is_cut_and_incomplete(tmp_path: Path) -> None:
    fp = ('(footprint "X:Y" (layer "F.Cu") (uuid "00000000-0000-4000-8000-00000000abcd") (at 160 90 0) '
          '(pad "1" smd trapezoid (at 0 0) (size 2 1) (rect_delta 0.2 0) (layers "F.Cu") (net 1 "VCC") '
          '(uuid "00000000-0000-4000-8000-00000000abce")))')
    report = find(board(tmp_path, fp, *_jog_at(160.2, 90.1)))
    assert report["status"] == "incomplete" and report["findings"] == []
    assert any("not proven" in r for r in report["incomplete_reasons"])
    assert find(board(tmp_path / "far", fp, *_jog_at(170, 90.1)))["status"] == "findings"
