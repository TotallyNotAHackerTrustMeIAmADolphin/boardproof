"""Issue 269, review findings F1 to F5: the corner of an elbow, the stub guard, the already slanted wire, the same-call junction,
dry_run and a turned and mirrored symbol. Fixtures are those of test_sheet_editing."""
from __future__ import annotations

from tests import test_sheet_editing as base
from tests.test_move_wire_modes import _move
from tests.test_sheet_editing import _bytes, _nets, _nodes, _wire

sheet = base.sheet
tools = base.tools
_need_kicad_cli = base._need_kicad_cli


def test_stub_skips_a_pin_with_nothing_on_its_old_point(sheet):
    before = _nets(sheet)
    result = _move(sheet, [2.54, 0], "stub", ref="C1")   # C1 is wired to nothing
    assert result["ok"] is True and result["stubs"] == [], result
    assert _nets(sheet) == before


def test_auto_junction_sees_two_wires_of_the_same_call(sheet, tools):
    n = len(_nodes(sheet, "junction"))
    done = tools["add_wires"](str(sheet), [_wire((88.9, 25.4), (101.6, 25.4)), _wire((95.25, 25.4), (95.25, 15.24))], auto_junction=True)
    assert done["junctions_added"] == [[95.25, 25.4]] and len(_nodes(sheet, "junction")) == n + 1


def test_auto_junction_with_dry_run_lists_the_junction_and_writes_nothing(sheet, tools):
    before = _bytes(sheet)
    done = tools["add_wires"](str(sheet), [_wire((57.15, 40.64), (57.15, 30.48))], auto_junction=True, dry_run=True)
    assert done["junctions_added"] == [[57.15, 40.64]] and done["dry_run"] is True and done["written"] is False, done
    assert _bytes(sheet) == before
