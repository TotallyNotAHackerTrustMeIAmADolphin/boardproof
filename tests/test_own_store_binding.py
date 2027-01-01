"""A proposal with a store of its own is bound to the project it read (issue 776).

Each confirm refuses by name, and writes nothing, when the project is not what the propose read, and
a board that is a symbolic link is refused at both ends.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import gate_state, pour_step, write_layer
from boardproof.toolsets import placement as placement_toolset
from boardproof.toolsets import routing as routing_toolset
from tests._fixture_copy import copy_fixture
from tests import test_placement_anchor as anchor
from tests.test_placement_anchor import _board, _propose
from tests.test_placement_anchor_guards import _fake_optimizer

pytestmark = pytest.mark.usefixtures("freerouting_present")

chips, tools = anchor.chips, anchor.tools  # fixtures
GOLDEN = Path(__file__).parent / "fixtures" / "golden_attiny1616_board"


def _refused(result: dict, code: str, *paths: Path) -> None:
    assert result["status"] == "error" and result["code"] == code, result
    assert "ropose" in result["reason"] or code == "linked_board", result


def _write_rules(pcb: Path) -> Path:
    """An empty rules file beside the board, through the write layer."""
    data = b"(version 1)\n"
    return write_layer.save_bytes(data, pcb.with_suffix(".kicad_dru"), verify=lambda temp: write_layer.same_bytes(temp, data))


def _move(tools, pcb, ref, x, y):
    assert tools["place_footprints"](str(pcb), [{"reference": ref, "x": x, "y": y}])["status"] == "ok"


def _propose_placement(tools, pcb, monkeypatch, kind):
    if kind == "autoplacement":
        return _propose(tools, pcb, ["R1"])
    _fake_optimizer(monkeypatch, {"R1": (50.0, 20.0, 0.0)})
    proposal = tools[f"propose_{kind}"](str(pcb))
    assert proposal["status"] == "pending_confirmation", proposal
    return proposal


PLACEMENTS = ["autoplacement", "placement_optimization"]


@pytest.mark.parametrize("kind", PLACEMENTS)
@pytest.mark.parametrize("moved", ["R1", "R2"])  # the listed footprint, and one the proposal keeps clear of
def test_a_footprint_moved_since_the_proposal_refuses_the_confirm(tmp_path, chips, tools, monkeypatch, kind, moved):
    pcb = _board(tmp_path, chips, [("R1", "1206", 30, 30), ("R2", "1206", 80, 50)])
    proposal = _propose_placement(tools, pcb, monkeypatch, kind)
    _move(tools, pcb, moved, 70.0, 40.0)
    before = pcb.read_bytes()
    _refused(tools[f"confirm_{kind}"](proposal["revision_token"]), "proposal_stale")
    assert pcb.read_bytes() == before


@pytest.mark.parametrize("kind", PLACEMENTS)
def test_a_changed_project_file_refuses_the_confirm_and_view_settings_do_not(tmp_path, chips, tools, monkeypatch, kind):
    pcb = _board(tmp_path, chips, [("R1", "1206", 30, 30)])
    proposal = _propose_placement(tools, pcb, monkeypatch, kind)
    rules = pcb.with_suffix(".kicad_dru")
    _write_rules(pcb)
    before = pcb.read_bytes()
    result = tools[f"confirm_{kind}"](proposal["revision_token"])
    _refused(result, "proposal_stale")
    assert result["changed_files"] == [rules.name] and f"{rules.name} (new)" in result["reason"], result
    assert pcb.read_bytes() == before
    rules.unlink()
    write_layer.save_project({}, pcb.with_suffix(".kicad_prl"))  # KiCad writes it on closing: no design content
    assert tools[f"confirm_{kind}"](proposal["revision_token"])["status"] == "confirmed"


@pytest.mark.parametrize("kind", PLACEMENTS)
def test_an_edit_made_while_the_proposal_was_planned_is_seen(tmp_path, chips, tools, monkeypatch, kind):
    """The state is the one from before the propose read anything."""
    from boardproof import placement_anchor

    pcb = _board(tmp_path, chips, [("R1", "1206", 30, 30)])
    real = placement_anchor.outline_rect

    def edit_then_read(root):
        _write_rules(pcb)
        return real(root)

    monkeypatch.setattr(placement_anchor, "outline_rect", edit_then_read)
    proposal = _propose_placement(tools, pcb, monkeypatch, kind)
    monkeypatch.setattr(placement_anchor, "outline_rect", real)
    _refused(tools[f"confirm_{kind}"](proposal["revision_token"]), "proposal_stale")


def _link(pcb: Path) -> Path:
    """Turn ``pcb`` into a symbolic link to a file of the same bytes in another folder."""
    other = pcb.parent / "elsewhere"
    other.mkdir()
    target = other / pcb.name
    pcb.rename(target)
    os.symlink(target, pcb)
    return target


@pytest.mark.parametrize("kind", PLACEMENTS)
def test_a_linked_board_is_refused_by_the_placement_pairs(tmp_path, chips, tools, monkeypatch, kind):
    pcb = _board(tmp_path, chips, [("R1", "1206", 30, 30)])
    proposal = _propose_placement(tools, pcb, monkeypatch, kind)
    target = _link(pcb)
    before = target.read_bytes()
    _refused(tools[f"confirm_{kind}"](proposal["revision_token"]), "linked_board")
    assert pcb.is_symlink() and target.read_bytes() == before
    _refused(tools[f"propose_{kind}"](str(pcb)), "linked_board")


# --- routes ----------------------------------------------------------------------------


@pytest.fixture
def route_tools() -> dict:
    mcp = MCPServer("test")
    routing_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def golden(tmp_path) -> Path:
    copy_fixture(GOLDEN, tmp_path / "proj")
    return tmp_path / "proj" / "golden_attiny1616_board.kicad_pcb"


def _stub_freerouting(monkeypatch, during=lambda: None):
    """No Java, no KiCad Python: an empty route that is clean, with ``during`` run while it is "routing"."""

    def export(pcb_path, work_dir):
        return {"exporter": "stub", "pair_rules": None, "snapshot_pcb": str(pcb_path)}

    def attempt(*a, **k):
        during()
        return {"trace_specs": [], "via_specs": [], "expected_copper": None, "import": {}, "freerouting_log": {},
                "lost_copper": []}

    monkeypatch.setattr(routing_toolset, "export_dsn_with_kicad", export)
    monkeypatch.setattr(routing_toolset, "_freerouting_attempt", attempt)
    monkeypatch.setattr(routing_toolset, "_freerouting_flags", lambda _a: [])
    monkeypatch.setattr(routing_toolset, "pair_rules_note", lambda _r: None)


def _edit_board(pcb: Path) -> None:
    root = write_layer.load(pcb)
    root.children.remove(next(c for c in root.children if not c.is_atom and c.name == "footprint"))
    write_layer.save(root, pcb)


def _proposed_route(route_tools, pcb, monkeypatch, during=lambda: None) -> str:
    _stub_freerouting(monkeypatch, during)
    proposal = route_tools["propose_route_with_freerouting"](str(pcb))
    assert proposal["status"] == "pending_confirmation", proposal
    return proposal["revision_token"]


def test_a_board_changed_since_the_route_proposal_refuses_the_confirm(route_tools, golden, monkeypatch):
    token = _proposed_route(route_tools, golden, monkeypatch)
    _edit_board(golden)
    before = golden.read_bytes()
    result = route_tools["confirm_route"](str(golden), token)
    _refused(result, "proposal_stale")
    assert result["changed_files"] == [golden.name] and f"{golden.name} (changed)" in result["reason"], result
    assert golden.read_bytes() == before


def test_a_gone_project_file_is_named(route_tools, golden, monkeypatch):
    token = _proposed_route(route_tools, golden, monkeypatch)
    sheet = golden.with_suffix(".kicad_sch")
    sheet.unlink()
    result = route_tools["confirm_route"](str(golden), token)
    assert result["changed_files"] == [sheet.name] and f"{sheet.name} (gone)" in result["reason"], result


def test_a_board_changed_while_the_route_was_planned_refuses_the_confirm(route_tools, golden, monkeypatch):
    token = _proposed_route(route_tools, golden, monkeypatch, during=lambda: _edit_board(golden))
    before = golden.read_bytes()
    _refused(route_tools["confirm_route"](str(golden), token), "proposal_stale")
    assert golden.read_bytes() == before


def test_a_linked_board_is_not_replaced_by_confirm_route(route_tools, golden, monkeypatch):
    token = _proposed_route(route_tools, golden, monkeypatch)
    target = _link(golden)
    before = target.read_bytes()
    _refused(route_tools["confirm_route"](str(golden), token), "linked_board")
    assert golden.is_symlink() and target.read_bytes() == before


@pytest.mark.parametrize("tool", ["propose_route_with_freerouting", "propose_route_with_retry"])
def test_a_linked_board_is_not_routed(route_tools, golden, monkeypatch, tool):
    _link(golden)
    _stub_freerouting(monkeypatch, during=lambda: pytest.fail("the linked board was routed"))
    _refused(route_tools[tool](str(golden)), "linked_board")


@pytest.mark.parametrize("backend", ["freerouting", "kicad_routing_tools"])
def test_the_retry_propose_binds_the_state_from_before_the_run(route_tools, golden, monkeypatch, backend):
    """Both backends of propose_route_with_retry hand their state to the one store."""
    _stub_freerouting(monkeypatch)
    seen: list[str] = []

    def park(path, **kwargs):
        _edit_board(golden)
        seen.append(kwargs["bound"])
        return {"status": "pending_confirmation", "revision_token": routing_toolset._register_proposal(
            path, [], [], bound=kwargs["bound"])}

    if backend == "kicad_routing_tools":
        monkeypatch.setattr(routing_toolset, "_propose_with_kicad_routing_tools", park)
        proposal = route_tools["propose_route_with_retry"](str(golden), backend=backend)
    else:
        monkeypatch.setattr(routing_toolset, "_trial_copy", lambda s, d: golden)
        monkeypatch.setattr(routing_toolset, "_apply_specs", lambda *a, **k: _edit_board(golden))
        monkeypatch.setattr(routing_toolset, "_drc_summary", lambda _p: {"violations": [], "shorting_count": 0,
                                                                        "unconnected_count": 0, "violation_count": 0})
        monkeypatch.setattr(routing_toolset, "_diagnose_routing", lambda *a: {"categories": []})
        monkeypatch.setattr(routing_toolset, "_route_score", lambda _s: (0, 0, 0))
        proposal = route_tools["propose_route_with_retry"](str(golden))
    assert proposal["status"] == "pending_confirmation", proposal
    before = golden.read_bytes()
    _refused(route_tools["confirm_route"](str(golden), proposal["revision_token"]), "proposal_stale")
    assert golden.read_bytes() == before


def test_a_route_proposal_of_an_unhashable_project_is_refused(route_tools, golden, monkeypatch):
    from boardproof import checkpoint

    _stub_freerouting(monkeypatch)
    monkeypatch.setattr(checkpoint, "_design_files", lambda _p: (None, "too large"))
    result = route_tools["propose_route_with_freerouting"](str(golden))
    assert result["status"] == "error" and "revision_token" not in result, result


# --- pour step -------------------------------------------------------------------------


def _pour(golden: Path) -> str:
    proposal = pour_step.propose_pour_step(golden, pours={"GND": "B.Cu"})
    assert proposal["status"] == "proposed", proposal
    return proposal["revision_token"]


def test_a_changed_project_file_refuses_the_pour(golden):
    token = _pour(golden)
    _write_rules(golden)
    result = pour_step.confirm_pour_step(golden, token, parity="off")
    assert result["status"] == "error" and "propose_pour_step" in result["reason"], result
    assert result["changed_files"] == ["golden_attiny1616_board.kicad_dru"], result


def test_a_linked_board_is_not_poured(golden):
    token = _pour(golden)
    _link(golden)
    _refused(pour_step.confirm_pour_step(golden, token, parity="off"), "linked_board")
    result = pour_step.propose_pour_step(golden, pours={"GND": "B.Cu"})
    assert result["code"] == "linked_board" and result["revision_token"] is None, result


# --- what cannot be hashed (the real hashing; issue 776, review round 1) ----------------


def _too_large(monkeypatch, _golden):
    monkeypatch.setattr(gate_state, "_MAX_FILES", 0)


def _unreadable_sheet(monkeypatch, _golden):
    real = gate_state._hash_file
    monkeypatch.setattr(gate_state, "_hash_file", lambda p: None if Path(p).suffix == ".kicad_sch" else real(p))


@pytest.mark.parametrize("break_hashing", [_too_large, _unreadable_sheet])
def test_a_project_that_cannot_be_hashed_whole_gives_no_token(route_tools, golden, monkeypatch, break_hashing):
    _stub_freerouting(monkeypatch)
    break_hashing(monkeypatch, golden)
    result = route_tools["propose_route_with_freerouting"](str(golden))
    assert result["status"] == "error" and result["code"] == "project_unhashable", result
    assert "revision_token" not in result


@pytest.mark.parametrize("break_hashing", [_too_large, _unreadable_sheet])
def test_a_project_that_cannot_be_hashed_at_the_confirm_is_not_written(route_tools, golden, monkeypatch, break_hashing):
    token = _proposed_route(route_tools, golden, monkeypatch)
    break_hashing(monkeypatch, golden)
    before = golden.read_bytes()
    _refused(route_tools["confirm_route"](str(golden), token), "proposal_stale")
    assert golden.read_bytes() == before


def test_an_edit_made_during_the_confirms_own_drc_run_is_not_written_over(tmp_path, chips, tools, monkeypatch):
    pcb = _board(tmp_path, chips, [("R1", "1206", 30, 30)])
    proposal = _propose_placement(tools, pcb, monkeypatch, "placement_optimization")

    def drc_counts(_path, _root=None):
        _write_rules(pcb)
        return {}

    monkeypatch.setattr(placement_toolset, "_drc_counts", drc_counts)
    before = pcb.read_bytes()
    _refused(tools["confirm_placement_optimization"](proposal["revision_token"]), "proposal_stale")
    assert pcb.read_bytes() == before


@pytest.mark.parametrize("kind", PLACEMENTS)
def test_a_linked_board_is_named_before_what_lies_behind_the_link_is_judged(tmp_path, chips, tools, monkeypatch, kind):
    pcb = _board(tmp_path, chips, [("R1", "1206", 30, 30)])
    proposal = _propose_placement(tools, pcb, monkeypatch, kind)
    target = _link(pcb)
    assert tools["lock_footprints"](str(target), ["R1"])["status"] == "ok"
    _refused(tools[f"confirm_{kind}"](proposal["revision_token"]), "linked_board")


def test_a_stale_pour_token_is_spent(golden):
    token = _pour(golden)
    rules = _write_rules(golden)
    assert pour_step.confirm_pour_step(golden, token, parity="off")["code"] == "proposal_stale"
    rules.unlink()
    result = pour_step.confirm_pour_step(golden, token, parity="off")
    assert "no pending proposal" in result["reason"], result
