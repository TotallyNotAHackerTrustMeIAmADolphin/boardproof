"""compare_drc_results (src/boardproof/drc_compare.py; GitHub issue 311).

Pure comparison of two pcb_run_drc results; the inputs are hand-built dicts in kicad-cli's DRC JSON shape.
"""

from __future__ import annotations

import copy
import shutil
from pathlib import Path

from boardproof import drc_compare

RULES = {
    "status": "complete",
    "project_file": "/a/board.kicad_pro",
    "rules_digest": "d1",
    "custom_rules_file": None,
    "netclass_count": 1,
    "custom_rule_count": 0,
    "effective_rules": {"min_clearance": 0.2},
    "warnings": [],
}


def item(desc: str, x: float, y: float, uuid: str = "u") -> dict:
    return {"description": desc, "pos": {"x": x, "y": y}, "uuid": uuid}


def v(kind: str, *items: dict) -> dict:
    return {"type": kind, "severity": "error", "description": kind, "items": list(items)}


def run(violations=(), unconnected=(), rules=RULES, status="complete", severity_all=True, all_track_errors=True) -> dict:
    return {
        "status": status,
        "severity_all": severity_all,
        "all_track_errors": all_track_errors,
        "violations": list(violations),
        "unconnected_items": list(unconnected),
        "design_rules": copy.deepcopy(rules),
    }


CLR = v("clearance", item("Track A", 1, 2), item("Pad B", 1.5, 2))


def test_an_unchanged_violation_is_existing_and_a_new_one_is_new() -> None:
    new = v("silk_over_copper", item("Text R1", 5, 5))
    r = drc_compare.compare_drc_results(run([CLR]), run([copy.deepcopy(CLR), new]))
    assert r["status"] == "findings" and r["summary"]["coverage_complete"] is True
    assert [e["type"] for e in r["new"]] == ["silk_over_copper"]
    assert [e["type"] for e in r["existing"]] == ["clearance"]
    assert r["resolved"] == []
    assert r["summary"]["new"] == 1 and r["summary"]["existing"] == 1
    assert r["lines"] == sorted(r["lines"]) and r["lines"][0].startswith("existing\t")


def test_nothing_new_is_none_found_and_a_gone_violation_is_resolved() -> None:
    r = drc_compare.compare_drc_results(run([CLR], [v("unconnected_items", item("Pad 1", 0, 0))]), run([CLR]))
    assert r["status"] == "none_found"
    assert [e["type"] for e in r["resolved"]] == ["unconnected_items"]


def test_uuid_and_item_order_do_not_matter_but_position_does() -> None:
    swapped = v("clearance", item("Pad B", 1.5, 2, "other"), item("Track A", 1, 2, "x"))
    assert drc_compare.compare_drc_results(run([CLR]), run([swapped]))["status"] == "none_found"
    moved = v("clearance", item("Track A", 1, 2.1), item("Pad B", 1.5, 2))
    assert drc_compare.compare_drc_results(run([CLR]), run([moved]))["summary"]["new"] == 1


def test_type_and_section_are_part_of_the_match() -> None:
    other_type = v("hole_clearance", item("Track A", 1, 2), item("Pad B", 1.5, 2))
    assert drc_compare.compare_drc_results(run([CLR]), run([other_type]))["summary"]["new"] == 1
    assert drc_compare.compare_drc_results(run([CLR]), run([], [CLR]))["summary"]["new"] == 1


def test_duplicates_match_one_to_one() -> None:
    r = drc_compare.compare_drc_results(run([CLR]), run([CLR, CLR]))
    assert (r["summary"]["existing"], r["summary"]["new"]) == (1, 1)


def test_an_item_that_cannot_be_matched_counts_as_new_and_coverage_is_incomplete() -> None:
    broken = {"type": "clearance", "severity": "error", "description": "c", "items": [{"description": "Track A"}]}
    r = drc_compare.compare_drc_results(run([broken]), run([copy.deepcopy(broken)]))
    assert r["summary"]["new"] == 1 and r["summary"]["existing"] == 0
    assert r["summary"]["coverage_complete"] is False and r["incomplete_reasons"]
    no_type = {"severity": "error", "description": "c", "items": [item("Track A", 1, 2)]}
    assert drc_compare.compare_drc_results(run([no_type]), run([copy.deepcopy(no_type)]))["summary"]["new"] == 1
    no_items = {"type": "clearance", "severity": "error", "description": "c", "items": []}
    assert drc_compare.compare_drc_results(run([no_items]), run([copy.deepcopy(no_items)]))["summary"]["new"] == 1
    bad_pos = {"type": "clearance", "severity": "error", "description": "c", "items": [{"description": "A", "pos": {"x": "1", "y": 2}}]}
    assert drc_compare.compare_drc_results(run([bad_pos]), run([copy.deepcopy(bad_pos)]))["summary"]["new"] == 1
    for field in ("severity", "description"):
        missing = {k: val for k, val in CLR.items() if k != field}
        assert drc_compare.compare_drc_results(run([missing]), run([copy.deepcopy(missing)]))["summary"]["new"] == 1, field


def test_an_unreadable_current_item_alone_is_new_and_incomplete_coverage() -> None:
    for bad in (
        {"type": "clearance", "severity": "error", "description": "c", "items": [{"pos": {"x": 1, "y": 2}}]},
        {"type": "clearance", "severity": "error", "description": "c", "items": [{"description": "A", "pos": {"x": True, "y": 2}}]},
    ):
        r = drc_compare.compare_drc_results(run([CLR]), run([CLR, bad]))
        assert r["summary"]["new"] == 1 and r["summary"]["coverage_complete"] is False


def test_an_unreadable_baseline_item_makes_the_result_incomplete() -> None:
    r = drc_compare.compare_drc_results(run([{"type": "x"}]), run([]))
    assert r["status"] == "incomplete" and r["summary"]["coverage_complete"] is False


def test_the_same_digest_from_a_copy_in_another_folder_compares_equal() -> None:
    moved_pro = dict(RULES, project_file="/b/board.kicad_pro")
    assert drc_compare.compare_drc_results(run([CLR]), run([CLR], rules=moved_pro))["status"] == "none_found"


def test_a_run_without_a_project_file_is_incomplete() -> None:
    no_pro = dict(RULES, project_file=None)
    for b, c in ((run(rules=no_pro), run()), (run(), run(rules=no_pro))):
        r = drc_compare.compare_drc_results(b, c)
        assert r["status"] == "incomplete" and any("project file" in s for s in r["incomplete_reasons"])
    assert drc_compare.compare_drc_results(run(rules=None), run(rules=None))["status"] == "incomplete"


def test_an_incomplete_drc_run_is_incomplete() -> None:
    for b, c in ((run(status="incomplete"), run()), (run(), run(status="incomplete"))):
        assert drc_compare.compare_drc_results(b, c)["status"] == "incomplete"


def test_bad_input_is_an_error() -> None:
    assert drc_compare.compare_drc_results("x", run())["status"] == "error"  # type: ignore[arg-type]


def test_a_missing_or_non_list_section_is_incomplete_never_empty() -> None:
    for section in drc_compare.SECTIONS:
        for name in ("baseline", "current"):
            for broken in ("drop", "x", None):
                b, c = run([CLR]), run([CLR])
                target = b if name == "baseline" else c
                if broken == "drop":
                    del target[section]
                else:
                    target[section] = broken
                r = drc_compare.compare_drc_results(b, c)
                assert r["status"] == "incomplete", (section, name, broken)
                assert any(section in s and name in s for s in r["incomplete_reasons"])


def test_design_rules_read_only_partly_is_incomplete() -> None:
    partial = dict(RULES, status="partial")
    for b, c in ((run(rules=partial), run()), (run(), run(rules=partial)), (run(rules=partial), run(rules=partial))):
        r = drc_compare.compare_drc_results(b, c)
        assert r["status"] == "incomplete" and any("read only partly" in s for s in r["incomplete_reasons"])


def test_a_different_or_missing_rules_digest_is_incomplete() -> None:
    other = dict(RULES, rules_digest="d2")
    r = drc_compare.compare_drc_results(run([CLR]), run([CLR], rules=other))
    assert r["status"] == "incomplete" and any("other design rules" in s for s in r["incomplete_reasons"])
    no_digest = {k: val for k, val in RULES.items() if k != "rules_digest"}
    for b, c in ((run(rules=no_digest), run(rules=no_digest)), (run(), run(rules=dict(RULES, rules_digest=None)))):
        r = drc_compare.compare_drc_results(b, c)
        assert r["status"] == "incomplete" and any("digest" in s for s in r["incomplete_reasons"])


def test_runs_with_different_severity_all_are_incomplete() -> None:
    r = drc_compare.compare_drc_results(run([CLR]), run([CLR], severity_all=False))
    assert r["status"] == "incomplete" and any("severity_all" in s for s in r["incomplete_reasons"])
    b = run([CLR])
    del b["severity_all"]
    assert drc_compare.compare_drc_results(b, run([CLR]))["status"] == "incomplete"
    assert drc_compare.compare_drc_results(b, copy.deepcopy(b))["status"] == "incomplete"


def test_runs_in_different_drc_modes_are_incomplete() -> None:
    r = drc_compare.compare_drc_results(run([CLR], all_track_errors=False), run([CLR]))
    assert r["status"] == "incomplete" and any("all_track_errors" in s for s in r["incomplete_reasons"])


def test_a_run_without_its_drc_mode_is_incomplete() -> None:
    # issue 369: a result from before #330 records no mode; it is unknown, never guessed as first-error mode
    b = run([CLR])
    del b["all_track_errors"]
    for pair in ((b, run([CLR])), (run([CLR]), b), (b, copy.deepcopy(b))):
        r = drc_compare.compare_drc_results(*pair)
        assert r["status"] == "incomplete" and any("all_track_errors" in s for s in r["incomplete_reasons"])


def test_positions_match_to_a_ten_thousandth_mm_only() -> None:
    near = v("clearance", item("Track A", 1.00001, 2), item("Pad B", 1.5, 2))
    assert drc_compare.compare_drc_results(run([CLR]), run([near]))["status"] == "none_found"
    for dx in (0.05, 0.001, 0.0001):
        apart = v("clearance", item("Track A", 1 + dx, 2), item("Pad B", 1.5, 2))
        assert drc_compare.compare_drc_results(run([CLR]), run([apart]))["summary"]["new"] == 1, dx


def test_a_changed_description_or_severity_is_new_plus_resolved() -> None:
    for field, value in (("description", "other text"), ("severity", "warning")):
        changed = dict(copy.deepcopy(CLR), **{field: value})
        r = drc_compare.compare_drc_results(run([CLR]), run([changed]))
        assert (r["summary"]["new"], r["summary"]["resolved"]) == (1, 1), field


FIXTURES = Path(__file__).parent / "fixtures"


def _project(folder: Path) -> Path:
    folder.mkdir()
    for suffix in (".kicad_pcb", ".kicad_pro"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", folder / f"simple_led{suffix}")
    return folder / "simple_led.kicad_pcb"


def test_rules_digest_follows_rule_files_and_ignored_checks_not_the_folder(tmp_path: Path) -> None:
    a, b = _project(tmp_path / "a"), _project(tmp_path / "b")
    da = drc_compare.rules_digest(a, {})
    assert isinstance(da, str) and len(da) == 64 and drc_compare.rules_digest(b, {}) == da
    assert drc_compare.rules_digest(a, {"ignored_checks": [{"key": "silk_overlap"}]}) != da
    b.with_suffix(".kicad_dru").write_text('(version 1)\n(rule "x" (constraint clearance (min 0.3mm)))\n', encoding="utf-8")
    assert drc_compare.rules_digest(b, {}) != da


def test_rules_digest_is_none_when_the_project_file_cannot_be_read(tmp_path: Path) -> None:
    folder = tmp_path / "c"
    folder.mkdir()
    shutil.copy(FIXTURES / "simple_led.kicad_pcb", folder / "simple_led.kicad_pcb")
    (folder / "simple_led.kicad_pro").mkdir()
    assert drc_compare.rules_digest(folder / "simple_led.kicad_pcb", {}) is None


def test_the_result_is_deterministic_under_input_order() -> None:
    a, b = v("a", item("A", 1, 1)), v("b", item("B", 2, 2))
    r1 = drc_compare.compare_drc_results(run(), run([a, b]))
    r2 = drc_compare.compare_drc_results(run(), run([b, a]))
    assert r1 == r2
