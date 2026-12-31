"""Ticket 876: three places read a board the way the shared reader does (positions, copper layers, outline)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import schematic_import as si
from boardproof import board_frame, raw_geometry, track_edit, write_layer
from boardproof.board_view import read_board_view
from boardproof.ipc import adapter
from boardproof.toolsets import placement, routing, verification

PIC = ("pic_programmer", "pic_programmer.kicad_pcb")
MIXER = ("multichannel", "multichannel_mixer-unrouted.kicad_pcb")
ECC = ("ecc83", "ecc83-pp.kicad_pcb")  # one rectangle, away from the page origin
NFC = ("royalblue54L_feather", "nfc_antenna/RoyalBlue54L-NFC-Antenna/RoyalBlue54L-NFC-Antenna.kicad_pcb")


def _state(board: Path, *include: str) -> dict:
    return adapter.FileBackend(pcb_path=board).board_state(include=list(include), limit=None)


def _without_table(board: Path) -> Path:
    root = write_layer.load(board)
    root.children.remove(root.find("layers"))
    write_layer.save(root, board)
    return board


def test_file_positions_are_page_coordinates_and_say_so(kicad_demo):
    out = _state(kicad_demo(PIC[0]) / PIC[1], "footprints")
    c1 = next(r for r in out["footprints"]["items"] if r["reference"] == "C1")
    assert c1["at_page_mm"] == [110.49, 78.867]
    assert out["status"] == "ok"
    assert out["frame"] == "page"
    assert out["origin_mm"] == [pytest.approx(110.49 - 36.83), pytest.approx(78.867 - 38.227)]


def test_file_copper_layer_count_is_that_of_the_copper_stack(kicad_demo):
    out = _state(kicad_demo(MIXER[0]) / MIXER[1], "stackup")
    assert out["status"] == "ok"
    assert out["stackup"]["copper_layer_count"] == 2


def test_file_copper_layer_count_without_a_table_is_incomplete(kicad_demo):
    out = _state(_without_table(kicad_demo(PIC[0]) / PIC[1]), "stackup")
    assert out["status"] == "incomplete"
    assert "layer table" in out["reason"]
    assert out["stackup"]["copper_layer_count"] is None


def _propose(board: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict, list[int]]:
    seen: list[int] = []

    def fake(path, **kwargs):
        seen.append(kwargs["layer_count"])
        return {"status": "stubbed"}

    monkeypatch.setattr(routing, "_propose_with_kicad_routing_tools", fake)
    server = MCPServer("test")
    routing.build(server)
    tool = server._tool_manager.get_tool("propose_route_with_retry")
    return tool.fn(pcb_path=str(board), backend="kicad_routing_tools", acknowledge_unmodeled_zone_risk=True), seen


def test_the_router_profile_gets_the_layer_count_of_the_copper_stack(kicad_demo, monkeypatch):
    project = kicad_demo(MIXER[0])
    shutil.copy(project / "multichannel_mixer.kicad_pro", project / "multichannel_mixer-unrouted.kicad_pro")
    out, seen = _propose(project / MIXER[1], monkeypatch)
    assert seen == [2], out


def test_the_router_refuses_a_board_without_a_layer_table_by_name(kicad_demo, monkeypatch):
    out, seen = _propose(_without_table(kicad_demo(PIC[0]) / PIC[1]), monkeypatch)
    assert seen == []
    assert "layer table" in json.dumps(out)


def test_the_import_outline_box_includes_a_footprints_edge(kicad_demo):
    board = kicad_demo(NFC[0]) / NFC[1]
    box, problems = si._staging_outline(read_board_view(board))
    assert problems == []
    assert box[1] == pytest.approx(66.561, abs=0.001)


@pytest.mark.parametrize("declared", [False, True])
def test_a_proposal_names_what_keeps_the_outline_box_unproven(kicad_demo, declared):
    project = kicad_demo(PIC[0])
    root = write_layer.load(project / PIC[1])
    root.children.append(write_layer.parse_string('(gr_text "note" (at 1 1) (layer "Edge.Cuts"))'))
    write_layer.save(root, project / PIC[1])
    out = si.propose_schematic_import(project / PIC[1], output_dir=project.parent / "out",
                                      staging_origin=(500.0, 50.0) if declared else None)
    staging = out["staging"]
    if declared:
        assert "outline_unproven" not in staging
    else:
        assert any("gr_text" in p for p in staging["outline_unproven"])
        assert "outline_note" in staging


def test_the_placement_hints_give_page_positions_and_say_so(kicad_demo):
    board = kicad_demo(PIC[0]) / PIC[1]
    root = write_layer.load(board)
    at = {raw_geometry.reference_of(n): raw_geometry.at_of(n, "footprint")[:2] for n in root.children if n.name == "footprint"}
    nets = raw_geometry.net_table(root)
    pair = sorted({raw_geometry.net_name(p, nets) for n in root.children if n.name == "footprint"
                   for p in n.children if not p.is_atom and p.name == "pad"} - {""})[:2]
    log = f"[1/1] Routing {pair[0]} (id=3)\n  Blocking obstacles: {pair[1]}(3 pad)\n"
    out = routing.suggest_placement_fixes_for_congestion(board, log, proximity_mm=1000.0)
    assert out["frame"] == "page"
    assert out["suggestions"], out
    for row in (out["suggestions"][0]["near_footprint_on_failing_net"], out["suggestions"][0]["candidate_to_move"]):
        assert row["at_page_mm"] == pytest.approx(at[row["ref"]], abs=0.001)
        assert row["at_local_mm"] == pytest.approx([at[row["ref"]][i] - out["origin_mm"][i] for i in (0, 1)], abs=0.001)


_UNEXACT_EDGES = [
    '(gr_curve (pts (xy 80 60) (xy 0 60) (xy 0 70) (xy 80 70)) (layer "Edge.Cuts"))',
    '(gr_text "note" (at 1 1) (layer "Edge.Cuts"))',
]


def _with_item(board: Path, text: str) -> Path:
    root = write_layer.load(board)
    root.children.append(write_layer.parse_string(text))
    write_layer.save(root, board)
    return board


def _without_at(board: Path, reference: str) -> Path:
    root = write_layer.load(board)
    fp = next(n for n in root.children if n.name == "footprint" and raw_geometry.reference_of(n) == reference)
    fp.children.remove(raw_geometry.child(fp, "at"))
    write_layer.save(root, board)
    return board


@pytest.mark.parametrize("edge", _UNEXACT_EDGES)
def test_an_origin_that_is_not_exact_is_null_and_says_why(kicad_demo, edge):
    out = _state(_with_item(kicad_demo(PIC[0]) / PIC[1], edge), "footprints")
    assert out["origin_mm"] is None
    assert out["origin_problem"]
    c1 = next(r for r in out["footprints"]["items"] if r["reference"] == "C1")
    assert c1["at_page_mm"] == [110.49, 78.867]  # page positions do not depend on the origin


def test_a_footprint_without_a_position_is_named_and_the_rest_is_answered(kicad_demo):
    out = _state(_without_at(kicad_demo(PIC[0]) / PIC[1], "C1"), "footprints", "stackup")
    assert out["status"] == "incomplete"
    assert "C1" in out["reason"]
    c1 = next(r for r in out["footprints"]["items"] if r["reference"] == "C1")
    assert (c1["at_page_mm"], c1["at_local_mm"]) == (None, None)
    assert out["stackup"]["copper_layer_count"] == 2


def test_the_hints_refuse_a_position_counted_from_an_origin_that_is_not_exact():
    root = write_layer.parse_string(
        '(kicad_pcb (gr_text "n" (at 1 1) (layer "Edge.Cuts")) (footprint "X" (pad "1" smd rect (net "N"))))')
    board = SimpleNamespace(footprints=[SimpleNamespace(uuid="", pads=[], position=(1, 2), reference="R1")])
    with pytest.raises(raw_geometry.RawGeometryError, match="origin"):
        routing._absolute_footprint_positions_by_net(board, root)


@pytest.mark.parametrize("declared", [False, True])
def test_an_outline_that_cannot_be_read_blocks_only_the_default_staging(kicad_demo, declared):
    project = kicad_demo(PIC[0])
    out = si.propose_schematic_import(_without_at(project / PIC[1], "C1"), output_dir=project.parent / "out",
                                      staging_origin=(500.0, 50.0) if declared else None)
    if declared:
        assert out["status"] != "blocked", out.get("reason")
    else:
        assert out["status"] == "blocked"
        assert "staging_origin" in out["reason"] and "C1" in out["reason"]


def _tool(module, name: str):
    server = MCPServer("test")
    module.build(server)
    return server._tool_manager.get_tool(name).fn


def _positions(board: Path) -> dict:
    root = write_layer.load(board)
    return {raw_geometry.reference_of(n): raw_geometry.at_of(n, "footprint") for n in root.children if n.name == "footprint"}


def _without_outline(board: Path) -> Path:
    root = write_layer.load(board)
    for node in [n for n in root.children if n.name.startswith("gr_")]:
        layer = raw_geometry.child(node, "layer")
        if layer is not None and str(layer.values[0]) == "Edge.Cuts":
            root.children.remove(node)
    write_layer.save(root, board)
    return board


@pytest.mark.parametrize("outline", [True, False])
def test_the_local_position_of_a_row_put_into_place_footprints_moves_nothing(kicad_demo, outline):
    board = kicad_demo(ECC[0]) / ECC[1]
    if not outline:
        _without_outline(board)
    out = _state(board, "footprints")
    assert out["origin_mm"] == ([pytest.approx(121.285), pytest.approx(90.17)] if outline else [0.0, 0.0])
    rows = [r for r in out["footprints"]["items"] if not r["locked"]]
    assert rows and all("x_mm" not in r and "y_mm" not in r for r in rows)
    before = _positions(board)
    specs = [{"reference": r["reference"], "x": r["at_local_mm"][0], "y": r["at_local_mm"][1]} for r in rows]
    done = _tool(placement, "place_footprints")(pcb_path=str(board), specs=specs)
    assert done.get("moved_count") == len(rows), done
    assert _positions(board) == before


def test_without_a_proven_origin_there_is_no_local_position_and_the_reason_is_given(kicad_demo):
    board = _with_item(kicad_demo(PIC[0]) / PIC[1], _UNEXACT_EDGES[0])
    out = _state(board, "footprints")
    assert out["origin_problem"]
    assert all(r["at_local_mm"] is None and r["at_page_mm"] for r in out["footprints"]["items"])
    before = board.read_bytes()
    done = _tool(placement, "place_footprints")(pcb_path=str(board), specs=[{"reference": "C1", "x": 36.83, "y": 38.227}])
    assert done["status"] == "error", done
    assert board.read_bytes() == before


@pytest.mark.parametrize("name, args", [
    ("pcb_check_placement", {}),
    ("pcb_check_collisions", {}),
    ("pcb_validate_proposed_placements", {"placements": {"C1": [36.83, 38.227, 0]}}),
])
@pytest.mark.parametrize("exact", [True, False])
def test_the_answers_with_a_location_name_its_frame(kicad_demo, name, args, exact):
    board = kicad_demo(PIC[0]) / PIC[1]
    if not exact:
        _with_item(board, _UNEXACT_EDGES[1])
    out = _tool(verification, name)(pcb_path=str(board), **args)
    if exact:
        assert out["frame"].startswith("board-local"), out
        assert out["origin_mm"] == [pytest.approx(73.66), pytest.approx(40.64)]
    else:
        assert out["frame"] == board_frame.UNKNOWN and out["origin_mm"] is None and out["origin_problem"]


@pytest.mark.parametrize("name", ["pcb_check_placement", "pcb_check_collisions"])
def test_the_short_answer_of_a_long_check_keeps_the_frame_at_the_top(kicad_demo, name):
    board = kicad_demo(PIC[0]) / PIC[1]
    root = write_layer.load(board)
    for node in [n for n in root.children if n.name == "footprint"]:  # everything on one spot: far more findings than fit
        at = raw_geometry.child(node, "at")
        write_layer.set_number(at, 0, 110.0)
        write_layer.set_number(at, 1, 80.0)
    write_layer.save(root, board)
    _with_item(board, _UNEXACT_EDGES[1])
    out = _tool(verification, name)(pcb_path=str(board))
    assert "full_lists" in out, sorted(out)
    assert out["frame"] and "origin_mm" in out and out["origin_problem"]
    assert not {"frame", "origin_mm", "origin_problem"} & set(out.get("of_the_file", {}))


def _five_answers(board: Path) -> dict:
    log = "[1/1] Routing GND (id=3)\n  Blocking obstacles: VCC(3 pad)\n"
    return {
        "state": _state(board, "footprints"),
        "diagnose": routing.suggest_placement_fixes_for_congestion(board, log, proximity_mm=1000.0),
        **{name: _tool(verification, name)(pcb_path=str(board), **args) for name, args in (
            ("pcb_check_placement", {}), ("pcb_check_collisions", {}),
            ("pcb_validate_proposed_placements", {"placements": {"C1": [36.83, 38.227, 0]}}))},
    }


@pytest.mark.parametrize("edge", _UNEXACT_EDGES)
def test_every_answer_of_an_unproven_board_claims_nothing_about_the_frame(kicad_demo, edge):
    board = _with_item(kicad_demo(PIC[0]) / PIC[1], edge)
    for name, out in _five_answers(board).items():
        fields = {k: out.get(k) for k in ("frame", "origin_mm", "origin_problem")}
        assert fields["origin_problem"], name
        assert fields == {"frame": board_frame.UNKNOWN, "origin_mm": None, "origin_problem": fields["origin_problem"]}, name


TINY = ("tiny_tapeout", "tinytapeout-demo.kicad_pcb")


@pytest.mark.parametrize("which", ["nfc", "tinytapeout", "text", "curve"])
def test_the_track_tools_give_the_origin_that_add_traces_applies(kicad_demo, which):
    demo, name = {"nfc": NFC, "tinytapeout": TINY}.get(which, PIC)
    board = kicad_demo(demo) / name
    if which in ("text", "curve"):
        _with_item(board, _UNEXACT_EDGES[1 if which == "text" else 0])
    framed = track_edit.frame(board)
    assert framed["frame"] == "page"
    start, end = [150.0, 80.0], [151.0, 80.0]  # the page points asked for
    before = board.read_bytes()
    add = _tool(routing, "add_traces")
    if which == "curve":
        assert framed["origin_mm"] is None and "disagree" in framed["origin_problem"], framed
        done = add(pcb_path=str(board), specs=[{"start": start, "end": end}])
        assert done["status"] == "error" and board.read_bytes() == before, done
        return
    origin = framed["origin_mm"]
    assert origin is not None and "origin_problem" not in framed, framed
    local = [[round(p[i] - origin[i], 6) for i in (0, 1)] for p in (start, end)]
    done = add(pcb_path=str(board), specs=[{"start": local[0], "end": local[1]}])
    assert done.get("added") == 1, done
    ends = [[[float(v) for v in raw_geometry.child(n, tag).values] for tag in ("start", "end")]
            for n in write_layer.load(board).children if n.name == "segment"]
    assert [start, end] in ends


def test_the_track_tools_text_claims_no_more_than_what_add_traces_applies():
    assert "the origin that add_traces applies" in track_edit.FRAME_SENTENCE
    # add_traces also refuses for a lock file or a bad spec, and the origin is given then
    assert "where add_traces refuses the board's outline or layer table, or the board cannot be read" in track_edit.FRAME_SENTENCE
    assert "no Edge.Cuts outline" not in track_edit.FRAME_SENTENCE
