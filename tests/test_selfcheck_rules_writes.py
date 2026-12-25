"""Issue 734: self-checks of the writes of project and rules files, and of the restore of a file's own bytes, that no
test ran through. Each case plants one fault and needs the one check that names it: with that check off, the case is
red. KiCad's DRC is a stub."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import board_rules, fab_rules, write_layer
from tests import _pair_fixture as fx
from tests.test_fab_rules import loaded_drc
from tests.test_pair_clearance_rules import PAIR, probe_drc

PLANTED = "planted: cannot be read"


@pytest.fixture
def board(tmp_path: Path) -> Path:
    return fx.build_pair_board(tmp_path)


def _files(board: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in board.parent.iterdir() if p.is_file()}


def _refused(done: dict, board: Path, before: dict, out: Path, reason: str) -> None:
    assert done.get("code") == "write_not_verified", done
    assert reason in done["reason"], done
    assert _files(board) == before and not out.exists()


def _confirm_rules(board: Path, out: Path, **request):
    found = board_rules.propose_board_rules(board, output_dir=out, **request)
    assert found["status"] == "proposed", found
    return lambda: board_rules.confirm_board_rules(board, found["revision_token"], parity="required", drc=probe_drc)


def test_a_project_that_cannot_be_read_back_is_refused(board, tmp_path, monkeypatch):
    before = _files(board)
    confirm = _confirm_rules(board, tmp_path / "out", pair_clearances=PAIR)
    real = board_rules._write

    def write(*args):
        state = real(*args)

        def unreadable(_path):
            raise ValueError(PLANTED)

        monkeypatch.setattr(board_rules, "_read_project", unreadable)
        return state

    monkeypatch.setattr(board_rules, "_write", write)
    _refused(confirm(), board, before, tmp_path / "out", f"written project failed to re-parse: {PLANTED}")


def test_a_pair_rules_file_that_cannot_be_read_back_is_refused(board, tmp_path, monkeypatch):
    before = _files(board)
    confirm = _confirm_rules(board, tmp_path / "out", pair_clearances=PAIR)
    real = board_rules._write

    def write(*args):
        state = real(*args)
        state["pcb"].with_suffix(".kicad_dru").unlink()
        return state

    monkeypatch.setattr(board_rules, "_write", write)
    _refused(confirm(), board, before, tmp_path / "out", ".kicad_dru cannot be read back")


def test_a_fab_rules_file_that_cannot_be_read_back_is_refused(board, tmp_path, monkeypatch):
    before = _files(board)
    found = fab_rules.propose_fab_rules(board, "jlcpcb", output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found

    def unreadable(_text):
        raise ValueError(PLANTED)

    monkeypatch.setattr(fab_rules, "_managed_rows", unreadable)
    done = fab_rules.confirm_fab_rules(board, found["revision_token"], drc=loaded_drc)
    _refused(done, board, before, tmp_path / "out", f".kicad_dru cannot be read back: {PLANTED}")


def test_a_restore_that_does_not_hold_the_original_bytes_is_not_moved_into_place(tmp_path):
    table = tmp_path / "fp-lib-table"
    write_layer.save_bytes(b"as it is", table, verify=lambda _temp: None)
    with pytest.raises(write_layer.WriteLayerError) as refused:
        write_layer.save_bytes(b"other", table, verify=lambda temp: write_layer.same_bytes(temp, b"original"))
    assert refused.value.code == "write_not_verified", refused.value
    assert table.read_bytes() == b"as it is" and list(tmp_path.iterdir()) == [table]
