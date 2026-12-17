"""Issue 529 (and the stub gap behind issue 531): move_symbols refuses a move that leaves a pin on the body of a wire
or a wire running over a connection that is not its own, because kicad-cli does not connect a pin to a wire's middle,
so the netlist comparison cannot see it. Fixture and helpers are those of test_sheet_editing."""
from __future__ import annotations

import pytest

from boardproof import sheet_editing
from tests import test_sheet_editing as base
from tests.test_sheet_editing import _bytes, _nets

sheet = base.sheet
tools = base.tools


def _move(sch, ref, offset, mode="drag", move_wires=True, allow=False, dry_run=False):
    return sheet_editing.move("symbol", str(sch), [{"references": [ref], "offset": offset}], None, move_wires=move_wires, snap=True,
                              grid=1.27, allow_connectivity_change=allow, dry_run=dry_run, wire_mode=mode)


@pytest.mark.parametrize("move_wires", [False, True])
@pytest.mark.parametrize("allow", [False, True])
def test_a_pin_parked_on_a_wire_body_is_refused_and_writes_nothing(sheet, move_wires, allow):
    """C1 (unwired) is moved so its pin 1 lands at (60.96, 40.64), the middle of the NETA wire (50.8..76.2 at y 40.64)."""
    before = _bytes(sheet)
    result = _move(sheet, "C1", [-40.64, -6.35], move_wires=move_wires, allow=allow)
    assert result["ok"] is False and result["code"] == "drag_crosses_connection", result
    assert result["crossings"] and [60.96, 40.64] in [c["point"] for c in result["crossings"]]
    assert "nothing was written" in result["reason"]
    assert _bytes(sheet) == before


def test_the_dry_run_refuses_too(sheet):
    before = _bytes(sheet)
    result = _move(sheet, "C1", [-40.64, -6.35], dry_run=True)
    assert result["ok"] is False and result["code"] == "drag_crosses_connection", result
    assert _bytes(sheet) == before


def test_stub_mode_with_a_pin_landing_on_another_nets_wire_body_is_refused(sheet):
    """R1 moved down by 10.16: pin 1 lands at (50.8, 57.15), on the body of the GNDX wire 54.61..59.69 (a pin on a wire body)."""
    before = _bytes(sheet)
    result = _move(sheet, "R1", [0, 10.16], mode="stub")
    assert result["ok"] is False and result["code"] == "drag_crosses_connection", result
    assert _bytes(sheet) == before


def test_move_wires_false_single_symbol_over_its_own_old_wire_is_refused_when_a_pin_lands_on_it(sheet):
    """R1 down by 2.54 with move_wires false: pin 1 goes to y 49.53 (free), pin 2 to y 57.15, on the body of the wire 54.61..59.69."""
    before = _bytes(sheet)
    result = _move(sheet, "R1", [0, 2.54], move_wires=False)
    assert result["ok"] is False and result["code"] == "drag_crosses_connection", result
    assert _bytes(sheet) == before


def test_a_clean_move_still_passes_and_keeps_the_nets(sheet):
    before = _nets(sheet)
    result = _move(sheet, "C1", [10.16, 0])
    assert result["ok"] is True, result
    assert _nets(sheet) == before


def test_a_stub_along_its_own_wire_is_not_a_crossing(sheet):
    """The stub of R1 pin 2 lies on its own old wire (same net, shares the old pin end): that is a straight stub, not a crossing."""
    result = _move(sheet, "R1", [0, 2.54], mode="stub")
    assert result["ok"] is True and result["stubs"], result


def test_a_label_moved_to_an_empty_point_on_a_wire_body_is_not_refused(sheet):
    """KiCad connects a label on the middle of a wire; moving labels onto wires stays possible (the netlist check owns it).
    Labels are not crossing points, so (57.15, 40.64), empty and on the NETA wire, is accepted."""
    result = sheet_editing.move("label", str(sheet), [{"texts": ["NETA"], "to": [57.15, 40.64]}], None, move_wires=False, snap=True,
                                grid=1.27, allow_connectivity_change=True, dry_run=False)
    assert result["ok"] is True, result


def _wired_c1(sheet, tools, extra_wires=(), labels=(), junctions=(), no_connects=()):
    """C1 pin 1 (101.6, 46.99) gets a wire up to (101.6, 40.64); extras are added by the tools."""
    assert tools["add_wires"](str(sheet), [base._wire((101.6, 46.99), (101.6, 40.64)), *[base._wire(a, b) for a, b in extra_wires]])["status"] == "ok"
    if labels:
        assert tools["add_labels"](str(sheet), [{"kind": "label", "x": x, "y": y, "text": t, "snap": False} for t, x, y in labels])["status"] == "ok"
    if junctions:
        assert tools["add_junctions"](str(sheet), [list(j) for j in junctions])["status"] == "ok"
    if no_connects:
        assert tools["add_labels"](str(sheet), [{"kind": "no_connect", "x": x, "y": y, "snap": False} for x, y in no_connects])["status"] == "ok"


def _refused_at(result, point):
    assert result["ok"] is False and result["code"] == "drag_crosses_connection", result
    assert point in [c["point"] for c in result["crossings"]], result


def test_a_dragged_wire_over_a_foreign_wire_end_is_refused(sheet, tools):
    """The wire on C1 pin 1 is dragged from 46.99 to 52.07 and runs over the end (101.6, 49.53) of a foreign wire."""
    _wired_c1(sheet, tools, extra_wires=[((76.2, 49.53), (101.6, 49.53))])
    before = _bytes(sheet)
    _refused_at(_move(sheet, "C1", [0, 5.08]), [101.6, 49.53])
    assert _bytes(sheet) == before


def test_a_stub_over_a_foreign_wire_end_is_refused(sheet, tools):
    """Stub mode: the stub 46.99..52.07 runs over the foreign wire end at (101.6, 49.53); its own end 52.07 is free."""
    _wired_c1(sheet, tools, extra_wires=[((76.2, 49.53), (101.6, 49.53))])
    before = _bytes(sheet)
    _refused_at(_move(sheet, "C1", [0, 5.08], mode="stub"), [101.6, 49.53])
    assert _bytes(sheet) == before


def test_a_dragged_wire_over_a_junction_is_refused(sheet, tools):
    _wired_c1(sheet, tools, junctions=[(101.6, 49.53)])
    before = _bytes(sheet)
    _refused_at(_move(sheet, "C1", [0, 5.08]), [101.6, 49.53])
    assert _bytes(sheet) == before


def test_a_dragged_wire_over_a_no_connect_marker_is_refused(sheet, tools):
    _wired_c1(sheet, tools, no_connects=[(101.6, 49.53)])
    before = _bytes(sheet)
    _refused_at(_move(sheet, "C1", [0, 5.08]), [101.6, 49.53])
    assert _bytes(sheet) == before


def test_a_stub_over_a_sheet_pin_is_refused(sheet, tools):
    """A sheet symbol whose left border is x 101.6 has a sheet pin between 46.99 and 49.53; the stub of C1 pin 1 runs over it."""
    from boardproof import write_layer

    assert tools["create_sheets"](str(sheet), [{"file": "sub.kicad_sch"}])["status"] == "ok"
    placed = tools["add_sheet_symbols"](str(sheet), [{"file": "sub.kicad_sch", "name": "Sub", "x": 101.6, "y": 45.72, "width": 30.48, "height": 20.32,
                                                     "pins": [{"name": "SIG", "direction": "passive"}]}])
    assert placed["status"] == "ok", placed
    node = next(c for c in write_layer.load(sheet).children if not c.is_atom and c.name == "sheet")
    px, py, _a = sheet_editing._at(next(iter(node.find_children("pin"))))
    assert abs(px - 101.6) < 1e-6 and 46.99 < py < 49.53, (px, py)
    _wired_c1(sheet, tools)
    before = _bytes(sheet)
    _refused_at(_move(sheet, "C1", [0, 2.54], mode="stub"), [round(px, 2), round(py, 2)])
    assert _bytes(sheet) == before


def test_the_stub_excuse_is_narrow_a_pin_on_a_wire_that_shares_an_end_with_another_pins_stub_is_refused(sheet, tools):
    """C2 pin 1 (127, 46.99) has a wire W to (112.0, 46.99) and a stub going down 2.54. C1 (unwired) moves along x so its pin 1
    lands at (115.57, 46.99), on the body of W: W shares an end with C2's stub, which must not excuse C1's pin."""
    assert tools["add_symbols"](str(sheet), [{"lib_id": "Device:C", "x": 127.0, "y": 50.8, "ref": "C2", "value": "1u"}])["status"] == "ok"
    assert tools["add_wires"](str(sheet), [base._wire((127.0, 46.99), (111.76, 46.99))])["status"] == "ok"
    before = _bytes(sheet)
    result = sheet_editing.move("symbol", str(sheet), [{"references": ["C2"], "offset": [0, 2.54]}, {"references": ["C1"], "offset": [13.97, 0]}], None,
                                move_wires=True, snap=True, grid=1.27, allow_connectivity_change=False, dry_run=False, wire_mode="stub")
    _refused_at(result, [115.57, 46.99])
    assert _bytes(sheet) == before


def test_the_stub_excuse_needs_a_stub_two_plain_wires_sharing_an_end_are_still_crossings(sheet, tools):
    """W1 (101.6, 44.45)..(101.6, 46.99) ends on C1 pin 1; F (101.6, 44.45)..(101.6, 40.64) shares W1's end. Dragging W1's end up to 38.1
    runs it over F's far end (101.6, 40.64): neither wire is a stub, so there is no excuse."""
    assert tools["add_wires"](str(sheet), [base._wire((101.6, 46.99), (101.6, 44.45)), base._wire((101.6, 44.45), (101.6, 40.64))])["status"] == "ok"
    before = _bytes(sheet)
    _refused_at(_move(sheet, "C1", [0, -8.89]), [101.6, 40.64])
    assert _bytes(sheet) == before


def test_a_static_label_met_by_a_dragged_wire_is_not_a_crossing(sheet, tools):
    """KiCad connects a label on a wire's middle, so the netlist comparison sees it; the guard does not count labels."""
    _wired_c1(sheet, tools, labels=[("LBLX", 101.6, 49.53)])
    result = _move(sheet, "C1", [0, 5.08])
    assert result.get("code") != "drag_crosses_connection", result
    assert result.get("code") in (None, "connectivity_changed"), result


def test_a_crossing_that_was_already_there_is_not_blamed_on_the_move(sheet, tools):
    """A wire (63.5, 46.99)..(88.9, 46.99) already runs over the static pin R2.1 at (76.2, 46.99). Moving another symbol to a free spot is fine."""
    assert tools["add_wires"](str(sheet), [base._wire((63.5, 46.99), (88.9, 46.99))])["status"] == "ok"
    result = _move(sheet, "C1", [10.16, 0])
    assert result["ok"] is True, result
