"""Issue 264 slice 2: the placement optimization reports
the courtyard collisions in which a footprint they moved takes part: a measurement, never a pass claim."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import placement_anchor, write_layer
from tests import test_placement_toolset
from tests.test_placement_toolset import _build_and_get_fns
from tests._project import give_project


@pytest.fixture
def chip_footprint(tmp_path) -> Path:
    return test_placement_toolset.chip_footprint.__wrapped__(tmp_path)


def _tools() -> dict:
    return _build_and_get_fns(MCPServer("test"))


def _board(tmp_path: Path, chip: Path, spots: dict[str, tuple[float, float]]) -> str:
    from kicad_tools.schema import PCB

    board = PCB.create(width=100.0, height=100.0)
    for ref, (x, y) in spots.items():
        board.add_footprint_from_file(chip, ref, x, y)
    path = tmp_path / "b.kicad_pcb"
    write_layer.save_pcb(board, path)
    give_project(path)
    return str(path)


def _pairs(result: dict) -> list[list[str]]:
    return [c["between"] for c in result["collisions"]]


def _nudged(path: str, ref: str) -> tuple[float, float, float]:
    """The raw page pose of ref moved 1 mm right (stays inside the outline)."""
    part = next(p for p in placement_anchor.read_parts(write_layer.load(Path(path))) if p.reference == ref)
    return (part.at[0] + 1.0, part.at[1], part.angle)


def _cannot_run(monkeypatch) -> None:
    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(placement_anchor, "moved_collisions", boom)


def _assert_not_measured(result: dict) -> None:
    assert result["collision_check"] == "not_measured" and "boom" in result["collision_reason"], result
    assert "collisions_count" not in result and "collisions" not in result


# --- placement optimization -----------------------------------------------------------------------


@pytest.fixture
def stub_placer(monkeypatch):
    from boardproof.routers import kicad_placer_tools as placer

    state = {"delta": {}}
    monkeypatch.setattr(placer, "placer_problem", lambda: None)
    monkeypatch.setattr(placer, "run_place_simple",
                        lambda trial, out, refs, seed=0, timeout=0: {"output_pcb": trial, "report": {}, "elapsed_s": 0, "router_version": "t"})
    monkeypatch.setattr(placer, "placement_delta", lambda trial, out: state["delta"])
    return state


def test_optimization_propose_and_confirm_carry_the_collision_fields(tmp_path, chip_footprint, stub_placer):
    path = _board(tmp_path, chip_footprint, {"M": (30, 30), "D": (60, 60)})
    tools = _tools()
    stub_placer["delta"] = {"M": _nudged(path, "M")}
    proposal = tools["propose_placement_optimization"](path)
    assert proposal["status"] == "pending_confirmation", proposal
    assert proposal["collision_check"] == "measured" and proposal["collisions_count"] == 0, proposal
    done = tools["confirm_placement_optimization"](proposal["revision_token"])
    assert done["status"] == "confirmed" and done["collision_check"] == "measured" and done["collisions_count"] == 0, done


def test_optimization_cannot_run_says_not_measured(tmp_path, chip_footprint, stub_placer, monkeypatch):
    path = _board(tmp_path, chip_footprint, {"M": (30, 30), "D": (60, 60)})
    tools = _tools()
    stub_placer["delta"] = {"M": _nudged(path, "M")}
    _cannot_run(monkeypatch)
    proposal = tools["propose_placement_optimization"](path)
    assert proposal["status"] == "pending_confirmation"
    _assert_not_measured(proposal)
    _assert_not_measured(tools["confirm_placement_optimization"](proposal["revision_token"]))


# --- existed_before and the written revision (review follow-ups) ----------------------------------


def test_confirm_lists_the_collisions_of_the_written_revision(tmp_path, chip_footprint, stub_placer, monkeypatch):
    path = _board(tmp_path, chip_footprint, {"M": (30, 30), "D": (60, 60)})
    tools = _tools()
    stub_placer["delta"] = {"M": _nudged(path, "M")}
    proposal = tools["propose_placement_optimization"](path)
    assert proposal["status"] == "pending_confirmation", proposal
    d = next(p for p in placement_anchor.read_parts(write_layer.load(Path(path))) if p.reference == "D")
    real = placement_anchor.write_poses
    # the written file differs from the proposed pose: M lands on D
    monkeypatch.setattr(placement_anchor, "write_poses", lambda p, targets: real(p, {r: (d.at[0], d.at[1], t[2]) for r, t in targets.items()}))
    done = tools["confirm_placement_optimization"](proposal["revision_token"], detail=True)
    assert done["status"] == "incomplete" and done["applied"] == ["M"] and set(done["copper_hits"]) == {"M"}, done
    assert _pairs(done) == [["D", "M"]] and done["collisions"][0]["existed_before"] is False, done
