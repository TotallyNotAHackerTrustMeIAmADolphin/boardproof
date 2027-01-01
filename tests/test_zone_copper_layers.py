"""Which copper layers a zone is on: one rule in ``raw_geometry``, and every reader follows it (issue 644).

The oracle is KiCad's own ``pcbnew`` (``_pcbnew_zone_layers.py``): a zone's ``(layers ...)`` is read as an unplated pad's.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from boardproof import (
    changed_copper, checkpoint, copper_path_check, isolation, pour_step, raw_geometry, testpoint_placement, via_fill_move, write_layer, zone_fill_pieces,
    zone_islands,
)  # fmt: skip
from boardproof.routers import kicad_routing_tools as krt
from tests import test_copper_path_check as paths
from tests import test_courtyard_pad_forms as forms
from tests import test_import_net_rename as rename
from tests import test_pour_step as pour
from tests import test_router_wrapper_hardening as hardening

COPPER = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
NAMES = {
    "both": ["F.Cu", "B.Cu"], "F&B": ["F&B.Cu"], "all": ["*.Cu"], "all inner": ["*In.Cu"], "F&B and inner": ["F&B.Cu", "In1.Cu"],
    "user name": ["PWR"], "front and a user name": ["F.Cu", "PWR"], "not on the board": ["F.Cu", "In7.Cu"], "mask": ["F.Cu", "F.Mask"],
    "a glob": ["F.*"], "silk": ["F&B.SilkS"],
}  # fmt: skip


def _zone(name: str, layers: list[str], *, net: tuple = (3, "GND"), n: int = 9, fills: tuple = ()) -> str:
    ring = "(pts (xy 100 70) (xy 140 70) (xy 140 110) (xy 100 110))"
    return (
        f'(zone (net {net[0]}) (net_name "{net[1]}") (layers {" ".join(chr(34) + v + chr(34) for v in layers)}) '
        f'(uuid "00000000-0000-4000-8000-{n:012d}") (name "{name}") (hatch edge 0.5) (connect_pads (clearance 0.5)) (min_thickness 0.25) '
        f"(fill yes) (polygon {ring}) " + "".join(f'(filled_polygon (layer "{layer}") {ring})' for layer in fills) + ")"
    )


def _board(tmp_path: Path, layers: list[str]) -> Path:
    """Four copper layers, the GND pour of the ground path tests on B.Cu (filled) and a GND zone "extra" without a fill."""
    return paths.build(tmp_path, paths.WHOLE, inner_layers=True, extra=(_zone("extra", layers),))


def test_the_rule_is_kicads(tmp_path: Path) -> None:
    pcb = paths.build(tmp_path, paths.WHOLE, inner_layers=True, extra=tuple(_zone(k, v, n=i + 20) for i, (k, v) in enumerate(NAMES.items())))
    root = write_layer.load(pcb)
    table = next(c for c in root.children if not c.is_atom and c.name == "layers")
    table.children[1] = write_layer.parse_string('(4 "In1.Cu" signal "PWR")')  # In1.Cu has the user name PWR
    write_layer.save(root, pcb)
    script = Path(__file__).with_name("_pcbnew_zone_layers.py")
    kicad = forms._kicad_oracle._run_pcbnew_script(forms._kicad_python(), script, [pcb], tmp_path)
    assert {name: raw_geometry.zone_copper_layers(layers, COPPER) for name, layers in NAMES.items()} == {name: kicad[name] for name in NAMES}


def test_a_copper_name_that_is_not_proven_is_not_known() -> None:
    with pytest.raises(raw_geometry.RawGeometryError, match="not known"):
        raw_geometry.zone_copper_layers(["F.Cu", "Inner14.Cu"], COPPER)


def test_a_keepout_sees_a_pour_on_front_and_back(tmp_path: Path) -> None:
    copper = isolation._Copper(write_layer.load(_board(tmp_path, ["F&B.Cu"])))
    found = isolation._pour_overlaps("k", [(101, 71), (102, 71), (102, 72)], copper, {"F.Cu"})
    assert [(row["name"], row["layers"]) for row in found] == [("extra", ["B.Cu", "F.Cu"])]


def test_the_ground_path_check_names_the_missing_fill_of_a_front_and_back_zone(tmp_path: Path) -> None:
    report = paths.check(_board(tmp_path, ["F&B.Cu"]))
    assert "extra on F.Cu, B.Cu" in str(report)


def test_the_fill_pieces_report_names_the_missing_inner_fills(tmp_path: Path) -> None:
    report = zone_fill_pieces.find_zone_fill_pieces(_board(tmp_path, ["*In.Cu"]))
    assert "no stored fill on In1.Cu, In2.Cu" in str(report)


def test_the_cut_off_area_search_looks_at_the_inner_layers(tmp_path: Path) -> None:
    report = zone_islands.find_cut_off_zone_areas(_board(tmp_path, ["*In.Cu"]), nets=["GND"])
    assert '"In1.Cu"' in str(report).replace("'", '"') and '"In2.Cu"' in str(report).replace("'", '"')


def test_changed_copper_notes_the_missing_inner_fills(tmp_path: Path) -> None:
    notes: list[str] = []
    changed_copper._read_items(write_layer.load(_board(tmp_path, ["*In.Cu"])), notes)
    assert any("no stored fill on ['In1.Cu', 'In2.Cu']" in note for note in notes)


def test_a_testpoint_keepout_covers_the_inner_layers(tmp_path: Path) -> None:
    keepout = ('(zone (net 0) (net_name "") (layers "*In.Cu") (uuid "00000000-0000-4000-8000-000000000031") (hatch edge 0.5) '
               "(keepout (tracks allowed) (vias not_allowed) (pads allowed) (copperpour allowed) (footprints allowed)) "
               "(polygon (pts (xy 100 70) (xy 101 70) (xy 101 71))))")
    root = write_layer.load(paths.build(tmp_path, paths.WHOLE, inner_layers=True, extra=(keepout,)))
    board = SimpleNamespace(root=root, layers=COPPER, notes=[])
    assert [on for on, _area in testpoint_placement._Board._keepouts(board, None)] == [{"In1.Cu", "In2.Cu"}]


def test_the_import_links_copper_through_an_inner_fill() -> None:
    zone = ('(zone (net 1) (layers "*In.Cu") (uuid "z") (fill yes) (polygon (pts (xy -2 -2) (xy 2 -2) (xy 2 2) (xy -2 2)))'
            ' (filled_polygon (layer "In1.Cu") (pts (xy -2 -2) (xy 2 -2) (xy 2 2) (xy -2 2)))'
            ' (filled_polygon (layer "In2.Cu") (pts (xy -2 -2) (xy 2 -2) (xy 2 2) (xy -2 2))))')
    assert rename._island_texts('(via (at 0 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "v"))' + zone) == []


def test_a_pour_is_not_added_over_another_nets_front_and_back_zone(tmp_path: Path) -> None:
    pcb = pour.build_board(tmp_path / "proj")
    root = write_layer.load(pcb)
    root.append(write_layer.parse_string(_zone("other", ["F&B.Cu"], net=(1, "VCC"))))
    write_layer.save(root, pcb)
    result = pour_step.propose_pour_step(pcb, pours={"GND": "B.Cu"}, output_dir=tmp_path / "o")
    assert result["status"] == "error" and "already holds a zone for net VCC" in result["reason"]


def test_the_router_sees_no_pour_where_kicad_has_none(tmp_path: Path) -> None:
    pcb = hardening._pcb(tmp_path, '(zone (net 1) (layers "F.*") (fill yes))')
    assert krt.board_pour_info(pcb)["has_pour"] is False


def test_the_ground_path_check_says_when_a_zones_layers_are_not_known(tmp_path: Path) -> None:
    root = write_layer.load(_board(tmp_path, ["F.Cu", "Inner14.Cu"]))
    graph = copper_path_check._build_net("GND", root, raw_geometry.net_table(root), COPPER, [], 0.1)
    assert any("not known" in reason for reason in graph.reasons)


UNKNOWN = ["F.Cu", "Inner14.Cu"]


@pytest.mark.parametrize("layers", [UNKNOWN, ["Inner14.Cu"]], ids=["with a known one", "alone"])
def test_changed_copper_is_incomplete_where_a_zones_layers_are_not_known(tmp_path: Path, layers: list[str]) -> None:
    pcb = _board(tmp_path, layers)
    report = changed_copper.check_changed_copper(pcb, ["00000000-0000-4000-8000-000000000001"])
    assert report["status"] == "incomplete"
    reasons = str(report["incomplete_reasons"])
    assert "00000000-0000-4000-8000-000000000009" in reasons and "not known" in reasons
    assert ("no stored fill on ['F.Cu']" in reasons) == ("F.Cu" in layers)


def test_the_fill_pieces_report_lists_a_zone_whose_layers_are_not_known(tmp_path: Path) -> None:
    report = zone_fill_pieces.find_zone_fill_pieces(_board(tmp_path, UNKNOWN))
    assert report["status"] == "incomplete" and any("extra" in row and "not known" in row for row in report["unreadable"])


def test_the_cut_off_area_search_is_incomplete_where_a_zones_layers_are_not_known(tmp_path: Path) -> None:
    report = zone_islands.find_cut_off_zone_areas(_board(tmp_path, UNKNOWN), nets=["GND"])
    assert report["status"] == "incomplete" and "not known" in str(report)


def test_the_via_fill_plan_wants_the_inner_fills(tmp_path: Path) -> None:
    plan = via_fill_move._plan(_board(tmp_path, ["*In.Cu"]))
    assert any("no stored fill on In1.Cu, In2.Cu" in row["reason"] for row in plan["incomplete"])


def test_the_via_fill_self_check_wants_the_inner_fills(tmp_path: Path) -> None:
    pcb = _board(tmp_path, ["*In.Cu"])
    move = {"uuid": "00000000-0000-4000-8000-000000000001", "to": [110.0, 100.3], "layers": ["F.Cu", "B.Cu"]}
    with pytest.raises(checkpoint.NotVerified, match="moved via check"):
        via_fill_move._verify(pcb, {"pcb": pcb, "moves": [move]})
