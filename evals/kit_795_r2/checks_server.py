"""Group B of round 2: round 1's checking tools, without the order files `run_pre_order_check` writes.

That check exports fresh order files into its output folder. Group B must make its order files with
kicad-cli like group A, so this script removes what the call wrote. The server's code is unchanged.
`--list` prints the tool names an MCP client is given and exits.
"""

from __future__ import annotations

import asyncio
import functools
import shutil
import sys
from pathlib import Path

import round1_checks_server as round1


def without_order_files(tool):
    """The same tool; a folder it filled is emptied again. A folder that held something before stays."""

    def emptied(kwargs) -> Path | None:
        given = kwargs.get("output_dir")
        folder = Path(given) if isinstance(given, str) and given else None
        return folder if folder and (not folder.exists() or not any(folder.iterdir())) else None

    original = tool.fn

    @functools.wraps(original)
    async def wrapped(*args, **kwargs):
        folder = emptied(kwargs)
        try:
            result = original(*args, **kwargs)
            return await result if asyncio.iscoroutine(result) else result
        finally:
            if folder and folder.is_dir():
                shutil.rmtree(folder)

    tool.fn = wrapped
    tool.is_async = True


# round 1's list names one tool that the server of round 2 no longer has (ticket 800)
REMOVED = frozenset({"get_unrouted_nets"})


async def build():
    round1.TOOLS = round1.TOOLS - REMOVED
    mcp = await round1.build()
    without_order_files(mcp._tool_manager.get_tool("run_pre_order_check"))
    return mcp


if __name__ == "__main__":
    built = asyncio.run(build())
    if "--list" in sys.argv[1:]:
        print("\n".join(asyncio.run(round1.listed(built))))
        sys.exit(0)
    built.run()
