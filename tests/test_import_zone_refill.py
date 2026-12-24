"""GitHub issue 432: the confirm DRC of the schematic import compares refilled boards.

A footprint swap puts a new pad where a foreign zone's STORED fill still has the outline of the old pads.
kicad-cli DRC of the stored fill reports a clearance violation that a refill removes; the confirm runs both
DRCs with --refill-zones, so only a violation that survives a refill refuses it. Built on the rung-1
project: R1 (an R_0603) becomes an R_1206 inside a filled zone of another net."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import raw_geometry, write_layer
from boardproof import schematic_import as si
from tests._fixture_copy import copy_fixture
from tests.test_import_conflicting_copper import CROSS, R1206, _add_copper, _node
from tests.test_import_footprint_swap import _set_footprint, _swap
from tests.test_schematic_import import NAME, RUNG1, _edit_sch, _first_revision, _kicad_cli_available

pytestmark = [pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed"), pytest.mark.usefixtures("empty_kicad_config")]


@pytest.fixture()
def rev(tmp_path: Path) -> Path:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = tmp_path / "proj" / f"{NAME}.kicad_pcb"
    return _first_revision(pcb, tmp_path) / pcb.name


def _filled_zone_around_r1(pcb: Path, with_neighbour: bool = False, with_track: bool = False, own_net_only: bool = False) -> None:
    """R1 moved into the empty board outline, and a zone of a net R1 does not carry, 8 mm square around R1 on F.Cu, filled by kicad-cli (stored fill)."""
    root = write_layer.load(pcb)
    fp = next(n for n in root.children if n.name == "footprint" and si._reference_of(n) == "R1")
    x, y = 148.5, 105.0  # staged parts lie right of the outline, where no fill reaches: R1 moves to its centre
    at = fp.find("at")
    write_layer.set_number(at, 0, x)
    write_layer.set_number(at, 1, y)
    mine = {str(p.find("net").values[-1]) for p in fp.children if not p.is_atom and p.name == "pad" and p.find("net") is not None}
    number, name = next((n, v) for n, v in raw_geometry.net_table(root).items() if v and v not in mine)
    corners = [(x - 4, y - 4), (x + 4, y - 4), (x + 4, y + 4), (x - 4, y + 4)]
    root.children.append(_node(
        "zone", _node("net", number), _node("net_name", write_layer.string(name)), _node("layer", write_layer.string("F.Cu")),
        _node("uuid", write_layer.string("aaaaaaaa-0432-4000-8000-000000000001")), _node("hatch", "edge", 0.5),
        _node("connect_pads", _node("clearance", 0.2)), _node("min_thickness", 0.2),
        _node("fill", "yes", _node("thermal_gap", 0.5), _node("thermal_bridge_width", 0.5)),
        _node("polygon", _node("pts", *[_node("xy", round(a, 4), round(b, 4)) for a, b in corners])),
    ))
    if with_neighbour:  # C1 moved so its left pad clears the 0603 and sits 0.075 mm from the 1206's right pad
        c1 = next(n for n in root.children if n.name == "footprint" and si._reference_of(n) == "C1")
        pad = min((p for p in c1.children if not p.is_atom and p.name == "pad"), key=lambda p: float(p.find("at").values[0]))
        assert c1.find("at").values[2:] in ([], [0], [0.0]) and pad.find("at").values[1:2] in ([0], [0.0])
        left = float(pad.find("at").values[0]) - float(pad.find("size").values[0]) / 2
        write_layer.set_number(c1.find("at"), 0, round(150.6 - left, 4))
        write_layer.set_number(c1.find("at"), 1, y)
    write_layer.save(root, pcb)
    if with_track or own_net_only:  # before KiCad saves: _add_copper reads the pad net form the write layer leaves
        _add_copper(pcb)
    if own_net_only:  # the stub and via on pad 1's net stay, the foreign crossing track goes
        root = write_layer.load(pcb)
        root.children[:] = [n for n in root.children if n.is_atom or raw_geometry.direct_uuid(n) != CROSS]
        write_layer.save(root, pcb)
    si._refill_board(pcb)


def test_a_violation_that_a_refill_keeps_still_refuses(rev: Path, tmp_path: Path) -> None:
    _filled_zone_around_r1(rev, with_neighbour=True)  # pad-to-pad clearance: no refill clears it
    _edit_sch(rev.parent, _set_footprint("R1", R1206))
    proposal, result = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "proposed", proposal
    assert result["status"] != "imported" and "DRC" in result["reason"], result
    assert not (tmp_path / "out2" / rev.name).exists()
