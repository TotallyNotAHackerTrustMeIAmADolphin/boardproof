"""Issue 669: self-checks of the group writers (``group_edit``, ``group_lock``) that no test ran through. Each case
plants one fault in the written board and needs the one check that names it: with that check off, the case is red."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from boardproof import group_edit, group_lock, raw_geometry, write_layer
from tests import test_group_edit
from tests._broken_write import UNREADABLE, assert_refused, unreadable_after
from tests.test_group_edit_zones import ZONE, _move, _shunt

board = test_group_edit.board  # simple_led with the test groups


def _after_write(monkeypatch: pytest.MonkeyPatch, name: str, fault) -> None:
    """``group_edit.<name>`` writes as it does, then ``fault`` changes the written tree."""
    real = getattr(group_edit, name)

    def write(*args):
        state = real(*args)
        root = write_layer.load(state["pcb"])
        fault(root)
        write_layer.save(root, state["pcb"])
        return state

    monkeypatch.setattr(group_edit, name, write)


def _confirm(confirm, pcb: Path, found: dict, tmp_path: Path, **expected) -> None:
    before = pcb.read_bytes()
    assert found["status"] == "proposed", found
    assert_refused(confirm(pcb, found["revision_token"]), pcb, before, tmp_path / "out", **expected)


@pytest.mark.parametrize("write, confirm, propose", [
    ("_write_move", group_edit.confirm_move_group,
     lambda pcb, out: group_edit.propose_move_group(pcb, ["pair"], 1.5, -2.0, out)),
    ("_write_create", group_edit.confirm_create_group,
     lambda pcb, out: group_edit.propose_create_group(pcb, "fresh", ["J1"], out)),
], ids=["move", "create"])
def test_a_written_board_that_cannot_be_read_back_is_refused(board, tmp_path, monkeypatch, write, confirm, propose):
    found = propose(board, tmp_path / "out")
    unreadable_after(monkeypatch, group_edit, write)
    _confirm(confirm, board, found, tmp_path, reason=f"failed to re-parse: {UNREADABLE}")


def test_a_lock_written_to_a_board_that_cannot_be_read_back_is_refused(board, tmp_path, monkeypatch):
    found = group_lock.propose_group_lock(board, ["pair"], True, tmp_path / "out")
    unreadable_after(monkeypatch, group_lock)
    _confirm(group_lock.confirm_group_lock, board, found, tmp_path, reason=f"failed to re-parse: {UNREADABLE}")


def test_a_move_that_adds_a_top_level_node_is_refused(board, tmp_path, monkeypatch):
    found = group_edit.propose_move_group(board, ["pair"], 1.5, -2.0, tmp_path / "out")
    _after_write(monkeypatch, "_write_move", lambda root: root.append(copy.deepcopy(
        next(n for n in root.children if not n.is_atom and n.name == "segment"))))
    _confirm(group_edit.confirm_move_group, board, found, tmp_path, item="top-level nodes")


def test_a_moved_zone_that_changes_outside_its_outline_is_refused(board, tmp_path, monkeypatch):
    _shunt(board)

    def rename_layer(root):
        zone = next(n for n in root.children if not n.is_atom and n.name == "zone" and raw_geometry.direct_uuid(n) == ZONE)
        zone.find("layer").children[0] = write_layer.string("B.Cu")

    found = _move(board, tmp_path)
    _after_write(monkeypatch, "_write_move", rename_layer)
    _confirm(group_edit.confirm_move_group, board, found, tmp_path, item=f"zone {ZONE} outside its outline")


def test_a_new_group_that_does_not_hold_the_listed_parts_is_refused(board, tmp_path, monkeypatch):
    """The planned node itself is wrong, so the written board equals it: only reading the members back notices."""
    found = group_edit.propose_create_group(board, "fresh", ["J1"], tmp_path / "out")
    other = next(f for f in write_layer.load(board).children
                 if not f.is_atom and f.name == "footprint" and raw_geometry.reference_of(f) == "R1")
    real = group_edit._new_node
    monkeypatch.setattr(group_edit, "_new_node", lambda args, _uuids: real(args, [raw_geometry.direct_uuid(other)]))
    _confirm(group_edit.confirm_create_group, board, found, tmp_path, item="group members as read back")
