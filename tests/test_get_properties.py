"""get_properties (GitHub issue 122): read chosen properties of selected or all placed symbols in one call.

Companion of set_properties and check_symbol_fields; it reuses the fixture of tests/test_check_symbol_fields.py
(R1 root sheet with empty Footprint and Datasheet, R10 Connectors sheet complete, R20 MCU sheet without LCSC;
R30 DNP, R31 off board, #PWR01 power, R32 "Lcsc" in the wrong case, R33 LCSC blank, R34 complete), built only
through the tools and the write layer.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from boardproof import write_layer
from tests import test_check_symbol_fields as _check
from tests import test_sheet_pins as _base
from tests.test_check_symbol_fields import _sym, _uuid
from tests.test_sheet_pins import _bytes
from tests._fixture_copy import copy_fixture

pytestmark = pytest.mark.usefixtures("empty_kicad_config_module")  # issue 623


@pytest.fixture(scope="module")
def _template(tmp_path_factory) -> Path:
    """The fixture project of tests/test_check_symbol_fields.py, built once per module (its tool calls run kicad-cli); every test gets a copy."""
    return _check.build_template(tmp_path_factory)


@pytest.fixture
def project(_template, tmp_path) -> Path:

    copy_fixture(_template.parent, tmp_path / "proj")
    return tmp_path / "proj" / _template.name


@pytest.fixture
def tools() -> dict:
    return _base._tools()


def _rows(result: dict) -> dict[tuple[str, str], dict]:
    return {(e["sheet"], s["reference"]): s for e in result["sheets"] for s in e["symbols"]}


def _by_ref(result: dict) -> dict[str, dict]:
    return {ref: row for (_sheet, ref), row in _rows(result).items()}


def test_selection_by_uuids_and_the_union_with_references(project, tools) -> None:
    uuid = _uuid(project, "R33")
    by_uuid = tools["get_properties"](str(project), uuids=[uuid.upper()])
    assert by_uuid["selected_by"] == "uuids" and list(_by_ref(by_uuid)) == ["R33"]
    assert by_uuid["not_found"] == {"references": [], "uuids": []} and by_uuid["all_found"] is True  # issue 180: an upper-case uuid is found
    both = tools["get_properties"](str(project), references=["R10"], uuids=[uuid])
    assert both["selected_by"] == "references and uuids" and sorted(_by_ref(both)) == ["R10", "R33"]


def _use_mcu_twice(project: Path) -> None:
    """The MCU sheet used a second time; its R20 carries the reference R21 in that use (as in tests/test_check_symbol_fields.py)."""
    tree = write_layer.load(project)
    mcu = next(s for s in tree.find_children("sheet") if any(p.get_string(0) == "Sheetname" and p.get_string(1) == "MCU" for p in s.find_children("property")))
    twin = copy.deepcopy(mcu)
    write_layer.set_string(twin.find_children("uuid")[0], 0, "11111111-2222-4333-8444-555555555555")
    for prop in twin.find_children("property"):
        if prop.get_string(0) == "Sheetname":
            write_layer.set_string(prop, 1, "MCU2")
    for at in twin.find_children("at"):
        write_layer.set_number(at, 1, 160.02)
    tree.children.insert(tree.children.index(mcu) + 1, twin)
    twin_path = "/" + tree.find_children("uuid")[0].get_string(0) + "/11111111-2222-4333-8444-555555555555"
    write_layer.save(tree, project)
    child = project.parent / "mcu.kicad_sch"
    ctree, sym = _sym(child, "R20")
    project_node = sym.find_children("instances")[0].find_children("project")[0]
    second = copy.deepcopy(project_node.find_children("path")[0])
    write_layer.set_string(second, 0, twin_path)
    write_layer.set_string(second.find_children("reference")[0], 0, "R21")
    project_node.children.append(second)
    write_layer.save(ctree, child)


def test_missing_file_incomplete_tree_and_unreached_sheet_are_refused(project, tools) -> None:
    assert tools["get_properties"](str(project.parent / "nope.kicad_sch"))["code"] == "file_not_found"
    stray = project.parent / "stray.kicad_sch"
    write_layer.save(write_layer.load(project.parent / "mcu.kicad_sch"), stray)
    result = tools["get_properties"](str(stray), root_sch=str(project))
    assert result["ok"] is False and result["code"] == "parent_not_in_tree", result
    stray.unlink()
    (project.parent / "mcu.kicad_sch").unlink()
    result = tools["get_properties"](str(project))
    assert result["ok"] is False and result["code"] == "sheet_tree_incomplete", result


def test_it_writes_nothing(project, tools) -> None:
    before = _bytes(project.parent)
    stamps = {p: p.stat().st_mtime_ns for p in project.parent.iterdir()}
    tools["get_properties"](str(project))
    tools["get_properties"](str(project), references=["R1"], properties=["MPN"])
    tools["get_properties"](str(project.parent / "mcu.kicad_sch"), root_sch=str(project))
    assert _bytes(project.parent) == before
    assert {p: p.stat().st_mtime_ns for p in project.parent.iterdir()} == stamps


def test_the_skill_and_the_tool_text_use_the_same_words_the_same_words() -> None:
    repo = Path(__file__).resolve().parents[1]
    skill = " ".join((repo / ".claude" / "skills" / "kicad-schematic" / "SKILL.md").read_text(encoding="utf-8").split())
    for phrase in ("`get_properties` (read-only, no lock;", "`references`, `uuids` and `properties`", "default Value, Footprint, Datasheet, Description and LCSC", "under `absent`"):
        assert phrase in skill, phrase
