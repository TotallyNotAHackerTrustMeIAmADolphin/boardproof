"""GitHub issue 432: the confirm DRC of the schematic import compares refilled boards.

A footprint swap puts a new pad where a foreign zone's STORED fill still has the outline of the old pads.
kicad-cli DRC of the stored fill reports a clearance violation that a refill removes; the confirm runs both
DRCs with --refill-zones, so only a violation that survives a refill refuses it. Built on the rung-1
project: R1 (an R_0603) becomes an R_1206 inside a filled zone of another net."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from boardproof import raw_geometry, write_layer
from boardproof import schematic_import as si
from tests._fixture_copy import copy_fixture
from tests.test_import_conflicting_copper import CROSS, R1206, _add_copper, _node
from tests.test_import_footprint_swap import _set_footprint, _swap
from tests.test_schematic_import import NAME, RUNG1, _edit_sch, _first_revision, _kicad_cli_available

pytestmark = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")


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


def _has_fill(pcb: Path) -> bool:
    return any(c.name == "filled_polygon" for n in write_layer.load(pcb).children if not n.is_atom and n.name == "zone"
               for c in n.children if not c.is_atom)


def test_a_new_pad_in_a_stale_foreign_fill_confirms(rev: Path, tmp_path: Path) -> None:
    _filled_zone_around_r1(rev)
    assert _has_fill(rev)  # the stored fill has the 0603 pad outline
    _edit_sch(rev.parent, _set_footprint("R1", R1206))
    proposal, result = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "proposed", proposal
    assert result["status"] == "imported", result


def test_a_violation_that_a_refill_keeps_still_refuses(rev: Path, tmp_path: Path) -> None:
    _filled_zone_around_r1(rev, with_neighbour=True)  # pad-to-pad clearance: no refill clears it
    _edit_sch(rev.parent, _set_footprint("R1", R1206))
    proposal, result = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "proposed", proposal
    assert result["status"] != "imported" and "DRC" in result["reason"], result
    assert not (tmp_path / "out2" / rev.name).exists()


def _stale_split_zone(pcb: Path) -> None:
    """A zone of R1's pad-2 net joins pad 2 to a two-pad part's pad of that net below it, filled by kicad-cli;
    then a foreign track cuts the zone between them, so the stored fill (still one piece) is stale."""
    root = write_layer.load(pcb)
    r1 = next(n for n in root.children if n.name == "footprint" and si._reference_of(n) == "R1")
    x, y = 148.5, 105.0
    write_layer.set_number(r1.find("at"), 0, x)
    write_layer.set_number(r1.find("at"), 1, y)
    pads = {str(p.values[0]): p for p in r1.children if not p.is_atom and p.name == "pad"}
    net = str(pads["2"].find("net").values[-1])
    table = raw_geometry.net_table(root)
    number = next(n for n, v in table.items() if v == net)
    foreign = next(v for v in table.values() if v and v not in {net, str(pads["1"].find("net").values[-1])})

    def pad_on(fp: Any) -> Any:
        ps = [p for p in fp.children if not p.is_atom and p.name == "pad"]
        mine = [p for p in ps if p.find("net") is not None and str(p.find("net").values[-1]) == net]
        return mine[0] if len(ps) == 2 and len(mine) == 1 else None

    other = next(n for n in root.children if n.name == "footprint" and si._reference_of(n) != "R1" and pad_on(n) is not None)
    pad = pad_on(other)
    assert other.find("at").values[2:] in ([], [0], [0.0]) and float(pad.find("size").values[1]) < 2
    write_layer.set_number(other.find("at"), 0, round(146.5 - float(pad.find("at").values[0]), 4))
    write_layer.set_number(other.find("at"), 1, round(108.3 - float(pad.find("at").values[1]), 4))
    corners = [(x - 4, y - 4), (x + 4, y - 4), (x + 4, y + 4.5), (x - 4, y + 4.5)]
    root.children.append(_node(
        "zone", _node("net", number), _node("net_name", write_layer.string(net)), _node("layer", write_layer.string("F.Cu")),
        _node("uuid", write_layer.string("aaaaaaaa-0432-4000-8000-000000000002")), _node("hatch", "edge", 0.5),
        _node("connect_pads", _node("clearance", 0.2)), _node("min_thickness", 0.2),
        _node("fill", "yes", _node("thermal_gap", 0.5), _node("thermal_bridge_width", 0.5)),
        _node("polygon", _node("pts", *[_node("xy", round(a, 4), round(b, 4)) for a, b in corners])),
    ))
    write_layer.save(root, pcb)
    si._refill_board(pcb)
    root = write_layer.load(pcb)
    root.children.append(_node(
        "segment", _node("start", 143.0, 107.0), _node("end", 154.0, 107.0), _node("width", 0.2),
        _node("layer", write_layer.string("F.Cu")), _node("net", write_layer.string(foreign)),
        _node("uuid", write_layer.string("aaaaaaaa-0432-4000-8000-000000000003")),
    ))
    write_layer.save(root, pcb)


def test_a_foreign_track_that_kicad_renets_through_a_new_pad_refuses(rev: Path, tmp_path: Path) -> None:
    """The 1206's pad 1 (/CC1) covers a track written on GND that touches no GND copper. kicad-cli loads that
    track as /CC1 (its track_dangling names "[/CC1]"), so DRC sees no short and no new error after a refill,
    while the file still says GND. The confirm checks KiCad's net of every item touching a swapped footprint's pads."""
    _filled_zone_around_r1(rev, with_track=True)
    _edit_sch(rev.parent, _set_footprint("R1", R1206))
    proposal, result = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "proposed", proposal
    assert result["status"] != "imported" and "net" in result["reason"], result
    assert not (tmp_path / "out2" / rev.name).exists()


def test_own_net_copper_at_a_swapped_pad_still_imports(rev: Path, tmp_path: Path) -> None:
    """The net check runs on the stub and via of pad 1's net (they touch the new pad) and passes: a legitimate swap imports."""
    _filled_zone_around_r1(rev, own_net_only=True)
    _edit_sch(rev.parent, _set_footprint("R1", R1206))
    proposal, result = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "proposed", proposal
    assert result["status"] == "imported", result


def test_a_stale_source_fill_is_refilled_too(rev: Path, tmp_path: Path) -> None:
    """Refilling only the revision would count the cut as a new break against the stored one-piece fill."""
    _stale_split_zone(rev)
    _edit_sch(rev.parent, _set_footprint("R1", R1206))
    proposal, result = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "proposed", proposal
    assert result["status"] == "imported", result

