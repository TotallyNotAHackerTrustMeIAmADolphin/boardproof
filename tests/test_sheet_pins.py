"""add_sheet_pins / remove_sheet_pins / move_sheet_pins (GitHub issue 89), with real kicad-cli.

The downstream project attached a child sheet with add_sheet_symbols and could then not add a pin to
the sheet symbol that existed. Reproduction (before the tools): add_sheet_symbols on the same file
refuses with ``sheet_already_referenced``; no tool changed the pins of a sheet symbol.

Fixture, built only through the tools: a root sheet with R1 and two sheet symbols made by
add_sheet_symbols, then emptied by remove_sheet_pins (the pin-less correction case):

* ``Connectors`` (child connectors.kicad_sch: R10 wired to the hierarchical labels PT_A and PT_B,
  both bidirectional, so the labels exist and the sheet symbol has no pins), the concrete need (a);
* ``MCU`` (child mcu.kicad_sch: R20 and no label at all), the concrete need (b): SER, OE_N, RCLK and
  SRCLK as outputs.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, sheet_editing, sheet_pins, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._fixture_copy import copy_fixture


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def tools() -> dict:
    return _tools()


def _wire(p1, p2):
    return {"p1": list(p1), "p2": list(p2), "route": "direct", "snap": False}


@pytest.fixture
def root(tmp_path, tools) -> Path:
    return build_root(tmp_path, tools)


def build_root(tmp_path, tools) -> Path:
    """The fixture project as a plain function (a module-scoped template calls it; no private pytest API)."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    folder = sch.parent
    assert tools["create_sheets"](str(sch), [{"file": "connectors.kicad_sch"}, {"file": "mcu.kicad_sch"}])["status"] == "ok"
    conn, mcu = str(folder / "connectors.kicad_sch"), str(folder / "mcu.kicad_sch")
    assert tools["add_symbols"](conn, [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R10", "value": "1k"}])["status"] == "ok"
    assert tools["add_labels"](conn, [
        {"kind": "hier", "x": 38.1, "y": 46.99, "text": "PT_A", "shape": "bidirectional"},
        {"kind": "hier", "x": 38.1, "y": 54.61, "text": "PT_B", "shape": "bidirectional"}])["status"] == "ok"
    assert tools["add_wires"](conn, [_wire((38.1, 46.99), (50.8, 46.99)), _wire((38.1, 54.61), (50.8, 54.61))])["status"] == "ok"
    assert tools["add_symbols"](mcu, [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R20", "value": "1k"}])["status"] == "ok"
    assert tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 63.5, "y": 60.96, "ref": "R1", "value": "10k"}])["status"] == "ok"
    placed = tools["add_sheet_symbols"](str(sch), [
        {"file": "connectors.kicad_sch", "name": "Connectors", "x": 101.6, "y": 50.8, "width": 30.48, "height": 38.1,
         "pins": [{"name": "PT_A", "direction": "bidirectional"}, {"name": "PT_B", "direction": "bidirectional"}]},
        {"file": "mcu.kicad_sch", "name": "MCU", "x": 101.6, "y": 101.6, "width": 30.48, "height": 38.1,
         "pins": [{"name": "X", "direction": "input"}]}])
    assert placed["status"] == "ok", placed
    # the pin-less correction case: Connectors keeps its labels in the child (they are left), MCU loses its placeholder label too
    emptied = tools["remove_sheet_pins"](str(sch), [{"sheet": "Connectors", "pins": ["PT_A", "PT_B"]}])
    assert emptied["ok"] is True and emptied["removed"][0]["pins"][0]["child_label"] == "left", emptied
    emptied = tools["remove_sheet_pins"](str(sch), [{"sheet": "MCU", "pins": ["X"]}], remove_child_labels=True)
    assert emptied["ok"] is True and emptied["removed"][0]["pins"][0]["child_label"] == "removed", emptied
    return sch


def _bytes(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(folder.glob("*.kicad_*"))}


def _erc_types(sch: Path, tmp_path: Path) -> dict[str, int]:
    import shutil

    copy = tmp_path / "erc"
    shutil.rmtree(copy, ignore_errors=True)
    copy_fixture(sch.parent, copy)
    counts: dict[str, int] = {}
    for (kind, _sev), n in sheet_authoring.erc_census(copy / sch.name).items():
        counts[kind] = counts.get(kind, 0) + n
    return counts


# --------------------------------------------------------------------------- remove


@pytest.fixture
def wired(root, tools) -> Path:
    """Connectors with PT_A and PT_B, PT_A wired to R1.1 in the root: the net reaches R10.1 in the child."""
    assert tools["add_sheet_pins"](str(root), [{"sheet": "Connectors", "pins": [
        {"name": "PT_A", "direction": "bidirectional"}, {"name": "PT_B", "direction": "bidirectional"}]}])["ok"] is True
    assert tools["add_wires"](str(root), [_wire((63.5, 57.15), (63.5, 53.34)), _wire((63.5, 53.34), (101.6, 53.34))])["status"] == "ok"
    assert any({("R1", "1"), ("R10", "1")} <= nodes for nodes in sheet_editing.nets_from(root).values())
    return root


def test_the_geometry_check_and_the_netlist_comparison_each_refuse_on_their_own(wired, tools, monkeypatch):
    spec = [{"sheet": "Connectors", "pins": ["PT_A"]}]
    monkeypatch.setattr(sheet_pins, "_attached", lambda *a, **k: [])
    only_netlist = tools["remove_sheet_pins"](str(wired), spec)
    assert only_netlist["code"] == "connectivity_changed", only_netlist
    monkeypatch.undo()
    monkeypatch.setattr(sheet_editing, "compare_nets", lambda *a, **k: [])
    only_geometry = tools["remove_sheet_pins"](str(wired), spec)
    assert only_geometry["code"] == "connectivity_changed", only_geometry
    monkeypatch.setattr(sheet_pins, "_attached", lambda *a, **k: [])
    both_off = tools["remove_sheet_pins"](str(wired), spec)
    # with both connectivity guards off, the ERC census is a third layer: the wire now ends on nothing
    assert both_off["code"] == "write_not_verified" and "unconnected_wire_endpoint" in both_off["reason"], both_off
    monkeypatch.undo()  # the guards are back on for the call that is meant
    allowed = tools["remove_sheet_pins"](str(wired), spec, allow_connectivity_change=True)  # meant: it goes through
    assert allowed["ok"] is True and allowed["written"] is True, allowed


# --------------------------------------------------------------------------- self-checks and guards


def test_the_reload_check_fires_on_a_corrupted_write_of_the_child_or_the_parent(root, tools, monkeypatch):
    spec = [{"sheet": "MCU", "pins": [{"name": "Q", "direction": "output"}]}]
    real = write_layer.load
    before = _bytes(root.parent)

    def corrupt_only(marker):
        def load(path):
            node = real(path)
            if ".tmp" in Path(path).name and marker in Path(path).name:
                node.children.pop()
            return node
        return load

    for marker in ("mcu", "demo"):  # the child is written first; then the parent, with the child restored if it fails
        monkeypatch.setattr(write_layer, "load", corrupt_only(marker))
        result = tools["add_sheet_pins"](str(root), spec)
        monkeypatch.undo()
        assert result["ok"] is False and result["code"] == "write_not_verified", (marker, result)
        assert _bytes(root.parent) == before, marker
        assert not [p for p in root.parent.iterdir() if p.name.endswith(".tmp")]


def test_a_remove_and_a_move_corrupted_write_is_refused(root, tools, monkeypatch):
    assert tools["add_sheet_pins"](str(root), [{"sheet": "MCU", "pins": [{"name": "A", "direction": "output"}]}])["ok"]
    real = write_layer.load
    before = _bytes(root.parent)

    def corrupt(path):
        node = real(path)
        if ".tmp" in Path(path).name:
            node.children.pop()
        return node

    monkeypatch.setattr(write_layer, "load", corrupt)
    for result in (tools["remove_sheet_pins"](str(root), [{"sheet": "MCU", "pins": ["A"]}], remove_child_labels=True),
                   tools["move_sheet_pins"](str(root), [{"sheet": "MCU", "pins": [{"name": "A", "offset": 10.16}]}])):
        assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert _bytes(root.parent) == before


def test_the_staged_check_fires_when_the_change_touches_more_than_it_selected(root, tools, monkeypatch):
    real = sheet_pins._insert_pin

    def greedy(sheet, pin):
        real(sheet, pin)
        sheet.children[:] = [c for c in sheet.children if c.is_atom or c.name != "dnp"]  # an unrelated token of the sheet symbol

    monkeypatch.setattr(sheet_pins, "_insert_pin", greedy)
    before = _bytes(root.parent)
    result = tools["add_sheet_pins"](str(root), [{"sheet": "MCU", "pins": [{"name": "Q", "direction": "output"}]}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and "beyond its pins" in result["reason"], result
    assert _bytes(root.parent) == before


def test_the_staged_check_fires_when_the_child_gains_a_node_that_is_not_a_label(root, tools, monkeypatch):
    real = sheet_pins._insert_label

    def sneaky(child, label):
        real(child, label)
        child.children.insert(0, write_layer.SExp.list("text", write_layer.string("x")))

    monkeypatch.setattr(sheet_pins, "_insert_label", sneaky)
    before = _bytes(root.parent)
    result = tools["add_sheet_pins"](str(root), [{"sheet": "MCU", "pins": [{"name": "Q", "direction": "output"}]}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert _bytes(root.parent) == before


def test_the_erc_check_fires_on_a_new_violation_type(root, tools, monkeypatch):
    real = sheet_authoring.erc_census
    calls = []

    def census(path):
        counts = real(path)
        calls.append(path)
        if len(calls) == 2:  # the staged copy
            counts[("power_pin_not_driven", "error")] += 1
        return counts

    monkeypatch.setattr(sheet_authoring, "erc_census", census)
    before = _bytes(root.parent)
    result = tools["add_sheet_pins"](str(root), [{"sheet": "MCU", "pins": [{"name": "Q", "direction": "output"}]}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and "power_pin_not_driven" in result["reason"], result
    assert _bytes(root.parent) == before


def test_the_interface_check_names_what_it_cannot_explain(root, tools, monkeypatch):
    monkeypatch.setattr(sheet_pins, "_insert_label", lambda child, label: None)
    monkeypatch.setattr(sheet_pins, "_staged_check", lambda *a, **k: None)  # the interface diff is the layer under test
    result = tools["add_sheet_pins"](str(root), [{"sheet": "MCU", "pins": [{"name": "Q", "direction": "output"}]}])
    assert result["code"] == "write_not_verified" and result["interface_problems"], result


def test_the_tools_are_registered_mutating_with_the_pinned_texts():
    mcp = MCPServer("t")
    names = schematic_toolset.build(mcp)
    listed = {t.name: t for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    for name in ("add_sheet_pins", "remove_sheet_pins", "move_sheet_pins"):
        assert name in names and listed[name].annotations.read_only_hint is False
        text = " ".join((listed[name].description or "").split())
        assert write_layer.LOCK_SENTENCE in text and "connectivity_changed" in text and "dry_run" in text, name
    add = " ".join(listed["add_sheet_pins"].description.split())
    for phrase in ("tri_state", "label_direction_mismatch", "duplicate_pin_name", "get_symbol_pins and connect_pins cannot address a sheet pin",
                   "draw to the listed point with add_wires", "reused"):
        assert phrase in add, phrase
    assert "LEFT as it is, unless remove_child_labels is true" in " ".join(listed["remove_sheet_pins"].description.split())
    assert "A wire is NOT dragged along" in " ".join(listed["move_sheet_pins"].description.split())
