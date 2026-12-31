"""Every limit of a manufacturer is judged somehow (issue 864)."""

from __future__ import annotations

import dataclasses

from boardproof.manufacturing_profiles.compare import FIELD_JUDGEMENT
from boardproof.manufacturing_profiles.models import CANONICAL_FROM_FAB_FIELD, FabDesignRules

_HOW = {"board_rule", "measured", "not_checked", "not_a_limit"}


def test_every_field_of_the_fab_rules_is_judged() -> None:
    fields = {f.name for f in dataclasses.fields(FabDesignRules)}
    assert fields - set(FIELD_JUDGEMENT) == set(), "a new limit: say in compare.FIELD_JUDGEMENT how it is judged"
    assert set(FIELD_JUDGEMENT) - fields == set(), "FIELD_JUDGEMENT names a field that is gone"
    for field, (how, detail) in FIELD_JUDGEMENT.items():
        assert how in _HOW and detail, field


def test_a_field_said_to_be_compared_with_a_board_rule_is() -> None:
    said = {(detail, field) for field, (how, detail) in FIELD_JUDGEMENT.items() if how == "board_rule"}
    assert said == set(CANONICAL_FROM_FAB_FIELD.items())
