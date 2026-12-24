"""Tests for the placement toolset (archived backlog Phase 3, P3-01/P3-02/P3-03).

Uses real generated IPC-7351 footprints (via footprint_gen.generate_footprint,
already tested elsewhere) placed onto a real PCB via kicad_tools.schema.PCB,
so alignment/distribution/packing exercise real courtyard geometry, not
synthetic bounding boxes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import write_layer
from boardproof.sourcing.footprint_gen import generate_footprint
from boardproof.toolsets import placement as placement_toolset


def _build_and_get_fns(mcp: MCPServer) -> dict:
    placement_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def chip_footprint(tmp_path) -> Path:
    out = tmp_path / "0402.kicad_mod"
    result = generate_footprint("chip", str(out), size="0402")
    assert result["status"] == "ok", result
    return Path(result["path"])


@pytest.fixture
def board_with_three_chips(tmp_path, chip_footprint) -> str:
    from kicad_tools.schema import PCB

    board = PCB.create(width=100.0, height=100.0)
    board.add_footprint_from_file(chip_footprint, "R1", 10.0, 10.0)
    board.add_footprint_from_file(chip_footprint, "R2", 30.0, 20.0)
    board.add_footprint_from_file(chip_footprint, "R3", 50.0, 5.0)
    pcb_path = tmp_path / "board.kicad_pcb"
    write_layer.save_pcb(board, pcb_path)
    return str(pcb_path)


def test_place_footprints_missing_library_id_reports_error(tmp_path):
    from kicad_tools.schema import PCB

    board = PCB.create()
    pcb_path = tmp_path / "b.kicad_pcb"
    write_layer.save_pcb(board, pcb_path)

    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["place_footprints"](str(pcb_path), [{"reference": "U1", "x": 0, "y": 0}])
    assert result["status"] == "error"
    assert result["errors"]


def test_pack_footprints_densely_produces_collision_free_result(board_with_three_chips):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)

    align_result = tools["align_footprints"](board_with_three_chips, ["R1", "R2", "R3"], "y", "center")
    assert align_result["status"] == "ok"

    result = tools["pack_footprints_densely"](board_with_three_chips, ["R1", "R2", "R3"], min_clearance_mm=0.2)
    # no .kicad_pro: the board rules are unknown, so every pair is packed at the floor and not checked (issue 378)
    assert result["status"] == "partial", result
    assert result["not_checked_count"] == 2
    assert result["post_pack_violation_count"] == 0
