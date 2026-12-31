"""Issue 865: the progress messages of the long checks reach a real MCP client.

The server runs as its own process and is talked to over stdio, with a real kicad-cli and the real gate, so that
each message is sent from the thread that really reports it: since the gate's DRC runs run in parallel (issue 402)
that is a thread AnyIO did not start."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from mcp.client.client import Client
from mcp.client.stdio import StdioServerParameters

from boardproof import kicad_cli

requires_kicad_cli = pytest.mark.skipif(kicad_cli.find_kicad_cli() is None, reason="kicad-cli not found")

FIXTURES = Path(__file__).parent / "fixtures"
SRC = Path(__file__).parents[1] / "src"
GATE = ["verify_board", "run_pre_order_check"]


def _project(tmp_path: Path) -> Path:
    (tmp_path / "project").mkdir()
    for src in FIXTURES.glob("simple_led.*"):
        shutil.copy(src, tmp_path / "project" / src.name)
    return tmp_path / "project" / "simple_led.kicad_pcb"


async def _call(tmp_path: Path, tool: str, arguments: dict, toolset: str | None, on_progress) -> dict:
    env = {**os.environ, "PYTHONPATH": str(SRC), "BOARDPROOF_USAGE_LOG": "off"}
    server = StdioServerParameters(command=sys.executable, args=["-m", "boardproof.server"], env=env, cwd=str(tmp_path))
    async with Client(server, mode="auto") as client:
        if toolset:
            await client.call_tool("load_toolset", {"name": toolset})
        result = await client.call_tool(tool, arguments, progress_callback=on_progress)
    return result.structured_content or json.loads(result.content[0].text)


def _arguments(tool: str, tmp_path: Path) -> dict:
    arguments = {"pcb_path": str(_project(tmp_path)), "parity": "not_applicable", "parity_reason": "no schematic is graded here"}
    if tool == "run_pre_order_check":
        arguments["output_dir"] = str(tmp_path / "order")
    return arguments


@requires_kicad_cli
@pytest.mark.asyncio
@pytest.mark.parametrize("tool", GATE)
async def test_the_plan_and_every_run_of_the_gate_arrive(tool: str, tmp_path: Path) -> None:
    seen: list[tuple[float, str]] = []

    async def on_progress(progress, _total, message):
        seen.append((progress, message))

    out = await _call(tmp_path, tool, _arguments(tool, tmp_path), None, on_progress)

    assert "NoEventLoopError" not in json.dumps(out)
    if "progress" in out:
        assert out["progress"]["callback_error"] is None
    messages = [message for _, message in seen]
    assert messages and messages[0].startswith("plan: "), messages
    planned = int(messages[0].split()[1])
    assert planned > 1
    assert [m.split()[1] for m in messages[1:]] == [str(n) for n in range(1, planned + 1)], messages
    assert [progress for progress, _ in seen] == list(range(planned + 1))


@requires_kicad_cli
@pytest.mark.asyncio
async def test_a_tool_that_reports_once_delivers_its_plan(tmp_path: Path) -> None:
    seen: list[str] = []

    async def on_progress(_progress, _total, message):
        seen.append(message)

    out = await _call(tmp_path, "pcb_run_drc", {"pcb_path": str(_project(tmp_path))}, "verification", on_progress)

    assert out["progress"]["callback_error"] is None
    assert seen == [out["progress"]["plan"]]


@requires_kicad_cli
@pytest.mark.asyncio
async def test_a_client_that_asks_for_no_progress_gets_none_and_no_error_is_recorded(tmp_path: Path) -> None:
    out = await _call(tmp_path, "verify_board", _arguments("verify_board", tmp_path), None, None)

    assert out["progress"]["callback_error"] is None
    assert len(out["progress"]["runs"]) > 1
