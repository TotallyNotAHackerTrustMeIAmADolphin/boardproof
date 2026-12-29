"""Issue 379: set a bundle pitch (propose_bundle_pitch, applied by confirm_track_edit).

The KiCad demos were tried first: check_changed_copper refused cm5_minima then (pads share a uuid; read since issue 575) and every
uneven bundle of stickhub ends in an arc (arcs are not moved), so the board is a tmp copy of the imported rung-1
board with a bundle added through the write layer far from every pad, as tests/test_track_edit.py does: three nets
on F.Cu at y 10, 10.4 and 11.2 (pitches 0.4 and 0.8), each member joined at its right end to a bend segment. Every
assertion reads the raw (start)/(end) tokens back.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import bundle_pitch as bp, kicad_cli, track_bundles, track_edit as te, write_layer
from boardproof.raw_geometry import net_table
from kicad_tools.sexp import SExp

from tests.test_dangling_copper import U, _add, _arc, _seg, _via
from tests.test_orphan_footprints import _cli, make_board

pytestmark = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")

NETS = ["+3V3", "/CC1", "VBUS"]
YS = {"+3V3": 10.0, "/CC1": 10.4, "VBUS": 11.2}
BEND_Y = [8.0, 10.9, 13.2]
MEMBER = [[3, 10], [8, 10]]


@pytest.fixture()
def board(tmp_path: Path) -> Path:
    pcb = make_board(tmp_path)
    nodes = []
    for k, (net, y) in enumerate(YS.items()):
        nodes.append(_seg(1 + k, (3, y), (8, y), net=net))  # member
        nodes.append(_seg(11 + k, (8, y), (12, BEND_Y[k]), net=net))  # bend joined at the right end (fanning out, never crossing)
    _add(pcb, *_numbered(pcb, nodes))
    return pcb


def _numbered(pcb: Path, nodes: list) -> list:
    """The helpers write (net "name"); this board declares numbered nets, and KiCad reads such a track on another
    net (its DRC then names a track of one net in an unconnected pair of another), so write (net N) here."""
    number = {name: n for n, name in net_table(write_layer.load(pcb)).items()}
    for node in nodes:
        net = node.find("net")
        write_layer.set_number(net, 0, number[str(net.values[0])])
    return nodes


def _spec(pitch, member=MEMBER) -> list[dict]:
    return [{"layer": "F.Cu", "nets": NETS, "member": member, "pitch_mm": pitch}]


def _ends(pcb: Path) -> dict[str, tuple]:
    return {te.uuid(n): (te.xy(n, "start"), te.xy(n, "end")) for n in write_layer.load(pcb).children if not n.is_atom and n.name == "segment"}


def _unconnected(pcb: Path) -> int:
    root = write_layer.load(pcb)
    return len(kicad_cli.run_drc(pcb, refill_zones=any(n.name == "zone" for n in root.children if not n.is_atom))["unconnected_items"])


def test_uneven_bundle_comes_out_on_the_pitch_and_stays_connected(board: Path, tmp_path: Path) -> None:
    assert any(b["nets"] == NETS and b["uneven_pitch"] for b in track_bundles.report_track_bundles(board)["bundles"])
    proposal = bp.propose_bundle_pitch(board, _spec(0.6), tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    done = te.confirm_track_edit(board, proposal["revision_token"])
    assert done["status"] == "edited", done
    out = Path(done["output_pcb"])
    ends = _ends(out)
    ys = [ends[U.format(1 + k)][0][1] for k in range(3)]
    assert ys == [10.0, 10.6, 11.2] and all(ends[U.format(1 + k)][0][1] == ends[U.format(1 + k)][1][1] for k in range(3))
    for k in range(3):  # each bend still starts at its member's right end; its far end did not move
        assert ends[U.format(11 + k)][0] == ends[U.format(1 + k)][1]
        assert ends[U.format(11 + k)][1] == (12, BEND_Y[k])
    report = track_bundles.report_track_bundles(out)
    assert any(b["nets"] == NETS and not b["uneven_pitch"] and b["pitch_min_mm"] == b["pitch_max_mm"] == 0.6 for b in report["bundles"])
    assert _unconnected(out) == _unconnected(board)


def test_a_pitch_below_clearance_is_refused_and_nothing_is_written(board: Path, tmp_path: Path) -> None:
    digest = board.read_bytes()
    proposal = bp.propose_bundle_pitch(board, _spec(0.25), tmp_path / "out")
    assert proposal["status"] == "refused", proposal
    assert proposal["revision_token"] is None and proposal["clearance"]["summary"]["violations"] > 0
    assert board.read_bytes() == digest and not (tmp_path / "out").exists()


def test_an_unknown_bundle_is_refused(board: Path, tmp_path: Path) -> None:
    proposal = bp.propose_bundle_pitch(board, _spec(0.6, member=[[3, 10], [7, 10]]), tmp_path / "out")
    assert proposal["status"] == "refused" and "need 1" in proposal["reason"]


@pytest.mark.parametrize("pitch", [0, -1, True, "0.5", 100])
def test_a_bad_pitch_is_refused(board: Path, tmp_path: Path, pitch) -> None:
    assert bp.propose_bundle_pitch(board, _spec(pitch), tmp_path / "out")["status"] == "refused"


def test_a_via_at_a_moved_end_refuses(board: Path, tmp_path: Path) -> None:
    _add(board, *_numbered(board, [_via(30, (8, 11.2), net="VBUS")]))
    proposal = bp.propose_bundle_pitch(board, _spec(0.3), tmp_path / "out")
    assert proposal["status"] == "refused" and "via" in proposal["reason"], proposal


def test_the_bundle_already_on_its_pitch_is_nothing_to_do(board: Path, tmp_path: Path) -> None:
    proposal = bp.propose_bundle_pitch(board, _spec(0.6), tmp_path / "out")
    out = Path(te.confirm_track_edit(board, proposal["revision_token"])["output_pcb"])
    again = bp.propose_bundle_pitch(out, _spec(0.6), tmp_path / "out2")
    assert again["status"] == "nothing_to_do", again


def test_a_rise_in_unconnected_pairs_refuses(board: Path, tmp_path: Path) -> None:
    calls = []

    def drc(pcb, refill_zones):
        calls.append(pcb)
        report = kicad_cli.run_drc(pcb, refill_zones=refill_zones)
        if len(calls) == 2:  # the after copy: pretend one more pair of VBUS is open
            report["unconnected_items"] = [*report.get("unconnected_items", []), {"items": [{"uuid": U.format(3)}, {"uuid": U.format(13)}]}]
        return report

    proposal = bp.propose_bundle_pitch(board, _spec(0.6), tmp_path / "out", drc=drc)
    assert len(calls) == 2
    assert proposal["status"] == "refused" and "unconnected" in proposal["reason"], proposal


def test_confirm_self_check_fires_on_a_corrupted_bundle_write(board: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal = bp.propose_bundle_pitch(board, _spec(0.6), tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    real = te._apply

    def corrupt(root, plan):
        real(root, plan)
        uid, tag, _ = plan["moves"][0]
        node = next(n for n in root.children if not n.is_atom and te.uuid(n) == uid)
        write_layer.set_number(node.find(tag), 0, 1.0)

    monkeypatch.setattr(te, "_apply", corrupt)
    done = te.confirm_track_edit(board, proposal["revision_token"])
    assert done.get("ok") is False and "write_not_verified" in str(done), done
    assert not (tmp_path / "out" / board.name).exists()


def test_a_break_on_one_net_hidden_by_a_heal_on_another_refuses(board: Path, tmp_path: Path) -> None:
    """Review B1: moving /CC1 off its T-stub opens a /CC1 pair while VBUS reaches an island and closes one, so the
    whole-board count stays equal; the proof is per net and refuses."""
    _add(board, *_numbered(board, [_seg(40, (5, 10.4), (5, 10.3), net="/CC1"), _seg(41, (5, 11.55), (5, 11.7), net="VBUS")]))
    proposal = bp.propose_bundle_pitch(board, _spec(0.7), tmp_path / "out")
    assert proposal["status"] == "refused" and "/CC1" in proposal["reason"], proposal


def test_a_locked_member_refuses(board: Path, tmp_path: Path) -> None:
    root = write_layer.load(board)
    next(n for n in root.children if not n.is_atom and n.name == "segment" and te.uuid(n) == U.format(2)).append(
        SExp.list("locked", write_layer.symbol("yes")))
    write_layer.save(root, board)
    proposal = bp.propose_bundle_pitch(board, _spec(0.6), tmp_path / "out")
    assert proposal["status"] == "refused" and "locked" in proposal["reason"] and U.format(2) in proposal["reason"], proposal


def test_a_locked_joined_segment_refuses(board: Path, tmp_path: Path) -> None:
    _add(board, *_numbered(board, [_seg(42, (3, 10.4), (1, 10.4), net="/CC1", locked=True)]))
    proposal = bp.propose_bundle_pitch(board, _spec(0.6), tmp_path / "out")
    assert proposal["status"] == "refused" and "locked" in proposal["reason"] and U.format(42) in proposal["reason"], proposal


def test_an_arc_at_a_moved_end_refuses(board: Path, tmp_path: Path) -> None:
    _add(board, *_numbered(board, [_arc(43, (3, 10.4), (2, 9.4), (1, 10.4), net="/CC1")]))
    proposal = bp.propose_bundle_pitch(board, _spec(0.6), tmp_path / "out")
    assert proposal["status"] == "refused" and "arc" in proposal["reason"], proposal


def test_an_end_that_would_move_twice_refuses(board: Path, tmp_path: Path) -> None:
    proposal = bp.propose_bundle_pitch(board, [*_spec(0.6), *_spec(0.7)], tmp_path / "out")
    assert proposal["status"] == "refused" and "moved twice" in proposal["reason"], proposal


def test_a_segment_that_would_get_zero_length_refuses(board: Path, tmp_path: Path) -> None:
    _add(board, *_numbered(board, [_seg(44, (3, 10.4), (3, 10.6), net="/CC1")]))
    proposal = bp.propose_bundle_pitch(board, _spec(0.6), tmp_path / "out")
    assert proposal["status"] == "refused" and "zero length" in proposal["reason"] and U.format(44) in proposal["reason"], proposal


def test_an_unconnected_pair_of_no_known_net_is_incomplete(board: Path, tmp_path: Path) -> None:
    def drc(pcb, refill_zones):
        report = kicad_cli.run_drc(pcb, refill_zones=refill_zones)
        report["unconnected_items"] = [*report.get("unconnected_items", []), {"items": [{"uuid": "no-such-a"}, {"uuid": "no-such-b"}]}]
        return report

    before = board.read_bytes()
    proposal = bp.propose_bundle_pitch(board, _spec(0.6), tmp_path / "out", drc=drc)
    assert proposal["status"] == "incomplete" and proposal["revision_token"] is None, proposal
    assert board.read_bytes() == before


def test_an_open_link_list_that_kicad_cut_is_incomplete(board: Path, tmp_path: Path) -> None:
    def drc(pcb, refill_zones):
        return kicad_cli.run_drc(pcb, refill_zones=refill_zones) | {"unconnected_items": [{"items": [{"uuid": U.format(3)}, {"uuid": U.format(13)}]}] * 499}

    proposal = bp.propose_bundle_pitch(board, _spec(0.6), tmp_path / "out", drc=drc)
    assert proposal["status"] == "incomplete" and "unconnected_items at 499" in proposal["reason"], proposal


def test_the_joints_of_the_edit_are_in_the_proposal_and_the_confirm_answer(board: Path, tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 780: the call is wired with this edit's own plan (what counts as a joint: tests/test_collinear_joints.py)."""
    monkeypatch.setattr(te, "joints_left", lambda src, plan: {"of": [src.name, len(plan["moves"])]})
    proposal = bp.propose_bundle_pitch(board, _spec(0.6), tmp_path / "out")
    assert proposal["collinear_joints"] == {"of": [board.name, len(proposal["moved"])]}, proposal
    assert te.confirm_track_edit(board, proposal["revision_token"])["collinear_joints"] == proposal["collinear_joints"]
