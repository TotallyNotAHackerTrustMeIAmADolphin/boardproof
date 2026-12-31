"""Issue 859: the ways the audit found to a PASS for a board that is not done."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import gate_state, kicad_cli, write_layer
from boardproof import verify_board as gate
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
    assert any("written while" in r and board.name in r for r in result["incomplete_reasons"])


def test_kicads_own_habits_while_a_board_is_graded_cost_no_pass(tmp_path: Path) -> None:
    board = _golden(tmp_path)
    project = board.with_suffix(".kicad_pro")
    sheet = next(board.parent.glob("*.kicad_sch"))

    def habits() -> None:
        shutil.copyfile(project, board.with_suffix(".kicad_prl"))
        shutil.copyfile(project, board.with_name("another_board.kicad_pro"))
        (board.parent / f"~{board.name}.lck").write_text("{}")
        (board.parent / "x-backups").mkdir(exist_ok=True)
        shutil.copyfile(sheet, board.parent / "x-backups" / sheet.name)

    assert _grade(board, during=habits)["verdict"] == "PASS"


def test_a_file_written_and_restored_while_graded_gets_no_pass(tmp_path: Path) -> None:
    board = _golden(tmp_path)
    project = board.with_suffix(".kicad_pro")

    result = _grade(board, during=lambda: os.utime(project, ns=(1, 1)))  # written again with the same content

    assert result["verdict"] == "INCOMPLETE"
    assert any(project.name in r for r in result["incomplete_reasons"])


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
    fresh: list[int] = []
    real_drc = kicad_cli.run_drc

    def counted(*args, **kwargs):
        if kwargs.get("refill_zones"):
            fresh.append(1)
        return real_drc(*args, **kwargs)

    monkeypatch.setattr(kicad_cli, "run_drc", counted)

    result = verify_board(board, parity="required")

    assert len(fresh) == 3  # the refill's report is not one of the three runs
    assert any(r.startswith("stored fill:") and "violations" in r for r in result["incomplete_reasons"])


def test_the_way_out_named_for_a_board_without_its_schematic_works_as_written(tmp_path: Path) -> None:
    copy_fixture(GOLDEN.parent / "multi_sheet_unit", tmp_path / "boards")  # boards with their schematics, in one folder
    board = tmp_path / "boards" / "extra.kicad_pcb"  # a further board that has no schematic of its own
    for suffix in (".kicad_pcb", ".kicad_pro"):
        shutil.copyfile(tmp_path / "boards" / f"verify_pass_base{suffix}", board.with_suffix(suffix))
    refused = _not_applicable(board)["incomplete_reasons"]
    assert any("move the board, with its .kicad_pro and .kicad_dru, into a folder" in r for r in refused), refused

    (tmp_path / "alone").mkdir()
    for file in board.parent.glob("extra.kicad_*"):
        file.rename(tmp_path / "alone" / file.name)
    reasons = _not_applicable(tmp_path / "alone" / "extra.kicad_pcb")["incomplete_reasons"]

    assert all(r.startswith("stored fill:") for r in reasons), reasons  # a stand-in DRC compares no fill


# --- what the guards of the two checks refuse ---------------------------------


@pytest.mark.parametrize("function, failing", [("_scan", "files could not be told"), ("_hash_file", "could not be read")])
def test_files_that_cannot_be_told_or_read_get_no_pass(tmp_path: Path, monkeypatch, function: str, failing: str) -> None:
    board = _golden(tmp_path)
    if function == "_scan":
        monkeypatch.setattr(gate_state, "_MAX_FILES", 0)
        failing = f"no more than 0 project files of 300 MiB in all in the folder {board.parent}"
    else:
        monkeypatch.setattr(gate_state, "_hash_file", lambda _path: None)

    result = _grade(board)

    assert result["verdict"] == "INCOMPLETE"
    assert any(failing in r for r in result["incomplete_reasons"]), result["incomplete_reasons"]


def _linked_board(tmp_path: Path, keep: str, sheet_at: str = "a.kicad_sch") -> Path:
    """A folder of one board whose footprints keep only the sheet link ``keep``, with one schematic at ``sheet_at``."""
    copy_fixture(GOLDEN.parent / "multi_sheet_unit", tmp_path / "board")
    board = tmp_path / "board" / "verify_pass_base.kicad_pcb"
    target = board.parent / sheet_at
    target.parent.mkdir(exist_ok=True)
    for other in board.parent.rglob("*.kicad_sch"):
        other.unlink()
    shutil.copyfile(board.with_suffix(".kicad_pro"), target)  # any file of that name counts as a schematic
    root = write_layer.load(board)
    for footprint in root.find_children("footprint"):
        for token in ("path", "sheetfile", "sheetname"):
            for node in footprint.find_children(token):
                if token != keep:
                    footprint.remove(node)
        if keep == "empty-sheetfile":
            footprint.add(SExp.list("sheetfile", ""))
        if keep == "property":
            footprint.add(SExp.list("property", "Sheetfile", "a.kicad_sch"))
        if keep == "module":
            footprint.name = "module"
            footprint.add(SExp.list("path", "/1"))
    write_layer.save(root, board)
    return board


@pytest.mark.parametrize("keep", ["path", "sheetfile", "empty-sheetfile", "property", "module"])
def test_each_form_of_a_sheet_link_refuses_no_schematic(tmp_path: Path, keep: str) -> None:
    assert "came from a schematic" in (gate._from_schematic(_linked_board(tmp_path, keep)) or "")


@pytest.mark.parametrize("sheet_at, refused", [
    ("sub/a.kicad_sch", True), ("A.KICAD_SCH", True), ("x-backups/a.kicad_sch", False),
    (".history/a.kicad_sch", True), ("_autosave-a.kicad_sch", True),
])
def test_which_schematics_of_the_folder_count(tmp_path: Path, sheet_at: str, refused: bool) -> None:
    assert (gate._from_schematic(_linked_board(tmp_path, "path", sheet_at)) is not None) == refused


def test_a_board_that_cannot_be_read_refuses_no_schematic(tmp_path: Path, monkeypatch) -> None:
    board = _linked_board(tmp_path, "path")

    def broken(_path):
        raise ValueError("cut")

    monkeypatch.setattr(write_layer, "load", broken)

    assert "could not be read" in (gate._from_schematic(board) or "")


def test_an_accepted_no_schematic_says_that_the_board_came_from_one(tmp_path: Path) -> None:
    copy_fixture(GOLDEN.parent / "multi_sheet_unit", tmp_path / "board")
    for sheet in (tmp_path / "board").rglob("*.kicad_sch"):
        sheet.unlink()

    linked = _not_applicable(tmp_path / "board" / "verify_pass_base.kicad_pcb")["parity"]["not_compared"]

    assert linked.startswith("2 footprint(s)") and "amp_a.kicad_sch" in linked and "not compared" in linked
    assert "not_compared" not in _not_applicable(_golden_without_sheets(tmp_path))["parity"]


def _golden_without_sheets(tmp_path: Path) -> Path:
    board = _golden(tmp_path / "golden")
    for sheet in board.parent.rglob("*.kicad_sch"):
        sheet.unlink()
    return board


def test_a_board_named_like_an_autosave_is_watched_like_any_other(tmp_path: Path) -> None:
    board = _golden(tmp_path)
    for sheet in board.parent.rglob("*.kicad_sch"):
        sheet.unlink()
    for suffix in (".kicad_pcb", ".kicad_pro"):
        board.with_suffix(suffix).rename(board.with_name("_autosave-b" + suffix))
    board = board.with_name("_autosave-b.kicad_pcb")
    baseline = snapshot_rules(board, drc=lambda *_a, **_kw: _report())

    def drc(_copy, **_kw):
        os.utime(board.with_suffix(".kicad_pro"), ns=(1, 1))
        return _report()

    result = verify_board(board, parity="not_applicable", parity_reason="recovered", baseline=baseline, drc=drc)

    assert result["verdict"] == "INCOMPLETE"


def test_a_folder_that_cannot_be_listed_is_not_called_an_unreadable_board(tmp_path: Path, monkeypatch) -> None:
    board = _linked_board(tmp_path, "path")
    monkeypatch.setattr(gate_state, "_MAX_FILES", 0)

    why = gate._from_schematic(board) or ""

    assert "folder holds a schematic" in why and "board could not be read" not in why
