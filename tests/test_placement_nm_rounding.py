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
