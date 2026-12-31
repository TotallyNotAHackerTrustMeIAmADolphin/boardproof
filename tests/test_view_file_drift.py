"""KiCad's view file (``.kicad_prl``) is no change of the board (issue 895): a confirm ignores it where nothing that is graded or written
depends on it, and names it where something does (the project rename)."""

from __future__ import annotations

import importlib
import pkgutil
from pathlib import Path

import pytest

import boardproof
from boardproof import (apply_revision, board_texts, board_title_block, checkpoint, copper_width_compare, kicad_cli, library_removal,
                        pad_stitching_vias, track_merge, track_width_edit, via_grid, write_layer)
from tests import (test_board_texts, test_library_removal, test_pad_stitching_vias, test_rename_project, test_track_width_edit, test_via_grid,
                   test_width_paths_of_writers)
from tests._kicad_faults import drift

_template = test_rename_project._template
root = test_rename_project.root
tools = test_rename_project.tools
canned = test_rename_project.canned
board = test_track_width_edit.board


def _change_view(pcb: Path) -> None:
    view = pcb.with_suffix(".kicad_prl")
    if view.exists():
        drift(view)
    else:
        write_layer.save_project({}, view)


def test_a_check_between_propose_and_confirm_does_not_end_the_proposal(kicad_demo, tmp_path: Path) -> None:
    pcb = kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"
    view = pcb.with_suffix(".kicad_prl")
    view.unlink(missing_ok=True)
    proposal = track_merge.propose_track_cleanup(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    kicad_cli.run_drc(pcb)  # the project's own read-only check, on the project's own file
    assert view.is_file(), "kicad-cli no longer writes the view file: this test proves nothing"
    done = track_merge.confirm_track_cleanup(pcb, proposal["revision_token"])
    assert done["status"] == "cleaned", done
    _change_view(pcb)
    again = apply_revision.propose_apply_revision(pcb, done["output_pcb"])
    assert again["status"] == "proposed", again
    _change_view(pcb)
    applied = apply_revision.confirm_apply_revision(pcb, again["revision_token"])
    assert applied["status"] == "applied", applied


def test_a_view_file_that_changes_while_a_proposal_reads_is_no_change(tmp_path: Path) -> None:
    pcb = test_pad_stitching_vias.board(tmp_path, *test_pad_stitching_vias.BOTH, test_pad_stitching_vias.smd("TP1"))

    def fill(copy: Path) -> None:
        kicad_cli.refill_and_save(copy)
        _change_view(pcb)

    proposal = pad_stitching_vias.propose_pad_stitching_vias(pcb, output_dir=tmp_path / "out", fill=fill)
    assert proposal["status"] == "proposed", proposal


def test_the_rename_that_rewrites_the_view_file_says_that_it_changed(root, tools, canned) -> None:
    proposal = test_rename_project._propose(tools, root)
    assert proposal["ok"], proposal
    before = root.with_suffix(".kicad_sch").read_bytes()
    _change_view(root)
    done = tools["confirm_rename_project"](str(root.parent), proposal["revision_token"])
    assert not done["ok"] and ".kicad_prl" in done["reason"] and "rename" in done["reason"], done
    assert root.with_suffix(".kicad_sch").read_bytes() == before


def test_a_view_file_that_appears_is_named_by_the_rename_too(root, tools, canned) -> None:
    root.with_suffix(".kicad_prl").unlink()
    proposal = test_rename_project._propose(tools, root)
    assert proposal["ok"], proposal
    _change_view(root)
    done = tools["confirm_rename_project"](str(root.parent), proposal["revision_token"])
    assert not done["ok"] and ".kicad_prl" in done["reason"], done


def test_the_rename_still_gives_its_own_reason_for_a_real_change(root, tools, canned) -> None:
    proposal = test_rename_project._propose(tools, root)
    drift(root.with_suffix(".kicad_dru"))
    _change_view(root)
    done = tools["confirm_rename_project"](str(root.parent), proposal["revision_token"])
    assert not done["ok"] and "a file of the project changed" in done["reason"] and ".kicad_prl" not in done["reason"], done


def test_a_view_file_that_appears_does_not_end_a_library_removal(tmp_path: Path) -> None:
    pcb = test_library_removal.project(tmp_path)
    pcb.with_suffix(".kicad_prl").unlink(missing_ok=True)
    found = test_library_removal.propose(pcb, tmp_path)
    assert found["status"] == "proposed", found
    _change_view(pcb)
    done = library_removal.confirm_library_removal(pcb, found["revision_token"])
    assert done["status"] == "written", done


def test_a_view_file_that_starts_to_name_an_entry_still_ends_a_library_removal(tmp_path: Path) -> None:
    pcb = test_library_removal.project(tmp_path)
    found = test_library_removal.propose(pcb, tmp_path)
    write_layer.save_project({"last": "project_parts:OLD"}, pcb.with_suffix(".kicad_prl"))
    done = library_removal.confirm_library_removal(pcb, found["revision_token"])
    assert done["status"] == "error", done
    assert not (tmp_path / "out").exists()


def _view_changes_before_the_token(monkeypatch, pcb: Path) -> None:
    """The view file changes after the proposal read the project and before its last look at it."""
    real = checkpoint.Pending.issue

    def issue(self, *args, **kwargs) -> str:
        _change_view(pcb)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(checkpoint.Pending, "issue", issue)


def test_board_texts_and_title_block_take_it_for_no_change(tmp_path: Path, monkeypatch) -> None:
    pcb = test_board_texts._board(tmp_path, [])
    _view_changes_before_the_token(monkeypatch, pcb)
    texts = board_texts.propose_board_texts(pcb, [{"action": "add", "text": "A", "x": 150, "y": 90, "layer": "F.SilkS"}], tmp_path / "texts")
    assert texts["status"] == "proposed", texts
    title = board_title_block.propose_board_title_block(pcb, fields={"rev": "2"}, output_dir=tmp_path / "title")
    assert title["status"] == "proposed", title


def test_track_widths_take_it_for_no_change(board: Path, monkeypatch) -> None:
    _view_changes_before_the_token(monkeypatch, board)
    found = track_width_edit.propose_track_width_edits(board, [{"width_mm": 0.3, "uuids": [test_track_width_edit.U.format(1)]}],
                                                       fill=test_track_width_edit._clean)
    assert found["status"] == "proposed", found


def test_a_via_grid_takes_it_for_no_change(tmp_path: Path) -> None:
    pcb = test_via_grid.board(tmp_path, *test_via_grid.BOTH)

    def fill(copy: Path) -> None:
        kicad_cli.refill_and_save(copy)
        _change_view(pcb)

    found = via_grid.propose_via_grid(pcb, [test_via_grid.SPEC | {"zone": test_via_grid.ZONE, "pitch": 4}], output_dir=tmp_path / "out", fill=fill)
    assert found["status"] == "proposed", found


def test_the_width_comparison_takes_it_for_no_change(tmp_path: Path, monkeypatch) -> None:
    widths = test_width_paths_of_writers
    widths.stub_refill(monkeypatch)
    src, revision = widths.board(tmp_path / "a", *widths.ENDS, widths.TRACK), widths.board(tmp_path / "b", *widths.ENDS, widths.TRACK)
    token = widths.proposal_token(src)
    _change_view(src)
    found = copper_width_compare.revision_widths(src, token, revision, widths.PATHS, lambda pcb: None, max_bytes=widths.CAP)["copper_width"]
    assert found["status"] == "measured" and found["counts_by_kind"] == {"within_tolerance": 1}, found


def _pairs() -> dict[str, checkpoint.Pending]:
    found = {}
    for info in pkgutil.iter_modules(boardproof.__path__):
        if not info.name.startswith("_"):
            module = importlib.import_module(f"boardproof.{info.name}")
            found |= {f"{info.name}.{n}": v for n, v in vars(module).items() if isinstance(v, checkpoint.Pending)}
    return found


def test_only_the_rename_binds_the_view_file() -> None:
    assert len(_pairs()) > 40
    assert [name for name, pair in _pairs().items() if pair.view_file is not None] == ["project_rename._PENDING"]


@pytest.mark.parametrize("name", [".kicad_pcb", ".kicad_pro", ".kicad_dru", ".kicad_sch"])
def test_a_real_change_is_drift_whatever_the_view_file_does(tmp_path: Path, name: str) -> None:
    pcb = test_pad_stitching_vias.board(tmp_path)
    changed = pcb.with_suffix(name)
    changed.touch()
    pending = checkpoint.Pending(clock=lambda: 0.0)
    with checkpoint.reading():
        checkpoint.mark_read(pcb)
        token = pending.issue(pcb, {})
    _change_view(pcb)
    drift(changed)
    assert pending.claim(token, pcb, drift_reason="drift") == (None, {"status": "error", "reason": "drift"})
