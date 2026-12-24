"""compare_sheet_pins / sync_sheet_pins (GitHub issue 110) and the write lock of create_sheets and add_sheet_symbols.

Reproduction of the need (issue 89 left it open): a child sheet carries hierarchical labels, the
sheet symbol that uses it has no pins for them (or the other way round, or the direction differs),
and no tool listed that or made the pins in one call. kicad-cli's ERC reports a missing name
(``hier_label_mismatch``) but not a different direction (``sheet_authoring.interface_mismatches``).

Fixture (``root`` of tests/test_sheet_pins.py, built only through the tools): Connectors (child holds
the labels PT_A and PT_B, bidirectional, the sheet symbol has no pins) and MCU (no label, no pin).
``drifted`` adds to MCU: SER (output, in sync), CLK (pin input, label output: a direction mismatch),
OLD (a pin whose label was deleted) and EXTRA (a label, input, without a pin).

Lock gap (reproduction before the fix, through the tool wrapper): ``create_sheets`` names its file as
``root_sch``, which is not in ``gate_state._MUTATION_ARGS``, so two calls creating one file both
returned ok; ``add_sheet_symbols`` locked only ``parent_sch``, so an ``add_labels`` on the child it
rewrites was overwritten (lost update).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import sheet_pins, write_layer
from tests import test_sheet_pins as _base
from tests.test_sheet_pins import _bytes

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

# the fixtures of tests/test_sheet_pins.py, bound by name (an import of a fixture would redefine it in every parameter list)
root = _base.root
tools = _base.tools


# --------------------------------------------------------------------------- sync_sheet_pins


@pytest.mark.installed_library_tables  # issue 623: a real run as a user's machine has it
def test_sync_keeps_the_netlist_and_the_erc_baseline(root, tools, tmp_path):
    from tests.test_sheet_pins import _erc_types

    before = _erc_types(root, tmp_path)
    assert tools["sync_sheet_pins"](str(root))["ok"] is True
    after = _erc_types(root, tmp_path)
    assert after.get("hier_label_mismatch", 0) <= before.get("hier_label_mismatch", 0), (before, after)


def test_the_reload_check_fires_on_a_corrupted_sync_write(root, tools, monkeypatch):
    real = write_layer.load
    before = _bytes(root.parent)

    def corrupt(path):
        node = real(path)
        # only the temporary sibling of the real parent (not the scratch copies of the staged checks): the verify of the real save
        if ".tmp" in Path(path).name and Path(path).resolve().parent == root.resolve().parent:
            node.children.pop()
        return node

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = tools["sync_sheet_pins"](str(root))
    monkeypatch.undo()
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert _bytes(root.parent) == before
    assert not [p for p in root.parent.iterdir() if p.name.endswith(".tmp")]


def test_the_staged_check_fires_when_sync_touches_more_than_it_selected(root, tools, monkeypatch):
    before = _bytes(root.parent)
    real = sheet_pins._plan_add

    def greedy(session, specs):
        real(session, specs)
        session.plan.parent.children.pop()  # a top-level node of the parent vanishes

    monkeypatch.setattr(sheet_pins, "_plan_add", greedy)
    result = tools["sync_sheet_pins"](str(root))
    monkeypatch.undo()
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert _bytes(root.parent) == before
