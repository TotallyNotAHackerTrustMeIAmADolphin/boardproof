"""ki_fp_filters and ki_keywords stay in the library symbol, as in KiCad (issue 342).

KiCad's parser turns a library symbol's ki_keywords and ki_fp_filters properties into the symbol's keywords and
footprint filters, not into fields, so a symbol placed in the editor never carries them. add_symbols copied them as
instance fields; kicad-cli then exported ki_fp_filters into the netlist and the schematic-parity DRC reported a
missing footprint field "ki_fp_filters" per symbol, which no board can satisfy (the board loader turns that footprint
field into the footprint filter). check_symbol_fields lists instance ki_fp_filters fields with the fix.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from kicad_tools.schema import PCB
from kicad_tools.sexp import SExp
from mcp.server.mcpserver import MCPServer

from boardproof import field_check, kicad_cli, sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

_s = write_layer.string


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def sch(tmp_path, tools) -> Path:
    sheet = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    # Device:R carries ki_keywords "R res resistor" and ki_fp_filters "R_*" in KiCad's library
    assert tools["add_symbols"](str(sheet), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k",
                                               "footprint": "Resistor_SMD:R_0603_1608Metric"}])["status"] == "ok"
    return sheet


def _r1(sheet: Path):
    return next(c for c in write_layer.load(sheet).children
                if not c.is_atom and c.name == "symbol" and c.find_children("lib_id") and sheet_editing._ref(c) == "R1")


def _instance_props(sheet: Path) -> set[str]:
    return {p.get_string(0) for p in sheet_editing._kids(_r1(sheet), "property")}


def test_the_library_symbol_has_the_fields_but_the_instance_does_not(sch):
    lib = next(c for c in write_layer.load(sch).find_children("lib_symbols")[0].children if not c.is_atom and c.name == "symbol")
    assert {"ki_fp_filters", "ki_keywords"} <= {p.get_string(0) for p in sheet_editing._kids(lib, "property")}
    assert not {"ki_fp_filters", "ki_keywords"} & _instance_props(sch)


def test_netlist_and_schematic_parity_drc_show_no_ki_fp_filters_finding(sch, tmp_path):
    pcb = sch.with_suffix(".kicad_pcb")
    write_layer.save_pcb(PCB.create(width=40.0, height=30.0, title="b"), pcb)
    root = write_layer.load(pcb)
    uuid = sheet_editing._kids(_r1(sch), "uuid")[0].get_string(0)
    # linked to R1 by its path, with the instance's other fields, so parity compares the fields of the pair
    root.append(SExp.list("footprint", _s("Resistor_SMD:R_0603_1608Metric"), SExp.list("layer", _s("F.Cu")),
                          SExp.list("property", _s("Reference"), _s("R1"), SExp.list("layer", _s("F.SilkS"))),
                          SExp.list("property", _s("Value"), _s("10k"), SExp.list("layer", _s("F.Fab"))),
                          SExp.list("property", _s("Datasheet"), _s("~"), SExp.list("layer", _s("F.Fab"))),
                          SExp.list("property", _s("Description"), _s("Resistor"), SExp.list("layer", _s("F.Fab"))),
                          SExp.list("path", _s("/" + uuid))))
    write_layer.save(root, pcb)
    report = kicad_cli.run_drc(pcb, schematic_parity=True)
    parity = report.get("schematic_parity")
    assert parity is not None, report.keys()
    # On this hand-built board parity reports only ki_keywords on main, so the ki_fp_filters assert also passes on
    # main; the ki_fp_filters change is caught by the instance-field test and the netlist (field ...) check below.
    assert "ki_fp_filters" not in json.dumps(parity), parity
    assert "ki_keywords" not in json.dumps(parity), parity
    net = kicad_cli.export_netlist(sch, tmp_path / "out.net").read_text(encoding="utf-8")
    # KiCad itself exports the library's keywords and filters as component (property ...) entries; only a
    # (field ...) entry is the instance field that parity compares
    assert not re.search(r'\(field\s+\(name "ki_(fp_filters|keywords)"', net)
    assert re.search(r'\(property\s+\(name "ki_fp_filters"', net)


def test_check_symbol_fields_flags_an_existing_instance_ki_fp_filters_field(sch, tools):
    assert tools["set_properties"](str(sch), [{"reference": "R1", "set": {"ki_fp_filters": "R_*"}}])["ok"] is True
    before = sch.read_bytes()
    result = field_check.check_symbol_fields(str(sch))
    assert sch.read_bytes() == before
    rows = result["library_only_fields"]
    assert [(r["reference"], r["field"]) for r in rows] == [("R1", "ki_fp_filters")]
    assert rows[0]["fix"] == {"tool": "set_properties", "items": [{"reference": "R1", "remove": ["ki_fp_filters"]}]}
    assert result["library_only_fields_count"] == 1


def test_check_symbol_fields_lists_nothing_for_a_clean_sheet(sch):
    result = field_check.check_symbol_fields(str(sch))
    assert result["library_only_fields"] == [] and result["library_only_fields_count"] == 0


def test_a_no_op_add_symbols_writes_nothing(sch, tools):
    before = sch.read_bytes()
    result = tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2"}], dry_run=True)
    assert result["status"] == "ok", result
    assert sch.read_bytes() == before


def test_a_multi_unit_part_gives_one_row_per_unit_and_one_fix_clears_every_unit(sch, tools):
    lm = "Amplifier_Operational:LM324"
    assert tools["add_symbols"](str(sch), [{"lib_id": lm, "x": 101.6, "y": 50.8, "ref": "U1", "unit": 1},
                                            {"lib_id": lm, "x": 127.0, "y": 50.8, "ref": "U1", "unit": 2}])["status"] == "ok"
    assert tools["set_properties"](str(sch), [{"reference": "U1", "set": {"ki_fp_filters": "SOIC*"}}])["ok"] is True
    rows = [r for r in field_check.check_symbol_fields(str(sch))["library_only_fields"] if r["reference"] == "U1"]
    assert sorted(r["unit"] for r in rows) == ["1", "2"]
    assert rows[0]["fix"] == rows[1]["fix"]
    assert tools["set_properties"](str(sch), rows[0]["fix"]["items"])["ok"] is True
    assert field_check.check_symbol_fields(str(sch))["library_only_fields"] == []
