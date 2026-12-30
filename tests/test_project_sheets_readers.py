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
from tests._hermetic_git import apply_hermetic_env, run_git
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
            "check_connectivity": {"sch_path": sheet}, "find_overlaps": {"sch_path": sheet}, "check_symbol_flag_parity": {"root_sch": sheet},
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


@pytest.mark.parametrize("tool", [t for t in READERS if t != "check_connectivity"] + ["propose_rename_property", "find_overlaps"])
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


@pytest.mark.parametrize("tool", [*READERS, "diff_schematic", "propose_rename_property", "find_overlaps"])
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


def _netclass(root: Path, pattern: str) -> None:
    data = json.loads(root.with_suffix(".kicad_pro").read_bytes())
    data.setdefault("net_settings", {})["netclass_patterns"] = [{"netclass": "Fast", "pattern": pattern}]
    write_layer.save_project(data, root.with_suffix(".kicad_pro"))


def _label_on_pin_2(sheet: Path, ref: str, text: str) -> None:
    tools = make_tools()
    x, y = _pins(tools, sheet, ref)[1]
    _ok(tools["add_labels"](str(sheet), [{"kind": "label", "text": text, "x": x, "y": y, "snap": False, "stub": False}]))


def test_a_rename_does_not_count_a_further_sheet_twice(mcp, root):
    """The net-class comparison of a rename gets the joined tree, and ``project_trees`` walks the further sheets itself."""
    _set_fields = {"reference": "R800", "set": {"Manuf": "acme"}}
    _ok(make_tools()["set_properties"](str(root), [_set_fields], root_sch=str(root)))
    _label_on_pin_2(root, "R800", "N_${R800:Manuf}")
    _netclass(root, "NETX")
    proposal = call(mcp, "propose_rename_property", _args("propose_rename_property", root))
    assert proposal["ok"], proposal
    done = call(mcp, "confirm_rename_property", {"sch_path": str(root), "revision_token": proposal["revision_token"]})
    assert done["ok"], done


def test_a_class_lost_by_a_rename_on_a_further_sheet_is_told(mcp, root, tmp_path):
    sheet = _second_sheet(tmp_path / "labelled")
    _label_on_pin_2(sheet, "R900", "N_${R900:Manuf}")
    shutil.copyfile(sheet, root.parent / "top2.kicad_sch")
    project = root.with_suffix(".kicad_pro")
    data = json.loads(project.read_bytes())
    data["schematic"]["top_level_sheets"][1]["uuid"] = write_layer.load(sheet).find_children("uuid")[0].get_string(0)
    write_layer.save_project(data, project)
    _netclass(root, "*N_acme")
    proposal = call(mcp, "propose_rename_property", _args("propose_rename_property", root))
    token = proposal.get("revision_token")
    answer = call(mcp, "confirm_rename_property", {"sch_path": str(root), "revision_token": token}) if token else proposal
    assert answer["code"] == "net_rule_orphaned", answer


def test_a_further_sheet_under_another_uuid_than_its_own_is_not_read(mcp, root):
    """kicad-cli takes the instance paths of a further top-level sheet from the project file's uuid."""
    project = root.with_suffix(".kicad_pro")
    data = json.loads(project.read_bytes())
    data["schematic"]["top_level_sheets"][1]["uuid"] = "12345678-1234-1234-1234-123456789012"
    write_layer.save_project(data, project)
    answer = call(mcp, "get_properties", {"sch_path": str(root)})
    assert answer["status"] == "incomplete" and "uuid" in answer["reason"] and not answer["all_found"], answer


def test_properties_of_a_project_with_an_unread_sheet_are_not_all_found(mcp, root):
    (root.parent / "top2.kicad_sch").unlink()
    answer = call(mcp, "get_properties", {"sch_path": str(root), "references": ["R800"]})
    assert not answer["not_found"]["references"] and answer["all_found"] is False, answer


def test_the_netlist_check_of_a_further_sheet_reaches_the_answer(mcp, root, monkeypatch):
    from kicad_tools.cli import sch_find_unconnected as engine

    real = engine.analyze_schematic

    def analyze(schematic, **kwargs):
        unconnected, issues, missing = real(schematic, **kwargs)
        if kwargs.get("root_path") and Path(kwargs["root_path"]).name == "top2.kicad_sch":
            missing = [engine.MissingFromNetlist(reference="R900", pin_number="1", pin_name="", pin_type="passive",
                                                 symbol_value="1k", lib_id="Device:R", position=(0.0, 0.0), sheet="")]
        return unconnected, issues, missing

    monkeypatch.setattr(engine, "analyze_schematic", analyze)
    answer = call(mcp, "check_connectivity", _args("check_connectivity", root))
    assert [(m["reference"], m["sheet"]) for m in answer["missing_from_netlist"]] == [("R900", "top2.kicad_sch")], answer


def test_the_confirm_of_a_rename_locks_the_further_sheet(mcp, root, monkeypatch):
    locked = []
    real = write_layer.path_lock

    def lock(paths):
        locked.append([Path(p).name for p in (paths if isinstance(paths, list) else [paths])])
        return real(paths)

    proposal = call(mcp, "propose_rename_property", _args("propose_rename_property", root))
    monkeypatch.setattr(write_layer, "path_lock", lock)
    assert call(mcp, "confirm_rename_property", {"sch_path": str(root), "revision_token": proposal["revision_token"]})["ok"]
    assert any({"demo.kicad_sch", "top2.kicad_sch"} <= set(names) for names in locked), locked


def test_a_further_sheet_beside_a_linked_root_is_not_read(root, tmp_path):
    from boardproof import sheet_tree

    (tmp_path / "away").mkdir()
    root.rename(tmp_path / "away" / root.name)
    root.symlink_to(tmp_path / "away" / root.name)
    project = whole_sheets.read_project(sheet_tree.walk(root))
    assert not project.read and "folder of the root" in project.not_read[0], project


def test_a_diff_of_a_revision_without_the_project_file_does_not_pass_over_the_further_sheet(mcp, root, monkeypatch):
    apply_hermetic_env(monkeypatch, identity=True)
    run_git("init", "-q", cwd=root.parent)
    run_git("add", "demo.kicad_sch", cwd=root.parent)
    run_git("commit", "-q", "-m", "one", cwd=root.parent)
    answer = call(mcp, "diff_schematic", {"before": str(root), "before_revision": "HEAD"})
    assert answer["compared"] is False and "project file" in answer["reason"], answer


def test_a_revision_without_a_project_file_is_not_ok(mcp, tmp_path, monkeypatch):
    made = call(mcp, "project_create", {"directory": str(tmp_path / "one"), "name": "demo"})
    one = Path(made["schematic_path"])
    apply_hermetic_env(monkeypatch, identity=True)
    run_git("init", "-q", cwd=one.parent)
    run_git("add", "demo.kicad_sch", cwd=one.parent)
    run_git("commit", "-q", "-m", "one", cwd=one.parent)
    answer = call(mcp, "diff_schematic", {"before": str(one), "before_revision": "HEAD"})
    assert (answer["status"], answer["ok"], answer["no_symbol_or_net_differences"]) == ("incomplete", False, False), answer
    assert "not known which further top-level sheets" in answer["reason"], answer


def test_fix_annotation_refuses_a_project_with_further_sheets(mcp, root):
    before = {p.name: p.read_bytes() for p in root.parent.glob("*.kicad_sch")}
    answer = call(mcp, "fix_annotation", {"sch_path": str(root)})
    assert answer["status"] == "incomplete" and "top2.kicad_sch" in answer["reason"], answer
    assert {p.name: p.read_bytes() for p in root.parent.glob("*.kicad_sch")} == before


def test_a_root_under_another_uuid_than_its_own_is_named(mcp, root):
    project = root.with_suffix(".kicad_pro")
    data = json.loads(project.read_bytes())
    data["schematic"]["top_level_sheets"][0]["uuid"] = "12345678-1234-1234-1234-123456789012"
    write_layer.save_project(data, project)
    answer = call(mcp, "get_properties", {"sch_path": str(root)})
    assert answer["status"] == "incomplete" and "demo.kicad_sch: " in answer["reason"], answer


def test_find_overlaps_reads_the_further_sheet(mcp, root):
    answer = call(mcp, "find_overlaps", {"sch_path": str(root)})
    assert answer["sheets_read"] == 2 and answer["top_level_sheets_read"] == ["top2.kicad_sch"], answer


def _entries(root: Path, change) -> None:
    data = json.loads(root.with_suffix(".kicad_pro").read_bytes())
    data["schematic"]["top_level_sheets"] = change(data["schematic"]["top_level_sheets"])
    write_layer.save_project(data, root.with_suffix(".kicad_pro"))


_OTHER = "12345678-1234-1234-1234-123456789012"
_NIL = "00000000-0000-0000-0000-000000000000"


@pytest.mark.parametrize("change", [lambda e: [e[0], {**e[1], "uuid": _OTHER}, e[1]], lambda e: [e[1]]],
                         ids=["listed_twice", "root_not_listed"])
def test_a_list_not_in_the_proven_form_has_no_further_sheet_read(mcp, root, change):
    _entries(root, change)
    answer = call(mcp, "get_properties", {"sch_path": str(root)})
    assert answer["status"] == "incomplete" and "top2.kicad_sch: " in answer["reason"], answer
    assert "R900" not in json.dumps(answer["sheets"]), answer


def test_an_all_zero_uuid_means_the_sheets_own(mcp, root):
    _entries(root, lambda e: [{**e[0], "uuid": _NIL}, e[1]])
    answer = call(mcp, "get_properties", {"sch_path": str(root)})
    assert answer["status"] == "ok" and answer["top_level_sheets_read"] == ["top2.kicad_sch"], answer


def test_fix_annotation_refuses_a_project_whose_further_sheets_are_not_read(mcp, root):
    _entries(root, lambda e: [e[1]])
    before = {p.name: p.read_bytes() for p in root.parent.glob("*.kicad_sch")}
    answer = call(mcp, "fix_annotation", {"sch_path": str(root)})
    assert answer["error"] == "further_top_level_sheets", answer
    assert {p.name: p.read_bytes() for p in root.parent.glob("*.kicad_sch")} == before
