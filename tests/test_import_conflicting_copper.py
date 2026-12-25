"""GitHub issue 431: ``remove_conflicting_copper`` of the schematic import's footprint swap.

A swap to another pad pattern leaves old tracks and vias across the new pads. With the opt-in the
proposal lists every track, arc and via that touches an old or a new pad of a swapped footprint (raw
geometry) and the confirm removes them; locked or grouped copper refuses the proposal. Built on the
rung-1 project: R1 (an R_0603) becomes an R_1206, whose pads lie further out."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from boardproof import raw_geometry, write_layer
from boardproof import schematic_import as si
from tests._fixture_copy import copy_fixture
from tests.test_import_footprint_swap import _set_footprint, _swap
from tests.test_schematic_import import NAME, RUNG1, _edit_sch, _first_revision, _kicad_cli_available

pytestmark = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")

R1206 = "Resistor_SMD:R_1206_3216Metric"
CROSS, STUB, VIA = (f"aaaaaaaa-0431-4000-8000-00000000000{i}" for i in (1, 2, 3))


@pytest.fixture()
def rev(tmp_path: Path) -> Path:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = tmp_path / "proj" / f"{NAME}.kicad_pcb"
    return _first_revision(pcb, tmp_path) / pcb.name


def _node(name: str, *values):
    def atom(v):
        if isinstance(v, write_layer.SExp):
            return v
        return write_layer.number(v) if isinstance(v, (int, float)) else write_layer.symbol(v)

    return write_layer.SExp.list(name, *[atom(v) for v in values])


def _add_copper(pcb: Path, *, lock_cross: bool = False) -> None:
    """Three items near R1, in its own frame (raw (at)): a track on pad 2's net that the 0603 pad 1 clears
    but the 1206 pad 1 covers, a track from the old pad 1 centre on its net, and a via there."""
    root = write_layer.load(pcb)
    fp = next(n for n in root.children if n.name == "footprint" and si._reference_of(n) == "R1")
    x, y, angle = raw_geometry.at_of(fp, "R1")
    pads = {str(p.values[0]): p for p in fp.children if not p.is_atom and p.name == "pad"}
    old1 = raw_geometry.at_of(pads["1"], "pad 1")
    w1 = float(pads["1"].find("size").values[0])
    cross_x = old1[0] - w1 / 2 - 0.45  # 0.35 mm from the 0603 pad: inside the 1206 pad 1

    def pt(lx: float, ly: float) -> tuple[str, str]:
        px, py = raw_geometry.place((x, y), angle, (lx, ly))
        return round(px, 4), round(py, 4)

    def seg(a, b, net, uid, locked=False):
        kids = [_node("start", *pt(*a)), _node("end", *pt(*b)), _node("width", 0.2), _node("layer", write_layer.string("F.Cu"))]
        if locked:
            kids.append(_node("locked", "yes"))
        return _node("segment", *kids, copy.deepcopy(net), _node("uuid", write_layer.string(uid)))

    # a track or via names its net by number only: (net N); the pad form (net N "name") makes KiCad crash
    net1, net2 = (_node("net", copy.deepcopy(pads[n].find("net").children[1])) for n in ("1", "2"))
    root.children.append(seg((cross_x, -2.0), (cross_x, 2.0), net2, CROSS, lock_cross))
    root.children.append(seg((old1[0], old1[1]), (old1[0], old1[1] - 2.0), net1, STUB))
    root.children.append(_node("via", _node("at", *pt(old1[0], old1[1])), _node("size", 0.6), _node("drill", 0.3),
                               _node("layers", write_layer.string("F.Cu"), write_layer.string("B.Cu")), copy.deepcopy(net1), _node("uuid", write_layer.string(VIA))))
    write_layer.save(root, pcb)


def _uuids(pcb: Path) -> set[str]:
    return {str(n.find("uuid").values[0]) for n in write_layer.load(pcb).children
            if not n.is_atom and n.name in ("segment", "arc", "via") and n.find("uuid") is not None}


def test_without_the_opt_in_the_crossing_track_refuses_the_swap(rev: Path, tmp_path: Path) -> None:
    _add_copper(rev)
    _edit_sch(rev.parent, _set_footprint("R1", R1206))
    proposal, result = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "proposed" and "conflicting_copper" not in proposal, proposal
    # Issue 432: KiCad loads the GND track under the new /CC1 pad as /CC1; the net check names it before the DRC compare.
    assert result["status"] != "imported" and "takes another net in KiCad" in result["reason"], result
    assert "aaaaaaaa-0431-4000-8000-000000000001" in result["reason"], result
    assert not (tmp_path / "out2" / rev.name).exists()


def test_the_opt_in_lists_and_removes_the_copper_on_old_and_new_pads(rev: Path, tmp_path: Path) -> None:
    _add_copper(rev)
    _edit_sch(rev.parent, _set_footprint("R1", R1206))
    proposal, result = _swap(rev, tmp_path, replace_footprints=True, remove_conflicting_copper=True)
    assert proposal["status"] == "proposed", proposal
    listed = {c["uuid"]: c for c in proposal["conflicting_copper"]}
    assert set(listed) == {CROSS, STUB, VIA}, proposal["conflicting_copper"]
    assert listed[VIA]["kind"] == "via" and listed[CROSS]["kind"] == "track"
    assert all(c["reference"] == "R1" for c in listed.values())
    assert result["status"] == "imported", result
    out = tmp_path / "out2" / rev.name
    assert not _uuids(out) & {CROSS, STUB, VIA}
    assert _uuids(out) == _uuids(rev) - {CROSS, STUB, VIA}
    assert {c["uuid"] for c in result["conflicting_copper"]} == {CROSS, STUB, VIA}
    assert isinstance(result["unconnected_after_removal"]["items"], list)
    assert result["unconnected_after_removal"]["count"] == len(result["unconnected_after_removal"]["items"])
    assert "net_differences" not in result  # the issue 429 check ran and found none


def test_locked_copper_refuses_the_proposal_and_is_named(rev: Path, tmp_path: Path) -> None:
    _add_copper(rev, lock_cross=True)
    _edit_sch(rev.parent, _set_footprint("R1", R1206))
    proposal, _ = _swap(rev, tmp_path, replace_footprints=True, remove_conflicting_copper=True)
    assert proposal["status"] == "blocked" and CROSS in proposal["reason"] and "locked" in proposal["reason"], proposal


def test_group_member_copper_refuses_the_proposal(rev: Path, tmp_path: Path) -> None:
    _add_copper(rev)
    root = write_layer.load(rev)
    root.children.append(_node("group", write_layer.SExp.quoted_atom("g"), _node("uuid", write_layer.string("aaaaaaaa-0431-4000-8000-0000000000ff")),
                               _node("members", write_layer.string(STUB))))
    write_layer.save(root, rev)
    _edit_sch(rev.parent, _set_footprint("R1", R1206))
    proposal, _ = _swap(rev, tmp_path, replace_footprints=True, remove_conflicting_copper=True)
    assert proposal["status"] == "blocked" and STUB in proposal["reason"] and "group" in proposal["reason"], proposal


def test_the_opt_in_needs_replace_footprints(rev: Path, tmp_path: Path) -> None:
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "o", remove_conflicting_copper=True)
    assert proposal["status"] == "error" and "replace_footprints" in proposal["reason"]


def test_a_removal_that_is_not_written_is_refused(rev: Path, tmp_path: Path, monkeypatch) -> None:
    _add_copper(rev)
    _edit_sch(rev.parent, _set_footprint("R1", R1206))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", replace_footprints=True,
                                           remove_conflicting_copper=True)
    monkeypatch.setattr(si, "_drop_copper", lambda root, gone: None)
    monkeypatch.setattr(si, "_drc_problem", lambda *a, **k: (None, []))  # only the removal self-check may refuse
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] != "imported" and not (tmp_path / "out2" / rev.name).exists(), result
    assert "conflicting copper planned for removal is still on the board" in result["reason"], result


# --- review of 431 at 3571e90: geometry, unit level ------------------------------------------------

FOUR = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]


def _pad(layer: str, shape: str = "rect", size=(1.0, 1.0), at=(0.0, 0.0), **kw) -> raw_geometry.PadGeometry:
    return raw_geometry.PadGeometry(
        number="1", uuid="p", kind="smd", shape=shape, at_mm=at, local_mm=(0.0, 0.0), angle_deg=0.0,
        local_angle_deg=0.0, size_mm=size, copper=(raw_geometry.PadCopper(layer, shape, size, size),), layers=(layer,),
        board_copper=tuple((n, "") for n in FOUR), **kw,
    )


def _via_node(at, layers):
    return _node("via", _node("at", *at), _node("size", 0.6), _node("drill", 0.3),
                 _node("layers", *[write_layer.string(n) for n in layers]), _node("uuid", write_layer.string("v")))


def test_a_blind_via_counts_only_on_the_layers_it_spans() -> None:
    pad = _pad("B.Cu")
    assert si._touches(_via_node((0.0, 0.0), ["F.Cu", "In1.Cu"]), pad, FOUR) is False
    assert si._touches(_via_node((0.0, 0.0), ["F.Cu", "B.Cu"]), pad, FOUR) is True


def test_a_pad_whose_shape_is_not_measured_blocks_only_copper_near_it() -> None:
    pad = _pad("F.Cu", shape="roundrect", chamfered=True)
    assert si._touches(_via_node((10.0, 0.0), ["F.Cu", "B.Cu"]), pad, FOUR) is False
    assert si._touches(_via_node((0.0, 0.0), ["F.Cu", "B.Cu"]), pad, FOUR) is None


def test_a_custom_pad_reaches_as_far_as_its_primitives() -> None:
    pad = _pad("F.Cu", shape="custom", size=(0.5, 0.5), custom_box=(-0.25, -0.25, 3.0, 0.25))
    assert si._touches(_via_node((2.8, 0.0), ["F.Cu", "B.Cu"]), pad, FOUR) is None  # near: not measured, never False


def test_an_arc_that_bulges_over_a_pad_is_listed_and_its_chord_alone_would_miss() -> None:
    pad = _pad("F.Cu", size=(0.4, 0.4), at=(0.0, -1.5))
    arc = _node("arc", _node("start", -2.0, 0.0), _node("mid", 0.0, -1.5), _node("end", 2.0, 0.0), _node("width", 0.2),
                _node("layer", write_layer.string("F.Cu")), _node("uuid", write_layer.string("a")))
    seg = _node("segment", _node("start", -2.0, 0.0), _node("end", 2.0, 0.0), _node("width", 0.2),
                _node("layer", write_layer.string("F.Cu")), _node("uuid", write_layer.string("s")))
    assert si._touches(arc, pad, FOUR) is True
    assert si._touches(seg, pad, FOUR) is False
