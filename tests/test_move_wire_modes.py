"""Issue 269: move_symbols wire_mode "elbow" and "stub", add_wires auto_junction.
Fixture and helpers are those of test_sheet_editing (R2 at (76.2, 50.8), pins at y 46.99 and 54.61, vertical stubs)."""
from __future__ import annotations

from boardproof import sheet_editing
from tests import test_sheet_editing as base
from tests.test_sheet_editing import _nets, _nodes

sheet = base.sheet   # the fixtures of test_sheet_editing, by name
tools = base.tools


def _move(sheet, offset, mode, ref="R2", move_wires=True):
    return sheet_editing.move("symbol", str(sheet), [{"references": [ref], "offset": offset}], None, move_wires=move_wires, snap=True,
                              grid=1.27, allow_connectivity_change=False, dry_run=False, wire_mode=mode)


def _segments(sch):
    return {tuple(sorted(tuple(round(v, 3) for v in (xy.get_float(0), xy.get_float(1))) for xy in w.find_children("pts")[0].find_children("xy")))
            for w in _nodes(sch, "wire")}


def test_elbow_replaces_the_slanted_wire_by_a_right_angle_jog_and_keeps_the_nets(sheet):
    before = _nets(sheet)
    result = _move(sheet, [2.54, 0], "elbow")
    assert result["ok"] is True and result["slanted"] == [], result
    assert len(result["elbows"]) == 2   # the two stubs at R2's pins
    for w in _segments(sheet):
        assert w[0][0] == w[1][0] or w[0][1] == w[1][1], w   # every wire horizontal or vertical
    assert _nets(sheet) == before
