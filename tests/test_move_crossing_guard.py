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


def test_stub_mode_over_another_nets_wire_is_refused(sheet):
    """R1 moved down by 10.16: the stub of pin 1 would run over the end of the GNDX wire at (50.8, 54.61)."""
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


def test_a_label_moved_onto_a_wire_body_is_not_refused(sheet):
    """KiCad connects a label on the middle of a wire; moving labels onto wires stays possible (the netlist check owns it)."""
    result = sheet_editing.move("label", str(sheet), [{"texts": ["GNDX"], "to": [63.5, 40.64]}], None, move_wires=False, snap=True,
                                grid=1.27, allow_connectivity_change=True, dry_run=False)
    assert result.get("code") != "drag_crosses_connection", result
