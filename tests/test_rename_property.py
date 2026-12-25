"""Field-name alias variants (issue 407): the readers report them per known group, and
propose_rename_property / confirm_rename_property rename a field over every sheet and the lib_symbols copies.

Uses the fixture of tests/test_check_symbol_fields.py (R10 on connectors.kicad_sch carries LCSC; R20 on
mcu.kicad_sch has none), edited only through the tools and the write layer.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import field_check, write_layer
from tests import test_check_symbol_fields as _check
from tests import test_sheet_pins as _base
from tests._fixture_copy import copy_fixture


@pytest.fixture(scope="module")
def _template(tmp_path_factory) -> Path:
    return _check.build_template(tmp_path_factory)


@pytest.fixture
def project(_template, tmp_path) -> Path:
    copy_fixture(_template.parent, tmp_path / "proj")
    return tmp_path / "proj" / _template.name


@pytest.fixture
def tools() -> dict:
    return _base._tools()


def _set(tools, project: Path, sheet: str, ref: str, props: dict) -> None:
    result = tools["set_properties"](str(project.parent / sheet), [{"reference": ref, "set": props}], root_sch=str(project))
    assert result["ok"] is True, result


def _names_everywhere(project: Path) -> list[str]:
    """Every property name on every sheet file of the project, placed symbols and lib_symbols entries, raw."""
    names = []
    for file in project.parent.glob("*.kicad_sch"):
        root = write_layer.load(file)
        for sym in root.find_children("symbol"):
            names += [p.get_string(0) for p in sym.find_children("property")]
        for table in root.find_children("lib_symbols"):
            for entry in table.find_children("symbol"):
                names += [p.get_string(0) for p in entry.find_children("property")]
    return names


def test_readers_report_an_alias_group_once_with_who_uses_which_name(project, tools) -> None:
    _set(tools, project, "mcu.kicad_sch", "R20", {"LCSC Part": "C1"})
    for result in (tools["check_symbol_fields"](str(project), detail=True), tools["get_properties"](str(project))):
        assert result["ok"] is True, result
        groups = result["alias_variants"]
        assert [g["group"] for g in groups] == [list(field_check.LCSC_ALIASES)]
        assert groups[0]["names"]["LCSC Part"] == ["R20"]
        assert "R10" in groups[0]["names"]["LCSC"]


def _sheet_bytes(project: Path) -> dict[str, bytes]:
    return {f.name: f.read_bytes() for f in project.parent.glob("*.kicad_sch")}


def test_rename_refuses_a_part_with_both_names_and_different_values(project, tools) -> None:
    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo", "Manufacturer": "Vishay"})
    result = tools["propose_rename_property"](str(project), "MFR", "Manufacturer")
    assert result["ok"] is False and result["code"] == "conflicting_values", result
    assert result["conflicts"][0]["reference"] == "R20"


def test_the_no_old_name_check_fires_on_a_staged_tree_that_still_has_the_old_name(project, tools, monkeypatch) -> None:
    from boardproof import property_rename

    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo"})
    proposal = tools["propose_rename_property"](str(project), "MFR", "Manufacturer")
    before = (project.parent / "mcu.kicad_sch").read_bytes()
    monkeypatch.setattr(property_rename.write_layer, "set_string", lambda *a: None)  # a rename that renames nothing
    result = tools["confirm_rename_property"](str(project), proposal["revision_token"])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["written"] is False, result
    assert (project.parent / "mcu.kicad_sch").read_bytes() == before


def test_a_failure_on_the_second_sheet_restores_the_first(project, tools, monkeypatch) -> None:
    from boardproof import property_rename

    _set(tools, project, "mcu.kicad_sch", "R20", {"MFR": "Yageo"})
    _set(tools, project, "connectors.kicad_sch", "R10", {"MFR": "Vishay"})
    proposal = tools["propose_rename_property"](str(project), "MFR", "Manufacturer")
    real, calls = property_rename.write_layer.save, []

    def save(root, path, **kw):
        calls.append(path)
        if len(calls) == 2:
            raise property_rename.SheetAuthoringError("write_not_verified", "injected failure")
        return real(root, path, **kw)

    monkeypatch.setattr(property_rename.write_layer, "save", save)
    result = tools["confirm_rename_property"](str(project), proposal["revision_token"])
    assert result["ok"] is False and result["written"] is False, result
    assert _names_everywhere(project).count("MFR") == 2
