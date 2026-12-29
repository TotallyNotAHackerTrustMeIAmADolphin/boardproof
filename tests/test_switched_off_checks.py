"""Issue 782: an answer that reads as "nothing found" names what a setting switched off.

One module-scoped project with two open pins is built through the tools; each case sets its severities through the
write layer's ``save_project``. KiCad's own lists come from the real ``kicad-cli``.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import drc_compare, dru, kicad_cli, muted_checks, write_layer
from boardproof import pre_order_check as poc
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import verification
from tests import test_pre_order_check as _pre
from tests import test_sheet_pins as _base
from tests._fixture_copy import copy_fixture
from tests.test_copper_width import board
from tests.test_pad_vias import ep, hole, part

pytestmark = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
stubbed = _pre.stubbed  # a fixture


def _verification_tools() -> dict:
    mcp = MCPServer("test")
    verification.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}


@pytest.fixture(scope="module")
def made(tmp_path_factory) -> Path:
    created = project_toolset._project_create(str(tmp_path_factory.mktemp("so") / "proj"), "demo")
    sch = Path(created["schematic_path"])
    assert _base._tools()["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"}])["status"] == "ok"
    return sch


@pytest.fixture
def sch(made: Path, tmp_path: Path) -> Path:
    copy_fixture(made.parent, tmp_path / "p")
    return tmp_path / "p" / made.name


def _set(sch: Path, change) -> None:
    path = sch.with_suffix(".kicad_pro")
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    write_layer.save_project(data, path)


def _erc(sch: Path, **severities: str) -> None:
    _set(sch, lambda d: d.setdefault("erc", {}).update(rule_severities=severities))


def _names(entries: list[dict]) -> set[str]:
    return {e["check"] for e in entries}


def test_the_erc_table_holds_the_keys_and_the_off_defaults_kicad_has(sch: Path) -> None:
    off = {check for check, level in muted_checks.ERC_DEFAULTS.items() if level == "ignore"}
    assert {c["key"] for c in kicad_cli.run_erc(sch)["ignored_checks"]} == off
    _erc(sch, **dict.fromkeys(muted_checks.ERC_DEFAULTS, "ignore"))
    assert {c["key"] for c in kicad_cli.run_erc(sch)["ignored_checks"]} == set(muted_checks.ERC_DEFAULTS)


def test_an_open_pin_with_its_check_off_is_not_no_findings_and_both_erc_tools_name_it(sch: Path) -> None:
    _erc(sch, pin_not_connected="ignore")
    project = _base._tools()["check_project"](str(sch), checks=None)
    single = _verification_tools()["sch_run_erc"](str(sch))
    assert project["no_findings"] is False and project["status"] == "ok", project.get("reason")
    for answer in (project, single):
        [entry] = answer["lowered_checks"]
        assert (entry["check"], entry["severity"], entry["kicad_default"]) == ("pin_not_connected", "ignore", "error")
        assert entry["description"] == "Pin not connected"
        assert "four_way_junction" in _names(answer["off_by_default"])
    item = poc._schematic_check(sch, None, False)
    assert item["state"] == "incomplete" and "pin_not_connected" in " ".join(item["reasons"])


def test_checks_off_by_default_leave_no_findings_and_a_lowered_one_does_not(sch: Path) -> None:
    tools = _base._tools()
    clean = sch.parent / "clean"
    empty = Path(project_toolset._project_create(str(clean), "empty")["schematic_path"])
    answer = tools["check_project"](str(empty))
    assert answer["no_findings"] is True and answer["off_by_default"] and answer["lowered_checks"] == [], answer
    _erc(empty, endpoint_off_grid="ignore")
    assert tools["check_project"](str(empty))["no_findings"] is False


def test_a_weakened_pin_conflict_map_is_named(sch: Path) -> None:
    matrix = [list(row) for row in muted_checks.ERC_PIN_MAP]
    matrix[1][1] = 0  # two outputs
    _set(sch, lambda d: d.setdefault("erc", {}).update(pin_map=matrix))
    found = muted_checks.erc_settings(sch, {"ignored_checks": []})
    [entry] = found["lowered_checks"]
    assert (entry["check"], entry["pins"], entry["severity"], entry["kicad_default"]) == ("pin_to_pin", ["output", "output"], "ignore", "error")
    matrix[1][1] = 7
    _set(sch, lambda d: d["erc"].update(pin_map=matrix))
    assert "incomplete_reasons" in muted_checks.erc_settings(sch, {"ignored_checks": []})


@pytest.mark.parametrize("report", [{}, {"ignored_checks": None}, {"ignored_checks": [{"description": "x"}]}])
def test_a_report_without_the_list_is_incomplete(sch: Path, report: dict) -> None:
    assert muted_checks.erc_settings(sch, report)["incomplete_reasons"]
    assert muted_checks.drc_settings(sch.with_suffix(".kicad_pcb"), report, "")["incomplete_reasons"]


def test_a_report_without_the_list_makes_both_erc_tools_incomplete(sch: Path, monkeypatch) -> None:
    monkeypatch.setattr(kicad_cli, "run_erc", lambda *_a, **_k: {"sheets": []})
    assert _verification_tools()["sch_run_erc"](str(sch))["status"] == "incomplete"
    project = _base._tools()["check_project"](str(sch), checks=["erc"])
    assert project["status"] == "incomplete" and project["ok"] is False and "ignored_checks" in project["reason"]


def test_pcb_run_drc_names_a_switched_off_check_and_counts_exclusions(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep()))
    write_layer.save_project({"board": {"design_settings": {"rule_severities": {"clearance": "ignore"}, "drc_exclusions": [["a", ""]]}}},
                             pcb.with_suffix(".kicad_pro"))
    run = _verification_tools()["pcb_run_drc"]
    answer = run(str(pcb))
    assert answer["status"] == "complete" and answer["excluded_count"] == 0, answer
    [entry] = answer["lowered_checks"]
    assert (entry["check"], entry["severity"], entry["kicad_default"]) == ("clearance", "ignore", "error") and entry["description"]
    assert "track_not_centered_on_via" in _names(answer["off_by_default"])
    assert run(str(pcb), severity_all=False)["excluded_not_listed"] == 1


def test_a_rule_that_lowers_a_check_and_a_clearance_of_zero_are_named(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep()))
    dru.save_probed(pcb, "(version 1)\n", ('(rule "mute" (severity ignore) (constraint clearance (min 0mm)))',))
    found = muted_checks.drc_settings(pcb, {"ignored_checks": []}, "")
    assert [(e["check"], e["set_by"]) for e in found["lowered_checks"]] == [("clearance", 'rule "mute"')]
    assert 'rule "mute"' in found["shorts_not_ruled_out"][0]


@pytest.mark.usefixtures("stubbed")
def test_the_pre_order_check_finds_an_open_hole_under_paste_and_an_erc_error(sch: Path, tmp_path: Path) -> None:
    pcb = board(tmp_path / "b", part("U1", ep(), hole(0, 0)))
    result = poc.run_pre_order_check(pcb, tmp_path / "order", parity="required", schematic_path=str(sch))
    assert result["states"]["vias_in_pads"] == "findings", result["items"]["vias_in_pads"]
    assert result["states"]["schematic_check"] == "findings", result["items"]["schematic_check"]
    assert "pin_not_connected" in result["items"]["schematic_check"]["reasons"][0]


def test_the_schematic_item_without_a_schematic(tmp_path: Path) -> None:
    missing = tmp_path / "none.kicad_sch"
    assert poc._schematic_check(missing, None, False)["state"] == "incomplete"
    assert poc._schematic_check(missing, "a board without a schematic", False)["state"] == "not_applicable"


def test_a_comparison_of_two_runs_names_the_checks_that_were_off() -> None:
    off = {"check": "clearance", "severity": "ignore", "kicad_default": "error", "set_by": "project"}
    run = {"violations": [], "unconnected_items": [], "schematic_parity": [], "lowered_checks": [off]}
    assert drc_compare.compare_drc_results(run, run)["lowered_checks"] == [off]
    assert drc_compare.compare_drc_results(run, {})["lowered_checks"] is None


def test_the_erc_levels_are_the_ones_kicad_wrote() -> None:
    """The golden board's project was saved by KiCad with its defaults (it predates same_local_global_power)."""
    path = Path(__file__).parent / "fixtures" / "golden_attiny1616_board" / "golden_attiny1616_board.kicad_pro"
    saved = json.loads(path.read_text(encoding="utf-8"))["erc"]["rule_severities"]
    assert saved == {k: v for k, v in muted_checks.ERC_DEFAULTS.items() if k != "same_local_global_power"}


# --- review 1 -------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["rule", "class"])
def test_a_single_run_never_says_it_looked_for_shorts_again(tmp_path: Path, how: str) -> None:
    pcb = board(tmp_path, part("U1", ep()))
    if how == "rule":
        dru.save_probed(pcb, "(version 1)\n", ('(rule "z" (constraint clearance (min 0mm)))',))
    else:
        write_layer.save_project({"net_settings": {"classes": [{"name": "Z", "clearance": 0.0}]}}, pcb.with_suffix(".kicad_pro"))
    [said] = muted_checks.drc_settings(pcb, {"ignored_checks": []}, "")["shorts_not_ruled_out"]
    assert "extra run" not in said and "verify_board" in said


def test_a_local_clearance_near_zero_is_named(tmp_path: Path) -> None:
    found = muted_checks.drc_settings(tmp_path / "b.kicad_pcb", {"ignored_checks": []}, "(pad (clearance 0.0001))")
    assert "local clearance" in found["shorts_not_ruled_out"][0]


def test_excluded_findings_are_counted_in_every_list() -> None:
    one, other = {"excluded": True}, {}
    report = {"violations": [one, other], "unconnected_items": [one], "schematic_parity": [one], "sheets": [{"violations": [one, other]}]}
    assert muted_checks.excluded_findings("x", "pcb", report, True) == {"excluded_count": 4}


def test_pcb_run_drc_without_the_list_is_incomplete(tmp_path: Path, monkeypatch) -> None:
    pcb = board(tmp_path, part("U1", ep()))
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *_a, **_k: {"violations": [], "unconnected_items": []})
    assert _verification_tools()["pcb_run_drc"](str(pcb))["status"] == "incomplete"


def test_pin_to_pin_switched_off_leaves_the_schematic_item_incomplete(sch: Path) -> None:
    _erc(sch, pin_to_pin="ignore")
    item = poc._schematic_check(sch, None, False)
    assert any("switched off" in r and "pin_to_pin" in r for r in item["reasons"]), item
    assert poc.STATES.index(item["state"]) >= poc.STATES.index("incomplete")


@pytest.mark.parametrize("answer", [
    {"status": "incomplete", "reason": "no plot"},
    {"status": "none_found", "summary": {"coverage_complete": False, "coverage_gaps": ["unmeasured"]}},
])
def test_holes_that_were_not_judged_are_incomplete(monkeypatch, answer: dict) -> None:
    monkeypatch.setattr(poc.pad_vias, "check_vias_in_pads", lambda *_a, **_k: answer)
    assert poc._vias_in_pads(Path("b"), "jlcpcb", lambda: (2, 1.0, None), False)["state"] == "incomplete"


@pytest.mark.parametrize("answer", [
    {"status": "refused", "reason": "no root"},
    {"status": "incomplete", "reason": "a sheet", "totals": {}, "sheets": [], "erc_unmapped": [], "no_findings": False},
])
def test_a_project_check_that_did_not_finish_is_incomplete(sch: Path, monkeypatch, answer: dict) -> None:
    monkeypatch.setattr(poc, "_check_project", lambda _root: answer)
    assert poc._schematic_check(sch, None, False)["state"] == "incomplete"


def test_a_comparison_of_runs_that_do_not_state_their_checks_is_not_none_found() -> None:
    run = {"status": "complete", "severity_all": True, "all_track_errors": True, "violations": [], "unconnected_items": [],
           "design_rules": {"status": "complete", "project_file": "b.kicad_pro", "rules_digest": "d"}}
    compare = _verification_tools()["compare_drc_results"]
    assert compare({**run, "lowered_checks": []}, {**run, "lowered_checks": []})["status"] == "none_found"
    answer = compare(run, run)
    assert answer["status"] == "incomplete" and answer["summary"]["coverage_complete"] is False
    assert any("lowered_checks" in r for r in answer["incomplete_reasons"])
