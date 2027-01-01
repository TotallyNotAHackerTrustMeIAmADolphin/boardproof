"""Issue 264 slice 1: place_footprints reports the courtyard collisions in which a footprint it moved takes part:
a measurement, never a pass claim."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import placement_anchor, write_layer
from boardproof.toolsets import placement as placement_toolset
from tests import test_placement_toolset, test_unmeasured_footprints
from tests.test_placement_toolset import _build_and_get_fns
from tests._project import give_project


@pytest.fixture
def chip_footprint(tmp_path) -> Path:
    return test_placement_toolset.chip_footprint.__wrapped__(tmp_path)


@pytest.fixture
def board_with_three_chips(tmp_path, chip_footprint) -> str:
    return test_placement_toolset.board_with_three_chips.__wrapped__(tmp_path, chip_footprint)


@pytest.fixture
def logo_board(tmp_path) -> Path:
    return test_unmeasured_footprints.board.__wrapped__(tmp_path)


def _tools() -> dict:
    return _build_and_get_fns(MCPServer("test"))


def _pairs(result: dict) -> list[list[str]]:
    return [c["between"] for c in result["collisions"]]


def _stack_board(tmp_path: Path, chip_footprint: Path, n: int) -> str:
    """n chips at one spot (they collide with each other) and a mover M1 elsewhere."""
    from kicad_tools.schema import PCB

    board = PCB.create(width=100.0, height=100.0)
    for i in range(n):
        board.add_footprint_from_file(chip_footprint, f"S{i}", 10.0, 10.0)
    board.add_footprint_from_file(chip_footprint, "M1", 60.0, 60.0)
    path = tmp_path / "stack.kicad_pcb"
    write_layer.save_pcb(board, path)
    give_project(path)
    return str(path)


# --- place_footprints -----------------------------------------------------------------------------


def test_place_footprints_reports_a_move_into_a_collision(board_with_three_chips):
    result = _tools()["place_footprints"](board_with_three_chips, [{"reference": "R2", "x": 10.0, "y": 10.0}], detail=True)
    assert result["status"] == "incomplete" and set(result["copper_hits"]) == {"R2"}, result  # pads on pads (issue 894)
    assert result["collision_check"] == "measured"
    assert _pairs(result) == [["R1", "R2"]] and result["collisions_count"] == 1
    assert result["collisions"][0]["existed_before"] is False


def test_place_footprints_with_no_collision_says_zero_measured_not_ok(board_with_three_chips):
    result = _tools()["place_footprints"](board_with_three_chips, [{"reference": "R2", "x": 80.0, "y": 80.0}])
    assert result["collision_check"] == "measured" and result["collisions_count"] == 0 and result["collisions"] == []


def test_only_collisions_of_a_moved_footprint_are_listed(tmp_path, chip_footprint):
    path = _stack_board(tmp_path, chip_footprint, 3)  # S0, S1, S2 collide with each other
    result = _tools()["place_footprints"](path, [{"reference": "M1", "x": 80.0, "y": 80.0}])
    assert result["collisions_count"] == 0, result


def test_a_collision_that_existed_before_is_marked(tmp_path, chip_footprint):
    path = _stack_board(tmp_path, chip_footprint, 1)
    # S0 moves 0.1 mm: it overlapped nothing; then M1 moves onto it, then S0 moves again while still overlapping
    tools = _tools()
    tools["place_footprints"](path, [{"reference": "M1", "x": 10.0, "y": 10.0}])
    result = tools["place_footprints"](path, [{"reference": "M1", "x": 10.1, "y": 10.0}])
    assert result["collisions"][0]["existed_before"] is True, result


def test_a_new_footprint_that_lands_on_another_is_reported(tmp_path, chip_footprint, board_with_three_chips):
    result = _tools()["place_footprints"](
        board_with_three_chips, [{"reference": "R9", "library_id": str(chip_footprint), "x": 10.0, "y": 10.0}])
    assert _pairs(result) == [["R1", "R9"]], result


def test_the_list_is_cut_at_20_and_detail_lists_all(tmp_path, chip_footprint):
    path = _stack_board(tmp_path, chip_footprint, 21)
    spec = [{"reference": "M1", "x": 10.0, "y": 10.0}]
    short = _tools()["place_footprints"](path, spec)
    assert short["collisions_count"] == 21 and len(short["collisions"]) == 20 and short["collisions_truncated"] is True
    full = _tools()["place_footprints"](path, [{"reference": "M1", "x": 10.0, "y": 10.0, "rotation": 0}], detail=True)
    assert len(full["collisions"]) == 21 and "collisions_truncated" not in full


def test_a_partial_answer_keeps_every_collision(tmp_path, chip_footprint):
    path = _stack_board(tmp_path, chip_footprint, 21)
    result = _tools()["place_footprints"](path, [{"reference": "M1", "x": 10.0, "y": 10.0}, {"x": 1, "y": 1}])
    assert result["status"] == "incomplete" and result["errors"] and len(result["collisions"]) == 21, result


def test_an_unmeasured_footprint_is_named_never_read_as_clear(logo_board):
    result = _tools()["place_footprints"](str(logo_board), [{"reference": "R1", "x": 12.0, "y": 15.0}])
    assert result["collisions_not_measured"] == ["LOGO1"], result


def test_a_check_that_cannot_run_says_not_measured_and_has_no_count(board_with_three_chips, monkeypatch):
    # the collision check alone: what the outline check cannot measure is refused (issue 862)
    monkeypatch.setattr(placement_anchor, "moved_collisions", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    result = _tools()["place_footprints"](board_with_three_chips, [{"reference": "R2", "x": 10.0, "y": 10.0}])
    assert result["status"] == "incomplete" and result["collision_check"] == "not_measured", result
    assert "collisions_count" not in result and "collisions" not in result and "boom" in result["collision_reason"]


# --- review follow-ups: the cut, the full lists of decision answers ---------------------------------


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


def test_the_registered_descriptions_name_the_fields():
    mcp = MCPServer("test")
    placement_toolset.build(mcp)
    text = {t.name: t.description for t in mcp._tool_manager.list_tools()}["place_footprints"]  # type: ignore[attr-defined]
    assert placement_anchor.COLLISION_NOTE in text and "collisions_count" in text and "detail=true" in text
    for word in ("routed", "done", "complete", "finished", "clean", "verified", "ready", "connected", "passes"):
        assert word not in placement_anchor.COLLISION_NOTE.lower().split()
