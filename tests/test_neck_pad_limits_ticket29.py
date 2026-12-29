"""Issue 29, items 4 and 5: the neck judgement's pad-geometry limits fail closed.

Each case adds a test footprint TP1 at (120, 120) on a ``tmp_path`` copy of the rung-1 input (through
``write_layer``, never a text edit): pad 1 is the +3V3 contact, an SMD rect 0.8 x 0.2 mm at the
footprint origin, and the track leaves it along -x at 0.15 mm (Power class 0.4 mm, clearance 0.2 mm,
board minimum 0.127 mm). Pad edges in y are 119.9 and 120.1.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import rung_backends, write_layer
from tests._fixture_copy import copy_fixture
from tests.test_neck_pad_entry_protocol6 import BOARD_NAME, RUNG1, _add, _by_width, _classify


@pytest.fixture
def board(tmp_path):
    copy_fixture(RUNG1, tmp_path / "proj")
    return tmp_path / "proj" / BOARD_NAME

CONTACT = '(pad "1" smd rect (at 0 0) (size 0.8 0.2) (layers "F.Cu") (net 1 "+3V3"))'
TRACK = [((120.0, 120.0), (119.0, 120.0), 0.15)]
# The pad formula counts the neighbour, and the contact's other side is open, so nothing proves the neck (issue 768).
# A neighbour the formula does not count gives not_forced_by_pad_geometry instead.
COUNTED = [(0.15, "fail", "not_proven_forced")]


def _footprint(board_path: Path, *neighbours: str, track=TRACK):
    root = write_layer.load(board_path)
    root.children.append(parse_string(
        '(footprint "TEST:TP" (layer "F.Cu") (at 120 120) (property "Reference" "TP1") '
        + CONTACT + " " + " ".join(neighbours) + ")"))
    write_layer.save(root, board_path)
    _add(board_path, track)


def test_a_rect_neighbour_beside_the_contact_is_counted(board):
    """Control for the two item-4 cases: a GND rect whose copper reaches y = 120.25 (gap 0.15 mm):
    0.2 + 2 (0.15 - 0.2) = 0.1 < 0.4, counted."""
    _footprint(board, '(pad "2" smd rect (at 0 0.4) (size 0.8 0.3) (layers "F.Cu") (net 8 "GND"))')
    assert _by_width(_classify(board)) == COUNTED


def test_an_npth_hole_without_a_copper_ring_is_not_a_neighbour(board):
    """Item 4: an NPTH pad no larger than its drill has no copper (KiCad PAD::IsOnCopperLayer, issue 423),
    even when its layers say *.Cu, so it cannot force a neck."""
    _footprint(board, '(pad "" np_thru_hole circle (at 0 0.4) (size 0.3 0.3) (drill 0.3) (layers "*.Cu" "*.Mask"))')
    assert _by_width(_classify(board)) == [(0.15, "fail", "not_forced_by_pad_geometry")]


def test_an_npth_pad_with_a_copper_ring_is_a_neighbour(board):
    _footprint(board, '(pad "" np_thru_hole circle (at 0 0.4) (size 0.3 0.3) (drill 0.2) (layers "*.Cu" "*.Mask"))')
    assert _by_width(_classify(board)) == COUNTED


def test_a_custom_neighbour_is_judged_by_its_anchor_only(board):
    """Item 4: a custom neighbour's polygon reaching toward the contact is read only as its bounding box,
    which can claim copper that is not there; the neighbour therefore counts by its anchor alone (anchor
    rect at y 120.9..121.1, gap 0.8 mm: limit 1.4 mm), so the neck is not forced."""
    _footprint(board, '(pad "2" smd custom (at 0 1.0) (size 0.2 0.2) (layers "F.Cu") (net 8 "GND") '
                      '(options (clearance outline) (anchor rect)) '
                      '(primitives (gr_poly (pts (xy -0.4 -0.75) (xy 0.4 -0.75) (xy 0 0)) (width 0))))')
    assert _by_width(_classify(board)) == [(0.15, "fail", "not_forced_by_pad_geometry")]


def test_a_large_unreadable_pad_whose_edge_is_close_stops_the_judgement(board):
    """Item 5: a 5 mm trapezoid (unreadable) whose centre is 3.5 mm from the contact centre but whose
    edge is 0.2 mm from the contact edge (left edge x = 120.6 vs contact x = 120.4) must report the
    unreadable pad, not fall through to not_forced_by_pad_geometry."""
    _footprint(board, '(pad "2" smd trapezoid (at 3.1 1.625) (size 5 5) (layers "F.Cu") (net 8 "GND"))')
    with pytest.raises(rung_backends.UnderWidthCheckError, match="does not read"):
        _classify(board)


def test_a_far_unreadable_pad_does_not_stop_the_judgement(board):
    """The reach is measured edge to edge: the same trapezoid 10 mm away is out of reach."""
    _footprint(board, '(pad "2" smd trapezoid (at 13 0) (size 5 5) (layers "F.Cu") (net 8 "GND"))')
    assert _by_width(_classify(board)) == [(0.15, "fail", "not_forced_by_pad_geometry")]


# --- review follow-ups F2, F4, F5 -------------------------------------------------------------------


def test_an_npth_rect_the_size_of_its_drill_keeps_copper_and_is_counted(board):
    """F2: KiCad PAD::IsOnCopperLayer drops the copper of an NPTH pad only for a circle or an oval;
    a rect NPTH pad keeps it, so it stays a neighbour."""
    _footprint(board, '(pad "" np_thru_hole rect (at 0 0.4) (size 0.3 0.3) (drill 0.3) (layers "*.Cu" "*.Mask"))')
    assert _by_width(_classify(board)) == COUNTED


def test_an_npth_oval_with_a_drill_offset_keeps_copper_and_is_counted(board):
    """F2: with a drill offset KiCad keeps the NPTH pad's copper, even when it is no larger than the drill."""
    _footprint(board, '(pad "" np_thru_hole oval (at 0 0.4) (size 0.3 0.3) (drill oval 0.3 0.3 (offset 0.01 0)) '
                      '(layers "*.Cu" "*.Mask"))')
    assert _by_width(_classify(board)) == COUNTED


def test_a_trapezoid_reach_bound_includes_its_rect_delta(board):
    """F4: the unreadable trapezoid's radius bound is hypot(5 + 2, 5 + 2) / 2 = 4.95 mm with its 2 mm
    rect_delta (3.54 mm without). Centre 7.5 mm away, contact half-diagonal 0.41 mm: 7.5 - 4.95 - 0.41 =
    2.14 < 3 stops the judgement; without the delta 3.55 >= 3 would let it through."""
    _footprint(board, '(pad "2" smd trapezoid (at 7.5 0) (size 5 5) (rect_delta 0 2) (layers "F.Cu") (net 8 "GND"))')
    with pytest.raises(rung_backends.UnderWidthCheckError, match="does not read"):
        _classify(board)


def test_a_custom_pad_without_an_anchor_stops_the_judgement(board):
    """F5: a custom neighbour with no (options (anchor ...)) is unreadable: a clear check error, never an
    AttributeError and never a judged neck."""
    _footprint(board, '(pad "2" smd custom (at 0 0.4) (size 0.2 0.2) (layers "F.Cu") (net 8 "GND") '
                      '(primitives (gr_poly (pts (xy -0.1 -0.1) (xy 0.1 -0.1) (xy 0 0.1)) (width 0))))')
    with pytest.raises(rung_backends.UnderWidthCheckError, match="does not read"):
        _classify(board)
