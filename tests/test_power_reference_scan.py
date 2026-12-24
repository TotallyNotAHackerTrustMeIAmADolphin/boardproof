"""Reference numbers of add_labels kind power: the tree scan's guards, fail-closed reads, PWR_FLAG, project name
(GitHub issue 183, former issue 141). Fixtures are built through the tools on ``tmp_path``; the unreadable child is a
child file deleted after it was attached (no sheet text is edited)."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, symbol_libs
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools():
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _power(kind_text="power:GND"):
    return [{"kind": "power", "text": kind_text, "x": 50.8, "y": 50.8}]


def _scan_with(monkeypatch, tmp_path, found=None, raises=None):
    sheet = tmp_path / "s.kicad_sch"  # never read: discover_projects is replaced

    def fake(_path):
        if raises:
            raise raises
        return found

    monkeypatch.setattr(sheet_authoring, "discover_projects", fake)
    return schematic_toolset._highest_power_numbers(sheet)


def test_the_scan_refuses_a_project_around_the_sheet_that_does_not_read_whole(monkeypatch, tmp_path):
    with pytest.raises(schematic_toolset._ReferenceScanUnreadable, match="does not read whole"):
        _scan_with(monkeypatch, tmp_path, {"contains": [], "excluded": [], "unreadable": ["/p/x.kicad_sch: sheet file missing"]})


def test_the_scan_refuses_two_projects_holding_the_sheet(monkeypatch, tmp_path):
    class T:
        files: list = []

    with pytest.raises(schematic_toolset._ReferenceScanUnreadable, match="several projects"):
        _scan_with(monkeypatch, tmp_path, {"contains": [("/a/a.kicad_sch", T()), ("/b/b.kicad_sch", T())], "excluded": [], "unreadable": []})


def test_the_scan_refuses_when_the_project_lookup_raises(monkeypatch, tmp_path):
    with pytest.raises(schematic_toolset._ReferenceScanUnreadable, match="could not be looked up"):
        _scan_with(monkeypatch, tmp_path, raises=RuntimeError("boom"))


def test_a_library_symbol_that_fails_to_load_is_a_structured_refusal(tmp_path, monkeypatch):
    from kicad_tools.schematic.models.schematic import Schematic

    root = Path(project_toolset._project_create(str(tmp_path / "bad"), "demo")["schematic_path"])

    def boom(self, lib_id):
        raise RuntimeError("library file damaged")

    monkeypatch.setattr(Schematic, "_load_symbol_def", boom)
    monkeypatch.setattr(symbol_libs, "_global_tables", list)  # a user's global table would name the file, and the patched lookup is not used
    before = root.read_bytes()
    got = _tools()["add_labels"](str(root), _power())
    assert got["status"] == "incomplete" and got["code"] == "reference_prefix_unknown", got
    assert "library file damaged" in got["reason"] and root.read_bytes() == before
