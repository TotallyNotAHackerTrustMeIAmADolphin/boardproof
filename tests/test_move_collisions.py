"""Issue 264 slice 1: place_footprints, propose/confirm_move_group and pack_footprints_densely report the
courtyard collisions in which a footprint they moved takes part: a measurement, never a pass claim."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import placement_anchor, write_layer
from tests import test_placement_toolset, test_unmeasured_footprints
from tests.test_placement_toolset import _build_and_get_fns
from boardproof import group_edit
from boardproof.toolsets import placement as placement_toolset


@pytest.fixture
def chip_footprint(tmp_path) -> Path:
    return test_placement_toolset.chip_footprint.__wrapped__(tmp_path)


@pytest.fixture
def logo_board(tmp_path) -> Path:
    return test_unmeasured_footprints.board.__wrapped__(tmp_path)


def _tools() -> dict:
    return _build_and_get_fns(MCPServer("test"))


def _stack_board(tmp_path: Path, chip_footprint: Path, n: int) -> str:
    """n chips at one spot (they collide with each other) and a mover M1 elsewhere."""
    from kicad_tools.schema import PCB

    board = PCB.create(width=100.0, height=100.0)
    for i in range(n):
        board.add_footprint_from_file(chip_footprint, f"S{i}", 10.0, 10.0)
    board.add_footprint_from_file(chip_footprint, "M1", 60.0, 60.0)
    path = tmp_path / "stack.kicad_pcb"
    write_layer.save_pcb(board, path)
    return str(path)


# --- place_footprints -----------------------------------------------------------------------------


def test_a_partial_answer_keeps_every_collision(tmp_path, chip_footprint):
    path = _stack_board(tmp_path, chip_footprint, 21)
    result = _tools()["place_footprints"](path, [{"reference": "M1", "x": 10.0, "y": 10.0}, {"x": 1, "y": 1}])
    assert result["status"] == "partial" and len(result["collisions"]) == 21, result


def test_an_unmeasured_footprint_is_named_never_read_as_clear(logo_board):
    result = _tools()["place_footprints"](str(logo_board), [{"reference": "R1", "x": 150.0, "y": 90.0}])
    assert result["collisions_not_measured"] == ["LOGO1"], result


def test_move_group_without_a_collision_counts_zero(group_board, tmp_path):
    found = group_edit.propose_move_group(group_board, ["pair"], 0.0, 10.0, tmp_path / "out")
    assert found["collisions_count"] == 0 and found["collisions"] == []


def test_move_group_names_what_it_could_not_measure(logo_board, tmp_path):
    found = group_edit.propose_move_group(logo_board, ["pair"], 1.0, 2.0, tmp_path / "out")
    assert found["collisions_not_measured"] == ["LOGO1"], found


def test_a_refused_move_group_proposal_carries_no_collision_fields(group_board, tmp_path):
    found = group_edit.propose_move_group(group_board, ["outer"], 1.0, 0.0, tmp_path / "out")
    assert found["status"] == "refused" and "collisions" not in found


# --- review follow-ups: the cut, the full lists of decision answers ---------------------------------


def _packed_row(tmp_path: Path, chip_footprint: Path) -> str:
    from kicad_tools.schema import PCB

    board = PCB.create(width=100.0, height=100.0)
    for i in range(22):
        board.add_footprint_from_file(chip_footprint, f"R{i + 1}", 10.0 + 3.0 * i, 10.0)
    path = tmp_path / "row.kicad_pcb"
    write_layer.save_pcb(board, path)
    return str(path)


def test_a_pack_whose_verification_failed_lists_every_collision(tmp_path, chip_footprint, monkeypatch):
    path = _packed_row(tmp_path, chip_footprint)
    refs = [f"R{i + 1}" for i in range(22)]
    real, calls = write_layer.load_pcb, []

    def second_fails(p):
        calls.append(p)
        if len(calls) > 1:
            raise RuntimeError("no verification")
        return real(p)

    monkeypatch.setattr(write_layer, "load_pcb", second_fails)
    result = _tools()["pack_footprints_densely"](path, refs, min_clearance_mm=-0.9)
    assert "verification failed" in result["reason"] and result["collisions_count"] > 20, result
    assert len(result["collisions"]) == result["collisions_count"]


@pytest.mark.parametrize(("n", "cut"), [(0, False), (20, False), (21, True)])
def test_the_cut_boundary(n, cut):
    report = {"collision_check": "measured", "collisions": [{"between": [f"A{i}", "B"], "existed_before": False} for i in range(n)]}
    out = placement_anchor.collision_fields(report, False)
    assert out["collisions_count"] == n and len(out["collisions"]) == min(n, 20) and out.get("collisions_truncated", False) is cut
    assert len(placement_anchor.collision_fields(report, True)["collisions"]) == n


# --- the helper and the wording -------------------------------------------------------------------


def test_the_report_text_makes_no_claim():
    text = placement_anchor.COLLISION_NOTE.lower()
    for word in ("routed", "done", "complete", "finished", "clean", "verified", "ready", "connected", "passes"):
        assert word not in text


@pytest.mark.parametrize("tool", ["place_footprints", "pack_footprints_densely", "propose_move_group", "confirm_move_group"])
def test_the_registered_descriptions_name_the_fields(tool):
    mcp = MCPServer("test")
    placement_toolset.build(mcp)
    text = {t.name: t.description for t in mcp._tool_manager.list_tools()}[tool]  # type: ignore[attr-defined]
    assert placement_anchor.COLLISION_NOTE in text and "collisions_count" in text and "detail=true" in text
    for word in ("routed", "done", "complete", "finished", "clean", "verified", "ready", "connected", "passes"):
        assert word not in placement_anchor.COLLISION_NOTE.lower().split()
