"""Issue 334: a .kicad_dru rule with min 0 is KiCad's "no constraint", never skipped.

Measured with kicad-cli 10.0.7 (pcb drc --severity-all) on a 30x30 mm board with one 0.15 mm track:
- rule "two" track_width min 0.2mm alone: 1 track_width violation (rule "two").
- "two" then unconditioned "zero" (min 0mm): 0 violations; the later rule wins.
- "zero" then "two": 1 violation (rule "two"); the later rule wins.
- "two" then "zero" with condition A.NetClass == 'Default' (matches): 0 violations.
So KiCad applies the last matching rule, and a matching min-0 rule removes the constraint.
"""

from __future__ import annotations

def test_a_row_with_only_a_zero_rule_still_carries_it() -> None:
    from boardproof.manufacturing_profiles.compare import floor_board_values

    rule = {"name": "zero", "constraint_type": "track_width", "min_mm": 0.0, "condition": None, "layer": None}
    out, _notes, _bad = floor_board_values({"custom_rules": [rule]}, None)
    assert out["track_width_mm"]["zero_rules"] == ["board_custom_rule:zero"]
    assert out["track_width_mm"]["value_mm"] is None
