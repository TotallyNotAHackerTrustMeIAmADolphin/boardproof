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
from tests._project import give_project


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
    give_project(pcb_path)
    return str(pcb_path)


def test_build_registers_expected_tools():
    mcp = MCPServer("test")
    names = placement_toolset.build(mcp)
    assert set(names) == {
        "place_footprints",
        "score_part_rotations",
        "lock_footprints",
        "list_footprint_groups",
        "render_board_placement",
        "move_reference_designators_to_layer",
        "propose_reference_text_placement",
        "confirm_reference_text_placement",
        "propose_connector_pin_labels",
        "confirm_connector_pin_labels",
        "propose_board_texts",
        "confirm_board_texts",
        "propose_board_title_block",
        "confirm_board_title_block",
        "propose_testpoint_placement",
        "confirm_testpoint_placement",
        "propose_autoplacement",
        "confirm_autoplacement",
        "propose_placement_optimization",
        "confirm_placement_optimization",
        "propose_decoupling_placement",
        "confirm_decoupling_placement",
        "propose_passive_placement",
        "confirm_passive_placement",
    }


def test_place_footprints_adds_and_moves(tmp_path, chip_footprint):
    from kicad_tools.schema import PCB

    board = PCB.create(width=100.0, height=100.0)
    pcb_path = tmp_path / "b.kicad_pcb"
    write_layer.save_pcb(board, pcb_path)
    give_project(pcb_path)

    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)

    result = tools["place_footprints"](
        str(pcb_path),
        [{"reference": "R1", "library_id": str(chip_footprint), "x": 10.0, "y": 10.0}],
        detail=True,
    )
    assert result["status"] == "ok", result
    assert result["placed"] == ["R1"]

    move_result = tools["place_footprints"](str(pcb_path), [{"reference": "R1", "x": 20.0, "y": 20.0}], detail=True)
    assert move_result["status"] == "ok"
    assert move_result["moved"] == ["R1"]

    reloaded = PCB.load(pcb_path)
    assert reloaded.get_footprint("R1").position == (20.0, 20.0)


def test_place_footprints_missing_library_id_reports_error(tmp_path):
    from kicad_tools.schema import PCB

    board = PCB.create()
    pcb_path = tmp_path / "b.kicad_pcb"
    write_layer.save_pcb(board, pcb_path)
    give_project(pcb_path)

    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["place_footprints"](str(pcb_path), [{"reference": "U1", "x": 0, "y": 0}])
    assert result["status"] == "error"
    assert result["errors"]


def test_move_reference_designators_to_layer(board_with_three_chips):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["move_reference_designators_to_layer"](board_with_three_chips, ["R1"], "F.Fab")
    assert result["status"] == "ok", result
    assert result["moved_count"] >= 1


def test_move_reference_designators_to_layer_show_hidden(board_with_three_chips):
    from boardproof import raw_geometry, silk_overlap, write_layer

    pcb_path = board_with_three_chips
    root = write_layer.load(pcb_path)
    for fp in root.children:
        if not fp.is_atom and fp.name == "footprint" and raw_geometry.reference_of(fp) == "R1":
            prop = next(c for c in fp.children if not c.is_atom and c.name == "property" and str(c.values[0]) == "Reference")
            prop.append(write_layer.parse_string("(hide yes)"))
            break
    write_layer.save(root, pcb_path)

    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)

    bad = tools["move_reference_designators_to_layer"](pcb_path, ["R1"], "F.SilkS", show_hidden="yes")
    assert bad["status"] == "error"

    default_res = tools["move_reference_designators_to_layer"](pcb_path, ["R1"], "F.SilkS")
    assert default_res["status"] == "ok" and "shown_count" not in default_res
    reloaded = write_layer.load(pcb_path)
    fp_r1 = next(c for c in reloaded.children if not c.is_atom and c.name == "footprint" and raw_geometry.reference_of(c) == "R1")
    prop_r1 = next(c for c in fp_r1.children if not c.is_atom and c.name == "property" and str(c.values[0]) == "Reference")
    assert silk_overlap._hidden(prop_r1) is True

    shown_res = tools["move_reference_designators_to_layer"](pcb_path, ["R1"], "F.SilkS", show_hidden=True)
    assert shown_res["status"] == "ok" and shown_res["shown_count"] == 1
    reloaded2 = write_layer.load(pcb_path)
    fp_r1_2 = next(c for c in reloaded2.children if not c.is_atom and c.name == "footprint" and raw_geometry.reference_of(c) == "R1")
    prop_r1_2 = next(c for c in fp_r1_2.children if not c.is_atom and c.name == "property" and str(c.values[0]) == "Reference")
    assert silk_overlap._hidden(prop_r1_2) is False


def test_propose_then_confirm_autoplacement(board_with_three_chips):
    from kicad_tools.schema import PCB

    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)

    proposal = tools["propose_autoplacement"](board_with_three_chips, ["R1", "R2", "R3"])
    assert proposal["status"] == "pending_confirmation", proposal
    token = proposal["revision_token"]
    proposed_positions = proposal["proposed_positions"]
    assert set(proposed_positions) == {"R1", "R2", "R3"}

    before = {r: PCB.load(board_with_three_chips).get_footprint(r).position for r in ["R1", "R2", "R3"]}

    confirm = tools["confirm_autoplacement"](token)
    assert confirm["status"] == "confirmed", confirm

    board = PCB.load(board_with_three_chips)
    for ref in ["R1", "R2", "R3"]:
        pos = board.get_footprint(ref).position
        assert pos != before[ref] or proposed_positions[ref]["x"] == before[ref][0]

    # A second confirm with the same token must fail -- consumed already.
    second = tools["confirm_autoplacement"](token)
    assert second["status"] == "error"


def test_propose_autoplacement_does_not_modify_board_until_confirmed(board_with_three_chips):
    from kicad_tools.schema import PCB

    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)

    before = {r: PCB.load(board_with_three_chips).get_footprint(r).position for r in ["R1", "R2", "R3"]}
    tools["propose_autoplacement"](board_with_three_chips, ["R1", "R2", "R3"])
    after = {r: PCB.load(board_with_three_chips).get_footprint(r).position for r in ["R1", "R2", "R3"]}
    assert before == after


def test_confirm_autoplacement_unknown_token():
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["confirm_autoplacement"]("does-not-exist")
    assert result["status"] == "error"


def test_confirm_placement_optimization_unknown_token():
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp)
    result = tools["confirm_placement_optimization"]("does-not-exist")
    assert result["status"] == "error"


@pytest.mark.needs_krt
def test_real_placer_propose_then_confirm_writes_exactly_the_proposed_poses(tmp_path):
    """End to end with the real place_simple on a fixture copy (a few seconds)."""
    from boardproof.routers import kicad_placer_tools as placer
    from tests import _krt
    from tests._fixture_copy import copy_fixture

    _krt.require_placer()
    work = tmp_path / "board"
    copy_fixture(Path(__file__).parent / "fixtures" / "golden_attiny1616_board", work)
    pcb = work / "golden_attiny1616_board.kicad_pcb"
    tools = _build_and_get_fns(MCPServer("test"))
    before = pcb.read_bytes()
    proposal = tools["propose_placement_optimization"](str(pcb))
    assert proposal["status"] == "pending_confirmation", proposal
    assert pcb.read_bytes() == before  # propose never touches the source
    ox, oy = proposal["origin_mm"]
    assert tools["confirm_placement_optimization"](proposal["revision_token"])["status"] == "confirmed"
    written, _ = placer._raw_poses(pcb)
    for ref, pose in proposal["proposed_positions"].items():
        x, y, a = written[ref]
        assert (x - ox, y - oy) == pytest.approx((pose["x"], pose["y"]), abs=1e-3), ref
        turn = (a - pose["rotation"]) % 360.0
        assert min(turn, 360.0 - turn) < 1e-3, ref


def test_confirm_decoupling_placement_claims_no_drc():
    """Its confirm runs no DRC, so its description must not say one judges the revision (issue 761 review)."""
    mcp = MCPServer("test")
    placement_toolset.build(mcp)
    tool = next(t for t in mcp._tool_manager.list_tools() if t.name == "confirm_decoupling_placement")
    assert "DRC" not in tool.description
