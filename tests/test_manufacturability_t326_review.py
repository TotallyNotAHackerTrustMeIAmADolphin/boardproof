"""Issue 326, review of fb5a26f: silk rule layer reach, gap counting, canonical_rule, hole kinds.

KiCad 10.0.7: pcbnew/drc/drc_rule_parser.cpp parseLayer maps `outer` to the outer copper layers and
treats any other string as a wxString::Matches wildcard (`F.*`, `*`); the silk provider
(drc_test_provider_silk_clearance.cpp, Run) pairs silk with outer copper only, never inner copper.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof.manufacturing_profiles import compare_to_profile, get_profile, read_custom_rules
from boardproof.manufacturing_profiles import board_rules as br
from tests.test_manufacturability_t326 import _board_files, _check, _finding

MISSING = Path("missing.kicad_pcb")


def _silk_pair(tmp_path: Path, layer: str) -> dict:
    """A no-layer 0.5 mm silk rule beside a 0.01 mm one on `layer`."""
    name = layer if layer == "outer" else f'"{layer}"'  # KiCad drops a file with the keyword in quotes (tests/test_dru.py)
    pcb = _board_files(
        tmp_path,
        '(rule "wide" (constraint silk_clearance (min 0.5mm)))\n'
        f'(rule "narrow" (layer {name}) (constraint silk_clearance (min 0.01mm)))\n',
    )
    return _finding(_check(pcb), "silk_clearance_mm")


@pytest.mark.parametrize("layer", ["outer", "F.*", "*", "F.Cu", "B.Mask"])
def test_a_silk_rule_on_a_layer_reaching_mask_or_outer_copper_lowers_the_value(tmp_path: Path, layer: str) -> None:
    f = _silk_pair(tmp_path, layer)
    assert (f["verdict"], f["board_value_mm"]) == ("below_fab_floor", pytest.approx(0.01))


@pytest.mark.parametrize("layer", ["In1.Cu", "In12.Cu", "Cmts.User", "User.1"])
def test_a_silk_rule_on_a_user_layer_lowers_nothing(tmp_path: Path, layer: str) -> None:
    f = _silk_pair(tmp_path, layer)
    assert (f["verdict"], f["board_value_mm"]) == ("ok", pytest.approx(0.5))
    assert "board_custom_rule:narrow" not in f["board_candidates_mm"]


def _all_rows_meet_the_floor() -> dict:
    floor = get_profile("jlcpcb").canonical_floor(2, 1.0, None)
    return {
        "status": "complete",
        "effective_rules": {
            c: {"value_mm": v, "source": "board_project_rules", "candidates_mm": {"board_project_rules": v}}
            for c, v in floor.items()
            if v is not None
        },
    }


def test_a_single_zero_row_alone_makes_the_result_partial() -> None:
    board = _all_rows_meet_the_floor()
    assert compare_to_profile(MISSING, "jlcpcb", 2, 1.0, board_result=board)["meets_fab_floor"] is True
    del board["effective_rules"]["track_width_mm"]
    board["zero_rules"] = {"track_width_mm": ["board_project_rules"]}
    result = compare_to_profile(MISSING, "jlcpcb", 2, 1.0, board_result=board)
    assert _finding(result, "track_width_mm")["verdict"] == "board_rule_zero"
    assert (result["status"], result["meets_fab_floor"]) == ("partial", None)


def test_rings_that_meet_the_floor_with_a_zero_project_rule_are_zero_not_ok() -> None:
    """Issue 339: a 0 rule means KiCad's DRC checks nothing, so meeting the floor today is no guarantee."""
    board = _all_rows_meet_the_floor()  # the via rings meet the floor, as measured placed rings would
    board["zero_rules"] = {"via_annular_ring_mm": ["board_project_rules"]}
    result = compare_to_profile(MISSING, "jlcpcb", 2, 1.0, board_result=board)
    assert _finding(result, "via_annular_ring_mm")["verdict"] == "board_rule_zero"
    assert (result["status"], result["meets_fab_floor"]) == ("partial", None)


def test_a_stock_zero_min_clearance_with_a_netclass_clearance_is_not_zero() -> None:
    """Issue 339 review: KiCad's default min_clearance 0 leaves the net class clearance as the checked minimum."""
    golden = Path(__file__).parent / "fixtures/golden_attiny1616_board/golden_attiny1616_board.kicad_pcb"
    assert _finding(compare_to_profile(golden, "jlcpcb", 2, 1.0), "clearance_mm")["verdict"] == "ok"


@pytest.mark.parametrize("clearance", [None, 0.0])
def test_zero_min_clearance_without_a_positive_netclass_clearance_stays_zero(clearance: float | None) -> None:
    netclasses = [{"name": "Default"} if clearance is None else {"name": "Default", "clearance": clearance}]
    assert "clearance_mm" in br.zero_project_rules({"min_clearance": 0.0}, netclasses)


def test_one_netclass_with_a_zero_clearance_keeps_the_zero_rule() -> None:
    netclasses = [{"name": "Default", "clearance": 0.2}, {"name": "Loose", "clearance": 0.0}]
    assert "clearance_mm" in br.zero_project_rules({"min_clearance": 0.0}, netclasses)


def test_a_netclass_value_that_kicad_only_uses_as_opt_does_not_cancel_a_zero_rule() -> None:
    """KiCad 10.0.7 loadImplicitRules: net class track width and via sizes set Opt, the minimum stays the setup's."""
    zero = br.zero_project_rules({"min_track_width": 0.0}, [{"name": "Default", "track_width": 0.25}])
    assert "track_width_mm" in zero


def test_a_single_not_compared_silk_row_alone_makes_the_result_partial() -> None:
    board = _all_rows_meet_the_floor()
    del board["effective_rules"]["silk_clearance_mm"]
    result = compare_to_profile(MISSING, "jlcpcb", 2, 1.0, board_result=board)
    assert _finding(result, "silk_clearance_mm")["verdict"] == "not_compared"
    assert (result["status"], result["meets_fab_floor"]) == ("partial", None)


def test_read_custom_rules_names_the_same_rows_as_effective_rules(tmp_path: Path) -> None:
    pcb = _board_files(
        tmp_path,
        "(rule \"pad ring\" (condition \"A.Type == 'Pad'\") (constraint annular_width (min 0.18mm)))\n"
        '(rule "silk silk" (layer "Cmts.User") (constraint silk_clearance (min 0.05mm)))\n'
        '(rule "track" (constraint track_width (min 0.1mm)))\n',
    )
    rows = {r["name"]: r["canonical_rule"] for r in read_custom_rules(pcb.with_suffix(".kicad_dru"))}
    assert rows == {"pad ring": ["annular_ring_mm"], "silk silk": [], "track": ["track_width_mm"]}


def test_an_smd_pad_annular_rule_feeds_no_row() -> None:
    assert br._dru_canonical("annular_width", "A.Pad_Type == 'SMD'", None) == []


@pytest.mark.parametrize(
    "condition",
    ["A.Type == 'pad' && A.Via_Type != 'x'", "A.Type == 'via' && B.Via_Type != 'm'", "A.Via_Type != 'Micro'"],
)
def test_a_via_type_test_without_a_via_kind_or_on_b_feeds_no_row(condition: str) -> None:
    assert br._dru_canonical("annular_width", condition, None) == []


def test_the_not_compared_note_never_says_inner_copper_lowers_the_value(tmp_path: Path) -> None:
    pcb = _board_files(tmp_path, '(rule "inner" (layer "In1.Cu") (constraint silk_clearance (min 0.01mm)))\n')
    f = _finding(_check(pcb), "silk_clearance_mm")
    assert f["verdict"] == "not_compared"
    assert "or copper layer" not in f["note"]
    assert "inner copper" in f["note"] and "user layer" in f["note"]


def test_the_silk_note_names_issue_333_and_claims_no_pad_reach(tmp_path: Path) -> None:
    pcb = _board_files(
        tmp_path,
        '(rule "wide" (constraint silk_clearance (min 0.5mm)))\n'
        '(rule "edge" (layer "Edge.Cuts") (constraint silk_clearance (min 0.01mm)))\n',
    )
    note = _finding(_check(pcb), "silk_clearance_mm")["note"]
    assert "means silk to pad" not in note and "only against outer copper and mask" not in note
    assert "issue 333" in note


def test_the_silk_note_says_not_set_when_the_project_has_no_silk_rule(tmp_path: Path) -> None:
    pcb = _board_files(tmp_path, '(rule "wide" (constraint silk_clearance (min 0.5mm)))\n')
    note = _finding(_check(pcb), "silk_clearance_mm")["note"]
    assert "(here not set)" in note and "None" not in note
