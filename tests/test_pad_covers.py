"""raw_geometry.pad_covers and pads_cover: a point on a copper layer against a pad's real copper (GitHub issue 315).

Pads are parsed from raw ``(pad ...)`` text through ``raw_geometry.read_pad`` on a two-layer board (F.Cu, B.Cu).
"""

from __future__ import annotations

import math
from dataclasses import replace

import pytest
from kicad_tools.sexp import parse_string

from boardproof import raw_geometry

TWO = (("F.Cu", ""), ("B.Cu", ""))


def pad(text: str, fp_at=(100.0, 50.0), fp_angle=0.0, copper=TWO) -> raw_geometry.PadGeometry:
    return raw_geometry.read_pad(parse_string(text), fp_at, fp_angle, "footprint T1", copper)


def smd(shape: str, size="2 1", angle="", extra="", layers='"F.Cu" "F.Mask"') -> raw_geometry.PadGeometry:
    return pad(f'(pad "1" smd {shape} (at 0 0 {angle}) (size {size}) (layers {layers}) {extra})')


def test_a_rect_covers_its_corner_and_not_beyond_its_short_side() -> None:
    p = smd("rect")  # 2 x 1 at (100, 50)
    assert raw_geometry.pad_covers(p, "F.Cu", (100.99, 50.49)) is True  # the corner, outside the 1 mm half-larger-side circle
    assert raw_geometry.pad_covers(p, "F.Cu", (100.0, 50.51)) is False  # inside that circle, outside the short side
    assert raw_geometry.pad_covers(p, "F.Cu", (101.0, 50.5)) is True  # the edge counts


def test_the_layer_decides_and_a_wildcard_reaches_both_sides() -> None:
    assert raw_geometry.pad_covers(smd("rect"), "B.Cu", (100.0, 50.0)) is False
    th = pad('(pad "1" thru_hole rect (at 0 0) (size 2 1) (drill 0.5) (layers "*.Cu" "*.Mask"))')
    assert raw_geometry.pad_covers(th, "B.Cu", (100.9, 50.4)) is True


def test_a_circle_uses_its_diameter() -> None:
    p = smd("circle", size="1 1")
    assert raw_geometry.pad_covers(p, "F.Cu", (100.35, 50.35)) is True
    assert raw_geometry.pad_covers(p, "F.Cu", (100.4, 50.4)) is False  # in the box corner, off the circle


def test_an_oval_has_round_ends() -> None:
    p = smd("oval")  # 2 x 1: a stadium of radius 0.5 with centres at x +-0.5
    assert raw_geometry.pad_covers(p, "F.Cu", (100.5, 50.5)) is True
    assert raw_geometry.pad_covers(p, "F.Cu", (100.95, 50.45)) is False


def test_a_roundrect_uses_its_ratio_and_the_default() -> None:
    p = smd("roundrect", extra="(roundrect_rratio 0.4)")  # radius 0.4, inner corner (0.6, 0.1)
    assert raw_geometry.pad_covers(p, "F.Cu", (100.95, 50.45)) is False
    assert raw_geometry.pad_covers(p, "F.Cu", (100.85, 50.3)) is True
    assert raw_geometry.pad_covers(p, "F.Cu", (100.92, 50.42)) is False  # on the pad with the default 0.25 ratio
    q = smd("roundrect")  # default ratio 0.25: radius 0.25, inner corner (0.75, 0.25)
    assert raw_geometry.pad_covers(q, "F.Cu", (100.9, 50.4)) is True
    assert raw_geometry.pad_covers(q, "F.Cu", (100.99, 50.49)) is False


def test_the_pad_angle_and_the_footprint_transform_turn_the_outline() -> None:
    # pad angle 90 (board-absolute): the 2 x 1 rect stands upright, 1 wide and 2 tall
    p = smd("rect", angle="90")
    assert raw_geometry.pad_covers(p, "F.Cu", (100.4, 50.9)) is True
    assert raw_geometry.pad_covers(p, "F.Cu", (100.9, 50.4)) is False
    # the footprint turned 90 degrees moves the pad at local (1, 0) to page (100, 49)
    q = pad('(pad "1" smd rect (at 1 0 90) (size 2 1) (layers "F.Cu"))', fp_angle=90.0)
    assert raw_geometry.pad_covers(q, "F.Cu", (100.4, 49.9)) is True
    assert raw_geometry.pad_covers(q, "F.Cu", (100.9, 49.0)) is False


def test_the_drill_offset_moves_the_copper() -> None:
    p = pad('(pad "1" thru_hole rect (at 0 0) (size 1 1) (drill 0.4 (offset 1 0)) (layers "*.Cu"))')
    assert raw_geometry.pad_covers(p, "F.Cu", (101.4, 50.0)) is True
    assert raw_geometry.pad_covers(p, "F.Cu", (99.6, 50.0)) is False


@pytest.mark.parametrize("text", [
    '(pad "1" smd custom (at 0 0) (size 1 1) (layers "F.Cu") (primitives (gr_rect (start -1 -0.5) (end 1 0.5))))',
    '(pad "1" smd trapezoid (at 0 0) (size 2 1) (rect_delta 0.2 0) (layers "F.Cu"))',
    '(pad "1" smd roundrect (at 0 0) (size 2 1) (chamfer_ratio 0.2) (chamfer top_left) (layers "F.Cu"))',
    '(pad "1" smd roundrect (at 0 0) (size 2 1) (chamfer top_left) (layers "F.Cu"))',
    '(pad "1" np_thru_hole circle (at 0 0) (size 1 1) (drill 1) (layers "*.Cu"))',  # no ring: KiCad flashes no copper
    '(pad "1" thru_hole circle (at 0 0) (size 2 2) (drill 1) (layers "*.Cu") (remove_unused_layers yes))',
    '(pad "1" smd rect (at 0 0) (size 2 1) (layers "*In.Cu"))',
    '(pad "1" thru_hole roundrect (at 0 0) (size 2 1) (drill 0.4) (layers "*.Cu") '
    '(padstack (mode front_inner_back) (layer "Inner" (shape roundrect) (size 2 1)) (layer "B.Cu" (shape roundrect) (size 2 1))))',
])
def test_an_unproven_shape_or_layer_near_the_point_is_unknown(text: str) -> None:
    layer = "B.Cu" if "padstack" in text else "F.Cu"
    assert raw_geometry.pad_covers(pad(text), layer, (100.1, 50.1)) is None


def test_an_unproven_pad_far_from_the_point_is_not_there() -> None:
    p = pad('(pad "1" smd custom (at 0 0) (size 1 1) (layers "F.Cu") (primitives (gr_rect (start -1 -0.5) (end 3 0.5))))')
    assert raw_geometry.pad_covers(p, "F.Cu", (102.9, 50.0)) is None  # inside its primitives' reach
    assert raw_geometry.pad_covers(p, "F.Cu", (104.0, 50.0)) is False


def test_a_padstack_rect_on_back_uses_the_back_entry() -> None:
    p = pad('(pad "1" thru_hole rect (at 0 0) (size 2 1) (drill 0.4) (layers "*.Cu") '
            '(padstack (mode front_inner_back) (layer "Inner" (shape rect) (size 2 1)) (layer "B.Cu" (shape rect) (size 1 3))))')
    assert raw_geometry.pad_covers(p, "B.Cu", (100.0, 51.4)) is True
    assert raw_geometry.pad_covers(p, "F.Cu", (100.0, 51.4)) is False


def test_pads_cover_prefers_a_proven_cover_over_an_unknown() -> None:
    rect, custom = smd("rect"), pad('(pad "2" smd custom (at 0 0) (size 1 1) (layers "F.Cu"))')
    assert raw_geometry.pads_cover([custom, rect], "F.Cu", (100.0, 50.0)) is True
    assert raw_geometry.pads_cover([custom], "F.Cu", (100.0, 50.0)) is None
    assert raw_geometry.pads_cover([rect], "F.Cu", (100.0, 50.9)) is False
    assert raw_geometry.pads_cover([], "F.Cu", (100.0, 50.0)) is False


def test_the_inverse_rotation_turns_the_right_way_at_30_degrees() -> None:
    # local (0.9, 0.3) on a 2 x 1 rect at 30 degrees, placed with raw_geometry.place; the opposite turn puts it at |y| 0.63
    p = smd("rect", angle="30")
    assert raw_geometry.pad_covers(p, "F.Cu", (100.9294, 49.8098)) is True
    assert raw_geometry.pad_covers(p, "F.Cu", (100.6294, 50.7098)) is False  # local (0.9, 0.3) placed at -30 degrees


def test_the_inverse_rotation_with_a_footprint_angle() -> None:
    # footprint at 90 moves pad local (1, 0) to (100, 49); pad angle 120 board-absolute; local (0.9, 0.3) lands here
    q = pad('(pad "1" smd rect (at 1 0 120) (size 2 1) (layers "F.Cu"))', fp_angle=90.0)
    assert raw_geometry.pad_covers(q, "F.Cu", (99.8098, 48.0706)) is True


def test_the_roundrect_ratio_is_capped_at_one_half() -> None:
    # rratio 0.8 is read as 0.5 (an oval-ended 2 x 1): (0.95, 0) is on it; an uncapped 0.8 radius would leave it off
    p = smd("roundrect", extra="(roundrect_rratio 0.8)")
    assert raw_geometry.pad_covers(p, "F.Cu", (100.95, 50.0)) is True


def test_an_npth_pad_with_an_annular_ring_has_copper() -> None:
    # KiCad PAD::IsOnCopperLayer: an NPTH circle larger than its drill keeps an annular ring (issue 423).
    p = pad('(pad "1" np_thru_hole circle (at 0 0) (size 2 2) (drill 1) (layers "*.Cu"))')
    assert raw_geometry.pad_covers(p, "F.Cu", (100.1, 50.1)) is True


def test_reach_is_worked_out_once_per_pad_and_an_unknown_one_stays_not_proven(monkeypatch: pytest.MonkeyPatch) -> None:
    # issue 877: pads_cover asks every pad about every joint
    calls = []
    real = raw_geometry.layer_boxes
    monkeypatch.setattr(raw_geometry, "layer_boxes", lambda p, *a: calls.append(p) or real(p, *a))
    p, odd = smd("rect"), smd("rect")
    for _ in range(3):
        assert raw_geometry.pads_cover([p], "F.Cu", (100.0, 50.0)) is True
    assert len(calls) == 1

    def unmeasured(*_a):
        raise raw_geometry.RawGeometryError("not measured")

    monkeypatch.setattr(raw_geometry, "layer_boxes", unmeasured)
    monkeypatch.setattr(raw_geometry, "pad_outline", lambda *a: None)
    for _ in range(2):  # no distance proves a point clear of it
        assert raw_geometry.pads_cover([p, odd], "F.Cu", (900.0, 900.0)) is None


def test_a_pad_index_answers_as_the_list_does() -> None:
    # issue 877: the index leaves out only pads that answer False by their reach; an unknown reach stays in every query
    unknown = smd("rect")
    object.__setattr__(unknown, "_reach", float("inf"))
    object.__setattr__(unknown, "shape", "custom")
    object.__setattr__(unknown, "copper", (replace(unknown.copper[0], shape="custom"),))
    huge = smd("rect", size="90 90")
    small = [pad(f'(pad "1" smd circle (at {x} {y}) (size 1.5 1.5) (layers "F.Cu"))') for x in range(0, 12, 3) for y in (0, 5)]
    points = [(100.0 + x / 4, 50.0 + y / 4) for x in range(-12, 60) for y in range(-12, 30)] + [(900.0, 900.0), (math.inf, 0.0)]
    for pads in (small, small + [huge], small + [unknown]):
        index = raw_geometry.PadIndex(pads)
        plain = [raw_geometry.pads_cover(pads, "F.Cu", p) for p in points]
        assert [raw_geometry.pads_cover(index, "F.Cu", p) for p in points] == plain
    assert raw_geometry.pads_cover(raw_geometry.PadIndex(small + [unknown]), "F.Cu", (900.0, 900.0)) is None
    assert len(raw_geometry.PadIndex(small).near((100.0, 50.0))) < len(small)


def test_a_pad_index_keeps_the_edge_margin_and_takes_an_absurdly_large_pad() -> None:
    # issue 877: a custom pad whose reach ends 1e-6 short of the cell border at x = 102, and one too large for any range
    edge = pad('(pad "1" smd custom (at 0.999999 0) (size 1.2 1.6) (layers "F.Cu"))')
    assert raw_geometry.pads_cover([edge], "F.Cu", (102.0, 50.0)) is None
    assert raw_geometry.pads_cover(raw_geometry.PadIndex([edge]), "F.Cu", (102.0, 50.0)) is None
    vast = smd("rect", size="1e19 1e19")
    assert raw_geometry.pads_cover(raw_geometry.PadIndex([vast]), "F.Cu", (900.0, 900.0)) is True
