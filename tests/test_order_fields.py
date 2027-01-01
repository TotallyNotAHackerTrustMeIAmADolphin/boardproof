"""Issue 930: after a part exchange a second order-number field can still name the old part. Nothing may pick one
in silence: the export writes no BOM, the BOM check says it, and every tool that writes the fields says it first."""

from __future__ import annotations

import csv
import shutil
from pathlib import Path

import pytest

from boardproof import assembly_variants, bom_lcsc, field_check, pre_order_check, write_layer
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


def _two_units(tmp_path, tools, first: dict, second: dict) -> Path:
    """U1, an LM358 with two placed units; ``second`` is written on unit 2 alone (set_properties edits all units together)."""
    sch = Path(project_toolset._project_create(str(tmp_path / "p"), "demo")["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Amplifier_Operational:LM358", "x": x, "y": 50.8, "ref": "U1", "unit": unit, "properties": first}
        for unit, x in ((1, 50.8), (2, 101.6))])["status"] == "ok"
    root = write_layer.load(sch)
    unit2 = [s for s in root.find_children("symbol") if s.find_children("lib_id")][1]
    for name, value in second.items():
        held = [p for p in unit2.find_children("property") if p.get_string(0) == name]
        if held:
            write_layer.set_string(held[0], 1, value)
        else:
            unit2.append(write_layer.SExp.list("property", write_layer.string(name), write_layer.string(value)))
    write_layer.save(root, sch)
    return sch


def _u1(sch: Path, out: Path) -> tuple[dict, dict]:
    export = manufacturing.export_manufacturing_package(sch.with_suffix(".kicad_pcb"), out)
    return export, next(ln for ln in bom_lcsc.check_bom(str(sch))["lines"] if ln["reference"] == "U1")


@pytest.mark.parametrize("name, code", [("LCSC", "units_disagree"), ("MPN", "mpn_conflict")])
def test_another_value_under_the_same_name_on_the_second_unit_stops_the_bom(tmp_path, tools, name, code) -> None:
    sch = _two_units(tmp_path, tools, {"LCSC": "C1", "MPN": "AAA"}, {name: "C2"})
    export, line = _u1(sch, tmp_path / "out")
    if name == "LCSC":
        assert export.get("bom") is None and export["order_field_disagreements"][0]["fields"] == {"LCSC": "C1 | C2"}, export
    else:  # a warning beside the order number, which both units hold
        assert export["maker_number_warnings"][0]["fields"] == {"MPN": "AAA | C2"}, export
    assert code in {f["code"] for f in line["findings"]}


def test_fields_the_units_hold_without_a_number_are_compared_over_all_units(tmp_path, tools) -> None:
    sch = _two_units(tmp_path, tools, {"JLCPCB": "Basic"}, {"JLCPCB": "Extended"})
    export, line = _u1(sch, tmp_path / "out")
    assert export.get("bom") is None and "lcsc_conflict" in {f["code"] for f in line["findings"]}, (export, line)


@pytest.mark.parametrize("first, second", [
    ({"LCSC": "C1"}, {"LCSC": "${PARTNO}", "PARTNO": "C2"}),  # the netlist reads the other unit
    ({"LCSC": "${PARTNO}", "PARTNO": "C1"}, {"PARTNO": "C2"}),  # one text, resolved per unit
])
def test_a_variable_on_a_part_of_two_units_is_not_proven(tmp_path, tools, first, second) -> None:
    sch = _two_units(tmp_path, tools, {"LCSC": "C1", "PARTNO": ""}, {})
    root = write_layer.load(sch)
    units = [s for s in root.find_children("symbol") if s.find_children("lib_id")]
    for unit, fields in zip(units, (first, {**first, **second}), strict=True):
        for prop in unit.find_children("property"):
            if prop.get_string(0) in fields:
                write_layer.set_string(prop, 1, fields[prop.get_string(0)])
    write_layer.save(root, sch)
    export, _ = _u1(sch, tmp_path / "out")
    assert export.get("bom") is None and export["order_field_disagreements"][0]["variable_not_resolved"] is True, export


def _write_fields(sch: Path, reference: str, fields: dict, in_bom: str | None = None) -> None:
    """Properties added through the write layer: set_properties refuses a variable (its netlist read-back differs)."""
    root = write_layer.load(sch)
    part = next(s for s in root.find_children("symbol")
                if any(p.get_string(0) == "Reference" and p.get_string(1) == reference for p in s.find_children("property")))
    for name, value in fields.items():
        part.append(write_layer.SExp.list("property", write_layer.string(name), write_layer.string(value)))
    if in_bom:
        flag = part.find_children("in_bom")[0]
        part.children[part.children.index(flag)] = write_layer.SExp.list("in_bom", write_layer.symbol(in_bom))
    write_layer.save(root, sch)


@pytest.mark.parametrize("fields, group", [
    ({"MPN": "${VALUE}"}, field_check.MAKER_NUMBER),
    ({"LCSC": "${PARTNO}", "PARTNO": "C25905"}, field_check.ORDER_NUMBER),
    ({"LCSC": "C25905", "Supplier Part": "${PARTNO}", "PARTNO": "C11702"}, field_check.ORDER_NUMBER),
    ({"LCSC": "C25905", "Supplier": "${WHO}"}, field_check.ORDER_NUMBER),
    ({"LCSC": "C25905", "Supplier Part": "C@{11000+702}"}, field_check.ORDER_NUMBER),
])
def test_a_text_variable_in_these_fields_gets_no_bom(tmp_path, fields, group) -> None:
    copy_fixture(GOLDEN, tmp_path / "p", ignore=shutil.ignore_patterns("manufacturing"))
    sch = tmp_path / "p" / "golden_attiny1616_board.kicad_sch"
    _write_fields(sch, "R1", fields)
    _write_fields(sch, "C1", {"MPN": "${VALUE}"})
    result = manufacturing.export_manufacturing_package(sch.with_suffix(".kicad_pcb"), tmp_path / "out")
    assert result["bom"] is None, result
    rows = {r["reference"]: r for r in result["order_field_disagreements"]}  # every part in one refusal
    assert set(rows) == {"C1", "R1"} and rows["R1"]["group"] == group and rows["R1"]["variable_not_resolved"] is True
    assert "write the literal" in rows["R1"]["note"]
    assert ("lcsc_overrides" in result["go_on"]) is False  # C1's maker variable is not ended by an override
    line = next(ln for ln in bom_lcsc.check_bom(str(sch))["lines"] if ln["reference"] == "R1")
    assert line["severity"] == "error", line


def test_a_part_kept_out_of_the_bom_is_not_refused_for_a_variable(tmp_path) -> None:
    copy_fixture(GOLDEN, tmp_path / "p", ignore=shutil.ignore_patterns("manufacturing"))
    sch = tmp_path / "p" / "golden_attiny1616_board.kicad_sch"
    _write_fields(sch, "R1", {"LCSC": "C25905", "MPN": "${VALUE}"}, in_bom="no")
    result = manufacturing.export_manufacturing_package(sch.with_suffix(".kicad_pcb"), tmp_path / "out")
    assert result["bom"] and "order_field_disagreements" not in result, result
    line = next(ln for ln in bom_lcsc.check_bom(str(sch))["lines"] if ln["reference"] == "R1")
    assert [f["severity"] for f in line["findings"] if f["code"] == "mpn_variable"] == ["warning"], line
    pre = pre_order_check._bom_fields(sch.with_suffix(".kicad_pcb"), sch, result, False)
    assert not any("different manufacturer" in str(r) for r in pre["reasons"]), pre


def test_the_bom_check_compares_no_fields_of_unannotated_symbols_and_keeps_their_values(tmp_path, tools) -> None:
    sch = Path(project_toolset._project_create(str(tmp_path / "p"), "demo")["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": x, "y": 50.8, "ref": "R?", "value": value, "properties": {"LCSC": "C1", "MPN": n}}
        for value, n, x in (("100nF", "AAA", 50.8), ("10uF", "BBB", 101.6))])["status"] == "ok"
    result = bom_lcsc.check_bom(str(sch))
    codes = {f["code"] for ln in result["lines"] for f in ln["findings"]}
    assert "lcsc_on_different_values" in codes and "mpn_conflict" not in codes, result
    assert result["status"] == "incomplete" and "not annotated" in result["reason"], result


def test_a_part_with_no_symbol_on_the_sheets_is_refused_by_name(tmp_path, tools, monkeypatch) -> None:
    copy_fixture(GOLDEN, tmp_path / "p", ignore=shutil.ignore_patterns("manufacturing"))
    walk = field_check._walk
    monkeypatch.setattr(field_check, "_walk", lambda tree: [
        (rel, [s for s in rows if "R1" not in s.refs]) for rel, rows in walk(tree)])
    result = manufacturing.export_manufacturing_package(tmp_path / "p" / "golden_attiny1616_board.kicad_pcb", tmp_path / "out")
    assert result["bom"] is None and result["parts_not_compared"] == ["R1"], result
    assert any("R1: order fields not compared, no symbol with this reference" in str(e) for e in result["errors"])


def test_stale_instance_data_of_another_project_does_not_merge_two_parts(project, tools) -> None:
    _set(tools, project, "R20", {"LCSC": "C1"})
    sheet = project.parent / "mcu.kicad_sch"
    root = write_layer.load(sheet)
    for symbol in root.find_children("symbol"):
        if any(p.get_string(0) == "Reference" and p.get_string(1) == "R20" for p in symbol.find_children("property")):
            reference = write_layer.SExp.list("reference", write_layer.string("R10"))
            path = write_layer.SExp.list("path", write_layer.string("/00000000-0000-0000-0000-000000000001"), reference)
            symbol.find_children("instances")[0].append(write_layer.SExp.list("project", write_layer.string("oldproj"), path))
    write_layer.save(root, sheet)
    done = _set(tools, project, "R10", {"LCSC": "C20"})
    assert "order_field_disagreements" not in done, done


def test_a_standalone_write_says_the_other_sheets_were_not_compared(tmp_path, tools) -> None:
    alone = Path(project_toolset._project_create(str(tmp_path / "p"), "demo")["schematic_path"])
    assert tools["add_symbols"](str(alone), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1"}])["status"] == "ok"
    alone.with_suffix(".kicad_pro").unlink()  # no project holds the sheet now
    done = tools["set_properties"](str(alone), [{"reference": "R1", "set": {"LCSC": "C1"}}], standalone=True)
    assert done["ok"] is True and "order_field_check_incomplete" in done, done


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
