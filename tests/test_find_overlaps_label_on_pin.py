"""find_overlaps kind label_on_pin and its check_project count (issue 523): under one grid pitch (1.27 mm) of wire between pin and label."""

from __future__ import annotations

import pytest

from boardproof import sheet_overlaps
from tests import _label_stub_fixture as fx
from tests._label_stub_fixture import RES, TOP

tools = fx.tools
_need_kicad_cli = fx._need_kicad_cli


@pytest.mark.parametrize("kind", ["label", "global", "hier"])
def test_a_label_of_each_kind_on_a_pin_is_reported_with_the_pin_and_the_part(tmp_path, tools, kind):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.on_pin(tools, sch, ("SIG", TOP, kind))
    (hit,) = fx.found(tools, sch)
    assert hit["pin"] == hit["at"] == list(TOP) and hit["length"] == 0 and hit["estimated"] is False
    assert [i["kind"] for i in hit["items"]] == ["label", "symbol"] and hit["items"][0]["text"] == "SIG" and hit["items"][1]["reference"] == "R1"
    assert "propose_label_stubs" in hit["fix"]


@pytest.mark.parametrize("length,reported", [(0.5, True), (1.26, True), (1.27, False), (2.54, False)])
def test_the_threshold_is_one_grid_pitch_of_wire(tmp_path, tools, length, reported):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    end = (TOP[0], round(TOP[1] - length, 2))
    fx.wire(tools, sch, TOP, end)
    fx.on_pin(tools, sch, ("SIG", end))
    hits = fx.found(tools, sch)
    assert bool(hits) is reported and all(h["length"] == length for h in hits), hits


def test_a_label_on_the_middle_of_a_long_wire_is_measured_along_it(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.wire(tools, sch, TOP, (TOP[0], TOP[1] - 10.16))
    fx.on_pin(tools, sch, ("NEAR", (TOP[0], TOP[1] - 1.0)), ("FAR", (TOP[0], TOP[1] - 5.08)))
    assert [(h["items"][0]["text"], h["length"]) for h in fx.found(tools, sch)] == [("NEAR", 1.0)]


@pytest.mark.parametrize("junction", [True, False])
def test_a_tee_joins_the_label_to_the_pin_only_with_a_junction(tmp_path, tools, junction):
    """A 0.5 mm wire from the pin ends on the middle of a rail; KiCad joins the two with a junction only (the netlist says which)."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    y = round(TOP[1] - 0.5, 2)
    fx.wire(tools, sch, TOP, (TOP[0], y))
    fx.wire(tools, sch, (91.44, y), (111.76, y))
    if junction:
        assert tools["add_junctions"](str(sch), [[TOP[0], y]])["status"] == "ok"
    fx.on_pin(tools, sch, ("SIG", (TOP[0] + 0.5, y)))
    assert ("R1", "1") in fx.netlist(sch).get("/SIG", {}) if junction else "/SIG" not in fx.netlist(sch)
    assert [h["length"] for h in fx.found(tools, sch)] == ([1.0] if junction else [])


@pytest.mark.parametrize("junction", [True, False])
def test_a_branch_reaches_the_pin_along_the_rail_only_with_a_junction(tmp_path, tools, junction):
    """The label is on the branch and the pin at the end of the rail: the walk has to go from the branch's end onto the middle of the rail."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    y = round(TOP[1] - 0.5, 2)
    fx.wire(tools, sch, TOP, (TOP[0], 36.83))
    fx.wire(tools, sch, (TOP[0], y), (111.76, y))
    if junction:
        assert tools["add_junctions"](str(sch), [[TOP[0], y]])["status"] == "ok"
    fx.on_pin(tools, sch, ("SIG", (TOP[0] + 0.5, y)))
    assert ("/SIG" in fx.netlist(sch)) is junction
    assert [h["length"] for h in fx.found(tools, sch)] == ([1.0] if junction else [])


def test_a_power_symbol_a_marker_and_a_free_label_are_no_finding(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {"lib_id": "power:GND", "x": 127.0, "y": 50.8, "ref": "#PWR01", "value": "GND"})
    fx.on_pin(tools, sch, ("ONPOWER", (127.0, 50.8)), ("FREE", (139.7, 50.8)))
    assert tools["add_labels"](str(sch), [{"kind": "no_connect", "x": TOP[0], "y": TOP[1], "snap": False}])["status"] == "ok"
    assert fx.found(tools, sch) == []


@pytest.mark.parametrize("by,axis,pin", [(90, None, (0.0, 5.08)), (0, "y", (5.08, 0.0)), (90, "y", (0.0, 5.08)), (90, "x", (0.0, -5.08))])
def test_the_pin_of_a_turned_and_mirrored_transistor(tmp_path, tools, by, axis, pin):
    """Device:Q_NPN's base is (-5.08, 0) in the library (y up): turned 90 counter-clockwise it lies below the origin on the sheet."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, {"lib_id": "Device:Q_NPN", "x": 101.6, "y": 50.8, "ref": "Q1", "value": "q", "rotation": by, **({"mirror": axis} if axis else {})})
    base = (round(101.6 + pin[0], 2), round(50.8 + pin[1], 2))
    fx.on_pin(tools, sch, ("BASE", base))
    assert "/BASE" in fx.netlist(sch), "the hand arithmetic of this test misses the pin"
    assert [h["pin"] for h in fx.found(tools, sch)] == [list(base)]


def test_the_kind_is_in_the_list_of_kinds():
    assert "label_on_pin" in sheet_overlaps.KINDS
