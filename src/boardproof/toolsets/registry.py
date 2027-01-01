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


def how_to_look(loaded: list[str]) -> dict:
    """One line for the ``load_toolset`` answer of the sets that change a project: where the pictures and
    the comparisons of before and after are (issue 863: agents wrote their own)."""
    sch, pcb = "schematic" in loaded, bool({"placement", "routing"} & set(loaded))
    if not (sch or pcb):
        return {}
    pictures = (["render_schematic_diagnostic", "render_region"] if sch else []) + (
        ["render_board_region", "render_board_routing"] if pcb else [])
    compare = (["diff_schematic (symbols and nets only)"] if sch else []) + (
        ["compare_board_revisions (copper, not footprint moves; load_toolset verification)"] if pcb else [])
    window = " Window: query_board_window." if "routing" in loaded else ""  # the set that has it
    return {"look": f"Pictures: load_toolset diagnostics ({', '.join(pictures)}). Before/after: {', '.join(compare)}.{window}"}


@dataclass
class _Toolset:
    name: str
    description: str
    build: ToolsetBuilder
    loaded: bool = False
    registered_tools: list[str] = field(default_factory=list)
    at_start: tuple[str, ...] = ()  # tools of this set that are registered from the start (issue 849)
    status: Callable[[], dict] | None = None  # further keys of the load_toolset answer
    calls: list[tuple] | None = None  # what build() registered, kept for a set with tools at the start


class ToolsetRegistry:
    def __init__(self, mcp: MCPServer) -> None:
        self._mcp = mcp
        self._toolsets: dict[str, _Toolset] = {}
        self._unknown: list[str] = []  # names asked for at the start that no toolset has

    def register(self, name: str, description: str, build: ToolsetBuilder,
                 status: Callable[[], dict] | None = None) -> None:
        if name in self._toolsets:
            raise ValueError(f"toolset '{name}' already registered")
        self._toolsets[name] = _Toolset(name=name, description=description, build=build, status=status)

    def add_at_start(self, tools: dict[str, tuple[str, ...]]) -> None:
        """Register single tools of toolsets without loading the sets: ``{toolset: (tool, ...)}``.
        ``load_toolset`` adds the rest of a set, ``unload_toolset`` leaves these. A set that is not
        installed here is skipped; a tool its set does not register is an error."""
        for name, wanted in tools.items():
            ts = self._toolsets.get(name)
            if ts is None:
                continue
            found = dict(self._calls(ts))
            for tool_name in wanted:
                self._add(*found[tool_name])
            ts.at_start = tuple(wanted)
            ts.registered_tools = list(wanted)

    def _add(self, fn: Callable, args: tuple, kwargs: dict) -> None:
        self._mcp.add_tool(fn, *args, **kwargs)

    def _calls(self, ts: _Toolset) -> list[tuple[str, tuple]]:
        """``(tool name, (fn, args, kwargs))`` of what ``ts.build`` registers, without registering it.
        Built once, so that a tool at the start and the rest of its set share one build."""
        if ts.calls is None:
            calls: list[tuple] = []
            own = self._mcp.__dict__.get("add_tool")  # the gate wrapper, where one is installed
            self._mcp.add_tool = lambda fn, *a, **k: calls.append(  # type: ignore[method-assign]
                (k.get("name") or fn.__name__, (fn, a, k)))
            try:
                ts.build(self._mcp)
            finally:
                if own is None:
                    del self._mcp.__dict__["add_tool"]
                else:
                    self._mcp.add_tool = own  # type: ignore[method-assign]
            ts.calls = calls
        return ts.calls

    def list_toolsets(self) -> list[dict]:
        listed = [
            {"name": ts.name, "description": ts.description, "loaded": ts.loaded,
             **({"already_there": list(ts.at_start)} if ts.at_start and not ts.loaded else {})}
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
        if ts.at_start:
            calls = self._calls(ts)
            for tool_name, call in calls:
                if tool_name not in ts.at_start:
                    self._add(*call)
            ts.registered_tools = [tool_name for tool_name, _ in calls]
        else:
            ts.registered_tools = ts.build(self._mcp)
        ts.loaded = True
        return {"status": "loaded", "toolset": name, "tools": ts.registered_tools}

    def next_step(self, answers: list[tuple[str, str | None]]) -> dict:
        """One line of the ``load_toolset`` answer, from this call's own ``(name, status)`` pairs alone: which
        tools a client has is not known here. A client lists new tools after the agent's next step at the
        earliest (issue 942), and not at all in some cases (issue 944), so nothing is promised. The example
        is a tool of the first set this call loaded that is not one of its single tools of the start."""
        for name, status in answers:
            if status != "loaded":
                continue
            ts = self._toolsets[name]
            example = next((tool for tool in ts.registered_tools if tool not in ts.at_start), None)
            if example is not None:
                return {"next_step": (
                    "The tools of a loaded set are listed with your next step at the earliest: make one more call, "
                    f"then search by name, e.g. {example}; if that still finds nothing, say so to the owner.")}
        if any(status in ("loaded", "already_loaded") for _, status in answers):
            return {"next_step": (
                "For a tool of the set that is not in your list, make one more call, then search again by name (the "
                "names are under `tools`); if that still finds nothing, say so to the owner.")}
        return {}

    def further(self, name: str) -> dict:
        """Further keys of the answer of ``load_toolset`` for this set. It may run subprocesses: not
        part of ``load_toolset`` itself, which the server's start calls too."""
        ts = self._toolsets.get(name)
        return ts.status() if ts is not None and ts.status is not None else {}

    def unload_toolset(self, name: str) -> dict:
        ts = self._toolsets.get(name)
        if ts is None:
            return {"error": f"unknown toolset '{name}'", "available": sorted(self._toolsets)}
        if not ts.loaded:
            return {"status": "not_loaded", "toolset": name}
        for tool_name in ts.registered_tools:
            if tool_name not in ts.at_start:
                self._mcp.remove_tool(tool_name)
        ts.registered_tools = list(ts.at_start)
        ts.loaded = False
        return {"status": "unloaded", "toolset": name, **({"kept": list(ts.at_start)} if ts.at_start else {})}
