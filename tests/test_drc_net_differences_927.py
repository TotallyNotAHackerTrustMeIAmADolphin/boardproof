"""A pad or track on a via of another net: the DRC reports say so (issue 927).

KiCad gives the via the net of what touches it, so its DRC lists no short. The boards are built here from
``verify_pass_base`` through the write layer.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from tests._fixture_copy import copy_fixture
from boardproof import checkpoint, changed_copper, decoupling_copper, drc_summary, kicad_cli, net_propagation, via_edit, write_layer
from boardproof.routers import kicad_placer_tools
from boardproof.toolsets import placement, routing, verification

BASE = Path(__file__).parent / "fixtures" / "verify_pass_base" / "verify_pass_base.kicad_pcb"
PAD = (147.5, 85.5)  # R1 pad 1, net VCC (page mm)
VIA = "11111111-0000-4000-8000-000000000001"


def _via(at: tuple[float, float], net: str, uuid: str = VIA) -> str:
    return f'(via (at {at[0]} {at[1]}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "{net}") (uuid "{uuid}"))'


def _board(tmp_path: Path, *items: str) -> Path:
    copy_fixture(BASE.parent, tmp_path / "board")
    pcb = tmp_path / "board" / BASE.name
    if items:
        root = write_layer.load(pcb)
        for item in items:
            root.add(parse_string(item))
        write_layer.save(root, pcb)
    return pcb


def _pad_on_via(tmp_path: Path) -> Path:
    return _board(tmp_path, _via(PAD, "GND"))


def _track_on_via(tmp_path: Path) -> Path:
    end = (PAD[0], 83.0)
    track = (f'(segment (start {PAD[0]} {PAD[1]}) (end {end[0]} {end[1]}) (width 0.2) (layer "F.Cu") (net "VCC") '
             '(uuid "22222222-0000-4000-8000-000000000001"))')
    return _board(tmp_path, track, _via(end, "GND"))


def _tool(module: Any, name: str) -> Any:
    mcp = MCPServer("test")
    module.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}[name]  # type: ignore[attr-defined]


@pytest.mark.parametrize(("build", "toucher"), [(_pad_on_via, "pad"), (_track_on_via, "track")])
def test_pcb_run_drc_names_the_via_and_what_touches_it(tmp_path: Path, build: Any, toucher: str) -> None:
    pcb = build(tmp_path)
    before = pcb.read_bytes()
    result = _tool(verification, "pcb_run_drc")(str(pcb))

    assert not [v for v in result["violations"] if v["type"] == "shorting_items"]  # the premise: KiCad lists no short
    assert next(iter(result)) == "net_warning" and "0 violations does NOT hold" in result["net_warning"]
    assert result["status"] == "incomplete"
    comparison = result["net_comparison"]
    assert comparison["net_differences"] == 1
    (item,) = comparison["items"]
    assert (item["uuid"], item["file_net"], item["kicad_net"]) == (VIA, "GND", "VCC")
    assert item["at_mm"][0] == PAD[0]
    assert (toucher, "VCC") in [(t["kind"], t["net"]) for t in item["touched_by"]]
    assert pcb.read_bytes() == before


def test_a_board_without_a_difference_gets_no_warning(tmp_path: Path) -> None:
    result = _tool(verification, "pcb_run_drc")(str(_board(tmp_path)))
    assert "net_warning" not in result
    assert result["net_comparison"]["status"] == "complete" and result["net_comparison"]["net_differences"] == 0


def test_a_comparison_that_did_not_run_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: Any, **_k: Any) -> dict:
        raise kicad_cli.KicadCliError("no save")

    monkeypatch.setattr(kicad_cli, "refill_and_save", broken)
    result = _tool(verification, "pcb_run_drc")(str(_pad_on_via(tmp_path)))
    assert result["status"] == "incomplete" and "NOT compared" in result["net_warning"]
    assert result["net_comparison"]["status"] == "not_compared" and "net_differences" not in result["net_comparison"]


def test_the_short_answer_keeps_the_warning_first(tmp_path: Path) -> None:
    finding = {"type": "clearance", "severity": "error", "description": "x" * 300, "items": []}
    complete = {"net_warning": "A count of 0 violations does NOT hold here: " + "y" * 400, "status": "incomplete",
                "violations": [finding] * 60, "unconnected_items": [finding]}
    short = drc_summary.answer(complete, project=tmp_path, detail=False)
    assert "serious_findings" in short
    assert next(iter(short)) == "net_warning" and short["net_warning"] == complete["net_warning"]


def test_the_route_figures_carry_it_without_another_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _pad_on_via(tmp_path)
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *_a, **_k: pytest.fail("the saving run gives the report"))
    counts = routing._drc_of_board(pcb)
    assert next(iter(counts)) == "net_warning" and counts["net_comparison"]["net_differences"] == 1
    assert "violation_count" in counts


def test_confirm_route_is_incomplete_when_drc_after_differs(tmp_path: Path) -> None:
    pcb = _pad_on_via(tmp_path)
    bound, refusal = checkpoint.bind_project(pcb)
    assert refusal is None, refusal
    spec = {"start": [5.0, 1.0], "end": [6.0, 1.0], "width_mm": 0.2, "layer": "B.Cu", "net": "GND"}
    token = routing._register_proposal(pcb, [spec], [], bound=bound)
    done = _tool(routing, "confirm_route")(str(pcb), token)
    assert done["status"] == "incomplete", done
    assert "net_warning" in done["drc_before"] and "net_warning" in done["drc_after"]


def test_the_optimization_figures_carry_it(tmp_path: Path) -> None:
    counts = placement._drc_counts(_pad_on_via(tmp_path))
    assert next(iter(counts)) == "net_warning" and counts["net_comparison"]["net_differences"] == 1


def test_place_footprints_calls_a_pad_on_a_via_without_tracks_a_short(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _via((151.0, 82.0), "GND"))  # no track ends on it
    # R1 at page (152, 82), so that its pad 1 (1 mm left of the centre, net VCC) lies on the via. Board-local = page - (136, 77.5).
    done = _tool(placement, "place_footprints")(str(pcb), [{"reference": "R1", "x": 16.0, "y": 4.5}], detail=True)
    assert done["status"] == "incomplete", done
    hits = [h for h in done["copper_hits"]["R1"] if h["id"] == VIA]
    assert [(h["finding"], h["pad"], h["net"]) for h in hits] == [("short", "R1 pad 1", "GND")], done


def test_the_via_edit_refusal_names_the_via_and_the_pad(tmp_path: Path) -> None:
    pcb = _pad_on_via(tmp_path)
    items = changed_copper._read_items(write_layer.load(pcb), [])[0]
    (pad,) = [i.uuid for i in items.values() if i.owner == "R1 pad 1"]

    def report(*_a: Any, **_k: Any) -> dict:  # KiCad pairs a GND via in the file with a VCC pad
        return {"violations": [], "unconnected_items": [{"items": [{"uuid": VIA}, {"uuid": pad}]}]}

    edit = {"action": "add", "net": "GND", "at": [160.0, 95.0], "size_mm": 0.6, "drill_mm": 0.3}
    done = via_edit.propose_via_edits(pcb, [edit], drc=report)
    assert done["status"] == "incomplete", done
    assert "no single known net" in done["reason"]
    assert VIA in done["reason"] and "R1 pad 1" in done["reason"] and "'VCC'" in done["reason"], done["reason"]


def test_the_refusal_text_says_when_nothing_is_found(tmp_path: Path) -> None:
    root = write_layer.load(_board(tmp_path))
    assert net_propagation.stands_against(root, ["nothing"]) == "no copper of another net was found at these items"


def test_a_confirmed_optimization_with_a_difference_is_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _pad_on_via(tmp_path)
    monkeypatch.setattr(decoupling_copper, "damaged", lambda _out: False)  # only drc_after may make the answer incomplete
    # The placer subprocess replaced: it moves D1 by 1 um (page mm), so nothing else is damaged; R1 keeps its pad on the via.
    monkeypatch.setattr(kicad_placer_tools, "placer_problem", lambda: None)
    monkeypatch.setattr(kicad_placer_tools, "run_place_simple",
                        lambda _t, run_dir, _r, **_k: {"output_pcb": str(run_dir / "placed.kicad_pcb"), "elapsed_s": 0, "exit_code": 0, "report": {}})
    monkeypatch.setattr(kicad_placer_tools, "placement_delta", lambda *_a, **_k: {"D1": (156.001, 87.5, 0.0)})
    proposal = _tool(placement, "propose_placement_optimization")(str(pcb))
    assert "revision_token" in proposal, proposal
    done = _tool(placement, "confirm_placement_optimization")(proposal["revision_token"])
    assert done["status"] == "incomplete", done
    assert "net_warning" in done["drc_after"] and "drc_after" in done["reason"], done


def test_a_failed_saving_run_gives_no_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: Any, **_k: Any) -> dict:
        raise kicad_cli.KicadCliError("the refill failed")

    monkeypatch.setattr(kicad_cli, "refill_and_save", broken)  # run_drc stays real: it must not stand in
    counts = routing._drc_of_board(_pad_on_via(tmp_path))
    assert counts["status"] == "incomplete" and "the refill failed" in counts["reason"], counts
    assert "error_count" not in counts


def test_the_comparison_says_that_copper_shapes_are_not_read_as_touching(tmp_path: Path) -> None:
    assert "touched_by does not list copper shapes" in net_propagation.board_check(_pad_on_via(tmp_path))["compared"]
