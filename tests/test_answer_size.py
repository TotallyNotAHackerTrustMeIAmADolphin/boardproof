"""Issue 792: a tool answer stays within ``output_detail.ANSWER_LIMIT``; nothing is lost and every cut is said.

The verdict, the reasons and the counts stand first and are never cut; the complete answer goes to a file."""

from __future__ import annotations

import asyncio
import json
import shutil
from collections import Counter
from functools import partial
from pathlib import Path

import pytest
from mcp.client.client import Client

from boardproof import output_detail, pre_order_check, verify_board, write_layer
from boardproof.server import build_server
from tests._fixture_copy import copy_fixture
from tests._kicad_faults import rewrite_bytes
from tests.test_gate_field import _call
from tests.test_pre_order_shift import RUNG1
from tests.test_verify_board_under_width import _clean_drc, _copy_base, _set_default_netclass, _touch_refill

VIAS, TRACKS, UNCONNECTED = 656, 128, 3000
LIMIT = output_detail.ANSWER_LIMIT


def _chars(answer: dict) -> int:
    return len(json.dumps(answer, indent=2))


@pytest.fixture
def answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "answers"
    monkeypatch.setenv(output_detail.ENV_VAR, str(folder))
    return folder


def _narrow_board(tmp_path: Path) -> Path:
    """VIAS vias below the class diameter and drill and TRACKS narrow tracks, built through the write layer."""
    from kicad_tools.sexp import parse_string

    pcb, pro = _copy_base(tmp_path)
    _set_default_netclass(pro, track_width=0.4, via_diameter=1.2, via_drill=0.6)
    root = write_layer.load(pcb)
    for n in range(VIAS):
        root.children.append(parse_string(
            f'(via (at {100 + n % 40} {100 + n // 40}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "VCC")'
            f' (uuid "00000000-0000-0000-0001-{n:012d}"))'))
    for n in range(TRACKS):
        root.children.append(parse_string(
            f'(segment (start {100 + n % 40} {130 + n // 40}) (end {100.5 + n % 40} {130 + n // 40}) (width 0.2)'
            f' (layer "F.Cu") (net "VCC") (uuid "00000000-0000-0000-0002-{n:012d}"))'))
    write_layer.save(root, pcb)
    return pcb


def _unrouted_drc(pcb: Path, **flags: object) -> dict:
    report = _clean_drc(pcb, **flags)  # type: ignore[arg-type]
    report["unconnected_items"] = [
        {"type": "unconnected_items", "severity": "error", "description": "Missing connection",
         "items": [{"description": f"Pad 1 [VCC] of R{n} on F.Cu", "pos": {"x": n, "y": 1.0}, "uuid": f"a{n}"},
                   {"description": f"Pad 2 [VCC] of R{n} on F.Cu", "pos": {"x": n, "y": 2.0}, "uuid": f"b{n}"}]}
        for n in range(UNCONNECTED)
    ]
    return report


@pytest.fixture
def big(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict, dict]:
    """``(board, pinned rules, the library result)`` with the MCP tool grading through the same runs."""
    pcb = _narrow_board(tmp_path)
    baseline = verify_board.snapshot_rules(pcb, drc=_clean_drc)
    graded = partial(verify_board.verify_board, drc=_unrouted_drc, refill=_touch_refill)
    result = graded(pcb, parity="not_applicable", parity_reason="test", baseline=baseline)
    monkeypatch.setattr(verify_board, "verify_board", graded)
    return pcb, baseline, result


async def _tool(pcb: Path, baseline: dict, **extra: object) -> dict:
    async with Client(build_server(), mode="auto") as client:
        return await _call(client, "verify_board", pcb_path=str(pcb), parity="not_applicable",
                           parity_reason="test", baseline=baseline, **extra)


@pytest.mark.asyncio
async def test_big_board_answer_fits_and_the_file_holds_every_item(big: tuple, answers: Path) -> None:
    pcb, baseline, library = big
    assert len(library["under_width"]["items"]) >= 800 and len(library["unconnected"]) == UNCONNECTED

    out = await _tool(pcb, baseline)

    assert _chars(out) <= LIMIT
    assert list(out)[:3] == ["verdict", "incomplete_reasons", "counts"]
    assert out["verdict"] == library["verdict"] and out["incomplete_reasons"] == library["incomplete_reasons"]
    whole = json.loads(Path(out["full_lists"]["path"]).read_text(encoding="utf-8"))
    assert Path(out["full_lists"]["path"]).parent == answers and pcb.parent not in answers.parents
    assert whole["unconnected"] == library["unconnected"]
    assert whole["under_width"]["items"] == library["under_width"]["items"]
    assert out["counts"]["unconnected"] == len(whole["unconnected"]) == UNCONNECTED
    total = len(library["under_width"]["items"])
    assert total >= 2 * VIAS + TRACKS  # the fixture has a few narrow tracks of its own
    assert out["counts"]["under_width"] == len(whole["under_width"]["items"]) == total
    assert out["truncated"]["unconnected"]["count"] == UNCONNECTED
    assert out["truncated"]["unconnected"]["shown"] == len(out["unconnected"]) < UNCONNECTED
    assert out["truncated"]["under_width.items"]["count"] == total
    groups = {(g["kind"], g["dimension"]): g for g in out["under_width"]["groups"]}
    assert {k: g["count"] for k, g in groups.items()} == {("via", "diameter"): VIAS, ("via", "drill"): VIAS, ("track", "width"): total - 2 * VIAS}
    assert groups[("track", "width")]["narrowest_mm"] == 0.2 and groups[("track", "width")]["required_mm"] == 0.4
    assert "start" in groups[("track", "width")]["examples"][0]


@pytest.mark.asyncio
async def test_detail_over_the_limit_gives_the_short_answer_and_the_file(big: tuple, answers: Path) -> None:
    pcb, baseline, library = big

    out = await _tool(pcb, baseline, detail=True)

    assert _chars(out) <= LIMIT
    assert "detail=true" in out["full_lists"]["why"]
    whole = json.loads(Path(out["full_lists"]["path"]).read_text(encoding="utf-8"))
    assert whole["unconnected"] == library["unconnected"]


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_written_is_said(big: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb, baseline, library = big
    blocker = tmp_path / "a-file"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv(output_detail.ENV_VAR, str(blocker))

    short = await _tool(pcb, baseline)
    assert _chars(short) <= LIMIT
    assert "path" not in short["full_lists"] and "detail=true" in short["full_lists"]["error"]
    assert short["truncated"]["unconnected"]["count"] == UNCONNECTED

    whole = await _tool(pcb, baseline, detail=True)
    assert len(whole["unconnected"]) == UNCONNECTED and len(whole["under_width"]["items"]) == len(library["under_width"]["items"])
    assert "truncated" not in whole and "error" in whole["full_lists"]


NO_PROJECT = Path(__file__).parent / "no-such-project"


def _limited(view: dict, **extra: object) -> dict:
    return output_detail.limited(view, project=NO_PROJECT, **extra)  # type: ignore[arg-type]


def test_a_small_answer_is_left_as_it_is(answers: Path) -> None:
    view = {"verdict": "PASS", "incomplete_reasons": [], "unconnected": []}

    assert _limited(view) == view
    assert not answers.exists()


@pytest.mark.parametrize("section", [
    {"new_key": [{"text": "x" * 100}] * 2000},
    {"nets": {f"N{n}": "Default" for n in range(5000)}},
    {"note": "y" * 90_000},
    {"a": {"b": {"c": [["z" * 50] * 100] * 100}}},
])
def test_any_shape_is_cut_with_a_flag_and_stays_complete_in_the_file(section: dict, answers: Path) -> None:
    out = _limited({"verdict": "FAIL", "incomplete_reasons": ["r"], **section})

    assert _chars(out) <= LIMIT
    assert out["truncated"] and out["verdict"] == "FAIL" and out["incomplete_reasons"] == ["r"]
    assert json.loads(Path(out["full_lists"]["path"]).read_text(encoding="utf-8"))[next(iter(section))] == section[next(iter(section))]


def test_what_cannot_be_cut_down_is_dropped_with_a_flag_and_nested_verdicts_stay(answers: Path) -> None:
    wide = {f"k{n}": {f"j{m}": "v" * 90 for m in range(90)} for n in range(90)}
    view = {"status": "findings", "items": {"gate": {"state": "findings", "verdict": "FAIL", "wide": wide}}, "other": wide}

    out = _limited(view)

    assert _chars(out) <= LIMIT
    gate = out["items"]["gate"]
    assert gate.pop(output_detail.CUT_KEY)["cut"] == {"wide": {"shown": 0, "total": len(wide)}}
    assert gate == {"state": "findings", "verdict": "FAIL"}
    assert out["truncated"]["other"] == {"count": len(wide), "shown": 0}


def test_reasons_are_never_cut_and_a_too_large_answer_says_so(answers: Path) -> None:
    reasons = [f"reason {n} " + "r" * 100 for n in range(600)]

    out = _limited({"verdict": "INCOMPLETE", "incomplete_reasons": reasons, "violations": [1] * 100})

    assert out["incomplete_reasons"] == reasons
    assert "over_size_limit" in out["full_lists"]


def test_only_the_newest_files_are_kept(answers: Path) -> None:
    paths = [_limited({"verdict": "FAIL", "list": ["x" * 100] * 600})["full_lists"]["path"]
             for _ in range(output_detail.KEPT_FILES + 3)]

    assert sorted(str(p) for p in answers.iterdir()) == sorted(paths[3:])


def test_counts_are_unknown_not_zero_for_a_board_that_was_not_graded() -> None:
    result = verify_board._incomplete_result("not_applicable", None, ["boom"])

    assert set(verify_board.answer_counts(result).values()) == {None}


def test_a_cut_pin_answer_is_refused_as_baseline(tmp_path: Path) -> None:
    pcb, _pro = _copy_base(tmp_path)
    baseline = verify_board.snapshot_rules(pcb, drc=_clean_drc) | {"truncated": {"net_settings": {"count": 9, "shown": 1}}}

    result = verify_board.verify_board(pcb, parity="not_applicable", parity_reason="test", baseline=baseline,
                                       drc=_clean_drc, refill=_touch_refill)

    assert result["verdict"] == "INCOMPLETE"
    assert any("baseline_path" in reason for reason in result["incomplete_reasons"])


@pytest.mark.asyncio
async def test_pin_rule_baseline_answer_fits(tmp_path: Path, answers: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb, _pro = _copy_base(tmp_path)
    pinned = {"rules_digest": "d" * 64, "baseline_path": str(tmp_path / "b.json"),
              "net_settings": {"netclass_assignments": {f"N{n}": "Default" for n in range(5000)}}}
    monkeypatch.setattr(verify_board, "pin_baseline_file", lambda _pcb: pinned)

    async with Client(build_server(), mode="auto") as client:
        out = await _call(client, "pin_rule_baseline", pcb_path=str(pcb))

    assert _chars(out) <= LIMIT + 500  # the gate field stands beside the answer
    assert out["baseline_path"] == pinned["baseline_path"] and out["rules_digest"] == pinned["rules_digest"]
    assert out["truncated"] and json.loads(Path(out["full_lists"]["path"]).read_text(encoding="utf-8")) == pinned


def _pre_order_complete(graded: dict) -> dict:
    rows = [{"reference": f"R{n}", "finding": "x" * 40} for n in range(300)]
    return {"status": "findings", "states": {"board_gate": "findings"},
            "items": {"board_gate": {"state": "findings", "reasons": ["FAIL"], "verdict": "FAIL",
                                     "verify_board": verify_board.shape_for_display(graded, detail=True)},
                      "bom_fields": {"state": "findings", "reasons": ["300 errors"], "lines": rows, "lines_count": 300},
                      "revision_marking": {"state": "warnings", "reasons": [], "file_names_undecided": {"3": [f"a{n}-r3" for n in range(9)]}}}}


def _pre_order_short(complete: dict, graded: dict) -> dict:
    items = complete["items"]
    return {"board_gate": {**items["board_gate"], "verify_board": verify_board.shape_for_display(graded, detail=False)},
            "bom_fields": {**items["bom_fields"], "lines": items["bom_fields"]["lines"][:20], "lines_truncated": True},
            "revision_marking": {**items["revision_marking"], "file_names_undecided": {"3": [f"a{n}-r3" for n in range(5)]}}}


def _without_marks(node: object) -> object:
    marks = ("truncated", "full_lists", output_detail.CUT_KEY)
    if isinstance(node, dict):
        return {k: _without_marks(v) for k, v in node.items() if k not in marks}
    return [_without_marks(v) for v in node] if isinstance(node, list) else node


def _held(complete: object, answer: object, truncated: dict, path: str = "") -> None:
    """Whatever differs from the complete answer is named in ``truncated``, at its path or above it."""
    if any(path == name or path.startswith((f"{name}.", f"{name}[")) for name in truncated):
        return
    if isinstance(complete, dict):
        assert isinstance(answer, dict), path
        for key, value in complete.items():
            name = f"{path}.{key}" if path else key
            if key in answer:
                _held(value, answer[key], truncated, name)
            else:  # grouped: its items stand in the examples, or the key is named
                assert name in truncated or not value or all(json.dumps(v) in json.dumps(answer) for v in value), name
    elif isinstance(complete, list):
        assert isinstance(answer, list) and len(answer) == len(complete), path
        for there, shown in zip(complete, answer, strict=True):
            _held(there, shown, truncated, f"{path}[]")
    else:
        assert complete == answer or path.endswith(("_truncated", "_cut")), path


@pytest.mark.parametrize("detail", [False, True])
def test_pre_order_answer_fits_names_every_cut_and_the_file_is_complete(detail: bool, big: tuple, answers: Path) -> None:
    _pcb, _baseline, graded = big
    complete = _pre_order_complete(graded) | {"gate": {"line": "no PASS"}}

    out = pre_order_check.tool_answer(complete | {"_short_items": _pre_order_short(complete, graded)}, detail=detail, project=NO_PROJECT)

    assert _chars(out) <= LIMIT and "_short_items" not in out
    assert json.loads(Path(out["full_lists"]["path"]).read_text(encoding="utf-8")) == complete
    # issue 847: the standard answer leaves a reason that a list holds out of its item; that is no cut
    held = complete if detail else {**complete, "items": pre_order_check._listed_once(complete["items"])}
    _held(held, _without_marks(out), out["truncated"])
    assert out["truncated"]["items.board_gate.verify_board.under_width.items"]["count"] == len(graded["under_width"]["items"])
    assert out["truncated"]["items.bom_fields.lines"]["count"] == 300
    assert out["items"]["bom_fields"]["lines_truncated"] is True
    assert out["truncated"]["items.revision_marking.file_names_undecided.3"]["count"] == 9


def test_a_cut_of_warnings_by_the_size_guard_sets_warnings_cut(answers: Path) -> None:
    warnings = [{"type": f"t{n}", "description": "d" * 1900} for n in range(18)]
    complete = {"verdict": "FAIL", "warnings": warnings, "warnings_cut": False, "warnings_total": 18,
                "unconnected": [{"net": "N", "items": ["i" * 100]}] * 3000}
    view = {k: v for k, v in complete.items() if k != "warnings"} | {
        "warnings_grouped": [{"type": w["type"], "count": 1, "examples": [w]} for w in warnings]}

    out = output_detail.limited(complete, view, project=NO_PROJECT)

    assert len(out["warnings_grouped"]) < 18 or any(not g["examples"] for g in out["warnings_grouped"])
    assert out["warnings_cut"] is True and out["truncated"]["warnings"]["count"] == 18


@pytest.mark.asyncio
async def test_the_pre_order_tool_asks_for_both_and_counts_the_gate_field(
        tmp_path: Path, answers: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb, _pro = _copy_base(tmp_path)
    asked: list[object] = []

    def fake(_pcb: str, _out: str, **kwargs: object) -> dict:
        asked.append((kwargs["detail"], kwargs["also_short"]))
        lines = [{"reference": f"R{n}", "finding": "x" * 200} for n in range(300)]
        item = {"state": "findings", "reasons": [], "lines": lines, "lines_count": 300}
        return {"status": "findings", "states": {}, "items": {"bom_fields": item},
                "_short_items": {"bom_fields": {**item, "lines": lines[:20]}}}

    monkeypatch.setattr(pre_order_check, "run_pre_order_check", fake)
    async with Client(build_server(), mode="auto") as client:
        await _call(client, "load_toolset", name="manufacturing")
        out = await _call(client, "run_pre_order_check", pcb_path=str(pcb), output_dir=str(tmp_path / "out"),
                          parity="not_applicable", parity_reason="test")

    assert asked == [(True, True)]
    assert "gate" in out and _chars(out) <= LIMIT and len(out["items"]["bom_fields"]["lines"]) == 20
    whole = json.loads(Path(out["full_lists"]["path"]).read_text(encoding="utf-8"))
    assert len(whole["items"]["bom_fields"]["lines"]) == 300 and "gate" in whole


def test_the_default_items_are_the_librarys_and_each_check_runs_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = tmp_path / "board" / "b.kicad_pcb"
    copy_fixture(RUNG1.parent, pcb.parent)
    shutil.copy(RUNG1, pcb)
    shutil.copy(Path(__file__).parent / "fixtures" / "simple_led.kicad_sch", pcb.with_suffix(".kicad_sch"))  # so check_project is asked
    calls: Counter = Counter()

    def counted(name: str, real: object) -> object:
        def run(*a: object, **k: object) -> object:
            calls[name] += 1
            return real(*a, **k)  # type: ignore[operator]
        return run

    graded = partial(verify_board.verify_board, drc=_clean_drc, refill=_touch_refill)
    findings = [{"kind": "open_via", "n": n} for n in range(output_detail.FINDINGS_LIMIT + 7)]
    vias = {"status": "findings", "summary": {"findings": len(findings), "coverage_complete": True}, "findings": findings}
    for module, name, real in (
            (verify_board, "verify_board", graded), (pre_order_check.pad_vias, "check_vias_in_pads", lambda *_a, **_k: vias),
            (pre_order_check.decoupling_check, "check_decoupling_placement", pre_order_check.decoupling_check.check_decoupling_placement),
            (pre_order_check, "_check_project", lambda *_a: {"status": "error", "reason": "stub"}),
            (pre_order_check.bom_lcsc, "check_bom", pre_order_check.bom_lcsc.check_bom),
            (pre_order_check.copper_edge, "find_copper_outside_edge", pre_order_check.copper_edge.find_copper_outside_edge)):
        monkeypatch.setattr(module, name, counted(name, real))
    run = partial(pre_order_check.run_pre_order_check, pcb, parity="not_applicable", parity_reason="test")

    library = run(tmp_path / "out_a")
    once = dict(calls)
    calls.clear()
    both = run(tmp_path / "out_b", detail=True, also_short=True)

    def same(items: dict, out: str) -> str:
        return json.dumps(items, sort_keys=True, default=str).replace(str(tmp_path / out), "OUT")

    short = both["_short_items"]
    for name in ("board_gate", "vias_in_pads", "bom_fields", "silkscreen_minimums", "decoupling_distance", "copper_to_edge",
                 "revision_marking", "schematic_check"):
        ours, theirs = short[name], library["items"][name]
        if name == "board_gate":  # the runs' seconds differ between two runs
            ours, theirs = ({**d, "verify_board": {**d["verify_board"], "progress": None}} for d in (ours, theirs))
        assert same(ours, "out_b") == same(theirs, "out_a"), name
    assert dict(calls) == once and calls["check_decoupling_placement"] == 1 and calls["verify_board"] == 1
    assert calls["_check_project"] == 1 and set(calls.values()) == {1}, calls
    rows = both["items"]["decoupling_distance"]["capacitors"]["items"]
    assert rows and all("pairs" in row for row in rows)
    assert len(both["items"]["vias_in_pads"]["findings"]) == len(findings)
    assert len(short["vias_in_pads"]["findings"]) == output_detail.FINDINGS_LIMIT


def test_the_pin_answer_keeps_its_path_when_whole_sections_go(tmp_path: Path, answers: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wide = {f"k{n}": {f"j{m}": "v" * 90 for m in range(90)} for n in range(90)}
    pinned = {"rules_digest": "d" * 64, "baseline_path": str(tmp_path / "b.json"), "constraints": wide}
    monkeypatch.setattr(verify_board, "pin_baseline_file", lambda _pcb: pinned)
    pcb, _pro = _copy_base(tmp_path)

    out = asyncio.run(_pin(pcb))

    assert out["baseline_path"] == pinned["baseline_path"] and out["rules_digest"] == pinned["rules_digest"]
    assert "constraints" not in out and _chars(out) <= LIMIT


async def _pin(pcb: Path) -> dict:
    async with Client(build_server(), mode="auto") as client:
        return await _call(client, "pin_rule_baseline", pcb_path=str(pcb))


@pytest.mark.parametrize("where", ["relative", "inside the project"])
def test_a_folder_that_is_relative_or_inside_the_project_takes_no_file(
        where: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(output_detail.ENV_VAR, "answers" if where == "relative" else str(tmp_path / "answers"))

    out = output_detail.limited({"verdict": "FAIL", "list": ["x" * 100] * 600}, project=tmp_path)

    assert "path" not in out["full_lists"] and where.split()[0] in out["full_lists"]["error"]
    assert not (tmp_path / "answers").exists()


def test_unreadable_stored_fill_has_no_zone_count() -> None:
    result = {"runs": 3, "stored_fill": {"status": "unreadable", "zones": []}}

    assert verify_board.answer_counts(result)["stored_fill_zones"] is None


def test_nets_that_were_not_compared_are_counted_as_unknown() -> None:
    result = {"runs": 3, "net_propagation_checked": False, "net_differences": [], "nets_assigned_by_kicad": [],
              "unconnected": [], "violations": [], "warnings": []}

    counts = verify_board.answer_counts(result)

    assert counts["net_differences"] is None and counts["nets_assigned_by_kicad"] is None
    assert counts["unconnected"] == 0


def test_a_cut_baseline_beside_a_baseline_path_is_still_refused_as_both(tmp_path: Path) -> None:
    pcb, _pro = _copy_base(tmp_path)

    result = verify_board.verify_board(pcb, parity="not_applicable", parity_reason="test", baseline={"truncated": {}},
                                       baseline_path=str(tmp_path / "pin.json"), drc=_clean_drc, refill=_touch_refill)

    assert result["verdict"] == "INCOMPLETE"
    assert any("exactly one" in reason for reason in result["incomplete_reasons"])


def test_a_long_text_and_a_large_map_are_cut_themselves(answers: Path) -> None:
    out = _limited({"verdict": "FAIL", "note": "y" * 90_000, "nets": {f"N{n}": "Default" for n in range(5000)}})

    assert out["truncated"]["note"] == {"count": 90_000, "shown": len(out["note"])}
    assert out["truncated"]["nets"] == {"count": 5000, "shown": len(out["nets"])}
    assert 0 < len(out["nets"]) < 5000


def test_nested_reasons_are_not_cut(answers: Path) -> None:
    reasons = [f"reason {n}" for n in range(200)]

    out = _limited({"status": "findings", "items": {"gate": {"reasons": reasons, "rows": ["x" * 100] * 1000}}})

    assert out["items"]["gate"]["reasons"] == reasons and len(out["items"]["gate"]["rows"]) < 1000


def test_identical_objects_of_a_grouped_list_are_counted_one_by_one() -> None:
    same = {"type": "silk", "n": 1}

    cut = output_detail.differences({"items": [same] * 5}, {"groups": [{"examples": [same] * 3}]})

    assert cut["items"] == {"count": 5, "shown": 3}


def test_a_cut_in_warnings_since_pin_does_not_set_warnings_cut(answers: Path) -> None:
    out = _limited({"verdict": "FAIL", "warnings_cut": False, "warnings_since_pin": {"rows": ["x" * 100] * 1000}})

    assert out["truncated"]["warnings_since_pin.rows"]["count"] == 1000 and out["warnings_cut"] is False


def test_every_section_the_size_guard_cut_says_so_itself_and_no_other(answers: Path) -> None:
    cut_key = output_detail.CUT_KEY
    view = {"verdict": "FAIL", "incomplete_reasons": [], "whole": {"rows": [1, 2], "all_listed": True, "returned": 2, "truncated": False},
            "capacitors": {"items": [{"ref": f"C{n}", "text": "x" * 200} for n in range(400)], "total": 400,
                           "all_listed": True, "returned": 400, "truncated": False}}

    out = _limited(view)

    section = out["capacitors"]
    assert next(iter(section)) == cut_key and "before the size limit" in section[cut_key]["note"]
    assert section[cut_key]["cut"] == {"items": {"shown": len(section["items"]), "total": 400}}
    assert not {"all_listed", "returned", "truncated"} & set(section) and section["total"] == 400
    assert out["whole"] == view["whole"]  # a section without a cut has no entry and keeps its claims


def test_a_change_during_the_run_is_said_once_in_every_item(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = tmp_path / "board" / "b.kicad_pcb"
    copy_fixture(RUNG1.parent, pcb.parent)
    shutil.copy(RUNG1, pcb)
    stamps = iter(range(100))
    monkeypatch.setattr(pre_order_check, "_snapshot", lambda *_a: [(str(next(stamps)), "p")])
    monkeypatch.setattr(verify_board, "verify_board", partial(verify_board.verify_board, drc=_clean_drc, refill=_touch_refill))
    monkeypatch.setattr(pre_order_check, "_check_project", lambda *_a: {"status": "error", "reason": "stub"})

    out = pre_order_check.run_pre_order_check(pcb, tmp_path / "order", parity="not_applicable", parity_reason="test",
                                              detail=True, also_short=True)

    for items in (out["items"], out["_short_items"]):
        for name, item in items.items():
            assert sum("changed during the run" in reason for reason in item["reasons"]) == 1, name


@pytest.mark.parametrize("also_short", [False, True])
def test_a_board_changed_during_the_gate_and_put_back_is_noticed(
        also_short: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = tmp_path / "board" / "b.kicad_pcb"
    copy_fixture(RUNG1.parent, pcb.parent)
    shutil.copy(RUNG1, pcb)
    original = pcb.read_bytes()
    graded = partial(verify_board.verify_board, drc=_clean_drc, refill=_touch_refill)
    real_bom = pre_order_check.bom_lcsc.check_bom

    def gate_on_changed_bytes(*a: object, **k: object) -> dict:
        rewrite_bytes(pcb, lambda b: b + b"\n")
        return graded(*a, **k)

    def put_back(*a: object, **k: object) -> dict:
        rewrite_bytes(pcb, lambda _b: original)
        return real_bom(*a, **k)

    monkeypatch.setattr(verify_board, "verify_board", gate_on_changed_bytes)
    monkeypatch.setattr(pre_order_check.bom_lcsc, "check_bom", put_back)
    monkeypatch.setattr(pre_order_check, "_check_project", lambda *_a: {"status": "error", "reason": "stub"})

    out = pre_order_check.run_pre_order_check(pcb, tmp_path / "order", parity="not_applicable", parity_reason="test",
                                              detail=also_short, also_short=also_short)

    assert "_graded" not in out
    assert any("changed during the run" in reason for reason in out["items"]["board_gate"]["reasons"])
