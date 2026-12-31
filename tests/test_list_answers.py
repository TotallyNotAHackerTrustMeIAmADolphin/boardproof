"""Issue 868: the checks with long lists answer short, with every kind, every reason and every count, and name the file."""

from __future__ import annotations

import importlib
import json
import shutil
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import list_answer, output_detail
from boardproof.toolsets import verification

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _answers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(output_detail.ENV_VAR, str(tmp_path / "answers"))


def _f(n: int, **more: object) -> dict:
    return {"reference": f"R{n}", "text": f"finding {n} " + "x" * 120, **more}


def _many(n: int, key: str, values: tuple, **more: object) -> list[dict]:
    return [_f(i, **{key: values[i % len(values)]}, **more) for i in range(n)]


def _missed(n: int = 40) -> list[dict]:
    return [{"reference": f"U{i}", "reason": ("unread footprint" if i % 2 else "no readable copper")} for i in range(n)]


# One made-up result per tool, in the shape of the tool's own: several hundred findings of several kinds and an unread part.
def _results() -> dict[str, dict]:
    silk = _many(100, "layer", ("F.SilkS",))
    return {
        "sch_run_erc": {
            "violations": _many(100, "type", ("pin_to_pin",), severity="error") + _many(400, "type", ("a", "b", "c"), severity="warning")
            + _many(5, "type", ("a",), severity="warning", excluded=True),
            "groups": _many(100, "rule", ("same_item",)), "grouping": {"status": "ok", "ungrouped_indexes": list(range(300))},
            "lowered_checks": [{"check": "not read"}],
        },
        "report_critical_nets": {
            "nets": [{"net": f"N{i}", "vias": i, "neighbours": ["n" * 300]} for i in range(300)],
            "lines": ["l" * 80] * 600, "incomplete_reasons": [f"N{i}: track on an inner layer" for i in range(300)] + ["a zone is unread"],
            "unknown_nets": [f"X{i}" for i in range(40)], "unreadable": ["segment 7 has no width"],
        },
        "pcb_check_collisions": {
            "collision_count": 300, "collisions": _many(300, "type", ("courtyard_overlap", "pad_clearance"), severity="error"),
            "rule_dependent": _many(100, "type", ("pad_clearance",), severity="error"), "groups": _many(100, "type", ("courtyard_overlap",)),
            "silk_overlaps": {"status": "partial", "overlaps": silk, "not_checked": _missed()},
            "silk_edge": {"status": "complete", "findings": silk, "not_checked": []},
            "copper_edge": {"status": "complete", "findings": _many(20, "kind", ("via",))},
            "not_applied": [{"name": f"rule{i}", "reason": "condition or layer limits it"} for i in range(60)],
        },
        "check_ground_copper_paths": {
            "ics": {"total": 100, "pairs_cut": False, "items": _many(100, "status", ("ok", "long_path"), pairs=[{"p": "p" * 200}] * 2)},
            "capacitors": {"total": 300, "pairs_cut": False, "items": _many(300, "status", ("no_copper_path", "incomplete", "ok"))},
            "skipped": _missed(), "classification": {"capacitors": [f"C{i}" for i in range(500)], "ics": ["U1"]},
        },
        "check_decoupling_placement": {
            "capacitors": {"total": 400, "items": _many(400, "status", ("too_far", "different_side", "ok"))},
            "skipped": _missed(),
            "classification": {
                "excluded_by_reference_rule_on_supply_nets": [f"J{i}" for i in range(200)], "unclassified_shared_nets": [{"net": "VX", "capacitors": ["C1"]}],
                "unrecognised_voltage_nets": ["5VREG"], "capacitors": [f"C{i}" for i in range(500)], "ics": [f"U{i}" for i in range(100)],
            },
        },
        "report_clearance_coverage": {
            "net_pairs": {"total": 900, "items": _many(400, "source", ("netclass", "rule", "board_minimum"), checked=True)
                          + _many(30, "source", ("rule",), checked=False)},
            "rules": _many(100, "name", ("r",)), "classes": [{"name": f"c{i}", "nets": ["n"] * 100} for i in range(100)],
            "partial_reasons": ["a rule could not be read"],
        },
        "check_vias_in_pads": {
            "findings": _many(400, "kind", ("open_hole_under_paste", "free_via_in_pad", "thin_mask_beside_hole")),
            "pads": _many(100, "side", ("front",), hole_list=[{"h": "h" * 100}]),
            "large_pads_without_holes": {"count": 300, "pads": [f"C{i}.1" for i in range(300)]},
            "unmeasured": [{"item": "L1.1", "reason": "a custom pad outline is not supported"}],
        },
        "pcb_check_placement": {
            "violation_count": 400, "violations": _many(400, "type", ("courtyard_overlap", "edge_clearance"), severity="warning"),
            "rule_dependent": _many(100, "type", ("pad_clearance",), severity="error"), "groups": _many(100, "type", ("courtyard_overlap",)),
            "not_applied": [{"name": "r", "reason": "larger than Default"}] * 50,
            "design_rules": {"status": "complete", "effective_rules": {"clearance_mm": "z" * 200}, "warnings": []},
        },
        "find_default_class_power_nets": {
            "findings": [{"net": f"+{i}V", "kind": "supply", "track_width_rules": []} for i in range(400)],
            "unmeasured": _missed(), "driver_parts": [{"reference": "U1"}], "ignored_nets": ["GND"],
            "incomplete_reasons": ["no .kicad_pro of the board's own"],
        },
        "check_testpoint_distances": {
            "rows": _many(400, "result", ("finding", "unknown", "clear")), "solder_notes": _many(100, "net", ("A",)),
            "refused": [{"reference": "TP9", "reason": "not a test point"}], "unread": _missed(),
        },
        "find_cut_off_zone_areas": {
            "areas": _many(400, "proposed_via", ({"x": 1}, None)), "net_layers": _many(20, "status", ("ok",)),
            "unreadable": ["a curve on F.Cu"], "unknown_nets": ["NOPE"],
        },
    }


def _at(node: dict, path: str) -> object:
    for key in path.split("."):
        node = node[key]
    return node


@pytest.mark.parametrize("tool", sorted(list_answer.TOOLS))
def test_a_long_result_keeps_every_kind_reason_and_count(tool: str, tmp_path: Path) -> None:
    table = list_answer.TOOLS[tool]
    complete = {"status": "incomplete", "summary": {"skipped": 7}, "counts_by_kind": {"k": 9}, **_results()[tool]}
    short = list_answer.answer(tool, complete, project=tmp_path / "project", detail=False)
    assert output_detail.size(short) <= list_answer.LIMIT
    assert json.loads(Path(short["full_lists"]["path"]).read_text("utf-8")) == complete
    for key in ("status", "summary", "counts_by_kind", "lowered_checks", "partial_reasons"):
        assert short.get(key) == complete.get(key)
    if "incomplete_reasons" in complete and tool != "report_critical_nets":
        assert short["incomplete_reasons"] == complete["incomplete_reasons"]
    for spec in table.lists:
        items = _at(complete, spec.path)
        if isinstance(spec, list_answer.Findings):
            rows = {(r["severity"], r["kind"]): r["count"] for r in short["finding_kinds"] if r["list"] == spec.path}
            expected: dict = {}
            for item in items:
                key = (str(spec.severity(item)), str(spec.kind(item)))
                expected[key] = expected.get(key, 0) + 1
            assert rows == expected
        if isinstance(spec, list_answer.Missed):
            rows_of = [r for r in short.get("not_checked_by_reason", []) if r["list"] == spec.path]
            assert sum(r["count"] for r in rows_of) == len(items), spec.path
        if not isinstance(spec, list_answer.Missed):
            listed = short.get("listed", {}).get(spec.path, [])
            assert len(listed) + short["left_out"].get(spec.path, 0) == len(items), spec.path
            gone = table.item_fields_left_out.get(spec.path, ())
            whole = [list_answer._slim(item, gone) for item in items]  # noqa: SLF001
            assert all(item in whole for item in listed), "a listed item is whole"
    reasons = {r["reason"] for r in short.get("not_checked_by_reason", [])}
    for spec in table.lists:
        if isinstance(spec, list_answer.Missed):
            for item in _at(complete, spec.path):
                reason = item["reason"] if isinstance(item, dict) and "reason" in item else spec.reason
                if reason:
                    assert reason in reasons
                elif isinstance(item, str):
                    assert item.partition(": ")[2] in reasons or item in reasons


def test_errors_are_listed_before_warnings_and_every_kind_gets_an_item(tmp_path: Path) -> None:
    complete = {"status": "complete", **_results()["sch_run_erc"]}
    complete["violations"] = complete["violations"][98:]  # two errors, so that warnings have room too
    listed = list_answer.answer("sch_run_erc", complete, project=tmp_path / "p", detail=False)["listed"]["violations"]
    severities = [v["severity"] for v in listed]
    assert severities[0] == "error" and severities == sorted(severities, key=("error", "warning", "excluded").index)
    assert {v["type"] for v in listed} >= {"pin_to_pin", "a", "b", "c"}


def test_the_net_reasons_of_critical_nets_are_one_row(tmp_path: Path) -> None:
    short = list_answer.answer("report_critical_nets", {"status": "incomplete", **_results()["report_critical_nets"]},
                               project=tmp_path / "p", detail=False)
    rows = {r["reason"]: r["count"] for r in short["not_checked_by_reason"]}
    assert rows["track on an inner layer"] == 300 and rows["a zone is unread"] == 1


def test_detail_short_results_and_a_missing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "project"
    small = {"status": "findings", "areas": [{"proposed_via": None}]}
    assert list_answer.answer("find_cut_off_zone_areas", small, project=project, detail=False) == small
    assert not (tmp_path / "answers").exists()
    mid = {"status": "findings", "areas": _many(60, "proposed_via", (None,))}
    assert list_answer.answer("find_cut_off_zone_areas", mid, project=project, detail=True) is mid
    huge = {"status": "findings", "areas": _many(600, "proposed_via", (None,))}
    assert "why" in list_answer.answer("find_cut_off_zone_areas", huge, project=project, detail=True)["full_lists"]
    fixed = {"status": "findings", "areas": _many(600, "proposed_via", (None,)), "note": "n" * 9000}
    short = list_answer.answer("find_cut_off_zone_areas", fixed, project=project, detail=False)
    assert short["note"] == fixed["note"] and "over_size_limit" in short["full_lists"]
    monkeypatch.setenv(output_detail.ENV_VAR, str(project / "inside"))
    nofile = list_answer.answer("find_cut_off_zone_areas", huge, project=project, detail=False)
    assert "detail=true" in nofile["left_out"]["how_to_get"] and "path" not in nofile["full_lists"]
    assert list_answer.answer("find_cut_off_zone_areas", huge, project=project, detail=True)["areas"] == huge["areas"]


def test_a_view_with_a_shortened_list_and_no_flag_is_not_given_as_whole(tmp_path: Path) -> None:
    complete = {"status": "complete", "not_applied": [{"name": f"r{i}", "reason": "larger"} for i in range(400)]}
    view = {"status": "complete", "not_applied": complete["not_applied"][:2]}
    out = list_answer.answer("pcb_check_placement", complete, project=tmp_path / "p", detail=False, view=view)
    assert "full_lists" in out and out["not_checked_by_reason"][0]["count"] == 400


def test_a_view_that_says_it_is_truncated_is_not_given_as_whole(tmp_path: Path) -> None:
    complete = {"status": "complete", "note": "n" * 8000}
    view = {"status": "complete", "findings_truncated": True}
    assert "full_lists" in list_answer.answer("check_vias_in_pads", complete, project=tmp_path / "p", detail=False, view=view)


@pytest.mark.parametrize(("tool", "module", "name"), [
    ("check_vias_in_pads", "pad_vias", "check_vias_in_pads"),
    ("check_ground_copper_paths", "copper_path_check", "check_ground_copper_paths"),
    ("check_testpoint_distances", "testpoint_distance", "check_testpoint_distances"),
    ("find_default_class_power_nets", "default_class_nets", "find_default_class_power_nets"),
])
def test_the_tool_asks_its_function_for_every_item(tool: str, module: str, name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list = []

    def fake(*args: object, **kwargs: object) -> dict:
        asked.append(kwargs.get("detail", args[-1]))
        return {"status": "error"}

    monkeypatch.setattr(importlib.import_module(f"boardproof.{module}"), name, fake)
    mcp = MCPServer("test")
    verification.build(mcp)
    next(t.fn for t in mcp._tool_manager.list_tools() if t.name == tool)(str(tmp_path / "b.kicad_pcb"))  # noqa: SLF001
    assert asked == [True]


def test_a_short_answer_without_the_pairs_says_the_rows_were_cut(tmp_path: Path) -> None:
    rows = [{"status": "ok", "pairs_total": 2, "pairs_cut": False, "pairs": [{"p": "p" * 9000}] * 2}]
    complete = {"status": "ok", "ics": {"total": 1, "pairs_cut": False, "items": rows}, "capacitors": {"total": 0, "pairs_cut": False, "items": []}}
    out = list_answer.answer("check_ground_copper_paths", complete, project=tmp_path / "p", detail=False)
    assert out["ics"]["pairs_cut"] is True and out["ics"]["items"][0]["pairs_cut"] is True and "pairs" not in out["ics"]["items"][0]


def test_each_tool_writes_its_long_answer_to_the_file_with_the_same_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every tool is wired: with no room at all the answer is short, the file holds the result and every list of TOOLS is in it."""
    project = tmp_path / "project"
    project.mkdir()
    for src in FIXTURES.glob("simple_led.*"):
        shutil.copy(src, project / src.name)
    mcp = MCPServer("test")
    verification.build(mcp)
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # noqa: SLF001
    paths = {name: str(project / ("simple_led.kicad_sch" if name == "sch_run_erc" else "simple_led.kicad_pcb")) for name in list_answer.TOOLS}
    for name in sorted(list_answer.TOOLS):
        args = (paths[name], ["GND"]) if name == "report_critical_nets" else (paths[name],)
        usual = tools[name](*args)
        monkeypatch.setattr(list_answer, "BUDGET", 0)
        short = tools[name](*args)
        monkeypatch.undo()
        monkeypatch.setenv(output_detail.ENV_VAR, str(tmp_path / "answers"))
        assert "full_lists" in short and short["status"] == usual["status"], (name, short)
        complete = json.loads(Path(short["full_lists"]["path"]).read_text("utf-8"))
        assert complete["status"] == usual["status"]
        for spec in list_answer.TOOLS[name].lists:
            assert isinstance(list_answer._get(complete, spec.path), list), (name, spec.path)  # noqa: SLF001
