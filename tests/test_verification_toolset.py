"""Tests for the verification toolset (src/boardproof/toolsets/verification.py).

Runs tools through the real MCPServer.call_tool path (not the bare
functions) so the toolset registration contract from registry.py is
exercised too, not just the underlying logic.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof.toolsets import verification

FIXTURES = Path(__file__).parent / "fixtures"
PCB_FIXTURE = FIXTURES / "simple_led.kicad_pcb"


@pytest.fixture
def mcp() -> MCPServer:
    server = MCPServer("test")
    verification.build(server)
    return server


async def _call(mcp: MCPServer, name: str, **kwargs) -> dict:
    result = await mcp.call_tool(name, kwargs)
    return json.loads(result.content[0].text)


@pytest.mark.asyncio
async def test_pcb_run_drc_missing_file_is_incomplete_not_an_exception(mcp: MCPServer) -> None:
    out = await _call(mcp, "pcb_run_drc", pcb_path=str(FIXTURES / "nope.kicad_pcb"))
    assert out["status"] == "incomplete"
    assert "reason" in out


@pytest.mark.asyncio
async def test_pcb_check_placement_missing_file_is_incomplete_not_an_exception(mcp: MCPServer) -> None:
    out = await _call(mcp, "pcb_check_placement", pcb_path=str(FIXTURES / "nope.kicad_pcb"))
    assert out["status"] == "incomplete"
    assert "reason" in out


@pytest.mark.asyncio
async def test_pcb_check_collisions_missing_file_is_incomplete(mcp: MCPServer) -> None:
    out = await _call(mcp, "pcb_check_collisions", pcb_path=str(FIXTURES / "nope.kicad_pcb"))
    assert out["status"] == "incomplete"


# ---------------------------------------------------------------------------
# Design-rule provenance (archived backlog P1-18 + P1-21)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_manufacturer_is_incomplete_and_names_what_exists(mcp: MCPServer) -> None:
    for tool, kwargs in (
        ("pcb_check_placement", {"pcb_path": str(PCB_FIXTURE)}),
        ("pcb_check_collisions", {"pcb_path": str(PCB_FIXTURE)}),
        ("pcb_validate_proposed_placements", {"pcb_path": str(PCB_FIXTURE), "placements": {}}),
        ("pcb_check_manufacturability", {"pcb_paths": [str(PCB_FIXTURE)]}),
    ):
        out = await _call(mcp, tool, manufacturer="acme-pcb", **kwargs)
        assert out["status"] == "incomplete", tool
        assert "jlcpcb" in out["reason"], tool
