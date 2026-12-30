"""set_properties (GitHub issue 120), with real kicad-cli.

A downstream project places symbols with add_symbols and then needs the sourcing fields on them
(LCSC, Datasheet, Description, Value, Footprint) without rebuilding the sheet. These tests build a
small sheet through the tools, set, add and remove instance properties in one call, and read the
result back from the raw file, from kicad-cli's netlist and from its ERC.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, sheet_editing, sheet_tree, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._fixture_copy import built_once, copy_fixture
from tests._refusal_table import RefusalTable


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


def _build_sheet(folder: Path, tools: dict) -> Path:
    """R1 (50.8, 50.8) with a Footprint, R2 (76.2, 50.8), C1 (101.6, 50.8); R1.1 and R2.1 share a net label."""
    made = project_toolset._project_create(str(folder), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0402_1005Metric"},
        {"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2", "value": "1k"},
        {"lib_id": "Device:C", "x": 101.6, "y": 50.8, "ref": "C1", "value": "1u"},
    ])["status"] == "ok"
    assert tools["add_wires"](str(sch), [
        {"p1": [50.8, 46.99], "p2": [50.8, 40.64], "route": "direct", "snap": False},
        {"p1": [50.8, 40.64], "p2": [76.2, 40.64], "route": "direct", "snap": False},
        {"p1": [76.2, 40.64], "p2": [76.2, 46.99], "route": "direct", "snap": False},
    ])["status"] == "ok"
    assert tools["add_labels"](str(sch), [{"kind": "label", "x": 63.5, "y": 40.64, "text": "NETA", "snap": False}])["status"] == "ok"
    return sch


@pytest.fixture
def sheet(tmp_path, tools, request) -> Path:
    """A copy of the project of ``_build_sheet``, built once per process (issue 682)."""
    return built_once("set_properties sheet", lambda folder: _build_sheet(folder, tools), request, tmp_path / "proj")


def _root(sch: Path):
    return write_layer.load(sch)


def _symbol(sch: Path, ref: str):
    return next(s for s in _root(sch).children if not s.is_atom and s.name == "symbol" and sheet_editing._ref(s) == ref)


def _props(sch: Path, ref: str) -> dict[str, str]:
    return {p.get_string(0): write_layer.serialise(p, compact=True) for p in sheet_editing._kids(_symbol(sch, ref), "property")}


def _names(sch: Path, ref: str) -> list[str]:
    return [p.get_string(0) for p in sheet_editing._kids(_symbol(sch, ref), "property")]


def _bytes(sch: Path) -> dict:
    return {p.name: p.read_bytes() for p in sch.parent.iterdir() if p.is_file()}


def _nets(sch: Path) -> dict:
    tree = sheet_authoring._require_tree(sheet_authoring.find_root(sch, None))
    return sheet_editing.read_nets(tree, sch, None)


def _erc(sch: Path, tmp_path: Path) -> dict:
    copy = tmp_path / "erc"
    shutil.rmtree(copy, ignore_errors=True)
    copy_fixture(sch.parent, copy)
    return dict(sheet_authoring.erc_census(copy / sch.name))


def _is_hidden(sch: Path, ref: str, name: str) -> bool:
    prop = sheet_editing._property(_symbol(sch, ref), name)
    return bool(sheet_editing._kids(prop.find_children("effects")[0], "hide"))


# --------------------------------------------------------------------------- the acceptance test


def test_lcsc_on_three_instances_in_one_call(sheet, tools, tmp_path):
    nets, erc = _nets(sheet), _erc(sheet, tmp_path)
    result = tools["set_properties"](str(sheet), [
        {"reference": "R1", "set": {"LCSC": "C25744"}},
        {"reference": "R2", "set": {"LCSC": "C21190"}},
        {"reference": "C1", "set": {"LCSC": "C14663"}},
    ])
    assert result["ok"] is True and result["written"] is True and result["count"] == 3, result
    for ref, lcsc in (("R1", "C25744"), ("R2", "C21190"), ("C1", "C14663")):
        assert f'(property "LCSC" "{lcsc}"' in _props(sheet, ref)["LCSC"]
        assert _is_hidden(sheet, ref, "LCSC")
        # a new field sits at the symbol's own (at) and after the last existing property
        prop, node = sheet_editing._property(_symbol(sheet, ref), "LCSC"), _symbol(sheet, ref)
        assert sheet_editing._at(prop)[:2] == sheet_editing._at(node)[:2]
        assert _names(sheet, ref)[-1] == "LCSC"
    assert result["connectivity"]["changed"] is False
    assert _nets(sheet) == nets
    assert _erc(sheet, tmp_path) == erc


# --------------------------------------------------------------------------- set, add, remove


def test_changing_a_value_keeps_position_effects_and_order(sheet, tools):
    before = _props(sheet, "R1")
    order = _names(sheet, "R1")
    result = tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"Value": "22k", "Footprint": "Resistor_SMD:R_0603_1608Metric"}}])
    assert result["ok"] is True, result
    after = _props(sheet, "R1")
    assert _names(sheet, "R1") == order
    assert after["Value"] == before["Value"].replace('"10k"', '"22k"')
    assert after["Footprint"] == before["Footprint"].replace("R_0402_1005Metric", "R_0603_1608Metric")
    assert after["Reference"] == before["Reference"] and after["Datasheet"] == before["Datasheet"]
    assert [p["action"] for p in result["updated"][0]["properties"]] == ["changed", "changed"]


def test_a_value_set_to_what_it_already_is_writes_nothing(sheet, tools):
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"Value": "10k"}}])
    assert result["ok"] is True and result["written"] is False and result["updated"][0]["properties"][0]["action"] == "unchanged"
    assert _bytes(sheet) == before


def test_the_hidden_flag_for_new_and_existing_properties(sheet, tools):
    r = tools["set_properties"](str(sheet), [{"reference": "R1", "set": {
        "Description": {"value": "pull-up", "hidden": False}, "MPN": {"value": "RC0402"}, "Value": {"value": "10k", "hidden": True}}}])
    assert r["ok"] is True, r
    assert not _is_hidden(sheet, "R1", "Description")  # a new field can be asked to show
    assert _is_hidden(sheet, "R1", "MPN")  # default for a new custom field
    assert _is_hidden(sheet, "R1", "Value")  # an existing one can be hidden
    again = tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"Value": "47k"}}])
    assert again["ok"] is True and _is_hidden(sheet, "R1", "Value")  # no hidden given: the flag stays
    shown = tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"Value": {"value": "47k", "hidden": False}}}])
    assert shown["ok"] is True and not _is_hidden(sheet, "R1", "Value")


def test_remove_and_set_in_one_item_and_selection_by_uuid(sheet, tools):
    uid = sheet_editing._uuid(_symbol(sheet, "R2"))
    assert tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"LCSC": "C1", "Note": "x"}}])["ok"] is True
    result = tools["set_properties"](str(sheet), [{"uuid": uid, "set": {"Note": "y"}, "remove": ["LCSC"]}])
    assert result["ok"] is True and result["written"] is True, result
    assert "LCSC" not in _names(sheet, "R2") and 'Note" "y"' in _props(sheet, "R2")["Note"]
    assert {p["name"]: p["action"] for p in result["updated"][0]["properties"]} == {"Note": "changed", "LCSC": "removed"}


def test_other_nodes_and_instance_data_are_untouched(sheet, tools):
    others = {u: write_layer.serialise(c, compact=True) for c in _root(sheet).children if not c.is_atom
              for u in [sheet_editing._uuid(c)] if u and sheet_editing._ref(c) != "R1" or c.name != "symbol" and u}
    r1_instances = write_layer.serialise(sheet_editing._kids(_symbol(sheet, "R1"), "instances")[0], compact=True)
    assert tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"LCSC": "C1"}, "remove": ["Datasheet"]}])["ok"] is True
    after = {u: write_layer.serialise(c, compact=True) for c in _root(sheet).children if not c.is_atom
             for u in [sheet_editing._uuid(c)] if u and sheet_editing._ref(c) != "R1" or c.name != "symbol" and u}
    assert after == others
    assert write_layer.serialise(sheet_editing._kids(_symbol(sheet, "R1"), "instances")[0], compact=True) == r1_instances


def test_dry_run_writes_nothing_and_says_what_would_happen(sheet, tools):
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"LCSC": "C1", "Value": "5k"}, "remove": ["Datasheet"]}], dry_run=True)
    assert result["ok"] is True and result["written"] is False and "updated" not in result, result
    assert [p["action"] for p in result["would_update"][0]["properties"]] == ["added", "changed", "removed"]
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- refusals write nothing


_REFUSED = [
    ([{"reference": "R1", "set": {"Reference": "R9"}}], "reference_not_settable"),
    ([{"reference": "R1", "remove": ["Reference"]}], "property_not_removable"),
    ([{"reference": "R1", "remove": ["uuid"]}], "property_not_removable"),
    ([{"reference": "R1", "remove": ["Value"]}], "property_not_removable"),
    ([{"reference": "R1", "set": {" LCSC": "1"}}], "invalid_spec"),
    ([{"reference": "R1", "set": {"LCSC ": "1"}}], "invalid_spec"),
    ([{"reference": "R1", "remove": ["Datasheet "]}], "invalid_spec"),
    ([{"reference": "R1", "remove": ["NoSuchField"]}], "property_not_found"),
    ([{"reference": "ZZ9", "set": {"LCSC": "1"}}], "not_found"),
    ([{"uuid": "00000000-0000-0000-0000-000000000000", "set": {"LCSC": "1"}}], "not_found"),
    ([{"reference": "R1", "set": {"LCSC": "1"}}, {"reference": "ZZ9", "set": {"LCSC": "1"}}], "not_found"),
    ([], "invalid_spec"),
    ([{"set": {"LCSC": "1"}}], "invalid_spec"),
    ([{"reference": "R1", "uuid": "x", "set": {"LCSC": "1"}}], "invalid_spec"),
    ([{"reference": "R1"}], "invalid_spec"),
    ([{"reference": "R1", "set": {}}], "invalid_spec"),
    ([{"reference": "R1", "set": {"LCSC": 5}}], "invalid_spec"),
    ([{"reference": "R1", "set": {"LCSC": True}}], "invalid_spec"),
    ([{"reference": "R1", "set": {"LCSC": None}}], "invalid_spec"),
    ([{"reference": "R1", "set": {"LCSC": {"hidden": True}}}], "invalid_spec"),
    ([{"reference": "R1", "set": {"LCSC": {"value": "1", "hidden": "yes"}}}], "invalid_spec"),
    ([{"reference": "R1", "set": {"LCSC": {"value": "1", "colour": "red"}}}], "invalid_spec"),
    ([{"reference": "R1", "set": {"": "1"}}], "invalid_spec"),
    ([{"reference": "R1", "set": {"A\nB": "1"}}], "invalid_spec"),
    ([{"reference": "R1", "set": {"LCSC": "a\x07b"}}], "invalid_spec"),
    ([{"reference": "R1", "set": {"uuid": "1"}}], "invalid_spec"),
    ([{"reference": "R1", "remove": "LCSC"}], "invalid_spec"),
    ([{"reference": "R1", "remove": []}], "invalid_spec"),
    ([{"reference": "R1", "set": {"LCSC": "1"}, "remove": ["LCSC"]}], "invalid_spec"),
    ([{"reference": "R1", "set": {"LCSC": "1"}}, {"reference": "R1", "set": {"MPN": "1"}}], "invalid_spec"),
    ([{"reference": "R1", "set": {"LCSC": "1"}, "colour": "red"}], "invalid_spec"),
    (["R1"], "invalid_spec"),
]


def test_a_refusal_has_its_code_and_writes_nothing(sheet, tools):
    """One project for the whole table: no case writes anything (issue 618)."""
    with RefusalTable(sheet.parent) as table:
        for items, code in _REFUSED:
            with table.case(items):
                result = tools["set_properties"](str(sheet), items)
                assert result["ok"] is False and result["code"] == code, (items, result)


def test_a_reference_shared_by_several_nodes_is_ambiguous_and_the_uuid_picks_one(sheet, tools):
    root = write_layer.load(sheet)
    twin = write_layer.load(sheet)
    original = next(c for c in root.children if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == "C1")
    copy = next(c for c in twin.children if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == "C1")
    copy.find_children("uuid")[0].children[0] = write_layer.string("11111111-1111-1111-1111-111111111111")
    copy.find_children("at")[0].children[0] = write_layer.number(130.0)
    root.children.insert(root.children.index(original) + 1, copy)
    write_layer.save(root, sheet)
    before = _bytes(sheet)
    refused = tools["set_properties"](str(sheet), [{"reference": "C1", "set": {"LCSC": "1"}}])
    assert refused["ok"] is False and refused["code"] == "ambiguous_reference", refused
    assert "11111111-1111-1111-1111-111111111111" in str(refused) and _bytes(sheet) == before
    picked = tools["set_properties"](str(sheet), [{"uuid": "11111111-1111-1111-1111-111111111111", "set": {"LCSC": "1"}}], allow_connectivity_change=True)
    assert picked["ok"] is True and picked["count"] == 1, picked
    nodes = [c for c in _root(sheet).children if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == "C1"]
    assert sorted(sheet_editing._property(n, "LCSC") is not None for n in nodes) == [False, True]


def test_a_power_symbols_value_names_its_net_so_changing_it_is_a_connectivity_change(sheet, tools, tmp_path):
    assert tools["add_symbols"](str(sheet), [{"lib_id": "power:GND", "x": 50.8, "y": 54.61, "ref": "#PWR01", "value": "GND"}])["status"] == "ok"
    before = _bytes(sheet)
    refused = tools["set_properties"](str(sheet), [{"reference": "#PWR01", "set": {"Value": "AGND"}}])
    assert refused["ok"] is False and refused["code"] == "connectivity_changed", refused
    assert refused["connectivity"]["changed"] is True and _bytes(sheet) == before
    allowed = tools["set_properties"](str(sheet), [{"reference": "#PWR01", "set": {"Value": "AGND"}}], allow_connectivity_change=True)
    assert allowed["ok"] is True and allowed["written"] is True and allowed["connectivity"]["changed"] is True, allowed
    assert any("AGND" in name for name in _nets(sheet))


# --------------------------------------------------------------------------- the guards fire


def test_set_properties_corrupted_write_is_refused(sheet, monkeypatch):
    real = write_layer.load
    before = _bytes(sheet)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = _tools()["set_properties"](str(sheet), [{"reference": "C1", "set": {"LCSC": "C1"}}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert _bytes(sheet) == before


def test_the_staged_check_fires_when_a_property_edit_touches_an_unselected_symbol(sheet, monkeypatch):
    holder = {}
    real_run = sheet_editing.run

    def run(path, root_sch, mutate, **kw):
        def wrapped(sh, new):
            out = mutate(sh, new)
            c1 = next(s for s in sh.symbols if sheet_editing._ref(s) == "C1")
            write_layer.set_string(sheet_editing._property(c1, "Value"), 1, "tampered")
            holder["done"] = True
            return out

        return real_run(path, root_sch, wrapped, **kw)

    monkeypatch.setattr(sheet_editing, "run", run)
    before = _bytes(sheet)
    result = _tools()["set_properties"](str(sheet), [{"reference": "R1", "set": {"LCSC": "C1"}}])
    assert holder.get("done") and result["ok"] is False and result["code"] == "write_not_verified" and "not selected" in result["reason"], result
    assert _bytes(sheet) == before


def test_the_netlist_comparison_fires_when_a_property_edit_changes_connectivity(sheet, monkeypatch):
    """Mutation of the guard's input: a change that moves a pin off its net must be seen even though the edit is a property edit."""
    real_run = sheet_editing.run

    def run(path, root_sch, mutate, **kw):
        def wrapped(sh, new):
            out = mutate(sh, new)
            r1 = next(s for s in sh.symbols if sheet_editing._ref(s) == "R1")
            sheet_editing._set_at(r1, 90.0, 90.0)  # R1 leaves its wires
            return out

        return real_run(path, root_sch, wrapped, **kw)

    monkeypatch.setattr(sheet_editing, "run", run)
    result = _tools()["set_properties"](str(sheet), [{"reference": "R1", "set": {"LCSC": "C1"}}])
    assert result["ok"] is False and result["code"] == "connectivity_changed", result


# --------------------------------------------------------------------------- multi-unit parts (review B1)


def _netlist_comp(sch: Path, ref: str, tmp_path: Path) -> tuple[str, dict[str, str]]:
    """kicad-cli netlist entry of ``ref``: (value, {field name: value})."""
    import re

    from kicad_tools.sexp.parser import parse_file

    out = kicad_cli.export_netlist(sch, tmp_path / "probe.net")
    parsed = parse_file(str(out))
    for comp_list in parsed.find_children("components"):
        for comp in comp_list.find_children("comp"):
            if comp.find_children("ref")[0].get_string(0) != ref:
                continue
            text = write_layer.serialise(comp, compact=True)
            value = re.search(r'\(value "([^"]*)"\)', text).group(1)
            fields = dict(re.findall(r'\(field \(name "([^"]*)"\) "([^"]*)"\)', text))
            return value, fields
    raise AssertionError(f"{ref} not in the netlist")


@pytest.fixture
def two_units(tmp_path, tools, request) -> Path:
    """The project of ``_build_sheet`` with two units of an LM324, built once per process (issue 682)."""

    def build(folder: Path) -> Path:
        sch = _build_sheet(folder, tools)
        spec = {"lib_id": "Amplifier_Operational:LM324", "ref": "U1", "value": "LM324", "y": 90.17}
        assert tools["add_symbols"](str(sch), [{**spec, "x": 50.8, "unit": 1}, {**spec, "x": 101.6, "unit": 2}])["status"] == "ok"
        return sch

    return built_once("set_properties two units", build, request, tmp_path / "proj")


def _units(sch: Path, ref: str) -> list:
    nodes = [c for c in _root(sch).children if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == ref]
    return sorted(nodes, key=lambda n: n.find_children("unit")[0].get_float(0))


def test_an_edit_through_one_unit_applies_to_every_unit_and_the_netlist_agrees(two_units, tools, tmp_path):
    first, second = _units(two_units, "U1")
    result = tools["set_properties"](str(two_units), [{"uuid": sheet_editing._uuid(second), "set": {"Value": "LM324X", "LCSC": "C7950"}}])
    assert result["ok"] is True and result["written"] is True, result
    assert {(u["uuid"], u["unit"]) for u in result["updated"]} == {(sheet_editing._uuid(first), 1), (sheet_editing._uuid(second), 2)}
    for node in _units(two_units, "U1"):
        assert sheet_editing._property(node, "Value").get_string(1) == "LM324X"
        assert sheet_editing._property(node, "LCSC").get_string(1) == "C7950"
    value, fields = _netlist_comp(two_units, "U1", tmp_path)
    assert value == "LM324X" and fields.get("LCSC") == "C7950"
    # a later edit through the other unit cannot leave the copies apart either
    again = tools["set_properties"](str(two_units), [{"uuid": sheet_editing._uuid(first), "set": {"LCSC": "C1"}}])
    assert again["ok"] is True and {u["unit"] for u in again["updated"]} == {1, 2}
    assert _netlist_comp(two_units, "U1", tmp_path)[1].get("LCSC") == "C1"


def test_a_reference_shared_by_the_units_of_one_part_edits_all_of_them(two_units, tools):
    result = tools["set_properties"](str(two_units), [{"reference": "U1", "set": {"LCSC": "C7950"}}])
    assert result["ok"] is True and result["count"] == 2, result
    assert all(sheet_editing._property(n, "LCSC") is not None for n in _units(two_units, "U1"))


def test_units_whose_copies_differ_are_brought_together_and_remove_needs_one_unit_to_have_it(two_units, tools):
    first = _units(two_units, "U1")[0]
    assert tools["set_properties"](str(two_units), [{"uuid": sheet_editing._uuid(first), "set": {"Note": "x"}}])["ok"] is True
    root = _root(two_units)
    second = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == "U1"
                  and n.find_children("unit")[0].get_float(0) == 2)
    sheet_editing._remove(second, [sheet_editing._property(second, "Note")])  # a copy that has drifted apart
    write_layer.save(root, two_units)
    result = tools["set_properties"](str(two_units), [{"reference": "U1", "remove": ["Note"]}])
    assert result["ok"] is True, result
    assert sorted(r["properties"][0]["action"] for r in result["updated"]) == ["absent", "removed"]
    assert all(sheet_editing._property(n, "Note") is None for n in _units(two_units, "U1"))
    assert tools["set_properties"](str(two_units), [{"reference": "U1", "remove": ["Note"]}])["code"] == "property_not_found"


def test_two_items_for_two_units_of_one_part_are_one_symbol_selected_twice(two_units, tools):
    first, second = _units(two_units, "U1")
    result = tools["set_properties"](str(two_units), [{"uuid": sheet_editing._uuid(first), "set": {"A": "1"}},
                                                      {"uuid": sheet_editing._uuid(second), "set": {"B": "1"}}])
    assert result["ok"] is False and result["code"] == "invalid_spec", result


def test_two_separate_symbols_with_one_unit_number_stay_ambiguous_next_to_a_multi_unit_part(two_units, tools):
    """Two copies of unit 2 are not a multi-unit part: the reference alone cannot pick."""
    root = _root(two_units)
    second = _units(two_units, "U1")[1]
    copy = _root(two_units)
    twin = next(n for n in copy.children if not n.is_atom and n.name == "symbol" and sheet_editing._uuid(n) == sheet_editing._uuid(second))
    twin.find_children("uuid")[0].children[0] = write_layer.string("22222222-2222-2222-2222-222222222222")
    twin.find_children("at")[0].children[0] = write_layer.number(160.0)
    root.children.append(twin)
    write_layer.save(root, two_units)
    before = _bytes(two_units)
    result = tools["set_properties"](str(two_units), [{"reference": "U1", "set": {"LCSC": "1"}}])
    assert result["ok"] is False and result["code"] == "ambiguous_reference" and _bytes(two_units) == before, result


# --------------------------------------------------------------------------- review follow-ups


def test_root_sch_is_passed_through_to_the_netlist_comparison(tmp_path, tools):
    made = project_toolset._project_create(str(tmp_path / "tree"), "tree")
    root = Path(made["schematic_path"])
    assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    child = root.parent / "child.kicad_sch"
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"},
                                             {"lib_id": "power:GND", "x": 50.8, "y": 54.61, "ref": "#PWR01", "value": "GND"}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 101.6, "y": 50.8,
                                                   "pins": [{"name": "A", "direction": "input"}]}])["status"] == "ok"
    other = project_toolset._project_create(str(tmp_path / "other"), "other")
    wrong = tools["set_properties"](str(child), [{"reference": "#PWR01", "set": {"Value": "AGND"}}], root_sch=other["schematic_path"])
    assert wrong["ok"] is False and wrong["code"] == "parent_not_in_tree", wrong
    before = child.read_bytes()
    result = tools["set_properties"](str(child), [{"reference": "#PWR01", "set": {"Value": "AGND"}}], root_sch=str(root))
    assert result["ok"] is False and result["code"] == "connectivity_changed" and child.read_bytes() == before, result
    ok = tools["set_properties"](str(child), [{"reference": "R1", "set": {"LCSC": "C1"}}], root_sch=str(root))
    assert ok["ok"] is True and ok["connectivity"]["changed"] is False, ok


def test_a_name_listed_twice_in_remove_is_removed_once(sheet, tools):
    assert tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"LCSC": "C1"}}])["ok"] is True
    result = tools["set_properties"](str(sheet), [{"reference": "R1", "remove": ["LCSC", "LCSC"]}])
    assert result["ok"] is True, result
    assert [(p["name"], p["action"]) for p in result["updated"][0]["properties"]] == [("LCSC", "removed")]
    assert "LCSC" not in _names(sheet, "R1")


def test_a_new_property_sits_before_the_pins_and_the_instance_data(sheet, tools):
    assert tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"LCSC": "C1", "MPN": "x"}}])["ok"] is True
    kids = _symbol(sheet, "R1").children
    first_pin = min(i for i, c in enumerate(kids) if not c.is_atom and c.name in ("pin", "instances"))
    props = [i for i, c in enumerate(kids) if not c.is_atom and c.name == "property"]
    new = [i for i in props if kids[i].get_string(0) in ("LCSC", "MPN")]
    assert len(new) == 2 and max(props) < first_pin and set(new) == set(props[-2:])


def test_removing_the_footprint_is_allowed_but_the_result_says_what_it_does(sheet, tools):
    result = tools["set_properties"](str(sheet), [{"reference": "R1", "remove": ["Footprint"]}])
    assert result["ok"] is True and result["written"] is True and "Footprint" in result["note"], result
    assert "Footprint" not in _names(sheet, "R1")
    plain = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"LCSC": "C1"}}])
    assert "Footprint" not in plain.get("note", "")


# --------------------------------------------------------------------------- delta review 2 (B1', B2, lib_name)

LM324 = {"lib_id": "Amplifier_Operational:LM324", "ref": "U1", "value": "LM324", "y": 50.8}


def _split_part(tmp_path: Path, tools: dict) -> tuple[Path, Path]:
    """The project of ``_build_split``, built for real: the other test modules that import this use it."""
    root = _build_split(tmp_path / "split", tools)
    return root, root.parent / "child.kicad_sch"


def _kept_split(tmp_path: Path, tools: dict, request) -> tuple[Path, Path]:
    """A copy of the project of ``_build_split``, built once per process (issue 691)."""
    root = built_once("set_properties split part", lambda folder: _build_split(folder, tools), request, tmp_path / "split")
    return root, root.parent / "child.kicad_sch"


def _build_split(folder: Path, tools: dict) -> Path:
    """LM324 U1: unit 1 on child.kicad_sch, unit 2 on the root sheet, the child attached to the root."""
    made = project_toolset._project_create(str(folder), "split")
    root = Path(made["schematic_path"])
    assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    child = root.parent / "child.kicad_sch"
    assert tools["add_symbols"](str(child), [{**LM324, "x": 50.8, "unit": 1}])["status"] == "ok"
    assert tools["add_symbols"](str(root), [{**LM324, "x": 50.8, "unit": 2}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 152.4, "y": 50.8,
                                                   "pins": [{"name": "A", "direction": "input"}]}])["status"] == "ok"
    return root


def test_a_part_with_units_on_two_sheets_is_refused_from_either_side(tmp_path, tools, request):
    root, child = _kept_split(tmp_path, tools, request)
    for target, kw in ((child, {"root_sch": str(root)}), (root, {}), (child, {})):
        before = _bytes(root)
        result = tools["set_properties"](str(target), [{"reference": "U1", "set": {"Value": "X"}}], **kw)
        assert result["ok"] is False and result["code"] == "part_spans_sheets", (target.name, result)
        assert "child.kicad_sch" in str(result) or "split.kicad_sch" in str(result)
        assert result["other_units"] and {"sheet", "unit", "uuid"} <= set(result["other_units"][0])
        assert _bytes(root) == before
    uid = sheet_editing._uuid(_units(child, "U1")[0])
    by_uuid = tools["set_properties"](str(child), [{"uuid": uid, "set": {"Value": "X"}}], root_sch=str(root))
    assert by_uuid["code"] == "part_spans_sheets"  # a uuid does not make the other sheet's unit go away


def test_a_part_wholly_on_one_sheet_still_works_with_a_root_sheet_given(tmp_path, tools, request):
    root, child = _kept_split(tmp_path, tools, request)
    assert tools["add_symbols"](str(child), [{**LM324, "ref": "U2", "x": 101.6, "unit": 1}, {**LM324, "ref": "U2", "x": 152.4, "unit": 2}])["status"] == "ok"
    result = tools["set_properties"](str(child), [{"reference": "U2", "set": {"LCSC": "C7950"}}], root_sch=str(root))
    assert result["ok"] is True and result["count"] == 2, result


def test_remove_looks_at_every_unit_not_only_the_first(two_units, tools):
    second = _units(two_units, "U1")[1]
    assert tools["set_properties"](str(two_units), [{"uuid": sheet_editing._uuid(second), "set": {"X": "1"}}])["ok"] is True
    root = _root(two_units)
    first = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == "U1"
                 and n.find_children("unit")[0].get_float(0) == 1)
    sheet_editing._remove(first, [sheet_editing._property(first, "X")])  # only unit 2 has X
    write_layer.save(root, two_units)
    result = tools["set_properties"](str(two_units), [{"reference": "U1", "remove": ["X"]}])
    assert result["ok"] is True, result
    assert {u["unit"]: u["properties"][0]["action"] for u in result["updated"]} == {1: "absent", 2: "removed"}


def test_units_of_two_different_libraries_are_not_one_part(sheet, tools):
    assert tools["add_symbols"](str(sheet), [
        {**LM324, "x": 50.8, "y": 90.17, "unit": 1},
        {"lib_id": "Amplifier_Operational:LM358", "ref": "U1", "value": "LM358", "x": 101.6, "y": 90.17, "unit": 2}])["status"] == "ok"
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "U1", "set": {"LCSC": "1"}}])
    assert result["ok"] is False and result["code"] == "ambiguous_reference" and _bytes(sheet) == before, result


def test_a_unit_with_another_lib_name_is_edited_with_its_part(two_units, tools):
    """KiCad's netlist has one component for units that differ only in lib_name (vme-wren IC20, issue 183),
    so both units are one part and both are edited."""
    root = _root(two_units)
    second = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == "U1"
                  and n.find_children("unit")[0].get_float(0) == 2)
    lib = second.find_children("lib_id")[0]
    second.children.insert(second.children.index(lib) + 1, write_layer_lib_name(lib.get_string(0)))
    write_layer.save(root, two_units)
    result = tools["set_properties"](str(two_units), [{"reference": "U1", "set": {"LCSC": "1"}}])
    assert result["ok"] is True, result
    text = two_units.read_text(encoding="utf-8")
    assert text.count('(property "LCSC" "1"') == 2, result


def test_a_unit_with_another_lib_name_selected_by_uuid_is_grouped_with_its_part(two_units):
    """The uuid path of _part_of groups by lib_id without lib_name too (issue 183); lib_name as KiCad writes it.
    Called directly: a lib_name with no library symbol of that name is not what this tests."""
    root = _root(two_units)
    units = {int(n.find_children("unit")[0].get_float(0)): n for n in root.children
             if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == "U1"}
    lib = units[2].find_children("lib_id")[0]
    units[2].children.insert(units[2].children.index(lib) + 1, write_layer_lib_name("LM324_1"))
    sheet = type("StubSheet", (), {"symbols": list(units.values())})()
    part = sheet_editing._part_of(sheet, [units[1]], True, "items[0]")
    assert [sheet_editing._unit(n) for n in part] == [1, 2]


def write_layer_lib_name(name: str):
    from kicad_tools.sexp import SExp

    return SExp.list("lib_name", write_layer.string(name))


# --------------------------------------------------------------------------- delta review 3 (B1'': the root is not always beside the sheet)


def _sub_project(tmp_path: Path, tools: dict, request) -> tuple[Path, Path]:
    """A copy of the project of ``_build_sub``, built once per process (issue 691)."""
    root = built_once("set_properties sub project", lambda folder: _build_sub(folder, tools), request, tmp_path / "deep")
    return root, root.parent / "sub" / "child.kicad_sch"


def _build_sub(folder: Path, tools: dict) -> Path:
    """LM324 U1: unit 1 on the root, unit 2 on sub/child.kicad_sch (a subfolder), the child attached."""
    made = project_toolset._project_create(str(folder), "deep")
    root = Path(made["schematic_path"])
    (root.parent / "sub").mkdir()
    assert tools["create_sheets"](str(root), [{"file": "sub/child.kicad_sch"}])["status"] == "ok"
    child = root.parent / "sub" / "child.kicad_sch"
    assert tools["add_symbols"](str(child), [{**LM324, "x": 50.8, "unit": 2}])["status"] == "ok"
    assert tools["add_symbols"](str(root), [{**LM324, "x": 50.8, "unit": 1}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(root), [{"file": "sub/child.kicad_sch", "name": "Child", "x": 152.4, "y": 50.8,
                                                   "pins": [{"name": "A", "direction": "input"}]}])["status"] == "ok"
    return root


def _all_bytes(folder: Path) -> dict:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_a_child_in_a_subfolder_finds_its_root_above_and_the_part_check_applies(tmp_path, tools, request):
    root, child = _sub_project(tmp_path, tools, request)
    before = _all_bytes(root.parent)
    result = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "XVAL", "LCSC": "C999"}}])
    assert result["ok"] is False and result["code"] == "part_spans_sheets", result
    assert any(u["sheet"].endswith("deep.kicad_sch") for u in result["other_units"])
    assert _all_bytes(root.parent) == before
    # the same call with the root given is refused the same way, and a symbol that is alone on its sheet is edited
    assert tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "X"}}], root_sch=str(root))["code"] == "part_spans_sheets"
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 101.6, "y": 50.8, "ref": "R7", "value": "1k"}])["status"] == "ok"
    ok = tools["set_properties"](str(child), [{"reference": "R7", "set": {"LCSC": "C1"}}])
    assert ok["ok"] is True and "part_checked_standalone" not in ok, ok


def test_find_root_uses_the_upward_search_for_the_other_editing_tools_too(tmp_path, tools, request):
    root, child = _sub_project(tmp_path, tools, request)
    assert sheet_authoring.find_root(child, None) == root


def test_two_projects_in_a_folder_the_one_that_holds_the_sheet_is_the_root(tmp_path, tools, request):
    root, child = _sub_project(tmp_path, tools, request)
    other = project_toolset._project_create(str(tmp_path / "scratch"), "other")
    shutil.copy(str(Path(other["schematic_path"]).with_suffix(".kicad_pro")), root.parent / "other.kicad_pro")
    shutil.copy(other["schematic_path"], root.parent / "other.kicad_sch")
    result = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "X"}}])
    assert result["code"] == "part_spans_sheets", result


def test_two_projects_that_both_hold_the_sheet_are_refused_naming_both(tmp_path, tools, request):
    root, child = _sub_project(tmp_path, tools, request)
    shutil.copy(str(root.with_suffix(".kicad_pro")), root.parent / "other.kicad_pro")
    shutil.copy(root, root.parent / "other.kicad_sch")  # a second root sheet with the same sheet symbol: both trees hold the child
    before = _all_bytes(root.parent)
    result = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "X"}}])
    assert result["ok"] is False and result["code"] == "root_not_found", result
    assert "deep.kicad_sch" in str(result) and "other.kicad_sch" in str(result) and "root_sch" in result["reason"]
    assert _all_bytes(root.parent) == before


def test_a_project_that_cannot_be_read_whole_makes_the_check_refuse(tmp_path, tools, request):
    root, child = _sub_project(tmp_path, tools, request)
    other = project_toolset._project_create(str(tmp_path / "scratch"), "other")
    shutil.copy(str(Path(other["schematic_path"]).with_suffix(".kicad_pro")), root.parent / "other.kicad_pro")
    broken = root.parent / "other.kicad_sch"
    shutil.copy(other["schematic_path"], broken)
    assert tools["create_sheets"](str(broken), [{"file": "gone.kicad_sch"}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(broken), [{"file": "gone.kicad_sch", "name": "Gone", "x": 152.4, "y": 50.8,
                                                     "pins": [{"name": "A", "direction": "input"}]}])["status"] == "ok"
    (root.parent / "gone.kicad_sch").unlink()  # the tree of other.kicad_sch no longer reads whole
    before = _all_bytes(root.parent)
    result = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "X"}}])
    assert result["ok"] is False and result["code"] == "root_not_found" and "other.kicad_sch" in str(result), result
    assert _all_bytes(root.parent) == before


def test_a_sheet_with_no_project_anywhere_is_refused_unless_standalone_is_asked_for(tmp_path, two_units, tools):
    alone = tmp_path / "alone" / "lonely.kicad_sch"
    alone.parent.mkdir()
    shutil.copy(two_units, alone)
    before = _all_bytes(alone.parent)
    refused = tools["set_properties"](str(alone), [{"reference": "U1", "set": {"LCSC": "C1"}}])
    assert refused["ok"] is False and refused["code"] == "root_not_found", refused
    assert "standalone" in refused["reason"] and "root_sch" in refused["reason"] and "12" in refused["reason"], refused
    assert _all_bytes(alone.parent) == before
    result = tools["set_properties"](str(alone), [{"reference": "U1", "set": {"LCSC": "C1"}}], standalone=True)
    assert result["ok"] is True and result["part_checked_standalone"] is True, result
    assert "units on other sheets were not checked" in result["note"] and "part_checked_standalone" in result["note"]


def test_a_sheet_no_sheet_symbol_uses_yet_needs_the_opt_in_and_the_note_names_the_project(tmp_path, tools):
    made = project_toolset._project_create(str(tmp_path / "proj2"), "proj2")
    root = Path(made["schematic_path"])
    assert tools["create_sheets"](str(root), [{"file": "new.kicad_sch"}])["status"] == "ok"
    new = root.parent / "new.kicad_sch"
    assert tools["add_symbols"](str(new), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"}])["status"] == "ok"
    before = _all_bytes(root.parent)
    refused = tools["set_properties"](str(new), [{"reference": "R1", "set": {"LCSC": "C1"}}])
    assert refused["ok"] is False and refused["code"] == "root_not_found" and "proj2.kicad_sch" in refused["reason"], refused
    assert _all_bytes(root.parent) == before
    result = tools["set_properties"](str(new), [{"reference": "R1", "set": {"LCSC": "C1"}}], standalone=True)
    assert result["ok"] is True and result["part_checked_standalone"] is True and "proj2.kicad_sch" in result["note"], result


def _deep_project(tmp_path: Path, tools: dict, levels: int) -> tuple[Path, Path]:
    """LM324 U1: unit 1 on the root, unit 2 on a child ``levels`` folders below it, the child attached."""
    made = project_toolset._project_create(str(tmp_path / "far"), "far")
    root = Path(made["schematic_path"])
    rel = "/".join("abcdefghijklmnopqrstuvwxyz"[:levels]) + "/child.kicad_sch"
    (root.parent / Path(rel).parent).mkdir(parents=True)
    assert tools["create_sheets"](str(root), [{"file": rel}])["status"] == "ok"
    child = root.parent / rel
    assert tools["add_symbols"](str(child), [{**LM324, "x": 50.8, "unit": 2}])["status"] == "ok"
    assert tools["add_symbols"](str(root), [{**LM324, "x": 50.8, "unit": 1}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(root), [{"file": rel, "name": "Child", "x": 152.4, "y": 50.8,
                                                   "pins": [{"name": "A", "direction": "input"}]}])["status"] == "ok"
    return root, child


def test_a_child_more_than_twelve_levels_below_its_project_is_refused_without_the_opt_in(tmp_path, tools):
    root, child = _deep_project(tmp_path, tools, 14)
    before = _all_bytes(root.parent)
    refused = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "XVAL"}}])
    assert refused["ok"] is False and refused["code"] == "root_not_found", refused
    assert "12" in refused["reason"] and "standalone" in refused["reason"] and ".kicad_pro" in refused["reason"], refused
    assert _all_bytes(root.parent) == before
    assert tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "XVAL"}}], root_sch=str(root))["code"] == "part_spans_sheets"
    opted = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "XVAL"}}], standalone=True)
    # issue 291: the lone child's instance paths match no sheet use of its own tree, so nothing can be read back: refused, not ok unchecked
    assert opted["ok"] is False and opted["code"] == "write_not_verified" and "matches no sheet use" in opted["reason"], opted
    assert _all_bytes(root.parent) == before


def test_a_project_whose_kicad_pro_is_missing_is_not_provable_and_is_refused(tmp_path, tools, request):
    root, child = _sub_project(tmp_path, tools, request)
    root.with_suffix(".kicad_pro").unlink()  # KiCad still treats deep.kicad_sch as a project root
    before = _all_bytes(root.parent)
    refused = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "XVAL"}}])
    assert refused["ok"] is False and refused["code"] == "root_not_found" and ".kicad_pro" in refused["reason"], refused
    assert _all_bytes(root.parent) == before
    assert tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "X"}}], root_sch=str(root))["code"] == "part_spans_sheets"
    opted = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "XVAL"}}], standalone=True)
    assert opted["ok"] is False and opted["code"] == "write_not_verified" and "matches no sheet use" in opted["reason"], opted  # issue 291
    assert _all_bytes(root.parent) == before


def test_standalone_cannot_be_combined_with_a_root_sheet_and_must_be_a_boolean(tmp_path, tools, request):
    root, child = _sub_project(tmp_path, tools, request)
    before = _all_bytes(root.parent)
    both = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "X"}}], root_sch=str(root), standalone=True)
    assert both["code"] == "invalid_spec", both
    wrong = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "X"}}], standalone="yes")
    assert wrong["code"] == "invalid_spec", wrong
    assert _all_bytes(root.parent) == before


def test_the_opt_in_does_not_switch_off_the_check_when_one_project_holds_the_sheet(tmp_path, tools, request):
    root, child = _sub_project(tmp_path, tools, request)
    result = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "X"}}], standalone=True)
    assert result["ok"] is False and result["code"] == "part_spans_sheets", result


def test_the_project_is_looked_for_once_per_call_not_once_per_item(tmp_path, tools, monkeypatch, request):
    root, child = _sub_project(tmp_path, tools, request)
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 101.6 + 12.7 * k, "y": 90.17, "ref": f"R{k + 1}", "value": "1k"} for k in range(6)])["status"] == "ok"
    calls, loads = [], []
    real_discover, real_load = sheet_authoring.discover_projects, write_layer.load

    def discover(path):
        calls.append(path)
        return real_discover(path)

    def load(path):
        loads.append(Path(path).name)
        return real_load(path)

    monkeypatch.setattr(sheet_authoring, "discover_projects", discover)
    monkeypatch.setattr(write_layer, "load", load)
    one = tools["set_properties"](str(child), [{"reference": "R1", "set": {"LCSC": "C0"}}])
    assert one["ok"] is True, one
    discovered, read = len(calls), loads.count("deep.kicad_sch")
    calls.clear(), loads.clear()
    items = [{"reference": f"R{k + 1}", "set": {"LCSC": f"D{k}"}} for k in range(6)]
    result = tools["set_properties"](str(child), items)
    assert result["ok"] is True and result["count"] == 6, result
    # six items cost what one item costs (the check once per call; the shared pipeline looks for the root once itself)
    assert 1 <= discovered <= 2 and len(calls) == discovered, (discovered, calls)
    # The equality is the pin: the other sheet is read as often for 6 items as for 1, not once per item.
    # The absolute bound is what the 1-item call reads since issue 213: the sheet tree walk, the lock
    # and the project check read through write_layer.load, which this test counts (before issue 213 the
    # sheet walk read through kicad_tools' parse_file, which it does not); measured: 3.
    assert loads.count("deep.kicad_sch") == read <= 3, (read, loads)


def test_calibration_the_read_counter_tells_one_call_from_six_calls(tmp_path, tools, monkeypatch, request):
    """A calibration of the counter used by the test above, not a guard of production code: six
    one-item calls read the other sheet six times as often as one call, so the counter can tell a
    per-item read from a per-call read. It does not exercise a mutated ``set_properties``."""
    root, child = _sub_project(tmp_path, tools, request)
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 101.6 + 12.7 * k, "y": 90.17, "ref": f"R{k + 1}", "value": "1k"} for k in range(6)])["status"] == "ok"
    loads: list[str] = []
    real_load = write_layer.load

    def load(path):
        loads.append(Path(path).name)
        return real_load(path)

    monkeypatch.setattr(write_layer, "load", load)
    assert tools["set_properties"](str(child), [{"reference": "R1", "set": {"LCSC": "C0"}}])["ok"] is True
    one = loads.count("deep.kicad_sch")
    loads.clear()
    for k in range(6):
        assert tools["set_properties"](str(child), [{"reference": f"R{k + 1}", "set": {"LCSC": f"E{k}"}}])["ok"] is True
    assert loads.count("deep.kicad_sch") == 6 * one != one


def test_the_part_spans_sheets_reason_names_the_duplicate_reference_case(tmp_path, tools, request):
    root, child = _sub_project(tmp_path, tools, request)
    result = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "X"}}], root_sch=str(root))
    assert "duplicate reference" in result["reason"] and "fix_annotation" in result["reason"], result


# --------------------------------------------------------------------------- delta review 5: the netlist has to follow the edit


def _set_reference_property(sheet_file: Path, uid: str, text: str) -> None:
    """Make the Reference PROPERTY text of one symbol differ from its instance reference (through the write layer)."""
    root = write_layer.load(sheet_file)
    node = next(c for c in root.children if not c.is_atom and c.name == "symbol" and sheet_editing._uuid(c) == uid)
    write_layer.set_string(sheet_editing._property(node, "Reference"), 1, text)
    write_layer.save(root, sheet_file)


def _no_clear_check(monkeypatch):
    """Switch the clearer part_spans_sheets refusal off, so that only the netlist check stands in the way."""
    monkeypatch.setattr(sheet_editing, "_check_part_on_one_sheet", lambda *a, **k: None)


def test_a_property_text_that_differs_from_the_instance_reference_cannot_hide_the_other_unit(tmp_path, tools, request):
    root, child = _kept_split(tmp_path, tools, request)
    _set_reference_property(child, sheet_editing._uuid(_units(child, "U1")[0]), "U9")
    before = _all_bytes(root.parent)
    first = tools["set_properties"](str(child), [{"reference": "U9", "set": {"Value": "STALE"}}], root_sch=str(root))
    assert first["ok"] is False and first["code"] == "part_spans_sheets", first  # the instance reference U1 is also on the root
    second = tools["set_properties"](str(root), [{"reference": "U1", "set": {"Value": "ROOTV"}}], root_sch=str(root))
    assert second["ok"] is False and second["code"] == "part_spans_sheets", second
    assert _all_bytes(root.parent) == before


def test_the_netlist_check_refuses_when_the_clear_check_is_blind(tmp_path, tools, monkeypatch, request):
    root, child = _kept_split(tmp_path, tools, request)
    _set_reference_property(child, sheet_editing._uuid(_units(child, "U1")[0]), "U9")
    _no_clear_check(monkeypatch)
    before = _all_bytes(root.parent)
    stale = tools["set_properties"](str(child), [{"reference": "U9", "set": {"Value": "STALE"}}], root_sch=str(root))
    assert stale["ok"] is True, stale  # the unit of the child is the one KiCad reads: the netlist follows
    after_stale = _all_bytes(root.parent)
    refused = tools["set_properties"](str(root), [{"reference": "U1", "set": {"Value": "ROOTV"}}], root_sch=str(root))
    assert refused["ok"] is False and refused["code"] == "write_not_verified", refused
    assert refused["check"] == "netlist_follows_edit" and "U1" in refused["reason"] and "ROOTV" in refused["reason"] and "STALE" in refused["reason"], refused
    assert _all_bytes(root.parent) == after_stale and after_stale != before


def _reused_sheet(tmp_path: Path, tools: dict) -> tuple[Path, Path]:
    """child.kicad_sch holds LM324 unit 1 (property U1) and is used twice, as instance refs U1 and U2; the root holds unit 2 of U1 and of U2."""
    root, child = _split_part(tmp_path, tools)
    assert tools["add_symbols"](str(root), [{**LM324, "ref": "U2", "x": 101.6, "unit": 2}])["status"] == "ok"
    rroot = write_layer.load(root)
    sheet_node = next(c for c in rroot.children if not c.is_atom and c.name == "sheet")
    twin = write_layer.load(root)
    twin_sheet = next(c for c in twin.children if not c.is_atom and c.name == "sheet")
    new_uuid = "33333333-3333-3333-3333-333333333333"
    twin_sheet.find_children("uuid")[0].children[0] = write_layer.string(new_uuid)
    for prop in sheet_editing._kids(twin_sheet, "property"):
        if prop.get_string(0) == "Sheetname":
            write_layer.set_string(prop, 1, "Child2")
    at = twin_sheet.find_children("at")[0]
    write_layer.set_number(at, 1, at.get_float(1) + 40)
    rroot.children.insert(rroot.children.index(sheet_node) + 1, twin_sheet)
    write_layer.save(rroot, root)
    croot = write_layer.load(child)
    symbol = next(c for c in croot.children if not c.is_atom and c.name == "symbol")
    project = symbol.find_children("instances")[0].find_children("project")[0]
    first = project.find_children("path")[0]
    clone = write_layer.load(child)
    clone_symbol = next(c for c in clone.children if not c.is_atom and c.name == "symbol")
    second = clone_symbol.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
    parent_path = first.get_string(0).rsplit("/", 1)[0]
    write_layer.set_string(second, 0, f"{parent_path}/{new_uuid}")
    write_layer.set_string(second.find_children("reference")[0], 0, "U2")
    project.children.append(second)
    write_layer.save(croot, child)
    return root, child


def test_a_sheet_used_twice_cannot_hide_the_other_unit_of_its_second_use(tmp_path, tools, monkeypatch):
    root, child = _reused_sheet(tmp_path, tools)
    own = [(r["ref"], r["sheet"]) for r in sheet_tree.placed_instances(sheet_tree.walk(root)) if r["sheet"].endswith("child.kicad_sch")]
    assert own == [("U1", "child.kicad_sch"), ("U2", "child.kicad_sch")], own
    before = _all_bytes(root.parent)
    refused = tools["set_properties"](str(root), [{"reference": "U2", "set": {"Value": "ROOTV"}}], root_sch=str(root))
    assert refused["ok"] is False and refused["code"] == "part_spans_sheets", refused
    assert _all_bytes(root.parent) == before
    _no_clear_check(monkeypatch)
    blind = tools["set_properties"](str(root), [{"reference": "U2", "set": {"Value": "ROOTV"}}], root_sch=str(root))
    assert blind["ok"] is False and blind["code"] == "write_not_verified" and blind["check"] == "netlist_follows_edit", blind
    assert _all_bytes(root.parent) == before


def test_the_netlist_check_passes_for_dnp_units_empty_and_multiline_and_custom_fields(sheet, tools, tmp_path):
    assert tools["add_symbols"](str(sheet), [{"lib_id": "Device:R", "x": 127.0, "y": 50.8, "ref": "R9", "value": "1k", "dnp": True}])["status"] == "ok"
    result = tools["set_properties"](str(sheet), [
        {"reference": "R9", "set": {"LCSC": "C1", "dnp": "x", "Empty": "", "Multi": "l1\nl2", "Spaced": "a  b ", "Description": "d", "Value": "2k"}},
        {"reference": "R1", "remove": ["Footprint"]}])
    assert result["ok"] is True and result["written"] is True, result
    value, fields = _netlist_comp(sheet, "R9", tmp_path)
    assert value == "2k" and fields["dnp"] == "x" and fields["Multi"].replace("\\n", "\n") == "l1\nl2" and fields.get("Empty", "") == "" and fields["Description"] == "d"
    assert _netlist_comp(sheet, "R1", tmp_path)[1].get("Footprint", "") == ""


def test_the_netlist_check_leaves_power_symbols_out_and_names_a_component_that_is_missing(sheet, tools, monkeypatch):
    assert tools["add_symbols"](str(sheet), [{"lib_id": "power:GND", "x": 50.8, "y": 54.61, "ref": "#PWR01", "value": "GND"}])["status"] == "ok"
    ok = tools["set_properties"](str(sheet), [{"reference": "#PWR01", "set": {"LCSC": "x"}}])
    assert ok["ok"] is True, ok  # power symbols are not in the netlist: nothing to compare
    real = sheet_editing._components_of
    monkeypatch.setattr(sheet_editing, "_components_of", lambda parsed: [c for c in real(parsed) if c["ref"] != "R2"])
    before = _bytes(sheet)
    refused = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"LCSC": "C2"}}])
    assert refused["ok"] is False and refused["code"] == "write_not_verified" and "R2" in refused["reason"], refused
    assert _bytes(sheet) == before


def test_standalone_does_not_bypass_a_unique_holder_even_when_another_project_is_unreadable(tmp_path, tools, request):
    root, child = _sub_project(tmp_path, tools, request)
    other = project_toolset._project_create(str(tmp_path / "scratch"), "other")
    shutil.copy(str(Path(other["schematic_path"]).with_suffix(".kicad_pro")), root.parent / "other.kicad_pro")
    broken = root.parent / "other.kicad_sch"
    shutil.copy(other["schematic_path"], broken)
    assert tools["create_sheets"](str(broken), [{"file": "gone.kicad_sch"}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(broken), [{"file": "gone.kicad_sch", "name": "Gone", "x": 152.4, "y": 50.8,
                                                     "pins": [{"name": "A", "direction": "input"}]}])["status"] == "ok"
    (root.parent / "gone.kicad_sch").unlink()
    result = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "X"}}], standalone=True)
    assert result["ok"] is False and result["code"] == "part_spans_sheets", result
    without = tools["set_properties"](str(child), [{"reference": "U1", "set": {"Value": "X"}}])
    assert without["code"] == "root_not_found", without  # an unreadable project and no opt-in: still unprovable


def test_a_symbol_with_a_lib_name_that_has_no_library_symbol_is_not_in_the_netlist_and_is_refused(sheet, tools):
    """Probed with kicad-cli 10.0.7: such a symbol is left out of the netlist, so no edit of it can be followed."""
    from kicad_tools.sexp import SExp

    root = _root(sheet)
    node = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == "R2")
    lib = node.find_children("lib_id")[0]
    node.children.insert(node.children.index(lib) + 1, SExp.list("lib_name", write_layer.string("R_variant")))
    write_layer.save(root, sheet)
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"LCSC": "C2"}}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and "R2: 0 components" in result["reason"], result
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- review 6: every branch of the netlist check is pinned


def _patch_netlist(monkeypatch, change):
    """Let ``change(components)`` alter the components that the staged netlist export yields (what KiCad would have written)."""
    real = sheet_editing._components_of

    def patched(parsed):
        comps = real(parsed)
        out = change(comps)
        return comps if out is None else out

    monkeypatch.setattr(sheet_editing, "_components_of", patched)


def _refused_by_the_netlist(result, *needles):
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "netlist_follows_edit", result
    for needle in needles:
        assert needle in result["reason"], (needle, result["reason"])


def test_a_custom_field_that_the_netlist_lacks_is_refused(sheet, tools, monkeypatch):
    _patch_netlist(monkeypatch, lambda comps: [{**c, "fields": {k: v for k, v in c["fields"].items() if k != "LCSC"}} for c in comps])
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"LCSC": "C2"}}])
    _refused_by_the_netlist(result, "R2", "LCSC", "C2", "no such field")
    assert _bytes(sheet) == before


def test_a_standard_field_that_the_netlist_carries_differently_is_refused(sheet, tools, monkeypatch):
    def change(comps):
        for c in comps:
            if c["ref"] == "R1":
                c["fields"]["Footprint"] = "Other:Elsewhere"
        return comps

    _patch_netlist(monkeypatch, change)
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"Footprint": "Resistor_SMD:R_0603_1608Metric"}}])
    _refused_by_the_netlist(result, "R1", "Footprint", "R_0603_1608Metric", "Other:Elsewhere")
    assert _bytes(sheet) == before


def test_a_value_that_the_netlist_carries_differently_is_refused(sheet, tools, monkeypatch):
    _patch_netlist(monkeypatch, lambda comps: [{**c, "value": "other"} if c["ref"] == "R2" else c for c in comps])
    result = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"Value": "4k7"}}])
    _refused_by_the_netlist(result, "R2", "Value", "4k7", "other")


def test_two_components_with_one_reference_are_refused_and_not_resolved_to_the_first(sheet, tools, monkeypatch):
    def change(comps):
        twin = next(c for c in comps if c["ref"] == "R2")
        return [*comps, {**twin, "fields": {**twin["fields"], "LCSC": "C2"}}]

    _patch_netlist(monkeypatch, change)
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"LCSC": "C2"}}])  # the first copy lacks LCSC, the second has it
    _refused_by_the_netlist(result, "R2", "2 components")
    assert _bytes(sheet) == before


def test_a_dry_run_refuses_exactly_like_a_real_call(sheet, tools, monkeypatch):
    _patch_netlist(monkeypatch, lambda comps: [{**c, "fields": {k: v for k, v in c["fields"].items() if k != "LCSC"}} for c in comps])
    before = _bytes(sheet)
    real = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"LCSC": "C2"}}])
    dry = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"LCSC": "C2"}}], dry_run=True)
    _refused_by_the_netlist(real, "LCSC")
    _refused_by_the_netlist(dry, "LCSC")
    assert dry["reason"] == real["reason"] and _bytes(sheet) == before


def test_a_removed_custom_field_that_the_netlist_still_has_is_refused_even_when_empty(sheet, tools, monkeypatch):
    assert tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"LCSC": "C2"}}])["ok"] is True
    for kept in ("C2", ""):
        def change(comps, kept=kept):
            for c in comps:
                if c["ref"] == "R2":
                    c["fields"]["LCSC"] = kept
            return comps

        with monkeypatch.context() as scoped:
            _patch_netlist(scoped, change)
            before = _bytes(sheet)
            result = tools["set_properties"](str(sheet), [{"reference": "R2", "remove": ["LCSC"]}])
            _refused_by_the_netlist(result, "R2", "LCSC", "removed", "netlist still has")
            assert _bytes(sheet) == before


def test_a_removed_standard_field_is_refused_while_the_netlist_has_a_value_and_accepted_when_empty(sheet, tools, monkeypatch):
    def change(comps):
        for c in comps:
            if c["ref"] == "R1":
                c["fields"]["Footprint"] = "Resistor_SMD:R_0402_1005Metric"
        return comps

    with monkeypatch.context() as scoped:
        _patch_netlist(scoped, change)
        refused = tools["set_properties"](str(sheet), [{"reference": "R1", "remove": ["Footprint"]}])
        _refused_by_the_netlist(refused, "R1", "Footprint", "netlist still has")
    accepted = tools["set_properties"](str(sheet), [{"reference": "R1", "remove": ["Footprint"]}])  # the real netlist keeps it as empty
    assert accepted["ok"] is True and accepted["written"] is True, accepted


def test_the_reason_names_the_cause_by_class(sheet, tools, monkeypatch):
    two = {}

    def change(comps):
        twin = next(c for c in comps if c["ref"] == "R2")
        return [*comps, dict(twin)]

    with monkeypatch.context() as scoped:
        _patch_netlist(scoped, change)
        two = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"LCSC": "C2"}}])
    assert "duplicate or unannotated reference" in two["reason"] and "copy elsewhere" not in two["reason"], two
    other = {}
    with monkeypatch.context() as scoped:
        _patch_netlist(scoped, lambda comps: [{**c, "value": "other"} if c["ref"] == "R2" else c for c in comps])
        other = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"Value": "4k7"}}])
    assert "copy elsewhere" in other["reason"], other  # the one case where nothing narrower is known
    spaced = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"Value": " 4k7 "}}])
    _refused_by_the_netlist(spaced, "white space")
    expanded = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"Value": "${REFERENCE}x"}}])
    _refused_by_the_netlist(expanded, "text variable")
    tilde = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"Datasheet": "~", "LCSC": "C2"}}])  # something else changes, so the netlist is looked at
    assert tilde["ok"] is True and tilde["written"] is True, tilde  # issue 183: ~ is KiCad's empty field below 20250318, an ordinary edit


# --------------------------------------------------------------------------- issue 291: no instance record, no ok


def test_a_symbol_whose_instance_path_matches_no_sheet_use_is_refused_not_ok_unchecked(sheet, tools):
    root = _root(sheet)
    node = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == "R1")
    path = node.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
    write_layer.set_string(path, 0, "/deadbeef-0000-0000-0000-000000000000")
    write_layer.save(root, sheet)
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"LCSC": "C1"}}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "netlist_follows_edit", result
    assert "matches no sheet use" in result["reason"] and "nothing was written" in result["reason"]
    assert result["causes"] == ["instance"], result
    assert _bytes(sheet) == before


def test_the_edit_netlist_check_refuses_a_symbol_with_no_instance_record_at_all():
    check = sheet_editing._netlist_follows([{"uuid": "u1", "set": {"LCSC": "C1"}, "remove": []}], {})
    with pytest.raises(sheet_authoring.SheetAuthoringError) as caught:
        check([{"ref": "R1", "value": "", "fields": {"LCSC": "C1"}}])
    assert caught.value.code == "write_not_verified" and "no instance" in str(caught.value)


# --------------------------------------------------------------------------- issue 183 (former 161): follow-ups of the issue 120 review


def _follows(set_=None, remove=(), fields=None, version=None):
    check = sheet_editing._netlist_follows([{"uuid": "u1", "set": set_ or {}, "remove": list(remove)}], {"u1": [{"ref": "R1"}]}, version)
    check([{"ref": "R1", "value": "", "fields": fields or {}}])


@pytest.mark.parametrize("name", ["Datasheet", "Description", "Footprint"])
def test_a_tilde_below_the_literal_version_is_an_ordinary_edit_to_an_empty_field(name):
    _follows({name: "~"}, fields={name: ""}, version=20231120)  # KiCad writes ~ as an empty field: no refusal


def test_a_tilde_from_the_literal_version_on_or_of_unknown_version_must_stay_literal():
    for version in (20250318, None):
        with pytest.raises(sheet_authoring.SheetAuthoringError):
            _follows({"Datasheet": "~"}, fields={"Datasheet": ""}, version=version)


def test_a_tilde_in_a_custom_field_below_the_literal_version_is_an_ordinary_edit():
    _follows({"LCSC": "~"}, fields={"LCSC": ""}, version=20231120)  # parseSchField: every raw ~ is empty below 20250318


def test_a_tilde_in_a_custom_field_from_the_literal_version_on_must_stay_literal():
    with pytest.raises(sheet_authoring.SheetAuthoringError):
        _follows({"LCSC": "~"}, fields={"LCSC": ""}, version=20250318)


@pytest.mark.parametrize("set_, remove", [({"footprint": "F:x"}, ()), ({}, ("datasheet",))])
def test_the_cause_text_names_the_field_name_case(set_, remove):
    with pytest.raises(sheet_authoring.SheetAuthoringError) as caught:
        _follows(set_, remove, fields={"footprint": "other", "datasheet": "d"})
    assert caught.value.details["causes"] == ["case"] and "only by case" in str(caught.value)


def test_the_cause_classes_have_negative_boundaries():
    assert sheet_editing._cause("Datasheet", "~", "x", 20231120) == "elsewhere"  # the netlist has text, not the empty placeholder
    assert sheet_editing._cause("Value", " x ", "y") == "elsewhere"  # not the trimmed value
    assert sheet_editing._cause("Value", " x ", "x") == "space"
    assert sheet_editing._cause("Datasheet", "~", "", 20231120) == "tilde"


def test_a_tilde_below_the_literal_version_still_refuses_a_netlist_with_text():
    with pytest.raises(sheet_authoring.SheetAuthoringError):
        _follows({"Datasheet": "~"}, fields={"Datasheet": "x"}, version=20231120)


def test_two_unannotated_parts_sharing_a_reference_are_refused_up_front(tmp_path, tools):
    """Issue 183, former issue 161 point 2: KiCad's netlist keeps one component per reference, so an edit of one
    of two parts both named R? cannot be read back; it is refused before any write, naming the reference."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R?"},
        {"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R?"}])["status"] == "ok"
    first = next(s for s in _root(sch).children if not s.is_atom and s.name == "symbol")
    before = _bytes(sch)
    refused = tools["set_properties"](str(sch), [{"uuid": sheet_editing._uuid(first), "set": {"LCSC": "C1"}}])
    assert refused["ok"] is False and refused["code"] == "shared_unannotated_reference", refused
    assert "'R?'" in refused["reason"] and "fix_annotation" in refused["reason"], refused
    assert _bytes(sch) == before


def test_an_unannotated_reference_shared_with_another_sheet_and_lib_id_is_refused_up_front(tmp_path, tools, monkeypatch):
    """Review FOLLOW-UP 1: an R? on another sheet with another lib_id is still the same netlist reference. The tools
    cannot build that tree (their own netlist check refuses the second R?), so the project index is given directly."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R?"}])["status"] == "ok"
    other = {("R?", "Device:R_Small"): [{"sheet": "child.kicad_sch", "unit": 1, "uuid": "u-other"}]}
    monkeypatch.setattr(sheet_editing, "_part_index", lambda *a, **k: (other, None))
    before = _bytes(sch)
    refused = tools["set_properties"](str(sch), [{"reference": "R?", "set": {"LCSC": "C1"}}])
    assert refused["ok"] is False and refused["code"] == "shared_unannotated_reference", refused
    assert "'R?'" in refused["reason"], refused
    assert _bytes(sch) == before


def test_one_of_several_unannotated_power_symbols_is_refused_by_uuid(tmp_path, tools):
    """Review FOLLOW-UP 2: #PWR? power symbols share one unannotated reference like R? does."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "power:GND", "x": 50.8, "y": 54.61, "ref": "#PWR?", "value": "GND"},
        {"lib_id": "power:GND", "x": 76.2, "y": 54.61, "ref": "#PWR?", "value": "GND"},
        {"lib_id": "power:GND", "x": 101.6, "y": 54.61, "ref": "#PWR?", "value": "GND"}])["status"] == "ok"
    first = next(s for s in _root(sch).children if not s.is_atom and s.name == "symbol")
    before = _bytes(sch)
    refused = tools["set_properties"](str(sch), [{"uuid": sheet_editing._uuid(first), "set": {"LCSC": "C1"}}])
    assert refused["ok"] is False and refused["code"] == "shared_unannotated_reference", refused
    assert _bytes(sch) == before


def test_the_shared_unannotated_check_reads_the_instance_reference(tmp_path, tools, monkeypatch):
    """Delta review FOLLOW-UP: the Reference field says R5, the instance reference (the netlist's) is R?."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    placed = tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R?"}])
    uid = placed["symbols"][0]["uuid"]
    _set_reference_property(sch, uid, "R5")
    other = {("R?", "Device:R_Small"): [{"sheet": "child.kicad_sch", "unit": 1, "uuid": "u-other"}]}
    monkeypatch.setattr(sheet_editing, "_part_index", lambda *a, **k: (other, None))
    before = _bytes(sch)
    refused = tools["set_properties"](str(sch), [{"uuid": uid, "set": {"LCSC": "C1"}}])
    assert refused["ok"] is False and refused["code"] == "shared_unannotated_reference", refused
    assert "'R?'" in refused["reason"], refused
    assert _bytes(sch) == before


def test_a_stray_change_to_a_field_the_call_did_not_name_is_refused(sheet, tools, monkeypatch):
    real = sheet_editing._new_property

    def also_value(node, name, value, hidden, *a, **k):
        prop = real(node, name, value, hidden, *a, **k)
        val = sheet_editing._property(node, "Value")
        write_layer.set_string(val, 1, (val.get_string(1) or "") + "X")
        return prop

    monkeypatch.setattr(sheet_editing, "_new_property", also_value)
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"LCSC": "C2"}}])
    _refused_by_the_netlist(result, "Value")
    assert any("Value" in p for p in result["problems"]), result
    assert _bytes(sheet) == before


def test_a_stray_deletion_of_a_field_the_call_did_not_name_is_refused(sheet, tools, monkeypatch):
    assert tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"LCSC": "C21190"}}])["ok"] is True
    _patch_netlist(monkeypatch, lambda comps: [{**c, "fields": {k: v for k, v in c["fields"].items() if not (c["ref"] == "R2" and k == "LCSC")}} for c in comps])
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"MPN": "x"}}])
    _refused_by_the_netlist(result, "LCSC")
    assert _bytes(sheet) == before


def _expand_x(comps, literal="10k"):
    return [{**c, "fields": {**c["fields"], "Tol": f"{literal} 5%"}} if c["ref"] == "R2" else c for c in comps]


def test_a_kept_field_with_a_text_variable_matches_its_expansion(sheet, tools, monkeypatch):
    assert tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"Tol": "10k ${X}"}}])["ok"] is True
    _patch_netlist(monkeypatch, _expand_x)
    result = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"MPN": "x"}}])
    assert result["ok"] is True, result


def test_a_stray_change_to_the_literal_part_of_a_kept_field_with_a_text_variable_is_refused(sheet, tools, monkeypatch):
    assert tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"Tol": "10k ${X}"}}])["ok"] is True
    _patch_netlist(monkeypatch, lambda comps: _expand_x(comps, "11k"))
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"MPN": "x"}}])
    _refused_by_the_netlist(result, "Tol")
    assert _bytes(sheet) == before


def test_a_private_field_the_netlist_leaves_out_is_no_stray_change(sheet, tools, monkeypatch):
    root = write_layer.load(sheet)
    node = next(s for s in root.find_children("symbol") if sheet_editing._ref(s) == "R2")
    sheet_editing._new_property(node, "Note", "mine", True).children.insert(0, write_layer.symbol("private"))
    write_layer.save(root, sheet)
    assert sheet_editing._field_values(_symbol(sheet, "R2"))["Note"] == ("mine", True)
    _patch_netlist(monkeypatch, lambda comps: [{**c, "fields": {k: v for k, v in c["fields"].items() if k != "Note"}} for c in comps])
    result = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"MPN": "x"}}])
    assert result["ok"] is True, result


def _keeps(kept: str, got: str, version):
    check = sheet_editing._netlist_follows([{"uuid": "u1", "set": {}, "remove": [], "keep": {"Tolerance": (kept, False)}}],
                                           {"u1": [{"ref": "R1"}]}, version)
    check([{"ref": "R1", "value": "", "fields": {"Tolerance": got}}])


def test_a_kept_tilde_field_read_as_empty_below_the_literal_version_is_unchanged():
    _keeps("~", "", 20250114)  # jetson-agx-thor-baseboard R320: KiCad reads a kept custom ~ as empty


def test_a_kept_tilde_field_read_as_empty_from_the_literal_version_on_is_refused():
    for version in (20250318, None):
        with pytest.raises(sheet_authoring.SheetAuthoringError):
            _keeps("~", "", version)


# --------------------------------------------------------------------------- issue 514 (a #FLG reference on two sheets)

def test_a_power_flag_reference_on_two_sheets_does_not_refuse_the_batch(tmp_path, tools, request):
    """#FLG01 on two sheets is no part split over sheets: the netlist has no component for a # reference, so the rest of the batch is applied."""
    root, child = _kept_split(tmp_path, tools, request)
    flag = {"lib_id": "power:PWR_FLAG", "ref": "#FLG01", "value": "PWR_FLAG", "y": 101.6}
    for target in (root, child):
        assert tools["add_symbols"](str(target), [{**flag, "x": 101.6}])["status"] == "ok"
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 152.4, "y": 101.6, "ref": "R9", "value": "1k"}])["status"] == "ok"
    result = tools["set_properties"](str(child), [{"reference": "R9", "set": {"LCSC": "C1"}}, {"reference": "#FLG01", "set": {"Footprint": "x"}}],
                                     root_sch=str(root))
    assert result["ok"] is True and result["count"] == 2, result


# --------------------------------------------------------------------------- issue 514: a reference conflict skips its item only


def _add_twin(sheet: Path, ref: str = "C1", uid: str = "11111111-1111-1111-1111-111111111111") -> str:
    """A second symbol with the reference of ``ref`` (not a unit of one part): selecting ``ref`` is ambiguous."""
    root = write_layer.load(sheet)
    twin = write_layer.load(sheet)
    original = next(c for c in root.children if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == ref)
    copy = next(c for c in twin.children if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == ref)
    copy.find_children("uuid")[0].children[0] = write_layer.string(uid)
    copy.find_children("at")[0].children[0] = write_layer.number(130.0)
    root.children.insert(root.children.index(original) + 1, copy)
    write_layer.save(root, sheet)
    return uid


def _symbols(sch: Path, ref: str) -> list[str]:
    return [write_layer.serialise(c, compact=True) for c in _root(sch).children
            if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == ref]


def _is_partial(result, *skipped):
    """``skipped``: (index, selector, code) per skipped item, in item order."""
    assert result["status"] == "partial" and result["ok"] is True, result
    assert result["skipped_count"] == len(skipped), result
    assert [(s["index"], s["selector"], s["code"]) for s in result["skipped"]] == list(skipped), result
    assert "NOT applied" in result["note"], result
    for row in result["skipped"]:
        assert set(row) == {"index", "selector", "code", "reason"}
        assert row["reason"].startswith(f"items[{row['index']}]") and "nothing was written" not in row["reason"].lower(), row


def test_an_ambiguous_reference_skips_its_item_and_the_rest_is_written(sheet, tools):
    _add_twin(sheet)
    twins = _symbols(sheet, "C1")
    result = tools["set_properties"](str(sheet), [
        {"reference": "R1", "set": {"LCSC": "C1"}},
        {"reference": "C1", "set": {"LCSC": "C2"}},
        {"reference": "R2", "set": {"LCSC": "C3"}},
    ])
    _is_partial(result, (1, {"reference": "C1"}, "ambiguous_reference"))
    assert "select one by uuid" in result["skipped"][0]["reason"]
    assert result["written"] is True and result["count"] == 2 and [u["reference"] for u in result["updated"]] == ["R1", "R2"], result
    assert '"LCSC" "C1"' in _props(sheet, "R1")["LCSC"] and '"LCSC" "C3"' in _props(sheet, "R2")["LCSC"]
    assert _symbols(sheet, "C1") == twins


def test_a_part_on_two_sheets_skips_its_item_and_the_rest_is_written(tmp_path, tools, request):
    root, child = _kept_split(tmp_path, tools, request)
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 152.4, "y": 101.6, "ref": "R9", "value": "1k"}])["status"] == "ok"
    part, root_bytes = _symbols(child, "U1"), root.read_bytes()
    uid = sheet_editing._uuid(_units(child, "U1")[0])
    result = tools["set_properties"](str(child), [{"uuid": uid, "set": {"Value": "X"}}, {"reference": "R9", "set": {"LCSC": "C1"}}],
                                     root_sch=str(root))
    _is_partial(result, (0, {"uuid": uid}, "part_spans_sheets"))
    assert result["written"] is True and result["count"] == 1, result
    assert '"LCSC" "C1"' in _props(child, "R9")["LCSC"]
    assert _symbols(child, "U1") == part and root.read_bytes() == root_bytes


def test_a_shared_unannotated_reference_refuses_the_whole_call(sheet, tools):
    assert tools["add_symbols"](str(sheet), [
        {"lib_id": "power:GND", "x": 50.8, "y": 54.61, "ref": "#PWR?", "value": "GND"},
        {"lib_id": "power:GND", "x": 76.2, "y": 54.61, "ref": "#PWR?", "value": "GND"}])["status"] == "ok"
    uid = sheet_editing._uuid(_symbol(sheet, "#PWR?"))
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"uuid": uid, "set": {"LCSC": "x"}}, {"reference": "R1", "set": {"LCSC": "C1"}}])
    assert result["ok"] is False and result["code"] == "shared_unannotated_reference" and _bytes(sheet) == before, result


def test_nothing_is_partly_applied_while_a_symbol_is_unannotated(sheet, tools):
    _add_twin(sheet)
    assert tools["add_symbols"](str(sheet), [{"lib_id": "Device:R", "x": 152.4, "y": 50.8, "ref": "R?", "value": "1k"}])["status"] == "ok"
    before = _bytes(sheet)
    items = [{"reference": "C1", "set": {"LCSC": "C2"}}, {"reference": "R1", "set": {"LCSC": "C1"}}]
    for dry_run in (True, False):
        result = tools["set_properties"](str(sheet), items, dry_run=dry_run)
        assert result["ok"] is False and result["code"] == "ambiguous_reference" and _bytes(sheet) == before, result


def test_a_partial_dry_run_reports_would_update_and_skipped_and_writes_nothing(sheet, tools):
    _add_twin(sheet)
    before = _bytes(sheet)
    items = [{"reference": "C1", "set": {"LCSC": "C2"}}, {"reference": "R1", "set": {"LCSC": "C1"}}]
    dry = tools["set_properties"](str(sheet), items, dry_run=True)
    _is_partial(dry, (0, {"reference": "C1"}, "ambiguous_reference"))
    assert dry["written"] is False and "updated" not in dry and [u["reference"] for u in dry["would_update"]] == ["R1"], dry
    assert _bytes(sheet) == before
    real = tools["set_properties"](str(sheet), items)
    assert real["skipped"] == dry["skipped"] and real["updated"] == dry["would_update"]


def test_unchanged_items_next_to_a_skipped_one_write_nothing_and_are_still_partial(sheet, tools):
    _add_twin(sheet)
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"Value": "10k"}}, {"reference": "C1", "set": {"LCSC": "C2"}}])
    _is_partial(result, (1, {"reference": "C1"}, "ambiguous_reference"))
    assert result["written"] is False and result["updated"][0]["properties"][0]["action"] == "unchanged", result
    assert "every property of the applied items already had the asked value" in result["note"], result
    assert _bytes(sheet) == before


def test_when_every_item_is_skipped_the_call_is_refused_as_for_the_first_alone(sheet, tools):
    _add_twin(sheet)
    _add_twin(sheet, "R2", "22222222-2222-2222-2222-222222222222")
    before = _bytes(sheet)
    items = [{"reference": "C1", "set": {"LCSC": "1"}}, {"reference": "R2", "set": {"LCSC": "1"}}]
    alone = tools["set_properties"](str(sheet), items[:1])
    assert alone["ok"] is False and alone["code"] == "ambiguous_reference" and "nothing was written" in alone["reason"], alone
    assert "skipped" not in alone and tools["set_properties"](str(sheet), items) == alone
    assert _bytes(sheet) == before


@pytest.mark.parametrize("other, code", [
    ({"reference": "ZZ9", "set": {"LCSC": "1"}}, "not_found"),
    ({"reference": "R2", "remove": ["NoSuchField"]}, "property_not_found"),
    ({"reference": "R1", "set": {"MPN": "1"}}, "invalid_spec"),  # R1 is selected twice
    ({"reference": "R2", "set": {"Reference": "R9"}}, "reference_not_settable"),
])
def test_another_refusal_next_to_a_conflict_still_refuses_the_whole_call(sheet, tools, other, code):
    _add_twin(sheet)
    before = _bytes(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"LCSC": "1"}}, {"reference": "C1", "set": {"LCSC": "1"}}, other])
    assert result["ok"] is False and result["code"] == code and "skipped" not in result, result
    assert _bytes(sheet) == before


def test_a_conflicting_part_selected_twice_still_refuses_the_whole_call(tmp_path, tools, request):
    root, child = _kept_split(tmp_path, tools, request)
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 152.4, "y": 101.6, "ref": "R9", "value": "1k"}])["status"] == "ok"
    before = _all_bytes(root.parent)
    result = tools["set_properties"](str(child), [
        {"reference": "R9", "set": {"LCSC": "1"}}, {"reference": "U1", "set": {"A": "1"}}, {"reference": "U1", "set": {"B": "1"}}],
        root_sch=str(root))
    assert result["ok"] is False and result["code"] == "invalid_spec", result
    assert _all_bytes(root.parent) == before


def test_a_failed_netlist_check_or_a_net_change_next_to_a_conflict_writes_nothing(sheet, tools, monkeypatch):
    _add_twin(sheet)
    assert tools["add_symbols"](str(sheet), [{"lib_id": "power:GND", "x": 50.8, "y": 54.61, "ref": "#PWR01", "value": "GND"}])["status"] == "ok"
    before = _bytes(sheet)
    skip = {"reference": "C1", "set": {"LCSC": "1"}}
    changed = tools["set_properties"](str(sheet), [skip, {"reference": "#PWR01", "set": {"Value": "AGND"}}])
    assert changed["ok"] is False and changed["code"] == "connectivity_changed" and _bytes(sheet) == before, changed
    _patch_netlist(monkeypatch, lambda comps: [{**c, "fields": {k: v for k, v in c["fields"].items() if k != "LCSC"}} for c in comps])
    unfollowed = tools["set_properties"](str(sheet), [skip, {"reference": "R2", "set": {"LCSC": "C2"}}])
    _refused_by_the_netlist(unfollowed, "R2", "LCSC")
    assert _bytes(sheet) == before


def test_the_usage_log_records_a_partial_result_as_partial(sheet, tools):
    from boardproof import usage_log

    _add_twin(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"LCSC": "C1"}}, {"reference": "C1", "set": {"LCSC": "C2"}}])
    for wrapped in (SimpleNamespace(structured_content=result), SimpleNamespace(content=[SimpleNamespace(text=json.dumps(result, indent=2))])):
        assert usage_log.outcome_of(wrapped) == "partial", result


def test_a_duplicate_reference_across_sheets_skips_its_item_and_the_netlist_is_not_read_as_changed(tmp_path, tools, request):
    """Two different resistors named R1 (the root and a child): the netlist lists (R1, pin) on two nets before and
    after, which is no connectivity change, so the other item is written without allow_connectivity_change."""
    root, child = _kept_split(tmp_path, tools, request)
    r = {"lib_id": "Device:R", "y": 101.6, "value": "1k"}
    assert tools["add_symbols"](str(child), [{**r, "ref": "R1", "x": 101.6}, {**r, "ref": "R9", "x": 152.4}])["status"] == "ok"
    placed = tools["add_symbols"](str(root), [{**r, "ref": "R7", "x": 101.6}])
    _rename(root, placed["symbols"][0]["uuid"], "R1")
    result = tools["set_properties"](str(child), [{"reference": "R1", "set": {"LCSC": "C1"}}, {"reference": "R9", "set": {"LCSC": "C9"}}],
                                     root_sch=str(root))
    _is_partial(result, (0, {"reference": "R1"}, "part_spans_sheets"))
    assert result["written"] is True and result["connectivity"]["changed"] is False, result
    assert "LCSC" in _names(child, "R9") and "LCSC" not in _names(child, "R1")


def test_after_a_partial_write_the_netlist_and_erc_agree_with_the_result(two_units, tools, tmp_path):
    """kicad-cli's read-back: the applied items (a resistor and every unit of an LM324) are in the netlist, the skipped one
    is not, and ERC is as before."""
    _add_twin(two_units)
    nets, erc = _nets(two_units), _erc(two_units, tmp_path)
    result = tools["set_properties"](str(two_units), [{"reference": "C1", "set": {"LCSC": "C2", "Value": "9u"}},
                                                      {"reference": "R1", "set": {"LCSC": "C1"}}, {"reference": "U1", "set": {"LCSC": "C7950"}}])
    _is_partial(result, (0, {"reference": "C1"}, "ambiguous_reference"))
    assert result["count"] == 3, result
    assert _netlist_comp(two_units, "R1", tmp_path)[1].get("LCSC") == "C1"
    assert _netlist_comp(two_units, "U1", tmp_path)[1].get("LCSC") == "C7950"
    value, fields = _netlist_comp(two_units, "C1", tmp_path)
    assert value == "1u" and "LCSC" not in fields
    assert _nets(two_units) == nets and _erc(two_units, tmp_path) == erc


def test_a_partial_standalone_result_still_says_that_other_sheets_were_not_checked(sheet, tools, tmp_path):
    _add_twin(sheet)
    alone = tmp_path / "alone" / "lonely.kicad_sch"
    alone.parent.mkdir()
    shutil.copy(sheet, alone)
    result = tools["set_properties"](str(alone), [{"reference": "C1", "set": {"LCSC": "1"}}, {"reference": "R1", "set": {"LCSC": "1"}}],
                                     standalone=True)
    _is_partial(result, (0, {"reference": "C1"}, "ambiguous_reference"))
    assert result["part_checked_standalone"] is True and "units on other sheets were not checked" in result["note"], result


# --------------------------------------------------------------------------- issue 514 review B1: a shared reference hides a net change


def _rename(sheet_file: Path, uid: str, ref: str) -> None:
    """Give one symbol another reference, in its property and its instance data (through the write layer)."""
    root = write_layer.load(sheet_file)
    node = next(c for c in root.children if not c.is_atom and c.name == "symbol" and sheet_editing._uuid(c) == uid)
    write_layer.set_string(sheet_editing._property(node, "Reference"), 1, ref)
    for project in node.find_children("instances")[0].find_children("project"):
        for path in project.find_children("path"):
            write_layer.set_string(path.find_children("reference")[0], 0, ref)
    write_layer.save(root, sheet_file)


_KEPT_UUIDS: dict[str, list[str]] = {}  # key of a kept project -> the uuids its build handed out (every copy has them)


def _kept_with_uuids(key: str, build, request, dest: Path) -> tuple[Path, list[str]]:
    """``built_once`` for a ``build(folder)`` that returns the root sheet and the uuids the tests need (issue 691)."""
    def first(folder: Path) -> Path:
        sch, _KEPT_UUIDS[key] = build(folder)
        return sch

    sch = built_once(key, first, request, dest)
    return sch, list(_KEPT_UUIDS[key])


def _resistors_on_rails(tmp_path: Path, tools: dict, rails: list[str], request) -> tuple[Path, list[str]]:
    """A copy of the project of ``_build_rails``, built once per process for each list of rails (issue 691)."""
    return _kept_with_uuids(f"set_properties rails {rails}", lambda folder: _build_rails(folder, tools, rails), request, tmp_path / "rails")


def _build_rails(folder: Path, tools: dict, rails: list[str]) -> tuple[Path, list[str]]:
    """One resistor per entry of ``rails``, each with its own power symbol on pin 1, ALL resistors named R1.
    Returns the sheet and the uuids of the power symbols."""
    made = project_toolset._project_create(str(folder), "rails")
    sch = Path(made["schematic_path"])
    placed = tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8 + 25.4 * i, "y": 50.8, "ref": f"R{i + 1}", "value": "1k"}
                                             for i in range(len(rails))])
    power = tools["add_symbols"](str(sch), [{"lib_id": f"power:{rail}", "x": 50.8 + 25.4 * i, "y": 46.99, "ref": f"#PWR0{i + 1}", "value": rail}
                                            for i, rail in enumerate(rails)])
    assert placed["status"] == "ok" and power["status"] == "ok", (placed, power)
    for row in placed["symbols"][1:]:
        _rename(sch, row["uuid"], "R1")
    return sch, [row["uuid"] for row in power["symbols"]]


def _refused_as_changed(sch: Path, tools: dict, items: list[dict]) -> None:
    before = _bytes(sch)
    for dry_run in (True, False):
        result = tools["set_properties"](str(sch), items, dry_run=dry_run)
        assert result["ok"] is False and result["code"] == "connectivity_changed", (dry_run, result)
        assert "R1" in str(result["connectivity"]) and "BPU" not in str(result), result  # the real references are reported
        assert _bytes(sch) == before


def test_a_resistor_that_moves_net_next_to_two_namesakes_is_a_connectivity_change(tmp_path, tools, request):
    """Three R1, two on VCC and one on GND: moving one VCC rail to GND leaves the (ref, pin) netlist equal."""
    sch, power = _resistors_on_rails(tmp_path, tools, ["VCC", "VCC", "GND"], request)
    _refused_as_changed(sch, tools, [{"uuid": power[0], "set": {"Value": "GND"}}])


def test_two_namesakes_that_swap_their_nets_are_a_connectivity_change(tmp_path, tools, request):
    sch, power = _resistors_on_rails(tmp_path, tools, ["VCC", "GND"], request)
    _refused_as_changed(sch, tools, [{"uuid": power[0], "set": {"Value": "GND"}}, {"uuid": power[1], "set": {"Value": "VCC"}}])


# issue 514 review B1: what the renamed copies can prove, and what stays refused


def test_a_shared_reference_across_separately_numbered_sheets_and_a_real_multi_unit_part(tmp_path, tools):
    """R1 on the root and on the child (two parts), an LM324 U2 with two units: the move is seen, an unrelated edit is written."""
    made = project_toolset._project_create(str(tmp_path / "two"), "two")
    root = Path(made["schematic_path"])
    assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    child = root.parent / "child.kicad_sch"
    r = {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "value": "1k"}
    assert tools["add_symbols"](str(root), [{**r, "ref": "R1"}])["status"] == "ok"
    placed = tools["add_symbols"](str(child), [{**r, "ref": "R7"}])
    assert tools["add_symbols"](str(child), [{**LM324, "ref": "U2", "x": 101.6, "unit": 1}, {**LM324, "ref": "U2", "x": 152.4, "unit": 2}])["status"] == "ok"
    for target, rail, ref in ((root, "VCC", "#PWR01"), (child, "VCC", "#PWR02")):
        assert tools["add_symbols"](str(target), [{"lib_id": f"power:{rail}", "x": 50.8, "y": 46.99, "ref": ref, "value": rail}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 203.2, "y": 50.8,
                                                   "pins": [{"name": "A", "direction": "input"}]}])["status"] == "ok"
    _rename(child, placed["symbols"][0]["uuid"], "R1")
    before = _all_bytes(root.parent)
    moved = tools["set_properties"](str(child), [{"reference": "#PWR02", "set": {"Value": "GND"}}], root_sch=str(root))
    assert moved["ok"] is False and moved["code"] == "connectivity_changed" and _all_bytes(root.parent) == before, moved
    ok = tools["set_properties"](str(child), [{"reference": "U2", "set": {"LCSC": "C7950"}}], root_sch=str(root))
    assert ok["ok"] is True and ok["written"] is True and ok["count"] == 2 and ok["connectivity"]["changed"] is False, ok


def test_a_shared_reference_on_a_sheet_used_twice(tmp_path, tools):
    """child.kicad_sch is used twice (R1 and R2 there); the root has a resistor that is also R2: the lossy case, provable."""
    made = project_toolset._project_create(str(tmp_path / "twice"), "twice")
    root = Path(made["schematic_path"])
    assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    child = root.parent / "child.kicad_sch"
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"},
                                             {"lib_id": "power:VCC", "x": 50.8, "y": 46.99, "ref": "#PWR01", "value": "VCC"}])["status"] == "ok"
    placed = tools["add_symbols"](str(root), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R7", "value": "1k"}])
    _rename(root, placed["symbols"][0]["uuid"], "R2")
    assert tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 152.4, "y": 50.8,
                                                   "pins": [{"name": "A", "direction": "input"}]}])["status"] == "ok"
    _use_twice(root, child, "R2")
    before = _all_bytes(root.parent)
    moved = tools["set_properties"](str(child), [{"reference": "#PWR01", "set": {"Value": "GND"}}], root_sch=str(root))
    assert moved["ok"] is False and moved["code"] == "connectivity_changed" and _all_bytes(root.parent) == before, moved
    ok = tools["set_properties"](str(root), [{"reference": "R2", "set": {"LCSC": "C1"}}], root_sch=str(root))
    assert ok["ok"] is False and ok["code"] == "part_spans_sheets", ok  # R2 is on both sheets
    ok = tools["set_properties"](str(child), [{"reference": "#PWR01", "set": {"LCSC": "x"}}], root_sch=str(root))
    assert ok["ok"] is True and ok["connectivity"]["changed"] is False, ok


def _use_twice(root: Path, child: Path, second_ref: str) -> None:
    """A second sheet symbol for ``child``; its resistor's reference in that use is ``second_ref``."""
    parent = write_layer.load(root)
    sheet_node = next(c for c in parent.children if not c.is_atom and c.name == "sheet")
    twin_sheet = next(c for c in write_layer.load(root).children if not c.is_atom and c.name == "sheet")
    new_uuid = "44444444-4444-4444-4444-444444444444"
    twin_sheet.find_children("uuid")[0].children[0] = write_layer.string(new_uuid)
    for prop in sheet_editing._kids(twin_sheet, "property"):
        if prop.get_string(0) == "Sheetname":
            write_layer.set_string(prop, 1, "Child2")
    at = twin_sheet.find_children("at")[0]
    write_layer.set_number(at, 1, at.get_float(1) + 40)
    parent.children.insert(parent.children.index(sheet_node) + 1, twin_sheet)
    write_layer.save(parent, root)
    tree = write_layer.load(child)
    for symbol, clone in zip(tree.find_children("symbol"), write_layer.load(child).find_children("symbol"), strict=True):
        project = symbol.find_children("instances")[0].find_children("project")[0]
        second = clone.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
        write_layer.set_string(second, 0, f"{second.get_string(0).rsplit('/', 1)[0]}/{new_uuid}")
        ref = second.find_children("reference")[0]
        write_layer.set_string(ref, 0, "#PWR02" if ref.get_string(0).startswith("#") else second_ref)
        project.children.append(second)
    write_layer.save(tree, child)


def _twin_sheet_with_an_extra_resistor(sheet: Path, tools: dict) -> list[dict]:
    """The C1 twin (a shared reference) plus an item that edits R2 only."""
    _add_twin(sheet)
    return [{"reference": "R2", "set": {"LCSC": "C2"}}]


def _unverifiable(sheet: Path, tools: dict, items: list[dict], why: str, *, advised: bool = True) -> None:
    before = _bytes(sheet)
    for dry_run in (True, False):
        result = tools["set_properties"](str(sheet), items, dry_run=dry_run)
        assert result["ok"] is False and result["code"] == "connectivity_unverifiable", (dry_run, result)
        reason = result["reason"]
        assert why in reason and "C1" in reason and "would alter" not in reason, reason
        assert ("fix_annotation" in reason) is advised, reason
        assert _bytes(sheet) == before
    forced = tools["set_properties"](str(sheet), items, allow_connectivity_change=True)
    assert forced["ok"] is True and forced["written"] is True, forced
    assert [c["type"] for c in forced["connectivity"]["changes"]["items"]] == ["not_checked"], forced


def _edit_sheet(sheet: Path, change) -> None:
    root = write_layer.load(sheet)
    change(root, {sheet_editing._ref(s): s for s in root.find_children("symbol")})
    write_layer.save(root, sheet)


def test_a_text_variable_keeps_the_refusal_where_a_reference_is_shared(sheet, tools):
    items = _twin_sheet_with_an_extra_resistor(sheet, tools)
    _edit_sheet(sheet, lambda root, symbols: write_layer.set_string(root.find_children("label")[0], 0, "${X}"))
    _unverifiable(sheet, tools, items, "text variable")


def _proven(sheet: Path, tools: dict, items: list[dict]) -> None:
    """The edit of R2 is written as unchanged, and a wire end of R1 pulled off its net is still seen."""
    result = tools["set_properties"](str(sheet), items)
    assert result["ok"] is True and result["written"] is True and result["connectivity"]["changed"] is False, result
    before = _bytes(sheet)
    cut = tools["delete_wires"](str(sheet), [{"region": [50.0, 40.0, 51.0, 47.5]}])
    assert cut["ok"] is False and cut["code"] == "connectivity_changed" and _bytes(sheet) == before, cut


def test_a_lib_name_symbol_is_told_apart_where_a_reference_is_shared(sheet, tools):
    """Refused until issue 567; its pins are those of the local library copy, and only its reference is renamed."""
    items = _twin_sheet_with_an_extra_resistor(sheet, tools)

    def change(root, symbols):
        entry = next(e for e in root.find_children("lib_symbols")[0].find_children("symbol") if e.get_string(0) == "Device:R")
        copy = next(e for e in write_layer.load(sheet).find_children("lib_symbols")[0].find_children("symbol") if e.get_string(0) == "Device:R")
        write_layer.set_string(copy, 0, "R_1")
        for unit in copy.find_children("symbol"):
            write_layer.set_string(unit, 0, unit.get_string(0).replace("R_", "R_1_", 1))
        root.find_children("lib_symbols")[0].children.append(copy)
        assert entry is not None
        lib = symbols["R1"].find_children("lib_id")[0]
        symbols["R1"].children.insert(symbols["R1"].children.index(lib) + 1, write_layer_lib_name("R_1"))

    _edit_sheet(sheet, change)
    _proven(sheet, tools, items)


def test_a_multi_unit_symbol_that_shares_a_reference_is_told_apart(sheet, tools):
    """Refused until issue 567; each placed unit now has a reference of its own."""
    items = _twin_sheet_with_an_extra_resistor(sheet, tools)
    placed = tools["add_symbols"](str(sheet), [{**LM324, "x": 127.0, "y": 90.17, "unit": 1}])
    _rename(sheet, placed["symbols"][0]["uuid"], "C1")
    _proven(sheet, tools, items)


def test_a_stale_instance_path_keeps_the_refusal_where_a_reference_is_shared(sheet, tools):
    items = _twin_sheet_with_an_extra_resistor(sheet, tools)

    def change(root, symbols):
        path = symbols["R1"].find_children("instances")[0].find_children("project")[0].find_children("path")[0]
        write_layer.set_string(path, 0, "/deadbeef-0000-0000-0000-000000000000")

    _edit_sheet(sheet, change)
    # no advice beside stale instance data: which stale entry kicad-cli takes is not known (the next test: a hidden unit's)
    _unverifiable(sheet, tools, items, "stale or unproven", advised=False)


def test_no_annotation_is_offered_where_another_unit_of_a_part_holds_the_stale_data(sheet, tools):
    """Every part has its reference, yet kicad-cli reads unit 2 by its stale entry, as U7, so annotating is not the way out."""
    items = [{"reference": "R2", "set": {"LCSC": "C2"}}]
    placed = [tools["add_symbols"](str(sheet), [{**LM324, "x": x, "y": 90.17, "unit": unit}]) for unit, x in ((1, 101.6), (2, 127.0))]
    units = [p["symbols"][0]["uuid"] for p in placed]
    for uid in units:
        _rename(sheet, uid, "U1")

    def change(root, _symbols):
        second = next(s for s in root.find_children("symbol") if sheet_editing._uuid(s) == units[1])
        path = second.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
        write_layer.set_string(path, 0, "/deadbeef-0000-0000-0000-000000000000")
        write_layer.set_string(path.find_children("reference")[0], 0, "U7")

    _edit_sheet(sheet, change)
    result = tools["set_properties"](str(sheet), items)
    assert result.get("code") == "connectivity_unverifiable", result
    assert "stale or unproven" in result["reason"] and "fix_annotation" not in result["reason"], result


def test_a_symbol_without_instance_data_keeps_the_refusal_where_a_reference_is_shared(sheet, tools):
    items = _twin_sheet_with_an_extra_resistor(sheet, tools)
    _edit_sheet(sheet, lambda root, symbols: sheet_editing._remove(symbols["R1"], symbols["R1"].find_children("instances")))
    _unverifiable(sheet, tools, items, "no single instance reference")


@pytest.mark.parametrize("fault, why", [
    ("lost_component", "does not list exactly the renamed components"),
    ("pin_twice", "a pin is on two nets"),
    ("other_topology", "does not reproduce the project's netlist"),
])
def test_a_renamed_copy_that_says_something_else_is_not_trusted(sheet, tools, monkeypatch, fault, why):
    items = _twin_sheet_with_an_extra_resistor(sheet, tools)
    real = sheet_editing.nets_from

    def faulty(root, capture=None):
        nets = real(root, capture)
        comps = (capture or {}).get("components", [])
        if not any(c["ref"].startswith("BPU") for c in comps):
            return nets
        if fault == "lost_component":
            capture["components"] = comps[1:]
        elif fault == "pin_twice":
            nets["extra"] = frozenset([next(iter(next(iter(nets.values()))))])
        else:
            first, second = [n for n in nets if len(nets[n]) == 1][:2]
            nets[first] = nets[first] | nets.pop(second)
        return nets

    monkeypatch.setattr(sheet_editing, "nets_from", faulty)
    _unverifiable(sheet, tools, items, why)


def test_one_of_two_namesakes_leaving_their_common_net_is_a_connectivity_change(tmp_path, tools, request):
    """Both R1 on VCC: one rail becomes GND. compare_nets on the project's own netlists reports the same with and without
    the change (a false merged of the unconnected pins 2), so it cannot see the move."""
    sch, power = _resistors_on_rails(tmp_path, tools, ["VCC", "VCC"], request)
    _refused_as_changed(sch, tools, [{"uuid": power[0], "set": {"Value": "GND"}}])


def test_every_placed_unit_gets_a_name_of_its_own():
    def record(ref, uuid, unit, lib="Device:R", count="1"):
        return {"sheet": "a.kicad_sch", "path": "/p", "uuid": uuid, "ref": ref, "unit": unit, "lib_id": lib, "unit_count": count,
                "stale_only": "no", "live_entries": "", "unproven_paths": "", "on_board": "yes"}

    records = [record("R1", "a", "1"), record("R1", "b", "1"), record("U1", "c", "1", "x:LM", "5"), record("U1", "d", "2", "x:LM", "5")]
    assert sheet_editing._shared_references(records) == ["R1"]
    names, real = sheet_editing._unique_names(records)
    by_uuid = {key[2]: name for key, name in names.items()}
    assert by_uuid["a"] != by_uuid["b"] and by_uuid["c"] != by_uuid["d"] and sorted(real.values()) == ["R1", "R1", "U1", "U1"]
    two_parts = [record("U1", "c", "1", "x:LM324", "5"), record("U1", "d", "2", "x:LM358", "3")]
    assert sheet_editing._shared_references(two_parts) == ["U1"]  # other lib_id: not one part, whatever the unit numbers


def test_one_of_two_parallel_namesakes_moving_to_an_earlier_net_name_is_a_connectivity_change(tmp_path, tools):
    """Both pins of both R1 on the same two nets; one VCC rail becomes AAA. compare_nets keeps the last net per
    (ref, pin), here still VCC, so on the project's own netlists it reads no change at all."""
    made = project_toolset._project_create(str(tmp_path / "par"), "par")
    sch = Path(made["schematic_path"])
    placed = tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8 + 25.4 * i, "y": 50.8, "ref": f"R{i + 1}", "value": "1k"} for i in range(2)])
    power = tools["add_symbols"](str(sch), [{"lib_id": f"power:{rail}", "x": 50.8 + 25.4 * i, "y": y, "ref": f"#PWR0{n}", "value": rail}
                                            for n, (i, rail, y) in enumerate([(0, "VCC", 46.99), (1, "VCC", 46.99), (0, "GND", 54.61), (1, "GND", 54.61)], 1)])
    assert placed["status"] == "ok" and power["status"] == "ok", (placed, power)
    _rename(sch, placed["symbols"][1]["uuid"], "R1")
    _refused_as_changed(sch, tools, [{"uuid": power["symbols"][0]["uuid"], "set": {"Value": "AAA"}}])


# issue 514 delta review 1: the tree does not show every shared reference


def _instance_entry(sheet_file: Path, uid: str, change) -> None:
    root = write_layer.load(sheet_file)
    node = next(c for c in root.children if not c.is_atom and c.name == "symbol" and sheet_editing._uuid(c) == uid)
    change(node, node.find_children("instances")[0].find_children("project")[0])
    write_layer.save(root, sheet_file)


def _parallel(tmp_path: Path, tools: dict, request) -> tuple[Path, list[str], str]:
    """A copy of the project of ``_build_parallel``, built once per process (issue 691)."""
    sch, (*power, second) = _kept_with_uuids("set_properties parallel", lambda folder: _build_parallel(folder, tools), request, tmp_path / "par")
    return sch, power, second


def _build_parallel(folder: Path, tools: dict) -> tuple[Path, list[str]]:
    """R1 and R9, both between VCC and nothing else; returns the sheet, the power uuids and the second resistor's uuid."""
    made = project_toolset._project_create(str(folder), "par")
    sch = Path(made["schematic_path"])
    placed = tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8 + 25.4 * i, "y": 50.8, "ref": ref, "value": "1k"}
                                             for i, ref in enumerate(("R1", "R9"))])
    power = tools["add_symbols"](str(sch), [{"lib_id": "power:VCC", "x": 50.8 + 25.4 * i, "y": 46.99, "ref": f"#PWR0{i + 1}", "value": "VCC"}
                                            for i in range(2)])
    assert placed["status"] == "ok" and power["status"] == "ok", (placed, power)
    return sch, [*(row["uuid"] for row in power["symbols"]), placed["symbols"][1]["uuid"]]


def _stale_entry(node, project) -> None:
    path = project.find_children("path")[0]
    write_layer.set_string(path, 0, "/deadbeef-0000-0000-0000-000000000000")
    write_layer.set_string(path.find_children("reference")[0], 0, "R1")


def _doubled_entry(sheet_file: Path, uid: str):
    def change(node, project):
        spare = write_layer.load(sheet_file)
        twin = next(c for c in spare.children if not c.is_atom and c.name == "symbol" and sheet_editing._uuid(c) == uid)
        entry = twin.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
        write_layer.set_string(entry.find_children("reference")[0], 0, "R1")
        project.children.append(entry)
    return change


@pytest.mark.parametrize("kind", ["stale", "doubled"])
def test_a_shared_reference_hidden_in_the_instance_data_is_not_written_as_unchanged(tmp_path, tools, kind, request):
    sch, power, second = _parallel(tmp_path, tools, request)
    _instance_entry(sch, second, _stale_entry if kind == "stale" else _doubled_entry(sch, second))
    before = _bytes(sch)
    for dry_run in (True, False):
        result = tools["set_properties"](str(sch), [{"uuid": power[0], "set": {"Value": "AAA"}}], dry_run=dry_run)
        assert result["ok"] is False and result["code"] == "connectivity_unverifiable", (dry_run, result)
        assert "R1" in result["reason"] and _bytes(sch) == before, result


def test_an_edited_renamed_copy_that_does_not_reproduce_the_netlist_is_not_trusted(sheet, tools, monkeypatch):
    items = _twin_sheet_with_an_extra_resistor(sheet, tools)
    real, seen = sheet_editing.nets_from, []

    def faulty(root, capture=None):
        nets = real(root, capture)
        if any(c["ref"].startswith("BPU") for c in (capture or {}).get("components", [])):
            seen.append(1)
            if len(seen) == 2:  # the copy of the edited sheet only
                first, second = [n for n in nets if len(nets[n]) == 1][:2]
                nets[first] = nets[first] | nets.pop(second)
        return nets

    monkeypatch.setattr(sheet_editing, "nets_from", faulty)
    _unverifiable_reason = tools["set_properties"](str(sheet), items)
    assert _unverifiable_reason["code"] == "connectivity_unverifiable", _unverifiable_reason
    assert "does not reproduce" in _unverifiable_reason["reason"]


def test_a_real_net_named_like_a_renamed_reference_is_reported_as_it_is(tmp_path, tools, request):
    sch, power = _resistors_on_rails(tmp_path, tools, ["VCC", "VCC"], request)
    result = tools["set_properties"](str(sch), [{"uuid": power[0], "set": {"Value": "BPU2"}}])
    assert result["code"] == "connectivity_changed" and "BPU2" in str(result["connectivity"]), result


def test_an_off_board_symbol_does_not_make_the_renamed_copies_unusable(sheet, tools):
    _twin_sheet_with_an_extra_resistor(sheet, tools)
    _edit_sheet(sheet, lambda root, symbols: write_layer.set_symbol(symbols["R2"].find_children("on_board")[0], 0, "no"))
    result = tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"LCSC": "C1"}}])
    assert result["ok"] is True and result["written"] is True, result


def test_two_unannotated_symbols_get_names_of_their_own(sheet, tools):
    _add_twin(sheet)
    assert tools["add_symbols"](str(sheet), [{"lib_id": "Device:R", "x": 152.4 + 25.4 * i, "y": 50.8, "ref": "R?", "value": "1k"}
                                             for i in range(2)])["status"] == "ok"
    result = tools["set_properties"](str(sheet), [{"reference": "R2", "set": {"LCSC": "C2"}}])
    assert result["ok"] is True and result["written"] is True, result


# issue 514 delta review 2: an entry kicad-cli reads as R? leaves the pin out of the netlist


def _railed_pair(tmp_path: Path, tools: dict, request) -> tuple[Path, list[str], str]:
    """A copy of the project of ``_build_railed``, built once per process (issue 691)."""
    sch, (*power, second) = _kept_with_uuids("set_properties railed pair", lambda folder: _build_railed(folder, tools), request, tmp_path / "par")
    return sch, power, second


def _build_railed(folder: Path, tools: dict) -> tuple[Path, list[str]]:
    """``_build_parallel`` with pin 2 of both resistors on GND, so no pin is on two nets before the edit."""
    sch, (*power, second) = _build_parallel(folder, tools)
    assert tools["add_symbols"](str(sch), [{"lib_id": "power:GND", "x": 50.8 + 25.4 * i, "y": 54.61, "ref": f"#PWR1{i}", "value": "GND"}
                                           for i in range(2)])["status"] == "ok"
    return sch, [*power, second]


def _hide(sch: Path, uid: str, kind: str, ref: str) -> None:
    """kicad-cli reads the symbol ``uid`` as ``ref`` while the tree keeps reading its own reference."""
    def stale(node, project):
        path = project.find_children("path")[0]
        write_layer.set_string(path, 0, "/deadbeef-0000-0000-0000-000000000000")
        write_layer.set_string(path.find_children("reference")[0], 0, ref)

    def doubled(node, project):
        spare = write_layer.load(sch)
        twin = next(c for c in spare.children if not c.is_atom and c.name == "symbol" and sheet_editing._uuid(c) == uid)
        entry = twin.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
        write_layer.set_string(entry.find_children("reference")[0], 0, ref)
        project.children.append(entry)

    _instance_entry(sch, uid, stale if kind == "stale" else doubled)


@pytest.mark.parametrize("kind, why", [("stale", "stale or unproven"), ("doubled", "no single instance reference")])
@pytest.mark.parametrize("hidden", ["R1", "R?", "#R9"])
def test_a_reference_only_kicad_reads_cannot_hide_a_move(tmp_path, tools, kind, why, hidden, request):
    sch, power, second = _railed_pair(tmp_path, tools, request)
    _hide(sch, second, kind, hidden)
    before = _bytes(sch)
    for rail in power[:1] if hidden == "R1" else power[1:]:  # R1: the other rail; R?, #R9: the hidden resistor's own
        for dry_run in (True, False):
            result = tools["set_properties"](str(sch), [{"uuid": rail, "set": {"Value": "AAA"}}], dry_run=dry_run)
            assert result["ok"] is False and result["code"] == "connectivity_unverifiable", (dry_run, result)
            assert why in result["reason"] and _bytes(sch) == before, result


@pytest.mark.parametrize("kind", ["stale", "doubled"])
def test_a_skipped_item_does_not_let_a_hidden_unannotated_move_through(tmp_path, tools, kind, request):
    """The skipped part spans two sheets, so the tree shows no shared reference."""
    root, _child = _kept_split(tmp_path, tools, request)
    placed = tools["add_symbols"](str(root), [{"lib_id": "Device:R", "x": 152.4 + 25.4 * i, "y": 101.6, "ref": ref, "value": "1k"}
                                              for i, ref in enumerate(("R8", "R9"))])
    power = tools["add_symbols"](str(root), [{"lib_id": f"power:{rail}", "x": 152.4 + 25.4 * i, "y": y, "ref": f"#PWR{n}", "value": rail}
                                             for n, (i, y, rail) in enumerate([(0, 97.79, "VCC"), (1, 97.79, "VCC"),
                                                                              (0, 105.41, "GND"), (1, 105.41, "GND")], 1)])
    assert placed["status"] == "ok" and power["status"] == "ok", (placed, power)
    _hide(root, placed["symbols"][1]["uuid"], kind, "R?")
    before = _all_bytes(root.parent)
    result = tools["set_properties"](str(root), [{"reference": "U1", "set": {"LCSC": "C1"}},
                                                 {"uuid": power["symbols"][1]["uuid"], "set": {"Value": "AAA"}}])
    assert result["ok"] is False and result["code"] == "connectivity_unverifiable" and _all_bytes(root.parent) == before, result


def test_the_move_of_a_plainly_unannotated_pin_is_seen(tmp_path, tools, request):
    sch, power, second = _railed_pair(tmp_path, tools, request)
    _rename(sch, second, "R?")
    result = tools["set_properties"](str(sch), [{"uuid": power[1], "set": {"Value": "AAA"}}])
    assert result["ok"] is False and result["code"] == "connectivity_changed", result


def test_an_unannotated_power_symbol_does_not_stop_a_partial_result(sheet, tools):
    _add_twin(sheet)
    assert tools["add_symbols"](str(sheet), [{"lib_id": "power:GND", "x": 152.4, "y": 50.8, "ref": "#PWR?", "value": "GND"}])["status"] == "ok"
    result = tools["set_properties"](str(sheet), [{"reference": "C1", "set": {"LCSC": "C2"}}, {"reference": "R1", "set": {"LCSC": "C1"}}])
    _is_partial(result, (0, {"reference": "C1"}, "ambiguous_reference"))


def test_an_unproven_instance_path_is_not_given_a_name():
    record = {"sheet": "a.kicad_sch", "path": "/p", "uuid": "a", "ref": "R1", "unit": "1", "lib_id": "Device:R", "unit_count": "1",
              "stale_only": "no", "live_entries": "", "unproven_paths": "/x", "on_board": "yes"}
    with pytest.raises(sheet_editing._CannotRename):
        sheet_editing._unique_names([record])


# issue 514 delta review 3


def test_a_sheet_excluded_from_the_board_does_not_stop_an_edit_elsewhere(tmp_path, tools):
    made = project_toolset._project_create(str(tmp_path / "off"), "off")
    root = Path(made["schematic_path"])
    assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    child = root.parent / "child.kicad_sch"
    r = {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "value": "1k"}
    assert tools["add_symbols"](str(root), [{**r, "ref": "R5"}])["status"] == "ok"
    assert tools["add_symbols"](str(child), [{**r, "ref": "R1"}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 152.4, "y": 50.8,
                                                   "pins": [{"name": "A", "direction": "input"}]}])["status"] == "ok"
    parsed = write_layer.load(root)
    write_layer.set_symbol(parsed.find_children("sheet")[0].find_children("on_board")[0], 0, "no")
    write_layer.save(parsed, root)
    result = tools["set_properties"](str(root), [{"reference": "R5", "set": {"LCSC": "C1"}}])
    assert result["ok"] is True and result["written"] is True, result
