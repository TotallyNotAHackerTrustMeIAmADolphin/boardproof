"""Issue 930: after a part exchange a second order-number field can still name the old part. Nothing may pick one
in silence: the export writes no BOM, the BOM check says it, and every tool that writes the fields says it first."""

from __future__ import annotations

import csv
import shutil
from pathlib import Path

import pytest

from boardproof import assembly_variants, bom_lcsc, field_check, write_layer
from boardproof.toolsets import manufacturing
from boardproof.toolsets import project as project_toolset
from tests import rename_fixture
from tests import test_check_symbol_fields as _check
from tests import test_sheet_pins as _base
from tests._fixture_copy import copy_fixture

GOLDEN = Path(__file__).parent / "fixtures" / "golden_attiny1616_board"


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


def _set(tools, project: Path, ref: str, fields: dict) -> dict:
    sheet = {"R10": "connectors.kicad_sch", "R20": "mcu.kicad_sch"}[ref]
    done = tools["set_properties"](str(project.parent / sheet), [{"reference": ref, "set": fields}], root_sch=str(project))
    assert done["ok"] is True, done
    return done


@pytest.mark.parametrize("fields", [
    {"LCSC": "C1", "LCSC Part": " c 1 "},
    {"LCSC": "C1", "LCSC Part": "", "JLC": "~"},
    {"LCSC": "C1", "Supplier": "Mouser", "Supplier Part": "595-NE555"},
    {"MPN": "RC 0402", "Mfr. Part #": "rc0402", "Value": "1k"},
])
def test_empty_and_equal_values_are_silent(fields) -> None:
    assert field_check.disagreements([fields]) == []


@pytest.mark.parametrize("units, group", [
    ([{"LCSC": "C1", "lcsc part": "C2"}], field_check.ORDER_NUMBER),
    ([{"LCSC": "C1"}, {"JLCPCB": "C2"}], field_check.ORDER_NUMBER),
    ([{"LCSC": "C1", "Supplier": "LCSC", "Supplier Part": "X-9"}], field_check.ORDER_NUMBER),
    ([{"MPN": "AAA", "PN": "BBB"}], field_check.MAKER_NUMBER),
])
def test_two_values_of_one_group_disagree(units, group) -> None:
    assert [d["group"] for d in field_check.disagreements(units)] == [group]


def test_the_export_writes_no_bom_for_a_part_with_two_numbers(tmp_path, tools) -> None:
    copy_fixture(GOLDEN, tmp_path / "p", ignore=shutil.ignore_patterns("manufacturing"))
    sch = tmp_path / "p" / "golden_attiny1616_board.kicad_sch"
    said = tools["set_properties"](str(sch), [{"reference": "R1", "set": {"JLC": "C25905", "JLCPCB Part": "C11702"}}])
    assert list(said)[:2] == ["order_field_warning", "order_field_disagreements"]
    result = manufacturing.export_manufacturing_package(sch.with_suffix(".kicad_pcb"), tmp_path / "out")
    assert result["bom"] is None and result["status"] == "partial", result
    (row,) = result["order_field_disagreements"]
    assert row["reference"] == "R1" and row["fields"] == {"JLC": "C25905", "JLCPCB Part": "C11702"}
    assert 'lcsc_overrides={"R1"' in result["go_on"] and '"reference": "R1"' in result["go_on"]
    assert not list((tmp_path / "out").glob("bom*"))
    # the caller's own number settles the order number of that part
    result = manufacturing.export_manufacturing_package(sch.with_suffix(".kicad_pcb"), tmp_path / "out", lcsc_overrides={"R1": "C11702"})
    with open(result["bom"], newline="", encoding="utf-8") as fh:
        assert [r["LCSC Part #"] for r in csv.DictReader(fh) if "R1" in r["Designator"].split(",")] == ["C11702"]


def test_two_maker_numbers_warn_beside_an_order_number_and_stop_without_one(tmp_path, tools) -> None:
    copy_fixture(GOLDEN, tmp_path / "p", ignore=shutil.ignore_patterns("manufacturing"))
    sch = tmp_path / "p" / "golden_attiny1616_board.kicad_sch"
    pcb = sch.with_suffix(".kicad_pcb")
    tools["set_properties"](str(sch), [{"reference": "R1", "set": {"MPN": "AAA-1", "Mfr. Part #": "AAA-1,215", "LCSC": "C25905"}}])
    result = manufacturing.export_manufacturing_package(pcb, tmp_path / "out")
    assert result["bom"] and result["status"] == "ok", result
    assert [r["reference"] for r in result["maker_number_warnings"]] == ["R1"]
    assert any("AAA-1,215" in w for w in result["warnings"])
    line = next(ln for ln in bom_lcsc.check_bom(str(sch))["lines"] if ln["reference"] == "R1")
    assert [f["severity"] for f in line["findings"] if f["code"] == "mpn_conflict"] == ["warning"]
    # another fab: nothing proves the assembler orders by that number
    assert manufacturing.export_manufacturing_package(pcb, tmp_path / "other", manufacturer="pcbway")["bom"] is None
    assert tools["set_properties"](str(sch), [{"reference": "R1", "remove": ["LCSC"]}])["ok"] is True
    result = manufacturing.export_manufacturing_package(pcb, tmp_path / "out")
    assert result["bom"] is None and "lcsc_overrides" in result["go_on"], result


def test_a_text_variable_is_compared_by_what_kicad_reads(tmp_path, tools) -> None:
    copy_fixture(GOLDEN, tmp_path / "p", ignore=shutil.ignore_patterns("manufacturing"))
    sch = tmp_path / "p" / "golden_attiny1616_board.kicad_sch"
    root = write_layer.load(sch)  # set_properties refuses a variable: its netlist read-back differs from the text
    part = next(s for s in root.find_children("symbol")
                if any(p.get_string(0) == "Reference" and p.get_string(1) == "R1" for p in s.find_children("property")))
    part.append(write_layer.SExp.list("property", write_layer.string("MPN"), write_layer.string("${VALUE}")))
    write_layer.save(root, sch)
    result = manufacturing.export_manufacturing_package(sch.with_suffix(".kicad_pcb"), tmp_path / "out")
    assert result["bom"] and "order_field_disagreements" not in result, result
    # where nothing resolves the variable the refusal says so
    (row,) = field_check.disagreements([{"MPN": "${VALUE}", "PN": "1k"}])
    assert row["variable_not_resolved"] is True


def test_a_second_number_on_another_unit_stops_the_bom(tmp_path, tools) -> None:
    made = project_toolset._project_create(str(tmp_path / "p"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Amplifier_Operational:LM358", "x": x, "y": 50.8, "ref": "U1", "unit": unit,
         "properties": {"LCSC": "C1", "MPN": "AAA"}} for unit, x in ((1, 50.8), (2, 101.6))])["status"] == "ok"
    root = write_layer.load(sch)
    second = [s for s in root.find_children("symbol") if s.find_children("lib_id")][1]
    for name, value in (("LCSC Part", "C2"), ("PN", "BBB")):
        second.append(write_layer.SExp.list("property", write_layer.string(name), write_layer.string(value)))
    write_layer.save(root, sch)
    result = manufacturing.export_manufacturing_package(sch.with_suffix(".kicad_pcb"), tmp_path / "out")
    assert result.get("bom") is None, result
    assert {r["group"] for r in result["order_field_disagreements"]} == {field_check.ORDER_NUMBER, field_check.MAKER_NUMBER}
    line = next(ln for ln in bom_lcsc.check_bom(str(sch))["lines"] if ln["reference"] == "U1")
    assert line["severity"] == "error" and line["lcsc_status"] != "ok"


def test_two_unannotated_parts_are_not_one_part_that_disagrees(tmp_path, tools) -> None:
    sch = Path(project_toolset._project_create(str(tmp_path / "p"), "demo")["schematic_path"])
    assert tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": x, "y": 50.8, "ref": "R?", "properties": {"LCSC": n}}
                                           for n, x in (("C1", 50.8), ("C2", 101.6))])["status"] == "ok"
    assert tools["get_properties"](str(sch))["alias_variants"] == []


def test_naming_the_supplier_says_it_and_a_count_of_null_is_no_clean_project(project, tools) -> None:
    _set(tools, project, "R20", {"LCSC": "C1", "Supplier Part": "X-9"})
    done = _set(tools, project, "R20", {"Supplier": "LCSC"})
    assert next(iter(done)) == "order_field_warning", done
    unread = field_check.order_counts({"no_findings": True}, str(project.parent / "no_such.kicad_sch"))
    assert unread["parts_with_disagreeing_order_numbers"] is None and unread["no_findings"] is False


def test_the_bom_check_picks_no_number_and_names_a_maker_number_conflict(project, tools) -> None:
    _set(tools, project, "R20", {"JLC": "C25804", "LCSC Part": "C4172", "MPN": "AAA-1", "Mfr. Part #": "BBB-2"})
    result = bom_lcsc.check_bom(str(project))
    line = next(ln for ln in result["lines"] if ln["reference"] == "R20")
    assert line["lcsc"] is None and line["lcsc_status"] == "conflict" and line["severity"] == "error"
    assert {"lcsc_conflict", "mpn_conflict"} <= {f["code"] for f in line["findings"] if f["severity"] == "error"}


def test_a_write_leads_with_the_other_field_and_changes_only_what_was_asked(project, tools) -> None:
    assert "order_field_disagreements" not in _set(tools, project, "R20", {"LCSC Part": "C1", "LCSC": "c 1"})
    done = _set(tools, project, "R20", {"LCSC": "C2"})
    assert next(iter(done)) == "order_field_warning"
    (row,) = done["order_field_disagreements"]
    assert row["fields"] == {"LCSC": "C2", "LCSC Part": "C1"}
    assert '"LCSC Part": "C2"' in row["settle"]
    held = tools["get_properties"](str(project), references=["R20"], properties=["LCSC Part"])
    assert [s["properties"] for e in held["sheets"] for s in e["symbols"]] == [{"LCSC Part": "C1"}]


def test_add_symbols_says_it_for_the_part_it_places(project, tools) -> None:
    done = tools["add_symbols"](str(project), [{"lib_id": "Device:R", "x": 200, "y": 150, "ref": "R900", "properties": {
        "LCSC": "C1", "LCSC Part": "C2"}}])
    assert done["status"] == "ok" and next(iter(done)) == "order_field_warning", done
    assert [r["reference"] for r in done["order_field_disagreements"]] == ["R900"]


def test_alias_variants_say_whether_values_agree_and_list_those_parts_first(project, tools) -> None:
    _set(tools, project, "R10", {"LCSC Part": "C1", "LCSC": "C1"})
    _set(tools, project, "R20", {"LCSC Part": "C1", "LCSC": "C2"})
    group = tools["get_properties"](str(project))["alias_variants"][0]
    assert group["values_agree"] is False and [d["reference"] for d in group["disagreeing"]] == ["R20"]
    assert group["names"]["LCSC Part"] == ["R20", "R10"] and group["fix"]["tool"] == "set_properties"


def test_check_project_and_erc_count_the_parts(project, tools) -> None:
    assert tools["check_project"](str(project), checks=["erc"])["parts_with_disagreeing_order_numbers"] == 0
    _set(tools, project, "R20", {"LCSC Part": "C1", "LCSC": "C2"})
    result = tools["check_project"](str(project), checks=["erc"])
    assert result["parts_with_disagreeing_order_numbers"] == 1 and result["no_findings"] is False
    counted = field_check.order_counts({}, str(project.parent / "mcu.kicad_sch"))
    assert counted["parts_with_disagreeing_order_numbers"] == 1


def test_renaming_a_field_into_the_group_says_it(project, tools) -> None:
    _set(tools, project, "R20", {"LCSC": "C2", "Supplier Code": "C1"})
    proposed = tools["propose_rename_property"](str(project), "Supplier Code", "LCSC Part")
    done = tools["confirm_rename_property"](str(project), proposed["revision_token"])
    assert done["ok"] is True and next(iter(done)) == "order_field_warning", done


def test_a_board_whose_footprint_keeps_the_old_field_says_it(tmp_path) -> None:
    pcb = tmp_path / "b.kicad_pcb"
    shutil.copy(GOLDEN / "golden_attiny1616_board.kicad_pcb", pcb)
    root = write_layer.load(pcb)
    footprint = root.find_children("footprint")[0]
    for name, value in (("LCSC", "C2"), ("LCSC Part", "C1")):
        prop = write_layer.SExp.list("property", write_layer.string(name), write_layer.string(value))
        footprint.append(prop)
    write_layer.save(root, pcb)
    done = field_check.board_notice({"status": "imported"}, str(pcb))
    assert next(iter(done)) == "order_field_warning" and "update_fields" in done["order_field_disagreements"][0]["settle"]


def test_a_copied_part_and_a_replaced_symbol_say_it(tmp_path, tools) -> None:
    sch = Path(project_toolset._project_create(str(tmp_path / "p"), "demo")["schematic_path"])
    assert tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "properties": {
        "LCSC": "C1", "LCSC Part": "C2"}}])["status"] == "ok"
    done = tools["replicate_group"](str(sch), region={"x1": 43.18, "y1": 43.18, "x2": 58.42, "y2": 58.42}, copies=1, pitch={"dx": 25.4, "dy": 0})
    assert done["ok"] is True and [r["reference"] for r in done["order_field_disagreements"]] == ["R2"], done
    done = tools["replace_symbols"](str(sch), [{"reference": "R1", "lib_id": "Device:C"}])
    assert done["ok"] is True and next(iter(done)) == "order_field_warning", done
    assert [r["reference"] for r in done["order_field_disagreements"]] == ["R1"]


def test_a_variant_that_overrides_one_number_says_it(tmp_path) -> None:
    root = rename_fixture.build(tmp_path)
    t = rename_fixture.tools()
    assert t["set_properties"](str(root), [{"reference": "R1", "set": {"LCSC": "C1000", "LCSC Part": "C1000"}}])["status"] == "ok"
    found = assembly_variants.propose_assembly_variants(
        str(root), [{"name": "FabA", "symbols": [{"reference": "R1", "fields": {"LCSC": "C2222"}}]}])
    done = assembly_variants.confirm_assembly_variants(str(root), found["revision_token"])
    assert done["ok"] is True and next(iter(done)) == "order_field_warning", done
    (row,) = done["order_field_disagreements"]
    assert (row["variant"], row["reference"], row["fields"]) == ("FabA", "R1", {"LCSC": "C2222", "LCSC Part": "C1000"})
