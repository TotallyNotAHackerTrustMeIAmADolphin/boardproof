"""Issue 669: self-checks of the tools that write copper that no test ran through. Each case plants one fault (in the
written board, in the write step or in KiCad's answer) and needs the one check that names it: with that check off, the
case is red. KiCad's DRC is a stub where its answer is not the point; the fills are KiCad's where a tool needs them."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import changed_copper, dangling_copper, kicad_cli, stitching_vias, track_edit, track_merge
from boardproof import track_widening, via_fill_move, via_reduction, write_layer, zone_outline_edit, zone_refill
from boardproof.toolsets import routing
from tests import test_add_traces_specs, test_dangling_copper, test_track_widening, test_via_reduction
from tests import test_dangling_via_move as moved
from tests import test_zone_outline_edit as outline
from tests._broken_write import UNREADABLE, assert_refused, unreadable_after
from tests.test_track_merge import CLEAN, _board, _seg
from tests.test_orphan_footprints import _cli
from tests.test_zone_islands import island_board

pytestmark = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")

CUT = "planted: DRC does not run"

stubs = test_dangling_copper.board  # the rung-1 board with dangling copper far from the parts
demo = test_track_widening.demo  # pic_programmer without its copper graphics
led = test_add_traces_specs.pcb
GOOD = test_add_traces_specs.GOOD


def _stub(_pcb, **_kwargs) -> dict:
    return CLEAN


def _cut_after_the_write(armed: dict, answer=_stub):
    """A DRC that answers as ``answer`` does until ``armed`` is filled, then raises."""
    def drc(pcb, **kwargs):
        if armed:
            raise RuntimeError(CUT)
        return answer(pcb, **kwargs)
    return drc


def _armed_by(monkeypatch: pytest.MonkeyPatch, module) -> dict:
    """Filled when ``module``'s write step is done, so that only the self-check sees a broken DRC."""
    armed: dict = {}
    real = module._write

    def write(*args, **kwargs):
        state = real(*args, **kwargs)
        armed["written"] = True
        return state

    monkeypatch.setattr(module, "_write", write)
    return armed


# --- the written board cannot be read back ---------------------------------------------------------------------


def _track_edit(pcb: Path, out: Path):
    found = track_edit.propose_track_end_moves(
        pcb, [{"net": "+3V3", "layer": "F.Cu", "from": [2, 1], "to": [2, 1.5]}], output_dir=out)
    return found, lambda: track_edit.confirm_track_edit(pcb, found["revision_token"])


def _dangling(pcb: Path, out: Path):
    found = dangling_copper.propose_dangling_copper_removal(pcb, output_dir=out)
    return found, lambda: dangling_copper.confirm_dangling_copper_removal(pcb, found["revision_token"])


@pytest.mark.parametrize("module, run, reason", [
    (dangling_copper, _dangling, "failed to re-parse"),
    (track_edit, _track_edit, "failed to re-parse"),
], ids=["dangling copper", "track edit"])
def test_copper_edit_of_a_board_that_cannot_be_read_back_is_refused(stubs, tmp_path, monkeypatch, module, run, reason):
    before = stubs.read_bytes()
    found, confirm = run(stubs, tmp_path / "out")
    assert found["status"] == "proposed", found
    unreadable_after(monkeypatch, module)
    assert_refused(confirm(), stubs, before, tmp_path / "out", reason=f"{reason}: {UNREADABLE}")


def test_a_track_cleanup_that_cannot_be_read_back_is_refused(demo, tmp_path, monkeypatch):
    pcb = _board(demo, _seg(1, (1, 1), (3, 1)), _seg(2, (3, 1), (5, 1)))
    before = pcb.read_bytes()
    found = track_merge.propose_track_cleanup(pcb, output_dir=tmp_path / "out")
    unreadable_after(monkeypatch, track_merge)
    done = track_merge.confirm_track_cleanup(pcb, found["revision_token"], drc=_stub)
    assert_refused(done, pcb, before, tmp_path / "out", reason=f"failed to re-parse: {UNREADABLE}")


def _reduction(tmp_path: Path) -> tuple[Path, dict, bytes]:
    pcb = test_via_reduction._board(tmp_path)
    router = test_via_reduction._router([test_via_reduction.seg(141, 86.23, 147.5, 85.5)])
    found = test_via_reduction._propose(pcb, router, output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    return pcb, found, pcb.read_bytes()


def test_a_via_reduction_that_cannot_be_read_back_is_refused(tmp_path, monkeypatch):
    pcb, found, before = _reduction(tmp_path)
    unreadable_after(monkeypatch, via_reduction)
    done = via_reduction.confirm_via_reduction(pcb, found["revision_token"])
    assert_refused(done, pcb, before, tmp_path / "out", reason=f"failed to re-parse: {UNREADABLE}")


def _lose_a_footprint(pcb: Path, real, texts) -> None:
    real(pcb, texts)
    root = write_layer.load(pcb)
    root.children.remove(next(n for n in root.children if not n.is_atom and n.name == "footprint"))
    write_layer.save(root, pcb)


@pytest.mark.parametrize("item, fault", [
    ("non-copper nodes", _lose_a_footprint),
    ("copper of VCC", lambda pcb, real, texts: real(pcb, {**texts, "VCC": []})),
], ids=["non-copper", "the rerouted net"])
def test_a_via_reduction_that_wrote_something_else_is_refused(tmp_path, monkeypatch, item, fault):
    pcb, found, before = _reduction(tmp_path)
    real = via_reduction._replace_net_copper
    monkeypatch.setattr(via_reduction, "_replace_net_copper", lambda written, texts: fault(written, real, texts))
    done = via_reduction.confirm_via_reduction(pcb, found["revision_token"])
    assert_refused(done, pcb, before, tmp_path / "out", item=item)


def test_a_zone_refill_that_cannot_be_read_back_is_refused(tmp_path, monkeypatch):
    pcb = island_board(tmp_path, ring=None, refill=False)
    before = pcb.read_bytes()
    found = zone_refill.propose_zone_refill(pcb, output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    unreadable_after(monkeypatch, zone_refill)
    done = zone_refill.confirm_zone_refill(pcb, found["revision_token"], fill=lambda _pcb: None)
    assert_refused(done, pcb, before, tmp_path / "out", reason=f"failed to re-parse: {UNREADABLE}")


def test_a_zone_outline_edit_that_cannot_be_read_back_is_refused(tmp_path, monkeypatch):
    pcb = outline._two(tmp_path)
    before = pcb.read_bytes()
    found = outline._propose(pcb, tmp_path, {"uuid": outline.A, "add_rect": outline.TAB})
    assert found["status"] == "proposed", found
    unreadable_after(monkeypatch, zone_outline_edit)
    done = zone_outline_edit.confirm_zone_outline_edits(pcb, found["revision_token"], fill=lambda _pcb: None, drc=_stub)
    assert_refused(done, pcb, before, tmp_path / "out", reason=f"failed to re-read: {UNREADABLE}")


@pytest.fixture
def stitching(tmp_path: Path) -> tuple[Path, str, bytes]:
    pcb = island_board(tmp_path)
    found = stitching_vias.propose_stitching_vias(pcb, ["GND"], output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    return pcb, found["revision_token"], pcb.read_bytes()


def test_stitching_vias_on_a_board_that_cannot_be_read_back_are_refused(stitching, tmp_path, monkeypatch):
    pcb, token, before = stitching
    unreadable_after(monkeypatch, stitching_vias)
    done = stitching_vias.confirm_stitching_vias(pcb, token, fill=lambda _pcb: None, drc=_stub)
    assert_refused(done, pcb, before, tmp_path / "out", reason=f"failed to re-read: {UNREADABLE}")


def test_stitching_vias_that_no_drc_could_judge_are_refused(stitching, tmp_path, monkeypatch):
    pcb, token, before = stitching
    armed = _armed_by(monkeypatch, stitching_vias)
    done = stitching_vias.confirm_stitching_vias(pcb, token, fill=lambda _pcb: None, drc=_cut_after_the_write(armed))
    assert_refused(done, pcb, before, tmp_path / "out", reason=f"could not run on the written copy: {CUT}")


@pytest.fixture
def via_move(tmp_path: Path) -> tuple[Path, str, bytes]:
    pcb = moved._outside(tmp_path, locked=False)
    found = via_fill_move.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    return pcb, found["revision_token"], pcb.read_bytes()


def test_a_moved_via_on_a_board_that_cannot_be_read_back_is_refused(via_move, tmp_path, monkeypatch):
    pcb, token, before = via_move
    unreadable_after(monkeypatch, via_fill_move)
    done = via_fill_move.confirm_via_fill_moves(pcb, token, fill=lambda _pcb: None, drc=_stub)
    assert_refused(done, pcb, before, tmp_path / "out", reason=f"failed to re-read: {UNREADABLE}")


def test_a_moved_via_that_no_drc_could_judge_is_refused(via_move, tmp_path, monkeypatch):
    pcb, token, before = via_move
    armed = _armed_by(monkeypatch, via_fill_move)
    done = via_fill_move.confirm_via_fill_moves(pcb, token, fill=lambda _pcb: None, drc=_cut_after_the_write(armed))
    assert_refused(done, pcb, before, tmp_path / "out", reason=f"could not run on the written copy: {CUT}")


# --- the DRC of the self-check does not run ---------------------------------------------------------------------


def test_a_dangling_removal_that_no_drc_could_judge_is_refused(stubs, tmp_path, monkeypatch):
    before = stubs.read_bytes()
    found, _ = _dangling(stubs, tmp_path / "out")
    armed = _armed_by(monkeypatch, dangling_copper)
    done = dangling_copper.confirm_dangling_copper_removal(stubs, found["revision_token"], drc=_cut_after_the_write(armed, kicad_cli.run_drc))
    assert_refused(done, stubs, before, tmp_path / "out", reason=f"connectivity check could not run on the written copy: {CUT}")


def test_a_track_cleanup_that_no_drc_could_judge_is_refused(demo, tmp_path, monkeypatch):
    pcb = _board(demo, _seg(1, (1, 1), (3, 1)), _seg(2, (3, 1), (5, 1)))
    before = pcb.read_bytes()
    found = track_merge.propose_track_cleanup(pcb, output_dir=tmp_path / "out")
    armed = _armed_by(monkeypatch, track_merge)
    done = track_merge.confirm_track_cleanup(pcb, found["revision_token"], drc=_cut_after_the_write(armed))
    assert_refused(done, pcb, before, tmp_path / "out", reason=f"connectivity check could not run on the written copy: {CUT}")


def test_a_widening_that_no_drc_could_judge_is_refused(demo, tmp_path, monkeypatch):
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)))
    before = pcb.read_bytes()
    found = test_track_widening._propose(pcb, tmp_path)
    assert found["status"] == "proposed", found
    monkeypatch.setattr(changed_copper, "check_changed_copper", lambda *_a, **_k: {"status": "complete"})
    armed = _armed_by(monkeypatch, track_widening)
    done = track_widening.confirm_track_widening(pcb, found["revision_token"], drc=_cut_after_the_write(armed))
    assert_refused(done, pcb, before, tmp_path / "out", reason=f"DRC could not run: {CUT}")


# --- confirm_route's apply step: what was written is not what was asked ----------------------------------------

VIA = {"x": 5.0, "y": 10.0, "net": "VCC", "size_mm": 0.8, "drill_mm": 0.4}


def _apply_refused(pcb: Path, traces: list, vias: list, words: str) -> None:
    before = pcb.read_bytes()
    with pytest.raises(write_layer.WriteLayerError) as refused:
        routing._apply_specs(pcb, traces, vias)
    assert refused.value.code == "write_not_verified" and words in str(refused.value), str(refused.value)
    assert pcb.read_bytes() == before


def test_one_segment_more_than_asked_is_refused(led, monkeypatch):
    real = routing._apply_specs_to_board

    def twice(board, traces, vias, **kw):
        applied = real(board, traces, vias, **kw)
        real(board, [{**traces[0], "start": [5.0, 10.0], "end": [10.0, 10.0]}], [])
        return applied

    monkeypatch.setattr(routing, "_apply_specs_to_board", twice)
    _apply_refused(led, [GOOD], [], "2 segments and 0 vias written, 1 and 0 intended")


@pytest.mark.parametrize("key, tag", [("size_mm", "size"), ("drill_mm", "drill")])
def test_a_via_written_with_another_size_or_drill_is_refused(led, monkeypatch, key, tag):
    real = routing._apply_specs_to_board

    def other(board, traces, vias, **kw):
        applied = real(board, traces, [{**v, key: v[key] + 0.1} for v in vias], **kw)
        return {**applied, "written_via_specs": vias}

    monkeypatch.setattr(routing, "_apply_specs_to_board", other)
    _apply_refused(led, [], [VIA], f"via at (5.0, 10.0): {tag} ")
