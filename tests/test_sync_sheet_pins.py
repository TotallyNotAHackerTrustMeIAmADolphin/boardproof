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

import threading
import time
from pathlib import Path

import pytest

from boardproof import sheet_authoring, sheet_pins, write_layer
from tests import test_sheet_pins as _base
from tests.test_sheet_pins import _bytes

# the fixtures of tests/test_sheet_pins.py, bound by name (an import of a fixture would redefine it in every parameter list)
root = _base.root
tools = _base.tools
_need_kicad_cli = _base._need_kicad_cli


def _wrapped() -> dict:
    """The schematic tools registered the way the server does (``server._gate_every_toolset_tool``: the annotations
    dict reaches ``attach_gate_field``, so a read-only tool is not serialised)."""
    from mcp.server.mcpserver import MCPServer

    from boardproof import gate_state, server
    from boardproof.toolsets import schematic as schematic_toolset

    mcp = MCPServer("test")
    server._gate_every_toolset_tool(mcp, gate_state.GateState())
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def drifted(root, tools) -> Path:
    mcu = root.parent / "mcu.kicad_sch"
    added = tools["add_sheet_pins"](str(root), [{"sheet": "MCU", "pins": [
        {"name": "SER", "direction": "output"}, {"name": "CLK", "direction": "input"}, {"name": "OLD", "direction": "bidirectional"}]}])
    assert added["ok"] is True, added
    gone = tools["delete_labels"](str(mcu), [{"texts": ["CLK", "OLD"], "kind": "hier"}], allow_connectivity_change=True)
    assert gone["status"] == "ok", gone
    made = tools["add_labels"](str(mcu), [
        {"kind": "hier", "x": 25.4, "y": 30.48, "text": "CLK", "shape": "output", "snap": False},
        {"kind": "hier", "x": 25.4, "y": 38.1, "text": "EXTRA", "shape": "input", "snap": False}])
    assert made["status"] == "ok", made
    return root


# --------------------------------------------------------------------------- compare_sheet_pins (report only)


# --------------------------------------------------------------------------- sync_sheet_pins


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


# --------------------------------------------------------------------------- the lock gap of issue 75's tools


def _project(tmp_path, tools):
    from boardproof.toolsets import project as project_toolset

    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    return Path(made["schematic_path"])


@pytest.mark.parametrize("second_root", ["same", "other"])
def test_two_create_sheets_for_one_file_through_the_wrapper_do_not_both_succeed(tmp_path, _need_kicad_cli, second_root):
    import shutil

    tools = _wrapped()
    sch = _project(tmp_path, tools)
    other = sch
    if second_root == "other":  # a second root sheet in the same folder (a copy made by the test): the lock must be on the file created
        other = sch.parent / "other.kicad_sch"
        shutil.copyfile(sch, other)
    entered = threading.Event()
    real_check = write_layer.check_writable
    first = {"name": None}

    def slow_check(*paths):
        me = threading.current_thread().name
        if first["name"] is None:
            first["name"] = me
        if me == first["name"]:
            entered.set()
            time.sleep(1.5)
        return real_check(*paths)

    mp = pytest.MonkeyPatch()
    mp.setattr(write_layer, "check_writable", slow_check)
    results: dict[str, dict] = {}
    a = threading.Thread(name="creator-a", target=lambda: results.__setitem__("a", tools["create_sheets"](str(sch), [{"file": "n.kicad_sch"}])))
    b = threading.Thread(name="creator-b", target=lambda: results.__setitem__("b", tools["create_sheets"](str(other), [{"file": "n.kicad_sch"}])))
    try:
        a.start()
        assert entered.wait(30)
        b.start()
    finally:
        a.join(120)
        b.join(120)
        mp.undo()
    assert results["a"]["status"] == "ok" and results["b"].get("code") == "sheet_exists", results


def test_add_sheet_symbols_and_add_labels_on_its_child_do_not_lose_each_other(tmp_path, _need_kicad_cli):
    tools = _wrapped()
    sch = _project(tmp_path, tools)
    assert tools["create_sheets"](str(sch), [{"file": "x.kicad_sch"}])["status"] == "ok"
    child = sch.parent / "x.kicad_sch"
    entered = threading.Event()
    real_verify = sheet_authoring._verify_staged

    def slow_verify(*a, **k):
        entered.set()
        time.sleep(0.5)
        return real_verify(*a, **k)

    mp = pytest.MonkeyPatch()
    mp.setattr(sheet_authoring, "_verify_staged", slow_verify)
    spec = {"file": "x.kicad_sch", "name": "X", "x": 101.6, "y": 50.8, "height": 25.4, "pins": [{"name": "SER", "direction": "input"}]}
    results: dict[str, dict] = {}
    a = threading.Thread(target=lambda: results.__setitem__("sheet", tools["add_sheet_symbols"](str(sch), [spec])))
    a.start()
    try:
        assert entered.wait(60)
        results["label"] = tools["add_labels"](str(child), [{"kind": "label", "x": 76.2, "y": 76.2, "text": "LOCAL_NET", "snap": False}])
    finally:
        a.join(120)
        mp.undo()
    assert results["sheet"]["status"] == "ok", results
    text = child.read_text(encoding="utf-8")
    assert '"SER"' in text and '"LOCAL_NET"' in text, "one write was lost (lost update): " + str(results)


# --------------------------------------------------------------------------- review of issue 110


# --------------------------------------------------------------------------- the text an LLM reads


def test_the_tools_are_registered_with_the_pinned_texts():
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import schematic as schematic_toolset

    mcp = MCPServer("t")
    names = schematic_toolset.build(mcp)
    listed = {t.name: t for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    assert "compare_sheet_pins" in names and "sync_sheet_pins" in names
    assert listed["compare_sheet_pins"].annotations.read_only_hint is True
    assert listed["sync_sheet_pins"].annotations.read_only_hint is False
    cmp_text = " ".join(listed["compare_sheet_pins"].description.split())
    for phrase in ("missing_pins", "missing_labels", "direction_mismatches", "writes nothing"):
        assert phrase in cmp_text, phrase
    sync_text = " ".join(listed["sync_sheet_pins"].description.split())
    for phrase in (write_layer.LOCK_SENTENCE, "connectivity_changed", "dry_run", "unresolved", "never creates or removes a hierarchical label"):
        assert phrase in sync_text, phrase
