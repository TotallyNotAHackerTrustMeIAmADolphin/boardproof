"""Issue 782: every read-only tool states, in ``read_only_answers.tsv``, what its "nothing found" leaves out.

A new read-only tool fails here until someone has answered that for it. The test does not check that the answer is true.
"""

from __future__ import annotations

import importlib
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from boardproof.server import build_server

TOOLSETS = ("copilot", "diagnostics", "library", "manufacturing", "placement", "project", "routing", "schematic", "simulation",
            "sourcing", "verification")
TABLE = Path(__file__).parent / "read_only_answers.tsv"


def _read_only(mcp: MCPServer) -> set[str]:
    return {t.name for t in mcp._tool_manager.list_tools() if t.annotations and t.annotations.read_only_hint}  # type: ignore[attr-defined]


def test_every_read_only_tool_states_what_it_leaves_out() -> None:
    names = _read_only(build_server())
    for name in TOOLSETS:
        mcp = MCPServer("answers")
        importlib.import_module(f"boardproof.toolsets.{name}").build(mcp)
        names |= _read_only(mcp)
    rows = [line.split("\t") for line in TABLE.read_text(encoding="utf-8").splitlines()[1:]]
    assert all(len(row) == 4 and all(row) for row in rows)
    listed = [row[0] for row in rows]
    assert len(listed) == len(set(listed))
    assert set(listed) == names, {"without a row": sorted(names - set(listed)), "no such read-only tool": sorted(set(listed) - names)}


def test_every_toolset_module_is_looked_at() -> None:
    folder = Path(importlib.import_module("boardproof.toolsets").__file__).parent
    assert {p.stem for p in folder.glob("*.py")} - {"__init__", "registry"} == set(TOOLSETS)
