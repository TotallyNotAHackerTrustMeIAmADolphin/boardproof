"""Issue 412: pcb_run_drc and propose_dangling_copper_removal return their measured wall time and
announce, once per call and before the kicad-cli run, what the expected duration is based on, through
the MCP progress notifications verify_board uses (issue 323)."""

from __future__ import annotations

import shutil
import json
from pathlib import Path

import pytest
from mcp.client.client import Client

from boardproof.server import build_server

from boardproof import kicad_cli

FIXTURES = Path(__file__).parent / "fixtures"

CASES = [("verification", "pcb_run_drc"), ("routing", "propose_dangling_copper_removal")]


def _report() -> dict:
    return {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


@pytest.mark.asyncio
@pytest.mark.parametrize(("toolset", "tool"), CASES)
async def test_wall_time_and_one_announcement_before_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, toolset: str, tool: str
) -> None:
    for src in FIXTURES.glob("simple_led.*"):
        shutil.copy(src, tmp_path / src.name)
    seen: list[str] = []
    seen_at_run: list[int] = []

    def fake_drc(_board, **_kwargs) -> dict:
        seen_at_run.append(len(seen))
        return _report()

    monkeypatch.setattr(kicad_cli, "run_drc", fake_drc)

    async def on_progress(_progress, _total, message):
        seen.append(message)

    async with Client(build_server(), mode="auto") as client:
        await client.call_tool("load_toolset", {"name": toolset})
        result = await client.call_tool(
            tool, {"pcb_path": str(tmp_path / "simple_led.kicad_pcb")}, progress_callback=on_progress
        )
    out = result.structured_content or json.loads(result.content[0].text)
    assert isinstance(out["wall_time_s"], float) and out["wall_time_s"] >= 0
    assert len(seen) == 1, seen
    assert seen_at_run and seen_at_run[0] == 1, "the announcement precedes the first kicad-cli run"
    assert "MB board" in seen[0] and "expected duration" in seen[0]
    assert "105 s under load" in seen[0] and "cause not measured" in seen[0], "the source's caveats stay"
    if tool == "propose_dangling_copper_removal":
        assert "refill takes longer" in seen[0] and "was not measured" in seen[0]
    assert out["progress"] == {"plan": seen[0], "callback_error": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(("toolset", "tool"), CASES)
async def test_a_missing_board_still_carries_the_wall_time(toolset: str, tool: str, tmp_path: Path) -> None:
    async with Client(build_server(), mode="auto") as client:
        await client.call_tool("load_toolset", {"name": toolset})
        result = await client.call_tool(tool, {"pcb_path": str(tmp_path / "missing.kicad_pcb")})
    out = result.structured_content or json.loads(result.content[0].text)
    assert out["status"] == "incomplete"
    assert out["wall_time_s"] >= 0
    plan = out["progress"]["plan"]
    assert " MB board" not in plan and "board of unknown size" in plan, "no invented size for a missing file"
