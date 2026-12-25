"""The other tools that read the .kicad_pro name a value KiCad does not apply as written, or claim nothing (issue 614).

They ask ``rule_files`` (issues 576, 611, 615), whose own tests hold the table of values. Here each tool gets one value per
branch: a wrong type, a form KiCad does not apply, a section of the wrong type.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from kicad_tools.schema import PCB
from mcp.server.mcpserver import MCPServer

from boardproof import (
    board_rules,
    changed_copper,
    default_class_nets,
    jog_straightening,
    pad_stitching_vias,
    raw_geometry,
    rung_backends,
    testpoint_placement,
    track_jogs,
    track_widening,
    write_layer,
)
from boardproof.toolsets import placement, routing, verification
from tests import _pair_fixture as fx
from tests._fixture_copy import copy_fixture
from tests.test_project_types_readers import _broken, _index, _project
from tests.test_verify_board_project_form import _set

CLASSES = "net_settings.classes"
TRACKS = [f"{fx.TRACK_UUID_PREFIX}-0000-4000-8000-00000000000{i}" for i in (0, 1)]


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Tracks of VCC (class Mains, 0.6 mm) and GND (Sense) 0.25 mm apart; Default states 0.3 mm."""
    pcb = fx.build_pair_board(tmp_path_factory.mktemp("built"))
    _set(pcb, f"{CLASSES}.{_index(pcb, 'Mains')}.clearance", 0.6)
    _set(pcb, f"{CLASSES}.{_index(pcb, 'Default')}.clearance", 0.3)
    return pcb


@pytest.fixture
def board(built: Path, tmp_path: Path) -> Path:
    copy_fixture(built.parent, tmp_path / "p")
    return tmp_path / "p" / built.name


def _changed(pcb: Path) -> str:
    result = changed_copper.check_changed_copper(pcb, uuids=TRACKS)
    assert result["status"] == "incomplete" and "violations" not in result
    return result["reason"]


def _raises(call: Callable[[], Any], kind: type[Exception]) -> str:
    with pytest.raises(kind) as caught:
        call()
    return str(caught.value)


def _jogs(pcb: Path) -> str:
    value, why = track_jogs._clearance_reader(pcb)("VCC", "GND")
    assert value is None
    return why


def _straightening(pcb: Path) -> str:
    with pytest.raises(ValueError) as caught:
        jog_straightening._NetHold(pcb, set(), [])
    assert not isinstance(caught.value, raw_geometry.RawGeometryError)  # the tool would blame the board
    return str(caught.value)


def _widening(pcb: Path) -> str:
    # 0.2 mm is below the present width: nothing is left for the later copper check, which would refuse too
    result = track_widening.propose_track_widening(pcb, ["VCC"], 0.2, drc=fx.fake_drc)
    assert result["status"] == "refused" and result["revision_token"] is None
    return result["reason"]


def _default_class(pcb: Path) -> str:
    result = default_class_nets.find_default_class_power_nets(pcb)
    assert result["status"] == "incomplete" and "findings" not in result
    [reason] = result["incomplete_reasons"]
    return reason


def _pack(pcb: Path) -> dict:
    server = MCPServer("pack")
    placement.build(server)
    return server._tool_manager.get_tool("pack_footprints_densely").fn(str(pcb), [f.reference for f in PCB.load(pcb).footprints][:2])


def _packing(pcb: Path) -> str:
    refused = _pack(pcb)
    assert refused["status"] == "incomplete" and "nothing was moved" in refused["reason"] and "moved" not in refused
    model = PCB.load(pcb)
    refs = [f.reference for f in model.footprints][:2]
    # refused when asked to pack anyway too: the class clearances are not known, so they could not hold (issue 656)
    why = _raises(lambda: placement._pack_pairs(pcb, model, refs, 0.1, True), placement._RulesUnreadable)
    assert verification._footprint_nets(model, pcb) == {}  # so a conditioned rule counts as one that may apply
    assert why in refused["reason"]
    return why


def _rules(pcb: Path) -> str:
    result = board_rules.propose_board_rules(pcb, netclasses=[{"name": "Mains", "clearance": 0.7}])
    assert result["status"] == "incomplete" and "revision_token" not in result and "changes" not in result
    return result["reason"]


def _testpoints(pcb: Path) -> str:
    return _no_proposal(testpoint_placement.propose_testpoint_placement(pcb))


def _no_proposal(result: dict) -> str:
    assert result["status"] == "incomplete" and result["revision_token"] is None, result
    assert "could not read the board" not in result["reason"]
    return result["reason"]


def _stitching(pcb: Path) -> str:
    return _no_proposal(pad_stitching_vias.propose_pad_stitching_vias(pcb, fill=lambda _pcb: None))


TOOLS: dict[str, Callable[[Path], str]] = {
    "check_changed_copper": _changed,
    "find_track_jogs": _jogs,
    "propose_jog_straightening": _straightening,
    "propose_track_widening": _widening,
    "find_default_class_power_nets": _default_class,
    "pack_footprints_densely": _packing,
    "propose_testpoint_placement": _testpoints,
    "propose_pad_stitching_vias": _stitching,
    "propose_board_rules": _rules,
    "krt_run_via_flags": lambda pcb: _raises(lambda: rung_backends.krt_run_via_flags(pcb), ValueError),
    "under-width check": lambda pcb: _raises(lambda: rung_backends._project_rules(pcb), rung_backends.UnderWidthCheckError),
}


@pytest.mark.parametrize("tool", TOOLS)
def test_a_value_kicad_does_not_apply_is_named_and_nothing_is_claimed(board: Path, tool: str) -> None:
    project = board.with_suffix(".kicad_pro")
    sound = _project(board)
    faults: dict[str, tuple[Callable[[dict], Any], str]] = {
        "a pattern that is a number": (
            lambda d: d["net_settings"].update(netclass_patterns=[{"netclass": "Mains", "pattern": 5}]),
            "netclass_patterns[0].pattern is a number, not a text"),
        "a section": (lambda d: d["board"].update(design_settings=[1]), "board.design_settings is a list, not an object"),
        "a net in two classes, no version": (lambda d: _broken(d, "version none both"), "net_settings.meta.version is absent"),
    }
    for name, (break_it, said) in faults.items():
        data = json.loads(json.dumps(sound))
        break_it(data)
        write_layer.save_project(data, project)
        before = {p: p.read_bytes() for p in board.parent.rglob("*") if p.is_file()}
        reason = TOOLS[tool](board)
        assert said in reason and project.name in reason, (name, reason)
        assert {p: p.read_bytes() for p in board.parent.rglob("*") if p.is_file()} == before, name


@pytest.mark.parametrize(
    "tool", ["check_changed_copper", "find_default_class_power_nets", "propose_board_rules", "krt_run_via_flags", "under-width check"])
def test_a_tool_that_uses_sizes_or_minimums_names_one_kicad_drops(board: Path, tool: str) -> None:
    _set(board, "board.design_settings.rules.min_track_width", 26)
    assert "min_track_width is 26 mm, outside 0 to 25" in TOOLS[tool](board)


def test_the_tools_that_use_clearances_only_do_not_ask_for_a_track_width(board: Path) -> None:
    _set(board, "board.design_settings.rules.min_track_width", 26)
    assert track_jogs._clearance_reader(board)("VCC", "GND") == (0.6, None)


def test_a_routing_diagnosis_names_no_constraint_kicad_drops(board: Path) -> None:
    _set(board, "board.design_settings.rules.min_clearance", 26)
    read = routing._read_board_constraints(board)
    assert set(read) == {"not_read"} and "min_clearance is 26 mm, outside 0 to 25" in read["not_read"]


@pytest.mark.parametrize(
    "request_, said",
    [
        ({"min_clearance": 30.0}, "min_clearance is 30.0 mm, outside 0 to 25"),  # the request allows up to 100 mm
        ({"netclasses": [{"name": "Extra", "clearance": 0.3, "nets": ["VCC"]}]}, "net_settings.meta.version is absent"),
    ],
)
def test_a_request_kicad_would_not_apply_is_not_proposed(board: Path, request_: dict, said: str) -> None:
    data = _project(board)
    if "netclasses" in request_:  # sound as it is: no class has a member, so the version does not matter
        data["net_settings"] |= {"meta": {}, "netclass_patterns": []}
        write_layer.save_project(data, board.with_suffix(".kicad_pro"))
    result = board_rules.propose_board_rules(board, **request_)
    assert result["status"] == "error" and "with the request" in result["reason"] and said in result["reason"], result
    assert "revision_token" not in result


def test_a_sound_project_keeps_its_answers(board: Path) -> None:
    found = changed_copper.check_changed_copper(board, uuids=TRACKS)
    assert found["status"] == "complete" and [v["required_mm"] for v in found["violations"]] == [0.6]
    assert track_jogs._clearance_reader(board)("VCC", "GND") == (0.6, None)
    assert track_widening._rule_blocks(board) == ([], board_rules._read_project(board.with_suffix(".kicad_pro")))
    assert rung_backends._project_rules(board) == board_rules._read_project(board.with_suffix(".kicad_pro"))
    assert rung_backends.krt_run_via_flags(board) == {"--via-size": "0.6", "--via-drill": "0.3"}
    assert pad_stitching_vias._via_size(testpoint_placement._Board(board, write_layer.load(board)), "VCC") == (0.6, 0.3)
    model = PCB.load(board)
    [pair] = placement._pack_pairs(board, model, [f.reference for f in model.footprints][:2], 0.1)
    assert pair["checked"] is True and pair["clearance_mm"] == 0.6
    proposal = board_rules.propose_board_rules(board, netclasses=[{"name": "Mains", "clearance": 0.7}])
    assert proposal["status"] == "proposed" and proposal["revision_token"]
