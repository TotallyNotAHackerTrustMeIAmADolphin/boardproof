"""Proposals whose own confirm refuses, and a drift reason that names the wrong file (issue 901; real kicad-cli).

1. Via moves keep their distance to every hole and between each other, or the via is listed with why.
2. On a board where two items share a uuid, a via proposal says when that alone makes its confirm refuse.
3. A refused confirm names the file that changed."""

from __future__ import annotations

import math
import tempfile
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import checkpoint, kicad_cli, pad_stitching_vias as psv, stitching_vias as sv, via_fill_move as vm, via_grid, write_layer
from tests._kicad_faults import drift
from tests.test_dangling_via_move import _outside, _zone
from tests.test_pad_stitching_vias import BOTH, board, smd
from tests.test_zone_islands import island_board

SHARED = "00000000-0000-4000-8000-000000005a5a"
APART = 0.3 + 0.25  # the drill of each via plus KiCad's hole to hole distance, centre to centre


def _via(n: int, x: float, y: float) -> str:
    return f'(via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 3) (uuid "00000000-0000-4000-8000-0000000007a{n}"))'


def _track(net: int, x1: float, y1: float, x2: float, y2: float) -> str:
    return f'(segment (start {x1} {y1}) (end {x2} {y2}) (width 0.25) (layer "F.Cu") (net {net}) (uuid "{SHARED}"))'


CLOSE = (_track(1, 138, 94, 141, 94), _track(3, 138, 94.35, 141, 94.35))  # two nets 0.1 mm apart: an error on a shared uuid
DANGLING = (_track(3, 138, 94, 141, 94), _track(3, 138, 95, 141, 95))  # the same uuid, warnings only


def test_two_moved_vias_do_not_get_one_point(tmp_path: Path) -> None:
    pcb = island_board(tmp_path, ring=None, extra=(_via(1, 148, 78.3), _via(2, 148, 78.0)))
    found = vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")
    assert found["status"] == "proposed" and len(found["moves"]) == 2, found
    assert math.dist(found["moves"][0]["to"], found["moves"][1]["to"]) >= APART - 1e-9, found["moves"]
    done = vm.confirm_via_fill_moves(pcb, found["revision_token"])
    assert done["status"] == "moved", done


def test_a_moved_via_keeps_its_distance_to_a_hole_of_its_own_net(tmp_path: Path) -> None:
    pcb = island_board(tmp_path, ring=None, extra=(_via(1, 148, 78.3), _via(2, 148, 79.3)))
    found = vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    [move] = found["moves"]
    assert math.dist(move["to"], (148, 79.3)) >= APART - 1e-9, move
    done = vm.confirm_via_fill_moves(pcb, found["revision_token"])
    assert done["status"] == "moved", done


def test_a_via_that_no_hole_leaves_room_for_is_listed(tmp_path: Path) -> None:
    pcb = island_board(tmp_path, ring=None, front=False, extra=(_zone("F.Cu", 1, 147.6, 148.4), _via(1, 148, 78.3), _via(2, 148, 79.4)))
    root = write_layer.load(pcb)
    for zone in [c for c in root.children if not c.is_atom and c.name == "zone"]:
        for xy in zone.find("polygon").find("pts").find_all("xy"):  # both pours are 0.8 x 0.8 mm around the fixed via
            write_layer.set_number(xy, 0, 147.6 if float(xy.values[0]) < 148 else 148.4)
            write_layer.set_number(xy, 1, 79.0 if float(xy.values[1]) < 87 else 79.8)
    write_layer.save(root, pcb)
    kicad_cli.refill_and_save(pcb)
    found = vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")
    assert found["revision_token"] is None and found["moves"] == [], found
    [row] = found["no_point"]
    assert "hole" in row["reason"], row


def _stitching(tmp_path: Path, tracks: tuple) -> tuple[Path, dict]:
    pcb = island_board(tmp_path, extra=tracks)
    return pcb, sv.propose_stitching_vias(pcb, ["GND"], output_dir=tmp_path / "out")


def _fill_moves(tmp_path: Path, tracks: tuple) -> tuple[Path, dict]:
    pcb = island_board(tmp_path, ring=None, extra=(_via(1, 148, 78.3), *tracks))
    return pcb, vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")


def _pads(tmp_path: Path, tracks: tuple) -> tuple[Path, dict]:
    pcb = board(tmp_path, *BOTH, smd("U1"), *tracks)
    return pcb, psv.propose_pad_stitching_vias(pcb, output_dir=tmp_path / "out")


def _grid(tmp_path: Path, tracks: tuple) -> tuple[Path, dict]:
    pcb = board(tmp_path, *BOTH, *tracks)
    zone = next(str(c.find("uuid").values[0]) for c in write_layer.load(pcb).children if not c.is_atom and c.name == "zone")
    return pcb, via_grid.propose_via_grid(pcb, [{"zone": zone, "pitch": 5, "size": 0.6, "drill": 0.3, "pad_distance": 0.3}], output_dir=tmp_path / "out")


@pytest.mark.parametrize("propose", [_stitching, _fill_moves, _pads, _grid])
def test_a_proposal_says_that_a_shared_uuid_would_refuse_its_confirm(tmp_path: Path, propose) -> None:
    pcb, found = propose(tmp_path, CLOSE)
    before = pcb.read_bytes()
    assert found["status"] == "incomplete" and found["revision_token"] is None, found
    assert SHARED in found["reason"] and "uuid of its own" in found["reason"], found
    assert found["shared_uuids"] == [SHARED] and "DRC finding(s) on a uuid" in found["reason"], found
    assert "could not be worked out" in found["reason"], found
    assert pcb.read_bytes() == before and not (tmp_path / "out").exists()


def test_a_shared_uuid_that_no_error_names_is_no_reason_to_refuse(tmp_path: Path) -> None:
    pcb, found = _stitching(tmp_path, DANGLING)
    assert found["status"] == "proposed", found
    done = sv.confirm_stitching_vias(pcb, found["revision_token"])
    assert done["status"] == "stitched", done


def test_a_refused_confirm_names_the_project_file_that_changed(tmp_path: Path) -> None:
    pcb = _outside(tmp_path, locked=False)
    found = vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")
    pro = pcb.with_suffix(".kicad_pro")
    drift(pro)
    reason = vm.confirm_via_fill_moves(pcb, found["revision_token"])["reason"]
    assert reason == f"{pro.name} changed since the proposal was made: re-run propose_via_fill_moves", reason


@pytest.mark.parametrize(("stated", "changed", "said"), [
    ("the board changed since X", ("b.kicad_pcb",), "the board changed since X"),
    ("the board changed since X", ("b.kicad_pcb", "b.kicad_pro"), "the board changed since X"),
    ("the board or schematic changed since X", ("b.kicad_pro", "s.kicad_sch"),
     "the board or schematic changed since X (changed: b.kicad_pro, s.kicad_sch; the board itself is unchanged)"),
    ("the board changed since X", ("new.kicad_dru",), "new.kicad_dru changed since X"),
    ("drift_detected: a file of the project changed", ("b.kicad_pro",), "drift_detected: a file of the project changed"),
])
def test_a_drift_reason_is_never_false_about_the_board(tmp_path: Path, stated: str, changed: tuple, said: str) -> None:
    for name in ("b.kicad_pcb", "b.kicad_pro", "s.kicad_sch"):
        (tmp_path / name).touch()
    pending = checkpoint.Pending(clock=lambda: 0)
    with checkpoint.reading():
        checkpoint.mark_read(tmp_path / "b.kicad_pcb")
        token = pending.issue(tmp_path / "b.kicad_pcb", {})
    for name in changed:
        if (tmp_path / name).exists():
            drift(tmp_path / name)
        else:
            (tmp_path / name).touch()
    assert pending.claim(token, tmp_path / "b.kicad_pcb", drift_reason=stated)[1]["reason"] == said


def test_an_outline_with_a_gap_kicad_accepts_still_moves_vias(tmp_path: Path) -> None:
    pcb = _outside(tmp_path, locked=False)
    root = write_layer.load(pcb)
    edge = next(c for c in root.children if not c.is_atom and c.name in ("gr_line", "gr_rect") and str(c.find("layer").values[0]) == "Edge.Cuts")
    _open_the_outline(root, edge)
    write_layer.save(root, pcb)
    kicad_cli.refill_and_save(pcb)
    found = vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")
    assert found["status"] == "proposed" and "board edge was not judged" in found["edge_not_judged"], found
    done = vm.confirm_via_fill_moves(pcb, found["revision_token"])
    assert done["status"] == "moved", done


def _open_the_outline(root, edge) -> None:
    """The rectangle outline 136..161 x 77.5..97.5 as four lines, one corner 0.001 mm open."""
    root.children.remove(edge)
    corners = [(136, 77.5), (161, 77.5), (161, 97.5), (136, 97.5), (136, 77.501)]
    for n, (a, b) in enumerate(zip(corners, corners[1:], strict=False)):
        root.append(parse_string(f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.05) (type default)) '
                                 f'(layer "Edge.Cuts") (uuid "00000000-0000-4000-8000-00000000ed0{n}"))'))


@pytest.mark.parametrize("propose", [_stitching, _fill_moves])
def test_a_shared_uuid_check_that_cannot_run_gives_no_proposal(tmp_path: Path, propose, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_pcb, *_a, **_k):
        raise kicad_cli.KicadCliError("no DRC today")

    monkeypatch.setattr(kicad_cli, "run_drc", broken)
    _pcb, found = propose(tmp_path, CLOSE)
    assert found["status"] == "incomplete" and found["revision_token"] is None, found
    assert "could not be worked out" in found["reason"] and "no DRC today" in found["reason"], found


def test_a_changed_file_outside_the_project_is_named(tmp_path: Path) -> None:
    project, outside = tmp_path / "project", tmp_path / "outside.lib"
    project.mkdir()
    (project / "b.kicad_pcb").touch()
    outside.touch()
    pending = checkpoint.Pending(clock=lambda: 0)
    with checkpoint.reading():
        checkpoint.mark_read(project / "b.kicad_pcb")
        checkpoint.mark_file(outside)
        token = pending.issue(project / "b.kicad_pcb", {}, extra_files=[outside])
    drift(outside)
    reason = pending.claim(token, project / "b.kicad_pcb", drift_reason="the board changed since X")[1]["reason"]
    assert reason == f"{outside.resolve()} changed since X", reason


def test_a_shared_uuid_finding_that_the_move_itself_removes_is_no_refusal(tmp_path: Path) -> None:
    close = (_track(1, 147, 77.8, 149, 77.8), _track(1, 138, 96, 141, 96))  # one uuid; the first is too close to the via
    pcb = island_board(tmp_path, ring=None, extra=(_via(1, 148, 78.3), *close))
    before = {f: f.read_bytes() for f in pcb.parent.rglob("*") if f.is_file()}
    found = vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    assert {f: f.read_bytes() for f in pcb.parent.rglob("*") if f.is_file()} == before and not (tmp_path / "out").exists()
    done = vm.confirm_via_fill_moves(pcb, found["revision_token"])
    assert done["status"] == "moved", done


def test_two_vias_with_one_uuid_are_not_proposed_and_the_trial_leaves_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = island_board(tmp_path, ring=None, extra=(_via(1, 148, 78.3), _via(1, 152, 78.3)))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    before = {f: f.read_bytes() for f in pcb.parent.rglob("*") if f.is_file()}
    found = vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")
    assert found["status"] == "incomplete" and found["revision_token"] is None, found
    assert "has its uuid" in found["reason"] and found["shared_uuids"], found
    assert not list(scratch.glob("shared_uuid_*")) and not (tmp_path / "out").exists()
    assert {f: f.read_bytes() for f in pcb.parent.rglob("*") if f.is_file()} == before


@pytest.mark.parametrize("propose", [_stitching, _fill_moves])
def test_a_board_open_in_kicad_is_not_blamed_on_the_shared_uuid(tmp_path: Path, propose, monkeypatch: pytest.MonkeyPatch) -> None:
    real = checkpoint.build_revision

    def locked(out_dir, *, source_pcb, **kwargs):
        (source_pcb.parent / f"~{source_pcb.name}.lck").touch()
        return real(out_dir, source_pcb=source_pcb, **kwargs)

    monkeypatch.setattr(checkpoint, "build_revision", locked)
    _pcb, found = propose(tmp_path, DANGLING)
    assert found["status"] == "incomplete" and found["revision_token"] is None, found
    assert "could not be worked out" in found["reason"] and ".lck" in found["reason"], found


def test_a_trial_that_cannot_be_made_gives_no_proposal_and_one_that_passes_leaves_no_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    records = dict(checkpoint._RECORDS)
    _pcb, found = _stitching(tmp_path / "a", DANGLING)
    assert found["status"] == "proposed" and checkpoint._RECORDS == records, found

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(checkpoint, "build_revision", broken)
    _pcb, found = _stitching(tmp_path / "b", DANGLING)
    assert found["status"] == "incomplete" and found["revision_token"] is None, found
    assert "could not be worked out" in found["reason"] and "disk full" in found["reason"], found


@pytest.mark.parametrize("propose", [_stitching, _fill_moves, _pads, _grid])
def test_a_check_of_the_written_copy_that_cannot_run_is_not_told_as_the_confirms_verdict(tmp_path: Path, propose, monkeypatch: pytest.MonkeyPatch) -> None:
    real, calls = kicad_cli.run_drc, []

    def second_fails(pcb, *a, **k):
        calls.append(pcb)
        if len(calls) == 2:
            raise kicad_cli.KicadCliError("timed out")
        return real(pcb, *a, **k)

    monkeypatch.setattr(kicad_cli, "run_drc", second_fails)
    _pcb, found = propose(tmp_path, DANGLING)
    assert len(calls) == 2 and found["status"] == "incomplete" and found["revision_token"] is None, found
    assert "could not be worked out" in found["reason"] and "timed out" in found["reason"], found


def test_a_board_that_cannot_be_read_for_the_trial_claims_no_shared_uuid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a, **_k):
        raise OSError("cannot read")

    monkeypatch.setattr(write_layer, "load", broken)
    found = sv.shared_uuid_trial(tmp_path / "b.kicad_pcb", None, None)
    assert found["status"] == "incomplete" and found["revision_token"] is None, found
    assert found["reason"] == "no proposal: it could not be worked out on this board whether the confirm succeeds: cannot read", found
