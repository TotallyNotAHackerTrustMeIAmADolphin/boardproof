"""The via tools on a board whose teardrop zones have no uuid after KiCad's refill (issue 895), on the royalblue54L_feather demo, real kicad-cli.

The demo alone gives a confirm other true reasons to refuse, so the copy is prepared (``_board``): KiCad's own refill (the stored fill is
older than what KiCad fills now), a uuid of its own for every item (16 are shared), and for the fill move only one of the vias
that lie outside the fill, with a 0.2 mm drill (they have 10 nm, and the planner puts them all on one point) and without J1, beside whose hole that point lies."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import checkpoint, kicad_cli, pad_stitching_vias as psv, raw_geometry, stitching_vias as sv, via_fill_move as vfm, via_grid, write_layer

DEMO, BOARD = "royalblue54L_feather", "RoyalBlue54L-Feather.kicad_pcb"


def _board(kicad_demo) -> Path:
    pcb = kicad_demo(DEMO) / BOARD
    kicad_cli.refill_and_save(pcb)
    root, seen = write_layer.load(pcb), set()

    def renumber(node) -> None:
        for child in node.children:
            if child.is_atom:
                continue
            if child.name == "uuid" and child.values:
                if str(child.values[0]) in seen:
                    write_layer.set_string(child, 0, str(uuid.uuid4()))
                seen.add(str(child.values[0]))
            else:
                renumber(child)

    renumber(root)
    write_layer.save(root, pcb)
    return pcb


MOVER = "528aabfa"  # of the vias outside the fill, one whose move opens nothing


def _keep_one_mover(pcb: Path, out: Path) -> None:
    root = write_layer.load(pcb)  # J1: the planner's point is 0.03 mm from the hole of its pad 4
    [j1] = [n for n in root.children if not n.is_atom and n.name == "footprint"
            and any(p.values[:2] == ["Reference", "J1"] for p in n.find_all("property"))]
    root.children.remove(j1)
    write_layer.save(root, pcb)
    found = vfm.propose_via_fill_moves(pcb, output_dir=out)  # every via outside its fill: one spot takes one of them only
    movers = [m["uuid"] for m in found["moves"] + found["no_point"] if not m.get("reason", "").startswith("a track ends")]
    root = write_layer.load(pcb)
    for node in [n for n in root.children if not n.is_atom and n.name == "via" and raw_geometry.direct_uuid(n) in movers]:
        if raw_geometry.direct_uuid(node).startswith(MOVER):
            write_layer.set_number(node.find("drill"), 0, 0.2)
        else:
            root.children.remove(node)
    write_layer.save(root, pcb)


def _copper_zone(pcb: Path) -> str:
    """The uuid of the first zone that has a net and is no teardrop."""
    for node in write_layer.load(pcb).children:
        if not node.is_atom and node.name == "zone" and node.find("attr") is None and node.find("net") is not None:
            return str(node.find("uuid").values[0])
    raise AssertionError("no copper zone")


def _fill_move(pcb: Path, out: Path) -> tuple:
    _keep_one_mover(pcb, out)
    proposal = vfm.propose_via_fill_moves(pcb, output_dir=out)
    return proposal, lambda: vfm.confirm_via_fill_moves(pcb, proposal["revision_token"]), "moved"


def _pad_stitching(pcb: Path, out: Path) -> tuple:
    proposal = psv.propose_pad_stitching_vias(pcb, max_path_mm=1.0, output_dir=out)
    return proposal, lambda: psv.confirm_pad_stitching_vias(pcb, proposal["revision_token"]), "stitched"


def _grid(pcb: Path, out: Path) -> tuple:
    grid = {"zone": _copper_zone(pcb), "pitch": 5, "size": 0.6, "drill": 0.3, "pad_distance": 0.3}
    proposal = via_grid.propose_via_grid(pcb, [grid], output_dir=out)
    return proposal, lambda: psv.confirm_pad_stitching_vias(pcb, proposal["revision_token"]), "stitched"


@pytest.mark.parametrize("tool", [_fill_move, _pad_stitching, _grid], ids=["via-fill-moves", "pad-stitching", "via-grid"])
def test_a_proposal_on_a_board_with_teardrops_can_be_confirmed(kicad_demo, tmp_path: Path, tool) -> None:
    pcb = _board(kicad_demo)
    proposal, confirm, success = tool(pcb, tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    before = pcb.read_bytes()
    done = confirm()
    assert done["status"] == success, done
    assert Path(done["output_pcb"]).is_file() and pcb.read_bytes() == before


def _zones(*zones: str) -> object:
    return parse_string("(kicad_pcb " + "".join(zones) + ")")


def _tear(width: float, *, uid: str = "", kind: str = "padvia") -> str:
    return ('(zone (net "GND") (layer "F.Cu")' + (f' (uuid "{uid}")' if uid else "") + f" (attr (teardrop (type {kind})))"
            f" (polygon (pts (xy 0 0) (xy {width} 0) (xy {width} 1)))"
            f' (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy {width} 0) (xy {width} 1) (xy 0 1))))')


def test_teardrops_without_uuid_are_told_apart_by_their_outline() -> None:
    before = sv._zone_fills(_zones(_tear(2), _tear(3)))
    assert sv._fill_changes(before, sv._zone_fills(_zones(_tear(3), _tear(2)))) == []
    [gone] = sv._fill_changes(before, sv._zone_fills(_zones(_tear(3))))
    assert gone["before"] == 2 and gone["after"] == 0, gone


def test_a_teardrop_that_got_a_uuid_in_the_refill_is_the_same_one() -> None:
    before = sv._zone_fills(_zones(_tear(2, uid="aaaaaaaa-0000-4000-8000-000000000001")))
    assert sv._fill_changes(before, sv._zone_fills(_zones(_tear(2)))) == []


@pytest.mark.parametrize("zone", [
    '(zone (net "GND") (layer "F.Cu") (polygon (pts (xy 0 0) (xy 1 0) (xy 1 1))))',  # no uuid, no teardrop
    '(zone (net "GND") (layer "F.Cu") (attr (teardrop)) (polygon (pts (xy 0 0) (xy 1 0) (xy 1 1))))',  # KiCad: an ordinary zone
    '(zone (net "GND") (layer "F.Cu") (attr (teardrop (type padvia))))',  # no outline to tell it by
], ids=["ordinary", "attr-without-type", "teardrop-without-outline"])
def test_a_zone_that_cannot_be_told_apart_is_refused_by_name(zone: str) -> None:
    with pytest.raises(checkpoint.Failed) as refused:
        sv._zone_fills(_zones(zone))
    assert refused.value.status == "incomplete" and "GND" in refused.value.reason, refused.value.reason
