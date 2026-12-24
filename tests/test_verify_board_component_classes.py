"""The rule baseline pins component_class_settings of the .kicad_pro (issue 588).

A rule condition can read a component class that only the project file assigns, so an edit there switches a rule
off while the rules file stays byte-equal. The .kicad_pro edits go through json on a tmp_path copy of a fixture;
the .kicad_dru texts are the tolerated hand-written KiCad file in tests (P2).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from boardproof import kicad_cli
from boardproof.dru_diff import compare_custom_rules
from boardproof.rule_loosening import PROJECT_SECTIONS
from boardproof.verify_board import pin_baseline_file, rules_digest, verify_board
from tests._fixture_copy import copy_fixture
from tests.test_verify_board import _FakeDrc, _report, _write_board_dir
from tests.test_verify_board_rules_text import _grade, _write

SECTION = "component_class_settings"
ABSENT = object()
DEFAULTS = {"assignments": [], "meta": {"version": 0}, "sheet_component_classes": {"enabled": False}}
MAINS = {"component_class": "MAINS", "conditions_operator": "ALL", "conditions": {"REFERENCE": {"primary": "U1"}}}
OTHER = {**MAINS, "component_class": "OTHER"}
CLASS_RULE = b"(version 1)\n(rule cc (condition \"A.hasComponentClass('MAINS')\") (constraint clearance (min 8mm)))\n"
PLAIN_RULE = b"(version 1)\n# net class rules\n(rule nc (condition \"A.NetClass == 'HV'\") (constraint clearance (min 1mm)))\n"
real_kicad = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")


def _assigned(*assignments: dict, **sheets: object) -> dict:
    return {**DEFAULTS, "assignments": list(assignments), "sheet_component_classes": {"enabled": False, **sheets}}


def _set_section(board: Path, section: object) -> None:
    path = board.with_suffix(".kicad_pro")
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop(SECTION, None)
    if section is not ABSENT:
        data[SECTION] = section
    path.write_text(json.dumps(data), encoding="utf-8")


def _pinned(tmp_path: Path, section: object, rules: bytes | None = CLASS_RULE) -> tuple[Path, str]:
    board = _write_board_dir(tmp_path)
    _write(tmp_path, rules)
    _set_section(board, section)
    return board, pin_baseline_file(board, drc=_FakeDrc(_report()))["baseline_path"]


def _as_before_588(path: str) -> None:
    """The baseline file as the code before this ticket wrote it: without the key, with a digest that fits."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in PROJECT_SECTIONS:
        data.pop(key, None)
    data["rules_digest"] = rules_digest(data)
    Path(path).write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize(
    "before, now",
    [
        (_assigned(MAINS), DEFAULTS),
        (_assigned(MAINS), ABSENT),
        (_assigned(MAINS), None),
        (_assigned(MAINS), _assigned(MAINS, {**MAINS, "component_class": ""})),
        (_assigned(MAINS), _assigned({**MAINS, "conditions": {"REFERENCE": {"primary": "U2"}}})),
        (_assigned(enabled=True), DEFAULTS),
        (_assigned(enabled=True), _assigned(enabled=1)),
        (ABSENT, _assigned(MAINS)),
        (DEFAULTS, _assigned(enabled=True)),
    ],
    ids=["emptied", "removed", "null", "empty name added", "other part", "sheets off", "sheets 1", "added", "sheets on"],
)
def test_a_changed_section_never_passes_and_is_listed(tmp_path: Path, before: object, now: object) -> None:
    board, pinned = _pinned(tmp_path, before)
    _set_section(board, now)

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"
    assert f"rules changed since pinning: {SECTION}" in result["incomplete_reasons"]
    assert result["rule_loosening"]["status"] == "unproven"
    assert {change["area"] for change in result["rule_loosening"]["changes"]} == {"component_class"}


def test_only_the_changed_part_of_the_section_is_listed(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path, ABSENT)
    _set_section(board, _assigned(MAINS))

    changes = _grade(board, baseline_path=pinned)["rule_loosening"]["changes"]

    assert [(c["setting"], c["before"], c["after"]) for c in changes] == [("assignments", [], [MAINS])]


def test_a_section_that_cannot_be_read_is_listed_with_both_values(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path, ABSENT)
    _set_section(board, None)

    changes = _grade(board, baseline_path=pinned)["rule_loosening"]["changes"]

    assert [(c["subject"], c["setting"], c["before"], c["after"]) for c in changes] == [(SECTION, None, {}, None)]


def test_the_section_as_pinned_passes(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path, _assigned(MAINS))

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "PASS", result["incomplete_reasons"]
    assert result["rule_loosening"]["status"] == "none_found"


@pytest.mark.parametrize("old", [False, True], ids=["new baseline", "old baseline"])
@pytest.mark.parametrize("rules", [None, PLAIN_RULE], ids=["no rules file", "netclass rule"])
@pytest.mark.parametrize("before, now", [(ABSENT, DEFAULTS), (DEFAULTS, ABSENT), (DEFAULTS, {}), (DEFAULTS, DEFAULTS),
                                         ({"assignments": []}, ABSENT), (ABSENT, {"meta": {"version": 1}})])
def test_no_section_and_kicads_defaults_are_the_same(tmp_path: Path, old: bool, rules, before, now) -> None:
    board, pinned = _pinned(tmp_path, before, rules)
    if old:
        _as_before_588(pinned)
    _set_section(board, now)

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "PASS", result["incomplete_reasons"]
    assert result["rule_loosening"]["status"] == "none_found"


def test_defaults_and_a_class_rule_pass_with_a_new_baseline(tmp_path: Path) -> None:
    """The class can come from the schematic, stored in the board file: such a project is not blocked."""
    board, pinned = _pinned(tmp_path, DEFAULTS)

    assert _grade(board, baseline_path=pinned)["verdict"] == "PASS"


# Each reads a component class for kicad-cli 10.0.9 (test_real_kicad_reads_the_class_in_each_form).
CLASS_FORMS = {
    "function": CLASS_RULE,
    "lower case": CLASS_RULE.lower().replace(b"a.has", b"A.has").replace(b"mains", b"MAINS"),
    "property": CLASS_RULE.replace(b"A.hasComponentClass('MAINS')", b"A.ComponentClass == 'MAINS'"),
    "underscore": CLASS_RULE.replace(b"A.hasComponentClass('MAINS')", b"A.Component_Class == 'MAINS'"),
    "escaped": CLASS_RULE.replace(b"ComponentClass", b"ComponentCl\\x61ss"),
}


@pytest.mark.parametrize("rules", CLASS_FORMS.values(), ids=CLASS_FORMS)
def test_an_old_baseline_is_refused_when_a_rule_can_read_a_class_that_may_be_gone(tmp_path: Path, rules: bytes) -> None:
    """The assignment was removed after the old pin: the project shows nothing and the old file cannot say so."""
    board, pinned = _pinned(tmp_path, _assigned(MAINS), rules)
    _as_before_588(pinned)
    _set_section(board, DEFAULTS)

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"
    assert any(SECTION in r and "pin again" in r for r in result["incomplete_reasons"])
    assert result["rule_loosening"]["status"] == "unproven"


def test_an_old_baseline_is_refused_when_a_variable_could_hold_the_class_function(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path, DEFAULTS, CLASS_RULE.replace(b"ComponentClass", b"Component${X}"))
    _as_before_588(pinned)

    assert any(SECTION in r for r in _grade(board, baseline_path=pinned)["incomplete_reasons"])


@pytest.mark.parametrize("rules", [None, PLAIN_RULE, CLASS_RULE], ids=["no rules file", "netclass rule", "class rule"])
@pytest.mark.parametrize("section", [_assigned(MAINS), _assigned(enabled=True), None], ids=["assigned", "sheets", "null"])
@pytest.mark.parametrize("inline", [False, True], ids=["file", "inline"])
def test_an_old_baseline_is_refused_when_the_project_has_settings(tmp_path: Path, rules, section, inline: bool) -> None:
    board, pinned = _pinned(tmp_path, section, rules)
    _as_before_588(pinned)
    baseline = {"baseline": json.loads(Path(pinned).read_text(encoding="utf-8"))} if inline else {"baseline_path": pinned}

    result = _grade(board, **baseline)

    assert result["verdict"] == "INCOMPLETE"
    reasons = list(result["incomplete_reasons"])
    if section is None:  # the wrong type has its own reason, first (issue 576)
        assert f"{SECTION} is null" in reasons.pop(0)
    assert len(reasons) == 1 and SECTION in reasons[0] and "pin again with pin_rule_baseline" in reasons[0]
    assert result["rule_loosening"]["status"] == "unproven"


def test_a_new_pin_is_the_way_out(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path, _assigned(MAINS))
    _as_before_588(pinned)

    again = pin_baseline_file(board, drc=_FakeDrc(_report()))["baseline_path"]

    assert again == pinned
    assert _grade(board, baseline_path=again)["verdict"] == "PASS"


def test_compare_custom_rules_lists_the_change_without_a_drc_run(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path, _assigned(MAINS, OTHER))
    _set_section(board, _assigned(OTHER))

    result = compare_custom_rules(str(board.with_suffix(".kicad_dru")), baseline_path=pinned)

    assert [c["area"] for c in result["changes"]] == ["component_class"]


# --- real kicad-cli ------------------------------------------------------------


def _clearances(board: Path) -> int:
    report = kicad_cli.run_drc(board, refill_zones=False, schematic_parity=False)
    return sum(v["type"] == "clearance" for v in report["violations"])


@real_kicad
@pytest.mark.parametrize("rules", CLASS_FORMS.values(), ids=CLASS_FORMS)
def test_real_kicad_reads_the_class_in_each_form(tmp_path: Path, rules: bytes) -> None:
    board = _write_board_dir(tmp_path)
    _write(tmp_path, rules)
    _set_section(board, _assigned(MAINS))
    assert _clearances(board) > 0
    for section in (DEFAULTS, ABSENT):
        _set_section(board, section)
        assert _clearances(board) == 0


@real_kicad
@pytest.mark.parametrize("old", [False, True], ids=["new baseline", "old baseline"])
def test_the_real_gate_does_not_pass_on_a_removed_assignment(tmp_path: Path, old: bool) -> None:
    copy_fixture(Path(__file__).parent / "fixtures" / "verify_pass_base", tmp_path / "board")
    board = tmp_path / "board" / "verify_pass_base.kicad_pcb"
    shutil.copy(_rules_file(tmp_path), board.with_suffix(".kicad_dru"))
    _set_section(board, _assigned({**MAINS, "conditions": {"REFERENCE": {"primary": "R1"}}}))
    assert _clearances(board) > 0
    pinned = pin_baseline_file(board)["baseline_path"]
    if old:
        _as_before_588(pinned)
    _set_section(board, DEFAULTS)
    assert _clearances(board) == 0

    result = verify_board(board, parity="not_applicable", parity_reason="fixture", baseline_path=pinned)

    assert (result["violations"], result["unconnected"]) == ([], [])
    assert result["verdict"] == "INCOMPLETE"
    assert [r for r in result["incomplete_reasons"] if SECTION in r] == result["incomplete_reasons"]


def _rules_file(tmp_path: Path) -> Path:
    _write(tmp_path, CLASS_RULE)
    return next(tmp_path.glob("*.kicad_dru"))

