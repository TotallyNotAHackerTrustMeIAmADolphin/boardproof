"""Tell a client of either protocol era that the list of tools changed (issue 944).

``ctx.notify_tools_changed()`` reaches ``subscriptions/listen`` streams only (2026-07-28). A client on the
``initialize`` handshake has none: it was told nothing after ``load_toolset`` and never saw the tools.
"""

from __future__ import annotations

from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.mcpserver import Context, MCPServer


def install(mcp: MCPServer) -> None:
    """Declare ``tools.listChanged`` in the answer to ``initialize``, where the SDK says false."""
    server = mcp._lowlevel_server
    options = server.create_initialization_options
    server.create_initialization_options = lambda: options(NotificationOptions(tools_changed=True))  # type: ignore[method-assign]


async def announce(ctx: Context) -> None:
    """Call in the handler, so that the client is told before it gets the answer."""
    await ctx.notify_tools_changed()
    try:
        session = ctx.session
    except ValueError:  # called in-process, outside a request: there is no connection to tell
        return
    await session.send_tool_list_changed()  # the SDK drops this one on a connection that has `listen`
