"""verify_board lists the .kicad_dru changes behind a rules mismatch (GitHub issue 357).

The .kicad_dru texts are written under tmp_path, the one tolerated hand-written KiCad file in tests (P2).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof.verify_board import snapshot_rules, verify_board
from tests.test_dru_diff import NEW, OLD
from tests.test_verify_board import _FakeDrc, _report, _write_board_dir

DRU = "golden_attiny1616_board.kicad_dru"


def test_a_mismatch_names_the_loosened_rule_and_the_verdict_stays(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    (tmp_path / DRU).write_text(OLD, encoding="utf-8")
    baseline = snapshot_rules(board, drc=_FakeDrc(_report()))
    (tmp_path / DRU).write_text(NEW, encoding="utf-8")

    result = verify_board(board, parity="required", baseline=baseline, drc=_FakeDrc(_report()))

    assert result["verdict"] == "INCOMPLETE"
    assert any("rules changed since pinning: dru_sha256" in r for r in result["incomplete_reasons"])
    changes = result["rule_changes"]
    assert changes["loosened_rules"] == ["mains_selv"]
    assert any("mains_selv" in note and "8.0 -> 2.5" in note for note in result["notes"])


def test_an_old_baseline_without_the_rules_text_says_the_list_is_unavailable(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    (tmp_path / DRU).write_text(OLD, encoding="utf-8")
    baseline = snapshot_rules(board, drc=_FakeDrc(_report()))
    del baseline["dru_text"]
    (tmp_path / DRU).write_text(NEW, encoding="utf-8")

    result = verify_board(board, parity="required", baseline=baseline, drc=_FakeDrc(_report()))

    assert result["verdict"] == "INCOMPLETE"
    assert result["rule_changes"] is None
    assert any("change list unavailable" in note for note in result["notes"])


def test_the_same_rules_pass_and_list_nothing(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    (tmp_path / DRU).write_text(OLD, encoding="utf-8")
    baseline = snapshot_rules(board, drc=_FakeDrc(_report()))

    result = verify_board(board, parity="required", baseline=baseline, drc=_FakeDrc(_report()))

    assert result["verdict"] == "PASS"
    assert result["rule_changes"] is None


@pytest.mark.parametrize("bad", [123, ["x"], {"a": 1}])
def test_a_baseline_dru_text_that_is_not_text_is_a_note_never_a_crash(tmp_path: Path, bad) -> None:
    board = _write_board_dir(tmp_path)
    (tmp_path / DRU).write_text(OLD, encoding="utf-8")
    baseline = snapshot_rules(board, drc=_FakeDrc(_report()))
    baseline["dru_text"] = bad
    (tmp_path / DRU).write_text(NEW, encoding="utf-8")

    result = verify_board(board, parity="required", baseline=baseline, drc=_FakeDrc(_report()))

    assert result["verdict"] == "INCOMPLETE"
    assert result["rule_changes"] is None
    assert any("change list unavailable" in note for note in result["notes"])


def test_the_mismatch_list_and_notes_are_capped(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    old = "(version 1)\n" + "".join(f'(rule "r{i}" (constraint clearance (min 1mm)))\n' for i in range(120))
    (tmp_path / DRU).write_text(old, encoding="utf-8")
    baseline = snapshot_rules(board, drc=_FakeDrc(_report()))
    (tmp_path / DRU).write_text(old.replace("(min 1mm)", "(min 0.5mm)"), encoding="utf-8")

    result = verify_board(board, parity="required", baseline=baseline, drc=_FakeDrc(_report()))

    changes = result["rule_changes"]
    assert len(changes["changes"]) == 50 and changes["changes_truncated"] is True
    assert changes["summary"]["changes"] == 120 and changes["summary"]["loosened"] == 120
    assert sum("rules file change since pinning" in n for n in result["notes"]) == 50
    assert any("120 changes" in n for n in result["notes"])
