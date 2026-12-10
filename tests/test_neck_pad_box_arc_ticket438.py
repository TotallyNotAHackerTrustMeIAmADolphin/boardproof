"""Issue 438: a custom contact pad's box must never miss part of its gr_poly outline. KiCad's
formatPolyPts (pcb_io_kicad_sexpr.cpp) writes ``(arc (start) (mid) (end))`` inside ``(pts ...)``;
an outward bulge missed there understates the width across the entry and lowers the entry limit
(a wrongly forced neck). Any pts entry other than a well-formed ``(xy)`` makes the pad unreadable."""
from __future__ import annotations

import pytest
from kicad_tools.sexp import parse_string

from boardproof.rung_backends import _pad_local_box

_PAD = ('(pad "1" smd custom (at 0 0) (size 0.2 0.2) (layers "F.Cu") '
        '(options (clearance outline) (anchor rect)) (primitives (gr_poly (pts {pts}) (width 0) (fill yes))))')


def _box(pts):
    return _pad_local_box(parse_string(_PAD.format(pts=pts)))


def test_a_plain_xy_outline_is_still_read():
    assert _box("(xy -1 -0.5) (xy 1 -0.5) (xy 1 0.5) (xy -1 0.5)") == pytest.approx((-1, -0.5, 1, 0.5))


def test_an_outward_arc_in_pts_makes_the_pad_unreadable():
    # The arc bulges to y = 1.5; the xy points alone give y <= 0.5.
    assert _box("(xy -1 -0.5) (xy 1 -0.5) (arc (start 1 0.5) (mid 0 1.5) (end -1 0.5))") is None


@pytest.mark.parametrize("entry", ["(foo 1 2)", "(xy 1)", "(xy a b)"])
def test_an_unknown_or_malformed_pts_entry_is_unreadable(entry):
    assert _box(f"(xy -1 -0.5) (xy 1 -0.5) {entry}") is None


# --- review follow-ups: empty pts and a malformed stroke are unreadable, never the anchor box ---------

_PAD_PRIM = ('(pad "1" smd custom (at 0 0) (size 0.2 0.2) (layers "F.Cu") '
             '(options (clearance outline) (anchor rect)) (primitives {prim}))')


@pytest.mark.parametrize("prim", ["(gr_poly (width 0) (fill yes))", "(gr_poly (pts) (width 0) (fill yes))"])
def test_a_gr_poly_with_no_points_is_unreadable(prim):
    assert _pad_local_box(parse_string(_PAD_PRIM.format(prim=prim))) is None


def test_a_malformed_stroke_makes_the_box_unreadable():
    assert _pad_local_box(parse_string(_PAD_PRIM.format(prim="(gr_poly (pts (xy 0 0) (xy 1 0)) (width x))"))) is None


def test_a_malformed_stroke_makes_the_reach_unbounded():
    from boardproof.rung_backends import _primitive_reach
    assert _primitive_reach(parse_string("(gr_line (start 0 0) (end 1 0) (width x))")) == float("inf")


def test_a_bare_width_with_no_value_is_malformed():
    assert _pad_local_box(parse_string(_PAD_PRIM.format(prim="(gr_poly (pts (xy 0 0) (xy 1 0)) (width))"))) is None
