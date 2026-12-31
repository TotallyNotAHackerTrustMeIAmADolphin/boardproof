"""propose_decoupling_placement / confirm_decoupling_placement (issue 27, part 2).

The placer is replaced by a stand-in (``_run_placer``, ``_placer_problem``) that writes a placed board through the
write layer, so every guard runs without KiCadRoutingTools; one test runs the real placer when it is available.
Every guard has a test that goes red when its line is removed.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import checkpoint, kicad_lock, placement_anchor, raw_geometry, write_layer
from boardproof import krt_decoupling_placement as kdp
from boardproof.routers import kicad_placer_tools
from tests import _kicad_faults as faults
from tests import _krt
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


def test_propose_seats_every_other_footprint_records_the_seed_and_grades_before_and_after(board, placer):
    seen = placer({"C3": RULE_C3})
    found = _propose(board, seed=7)
    assert found["status"] == "incomplete", found
    assert found["seed"] == 7 and seen["seed"] == 7 and found["placer"]["seed"] == 7
    all_refs = set(kicad_placer_tools._raw_poses(board)[0])
    assert seen["locked"] == all_refs - {"C3"}  # every footprint but the target is held on the copy
    assert found["moved"]["C3"]["to"] == pytest.approx(list(RULE_C3))
    assert found["grading_before"]["C3"][0]["status"] == "too_far"
    assert found["grading_after"]["C3"][0]["status"] == "ok"
    assert found["grading_after"]["C3"][0]["gap_mm"] == pytest.approx(0.632, abs=1e-3)
    assert found["not_within_bound_after"] == []


def test_by_default_the_targets_are_the_flagged_capacitors(board, placer):
    placer({"C3": RULE_C3})
    found = kdp.propose_decoupling_placement(board, output_dir=board.parent.parent / "out")
    flagged = {r["capacitor"] for r in kdp._grade(board, None, None)["capacitors"]["items"] if r["status"] != "ok"}
    assert set(found["targets"]) == flagged and "C3" in flagged


def test_a_capacitor_still_flagged_after_the_placer_is_listed(board, placer):
    placer({"C3": (153.0, 112.0, 0.0)})
    assert _propose(board)["not_within_bound_after"] == ["C3"]


def test_a_capacitor_moved_next_to_another_ic_is_ic_changed_and_not_clean(board, placer):
    placer({"C2": RULE_C3})  # C2 serves U2 pin 3; this pose is within bound of U1 pin 4 instead
    found = _propose(board, capacitors=["C2"])
    assert found["status"] == "incomplete", found
    assert found["grading_after"]["C2"][0]["status"] == "ok" and found["grading_after"]["C2"][0]["ic"] == "U1"
    assert found["ic_changed"] == ["C2"]
    assert found["not_within_bound_after"] == ["C2"]


def test_confirm_writes_a_new_revision_and_leaves_the_source_untouched(board, placer):
    placer({"C3": RULE_C3})
    before = board.read_bytes()
    found = _propose(board)
    done = kdp.confirm_decoupling_placement(board, found["revision_token"])
    assert done["status"] == "incomplete", done
    assert board.read_bytes() == before
    old, _ = kicad_placer_tools._raw_poses(board)
    new, _ = kicad_placer_tools._raw_poses(done["output_pcb"])
    assert new["C3"] == pytest.approx(RULE_C3)
    assert {r: p for r, p in new.items() if r != "C3"} == {r: p for r, p in old.items() if r != "C3"}
    assert kdp.confirm_decoupling_placement(board, found["revision_token"])["status"] == "error"  # single use


def test_a_placer_that_moves_a_held_footprint_is_refused(board, placer):
    placer({"C3": RULE_C3, "R3": (120.0, 100.0, 0.0)})
    found = _propose(board)
    assert found["code"] == "placer_moved_seated" and "R3" in found["reason"]


def test_a_placer_pose_that_overlaps_is_refused(board, placer):
    u1 = kicad_placer_tools._raw_poses(board)[0]["U1"]
    placer({"C3": (u1[0], u1[1], 0.0)})
    assert _propose(board)["code"] == "placer_result_illegal"


def test_the_overlap_check_reads_the_rules_of_a_board_that_is_there(board, placer, monkeypatch):
    there, real = [], placement_anchor.courtyard_gap
    monkeypatch.setattr(placement_anchor, "courtyard_gap", lambda pcb: there.append(pcb.is_file()) or real(pcb))
    placer({"C3": RULE_C3})
    assert _propose(board)["status"] == "incomplete" and there == [True]


def test_a_locked_capacitor_is_refused(board, placer):
    placer({"C3": RULE_C3})
    placement_anchor.write_lock_state(board, {"C3": True})
    assert _propose(board)["code"] == "locked_footprint"


def test_an_unknown_capacitor_is_a_parse_gap(board, placer):
    placer({"C3": RULE_C3})
    assert _propose(board, capacitors=["C99"])["code"] == "parse_gap"


def test_a_capacitor_the_check_cannot_judge_is_a_parse_gap(board, placer):
    placer({"C3": RULE_C3})
    found = _propose(board, capacitors=["C3"], power_nets=None)
    assert found["status"] == "incomplete"
    assert _propose(board, capacitors=["R3"])["code"] == "parse_gap"  # not a capacitor on a supply net


def test_an_unreadable_board_is_a_parse_gap(board, placer):
    faults.rewrite_bytes(board, lambda data: data[:30])
    assert _propose(board)["code"] == "parse_gap"


def test_an_unavailable_placer_is_refused(board, monkeypatch):
    monkeypatch.setattr(kdp, "_placer_problem", lambda: "unavailable: test")
    assert _propose(board)["code"] == "placer_unavailable"


def test_a_change_since_the_proposal_is_drift(board, placer):
    placer({"C3": RULE_C3})
    found = _propose(board)
    placement_anchor.write_poses(board, {"R3": (120.0, 100.0, 0.0)})
    done = kdp.confirm_decoupling_placement(board, found["revision_token"])
    assert done["code"] == "drift_detected"
    assert not (board.parent.parent / "out").exists()


def test_a_kicad_lock_file_refuses_the_confirm(board, placer):
    placer({"C3": RULE_C3})
    found = _propose(board)
    lock = kicad_lock.lock_file_for(board)
    lock.write_text("x", encoding="utf-8")
    done = kdp.confirm_decoupling_placement(board, found["revision_token"])
    assert done["code"] == "file_open_in_kicad", done
    assert not (board.parent.parent / "out").exists()


def test_an_output_folder_taken_since_the_proposal_refuses_the_confirm(board, placer):
    placer({"C3": RULE_C3})
    found = _propose(board)
    out = board.parent.parent / "out"
    out.mkdir(exist_ok=True)
    (out / "theirs.txt").write_text("x", encoding="utf-8")
    done = kdp.confirm_decoupling_placement(board, found["revision_token"])
    assert done["status"] == "error" and sorted(p.name for p in out.iterdir()) == ["theirs.txt"], done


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


@pytest.mark.needs_krt
def test_the_real_placer_places_c3_and_holds_everything_else(board):
    _krt.require_placer()  # skips, or fails under KICAD_ROUTING_TOOLS_REQUIRED
    found = _propose(board, seed=0)
    assert found["status"] == "incomplete", found
    assert set(found["moved"]) == {"C3"} and found["grading_after"]["C3"][0]["status"] == "ok"
    again = _propose(board, seed=0)
    assert again["moved"] == found["moved"]  # deterministic per seed


def _on_rail(board: Path, ref: str, rail: str) -> None:
    """Move the supply pad of ``ref`` to the net ``rail``."""
    root = placement_anchor.write_layer.load(board)
    footprint = next(f for f in root.find_all("footprint")
                     if any(p.get_string(0) == "Reference" and p.get_string(1) == ref for p in f.find_all("property")))
    [net] = [n for pad in footprint.find_all("pad") for n in pad.find_all("net") if n.values[-1] in ("+3V3", "/VBUS_F")]
    placement_anchor.write_layer.set_string(net, len(net.values) - 1, rail)
    placement_anchor.write_layer.save(root, board)


def test_nothing_to_do_names_the_unrecognised_rail(board, placer):
    """Issue 774: capacitors on a rail the check does not know are not flagged, and must not read as all judged."""
    for ref in ("C1", "C2", "C3"):
        _on_rail(board, ref, "+5V_ESP")
    found = kdp.propose_decoupling_placement(board, output_dir=board.parent.parent / "out")
    assert found["status"] == "nothing_to_do", found
    assert found["unrecognised_voltage_nets"] == ["+5V_ESP"] and "+5V_ESP" in found["reason"]
    assert found["coverage_complete"] is False and "unrecognised_voltage_nets" in found["coverage_gaps"]


def test_a_named_capacitor_on_an_unrecognised_rail_is_refused_naming_it(board, placer):
    _on_rail(board, "C3", "+5V_ESP")
    found = _propose(board)
    assert found["code"] == "parse_gap" and "+5V_ESP" in found["reason"]


@pytest.mark.parametrize("pose", [RULE_C3, PRE_114_C3], ids=["proposed", "left_in_place"])
def test_an_answer_with_targets_names_the_unrecognised_rail_too(board, placer, pose):
    _on_rail(board, "C1", "+5V_ESP")
    placer({"C3": pose})
    found = _propose(board)
    assert found["status"] == ("incomplete" if pose == RULE_C3 else "nothing_to_do"), found
    assert found["unrecognised_voltage_nets"] == ["+5V_ESP"] and found["coverage_complete"] is False
    if pose == RULE_C3:
        done = kdp.confirm_decoupling_placement(board, found["revision_token"])
        assert done["unrecognised_voltage_nets"] == ["+5V_ESP"] and done["coverage_complete"] is False
        assert "unrecognised_voltage_nets" in done["coverage_gaps"]


def _redraw(board: Path, edges) -> tuple[float, float, float, float]:
    """``board`` with the Edge.Cuts that ``edges(x0, y0, x1, y1)`` gives round its own outline box."""
    root = write_layer.load(board)
    box = raw_geometry.read_board_outline(root).bbox_mm
    for node in [c for c in root.children if not c.is_atom and c.find("layer") is not None
                 and c.find("layer").values[:1] == ["Edge.Cuts"]]:
        root.remove(node)
    for node in [c for c in root.children if not c.is_atom and c.name == "footprint" and raw_geometry.reference_of(c) == "H1"]:
        root.remove(node)  # a mounting hole stands in the top left corner, where the poses below go
    for n, text in enumerate(edges(*box)):
        root.append(parse_string(f'{text[:-1]} (stroke (width 0.05) (type solid)) (layer "Edge.Cuts")'
                                 f' (uuid "00000000-0000-0000-0000-{n + 1:012d}"))'))
    write_layer.save(root, board)
    return box


def _rect(radius: str = ""):
    return lambda x0, y0, x1, y1: [f"(gr_rect (start {x0} {y0}) (end {x1} {y1}) {radius} (fill no))"]


def _l_shape(x0, y0, x1, y1):
    """The box without the 4 mm square at its top left."""
    pts = [(x0 + 4, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0 + 4), (x0 + 4, y0 + 4)]
    return [f"(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}))" for a, b in zip(pts, pts[1:] + pts[:1], strict=True)]


def _corner_pose(box) -> tuple[float, float, float]:
    return (box[0] + 2.0, box[1] + 2.0, 0.0)


@pytest.mark.parametrize(("edges", "code"), [(_rect(), None), (_rect("(radius 6)"), "placer_result_illegal"),
                                             (_l_shape, "placer_result_illegal")], ids=["sharp", "round", "l_shape"])
def test_a_placer_pose_is_judged_against_the_real_board(board, placer, edges, code):
    """Issue 839: the box of a rounded or L-shaped board holds places that are not board."""
    placer({"C3": _corner_pose(_redraw(board, edges))})
    found = _propose(board)
    assert found.get("code") == code, found
    if code:
        assert "C3 lies outside the outline" in found["reason"]
    else:
        assert found["status"] == "incomplete" and "board_edge" not in found


def test_a_pose_inside_an_l_shaped_board_is_proposed(board, placer):
    _redraw(board, _l_shape)
    placer({"C3": RULE_C3})
    assert _propose(board)["status"] == "incomplete"


@pytest.mark.parametrize("edges", [
    _rect("(radius 3) (radius 8)"),
    lambda x0, y0, x1, y1: [f"(gr_rect (start {x0} {y0}) (end {x1} {y0}) (fill no))"],
    lambda x0, y0, x1, y1: [f"(gr_line (start {x0} {y0}) (end {x1} {y0}))"],
], ids=["two_radius", "zero_height", "open"])
def test_a_board_edge_that_cannot_be_read_proposes_nothing(board, placer, edges):
    _redraw(board, edges)
    placer({"C3": (500.0, 500.0, 0.0)})
    found = _propose(board)
    assert found["code"] == "parse_gap" and "board edge" in found["reason"], found


def test_without_an_edge_the_answer_says_it_was_not_looked_at(board, placer):
    _redraw(board, lambda *box: [])
    placer({"C3": RULE_C3})
    found = _propose(board)
    assert found["status"] == "incomplete" and "no Edge.Cuts" in found["board_edge"]
    assert "no Edge.Cuts" in found["summary"]


def test_a_part_flush_with_a_sharp_edge_is_taken_as_before(board, placer):
    """Within the tolerance of ``placement_anchor.inside``, which judged these poses before issue 839."""
    posed = placement_anchor.posed_tree(board, {"C3": RULE_C3})
    left = placement_anchor.read_parts(posed, only={"C3"})[0].box[0]
    _redraw(board, lambda x0, y0, x1, y1: [f"(gr_rect (start {left + 5e-7:.7f} {y0}) (end {x1} {y1}) (fill no))"])
    placer({"C3": RULE_C3})
    found = _propose(board)
    assert "outside the outline" not in found.get("reason", ""), found
