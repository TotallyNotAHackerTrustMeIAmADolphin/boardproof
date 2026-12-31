"""Issue 517: BOM grouped by LCSC/MPN, CPL from raw board tokens, caller-supplied rotation table."""

from __future__ import annotations

import csv
import io
import shutil
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from kicad_tools.sexp import SExp, parse_string
from mcp.client import Client
from mcp.server.mcpserver import MCPServer

from boardproof import fab_assembly, write_layer
from boardproof.kicad_cli import find_kicad_cli
from boardproof.toolsets import manufacturing as mf
from tests._fixture_copy import copy_fixture
from tests._skill_texts import whole

GOLDEN = Path(__file__).parent / "fixtures" / "golden_attiny1616_board"


def _project(tmp_path: Path) -> Path:
    """A copy of the golden project with an aux origin, R1 on the back at 33 degrees and J1 at 90
    (written through kicad_tools' token API)."""
    project = tmp_path / "p"
    copy_fixture(GOLDEN, project, ignore=shutil.ignore_patterns("manufacturing"))
    pcb = project / "golden_attiny1616_board.kicad_pcb"
    root = write_layer.load(pcb)
    setup = root.find("setup")

    setup.append(SExp.list("aux_axis_origin", 100.0, 120.0))
    for footprint in (c for c in root.children if not c.is_atom and c.name == "footprint"):
        reference = fab_assembly.raw_geometry.reference_of(footprint)
        at = next(c for c in footprint.children if not c.is_atom and c.name == "at")
        if reference in ("R1", "J1"):
            x, y = at.values[0], at.values[1]
            footprint.remove(at)
            footprint.append(SExp.list("at", x, y, 33.0 if reference == "R1" else 90.0))
        if reference == "R1":
            layer = next(c for c in footprint.children if not c.is_atom and c.name == "layer")
            layer.set_value(0, "B.Cu")
    write_layer.save(root, pcb)
    return pcb


def _rows(path: str) -> dict[str, dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as fh:
        return {ref: row for row in csv.DictReader(fh) for ref in row["Designator"].split(",")}


def _export(pcb: Path, out: Path, **kwargs) -> dict:
    return mf.export_manufacturing_package(pcb, out, **kwargs)


def _oracle(pcb: Path, tmp_path: Path) -> dict[str, tuple[float, float, float, str]]:
    out = tmp_path / "pos.csv"
    subprocess.run(
        [str(find_kicad_cli()), "pcb", "export", "pos", "--format", "csv", "--units", "mm",
         "--use-drill-file-origin", "-o", str(out), str(pcb)], check=True, capture_output=True, timeout=120)
    with open(out, newline="", encoding="utf-8") as fh:
        return {r["Ref"]: (float(r["PosX"]), float(r["PosY"]), float(r["Rot"]), r["Side"])
                for r in csv.DictReader(fh)}


def _mm(text: str) -> float:
    return float(text.removesuffix("mm"))


def test_cpl_matches_kicad_clis_positions_rotations_and_sides(tmp_path):
    pcb = _project(tmp_path)
    result = _export(pcb, tmp_path / "out")
    assert result["status"] == "ok", result
    cpl, oracle = _rows(result["placement"]), _oracle(pcb, tmp_path)
    assert set(cpl) == set(oracle)
    for ref, (x, y, rot, side) in oracle.items():
        row = cpl[ref]
        assert row["Layer"].lower() == side.lower().replace("front", "top").replace("back", "bottom"), ref
        assert float(row["Rotation"]) % 360 == pytest.approx(rot % 360, abs=0.05), ref
        if not ref.startswith("J"):  # through-hole rows give the pad centre, see below
            assert (_mm(row["Mid X"]), _mm(row["Mid Y"])) == pytest.approx((x, y), abs=1e-3), ref
    assert cpl["R1"]["Layer"] == "Bottom"
    # J1: 1x2 header at 90 degrees, origin on pin 1, pin 2 at local (0, 2.54) -> page +x
    x, y, _, _ = oracle["J1"]
    assert (_mm(cpl["J1"]["Mid X"]), _mm(cpl["J1"]["Mid Y"])) == pytest.approx((x + 1.27, y), abs=1e-3)


def test_no_rotation_correction_is_built_in_and_uncorrected_parts_are_listed(tmp_path):
    pcb = _project(tmp_path)
    result = _export(pcb, tmp_path / "out")
    rotation = result["rotation"]
    assert rotation["corrected"] == []
    assert rotation["uncorrected"] == sorted(_rows(result["placement"]))
    assert "unverified" in rotation["note"]


def test_the_callers_table_corrects_by_footprint_and_by_lcsc(tmp_path):
    pcb = _project(tmp_path)
    result = _export(pcb, tmp_path / "out", lcsc_overrides={"R1": "C25804"},
                     rotation_corrections={"C25804": 90, "LED_0603*": -90, "R_*": 180, "NOPE": 5})
    assert result["status"] == "ok", result
    cpl = _rows(result["placement"])
    assert float(cpl["R1"]["Rotation"]) == pytest.approx(123.0)  # LCSC wins over the footprint pattern
    assert float(cpl["D1"]["Rotation"]) == pytest.approx(270.0)
    corrected = {c["reference"]: c for c in result["rotation"]["corrected"]}
    assert corrected["R1"]["matched_by"] == "lcsc" and corrected["R1"]["side"] == "bottom"
    assert corrected["R1"]["kicad_deg"] == 33.0 and corrected["D1"]["matched_by"] == "footprint"
    assert result["rotation"]["unused_keys"] == ["NOPE", "R_*"]
    assert "U1" in result["rotation"]["uncorrected"]


def test_an_ambiguous_table_writes_no_cpl(tmp_path):
    pcb = _project(tmp_path)
    out = tmp_path / "out"
    assert _export(pcb, out)["placement"]
    result = _export(pcb, out, rotation_corrections={"LED_*": 90, "*0603*": 180})
    assert result["status"] == "partial" and result["placement"] is None
    assert any("ambiguous" in e and "D1" in e for e in result["errors"])
    assert not (out / "cpl_jlcpcb.csv").exists()


@pytest.mark.parametrize("table", [{"LED_*": float("nan")}, {"": 90}, {"LED_*": True}])
def test_a_bad_table_is_refused_before_anything_is_written(tmp_path, table):
    result = _export(GOLDEN / "golden_attiny1616_board.kicad_pcb", tmp_path / "out", rotation_corrections=table)
    assert result["status"] == "refused"
    assert not (tmp_path / "out").exists()


def test_a_table_without_a_bom_writes_no_cpl(tmp_path):
    pcb = _project(tmp_path)
    pcb.with_suffix(".kicad_sch").unlink()
    result = _export(pcb, tmp_path / "out", rotation_corrections={"LED_*": 90})
    assert result["status"] == "partial" and result["placement"] is None and result["bom"] is None


def test_an_override_reaches_only_its_own_reference_and_parts_without_numbers_are_listed(tmp_path):
    pcb = _project(tmp_path)
    result = _export(pcb, tmp_path / "out", lcsc_overrides={"C1": "C1525", "ZZ9": "C1"})
    bom = _rows(result["bom"])
    assert bom["C1"]["LCSC Part #"] == "C1525" and bom["C1"]["Designator"] == "C1"
    assert result["lcsc_part_numbers_filled"] == 1
    assert result["lcsc_overrides_unmatched"] == ["ZZ9"]
    assert "C1" not in result["parts_without_part_number"] and "R1" in result["parts_without_part_number"]
    assert result["bom_not_in_cpl"] == [] and result["cpl_not_in_bom"] == []


def test_the_gerber_zip_carries_the_drill_files(tmp_path):
    result = _export(_project(tmp_path), tmp_path / "out")
    names = zipfile.ZipFile(result["gerbers"]).namelist()
    assert any(n.endswith("-PTH.drl") for n in names) and any(n.endswith(".gtl") for n in names), names


def _item(reference, value="10k", footprint="R_0402", lcsc="", mpn="", manufacturer=""):
    return SimpleNamespace(reference=reference, value=value, footprint=footprint, lcsc=lcsc, mpn=mpn,
                           manufacturer=manufacturer)


def _refs(groups):
    return sorted([i.reference for i in g] for g in groups)


def test_bom_rows_group_by_part_number_and_never_group_parts_without_one():
    items = [
        _item("R1", lcsc="C1"), _item("R2", lcsc="C1"), _item("R3", lcsc="C2"),
        _item("R4", mpn="A"), _item("R5", mpn="A"), _item("R6", mpn="B"),
        _item("R7"), _item("R8"),
    ]
    assert _refs(fab_assembly.part_groups(items)) == [
        ["R1", "R2"], ["R3"], ["R4", "R5"], ["R6"], ["R7"], ["R8"]]


def test_one_part_number_on_two_values_is_two_rows_and_a_conflict():
    groups = fab_assembly.part_groups([_item("R1", lcsc="C1"), _item("R2", value="1k", lcsc="C1")])
    assert len(groups) == 2
    assert fab_assembly.part_number_conflicts(groups) == [{"lcsc": "C1", "references": ["R1", "R2"]}]


@pytest.mark.parametrize(("fab", "column"), [("jlcpcb", "MPN"), ("pcbway", "Mfr. Part #"),
                                             ("seeed", "Manufacturer Part Number/Seeed SKU"), ("generic", "MPN")])
def test_every_format_carries_the_mpn(fab, column):
    text, _ = fab_assembly.bom_csv(fab_assembly.part_groups([_item("R1", mpn="ABC", manufacturer="Yageo")]), fab)
    assert next(csv.DictReader(io.StringIO(text)))[column] == "ABC"


@pytest.mark.parametrize("fab", ["pcbway", "seeed"])
def test_a_format_without_an_lcsc_column_gets_one_when_a_row_needs_it(fab):
    text, added = fab_assembly.bom_csv(fab_assembly.part_groups([_item("R1", lcsc="C1")]), fab)
    assert added == ["LCSC Part #"]
    assert next(csv.DictReader(io.StringIO(text)))["LCSC Part #"] == "C1"


def test_a_duplicate_or_unannotated_designator_is_reported():
    p = fab_assembly.Placement("R1", "1k", "R", 0, 0, 0, "F.Cu")
    q = fab_assembly.Placement("REF**", "", "H", 0, 0, 0, "F.Cu")
    assert "R1" in fab_assembly.reference_problems([p, p])[0]
    assert "REF**" in fab_assembly.reference_problems([q])[0]
    assert fab_assembly.reference_problems([p]) == []


# --- review 1 ----------------------------------------------------------------------------------


def _edit_footprint(pcb: Path, reference: str, change) -> None:
    root = write_layer.load(pcb)
    for footprint in (c for c in root.children if not c.is_atom and c.name == "footprint"):
        if fab_assembly.raw_geometry.reference_of(footprint) == reference:
            change(footprint)
    write_layer.save(root, pcb)


def _set_attr(*words: str):
    def change(footprint) -> None:
        for node in [c for c in footprint.children if not c.is_atom and c.name == "attr"]:
            footprint.remove(node)
        if words:
            node = SExp.list("attr")
            for index, word in enumerate(words):
                write_layer.set_symbol(node, index, word)
            footprint.append(node)

    return change


def test_an_smd_footprint_with_through_hole_pads_keeps_kicad_clis_position(tmp_path):
    pcb = _project(tmp_path)
    _edit_footprint(pcb, "J1", _set_attr("smd"))
    cpl = _rows(_export(pcb, tmp_path / "out")["placement"])
    x, y, _, _ = _oracle(pcb, tmp_path)["J1"]
    assert (_mm(cpl["J1"]["Mid X"]), _mm(cpl["J1"]["Mid Y"])) == pytest.approx((x, y), abs=1e-3)


def test_an_unattributed_through_hole_footprint_is_placed_at_its_pad_centre(tmp_path):
    pcb = _project(tmp_path)
    _edit_footprint(pcb, "J1", _set_attr())
    cpl = _rows(_export(pcb, tmp_path / "out")["placement"])
    x, y, _, _ = _oracle(pcb, tmp_path)["J1"]
    assert (_mm(cpl["J1"]["Mid X"]), _mm(cpl["J1"]["Mid Y"])) == pytest.approx((x + 1.27, y), abs=1e-3)


@pytest.mark.parametrize("attribute", ["dnp", "exclude_from_pos_files"])
def test_a_footprint_the_board_marks_out_is_not_placed_and_is_listed(tmp_path, attribute):
    pcb = _project(tmp_path)
    _edit_footprint(pcb, "D1", _set_attr("smd", attribute))
    result = _export(pcb, tmp_path / "out")
    assert "D1" not in _rows(result["placement"])
    assert result["not_in_cpl"] == [{"reference": "D1", "reason": f"{attribute} (board)"}]
    assert result["bom_not_in_cpl"] == ["D1"]


def test_a_schematic_dnp_part_is_neither_placed_nor_ordered(tmp_path):
    pcb = _project(tmp_path)
    sch = pcb.with_suffix(".kicad_sch")
    root = write_layer.load(sch)
    for symbol in (c for c in root.children if not c.is_atom and c.name == "symbol"):
        values = [p.children[1].value for p in symbol.children
                  if not p.is_atom and p.name == "property" and p.children[0].value == "Reference"]
        if values == ["D1"]:
            write_layer.set_symbol(next(c for c in symbol.children if not c.is_atom and c.name == "dnp"), 0, "yes")
    write_layer.save(root, sch)
    result = _export(pcb, tmp_path / "out")
    assert "D1" not in _rows(result["placement"]) and "D1" not in _rows(result["bom"])
    assert result["not_in_cpl"] == [{"reference": "D1", "reason": "dnp (schematic)"}]
    assert result["not_in_bom"] == [{"reference": "D1", "reason": "dnp"}]


def test_a_duplicate_designator_on_the_board_makes_the_export_partial(tmp_path):
    pcb = _project(tmp_path)

    def rename(footprint) -> None:
        for node in footprint.children:
            if not node.is_atom and node.name == "property" and node.children[0].value == "Reference":
                write_layer.set_string(node, 1, "C1")

    _edit_footprint(pcb, "D1", rename)
    result = _export(pcb, tmp_path / "out")
    assert result["status"] == "partial" and any("used twice" in e and "C1" in e for e in result["errors"])


def test_a_footprint_off_both_outer_layers_writes_no_cpl(tmp_path):
    pcb = _project(tmp_path)
    out = tmp_path / "out"
    assert _export(pcb, out)["placement"]

    def move(footprint) -> None:
        write_layer.set_string(next(c for c in footprint.children if not c.is_atom and c.name == "layer"), 0, "In1.Cu")

    _edit_footprint(pcb, "D1", move)
    result = _export(pcb, out)
    assert result["placement"] is None and not (out / "cpl_jlcpcb.csv").exists()
    assert result["status"] == "partial" and any("neither F.Cu nor B.Cu" in e for e in result["errors"])


def test_thermal_vias_sharing_a_surface_pads_number_do_not_move_the_part():
    root = parse_string(
        '(kicad_pcb (version 20241229) (footprint "Q" (layer "F.Cu") (at 10 20) (property "Reference" "Q1")'
        ' (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu"))'
        ' (pad "1" thru_hole circle (at 3 0) (size 1 1) (drill 0.5) (layers "*.Cu"))))')
    rows, _ = fab_assembly.placements(root, set())
    assert (rows[0].x, rows[0].y) == (10, -20)


def test_a_replaced_lcsc_number_and_an_excluded_part_are_listed(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "_lcsc_of", lambda fields: "C1")
    pcb = _project(tmp_path)
    sch = pcb.with_suffix(".kicad_sch")
    root = write_layer.load(sch)
    for symbol in (c for c in root.children if not c.is_atom and c.name == "symbol"):
        if any(not p.is_atom and p.name == "property" and p.children[0].value == "Reference"
               and p.children[1].value == "D1" for p in symbol.children):
            write_layer.set_symbol(next(c for c in symbol.children if not c.is_atom and c.name == "in_bom"), 0, "no")
    write_layer.save(root, sch)
    result = _export(pcb, tmp_path / "out", lcsc_overrides={"R1": "C2"})
    assert result["lcsc_overrides_replaced"] == [{"reference": "R1", "schematic": "C1", "override": "C2"}]
    assert result["not_in_bom"] == [{"reference": "D1", "reason": "exclude_from_bom"}]


@pytest.mark.parametrize("fab", ["jlcpcb", "pcbway", "seeed", "generic"])
def test_every_format_carries_both_numbers_of_a_part_that_has_both(fab):
    groups = fab_assembly.part_groups([_item("R1", lcsc="C77", mpn="ABC")])
    text, _ = fab_assembly.bom_csv(groups, fab)
    cells = {cell for row in csv.reader(io.StringIO(text)) for cell in row}
    assert {"C77", "ABC"} <= cells, text


def test_one_lcsc_number_with_one_mpn_and_one_empty_is_one_row():
    groups = fab_assembly.part_groups([_item("R1", lcsc="C1"), _item("R2", lcsc="C1", mpn="A")])
    assert _refs(groups) == [["R1", "R2"]]
    text, _ = fab_assembly.bom_csv(groups, "jlcpcb")
    assert next(csv.DictReader(io.StringIO(text)))["MPN"] == "A"
    two = fab_assembly.part_groups([_item("R1", lcsc="C1", mpn="B"), _item("R2", lcsc="C1", mpn="A")])
    assert _refs(two) == [["R1"], ["R2"]] and fab_assembly.part_number_conflicts(two)


def test_one_mpn_with_one_manufacturer_and_one_empty_is_one_row():
    groups = fab_assembly.part_groups([_item("R1", mpn="A"), _item("R2", mpn="A", manufacturer="Yageo")])
    assert _refs(groups) == [["R1", "R2"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"rotation_corrections": {"LED_*": True}}])
async def test_a_boolean_rotation_is_refused_through_the_mcp_surface(tmp_path, arguments):
    server = MCPServer("test")
    mf.build(server)
    out = tmp_path / "out"
    async with Client(server, mode="auto") as client:
        result = await client.call_tool("export_manufacturing_package", {
            "pcb_path": str(GOLDEN / "golden_attiny1616_board.kicad_pcb"), "output_dir": str(out), **arguments})
    assert result.is_error, result
    assert not out.exists()


@pytest.mark.asyncio
async def test_an_integer_rotation_is_accepted_through_the_mcp_surface(tmp_path):
    server = MCPServer("test")
    mf.build(server)
    pcb = _project(tmp_path)
    async with Client(server, mode="auto") as client:
        result = await client.call_tool("export_manufacturing_package", {
            "pcb_path": str(pcb), "output_dir": str(tmp_path / "out"), "rotation_corrections": {"LED_*": 90}})
    assert not result.is_error, result
    assert float(_rows(str(tmp_path / "out" / "cpl_jlcpcb.csv"))["D1"]["Rotation"]) == 90


def test_without_a_bom_the_cpl_report_says_schematic_dnp_is_unknown(tmp_path):
    pcb = _project(tmp_path)
    pcb.with_suffix(".kicad_sch").unlink()
    result = _export(pcb, tmp_path / "out")
    assert result["placement"] and "unknown" in result["schematic_dnp"]


@pytest.mark.parametrize("kwargs", [{"rotation_corrections": {"LED_*": 10**400}},
                                    {"lcsc_overrides": {"R1": ""}}, {"lcsc_overrides": {"R1": "  "}}])
def test_an_unusable_argument_is_refused_before_anything_is_written(tmp_path, kwargs):
    result = _export(GOLDEN / "golden_attiny1616_board.kicad_pcb", tmp_path / "out", **kwargs)
    assert result["status"] == "refused", result
    assert not (tmp_path / "out").exists()


def test_a_rotation_that_rounds_to_a_full_turn_prints_as_zero():
    rows = [fab_assembly.Placement("R1", "1k", "R", 0, 0, 359.96, "F.Cu")]
    assert next(csv.DictReader(io.StringIO(fab_assembly.cpl_csv(rows, "jlcpcb"))))["Rotation"] == "0.0"


def test_values_a_spreadsheet_would_read_as_formulas_are_listed_and_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "_lcsc_of", lambda fields: "=1+1")
    result = _export(_project(tmp_path), tmp_path / "out")
    assert {"reference": "R1", "field": "lcsc", "value": "=1+1"} in result["spreadsheet_formula_values"]
    assert _rows(result["bom"])["R1"]["LCSC Part #"] == "=1+1"
    assert "unchanged" in result["spreadsheet_formula_note"]


# --- delta review 1 ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_tool_text_and_the_skill_say_when_rows_split_on_manufacturers():
    server = MCPServer("test")
    mf.build(server)
    async with Client(server, mode="auto") as client:
        tools = (await client.list_tools()).tools
    description = next(t.description for t in tools if t.name == "export_manufacturing_package")
    skill = (Path(__file__).parent.parent / ".claude/skills/kicad-manufacture/SKILL.md").read_text(encoding="utf-8")
    rule = "different MPNs (without an LCSC number: different manufacturers)"
    for text in (description, skill):
        assert rule in text and "MPNs or manufacturers" not in text and "MPNs or manufacturers" not in whole("kicad-manufacture")


def test_the_manufacturer_cell_comes_from_the_first_part_that_names_one():
    groups = fab_assembly.part_groups([_item("R1", mpn="A"), _item("R2", mpn="A", manufacturer="Yageo")])
    text, _ = fab_assembly.bom_csv(groups, "jlcpcb")
    assert next(csv.DictReader(io.StringIO(text)))["Manufacturer"] == "Yageo"


def test_a_conflict_is_found_by_a_rows_mpn_even_when_its_first_part_has_none():
    groups = fab_assembly.part_groups(
        [_item("R1", lcsc="C1"), _item("R2", lcsc="C1", mpn="A"), _item("R3", value="1k", lcsc="C2", mpn="A")])
    assert fab_assembly.part_number_conflicts(groups) == [{"mpn": "A", "references": ["R1", "R2", "R3"]}]


def test_two_manufacturers_in_one_row_are_reported():
    groups = fab_assembly.part_groups(
        [_item("R1", lcsc="C1", manufacturer="Yageo"), _item("R2", lcsc="C1", manufacturer="Vishay")])
    assert _refs(groups) == [["R1", "R2"]]
    assert fab_assembly.part_number_conflicts(groups) == [
        {"lcsc": "C1", "references": ["R1", "R2"], "manufacturers": ["Vishay", "Yageo"]}]


def test_a_formula_like_value_that_only_the_board_has_is_listed_from_the_cpl(tmp_path):
    pcb = _project(tmp_path)

    def change(footprint) -> None:
        for node in footprint.children:
            if not node.is_atom and node.name == "property" and node.children[0].value == "Value":
                write_layer.set_string(node, 1, "=BOARD")

    _edit_footprint(pcb, "D1", change)
    result = _export(pcb, tmp_path / "out")
    assert result["spreadsheet_formula_values"] == [{"reference": "D1", "field": "value", "value": "=BOARD"}]


def test_the_skill_does_not_promise_that_a_row_shows_a_manufacturer():
    skill = (Path(__file__).parent.parent / ".claude/skills/kicad-manufacture/SKILL.md").read_text(encoding="utf-8")
    assert "of which the file shows at most one" in skill and "of which the file shows one" not in whole("kicad-manufacture")


def test_one_manufacturer_and_one_empty_is_no_conflict():
    groups = fab_assembly.part_groups([_item("R1", lcsc="C1"), _item("R2", lcsc="C1", manufacturer="Yageo")])
    assert _refs(groups) == [["R1", "R2"]] and fab_assembly.part_number_conflicts(groups) == []


# --- issue 799 ----------------------------------------------------------------------------------


def test_a_number_from_an_override_and_a_part_only_in_the_cpl_are_named(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "_lcsc_of", lambda fields: "")
    pcb = _project(tmp_path)
    sch = pcb.with_suffix(".kicad_sch")
    root = write_layer.load(sch)
    for symbol in (c for c in root.children if not c.is_atom and c.name == "symbol"):
        if any(not p.is_atom and p.name == "property" and p.children[0].value == "Reference"
               and p.children[1].value == "D1" for p in symbol.children):
            write_layer.set_symbol(next(c for c in symbol.children if not c.is_atom and c.name == "in_bom"), 0, "no")
    write_layer.save(root, sch)
    result = _export(pcb, tmp_path / "out", lcsc_overrides={"R1": "C2"})
    assert result["lcsc_from_overrides"] == [{"reference": "R1", "override": "C2", "schematic": ""}]
    assert result["cpl_not_in_bom"] == ["D1"] and "D1" in _rows(result["placement"])
    override, placed = result["warnings"]
    assert "lcsc_overrides" in override and override.endswith("R1")
    assert "placement file but not in the BOM" in placed and placed.endswith("D1")


def test_a_part_only_in_the_bom_is_named_and_an_override_equal_to_the_schematic_is_not(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "_lcsc_of", lambda fields: "C2")
    pcb = _project(tmp_path)
    _edit_footprint(pcb, "D1", _set_attr("smd", "exclude_from_pos_files"))
    result = _export(pcb, tmp_path / "out", lcsc_overrides={"R1": "C2"})
    assert "lcsc_from_overrides" not in result
    [warning] = result["warnings"]
    assert "in the BOM but not in the placement file" in warning and warning.endswith("D1")
