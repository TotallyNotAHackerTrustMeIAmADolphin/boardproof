"""Schematic edit tools and net classes (GitHub issue 777): a tool that joins, splits or renames a net names every
net that leaves or enters a class, or refuses where nobody asked for a change of nets.

The project is that of tests/rename_fixture.py. ``/SDA`` holds R1.2 and R10.1; ``GL`` holds R2.1 and R3.1; R2.2 is
unconnected. Each case was measured with kicad-cli 10.0.9 as an answer ``ok`` without a word before the fix.
"""

from __future__ import annotations

import json
import types
import uuid
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, sheet_editing, sheet_rename, sheet_tree, write_layer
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


def test_a_project_file_that_cannot_be_read_is_not_provable(root, tools, monkeypatch):
    _rules(root, "/SDA")
    monkeypatch.setattr(sheet_rename, "json", types.SimpleNamespace(loads=_boom))
    result = _wire_sda_to_gl(root, tools, dry_run=True)
    assert result["net_classes_checked"] is False and "cannot be read" in result["net_class_note"], result


# --------------------------------------------------------------------------- a root that is not told (round 1, finding 1)


def _ambiguous(root: Path) -> Path:
    """A second project of the folder uses the sheet too: the root of sub.kicad_sch cannot be told."""
    write_layer.save(write_layer.load(root), root.parent / "other.kicad_sch")
    write_layer.save_project({}, root.parent / "other.kicad_pro")
    return _sub(root)


def _loc_to_gl(sub, tools):
    return tools["add_wires"](str(sub), [{"p1": [50.8, 54.61], "p2": [76.2, 46.99], "route": "direct"}])


def test_an_add_tool_on_a_child_of_an_unknown_root_says_classes_were_not_compared(root, tools):
    _rules(root, "/Sub/LOC")
    result = _loc_to_gl(_ambiguous(root), tools)
    assert result["status"] == "ok" and result["net_classes_checked"] is False and "root_sch" in result["net_class_note"], result


def test_an_edit_on_a_child_of_an_unknown_root_says_classes_were_not_compared(root, tools):
    _rules(root, "/Sub/LOC")
    sub = _ambiguous(root)
    result = tools["set_text"](str(sub), [{"uuid": _uuids(sub, "label", "LOC")[0], "text": "LOC2"}], allow_connectivity_change=True)
    assert result["status"] == "ok" and result["standalone_sheet"] is True and result["net_classes_checked"] is False, result


def test_assign_footprints_on_a_child_of_an_unknown_root_says_classes_were_not_compared(root, tools):
    result = tools["assign_footprints"](str(_ambiguous(root)), {"R10": "Device:Nothing"})
    assert result["net_classes_checked"] is False, result


def test_fix_annotation_says_when_its_per_use_step_had_no_known_root(root, monkeypatch):
    assert schematic_toolset._per_use_class_scope(root) == {}
    assert schematic_toolset._per_use_class_scope(_sub(root))["net_classes_checked"] is False  # not the root
    assert schematic_toolset._per_use_class_scope(_ambiguous(root))["net_classes_checked"] is False


# --------------------------------------------------------------------------- directive labels (round 1, finding 2)


def _flag(path: Path, at: tuple[float, float], netclass: str) -> None:
    """A directive label with a Netclass field on ``at``: no tool places one."""
    text = (f'(netclass_flag "" (length 2.54) (shape round) (at {at[0]} {at[1]} 0) (effects (font (size 1.27 1.27)) (justify left bottom)) '
            f'(uuid "{uuid.uuid4()}") (property "Netclass" "{netclass}" (at {at[0]} {at[1]} 0) (effects (font (size 1.27 1.27)))))')
    node = write_layer.load(path)
    node.children.append(write_layer.parse_string(text))
    write_layer.save(node, path)


def _variable_class(root, tools, variable: str) -> None:
    assert tools["set_properties"](str(_sub(root)), [{"reference": "R10", "set": {"Code": "Fast"}}])["status"] == "ok"
    _flag(root, (63.5, 64.77), variable)


def test_rename_property_refuses_when_a_directive_label_reads_the_field(root, tools):
    _variable_class(root, tools, "${R10:Code}")
    before = F.snapshot(root)
    proposal = tools["propose_rename_property"](str(root), "Code", "Kode")
    result = tools["confirm_rename_property"](str(root), proposal["revision_token"])
    assert result["code"] == "net_rule_orphaned" and F.snapshot(root) == before, result


def test_assign_footprints_refuses_when_a_directive_label_reads_the_footprint(root, tools):
    assert tools["assign_footprints"](str(root), {"R10": "Device:Fast"})["status"] == "ok"
    _flag(root, (63.5, 64.77), "${R10:FOOTPRINT}")
    before = F.snapshot(root)
    result = tools["assign_footprints"](str(root), {"R10": "Device:Slow"})
    assert result["code"] == "net_rule_orphaned" and F.snapshot(root) == before, result


# --------------------------------------------------------------------------- guards (round 1, finding 3)


def test_the_sheet_pin_tools_refuse_a_class_change_nobody_asked_for(root, tools, monkeypatch):
    lost = [{"net": "GL", "new_name": "X", "old_class": FAST, "new_class": "Default"}]
    monkeypatch.setattr(sheet_rename, "follow_classes", lambda *a, **kw: (lost, None))
    _rules(root, "GL")
    before = F.snapshot(root)
    result = tools["move_sheet_pins"](str(root), [{"sheet": "Sub", "pins": [{"name": "CLK", "side": "left", "offset": 30.48}]}])
    assert result["code"] == "net_rule_orphaned" and F.snapshot(root) == before, result


def _judged(root, outcome, told, before: dict, after: dict) -> list[dict]:
    _rules(root, "N")
    sides = [(nets, {name: FAST if name == "N" else "Default" for name in nets}) for nets in (before, after)]
    return sheet_editing._judge_classes(sheet_tree.walk(root), "", {}, outcome, told, *sides)[0]


def test_the_pipeline_follows_the_renumbered_pins_of_a_replaced_symbol(root):
    before = {"N": frozenset({("R1", "1")})}
    after = {"N": frozenset({("R1", "B")}), "M": frozenset({("R1", "A")})}
    outcome = sheet_editing.Outcome(judge_before={"N": frozenset({("R1", "A")})})
    lost = _judged(root, outcome, sheet_editing.Told([before, after]), before, after)
    assert [(c["net"], c["new_name"]) for c in lost] == [("N", "M")]


def test_the_pipeline_drops_deleted_parts_of_netlists_told_apart(root):
    before, after = {"N": frozenset({("X1", "1")})}, {"M": frozenset()}
    told = sheet_editing.Told([before, after], renamed=True, names=[{("s", "/", "u"): "X1"}, {}], sheet="s")
    assert _judged(root, sheet_editing.Outcome(deleted={"u"}), told, before, after) == []


def test_add_sheet_symbols_looks_at_the_directive_label_a_child_brings(root, tools):
    child = root.parent / "join.kicad_sch"
    assert tools["create_sheets"](str(root), [{"file": child.name}])["status"] == "ok"
    assert tools["add_labels"](str(child), [{"kind": "global", "x": 50.8, "y": 50.8, "text": "GL", "stub": False}])["status"] == "ok"
    assert tools["add_wires"](str(child), [{"p1": [50.8, 50.8], "p2": [63.5, 50.8]}])["status"] == "ok"
    _flag(child, (63.5, 50.8), "Fast")
    result = tools["add_sheet_symbols"](str(root), [{"file": child.name, "name": "J", "x": 152.4, "y": 101.6,
                                                     "pins": [{"name": "P", "direction": "passive"}]}])
    assert ("GL", "GL", "Default", FAST) in _changes(result), result


def test_rename_property_answers_when_kicad_cli_fails(root, tools, monkeypatch):
    assert tools["set_properties"](str(_sub(root)), [{"reference": "R10", "set": {"Code": "A"}}])["status"] == "ok"
    proposal = tools["propose_rename_property"](str(root), "Code", "Kode")

    def fail(*_a):
        raise kicad_cli.KicadCliError("stand-in")

    monkeypatch.setattr(sheet_rename, "staged_class_changes", fail)
    before = F.snapshot(root)
    result = tools["confirm_rename_property"](str(root), proposal["revision_token"])
    assert result["ok"] is False and result["written"] is False and F.snapshot(root) == before, result


# --------------------------------------------------------------------------- what "nothing to judge" is a proof of


@pytest.mark.parametrize("settings", [{"netclass_patterns": [{"netclass": "Fast", "pattern": "x"}]},
                                      {"netclass_assignments": {"x": "Fast"}}, {"classes": [{"name": "Fast", "nets": ["x"]}]}])
def test_each_source_in_the_project_file_is_looked_at(root, settings):
    tree = sheet_tree.walk(root)
    assert sheet_rename.class_scope(tree)[0] == "nothing"
    write_layer.save_project({"net_settings": settings}, root.with_suffix(".kicad_pro"))
    assert sheet_rename.class_scope(tree)[0] == "compare"


@pytest.mark.parametrize("data", [{"net_settings": {"classes": "?"}}, {"net_settings": "?"}, {"net_settings": {"classes": ["?"]}}])
def test_net_settings_of_another_shape_are_not_provable(root, data):
    write_layer.save_project(data, root.with_suffix(".kicad_pro"))
    assert sheet_rename.class_scope(sheet_tree.walk(root))[0] == "unprovable"


def test_a_source_that_cannot_be_read_is_not_provable(root, monkeypatch):
    tree = sheet_tree.walk(root)
    monkeypatch.setattr(sheet_rename, "json", types.SimpleNamespace(loads=_boom))
    assert sheet_rename.class_scope(tree)[0] == "unprovable"


def test_a_custom_rule_condition_is_a_source(root, monkeypatch):
    monkeypatch.setattr(sheet_rename, "_rules_text", lambda tree: RULES)
    assert sheet_rename.class_scope(sheet_tree.walk(root))[0] == "compare"


@pytest.mark.parametrize("marker", ["netclass_flag", '"Netclass"'])
def test_a_directive_label_and_a_netclass_field_are_sources(root, marker):
    """Only the text of the sheets is searched, so a stand-in file serves."""
    sheet = types.SimpleNamespace(read_text=lambda **_kw: marker, resolve=lambda: root)
    tree = types.SimpleNamespace(root=root.parent / "none.kicad_sch", files=[sheet])
    assert sheet_rename.class_scope(tree)[0] == "compare"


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


def test_two_told_apart_nets_with_one_name_keep_all_their_pins():
    told = sheet_editing.Told([])
    told.show = lambda value: "N"  # type: ignore[method-assign]
    one, two = frozenset({("a", "1")}), frozenset({("b", "1")})
    assert sheet_rename.told_pins(told, {"x": one, "y": two}, {}) == ({"N": one | two}, {})


# --------------------------------------------------------------------------- a view that is not complete (round 2)


def test_a_sheet_with_its_own_project_file_that_another_project_uses_is_named(root, tools):
    _rules(root, "/Sub/LOC")
    write_layer.save_project({}, root.parent / "sub.kicad_pro")
    result = _loc_to_gl(_sub(root), tools)
    assert result["status"] == "ok" and result["net_classes_checked"] is False and "demo.kicad_sch" in result["net_class_note"], result


def test_a_change_found_is_still_named_when_the_view_is_not_complete(root, tools):
    _rules(root, "/SDA")
    write_layer.save(write_layer.load(root), root.parent / "other.kicad_sch")
    write_layer.save_project({}, root.parent / "other.kicad_pro")
    result = tools["set_text"](str(root), [{"uuid": u, "text": "DAT"} for u in _uuids(root, "label", "SDA")],
                               allow_connectivity_change=True)
    assert _changes(result) == {("/SDA", "/DAT", FAST, "Default")}, result
    assert "net_classes_checked" not in result, "the edited root sheet is used by no other project"
    sub = _sub(root)
    result = tools["set_text"](str(sub), [{"uuid": _uuids(sub, "label", "LOC")[0], "text": "LOC2"}], root_sch=str(root),
                               allow_connectivity_change=True)
    assert result["net_classes_checked"] is False and "other.kicad_sch" in result["net_class_note"], result


def test_a_project_there_that_cannot_be_read_makes_the_view_incomplete(root, monkeypatch):
    write_layer.save(write_layer.load(root), root.parent / "broken.kicad_sch")
    write_layer.save_project({}, root.parent / "broken.kicad_pro")
    monkeypatch.setattr(sheet_rename, "json", types.SimpleNamespace(loads=_boom))
    assert "broken.kicad_pro" in sheet_rename._view_gap(root, [_sub(root)])


def test_without_a_second_project_file_no_tree_is_walked(root, monkeypatch):
    monkeypatch.setattr(sheet_authoring, "discover_projects", _boom)
    assert sheet_rename._view_gap(root, [_sub(root), root]) == ""


@pytest.mark.parametrize("changed", [False, True])
def test_a_source_that_only_the_edit_brings_is_looked_at(root, changed):
    """In a sheet of the tree as it will be, and in a sheet that is new to the tree."""
    node = write_layer.load(_sub(root))
    node.children.append(write_layer.parse_string('(netclass_flag "")'))
    target = _sub(root) if changed else root.parent / "new.kicad_sch"
    assert sheet_rename.class_scope(sheet_tree.walk(root), changed={target.resolve(): node})[0] == "compare"


def test_rename_net_says_when_another_project_is_not_judged(root, tools):
    write_layer.save(write_layer.load(root), root.parent / "other.kicad_sch")
    write_layer.save_project({}, root.parent / "other.kicad_pro")
    result = tools["rename_net"](str(root), [{"old": "/Sub/LOC", "new": "L2"}], root_sch=str(root), dry_run=True)
    assert result["ok"] is True and result["net_classes_checked"] is False, result


def test_rename_sheet_says_when_another_project_is_not_judged(root, tools, monkeypatch):
    monkeypatch.setattr(sheet_rename, "_view_gap", lambda *a: "stand-in")
    result = tools["rename_sheet"](str(root), [{"sheet": "Sub", "new": "S2"}], dry_run=True)
    assert result["ok"] is True and result["net_classes_checked"] is False, result


def test_fix_annotation_puts_the_scope_of_its_per_use_step_into_the_answer(root, tools, monkeypatch):
    monkeypatch.setattr(schematic_toolset, "_per_use_plan", lambda *a: {"x": 1})
    monkeypatch.setattr(schematic_toolset, "_annotate_uses", lambda *a, **kw: {"ok": True, "per_use": {"count": 1, "units": []}})
    monkeypatch.setattr(schematic_toolset, "_per_use_class_scope", lambda path: {"net_classes_checked": False})
    assert tools["fix_annotation"](str(root))["net_classes_checked"] is False


def _gap(monkeypatch) -> None:
    monkeypatch.setattr(sheet_rename, "_view_gap", lambda *a: "stand-in")


def test_the_sheet_pin_tools_say_when_the_view_is_not_complete(root, tools, monkeypatch):
    _gap(monkeypatch)
    result = tools["remove_sheet_pins"](str(root), [{"sheet": "Sub", "pins": ["CLK"]}], allow_connectivity_change=True, dry_run=True)
    assert result["ok"] is True and result["net_classes_checked"] is False, result


def test_add_sheet_symbols_says_when_the_view_is_not_complete(root, tools, monkeypatch):
    assert tools["create_sheets"](str(root), [{"file": "join.kicad_sch"}])["status"] == "ok"
    _rules(root, "GL")
    _gap(monkeypatch)
    result = tools["add_sheet_symbols"](str(root), [{"file": "join.kicad_sch", "name": "J", "x": 152.4, "y": 101.6,
                                                     "pins": [{"name": "P", "direction": "passive"}]}])
    assert result["ok"] is True and result["net_classes_checked"] is False, result


def test_the_per_use_step_says_when_the_view_is_not_complete(root, monkeypatch):
    _gap(monkeypatch)
    assert schematic_toolset._per_use_class_scope(root)["net_classes_checked"] is False


def test_a_project_tree_that_reads_incompletely_makes_the_view_incomplete(root, monkeypatch):
    write_layer.save_project({}, root.parent / "other.kicad_pro")
    found = {"contains": [], "excluded": [], "unreadable": ["other.kicad_sch: a sheet file is missing"]}
    monkeypatch.setattr(sheet_authoring, "discover_projects", lambda path: found)
    assert "a sheet file is missing" in sheet_rename._view_gap(root, [_sub(root)])


@pytest.mark.parametrize("tool, args", [("rename_net", [{"old": "GL", "new": "GLOB"}]),
                                        ("rename_sheet", [{"sheet": "Sub", "new": "S2"}])])
def test_the_rename_tools_say_when_nothing_is_provable(root, tools, monkeypatch, tool, args):
    monkeypatch.setattr(sheet_rename, "class_scope", lambda *a, **kw: ("unprovable", "stand-in"))
    result = tools[tool](str(root), args, dry_run=True)
    assert result["ok"] is True and result["net_classes_checked"] is False, result


def test_another_project_alone_does_not_refuse_netlists_that_cannot_be_told_apart(root, monkeypatch):
    """No source of a class: nothing to refuse, whoever else uses the sheet."""
    monkeypatch.setattr(sheet_rename, "_view_gap", lambda root, sheets: "stand-in" if sheets else "")
    monkeypatch.setattr(sheet_editing, "tell_apart", _unverifiable)
    side = ({"A": frozenset()}, [], {"A": "Default"})
    assert sheet_rename.compare_copies(sheet_tree.walk(root), {}, side, side) == ([], None)


def _no_scratch_copy(monkeypatch) -> None:
    def fail(*_a, **_kw):
        raise write_layer.WriteLayerError("verify_failed", "stand-in")

    monkeypatch.setattr(sheet_authoring, "_save", fail)  # neither tool under test writes its real sheets through it


def _footprints(root, tools):
    return tools["assign_footprints"](str(root), {"R10": "Device:Nothing"})


def _property(root, tools):
    proposal = tools["propose_rename_property"](str(root), "Code", "Kode")
    return tools["confirm_rename_property"](str(root), proposal["revision_token"])


@pytest.mark.parametrize("call", [_footprints, _property])
def test_a_scratch_copy_that_cannot_be_written_leaves_the_answer_to_the_tool(root, tools, monkeypatch, call):
    assert tools["set_properties"](str(_sub(root)), [{"reference": "R10", "set": {"Code": "A"}}])["status"] == "ok"
    _rules(root, "/SDA")
    _no_scratch_copy(monkeypatch)
    result = call(root, tools)
    assert result["status"] == "ok" and result["net_classes_checked"] is False, result
    assert "scratch copy" in result["net_class_note"], result


@pytest.mark.parametrize("call", [_footprints, _property])
def test_any_other_failure_of_the_comparison_keeps_its_refusal(root, tools, monkeypatch, call):
    assert tools["set_properties"](str(_sub(root)), [{"reference": "R10", "set": {"Code": "A"}}])["status"] == "ok"
    _rules(root, "/SDA")
    monkeypatch.setattr(sheet_editing, "tell_apart", _unverifiable)
    before = F.snapshot(root)
    result = call(root, tools)
    assert result["ok"] is False and result["code"] == "net_rules_unproven" and F.snapshot(root) == before, result


@pytest.mark.parametrize("error", [write_layer.WriteLayerError("verify_failed", "stand-in"), OSError("stand-in")])
@pytest.mark.parametrize("call", [_footprints, _property])
def test_a_write_or_os_error_that_is_not_the_scratch_copy_ends_the_call(root, tools, monkeypatch, call, error):
    """Only the write of the changed scratch sheet leaves the answer to the tool: here the copy of the project fails."""
    assert tools["set_properties"](str(_sub(root)), [{"reference": "R10", "set": {"Code": "A"}}])["status"] == "ok"
    _rules(root, "/SDA")

    def fail(*_a, **_kw):
        raise error

    # the proposal copies the project first and refuses there (issue 829, tests/test_proposals_sheets.py): not this branch
    monkeypatch.setattr(sheet_authoring, "require_copyable", lambda _tree: None)
    monkeypatch.setattr(sheet_authoring, "_copy_project", fail)
    before = F.snapshot(root)
    try:
        result = call(root, tools)
    except OSError:
        result = {"status": "raised"}
    assert result["status"] != "ok" and "net_classes_checked" not in result and F.snapshot(root) == before, result


# --------------------------------------------------------------------------- every writing tool

PIPELINE = "sheet_editing._run judges"
CANNOT = "cannot change a net name: "
WRITING_TOOLS = {
    **dict.fromkeys((
        "delete_symbols", "delete_wires", "delete_labels", "delete_junctions", "delete_no_connects", "add_no_connects",
        "move_symbols", "move_labels", "move_nets_to_pins", "set_text", "add_text", "move_text", "delete_text",
        "replicate_group", "confirm_move_region", "set_property_positions",
        "rotate_items", "mirror_items", "replace_symbols", "refresh_lib_symbols", "set_properties",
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


def test_a_call_that_wrote_never_says_that_nothing_was_written(root, tools):
    """Issue 834: a further top-level sheet with a text variable, a new child sheet with R?, a class on the global net."""
    other, child = root.parent / "other.kicad_sch", root.parent / "join.kicad_sch"
    assert tools["create_sheets"](str(root), [{"file": other.name}, {"file": child.name}])["status"] == "ok"
    pro = root.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data.setdefault("schematic", {})["top_level_sheets"] = [
        {"filename": p.name, "name": p.stem, "uuid": write_layer.load(p).find_children("uuid")[0].get_string(0)} for p in (root, other)]
    data["text_variables"] = {"BUS": "DATA"}
    write_layer.save_project(data, pro)
    _rules(root, "VCC")
    for sheet, at, text in ((other, 101.6, "${BUS}"), (child, 50.8, "VCC")):
        assert tools["add_labels"](str(sheet), [{"kind": "global", "x": at, "y": at, "text": text, "stub": False}])["status"] == "ok"
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 76.2, "y": 76.2, "ref": "R?"}])["status"] == "ok"
    before = root.read_bytes()
    result = tools["add_sheet_symbols"](str(root), [{"file": child.name, "name": "J", "x": 152.4, "y": 101.6,
                                                     "pins": [{"name": "P", "direction": "passive"}]}])
    assert result["status"] == "ok" and root.read_bytes() != before, result
    note = result["net_class_note"]
    assert result["net_classes_checked"] is False and "cannot be compared" in note and "${BUS}" in note, result
    assert "nothing was written" not in note, note
