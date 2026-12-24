"""find_track_width_changes (src/boardproof/track_width_changes.py; GitHub issue 305).

Fixture: the ``simple_led`` board with hand-written segment, arc and via nodes added through the write layer, as in
tests/test_track_jogs.py (nets VCC 1, LED_ANODE 2, GND 3; coordinates far from the pads).
"""

from __future__ import annotations

from pathlib import Path

from tests.test_track_jogs import arc, board

from boardproof import track_width_changes

_N = iter(range(50_000, 60_000))


def seg(x1, y1, x2, y2, width=0.25, layer="F.Cu", net=1) -> str:
    return (f'(segment (start {x1} {y1}) (end {x2} {y2}) (width {width}) (layer "{layer}") (net {net}) '
            f'(uuid "00000000-0000-4000-8000-{next(_N):012d}"))')


def find(pcb: Path, **kw) -> dict:
    return track_width_changes.find_track_width_changes(pcb, **kw)


STEP = (seg(140, 80, 145, 80, 0.25), seg(145, 80, 152, 80, 0.45))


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


def test_bad_parameters_and_missing_file_are_errors(tmp_path: Path) -> None:
    pcb = board(tmp_path, *STEP)
    for kw in ({"straight_tol_mm": 0}, {"straight_tol_mm": -1}, {"straight_tol_mm": float("nan")}, {"straight_tol_mm": True},
               {"straight_tol_mm": 0.6}, {"nets": []}, {"nets": [1]}, {"nets": "VCC"}):
        assert find(pcb, **kw)["status"] == "error", kw
    assert find(pcb, straight_tol_mm=0.5)["status"] == "findings"
    assert find(tmp_path / "missing.kicad_pcb")["status"] == "error"


def test_not_checked_names_the_straightness_limit_and_its_parameter() -> None:
    assert any("more than straight_tol_mm off" in t and "straight_tol_mm" in t for t in track_width_changes.NOT_CHECKED)


def _change_at(x: float, y: float, layer: str = "F.Cu") -> tuple[str, ...]:
    return (seg(x - 5, y, x, y, 0.25, layer), seg(x, y, x + 5, y, 0.45, layer))


def test_a_joint_near_a_pad_of_unproven_shape_is_cut_and_incomplete(tmp_path: Path) -> None:
    fp = ('(footprint "X:Y" (layer "F.Cu") (uuid "00000000-0000-4000-8000-00000000abcd") (at 160 90 0) '
          '(pad "1" smd custom (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VCC") '
          '(uuid "00000000-0000-4000-8000-00000000abce")))')
    report = find(board(tmp_path, fp, *_change_at(160.2, 90.1)))
    assert report["status"] == "incomplete" and report["findings"] == []
    assert any("not proven" in r for r in report["incomplete_reasons"])
    assert find(board(tmp_path / "far", fp, *_change_at(170, 90.1)))["status"] == "findings"
