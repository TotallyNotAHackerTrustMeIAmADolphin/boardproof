"""Issue 412: pcb_run_drc and propose_dangling_copper_removal return their measured wall time and
announce, once per call and before the kicad-cli run, what the expected duration is based on, through
the MCP progress notifications verify_board uses (issue 323)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.client.client import Client

from boardproof.server import build_server

from tests._table import pick

CASES = [("verification", "pcb_run_drc"), ("routing", "propose_dangling_copper_removal")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("toolset", "tool"), pick(CASES, 1))
async def test_a_missing_board_still_carries_the_wall_time(toolset: str, tool: str, tmp_path: Path) -> None:
    async with Client(build_server(), mode="auto") as client:
        await client.call_tool("load_toolset", {"name": toolset})
        result = await client.call_tool(tool, {"pcb_path": str(tmp_path / "missing.kicad_pcb")})
    out = result.structured_content or json.loads(result.content[0].text)
    assert out["status"] == "incomplete"
    assert out["wall_time_s"] >= 0
    plan = out["progress"]["plan"]
    assert " MB board" not in plan and "board of unknown size" in plan, "no invented size for a missing file"
