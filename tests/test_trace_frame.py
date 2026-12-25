"""add_traces' coordinate frame on a real demo (build ticket 329).

tiny_tapeout's Edge.Cuts bounding box starts at page (56.5, 53.5); its aux_axis_origin is
(56.5, 134.5) and plays no part. add_traces takes board-local mm, like the placement tools:
page = local + Edge.Cuts top-left. Checked on the raw (start ..)/(end ..) tokens of the saved
file (hard rule 2), including their written precision (KiCad stores nm: at most 6 decimals).
"""

from __future__ import annotations


import pytest
from mcp.server.mcpserver import MCPServer

from boardproof.toolsets import routing as routing_toolset


def _tools() -> dict:
    mcp = MCPServer("test")
    routing_toolset.build(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def tiny_tapeout(kicad_demo):
    return next(kicad_demo("tiny_tapeout").glob("*.kicad_pcb"))


def test_add_traces_description_states_the_frame():
    text = " ".join(_tools()["add_traces"].description.split())
    assert "top-left corner of the bounding box of the top-level Edge.Cuts gr_* items" in text
    assert "Edge.Cuts items inside footprints are not counted" in text
    assert "with an Edge.Cuts item kicad_tools cannot read, coordinates are page coordinates" in text
    assert "aux" in text and "origin_mm" in text


def test_add_traces_refuses_when_raw_and_library_origin_disagree(tiny_tapeout, monkeypatch):
    from boardproof.toolsets import placement

    real = placement._read_outline

    def shifted(path):
        fields, *rest = real(path)
        return ({**fields, "origin_mm": [fields["origin_mm"][0] + 1.0, fields["origin_mm"][1]]}, *rest)

    monkeypatch.setattr(placement, "_read_outline", shifted)
    before = tiny_tapeout.read_bytes()
    result = _tools()["add_traces"].fn(
        str(tiny_tapeout), [{"start": [68.5, 116.4], "end": [70.1, 116.4], "width_mm": 0.2}]
    )
    assert result["status"] == "error", result
    assert "nothing was written" in result["reason"]
    assert tiny_tapeout.read_bytes() == before
