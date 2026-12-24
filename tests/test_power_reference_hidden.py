"""Hidden Reference of power symbols and a way to hide or show a Reference (GitHub issue 202).

Reproduction: ``add_symbols`` and ``add_labels`` placed a power symbol (``power:GND``, reference ``#PWR01``) with a
visible Reference text, while every stock KiCad power symbol hides its Reference and KiCad hides it on each power
symbol it places (measured on all installed demo sheets: no ``#`` reference is visible). ``set_properties`` refused
the Reference, so no tool could hide it. Fixtures are built through the tools on ``tmp_path``.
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


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _fresh(tmp_path, name="p") -> Path:
    return Path(project_toolset._project_create(str(tmp_path / name), "demo")["schematic_path"])


def test_noop_hide_writes_nothing(tmp_path, tools):
    sch = _fresh(tmp_path)
    assert tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1"}])["status"] == "ok"
    before = sch.read_bytes()
    got = tools["set_properties"](str(sch), [{"reference": "R1", "set": {"Reference": {"hidden": False}}}])
    assert got["status"] == "ok"
    assert sch.read_bytes() == before


def test_tool_text_and_skill_say_it():
    text = schematic_toolset.build.__module__  # keep the module imported for the pins below
    assert text
    root = Path(__file__).resolve().parent.parent
    skill = (root / ".claude" / "skills" / "kicad-schematic" / "SKILL.md").read_text(encoding="utf-8")
    src = (root / "src" / "boardproof" / "toolsets" / "schematic.py").read_text(encoding="utf-8")
    assert "Reference hidden (issue 202)" in src
    assert "its #PWR Reference text is hidden, issue 202" in src
    assert "There is deliberately no opt-out" in src
    assert "its Reference text and its hidden state stay as they are" in src
    assert "there is deliberately no opt-out" in skill
    assert "set: {Reference: {hidden: true|false}}" in src
    assert "A placed power symbol (a Reference starting with #) has its Reference text hidden by `add_symbols` and `add_labels`" in skill
    assert '"Reference": {"hidden": true}' in skill
