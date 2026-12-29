"""Schematic edit tools and net classes (GitHub issue 777): a tool that joins, splits or renames a net names every
net that leaves or enters a class, or refuses where nobody asked for a change of nets.

The project is that of tests/rename_fixture.py. ``/SDA`` holds R1.2 and R10.1; ``GL`` holds R2.1 and R3.1; R2.2 is
unconnected. Each case was measured with kicad-cli 10.0.9 as an answer ``ok`` without a word before the fix.
"""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import board_rules, kicad_cli, sheet_editing, sheet_rename, sheet_tree, write_layer
from boardproof.sheet_authoring import SheetAuthoringError
from boardproof.toolsets import schematic as schematic_toolset
from tests import rename_fixture as F


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except kicad_cli.KicadCliNotFoundError:
        pytest.skip("kicad-cli not found")


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    return F.build(tmp_path_factory.mktemp("classes"))


@pytest.fixture
def root(template, tmp_path) -> Path:
    return F.copy_of(template, tmp_path / "p")


@pytest.fixture
def tools() -> dict:
    return F.tools()


def _rules(root: Path, *patterns: str, assignments: dict | None = None) -> None:
    pro = root.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    settings = data.setdefault("net_settings", {})
    settings["netclass_patterns"] = [{"netclass": "Fast", "pattern": p} for p in patterns]
    if assignments:
        settings["netclass_assignments"] = assignments
    write_layer.save_project(data, pro)


def _sub(root: Path) -> Path:
    return root.parent / "sub.kicad_sch"


def _uuids(path: Path, tag: str, text: str) -> list[str]:
    return [c.find_children("uuid")[0].get_string(0) for c in F.children(path, tag) if c.get_string(0) == text]


def _changes(result: dict) -> set[tuple]:
    return {(c["net"], c["new_name"], c["old_class"], c["new_class"]) for c in result.get("net_class_changes", [])}


FAST = "Fast,Default"
RULES = "(version 1) (rule x (condition \"A.NetName == '/SDA'\") (constraint clearance (min 0.3mm)))"
SDA_TO_GL = {("/SDA", "GL", FAST, "Default")}
OPEN = "unconnected-(R2-Pad2)"


def _wire_sda_to_gl(root, tools, **kw):
    return tools["add_wires"](str(root), [{"p1": [63.5, 64.77], "p2": [63.5, 97.79], "route": "direct"}], **kw)


@pytest.mark.parametrize("dry_run", [False, True])
def test_add_wires_names_the_class_a_joined_net_loses(root, tools, dry_run):
    _rules(root, "/SDA")
    result = _wire_sda_to_gl(root, tools, dry_run=dry_run)
    assert result["status"] == "ok" and _changes(result) == SDA_TO_GL, result
    assert result["net_class_change_count"] == 1


def test_add_junctions_names_the_class_a_joined_net_loses(root, tools):
    for p1, p2 in (([63.5, 64.77], [63.5, 71.12]), ([63.5, 71.12], [76.2, 71.12]),
                   ([63.5, 97.79], [71.12, 97.79]), ([71.12, 97.79], [71.12, 60.96])):
        assert tools["add_wires"](str(root), [{"p1": p1, "p2": p2, "route": "direct"}])["status"] == "ok"
    _rules(root, "/SDA")
    result = tools["add_junctions"](str(root), [[71.12, 71.12]])
    assert result["status"] == "ok" and _changes(result) == SDA_TO_GL, result


def test_add_labels_names_the_class_a_newly_named_net_loses(root, tools):
    _rules(root, "unconnected-(R2-*")
    result = tools["add_labels"](str(root), [{"kind": "label", "x": 63.5, "y": 105.41, "text": "NAMED", "snap": False, "stub": False}])
    assert _changes(result) == {(OPEN, "/NAMED", FAST, "Default")}, result


def test_add_symbols_names_the_class_a_renamed_automatic_net_loses(root, tools):
    _rules(root, "unconnected-(R2-*")
    result = tools["add_symbols"](str(root), [{"lib_id": "Device:R", "x": 63.5, "y": 109.22, "ref": "A1"}])
    assert _changes(result) == {(OPEN, "Net-(A1-Pad1)", FAST, "Default")}, result


def test_add_sheet_symbols_names_the_join_the_child_sheet_makes(root, tools):
    child = root.parent / "join.kicad_sch"
    assert tools["create_sheets"](str(root), [{"file": child.name}])["status"] == "ok"
    assert tools["add_labels"](str(child), [{"kind": "global", "x": x, "y": 50.8, "text": t, "stub": False}
                                            for x, t in ((50.8, "GL"), (63.5, "VCC"))])["status"] == "ok"
    assert tools["add_wires"](str(child), [{"p1": [50.8, 50.8], "p2": [63.5, 50.8]}])["status"] == "ok"
    _rules(root, "VCC")
    result = tools["add_sheet_symbols"](str(root), [{"file": child.name, "name": "J", "x": 152.4, "y": 101.6,
                                                     "pins": [{"name": "P", "direction": "passive"}]}])
    assert result["status"] == "ok" and _changes(result) == {("VCC", "GL", FAST, "Default")}, result


def test_delete_labels_with_the_flag_names_every_part_of_a_split_net(root, tools):
    _rules(root, "/SDA")
    result = tools["delete_labels"](str(root), [{"uuids": _uuids(root, "label", "SDA")}], allow_connectivity_change=True)
    assert result["status"] == "ok", result
    assert _changes(result) == {("/SDA", "/Sub/SDA", FAST, "Default"), ("/SDA", "unconnected-(R1-Pad2)", FAST, "Default")}, result


def test_set_text_with_the_flag_names_the_lost_class(root, tools):
    _rules(root, "/SDA")
    result = tools["set_text"](str(root), [{"uuid": u, "text": "DAT"} for u in _uuids(root, "label", "SDA")],
                               allow_connectivity_change=True)
    assert result["status"] == "ok" and _changes(result) == {("/SDA", "/DAT", FAST, "Default")}, result


def test_a_change_that_keeps_every_class_reports_nothing(root, tools):
    _rules(root, "/SDA", "/DAT")
    result = tools["set_text"](str(root), [{"uuid": u, "text": "DAT"} for u in _uuids(root, "label", "SDA")],
                               allow_connectivity_change=True)
    assert result["status"] == "ok" and "net_class_changes" not in result, result


def test_deleting_a_part_is_no_class_change(root, tools):
    _rules(root, "GL", "unconnected-(R2-*")
    result = tools["delete_symbols"](str(root), [{"references": ["R2"]}], allow_connectivity_change=True)
    assert result["status"] == "ok" and "net_class_changes" not in result, result


@pytest.mark.parametrize("allow", [False, True])
def test_replace_symbols_names_the_class_of_a_renamed_pin_net(root, tools, allow):
    _rules(root, OPEN)
    before = F.snapshot(root)
    result = tools["replace_symbols"](str(root), [{"reference": "R2", "lib_id": "Connector_Generic:Conn_01x02"}],
                                      allow_connectivity_change=allow)
    assert _changes(result) == {(OPEN, "unconnected-(R2-Pin_2-Pad2)", FAST, "Default")}, result
    assert result["ok"] is allow and (allow or F.snapshot(root) == before)


def test_a_class_change_without_a_connectivity_change_is_refused(root, tools, monkeypatch):
    """Nobody asked for a change of nets: the pipeline refuses what the judgement finds (here a stand-in finding)."""
    lost = [{"net": "GL", "new_name": "X", "old_class": FAST, "new_class": "Default"}]
    monkeypatch.setattr(sheet_rename, "follow_classes", lambda *a, **kw: (lost, None))
    before = F.snapshot(root)
    _rules(root, "GL")
    result = tools["add_text"](str(root), [{"text": "note", "x": 25.4, "y": 25.4}])
    assert result["ok"] is False and result["code"] == "net_rule_orphaned", result
    assert result["net_class_changes"] == lost and not result.get("written")
    assert F.snapshot(root)["demo.kicad_sch"] == before["demo.kicad_sch"]


def test_remove_sheet_pins_with_the_flag_names_the_lost_class(root, tools):
    _rules(root, "/SDA")
    result = tools["remove_sheet_pins"](str(root), [{"sheet": "Sub", "pins": ["SDA"]}], allow_connectivity_change=True)
    assert result["status"] == "ok" and ("/SDA", "/Sub/SDA", FAST, "Default") in _changes(result), result


def _variable_label(root, tools, text: str) -> None:
    sub = str(_sub(root))
    assert tools["set_properties"](sub, [{"reference": "R10", "set": {"Code": "AAA"}}])["status"] == "ok"
    done = tools["set_text"](sub, [{"uuid": _uuids(_sub(root), "label", "LOC")[0], "text": text}], allow_connectivity_change=True)
    assert done["status"] == "ok", done


def test_assign_footprints_refuses_a_class_change_through_a_variable(root, tools):
    _variable_label(root, tools, "X${R10:FOOTPRINT}")
    _rules(root, "/Sub/XDevice*")
    before = F.snapshot(root)
    result = tools["assign_footprints"](str(root), {"R10": "Device:Nothing"})
    assert result["code"] == "net_rule_orphaned" and result["net_class_change_count"] == 1, result
    assert F.snapshot(root) == before


def test_rename_property_refuses_a_class_change_through_a_variable(root, tools):
    _variable_label(root, tools, "X${R10:Code}")
    _rules(root, "/Sub/XAAA")
    before = F.snapshot(root)
    proposal = tools["propose_rename_property"](str(root), "Code", "Kode")
    result = tools["confirm_rename_property"](str(root), proposal["revision_token"])
    assert result["code"] == "net_rule_orphaned" and result["written"] is False, result
    assert F.snapshot(root) == before


def test_fix_annotation_repairing_power_references_renames_no_net(root, tools):
    """Why fix_annotation's library step needs no judgement: it renumbers power symbols, which name no net."""
    assert tools["add_symbols"](str(root), [{"lib_id": "power:VCC", "x": 127.0, "y": 127.0, "ref": "#VCC"}])["status"] == "ok"
    before = F.nets(root)
    result = tools["fix_annotation"](str(root))
    assert result["changed"] is True, result
    assert F.nets(root) == before


def test_a_project_without_classes_exports_no_netlist_for_them(root, tools, monkeypatch):
    monkeypatch.setattr(sheet_rename, "_nets_and_components", lambda *a: pytest.fail("a netlist was exported for the net classes"))
    result = _wire_sda_to_gl(root, tools)
    assert result["status"] == "ok" and not [k for k in result if k.startswith("net_c") or k.startswith("net_r")], result


def test_a_custom_rule_condition_is_named_when_a_net_is_renamed(root, tools, monkeypatch):
    """The text of the rules file is handed in by a patched reader: a test may not write a .kicad_dru by hand."""
    monkeypatch.setattr(sheet_rename, "_rules_text", lambda tree: RULES)
    result = _wire_sda_to_gl(root, tools)
    assert result["net_rules_not_checked"]["code"] == "rules_file_not_checked", result


def _unverifiable(*_a, **_kw):
    raise sheet_editing.Unverifiable("stand-in")


def test_the_pipeline_says_when_classes_cannot_be_compared(root, tools, monkeypatch):
    _rules(root, "/SDA")
    monkeypatch.setattr(sheet_editing, "tell_apart", _unverifiable)
    result = tools["set_text"](str(root), [{"uuid": u, "text": "DAT"} for u in _uuids(root, "label", "SDA")],
                               allow_connectivity_change=True)
    assert result["status"] == "ok" and result["net_classes_checked"] is False, result


def test_the_sheet_pin_tools_say_when_classes_cannot_be_compared(root, tools, monkeypatch):
    _rules(root, "/SDA")
    monkeypatch.setattr(sheet_editing, "tell_apart", _unverifiable)
    result = tools["remove_sheet_pins"](str(root), [{"sheet": "Sub", "pins": ["SDA"]}], allow_connectivity_change=True)
    assert result["status"] == "ok" and result["net_classes_checked"] is False, result


def test_the_add_tools_say_when_classes_cannot_be_compared(root, tools, monkeypatch):
    _rules(root, "/SDA")
    monkeypatch.setattr(sheet_editing, "tell_apart", _unverifiable)
    result = tools["add_junctions"](str(root), [[25.4, 25.4]])
    assert result["net_classes_checked"] is False, result


def _boom(*_a, **_kw):
    raise ValueError("not json")


def test_the_add_tools_refuse_an_unreadable_project_file(root, tools, monkeypatch):
    _rules(root, "/SDA")
    monkeypatch.setattr(board_rules, "_read_project", _boom)
    before = F.snapshot(root)
    result = _wire_sda_to_gl(root, tools)
    assert result["status"] != "ok" and F.snapshot(root) == before, result


# --------------------------------------------------------------------------- the judgement itself


def _nets(classes: dict[str, str], pins: dict[str, set]) -> sheet_rename._Nets:
    out = sheet_rename._Nets({name: frozenset(pins.get(name, ())) for name in classes})
    out.classes = classes
    return out


def test_a_net_that_cannot_be_followed_is_listed_when_it_had_a_class(root):
    tree = sheet_tree.walk(root)
    before = _nets({"A": FAST, "B": "Default"}, {})
    lost, _ = sheet_rename.follow_classes(tree, before, _nets({}, {}))
    assert [(c["net"], c["new_name"]) for c in lost] == [("A", None)]


def test_two_nets_split_into_one_name_are_both_listed(root):
    tree = sheet_tree.walk(root)
    before = _nets({"A": FAST, "B": FAST}, {"A": {("R1", "1"), ("R2", "1")}, "B": {("R3", "1"), ("R4", "1")}})
    after = _nets({"A": FAST, "B": FAST, "C": "Default"},
                  {"A": {("R1", "1")}, "B": {("R3", "1")}, "C": {("R2", "1"), ("R4", "1")}})
    lost, _ = sheet_rename.follow_classes(tree, before, after)
    assert sorted((c["net"], c["new_name"]) for c in lost) == [("A", "C"), ("B", "C")]


def test_two_told_apart_nets_with_one_name_are_not_proven():
    told = sheet_editing.Told([])
    told.show = lambda value: "N"  # type: ignore[method-assign]
    with pytest.raises(SheetAuthoringError) as refused:
        sheet_rename.told_pins(told, {"a": frozenset(), "b": frozenset()}, {})
    assert refused.value.code == "net_rules_unproven"


@pytest.mark.parametrize("settings", [
    {"netclass_patterns": [{"netclass": "Fast", "pattern": "x"}]},
    {"netclass_assignments": {"x": "Fast"}},
    {"classes": [{"name": "Fast", "nets": ["x"]}]},
    {"classes": "?"},
    "?",
])
def test_a_project_that_may_give_a_class_is_looked_at(root, settings):
    write_layer.save_project({"net_settings": settings}, root.with_suffix(".kicad_pro"))
    assert sheet_rename.may_have_classes(sheet_tree.walk(root))


def test_an_unreadable_project_file_may_give_a_class(root, monkeypatch):
    tree = sheet_tree.walk(root)
    assert not sheet_rename.may_have_classes(tree)
    monkeypatch.setattr(sheet_rename, "json", types.SimpleNamespace(loads=_boom))
    assert sheet_rename.may_have_classes(tree)


def test_a_custom_rule_condition_may_judge_a_class(root, monkeypatch):
    monkeypatch.setattr(sheet_rename, "_rules_text", lambda tree: RULES)
    assert sheet_rename.may_have_classes(sheet_tree.walk(root))


@pytest.mark.parametrize("marker", ["netclass_flag", '"Netclass"'])
def test_a_directive_on_a_sheet_may_give_a_class(root, marker):
    """Only the text of the sheets is searched, so a stand-in file serves."""
    sheet = types.SimpleNamespace(is_file=lambda: True, read_text=lambda **_kw: marker)
    assert sheet_rename.may_have_classes(types.SimpleNamespace(root=root.parent / "none.kicad_sch", files=[sheet]))


# --------------------------------------------------------------------------- every writing tool

PIPELINE = "sheet_editing._run judges"
CANNOT = "cannot change a net name: "
WRITING_TOOLS = {
    **dict.fromkeys((
        "delete_symbols", "delete_wires", "delete_labels", "delete_junctions", "delete_no_connects", "add_no_connects",
        "move_symbols", "move_labels", "move_nets_to_pins", "set_text", "add_text", "move_text", "delete_text",
        "replicate_group", "confirm_move_region", "set_property_positions", "align_items", "snap_to_grid",
        "distribute_items", "rotate_items", "mirror_items", "replace_symbols", "refresh_lib_symbols", "set_properties",
        "set_symbol_flags", "connect_pins", "confirm_label_stubs", "move_sheet_symbols"), PIPELINE),
    **dict.fromkeys(("add_sheet_pins", "remove_sheet_pins", "move_sheet_pins", "sync_sheet_pins"), "sheet_pins._run judges"),
    **dict.fromkeys(("add_symbols", "add_wires", "add_junctions", "add_labels"), "_write_schematic_utf8 judges"),
    "add_sheet_symbols": "sheet_authoring._attach_class_changes judges",
    "assign_footprints": "_field_class_changes judges",
    "confirm_rename_property": "property_rename._class_changes judges",
    **dict.fromkeys(("rename_net", "rename_ref", "rename_sheet"), "judges itself (issues 764, 770)"),
    "fix_annotation": "per-use step judges (issue 770); " + CANNOT + "the library step renumbers power symbols only",
    "create_sheets": CANNOT + "the new sheet is empty and no sheet symbol points at it",
    "set_title_block": CANNOT + "refuses any netlist with other net names",
    "set_paper": CANNOT + "refuses any netlist with other net names",
    "confirm_rename_project": CANNOT + "refuses a netlist whose net names are not equal",
    "confirm_assembly_variants": CANNOT + "writes variant blocks only, and the netlist is that of the default",
}


def test_every_writing_schematic_tool_is_judged_or_listed_with_the_reason():
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    writing = {t.name for t in mcp._tool_manager.list_tools() if not (t.annotations and t.annotations.read_only_hint)}
    assert writing == set(WRITING_TOOLS)
