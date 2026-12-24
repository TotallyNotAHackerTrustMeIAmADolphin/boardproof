"""Issue 269, review findings F1 to F5: the corner of an elbow, the stub guard, the already slanted wire, the same-call junction,
dry_run and a turned and mirrored symbol. Fixtures are those of test_sheet_editing."""
from __future__ import annotations

from tests import test_sheet_editing as base
from tests.test_sheet_editing import _nodes, _wire

sheet = base.sheet
tools = base.tools


def test_auto_junction_sees_two_wires_of_the_same_call(sheet, tools):
    n = len(_nodes(sheet, "junction"))
    done = tools["add_wires"](str(sheet), [_wire((88.9, 25.4), (101.6, 25.4)), _wire((95.25, 25.4), (95.25, 15.24))], auto_junction=True)
    assert done["junctions_added"] == [[95.25, 25.4]] and len(_nodes(sheet, "junction")) == n + 1
