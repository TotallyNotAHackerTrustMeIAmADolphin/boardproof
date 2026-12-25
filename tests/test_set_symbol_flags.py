"""set_symbol_flags (GitHub issue 273), with real kicad-cli.

A peer needed ``in_bom no`` on two net-tie symbols (KiCad's parity check: "exclude from BOM differs") and no tool could set
the real flags: ``set_properties`` only sets fields. These tests set in_bom, dnp and on_board on placed symbols in one call
and read the result back from the raw file, from kicad-cli's netlist and from its ERC, then probe the fail-open checklist
(docs/dispatch/fail-open-checklist.md) item by item.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, kicad_lock, sheet_editing, sheet_flags, write_layer
from tests import _kicad_faults as faults
from boardproof.sheet_authoring import SheetAuthoringError
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests.test_set_properties import (
    LM324,
    _all_bytes,
    _bytes,
    _erc,
    _nets,
    _reused_sheet,
    _root,
    _split_part,
    _symbol,
    _units,
)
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
    """R1 (50.8, 50.8), R2 (76.2, 50.8), C1 (101.6, 50.8); R1.1 and R2.1 share the local label NETA."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"},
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
def two_units(sheet, tools) -> Path:
    spec = {**LM324, "y": 90.17}
    assert tools["add_symbols"](str(sheet), [{**spec, "x": 50.8, "unit": 1}, {**spec, "x": 101.6, "unit": 2}])["status"] == "ok"
    return sheet


def _flags(sch: Path, ref: str) -> list[dict[str, str]]:
    """The raw (in_bom ..), (dnp ..), (on_board ..) texts of every unit of ``ref``, by unit."""
    out = []
    for node in _units(sch, ref):
        out.append({n: write_layer.serialise(node.find_children(n)[0], compact=True) for n in sheet_flags.FLAGS})
    return out


def _netlist(sch: Path, tmp_path: Path) -> dict[str, list[str]]:
    """kicad-cli's netlist: reference -> names of its flag properties; an absent reference is not in the netlist."""
    out = kicad_cli.export_netlist(sch, tmp_path / "probe.net")
    comps = sheet_editing._components_of(write_layer.load(out))
    return {c["ref"]: sorted(c["properties"]) for c in comps}


def _lines(sch: Path) -> list[str]:
    return sch.read_text(encoding="utf-8").splitlines()


def _set(tools, sch, items, **kw):
    return tools["set_symbol_flags"](str(sch), items, **kw)


# --------------------------------------------------------------------------- the acceptance case


def test_in_bom_and_dnp_on_two_symbols_in_one_call(sheet, tools, tmp_path):
    nets, erc, before_lines = _nets(sheet), _erc(sheet, tmp_path), _lines(sheet)
    assert _netlist(sheet, tmp_path)["R1"] == [] and _netlist(sheet, tmp_path)["R2"] == []
    result = _set(tools, sheet, [{"reference": "R1", "in_bom": False}, {"reference": "R2", "dnp": True, "in_bom": False}])
    assert result["ok"] is True and result["written"] is True and result["count"] == 2, result
    assert result["updated"][0]["flags"] == {"in_bom": {"previous": True, "value": False, "action": "changed"}}
    assert result["updated"][1]["flags"]["dnp"] == {"previous": False, "value": True, "action": "changed"}
    assert _flags(sheet, "R1")[0] == {"in_bom": "(in_bom no)", "dnp": "(dnp no)", "on_board": "(on_board yes)"}
    assert _flags(sheet, "R2")[0] == {"in_bom": "(in_bom no)", "dnp": "(dnp yes)", "on_board": "(on_board yes)"}
    assert _flags(sheet, "C1")[0] == {"in_bom": "(in_bom yes)", "dnp": "(dnp no)", "on_board": "(on_board yes)"}
    # kicad-cli: the netlist shows the flags, and nothing else changed
    assert _netlist(sheet, tmp_path) == {"R1": ["exclude_from_bom"], "R2": ["dnp", "exclude_from_bom"], "C1": []}
    assert result["connectivity"]["changed"] is False and _nets(sheet) == nets and _erc(sheet, tmp_path) == erc
    changed = [(a, b) for a, b in zip(before_lines, _lines(sheet), strict=True) if a != b]
    assert len(changed) == 3 and all("in_bom" in a or "dnp" in a for a, _b in changed), changed  # R1 in_bom, R2 in_bom and dnp


def test_selection_by_uuid_and_a_second_call_reports_the_previous_values(sheet, tools):
    uid = sheet_editing._uuid(_symbol(sheet, "R1"))
    assert _set(tools, sheet, [{"uuid": uid, "dnp": True}])["ok"] is True
    again = _set(tools, sheet, [{"uuid": uid, "dnp": False, "in_bom": False}])
    assert again["updated"][0]["flags"] == {"dnp": {"previous": True, "value": False, "action": "changed"},
                                            "in_bom": {"previous": True, "value": False, "action": "changed"}}


def test_dry_run_writes_nothing_and_says_what_would_happen(sheet, tools):
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"reference": "R1", "dnp": True}], dry_run=True)
    assert result["ok"] is True and result["written"] is False and "updated" not in result, result
    assert result["would_update"][0]["flags"]["dnp"]["action"] == "changed"
    assert _bytes(sheet) == before


def test_a_flag_that_already_has_the_asked_value_writes_nothing(sheet, tools):
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"reference": "R1", "in_bom": True, "dnp": False, "on_board": True}])
    assert result["ok"] is True and result["written"] is False and "nothing was written" in result["note"], result
    assert {f["action"] for f in result["updated"][0]["flags"].values()} == {"unchanged"}
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- refusals write nothing


_REFUSED = [
    ([], "invalid_spec", "non-empty list"),
    ("R1", "invalid_spec", "non-empty list"),
    ([{"reference": "R1"}], "invalid_spec", "at least one of"),
    ([{"reference": "R1", "in_bom": "no"}], "invalid_spec", "true or false"),
    ([{"reference": "R1", "dnp": 1}], "invalid_spec", "true or false"),
    ([{"reference": "R1", "uuid": "x", "dnp": True}], "invalid_spec", "exactly one"),
    ([{"dnp": True}], "invalid_spec", "exactly one"),
    ([{"reference": "R1", "exclude_from_sim": True}], "invalid_spec", "exclude_from_sim"),
    ([{"reference": "R1", "dnp": True, "colour": "red"}], "invalid_spec", "keys from"),
    ([{"reference": "R1", "dnp": True}, {"reference": "R1", "in_bom": False}], "invalid_spec", "again"),
    ([{"reference": "R9", "dnp": True}], "not_found", "R9"),
    ([{"reference": "R1\n", "dnp": True}], "not_found", "R1"),
    ([{"reference": " R1", "dnp": True}], "not_found", "R1"),
    ([{"reference": "R1 ", "dnp": True}], "not_found", "R1"),
    ([{"uuid": "00000000-0000-0000-0000-000000000000", "dnp": True}], "not_found", "uuid"),
]


def test_a_refusal_has_its_code_and_writes_nothing(sheet, tools):
    """One project for the whole table: no case writes anything (issue 618)."""
    with RefusalTable(sheet.parent) as table:
        for items, code, needle in _REFUSED:
            with table.case(items):
                result = _set(tools, sheet, items)
                assert result["ok"] is False and result["code"] == code and needle in result["reason"], (items, result)


def test_a_refusal_in_a_later_item_leaves_the_earlier_ones_unwritten(sheet, tools):
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"reference": "R1", "dnp": True}, {"reference": "NOPE", "dnp": True}])
    assert result["ok"] is False and result["code"] == "not_found"
    assert _bytes(sheet) == before


def test_standalone_must_be_a_boolean(sheet, tools):
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"reference": "R1", "dnp": True}], standalone="yes")
    assert result["ok"] is False and result["code"] == "invalid_spec"
    assert _bytes(sheet) == before


def test_a_power_symbol_is_refused_because_the_netlist_cannot_show_its_flags(sheet, tools):
    assert tools["add_symbols"](str(sheet), [{"lib_id": "power:GND", "x": 50.8, "y": 120.0, "ref": "#PWR01"}])["status"] == "ok"
    power = next(n for n in _root(sheet).children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n).startswith("#"))
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"uuid": sheet_editing._uuid(power), "in_bom": True, "dnp": True}])
    assert result["ok"] is False and result["code"] == "power_symbol_flags", result
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- on_board changes the nets


def _add_label(tools, sheet, kind: str) -> None:
    spec = {"kind": kind, "x": 63.5, "y": 40.64, "text": "NETA", "snap": False}
    if kind != "label":
        spec["shape"] = "input"
    assert tools["add_labels"](str(sheet), [spec])["status"] == "ok"


def test_a_symbol_whose_instance_path_matches_no_sheet_use_is_never_ok_without_a_read_back(sheet, tools):
    root = _root(sheet)
    node = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == "R1")
    path = node.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
    write_layer.set_string(path, 0, "/deadbeef-0000-0000-0000-000000000000")
    write_layer.save(root, sheet)
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"reference": "R1", "dnp": True}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "netlist_follows_flags", result
    assert "instance" in result["reason"] and "not proven" in result["reason"]
    assert _bytes(sheet) == before


def test_a_symbol_with_a_valid_instance_path_and_an_unproven_extra_one_is_refused_and_writes_nothing(sheet, tools):
    from kicad_tools.sexp import SExp

    root = _root(sheet)
    node = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == "R1")
    project = node.find_children("instances")[0].find_children("project")[0]
    project.children.append(SExp.list("path", write_layer.string("/zz"), SExp.list("reference", write_layer.string("R1")),
                                      SExp.list("unit", write_layer.number(1))))
    write_layer.save(root, sheet)
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"reference": "R1", "dnp": True}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "netlist_follows_flags", result
    assert "not proven" in result["reason"]
    assert _bytes(sheet) == before


def test_the_netlist_check_refuses_a_symbol_with_no_instance_record_at_all():
    check = sheet_flags._netlist_follows([{"uuid": "u1", "asked": {"dnp"}, "in_bom": True, "dnp": True, "on_board": True}], {})
    with pytest.raises(SheetAuthoringError) as caught:
        check([{"ref": "R1", "value": "", "fields": {}, "properties": ["dnp"]}])
    assert caught.value.code == "write_not_verified" and "no instance" in str(caught.value)


@pytest.mark.parametrize("kind", ["label", "global", "hier"])
def test_on_board_false_drops_the_pins_from_the_nets_so_it_needs_the_opt_in(sheet, tools, tmp_path, kind):
    """Label scope (checklist 9) and net members (8): the netlist before and after decides, as the netlist of the pipeline sees it."""
    if kind != "label":
        _add_label(tools, sheet, kind)
    before = _bytes(sheet)
    refused = _set(tools, sheet, [{"reference": "R1", "on_board": False}])
    assert refused["ok"] is False and refused["code"] == "connectivity_changed", refused
    assert _bytes(sheet) == before
    done = _set(tools, sheet, [{"reference": "R1", "on_board": False}], allow_connectivity_change=True)
    assert done["ok"] is True and done["written"] is True and done["connectivity"]["changed"] is True, done
    assert _flags(sheet, "R1")[0]["on_board"] == "(on_board no)"
    assert "R1" not in _netlist(sheet, tmp_path) and "R2" in _netlist(sheet, tmp_path)
    back = _set(tools, sheet, [{"reference": "R1", "on_board": True}], allow_connectivity_change=True)
    assert back["ok"] is True and back["updated"][0]["flags"]["on_board"]["previous"] is False
    assert "R1" in _netlist(sheet, tmp_path)


def test_in_bom_and_dnp_of_a_symbol_that_ends_off_board_cannot_be_read_back_and_are_refused(sheet, tools):
    before = _bytes(sheet)
    together = _set(tools, sheet, [{"reference": "R1", "on_board": False, "dnp": True}], allow_connectivity_change=True)
    assert together["ok"] is False and together["code"] == "flag_not_verifiable" and "dnp" in together["reason"], together
    assert _bytes(sheet) == before
    assert _set(tools, sheet, [{"reference": "R1", "on_board": False}], allow_connectivity_change=True)["ok"] is True
    after = _bytes(sheet)
    refused = _set(tools, sheet, [{"reference": "R1", "in_bom": False}])
    assert refused["ok"] is False and refused["code"] == "flag_not_verifiable", refused
    assert _bytes(sheet) == after
    # a flag that does not change is no change to show
    same = _set(tools, sheet, [{"reference": "R1", "in_bom": True}])
    assert same["ok"] is True and same["written"] is False


# --------------------------------------------------------------------------- multi-unit parts (checklist 1)


def test_flags_of_a_multi_unit_part_are_set_on_every_unit_by_reference_and_by_each_uuid(two_units, tools, tmp_path):
    result = _set(tools, two_units, [{"reference": "U1", "dnp": True}])
    assert result["ok"] is True and result["count"] == 2 and [r["unit"] for r in result["updated"]] == [1, 2], result
    assert [f["dnp"] for f in _flags(two_units, "U1")] == ["(dnp yes)", "(dnp yes)"]
    assert "dnp" in _netlist(two_units, tmp_path)["U1"]
    for node in _units(two_units, "U1"):  # each unit's own uuid reaches both units
        uid = sheet_editing._uuid(node)
        assert _set(tools, two_units, [{"uuid": uid, "dnp": False}])["count"] == 2
        assert [f["dnp"] for f in _flags(two_units, "U1")] == ["(dnp no)", "(dnp no)"]
        assert "dnp" not in _netlist(two_units, tmp_path)["U1"]
        assert _set(tools, two_units, [{"uuid": uid, "dnp": True}])["ok"] is True


def test_units_whose_flags_differ_are_listed_with_their_own_previous_values_and_brought_together(two_units, tools):
    second = _units(two_units, "U1")[1]
    root = _root(two_units)
    node = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._uuid(n) == sheet_editing._uuid(second))
    write_layer.set_symbol(node.find_children("in_bom")[0], 0, "no")
    write_layer.save(root, two_units)
    result = _set(tools, two_units, [{"reference": "U1", "in_bom": True}])
    assert [r["flags"]["in_bom"]["previous"] for r in result["updated"]] == [True, False], result
    assert [f["in_bom"] for f in _flags(two_units, "U1")] == ["(in_bom yes)", "(in_bom yes)"]


def test_a_reference_shared_by_two_separate_symbols_is_ambiguous(two_units, tools):
    root = _root(two_units)
    original = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == "R1")
    twin = next(n for n in _root(two_units).children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == "R1")
    twin.find_children("uuid")[0].children[0] = write_layer.string("11111111-1111-1111-1111-111111111111")
    twin.find_children("at")[0].children[0] = write_layer.number(130.0)
    root.children.insert(root.children.index(original) + 1, twin)
    write_layer.save(root, two_units)
    before = _bytes(two_units)
    result = _set(tools, two_units, [{"reference": "R1", "dnp": True}])
    assert result["ok"] is False and result["code"] == "ambiguous_reference", result
    assert _bytes(two_units) == before


# --------------------------------------------------------------------------- the tree (checklist 2, 13)


def test_a_part_with_units_on_two_sheets_is_refused_from_either_side(tmp_path, tools):
    root, child = _split_part(tmp_path, tools)
    for target, kw in ((child, {"root_sch": str(root)}), (root, {}), (child, {})):
        before = _all_bytes(root.parent)
        result = _set(tools, target, [{"reference": "U1", "dnp": True}], **kw)
        assert result["ok"] is False and result["code"] == "part_spans_sheets", (target.name, result)
        assert _all_bytes(root.parent) == before


def test_a_sheet_used_twice_cannot_hide_the_other_unit_of_its_second_use(tmp_path, tools):
    root, child = _reused_sheet(tmp_path, tools)
    before = _all_bytes(root.parent)
    result = _set(tools, child, [{"reference": "U1", "dnp": True}], root_sch=str(root))
    assert result["ok"] is False and result["code"] == "part_spans_sheets", result
    assert _all_bytes(root.parent) == before


def test_a_child_in_a_subfolder_finds_its_root_with_and_without_root_sch_and_the_netlist_follows(tmp_path, tools):
    made = project_toolset._project_create(str(tmp_path / "deep"), "deep")
    root = Path(made["schematic_path"])
    (root.parent / "sub").mkdir()
    assert tools["create_sheets"](str(root), [{"file": "sub/child.kicad_sch"}])["status"] == "ok"
    child = root.parent / "sub" / "child.kicad_sch"
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R7", "value": "1k"}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(root), [{"file": "sub/child.kicad_sch", "name": "Child", "x": 152.4, "y": 50.8,
                                                   "pins": [{"name": "A", "direction": "input"}]}])["status"] == "ok"
    for kw in ({}, {"root_sch": str(root)}):
        assert _set(tools, child, [{"reference": "R7", "dnp": True}], **kw)["ok"] is True
        assert _set(tools, child, [{"reference": "R7", "dnp": False}], **kw)["ok"] is True
    assert _set(tools, child, [{"reference": "R7", "dnp": True}], root_sch=str(root))["written"] is True
    # the netlist reference of a child sheet's symbol is the instance reference; it carries the flag
    out = kicad_cli.export_netlist(root, tmp_path / "deep.net")
    comps = {c["ref"]: c["properties"] for c in sheet_editing._components_of(write_layer.load(out))}
    assert comps["R7"] == ["dnp"], comps


def test_a_sheet_no_project_holds_is_refused_unless_standalone(tmp_path, tools):
    lone = tmp_path / "lone" / "x.kicad_sch"
    lone.parent.mkdir()
    made = project_toolset._project_create(str(tmp_path / "p"), "p")
    src = Path(made["schematic_path"])
    assert tools["add_symbols"](str(src), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"}])["status"] == "ok"
    write_layer.save(write_layer.load(src), lone)  # a copy of the sheet in a folder with no project
    before = lone.read_bytes()
    result = _set(tools, lone, [{"reference": "R1", "dnp": True}])
    assert result["ok"] is False and result["code"] == "root_not_found", result
    assert lone.read_bytes() == before
    ok = _set(tools, lone, [{"reference": "R1", "dnp": True}], standalone=True)
    assert ok["ok"] is True and ok["part_checked_standalone"] is True, ok


def test_a_broken_child_sheet_file_refuses_and_never_falls_back_to_one_sheet(tmp_path, tools):
    root, child = _split_part(tmp_path, tools)
    assert tools["add_symbols"](str(root), [{"lib_id": "Device:R", "x": 50.8, "y": 120.0, "ref": "R5", "value": "1k"}])["status"] == "ok"
    faults.rewrite_bytes(child, lambda data: data[:30])
    before = _all_bytes(root.parent)
    result = _set(tools, root, [{"reference": "R5", "dnp": True}])
    assert result["ok"] is False, result
    assert _all_bytes(root.parent) == before


# --------------------------------------------------------------------------- hidden pins, lib_name (checklist 3, 4)


def test_a_symbol_with_a_lib_name_that_has_no_library_symbol_is_not_in_the_netlist_and_is_refused(sheet, tools):
    from kicad_tools.sexp import SExp

    root = _root(sheet)
    node = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == "R2")
    lib = node.find_children("lib_id")[0]
    node.children.insert(node.children.index(lib) + 1, SExp.list("lib_name", write_layer.string("R_variant")))
    write_layer.save(root, sheet)
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"reference": "R2", "dnp": True}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and "R2: 0 components" in result["reason"], result
    assert _bytes(sheet) == before


def test_a_hidden_power_in_pin_symbol_gets_its_flags_like_any_other(tmp_path, tools):
    """A part whose pins are hidden power_in pins (checklist 3): the flags are the symbol's, the netlist shows them."""
    made = project_toolset._project_create(str(tmp_path / "hp"), "hp")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [{"lib_id": "Amplifier_Operational:LM324", "ref": "U1", "value": "LM324", "x": 50.8, "y": 50.8, "unit": 5}])["status"] == "ok"
    result = _set(tools, sch, [{"reference": "U1", "in_bom": False}])
    assert result["ok"] is True and _netlist(sch, tmp_path)["U1"] == ["exclude_from_bom"], result


# --------------------------------------------------------------------------- the file as it is (older formats, odd values)


def _drop_flag_node(sch: Path, ref: str, name: str) -> None:
    root = _root(sch)
    node = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == ref)
    node.children.remove(node.find_children(name)[0])
    write_layer.save(root, sch)


def test_a_missing_flag_node_reads_as_the_default_and_is_never_invented(sheet, tools):
    _drop_flag_node(sheet, "R1", "dnp")
    before = _bytes(sheet)
    same = _set(tools, sheet, [{"reference": "R1", "dnp": False}])
    assert same["ok"] is True and same["written"] is False and same["updated"][0]["flags"]["dnp"]["action"] == "unchanged", same
    refused = _set(tools, sheet, [{"reference": "R1", "dnp": True}])
    assert refused["ok"] is False and refused["code"] == "flag_node_missing", refused
    assert _bytes(sheet) == before


@pytest.mark.parametrize("make", ["maybe", "twice"])
def test_a_flag_node_that_is_not_yes_or_no_or_is_duplicated_is_refused(sheet, tools, make):
    root = _root(sheet)
    node = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == "R1")
    if make == "maybe":
        write_layer.set_symbol(node.find_children("dnp")[0], 0, "maybe")
    else:
        from kicad_tools.sexp import SExp

        node.children.insert(node.children.index(node.find_children("dnp")[0]), SExp.list("dnp", write_layer.symbol("no")))
    # in memory: the write layer refuses to save such a file (kicad-cli does not load it), so the reader is pinned directly
    with pytest.raises(SheetAuthoringError) as caught:
        sheet_flags.read_flag(node, "dnp")
    assert caught.value.code == "flag_unreadable"


# --------------------------------------------------------------------------- the guards and the self-check: each goes red when broken


def test_set_symbol_flags_corrupted_write_is_refused(sheet, monkeypatch):
    real = write_layer.load
    before = _bytes(sheet)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = _tools()["set_symbol_flags"](str(sheet), [{"reference": "C1", "dnp": True}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert _bytes(sheet) == before


def test_the_staged_check_fires_when_a_flag_edit_touches_an_unselected_symbol(sheet, monkeypatch):
    real_run = sheet_editing.run

    def run(path, root_sch, mutate, **kw):
        def wrapped(sh, new):
            out = mutate(sh, new)
            c1 = next(s for s in sh.symbols if sheet_editing._ref(s) == "C1")
            write_layer.set_symbol(c1.find_children("dnp")[0], 0, "yes")
            return out

        return real_run(path, root_sch, wrapped, **kw)

    monkeypatch.setattr(sheet_editing, "run", run)
    before = _bytes(sheet)
    result = _tools()["set_symbol_flags"](str(sheet), [{"reference": "R1", "in_bom": False}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and "not selected" in result["reason"], result
    assert _bytes(sheet) == before


def test_the_netlist_comparison_fires_when_a_flag_edit_changes_connectivity(sheet, monkeypatch):
    real_run = sheet_editing.run

    def run(path, root_sch, mutate, **kw):
        def wrapped(sh, new):
            out = mutate(sh, new)
            r1 = next(s for s in sh.symbols if sheet_editing._ref(s) == "R1")
            sheet_editing._set_at(r1, 90.0, 90.0)
            return out

        return real_run(path, root_sch, wrapped, **kw)

    monkeypatch.setattr(sheet_editing, "run", run)
    result = _tools()["set_symbol_flags"](str(sheet), [{"reference": "R1", "dnp": True}])
    assert result["ok"] is False and result["code"] == "connectivity_changed", result


def _patch_netlist(monkeypatch, change):
    real = sheet_editing._components_of
    monkeypatch.setattr(sheet_editing, "_components_of", lambda parsed: change(real(parsed)))


def _refused_by_the_netlist(result, *needles):
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "netlist_follows_flags", result
    for needle in needles:
        assert needle in result["reason"], (needle, result["reason"])


def test_the_netlist_check_fires_when_in_bom_is_not_followed(sheet, monkeypatch):
    _patch_netlist(monkeypatch, lambda comps: [{**c, "properties": [p for p in c["properties"] if p != "exclude_from_bom"]} for c in comps])
    before = _bytes(sheet)
    _refused_by_the_netlist(_tools()["set_symbol_flags"](str(sheet), [{"reference": "R1", "in_bom": False}]), "R1", "in_bom no", "lacks exclude_from_bom")
    assert _bytes(sheet) == before


def test_the_netlist_check_fires_when_in_bom_true_is_not_followed(sheet, tools, monkeypatch):
    assert _set(tools, sheet, [{"reference": "R1", "in_bom": False}])["ok"] is True
    _patch_netlist(monkeypatch, lambda comps: [{**c, "properties": ["exclude_from_bom"]} for c in comps])
    before = _bytes(sheet)
    _refused_by_the_netlist(_tools()["set_symbol_flags"](str(sheet), [{"reference": "R1", "in_bom": True}]), "R1", "in_bom yes", "has exclude_from_bom")
    assert _bytes(sheet) == before


def test_the_netlist_check_fires_when_dnp_is_not_followed(sheet, tools, monkeypatch):
    _patch_netlist(monkeypatch, lambda comps: [{**c, "properties": [p for p in c["properties"] if p != "dnp"]} for c in comps])
    before = _bytes(sheet)
    _refused_by_the_netlist(_set(tools, sheet, [{"reference": "R1", "dnp": True}]), "R1", "dnp yes", "lacks dnp")
    assert _bytes(sheet) == before


def test_the_netlist_check_fires_when_dnp_false_is_not_followed(sheet, tools, monkeypatch):
    assert _set(tools, sheet, [{"reference": "R1", "dnp": True}])["ok"] is True
    _patch_netlist(monkeypatch, lambda comps: [{**c, "properties": ["dnp"]} for c in comps])
    before = _bytes(sheet)
    _refused_by_the_netlist(_set(tools, sheet, [{"reference": "R1", "dnp": False}]), "R1", "dnp no", "has dnp")
    assert _bytes(sheet) == before


def test_the_netlist_check_fires_when_an_off_board_symbol_is_still_in_the_netlist(sheet, tools, monkeypatch):
    real = sheet_editing.read_nets

    def nets(tree, sheet_path, replacement, capture=None):
        out = real(tree, sheet_path, replacement, capture)
        if capture is not None and replacement is not None:
            capture["components"] = capture["components"] + [{"ref": "R1", "value": "10k", "fields": {}, "properties": []}]
        return out

    monkeypatch.setattr(sheet_editing, "read_nets", nets)
    before = _bytes(sheet)
    _refused_by_the_netlist(_set(tools, sheet, [{"reference": "R1", "on_board": False}], allow_connectivity_change=True), "R1", "still has the component")
    assert _bytes(sheet) == before


@pytest.mark.parametrize("extra,count", [(1, 2), (-1, 0)])
def test_the_netlist_check_fires_when_the_reference_is_not_exactly_one_component(sheet, monkeypatch, extra, count):
    def change(comps):
        if extra > 0:
            return comps + [c for c in comps if c["ref"] == "R1"]
        return [c for c in comps if c["ref"] != "R1"]

    _patch_netlist(monkeypatch, change)
    before = _bytes(sheet)
    _refused_by_the_netlist(_tools()["set_symbol_flags"](str(sheet), [{"reference": "R1", "dnp": True}]), f"R1: {count} components")
    assert _bytes(sheet) == before


def test_only_the_asked_flags_are_compared_with_the_netlist(sheet, tools, monkeypatch):
    """An unasked flag the netlist disagrees with (a symbol with exclude_from_bom already) does not fail a call about dnp."""
    _patch_netlist(monkeypatch, lambda comps: [{**c, "properties": c["properties"] + ["exclude_from_bom"]} for c in comps])
    assert _set(tools, sheet, [{"reference": "R1", "dnp": True}])["ok"] is True


def test_the_drift_guard_refuses_while_kicad_holds_the_lock_file(sheet, tools):
    lock = kicad_lock.lock_file_for(sheet)
    lock.write_text(json.dumps({"hostname": "other-host", "username": "other-user"}), encoding="utf-8")
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"reference": "R1", "dnp": True}])
    assert result["ok"] is False and result["code"] == "file_open_in_kicad", result
    assert _bytes(sheet) == before
    lock.unlink()
    assert _set(tools, sheet, [{"reference": "R1", "dnp": True}])["written"] is True


def test_a_custom_field_named_like_a_flag_is_no_flag_to_the_netlist_check(sheet, tools, tmp_path):
    """Measured: kicad-cli lists a custom field dnp (or exclude_from_bom) as a (property (name ..) (value ..)) too; the real flag has no value."""
    assert tools["set_properties"](str(sheet), [{"reference": "R1", "set": {"dnp": "yes", "exclude_from_bom": "x"}}])["ok"] is True
    assert _netlist(sheet, tmp_path)["R1"] == []  # the lookalike fields are not flags
    result = _set(tools, sheet, [{"reference": "R1", "dnp": True, "in_bom": False}])
    assert result["ok"] is True and _netlist(sheet, tmp_path)["R1"] == ["dnp", "exclude_from_bom"], result
    off = _set(tools, sheet, [{"reference": "R1", "dnp": False, "in_bom": True}])
    assert off["ok"] is True and _netlist(sheet, tmp_path)["R1"] == [], off  # the custom fields stay and do not hide the cleared flags


def test_a_dry_run_does_not_need_the_file_to_be_unlocked_and_still_checks_the_netlist(sheet, tools, monkeypatch):
    _patch_netlist(monkeypatch, lambda comps: [{**c, "properties": []} for c in comps])
    result = _set(tools, sheet, [{"reference": "R1", "dnp": True}], dry_run=True)
    _refused_by_the_netlist(result, "R1")
