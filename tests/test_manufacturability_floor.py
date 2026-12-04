"""Issue 284: the fab floor comparison uses the SMALLEST value any rule source allows.

`effective_rules` is most-restrictive-wins (the largest value); comparing that with a fab
minimum let a mains clearance of 8 mm or a power track width of 1.2 mm hide a 0.09 mm track
(a false ok, safety path P9). Fixtures: rule dicts as `read_board_design_rules` returns them,
a real `.kicad_dru` under tmp_path (the one tolerated hand-written KiCad file), and boards
built through the write layer.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import write_layer
from boardproof.manufacturing_profiles import compare_to_profile, read_board_design_rules, read_custom_rules
from boardproof.manufacturing_profiles import board_rules as br

MISSING = Path("does-not-exist.kicad_pcb")  # no placed items readable: the rule sources alone decide
NETCLASS = {"name": "Default", "clearance": 0.15, "track_width": 0.15, "via_diameter": 0.6, "via_drill": 0.3}


def _rule(name: str, ctype: str, value: float, condition: str | None = None) -> dict:
    return {
        "name": name, "constraint_type": ctype, "min_mm": value, "max_mm": None, "opt_mm": None,
        "condition": condition, "layer": None, "canonical_rule": br._dru_canonical(ctype, condition, None),
    }


def _board(custom: list[dict], netclasses: list[dict] | None = None) -> dict:
    classes = [NETCLASS] if netclasses is None else netclasses
    return {
        "status": "complete",
        "custom_rules": custom,
        "effective_rules": {n: r.to_dict() for n, r in br.resolve_effective_rules({}, classes, custom).items()},
    }


def _finding(result: dict, rule: str) -> dict:
    return next(f for f in result["findings"] if f["rule"] == rule)


def _compare(board: dict, pcb: Path = MISSING) -> dict:
    return compare_to_profile(pcb, "jlcpcb", 2, 1.0, board_result=board)


def test_case1_mains_clearance_does_not_hide_the_netclass_clearance() -> None:
    board = _board([_rule("mains", "clearance", 8.0, "A.NetClass == 'Mains' && B.NetClass != 'Mains'")])
    f = _finding(_compare(board), "clearance_mm")
    assert f["board_value_mm"] == pytest.approx(0.15)
    assert f["board_value_source"] == "board_netclass:Default"
    # and a netclass below the fab floor is no longer hidden by the wide rule
    low = _board([_rule("mains", "clearance", 8.0, "A.NetClass == 'Mains'")], [{**NETCLASS, "clearance": 0.09}])
    assert _finding(_compare(low), "clearance_mm")["verdict"] == "below_fab_floor"


def test_case2_power_track_width_does_not_hide_a_thin_track() -> None:
    board = _board([_rule("power", "track_width", 1.2, "A.NetClass == 'Power'")], [{**NETCLASS, "track_width": 0.09}])
    result = _compare(board)
    f = _finding(result, "track_width_mm")
    assert (f["verdict"], f["board_value_mm"]) == ("below_fab_floor", pytest.approx(0.09))
    assert result["meets_fab_floor"] is False


def test_case3_npth_drill_rule_is_not_the_via_drill() -> None:
    board = _board([_rule("npth", "hole_size", 0.5, "A.Pad_Type == 'NPTH, mechanical'")])
    f = _finding(_compare(board), "via_drill_mm")
    assert f["board_value_mm"] == pytest.approx(0.3)
    assert f["board_value_source"] == "board_netclass:Default"
    assert not any(label.startswith("board_custom_rule:") for label in f["board_candidates_mm"])


def test_case4_pth_annular_rule_feeds_the_pth_row_not_the_via_row() -> None:
    board = _board([_rule("pth ring", "annular_width", 0.18, "A.Pad_Type == 'Through-hole'")])
    result = _compare(board)
    pth, via = _finding(result, "annular_ring_mm"), _finding(result, "via_annular_ring_mm")
    assert (pth["verdict"], pth["board_value_mm"]) == ("ok", pytest.approx(0.18))
    assert via["board_value_mm"] is None  # nothing declares a via ring: still unspecified, not 0.18


def test_via_annular_rule_below_the_floor_is_found_on_the_via_row_only() -> None:
    board = _board([_rule("via ring", "annular_width", 0.02, "A.Type == 'via'")])
    result = _compare(board)
    assert _finding(result, "via_annular_ring_mm")["verdict"] == "below_fab_floor"
    assert _finding(result, "annular_ring_mm")["board_value_mm"] is None


def test_ambiguous_condition_below_the_floor_is_partial_never_ok() -> None:
    board = _board([_rule("either", "annular_width", 0.02, "A.Type == 'via' || A.Type == 'pad'")])
    result = _compare(board)
    assert _finding(result, "via_annular_ring_mm")["verdict"] == "board_rule_ambiguous"
    assert _finding(result, "annular_ring_mm")["verdict"] == "board_rule_ambiguous"
    assert result["meets_fab_floor"] is None and result["status"] == "partial" and result["ambiguous_count"] == 2


def test_a_conditioned_rule_alone_never_establishes_the_board_value() -> None:
    board = _board([_rule("power", "track_width", 1.2, "A.NetClass == 'Power'")], netclasses=[])
    f = _finding(_compare(board), "track_width_mm")
    assert f["verdict"] == "board_rule_unspecified" and f["board_value_mm"] is None and f["board_conditioned_only"]


def test_an_unconditioned_custom_rule_still_counts_and_the_smallest_wins() -> None:
    board = _board([_rule("all", "clearance", 0.3), _rule("fine", "clearance", 0.12, "A.NetClass == 'Fine'")])
    f = _finding(_compare(board), "clearance_mm")
    assert f["board_value_mm"] == pytest.approx(0.12)  # a conditioned rule can lower the value


def test_max_only_custom_rule_changes_nothing() -> None:
    maxonly = _rule("cap", "hole_size", 0.01)
    maxonly["min_mm"], maxonly["max_mm"] = None, 6.3
    assert _finding(_compare(_board([maxonly])), "via_drill_mm")["board_value_mm"] == pytest.approx(0.3)


def _pcb_with(tmp_path: Path, *nodes: str) -> Path:
    from kicad_tools.schema import PCB
    from kicad_tools.sexp import parse_string

    pcb = tmp_path / "b.kicad_pcb"
    board = PCB.create(width=30, height=30)
    for text in nodes:
        board._sexp.append(parse_string(text))
    write_layer.save_pcb(board, pcb)
    return pcb


SEG = '(segment (start 5 5) (end 10 5) (width {w}) (layer "F.Cu") (net 0) (uuid "66666666-0000-4000-8000-00000000000{n}"))'
VIA = '(via (at 12 12) (size {s}) (drill {d}) (layers "F.Cu" "B.Cu") (net 0) (uuid "77777777-0000-4000-8000-000000000000"))'


def test_a_009_track_with_a_wide_power_rule_is_not_ok(tmp_path: Path) -> None:
    pcb = _pcb_with(tmp_path, SEG.format(w=0.09, n=1), SEG.format(w=1.2, n=2))
    dru = pcb.with_suffix(".kicad_dru")
    text = (
        "(version 1)\n"
        '(rule "Power track width" (condition "A.NetClass == \'Power\'") (constraint track_width (min 1.2mm)))\n'
        '(rule "Mains" (condition "A.NetClass == \'Mains\'") (constraint clearance (min 8mm)))\n'
    )
    write_layer.save_bytes(text.encode(), dru, verify=lambda _p: None)  # the write layer's byte-exact save
    assert len(read_custom_rules(dru)) == 2
    result = compare_to_profile(pcb, "jlcpcb", 2, 1.0, board_result=read_board_design_rules(pcb))
    f = _finding(result, "track_width_mm")
    assert f["verdict"] == "below_fab_floor" and f["board_value_mm"] == pytest.approx(0.09)
    assert f["board_value_source"] == "placed_items:track_width_mm"
    assert result["meets_fab_floor"] is False
    # the mains rule is conditioned and the board declares no clearance: unspecified, not ok
    assert _finding(result, "clearance_mm")["verdict"] == "board_rule_unspecified"


def test_placed_vias_give_drill_diameter_and_ring(tmp_path: Path) -> None:
    pcb = _pcb_with(tmp_path, VIA.format(s=0.6, d=0.3))
    result = compare_to_profile(pcb, "jlcpcb", 2, 1.0, board_result={"status": "complete", "effective_rules": {}})
    assert _finding(result, "via_drill_mm")["board_value_mm"] == pytest.approx(0.3)
    assert _finding(result, "via_annular_ring_mm")["board_value_mm"] == pytest.approx(0.15)
    thin = _pcb_with(tmp_path / ".." / tmp_path.name, VIA.format(s=0.2, d=0.1))
    low = compare_to_profile(thin, "jlcpcb", 2, 1.0, board_result={"status": "complete", "effective_rules": {}})
    assert _finding(low, "via_drill_mm")["verdict"] == "below_fab_floor"
    assert _finding(low, "via_diameter_mm")["verdict"] == "below_fab_floor"


def _all_above_floor() -> dict:
    from boardproof.manufacturing_profiles import CANONICAL_FROM_FAB_FIELD

    return {
        "status": "complete",
        "effective_rules": {c: {"value_mm": 5.0, "source": "board_netclass:Default"} for c in CANONICAL_FROM_FAB_FIELD},
    }


def test_unparsable_board_file_is_partial_never_ok(tmp_path: Path) -> None:
    from tests import _kicad_faults as faults

    pcb = _pcb_with(tmp_path, SEG.format(w=0.5, n=1))
    faults.rewrite_bytes(pcb, lambda data: data[: len(data) // 2])  # a truncated board file
    result = compare_to_profile(pcb, "jlcpcb", 2, 1.0, board_result=_all_above_floor())
    assert result["meets_fab_floor"] is None and result["status"] == "partial"
    assert "placed items" in result["reason"]


def test_missing_board_path_with_a_caller_built_result_is_unchanged() -> None:
    result = _compare(_all_above_floor())
    assert result["meets_fab_floor"] is True and result["status"] == "complete"


def test_pad_only_hole_size_rule_is_reported_not_dropped() -> None:
    board = _board([_rule("npth", "hole_size", 0.5, "A.Pad_Type == 'NPTH, mechanical'")])
    result = _compare(board)
    assert any("npth" in n and "no pad-drill row" in n for n in result["floor_notes"])


@pytest.mark.parametrize("b_test", ["B.Type == 'via'", "B.Pad_Type == 'NPTH, mechanical'", "B.isPlated()"])
def test_b_side_hole_test_is_ambiguous(b_test: str) -> None:
    board = _board([_rule("ring", "annular_width", 0.02, b_test)])
    assert _finding(_compare(board), "via_annular_ring_mm")["verdict"] == "board_rule_ambiguous"


@pytest.mark.parametrize(
    ("condition", "row", "expected"),
    [
        ('A.Type == "via"', "via_annular_ring_mm", "below_fab_floor"),
        ("A.Type == 'via' && B.Type == 'pad'", "via_annular_ring_mm", "board_rule_ambiguous"),
        ('A.Type == "pad"', "via_annular_ring_mm", "board_rule_unspecified"),
    ],
)
def test_condition_syntax_double_quotes_and_b_side(condition: str, row: str, expected: str) -> None:
    board = _board([_rule("ring", "annular_width", 0.02, condition)])
    assert _finding(_compare(board), row)["verdict"] == expected
