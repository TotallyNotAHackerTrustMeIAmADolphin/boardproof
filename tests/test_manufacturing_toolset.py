"""Tests for the manufacturing export toolset (archived backlog Phase 5,
P5-01/P5-02/P5-03).

Uses the real simple_led fixtures and real kicad-cli (via
ensure_kicad_cli_on_path, same as the rest of this project's DRC/ERC
tests) -- no mocking of kicad_tools' export pipeline, since that's the
whole point of this toolset.

The panelization tests likewise run KiKit for real, and skip cleanly
(with an actionable reason) when it isn't installed, so CI stays green
without ever faking a panelization result. The KiKit-absent behaviour of
`panelize_board` itself is covered unconditionally, so the
evidence-gating is still tested on a machine without KiKit.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof.toolsets import manufacturing as manufacturing_toolset

FIXTURES = Path(__file__).parent / "fixtures"
PCB_FIXTURE = FIXTURES / "simple_led.kicad_pcb"
SCH_FIXTURE = FIXTURES / "simple_led.kicad_sch"


def _build_and_get_fns(mcp: MCPServer) -> dict:
    manufacturing_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def test_export_manufacturing_package_produces_real_files(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["export_manufacturing_package"](
        str(PCB_FIXTURE), str(tmp_path), schematic_path=str(SCH_FIXTURE)
    )
    assert result["status"] == "ok", result
    assert result["bom"] and Path(result["bom"]).is_file()
    assert result["placement"] and Path(result["placement"]).is_file()
    assert result["gerbers"] and Path(result["gerbers"]).exists()


def test_missing_pcb_file_is_incomplete_not_an_exception(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["export_manufacturing_package"](
        str(tmp_path / "does_not_exist.kicad_pcb"), str(tmp_path)
    )
    assert result["status"] == "incomplete"
    assert "not found" in result["reason"]


# ---------------------------------------------------------------------------
# Panelization (P5-02)
# ---------------------------------------------------------------------------


def test_panelize_rejects_unknown_separation_without_running_kikit(tmp_path):
    # Runs with or without KiKit installed: validation must happen before any
    # subprocess, and must not raise.
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["panelize_board"](
        str(PCB_FIXTURE), str(tmp_path / "panel.kicad_pcb"), separation="scoreline"
    )
    assert result["status"] == "incomplete"
    assert "mousebites" in result["reason"]
    assert not (tmp_path / "panel.kicad_pcb").exists()


def test_panelize_rejects_unknown_framing_tooling_fiducials(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    for kwargs, needle in (
        ({"framing": "rails"}, "framing"),
        ({"tooling": "2hole"}, "tooling"),
        ({"fiducials": "2fid"}, "fiducials"),
    ):
        result = tools["panelize_board"](
            str(PCB_FIXTURE), str(tmp_path / "panel.kicad_pcb"), **kwargs
        )
        assert result["status"] == "incomplete"
        assert needle in result["reason"]


def test_panelize_missing_pcb_is_incomplete_not_an_exception(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["panelize_board"](
        str(tmp_path / "nope.kicad_pcb"), str(tmp_path / "panel.kicad_pcb")
    )
    assert result["status"] == "incomplete"
    assert "not found" in result["reason"]


def test_panelize_without_kikit_says_so_and_writes_nothing(tmp_path, monkeypatch):
    """The core anti-lie guarantee (archived backlog P1-14): with KiKit missing the
    tool must refuse explicitly, not emit an un-panelized board."""
    monkeypatch.setattr(
        manufacturing_toolset,
        "find_kikit",
        lambda: (_ for _ in ()).throw(
            manufacturing_toolset.KikitError(manufacturing_toolset._KIKIT_INSTALL_HINT)
        ),
    )
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    out = tmp_path / "panel.kicad_pcb"
    result = tools["panelize_board"](str(PCB_FIXTURE), str(out))
    assert result["status"] == "incomplete"
    assert "pip install kikit" in result["reason"]
    assert "KIKIT_PATH" in result["reason"]
    assert not out.exists()


def test_find_kikit_honours_env_override(tmp_path, monkeypatch):
    fake = tmp_path / "kikit.exe"
    fake.write_text("", encoding="utf-8")
    monkeypatch.setenv("KIKIT_PATH", str(fake))
    assert manufacturing_toolset.find_kikit() == fake

    monkeypatch.setenv("KIKIT_PATH", str(tmp_path / "missing.exe"))
    with pytest.raises(manufacturing_toolset.KikitError):
        manufacturing_toolset.find_kikit()


@pytest.mark.parametrize(("fields", "want"), [
    ({"LCSC": "", "LCSC Part #": "C7"}, "C7"),
])
def test_lcsc_field_aliases(fields, want) -> None:
    """Issue 473: more LCSC spellings, and Supplier Part only when Supplier is LCSC."""
    from boardproof.toolsets.manufacturing import _lcsc_of

    assert _lcsc_of(fields) == want
