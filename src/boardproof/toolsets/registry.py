"""Lazy-loading registry for MCP toolsets.

See docs/ARCHITECTURE.md "Tool design conventions" — toolsets are named groups
of related tools (schematic, pcb, sourcing, verification, ...). Only a
small starter kit is registered with the running MCPServer at startup;
the rest register themselves on demand via `load_toolset(name)`, so the
tool-schema token cost scales with what a session actually uses.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import Callable

from mcp.server.mcpserver import MCPServer

# A toolset builder registers its tools onto the given server (typically
# via repeated `mcp.add_tool(fn, name=...)` calls) and returns the list of
# tool names it registered, so the registry can remove exactly those on
# unload.
ToolsetBuilder = Callable[[MCPServer], list[str]]

# Names of toolsets to load at the start, separated by commas (issue 724).
STARTUP_ENV = "BOARDPROOF_TOOLSETS"


def startup_names() -> list[str]:
    """The names in BOARDPROOF_TOOLSETS, each once, in their order; none when it is unset."""
    names = (part.strip() for part in os.environ.get(STARTUP_ENV, "").split(","))
    # A value that is not valid UTF-8 arrives with surrogates, which no answer can carry.
    return list(dict.fromkeys(n.encode("utf-8", "replace").decode("utf-8") for n in names if n))


@dataclass
class _Toolset:
    name: str
    description: str
    build: ToolsetBuilder
    loaded: bool = False
    registered_tools: list[str] = field(default_factory=list)


class ToolsetRegistry:
    def __init__(self, mcp: MCPServer) -> None:
        self._mcp = mcp
        self._toolsets: dict[str, _Toolset] = {}
        self._unknown: list[str] = []  # names asked for at the start that no toolset has

    def register(self, name: str, description: str, build: ToolsetBuilder) -> None:
        if name in self._toolsets:
            raise ValueError(f"toolset '{name}' already registered")
        self._toolsets[name] = _Toolset(name=name, description=description, build=build)

    def list_toolsets(self) -> list[dict]:
        listed = [
            {"name": ts.name, "description": ts.description, "loaded": ts.loaded}
            for ts in self._toolsets.values()
        ]
        return listed + [
            {"name": name, "description": self._unknown_text(), "loaded": False, "unknown": True}
            for name in self._unknown
        ]

    def _unknown_text(self) -> str:
        return (f"No such toolset: {STARTUP_ENV} names it, so nothing was loaded for it. "
                f"Known toolsets: {', '.join(sorted(self._toolsets))}.")

    def load_at_start(self, names: list[str]) -> None:
        """Load the named toolsets; an unknown name is logged and listed, and the rest still load."""
        for name in names:
            if name in self._toolsets:
                self.load_toolset(name)
            else:
                self._unknown.append(name)
                print(f"boardproof: {name!r}: {self._unknown_text()}", file=sys.stderr, flush=True)

    def toolset_of(self, tool_name: str) -> str:
        """The toolset a loaded tool belongs to; ``core`` for the always-available tools."""
        for ts in self._toolsets.values():
            if tool_name in ts.registered_tools:
                return ts.name
        return "core"

    def load_toolset(self, name: str) -> dict:
        ts = self._toolsets.get(name)
        if ts is None:
            return {"error": f"unknown toolset '{name}'", "available": sorted(self._toolsets)}
        if ts.loaded:
            return {"status": "already_loaded", "toolset": name, "tools": ts.registered_tools}
        ts.registered_tools = ts.build(self._mcp)
        ts.loaded = True
        return {"status": "loaded", "toolset": name, "tools": ts.registered_tools}

    def unload_toolset(self, name: str) -> dict:
        ts = self._toolsets.get(name)
        if ts is None:
            return {"error": f"unknown toolset '{name}'", "available": sorted(self._toolsets)}
        if not ts.loaded:
            return {"status": "not_loaded", "toolset": name}
        for tool_name in ts.registered_tools:
            self._mcp.remove_tool(tool_name)
        ts.registered_tools = []
        ts.loaded = False
        return {"status": "unloaded", "toolset": name}
