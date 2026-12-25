"""The placement writers write footprint (at x y) tokens at KiCad's 1 nm (issue 341).

kicad_tools' footprint position setter writes ``local + board_origin`` as a raw float sum, and
the anchor writers got ``local + origin`` page targets: on ecc83 (origin 121.285, 90.17) a
local x of 0.1 became ``121.38499999999999``. Checked on the raw (at ...) tokens (hard rule 2).
"""

from __future__ import annotations

import re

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
