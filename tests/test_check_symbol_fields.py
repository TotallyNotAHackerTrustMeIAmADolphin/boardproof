"""check_symbol_fields (GitHub issue 163): empty Footprint, missing LCSC and empty or "~" Datasheet.

Reproduction of the need: neither ``check_connectivity`` nor ERC reports these, so a sheet that is
wired and ERC-clean still gives an incomplete BOM. Fixture (``root`` of tests/test_sheet_pins.py plus
the cases below, built only through the tools and the write layer): R1 on the root sheet (add_symbols
leaves Footprint empty and Datasheet "~"), R10 (Connectors sheet) complete, R20 (MCU sheet) without LCSC.
Root sheet extras: R30 (DNP), R31 (off board), #PWR01 (power), R32 ("Lcsc" in the wrong case), R33
(LCSC blank), R34 (all three fields real).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import field_check, kicad_cli, write_layer
from tests import test_sheet_pins as _base
from tests._fixture_copy import copy_fixture

pytestmark = pytest.mark.usefixtures("empty_kicad_config_module")  # issue 623

root = _base.root
tools = _base.tools

FULL = {"Footprint": "Resistor_SMD:R_0603_1608Metric", "LCSC": "C25804", "Datasheet": "https://example.invalid/r.pdf"}


def _sym(path: Path, ref: str):
    tree = write_layer.load(path)
    for s in tree.find_children("symbol"):
        if s.find_children("lib_id") and s.find_children("property")[0].get_string(1) == ref:
            return tree, s
    raise AssertionError(ref)


def _uuid(path: Path, ref: str) -> str:
    return _sym(path, ref)[1].find_children("uuid")[0].get_string(0)


@pytest.fixture(scope="module")
def _template(tmp_path_factory) -> Path:
    return build_template(tmp_path_factory)


@pytest.fixture
def project(_template, tmp_path) -> Path:
    copy_fixture(_template.parent, tmp_path / "proj")
    return tmp_path / "proj" / _template.name


def build_template(tmp_path_factory) -> Path:
    """The fixture project built once by a module-scoped fixture of any test module (its tool calls run kicad-cli)."""
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")
    tools = _base._tools()
    return build_project(_base.build_root(tmp_path_factory.mktemp("template"), tools), tools)


def build_project(root, tools) -> Path:
    folder = root.parent
    def r(ref, x, y):
        return {"lib_id": "Device:R", "x": x, "y": y, "ref": ref, "value": "1k"}

    placed = tools["add_symbols"](str(root), [
        {**r("R30", 76.2, 60.96), "dnp": True}, r("R31", 88.9, 60.96), r("R32", 76.2, 76.2), r("R33", 88.9, 76.2), r("R34", 63.5, 76.2),
        {"lib_id": "power:GND", "x": 63.5, "y": 90, "ref": "#PWR01", "value": "GND"}])
    assert placed["status"] == "ok", placed
    done = tools["set_properties"](str(root), [
        {"reference": "R32", "set": {"Lcsc": "C1", "Footprint": FULL["Footprint"], "Datasheet": FULL["Datasheet"]}},
        {"reference": "R33", "set": {"LCSC": "   ", "Footprint": FULL["Footprint"], "Datasheet": FULL["Datasheet"]}},
        {"reference": "R34", "set": FULL}])
    assert done["status"] == "ok", done
    for ref, fields in (("R10", FULL), ("R20", {k: v for k, v in FULL.items() if k != "LCSC"})):
        child = folder / ("connectors.kicad_sch" if ref == "R10" else "mcu.kicad_sch")
        assert tools["set_properties"](str(child), [{"reference": ref, "set": fields}], root_sch=str(root))["status"] == "ok"
    tree, off = _sym(root, "R31")
    write_layer.set_symbol(off.find_children("on_board")[0], 0, "no")
    write_layer.save(tree, root)
    return root


def _gaps(result: dict) -> dict[str, dict[str, str]]:
    return {s["reference"]: {g["field"]: g["problem"] for g in s["gaps"]} for e in result["sheets"] for s in e["symbols"]}


@pytest.mark.parametrize("value, problem", [(" \t", "blank")])
def test_problem_classes(value: str, problem: str | None) -> None:
    assert field_check._problem(value) == problem
    assert field_check._problem(None) == "missing"


@pytest.mark.parametrize("bad", [["LCSC", "LCSC"]])
def test_invalid_required_fields_are_refused(project, tools, bad) -> None:
    result = tools["check_symbol_fields"](str(project), bad)
    assert result["ok"] is False and result["code"] == "invalid_spec", result


def test_missing_file_and_incomplete_tree_are_refused(project, tools) -> None:
    assert tools["check_symbol_fields"](str(project.parent / "nope.kicad_sch"))["code"] == "file_not_found"
    (project.parent / "mcu.kicad_sch").unlink()
    result = tools["check_symbol_fields"](str(project))
    assert result["ok"] is False and result["code"] == "sheet_tree_incomplete", result


# ---- issues 166 and 169 (issue 184): file version, folded names, units, includes ----------------------------

def test_the_tilde_cause_of_an_edit_mismatch_depends_on_the_file_version() -> None:
    from boardproof import sheet_editing

    assert sheet_editing._cause("Datasheet", "~", "", 20231120) == "tilde"
    assert sheet_editing._cause("Datasheet", "~", "", 20260306) == "elsewhere"
    assert sheet_editing._cause("Datasheet", "~", "", 20250318) == "elsewhere"
    assert sheet_editing._cause("Datasheet", "~", None, 20250317) == "tilde"
    assert "20250318" in sheet_editing._CAUSES["tilde"]


def _rename(project: Path, ref: str, old: str, new: str, value: str | None = None) -> None:
    tree, node = _sym(project, ref)
    prop = next(p for p in node.find_children("property") if p.get_string(0) == old)
    write_layer.set_string(prop, 0, new)
    if value is not None:
        write_layer.set_string(prop, 1, value)
    write_layer.save(tree, project)


def test_a_lowercase_footprint_property_is_the_footprint_field_as_kicad_folds_it(project, tools) -> None:
    _rename(project, "R34", "Footprint", "footprint")
    result = tools["check_symbol_fields"](str(project))
    assert "R34" not in _gaps(result)  # present: the netlist carries it as Footprint
    entry = next(e for e in result["sheets"] if e["sheet"] == project.name)
    (folded,) = [f for f in entry["folded"] if f["reference"] == "R34"]
    assert folded["field"] == "Footprint" and folded["property"] == "footprint" and folded["value"] == FULL["Footprint"]
    assert result["folded_count"] == 1
    # an empty folded value is still a gap, named by the property it sits in
    _rename(project, "R34", "footprint", "footprint", "")
    gap = next(s for e in tools["check_symbol_fields"](str(project))["sheets"] for s in e["symbols"] if s["reference"] == "R34")["gaps"][0]
    assert gap == {"field": "Footprint", "problem": "empty", "value": "", "property": "footprint"}


def test_dnp_and_off_board_symbols_are_checked_when_asked_and_marked(project, tools) -> None:
    result = tools["check_symbol_fields"](str(project), include=["dnp", "off_board"])
    assert result["skipped_counts"]["dnp"] == 0 and result["skipped_counts"]["off_board"] == 0 and result["skipped_counts"]["power"] == 1
    rows = {s["reference"]: s for e in result["sheets"] for s in e["symbols"]}
    assert rows["R30"]["flags"] == ["dnp"] and rows["R31"]["flags"] == ["off_board"]
    assert rows["R30"]["gaps"] and rows["R31"]["gaps"]
    assert result["checked"] == 8 and result["placed_symbols"] == 9
    only_dnp = tools["check_symbol_fields"](str(project), include=["dnp"])
    assert only_dnp["skipped_counts"]["dnp"] == 0 and only_dnp["skipped_counts"]["off_board"] == 1
    default = tools["check_symbol_fields"](str(project))
    assert default["skipped_counts"]["dnp"] == 1 and all("flags" not in s for e in default["sheets"] for s in e["symbols"])


# ---- review of 0475dac (issue 184): B1 include wording, B2 unknown version, B3 boundary, multi-unit sentence ----

def test_an_unknown_version_claims_nothing_about_the_tilde() -> None:
    from boardproof import sheet_editing

    assert sheet_editing._cause("Datasheet", "~", "", None) == "elsewhere"
    assert sheet_editing._cause("Datasheet", "~", "", 20231120) == "tilde"


def test_an_unparsable_version_is_an_unknown_version_not_a_crash(project) -> None:
    """In memory: the write layer refuses to save a sheet that kicad-cli cannot load, so the reader helpers are called on the parsed tree."""
    from boardproof import field_check, sheet_editing

    tree = write_layer.load(project)
    assert sheet_editing._root_version(tree) == field_check._file_version(tree) == 20231120
    write_layer.set_string(tree.find_children("version")[0], 0, "abc")
    assert sheet_editing._root_version(tree) is None and field_check._file_version(tree) is None
    tree.find_children("version")[0].children.clear()
    assert sheet_editing._root_version(tree) is None
