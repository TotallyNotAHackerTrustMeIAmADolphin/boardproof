"""Every tool that states something from a ``.kicad_dru`` value states the value KiCad reads (issue 660).

The reader is ``dru.parse`` (``tests/test_dru_reading.py`` holds the forms measured with kicad-cli). Before, ``0.1 in`` was
stated as 0.1 mm and ``40 mil`` as 40 mm, of two conditions in a rule the first counted, and a file KiCad drops was read.
Each tool is called as the server registers it; the rules files are test-local ones under tmp_path (CLAUDE.md P2).
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import pytest

from boardproof import connector_pin_labels, kicad_cli, write_layer
from boardproof.routers import kicad_routing_tools as krt
from boardproof.toolsets import routing
from tests import _pair_fixture as fx
from tests import test_project_types_design_rules as shared

board, built, outside, tools = shared.board, shared.built, shared.outside, shared.tools  # its fixtures
VALUES = [("0.1 in", 2.54), ("40 mil", 1.016)]
_CLEARANCE = '(version 1)\n(rule "r" (constraint clearance (min {})))\n'
PLACEMENT_CHECKS: dict[str, tuple] = {
    "pcb_check_placement": (), "pcb_check_collisions": (), "pcb_validate_proposed_placements": ({},)}
# What kicad-cli 10.0.9 does with each (one DRC per form, a second rule in the file as a probe), beside the case.
UNREAD = {
    "a file that is not closed": ("(version 1", "never closed"),  # every rule of the file is ignored
    "a number without a unit": (_CLEARANCE.format("1"), "a length without a unit"),  # every rule of the file is ignored
    "a sum": (_CLEARANCE.format("1mm + 1mm"), "a value that is not read"),  # 2 mm is applied
    # 1 mm is applied when the project sets GAP to 1mm; every rule of the file is ignored when it does not
    "a variable": (_CLEARANCE.format("${GAP}"), "a text variable"),
    "a folder": (None, "is not a file that can be read"),
    "a dangling link": (None, "is not a file that can be read"),
    "no UTF-8": (b'(version 1)\n(rule "\xe4" (constraint clearance (min 1mm)))\n', "cannot be read"),
}


# issue 782: a rules file whose severities cannot be read makes pcb_run_drc incomplete; one that is only not read in a value does not
UNREAD_SEVERITIES = {
    "a file that is not closed": "never closed",
    "a number without a unit": "a length without a unit",
    "a variable": "uses a variable the project does not set",
    "a folder": "could not be judged",
    "no UTF-8": "UnicodeDecodeError",
}


def _rules(pcb: Path, text: str | bytes | None, link: bool = False) -> None:
    path = pcb.with_suffix(".kicad_dru")
    if link:
        path.symlink_to("nowhere.kicad_dru")
    elif text is None:
        path.mkdir()
    else:
        write_layer.save_bytes(text.encode() if isinstance(text, str) else text, path, verify=lambda _p: None)


def _fab_rows(result: dict) -> dict[str, dict]:
    return {f["rule"]: f for f in result["findings"]}


def _edge_row(tools: Any, pcb: Path) -> dict:
    with tempfile.TemporaryDirectory() as out:
        result = tools("run_pre_order_check")(str(pcb), f"{out}/order", "not_applicable", "fixture")
    return result["items"]["copper_to_edge"]


def _fab_route(tools: Any, pcb: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """The router is stubbed: it adds nothing, so the fab comparison is of the board's own rules."""
    monkeypatch.setattr(krt, "run_kicad_routing_tools", lambda *_a, **_k: {"log": {}, "elapsed_s": 0, "exit_code": 0})
    monkeypatch.setattr(krt, "route_delta", lambda *_a: {
        "trace_specs": [], "via_specs": [], "removed_segment_count": 0, "removed_via_count": 0})
    monkeypatch.setattr(routing, "lost_copper", lambda *_a: [])  # the stub router writes no routed copy
    monkeypatch.setattr(routing, "_apply_specs", lambda *_a, **_k: None)
    result = tools("propose_route_with_retry")(
        str(pcb), max_attempts=1, backend="kicad_routing_tools", escalation="fab", manufacturer="jlcpcb",
        acknowledge_unmodeled_zone_risk=True)
    return result["manufacturability"]


@pytest.mark.usefixtures("outside")
@pytest.mark.parametrize(("value", "mm"), VALUES)
def test_every_tool_states_the_length_kicad_reads(
    tools: Any, board: Path, monkeypatch: pytest.MonkeyPatch, value: str, mm: float
) -> None:
    _rules(board, f'(version 1)\n(rule "r" (constraint clearance (min {value})) (constraint edge_clearance (min {value})))\n')
    said = pytest.approx(mm)

    [read] = tools("pcb_get_design_rules")([str(board)])["boards"]
    assert read["status"] == "complete" and [r["min_mm"] for r in read["custom_rules"]] == [said, said]
    assert read["effective_rules"]["clearance_mm"]["value_mm"] == said

    drc = tools("pcb_run_drc")(str(board), manufacturer="jlcpcb")
    assert drc["design_rules"]["effective_rules"]["clearance_mm"]["value_mm"] == said
    assert _fab_rows(drc["manufacturability"])["edge_clearance_mm"]["board_value_mm"] == said

    for name, args in PLACEMENT_CHECKS.items():
        applied = tools(name)(str(board), *args)["rules_applied"]
        assert applied["clearance_mm"] == {"value_mm": said, "source": "board_custom_rule:r"}, name

    [compared] = tools("pcb_check_manufacturability")([str(board)], "jlcpcb")["boards"]
    assert _fab_rows(compared)["edge_clearance_mm"]["board_value_mm"] == said
    assert _edge_row(tools, board)["rule_against_fab"]["board_value_mm"] == said
    assert _fab_rows(_fab_route(tools, board, monkeypatch))["edge_clearance_mm"]["board_value_mm"] == said


def test_the_last_of_two_conditions_counts(tools: Any, board: Path) -> None:
    _rules(board, "(version 1)\n(rule \"r\" (condition \"A.Type == 'Pad'\") (condition \"A.Type == 'Via'\")"
                  " (constraint hole_size (min 0.1mm)))\n")
    [rule] = tools("pcb_get_design_rules")([str(board)])["boards"][0]["custom_rules"]
    assert (rule["condition"], rule["canonical_rule"]) == ("A.Type == 'Via'", ["via_drill_mm"])
    rows = _fab_rows(tools("pcb_check_manufacturability")([str(board)], "jlcpcb")["boards"][0])
    label = "board_custom_rule:r"
    assert label in rows["via_drill_mm"]["board_candidates_mm"] and label not in rows["pth_drill_mm"]["board_candidates_mm"]


@pytest.mark.usefixtures("outside")
@pytest.mark.parametrize("fault", UNREAD)
def test_a_rules_file_that_is_not_read_in_full_is_named_and_no_rule_is_stated(
    tools: Any, board: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    text, why = UNREAD[fault]
    report = {**fx.EMPTY_REPORT, "violations": [{"type": "clearance", "severity": "error", "description": "one", "items": []}]}
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *_a, **_k: report)
    sound = krt.board_floor_overrides(board)
    _rules(board, text, link=fault == "a dangling link")
    file = board.with_suffix(".kicad_dru").name
    reasons: dict[str, str] = {}

    result = tools("pcb_get_design_rules")([str(board)])
    [read] = result["boards"]
    assert (result["status"], read["status"]) == ("partial", "incomplete")
    assert not {"netclasses", "effective_rules", "custom_rules", "project_rules_raw"} & read.keys()
    assert read["custom_rules_file"] == str(board.with_suffix(".kicad_dru"))
    reasons["pcb_get_design_rules"] = read["reason"]

    drc = tools("pcb_run_drc")(str(board), manufacturer="jlcpcb")
    uncopied = fault == "a dangling link"  # issue 927: the project is not copied, so the nets are not compared
    assert drc["status"] == ("incomplete" if fault in UNREAD_SEVERITIES or uncopied else "complete")
    assert (drc["net_comparison"]["status"] == "not_compared") is uncopied
    if fault in UNREAD_SEVERITIES:
        [cause] = drc["incomplete_reasons"]
        assert UNREAD_SEVERITIES[fault] in cause, cause
    else:
        assert "incomplete_reasons" not in drc
    assert drc["design_rules"]["status"] == drc["manufacturability"]["status"] == "incomplete"
    assert drc["design_rules"]["effective_rules"] is None
    assert [v["description"] for v in drc["violations"]] == ["one"] and drc["violation_count"] == 1
    [reasons["pcb_run_drc"]] = drc["design_rules"]["warnings"]
    reasons["pcb_run_drc, at the top"] = drc["design_rules_not_known"]

    for name, args in PLACEMENT_CHECKS.items():
        result = tools(name)(str(board), *args)
        assert result["status"] == "incomplete" and "rules_applied" not in result
        assert "use_board_rules=false" in result["reason"] and "custom rules are then not checked" in result["reason"]
        reasons[name] = result["reason"]
        own = tools(name)(str(board), *args, use_board_rules=False)  # the way out the reason names
        assert own["status"] == "complete"
        for part in {"silk_overlaps", "silk_edge"} & own.keys():  # their limit is the project's own
            assert "clearance_source" in own[part], part

    [compared] = tools("pcb_check_manufacturability")([str(board)], "jlcpcb")["boards"]
    assert compared["status"] == "incomplete" and "findings" not in compared
    reasons["pcb_check_manufacturability"] = compared["reason"]
    row = _edge_row(tools, board)
    assert row["state"] == "incomplete" and row["rule_against_fab"] is None
    reasons["run_pre_order_check"] = str(row)
    if text is not None:  # a folder or a dangling link cannot be copied for the trial
        graded = _fab_route(tools, board, monkeypatch)
        assert graded["status"] == "incomplete" and "findings" not in graded
        reasons["propose_route_with_retry"] = graded["reason"]
    assert all(file in reason and why in reason for reason in reasons.values()), reasons

    # who uses the .kicad_pro part only goes on as before
    assert krt.board_floor_overrides(board) == sound and sound["floors"]["clearance"] == 0.6
    assert connector_pin_labels._style(board, 0.15, None, None) == (0.15, 1.0, 0.15)


# kicad-cli 10.0.9 applies the first (1 mm, where its condition holds); for the second it ignores every rule of the file
@pytest.mark.usefixtures("outside")
@pytest.mark.parametrize("condition", ["A.Width + 0mm < 5mm", "A.noSuch('x')"])
def test_a_condition_that_is_not_read_stops_no_check_and_is_named(tools: Any, board: Path, condition: str) -> None:
    _rules(board, f'(version 1)\n(rule "odd" (condition "{condition}") (constraint clearance (min 3mm)))\n'
                  '(rule "edge" (constraint edge_clearance (min 0.5mm)))\n')
    [read] = tools("pcb_get_design_rules")([str(board)])["boards"]
    assert read["status"] == "partial" and "'odd'" in read["reason"] and "ignores every rule of the file" in read["reason"]
    assert [bool(r.get("condition_not_read")) for r in read["custom_rules"]] == [True, False]

    result = tools("pcb_check_collisions")(str(board), clearance_mm=10.0)  # the parts stand far apart
    [entry] = [e for e in result["not_applied"] if e["name"] == "odd"]
    assert (entry["condition"], entry["value_mm"]) == (condition, 3.0) and entry["condition_not_read"]
    marked = [f["may_be_overridden_by"] for f in result["rule_dependent"] if f["type"] == "pad_clearance"]
    assert marked and all(names == ["odd"] for names in marked)
    placed = tools("pcb_check_placement")(str(board))
    assert placed["rules_applied"]["clearance_mm"]["value_mm"] == 0.3 and placed["design_rules"]["status"] == "partial"  # not 3 mm

    [compared] = tools("pcb_check_manufacturability")([str(board)], "jlcpcb")["boards"]
    assert compared["board_rules_status"] == "partial" and "'odd'" in str(compared["board_rules_warnings"])
    shared._set(board, "board.design_settings.rules.min_copper_edge_clearance", 0.5)
    row = _edge_row(tools, board)
    assert row["rule_against_fab"]["verdict"] == "ok" and row["state"] == "incomplete"
    assert "not all of the board's own rules are known" in str(row)


_MIN = "(constraint clearance (min 1mm))"


@pytest.mark.parametrize(("rule", "said"), [
    # no listed rule would show the unread condition
    (f'(rule "r" (condition "A.noSuch()") (condition "A.Locked") {_MIN})', "A.noSuch"),
    ('(rule "r" (condition "A.noSuch()"))', "A.noSuch"),
    # the text itself is in doubt; KiCad loads the first two and drops the file for the third (variable not set)
    (f'(rule "r" (condition A.Locked) {_MIN})', "not one quoted string"),
    (f"(rule \"r\" (condition \"A.NetName != 'a\\d'\") {_MIN})", "an escape in a string"),
    (f"(rule \"r\" (condition \"A.NetClass != '${{X}}'\") {_MIN})", "a text variable"),
])
def test_a_condition_whose_text_or_rule_is_in_doubt_is_incomplete(tools: Any, board: Path, rule: str, said: str) -> None:
    _rules(board, f"(version 1)\n{rule}\n")
    [read] = tools("pcb_get_design_rules")([str(board)])["boards"]
    assert read["status"] == "incomplete" and said in read["reason"]
