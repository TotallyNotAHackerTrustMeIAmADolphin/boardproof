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

from boardproof import bundle_pitch as bp, kicad_cli, track_edit as te, write_layer
from boardproof.raw_geometry import net_table

from tests.test_dangling_copper import U, _add, _seg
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
