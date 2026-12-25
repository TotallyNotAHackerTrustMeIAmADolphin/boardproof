"""A layer table whose copper rows KiCad takes for other layers than their names say is refused by every reader of the table
(issue 663): ``raw_geometry.board_copper_layers`` asks ``copper_stack`` (issue 658, checked against ``pcbnew`` in
``test_renamed_copper_rows.py``). The board has four copper layers and B.Cu is called "Bottom", in the table and on every item."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import (
    board_outline, copper_shorts, courtyard_rewrite, drc_labels, fab_assembly, footprint_courtyard, footprint_library_diff, footprint_library_update,
    footprint_silk, input_prep, pad_vias, raw_geometry, redundant_copper, schematic_import, track_edit, verify_board, write_layer,
)  # fmt: skip
from boardproof.toolsets import placement as placement_toolset
from boardproof.toolsets import routing as routing_toolset
from boardproof.toolsets import verification as verification_toolset
from tests import test_copper_path_check as paths
from tests import test_import_net_rename as rename

REFUSED = "'Bottom' that KiCad takes for B.Cu"
_TRACK = '(segment (start {}) (end {}) (width 0.4) (layer "B.Cu") (net {}) (uuid "00000000-0000-4000-8000-{:012d}"))'
CROSSING = (_TRACK.format("108 85", "116 85", 1, 101), _TRACK.format("112 84", "112 88", 3, 102))  # VCC over GND


def _board(tmp_path: Path, *, rename: bool = True, user: str = "") -> Path:
    tmp_path.mkdir(exist_ok=True)
    pcb = paths.build(tmp_path, paths.WHOLE, inner_layers=True, extra=CROSSING)
    root = write_layer.load(pcb)
    stack = [root]
    while rename and stack:
        node = stack.pop()
        for i, child in enumerate(node.children):
            if not child.is_atom:
                stack.append(child)
            elif child.value == "B.Cu":
                node.children[i] = write_layer.string("Bottom")
    if user:
        row = next(r for r in root.find("layers").children if r.values[0] == "B.Cu")
        row.children[2:] = [write_layer.string(user)]
    write_layer.save(root, pcb)
    return pcb


def _tool(toolset, name: str):
    server = MCPServer("test")
    toolset.build(server)
    fn = {t.name: t.fn for t in server._tool_manager.list_tools()}[name]
    return lambda pcb, _out, **kw: fn(str(pcb), **kw)


HOLE = {"x": 165, "y": 65, "keepout_radius_mm": 3.6, "reference": "H1"}
WINDOW = {"net": "VCC", "layer": "B.Cu", "expected": 1, "x_min": 100, "y_min": 70, "x_max": 140, "y_max": 110}
CALLS = {  # each has a read of the table of its own, or one that ends in another result form
    "outline": lambda pcb, out: board_outline.propose_board_outline(pcb, {"x": 100, "y": 60, "width": 70, "height": 60}, [HOLE], output_dir=out),
    "track_edit": lambda pcb, out: track_edit.propose_track_window_clear(pcb, [WINDOW], out),
    "flip": lambda pcb, out: _tool(placement_toolset, "place_footprints")(pcb, out, specs=[{"reference": "C1", "x": 0, "y": 0, "side": "back"}]),
    "snap": lambda pcb, out: _tool(placement_toolset, "snap_footprints_to_grid")(pcb, out, refs=["C1"], grid_mm=0.5),
    "input_preparation": lambda pcb, out: input_prep.propose_input_preparation(pcb, out),
    "footprint_silk": lambda pcb, _out: footprint_silk.check_path(pcb),
    "board_courtyards": lambda pcb, _out: footprint_courtyard.list_board(pcb),
    "courtyard_rewrite": lambda pcb, out: courtyard_rewrite.propose_courtyard_rewrite(pcb, ["X"], output_dir=out),
    "library_diff": lambda pcb, _out: footprint_library_diff.compare_board(pcb),
    "remove_graphic_items": lambda pcb, out: _tool(placement_toolset, "propose_remove_graphic_items")(pcb, out, filters=[{"layer": "B.Cu"}]),
    "add_traces": lambda pcb, out: _tool(routing_toolset, "add_traces")(pcb, out, specs=[{"start": [1, 1], "end": [2, 1], "layer": "B.Cu", "net": "GND"}]),
    "freerouting": lambda pcb, out: _tool(routing_toolset, "propose_route_with_freerouting")(pcb, out),
    "route_with_retry": lambda pcb, out: _tool(routing_toolset, "propose_route_with_retry")(pcb, out, acknowledge_unmodeled_zone_risk=True),
    "library_update": lambda pcb, out: footprint_library_update.propose_library_footprint_update(pcb, "R1", output_dir=out),
    "check_placement": lambda pcb, out: _tool(verification_toolset, "pcb_check_placement")(pcb, out),
    "check_collisions": lambda pcb, out: _tool(verification_toolset, "pcb_check_collisions")(pcb, out),
    "proposed_placements": lambda pcb, out: _tool(verification_toolset, "pcb_validate_proposed_placements")(
        pcb, out, placements={"C1": [0, 0]}),
    "copper_shorts": lambda pcb, _out: copper_shorts.find_copper_shorts(pcb),
    "redundant_copper": lambda pcb, _out: redundant_copper.find_redundant_copper(pcb),
    "vias_in_pads": lambda pcb, _out: pad_vias.check_vias_in_pads(pcb, manufacturer="jlcpcb"),
}


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS)
def test_a_reader_of_the_table_refuses_a_renamed_row_with_the_reason(tmp_path: Path, monkeypatch, call) -> None:
    def no_router(*_args, **_kwargs):
        raise AssertionError("the router was reached")

    monkeypatch.setattr(routing_toolset, "export_dsn_with_kicad", no_router)
    monkeypatch.setattr(routing_toolset, "_propose_with_kicad_routing_tools", no_router)
    pcb = _board(tmp_path)
    before = pcb.read_bytes()
    result = call(pcb, tmp_path / "out")
    assert result["status"] in ("error", "incomplete", "blocked") and result.get("revision_token") is None, result
    assert REFUSED in result["reason"] and "kicad-cli pcb upgrade --force on a copy" in result["reason"], result
    assert pcb.read_bytes() == before and not (tmp_path / "out").exists()


def test_an_import_that_moves_no_copper_is_blocked(tmp_path: Path) -> None:
    """The import reads the side of a footprint by name, for the layer of a new field."""
    pcb = tmp_path / "proj" / f"{rename.NAME}.kicad_pcb"
    rename.copy_fixture(rename.RUNG1 / "project", pcb.parent)
    root = write_layer.load(pcb)
    next(r for r in root.find("layers").children if r.values[0] == "B.Cu").children[0] = write_layer.string("Bottom")
    write_layer.save(root, pcb)
    result = schematic_import.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "blocked" and result["reason"].startswith("the layer table calls") and REFUSED in result["reason"], result


def test_the_positions_of_footprints_are_refused_too() -> None:
    """The side of a footprint and the layers of its pads are read by name, so a footprint on "Bottom" counted as front."""
    root = parse_string('(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "Bottom" signal)))')
    with pytest.raises(raw_geometry.RawGeometryError, match=REFUSED):
        raw_geometry.read_footprints(root)


def test_the_placement_file_and_the_router_text_check_are_refused(tmp_path: Path) -> None:
    pcb = _board(tmp_path)
    with pytest.raises(raw_geometry.RawGeometryError, match=REFUSED):
        fab_assembly.placements(write_layer.load(pcb), set())
    with pytest.raises(raw_geometry.RawGeometryError, match=REFUSED):
        input_prep.check_router_text_moves(pcb)


def test_a_drc_finding_gets_the_label_unknown_with_the_reason(tmp_path: Path) -> None:
    [found], error = drc_labels.label_findings(_board(tmp_path), [{"type": "clearance", "items": []}])
    assert found["labels"][0]["label"] == "unknown" and REFUSED in error


def test_the_usual_names_give_the_same_rows_and_answers(tmp_path: Path) -> None:
    plain, named = _board(tmp_path / "a", rename=False), _board(tmp_path / "b", rename=False, user="Top side down")
    rows = raw_geometry.board_copper_layers(write_layer.load(named))
    assert rows == (("F.Cu", ""), ("In1.Cu", ""), ("In2.Cu", ""), ("B.Cu", "Top side down"))
    assert board_outline._copper_layers(write_layer.load(named)) == [name for name, _user in rows]
    answers = [copper_shorts.find_copper_shorts(pcb, detail=True) for pcb in (plain, named)]
    assert answers[0] == answers[1] and answers[0]["counts_by_kind"] == {"short": 1}
    bare = parse_string("(kicad_pcb)")
    assert raw_geometry.board_copper_layers(bare) is None and board_outline._copper_layers(bare) == ["F.Cu", "B.Cu"]


NOTE = "in the layer table KiCad takes 'Bottom' for B.Cu, so the fill stored under that name may be there"


@pytest.mark.parametrize("stored, noted", [(["Bottom"], True), (["F.Cu"], False), (["Bottom", "F.Cu"], True)])
def test_the_note_on_a_stale_fill_names_only_the_renamed_row(tmp_path: Path, stored: list[str], noted: bool) -> None:
    [zone] = verify_board._read_stored_fill(_board(tmp_path))["zones"]
    zone |= {"filled_layers": stored, "refilled_layers": ["B.Cu"], "missing_layers": ["B.Cu"], "status": "partial", "differences": ["x"]}
    zone.pop("read_wider_mm")  # the ordinary text of a stale fill; the other one is in the test of the whole gate
    for text in (verify_board._stale_finding(zone), verify_board._stored_fill_problem(zone)):
        assert (NOTE in text) is noted and "F.Cu' for" not in text, text


def test_the_note_leaves_out_a_usual_name_on_another_row() -> None:
    """``pcbnew`` 10.0.9 keeps a zone on B.Cu there, although its row is an inner one."""
    root = parse_string('(kicad_pcb (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal)))')
    zone = {"filled_layers": ["B.Cu"], "refilled_layers": ["F.Cu"], "misnamed_layers": raw_geometry.misnamed_copper_rows(root)}
    assert "B.Cu" in zone["misnamed_layers"] and verify_board._table_note(zone) == ""


def test_verify_board_says_that_a_fill_may_lie_under_the_files_own_name(tmp_path: Path) -> None:
    """The verdict is the refill's (issue 605): the file stores the fill on "Bottom" and KiCad fills B.Cu. The texts must not
    say only that B.Cu has no fill."""
    result = verify_board.verify_board(_board(tmp_path), parity="not_applicable", parity_reason="a test board without a schematic")
    fill = result["stored_fill"]
    assert result["verdict"] == "FAIL" and fill["zones"][0]["missing_layers"] == ["B.Cu"]
    for text in (*fill["problems"], *fill["findings"]):
        assert NOTE in text and "kicad-cli pcb upgrade --force on a copy" in text, text
    assert len(fill["problems"]) == len(fill["findings"]) == 1
