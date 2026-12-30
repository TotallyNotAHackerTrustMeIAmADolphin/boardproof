"""GitHub issue 822: the schematic import stages new parts clear of each other by their courtyards, takes the open items
the change itself makes (listed in needs_routing) and still refuses a connection that is lost between untouched pads.

The routed case is built on the rung-1 project: R1 is made a through-hole resistor, whose second pad (GND) joins a front
track from C1 with a back track that goes to C2. Swapping R1 back to 0603 takes that joint away."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import net_groups, write_layer
from boardproof import schematic_import as si
from tests import _kept_import
from tests._fixture_copy import copy_fixture
from tests.test_import_footprint_swap import _set_footprint
from tests.test_schematic_import import NAME, RUNG1, _edit_sch, _first_revision, _kicad_cli_available

pytestmark = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")

THT = "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal"
SMD = "Resistor_SMD:R_0603_1608Metric"


def _fp(root, ref: str):
    return next(n for n in root.children if n.name == "footprint" and si._reference_of(n) == ref)


def _move(root, ref: str, x: float, y: float) -> None:
    at = _fp(root, ref).find("at")
    write_layer.set_number(at, 0, x)
    write_layer.set_number(at, 1, y)


def _copper(root, points: list, layer: str, ids: list[int]) -> None:
    sexp = write_layer.SExp
    for a, b in zip(points, points[1:], strict=False):
        ids[0] += 1
        root.append(sexp.list("segment", sexp.list("start", *a), sexp.list("end", *b), sexp.list("width", 0.25),
                              sexp.list("layer", write_layer.string(layer)), sexp.list("net", write_layer.string("GND")),
                              sexp.list("uuid", write_layer.string(f"00000000-0000-0000-0000-{ids[0]:012d}"))))


def _routed(tmp_path: Path, *, bridge: bool) -> Path:
    """The imported rung-1 board with a through-hole R1 and, on GND, C1 - R1 (front) and with ``bridge`` R1 - C2 (back,
    then a via and a front track)."""
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    first = _first_revision(tmp_path / "proj" / f"{NAME}.kicad_pcb", tmp_path)

    def build(folder: Path) -> None:
        _edit_sch(first, _set_footprint("R1", THT))
        proposal = si.propose_schematic_import(first / f"{NAME}.kicad_pcb", output_dir=folder, replace_footprints=True)
        assert si.confirm_schematic_import(first / f"{NAME}.kicad_pcb", proposal["revision_token"])["status"] == "imported"

    _kept_import.copy_of(f"822 tht {_kept_import.digest(first)}", tmp_path / "tht", build)
    pcb = tmp_path / "tht" / f"{NAME}.kicad_pcb"
    root = write_layer.load(pcb)
    for ref, x in (("C1", 300.0), ("R1", 320.0), ("C2", 350.0)):
        _move(root, ref, x, 200.0)
    ids = [0]
    _copper(root, [(300.775, 200.0), (300.775, 205.0), (330.16, 205.0), (330.16, 200.0)], "F.Cu", ids)
    if bridge:
        sexp = write_layer.SExp
        _copper(root, [(330.16, 200.0), (340.0, 200.0)], "B.Cu", ids)
        root.append(sexp.list("via", sexp.list("at", 340.0, 200.0), sexp.list("size", 0.6), sexp.list("drill", 0.3),
                              sexp.list("layers", write_layer.string("F.Cu"), write_layer.string("B.Cu")),
                              sexp.list("net", write_layer.string("GND")),
                              sexp.list("uuid", write_layer.string("00000000-0000-0000-0000-000000000099"))))
        _copper(root, [(340.0, 200.0), (340.0, 205.0), (350.775, 205.0), (350.775, 200.0)], "F.Cu", ids)
    write_layer.save(root, pcb)
    _edit_sch(tmp_path / "tht", _set_footprint("R1", SMD))
    return pcb


def _swap(pcb: Path, out: Path, **kw) -> dict:
    proposal = si.propose_schematic_import(pcb, output_dir=out, replace_footprints=True, **kw)
    assert proposal["status"] == "proposed", proposal
    return si.confirm_schematic_import(pcb, proposal["revision_token"])


def test_a_pad_that_waits_for_routing_is_named_and_the_board_is_not_called_finished(tmp_path: Path) -> None:
    result = _swap(_routed(tmp_path, bridge=False), tmp_path / "out2")
    assert result["status"] == "imported", result
    assert any(e["net"] == "GND" and "R1.2" in e["pads"] for e in result["needs_routing"]), result["needs_routing"]
    assert result["needs_routing_count"] == len(result["needs_routing"])
    assert result["note"].startswith("NOT FINISHED"), result["note"]
    assert "no new unconnected item" not in result["verified"]


def test_a_connection_lost_between_untouched_pads_is_refused_unless_the_part_is_named(tmp_path: Path) -> None:
    pcb = _routed(tmp_path, bridge=True)
    refused = _swap(pcb, tmp_path / "out2")
    assert refused["status"] == "error" and refused["code"] == "write_not_verified", refused
    for part in ("C1 pad 2", "C2 pad 2", "held R1 pad 2", "accept_broken_by=['R1']"):
        assert part in refused["reason"], refused["reason"]
    assert not (tmp_path / "out2").exists()

    taken = _swap(pcb, tmp_path / "out2", accept_broken_by=["R1"])
    assert taken["status"] == "imported", taken
    lost = [e for e in taken["needs_routing"] if "no_longer_joined" in e]
    assert [e["was_joined_through"] for e in lost] == [["R1 pad 2"]], taken["needs_routing"]
    joined = lost[0]["no_longer_joined"]
    assert any("C1 pad 2" in part for part in joined) and any("C2 pad 2" in part for part in joined), joined


def test_pads_whose_joined_copper_cannot_be_told_refuse(tmp_path: Path, monkeypatch) -> None:
    pcb = _routed(tmp_path, bridge=False)  # before the patch: building the board imports too
    monkeypatch.setattr(net_groups, "split_pads", lambda old, new, changed: ([], "not measured here"))
    refused = _swap(pcb, tmp_path / "out2", accept_broken_by=["R1"])
    assert refused["status"] == "error", refused
    assert "cannot be told: not measured here" in refused["reason"]


def test_only_a_swapped_part_can_be_named(tmp_path: Path) -> None:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    result = si.propose_schematic_import(tmp_path / "proj" / f"{NAME}.kicad_pcb", output_dir=tmp_path / "o",
                                         accept_broken_by=["R1"])
    assert result["status"] == "error" and "R1" in result["reason"], result


def test_parts_of_very_different_size_are_staged_clear_of_each_other(tmp_path: Path) -> None:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = tmp_path / "proj" / f"{NAME}.kicad_pcb"
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "out", spacing=1.0)
    result = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert result["status"] == "imported", result  # KiCad's DRC found no courtyards_overlap
    assert result["needs_routing"] and result["note"].startswith("NOT FINISHED")


def test_a_new_part_keeps_clear_of_the_courtyard_of_a_part_on_the_board(tmp_path: Path) -> None:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    first = _first_revision(tmp_path / "proj" / f"{NAME}.kicad_pcb", tmp_path)
    pcb = first / f"{NAME}.kicad_pcb"
    root = write_layer.load(pcb)
    root.remove(_fp(root, "C1"))
    ox, oy = si._outline_bbox(root)[2] + 10.0, 300.0
    # C2's courtyard comes within 0.34 mm of C1's at the first cell; its pads stay 0.6 mm away
    _move(root, "C2", ox + 3.3, oy)
    write_layer.save(root, pcb)
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "o", staging_origin=(ox, oy), spacing=2.0)
    assert proposal["footprints"][0]["staging_at"] != [ox, oy], proposal["footprints"]


def test_staging_keeps_boxes_apart_and_off_the_outline() -> None:
    boxes = {"J1": (-30.0, -1.0, 1.0, 50.0), "R1": (-1.0, -0.5, 1.0, 0.5), "R2": (-1.0, -0.5, 1.0, 0.5), "U1": (-8.0, -8.0, 8.0, 8.0)}
    outline = (0.0, 0.0, 100.0, 100.0)
    positions, info = si._stage(list(boxes), outline, None, 3, 2.0, boxes=boxes, obstacles=[(131.0, 0.0, 140.0, 20.0)])
    placed = [(x + boxes[r][0], y + boxes[r][1], x + boxes[r][2], y + boxes[r][3]) for r, (x, y) in positions.items()]
    for i, a in enumerate(placed):
        for b in [*placed[i + 1:], outline, (131.0, 0.0, 140.0, 20.0)]:
            assert not si._meets(a, b), (a, b)
    assert info["origin"][0] >= 130.5  # J1 reaches 30 mm to the left of its own origin
