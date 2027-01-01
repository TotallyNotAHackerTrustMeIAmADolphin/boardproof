"""The aesthetic goal and hand routing come first in what an agent reads before its first track (issue 922)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from mcp import Client

from boardproof.server import build_server

SKILL = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "kicad-pcb"
GOAL = "make the board aesthetic, and run tracks of one direction together as bundles"


def _text(name: str) -> str:
    return " ".join((SKILL / name).read_text(encoding="utf-8").split())


def test_the_routing_guide_states_the_goal_and_hand_routing_before_any_router() -> None:
    main, routing = _text("SKILL.md"), _text("routing.md")
    assert main.lower().index(GOAL) < main.index("## The order")
    assert routing.lower().index(GOAL) < routing.index("propose_route_with_retry")
    assert main.index("**Route by hand, area by area:**") < main.index("propose_route_with_retry` writes")
    for text in (main, routing):
        assert "eye for hand routing" in text and "`render_board_routing`" in text
        assert "Rendering is secondary" not in text and "human aid only" not in text


def test_the_server_says_it_before_the_first_track() -> None:
    server = build_server()

    async def work() -> tuple[dict, str]:
        async with Client(server) as client:
            answer = json.loads((await client.call_tool("load_toolset", {"name": "routing"})).content[0].text)
            await client.call_tool("load_toolset", {"name": "diagnostics"})
            tools = {t.name: t for t in (await client.list_tools()).tools}
            return answer, tools["render_board_routing"].description

    answer, description = asyncio.run(work())
    text = server.instructions or ""
    assert text.index("Route by hand first") and "aesthetic" in text
    assert "aesthetic" in answer["how_to_route"] and "render_board_routing" in answer["how_to_route"]
    assert "while routing by hand" in description.split(".")[0]
