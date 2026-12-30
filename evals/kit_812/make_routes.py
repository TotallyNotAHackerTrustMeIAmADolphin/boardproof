"""Made routes.txt once: python make_routes.py <new scratch folder>. No run calls it.

Routes the stripped demo of build.py with the server's Freerouting tools (release 2.5.0, FREEROUTING_JAR_PATH)
on a copy without its pour, so that the ground net gets tracks of its own too, and writes the routed tracks
as one S-expression per line. Freerouting does not give the same routes twice: the file is the board.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from mcp import Client

from boardproof import server, write_layer

import build


async def main(folder: Path) -> None:
    root = build.unrouted(folder)
    root.children = [c for c in root.children if c.name != "zone"]
    board = folder / build.BOARD
    write_layer.save(root, board)
    async with Client(server.build_server()) as client:
        await client.call_tool("load_toolset", {"name": "routing"})

        async def call(name: str, **args) -> dict:
            return json.loads((await client.call_tool(name, args)).content[0].text)

        proposal = await call("propose_route_with_freerouting", pcb_path=str(board), max_passes=30)
        applied = await call("confirm_route", pcb_path=str(board), revision_token=proposal["revision_token"])
    if applied["status"] != "confirmed" or applied["drc_after"]["unconnected_count"] != 0:
        sys.exit(f"kit: not routed: {applied}")
    routed = write_layer.load(board)
    lines = [write_layer.serialise(c, compact=True).strip() for c in routed.children if c.name in build.TRACKS]
    if any("\n" in line for line in lines):
        sys.exit("kit: a node does not fit on one line")
    (build.KIT / "routes.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{len(lines)} tracks written")


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]).resolve()))
