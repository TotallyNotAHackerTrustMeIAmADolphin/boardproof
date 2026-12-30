"""Issue 837: a tool whose answer is about the project reads the further top-level sheets too, or names them.

``two_tops`` (``test_census_whole``): demo.kicad_sch holds R800, top2.kicad_sch, a further top-level sheet of the project,
holds R900. Here R900 also has a footprint and a field ``Manuf``.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from boardproof import whole_sheets, write_layer
from boardproof.toolsets import project as project_toolset
from tests._helpers_837 import FOOTPRINT, call, server
from tests import test_census_whole as census
from tests._fixture_copy import copy_fixture
from tests.test_census_whole import _ok, _pins, make_tools

tools, two_tops_template = census.tools, census.two_tops_template  # its fixtures


def _second_sheet(folder: Path) -> Path:
    """A sheet like the template's top2.kicad_sch, whose R900 has a footprint and ``Manuf``, built as a project of its own."""
    tools = make_tools()
    sheet = Path(project_toolset._project_create(str(folder), "top2")["schematic_path"])
    _ok(tools["add_symbols"](str(sheet), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R900", "value": "1k",
                                           "footprint": FOOTPRINT, "properties": {"Manuf": "acme"}}]))
    x, y = _pins(tools, sheet, "R900")[0]
    _ok(tools["add_labels"](str(sheet), [{"kind": "global", "text": "NETX", "x": x, "y": y, "snap": False, "stub": False}]))
    return sheet


@pytest.fixture(scope="module")
def mcp():
    return server()


@pytest.fixture(scope="module")
def template(two_tops_template, tmp_path_factory) -> Path:
    folder = tmp_path_factory.mktemp("readers") / "proj"
    copy_fixture(two_tops_template, folder)
    shutil.copyfile(_second_sheet(tmp_path_factory.mktemp("second")), folder / "top2.kicad_sch")
    project = folder / "demo.kicad_pro"
    data = json.loads(project.read_bytes())  # the entry carries its sheet's own uuid, as KiCad writes it
    data["schematic"]["top_level_sheets"][1]["uuid"] = write_layer.load(folder / "top2.kicad_sch").find_children("uuid")[0].get_string(0)
    write_layer.save_project(data, project)
    return folder


@pytest.fixture
def root(template, tmp_path) -> Path:
    copy_fixture(template, tmp_path / "proj")
    return tmp_path / "proj" / "demo.kicad_sch"


def _args(tool: str, root: Path) -> dict:
    sheet, pcb = str(root), str(root.with_suffix(".kicad_pcb"))
    return {"check_symbol_fields": {"sch_path": sheet}, "get_properties": {"sch_path": sheet, "references": ["R900"]},
            "check_connectivity": {"sch_path": sheet}, "check_symbol_flag_parity": {"root_sch": sheet},
            "check_symbol_pins_vs_pads": {"sch_path": sheet, "pcb_path": pcb},
            "check_bom_against_lcsc": {"sch_path": sheet, "references": ["R900"]}, "project_open": {"path": str(root.parent)},
            "diff_schematic": {"before": sheet, "after": sheet}, "propose_rename_property": {"sch_path": sheet, "old_name": "Manuf", "new_name": "Maker"}}[tool]


READERS = ["check_symbol_fields", "get_properties", "check_connectivity", "check_symbol_flag_parity", "check_symbol_pins_vs_pads",
           "check_bom_against_lcsc", "project_open"]


@pytest.mark.parametrize("tool", READERS)
def test_a_part_on_a_further_top_level_sheet_is_read(mcp, root, tool):
    answer = call(mcp, tool, _args(tool, root))
    assert answer["top_level_sheets_read"] == ["top2.kicad_sch"], answer
    assert "R900" in json.dumps(answer), answer


@pytest.mark.parametrize("tool", [t for t in READERS if t != "check_connectivity"] + ["propose_rename_property"])
def test_a_further_sheet_that_is_not_there_is_named_and_nothing_is_clean(mcp, root, tool):
    (root.parent / "top2.kicad_sch").unlink()
    answer = call(mcp, tool, _args(tool, root))
    assert "top2.kicad_sch" in answer["reason"], answer
    assert answer["status"] == "incomplete" and not answer.get("ok") and not answer.get("no_gaps") and not answer.get("all_found"), answer


def test_connectivity_of_a_missing_further_sheet_is_no_verdict(mcp, root):
    (root.parent / "top2.kicad_sch").unlink()
    answer = call(mcp, "check_connectivity", _args("check_connectivity", root))
    assert answer["status"] == "incomplete" and "top2.kicad_sch" in answer["reason"], answer


@pytest.mark.parametrize("broken", ["symlink", "bad_project_file", "kicad6_table"])
def test_what_read_project_cannot_read_is_named(root, tmp_path, broken):
    from boardproof import sheet_tree

    top = root.parent / "top2.kicad_sch"
    if broken == "symlink":
        top.rename(tmp_path / "away.kicad_sch")
        top.symlink_to(tmp_path / "away.kicad_sch")
    elif broken == "bad_project_file":
        write_layer.save_project({"schematic": {"top_level_sheets": [{}]}}, root.with_suffix(".kicad_pro"))
    else:
        sheet = write_layer.load(top)
        sheet.append(write_layer.SExp.list("symbol_instances"))
        write_layer.save(sheet, top, verify=lambda _temp: None)
    project = whole_sheets.read_project(sheet_tree.walk(root))
    assert project.not_read and not project.read, project


def test_a_diff_sees_a_value_changed_on_a_further_sheet(mcp, root, tmp_path):
    copy_fixture(root.parent, tmp_path / "after")
    top = tmp_path / "after" / "top2.kicad_sch"
    sheet = write_layer.load(top)
    value = next(p for p in sheet.find_children("symbol")[0].find_children("property") if p.get_string(0) == "Value")
    write_layer.set_string(value, 1, "2k")
    write_layer.save(sheet, top)
    answer = call(mcp, "diff_schematic", {"before": str(root), "after": str(tmp_path / "after" / "demo.kicad_sch")})
    assert answer["no_symbol_or_net_differences"] is False and "R900" in json.dumps(answer["sheets"]), answer


def test_a_diff_with_an_unread_further_sheet_compares_nothing(mcp, root, tmp_path):
    copy_fixture(root.parent, tmp_path / "after")
    (tmp_path / "after" / "top2.kicad_sch").unlink()
    answer = call(mcp, "diff_schematic", {"before": str(root), "after": str(tmp_path / "after" / "demo.kicad_sch")})
    assert answer["compared"] is False and answer["no_symbol_or_net_differences"] is False and "top2.kicad_sch" in answer["reason"], answer


def test_a_rename_reaches_the_further_sheet(mcp, root):
    proposal = call(mcp, "propose_rename_property", _args("propose_rename_property", root))
    assert proposal["ok"] and [s["sheet"] for s in proposal["sheets"]] == ["top2.kicad_sch"], proposal
    done = call(mcp, "confirm_rename_property", {"sch_path": str(root), "revision_token": proposal["revision_token"]})
    assert done["ok"] and done["written_sheets"] == ["top2.kicad_sch"], done
    text = (root.parent / "top2.kicad_sch").read_text(encoding="utf-8")
    assert '"Maker"' in text and '"Manuf"' not in text


def test_several_project_files_in_a_folder_are_named(mcp, root):
    shutil.copyfile(root.with_suffix(".kicad_pro"), root.parent / "zz.kicad_pro")
    answer = call(mcp, "project_open", {"path": str(root.parent)})
    assert answer["project_files"] == ["demo.kicad_pro", "zz.kicad_pro"] and "demo.kicad_pro was opened" in answer["project_files_note"], answer


def test_a_project_without_a_root_sheet_does_not_leave_its_top_sheets_unsaid(mcp, root):
    root.rename(root.with_name("first.kicad_sch"))
    answer = call(mcp, "project_open", {"path": str(root.parent)})
    assert answer["status"] == "incomplete" and "top2.kicad_sch" in answer["reason"], answer


NEW_KEYS = ("top_level_sheets", "project_files")


@pytest.mark.parametrize("tool", [*READERS, "diff_schematic", "propose_rename_property"])
def test_a_project_with_one_root_gets_the_answer_it_got(mcp, tmp_path, tools, monkeypatch, tool):
    """No new key, and the same answer as with the question not asked at all."""
    made = json.loads(json.dumps(call(mcp, "project_create", {"directory": str(tmp_path / "one"), "name": "demo"})))
    one = Path(made["schematic_path"])
    _ok(tools["add_symbols"](str(one), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R900", "value": "1k",
                                         "footprint": FOOTPRINT, "properties": {"Manuf": "acme"}}]))
    args = _args(tool, one)
    if tool == "diff_schematic":
        copy_fixture(one.parent, tmp_path / "other")
        args = {"before": str(one), "after": str(tmp_path / "other" / "demo.kicad_sch")}
    now = call(mcp, tool, args)
    assert not any(key.startswith(NEW_KEYS) for key in _keys(now)), now
    monkeypatch.setattr(whole_sheets, "read_project", lambda tree: whole_sheets.Project(tree))
    assert _stable(call(mcp, tool, args)) == _stable(now)


def _keys(value) -> list[str]:
    if isinstance(value, dict):
        return [*value, *(k for v in value.values() for k in _keys(v))]
    return [k for v in value for k in _keys(v)] if isinstance(value, list) else []


def _stable(answer: dict) -> str:
    return json.dumps({k: v for k, v in answer.items() if k != "revision_token"}, sort_keys=True)


def test_the_hint_of_an_unresolved_library_finds_a_copy_on_a_further_sheet(root):
    from boardproof import symbol_libs

    assert "top2.kicad_sch" in symbol_libs.embedded_hint(root, ["Device:R"])


def test_a_rename_refuses_by_name_a_further_sheet_kicad_loads_and_this_reader_does_not(mcp, root):
    sheet = write_layer.load(root.parent / "top2.kicad_sch")
    sheet.append(write_layer.SExp.list("symbol_instances"))
    write_layer.save(sheet, root.parent / "top2.kicad_sch", verify=lambda _temp: None)
    answer = call(mcp, "propose_rename_property", _args("propose_rename_property", root))
    assert answer["code"] == "top_level_sheet_not_read" and "top2.kicad_sch" in answer["reason"], answer
