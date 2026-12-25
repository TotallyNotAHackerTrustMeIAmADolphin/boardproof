"""Issue 334: a .kicad_dru rule with min 0 is KiCad's "no constraint", never skipped.

Measured with kicad-cli 10.0.7 (pcb drc --severity-all) on a 30x30 mm board with one 0.15 mm track:
- rule "two" track_width min 0.2mm alone: 1 track_width violation (rule "two").
- "two" then unconditioned "zero" (min 0mm): 0 violations; the later rule wins.
- "zero" then "two": 1 violation (rule "two"); the later rule wins.
- "two" then "zero" with condition A.NetClass == 'Default' (matches): 0 violations.
So KiCad applies the last matching rule, and a matching min-0 rule removes the constraint.
"""

from __future__ import annotations

from pathlib import Path
from tests.test_manufacturability_floor import SEG
from tests.test_manufacturability_t326 import _board_files
from tests.test_manufacturability_t326 import _check
from tests.test_manufacturability_t326 import _finding
from boardproof.manufacturing_profiles.board_rules import read_custom_rules

TWO = '(rule "two" (constraint track_width (min 0.2mm)))\n'

ZERO = '(rule "zero" (constraint track_width (min 0mm)))\n'

ZERO_COND = '(rule "zeroc" (condition "A.NetClass == \'Default\'") (constraint track_width (min 0mm)))\n'

TWO_COND = '(rule "twoc" (condition "A.NetClass == \'Power\'") (constraint track_width (min 0.2mm)))\n'


def _row(tmp_path: Path, dru: str) -> dict:
    return _finding(_check(_board_files(tmp_path, dru)), "track_width_mm")

def test_a_later_unconditioned_zero_rule_is_a_zero_gap_not_ok(tmp_path: Path) -> None:
    f = _row(tmp_path, TWO + ZERO)
    assert f["verdict"] == "board_rule_zero"
    assert f["board_zero_rules"] == ["board_custom_rule:zero"]  # the finding names why


def test_a_zero_rule_before_a_later_unconditioned_positive_rule_is_overridden(tmp_path: Path) -> None:
    assert _row(tmp_path, ZERO + TWO)["verdict"] == "ok"


def test_a_conditioned_zero_rule_still_lowers_to_zero(tmp_path: Path) -> None:
    assert _row(tmp_path, TWO + ZERO_COND)["verdict"] == "board_rule_zero"


def test_a_later_conditioned_positive_rule_does_not_cancel_an_unconditioned_zero(tmp_path: Path) -> None:
    assert _row(tmp_path, ZERO + TWO_COND)["verdict"] == "board_rule_zero"


def test_a_placed_item_below_the_floor_still_says_below(tmp_path: Path) -> None:
    from tests.test_manufacturability_floor import _pcb_with
    from boardproof import write_layer

    pcb = _pcb_with(tmp_path, SEG.format(w=0.05, n=1))
    write_layer.save_bytes(("(version 1)\n" + TWO + ZERO).encode(), pcb.with_suffix(".kicad_dru"), verify=lambda _p: None)
    assert _finding(_check(pcb), "track_width_mm")["verdict"] == "below_fab_floor"


def test_read_custom_rules_keeps_the_zero_rule_and_its_canonical_rows(tmp_path: Path) -> None:
    pcb = _board_files(tmp_path, TWO + ZERO)
    rules = read_custom_rules(pcb.with_suffix(".kicad_dru"))
    assert [(r["name"], r["min_mm"], r["canonical_rule"]) for r in rules] == [
        ("two", 0.2, ["track_width_mm"]),
        ("zero", 0.0, ["track_width_mm"]),
    ]

def test_a_row_with_only_a_zero_rule_still_carries_it() -> None:
    from boardproof.manufacturing_profiles.compare import floor_board_values

    rule = {"name": "zero", "constraint_type": "track_width", "min_mm": 0.0, "condition": None, "layer": None}
    out, _notes, _bad = floor_board_values({"custom_rules": [rule]}, None)
    assert out["track_width_mm"]["zero_rules"] == ["board_custom_rule:zero"]
    assert out["track_width_mm"]["value_mm"] is None
