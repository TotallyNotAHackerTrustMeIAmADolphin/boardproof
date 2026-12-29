"""A confirm that finds no proposal says why, as far as the server process knows it (issue 723).

Proposals stay in the memory of the process: a stored record could be put back after its use, so
single use would not hold. The tests read the refusal through each store's own public functions.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import checkpoint, pour_step
from boardproof.toolsets import copilot, placement, routing, sourcing
from tests._fixture_copy import copy_fixture
from tests import test_move_collisions_slice2 as slice2

GRAPHICS_FIXTURE = Path(__file__).parent / "fixtures" / "graphics_removal_board.kicad_pcb"
GOLDEN_DIR = Path(__file__).parent / "fixtures" / "golden_attiny1616_board"
chip_footprint, stub_placer = slice2.chip_footprint, slice2.stub_placer  # fixtures
START = checkpoint.NO_PROPOSAL + ": "
NEVER = "this server process never issued it"
CLOSED = "no longer holds the proposal"
EXPIRED = "it expired, or was applied or closed before that"
FOREIGN = "for another propose/confirm pair"
OTHER_CODE = "names other boardproof code"


def _issue(pending, board, payload, *, extra_files=()):
    """``pending.issue`` as a propose function calls it: the project and the files are hashed first."""
    with checkpoint.reading():
        checkpoint.mark_read(board)
        for extra in extra_files:
            checkpoint.mark_file(extra)
        return pending.issue(board, payload, extra_files=extra_files)


@pytest.fixture
def board(tmp_path: Path) -> Path:
    copy_fixture(GOLDEN_DIR, tmp_path / "proj")
    return tmp_path / "proj" / "golden_attiny1616_board.kicad_pcb"


class _Clock:
    now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def _reason(pending: checkpoint.Pending, token: str, board: Path) -> str:
    payload, refusal = pending.claim(token, board, drift_reason="drift")
    assert payload is None and refusal["status"] == "error"
    assert refusal["reason"].startswith(START) and refusal["reason"].endswith("Propose again.")
    return refusal["reason"]


def test_an_expired_token_is_told_from_one_never_issued(board: Path) -> None:
    clock = _Clock()
    pending = checkpoint.Pending(clock=clock)
    token = _issue(pending, board, {})
    clock.now += checkpoint.TTL_SECONDS
    expired = _reason(pending, token, board)
    assert EXPIRED in expired and "60 minutes" in expired and NEVER not in expired
    made_up = f"{'a' * 64}-{'b' * 16}-c{checkpoint.CODE}"
    assert NEVER in _reason(pending, made_up, board)
    assert NEVER in _reason(pending, "no-token-at-all", board)


def test_a_spent_and_a_pushed_out_token_are_closed_not_unknown(board: Path) -> None:
    clock = _Clock()
    pending = checkpoint.Pending(clock=clock, max_entries=1)
    spent = _issue(pending, board, {})
    pending.spend(spent)
    assert CLOSED in _reason(pending, spent, board)
    oldest = _issue(pending, board, {})
    clock.now += 1
    _issue(pending, board, {})
    clock.now += 1
    _issue(pending, board, {})
    assert CLOSED in _reason(pending, oldest, board)


def test_a_token_of_another_pair_is_named_so(board: Path) -> None:
    clock = _Clock()
    token = _issue(checkpoint.Pending(clock=clock), board, {})
    assert FOREIGN in _reason(checkpoint.Pending(clock=clock), token, board)


def test_a_token_of_other_server_code_is_refused_with_that_reason(board: Path) -> None:
    pending = checkpoint.Pending(clock=_Clock())
    token = _issue(pending, board, {})
    assert token.endswith(f"-c{checkpoint.CODE}")
    other = "0" * 8 if checkpoint.CODE != "0" * 8 else "1" * 8
    reason = _reason(pending, token[:-8] + other, board)
    assert OTHER_CODE in reason and other in reason and checkpoint.CODE in reason
    assert pending.claim(token, board, drift_reason="drift") == ({}, None)


def test_the_code_fingerprint_follows_the_source_files_only(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")
    first = checkpoint.code_fingerprint(tmp_path)
    (tmp_path / "data.json").write_text("{}")
    assert checkpoint.code_fingerprint(tmp_path) == first
    (tmp_path / "a.py").write_text("x = 2\n")
    assert checkpoint.code_fingerprint(tmp_path) != first
    assert checkpoint.code_fingerprint() == checkpoint.CODE


def test_a_restarted_process_says_it_never_issued_the_token(board: Path) -> None:
    token = _issue(checkpoint.Pending(clock=_Clock()), board, {})
    code = (
        "import sys; from boardproof import checkpoint as c; "
        "print(c.Pending(clock=lambda: 0).claim(sys.argv[1], sys.argv[2], drift_reason='x')[1]['reason'])"
    )
    out = subprocess.run([sys.executable, "-c", code, token, str(board)], capture_output=True, text=True, check=True)
    assert NEVER in out.stdout and "may have restarted" in out.stdout


# --- the pairs with a store of their own -----------------------------------------------------------


def _call(module, tool_name: str, **arguments) -> dict:
    """The tool's result through a real server, as a client gets it."""
    server = MCPServer("test")
    module.build(server)
    result = asyncio.run(server.call_tool(tool_name, arguments))
    return result.structured_content or json.loads(result.content[0].text)


_OWN_STORES = [
    (routing, "confirm_route", {"pcb_path": "x.kicad_pcb"}),
    (placement, "confirm_placement_optimization", {}),
    (placement, "confirm_autoplacement", {"pcb_path": "x.kicad_pcb"}),
    (placement, "confirm_remove_graphic_items", {"pcb_path": "x.kicad_pcb"}),
    (sourcing, "confirm_component_match", {"chosen_index": 0}),
    (copilot, "copilot_apply_proposal", {}),
]


@pytest.mark.parametrize(("module", "name", "arguments"), _OWN_STORES, ids=[row[1] for row in _OWN_STORES])
def test_each_own_store_says_why(module, name: str, arguments: dict) -> None:
    never = _call(module, name, revision_token="f" * 32, **arguments)
    assert never["status"] == "error" and never["reason"].startswith(START) and NEVER in never["reason"]
    foreign = checkpoint.register_token("e" * 32, object(), lambda: 0.0, 60.0)
    assert FOREIGN in _call(module, name, revision_token=foreign, **arguments)["reason"]


def test_the_pour_step_confirm_says_why() -> None:
    never = pour_step.confirm_pour_step("x.kicad_pcb", "f" * 16, parity="skip", parity_reason="not reached")
    assert never["status"] == "error" and never["reason"].startswith(START) and NEVER in never["reason"]


def test_the_propose_side_of_an_own_store_registers_its_token() -> None:
    token = _call(sourcing, "propose_component_match", candidates=[{"mpn": "x"}])["revision_token"]
    assert token.endswith(f"-c{checkpoint.CODE}")
    confirm = {"revision_token": token, "chosen_index": 0}
    assert _call(sourcing, "confirm_component_match", **confirm)["status"] != "error"
    assert CLOSED in _call(sourcing, "confirm_component_match", **confirm)["reason"]


# --- the propose side of each own store: a token of the real propose, once gone, is not "never" -----


def _gone_is_closed(module, store: dict, confirm: str, token: str, **arguments) -> None:
    store.clear()
    reason = _call(module, confirm, revision_token=token, **arguments)["reason"]
    assert CLOSED in reason and "expired" in reason, reason


def test_the_route_propose_registers_its_token(board: Path) -> None:
    token = routing._register_proposal(board, [], [])
    _gone_is_closed(routing, routing._PENDING_ROUTES, "confirm_route", token, pcb_path=str(board))


def test_the_autoplacement_propose_registers_its_token(tmp_path: Path, chip_footprint) -> None:
    path = slice2._board(tmp_path, chip_footprint, {"M": (30, 30), "D": (60, 60)})
    proposal = _call(placement, "propose_autoplacement", pcb_path=path)
    _gone_is_closed(
        placement, placement._PENDING_PLACEMENTS, "confirm_autoplacement", proposal["revision_token"], pcb_path=path
    )


def test_the_optimization_propose_registers_its_token(tmp_path: Path, chip_footprint, stub_placer) -> None:
    path = slice2._board(tmp_path, chip_footprint, {"M": (30, 30), "D": (60, 60)})
    stub_placer["delta"] = {"M": slice2._nudged(path, "M")}
    proposal = _call(placement, "propose_placement_optimization", pcb_path=path)
    _gone_is_closed(
        placement, placement._PENDING_PLACEMENTS, "confirm_placement_optimization", proposal["revision_token"]
    )


def test_the_graphics_propose_registers_its_token(tmp_path: Path) -> None:
    path = str(tmp_path / "board.kicad_pcb")
    shutil.copy(GRAPHICS_FIXTURE, path)
    proposal = _call(
        placement, "propose_remove_graphic_items", pcb_path=path, filters=[{"layer": "F.Cu", "net_name": "VCC"}]
    )
    _gone_is_closed(
        placement,
        placement._PENDING_GRAPHIC_REMOVALS,
        "confirm_remove_graphic_items",
        proposal["revision_token"],
        pcb_path=path,
    )


def test_the_copilot_propose_registers_its_token(monkeypatch) -> None:
    class _Backend:
        def board_state(self, **_kw):
            return {"status": "ok", "footprints": {"items": [{"reference": "C1", "uuid": "u1", "x_mm": 1.0, "y_mm": 1.0}]}}

    monkeypatch.setattr(
        copilot.adapter, "resolve_backend", lambda mode, **kw: copilot.adapter.BackendChoice(_Backend(), requested_mode=mode)
    )
    proposal = _call(copilot, "copilot_propose_moves", moves=[{"reference": "C1", "x_mm": 2.0, "y_mm": 2.0}])
    _gone_is_closed(copilot, copilot._PROPOSALS, "copilot_apply_proposal", proposal["revision_token"])


# --- an ended proposal is not given a cause the process does not know ------------------------------


def test_a_closed_token_past_its_age_is_not_blamed_on_the_age(board: Path) -> None:
    clock = _Clock()
    pending = checkpoint.Pending(clock=clock, max_entries=1)
    spent = _issue(pending, board, {})
    pending.spend(spent)
    drifted = _issue(pending, board, {}, extra_files=[board.parent / "outside.txt"])
    (board.parent / "outside.txt").write_text("changed")
    assert pending.claim(drifted, board, drift_reason="drift")[1]["reason"] == "drift"
    pushed = _issue(pending, board, {})
    for _ in range(2):
        clock.now += 1
        _issue(pending, board, {})
    clock.now += checkpoint.TTL_SECONDS
    for token in (spent, drifted, pushed):
        reason = _reason(pending, token, board)
        assert "applied or closed before that" in reason, reason


def test_an_unreadable_source_entry_does_not_stop_the_fingerprint(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")
    first = checkpoint.code_fingerprint(tmp_path)
    (tmp_path / "folder.py").mkdir()
    if os.name != "nt":  # a symlink needs a privilege on Windows
        (tmp_path / ".#a.py").symlink_to("no-such-target")  # an editor's lock link: points nowhere
    assert checkpoint.code_fingerprint(tmp_path) == first
