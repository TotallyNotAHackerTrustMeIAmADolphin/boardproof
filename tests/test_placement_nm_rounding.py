"""The placement writers write footprint (at x y) tokens at KiCad's 1 nm (issue 341).

kicad_tools' footprint position setter writes ``local + board_origin`` as a raw float sum, and
the anchor writers got ``local + origin`` page targets: on ecc83 (origin 121.285, 90.17) a
local x of 0.1 became ``121.38499999999999``. Checked on the raw (at ...) tokens (hard rule 2).
"""

from __future__ import annotations

import re
import time

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof.toolsets import placement

LONG_DECIMALS = re.compile(r"\.\d{7,}")


def _tools() -> dict:
    mcp = MCPServer("test")
    placement.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _raw_ats(pcb) -> dict[str, str]:
    out = {}
    text = pcb.read_text(encoding="utf-8")
    for m in re.finditer(r"\n\t\(footprint .*?(?=\n\t\(|\n\)\s*$)", text, re.S):
        at = re.search(r"\n\t\t\(at ([^)]*)\)", m.group(0))
        ref = re.search(r'\(property "Reference" "([^"]*)"', m.group(0))
        if at and ref:
            out[ref.group(1)] = at.group(1)
    return out


def _moved(pcb, before: dict[str, str]) -> dict[str, str]:
    moved = {r: a for r, a in _raw_ats(pcb).items() if before.get(r) != a}
    assert moved, "the call moved nothing"
    return moved


@pytest.fixture
def ecc83(kicad_demo):
    return kicad_demo("ecc83") / "ecc83-pp.kicad_pcb"


def test_place_footprints_writes_whole_nanometres(ecc83):
    before = _raw_ats(ecc83)
    result = _tools()["place_footprints"](str(ecc83), [{"reference": "C1", "x": 0.1, "y": 16.4}])
    assert result["status"] == "ok", result
    assert _moved(ecc83, before) == {"C1": "121.385 106.57 90"}


def test_place_footprints_adds_at_whole_nanometres(ecc83):
    before = _raw_ats(ecc83)
    mod = ecc83.parent / "footprints.pretty" / "CP_Radial_D10.0mm_P5.00mm.kicad_mod"
    result = _tools()["place_footprints"](str(ecc83), [{"reference": "C99", "library_id": str(mod), "x": 0.1, "y": 16.4}])
    assert result["status"] in ("ok", "partial"), result
    assert _moved(ecc83, before)["C99"].startswith("121.385 106.57")


def test_snap_footprints_to_grid_writes_whole_nanometres(ecc83):
    before = _raw_ats(ecc83)
    result = _tools()["snap_footprints_to_grid"](str(ecc83), list(before), 0.1)
    assert result["status"] == "ok", result
    moved = _moved(ecc83, before)
    assert not {r: a for r, a in moved.items() if LONG_DECIMALS.search(a)}
    assert moved["P7"] == "169.585 132.67"


def test_confirm_autoplacement_writes_whole_nanometres(ecc83):
    before = _raw_ats(ecc83)
    tools = _tools()
    prop = tools["propose_autoplacement"](str(ecc83), refs=["C1", "C2", "P5", "P6"], spacing_mm=0.7, edge_clearance_mm=0.3)
    result = tools["confirm_autoplacement"](prop["revision_token"])
    assert result["status"] == "confirmed", result
    moved = _moved(ecc83, before)
    assert not {r: a for r, a in moved.items() if LONG_DECIMALS.search(a)}
    assert moved["P5"].startswith("124.635 93.52")


def test_confirm_placement_optimization_writes_whole_nanometres(ecc83):
    before = _raw_ats(ecc83)
    token = "t341-opt"
    # A proposal as propose_placement_optimization stores it (board-local poses); C1 keeps its angle.
    placement._PENDING_PLACEMENTS[token] = (str(ecc83), {"C1": (20.2, 9.525, 90.0)}, time.time() + 600)
    result = _tools()["confirm_placement_optimization"](token)
    assert result["status"] == "confirmed", result
    assert _moved(ecc83, before) == {"C1": "141.485 99.695 90"}


def test_confirm_schematic_import_stages_at_whole_nanometres(tmp_path):
    """add_footprint_from_file takes board-relative mm and adds the origin back: on the rung-1
    board (origin 128.5, 90.0) a staged y of 10.001 came back as (10.001 - 90.0) + 90.0."""
    from boardproof import schematic_import as si
    from tests._fixture_copy import copy_fixture
    from tests.test_schematic_import import NAME, RUNG1

    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = tmp_path / "proj" / f"{NAME}.kicad_pcb"
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "out", staging_origin=(200.0, 10.001))
    assert proposal["status"] == "proposed", proposal
    result = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert result["status"] == "imported", result
    ats = _raw_ats(tmp_path / "out" / pcb.name)
    assert ats, "no footprint read back"
    assert not {r: a for r, a in ats.items() if LONG_DECIMALS.search(a)}
    assert ats["C1"].startswith("200 10.001")


def test_align_footprints_writes_whole_nanometres(ecc83):
    before = _raw_ats(ecc83)
    result = _tools()["align_footprints"](str(ecc83), ["P5", "P6", "R1", "R2"], "x", "min")
    assert result["status"] == "ok", result
    moved = _moved(ecc83, before)
    assert moved["P6"] == "125.095 93.98"
    assert moved["R2"] == "130.715 95.885 180"


def test_distribute_footprints_writes_whole_nanometres(ecc83):
    before = _raw_ats(ecc83)
    result = _tools()["distribute_footprints"](str(ecc83), ["P5", "R1", "R2", "P6"], "x")
    assert result["status"] == "ok", result
    moved = _moved(ecc83, before)
    assert moved["R1"] == "139.911667 107.95 -90"
    assert not {r: a for r, a in moved.items() if LONG_DECIMALS.search(a)}


def test_pack_footprints_densely_writes_whole_nanometres(ecc83):
    before = _raw_ats(ecc83)
    result = _tools()["pack_footprints_densely"](str(ecc83), ["P5", "R1", "R2", "P6", "C1"], 0.2)
    assert result["status"] in ("ok", "partial"), result
    moved = _moved(ecc83, before)
    assert moved["P6"] == "156.015 93.98"  # packed at the board's clearance, not 0.2 (issue 378)
    assert not {r: a for r, a in moved.items() if LONG_DECIMALS.search(a)}
