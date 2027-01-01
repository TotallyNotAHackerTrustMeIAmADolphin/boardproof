"""add_traces' coordinate frame on a real demo (build ticket 329).

tiny_tapeout's Edge.Cuts bounding box starts at page (56.5, 53.5); its aux_axis_origin is
(56.5, 134.5) and plays no part. add_traces takes board-local mm, like the placement tools:
page = local + Edge.Cuts top-left. Checked on the raw (start ..)/(end ..) tokens of the saved
file (hard rule 2), including their written precision (KiCad stores nm: at most 6 decimals).
"""

from __future__ import annotations

import re

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof.toolsets import routing as routing_toolset


def _tools() -> dict:
    mcp = MCPServer("test")
    routing_toolset.build(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _raw_segments(text: str) -> list[tuple[str, str, str, str]]:
    return re.findall(
        r"\(segment\s+\(start ([-\d.]+) ([-\d.]+)\)\s+\(end ([-\d.]+) ([-\d.]+)\)", text
    )


@pytest.fixture
def tiny_tapeout(kicad_demo):
    return next(kicad_demo("tiny_tapeout").glob("*.kicad_pcb"))


def test_add_traces_writes_local_plus_outline_corner_without_float_artefacts(tiny_tapeout):
    before = _raw_segments(tiny_tapeout.read_text(encoding="utf-8"))
    result = _tools()["add_traces"].fn(
        str(tiny_tapeout),
        [{"start": [68.5, 116.4], "end": [70.1, 116.4], "width_mm": 0.2, "layer": "F.Cu"}],
    )
    # the demo draws copper text and graphics, which the copper check does not measure (issue 894)
    assert result["status"] == "incomplete" and result["added"] == 1, result
    assert result["copper_check"]["status"] == "incomplete" and not any(result["copper_counts"].values()), result["copper_check"]
    assert result["origin_mm"] == [56.5, 53.5]
    new = [s for s in _raw_segments(tiny_tapeout.read_text(encoding="utf-8")) if s not in before]
    assert new == [("125", "169.9", "126.6", "169.9")]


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


def test_confirm_route_apply_path_writes_no_float_artefacts(tiny_tapeout):
    from boardproof import write_layer

    board = write_layer.load_pcb(tiny_tapeout)
    before = _raw_segments(tiny_tapeout.read_text(encoding="utf-8"))
    routing_toolset._apply_specs_to_board(
        board,
        [{"start": [68.5, 116.4], "end": [70.1, 116.4], "width_mm": 0.2, "layer": "F.Cu", "net": None}],
        [{"x": 68.5, "y": 116.4, "net": None}],
    )
    write_layer.save_pcb(board, tiny_tapeout)
    text = tiny_tapeout.read_text(encoding="utf-8")
    assert [s for s in _raw_segments(text) if s not in before] == [("125", "169.9", "126.6", "169.9")]
    assert re.search(r"\(via\s+\(at 125 169\.9\)", text), "via not at (125 169.9)"
