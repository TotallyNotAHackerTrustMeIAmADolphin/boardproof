"""Tests for the manufacturing export toolset (archived backlog Phase 5,
P5-01/P5-03).

Uses the real simple_led fixtures and real kicad-cli (via
ensure_kicad_cli_on_path, same as the rest of this project's DRC/ERC
tests) -- no mocking of kicad_tools' export pipeline, since that's the
whole point of this toolset.
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof.toolsets import manufacturing as manufacturing_toolset

FIXTURES = Path(__file__).parent / "fixtures"
PCB_FIXTURE = FIXTURES / "simple_led.kicad_pcb"
SCH_FIXTURE = FIXTURES / "simple_led.kicad_sch"
GOLDEN_PCB_FIXTURE = (
    FIXTURES / "golden_attiny1616_board" / "golden_attiny1616_board.kicad_pcb"
)


def _build_and_get_fns(mcp: MCPServer) -> dict:
    manufacturing_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def test_build_registers_expected_tools():
    mcp = MCPServer("test")
    names = manufacturing_toolset.build(mcp)
    assert names == ["export_manufacturing_package", "propose_fab_rules", "confirm_fab_rules", "check_fab_rules",
                     "run_pre_order_check"]


def test_export_manufacturing_package_produces_real_files(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["export_manufacturing_package"](
        str(PCB_FIXTURE), str(tmp_path), schematic_path=str(SCH_FIXTURE)
    )
    assert result["status"] == "ok", result
    assert result["bom"] and Path(result["bom"]).is_file()
    assert result["placement"] and Path(result["placement"]).is_file()
    assert result["gerbers"] and Path(result["gerbers"]).exists()


def test_bom_and_cpl_have_real_jlcpcb_column_shapes(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["export_manufacturing_package"](
        str(PCB_FIXTURE), str(tmp_path), schematic_path=str(SCH_FIXTURE)
    )
    with open(result["bom"], newline="", encoding="utf-8") as fh:
        bom_header = next(csv.reader(fh))
    assert bom_header == ["Comment", "Designator", "Footprint", "LCSC Part #"]

    with open(result["placement"], newline="", encoding="utf-8") as fh:
        cpl_header = next(csv.reader(fh))
    assert cpl_header == ["Designator", "Val", "Package", "Mid X", "Mid Y", "Rotation", "Layer"]


def test_lcsc_overrides_fill_the_bom_column(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["export_manufacturing_package"](
        str(PCB_FIXTURE),
        str(tmp_path),
        schematic_path=str(SCH_FIXTURE),
        lcsc_overrides={"R1": "C17513", "D1": "C2286929"},
    )
    assert result["lcsc_part_numbers_filled"] == 2

    with open(result["bom"], newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    by_ref = {row["Designator"]: row["LCSC Part #"] for row in rows}
    assert by_ref["R1"] == "C17513"
    assert by_ref["D1"] == "C2286929"


def test_missing_pcb_file_is_incomplete_not_an_exception(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["export_manufacturing_package"](
        str(tmp_path / "does_not_exist.kicad_pcb"), str(tmp_path)
    )
    assert result["status"] == "incomplete"
    assert "not found" in result["reason"]


def test_export_without_schematic_still_produces_gerbers(tmp_path):
    # schematic_path is optional -- BOM/CPL actually still get produced from
    # the PCB's own footprint data even without one (verified directly), but
    # the real point of this test is that gerber generation doesn't depend
    # on a schematic being supplied at all.
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["export_manufacturing_package"](str(PCB_FIXTURE), str(tmp_path))
    assert result["gerbers"] and Path(result["gerbers"]).exists()


# ---------------------------------------------------------------------------
# Panelization (P5-02)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("fields", "want"), [
    ({"LCSC#": "C1"}, "C1"),
    ({"JLCPCB Part": "C2"}, "C2"),
    ({"JLCPCB Part #": "C3"}, "C3"),
    ({"Supplier": "LCSC", "Supplier Part": "C4"}, "C4"),
    ({"Supplier": "Mouser", "Supplier Part": "M-5"}, ""),
    ({"Supplier Part": "C6"}, ""),
    ({"LCSC": "", "LCSC Part #": "C7"}, "C7"),
])
def test_lcsc_field_aliases(fields, want) -> None:
    """Issue 473: more LCSC spellings, and Supplier Part only when Supplier is LCSC."""
    from boardproof.toolsets.manufacturing import _lcsc_of

    assert _lcsc_of(fields) == want


def test_the_bom_takes_its_lcsc_column_from_lcsc_of(tmp_path, monkeypatch):
    """Review of issue 473: the BOM path itself calls _lcsc_of, so its alias rules reach the exported file."""
    from boardproof.toolsets import manufacturing

    monkeypatch.setattr(manufacturing, "_lcsc_of", lambda fields: "C-SENTINEL")
    tools = _build_and_get_fns(MCPServer("test"))
    result = tools["export_manufacturing_package"](str(PCB_FIXTURE), str(tmp_path), schematic_path=str(SCH_FIXTURE))
    with open(result["bom"], newline="", encoding="utf-8") as fh:
        assert {row["LCSC Part #"] for row in csv.DictReader(fh)} == {"C-SENTINEL"}
