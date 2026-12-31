"""Issue 844: no tool that writes takes a further top-level sheet, or the root's tree, for the whole project.

demo.kicad_sch (the root) holds R800 and the child sheet child.kicad_sch with R1. top2.kicad_sch, a further top-level sheet of
the project, holds R900, ground symbol #PWR05 and a second use of child.kicad_sch, where the part is R901.
"""

from __future__ import annotations

import copy
import json
import shutil
import uuid
from pathlib import Path

import pytest

from boardproof import sheet_scope, whole_sheets, write_layer
from boardproof.toolsets import project as project_toolset
from tests._fixture_copy import copy_fixture
from tests._helpers_837 import call, server
from tests.test_census_whole import _name_tops, _ok, make_tools

CODE = sheet_scope.CODE
R = {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "value": "1k"}


@pytest.fixture(scope="module")
def mcp():
    return server()


@pytest.fixture(scope="module")
def template(mcp, tmp_path_factory) -> Path:
    tmp, tools = tmp_path_factory.mktemp("tops844"), make_tools()
    root = Path(project_toolset._project_create(str(tmp / "proj"), "demo")["schematic_path"])
    top, child = root.parent / "top2.kicad_sch", root.parent / "child.kicad_sch"
    shutil.copyfile(project_toolset._project_create(str(tmp / "empty"), "empty")["schematic_path"], top)
    _ok(call(mcp, "create_sheets", {"root_sch": str(root), "specs": [{"file": child.name}]}))
    _ok(tools["add_symbols"](str(root), [{**R, "ref": "R800"}]))
    _ok(tools["add_symbols"](str(child), [{**R, "ref": "R1", "properties": {"Manuf": "acme"}}]))
    _ok(tools["add_symbols"](str(top), [{**R, "ref": "R900"}, {"lib_id": "power:GND", "x": 76.2, "y": 76.2, "ref": "#PWR05"}]))
    _name_tops(root, "demo.kicad_sch", "top2.kicad_sch")
    _ok(call(mcp, "add_sheet_symbols", {"parent_sch": str(root), "specs": [
        {"file": child.name, "x": 101.6, "y": 101.6, "name": "a", "pins": [{"name": "P", "direction": "passive"}]}]}))
    # no tool places one child below two top-level sheets: the root's sheet symbol, copied, and its instance path
    node, further = write_layer.load(root).find_children("sheet")[0], write_layer.load(top)
    use, top_id = str(uuid.uuid4()), further.find("uuid").get_string(0)
    write_layer.set_string(node.find("uuid"), 0, use)
    write_layer.set_string(node.find("instances").find("project").find("path"), 0, f"/{top_id}")
    further.append(node)
    write_layer.save(further, top)
    sheet = write_layer.load(child)
    entries = sheet.find_children("symbol")[0].find("instances").find("project")
    entry = copy.deepcopy(entries.find("path"))
    write_layer.set_string(entry, 0, f"/{top_id}/{use}")
    write_layer.set_string(entry.find("reference"), 0, "R901")
    entries.append(entry)
    write_layer.save(sheet, child)
    return root.parent


@pytest.fixture
def root(template, tmp_path) -> Path:
    copy_fixture(template, tmp_path / "proj")
    return tmp_path / "proj" / "demo.kicad_sch"


@pytest.fixture
def plain(root) -> Path:
    """The same project without the second use of the child sheet: nothing is shared between the top-level sheets."""
    top = root.parent / "top2.kicad_sch"
    further = write_layer.load(top)
    further.children[:] = [c for c in further.children if c.name != "sheet"]
    write_layer.save(further, top)
    return root


def _broken(project: Path) -> None:
    """A project file whose list of top-level sheets does not read: its entries name no file."""
    write_layer.save_project({"schematic": {"top_level_sheets": [{}, {}]}}, project)


def _stale_list(root: Path) -> None:
    """The list names top2 under a uuid that is not the sheet's: how KiCad reads it is not proven, so it is not read."""
    project = root.with_suffix(".kicad_pro")
    data = json.loads(project.read_bytes())
    data["schematic"]["top_level_sheets"][1]["uuid"] = str(uuid.uuid4())
    write_layer.save_project(data, project)


def _files(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in root.parent.iterdir() if p.suffix in (".kicad_sch", ".kicad_pro", ".kicad_pcb")}


def _refs(sheet: Path) -> set[str]:
    return {p.get_string(1) for s in write_layer.load(sheet).find_children("symbol")
            for p in s.find_all("property") if p.get_string(0) == "Reference"}


def _asked_tools(mcp) -> dict:
    """Every registered tool that takes a schematic and writes, or proposes a write."""
    tools = {t.name: mcp._tool_manager.get_tool(t.name) for t in mcp._tool_manager.list_tools()}  # noqa: SLF001
    return {name: tool for name, tool in tools.items()
            if set(sheet_scope.SHEET_ARGS) & set(tool.parameters["properties"])
            and sheet_scope.entry(name) not in sheet_scope.NOT_ASKED
            and (name.startswith("propose_") or not (tool.annotations and tool.annotations.read_only_hint))}


def test_every_writer_refuses_a_further_top_level_sheet_and_writes_nothing(root, monkeypatch):
    from tests.test_read_from import _load_full_server

    full, _tools = _load_full_server()
    asked = _asked_tools(full)
    listed = sheet_scope.GIVEN_SHEET_ONLY | sheet_scope.READ_THE_WHOLE_PROJECT
    assert {sheet_scope.entry(n) for n in asked} >= listed, "a listed entry is gone"
    before, top = _files(root), str(root.parent / "top2.kicad_sch")
    for name, tool in asked.items():
        if sheet_scope.entry(name) in sheet_scope.READ_THE_WHOLE_PROJECT:
            continue
        for arg in sorted(set(sheet_scope.SHEET_ARGS) & set(tool.parameters["properties"])):
            board = {"pcb_path": str(root.with_suffix(".kicad_pcb"))} if "pcb_path" in tool.parameters["properties"] else {}
            answer = tool.fn(**{arg: top}, **board)
            assert answer["code"] == CODE and "top2.kicad_sch" in answer["reason"] and "demo.kicad_pro" in answer["reason"], (name, arg, answer)
    assert _files(root) == before


@pytest.mark.parametrize("tool,args", [
    ("delete_symbols", {"sch_path": "child.kicad_sch", "selectors": [{"references": ["R1"]}]}),
    ("add_sheet_pins", {"parent_sch": "demo.kicad_sch", "specs": [{"sheet": "a", "pins": [{"name": "Q", "direction": "passive"}]}]}),
])
def test_a_sheet_a_further_top_level_sheet_uses_too_is_not_written(mcp, root, tool, args):
    before = _files(root)
    args = {k: str(root.parent / v) if k.endswith(("_path", "_sch")) else v for k, v in args.items()}
    answer = call(mcp, tool, args)
    assert answer["code"] == CODE and "child.kicad_sch is below top2.kicad_sch" in answer["reason"], answer
    assert _files(root) == before


def test_set_properties_names_both_references_of_a_shared_child(mcp, root):
    answer = call(mcp, "set_properties", {"sch_path": str(root.parent / "child.kicad_sch"), "items": [{"reference": "R1", "set": {"Manuf": "other"}}]})
    assert answer["ok"] and answer["updated"][0]["references"] == ["R1", "R901"], answer


@pytest.mark.parametrize("new", ["R900", "R901"])
def test_rename_ref_does_not_give_a_reference_a_further_sheet_holds(mcp, plain, new):
    root = plain
    if new == "R901":  # held by the further sheet itself
        top = root.parent / "top2.kicad_sch"
        sheet = write_layer.load(top)
        symbol = sheet.find_children("symbol")[0]
        write_layer.set_string(next(p for p in symbol.find_all("property") if p.get_string(0) == "Reference"), 1, new)
        for entry in symbol.find("instances").find_all("reference"):
            write_layer.set_string(entry, 0, new)
        write_layer.save(sheet, top)
    before = _files(root)
    answer = call(mcp, "rename_ref", {"sch_path": str(root), "renames": [{"old": "R800", "new": new}]})
    assert answer["code"] == "reference_exists" and "further top-level sheet" in answer["reason"], answer
    assert _files(root) == before


def test_add_symbols_does_not_accept_a_reference_a_further_sheet_holds(mcp, plain):
    root = plain
    before = _files(root)
    answer = call(mcp, "add_symbols", {"sch_path": str(root), "specs": [{**R, "x": 127.0, "ref": "R900"}]})
    assert answer["code"] == "duplicate_reference" and "further top-level sheet" in answer["reason"], answer
    assert _files(root) == before


def test_a_new_power_symbol_is_numbered_past_the_further_sheets(mcp, plain):
    root = plain
    _ok(call(mcp, "add_labels", {"sch_path": str(root), "specs": [{"kind": "power", "text": "power:GND", "x": 127.0, "y": 50.8, "snap": False}]}))
    assert "#PWR06" in _refs(root)


def test_a_file_that_cannot_be_read_further_up_is_named_and_does_not_refuse(mcp, tmp_path):
    sheet = Path(project_toolset._project_create(str(tmp_path / "up" / "proj"), "solo")["schematic_path"])
    _broken(tmp_path / "up" / "old.kicad_pro")
    answer = call(mcp, "set_paper", {"sch_path": str(sheet), "items": [{"size": "A3"}]})
    assert answer["ok"] and "old.kicad_pro" in answer[sheet_scope.NOTES_KEY][0], answer
    # beside the sheet it is the sheet's own folder: not known
    _broken(sheet.parent / "old.kicad_pro")
    before = sheet.read_bytes()
    answer = call(mcp, "set_paper", {"sch_path": str(sheet), "items": [{"size": "A2"}]})
    assert answer["code"] == CODE and "old.kicad_pro" in answer["reason"] and sheet.read_bytes() == before, answer


def test_a_second_project_in_the_folder_changes_nothing(mcp, tmp_path):
    sheet = Path(project_toolset._project_create(str(tmp_path / "proj"), "solo")["schematic_path"])
    other = Path(project_toolset._project_create(str(tmp_path / "other"), "other")["schematic_path"])
    for file in other.parent.glob("other.*"):
        shutil.copyfile(file, sheet.parent / file.name)
    answer = call(mcp, "set_paper", {"sch_path": str(sheet), "items": [{"size": "A3"}]})
    assert answer["ok"] and sheet_scope.NOTES_KEY not in answer, answer


def _rename_further(root: Path, new: str) -> None:
    """R900 on the further sheet gets another reference; no tool writes that sheet."""
    top = root.parent / "top2.kicad_sch"
    sheet = write_layer.load(top)
    symbol = sheet.find_children("symbol")[0]
    write_layer.set_string(next(p for p in symbol.find_all("property") if p.get_string(0) == "Reference"), 1, new)
    for entry in symbol.find("instances").find_all("reference"):
        write_layer.set_string(entry, 0, new)
    write_layer.save(sheet, top)


def test_rename_ref_does_not_split_a_reference_a_further_sheet_holds_too(mcp, plain):
    _rename_further(plain, "R800")
    before = _files(plain)
    answer = call(mcp, "rename_ref", {"sch_path": str(plain), "renames": [{"old": "R800", "new": "R7"}]})
    assert answer["code"] == "part_on_further_sheet", answer
    assert _files(plain) == before


@pytest.mark.parametrize("tool,args", [
    ("rename_ref", {"renames": [{"old": "R800", "new": "R7"}]}),
    ("add_symbols", {"specs": [{**R, "x": 127.0, "ref": "R7"}]}),
])
def test_a_further_sheet_that_is_not_there_stops_a_new_reference(mcp, plain, tool, args):
    (plain.parent / "top2.kicad_sch").unlink()
    before = _files(plain)
    answer = call(mcp, tool, {"sch_path": str(plain), **args})
    assert not answer.get("ok") and "top2.kicad_sch" in answer["reason"], answer
    assert _files(plain) == before


def test_replicate_group_counts_past_the_further_sheets(mcp, plain):
    answer = call(mcp, "replicate_group", {"sch_path": str(plain), "region": {"x1": 45.0, "y1": 40.0, "x2": 56.0, "y2": 62.0},
                                           "copies": 1, "pitch": {"dx": 25.4, "dy": 0}})
    assert answer["ok"] and _refs(plain) == {"R800", "R901"}, answer


def test_add_sheet_symbols_does_not_bring_in_a_reference_a_further_sheet_holds(mcp, plain):
    child = plain.parent / "extra.kicad_sch"
    _ok(call(mcp, "create_sheets", {"root_sch": str(plain), "specs": [{"file": child.name}]}))
    _ok(call(mcp, "add_symbols", {"sch_path": str(child), "specs": [{**R, "ref": "R5"}]}))
    _rename_further(plain, "R5")
    before = _files(plain)
    answer = call(mcp, "add_sheet_symbols", {"parent_sch": str(plain), "specs": [
        {"file": child.name, "x": 152.4, "y": 101.6, "name": "b", "pins": [{"name": "Q", "direction": "passive"}]}]})
    assert answer["code"] == "reference_exists" and "R5" in answer["reason"], answer
    assert _files(plain) == before


def test_set_properties_standalone_does_not_write_a_further_sheet(mcp, root):
    before = _files(root)
    answer = call(mcp, "set_properties", {"sch_path": str(root.parent / "top2.kicad_sch"), "standalone": True,
                                          "items": [{"reference": "R900", "set": {"Manuf": "x"}}]})
    assert answer["code"] == CODE, answer
    assert _files(root) == before


@pytest.mark.parametrize("tool,args", [("propose_board_title_block", {"fields": {"title": "x"}}), ("propose_connector_pin_labels", {})])
def test_a_tool_that_writes_only_the_board_is_not_refused_for_a_shared_child(mcp, root, tool, args):
    answer = call(mcp, tool, {"pcb_path": str(root.with_suffix(".kicad_pcb")), **args})
    assert answer.get("code") != CODE, answer


def test_the_default_schematic_of_a_board_tool_is_asked_too(root):
    board = root.parent / "top2.kicad_pcb"  # its default schematic is the further top-level sheet
    shutil.copyfile(root.with_suffix(".kicad_pcb"), board)
    refusal, _notes = sheet_scope.check("propose_schematic_import", {"pcb_path": str(board)}, takes_schematic_path=True, writes_sheets=False)
    assert refusal is not None and refusal["code"] == CODE, refusal


def test_an_unreadable_project_further_up_whose_root_tree_holds_the_sheet_refuses(root):
    """The child lies a folder below the project, so only the root's tree says the project is the sheet's own."""
    sheet = root.parent / "sub" / "leaf.kicad_sch"
    sheet.parent.mkdir()
    shutil.copyfile(root.parent / "child.kicad_sch", sheet)
    further = write_layer.load(root)
    node = further.find_children("sheet")[0]
    write_layer.set_string(next(p for p in node.find_all("property") if p.get_string(0) == "Sheetfile"), 1, "sub/leaf.kicad_sch")
    write_layer.save(further, root)
    assert not whole_sheets.further_holders(sheet).unknown
    _broken(root.with_suffix(".kicad_pro"))
    assert whole_sheets.further_holders(sheet).unknown


def test_a_further_tree_that_is_not_read_whole_leaves_it_unknown(root):
    shutil.copyfile(root.parent / "child.kicad_sch", root.parent / "kept.kicad_sch")
    shutil.copyfile(root.with_suffix(".kicad_pro"), root.parent / "child.kicad_sch")  # no schematic
    found = whole_sheets.further_holders(root.parent / "kept.kicad_sch")
    assert found.unknown and "top2.kicad_sch" in found.unknown[0][1], found


def test_every_proposal_and_its_confirm_are_one_entry():
    from tests.test_read_from import _load_full_server

    server_ = _load_full_server()[0]
    tools = {t.name: server_._tool_manager.get_tool(t.name) for t in server_._tool_manager.list_tools()}  # noqa: SLF001
    proposals = [n for n in tools if n.startswith("propose_")]
    pairs = [(n, c) for n in proposals if (c := "confirm_" + n.removeprefix("propose_")) in tools]
    assert len(pairs) > 20 and all(sheet_scope.entry(propose) == sheet_scope.entry(confirm) for propose, confirm in pairs)
    # a proposal confirmed by a tool of another name (confirm_route) takes no sheet, so there is nothing to class twice
    unpaired = {n for n in proposals if n not in dict(pairs)}
    assert not [n for n in unpaired if set(sheet_scope.SHEET_ARGS) & set(tools[n].parameters["properties"])]
    listed = sheet_scope.GIVEN_SHEET_ONLY | sheet_scope.READ_THE_WHOLE_PROJECT | sheet_scope.NOT_ASKED
    assert not [n for n in listed if n != sheet_scope.entry(n)], "a list names one half of a pair"


def test_the_board_title_block_is_not_asked_even_where_its_default_sheet_is_a_further_top(mcp, root):
    board = root.parent / "top2.kicad_pcb"
    shutil.copyfile(root.with_suffix(".kicad_pcb"), board)
    answer = call(mcp, "propose_board_title_block", {"pcb_path": str(board), "fields": {"title": "x"}})
    assert answer.get("code") != CODE, answer


@pytest.mark.parametrize("tool,args", [("set_properties", {"standalone": True}), ("run_pre_order_check", {})])
def test_a_writer_that_is_there_from_the_start_is_asked_too(root, tool, args):
    """Issue 849 registers some tools with nothing loaded: a server as it starts, no toolset asked for."""
    from boardproof.server import build_server

    registered = build_server()._tool_manager.get_tool(tool)  # noqa: SLF001
    top = str(root.parent / "top2.kicad_sch")
    named = ({"sch_path": top} if tool == "set_properties"
             else {"schematic_path": top, "pcb_path": str(root.with_suffix(".kicad_pcb"))})
    assert registered.fn(**named, **args)["code"] == CODE


def test_a_further_sheet_that_is_not_read_does_not_stop_a_power_symbol(mcp, plain):
    _stale_list(plain)
    _ok(call(mcp, "add_symbols", {"sch_path": str(plain), "specs": [{"lib_id": "power:GND", "x": 127.0, "y": 50.8, "ref": "#PWR07"}]}))
    assert "#PWR07" in _refs(plain)


def test_a_further_sheet_that_is_not_read_does_not_stop_a_copy_of_power_symbols_or_an_empty_child(mcp, plain):
    _ok(call(mcp, "add_symbols", {"sch_path": str(plain), "specs": [{"lib_id": "power:GND", "x": 152.4, "y": 50.8, "ref": "#PWR07"}]}))
    child = plain.parent / "extra.kicad_sch"
    _ok(call(mcp, "create_sheets", {"root_sch": str(plain), "specs": [{"file": child.name}]}))
    _stale_list(plain)
    copied = call(mcp, "replicate_group", {"sch_path": str(plain), "region": {"x1": 147.0, "y1": 45.0, "x2": 158.0, "y2": 60.0},
                                           "copies": 1, "pitch": {"dx": 12.7, "dy": 0}})
    assert copied["ok"] and "top2.kicad_sch" in copied["top_level_sheets_not_read"][0], copied
    answer = call(mcp, "add_sheet_symbols", {"parent_sch": str(plain), "specs": [
        {"file": child.name, "x": 152.4, "y": 101.6, "name": "b", "pins": [{"name": "Q", "direction": "passive"}]}]})
    assert answer["ok"] and "top2.kicad_sch" in answer["top_level_sheets_not_read"][0], answer


@pytest.mark.parametrize("tool", ["add_symbols", "replicate_group", "add_sheet_symbols"])
def test_a_further_sheet_that_is_not_read_stops_a_part_with_a_reference_of_its_own(mcp, plain, tool):
    child = plain.parent / "extra.kicad_sch"
    if tool == "add_sheet_symbols":
        _ok(call(mcp, "create_sheets", {"root_sch": str(plain), "specs": [{"file": child.name}]}))
        _ok(call(mcp, "add_symbols", {"sch_path": str(child), "specs": [{**R, "ref": "R5"}]}))
    _stale_list(plain)
    args = {"add_symbols": {"sch_path": str(plain), "specs": [{**R, "x": 127.0, "ref": "R7"}]},
            "replicate_group": {"sch_path": str(plain), "region": {"x1": 45.0, "y1": 40.0, "x2": 56.0, "y2": 62.0},
                                "copies": 1, "pitch": {"dx": 25.4, "dy": 0}},
            "add_sheet_symbols": {"parent_sch": str(plain), "specs": [
                {"file": child.name, "x": 152.4, "y": 101.6, "name": "b", "pins": [{"name": "Q", "direction": "passive"}]}]}}[tool]
    before = _files(plain)
    answer = call(mcp, tool, args)
    assert answer.get("code") == "sheet_tree_incomplete" and "top2.kicad_sch" in answer["reason"], answer
    assert _files(plain) == before
