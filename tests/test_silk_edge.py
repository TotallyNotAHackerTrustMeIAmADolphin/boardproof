"""Silk against the board edge (issue 416), checked against KiCad's own ``silk_edge_clearance``.

Boards come from the issue 344 helpers: the simple_led fixture with silk-only footprints appended
through the write layer. The fixture's outline is the rectangle 136..161 x 77.5..97.5.
"""

from __future__ import annotations

import json

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, silk_overlap, write_layer
from boardproof.toolsets import verification
from tests.test_silk_overlap import _board, _fp, _line, _uid

# E1's line runs along y=85 from x 158 to 163: it crosses the right edge at x=161.
CROSS = [_fp("E1", (158, 85, 0), "front", [_line("e1", (0, 0), (5, 0))])]
# E2's line runs down x=160.8 (stroke 0.12): its stroke lies 0.14 mm inside the right edge.
NEAR = [_fp("E2", (160.8, 84, 0), "front", [_line("e2", (0, 0), (0, 2))])]


def _kicad_items(pcb) -> set[str]:
    report = kicad_cli.run_drc(pcb)
    return {i["uuid"] for v in report["violations"] if v["type"] == "silk_edge_clearance" for i in v["items"]}


def test_crossing_silk_is_one_finding_with_reference_and_position_and_kicad_agrees(tmp_path):
    pcb = _board(tmp_path, "cross", CROSS)
    result = silk_overlap.find_edge_clearance(pcb, 0.0)
    assert result["status"] in ("complete", "partial")
    [f] = result["findings"]
    assert f["footprint"] == "E1" and f["item"] == _uid("e1") and f["layer"] == "F.SilkS"
    assert f["crosses_edge"] is True and f["gap_mm"] < 0
    assert f["position_mm"] == pytest.approx([161.0, 85.0], abs=1e-6)
    assert _uid("e1") in _kicad_items(pcb)


def test_distance_applies(tmp_path):
    pcb = _board(tmp_path, "near", NEAR)
    [f] = silk_overlap.find_edge_clearance(pcb, 0.2)["findings"]
    assert f["footprint"] == "E2" and f["crosses_edge"] is False and f["gap_mm"] == pytest.approx(0.14)
    assert f["position_mm"] == pytest.approx([160.8, 84.0])
    assert silk_overlap.find_edge_clearance(pcb, 0.1)["findings"] == []


def test_unknown_edge_shape_is_incomplete(tmp_path):
    pcb = _board(tmp_path, "curve", CROSS)
    root = write_layer.load(pcb)
    root.append(parse_string('(gr_curve (pts (xy 136 77.5) (xy 140 70) (xy 150 70) (xy 161 77.5))'
                             ' (stroke (width 0.05) (type solid)) (layer "Edge.Cuts") (uuid "' + _uid("cv") + '"))'))
    write_layer.save(root, pcb)
    result = silk_overlap.find_edge_clearance(pcb, 0.0)
    assert result["status"] == "incomplete" and "curve" in result["reason"]


def test_text_on_edge_cuts_is_incomplete(tmp_path):
    pcb = _board(tmp_path, "edgetext", CROSS)
    root = write_layer.load(pcb)
    root.append(parse_string('(gr_text "X" (at 158 85 0) (layer "Edge.Cuts") (uuid "' + _uid("et") + '")'
                             ' (effects (font (size 1 1) (thickness 0.15))))'))
    write_layer.save(root, pcb)
    result = silk_overlap.find_edge_clearance(pcb, 0.0)
    assert result["status"] == "incomplete" and "gr_text" in result["reason"]


def test_board_without_outline_is_incomplete(tmp_path):
    pcb = _board(tmp_path, "nooutline", CROSS)
    root = write_layer.load(pcb)
    for node in [c for c in root.children if not c.is_atom and c.name.startswith("gr_") and silk_overlap._layer(c) == "Edge.Cuts"]:
        root.remove(node)
    write_layer.save(root, pcb)
    result = silk_overlap.find_edge_clearance(pcb, 0.0)
    assert result["status"] == "incomplete" and "no Edge.Cuts outline" in result["reason"]


def test_unknown_silk_shape_is_listed_not_cleared(tmp_path):
    curve = ('(fp_curve (pts (xy 0 0) (xy 1 1) (xy 2 1) (xy 3 0)) (stroke (width 0.12) (type solid))'
             ' (layer "{layer}") (uuid "' + _uid("fc") + '"))')
    pcb = _board(tmp_path, "silkcurve", [_fp("E3", (150, 85, 0), "front", [curve])])
    result = silk_overlap.find_edge_clearance(pcb, 0.0)
    assert result["status"] == "partial"
    assert any(n["footprint"] == "E3" and n["kind"] == "fp_curve" for n in result["not_checked"])


def test_unreadable_board_is_incomplete(tmp_path):
    assert silk_overlap.find_edge_clearance(tmp_path / "nope.kicad_pcb", 0.0)["status"] == "incomplete"


@pytest.mark.asyncio
async def test_pcb_check_collisions_reports_silk_edge(tmp_path):
    pcb = _board(tmp_path, "tool", CROSS)
    server = MCPServer("test")
    verification.build(server)
    out = json.loads((await server.call_tool("pcb_check_collisions", {"pcb_path": str(pcb)})).content[0].text)
    edge = out["silk_edge"]
    assert edge["clearance_mm"] == 0.0 and [f["footprint"] for f in edge["findings"]] == ["E1"]


def test_edge_end_float_drift_still_closes(tmp_path):
    # issue 420: an arc end 2e-12 mm off the next line's start is one outline point, as in KiCad
    from tests.test_copper_edge import _rounded_cutout

    pcb = _board(tmp_path, "drift", CROSS)
    root = write_layer.load(pcb)
    for text in _rounded_cutout("157.000000000002"):
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    result = silk_overlap.find_edge_clearance(pcb, 0.0)
    assert result["status"] in ("complete", "partial")
    assert [f["footprint"] for f in result["findings"]] == ["E1"]
