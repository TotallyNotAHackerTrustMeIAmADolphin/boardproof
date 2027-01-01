"""Issue 734: self-checks of the tools that write a board that no test ran through. Each case plants one fault (in the
written board, in the write step or in KiCad's answer) and needs the one check that names it: with that check off, the
case is red. ``schematic_import._netlist_mismatches`` is run by tests/test_bracket_stacks_netlist.py already."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import board_outline, footprint_library_diff as fld, footprint_library_update as flu, input_prep
from boardproof import isolation, orphan_footprints, pour_step, schematic_import as si, silk_minimums as sm
from boardproof import kept_nets, testpoint_placement as tpp, write_layer
from tests import test_board_outline as outline, test_footprint_library_update as lib, test_isolation as iso
from tests import test_orphan_footprints as orphans, test_schematic_import as imports, test_silk_minimums as silk
from tests._broken_write import UNREADABLE, assert_refused, unreadable_after
from tests.test_store_refilled_fill import _outline_only
from tests.test_testpoint_placement import _ready

pytestmark = pytest.mark.skipif(not orphans._cli(), reason="kicad-cli not installed")

board = outline.board  # the golden board
project, pcb = imports.project, imports.pcb  # rung 1, board and schematic
HOLES = [{"reference": "H1", "x": 105, "y": 75, "footprint": outline.HOLE, "keepout_radius_mm": 3.0}]


# --- the written board cannot be read back ---------------------------------------------------------------------


def _outline(src: Path, out: Path):
    found = board_outline.propose_board_outline(src, outline.RECT, output_dir=out)
    return found, lambda: board_outline.confirm_board_outline(src, found["revision_token"], drc=outline._no_outline_drc)


def _input_prep(src: Path, out: Path):
    found = input_prep.propose_input_preparation(src, out)
    return found, lambda: input_prep.confirm_input_preparation(src, found["revision_token"], parity="required", drc=iso_drc)


def _isolation(src: Path, out: Path):
    found = isolation.propose_keepouts_and_slots(src, keepouts=[iso.MAINS], output_dir=out)
    return found, lambda: isolation.confirm_keepouts_and_slots(src, found["revision_token"], drc=iso_drc)


def _silk(src: Path, out: Path):
    found = sm.propose_silkscreen_minimums(src, out)
    return found, lambda: sm.confirm_silkscreen_minimums(src, found["revision_token"])


def iso_drc(_pcb, **_kwargs) -> dict:
    return iso.CLEAN


def _cannot_be_read_back(monkeypatch, src: Path, out: Path, module, run, write_name: str = "_write") -> None:
    before = src.read_bytes()
    found, confirm = run(src, out)
    assert found["status"] == "proposed", found
    unreadable_after(monkeypatch, module, write_name)
    assert_refused(confirm(), src, before, out, reason=UNREADABLE)


def test_an_outline_that_cannot_be_read_back_is_refused(board, tmp_path, monkeypatch):
    _cannot_be_read_back(monkeypatch, board, tmp_path / "out", board_outline, _outline)


def test_keepouts_that_cannot_be_read_back_are_refused(tmp_path, monkeypatch):
    _cannot_be_read_back(monkeypatch, iso.build(tmp_path), tmp_path / "out", isolation, _isolation)


def test_raised_silkscreen_that_cannot_be_read_back_is_refused(tmp_path, monkeypatch):
    _cannot_be_read_back(monkeypatch, silk._build(tmp_path / "proj"), tmp_path / "out", sm, _silk)


def test_prepared_input_that_cannot_be_read_back_is_refused(tmp_path, monkeypatch):
    from tests import test_input_prep as prep

    src = prep._build_fixture(tmp_path / "proj")
    _cannot_be_read_back(monkeypatch, src, tmp_path / "out", input_prep, _input_prep)


def test_an_orphan_removal_that_cannot_be_read_back_is_refused(tmp_path, monkeypatch):
    src = orphans.make_board(tmp_path)

    def run(src: Path, out: Path):
        found = orphan_footprints.propose_orphan_footprint_removal(src, output_dir=out)
        return found, lambda: orphan_footprints.confirm_orphan_footprint_removal(src, found["revision_token"])

    _cannot_be_read_back(monkeypatch, src, tmp_path / "out", orphan_footprints, run)


def test_an_import_that_cannot_be_read_back_is_refused(pcb, tmp_path, monkeypatch):
    def run(src: Path, out: Path):
        found = si.propose_schematic_import(src, output_dir=out)
        return found, lambda: si.confirm_schematic_import(src, found["revision_token"])

    _cannot_be_read_back(monkeypatch, pcb, tmp_path / "out", si, run, "_build_inner")


def test_a_placement_that_cannot_be_read_back_is_refused(tmp_path, monkeypatch):
    """KiCad saves this board in the write, so the net check of ``checkpoint`` (issue 919) is the first to load it."""
    src, found, before = _ready(tmp_path)
    unreadable_after(monkeypatch, tpp)
    done = tpp.confirm_testpoint_placement(src, found["revision_token"])
    assert_refused(done, src, before, tmp_path / "out", reason=f"the reload could not run on the written copy: {UNREADABLE}")


def test_a_placement_that_stops_being_readable_in_the_verify_is_refused(tmp_path, monkeypatch):
    """The reload is run by ``testpoint_placement._checked``: without its refusal the confirm raises the plain error."""
    src, found, before = _ready(tmp_path)
    real_verify, real_load = tpp._verify, write_layer.load

    def verify(tmp: Path, state: dict) -> dict:
        def load(path, *args, **kwargs):
            if Path(path) == state["pcb"]:
                raise ValueError(UNREADABLE)
            return real_load(path, *args, **kwargs)

        monkeypatch.setattr(write_layer, "load", load)
        return real_verify(tmp, state)

    monkeypatch.setattr(tpp, "_verify", verify)
    done = tpp.confirm_testpoint_placement(src, found["revision_token"])
    assert_refused(done, src, before, tmp_path / "out", reason=f"the reload could not run on the written copy: {UNREADABLE}")


def test_an_unreadable_source_is_not_reported_as_an_unreadable_revision(tmp_path, monkeypatch):
    def load(path, *args, **kwargs):
        if Path(path).name == "source.kicad_pcb":
            raise ValueError(UNREADABLE)

    monkeypatch.setattr(write_layer, "load", load)
    with pytest.raises(ValueError, match=UNREADABLE) as raised:
        kept_nets.between(tmp_path / "source.kicad_pcb", tmp_path / "written.kicad_pcb")
    assert not isinstance(raised.value, kept_nets.Unreadable)


# --- the written board is not the plan -------------------------------------------------------------------------


def test_a_mounting_hole_that_is_not_where_declared_is_refused(board, tmp_path, monkeypatch):
    before = board.read_bytes()
    found = board_outline.propose_board_outline(board, outline.RECT, mounting_holes=HOLES, output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    real = write_layer.save_pcb

    def moved(saved, path=None):
        for node in saved._sexp.children:
            if node.name == "footprint" and board_outline._fp_reference(node) == "H1":
                write_layer.set_number(node.find("at"), 0, 106.0)
        return real(saved, path)

    monkeypatch.setattr(write_layer, "save_pcb", moved)
    done = board_outline.confirm_board_outline(board, found["revision_token"], drc=outline._no_outline_drc)
    assert_refused(done, board, before, tmp_path / "out", reason="raw (at ...) of H1 after reload")


def test_a_slot_of_another_shape_than_planned_is_refused(tmp_path, monkeypatch):
    src = iso.build(tmp_path)
    before = src.read_bytes()
    found = isolation.propose_keepouts_and_slots(src, slots=[iso.SLOT], output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    real_write, real_shape = isolation._write, isolation._slot_geometry

    def longer(spec):
        return real_shape({**spec, "x2": spec["x2"] + 1})

    def write(*args):
        with monkeypatch.context() as during:
            during.setattr(isolation, "_slot_geometry", longer)
            return real_write(*args)

    monkeypatch.setattr(isolation, "_write", write)
    done = isolation.confirm_keepouts_and_slots(src, found["revision_token"], drc=iso_drc)
    assert_refused(done, src, before, tmp_path / "out", reason="is not the planned shape")


def test_silkscreen_the_tool_left_alone_that_changed_is_refused(tmp_path, monkeypatch):
    src = silk._build(tmp_path / "proj")
    silk._append(src, silk._DIM)  # a text the tool lists as unhandled and does not compare one by one
    before = src.read_bytes()
    found = sm.propose_silkscreen_minimums(src, tmp_path / "out")
    real = write_layer.save_pcb

    def reworded(saved, path=None):
        dimension = next(n for n in saved._sexp.children if n.name == "dimension")
        dimension.find("gr_text").set_value(0, "11.0 mm")
        return real(saved, path)

    monkeypatch.setattr(write_layer, "save_pcb", reworded)
    done = sm.confirm_silkscreen_minimums(src, found["revision_token"])
    assert_refused(done, src, before, tmp_path / "out", reason="unhandled silkscreen items changed")


def test_silkscreen_still_below_the_minimums_is_refused(tmp_path, monkeypatch):
    src = silk._build(tmp_path / "proj")
    before = src.read_bytes()
    found = sm.propose_silkscreen_minimums(src, tmp_path / "out")
    real_write, real_plan = sm._write, sm._plan

    def skips_one(record, *args):
        return None if record["text"] == "SMALL-TOP" else real_plan(record, *args)

    def write(*args):
        with monkeypatch.context() as during:
            during.setattr(sm, "_plan", skips_one)
            return real_write(*args)

    monkeypatch.setattr(sm, "_write", write)
    done = sm.confirm_silkscreen_minimums(src, found["revision_token"])
    assert_refused(done, src, before, tmp_path / "out", reason="still below the minimums", item="SMALL-TOP")


# --- the library footprint update ------------------------------------------------------------------------------


def _update(tmp_path: Path, drc=lib.NO_DRC):
    src, libraries = lib.project(tmp_path)
    before = src.read_bytes()
    found = lib.propose(src, libraries, tmp_path)
    assert found["status"] == "proposed", found
    return src, before, lambda: lib.confirm(src, found, drc)


def test_a_footprint_update_that_cannot_be_read_back_is_refused(tmp_path, monkeypatch):
    src, before, confirm = _update(tmp_path)
    unreadable_after(monkeypatch, flu)
    assert_refused(confirm(), src, before, tmp_path / "out", reason=f"file failed to re-parse: {UNREADABLE}")


def test_a_footprint_update_that_adds_a_top_level_node_is_refused(tmp_path, monkeypatch):
    src, before, confirm = _update(tmp_path)
    lib._corrupt_on_save(monkeypatch, lambda root: root.append(root.find("general")))
    assert_refused(confirm(), src, before, tmp_path / "out", item="top-level nodes")


def test_a_footprint_update_that_loses_the_footprint_is_refused(tmp_path, monkeypatch):
    src, before, confirm = _update(tmp_path)
    lib._corrupt_on_save(monkeypatch, lambda root: root.children.remove(lib._board_footprint(root)))
    done = confirm()
    assert_refused(done, src, before, tmp_path / "out")
    assert {"item": "R1", "expected": "a footprint", "actual": "missing"}.items() <= done["mismatches"]["items"][-1].items(), done


def test_a_footprint_that_cannot_be_compared_with_its_library_is_refused(tmp_path, monkeypatch):
    src, before, confirm = _update(tmp_path)
    real = flu._write

    def cannot(*_args):
        raise fld.DiffError("planted: not comparable")

    def write(*args):
        state = real(*args)
        monkeypatch.setattr(fld, "compare_footprint", cannot)
        return state

    monkeypatch.setattr(flu, "_write", write)
    assert_refused(confirm(), src, before, tmp_path / "out", item="R1 comparison")


def test_a_footprint_update_whose_drc_does_not_run_on_the_copy_is_refused(tmp_path):
    calls: list = []

    def once(_pcb, **_kwargs):
        calls.append(1)
        if len(calls) > 1:  # the first run is the one before the write
            raise RuntimeError("planted: DRC does not run")
        return lib.NO_DRC(_pcb)

    src, before, confirm = _update(tmp_path, once)
    assert_refused(confirm(), src, before, tmp_path / "out", reason="connectivity check could not run on the written copy")


# --- the fill stored in place ----------------------------------------------------------------------------------


def test_a_stored_fill_that_is_not_the_verified_revision_leaves_the_board(tmp_path, monkeypatch):
    src = _outline_only(tmp_path)
    before = src.read_bytes()
    real = write_layer.save

    def extra(root, path, *args, **kwargs):
        if Path(path) == src:  # the last write, onto the board itself
            root.append(root.find("general"))
        return real(root, path, *args, **kwargs)

    monkeypatch.setattr(write_layer, "save", extra)
    done = pour_step.store_refilled_fill(src)
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert "differs from the verified revision" in done["reason"] and src.read_bytes() == before
