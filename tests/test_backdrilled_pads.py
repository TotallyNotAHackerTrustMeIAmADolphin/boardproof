"""The ring a second drill takes is no connection, and stays in every check for shorts and clearances (issue 686).

One small board, written by KiCad's own ``pcbnew`` (``tests/_pcbnew_backdrilled_pads.py``), which also says on which layers the
copper of each pad and via is gone. BD, OK and CB: two plated pads with a track between them, the first pad backdrilled on
In2.Cu and B.Cu (the track of BD is on B.Cu, that of OK on F.Cu) or, CB, counterbored. VD, VP and VM: an SMD pad, a track to a via
and an inner track to a plated pad; the via is drilled out on F.Cu (VD), on B.Cu (VP) or counterbored (VM). TP, PM, VI, VJ: see the script."""

from __future__ import annotations

import copy
import math
import shutil
from pathlib import Path
from typing import Any

import pytest

from boardproof import (
    alignment_offsets, board_routing_view, changed_copper, copper_edge, copper_path_check, copper_shorts, copper_width_compare,
    decoupling_check, pad_stitching_vias, raw_geometry, redundant_copper, schematic_import, testpoint_distance, testpoint_placement,
    track_detours, write_layer, zone_fill_pieces, zone_islands,
)
from tests import _kicad_oracle

SCRIPT = Path(__file__).with_name("_pcbnew_backdrilled_pads.py")
STACK = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]


class _Board:
    def __init__(self, folder: Path) -> None:
        self.path = folder / "board.kicad_pcb"
        self.kicad = _kicad_oracle._run_pcbnew_script(_kicad_oracle.kicad_python(), SCRIPT, [self.path], folder)
        self.root = write_layer.load(self.path)
        self.table = raw_geometry.net_table(self.root)
        self.pads = {fp.reference: fp.pads[0] for fp in raw_geometry.read_footprints(self.root)}
        self.vias = {raw_geometry.net_name(n, self.table): n for n in self.root.children if n.name == "via"}


@pytest.fixture(scope="module")
def board(tmp_path_factory) -> _Board:
    return _Board(tmp_path_factory.mktemp("backdrilled"))


def test_a_pad_has_no_copper_where_kicad_says_its_second_drill_took_it(board) -> None:
    for ref in ("BD1", "BD2", "OK1", "TD1"):
        pad, gone = board.pads[ref], board.kicad[ref]["gone"]
        assert gone == {"BD2": [], "TD1": ["F.Cu", "In1.Cu"]}.get(ref, ["In2.Cu", "B.Cu"])
        for layer in STACK:
            if layer in gone:
                with pytest.raises(raw_geometry.RawGeometryError, match="second drill"):
                    pad.copper_on(layer)
            else:
                assert pad.copper_on(layer).shape == "circle"
            assert pad.whole().copper_on(layer).shape == "circle"  # KiCad flashes it, and keeps foreign copper off it
            assert layer in board.kicad[ref]["flashed"]


def test_a_counterbored_pad_is_not_measured_on_any_layer(board) -> None:
    for layer in STACK:
        with pytest.raises(raw_geometry.UnmeasuredCopper, match="counterbored"):
            board.pads["CB1"].copper_on(layer)


def test_a_second_drill_with_layers_the_board_lacks_is_not_measured(board) -> None:
    node = next(c for n in board.root.children if n.name == "footprint" and raw_geometry.reference_of(n) == "BD1" for c in n.children if c.name == "pad")
    two = raw_geometry.read_pad(node, (0.0, 0.0), 0.0, "F", (("F.Cu", ""), ("B.Cu", "")))
    with pytest.raises(raw_geometry.UnmeasuredCopper, match="not two copper layers"):
        two.copper_on("F.Cu")


def test_a_point_on_a_drilled_out_ring_is_not_proven_and_one_beside_it_is_clear(board) -> None:
    pad = board.pads["BD1"]
    on, beside = pad.at_mm, (pad.at_mm[0] + 0.9, pad.at_mm[1])
    assert [raw_geometry.pad_covers(pad, layer, on) for layer in STACK] == [True, True, None, None]
    assert [raw_geometry.pad_covers(pad, layer, beside) for layer in STACK] == [False] * 4
    assert raw_geometry.pad_covers(board.pads["CB1"], "F.Cu", board.pads["CB1"].at_mm) is None


def _path(board: _Board, net: str) -> tuple[float, list[str]]:
    pads = [((i, 0), board.pads[f"{net}{i}"]) for i in (1, 2)]
    graph = copper_path_check._build_net(net, board.root, board.table, STACK, pads, 0.1)
    return graph.dist((1, 0), [(2, 0)])[0], graph.reasons


def test_a_copper_path_does_not_start_on_a_drilled_out_ring(board) -> None:
    assert _path(board, "BD") == (math.inf, [])
    assert _path(board, "OK") == (pytest.approx(9, abs=1.5), [])


def test_a_copper_path_from_a_counterbored_pad_is_not_proven(board) -> None:
    graph = copper_path_check._build_net("CB", board.root, board.table, STACK, [((1, 0), board.pads["CB1"]), ((2, 0), board.pads["CB2"])], 0.1)
    assert any("counterbored" in r for r in graph.reasons)


def test_a_pad_counts_for_a_fill_only_where_it_still_has_copper(board) -> None:
    result = zone_fill_pieces.find_zone_fill_pieces(board.path, detail=True)
    assert {(p["net"], p["layer"]): p["pads"] for p in result["pieces"]} == {("BD", "F.Cu"): 1, ("BD", "In2.Cu"): 0, ("CB", "F.Cu"): 0, ("CB", "In2.Cu"): 0}


def test_a_fill_that_meets_a_drilled_out_ring_is_named(board, tmp_path) -> None:
    """KiCad's fill keeps off such a ring; an older fill may not."""
    root = write_layer.load(board.path)
    for ref in ("BD", "CB"):
        zone = next(n for n in root.children if n.name == "zone" and raw_geometry.net_name(n, board.table) == ref)
        x, y = board.pads[f"{ref}1"].at_mm
        for fill in (c for c in zone.children if c.name == "filled_polygon"):
            points = " ".join(f"(xy {x + dx} {y + dy})" for dx, dy in ((-2, -2), (2, -2), (2, 2), (-2, 2)))
            fill.children[:] = [c for c in fill.children if c.name != "pts"] + [write_layer.parse_string(f"(pts {points})")]
    path = tmp_path / "board.kicad_pcb"
    write_layer.save(root, path)
    result = zone_fill_pieces.find_zone_fill_pieces(path, detail=True)
    [reason] = [r for r in result["incomplete_reasons"] if "may touch a piece" in r]
    assert "BD1 pad 1 on In2.Cu" in reason and "BD1 pad 1 on F.Cu" not in reason
    assert "CB1 pad 1 on F.Cu" in reason and "CB1 pad 1 on In2.Cu" in reason


def test_the_scene_of_the_zone_tools_keeps_off_the_whole_ring_and_joins_what_is_left(board) -> None:
    scene = zone_islands._Scene(board.root, STACK)

    def layers(items: list, net: str) -> set[str]:
        near = board.pads[f"{net}1"].at_mm
        return {la for la, owner, shape in items if owner == net and shape[0] == "poly" and all(math.dist(p, near) < 1 for p in shape[1])}

    assert layers(scene.items, "BD") == set(STACK) and layers(scene.sure, "BD") == {"F.Cu", "In1.Cu"}
    assert layers(scene.items, "CB") == set(STACK) and layers(scene.sure, "CB") == set()
    assert sum("CB1 pad 1" in r and "counterbored" in r for r in scene.reasons) == 1 and not any("BD1" in r for r in scene.reasons)


def test_a_pad_near_a_via_without_a_ring_on_its_layer_is_not_near_a_layer_change(board) -> None:
    copper = pad_stitching_vias._Copper(board.path, board.root)
    near = {p.item.net: copper.reach(p, 5.0)[2] for p in copper.smd}
    assert near == {"VD": None, "VP": pytest.approx(2, abs=0.6), "VM": None, "VI": None, "VJ": None}


def test_a_short_on_a_drilled_out_ring_is_still_found(board) -> None:
    result = copper_shorts.find_copper_shorts(board.path, detail=True)
    assert [(f["kind"], f["layer"], f["b"]["ref"]) for f in result["findings"]] == [("short", "In2.Cu", "BD1.1")]
    items, _named, _layers = changed_copper._read_items(board.root, [])
    for ref in ("BD1", "CB1"):
        assert [layer for layer, _c, _r in items[board.kicad[ref]["uuid"]].shapes] == STACK and not items[board.kicad[ref]["uuid"]].boxed


def test_the_estimate_of_open_links_does_not_join_over_a_drilled_out_ring(board) -> None:
    estimate = copper_shorts.find_copper_shorts(board.path)["unconnected_estimate"]
    assert estimate["by_net"] == {"VD": 1, "TP": 1, "VI": 1}  # BD and CB have a zone
    assert estimate["nets_with_unknown_rings_not_counted"] == ["PM", "VM"]


def test_the_length_of_a_net_is_not_taken_over_a_drilled_out_ring(board) -> None:
    result = track_detours.find_track_detours(board.path)
    named = {net: any(net in reason for reason in result["incomplete_reasons"]) for net in ("OK", "VP", "VD", "VM")}
    assert named == {"OK": False, "VP": False, "VD": True, "VM": True}


def test_a_track_end_on_a_drilled_out_ring_is_not_held(board) -> None:
    reasons = redundant_copper.find_redundant_copper(board.path)["incomplete_reasons"]
    named = {net: any(f"{net}:" in reason for reason in reasons) for net in ("BD", "OK", "CB", "VP", "VD", "VM", "VJ")}
    assert named == {"BD": True, "OK": False, "CB": True, "VP": False, "VD": True, "VM": True, "VJ": False}  # those of VJ hold each other


def test_the_ring_of_a_drilled_out_layer_is_no_sure_distance(board) -> None:
    outlines = decoupling_check.pad_outlines(board.pads["BD1"])
    assert outlines["F.Cu"].sure and not outlines["B.Cu"].sure and outlines["B.Cu"].hold
    assert not any(o.sure for o in decoupling_check.pad_outlines(board.pads["CB1"]).values())


def test_a_test_point_with_a_drilled_out_ring_is_not_moved(board) -> None:
    placed = testpoint_placement._Board(board.path, board.root, courtyards=False)
    parts = {p.reference: p for p in placed.parts}
    why = {ref: placed.testpoint(parts[ref], {})[1] for ref in ("BD1", "CB1", "BD2")}
    assert "backdrilled" in why["BD1"] and "backdrilled" in why["CB1"] and why["BD2"] == ""


def test_a_test_point_does_not_touch_a_via_without_a_ring_on_its_layer(board) -> None:
    placed = testpoint_placement._Board(board.path, board.root, courtyards=False)
    parts = {p.reference: p for p in placed.parts}
    seen = {}
    for net in ("VD", "VP", "VM"):
        tp = placed.testpoint(parts[f"{net}1"], {})[0]
        tp.item.shapes = [(layer, core, 3.0) for layer, core, _r in tp.item.shapes]  # large enough to reach the via
        seen[net] = placed.touching(tp)
    assert seen == {"VD": {"track"}, "VP": {"track", "via"}, "VM": {"track"}}


def test_the_readers_of_all_copper_keep_the_whole_ring(board) -> None:
    pads = [i for i in copper_edge._copper(board.root) if i["kind"] == "pad" and i["footprint"] in ("BD1", "CB1")]
    assert sorted((i["footprint"], i["layer"]) for i in pads) == sorted((ref, layer) for ref in ("BD1", "CB1") for layer in STACK)
    for ref in ("BD1", "CB1"):
        assert schematic_import._pad_gap(board.pads[ref], "B.Cu", board.pads[ref].at_mm) < 0
    drawn = board_routing_view._pad(_pad_node(board, "BD1"), board.pads["BD1"], "BD", STACK, "BD1.1", _NoNotes())
    assert list(drawn.shapes) == STACK


def test_a_track_beside_the_centre_of_a_test_point_is_still_named(board) -> None:
    found = alignment_offsets.find_alignment_offsets(board.path, tol_mm=0.1, detail=True)
    assert [(f["axis"], f["offset_mm"]) for f in found["findings"] if f["kind"] == "track" and "TP1" in f["item"]] == [("y", 0.05)]


def test_a_distance_to_a_drilled_out_ring_is_measured_as_kicad_plots_it(board) -> None:
    sure = {(p.label["part"], p.layer): p.sure is not None for p in testpoint_distance._Board(board.root).pads}
    assert all(sure[ref, layer] for ref in ("BD1", "CB1", "TP1") for layer in ("F.Cu", "B.Cu"))
    near = copper_width_compare._Surroundings(board.root)
    [ring] = [copper for _k, name, _n, copper, _h in near.items["B.Cu"] if name == "pad BD1.1"]
    assert ring.area == pytest.approx(math.pi * 0.8**2, rel=0.01)  # the circle, not the box round it


def test_foreign_copper_keeps_off_the_entry_of_a_padstack_that_is_drilled_out(board) -> None:
    root = write_layer.load(board.path)
    fp = next(n for n in root.children if n.name == "footprint" and raw_geometry.reference_of(n) == "BD1")
    entries = " ".join(f'(layer "{name}" (shape circle) (size {d} {d}))' for name, d in (("Inner", 1.4), ("B.Cu", 1.3)))
    raw_geometry.child(fp, "pad").append(write_layer.parse_string(f"(padstack (mode front_inner_back) {entries})"))
    items, _named, _layers = changed_copper._read_items(root, [])
    assert [round(2 * r, 3) for _layer, _core, r in items[board.kicad["BD1"]["uuid"]].shapes] == [1.6, 1.4, 1.4, 1.3]


def test_the_rings_a_via_may_have_lost_are_those_kicad_names(board) -> None:
    for net in ("VD", "VP", "TD"):
        assert raw_geometry.unsure_rings(board.vias[net], STACK) == set(board.kicad[net]["gone"]) != set()
    assert raw_geometry.unsure_rings(board.vias["PM"], STACK) == set(STACK)  # counterbored from the back


def _changed(board: _Board, tmp_path: Path, change: Any) -> Path:
    root = write_layer.load(board.path)
    change(root, {raw_geometry.net_name(n, board.table): n for n in root.children if n.name == "via"})
    path = tmp_path / "board.kicad_pcb"
    write_layer.save(root, path)
    shutil.copy(board.path.with_suffix(".kicad_pro"), tmp_path)
    return path


@pytest.mark.parametrize("vias_first", [True, False])
def test_the_estimate_does_not_depend_on_the_order_in_the_file(board, tmp_path, vias_first) -> None:
    def change(root, vias):
        moved = [n for n in root.children if n.name == ("segment" if vias_first else "via")]
        root.children[:] = [n for n in root.children if n not in moved] + moved
    estimate = copper_shorts.find_copper_shorts(_changed(board, tmp_path, change))["unconnected_estimate"]
    assert estimate["by_net"] == {"VD": 1, "TP": 1, "VI": 1}


def test_a_test_point_does_not_touch_a_pad_whose_ring_is_drilled_away(board) -> None:
    placed = testpoint_placement._Board(board.path, board.root, courtyards=False)
    tp = placed.testpoint(next(p for p in placed.parts if p.reference == "TP2"), {})[0]
    core, seen = tp.item.shapes[0][1], {}
    for layer in ("F.Cu", "B.Cu"):
        tp.item.shapes = [(layer, core, 12.0)]  # large enough to reach TP1
        seen[layer] = "pad" in placed.touching(tp)
    assert seen == {"F.Cu": True, "B.Cu": False}


def test_a_track_end_on_two_vias_is_held_by_the_one_with_a_ring(board, tmp_path) -> None:
    def change(root, vias):
        whole = copy.deepcopy(vias["VD"])
        whole.children[:] = [c for c in whole.children if c.name not in ("backdrill", "uuid")]
        root.append(whole)
    reasons = redundant_copper.find_redundant_copper(_changed(board, tmp_path, change))["incomplete_reasons"]
    assert not any("VD:" in r for r in reasons) and any("VM:" in r for r in reasons)


def test_a_second_drill_to_a_layer_the_board_lacks_leaves_out_no_short_and_refuses_no_board(board, tmp_path) -> None:
    """KiCad writes that in the first save after the number of layers is reduced."""
    def change(root, vias):
        tp1 = next(n for n in root.children if n.name == "footprint" and raw_geometry.reference_of(n) == "TP1")
        for item in (vias["VP"], raw_geometry.child(tp1, "pad")):
            drill = raw_geometry.child(item, "backdrill")
            drill.children[:] = [c for c in drill.children if c.name != "layers"] + [write_layer.parse_string('(layers "B.Cu" "In4.Cu")')]
        track = copy.deepcopy(next(n for n in root.children if n.name == "segment" and raw_geometry.net_name(n, board.table) == "SIG"))
        track.children[:] = [c for c in track.children if c.name not in ("start", "end", "layer", "uuid")]
        for text in ("(start 14 46)", "(end 23 46)", '(layer "In1.Cu")'):
            track.append(write_layer.parse_string(text))
        root.append(track)
    path = _changed(board, tmp_path, change)
    result = copper_shorts.find_copper_shorts(path, detail=True)
    assert result["unreadable"] == [] and [(f["layer"], f["a"]["net"], f["b"]["net"]) for f in result["findings"] if f["layer"] == "In1.Cu"] in (
        [("In1.Cu", "SIG", "VP")], [("In1.Cu", "VP", "SIG")])
    estimate = result["unconnected_estimate"]
    assert estimate["by_net"] == {"VD": 1, "VI": 1} and estimate["nets_with_unknown_rings_not_counted"] == ["PM", "TP", "VM", "VP"]
    for found in (track_detours.find_track_detours(path), redundant_copper.find_redundant_copper(path)):
        assert found["unreadable"] == [] and any("VP:" in r for r in found["incomplete_reasons"])
    root = write_layer.load(path)
    placed = testpoint_placement._Board(path, root, courtyards=False)
    tp = placed.testpoint(next(p for p in placed.parts if p.reference == "VP1"), {})[0]
    tp.item.shapes = [(layer, core, 3.0) for layer, core, _r in tp.item.shapes]
    assert placed.touching(tp) == {"track"}


def _pad_node(board: _Board, ref: str) -> Any:
    fp = next(n for n in board.root.children if n.name == "footprint" and raw_geometry.reference_of(n) == ref)
    return raw_geometry.child(fp, "pad")


class _NoNotes:
    """Takes the notes of the drawing; there must be none."""

    boxed = not_read = ()


def test_a_net_rename_still_finds_the_copper_on_a_drilled_out_ring_linked(board) -> None:
    """The question there is which net KiCad gives the copper, and KiCad joins a track that ends on such a ring."""
    for net in ("BD", "CB"):
        items = [(n, name) for n, name in schematic_import._copper_items(board.root, {net}) if n.name == "segment"]
        assert len(items) == 1 and schematic_import._islands(board.root, items, [board.pads[f"{net}1"]]) == []
