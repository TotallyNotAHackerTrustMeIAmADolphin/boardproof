"""Ticket 876: three places read a board the way the shared reader does (positions, copper layers, outline)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import schematic_import as si
from boardproof import raw_geometry, write_layer
from boardproof.board_view import read_board_view
from boardproof.ipc import adapter
from boardproof.toolsets import routing

PIC = ("pic_programmer", "pic_programmer.kicad_pcb")
MIXER = ("multichannel", "multichannel_mixer-unrouted.kicad_pcb")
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
    assert (c1["x_mm"], c1["y_mm"]) == (110.49, 78.867)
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
        assert (row["x_mm"], row["y_mm"]) == pytest.approx(at[row["ref"]], abs=0.001)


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
    assert (c1["x_mm"], c1["y_mm"]) == (110.49, 78.867)  # page positions do not depend on the origin


def test_a_footprint_without_a_position_is_named_and_the_rest_is_answered(kicad_demo):
    out = _state(_without_at(kicad_demo(PIC[0]) / PIC[1], "C1"), "footprints", "stackup")
    assert out["status"] == "incomplete"
    assert "C1" in out["reason"]
    c1 = next(r for r in out["footprints"]["items"] if r["reference"] == "C1")
    assert (c1["x_mm"], c1["y_mm"]) == (None, None)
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
