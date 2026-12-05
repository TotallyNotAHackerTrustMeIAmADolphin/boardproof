"""Issue 331: board setup `min_via_annular_width` also bounds PTH pad rings.

KiCad source read (tag 10.0.7):
- pcbnew/drc/drc_engine.cpp lines 173-189, DRC_ENGINE::loadImplicitRules: the "board setup
  constraints" rule (no condition, no layer condition) gets ANNULAR_WIDTH_CONSTRAINT with min
  bds.m_ViasMinAnnularWidth.
- pcbnew/drc/drc_test_provider_annular_width.cpp lines 374-404: EvalRules(ANNULAR_WIDTH_CONSTRAINT)
  runs for PCB_VIA_T and for PCB_PAD_T with a hole and attribute PTH.
Measured with kicad-cli 10.0.7: pic_programmer (no vias) with min_via_annular_width raised from 0.05
to 0.29 mm through confirm_board_rules gives 9 annular_width errors, all on PTH pads with a 0.275 mm
ring, each citing the board setup constraint; at 0.05 it gives none.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof.manufacturing_profiles import compare_to_profile
from tests.test_manufacturability_t326 import _board, _finding

ROWS = ("via_annular_ring_mm", "annular_ring_mm")


def _result(value: float) -> dict:
    return compare_to_profile(Path("missing.kicad_pcb"), "jlcpcb", 2, 1.0, board_result=_board({"min_via_annular_width": value}))


def test_board_setup_ring_feeds_the_via_and_the_pth_row() -> None:
    board = _board({"min_via_annular_width": 0.05})
    for row in ROWS:
        assert board["effective_rules"][row]["value_mm"] == pytest.approx(0.05)
        assert board["effective_rules"][row]["source"] == "board_project_rules"


def test_a_low_board_setup_ring_is_below_the_pth_floor() -> None:
    # KiCad checks PTH pads against 0.05 mm, below JLCPCB's PTH ring floor: never ok.
    f = _finding(_result(0.05), "annular_ring_mm")
    assert f["board_value_mm"] == pytest.approx(0.05)
    assert f["verdict"] == "below_fab_floor"


def test_a_zero_board_setup_ring_is_zero_on_both_rows() -> None:
    result = _result(0.0)
    for row in ROWS:
        assert _finding(result, row)["verdict"] in ("board_rule_zero", "not_published_by_fab")
        assert _finding(result, row)["verdict"] != "ok"
    assert _finding(result, "annular_ring_mm")["verdict"] == "board_rule_zero"
    assert result["meets_fab_floor"] is not True


@pytest.mark.asyncio
async def test_propose_board_rules_description_says_the_via_ring_also_bounds_pth_pads() -> None:
    from mcp.client.client import Client

    from boardproof.server import build_server

    async with Client(build_server(), mode="auto") as client:
        tool = next(t for t in (await client.list_tools()).tools if t.name == "propose_board_rules")
    text = " ".join(tool.description.split())
    assert "via annular width (KiCad also applies it to PTH pad rings)" in text
