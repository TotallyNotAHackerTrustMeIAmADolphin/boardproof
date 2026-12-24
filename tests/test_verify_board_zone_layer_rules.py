"""verify_board flags rule conditions that read a zone's Layer (GitHub issue 440).

KiCad master (commits 7c357727, 57cee3a9) gives an ordinary zone's ``Layer`` an undefined value in rule
conditions, so such a rule silently stops matching (docs/research-210-nightly-7296.md). A finding beside the
DRC result, never a verdict input. The .kicad_dru texts are written under tmp_path (P2's tolerated exception).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof.verify_board import snapshot_rules, verify_board
from tests.test_verify_board import _FakeDrc, _report, _write_board_dir

DRU = "golden_attiny1616_board.kicad_dru"
JETSON_RULE = """(version 1)
(rule "(hs_zone_clearance"
\t(condition "(A.NetClass == '*diff*')&&(B.Type == 'Zone')&&(A.Layer == B.Layer)&&(A.NetName != '*USB*')")
\t(constraint clearance (min 1mm))
)
(rule "plain"
\t(condition "B.existsOnLayer('F.Cu') && A.NetClass == 'x'")
\t(constraint clearance (min 1mm))
)
"""


def _run(tmp_path: Path, text: str | None, report: dict) -> dict:
    board = _write_board_dir(tmp_path)
    if text is not None:
        (tmp_path / DRU).write_text(text, encoding="utf-8")
    baseline = snapshot_rules(board, drc=_FakeDrc(_report()))
    return verify_board(board, parity="required", baseline=baseline, drc=_FakeDrc(report))


def test_a_layer_read_is_named_with_the_kicad_version_and_the_verdict_stays(tmp_path: Path) -> None:
    result = _run(tmp_path, JETSON_RULE, _report() | {"kicad_version": "10.99.0-7296"})

    assert result["verdict"] == "PASS"
    found = result["zone_layer_rules"]
    assert found["kicad_version"] == "10.99.0-7296"
    assert [r["rule"] for r in found["rules"]] == ["(hs_zone_clearance"]
    assert "A.Layer == B.Layer" in found["rules"][0]["condition"]
    assert any("(hs_zone_clearance" in n and "10.99.0-7296" in n and "B.existsOnLayer(A.Layer)" in n for n in result["notes"])


def test_no_layer_read_and_no_rules_file_flag_nothing(tmp_path: Path) -> None:
    result = _run(tmp_path, None, _report())

    assert result["zone_layer_rules"]["rules"] == []
    assert result["zone_layer_rules"]["kicad_version"] == "unknown"


def test_an_unparsed_rules_file_says_the_check_is_incomplete_in_a_note(tmp_path: Path) -> None:
    result = _run(tmp_path, '(version 1)\n(rule "x" (condition "A.Layer == B.Layer")', _report())

    assert result["zone_layer_rules"]["problems"]
    assert any("zone Layer check" in n for n in result["notes"])


def _flagged(tmp_path: Path, condition: str) -> list[str]:
    text = f'(version 1)\n(rule "r"\n\t(condition "{condition}")\n\t(constraint clearance (min 1mm))\n)\n'
    return [r["rule"] for r in _run(tmp_path, text, _report())["zone_layer_rules"]["rules"]]


@pytest.mark.parametrize("condition", [
    "B.Layer == 'F.Cu'",
    "A.Layer == 'F.Cu' && B.Type == 'Zone'",
    "A.Layer==B.Layer",
    "B.Layer  !=  A.Layer",
    "B.Type == 'Zone' && B.Layer",
])
def test_every_layer_read_is_flagged(tmp_path: Path, condition: str) -> None:
    assert _flagged(tmp_path, condition) == ["r"]


@pytest.mark.parametrize("condition", [
    "B.Type == 'Zone' && B.existsOnLayer(A.Layer)",
    "B.existsOnLayer( A.Layer ) && A.NetClass == 'x'",
])
def test_the_measured_replacement_is_not_flagged(tmp_path: Path, condition: str) -> None:
    assert _flagged(tmp_path, condition) == []
