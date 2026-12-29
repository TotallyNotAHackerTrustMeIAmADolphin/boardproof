"""A revision token stands for the bytes its plan was made from (issue 772).

``checkpoint.reads_before_issue`` hashes the project before the propose function reads it, and ``Pending.issue``
refuses without that record. So an edit made while the plan is computed is drift at the confirm.
"""

from __future__ import annotations

import importlib
import pkgutil
from pathlib import Path

import pytest

import boardproof
from boardproof import checkpoint, pour_step, project_rename, property_rename, verify_board, write_layer
from tests import test_checkpoint, test_pour_step, test_rename_property
from tests._fixture_copy import copy_fixture
from tests.test_ratchets import _registered_tools

_template = test_rename_property._template
project = test_rename_property.project
tools = test_rename_property.tools
board = test_pour_step.board

# Registered propose tools that keep their own store, not ``checkpoint.Pending``, and what their confirm looks at.
# Only the pour step compares a hash of what was read. What the others leave open: issue 776.
OWN_STORE = {
    "propose_pour_step": "hashes the board before reading it (tested below)",
    "propose_route_with_freerouting": "no hash at the confirm: it only adds copper",
    "propose_route_with_retry": "no hash at the confirm: it only adds copper",
    "propose_staged_freerouting": "routes from its own hashed copy; confirm_route compares the files with it (test_staged_freerouting)",
    "propose_autoplacement": "no hash: the confirm checks lock, outline and overlap, not whether the footprint was moved",
    "propose_placement_optimization": "no hash: the confirm checks lock, outline and overlap, not whether the footprint was moved",
    "propose_remove_graphic_items": "no hash: the confirm removes the listed uuids",
    "propose_component_match": "reads no project file",
}
CORE_NAME = {"propose_label_stubs": "boardproof.label_stubs.propose"}


def _bound_functions() -> dict[str, object]:
    found: dict[str, object] = {}
    for info in pkgutil.iter_modules(boardproof.__path__):
        if info.name.startswith("_"):
            continue
        module = importlib.import_module(f"boardproof.{info.name}")
        for name, value in vars(module).items():
            if getattr(value, "reads_before_issue", False) is True and value.__module__ == module.__name__:
                found[name] = value
                found[f"{module.__name__}.{name}"] = value
    return found


def test_every_registered_propose_tool_hashes_before_it_reads_or_is_listed() -> None:
    registered = {t.name for t in _registered_tools() if t.name.startswith("propose_")}
    bound = _bound_functions()
    unbound = {name for name in registered if CORE_NAME.get(name, name) not in bound}
    assert unbound == set(OWN_STORE), (sorted(unbound - set(OWN_STORE)), sorted(set(OWN_STORE) - unbound))


def _any_board(folder: Path) -> Path:
    copy_fixture(test_checkpoint.GOLDEN_DIR, folder)
    return folder / test_checkpoint.GOLDEN_NAME


def test_issue_refuses_without_a_hash_taken_before_the_read(tmp_path: Path) -> None:
    pcb = _any_board(tmp_path / "proj")
    pending = checkpoint.Pending(clock=lambda: 0.0)
    with pytest.raises(checkpoint.Refused, match="before"):
        pending.issue(pcb, {})
    with checkpoint.reading(), pytest.raises(checkpoint.Refused, match="before"):
        pending.issue(pcb, {})


def test_issue_refuses_an_outside_file_without_a_digest_and_binds_the_one_taken_before(tmp_path: Path) -> None:
    pcb = _any_board(tmp_path / "proj")
    outside = tmp_path / "model.step"
    outside.write_text("old")
    pending = checkpoint.Pending(clock=lambda: 0.0)
    with checkpoint.reading():
        checkpoint.mark_read(pcb)
        with pytest.raises(checkpoint.Refused, match="model.step"):
            pending.issue(pcb, {}, extra_files=[outside])
        checkpoint.mark_file(outside)
        outside.write_text("new")  # changed after the read, before the token
        token = pending.issue(pcb, {}, extra_files=[outside])
    assert pending.claim(token, pcb, drift_reason="drift")[1] == {"status": "error", "reason": "drift"}


@pytest.mark.parametrize("sheet", [None, "mcu.kicad_sch"], ids=["from_the_root", "from_a_child_sheet"])
def test_a_sheet_edited_while_a_rename_is_planned_is_drift(project: Path, tools, monkeypatch, sheet) -> None:
    real = property_rename._plan

    def plan_then_user_edits(*args):
        result = real(*args)
        test_rename_property._set(tools, project, "mcu.kicad_sch", "R20", {"Note": "edited meanwhile"})
        return result

    monkeypatch.setattr(property_rename, "_plan", plan_then_user_edits)
    given = str(project if sheet is None else project.parent / sheet)
    proposed = property_rename.propose_rename_property(given, "LCSC", "LCSC Part")
    assert proposed["ok"] is True, proposed
    confirmed = property_rename.confirm_rename_property(given, proposed["revision_token"])
    assert confirmed["ok"] is False and property_rename._DRIFT in confirmed["reason"], confirmed


def test_a_board_edited_while_a_pour_is_planned_is_drift(board: Path, tmp_path: Path, monkeypatch) -> None:
    real = pour_step.krt.board_pour_info

    def info_then_user_edits(src):
        found = real(src)
        test_pour_step.add_zone(board)
        return found

    monkeypatch.setattr(pour_step.krt, "board_pour_info", info_then_user_edits)
    proposed = pour_step.propose_pour_step(board, pours={"GND": "B.Cu"}, output_dir=tmp_path / "o")
    assert proposed["status"] == "proposed", proposed
    monkeypatch.undo()
    confirmed = pour_step.confirm_pour_step(board, proposed["revision_token"], parity="not_applicable",
                                            parity_reason="fixture", baseline={})
    assert confirmed["status"] == "error" and "changed since" in confirmed["reason"], confirmed
    assert write_layer.load(board).name == "kicad_pcb"


@pytest.mark.parametrize("before", ["absent", "other"])
def test_a_view_settings_file_kicad_cli_writes_during_the_planning_is_no_drift(tmp_path: Path, before) -> None:
    """``kicad-cli`` creates or rewrites it. The token still carries the gate's hash, the file included."""
    pcb = _any_board(tmp_path / "proj")
    views = pcb.with_suffix(".kicad_prl")
    views.unlink()
    if before == "other":
        views.touch()
    pending = checkpoint.Pending(clock=lambda: 0.0)
    with checkpoint.reading():
        checkpoint.mark_read(pcb)
        copy_fixture(test_checkpoint.GOLDEN_DIR, tmp_path / "again")
        (tmp_path / "again" / views.name).replace(views)  # the planning writes it
        token = pending.issue(pcb, {})
    assert checkpoint.token_project_hash(token) == test_checkpoint._composite(pcb)
    assert pending.claim(token, pcb, drift_reason="drift") == ({}, None)


def test_a_design_edit_stays_drift_when_the_view_settings_change_too(tmp_path: Path) -> None:
    pcb = _any_board(tmp_path / "proj")
    pending = checkpoint.Pending(clock=lambda: 0.0)
    with checkpoint.reading():
        checkpoint.mark_read(pcb)
        pcb.with_suffix(".kicad_prl").unlink()
        test_checkpoint._touch_project_file(pcb)
        token = pending.issue(pcb, {})
    assert pending.claim(token, pcb, drift_reason="drift")[1] == {"status": "error", "reason": "drift"}


def _digested(monkeypatch) -> list[str]:
    names: list[str] = []
    real = checkpoint._digest
    monkeypatch.setattr(checkpoint, "_digest", lambda path: names.append(path.name) or real(path))
    return names


def test_mark_tree_opens_no_file_of_a_folder_without_a_project(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "notes.txt").touch()
    names = _digested(monkeypatch)
    with checkpoint.reading():
        checkpoint.mark_tree(tmp_path)
    assert names == []


def test_mark_tree_leaves_out_what_is_no_regular_file(tmp_path: Path, monkeypatch) -> None:
    pcb = _any_board(tmp_path / "proj")
    (pcb.parent / "pipe").touch()  # stands for a pipe: opening a real one would wait for its writer
    (pcb.parent / "plain").touch()
    real = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda self: self.name != "pipe" and real(self))
    names = _digested(monkeypatch)
    with checkpoint.reading():
        checkpoint.mark_tree(pcb.parent)
    assert "plain" in names and "pipe" not in names


def test_a_rename_of_a_project_over_the_size_limit_is_refused_before_it_is_hashed(tmp_path: Path, monkeypatch) -> None:
    pcb = _any_board(tmp_path / "proj")
    monkeypatch.setattr(verify_board, "_MAX_COPY_BYTES", 10)
    names = _digested(monkeypatch)
    result = project_rename.propose_rename_project(str(pcb.parent), "other")
    assert result["ok"] is False and result["code"] == "copy_failed", result
    assert names == []


@pytest.mark.parametrize("fails", [(verify_board, "_directory_size"), (checkpoint, "mark_tree")], ids=["size", "hashing"])
def test_a_project_folder_that_cannot_be_read_refuses_the_rename_by_name(tmp_path: Path, monkeypatch, fails) -> None:
    pcb = _any_board(tmp_path / "proj")

    def denied(*args):
        raise PermissionError("denied")

    monkeypatch.setattr(*fails, denied)
    result = project_rename.propose_rename_project(str(pcb.parent), "other")
    assert result["ok"] is False and result["code"] == "copy_failed" and "denied" in result["reason"], result


def test_an_edit_between_the_two_hashes_of_issue_is_drift(tmp_path: Path, monkeypatch) -> None:
    pcb = _any_board(tmp_path / "proj")
    pending = checkpoint.Pending(clock=lambda: 0.0)
    edited: list[bool] = []

    def then_edit(real):
        def read(path):
            found = real(path)
            if not edited:  # after whichever of the two returns first
                edited.append(True)
                test_checkpoint._touch_project_file(pcb)
            return found

        return read

    with checkpoint.reading():
        checkpoint.mark_read(pcb)
        for name in ("composite_hash", "_design_hash"):
            monkeypatch.setattr(checkpoint, name, then_edit(getattr(checkpoint, name)))
        token = pending.issue(pcb, {})
    monkeypatch.undo()
    assert edited and pending.claim(token, pcb, drift_reason="drift")[1] == {"status": "error", "reason": "drift"}


def test_a_design_hash_that_could_not_be_taken_proves_nothing(tmp_path: Path, monkeypatch) -> None:
    pcb = _any_board(tmp_path / "proj")
    pending = checkpoint.Pending(clock=lambda: 0.0)
    monkeypatch.setattr(checkpoint, "_design_hash", lambda path: None)
    with checkpoint.reading():
        checkpoint.mark_read(pcb)
        test_checkpoint._touch_project_file(pcb)
        token = pending.issue(pcb, {})
    assert pending.claim(token, pcb, drift_reason="drift")[1] == {"status": "error", "reason": "drift"}
