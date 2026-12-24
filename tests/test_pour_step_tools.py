"""Server-level tests for the pour-step tools (ticket 15).

Seam: the MCP call path (``build_server`` + ``Client``). The router, the
kicad-cli grading, the refill and the connectivity runs are replaced ONLY by
monkeypatching ``pour_step.confirm_pour_step`` inside this module with a wrapper
that adds the test seams: the tools themselves expose and forward none.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from mcp.client.client import Client

from boardproof import pour_step
from boardproof.server import build_server
from test_pour_step import FULL, build_board, fake_drc, fake_fill, make_fake_router

@pytest.fixture
def board(tmp_path: Path) -> Path:
    return build_board(tmp_path / "proj")


@pytest.fixture
def forwarded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[dict]:
    """Wrap the step so the test seams are added HERE; returns the kwargs the server passed."""
    seen: list[dict] = []
    original = pour_step.confirm_pour_step

    def seamed(pcb_path, revision_token, **kwargs):
        seen.append(dict(kwargs))
        return original(
            pcb_path, revision_token, **kwargs,
            router=make_fake_router(FULL), drc=fake_drc(),
            fill=fake_fill(tmp_path), connectivity_check=False,
        )

    monkeypatch.setattr(pour_step, "confirm_pour_step", seamed)
    return seen


async def _call(client: Client, tool: str, **kwargs) -> dict:
    result = await client.call_tool(tool, kwargs)
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


def _digest(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*")) if p.is_file()
    }


CONFIRM = dict(parity="not_applicable", parity_reason="fixture board has no schematic")


@pytest.mark.asyncio
async def test_confirm_without_a_pinned_baseline_is_refused_and_writes_nothing(
    board: Path, forwarded: list[dict], tmp_path: Path
) -> None:
    async with Client(build_server(), mode="auto") as client:
        proposal = await _call(
            client, "propose_pour_step", pcb_path=str(board), pours={"GND": "B.Cu"}
        )
        before = _digest(tmp_path)
        out = await _call(
            client, "confirm_pour_step", pcb_path=str(board),
            revision_token=proposal["revision_token"], baseline={}, **CONFIRM,
        )

    assert out["status"] == "incomplete"
    assert "pinned" in out["reason"]
    assert _digest(tmp_path) == before
