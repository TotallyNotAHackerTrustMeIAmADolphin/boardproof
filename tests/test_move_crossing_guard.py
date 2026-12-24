"""Issue 529 (and the stub gap behind issue 531): move_symbols refuses a move that leaves a pin on the body of a wire
or a wire running over a connection that is not its own, because kicad-cli does not connect a pin to a wire's middle,
so the netlist comparison cannot see it. Fixture and helpers are those of test_sheet_editing."""
from __future__ import annotations

import pytest

from boardproof import sheet_editing
from tests import test_sheet_editing as base
from tests.test_sheet_editing import _bytes

sheet = base.sheet
tools = base.tools


def _move(sch, ref, offset, mode="drag", move_wires=True, allow=False, dry_run=False):
    return sheet_editing.move("symbol", str(sch), [{"references": [ref], "offset": offset}], None, move_wires=move_wires, snap=True,
                              grid=1.27, allow_connectivity_change=allow, dry_run=dry_run, wire_mode=mode)


@pytest.mark.parametrize("move_wires", [False])
@pytest.mark.parametrize("allow", [True])
def test_a_pin_parked_on_a_wire_body_is_refused_and_writes_nothing(sheet, move_wires, allow):
    """C1 (unwired) is moved so its pin 1 lands at (60.96, 40.64), the middle of the NETA wire (50.8..76.2 at y 40.64)."""
    before = _bytes(sheet)
    result = _move(sheet, "C1", [-40.64, -6.35], move_wires=move_wires, allow=allow)
    assert result["ok"] is False and result["code"] == "drag_crosses_connection", result
    assert result["crossings"] and [60.96, 40.64] in [c["point"] for c in result["crossings"]]
    assert "nothing was written" in result["reason"]
    assert _bytes(sheet) == before


def test_stub_mode_with_a_pin_landing_on_another_nets_wire_body_is_refused(sheet):
    """R1 moved down by 10.16: pin 1 lands at (50.8, 57.15), on the body of the GNDX wire 54.61..59.69 (a pin on a wire body)."""
    before = _bytes(sheet)
    result = _move(sheet, "R1", [0, 10.16], mode="stub")
    assert result["ok"] is False and result["code"] == "drag_crosses_connection", result
    assert _bytes(sheet) == before
