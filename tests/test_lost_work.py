"""Audit of what every edit goes through (issue 857): no call loses work that is not its own, and a
put-back that fails is named.

Projects are built through the tools on ``tmp_path``; the second writer and the failures are
injected at the write layer's own seams.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _project(tmp_path: Path) -> Path:
    """A root sheet with R1, as the tools make it."""
    sch = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    added = _tools()["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"}])
    assert added["status"] == "ok", added
    return sch


def test_a_file_that_happens_to_have_the_temporary_name_of_a_sheet_survives(tmp_path):
    sch = _project(tmp_path)
    other = sch.with_name(sch.name + ".utf8.tmp")  # another server process writing this sheet used this very name
    other.write_bytes(b"not this call's file")
    result = _tools()["add_labels"](str(sch), [{"kind": "label", "x": 50.8, "y": 46.99, "text": "X", "snap": False}])
    assert result["status"] == "ok", result
    assert other.read_bytes() == b"not this call's file"
