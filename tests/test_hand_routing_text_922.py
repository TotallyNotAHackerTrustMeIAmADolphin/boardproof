"""What an agent reads before it routes: the aesthetic goal, the router for the bulk, then the hand work (issue 922)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from mcp import Client

from boardproof.server import build_server

SKILL = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "kicad-pcb"
GOAL = "make the board aesthetic, and run tracks of one direction together as bundles"
START = "0 open nets and 0 DRC errors is the start of "
BY_HAND = "sked to route by hand, route by hand"


def _text(name: str) -> str:
    return " ".join((SKILL / name).read_text(encoding="utf-8").split())


def test_the_routing_guide_states_the_goal_then_the_router_then_the_hand_work() -> None:
    main, routing = _text("SKILL.md"), _text("routing.md")
    assert main.lower().index(GOAL) < main.index("## The order")
    assert routing.lower().index(GOAL) < routing.index("propose_route_with_retry")
    assert main.index("the router does the bulk") < main.index(START) < main.index("**The hand work:**")
    assert "writing a router, instead of finishing by hand is the known mistake" in main
    for text in (main, routing):
        assert "eye for hand routing" in text and "`render_board_routing`" in text
        assert BY_HAND in text and "`lock_copper`" in text
        assert "Rendering is secondary" not in text and "human aid only" not in text
    assert "look at a picture" not in _text("placement.md")


def test_the_server_says_it_before_the_first_track() -> None:
    server = build_server()

    async def work() -> tuple[dict, str, str]:
        async with Client(server) as client:
            answer = json.loads((await client.call_tool("load_toolset", {"name": "routing"})).content[0].text)
            listed = (await client.call_tool("list_toolsets", {})).content
            await client.call_tool("load_toolset", {"name": "diagnostics"})
            tools = {t.name: t for t in (await client.list_tools()).tools}
            return answer, " ".join(c.text for c in listed), tools["render_board_routing"].description

    answer, toolsets, description = asyncio.run(work())
    for text in (server.instructions or "", answer["how_to_route"]):
        assert "aesthetic" in text and START in text and "known mistake" in text and BY_HAND in text
    for name in ("render_board_routing", "propose_track_window_clear", "propose_via_edits", "lock_copper"):
        assert name in answer["how_to_route"]
    assert "lock_copper locked=false" in answer["how_to_route"]
    assert "lay and lock critical nets by hand" in (server.instructions or "")
    assert "finishing by hand" in toolsets and "render_board_routing" in toolsets
    assert "while routing by hand" in description.split(".")[0]
