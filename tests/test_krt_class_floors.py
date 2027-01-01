"""Issue 916: without a stated minimum the widest net class is not the minimum track width of every net."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import board_rules, write_layer
from boardproof.routers import kicad_routing_tools as krt

_BOARD = """(kicad_pcb (version 20241229) (generator "pcbnew")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
  (net 0 "") (net 1 "SIG") (net 2 "PWR")
)
"""


def _classes() -> list[dict]:
    return [
        {"name": "Default", "clearance": 0.2, "track_width": 0.25, "via_diameter": 0.6, "via_drill": 0.3},
        {"name": "Power", "clearance": 0.2, "track_width": 0.8, "via_diameter": 1.2, "via_drill": 0.6},
    ]


def _board(tmp_path: Path, rules: dict, copper: str = "") -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text(_BOARD.rstrip().removesuffix(")") + copper + "\n)\n", encoding="utf-8")
    board_rules._write_project(pcb.with_suffix(".kicad_pro"), {
        "board": {"design_settings": {"rules": rules}},
        "net_settings": {"meta": {"version": 5}, "classes": _classes(), "netclass_patterns": [{"netclass": "Power", "pattern": "PWR"}]},
    })
    return pcb


def _segment(net: int, y: int, width: float) -> str:
    return f'\n  (segment (start 1 {y}) (end 5 {y}) (width {width}) (layer "F.Cu") (net {net}))'


def _via(net: int, x: int, size: float, drill: float) -> str:
    return f'\n  (via (at {x} 9) (size {size}) (drill {drill}) (layers "F.Cu" "B.Cu") (net {net}))'


def test_without_a_minimum_the_widest_class_is_not_the_track_floor(tmp_path):
    report = krt.board_floor_overrides(_board(tmp_path, {}))
    assert report["floors"]["track_width"] == 0.2  # KiCad's value for an absent key, not the 0.8 class
    assert report["sources"]["track_width"] == "kicad_default:min_track_width"
    assert report["floors"]["clearance"] == 0.2 and report["sources"]["clearance"].startswith("board_netclass:")
    # the vias keep the largest class via, and the report says so
    assert (report["floors"]["via_diameter"], report["floors"]["via_drill"]) == (1.2, 0.6)
    assert report["sources"]["via_diameter"] == "board_netclass:Power"
    assert ["1.2" in report["notes"][0], "0.6" in report["notes"][1], len(report["notes"])] == [True, True, 2]


def test_a_stated_minimum_is_the_track_floor_and_a_stated_zero_is_none(tmp_path):
    stated = krt.board_floor_overrides(_board(tmp_path / "a", {"min_track_width": 0.15}))
    assert stated["floors"]["track_width"] == 0.15
    assert stated["sources"]["track_width"] == "board_project_rules:min_track_width"
    zero = krt.board_floor_overrides(_board(tmp_path / "b", {"min_track_width": 0.0}))
    assert "track_width" not in zero["floors"] and "track_width" in zero["omitted"]


def test_equal_class_vias_need_no_note(tmp_path):
    pcb = _board(tmp_path, {"min_via_diameter": 0.5, "min_through_hole_diameter": 0.3})
    assert krt.board_floor_overrides(pcb)["notes"] == []


def test_copper_narrower_than_its_class_is_named_per_net(tmp_path):
    before = _board(tmp_path / "in", {}, _segment(2, 1, 0.3))  # what was there is not the router's
    after = _board(tmp_path / "out", {}, _segment(2, 1, 0.3) + _segment(2, 2, 0.4) + _segment(2, 3, 0.25)
                   + _segment(1, 4, 0.25) + _via(2, 2, 0.6, 0.3) + _via(1, 4, 1.2, 0.6))
    items = krt.narrower_than_required(before, after)
    assert {(i["net"], i["kind"], i["dimension"], i["narrowest_mm"], i["required_mm"], i["count"]) for i in items} == {
        ("PWR", "track", "width", 0.25, 0.8, 2), ("PWR", "via", "diameter", 0.6, 1.2, 1),
        ("PWR", "via", "drill", 0.3, 0.6, 1)}
    assert write_layer.load(after) is not None


def test_a_net_class_that_cannot_be_resolved_refuses(tmp_path):
    before = _board(tmp_path / "in", {})
    after = _board(tmp_path / "out", {}, _segment(2, 2, 0.4))
    data = board_rules._read_project(before.with_suffix(".kicad_pro"))
    data["net_settings"]["netclass_patterns"] = [{"netclass": "Power", "pattern": "P(?=W)"}]
    board_rules._write_project(before.with_suffix(".kicad_pro"), data)
    with pytest.raises(krt.KicadRoutingToolsError, match="not known"):
        krt.narrower_than_required(before, after)


def test_without_a_project_file_no_class_is_stated(tmp_path):
    before = tmp_path / "b.kicad_pcb"
    before.write_text(_BOARD, encoding="utf-8")
    assert krt.narrower_than_required(before, before) == []
