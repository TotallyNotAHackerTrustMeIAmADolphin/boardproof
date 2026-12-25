"""find_overlaps kind label_on_pin and its check_project count (issue 523): under one grid pitch (1.27 mm) of wire between pin and label."""

from __future__ import annotations


from boardproof import sheet_overlaps
from tests import _label_stub_fixture as fx
from tests._label_stub_fixture import RES, TOP

tools = fx.tools
_need_kicad_cli = fx._need_kicad_cli


def test_a_label_on_the_middle_of_a_long_wire_is_measured_along_it(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.wire(tools, sch, TOP, (TOP[0], TOP[1] - 10.16))
    fx.on_pin(tools, sch, ("NEAR", (TOP[0], TOP[1] - 1.0)), ("FAR", (TOP[0], TOP[1] - 5.08)))
    assert [(h["items"][0]["text"], h["length"]) for h in fx.found(tools, sch)] == [("NEAR", 1.0)]


def test_a_power_symbol_a_marker_and_a_free_label_are_no_finding(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {"lib_id": "power:GND", "x": 127.0, "y": 50.8, "ref": "#PWR01", "value": "GND"})
    fx.on_pin(tools, sch, ("ONPOWER", (127.0, 50.8)), ("FREE", (139.7, 50.8)))
    assert tools["add_labels"](str(sch), [{"kind": "no_connect", "x": TOP[0], "y": TOP[1], "snap": False}])["status"] == "ok"
    assert fx.found(tools, sch) == []


def test_the_kind_is_in_the_list_of_kinds():
    assert "label_on_pin" in sheet_overlaps.KINDS
