"""Placement hull of custom pads and per-reference reading (issue 233, follow-up of 228)."""

from __future__ import annotations

import math

import pytest

from boardproof import placement_anchor, write_layer


POLY = "(gr_poly (pts (xy 0 0) (xy 3 0) (xy 3 1)) (width 0) (fill yes))"


def _rot(origin: tuple[float, float], angle_deg: float, local: tuple[float, float]) -> tuple[float, float]:
    """KiCad's placement on a y-down page, written out independently of raw_geometry."""
    a = math.radians(angle_deg)
    return (origin[0] + local[0] * math.cos(a) + local[1] * math.sin(a),
            origin[1] - local[0] * math.sin(a) + local[1] * math.cos(a))  # fmt: skip


@pytest.mark.parametrize(("layer", "fp_angle", "pad_angle", "new_angle"), [
    ("F.Cu", 30.0, 50.0, 90.0),
    ("B.Cu", 90.0, 90.0, 0.0),
    ("B.Cu", 90.0, 135.0, 30.0),
])  # fmt: skip
def test_box_at_turns_the_primitive_box_with_the_pad(layer: str, fp_angle: float, pad_angle: float, new_angle: float) -> None:
    text = (
        f'(kicad_pcb (version 20241229) (footprint "X" (layer "{layer}") (at 50 40 {fp_angle:g}) '
        '(property "Reference" "U1" (at 0 0) (layer "F.SilkS")) '
        f'(pad "1" smd custom (at 1.585 0 {pad_angle:g}) (size 1.5 1.73) (layers "{layer}") '
        f"(primitives {POLY}))))"
    )
    part = placement_anchor.read_parts(write_layer.parse_string(text), {"U1"})[0]
    new_at = (70.0, 20.0)
    got = placement_anchor.box_at(part, new_at, new_angle)
    centre = _rot(new_at, new_angle, (1.585, 0.0))  # the pad's footprint-local place, moved with the footprint
    turned = pad_angle + (new_angle - fp_angle)  # pad angles are board-absolute: they turn by the difference
    pts = [_rot(centre, turned, c) for box in ((-0.75, -0.865, 0.75, 0.865), (0.0, 0.0, 3.0, 1.0))
           for c in ((box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3]))]  # fmt: skip
    want = (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))
    assert got == pytest.approx(want, abs=1e-6)
