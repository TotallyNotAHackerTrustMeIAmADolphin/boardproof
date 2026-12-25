"""Every clearance or creepage loosening since pin_rule_baseline is listed with before and after (issue 481).

The .kicad_dru and .kicad_pro texts are written under tmp_path (P2: the .kicad_dru is the tolerated
hand-written KiCad file in tests; the .kicad_pro edits go through json on a tmp_path copy of a fixture).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from boardproof import dru_diff, rule_loosening
from boardproof.verify_board import pin_baseline_file, snapshot_rules, verify_board
from tests.test_dru_diff import NEW, OLD
from tests.test_verify_board import _FakeDrc, _report, _write_board_dir

DRU = "golden_attiny1616_board.kicad_dru"
PRO = "golden_attiny1616_board.kicad_pro"

BASE = {
    "rule_severities": {"clearance": "error", "creepage": "error", "silk_overlap": "warning"},
    "drc_exclusions": [],
    "constraints": {"min_clearance": 0.2, "min_copper_edge_clearance": 0.5, "min_groove_width": 0.0,
                    "min_track_width": 0.2},
    "net_settings": {
        "classes": [
            {"name": "Default", "clearance": 0.2, "track_width": 0.25, "priority": 2147483647},
            {"name": "MAINS", "clearance": 8.0, "diff_pair_gap": 0.3, "priority": 0},
        ],
        "netclass_assignments": {"/L": ["MAINS"]},
        "netclass_patterns": [{"pattern": "AC_*", "netclass": "MAINS"}],
    },
    **rule_loosening.project_sections({}),
    "dru_sha256": None,
    "ignored_checks": [],
}


def _diff(mutate, **kwargs) -> dict:
    current = copy.deepcopy(BASE)
    mutate(current)
    return rule_loosening.diff(copy.deepcopy(BASE), current, None, **kwargs)


def _only(result: dict) -> dict:
    assert len(result["changes"]) == 1, result["changes"]
    return result["changes"][0]


def _set(*path, value):
    def mutate(rules):
        node = rules
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value

    return mutate


def test_nothing_changed_is_none_found_and_still_says_what_is_not_compared():
    result = _diff(lambda r: None)
    assert result["status"] == "none_found" and result["changes"] == []
    assert any("pads, footprints and zones" in item for item in result["not_compared"])
    assert "mains" in result["scope"]


@pytest.mark.parametrize(
    "mutate, area, setting, before, after",
    [
        (_set("constraints", "min_clearance", value=0.1), "board_minimum", "min_clearance", 0.2, 0.1),
        (_set("constraints", "min_copper_edge_clearance", value=0.0), "board_minimum", "min_copper_edge_clearance", 0.5, 0.0),
        (_set("net_settings", "classes", 1, "clearance", value=2.5), "netclass", "clearance", 8.0, 2.5),
        (_set("net_settings", "classes", 1, "diff_pair_gap", value=0.1), "netclass", "diff_pair_gap", 0.3, 0.1),
        (_set("rule_severities", "creepage", value="ignore"), "severity", "rule_severities", "error", "ignore"),
        (_set("rule_severities", "clearance", value="warning"), "severity", "rule_severities", "error", "warning"),
    ],
)
def test_a_lowered_value_is_loosened_with_before_and_after(mutate, area, setting, before, after):
    result = _diff(mutate)
    change = _only(result)
    assert result["status"] == "loosened"
    assert (change["area"], change["setting"], change["before"], change["after"]) == (area, setting, before, after)
    assert change["assessment"] == "loosened"


@pytest.mark.parametrize(
    "mutate",
    [
        _set("constraints", "min_clearance", value=0.3),
        _set("constraints", "min_track_width", value=0.1),
        _set("net_settings", "classes", 1, "clearance", value=9.0),
        _set("net_settings", "classes", 0, "track_width", value=0.1),
        _set("rule_severities", "silk_overlap", value="error"),
        _set("net_settings", "net_chain_classes", value={}),
    ],
)
def test_a_tightening_and_a_value_that_is_no_clearance_are_not_listed(mutate):
    assert _diff(mutate)["status"] == "none_found"


@pytest.mark.parametrize(
    "mutate",
    [
        _set("constraints", "min_clearance", value="0.1"),
        _set("constraints", "min_clearance", value=None),
        _set("constraints", "min_copper_edge_clearance", value=-1.0),
        _set("constraints", "some_new_key", value=1.0),
        _set("net_settings", "classes", 1, "clearance", value=None),
        _set("net_settings", "classes", 1, "priority", value=5),
        _set("net_settings", "classes", 1, "tuning_profile", value="p1"),
        _set("net_settings", "classes", 1, "new_key", value=1),
        _set("net_settings", "new_section", value={"x": 1}),
        _set("net_settings", "netclass_patterns", value=[]),
        _set("net_settings", "classes", value=[{"clearance": 1}]),
        _set("rule_severities", "clearance", value="bogus"),
        _set("constraints", value=[1]),
        _set("net_settings", "netclass_assignments", value=["x"]),
    ],
)
def test_a_change_that_cannot_be_proven_is_never_none_found(mutate):
    result = _diff(mutate)
    assert result["status"] in ("unproven", "loosened")
    assert result["summary"]["unproven"] >= 1


def test_a_net_moved_to_a_looser_class_shows_both_classes_and_their_clearance():
    change = _only(_diff(_set("net_settings", "netclass_assignments", value={"/L": ["Default"]})))
    assert (change["area"], change["subject"], change["assessment"]) == ("class_assignment", "/L", "unproven")
    assert change["before"] == [{"netclass": "MAINS", "clearance": 8.0}]
    assert change["after"] == [{"netclass": "Default", "clearance": 0.2}]


def test_an_exclusion_and_an_ignored_check_added_are_loosened_removed_ones_are_not():
    assert _diff(_set("drc_exclusions", value=["clearance|1|2"]))["status"] == "loosened"
    assert _diff(_set("ignored_checks", value=["creepage"]))["status"] == "loosened"
    pinned = {**BASE, "drc_exclusions": ["a"], "ignored_checks": ["b"]}
    assert rule_loosening.diff(pinned, BASE, None)["status"] == "none_found"


def test_without_a_drc_report_the_ignored_checks_are_named_as_not_compared():
    result = _diff(_set("ignored_checks", value=["creepage"]), compare_ignored=False)
    assert result["changes"] == []
    assert any("ignored" in item for item in result["not_compared"])


def test_a_list_longer_than_the_cap_says_so_and_detail_lists_all():
    many = _set("constraints", value={f"k{i}": 1 for i in range(80)})
    cut = _diff(many)
    assert len(cut["changes"]) == 50 and cut["changes_truncated"] is True
    assert cut["summary"]["unproven"] + cut["summary"]["loosened"] > 50
    assert len(_diff(many, detail=True)["changes"]) > 50


# --- verify_board ------------------------------------------------------------


def _pro(tmp_path: Path, mutate) -> None:
    data = json.loads((tmp_path / PRO).read_text(encoding="utf-8"))
    mutate(data)
    (tmp_path / PRO).write_text(json.dumps(data), encoding="utf-8")


def _rules(data: dict) -> dict:
    return data.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rules", {})


def _pinned(tmp_path: Path) -> tuple[Path, dict]:
    board = _write_board_dir(tmp_path)
    (tmp_path / DRU).write_text(OLD, encoding="utf-8")
    _pro(tmp_path, lambda d: _rules(d).update(min_clearance=0.3))
    return board, pin_baseline_file(board, drc=_FakeDrc(_report()))


def _loosen_both(tmp_path: Path) -> None:
    (tmp_path / DRU).write_text(NEW, encoding="utf-8")
    _pro(tmp_path, lambda d: _rules(d).update(min_clearance=0.1))


def _found(result: dict) -> set[tuple]:
    return {(c["area"], c["subject"], c["setting"], c["assessment"]) for c in result["changes"]}


EXPECTED = {
    ("board_minimum", "board", "min_clearance", "loosened"),
    ("custom_rule", "mains_selv", "clearance", "loosened"),
    ("custom_rule", "mains_selv", "creepage", "loosened"),
}


def test_verify_board_lists_the_loosenings_and_the_verdict_stays_incomplete(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)
    _loosen_both(tmp_path)

    result = verify_board(board, parity="required", baseline_path=pinned["baseline_path"], drc=_FakeDrc(_report()))

    assert result["verdict"] == "INCOMPLETE"
    assert result["rule_loosening"]["status"] == "loosened"
    assert _found(result["rule_loosening"]) >= EXPECTED
    assert any("min_clearance: 0.3 -> 0.1" in note for note in result["notes"])


def test_an_unchanged_board_passes_with_none_found(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)

    result = verify_board(board, parity="required", baseline_path=pinned["baseline_path"], drc=_FakeDrc(_report()))

    assert result["verdict"] == "PASS"
    assert result["rule_loosening"]["status"] == "none_found"
    assert result["rule_loosening"]["not_compared"]


def test_without_a_baseline_it_says_not_compared(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)

    result = verify_board(board, parity="required", drc=_FakeDrc(_report()))

    assert result["rule_loosening"]["status"] == "not_compared"


def test_failed_drc_runs_still_list_the_loosenings(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)
    _loosen_both(tmp_path)

    def broken(*args, **kwargs):
        raise ValueError("no report")

    result = verify_board(board, parity="required", baseline_path=pinned["baseline_path"], drc=broken)

    assert result["verdict"] == "INCOMPLETE" and result["runs"] == 0
    assert _found(result["rule_loosening"]) >= EXPECTED
    assert any("ignored" in item for item in result["rule_loosening"]["not_compared"])


def test_an_inline_baseline_without_the_rules_text_is_unproven_never_none_found(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    (tmp_path / DRU).write_text(OLD, encoding="utf-8")
    baseline = snapshot_rules(board, drc=_FakeDrc(_report()))
    del baseline["dru_text"], baseline["dru_raw"]
    (tmp_path / DRU).write_text(NEW, encoding="utf-8")

    result = verify_board(board, parity="required", baseline=baseline, drc=_FakeDrc(_report()))

    assert result["rule_loosening"]["status"] == "unproven"


@pytest.mark.parametrize("new", ["(version 1)\n(rule broken", None])
def test_an_unreadable_or_removed_rules_file_is_listed(tmp_path: Path, new) -> None:
    board, pinned = _pinned(tmp_path)
    if new is None:
        (tmp_path / DRU).unlink()
    else:
        (tmp_path / DRU).write_text(new, encoding="utf-8")

    result = verify_board(board, parity="required", baseline_path=pinned["baseline_path"], drc=_FakeDrc(_report()))

    assert result["rule_loosening"]["status"] in ("loosened", "unproven")


# --- compare_custom_rules(baseline_path=...) ---------------------------------


def test_compare_custom_rules_checks_the_pinned_baseline_without_a_drc_run(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)
    _loosen_both(tmp_path)

    result = dru_diff.compare_custom_rules(str(board.with_suffix(".kicad_dru")), baseline_path=pinned["baseline_path"])

    assert result["status"] == "loosened" and _found(result) >= EXPECTED


def test_compare_custom_rules_reports_a_removed_rules_file(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)
    (tmp_path / DRU).unlink()

    result = dru_diff.compare_custom_rules(str(board.with_suffix(".kicad_dru")), baseline_path=pinned["baseline_path"])

    assert ("custom_rule", "mains_selv", "rule_removed", "unproven") in _found(result)


def test_compare_custom_rules_with_an_unusable_baseline_or_project_is_not_compared(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)
    dru = str(board.with_suffix(".kicad_dru"))

    missing = dru_diff.compare_custom_rules(dru, baseline_path=str(tmp_path / "nope.json"))
    (tmp_path / PRO).write_text("{not json", encoding="utf-8")
    unread = dru_diff.compare_custom_rules(dru, baseline_path=pinned["baseline_path"])

    assert missing["status"] == unread["status"] == "not_compared"


def test_compare_custom_rules_refuses_a_path_without_a_board_and_two_old_states(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)

    wrong = dru_diff.compare_custom_rules(str(tmp_path / "other.kicad_dru"), baseline_path=pinned["baseline_path"])
    both = dru_diff.compare_custom_rules(
        str(board.with_suffix(".kicad_dru")), git_revision="HEAD", baseline_path=pinned["baseline_path"]
    )

    assert wrong["status"] == "not_compared" and both["status"] == "error"
    suffix = dru_diff.compare_custom_rules(str(board), baseline_path=pinned["baseline_path"])
    assert suffix["status"] == "error"


@pytest.mark.asyncio
async def test_the_registered_tool_passes_baseline_path_through(tmp_path: Path) -> None:
    from mcp.client.client import Client

    from boardproof.server import build_server

    board, pinned = _pinned(tmp_path)
    _loosen_both(tmp_path)
    async with Client(build_server(), mode="auto") as client:
        await client.call_tool("load_toolset", {"name": "verification"})
        result = await client.call_tool(
            "compare_custom_rules",
            {"dru_path": str(board.with_suffix(".kicad_dru")), "baseline_path": pinned["baseline_path"]},
        )
    out = result.structured_content or json.loads(result.content[0].text)

    assert out["status"] == "loosened"


# --- review round 1 -----------------------------------------------------------


@pytest.mark.parametrize("value", [1.0, -0.0 + 0.5])
def test_a_changed_groove_width_is_unproven_either_way(value):
    pinned = copy.deepcopy(BASE)
    pinned["constraints"]["min_groove_width"] = 0.8
    current = copy.deepcopy(pinned)
    current["constraints"]["min_groove_width"] = value
    result = rule_loosening.diff(pinned, current, None)
    assert result["status"] == "unproven" and _only(result)["setting"] == "min_groove_width"


HV = "(rule hv (constraint clearance (min 8mm)))"


def _dru(old: str | None, new: str | None, **both) -> dict:
    """``both``: pinned keys set the same before and after; ``dru_sha256`` only on the pinned side."""
    digest = both.pop("dru_sha256", rule_loosening._dru_sha(old))
    text = None if old is None else old.replace("\r\n", "\n").replace("\r", "\n")
    pinned = {**copy.deepcopy(BASE), **both, "dru_text": text, "dru_raw": old, "dru_sha256": digest}
    pinned["raw_digest"] = rule_loosening.raw_digest(pinned)
    current = {**copy.deepcopy(BASE), **both, "dru_sha256": rule_loosening._dru_sha(new)}
    return rule_loosening.diff(pinned, current, new)


def test_a_rule_commented_out_by_joining_lines_is_never_none_found():
    old, new = f"(version 1)\n#mains\n{HV}\n", f"(version 1)\n#mains {HV}\n"
    assert rule_loosening._dru_sha(old) != rule_loosening._dru_sha(new)  # equal before issue 550
    result = _dru(old, new, net_settings={"classes": [{"name": "Default", "clearance": 0.2}]})
    assert result["status"] == "unproven"
    assert [c["subject"] for c in result["changes"]] == ["hv"]


@pytest.mark.parametrize(
    "old, new",
    [
        # an opt-only later rule gains a min and so overrides the stricter rule before it
        (f"{HV}\n(rule later (constraint clearance (opt 1mm)))", f"{HV}\n(rule later (constraint clearance (min 0.1mm) (opt 1mm)))"),
        (HV, "(rule hv (constraint clearance (min 8mm) (max 20mm)))"),
        (HV, f"{HV}\n(rule more (constraint clearance (min 9mm)))"),
        (HV, "(rule hv (condition \"A.hasNetclass('X')\") (constraint clearance (min 9mm)))"),
        ("(rule m (constraint solder_mask_expansion (min 1mm)))", "(rule m (constraint solder_mask_expansion (min 2mm)))"),
        ("(rule m (constraint clearance (min 1mm)))", "(rule m (constraint clearance (min 2)))"),
        (HV, HV.replace(" (min", "\u00a0(min")),
    ],
)
def test_a_change_not_on_the_accepted_list_is_never_none_found(old, new):
    result = _dru(f"(version 1)\n{old}\n", f"(version 1)\n{new}\n")
    assert result["status"] in ("unproven", "loosened"), result


@pytest.mark.parametrize(
    "old, new",
    [
        (HV, f"# a comment\n{HV}"),
        (HV, f"  # a comment with a (paren) and \"quote\n{HV}"),
        (HV, HV.replace(" (min", "  \t(min")),
        (HV, HV.replace("(rule hv", "( rule hv")),
        ("(rule w (constraint clearance (min 10mil)))", "(rule w (constraint clearance (min 0.01in)))"),
        (HV, HV.replace("8mm", "9mm")),
        ("(rule w (constraint track_width (min 1mm) (opt 2mm) (max 3mm)))",
         "(rule w (constraint track_width (min 1mm) (opt 2.5mm) (max 2.8mm)))"),
    ],
)
def test_the_accepted_changes_are_none_found(old, new):
    assert _dru(f"(version 1)\n{old}\n", f"(version 1)\n{new}\n")["status"] == "none_found"


def test_removing_a_conditional_or_a_relaxing_rule_is_unproven():
    for rule in ("(rule r (condition \"A.Type == 'Via'\") (constraint clearance (min 8mm)))",
                 "(rule r (constraint clearance (min 0.01mm)))"):
        result = _dru(f"(version 1)\n{rule}\n", "(version 1)\n")
        assert result["status"] == "unproven"
        assert _only(result)["change"] == "rule_removed"


def test_a_removed_constraint_is_unproven():
    old = "(version 1)\n(rule r (constraint clearance (min 8mm)) (constraint creepage (min 8mm)))\n"
    result = _dru(old, "(version 1)\n(rule r (constraint clearance (min 8mm)))\n")
    assert result["status"] == "unproven"
    assert "constraint_removed" in {c["change"] for c in result["changes"]}


def test_a_severity_is_certain_only_against_a_stated_one():
    """Without a stated severity the project's own applies, which can be ignore already (issue 571)."""
    old = f"(version 1)\n{HV}\n"
    stated = old.replace("(constraint", "(severity error) (constraint")
    for new in ("ignore", "warning"):
        changed = old.replace("(constraint", f"(severity {new}) (constraint")
        assert _dru(old, changed)["status"] == "unproven" and _dru(stated, changed)["status"] == "loosened"


def test_a_severity_beside_a_changed_condition_is_unproven():
    """Measured: at a board minimum of 1 mm this change raises the track_width errors, the rule no longer covers for it."""
    old = "(version 1)\n(rule r (constraint track_width (min 0.1mm)))\n"
    new = "(version 1)\n(rule r (severity ignore) (condition \"A.NetClass == 'no'\") (constraint track_width (min 0.1mm)))\n"
    assert _dru(old, new)["status"] == "unproven"


def test_pinned_text_that_does_not_match_its_digest_is_unproven():
    text = f"(version 1)\n{HV}\n"
    result = _dru(text, text, dru_sha256="0" * 64)
    assert result["status"] == "unproven"


def test_a_rules_file_that_cannot_be_read_in_full_is_unproven():
    old = f"(version 1)\n{HV}\n"
    result = _dru(old, old + "(rule broken")
    assert result["status"] == "unproven"
    assert any("not fully read" in c["subject"] for c in result["changes"])


def test_a_removed_class_malformed_classes_a_pattern_order_and_a_removed_warning_are_unproven():
    removed = _diff(_set("net_settings", "classes", value=BASE["net_settings"]["classes"][:1]))
    assert _only(removed)["setting"] == "class_removed"
    twice = _diff(_set("net_settings", "classes", value=BASE["net_settings"]["classes"] * 2))
    assert any(c["subject"] == "net_settings.classes" for c in twice["changes"])
    two = [{"pattern": "A*", "netclass": "MAINS"}, {"pattern": "B*", "netclass": "Default"}]
    pinned = copy.deepcopy(BASE)
    pinned["net_settings"]["netclass_patterns"] = two
    current = copy.deepcopy(pinned)
    current["net_settings"]["netclass_patterns"] = two[::-1]
    assert _only(rule_loosening.diff(pinned, current, None))["setting"] == "order"
    warning = _diff(lambda r: r["rule_severities"].pop("silk_overlap"))
    assert warning["status"] == "unproven"


@pytest.mark.parametrize("new, status", [("['a|1', 'new note']", "none_found"), ("['b|2', 'note']", "loosened")])
def test_only_the_marker_of_a_drc_exclusion_counts_not_its_comment(new, status):
    pinned = {**BASE, "drc_exclusions": ["['a|1', 'note']"]}
    assert rule_loosening.diff(pinned, {**BASE, "drc_exclusions": [new]}, None)["status"] == status


def test_a_net_name_ending_in_color_keeps_its_assignment(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    _pro(tmp_path, lambda d: d["net_settings"].update(netclass_assignments={"/led_color": ["MAINS"]}))
    pinned = pin_baseline_file(board, drc=_FakeDrc(_report()))
    _pro(tmp_path, lambda d: d["net_settings"].update(netclass_assignments={"/led_color": ["Default"]}))

    result = verify_board(board, parity="required", baseline_path=pinned["baseline_path"], drc=_FakeDrc(_report()))

    assert result["verdict"] == "INCOMPLETE"
    assert ("class_assignment", "/led_color", "netclass_assignments", "unproven") in _found(result["rule_loosening"])


def test_a_missing_or_unreadable_board_is_not_compared(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)
    nowhere = tmp_path / "nowhere" / board.name

    gone = verify_board(nowhere, parity="required", baseline_path=pinned["baseline_path"], drc=_FakeDrc(_report()))
    board.write_bytes(b"")
    empty = dru_diff.compare_custom_rules(str(board.with_suffix(".kicad_dru")), baseline_path=pinned["baseline_path"])

    assert gone["rule_loosening"]["status"] == empty["status"] == "not_compared"


def test_unreadable_current_files_in_verify_board_are_not_compared(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)
    (tmp_path / PRO).write_text("{not json", encoding="utf-8")

    result = verify_board(board, parity="required", baseline_path=pinned["baseline_path"], drc=_FakeDrc(_report()))

    assert result["verdict"] == "INCOMPLETE"
    assert result["rule_loosening"]["status"] == "not_compared"


def test_verify_board_lists_a_rule_commented_out_by_joining_lines(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    (tmp_path / DRU).write_text(f"(version 1)\n#mains\n{HV}\n", encoding="utf-8")
    pinned = pin_baseline_file(board, drc=_FakeDrc(_report()))
    (tmp_path / DRU).write_text(f"(version 1)\n#mains {HV}\n", encoding="utf-8")

    result = verify_board(board, parity="required", baseline_path=pinned["baseline_path"], drc=_FakeDrc(_report()))

    assert result["verdict"] == "INCOMPLETE"  # the digest saw nothing before issue 550
    assert result["rule_changes"]["direction_unknown_rules"] == ["hv"]  # a removal is no proven loosening (issue 571)
    assert result["rule_loosening"]["status"] == "unproven"
    assert any("rules file change since pinning: rule hv: rule_removed" in n for n in result["notes"])


def test_the_truncation_note_does_not_promise_the_ignored_checks():
    result = _diff(_set("constraints", value={f"k{i}": 1 for i in range(80)}))
    note = rule_loosening.note_lines(result)[-1]
    assert "except ignored checks" in note


# --- review round 2: only what is named is silent ------------------------------

MIN8 = "(version 1)\n(rule hv (constraint clearance (min 8mm)))\n"


@pytest.mark.parametrize("number", ["9MM", "9000um", "1IN", "9Mm", "9 mm", "9", "+9mm", "9.mm", ".9mm", "99999mm", "\u0669mm"])
def test_a_raised_min_in_any_other_spelling_is_not_silent(number):
    old = MIN8.replace("8mm", "0.1mm")
    assert _dru(old, old.replace("0.1mm", number))["status"] != "none_found"


def test_a_lone_cr_is_not_read_as_a_line_break():
    old = "(version 1)\n#mains\n(rule hv (constraint clearance (min 8mm)))\n"
    new = old.replace("#mains\n", "#mains\r")
    assert _dru(old, new)["status"] == "unproven"


def test_a_backslash_in_a_changed_file_is_not_silent():
    old = "(version 1)\n(rule hv (condition \"A.NetName == 'x'\") (constraint clearance (min 8mm)))\n"
    escaped = old.replace("'x'", "\\x27x\\x27")
    assert _dru(old, escaped)["status"] != "none_found"
    with_backslash = old.replace("'x'", "'a\\b'")
    assert _dru(with_backslash, "# c\n" + with_backslash)["status"] == "unproven"


@pytest.mark.parametrize(
    "new",
    [
        "\ufeff" + MIN8,
        MIN8 + "\x00",
        MIN8.replace(" (min", "\x0c(min"),
        MIN8.replace(" (min", "\x0b(min"),
        MIN8.replace(" (min", "\u2028(min"),
        MIN8 + "# c\u0085\n",
        MIN8.replace("\n(rule", " # trailing\n(rule"),
        MIN8.replace("hv", '"#hv"'),
        MIN8.replace("hv", 'h"v"'),
        MIN8.replace("\n(rule", "\n\n(rule"),
        MIN8.replace("(rule hv ", "(rule hv\n"),
        MIN8 + '"\n',
    ],
)
def test_nothing_else_slips_through_as_silent(new):
    assert _dru(MIN8, new)["status"] == "unproven"


def test_crlf_for_lf_is_silent_either_way():
    crlf = MIN8.replace("\n", "\r\n")
    assert _dru(MIN8, crlf)["status"] == _dru(crlf, MIN8)["status"] == "none_found"


@pytest.mark.parametrize(
    "old, new",
    [
        ("(constraint track_width (max 1mm))", "(constraint track_width (max 2mm))"),
        ("(constraint length (min 1mm))", "(constraint length (min 2mm))"),
        ("(constraint clearance (min 1mm))", "(constraint clearance (min 0.5mm))"),
    ],
)
def test_the_direction_and_the_kind_decide(old, new):
    wrap = "(version 1)\n(rule r {})\n"
    assert _dru(wrap.format(old), wrap.format(new))["status"] != "none_found"


def test_removing_one_of_two_identical_rules_is_unproven():
    rule = "(rule r (constraint clearance (min 8mm)))\n"
    result = _dru("(version 1)\n" + rule + rule, "(version 1)\n" + rule)
    assert result["status"] == "unproven"


@pytest.mark.parametrize(
    "old, new",
    [
        (MIN8, MIN8.replace("8mm", "2.5mm") + "(rule broken"),
        (MIN8.replace("8mm", "9000um"), MIN8.replace("8mm", "2.5mm")),
        (MIN8.replace("8mm", "8 MM"), MIN8.replace("8mm", "2.5mm")),
        (MIN8, MIN8.replace("8mm", "2.5mm") + "# \\\n"),
    ],
)
def test_a_lowered_value_is_only_unproven_when_the_reading_is_not_proven(old, new):
    assert _dru(old, new)["status"] == "unproven"


def test_a_pin_without_the_raw_text_is_unproven_even_if_the_file_looks_unchanged(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)
    baseline = snapshot_rules(board, drc=_FakeDrc(_report()))
    del baseline["dru_raw"]

    result = verify_board(board, parity="required", baseline=baseline, drc=_FakeDrc(_report()))

    assert result["rule_loosening"]["status"] == "unproven"
    reason = _only(result["rule_loosening"])["subject"]
    assert "pass baseline_path" in reason and "pin again" not in reason


def test_a_lone_cr_in_the_real_file_is_seen(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    (tmp_path / DRU).write_bytes(b"(version 1)\n#mains\n(rule hv (constraint clearance (min 8mm)))\n")
    pinned = pin_baseline_file(board, drc=_FakeDrc(_report()))
    assert "dru_raw" not in pinned
    (tmp_path / DRU).write_bytes(b"(version 1)\n#mains\r(rule hv (constraint clearance (min 8mm)))\n")

    result = dru_diff.compare_custom_rules(str(board.with_suffix(".kicad_dru")), baseline_path=pinned["baseline_path"])

    assert result["status"] == "unproven"


def test_failed_runs_note_the_rules_file_changes_too(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)
    _loosen_both(tmp_path)

    def broken(*args, **kwargs):
        raise ValueError("no report")

    result = verify_board(board, parity="required", baseline_path=pinned["baseline_path"], drc=broken)

    assert any("custom_rule mains_selv" in note for note in result["notes"])


def test_a_pinned_text_that_disagrees_with_the_raw_text_is_unproven():
    pinned = {**copy.deepcopy(BASE), "dru_raw": MIN8, "dru_text": "(version 1)\n", "dru_sha256": rule_loosening._dru_sha(MIN8)}
    pinned["raw_digest"] = rule_loosening.raw_digest(pinned)
    current = {**copy.deepcopy(BASE), "dru_sha256": rule_loosening._dru_sha(MIN8)}
    assert rule_loosening.diff(pinned, current, MIN8)["status"] == "unproven"


def test_a_change_the_rule_reader_does_not_list_is_still_unproven():
    assert _dru(MIN8, MIN8.replace("\n(rule", "\n\n(rule"))["summary"] == {"loosened": 0, "unproven": 1}


@pytest.mark.parametrize(
    "odd",
    [
        MIN8.replace("\n(rule", " # trailing\n(rule"),
        MIN8.replace("hv", 'h"v"'),
        MIN8.replace("hv", '"h"v'),
        MIN8 + '"\n',
        "\ufeff" + MIN8,
    ],
)
def test_a_file_the_small_reader_does_not_cover_is_never_silent_when_it_changes(odd):
    assert _dru(odd, "# a new comment\n" + odd)["status"] == "unproven"


def test_an_appended_rule_is_listed_as_added():
    result = _dru(MIN8, MIN8 + "(rule more (constraint clearance (min 9mm)))\n")
    assert [c.get("change") for c in result["changes"]] == ["rule_added"]


@pytest.mark.parametrize("field", ["max", "opt"])
def test_a_kind_that_is_not_listed_is_never_silent(field):
    old = f"(version 1)\n(rule m (constraint solder_paste_abs_margin ({field} 2mm)))\n"
    assert _dru(old, old.replace("2mm", "1mm"))["status"] == "unproven"


# --- review round 3: text variables, raw storage -------------------------------

VAR = "(version 1)\n(rule hv (constraint clearance (min ${CLR})))\n"


@pytest.mark.parametrize(
    "old, new",
    [
        (VAR, VAR),
        (VAR, "# c\n" + VAR),
        (MIN8, MIN8 + "# ${NOTE}\n"),
        (MIN8 + "# ${NOTE}\n", MIN8),
        (MIN8.replace("8mm", "@{4mm+4mm}"), MIN8.replace("8mm", "@{4mm+4mm}")),
        (VAR, None),
    ],
)
def test_a_rules_text_with_a_variable_is_never_none_found(old, new):
    assert _dru(old, new)["status"] == "unproven"


def test_a_lowered_value_in_a_file_with_a_variable_is_not_called_certain():
    old = MIN8 + "# ${NOTE}\n"
    assert _dru(old, old.replace("8mm", "2.5mm"))["summary"]["loosened"] == 0


def _with_variables(pinned_vars, current_vars, pattern="${AC}*"):
    pinned = copy.deepcopy(BASE)
    pinned["net_settings"]["netclass_patterns"] = [{"pattern": pattern, "netclass": "MAINS"}]
    current = copy.deepcopy(pinned)
    if pinned_vars is not None:
        pinned["text_variables"] = pinned_vars
        pinned["raw_digest"] = rule_loosening.raw_digest(pinned)
    return rule_loosening.diff(pinned, current, None, current_variables=current_vars)


def test_a_changed_text_variable_that_a_project_value_references_is_unproven():
    assert _with_variables({"AC": "L"}, {"AC": "N"})["status"] == "unproven"
    assert _with_variables(None, {"AC": "N"})["status"] == "unproven"  # not pinned
    assert _with_variables({"AC": "L"}, None)["status"] == "unproven"  # not read
    assert _with_variables({"AC": "L"}, {"AC": "L"})["status"] == "none_found"
    assert _with_variables({"AC": "L"}, {"AC": "N"}, pattern="AC_*")["status"] == "none_found"


def test_a_changed_text_variable_is_seen_from_the_real_project(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)

    def variables(value):
        def mutate(data):
            data["text_variables"] = {"AC": value}
            data["net_settings"]["netclass_patterns"] = [{"pattern": "${AC}*", "netclass": "Default"}]

        _pro(tmp_path, mutate)

    variables("L")
    pinned = pin_baseline_file(board, drc=_FakeDrc(_report()))
    assert "text_variables" not in pinned
    variables("N")

    graded = verify_board(board, parity="required", baseline_path=pinned["baseline_path"], drc=_FakeDrc(_report()))
    alone = dru_diff.compare_custom_rules(str(board.with_suffix(".kicad_dru")), baseline_path=pinned["baseline_path"])

    assert graded["rule_loosening"]["status"] == alone["status"] == "unproven"


def test_a_number_with_a_tail_is_not_silent():
    old = MIN8.replace("8mm", "0.1mm")
    assert _dru(old, old.replace("0.1mm", "9mmm"))["status"] != "none_found"


def _cr_pin(tmp_path: Path, pinned_bytes: bytes, now: bytes) -> tuple[Path, dict]:
    board = _write_board_dir(tmp_path)
    (tmp_path / DRU).write_bytes(pinned_bytes)
    pinned = pin_baseline_file(board, drc=_FakeDrc(_report()))
    (tmp_path / DRU).write_bytes(now)
    return board, pinned


JOINED = b"(version 1)\n#mains\r(rule hv (constraint clearance (min 8mm)))\n"
BROKEN = b"(version 1)\n#mains\n(rule hv (constraint clearance (min 8mm)))\n"


@pytest.mark.parametrize("pinned_bytes, now", [(BROKEN, JOINED), (JOINED, BROKEN)])
def test_verify_board_and_the_pin_both_keep_a_lone_cr(tmp_path: Path, pinned_bytes: bytes, now: bytes) -> None:
    board, pinned = _cr_pin(tmp_path, pinned_bytes, now)

    result = verify_board(board, parity="required", baseline_path=pinned["baseline_path"], drc=_FakeDrc(_report()))

    assert result["rule_loosening"]["status"] == "unproven"


@pytest.mark.parametrize("key", ["dru_raw", "text_variables"])
def test_an_edit_of_the_stored_raw_keys_makes_the_baseline_file_edited(tmp_path: Path, key: str) -> None:
    board, pinned = _cr_pin(tmp_path, BROKEN, BROKEN)
    path = Path(pinned["baseline_path"])
    data = json.loads(path.read_text(encoding="utf-8"))
    data[key] = data["dru_raw"].replace("\n#mains\n", "\n#mains ") if key == "dru_raw" else {"A": "b"}
    path.write_text(json.dumps(data), encoding="utf-8")

    result = verify_board(board, parity="required", baseline_path=str(path), drc=_FakeDrc(_report()))

    assert result["verdict"] == "INCOMPLETE"
    assert any("edited" in reason for reason in result["incomplete_reasons"])
    assert result["rule_loosening"]["status"] == "not_compared"


def test_a_pin_without_a_raw_digest_is_not_trusted_and_never_passes(tmp_path: Path) -> None:
    board, pinned = _cr_pin(tmp_path, BROKEN, BROKEN)
    path = Path(pinned["baseline_path"])
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["raw_digest"]
    path.write_text(json.dumps(data), encoding="utf-8")

    result = verify_board(board, parity="required", baseline_path=str(path), drc=_FakeDrc(_report()))

    assert result["verdict"] == "INCOMPLETE"
    assert any("pin again" in r for r in result["incomplete_reasons"])
    assert result["rule_loosening"]["status"] == "unproven"


@pytest.mark.parametrize("now, status", [({"AC": "L"}, "none_found"), ({"AC": "N"}, "unproven"), (None, "unproven")])
def test_the_pin_stores_the_text_variables(tmp_path: Path, now: dict | None, status: str) -> None:
    board = _write_board_dir(tmp_path)

    def project(variables):
        def mutate(data):
            data.pop("text_variables", None)
            if variables is not None:
                data["text_variables"] = variables
            data["net_settings"]["netclass_patterns"] = [{"pattern": "${AC}*", "netclass": "Default"}]

        _pro(tmp_path, mutate)

    project({"AC": "L"})
    pinned = pin_baseline_file(board, drc=_FakeDrc(_report()))
    project(now)

    result = dru_diff.compare_custom_rules(str(board.with_suffix(".kicad_dru")), baseline_path=pinned["baseline_path"])

    assert result["status"] == status


@pytest.mark.parametrize(
    "area, before, after",
    [
        ("constraints", {"min_clearance": 1}, {"min_clearance": True}),
        ("constraints", {"unknown_key": 0}, {"unknown_key": False}),
        ("rule_severities", {"clearance": 1}, {"clearance": True}),
        ("net_settings", {"classes": [{"name": "HV", "clearance": 1}]}, {"classes": [{"name": "HV", "clearance": True}]}),
        ("net_settings", {"classes": [{"name": "HV", "priority": 1}]}, {"classes": [{"name": "HV", "priority": True}]}),
        ("net_settings", {"classes": [{"name": 1}]}, {"classes": [{"name": True}]}),
        ("net_settings", {"netclass_assignments": {"N": 1}}, {"netclass_assignments": {"N": True}}),
        ("net_settings", {"netclass_patterns": [{"pattern": "N", "netclass": 1}]},
         {"netclass_patterns": [{"pattern": "N", "netclass": True}]}),
        ("net_settings", {"other": 1}, {"other": True}),
        ("net_settings", {"classes": [{"name": "HV", "priority": 2**32 + 5}]},
         {"classes": [{"name": "HV", "priority": 2.0**32 + 5}]}),
    ],
)
def test_an_equal_number_kicad_reads_differently_is_never_none_found(area: str, before: dict, after: dict) -> None:
    empty = {"constraints": {}, **rule_loosening.project_sections({}), "net_settings": {}, "rule_severities": {}, "drc_exclusions": [],
             "ignored_checks": [], "dru_sha256": None}
    old = {**empty, area: before}

    assert rule_loosening.diff(old, {**empty, area: before}, None, current_variables={})["status"] == "none_found"
    assert rule_loosening.diff(old, {**empty, area: after}, None, current_variables={})["status"] == "unproven"


def test_a_pattern_whose_class_became_a_boolean_is_named():
    empty = {"constraints": {}, **rule_loosening.project_sections({}), "rule_severities": {}, "drc_exclusions": [],
             "ignored_checks": [], "dru_sha256": None}
    before, after = ({**empty, "net_settings": {"netclass_patterns": [{"pattern": "N", "netclass": v}]}} for v in (1, True))

    result = rule_loosening.diff(before, after, None, current_variables={})

    assert [c["subject"] for c in result["changes"]] == ["N"]


@pytest.mark.parametrize(
    "a, b, equal",
    [(1, 1.0, True), (0, -0.0, True), (2**31 - 1, 2.0**31 - 1, True), (-(2**31) + 1, -(2.0**31) + 1, True),
     (2**31, 2.0**31, False), (-(2**31), -(2.0**31), False), (2**40, 2**40, True), (1, True, False), (0, False, False),
     (1, "1", False), (None, 0, False), ([1], [1, 2], False), ({"a": 1}, {"a": 1, "b": 1}, False), ([], {}, False)],
)
def test_same_holds_only_for_one_type_or_a_number_in_kicads_integer_range(a: object, b: object, equal: bool) -> None:
    assert rule_loosening.same(a, b) is equal
    assert rule_loosening.same(b, a) is equal
