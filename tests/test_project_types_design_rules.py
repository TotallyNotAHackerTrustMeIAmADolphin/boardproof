"""``read_project_rules`` and the tools behind it state no rule KiCad does not apply as the .kicad_pro writes it (issue 652).

They ask ``rule_files.load_applied`` (issue 614), whose own tests hold the table of values. Here every tool, called as the
server registers it, gets one value per branch: a wrong type, a form KiCad does not apply, a section of the wrong type.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import connector_pin_labels, kicad_cli, rule_files, write_layer
from boardproof import verify_board as gate
from boardproof.manufacturing_profiles import board_rules as profile_rules
from boardproof.routers import kicad_routing_tools as krt
from boardproof.server import build_server
from boardproof.toolsets import manufacturing, placement, routing, verification
from tests import _pair_fixture as fx
from tests._fixture_copy import copy_fixture
from tests.test_project_types_readers import _broken, _index, _project
from tests.test_verify_board_project_form import _set

CLASSES = "net_settings.classes"
FAULTS: dict[str, tuple[Callable[[dict], Any], str]] = {
    "a class clearance that is a text": (
        lambda d: next(c for c in d["net_settings"]["classes"] if c["name"] == "Mains").update(clearance="0.6"),
        "clearance is a text, not a number"),
    "a section": (lambda d: d["board"].update(design_settings=[1]), "board.design_settings is a list, not an object"),
    "a net in two classes, no version": (lambda d: _broken(d, "version none both"), "net_settings.meta.version is absent"),
}


@pytest.fixture(scope="module")
def tools() -> Callable[[str], Callable[..., dict]]:
    server = MCPServer("rules")
    for toolset in (verification, manufacturing, placement, routing):
        toolset.build(server)
    always = build_server()  # the pour step is no toolset's
    return lambda name: (server._tool_manager.get_tool(name) or always._tool_manager.get_tool(name)).fn


@pytest.fixture
def outside(monkeypatch: pytest.MonkeyPatch) -> None:
    """KiCad, the gate, the export and the router: nothing here is about them, and the router must not run."""
    def never(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("the router ran")

    monkeypatch.setattr(kicad_cli, "run_drc", fx.fake_drc)
    monkeypatch.setattr(gate, "verify_board", lambda *_a, **_k: {"verdict": "PASS", "violations": [], "incomplete_reasons": []})
    monkeypatch.setattr(manufacturing, "export_manufacturing_package", lambda *_a, **_k: {"status": "error", "reason": "not run"})
    monkeypatch.setattr(krt, "check_availability", lambda: {"status": "complete"})
    monkeypatch.setattr(krt, "run_kicad_routing_tools", never)
    monkeypatch.setattr(krt, "run_router_script", never)


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """VCC in the class Mains (0.6 mm), GND in Sense; Default states 0.3 mm."""
    pcb = fx.build_pair_board(tmp_path_factory.mktemp("built"))
    _set(pcb, f"{CLASSES}.{_index(pcb, 'Mains')}.clearance", 0.6)
    _set(pcb, f"{CLASSES}.{_index(pcb, 'Default')}.clearance", 0.3)
    return pcb


@pytest.fixture
def board(built: Path, tmp_path: Path) -> Path:
    copy_fixture(built.parent, tmp_path / "p")
    return tmp_path / "p" / built.name


def _design_rules(tools: Any, pcb: Path) -> str:
    result = tools("pcb_get_design_rules")([str(pcb)])
    [read] = result["boards"]
    assert result["status"] == "partial" and read["status"] == "incomplete"
    assert not {"netclass_count", "netclasses", "effective_rules", "project_rules_raw", "zero_rules"} & read.keys()
    return read["reason"]


def _manufacturability(tools: Any, pcb: Path) -> str:
    result = tools("pcb_check_manufacturability")([str(pcb)], "jlcpcb")
    [compared] = result["boards"]
    assert result["status"] == "partial" and compared["status"] == "incomplete"
    assert "findings" not in compared and "meets_fab_floor" not in compared
    return compared["reason"]


def _checked(name: str, *args: Any) -> Callable[[Any, Path], str]:
    def call(tools: Any, pcb: Path) -> str:
        result = tools(name)(str(pcb), *args)
        assert result["status"] == "incomplete" and "rules_applied" not in result
        assert "could not complete" not in result["reason"]  # the project is at fault, not the check
        own = tools(name)(str(pcb), *args, use_board_rules=False)  # the way out the reason names
        assert "use_board_rules=false" in result["reason"] and own["status"] == "complete" and own["rules_applied"]
        for part in {"silk_overlaps", "silk_edge"} & own.keys():  # their limit has no argument
            assert own[part]["status"] == "incomplete" and "clearance_source" not in own[part], part
        return result["reason"]
    return call


def _fab_rules(tools: Any, pcb: Path) -> str:
    result = tools("propose_fab_rules")(str(pcb), "jlcpcb")
    assert result["status"] == "incomplete" and not result.get("revision_token") and "rules" not in result
    return result["reason"]


def _krt_floors(_tools: Any, pcb: Path) -> str:
    with pytest.raises(krt.KicadRoutingToolsError) as caught:
        krt.board_floor_overrides(pcb)
    return str(caught.value)


def _krt_loop(tools: Any, pcb: Path) -> str:
    result = tools("propose_route_with_retry")(
        str(pcb), max_attempts=1, backend="kicad_routing_tools", acknowledge_unmodeled_zone_risk=True)
    assert result["status"] == "incomplete" and "attempts" not in result and not result.get("revision_token")
    return result["reason"]


def _via_reduction(tools: Any, pcb: Path) -> str:
    result = tools("propose_via_reduction")(str(pcb), ["VCC"], "not_applicable", "fixture", {"rules": {}})
    assert result["status"] == "incomplete" and not result.get("revision_token")
    return result["reason"]


def _pour(tools: Any, pcb: Path) -> str:
    proposal = tools("propose_pour_step")(str(pcb), {"GND": "B.Cu"})
    result = tools("confirm_pour_step")(str(pcb), proposal["revision_token"], "not_applicable", {"rules": {}}, "fixture")
    assert result["status"] == "incomplete" and "output_pcb" not in result
    assert result["reason"].startswith("the plane script was not run: the board's own rules are not known"), result["reason"]
    return result["reason"]


def _labels(tools: Any, pcb: Path) -> str:
    result = tools("propose_connector_pin_labels")(str(pcb), ["J1"])
    assert result["status"] != "proposed" and not result.get("revision_token"), result
    return result["reason"]


def _drc(tools: Any, pcb: Path) -> str:
    result = tools("pcb_run_drc")(str(pcb), manufacturer="jlcpcb")
    design_rules, fab = result["design_rules"], result["manufacturability"]
    # issue 782: design settings that cannot be read hide which checks are off, so the run is then incomplete
    unread = not isinstance(json.loads(pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8"))["board"]["design_settings"], dict)
    assert result["status"] == ("incomplete" if unread else "complete")
    assert result.get("incomplete_reasons") == (
        ["the project's rule settings could not be judged (ValueError: design_settings is not an object)"] if unread else None)
    assert design_rules["status"] == fab["status"] == "incomplete"
    assert design_rules["effective_rules"] is None and "findings" not in fab
    [warning] = design_rules["warnings"]
    assert warning == fab["reason"]
    return warning


def _edge_row(tools: Any, pcb: Path) -> str:
    with tempfile.TemporaryDirectory() as out:
        result = tools("run_pre_order_check")(str(pcb), f"{out}/order", "not_applicable", "fixture")
    row = result["items"]["copper_to_edge"]
    assert row["state"] == "incomplete" and row["rule_against_fab"] is None
    return str(row)


CALLERS: dict[str, Callable[[Any, Path], str]] = {
    "pcb_get_design_rules": _design_rules,
    "pcb_check_manufacturability": _manufacturability,
    "pcb_check_placement": _checked("pcb_check_placement"),
    "pcb_check_collisions": _checked("pcb_check_collisions"),
    "pcb_validate_proposed_placements": _checked("pcb_validate_proposed_placements", {}),
    "pcb_run_drc": _drc,
    "run_pre_order_check": _edge_row,
    "propose_fab_rules": _fab_rules,
    "board_floor_overrides": _krt_floors,
    "propose_route_with_retry": _krt_loop,
    "propose_via_reduction": _via_reduction,
    "confirm_pour_step": _pour,
    "propose_connector_pin_labels": _labels,
}


@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.usefixtures("outside")
def test_a_value_kicad_does_not_apply_is_named_and_nothing_is_claimed(tools: Any, board: Path, caller: str) -> None:
    project = board.with_suffix(".kicad_pro")
    sound = _project(board)
    for name, (break_it, said) in FAULTS.items():
        data = json.loads(json.dumps(sound))
        break_it(data)
        write_layer.save_project(data, project)
        before = {p: p.read_bytes() for p in board.parent.parent.rglob("*") if p.is_file()}
        reason = CALLERS[caller](tools, board)
        assert said in reason and project.name in reason, (name, reason)
        assert {p: p.read_bytes() for p in board.parent.parent.rglob("*") if p.is_file()} == before, name


@pytest.mark.usefixtures("outside")
@pytest.mark.parametrize("caller", ["propose_route_with_retry", "pcb_get_design_rules"])
def test_a_minimum_kicad_drops_is_named_too(tools: Any, board: Path, caller: str) -> None:
    _set(board, "board.design_settings.rules.min_track_width", 26)
    assert "min_track_width is 26 mm, outside 0 to 25" in CALLERS[caller](tools, board)


def test_the_values_for_new_items_are_passed_on_and_refuse_nothing(tools: Any, board: Path) -> None:
    """``defaults`` holds no rule, so its form says nothing about one; before issue 652 a list there raised."""
    _set(board, "board.design_settings.defaults", [1])
    [read] = tools("pcb_get_design_rules")([str(board)])["boards"]
    assert read["status"] == "complete" and read["project_defaults_raw"] == [1]
    assert tools("propose_fab_rules")(str(board), "jlcpcb")["status"] == "proposed"


def test_packing_still_asks_for_the_clearances_only(tools: Any, board: Path) -> None:
    _set(board, "board.design_settings.rules.min_track_width", 26)  # says nothing about a clearance
    from kicad_tools.schema import PCB

    model = PCB.load(board)
    [pair] = placement._pack_pairs(board, model, [f.reference for f in model.footprints][:2], 0.1)
    assert (pair["checked"], pair["clearance_mm"]) == (True, 0.6)


@pytest.mark.parametrize("fault", ["the keys of the nets", "no nets"])
def test_packing_moves_nothing_when_its_own_lookup_fails(
    tools: Any, board: Path, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 612 changed the keys: the KeyError read as "board rules unreadable" and the parts moved to the caller's floor."""
    from kicad_tools.schema import PCB

    nets = {"by another key": set()} if fault == "the keys of the nets" else {}
    monkeypatch.setattr(verification, "_footprint_nets", lambda *_a: nets)
    before = board.read_bytes()
    result = tools("pack_footprints_densely")(str(board), [f.reference for f in PCB.load(board).footprints][:2])
    assert result["status"] == "incomplete" and "moved" not in result and "nothing was moved" in result["reason"]
    assert "unreadable" not in result["reason"] and board.read_bytes() == before
    assert ("KeyError" if nets else "could not be resolved to net classes") in result["reason"]


def test_packing_keeps_to_the_class_clearance_beside_an_unreadable_rules_file(board: Path) -> None:
    from kicad_tools.schema import PCB

    # broken on purpose; a test-local .kicad_dru under tmp_path is the tolerated exception of P2
    write_layer.save_bytes(b"(version 1", board.with_suffix(".kicad_dru"), verify=lambda _p: None)
    model = PCB.load(board)
    refs = [f.reference for f in model.footprints][:2]
    with pytest.raises(placement._RulesUnreadable, match="kicad_dru"):
        placement._pack_pairs(board, model, refs, 0.1)
    [pair] = placement._pack_pairs(board, model, refs, 0.1, True)
    assert (pair["checked"], pair["clearance_mm"]) == (False, 0.6) and "board rules unreadable" in pair["reason"]


def _repository_projects() -> list[Path]:
    root = Path(__file__).parents[1]
    faulty = root / "tests/fixtures/issue643_cases/C07/C07.kicad_pro"  # a class clearance that is a text, on purpose
    assert faulty.is_file()
    return [p for top in ("tests/fixtures", "evals") for p in sorted((root / top).rglob("*.kicad_pro")) if p != faulty]


def test_the_project_files_of_the_repository_are_read_as_written() -> None:
    """Against the plain JSON: the sections come back unchanged for every sound project file."""
    projects = _repository_projects()
    assert len(projects) > 45
    for project in projects:
        data = json.loads(project.read_text(encoding="utf-8"))
        design = data["board"]["design_settings"]
        assert profile_rules.read_project_rules(project) == (
            design.get("rules") or {}, data["net_settings"]["classes"], design.get("defaults") or {}), project


def test_a_sound_project_keeps_its_answers(tools: Any, board: Path) -> None:
    """The values each tool gave before issue 652."""
    result = tools("pcb_get_design_rules")([str(board)])
    [read] = result["boards"]
    assert result["status"] == read["status"] == "complete" and read["netclass_count"] == 3 and not read["warnings"]
    rows = {f["rule"]: f["verdict"] for f in tools("pcb_check_manufacturability")([str(board)], "jlcpcb")["boards"][0]["findings"]}
    assert (rows["clearance_mm"], rows["track_width_mm"], rows["edge_clearance_mm"]) == ("ok", "ok", "board_rule_zero")
    applied = tools("pcb_check_placement")(str(board))["rules_applied"]
    assert applied["clearance_mm"] == {"value_mm": 0.3, "source": "board_netclass:Default"}
    floors = krt.board_floor_overrides(board)
    assert floors["floors"]["clearance"] == 0.6 and floors["omitted"] == ["board_edge"] and floors["board_rules_status"] == "complete"
    proposal = tools("propose_fab_rules")(str(board), "jlcpcb")
    assert proposal["status"] == "proposed" and proposal["revision_token"]
    assert {"min_clearance": 0.6} in [r.get("board_setup") for r in proposal["not_written"]]
    assert connector_pin_labels._style(board, 0.15, None, None) == (0.15, 1.0, 0.15)
    assert rule_files.load_applied(board.with_suffix(".kicad_pro"))[1] is None
