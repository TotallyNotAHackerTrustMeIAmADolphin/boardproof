"""A token of an item is read from its direct children, not from its descendants (issue 684).

``kicad_tools``' ``find`` searches all descendants. KiCad writes the ``(layers)`` of a backdrill before those of its via, a
``(layer)`` in a via's padstack and in a zone's fill, a ``(clearance)`` in the options of a custom pad and a ``(sheetname)`` in
a rule area whose placement goes by sheet, the default. One small board, written by KiCad's own ``pcbnew`` (``tests/_pcbnew_backdrill.py``), holds all of them; KiCad
also says on which layers each via is and which of them its second drill takes."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from boardproof import (
    board_outline, board_window, changed_copper, checkpoint, copper_edge, copper_path_check, copper_shorts, dangling_copper, isolation,
    measured_clearance, pad_vias, raw_geometry, rung_backends, schematic_import, via_edit, via_fill_move, write_layer, zone_fill_pieces, zone_islands,
)
from boardproof.toolsets import routing
from tests import _kicad_oracle

SCRIPT = Path(__file__).with_name("_pcbnew_backdrill.py")
STACK = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]


class _Board:
    def __init__(self, folder: Path) -> None:
        self.path = folder / "board.kicad_pcb"
        self.vias = _kicad_oracle._run_pcbnew_script(_kicad_oracle.kicad_python(), SCRIPT, [self.path], folder)
        self.root = write_layer.load(self.path)
        self.table = raw_geometry.net_table(self.root)
        self.nodes = {name: next(n for n in self.root.children if n.name == "via" and raw_geometry.direct_uuid(n) == v["uuid"])
                      for name, v in self.vias.items()}

    def name(self, uuid: str) -> str | None:
        return next((name for name, v in self.vias.items() if v["uuid"] == uuid), None)

    def ends(self, name: str) -> list[str]:
        return [self.vias[name]["layers"][0], self.vias[name]["layers"][-1]]

    def pads(self, net: str) -> list[tuple[tuple[int, int], Any]]:
        found = zip(raw_geometry.read_footprints(self.root), [n for n in self.root.children if n.name == "footprint"], strict=True)
        return [((i, j), pad) for i, (fp, node) in enumerate(found)
                for j, (pad, raw) in enumerate(zip(fp.pads, [c for c in node.children if c.name == "pad"], strict=True))
                if raw_geometry.net_name(raw, self.table) == net]


@pytest.fixture(scope="module")
def board(tmp_path_factory) -> _Board:
    return _Board(tmp_path_factory.mktemp("backdrill"))


def test_kicad_writes_these_tokens_deeper_first(board) -> None:
    for name in ("GND", "VB", "BL"):
        node = board.nodes[name]
        assert node.find("layers") is not raw_geometry.child(node, "layers") is not None
    assert board.nodes["stacked"].find("layer") is not None and raw_geometry.child(board.nodes["stacked"], "layer") is None


def test_the_layers_a_backdrill_takes_are_those_kicad_names(board) -> None:
    for name in ("GND", "VB", "BL", "stacked"):
        got = raw_geometry.drilled_out(board.nodes[name], STACK)
        assert sorted(got) == sorted(board.vias[name]["gone"]), name
        assert not raw_geometry.post_machined(board.nodes[name])
    assert raw_geometry.post_machined(board.nodes["PM"]) and raw_geometry.post_machined(board.nodes["back"])
    with pytest.raises(raw_geometry.RawGeometryError, match="backdrill"):
        raw_geometry.drilled_out(board.nodes["GND"], ["F.Cu", "B.Cu"])


def _path(board: _Board, net: str) -> tuple[float, list[str]]:
    pads = board.pads(net)
    graph = copper_path_check._build_net(net, board.root, board.table, STACK, pads, 0.1)
    if not pads:
        return math.inf, graph.reasons
    return graph.dist(pads[0][0], [pads[1][0]])[0], graph.reasons


def test_a_copper_path_goes_through_a_backdrilled_via_on_the_layers_it_still_has(board) -> None:
    assert _path(board, "GND") == (pytest.approx(20, abs=3), [])
    assert _path(board, "VB") == (math.inf, [])  # its track ends on a ring that the drill took away


def test_a_copper_path_through_a_counterbored_via_is_not_proven(board) -> None:
    length, reasons = _path(board, "PM")
    assert math.isinf(length) and "counterbored" in reasons[0]
    _length, reasons = _path(board, "BL")  # the one of that net that is counterbored from the back
    assert len(reasons) == 1 and "(44.0, 14.0) is counterbored" in reasons[0]


def test_a_net_rename_finds_the_copper_behind_a_backdrilled_via_linked(board) -> None:
    items = schematic_import._copper_items(board.root, {"GND"})
    assert len(items) == 4
    assert schematic_import._islands(board.root, items, [board.pads("GND")[0][1]]) == []


def test_the_import_ties_a_footprint_with_a_rule_area_to_its_symbol(board) -> None:
    """The rule area holds a ``(sheetname "")`` of its own: the new one was compared with it, and the import was refused."""
    root = write_layer.load(board.path)
    before = schematic_import._tag_counts(root)
    fp = next(n for n in root.children if n.name == "footprint" and raw_geometry.reference_of(n) == "U1")
    spec = {"path": "/1", "sheetname": "/power/", "sheetfile": "power.kicad_sch"}
    schematic_import._apply_symbol_link(fp, spec)
    schematic_import._apply_symbol_link(fp, spec)  # a second time replaces, never adds
    for name, value in spec.items():
        assert [str(c.values[0]) for c in fp.children if c.name == name] == [value]
    x, y, _angle = raw_geometry.at_of(fp, "U1")
    plan = {"netlist": None, "footprints": [{"reference": "U1", "library_id": str(fp.values[0]), "staging_at": (x, y), "dnp": False, **spec}]}
    present = schematic_import._board_refs(root) - {"U1"}
    problem = schematic_import._verify(root, before, present, plan, {})
    assert problem is not None and problem[1] == "top-level footprint count"  # the check after the footprint: U1 was on the board before


def test_every_reader_names_the_layers_of_the_via_itself(board) -> None:
    index = measured_clearance._item_index(board.path)
    items, _named, _layers = changed_copper._read_items(board.root, [])
    outside = {i["item"]: i["layer"] for i in copper_edge._copper(board.root) if i["kind"] == "via"}
    for name, via in board.vias.items():
        node, span = board.nodes[name], via["layers"]
        read = {
            "board_window": board_window._via_layers(node, STACK),
            "schematic_import": set(schematic_import._item_shape(node, STACK)[0]),
            "changed_copper": {layer for layer, _core, _r in items[via["uuid"]].shapes},
            "via_edit": set(via_edit._layers_of(node, STACK)),
        }
        assert read == dict.fromkeys(read, set(span)), name
        ends = {
            "measured_clearance": index[measured_clearance._as_one(via["uuid"])]["layers"],
            "dangling_copper": dangling_copper._describe(node, board.table)["layers"],
            "routing": list(routing._copper_key(node, board.table)[5]),
            "copper_edge": outside[via["uuid"]].split("/"),
        }
        assert ends == dict.fromkeys(ends, board.ends(name)), name


def test_a_short_on_a_layer_the_backdrill_does_not_name_is_found(board) -> None:
    result = copper_shorts.find_copper_shorts(board.path)
    hits = [(f["kind"], f["layer"]) for f in result["findings"] if board.name(f["a"].get("uuid")) == "GND" or board.name(f["b"].get("uuid")) == "GND"]
    assert hits == [("short", "B.Cu")]


def test_a_custom_pad_is_no_local_clearance(board) -> None:
    """``(options (clearance outline))`` is the form of the pad for a zone, not a distance; it hid the finding at pad 2."""
    result = copper_shorts.find_copper_shorts(board.path)
    assert not any("local clearance" in r for r in result["incomplete_reasons"])
    assert [f["kind"] for f in result["findings"] if f["b"].get("ref") == "U1.2"] == ["clearance"]


def test_a_clearance_of_a_padstack_layer_is_still_a_local_one(board, tmp_path) -> None:
    root = write_layer.load(board.path)
    fp = next(n for n in root.children if n.name == "footprint" and raw_geometry.reference_of(n) == "U1")
    pad = next(c for c in fp.children if c.name == "pad" and str(c.values[0]) == "2")
    pad.append(write_layer.parse_string('(padstack (mode custom) (layer "B.Cu" (shape rect) (size 1 1) (clearance 0.05)))'))
    copy = tmp_path / "board.kicad_pcb"
    write_layer.save(root, copy)
    reasons = copper_shorts.find_copper_shorts(copy)["incomplete_reasons"]
    assert any("local clearance" in r and "U1.2" in r and "U1.1" not in r for r in reasons)


def test_a_via_counts_for_a_fill_only_where_it_still_has_copper(board) -> None:
    result = zone_fill_pieces.find_zone_fill_pieces(board.path, detail=True)
    assert {(p["net"], p["layer"]): p["vias"] for p in result["pieces"]} == {
        ("GND", "F.Cu"): 0, ("GND", "In2.Cu"): 1, ("PM", "F.Cu"): 0, ("PM", "In2.Cu"): 0}
    assert len(result["unreadable"]) == 2 and all("counterbored" in why for why in result["unreadable"])  # from the front, from the back


def test_the_scene_of_the_zone_tools_joins_a_via_only_where_it_still_has_copper(board) -> None:
    scene = zone_islands._Scene(board.root, STACK)

    def layers(items: list, net: str) -> set[str]:
        return {layer for layer, owner, shape in items if owner == net and shape[0] == "poly" and all(abs(x - 20) < 1 for x, _y in shape[1])}

    for name in ("GND", "VB"):
        assert layers(scene.items, name) == set(STACK)  # foreign copper keeps off all of it
        assert layers(scene.sure, name) == set(STACK) - set(board.vias[name]["gone"])
    assert layers(scene.items, "PM") == set(STACK) and layers(scene.sure, "PM") == set()
    assert any("counterbored" in r for r in scene.reasons)


def test_a_via_is_not_moved_into_the_fill_that_keeps_off_its_backdrill(board) -> None:
    plan = via_fill_move._plan(board.path)
    named = {key: [board.name(row["uuid"]) for row in plan[key]] for key in ("moves", "no_point", "incomplete")}
    assert named == {"moves": [], "no_point": [], "incomplete": ["PM"]}


def test_a_zone_without_a_fill_is_named_for_the_layers_a_backdrilled_via_still_has(board, tmp_path) -> None:
    root = write_layer.load(board.path)
    for zone in (n for n in root.children if n.name == "zone"):
        zone.children[:] = [c for c in zone.children if c.name != "filled_polygon"]
    copy = tmp_path / "board.kicad_pcb"
    write_layer.save(root, copy)
    rows = {board.name(row["uuid"]): row["reason"] for row in via_fill_move._plan(copy)["incomplete"]}
    assert rows.keys() == {"GND", "PM"} and "no stored fill on In2.Cu:" in rows["GND"]


def test_a_moved_via_is_not_looked_for_in_the_fill_of_a_drilled_out_layer(board) -> None:
    def no_drc(_pcb):
        raise RuntimeError("the fill was right, the check came next")

    move = {"uuid": board.vias["GND"]["uuid"], "to": [20.0, 10.0], "layers": ["F.Cu", "B.Cu"]}
    with pytest.raises(checkpoint.NotVerified, match="the check came next"):
        via_fill_move._verify(board.path.parent, {"pcb": board.path, "moves": [move], "drc": no_drc})


def test_an_open_hole_is_seen_from_both_sides(board) -> None:
    holes = {board.name(h.uuid): h.sides for h in pad_vias._read(board.root)["holes"] if board.name(h.uuid)}
    both = frozenset(("front", "back"))
    assert holes == {"GND": both, "VB": both, "PM": both, "stacked": both, "back": both, "BL": frozenset(("front",))}


def test_a_zone_on_two_layers_is_read_with_its_own_layers(board) -> None:
    zones = [n for n in board.root.children if n.name == "zone"]
    assert [z.layers for z in raw_geometry.read_zones(board.root)] == [("F.Cu", "In2.Cu")] * 2 + [("F.Cu",)]
    index = measured_clearance._item_index(board.path)
    for zone in zones:
        assert index[measured_clearance._as_one(raw_geometry.direct_uuid(zone))]["layers"] == ["F.Cu", "In2.Cu"]
        assert isolation._zone_layers(zone) == ["F.Cu", "In2.Cu"]
    _hard, pours = board_outline._overlaps(board.root, [{"reference": "H1", "at": [23, 8], "keepout_radius_mm": 0.5}])
    assert [p["layer"] for p in pours] == ["F.Cu/In2.Cu"]


def test_the_layer_of_a_hatch_position_is_not_a_layer_of_the_zone(board, tmp_path) -> None:
    root = write_layer.load(board.path)
    for zone in (n for n in root.children if n.name == "zone"):  # in the place where KiCad writes it
        index = next(i for i, c in enumerate(zone.children) if c.name == "polygon")
        zone.children.insert(index, write_layer.parse_string('(property (layer "In2.Cu") (hatch_position (xy 0 0)))'))
    copy = tmp_path / "board.kicad_pcb"
    write_layer.save(root, copy)
    assert [z["layer"] for z in rung_backends.pour_zones(copy)] == ["F.Cu"] * 2
