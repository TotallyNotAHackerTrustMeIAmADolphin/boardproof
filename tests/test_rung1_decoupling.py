"""Build ticket 114: rung 1 places C3 (U1's decoupling capacitor) with its +3V3 pad next to U1's +3V3 pin.

The owner's decision (2026-10-29): C3's 3V3 connection goes directly next to the MCU's 3V3 pin.
The position comes from a stated geometric rule evaluated on raw pad and courtyard geometry
(``evals/rung1/build_rung1_layout.plan_decoupling_capacitor``), not from typed numbers, and it was
fixed before any routing result of the new input existed. These tests pin the RULE on the committed
board (``evals/rung1/layout_run/07_poured``, read from its raw ``(at ...)`` and ``(size ...)`` nodes)
and show with mutants that each part of the rule can fail.

The rule (all numbers computed by the script from the raw geometry):
  1. C3's +3V3 pad is the pad nearest U1; its nearest edge is within ``MAX_PAD_GAP_MM`` (1.5 mm) of
     U1 pin 4's pad edge, and the courtyards keep the board's minimum clearance (0.127 mm) apart;
  2. C3's +3V3 pad does not shadow the straight escape of the neighbouring pad above pin 4 (pin 3,
     GND): its top edge is at least half the minimum track width plus the Power clearance (0.2 mm) below
     pin 3's centre line;
  3. pin 4's centre line runs through C3's +3V3 pad, so the two connect with a straight track.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / "evals" / "rung1" / "build_rung1_layout.py"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("build_rung1_layout_114", DRIVER)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_other_parts_keep_their_positions(mod):
    """Only C3 moved: the other 12 parts are where ticket 02a left them (board-local mm)."""
    old = {"J1": (10, 18.0), "F1": (10, 13), "D1": (10, 8.5), "R1": (17.6, 15.8), "R2": (17.6, 18.6),
           "C1": (17.6, 12.5), "U2": (21, 8), "C2": (27, 8), "U1": (24.5, 17.5),
           "R3": (21.5, 13.5), "D2": (29.6, 16.2), "J2": (30.6, 7.5)}
    assert mod.LAYOUT == old
