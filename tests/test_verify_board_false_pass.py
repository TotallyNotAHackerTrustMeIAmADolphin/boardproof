"""Issue 859: the ways the audit found to a PASS for a board that is not done."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from boardproof import kicad_cli, write_layer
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

    def remove_a_track() -> None:
        root = write_layer.load(board)
        if tracks := root.find_children("segment"):
            root.remove(tracks[0])
        else:
            os.utime(board, ns=(1, 1))
        write_layer.save(root, board)

    result = _grade(board, during=remove_a_track)

    assert result["verdict"] == "INCOMPLETE"
    assert any("changed while" in r and board.name in r for r in result["incomplete_reasons"])


def test_kicads_own_habits_while_a_board_is_graded_cost_no_pass(tmp_path: Path) -> None:
    board = _golden(tmp_path)
    project = board.with_suffix(".kicad_pro")
    sheet = next(board.parent.glob("*.kicad_sch"))

    def habits() -> None:
        os.utime(project, ns=(1, 1))  # written again with the same content
        shutil.copyfile(project, board.with_suffix(".kicad_prl"))
        shutil.copyfile(sheet, board.parent / f"_autosave-{sheet.name}")
        (board.parent / f"~{board.name}.lck").write_text("{}")
        (board.parent / "x-backups").mkdir(exist_ok=True)
        shutil.copyfile(sheet, board.parent / "x-backups" / sheet.name)

    assert _grade(board, during=habits)["verdict"] == "PASS"


def test_a_sheet_added_while_graded_gets_no_pass(tmp_path: Path) -> None:
    board = _golden(tmp_path)

    sheet = next(board.parent.glob("*.kicad_sch"))
    result = _grade(board, during=lambda: shutil.copyfile(sheet, board.parent / "new.kicad_sch"))

    assert result["verdict"] == "INCOMPLETE"
    assert any("new.kicad_sch" in r for r in result["incomplete_reasons"])


# --- "no schematic" claimed for a board that came from one -------------------


def _not_applicable(board: Path):
    baseline = snapshot_rules(board, drc=lambda *_a, **_kw: _report())
    return verify_board(board, parity="not_applicable", parity_reason="imported board", baseline=baseline,
                        drc=lambda *_a, **_kw: _report())


def test_no_schematic_is_refused_for_a_copy_of_the_board_under_another_name(tmp_path: Path) -> None:
    copy_fixture(GOLDEN.parent / "multi_sheet_unit", tmp_path / "board")  # its footprints name their sheet
    board = tmp_path / "board" / "rev2.kicad_pcb"
    for suffix in (".kicad_pcb", ".kicad_pro"):
        (board.parent / f"verify_pass_base{suffix}").rename(board.with_suffix(suffix))

    result = _not_applicable(board)

    assert result["verdict"] == "INCOMPLETE"
    assert any("came from a schematic" in r and "rejected" in r for r in result["incomplete_reasons"])


def test_no_schematic_is_accepted_for_footprints_without_a_sheet_beside_a_schematic(tmp_path: Path) -> None:
    board = _golden(tmp_path)  # its footprints carry no sheet path
    for suffix in (".kicad_pcb", ".kicad_pro"):
        board.with_suffix(suffix).rename(board.with_name("imported" + suffix))

    assert _not_applicable(board.with_name("imported.kicad_pcb"))["verdict"] == "PASS"


def test_no_schematic_stays_true_for_a_folder_without_one(tmp_path: Path) -> None:
    copy_fixture(GOLDEN.parent / "multi_sheet_unit", tmp_path / "board")
    for sheet in (tmp_path / "board").rglob("*.kicad_sch"):
        sheet.unlink()

    result = _not_applicable(tmp_path / "board" / "verify_pass_base.kicad_pcb")

    # sheet names of an old project leave this way open: only the stored fill, never compared with a stand-in DRC, is left
    assert all(r.startswith("stored fill:") for r in result["incomplete_reasons"]), result["incomplete_reasons"]


# --- a report that lacks a list it was asked for -----------------------------


@pytest.mark.parametrize("missing", ["violations", "unconnected_items", "schematic_parity"])
def test_a_report_without_one_of_its_lists_gets_no_pass(tmp_path: Path, missing: str) -> None:
    board = _golden(tmp_path)
    baseline = snapshot_rules(board, drc=lambda *_a, **_kw: _report())
    short = {k: v for k, v in _report().items() if k != missing}

    result = verify_board(board, parity="required", baseline=baseline, drc=lambda *_a, **_kw: short)

    assert result["verdict"] == "INCOMPLETE"
    assert any(missing in r for r in result["incomplete_reasons"])


def test_a_refill_report_without_a_list_is_not_counted_and_a_stored_run_without_one_is_a_reason(
    tmp_path: Path, kicad_demo, monkeypatch
) -> None:
    copy_fixture(kicad_demo("ecc83"), tmp_path / "board")
    board = tmp_path / "board" / "ecc83-pp.kicad_pcb"  # it has a stored fill: the refill and the stored run happen

    def fake_report(_sub, _path, *, extra_args=(), **_kw):
        if "--save-board" in extra_args:
            return {k: v for k, v in _report().items() if k != "violations"}
        if "--refill-zones" not in extra_args and "--schematic-parity" not in extra_args:
            return {k: v for k, v in _report().items() if k != "violations"}
        return _report()

    monkeypatch.setattr(kicad_cli, "_run_report", fake_report)

    result = verify_board(board, parity="required")

    assert result["runs"] == 3
    assert any(r.startswith("stored fill:") and "violations" in r for r in result["incomplete_reasons"])
