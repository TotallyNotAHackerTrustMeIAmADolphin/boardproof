"""Issues 319 and 326: annular_width by condition, zero board rules, and the silk pairing.

KiCad source read (tag 10.0.7):
- pcbnew/drc/drc_engine.cpp, DRC_ENGINE::loadImplicitRules: "board setup constraints silk" has
  m_LayerCondition {F.SilkS, B.SilkS}, so the board setup `min_silk_clearance` applies only where
  the other layer is silk: silk to silk.
- pcbnew/drc/drc_test_provider_silk_clearance.cpp, Run: EvalRules(SILK_CLEARANCE_CONSTRAINT, ...,
  aLayers.second) for silk against silk, mask, copper, edge cuts and more, so only a custom
  `silk_clearance` rule reaches the mask and copper pairs.
- pcbnew/drc/drc_test_provider_annular_width.cpp, Run: one ANNULAR_WIDTH_CONSTRAINT evaluated on vias
  and PTH pads alike; the rule's condition decides which.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import write_layer
from boardproof.manufacturing_profiles import compare_to_profile, read_board_design_rules
from boardproof.manufacturing_profiles import board_rules as br
from boardproof.manufacturing_profiles.models import CANONICAL_FROM_FAB_FIELD
from tests.test_manufacturability_floor import _pcb_with


FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"  # its .kicad_pro sets min_copper_edge_clearance 0.0


def _board_files(tmp_path: Path, dru: str) -> Path:
    pcb = _pcb_with(tmp_path)
    write_layer.save_bytes(("(version 1)\n" + dru).encode(), pcb.with_suffix(".kicad_dru"), verify=lambda _p: None)
    return pcb


def _board(project_rules: dict) -> dict:
    """A board read as read_board_design_rules builds it, from project rules alone."""
    return {
        "status": "complete",
        "custom_rules": [],
        "effective_rules": {n: r.to_dict() for n, r in br.resolve_effective_rules(project_rules, [], []).items()},
        "zero_rules": br.zero_project_rules(project_rules),
    }


def _check(pcb: Path, maker: str = "jlcpcb") -> dict:
    return compare_to_profile(pcb, maker, 2, 1.0, board_result=read_board_design_rules(pcb))


def _finding(result: dict, rule: str) -> dict:
    return next(f for f in result["findings"] if f["rule"] == rule)


# --- issue 319 ------------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("condition", "row", "other"),
    [("A.Type == 'Pad'", "annular_ring_mm", "via_annular_ring_mm"), ("A.Type == 'Via'", "via_annular_ring_mm", "annular_ring_mm")],
)
def test_annular_width_lands_on_the_row_its_condition_names(tmp_path: Path, condition: str, row: str, other: str) -> None:
    pcb = _board_files(tmp_path, f'(rule "JLC_Restring" (condition "{condition}") (constraint annular_width (min 0.18mm)))\n')
    board = read_board_design_rules(pcb)
    assert board["effective_rules"][row]["value_mm"] == pytest.approx(0.18)
    assert other not in board["effective_rules"]
    result = _check(pcb)
    assert _finding(result, row)["board_value_mm"] == pytest.approx(0.18)
    assert _finding(result, other)["board_value_mm"] is None


def test_annular_width_without_a_condition_applies_to_vias_and_pth_pads(tmp_path: Path) -> None:
    pcb = _board_files(tmp_path, '(rule "ring" (constraint annular_width (min 0.18mm)))\n')
    effective = read_board_design_rules(pcb)["effective_rules"]
    assert effective["annular_ring_mm"]["value_mm"] == effective["via_annular_ring_mm"]["value_mm"] == pytest.approx(0.18)


@pytest.mark.parametrize("condition", ["A.Type == 'via' || A.Type == 'pad'", "A.Type == 'Zone'"])
def test_annular_width_without_a_proven_kind_is_in_neither_effective_row(tmp_path: Path, condition: str | None) -> None:
    cond = f' (condition "{condition}")' if condition else ""
    pcb = _board_files(tmp_path, f'(rule "ring"{cond} (constraint annular_width (min 0.18mm)))\n')
    effective = read_board_design_rules(pcb)["effective_rules"]
    assert "annular_ring_mm" not in effective and "via_annular_ring_mm" not in effective


# --- issue 326 item 1: a declared zero ------------------------------------------------------

def test_a_zero_project_rule_says_zero_not_absent() -> None:
    board = read_board_design_rules(FIXTURE)
    assert board["zero_rules"]["edge_clearance_mm"] == ["board_project_rules"]
    result = compare_to_profile(FIXTURE, "jlcpcb", 2, 1.0, board_result=board)
    f = _finding(result, "edge_clearance_mm")
    assert f["verdict"] == "board_rule_zero"
    assert "declares 0" in result["verdict_meanings"]["board_rule_zero"]
    assert result["meets_fab_floor"] is not True and result["status"] == "partial"
    assert result["zero_count"] >= 1


@pytest.mark.parametrize("key", sorted(k for k, c in br._PROJECT_RULE_KEYS.items() if c in CANONICAL_FROM_FAB_FIELD))
def test_every_project_rule_key_treats_zero_alike(key: str) -> None:
    result = compare_to_profile(Path("missing.kicad_pcb"), "jlcpcb", 2, 1.0, board_result=_board({key: 0.0}))
    f = _finding(result, br._PROJECT_RULE_KEYS[key])
    assert f["verdict"] in ("board_rule_zero", "not_published_by_fab")
    assert f["verdict"] != "ok" and result["meets_fab_floor"] is not True


# --- issue 326 item 2: silk to silk is not silk to pad --------------------------------------

@pytest.mark.parametrize("maker", ["jlcpcb", "eurocircuits"])
def test_board_setup_silk_clearance_is_never_compared_to_the_fab_silk_to_pad(maker: str) -> None:
    board = {**_board({"min_silk_clearance": 0.5}), "project_rules_raw": {"min_silk_clearance": 0.5}}
    assert "silk_clearance_mm" not in board["effective_rules"]
    result = compare_to_profile(
        Path("missing.kicad_pcb"), maker, None, None, board_result=board,
        config_id=None if maker == "jlcpcb" else "2layer_18um_pattern6_drillC",
    )
    f = _finding(result, "silk_clearance_mm")
    assert f["verdict"] == "not_compared"
    assert "silk to silk" in f["note"] and "0.5" in f["note"]
    assert result["meets_fab_floor"] is not True


@pytest.mark.parametrize("layer", [None, "F.Mask", "F.Cu"])
def test_a_custom_silk_rule_reaching_mask_or_copper_is_compared(tmp_path: Path, layer: str | None) -> None:
    lay = f' (layer "{layer}")' if layer else ""
    pcb = _board_files(tmp_path, f'(rule "silk pad"{lay} (constraint silk_clearance (min 0.05mm)))\n')
    f = _finding(_check(pcb), "silk_clearance_mm")
    assert f["board_candidates_mm"]["board_custom_rule:silk pad"] == pytest.approx(0.05)
    if layer is None:
        assert (f["verdict"], f["board_value_mm"]) == ("below_fab_floor", pytest.approx(0.05))
    else:  # one layer only: lowers, never establishes (floor rule of issue 284)
        assert f["verdict"] == "not_compared"


def test_a_custom_silk_rule_on_a_user_layer_is_not_compared(tmp_path: Path) -> None:
    pcb = _board_files(tmp_path, '(rule "silk silk" (layer "Cmts.User") (constraint silk_clearance (min 0.05mm)))\n')
    f = _finding(_check(pcb), "silk_clearance_mm")
    assert f["verdict"] == "not_compared"
    assert f["board_candidates_mm"] == {}  # a layer never paired with silk does not lower the silk-to-pad row
    assert "silk_clearance_mm" not in read_board_design_rules(pcb)["effective_rules"]


def test_silk_rule_keys_are_not_in_the_project_map() -> None:
    assert "min_silk_clearance" not in br._PROJECT_RULE_KEYS


def test_a_via_type_test_beside_a_via_kind_still_names_vias() -> None:
    rows = br._dru_canonical("hole_size", "A.Type == 'via' && A.Via_Type != 'Micro'", None)
    assert rows == ["via_drill_mm"]
    assert br._dru_canonical("hole_size", "A.Type != 'via'", None) == []
