"""Issue 843: annotation, properties and variants on a further top-level sheet of the project.

The project is that of ``test_project_sheets_readers``: demo.kicad_sch holds R800, top2.kicad_sch, a further top-level sheet,
holds R900 (with a footprint and a field ``Manuf``).
"""

from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path

import pytest

from kicad_tools.sexp import SExp

from boardproof import sheet_authoring, sheet_overlaps, whole_sheets, write_layer
from boardproof.toolsets import project as project_toolset
from tests import test_project_sheets_readers as readers
from tests._fixture_copy import copy_fixture
from tests._helpers_837 import call
from tests.test_census_whole import _ok, make_tools

mcp, template, root = readers.mcp, readers.template, readers.root
tools, two_tops_template = readers.tools, readers.two_tops_template

SET = [{"reference": "R900", "set": {"Manuf": "other"}}]


def _files(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in root.parent.iterdir() if p.suffix in (".kicad_sch", ".kicad_pro")}


def _list(root: Path, *names: str, stated: str | None = None) -> None:
    """Write ``top_level_sheets``; each entry carries its sheet's own uuid unless ``stated`` overrides the last one's."""
    project = root.with_suffix(".kicad_pro")
    data = json.loads(project.read_bytes())
    entries = []
    for name in names:
        sheet = root.parent / name
        own = write_layer.load(sheet).find_children("uuid")[0].get_string(0) if sheet.is_file() else str(uuid.uuid4())
        entries.append({"filename": name, "name": name, "uuid": own})
    if stated:
        entries[-1]["uuid"] = stated
    data["schematic"]["top_level_sheets"] = entries
    write_layer.save_project(data, project)


# 1 -----------------------------------------------------------------------------------------------------------------------

def test_fix_annotation_refuses_and_says_what_to_do_instead(mcp, root):
    before = _files(root)
    answer = call(mcp, "fix_annotation", {"sch_path": str(root)})
    assert answer["error"] == "further_top_level_sheets" and "annotate it in KiCad's Schematic Editor, over the whole project" in answer["reason"], answer
    assert _files(root) == before


# 2 -----------------------------------------------------------------------------------------------------------------------

def test_set_properties_writes_a_further_top_level_sheet(mcp, root):
    top = root.parent / "top2.kicad_sch"
    before = _files(root)
    answer = call(mcp, "set_properties", {"sch_path": str(top), "root_sch": str(root), "items": SET})
    assert answer["ok"] and answer["written"], answer
    after = _files(root)
    assert [name for name in before if before[name] != after[name]] == ["top2.kicad_sch"]
    assert "other" in json.dumps(call(mcp, "get_properties", {"sch_path": str(root), "references": ["R900"], "properties": ["Manuf"]}))


def test_set_properties_refuses_a_part_that_is_also_on_the_root(mcp, root):
    top = root.parent / "top2.kicad_sch"
    sheet = write_layer.load(top)  # no tool places a reference the project already holds
    symbol = sheet.find_children("symbol")[0]
    for entry in symbol.find("instances").find_all("reference"):
        write_layer.set_string(entry, 0, "R800")
    write_layer.set_string(next(p for p in symbol.find_all("property") if p.get_string(0) == "Reference"), 1, "R800")
    write_layer.save(sheet, top)
    before = _files(root)
    answer = call(mcp, "set_properties", {"sch_path": str(top), "root_sch": str(root), "items": [{"reference": "R800", "set": {"Manuf": "other"}}]})
    assert not answer["ok"] and answer["code"] == "part_spans_sheets", answer
    assert _files(root) == before


def test_set_properties_refuses_when_another_further_sheet_is_not_there(mcp, root):
    _list(root, "demo.kicad_sch", "top2.kicad_sch", "gone.kicad_sch")
    before = _files(root)
    answer = call(mcp, "set_properties", {"sch_path": str(root.parent / "top2.kicad_sch"), "root_sch": str(root), "items": SET})
    assert not answer["ok"] and answer["code"] == "sheet_tree_incomplete" and "gone.kicad_sch" in answer["reason"], answer
    assert _files(root) == before


def test_set_properties_says_why_a_sheet_of_an_unproven_list_is_not_taken(mcp, root):
    _list(root, "demo.kicad_sch", "top2.kicad_sch", stated=str(uuid.uuid4()))
    before = _files(root)
    answer = call(mcp, "set_properties", {"sch_path": str(root.parent / "top2.kicad_sch"), "root_sch": str(root), "items": SET})
    assert not answer["ok"] and answer["code"] == "parent_not_in_tree" and "uuid" in answer["reason"], answer
    assert _files(root) == before


# 3 -----------------------------------------------------------------------------------------------------------------------

def _propose(mcp, root: Path, reference: str = "R900") -> dict:
    variants = [{"name": "A", "symbols": [{"reference": reference, "fields": {"Value": "2k"}}]}]
    return call(mcp, "propose_assembly_variants", {"sch_path": str(root), "variants": variants})


def test_variants_of_a_part_on_a_further_sheet_are_refused_for_that_reason(mcp, root):
    answer = _propose(mcp, root)
    assert answer["code"] == "part_on_further_sheet" and "top2.kicad_sch" in answer["reason"], answer
    assert "revision_token" not in answer


def test_variants_of_a_part_on_the_root_are_still_proposed(mcp, root):
    assert "revision_token" in _propose(mcp, root, "R800")


def test_variants_are_refused_when_a_further_sheet_is_not_there(mcp, root):
    (root.parent / "top2.kicad_sch").unlink()
    answer = _propose(mcp, root)
    assert answer["code"] == "sheet_tree_incomplete" and "top2.kicad_sch" in answer["reason"], answer


# 4 -----------------------------------------------------------------------------------------------------------------------

def test_check_project_lists_a_further_sheet_and_groups_under_it(mcp, root):
    answer = call(mcp, "check_project", {"sch_path": str(root), "detail": True})
    assert answer["status"] == "ok", answer
    assert answer["top_level_sheets_read"] == ["top2.kicad_sch"]
    sheets = {s["sheet"]: s for s in answer["sheets"]}
    top = sheets["top2.kicad_sch"]
    assert {p["reference"] for p in top["connectivity"]["unconnected_pins"]} == {"R900"}, top
    assert top["erc"]["reported"] and top["erc"]["count"], top
    assert not any(answer["connectivity_unattributed"].values()) and not answer["erc_unmapped"], answer


def test_check_project_names_a_further_sheet_it_does_not_read(mcp, root):
    _list(root, "demo.kicad_sch", "top2.kicad_sch", stated=str(uuid.uuid4()))
    answer = call(mcp, "check_project", {"sch_path": str(root)})
    assert answer["status"] == "incomplete" and not answer["covered"] and not answer["no_findings"], answer
    assert "top2.kicad_sch" in answer["reason"] and answer["top_level_sheets_not_read"], answer


# 5 -----------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("tool", ["get_properties", "check_symbol_fields", "check_connectivity", "check_project"])
def test_a_root_listed_twice_is_not_clean(mcp, root, tool):
    _list(root, "demo.kicad_sch", "demo.kicad_sch")
    args = {"sch_path": str(root), **({"references": ["R800"]} if tool == "get_properties" else {})}
    answer = call(mcp, tool, args)
    assert answer["status"] == "incomplete" and "more than once" in json.dumps(answer), answer


def test_a_root_listed_twice_is_no_whole_project_for_kicad_cli(root):
    _list(root, "demo.kicad_sch", "demo.kicad_sch")
    assert "more than once" in whole_sheets.problem(root)


# 6 -----------------------------------------------------------------------------------------------------------------------

def test_floating_connections_name_no_part_of_a_sheet_kicad_does_not_load(mcp, root):
    """A list that does not name the root: KiCad reads the root alone."""
    top = root.parent / "top2.kicad_sch"
    _list(root, "top2.kicad_sch")  # first: a sheet the list still names beside the root is not written alone (issue 844)
    assert call(mcp, "set_symbol_flags", {"sch_path": str(top), "standalone": True, "allow_connectivity_change": True,
                                          "items": [{"reference": "R900", "on_board": False}]})["ok"]
    answer = call(mcp, "find_floating_connections", {"sch_path": str(root)})
    assert "R900" not in json.dumps(answer.get("parts_not_in_netlist", [])), answer
    assert answer["status"] == "incomplete" and "top2.kicad_sch" in json.dumps(answer["incomplete"]), answer


# one root ----------------------------------------------------------------------------------------------------------------

def test_a_list_that_names_the_one_root_changes_no_answer(mcp, root):
    """The root alone, listed or not: the same answers byte for byte."""
    (root.parent / "top2.kicad_sch").unlink()
    project = root.with_suffix(".kicad_pro")
    calls = [("check_project", {"sch_path": str(root)}), ("find_floating_connections", {"sch_path": str(root)}),
             ("set_properties", {"sch_path": str(root), "root_sch": str(root), "dry_run": True,
                                 "items": [{"reference": "R800", "set": {"MPN": "x"}}]}),
             ("propose_assembly_variants", {"sch_path": str(root), "variants": [{"name": "A", "symbols": [{"reference": "R900", "dnp": True}]}]}),
             ("fix_annotation", {"sch_path": str(root)})]

    def ask() -> list[str]:
        answers = []
        for tool, args in calls:
            answer = call(mcp, tool, args)
            answer.pop("backup_dir", None)
            answers.append(json.dumps(answer, sort_keys=True))
        return answers

    _list(root, "demo.kicad_sch")
    listed = ask()
    data = json.loads(project.read_bytes())
    del data["schematic"]["top_level_sheets"]
    write_layer.save_project(data, project)
    assert ask() == listed
    assert not any("top_level_sheets" in answer for answer in listed)


def test_variants_are_refused_when_an_unread_sheet_states_the_reference(mcp, root):
    _list(root, "demo.kicad_sch", "top2.kicad_sch", stated=str(uuid.uuid4()))
    answer = _propose(mcp, root)
    assert answer["code"] == "part_on_further_sheet" and "top2.kicad_sch" in answer["reason"], answer
    assert "not read" in answer["reason"] and "top_level_sheets list of demo.kicad_pro" in answer["reason"], answer
    assert "set these in KiCad" not in answer["reason"], answer
    assert "revision_token" in _propose(mcp, root, "R800")


def test_variants_of_a_reference_on_both_name_both_sheets(mcp, root):
    top = root.parent / "top2.kicad_sch"
    sheet = write_layer.load(top)  # no tool places a reference the project already holds
    symbol = sheet.find_children("symbol")[0]
    for entry in symbol.find("instances").find_all("reference"):
        write_layer.set_string(entry, 0, "R800")
    write_layer.save(sheet, top)
    answer = _propose(mcp, root, "R800")
    assert "R800 on demo.kicad_sch" in answer["reason"] and "R800 on top2.kicad_sch" in answer["reason"], answer


def test_fix_annotation_of_a_root_listed_twice_names_no_further_sheets(mcp, root):
    (root.parent / "top2.kicad_sch").unlink()
    _list(root, "demo.kicad_sch", "demo.kicad_sch")
    before = _files(root)
    answer = call(mcp, "fix_annotation", {"sch_path": str(root)})
    assert answer["status"] == "incomplete" and answer["error"] != "further_top_level_sheets", answer
    assert "more than once" in answer["reason"] and "has further top-level sheets" not in answer["reason"], answer
    assert _files(root) == before


def test_set_properties_refuses_beside_a_further_sheet_that_is_only_not_read(mcp, root):
    """A sheet kicad-cli loads and ``read_project`` does not read (a KiCad 6 symbol table): no other check refuses it."""
    third = write_layer.load(root.parent / "top2.kicad_sch")
    write_layer.set_string(third.find_children("uuid")[0], 0, str(uuid.uuid4()))
    third.children.append(SExp.list("symbol_instances"))
    write_layer.save(third, root.parent / "old.kicad_sch")
    _list(root, "demo.kicad_sch", "top2.kicad_sch", "old.kicad_sch")
    before = _files(root)
    answer = call(mcp, "set_properties", {"sch_path": str(root.parent / "top2.kicad_sch"), "root_sch": str(root), "items": SET})
    assert not answer["ok"] and answer["code"] == "sheet_tree_incomplete" and "symbol_instances" in answer["reason"], answer
    assert _files(root) == before


def test_check_project_is_incomplete_when_the_list_does_not_name_the_root(mcp, root, monkeypatch):
    """KiCad reads the root alone. The pin checks see the unread sheet too, so they are made clean here: the answer's own
    ``covered`` has to hold it."""
    monkeypatch.setattr(sheet_overlaps, "find_overlaps",
                        lambda _sheet, kinds, **_kw: {"status": "ok", "findings": [], "wiring_counts": {kind: 0 for kind in kinds}})
    _list(root, "top2.kicad_sch")
    answer = call(mcp, "check_project", {"sch_path": str(root), "checks": ["erc"]})
    assert not answer["checks_not_run"] and not answer["erc_unmapped"] and not answer["erc_unreported_paths"], answer
    assert answer["status"] == "incomplete" and not answer["covered"] and "top2.kicad_sch" in answer["reason"], answer


def test_variants_of_a_root_listed_twice_name_the_list_and_no_sheet(mcp, root):
    (root.parent / "top2.kicad_sch").unlink()
    _list(root, "demo.kicad_sch", "demo.kicad_sch")
    answer = _propose(mcp, root, "R800")
    assert answer["code"] == "sheet_tree_incomplete" and "top_level_sheets list" in answer["reason"], answer
    assert "demo.kicad_pro" in answer["reason"] and "Repair that sheet" not in answer["reason"], answer


# a child sheet below a further top-level sheet ----------------------------------------------------------------------------

@pytest.fixture(scope="module")
def child_template(template, tmp_path_factory) -> Path:
    """``template`` with child.kicad_sch (R901, field ``Manuf``) below top2.kicad_sch, built where top2 is a root."""
    folder, work = tmp_path_factory.mktemp("child") / "proj", tmp_path_factory.mktemp("top-as-root")
    copy_fixture(template, folder)
    make = make_tools()
    as_root = Path(project_toolset._project_create(str(work / "p"), "top2")["schematic_path"])
    shutil.copyfile(folder / "top2.kicad_sch", as_root)
    _ok(sheet_authoring.create_sheets(str(as_root), [{"file": "child.kicad_sch"}]))
    _ok(make["add_symbols"](str(as_root.parent / "child.kicad_sch"), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R901", "value": "1k", "properties": {"Manuf": "acme"}}]))
    added = make["add_sheet_symbols"](str(as_root), [{"file": "child.kicad_sch", "x": 101.6, "y": 101.6,
                                                      "pins": [{"name": "A", "direction": "passive"}]}])
    assert added.get("ok"), added
    for name in ("top2.kicad_sch", "child.kicad_sch"):
        shutil.copyfile(as_root.parent / name, folder / name)
    return folder


@pytest.fixture
def with_child(child_template, tmp_path) -> Path:
    copy_fixture(child_template, tmp_path / "proj")
    return tmp_path / "proj" / "demo.kicad_sch"


def test_set_properties_writes_a_child_below_a_further_top_level_sheet(mcp, with_child):
    child = with_child.parent / "child.kicad_sch"
    before = _files(with_child)
    answer = call(mcp, "set_properties", {"sch_path": str(child), "root_sch": str(with_child),
                                          "items": [{"reference": "R901", "set": {"Manuf": "other"}}]})
    assert answer["ok"] and answer["written"], answer
    after = _files(with_child)
    assert [name for name in before if before[name] != after[name]] == ["child.kicad_sch"]
    read = call(mcp, "get_properties", {"sch_path": str(with_child), "references": ["R901"], "properties": ["Manuf"]})
    assert "other" in json.dumps(read), read


def test_variants_of_a_part_on_a_child_below_a_further_sheet_name_that_child(mcp, with_child):
    answer = _propose(mcp, with_child, "R901")
    assert answer["code"] == "part_on_further_sheet" and "R901 on child.kicad_sch" in answer["reason"], answer


def test_check_project_groups_under_a_child_below_a_further_sheet(mcp, with_child):
    answer = call(mcp, "check_project", {"sch_path": str(with_child), "detail": True})
    assert answer["covered"], answer
    child = {s["sheet"]: s for s in answer["sheets"]}["child.kicad_sch"]
    assert {p["reference"] for p in child["connectivity"]["unconnected_pins"]} == {"R901"}, child
    assert child["erc"]["reported"] and child["erc"]["count"], child
    assert not any(answer["connectivity_unattributed"].values()) and not answer["erc_unmapped"], answer
