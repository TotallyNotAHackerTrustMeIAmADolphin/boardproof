"""Every limit of a manufacturer is judged somehow (issue 864)."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from boardproof import owner_report, pre_order_check, write_layer
from boardproof.manufacturing_profiles import eurocircuits_class
from boardproof.manufacturing_profiles.compare import FIELD_JUDGEMENT
from boardproof.manufacturing_profiles.models import CANONICAL_FROM_FAB_FIELD, FabDesignRules
from boardproof.toolsets import routing, verification
from tests.test_fab_export import _project
from tests.test_order_audit_860 import _copper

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


# --- the places that judged with a weight or layer count other than the board's (the manager's points)


def _board(tmp_path: Path, front_mm: float | None = None) -> Path:
    pcb = _project(tmp_path)
    if front_mm is not None:
        _copper(pcb, front_mm)
    return pcb


def test_the_owner_section_of_verify_board_judges_with_the_stated_weight(tmp_path: Path) -> None:
    root = write_layer.load(_board(tmp_path, 0.07))
    assert owner_report.own_layers(root) == (2, 2.0, None)


def test_the_owner_section_names_the_weight_it_took(tmp_path: Path) -> None:
    pcb = _board(tmp_path, 0.07)
    said = " ".join(owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers, assumed=True))
    assert "2 oz copper" in said and "1 oz copper" not in said


def test_the_krt_grade_judges_with_the_stated_weight(tmp_path: Path) -> None:
    got = routing._krt_manufacturability(_board(tmp_path, 0.07), {}, "jlcpcb", 2)
    assert got.get("fab_config_id") == "2layer_2oz", got


@pytest.mark.parametrize("call", ["manufacturability", "choice", "geometry"])
def test_a_config_id_for_more_layers_than_the_board_has_is_refused(tmp_path: Path, call: str) -> None:
    pcb = _board(tmp_path)
    if call == "manufacturability":
        got = verification._manufacturability(pcb, "jlcpcb", None, None, "4layer_1oz")
        assert got["status"] == "incomplete" and "4layer_1oz" in got["reason"], got
    elif call == "choice":
        with pytest.raises(LookupError, match="4layer_1oz"):
            pre_order_check._fab_choice(write_layer.load(pcb), None, None, "4layer_1oz")
    else:
        got = verification._resolve_rules(pcb, {}, "jlcpcb", None, None, True, "4layer_1oz")
        assert "4layer_1oz" in got.get("error", ""), got


def test_eurocircuits_class_reads_a_stated_35_um_on_18_um_base_copper_as_the_check_does(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    _copper(pcb, 0.035)
    root = write_layer.load(pcb)
    board = eurocircuits_class._Board()
    eurocircuits_class._stackup(board, root.find("setup"), "18um")
    assert board.unread == []
    _copper(pcb, 0.07)
    board = eurocircuits_class._Board()
    eurocircuits_class._stackup(board, write_layer.load(pcb).find("setup"), "18um")
    assert any("thicker" in why for why in board.unread)
