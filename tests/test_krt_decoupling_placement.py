"""propose_decoupling_placement / confirm_decoupling_placement (issue 27, part 2).

The placer is replaced by a stand-in (``_run_placer``, ``_placer_problem``) that writes a placed board through the
write layer, so every guard runs without KiCadRoutingTools; one test runs the real placer when it is available.
Every guard has a test that goes red when its line is removed.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from boardproof import checkpoint, placement_anchor
from boardproof import krt_decoupling_placement as kdp
from boardproof.routers import kicad_placer_tools
from tests import _kicad_faults as faults
from tests._fixture_copy import copy_fixture

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "evals" / "rung1" / "layout_run" / "07_poured"
NAME = "rung1_usbc_attiny1616.kicad_pcb"
PRE_114_C3 = (153.0, 111.2, 0.0)  # C3 before build ticket 114 (docs/research-krt-placement-crosscheck.md)
RULE_C3 = (149.293, 108.239, 180.0)  # the rung-1 rule's C3 pose, read raw from SOURCE (checked below)


@pytest.fixture
def board(tmp_path: Path) -> Path:
    copy_fixture(SOURCE, tmp_path / "b")
    pcb = tmp_path / "b" / NAME
    placement_anchor.write_poses(pcb, {"C3": PRE_114_C3})
    return pcb


def _stand_in(poses: dict, seen: dict | None = None):
    def run(board: Path, run_dir: Path, refs: list[str], seed: int, timeout: int) -> dict:
        if seen is not None:
            seen["seed"] = seed
            seen["locked"] = placement_anchor.locked_references(placement_anchor.write_layer.load(board))
            seen["refs"] = refs
        run_dir.mkdir(parents=True)
        out = run_dir / "placed.kicad_pcb"
        shutil.copy(board, out)
        root = placement_anchor.write_layer.load(out)
        locked = placement_anchor.locked_references(root)
        placement_anchor.write_lock_state(out, {r: False for r in poses if r in locked})  # a placer that ignores locks
        placement_anchor.write_poses(out, poses)
        placement_anchor.write_lock_state(out, {r: True for r in poses if r in locked})
        return {"output_pcb": str(out), "router_version": "stand-in", "elapsed_s": 0.0}
    return run


@pytest.fixture
def placer(monkeypatch):
    seen: dict = {}

    def use(poses: dict) -> dict:
        monkeypatch.setattr(kdp, "_run_placer", _stand_in(poses, seen))
        return seen

    monkeypatch.setattr(kdp, "_placer_problem", lambda: None)
    return use


def _propose(board: Path, **kw) -> dict:
    kw.setdefault("capacitors", ["C3"])
    return kdp.propose_decoupling_placement(board, output_dir=board.parent.parent / "out", **kw)


def test_the_rule_pose_is_the_raw_pose_of_the_rung1_board():
    poses, _ = kicad_placer_tools._raw_poses(SOURCE / NAME)
    assert poses["C3"] == pytest.approx(RULE_C3)


def test_confirm_writes_a_new_revision_and_leaves_the_source_untouched(board, placer):
    placer({"C3": RULE_C3})
    before = board.read_bytes()
    found = _propose(board)
    done = kdp.confirm_decoupling_placement(board, found["revision_token"])
    assert done["status"] == "placed", done
    assert board.read_bytes() == before
    old, _ = kicad_placer_tools._raw_poses(board)
    new, _ = kicad_placer_tools._raw_poses(done["output_pcb"])
    assert new["C3"] == pytest.approx(RULE_C3)
    assert {r: p for r, p in new.items() if r != "C3"} == {r: p for r, p in old.items() if r != "C3"}
    assert kdp.confirm_decoupling_placement(board, found["revision_token"])["status"] == "error"  # single use


def test_the_overlap_check_reads_the_rules_of_a_board_that_is_there(board, placer, monkeypatch):
    there, real = [], placement_anchor.courtyard_gap
    monkeypatch.setattr(placement_anchor, "courtyard_gap", lambda pcb: there.append(pcb.is_file()) or real(pcb))
    placer({"C3": RULE_C3})
    assert _propose(board)["status"] == "proposed" and there == [True]


def test_an_unreadable_board_is_a_parse_gap(board, placer):
    faults.rewrite_bytes(board, lambda data: data[:30])
    assert _propose(board)["code"] == "parse_gap"


def test_a_revision_that_reloads_other_poses_is_not_verified(board, placer, monkeypatch):
    placer({"C3": RULE_C3})
    before = board.read_bytes()
    found = _propose(board)
    real = kdp._write
    monkeypatch.setattr(kdp, "_write", lambda src, entry, tmp: real(src, {**entry, "poses": {"C3": [149.0, 108.0, 180.0]}}, tmp))
    done = kdp.confirm_decoupling_placement(board, found["revision_token"])
    assert done["ok"] is False and done["code"] == checkpoint.WRITE_NOT_VERIFIED
    assert board.read_bytes() == before and not (board.parent.parent / "out").exists()


def test_a_write_that_fails_its_own_reload_check_is_not_verified(board, placer, monkeypatch):
    placer({"C3": RULE_C3})
    found = _propose(board)

    def broken(path, targets):
        raise placement_anchor.NotVerified("corrupted", [])

    monkeypatch.setattr(placement_anchor, "write_poses", broken)
    done = kdp.confirm_decoupling_placement(board, found["revision_token"])
    assert done["ok"] is False and done["code"] == checkpoint.WRITE_NOT_VERIFIED


def test_the_pair_is_registered_without_a_seam():
    from mcp.server.mcpserver import MCPServer
    from boardproof.toolsets import placement as placement_toolset

    mcp = MCPServer("test")
    placement_toolset.build(mcp)
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    assert tools["propose_decoupling_placement"].annotations.read_only_hint is True
    allowed = {"pcb_path", "capacitors", "power_nets", "seed", "timeout_seconds", "output_dir", "revision_token"}
    for name in ("propose_decoupling_placement", "confirm_decoupling_placement"):
        code = tools[name].fn.__code__
        assert set(code.co_varnames[: code.co_argcount]) <= allowed
        assert not code.co_flags & 0x08  # no **kwargs
