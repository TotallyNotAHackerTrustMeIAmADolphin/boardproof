"""A stored fill KiCad widens on load is never confirmed, by any reader of the comparison (issue 600).

Boards of issue 572: in a file older than version 20250210 KiCad reads the stored fill of a zone without
``(filled_areas_thickness no)`` ``min_thickness / 2`` too large. The points in the file equal a fresh refill, so only the
form of the file shows it. Fills, refills, reads and verdicts come from the real kicad-cli.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, raw_geometry, write_layer
from boardproof import verify_board as gate
from boardproof import zone_refill as zr
from tests._fixture_copy import copy_fixture
from tests.test_zone_outline_edit import LEFT, A, _zone
from tests.test_zone_refill_fill_form import NO

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

PASS_BASE = Path(__file__).parent / "fixtures" / "verify_pass_base"


def _store_fresh_fill(pcb: Path) -> Path:
    """The points of a fresh kicad-cli refill in the file, its form left as it is (what issue 572 fixed in the writer)."""
    with gate._graded_copy(pcb) as scratch:
        kicad_cli.refill_and_save(scratch)
        fresh = write_layer.load(scratch)
    root = write_layer.load(pcb)
    zr._transplant(root, fresh)
    write_layer.save(root, pcb)
    return pcb


def _says_why_and_how(text: str) -> bool:
    return "KiCad reads" in text and "filled_areas_thickness" in text and "confirm_zone_refill" in text


def test_verify_board_never_passes_a_widened_fill_that_breaks_no_rule(tmp_path: Path) -> None:
    """Nothing foreign lies close to the small zone, so no DRC run reports it: before issue 600 this was a PASS."""
    copy_fixture(PASS_BASE, tmp_path / "board")
    pcb = tmp_path / "board" / "verify_pass_base.kicad_pcb"
    root = write_layer.load(pcb)
    root.find("zone").children.insert(5, parse_string(NO))
    small = _zone(A, (139.5, 88.3, 143, 92), name="small").replace('(net 3) (net_name "GND")', '(net "GND")')
    root.append(parse_string(small))
    write_layer.set_number(root.find("version"), 0, 20250209)
    write_layer.save(root, pcb)
    _store_fresh_fill(pcb)
    pinned = gate.pin_baseline_file(pcb)
    result = gate.verify_board(pcb, parity="not_applicable", parity_reason="fixture", baseline_path=pinned["baseline_path"])
    assert result["violations"] == [] and result["unconnected"] == [], result
    assert result["verdict"] == "FAIL", result["incomplete_reasons"]
    [finding] = result["stored_fill"]["findings"]
    assert "small" in finding and _says_why_and_how(finding)
    assert "beyond the tolerance" not in finding  # the points do equal the refill


_FILLED = '(filled_polygon (layer "B.Cu") (pts (xy 137 79) (xy 147 79) (xy 147 96)))'


@pytest.mark.parametrize(("board", "want"), [
    ("(kicad_pcb (version 20240108) {z})", [0.125]),
], ids=["board"])
def test_every_zone_with_a_fill_is_judged_on_its_own_node(tmp_path: Path, board: str, want: list) -> None:
    unfilled = _zone(A, LEFT)
    z = unfilled[:-1] + _FILLED + ")"
    pcb = tmp_path / "b.kicad_pcb"
    write_layer.save(parse_string(board.format(z=z, unfilled=unfilled, marked=z.replace("(hatch", NO + " (hatch"))), pcb)
    assert [zone.get("read_wider_mm") for zone in gate.stored_fill_report(pcb)["zones"]] == want


def test_a_negative_minimum_thickness_widens_nothing() -> None:
    root = parse_string("(kicad_pcb (version 20240108) (zone (min_thickness -0.2)))")
    assert raw_geometry.fill_read_wider_mm(root, root.find("zone")) == 0


# --- copper KiCad reads and the comparison does not (review round 1) ------------------------------------------------


def _segment_board(tmp_path: Path) -> Path:
    """verify_pass_base in the KiCad 10 form plus a small GND zone the refill leaves empty (its minimum thickness is
    wider than its outline) whose legacy fill_segments KiCad turns into copper."""
    copy_fixture(PASS_BASE, tmp_path / "board")
    pcb = tmp_path / "board" / "verify_pass_base.kicad_pcb"
    root = write_layer.load(pcb)
    root.append(parse_string(
        f'(zone (net "GND") (layer "B.Cu") (uuid "{A}") (name "segments") (hatch edge 0.5) (connect_pads (clearance 0.3)) '
        "(min_thickness 2.5) (fill yes (thermal_gap 0.3) (thermal_bridge_width 2.5)) "
        "(polygon (pts (xy 144 92) (xy 146 92) (xy 146 94) (xy 144 94))) "
        "(fill_segments (pts (xy 144.5 92.5) (xy 145.5 92.5)) (pts (xy 144.5 93.5) (xy 145.5 93.5))))"))
    write_layer.save(root, pcb)
    return pcb


def test_verify_board_never_passes_a_legacy_segment_fill(tmp_path: Path) -> None:
    pcb = _segment_board(tmp_path)
    pinned = gate.pin_baseline_file(pcb)
    result = gate.verify_board(pcb, parity="not_applicable", parity_reason="fixture", baseline_path=pinned["baseline_path"])
    assert result["verdict"] == "INCOMPLETE", result["verdict"]
    [reason] = result["incomplete_reasons"]
    assert "segments" in reason and "fill_segments" in reason and gate.REPAIR_IN_KICAD in reason
