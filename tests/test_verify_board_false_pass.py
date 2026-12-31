"""Issue 859: the ways the audit found to a PASS for a board that is not done."""

from __future__ import annotations

from pathlib import Path

from boardproof.verify_board import snapshot_rules, verify_board
from tests._fixture_copy import copy_fixture

GOLDEN = Path(__file__).parent / "fixtures" / "golden_attiny1616_board"


def _report() -> dict:
    return {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


def _golden(tmp_path: Path) -> Path:
    copy_fixture(GOLDEN, tmp_path / "board")
    return tmp_path / "board" / "golden_attiny1616_board.kicad_pcb"


def _grade(board: Path, during=lambda: None, **kwargs):
    baseline = snapshot_rules(board, drc=lambda *_a, **_kw: _report())

    def drc(_copy, **_kw):
        during()
        return _report()

    return verify_board(board, parity="required", baseline=baseline, drc=drc, **kwargs)


# --- the files change while the board is graded ------------------------------


def test_a_board_edited_while_it_is_graded_gets_no_pass(tmp_path: Path) -> None:
    board = _golden(tmp_path)
    assert _grade(board)["verdict"] == "PASS"

    result = _grade(board, during=lambda: board.write_bytes(board.read_bytes() + b"\n"))

    assert result["verdict"] == "INCOMPLETE"
    assert any("written while" in r and board.name in r for r in result["incomplete_reasons"])


def test_a_file_written_and_restored_while_graded_gets_no_pass(tmp_path: Path) -> None:
    board = _golden(tmp_path)
    project = board.with_suffix(".kicad_pro")

    result = _grade(board, during=lambda: project.write_bytes(project.read_bytes()))

    assert result["verdict"] == "INCOMPLETE"
    assert any(project.name in r for r in result["incomplete_reasons"])


def test_a_sheet_added_while_graded_gets_no_pass(tmp_path: Path) -> None:
    board = _golden(tmp_path)

    result = _grade(board, during=lambda: (board.parent / "new.kicad_sch").write_text("x"))

    assert result["verdict"] == "INCOMPLETE"
    assert any("new.kicad_sch" in r for r in result["incomplete_reasons"])
