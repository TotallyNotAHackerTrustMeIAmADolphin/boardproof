"""find_track_jogs (src/boardproof/track_jogs.py; GitHub issue 297).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; copper F.Cu and B.Cu, pads near x 141 and 154) plus
hand-written ``(segment ...)`` and ``(arc ...)`` nodes added through the write layer. Coordinates are far from the pads.
"""

from __future__ import annotations

import json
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


def test_a_different_net_or_layer_at_the_same_point_does_not_join(tmp_path: Path) -> None:
    other_layer = (seg(140, 80, 145, 80), seg(145, 80, 145.5, 80.5, layer="B.Cu"), seg(145.5, 80.5, 150, 80.5))
    assert find(board(tmp_path, *other_layer))["status"] == "none_found"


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


def test_an_arc_ending_at_a_joint_ends_the_run(tmp_path: Path) -> None:
    pcb = board(tmp_path, *JOG, arc((145.5, 80.5), (145.7, 82), (146.5, 83)))
    report = find(pcb)
    assert report["findings"] == [] and report["summary"]["arcs_not_checked"] == 1


def test_an_offset_equal_to_the_threshold_is_not_a_jog(tmp_path: Path) -> None:
    pcb = board(tmp_path, *JOG)
    assert find(pcb, jog_max_mm=0.5)["status"] == "none_found"
    assert find(pcb, jog_max_mm=0.5001)["status"] == "findings"


def _jog_at(x: float, y: float, layer: str = "F.Cu") -> tuple[str, ...]:
    return (seg(x - 5, y, x, y, layer), seg(x, y, x + 0.5, y + 0.5, layer), seg(x + 0.5, y + 0.5, x + 5, y + 0.5, layer))


def test_a_joint_near_a_pad_of_unproven_shape_is_cut_and_incomplete(tmp_path: Path) -> None:
    fp = ('(footprint "X:Y" (layer "F.Cu") (uuid "00000000-0000-4000-8000-00000000abcd") (at 160 90 0) '
          '(pad "1" smd trapezoid (at 0 0) (size 2 1) (rect_delta 0.2 0) (layers "F.Cu") (net 1 "VCC") '
          '(uuid "00000000-0000-4000-8000-00000000abce")))')
    report = find(board(tmp_path, fp, *_jog_at(160.2, 90.1)))
    assert report["status"] == "incomplete" and report["findings"] == []
    assert any("not proven" in r for r in report["incomplete_reasons"])
    assert find(board(tmp_path / "far", fp, *_jog_at(170, 90.1)))["status"] == "findings"


def test_a_jog_whose_straight_piece_crosses_a_foreign_track_is_blocked_at_distance_0(tmp_path: Path) -> None:
    report = find(board(tmp_path, *JOG, seg(147, 79, 147, 82, net=3)))
    [item] = report["findings"]
    piece = item["straight_piece"]
    assert piece["status"] == "blocked" and piece["distance_mm"] == 0.0 and piece["nearest"] == "track GND", piece
    assert piece["required_mm"] == 0.2 and piece["width_mm"] == 0.25 and piece["meets_clearance"] is False


def test_a_jog_whose_straight_piece_is_far_from_foreign_copper_is_free(tmp_path: Path) -> None:
    report = find(board(tmp_path, *JOG, seg(140, 83, 150, 83, net=3)))
    piece = report["findings"][0]["straight_piece"]
    assert piece["status"] == "free", piece
    # 3 mm away is beyond the search reach (largest clearance + 1 mm): not looked at, distance_mm null
    assert piece["distance_mm"] is None and piece["meets_clearance"] is True and piece["required_mm"] == 0.2


# --- issue 366: the straight replacement piece of a jog, measured against foreign copper on its layer ---

def test_an_unmeasurable_foreign_arc_near_the_piece_is_unknown_never_free(tmp_path: Path) -> None:
    pcb = board(tmp_path, *JOG, arc((147, 79.4), (147.3, 79.3), (147.6, 79.4), net=3),
                arc((147, 81.1), (147.3, 81.2), (147.6, 81.1), net=3))
    piece = find(pcb)["findings"][0]["straight_piece"]
    assert piece["status"] == "unknown" and piece["meets_clearance"] is None and piece["reasons"], piece


def test_the_clearance_is_the_larger_of_the_two_nets(tmp_path: Path) -> None:
    # GND tracks 0.3 mm edge to edge from both straight pieces: free under Default 0.2, blocked once GND's class asks 0.5
    pcb = board(tmp_path, *JOG, seg(140, 79.45, 150, 79.45, net=3), seg(140, 81.05, 150, 81.05, net=3))
    assert find(pcb)["findings"][0]["straight_piece"]["status"] == "free"
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    classes = data["net_settings"]["classes"]
    classes.append({**classes[0], "name": "Wide", "clearance": 0.5, "priority": 0})
    data["net_settings"]["netclass_patterns"] = [{"netclass": "Wide", "pattern": "GND"}]
    write_layer.save_project(data, pro)
    piece = find(pcb)["findings"][0]["straight_piece"]
    assert piece["status"] == "blocked" and piece["required_mm"] == 0.5 and abs(piece["distance_mm"] - 0.3) < 1e-6, piece


def test_without_a_project_file_the_clearance_is_unknown(tmp_path: Path) -> None:
    pcb = board(tmp_path, *JOG, seg(140, 83, 150, 83, net=3))
    pcb.with_suffix(".kicad_pro").unlink()
    piece = find(pcb)["findings"][0]["straight_piece"]
    assert piece["status"] == "unknown" and piece["required_mm"] is None, piece


def test_a_large_via_whose_centre_is_far_but_copper_is_inside_the_clearance_is_kept(tmp_path: Path) -> None:
    # via diameter 3 mm on both sides of the jog: centre 1.765 mm from each piece's centreline, copper edge 0.14 mm from its edge
    big = [f'(via (at 147 {y}) (size 3) (drill 0.3) (layers "F.Cu" "B.Cu") (net 3) (uuid "00000000-0000-4000-8000-{next(_N):012d}"))'
           for y in (80 - 1.765, 80.5 + 1.765)]
    piece = find(board(tmp_path, *JOG, *big))["findings"][0]["straight_piece"]
    assert piece["status"] == "blocked" and abs(piece["distance_mm"] - 0.14) < 1e-6 and piece["nearest"] == "via GND", piece


def test_a_kicad_9_zone_with_a_net_number_is_read_through_the_net_table(tmp_path: Path) -> None:
    zone = ('(zone (net 3) (net_name "GND") (layer "F.Cu") (uuid "00000000-0000-4000-8000-00000000fe01") '
            '(polygon (pts (xy 146 78) (xy 148 78) (xy 148 83) (xy 146 83))) '
            '(filled_polygon (layer "F.Cu") (pts (xy 146 78) (xy 148 78) (xy 148 83) (xy 146 83))))')
    piece = find(board(tmp_path, *JOG, zone))["findings"][0]["straight_piece"]
    assert piece["status"] == "blocked" and piece["nearest"] == "zone fill GND" and piece["reasons"] == [], piece


def test_copper_far_outside_the_reach_is_never_measured(tmp_path: Path, monkeypatch) -> None:
    # load-independent run-time guard: the piece looks only at items whose box meets its own box grown by the reach
    far = [seg(100, 100 + i, 110, 100 + i, net=3) for i in range(20)]
    measured: list = []
    real = track_jogs.shape_distance
    monkeypatch.setattr(track_jogs, "shape_distance", lambda a, ac, b, bc, **kw: measured.append(b) or real(a, ac, b, bc, **kw))
    report = find(board(tmp_path, *JOG, seg(140, 81.05, 150, 81.05, net=3), *far))
    assert report["findings"][0]["straight_piece"]["nearest"] == "track GND"
    assert measured and all(p[1] < 90 for pts in measured for p in pts), measured


def test_an_unreadable_zone_fill_makes_the_pieces_on_its_layer_unknown(tmp_path: Path) -> None:
    zone = ('(zone (net 3) (net_name "GND") (layer "F.Cu") (uuid "00000000-0000-4000-8000-00000000fe02") '
            '(polygon (pts (xy 100 100) (xy 101 100) (xy 101 101))) '
            '(filled_polygon (layer "F.Cu") (pts)))')
    # KiCad itself refuses this file, so it is fed to the reader as parsed nodes, never written
    root = write_layer.load(board(tmp_path, *JOG))
    root.append(parse_string(zone))
    copper = track_jogs._ForeignCopper({}, [], [], [], root, raw_geometry.net_table(root), [], 0, 1.2)
    piece = copper.measure("VCC", "F.Cu", (140, 80), (150, 80), 0.25, lambda _a, _b: (0.2, None))
    assert piece["status"] == "unknown" and any("zone fill" in r for r in piece["reasons"]), piece
    assert copper.measure("VCC", "B.Cu", (140, 80), (150, 80), 0.25, lambda _a, _b: (0.2, None))["status"] == "free"


def test_a_jog_with_a_parallel_foreign_track_within_the_pitch_is_in_a_bundle(tmp_path: Path) -> None:
    report = find(board(tmp_path, *JOG, seg(140, 80.9, 150, 80.9, net=3)))
    [item] = report["findings"]
    assert item["straight_piece"]["from"][1] == 80.0  # the chosen piece lies on S1's line, 0.9 mm from the GND track
    assert item["in_bundle"] is True and item["bundle_neighbours"] == [{"net": "GND", "distance_mm": 0.9}], item
    assert report["summary"]["jogs_in_bundle"] == 1


def test_a_jog_with_no_parallel_foreign_track_within_the_pitch_is_not_in_a_bundle(tmp_path: Path) -> None:
    report = find(board(tmp_path, *JOG, seg(140, 81.6, 150, 81.6, net=3), seg(147, 78, 147, 79, net=3)))
    [item] = report["findings"]
    assert item["in_bundle"] is False and item["bundle_neighbours"] == [] and report["summary"]["jogs_in_bundle"] == 0


# --- issue 372: whether a jog lies in a bundle (report_track_bundles' neighbour test beside its straight piece) ---

def test_an_unreadable_track_makes_a_jog_without_neighbours_unknown_never_false(tmp_path: Path) -> None:
    broken = '(segment (start 140 80) (width 0.25) (layer "F.Cu") (net 3) (uuid "00000000-0000-4000-8000-0000000fffff"))'
    [item] = find(board(tmp_path, *JOG, broken))["findings"]
    assert item["in_bundle"] is None and item["in_bundle_reason"], item


def test_a_foreign_arc_near_a_jog_without_neighbours_makes_it_unknown(tmp_path: Path) -> None:
    [item] = find(board(tmp_path, *JOG, arc((147, 80.6), (147.3, 80.8), (147.6, 80.6), net=3)))["findings"]
    assert item["in_bundle"] is None and "arc" in item["in_bundle_reason"], item
