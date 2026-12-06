"""find_track_width_changes (src/boardproof/track_width_changes.py; GitHub issue 305).

Fixture: the ``simple_led`` board with hand-written segment, arc and via nodes added through the write layer, as in
tests/test_track_jogs.py (nets VCC 1, LED_ANODE 2, GND 3; coordinates far from the pads).
"""

from __future__ import annotations

from pathlib import Path

from tests.test_track_jogs import arc, board, via

from boardproof import raw_geometry, track_width_changes, write_layer

_N = iter(range(50_000, 60_000))


def seg(x1, y1, x2, y2, width=0.25, layer="F.Cu", net=1) -> str:
    return (f'(segment (start {x1} {y1}) (end {x2} {y2}) (width {width}) (layer "{layer}") (net {net}) '
            f'(uuid "00000000-0000-4000-8000-{next(_N):012d}"))')


def find(pcb: Path, **kw) -> dict:
    return track_width_changes.find_track_width_changes(pcb, **kw)


STEP = (seg(140, 80, 145, 80, 0.25), seg(145, 80, 152, 80, 0.45))


def test_a_width_change_on_a_straight_run_is_listed_with_widths_and_lengths(tmp_path: Path) -> None:
    report = find(board(tmp_path, *STEP))
    assert report["status"] == "findings", report
    [item] = report["findings"]
    assert item["net"] == "VCC" and item["layer"] == "F.Cu" and item["joint"] == [145.0, 80.0]
    assert item["widths_mm"] == [0.25, 0.45] and item["lengths_mm"] == [5.0, 7.0]
    assert [x["line"] for x in report["findings"]] == ["VCC\tF.Cu\t(145.0000, 80.0000)\twidth 0.2500 -> 0.4500 mm\tlength 5.0000 + 7.0000 mm"]
    assert report["summary"]["width_changes"] == 1 and report["summary"]["coverage_complete"] is True


def test_the_same_width_or_a_corner_is_not_a_width_change(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145, 80, 150, 80), seg(140, 90, 145, 90, 0.25), seg(145, 90, 145, 95, 0.45))
    report = find(pcb)
    assert report["status"] == "none_found" and report["summary"]["segments_checked"] == 4


def test_a_near_straight_joint_follows_the_tolerance(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80.01, 0.25), seg(145, 80.01, 150, 80, 0.45))  # joint 0.01 mm off the line
    assert find(pcb)["status"] == "none_found"
    assert find(pcb, straight_tol_mm=0.0099)["status"] == "none_found"
    assert find(pcb, straight_tol_mm=0.0101)["status"] == "findings"


def test_a_fold_back_is_not_a_straight_run(tmp_path: Path) -> None:
    # the outer ends are on the line, but the joint lies beyond them: the track turns back
    pcb = board(tmp_path, seg(140, 80, 145, 80, 0.25), seg(145, 80, 142, 80, 0.45))
    assert find(pcb)["status"] == "none_found"


def test_a_via_a_pad_a_branch_or_a_t_touch_at_the_joint_cuts_it(tmp_path: Path) -> None:
    assert find(board(tmp_path / "v", *STEP, via(145, 80)))["status"] == "none_found"
    assert find(board(tmp_path / "v2", *STEP, via(145, 80, net=2)))["status"] == "findings"  # another net's via is not a joint
    assert find(board(tmp_path / "b", *STEP, seg(145, 80, 145, 86)))["status"] == "none_found"
    assert find(board(tmp_path / "t", *STEP, seg(145, 77, 145, 83)))["status"] == "none_found"  # interior passes the joint
    assert find(board(tmp_path / "t2", *STEP, seg(145, 77, 145, 83, net=2)))["status"] == "findings"
    assert find(board(tmp_path / "t3", *STEP, seg(145, 77, 145, 83, layer="B.Cu")))["status"] == "findings"
    pcb = board(tmp_path / "p0")
    pad = next(p for fp in raw_geometry.read_footprints(write_layer.load(pcb)) for p in fp.pads if p.number == "1")
    x, y = pad.at_mm
    assert find(board(tmp_path / "p", seg(x - 5, y, x, y, 0.25), seg(x, y, x + 5, y, 0.45)))["status"] == "none_found"


def test_an_arc_end_at_the_joint_cuts_it_and_an_arc_without_finding_is_incomplete(tmp_path: Path) -> None:
    report = find(board(tmp_path, *STEP, arc((145, 80), (146, 81), (147, 83))))
    assert report["findings"] == [] and report["status"] == "incomplete" and report["summary"]["arcs_not_checked"] == 1
    other = find(board(tmp_path / "o", *STEP, arc((160, 90), (161, 91), (162, 93))))
    assert other["status"] == "findings" and other["summary"]["coverage_complete"] is False


def test_unreadable_items_and_missing_layers_are_incomplete_never_none_found(tmp_path: Path) -> None:
    nowidth = '(segment (start 140 80) (end 145 80) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-0000000fffff"))'
    report = find(board(tmp_path, nowidth))
    assert report["status"] == "incomplete" and report["unreadable"]
    assert find(board(tmp_path / "g", seg(140, 80, 145, 80, layer="In9.Cu")))["status"] == "incomplete"
    noend = '(segment (start 140 80) (width 0.2) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-0000000ffffe"))'
    mixed = find(board(tmp_path / "m", *STEP, noend))
    assert mixed["status"] == "findings" and mixed["summary"]["coverage_complete"] is False and mixed["incomplete_reasons"]


def test_net_filter_unknown_nets_and_an_empty_board(tmp_path: Path) -> None:
    pcb = board(tmp_path, *STEP, seg(140, 90, 145, 90, 0.2, net=3), seg(145, 90, 150, 90, 0.3, net=3))
    assert [i["net"] for i in find(pcb, nets=["GND"])["findings"]] == ["GND"]
    nope = find(pcb, nets=["NOPE"])
    assert nope["status"] == "nothing_checked" and nope["unknown_nets"] == ["NOPE"]
    mixed = find(pcb, nets=["GND", "NOPE"])
    assert mixed["status"] == "findings" and mixed["summary"]["coverage_complete"] is False
    assert find(board(tmp_path / "e"))["status"] == "nothing_checked"


def test_lines_are_sorted_and_independent_of_file_order_and_direction(tmp_path: Path) -> None:
    other = (seg(140, 90, 145, 90, 0.2, net=3), seg(145, 90, 150, 90, 0.3, net=3))
    first = find(board(tmp_path / "x", *STEP, *other))
    second = find(board(tmp_path / "y", seg(150, 90, 145, 90, 0.3, net=3), seg(145, 90, 140, 90, 0.2, net=3),
                        seg(152, 80, 145, 80, 0.45), seg(145, 80, 140, 80, 0.25)))
    assert len([x["line"] for x in first["findings"]]) == 2 and [x["line"] for x in first["findings"]] == sorted([x["line"] for x in first["findings"]]) == [x["line"] for x in second["findings"]]
    assert "uuid" not in "".join([x["line"] for x in first["findings"]]) and "00000000" not in "".join([x["line"] for x in first["findings"]])


def test_bad_parameters_and_missing_file_are_errors(tmp_path: Path) -> None:
    pcb = board(tmp_path, *STEP)
    for kw in ({"straight_tol_mm": 0}, {"straight_tol_mm": -1}, {"straight_tol_mm": float("nan")}, {"straight_tol_mm": True},
               {"straight_tol_mm": 0.6}, {"nets": []}, {"nets": [1]}, {"nets": "VCC"}):
        assert find(pcb, **kw)["status"] == "error", kw
    assert find(pcb, straight_tol_mm=0.5)["status"] == "findings"
    assert find(tmp_path / "missing.kicad_pcb")["status"] == "error"


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = board(tmp_path, *STEP)
    before = pcb.read_bytes()
    find(pcb)
    assert pcb.read_bytes() == before


def test_kicad_demo_pic_programmer_checked_against_the_raw_tokens(kicad_demos_dir: Path) -> None:
    """Read from the install, never written. Figures measured with KiCad 10.0.7's demo (a baseline, not a target)."""
    pcb = kicad_demos_dir / "pic_programmer" / "pic_programmer.kicad_pcb"
    report = find(pcb)
    s = report["summary"]
    assert (report["status"], s["segments_checked"], s["arcs_not_checked"], s["coverage_complete"]) == (EXPECTED_STATUS, 370, 0, True)
    assert s["width_changes"] == EXPECTED_COUNT
    widths = {}
    for c in write_layer.load(pcb).children:
        if not c.is_atom and c.name == "segment":
            for end in ("start", "end"):
                widths.setdefault((tuple(float(v) for v in c.find(end).values[:2]), str(c.find("layer").values[0])), []).append(
                    float(c.find("width").values[0]))
    for item in report["findings"]:
        assert sorted(widths[(tuple(item["joint"]), item["layer"])]) == sorted(item["widths_mm"])
    assert "/DATA-RB7	B.Cu	(205.7400, 52.0700)	width 0.5000 -> 0.4318 mm	length 5.7150 + 3.8100 mm" in [x["line"] for x in report["findings"]]
    assert [x["line"] for x in find(pcb)["findings"]] == [x["line"] for x in report["findings"]]


EXPECTED_STATUS, EXPECTED_COUNT = "findings", 8


def test_two_changes_of_one_net_are_sorted_whatever_the_file_order(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 90, 145, 90, 0.2), seg(145, 90, 150, 90, 0.3), *STEP))
    assert [f["joint"] for f in report["findings"]] == [[145.0, 80.0], [145.0, 90.0]]


def test_not_checked_names_the_straightness_limit_and_its_parameter() -> None:
    assert any("more than straight_tol_mm off" in t and "straight_tol_mm" in t for t in track_width_changes.NOT_CHECKED)


def test_a_joint_inside_the_long_half_of_a_rectangular_pad_is_cut(tmp_path: Path) -> None:
    # simple_led pad at (147.5, 85.5), size 1.0 x 1.3: the joint is 0.6 mm from its centre, beyond the short half 0.5
    pcb = board(tmp_path, seg(145, 86.1, 147.5, 86.1, 0.25), seg(147.5, 86.1, 150.5, 86.1, 0.45))
    assert find(pcb)["status"] == "none_found"


def test_a_segment_and_its_reverse_with_another_width_do_not_raise(tmp_path: Path) -> None:
    report = find(board(tmp_path, seg(140, 80, 145, 80, 0.25), seg(145, 80, 140, 80, 0.45)))
    assert report["status"] == "none_found" and report["findings"] == []


def _change_at(x: float, y: float, layer: str = "F.Cu") -> tuple[str, ...]:
    return (seg(x - 5, y, x, y, 0.25, layer), seg(x, y, x + 5, y, 0.45, layer))


def test_a_pad_cuts_a_joint_only_on_its_own_layers(tmp_path: Path) -> None:
    # R1 pad 1: smd roundrect 1.0 x 1.3 at (147.5, 85.5) on F.Cu only (issue 315)
    assert find(board(tmp_path / "f", *_change_at(147.5, 85.5)))["status"] == "none_found"
    assert find(board(tmp_path / "b", *_change_at(147.5, 85.5, "B.Cu")))["summary"]["width_changes"] == 1


def test_a_pad_cuts_a_joint_by_its_real_outline_not_a_circle(tmp_path: Path) -> None:
    # beside R1 pad 1 (half width 0.5) but inside the old 0.65 mm circle: a width change
    assert find(board(tmp_path / "r", *_change_at(148.05, 85.5)))["summary"]["width_changes"] == 1
    # J1 pad 1: rect 1.7 at (141, 86.23); its corner is outside the old 0.85 mm circle but on the pad: cut
    assert find(board(tmp_path / "j", *_change_at(141.8, 87.03)))["status"] == "none_found"


def test_a_joint_near_a_pad_of_unproven_shape_is_cut_and_incomplete(tmp_path: Path) -> None:
    fp = ('(footprint "X:Y" (layer "F.Cu") (uuid "00000000-0000-4000-8000-00000000abcd") (at 160 90 0) '
          '(pad "1" smd custom (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VCC") '
          '(uuid "00000000-0000-4000-8000-00000000abce")))')
    report = find(board(tmp_path, fp, *_change_at(160.2, 90.1)))
    assert report["status"] == "incomplete" and report["findings"] == []
    assert any("not proven" in r for r in report["incomplete_reasons"])
    assert find(board(tmp_path / "far", fp, *_change_at(170, 90.1)))["status"] == "findings"
