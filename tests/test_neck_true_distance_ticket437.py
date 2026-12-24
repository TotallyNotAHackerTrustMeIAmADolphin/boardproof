"""Issue 437: the neck judgement uses the true edge distance across a pad entry (F1), a custom pad with
an unread primitive reaches only as far as its readable primitives bound it (F3), and a pad with
per-layer ``(padstack ...)`` sizes fails closed (never a contact, an unreadable neighbour).

Board set-up as in ``test_neck_pad_limits_ticket29``: TP1 at (120, 120), pad 1 the +3V3 contact, an SMD
rect 0.8 x 0.2 mm (Power class 0.4 mm, clearance 0.2 mm). Here the 0.15 mm track leaves the contact
centre at 45 degrees, to (119, 119).
"""

from __future__ import annotations

import pytest

from boardproof import rung_backends

from tests.test_neck_pad_limits_ticket29 import _footprint
from tests._fixture_copy import copy_fixture
from tests.test_neck_pad_entry_protocol6 import BOARD_NAME, RUNG1
from tests.test_neck_pad_entry_protocol6 import _classify


@pytest.fixture
def board(tmp_path):
    copy_fixture(RUNG1, tmp_path / "proj")
    return tmp_path / "proj" / BOARD_NAME


def test_crossing_rectangles_with_no_corner_inside_have_distance_zero():
    """A plus sign: two crossing bars, neither has a corner inside the other."""
    from boardproof.rung_backends import _quad_distance

    bar_x = [(-2, -0.5), (2, -0.5), (2, 0.5), (-2, 0.5)]
    bar_y = [(-0.5, -2), (0.5, -2), (0.5, 2), (-0.5, 2)]
    assert _quad_distance(bar_x, bar_y) == 0.0
    inner = [(-0.1, -0.1), (0.1, -0.1), (0.1, 0.1), (-0.1, 0.1)]
    assert _quad_distance(bar_x, inner) == 0.0
    assert _quad_distance(bar_x, [(x + 5, y) for x, y in bar_y]) == pytest.approx(2.5)


# --- F3: an unread custom pad reaches only as far as its primitives bound it -------------------------

_CUSTOM = ('(pad "2" smd custom (at 0 {y}) (size 0.2 0.2) (layers "F.Cu") (net 8 "GND") '
           '(options (clearance outline) (anchor rect)) (primitives {prim}))')


def test_a_primitive_with_no_bound_keeps_an_unbounded_reach(board):
    _footprint(board, _CUSTOM.format(y=20, prim="(gr_bbox (start -0.1 -0.1) (end 0.1 0.1))"))
    with pytest.raises(rung_backends.UnderWidthCheckError, match="does not read"):
        _classify(board)


# --- per-layer padstack sizes: never read, fail closed -----------------------------------------------

_STACK = ('(pad "2" smd rect (at 0 {y}) (size 0.2 0.2) (layers "F.Cu") (net 8 "GND") '
          '(padstack (mode custom) (layer "F.Cu" (shape rect) (size 2 2) (offset 0.5 0))))')


def test_a_padstack_neighbour_is_unreadable_and_stops_a_near_judgement(board):
    """The top-level (size) says 0.2 mm (0.4 mm from the contact: not forcing), but the F.Cu layer of the
    padstack is 2 mm: the pad is unreadable and, near the contact, stops the judgement."""
    _footprint(board, _STACK.format(y=0.6))
    with pytest.raises(rung_backends.UnderWidthCheckError, match="does not read"):
        _classify(board)


_SMALL_CIRCLE = "(gr_circle (center 0 0) (end 0.1 0) (width 0) (fill yes))"  # makes the box unreadable


def test_an_arc_inside_a_gr_poly_outline_counts_by_its_circumcircle(board):
    """KiCad writes (arc (start) (mid) (end)) inside a polygon's (pts). Through (+-0.1, 0) and (0, 3) the
    circle has centre (0, 1.498) and radius 1.502: reach 3.0 mm. 5 mm away: 5 - 3.0 - 0.41 = 1.59 < 3,
    in reach (the (xy) points alone reach 0.1 mm)."""
    poly = "(gr_poly (pts (xy -0.1 0) (xy 0.1 0) (arc (start 0.1 0) (mid 0 3) (end -0.1 0))) (width 0) (fill yes))"
    _footprint(board, _CUSTOM.format(y=5, prim=poly + " " + _SMALL_CIRCLE))
    with pytest.raises(rung_backends.UnderWidthCheckError, match="does not read"):
        _classify(board)
