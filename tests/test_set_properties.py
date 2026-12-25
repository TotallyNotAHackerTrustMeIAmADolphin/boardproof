"""set_properties (GitHub issue 120), with real kicad-cli.

A downstream project places symbols with add_symbols and then needs the sourcing fields on them
(LCSC, Datasheet, Description, Value, Footprint) without rebuilding the sheet. These tests build a
small sheet through the tools, set, add and remove instance properties in one call, and read the
result back from the raw file, from kicad-cli's netlist and from its ERC.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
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


@pytest.fixture
def sheet(tmp_path, tools) -> Path:
    """R1 (50.8, 50.8) with a Footprint, R2 (76.2, 50.8), C1 (101.6, 50.8); R1.1 and R2.1 share a net label."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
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


def _root(sch: Path):
    return write_layer.load(sch)


def _symbol(sch: Path, ref: str):
    return next(s for s in _root(sch).children if not s.is_atom and s.name == "symbol" and sheet_editing._ref(s) == ref)


def _bytes(sch: Path) -> dict:
    return {p.name: p.read_bytes() for p in sch.parent.iterdir() if p.is_file()}


def test_other_nodes_and_instance_data_are_untouched(sheet, tools):
    others = {u: write_layer.serialise(c, compact=True) for c in _root(sheet).children if not c.is_atom
              for u in [sheet_editing._uuid(c)] if u and sheet_editing._ref(c) != "R1" or c.name != "symbol" and u}
    r1_instances = write_layer.serialise(sheet_editing._kids(_symbol(sheet, "R1"), "instances")[0], compact=True)
    assert tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"LCSC": "C1"}, "remove": ["Datasheet"]}])["ok"] is True
    after = {u: write_layer.serialise(c, compact=True) for c in _root(sheet).children if not c.is_atom
             for u in [sheet_editing._uuid(c)] if u and sheet_editing._ref(c) != "R1" or c.name != "symbol" and u}
    assert after == others
    assert write_layer.serialise(sheet_editing._kids(_symbol(sheet, "R1"), "instances")[0], compact=True) == r1_instances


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


def _units(sch: Path, ref: str) -> list:
    nodes = [c for c in _root(sch).children if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == ref]
    return sorted(nodes, key=lambda n: n.find_children("unit")[0].get_float(0))

LM324 = {"lib_id": "Amplifier_Operational:LM324", "ref": "U1", "value": "LM324", "y": 50.8}


def _split_part(tmp_path: Path, tools: dict) -> tuple[Path, Path]:
    """LM324 U1: unit 1 on child.kicad_sch, unit 2 on the root sheet, the child attached to the root."""
    made = project_toolset._project_create(str(tmp_path / "split"), "split")
    root = Path(made["schematic_path"])
    assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    child = root.parent / "child.kicad_sch"
    assert tools["add_symbols"](str(child), [{**LM324, "x": 50.8, "unit": 1}])["status"] == "ok"
    assert tools["add_symbols"](str(root), [{**LM324, "x": 50.8, "unit": 2}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 152.4, "y": 50.8,
                                                   "pins": [{"name": "A", "direction": "input"}]}])["status"] == "ok"
    return root, child


# --------------------------------------------------------------------------- review follow-ups


# --------------------------------------------------------------------------- delta review 2 (B1', B2, lib_name)

# --------------------------------------------------------------------------- delta review 3 (B1'': the root is not always beside the sheet)


def _all_bytes(folder: Path) -> dict:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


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


# --------------------------------------------------------------------------- issue 291: no instance record, no ok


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


def test_the_usage_log_records_a_partial_result_as_partial(sheet, tools):
    from boardproof import usage_log

    _add_twin(sheet)
    result = tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"LCSC": "C1"}}, {"reference": "C1", "set": {"LCSC": "C2"}}])
    for wrapped in (SimpleNamespace(structured_content=result), SimpleNamespace(content=[SimpleNamespace(text=json.dumps(result, indent=2))])):
        assert usage_log.outcome_of(wrapped) == "partial", result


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


def _resistors_on_rails(tmp_path: Path, tools: dict, rails: list[str]) -> tuple[Path, list[str]]:
    """One resistor per entry of ``rails``, each with its own power symbol on pin 1, ALL resistors named R1.
    Returns the sheet and the uuids of the power symbols."""
    made = project_toolset._project_create(str(tmp_path / "rails"), "rails")
    sch = Path(made["schematic_path"])
    placed = tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8 + 25.4 * i, "y": 50.8, "ref": f"R{i + 1}", "value": "1k"}
                                             for i in range(len(rails))])
    power = tools["add_symbols"](str(sch), [{"lib_id": f"power:{rail}", "x": 50.8 + 25.4 * i, "y": 46.99, "ref": f"#PWR0{i + 1}", "value": rail}
                                            for i, rail in enumerate(rails)])
    assert placed["status"] == "ok" and power["status"] == "ok", (placed, power)
    for row in placed["symbols"][1:]:
        _rename(sch, row["uuid"], "R1")
    return sch, [row["uuid"] for row in power["symbols"]]


# issue 514 review B1: what the renamed copies can prove, and what stays refused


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


# issue 514 delta review 1: the tree does not show every shared reference


def _instance_entry(sheet_file: Path, uid: str, change) -> None:
    root = write_layer.load(sheet_file)
    node = next(c for c in root.children if not c.is_atom and c.name == "symbol" and sheet_editing._uuid(c) == uid)
    change(node, node.find_children("instances")[0].find_children("project")[0])
    write_layer.save(root, sheet_file)


def _parallel(tmp_path: Path, tools: dict) -> tuple[Path, list[str], str]:
    """R1 and R9, both between VCC and nothing else; returns the sheet, the power uuids and the second resistor's uuid."""
    made = project_toolset._project_create(str(tmp_path / "par"), "par")
    sch = Path(made["schematic_path"])
    placed = tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8 + 25.4 * i, "y": 50.8, "ref": ref, "value": "1k"}
                                             for i, ref in enumerate(("R1", "R9"))])
    power = tools["add_symbols"](str(sch), [{"lib_id": "power:VCC", "x": 50.8 + 25.4 * i, "y": 46.99, "ref": f"#PWR0{i + 1}", "value": "VCC"}
                                            for i in range(2)])
    assert placed["status"] == "ok" and power["status"] == "ok", (placed, power)
    return sch, [row["uuid"] for row in power["symbols"]], placed["symbols"][1]["uuid"]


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


@pytest.mark.parametrize("kind", ["doubled"])
def test_a_shared_reference_hidden_in_the_instance_data_is_not_written_as_unchanged(tmp_path, tools, kind):
    sch, power, second = _parallel(tmp_path, tools)
    _instance_entry(sch, second, _stale_entry if kind == "stale" else _doubled_entry(sch, second))
    before = _bytes(sch)
    for dry_run in (True, False):
        result = tools["set_properties"](str(sch), [{"uuid": power[0], "set": {"Value": "AAA"}}], dry_run=dry_run)
        assert result["ok"] is False and result["code"] == "connectivity_unverifiable", (dry_run, result)
        assert "R1" in result["reason"] and _bytes(sch) == before, result


def test_a_real_net_named_like_a_renamed_reference_is_reported_as_it_is(tmp_path, tools):
    sch, power = _resistors_on_rails(tmp_path, tools, ["VCC", "VCC"])
    result = tools["set_properties"](str(sch), [{"uuid": power[0], "set": {"Value": "BPU2"}}])
    assert result["code"] == "connectivity_changed" and "BPU2" in str(result["connectivity"]), result


# issue 514 delta review 2: an entry kicad-cli reads as R? leaves the pin out of the netlist


def test_an_unproven_instance_path_is_not_given_a_name():
    record = {"sheet": "a.kicad_sch", "path": "/p", "uuid": "a", "ref": "R1", "unit": "1", "lib_id": "Device:R", "unit_count": "1",
              "stale_only": "no", "live_entries": "", "unproven_paths": "/x", "on_board": "yes"}
    with pytest.raises(sheet_editing._CannotRename):
        sheet_editing._unique_names([record])
