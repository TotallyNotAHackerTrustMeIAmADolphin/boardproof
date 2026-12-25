"""The readers of the .kicad_pro outside the gate name a value of a wrong JSON type or claim nothing (issue 611).

KiCad says nothing about such a value. The table of types is ``rule_files._FORM`` (issue 576); the edits go through the
write layer on a tmp_path copy.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from boardproof import clearance_coverage, kicad_cli, measured_clearance, track_bundles
from boardproof.toolsets import routing
from tests._table import pick
from tests import _pair_fixture as fx
from tests.test_verify_board_project_form import WRONG, _set, real_kicad
from tests.test_verify_board_project_form import _projects
from boardproof import board_rules
from boardproof import rule_files

CLASSES = "net_settings.classes"


@pytest.fixture
def board(tmp_path: Path) -> Path:
    """Tracks of VCC (class Mains, 0.6 mm) and GND (Sense) 0.25 mm apart; Default states 0.3 mm."""
    pcb = fx.build_pair_board(tmp_path)
    _set(pcb, f"{CLASSES}.{_index(pcb, 'Mains')}.clearance", 0.6)
    _set(pcb, f"{CLASSES}.{_index(pcb, 'Default')}.clearance", 0.3)
    return pcb


def _project(pcb: Path) -> dict[str, Any]:
    return json.loads(pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8"))


def _index(pcb: Path, name: str) -> int:
    return [c["name"] for c in _project(pcb)["net_settings"]["classes"]].index(name)


def _coverage(pcb: Path) -> dict:
    return clearance_coverage.report_clearance_coverage(pcb, check_loading=False, limit=clearance_coverage.MAX_LIMIT)


def _target(pcb: Path) -> float | None:
    [bundle] = [b for b in track_bundles.report_track_bundles(pcb)["bundles"] if b["nets"] == ["GND", "VCC"]]
    return bundle["target_pitch_mm"]


def _applied(pcb: Path) -> list[str]:
    """The clearance KiCad names for the two tracks, as its report writes it."""
    found = fx.pair_violations(kicad_cli.run_drc(pcb, refill_zones=False, schematic_parity=False))
    return [v["description"].split("clearance ")[-1].split(" mm")[0] for v in found]


def _named_constraints(pcb: Path) -> dict:
    """The constraints a routing diagnosis of the board names, the same with either backend."""
    read = routing._read_board_constraints(pcb)
    named = routing._diagnose_routing({}, {}, read, None)["board_constraints"]
    assert routing._diagnose_krt_routing({}, {}, read, {}, {}, "board")["board_constraints"] == named
    return named


def _refused(pcb: Path, said: str) -> None:
    """Every reader on a project with a wrong type: named where the tool has a reason, nothing claimed elsewhere."""
    report = _coverage(pcb)
    assert report["status"] == "incomplete" and "class_pairs" not in report and "net_pairs" not in report
    assert pcb.with_suffix(".kicad_pro").name in report["reason"] and said in report["reason"], report["reason"]
    measured = measured_clearance.report_measured_clearances(pcb, [{"a": "Mains", "b": "Sense"}], drc=fx.fake_drc)
    assert measured["status"] == "incomplete" and said in measured["reason"]
    assert _target(pcb) is None
    named = _named_constraints(pcb)  # why there are none, or it reads as a board without constraints
    assert set(named) == {"not_read"} and pcb.with_suffix(".kicad_pro").name in named["not_read"] and said in named["not_read"]


@pytest.mark.parametrize("key", [CLASSES])
@pytest.mark.parametrize("found", pick(WRONG, 2))
def test_a_section_of_the_wrong_type_is_named_and_never_raises(board: Path, key: str, found: str) -> None:
    _set(board, key, WRONG[found])
    said = {"list": "a list", "text": "a text", "number": "a number", "null": "null"}[found]
    if (key, found) == (CLASSES, "list"):
        _refused(board, f"{CLASSES}[0] is a number, not an object")
    else:
        where = key.replace(".0", "[0]") or "its top level"
        _refused(board, f"{where} is {said}, not {'a list' if key == CLASSES else 'an object'}")


def _broken(data: dict[str, Any], form: str) -> None:
    classes = data["net_settings"]["classes"]
    by_name = {c["name"]: c for c in classes}
    if form == "no net_settings":
        del data["net_settings"]
    elif form == "no classes":
        del data["net_settings"]["classes"]
    elif form == "empty classes":
        classes.clear()
    elif form == "no Default":
        classes.remove(by_name["Default"])
    elif form == "Default without clearance":
        del by_name["Default"]["clearance"]
    elif form == "no name":
        classes.append({"clearance": 0.5})
    elif form == "twice":
        classes.append({**by_name["Mains"], "clearance": 0.1})
    elif form.startswith("version"):  # "version <n or none> <where the members are>"
        _word, version, members = form.split()
        settings = data["net_settings"]
        settings["meta"] = {} if version == "none" else {"version": int(version)}
        if members != "patterns":
            settings["netclass_patterns"] = []
        if members == "nets":
            by_name["Mains"]["nets"], by_name["Sense"]["nets"] = ["VCC"], ["GND"]
        elif members == "assignments":
            settings["netclass_assignments"] = {"VCC": ["Mains"], "GND": ["Sense"]}
        elif members == "both":  # VCC in two classes: Sense ranks first by priority, Mains by its place in the file
            settings["netclass_assignments"] = {"VCC": ["Mains", "Sense"], "GND": ["Sense"]}
            by_name["Mains"]["priority"], by_name["Sense"]["priority"] = 2, 1
            settings["classes"] = [by_name["Default"], by_name["Mains"], by_name["Sense"]]
    elif form.startswith("minimum"):
        data["board"]["design_settings"]["rules"]["min_clearance"] = float(form.split()[1])
    else:
        by_name["Mains"]["clearance"] = float(form.split()[1])


def test_the_texts_name_the_old_versions_only_with_nets_or_patterns() -> None:
    root = Path(__file__).parents[1]
    for file in ("src/boardproof/toolsets/verification.py", ".claude/skills/kicad-verification/SKILL.md"):
        text = " ".join((root / file).read_text(encoding="utf-8").replace("`", "").split())
        assert "absent, negative or above 6, or is 0 to 2 with members in nets or netclass_patterns" in text, file


def test_every_project_of_the_tests_and_of_kicads_install_is_read_as_before() -> None:
    projects = _projects()
    assert len(projects) > 20
    for path in projects:
        assert rule_files.load_typed(path) == (board_rules._read_project(path), None), path


@real_kicad
def test_kicad_applies_another_clearance_than_the_project_states(board: Path) -> None:
    """Why no value is reported: a text clearance is not in force, and a class name that is a number takes the
    sound Default clearance after it away."""
    assert _applied(board) == ["0.6000"]
    _set(board, f"{CLASSES}.{_index(board, 'Mains')}.clearance", "0.6")
    assert _applied(board) == ["0.3000"]
    assert _coverage(board)["status"] == "incomplete"
