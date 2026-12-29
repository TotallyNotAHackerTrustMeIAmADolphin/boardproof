"""Issue 459 (protocol 10): KRT's run via is the largest class via diameter and drill of the
board's own .kicad_pro, never the board Default; unknown values refuse the attempt."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from test_rung_backends import stress_board as shared_board
from test_rung_backends_review import FakeRouter, _run
from test_rung_backends_review import fake as shared_fake

from boardproof import board_rules, rung_backends, rung_runner
from boardproof.routers import kicad_routing_tools as krt_tools

_REGISTERED = (shared_board, shared_fake)  # the imports register the fixtures under this module
RUNG1_PRO = Path(__file__).resolve().parents[1] / "evals/rung1/layout_run/07_poured/rung1_usbc_attiny1616.kicad_pro"


def _board_with(tmp_path: Path, data: dict | None) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    board = tmp_path / "b.kicad_pcb"
    if data is not None:
        board_rules._write_project(board.with_suffix(".kicad_pro"), data)
    return board


def test_rung1_classes_give_the_power_via(tmp_path):
    board = tmp_path / "rung1.kicad_pcb"
    shutil.copy(RUNG1_PRO, board.with_suffix(".kicad_pro"))
    assert rung_backends.krt_run_via_flags(board) == {"--via-size": "0.6", "--via-drill": "0.3"}


def test_default_only_classes_give_the_default_via(tmp_path):
    data = {"board": {"design_settings": {"rules": {"min_via_diameter": 0.3, "min_through_hole_diameter": 0.15}}},
            "net_settings": {"classes": [{"name": "Default", "clearance": 0.2, "via_diameter": 0.45, "via_drill": 0.2}]}}
    assert rung_backends.krt_run_via_flags(_board_with(tmp_path, data)) == {"--via-size": "0.45", "--via-drill": "0.2"}


def test_the_board_minimum_raises_the_run_via(tmp_path):
    """Review F1: the gate requests the class value raised to min_via_diameter / min_through_hole_diameter,
    and an absent key is KiCad's default (0.5 / 0.3)."""
    data = {"net_settings": {"classes": [{"name": "Default", "clearance": 0.2, "via_diameter": 0.45, "via_drill": 0.2}]}}
    assert rung_backends.krt_run_via_flags(_board_with(tmp_path / "a", data)) == {"--via-size": "0.5", "--via-drill": "0.3"}
    data["board"] = {"design_settings": {"rules": {"min_via_diameter": 0.7, "min_through_hole_diameter": 0.35}}}
    assert rung_backends.krt_run_via_flags(_board_with(tmp_path / "b", data)) == {"--via-size": "0.7", "--via-drill": "0.35"}


def test_a_class_without_its_own_via_inherits_default(tmp_path):
    """Review F2: KiCad gives a class without the key Default's value; that is no reason to refuse."""
    data = {"board": {"design_settings": {"rules": {"min_via_diameter": 0.1, "min_through_hole_diameter": 0.1}}},
            "net_settings": {"classes": [{"name": "Default", "clearance": 0.2, "via_diameter": 0.8, "via_drill": 0.4},
                                         {"name": "Signal", "track_width": 0.2}]}}
    assert rung_backends.krt_run_via_flags(_board_with(tmp_path, data)) == {"--via-size": "0.8", "--via-drill": "0.4"}


@pytest.mark.parametrize("data", [
    None,
    {},
    {"net_settings": {"classes": []}},
    {"net_settings": {"classes": [{"name": "Default", "clearance": 0.2, "via_diameter": 0.45}]}},
    {"net_settings": {"classes": [{"name": "Default", "clearance": 0.2, "via_diameter": 0.45, "via_drill": 0.2},
                                  {"name": "Power", "via_diameter": 0, "via_drill": 0.3}]}},
])
def test_unknown_class_vias_refuse(tmp_path, data):
    with pytest.raises(ValueError):
        rung_backends.krt_run_via_flags(_board_with(tmp_path, data))


def test_the_adapter_refuses_without_a_project(tmp_path, monkeypatch):
    monkeypatch.setattr(rung_backends, "_pour_problem", lambda board: None)
    router = FakeRouter(sabotage=False)
    monkeypatch.setattr(krt_tools, "run_kicad_routing_tools", router)
    outcome = rung_backends.krt_backend()(_board_with(tmp_path, None), dict(
        escalation="board", grid_step_mm=None, max_iterations=None, ordering=None), 60.0, tmp_path / "log.txt")
    assert outcome["status"] != "ok" and outcome["cause"] == "input-refused", outcome
    assert router.calls == []


def test_the_via_flags_reach_the_router(request, tmp_path):
    stress_board = request.getfixturevalue("shared_board")
    router = request.getfixturevalue("shared_fake")(sabotage=False)
    _run(stress_board, tmp_path)
    assert router.calls[0]["advanced_flags"] == rung_backends.krt_run_via_flags(stress_board)
    assert set(router.calls[0]["advanced_flags"]) == {"--via-size", "--via-drill"}


def test_protocol_10_records_the_lever():
    protocol = rung_runner.load_protocol()
    assert int(protocol["protocol_version"]) >= 10
    assert "issue 459" in protocol["version_history"]["10"]
    assert "issue 459" in protocol["backends"]["krt"]["lever_notes"]["run_via"]
