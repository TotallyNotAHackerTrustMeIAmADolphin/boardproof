"""Tools that move parts or add tracks name what their change breaks (issue 894).

The board is ``simple_led`` (J1 pad 1 VCC at (141, 86.23), R1 pad 1 VCC at (147.5, 85.5), local origin (136, 77.5)) with
synthetic tracks added through the write layer: a VCC track from J1 to R1, and a GND track far from both.
"""

from __future__ import annotations

import functools
import json
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import changed_copper, decoupling_copper, output_detail, write_layer
from boardproof.toolsets import placement, routing
from tests import test_connector_pin_labels as labels

FIXTURES = Path(__file__).parent / "fixtures"
given = labels.given  # the fixture of that file
VCC_TRACK, GND_TRACK = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
ON_GND = {"reference": "R1", "x": 13.0, "y": 16.0}  # page (149, 93.5), on the GND track
FREE = {"reference": "R1", "x": 5.0, "y": 3.0}


def _track(uid: str, start: tuple, end: tuple, net: int) -> str:
    return (f'(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) (width 0.25) (layer "F.Cu") '
            f'(net {net}) (uuid "{uid}"))')


@pytest.fixture
def pcb(tmp_path) -> Path:
    for suffix in (".kicad_pcb", ".kicad_pro"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", tmp_path / f"simple_led{suffix}")
    path = tmp_path / "simple_led.kicad_pcb"
    root = write_layer.load(path)
    root.append(parse_string(_track(VCC_TRACK, (141, 86.23), (147.5, 85.5), 1)))
    root.append(parse_string(_track(GND_TRACK, (145, 93.5), (153, 93.5), 3)))
    write_layer.save(root, path)
    return path


def _tool(name: str):
    mcp = MCPServer("test")
    placement.build(mcp)
    routing.build(mcp)
    return mcp._tool_manager.get_tool(name).fn


def _full(name: str):
    """The tool with detail=true: the answer that carries every list (issue 929)."""
    return functools.partial(_tool(name), detail=True)


def _ids(rows: dict) -> set[str]:
    return {item["id"] for found in rows.values() for item in found}


def _lost(result: dict) -> set[str]:
    return {item["id"] for row in result["lost_connections"] for item in row["items"]}


def _damaged(result: dict) -> None:
    assert result["status"] == "incomplete", result
    assert _ids(result["copper_hits"]) == {GND_TRACK}, result["copper_hits"]
    assert all(h["touches"] for h in result["copper_hits"]["R1"])
    assert _lost(result) == {VCC_TRACK}
    assert "R1" in result["copper_summary"]


def test_place_footprints_names_the_short_and_the_lost_connection(pcb) -> None:
    _damaged(_full("place_footprints")(str(pcb), [ON_GND]))


def test_a_move_that_breaks_nothing_stays_ok(pcb) -> None:
    result = _full("place_footprints")(str(pcb), [{"reference": "D1", "x": 19.0, "y": 5.0}])
    assert result["status"] == "ok", result
    assert result["copper_check"]["status"] == "complete" and not result["copper_hits"] and not result["lost_connections"]


def test_what_was_there_before_is_not_blamed_on_the_move(pcb) -> None:
    _full("place_footprints")(str(pcb), [ON_GND])  # now R1 is shorted to GND
    result = _full("place_footprints")(str(pcb), [{"reference": "R1", "x": 13.0, "y": 16.0}])  # the same place
    assert result["status"] == "ok" and not result["copper_hits"], result


def test_a_skipped_check_is_not_ok(pcb) -> None:
    result = _tool("place_footprints")(str(pcb), [FREE], check_copper=False)
    assert result["status"] == "incomplete" and result["copper_check"]["status"] == "not_checked", result
    assert result["copper_hits"] is None and "check_copper" in result["copper_summary"]


def test_a_board_without_a_project_is_not_ok(pcb) -> None:
    pcb.with_suffix(".kicad_pro").unlink()
    result = _tool("place_footprints")(str(pcb), [FREE])
    assert result["status"] == "incomplete" and result["copper_check"]["status"] == "not_checked", result


def test_autoplacement_names_it_in_the_proposal_and_at_the_confirm(pcb) -> None:
    proposed = _full("propose_autoplacement")(str(pcb), ["R1"])
    assert proposed["revision_token"] and proposed["status"] == "incomplete", proposed
    assert _lost(proposed) == {VCC_TRACK}
    confirmed = _full("confirm_autoplacement")(proposed["revision_token"])
    assert confirmed["status"] == "incomplete" and confirmed["applied"] == ["R1"], confirmed
    assert _lost(confirmed) == {VCC_TRACK}


def test_placement_optimization_names_it_in_the_proposal_and_at_the_confirm(pcb, monkeypatch) -> None:
    from boardproof.routers import kicad_placer_tools

    monkeypatch.setattr(kicad_placer_tools, "placer_problem", lambda: None)
    monkeypatch.setattr(kicad_placer_tools, "run_place_simple", lambda *a, **k: {"output_pcb": None, "report": {}})
    monkeypatch.setattr(kicad_placer_tools, "placement_delta", lambda *a: {"R1": (149.0, 93.5, 0.0)})
    proposed = _full("propose_placement_optimization")(str(pcb))
    assert proposed["revision_token"], proposed
    _damaged(proposed)
    _damaged(_full("confirm_placement_optimization")(proposed["revision_token"]))


def test_add_traces_names_the_short_of_its_new_track(pcb) -> None:
    spec = {"start": [11.5, 6.0], "end": [11.5, 10.0], "layer": "F.Cu", "net": "GND", "width_mm": 0.3}  # over R1 pad 1
    result = _full("add_traces")(str(pcb), [spec])
    assert result["status"] == "incomplete", result
    assert any(h["net"] == "VCC" and h["touches"] for rows in result["copper_hits"].values() for h in rows)


def test_add_traces_on_free_copper_stays_complete(pcb) -> None:
    result = _tool("add_traces")(str(pcb), [{"start": [2, 2], "end": [6, 2], "net": "GND"}])
    assert result["status"] == "complete" and result["copper_check"]["status"] == "complete", result


def test_add_traces_without_the_check_says_that_nothing_was_checked(pcb) -> None:
    result = _tool("add_traces")(str(pcb), [{"start": [2, 2], "end": [6, 2], "net": "GND"}], check_copper=False)
    assert result["status"] == "incomplete" and result["copper_check"]["status"] == "not_checked", result


@pytest.mark.parametrize("refs", [["NOPE", "ALSONOPE"], ["R*", "NOPE"], ["X*"]])
def test_reference_texts_of_unknown_names_are_refused_by_name(pcb, refs) -> None:
    before = pcb.read_bytes()
    result = _tool("move_reference_designators_to_layer")(str(pcb), refs, "F.Fab")
    assert result["status"] == "error" and result["code"] == "unknown_reference", result
    assert all(r in result["reason"] for r in refs if r != "R*")
    assert pcb.read_bytes() == before


@pytest.mark.parametrize("layer", ["Edge.Cuts", "F.Cu", "F.Mask", "F.Fabb", "F.CrtYd", "User.9"])
def test_a_layer_that_is_no_place_for_a_reference_is_refused(pcb, layer) -> None:
    before = pcb.read_bytes()
    result = _tool("move_reference_designators_to_layer")(str(pcb), ["*"], layer)
    assert result["status"] == "error" and result["code"] == "unfit_layer", result
    assert pcb.read_bytes() == before


def test_a_text_on_a_side_its_mirroring_does_not_fit_is_named(pcb) -> None:
    result = _tool("move_reference_designators_to_layer")(str(pcb), ["R1"], "B.SilkS")
    assert result["status"] == "incomplete" and result["mirroring_does_not_fit"] == ["R1"], result
    assert _tool("move_reference_designators_to_layer")(str(pcb), ["R1"], "F.Fab")["status"] == "ok"


# every tool of toolsets/placement.py that takes references, with one known name and one unknown one: the call, and
# (status, the field of the answer that names the unknown one)
ONE_UNKNOWN = {
    "place_footprints": (lambda f, p: f(p, [{"reference": "D1", "x": 19.0, "y": 5.0}, {"reference": "NOPE", "x": 1, "y": 1}]),
                         "partial", "errors"),
    "move_reference_designators_to_layer": (lambda f, p: f(p, ["R1", "NOPE"], "F.Fab"), "error", "reason"),
    "lock_footprints": (lambda f, p: f(p, ["R1", "NOPE"]), "error", "reason"),
    "propose_autoplacement": (lambda f, p: f(p, ["R1", "NOPE"]), "error", "reason"),
    "propose_decoupling_placement": (lambda f, p: f(p, ["R1", "NOPE"]), "error", "reason"),
    "propose_passive_placement": (lambda f, p: f(p, ["R1", "NOPE"]), "nothing_to_do", "not_moved"),
    "propose_reference_text_placement": (lambda f, p: f(p, ["R1", "NOPE"]), "proposed", "not_placed"),
    "propose_testpoint_placement": (lambda f, p: f(p, ["R1", "NOPE"]), "nothing_to_do", "refused"),
    "score_part_rotations": (lambda f, p: f(p, ["R1", "NOPE"]), "incomplete", "unknown_names"),
    "render_board_placement": (lambda f, p: f(p, p + "-pictures", parts=["R1", "NOPE"]), "incomplete", "reason"),
}


def test_the_table_holds_every_placement_tool_that_takes_references() -> None:
    mcp = MCPServer("test")
    placement.build(mcp)
    taking = {t.name for t in mcp._tool_manager.list_tools()
              if {"refs", "specs", "capacitors", "passives", "testpoints", "parts"} & set(t.parameters["properties"])}
    # propose_connector_pin_labels needs a schematic and has its own row below
    assert taking == set(ONE_UNKNOWN) | {"propose_connector_pin_labels"}


@pytest.mark.parametrize("name", sorted(ONE_UNKNOWN))
def test_one_unknown_reference_is_named(pcb, name) -> None:
    call, status, field = ONE_UNKNOWN[name]
    result = call(_tool(name), str(pcb))
    assert result["status"] == status and "NOPE" in repr(result[field]), result


def test_connector_pin_labels_names_one_unknown_reference(tmp_path, given) -> None:
    pcb = labels._board(tmp_path, "one", [labels._header()])
    given(labels._sch())
    result = labels._propose(pcb, ["J9", "NOPE"])
    assert "NOPE" in repr(result["refused"]), result


def _with_footprint(pcb: Path, *items: str) -> None:
    root = write_layer.load(pcb)
    root.append(parse_string(
        '(footprint "Test:G1" (layer "F.Cu") (at 140 80) (uuid "00000000-0000-4000-8000-000000000010") '
        '(property "Reference" "G1" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15)))) '
        f'{" ".join(items)})'))
    write_layer.save(root, pcb)


def test_moving_a_footprint_without_copper_is_ok(pcb) -> None:
    _with_footprint(pcb, '(fp_line (start -1 0) (end 1 0) (stroke (width 0.1) (type default)) (layer "F.SilkS"))')
    result = _tool("place_footprints")(str(pcb), [{"reference": "G1", "x": 20, "y": 3}])
    assert result["status"] == "ok" and result["copper_check"]["status"] == "complete", result


def test_the_copper_zone_of_a_moved_footprint_needs_a_refill(pcb) -> None:
    ring = "(pts (xy 139 79) (xy 141 79) (xy 141 81) (xy 139 81))"  # a footprint zone is stored in page mm
    _with_footprint(pcb, '(zone (net 3) (net_name "GND") (layer "F.Cu") (uuid "00000000-0000-4000-8000-000000000011") '
                         '(hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.25) (fill yes) '
                         f'(polygon {ring}) (filled_polygon (layer "F.Cu") {ring}))')
    result = _full("place_footprints")(str(pcb), [{"reference": "G1", "x": 20, "y": 3}])
    assert result["status"] == "incomplete", result
    assert [z["references"] for z in result["zone_refill"]] == [["G1"]], result


@pytest.mark.parametrize("corner, named", [((158, 79), False), ((140.5, 79.5), True)])
def test_a_zone_without_fill_is_never_ok_and_is_named_where_it_reaches(pcb, corner, named) -> None:
    x, y = corner
    root = write_layer.load(pcb)
    root.append(parse_string(
        '(zone (net 3) (net_name "GND") (layer "F.Cu") (uuid "00000000-0000-4000-8000-000000000012") (hatch edge 0.5) '
        f'(connect_pads (clearance 0.2)) (min_thickness 0.25) (fill yes) (polygon (pts (xy {x} {y}) (xy {x + 2} {y}) '
        f'(xy {x + 2} {y + 2}) (xy {x} {y + 2}))))'))
    write_layer.save(root, pcb)
    result = _full("place_footprints")(str(pcb), [FREE])  # R1 to page (141, 80.5)
    assert result["status"] == "incomplete" and bool(result["zone_refill"]) == named, result


def _resistor(ref: str, x: float, y: float, n: int, pad_ids: int | None = None) -> str:
    ids = n if pad_ids is None else pad_ids
    pads = " ".join(f'(pad "{p}" smd rect (at {dx} 0) (size 1 1) (layers "F.Cu") (net {net} "{name}") (uuid "00000000-0000-4000-8000-{ids + p:012d}"))'
                    for p, dx, net, name in ((1, -1, 1, "VCC"), (2, 1, 3, "GND")))
    return (f'(footprint "Test:R" (layer "F.Cu") (at {x} {y}) (uuid "00000000-0000-4000-8000-{n:012d}") '
            f'(property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15)))) {pads})')


def test_a_short_between_two_footprints_of_one_reference_is_named(pcb) -> None:
    root = write_layer.load(pcb)
    for text in (_resistor("R7", 141, 80, 100), _resistor("R7", 155, 80, 200)):
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    result = _full("place_footprints")(str(pcb), [{"reference": "R7", "x": 21.0, "y": 2.5}])  # the first onto the second, mirrored nets
    assert result["status"] == "incomplete" and result["copper_hits"], result


def test_a_second_part_from_the_same_library_file_is_still_checked(pcb, tmp_path) -> None:
    """The check still runs after a second footprint of one library file is added."""
    library = tmp_path / "part.kicad_mod"
    write_layer.save(parse_string(
        '(footprint "PART" (version 20241229) (generator "test") (layer "F.Cu") '
        '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (uuid "00000000-0000-4000-8000-000000000300")))'), library)
    place = _tool("place_footprints")
    for ref, x in (("P1", 20.0), ("P2", 23.0)):
        result = place(str(pcb), [{"reference": ref, "library_id": str(library), "x": x, "y": 3.0}])
        assert result["copper_check"]["status"] == "complete" and result["status"] == "ok", result


def _append(pcb: Path, *texts: str) -> None:
    root = write_layer.load(pcb)
    for text in texts:
        root.append(parse_string(text))
    write_layer.save(root, pcb)


def test_shared_pad_uuids_hide_no_new_short(pcb) -> None:
    """P1 stands on the GND track already; P2, whose pads carry the same uuids, is moved onto it in the same call."""
    _append(pcb, _resistor("P1", 146, 93.5, 100, 500), _resistor("P2", 155, 80, 200, 500))
    result = _full("place_footprints")(str(pcb), [{"reference": "P1", "x": 10.0, "y": 16.0}, {"reference": "P2", "x": 15.0, "y": 16.0}])
    assert set(result["copper_hits"] or {}) == {"P2"}, result


def test_a_fault_made_worse_is_named(pcb) -> None:
    place = _tool("place_footprints")
    place(str(pcb), [{"reference": "R1", "x": 13.0, "y": 15.125}])  # 0.1 mm from the GND track
    worse = place(str(pcb), [{"reference": "R1", "x": 13.0, "y": 15.175}])  # 0.05 mm
    assert worse["status"] == "incomplete" and worse["copper_counts"]["clearance_faults"] == 2, worse


def test_a_lost_connection_between_footprints_of_one_reference_is_named(pcb) -> None:
    _append(pcb, _resistor("R7", 141, 80, 100), _resistor("R7", 141.5, 80, 200))
    result = _full("place_footprints")(str(pcb), [{"reference": "R7", "x": 15.0, "y": 2.5}])
    assert result["lost_connections"] and result["lost_connections"][0]["reference"] == "R7", result


def test_a_netless_track_on_pads_is_not_called_a_short(pcb) -> None:
    result = _full("add_traces")(str(pcb), [{"start": [5.0, 8.73], "end": [11.5, 8.0], "layer": "F.Cu"}])
    assert result["status"] == "incomplete" and result["copper_counts"]["shorts"] == 0, result
    assert result["copper_counts"]["not_judged"] and "without a net" in result["copper_summary"], result
    assert {h["finding"] for rows in result["copper_hits"].values() for h in rows} == {"not_judged"}, result


def test_a_pair_of_two_new_tracks_is_counted_once(pcb) -> None:
    result = _tool("add_traces")(str(pcb), [{"start": [2, 2], "end": [6, 2], "net": "GND"},
                                           {"start": [4, 1], "end": [4, 3], "net": "VCC"}])
    assert result["copper_counts"]["shorts"] == 1, result


def test_the_rows_are_cut_and_detail_lists_them(pcb, monkeypatch) -> None:
    monkeypatch.setattr(decoupling_copper, "ROW_CAP", 1)
    specs = [{"start": [2, 2], "end": [6, 2], "net": "GND"}, {"start": [4, 1], "end": [4, 3], "net": "VCC"},
             {"start": [3, 1], "end": [3, 3], "net": "VCC"}]
    start = shutil.copy(pcb, pcb.with_suffix(".start"))
    cut = _tool("add_traces")(str(pcb), specs)
    assert len(cut["copper_shorts"]) == 1 and cut["copper_shorts_count"] == 2 and cut["copper_shorts_truncated"], cut
    assert {"new_item", "net", "item", "item_net", "item_id"} == set(cut["copper_shorts"][0]), cut
    shutil.copy(start, pcb)  # the board the first call saw
    full = _tool("add_traces")(str(pcb), specs, detail=True)
    assert len(full["copper_shorts"]) == 2 and "copper_full_lists" not in full, full
    assert full["copper_check"]["skip_with"] == "check_copper=false", full


def test_a_flipped_part_is_still_matched(pcb) -> None:
    result = _full("place_footprints")(str(pcb), [{"reference": "R1", "x": 5.0, "y": 3.0, "side": "back"}])
    assert result["copper_check"]["status"] == "complete" and result["lost_connections"][0]["reference"] == "R1", result


@pytest.mark.parametrize("name", ["footprint", "segment"])
def test_items_that_are_not_where_they_were_are_not_checked(pcb, name) -> None:
    """The premise of matching by place: two readings whose items stand in another order answer nothing."""
    before, after = write_layer.load(pcb), write_layer.load(pcb)
    nodes = list(after.children)
    first, second = [i for i, c in enumerate(nodes) if not c.is_atom and c.name == name][:2]
    nodes[first], nodes[second] = nodes[second], nodes[first]
    after.children = nodes
    out = decoupling_copper.report(pcb, before, after, {"R1"})
    assert out["copper_check"]["status"] == "not_checked" and out["copper_hits"] is None, out


def test_a_pair_through_a_hole_is_one_record_that_says_both(pcb) -> None:
    """A track over the through-hole J1 pad 1: one short, and it touches the hole, which KiCad lists as a second finding."""
    result = _full("add_traces")(str(pcb), [{"start": [3.0, 8.73], "end": [7.0, 8.73], "layer": "F.Cu", "net": "GND"}])
    [record] = [h for rows in result["copper_hits"].values() for h in rows if h.get("owner") == "J1 pad 1"]
    assert record["finding"] == "short" and record["touches"] and record["touches_hole"], record
    counts = result["copper_counts"]
    assert counts["shorts"] == 2 and counts["also_touching_a_hole"] == 1 and "also touch a hole" in result["copper_summary"], result  # the pad and the VCC track
    assert "KiCad lists" not in result["copper_summary"] and result["copper_summary"].startswith("New or worse:"), result


def test_a_netless_track_that_only_comes_near_is_a_clearance_fault(pcb) -> None:
    result = _tool("add_traces")(str(pcb), [{"start": [10.775, 7.35], "end": [10.775, 7.6], "layer": "F.Cu"}])  # 0.1 mm from R1 pad 1
    assert result["copper_counts"] == {"shorts": 0, "clearance_faults": 1, "not_judged": 0, "also_touching_a_hole": 0}, result


def _found(*rows: tuple) -> dict:
    def side(place, kind, net):
        return {"uuid": place, "kind": kind, "net": net, "owner": None}

    return {"summary": {}, "rule_dependent": [], "violations": [
        {"layer": layer, "distance_mm": distance, "required_mm": 0.2,
         "changed": side("track 0", "track", "A"), "other": side("track 1", "track", "B")} for layer, distance in rows]}


def test_a_pair_is_left_out_only_when_every_row_was_there_before(monkeypatch) -> None:
    before = _found(("F.Cu", 0.1), ("B.Cu", 0.1))
    monkeypatch.setattr(decoupling_copper, "_check", lambda *a: before)
    uuids = {"track 0": "a", "track 1": "b"}

    def new(found):
        return decoupling_copper._new_hits(None, None, found, set(), {"track 0"}, uuids)[1]

    assert new(_found(("F.Cu", 0.1), ("B.Cu", 0.1)))["clearance_faults"] == 0
    assert new(_found(("F.Cu", 0.1), ("B.Cu", 0.05)))["clearance_faults"] == 1


def test_a_touch_measured_only_by_a_pads_box_is_not_judged() -> None:
    pad, track = {"kind": "pad", "net": "A"}, {"kind": "track", "net": "B"}
    row = {"layer": "F.Cu", "distance_mm": -0.1}
    assert decoupling_copper._finding(pad, track, [(row, True)]) == "not_judged"
    assert decoupling_copper._finding(pad, track, [(row, False)]) == "short"


# issue 929: the switched-off check is said first, the checked answer is short

VIA = ('(via (at 148 93.5) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 3) '
       '(uuid "00000000-0000-4000-8000-000000000003"))')  # under R1 pad 1 at ON_GND


def test_without_the_check_the_answer_says_so_first_and_counts_what_lies_under_the_pads(pcb) -> None:
    _append(pcb, VIA)
    result = _tool("place_footprints")(str(pcb), [ON_GND], check_copper=False)
    assert next(iter(result)) == "copper_summary" and result["copper_summary"].startswith("Copper was NOT checked"), result
    assert result["tracks_and_vias_under_moved_pads"] == {"tracks": 1, "vias": 1}
    assert "1 track(s) and 1 via(s) lie under the pads" in result["copper_summary"]
    assert result["status"] == "incomplete" and "copper_shorts" not in result


def test_without_the_check_a_free_place_names_no_count_and_an_unread_one_says_so(pcb, monkeypatch) -> None:
    result = _tool("place_footprints")(str(pcb), [FREE], check_copper=False)
    assert "under" not in result["copper_summary"] and "tracks_and_vias_under_moved_pads" not in result, result

    def unreadable(*args):
        raise ValueError("no such thing")

    monkeypatch.setattr(changed_copper, "_read_items", unreadable)
    result = _tool("place_footprints")(str(pcb), [ON_GND], check_copper=False)
    assert "could not be counted (no such thing)" in result["copper_summary"], result


def test_the_checked_answer_leads_with_the_shorts_and_keeps_the_full_lists_in_a_file(pcb) -> None:
    _append(pcb, VIA)
    start = shutil.copy(pcb, pcb.with_suffix(".start"))
    short = _tool("place_footprints")(str(pcb), [ON_GND])
    assert next(iter(short)) == "copper_shorts", list(short)
    assert {"reference": "R1", "pad": "1", "net": "VCC", "item": "via", "item_net": "GND",
            "item_id": "00000000-0000-4000-8000-000000000003"} in short["copper_shorts"]
    assert short["copper_shorts_count"] == short["copper_counts"]["shorts"] and short["lost_connections_count"] == 1
    assert not {"copper_hits", "lost_connections", "zone_refill"} & set(short), list(short)
    kept = json.loads(Path(short["copper_full_lists"]["path"]).read_text(encoding="utf-8"))
    shutil.copy(start, pcb)  # the board the first call saw
    full = _tool("place_footprints")(str(pcb), [ON_GND], detail=True)
    for key in ("copper_hits", "lost_connections", "zone_refill", "copper_check"):
        assert kept[key] == full[key], key
    assert "copper_full_lists" not in full and full["copper_hits"]["R1"]


def test_the_short_answer_stays_long_when_there_is_no_file_for_the_lists(pcb, monkeypatch) -> None:
    monkeypatch.setenv(output_detail.ENV_VAR, "relative")
    result = _tool("place_footprints")(str(pcb), [ON_GND])
    assert result["copper_hits"]["R1"] and result["lost_connections"] and "error" in result["copper_full_lists"], result
    assert "detail=true" not in result["copper_full_lists"]["error"], result  # a repeat would find nothing
    assert output_detail.ENV_VAR in result["copper_full_lists"]["error"], result  # why there is no file


def test_a_proposal_keeps_its_full_copper_lists_outside_the_project(pcb) -> None:
    before = sorted(pcb.parent.rglob("*"))
    proposed = _tool("propose_autoplacement")(str(pcb), ["R1"])
    kept = Path(proposed["copper_full_lists"]["path"])
    assert not kept.is_relative_to(pcb.parent) and json.loads(kept.read_text(encoding="utf-8"))["lost_connections"]
    assert sorted(pcb.parent.rglob("*")) == before


def test_following_the_advice_of_a_skipped_check_names_the_short(pcb) -> None:
    _append(pcb, VIA)
    place = _tool("place_footprints")
    said = place(str(pcb), [ON_GND], check_copper=False)["copper_summary"]
    assert "after a written move, first move the parts away again" in said, said
    place(str(pcb), [FREE], check_copper=False)  # back
    again = place(str(pcb), [ON_GND])
    assert "00000000-0000-4000-8000-000000000003" in [s.get("item_id") for s in again["copper_shorts"]], again


def test_a_lost_connection_alone_makes_the_short_answer_incomplete(pcb) -> None:
    result = _tool("place_footprints")(str(pcb), [FREE])
    assert not any(result["copper_counts"].values()) and result["zone_refill_count"] == 0, result
    assert result["status"] == "incomplete" and result["lost_connections_count"] == 1, result
    assert "copper_full_lists.path" in result["copper_summary"], result


def test_a_zone_refill_alone_makes_the_short_answer_incomplete(pcb) -> None:
    ring = "(pts (xy 139 79) (xy 141 79) (xy 141 81) (xy 139 81))"
    _with_footprint(pcb, '(zone (net 3) (net_name "GND") (layer "F.Cu") (uuid "00000000-0000-4000-8000-000000000011") '
                         '(hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.25) (fill yes) '
                         f'(polygon {ring}) (filled_polygon (layer "F.Cu") {ring}))')
    result = _tool("place_footprints")(str(pcb), [{"reference": "G1", "x": 20, "y": 3}])
    assert not any(result["copper_counts"].values()) and result["lost_connections_count"] == 0, result
    assert result["status"] == "incomplete" and result["zone_refill_count"] == 1, result


def test_the_short_answer_names_no_field_it_lacks_and_no_made_up_id(pcb) -> None:
    result = _tool("add_traces")(str(pcb), [{"start": [3.0, 8.73], "end": [7.0, 8.73], "layer": "F.Cu", "net": "GND"}])
    assert "(touches_hole in the full lists)" in result["copper_summary"], result
    assert str(output_detail.KEPT_FILES) in result["copper_full_lists"]["holds"], result
    assert not any(str(row.get("item_id", "")).startswith("no-uuid-") for row in result["copper_shorts"]), result
    assert any("item_id" not in row for row in result["copper_shorts"]), result  # J1's pads carry no uuid
