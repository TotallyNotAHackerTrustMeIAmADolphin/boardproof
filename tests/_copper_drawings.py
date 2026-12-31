"""Copper drawings and texts for the slot and copper-to-edge tests (issue 891), as tokens for the write layer."""

from __future__ import annotations

import uuid

FONT = "(effects (font (size 1 1) (thickness 0.15)))"
KINDS = ("line", "arc", "circle", "rect", "poly", "curve", "text", "text_box")


def uid(tag: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"issue-891/{tag}"))


def drawing(kind: str, x: float, y: float, prefix: str = "gr", layer: str = "F.Cu", tag: str = "") -> str:
    """One ``gr_*`` (or ``fp_*``) item of ``kind`` about 2 mm wide around (x, y), in the frame of its parent."""
    name, tail = f"{prefix}_{kind}", f'(layer "{layer}") (uuid "{uid(tag or prefix + kind)}")'
    stroke = "(stroke (width 0.2) (type solid))"

    def p(dx: float, dy: float) -> str:
        return f"{x + dx:g} {y + dy:g}"

    if kind == "line":
        return f"({name} (start {p(-1, 0)}) (end {p(1, 0)}) {stroke} {tail})"
    if kind == "arc":
        return f"({name} (start {p(-1, 0)}) (mid {p(0, -1)}) (end {p(1, 0)}) {stroke} {tail})"
    if kind == "circle":
        return f"({name} (center {p(0, 0)}) (end {p(1, 0)}) {stroke} (fill no) {tail})"
    if kind == "rect":
        return f"({name} (start {p(-1, -0.5)}) (end {p(1, 0.5)}) {stroke} (fill no) {tail})"
    if kind == "poly":
        pts = f"(xy {p(-1, 0.5)}) (arc (start {p(-1, -0.5)}) (mid {p(0, -1)}) (end {p(1, -0.5)})) (xy {p(1, 0.5)})"
        return f"({name} (pts {pts}) {stroke} (fill yes) {tail})"
    if kind == "curve":
        return f"({name} (pts (xy {p(-1, 0)}) (xy {p(-0.5, -1)}) (xy {p(0.5, 1)}) (xy {p(1, 0)})) {stroke} {tail})"
    words = '"LIVE"' if prefix == "gr" else 'user "LIVE"'
    if kind == "text":
        return f"({name} {words} (at {p(0, 0)} 0) {tail} {FONT})"
    return (f'({name} "LIVE" (start {p(-2, -1)}) (end {p(2, 1)}) (margins 0.2 0.2 0.2 0.2) {tail} {FONT}'
            " (border yes) (stroke (width 0.1) (type solid)))")


def footprint(body: str, x: float, y: float, angle: float = 0, ref: str = "G1") -> str:
    return (f'(footprint "T:{ref}" (layer "F.Cu") (uuid "{uid(ref)}") (at {x} {y} {angle})'
            f' (property "Reference" "{ref}" (at 0 -3 {angle}) (layer "F.Fab") (uuid "{uid(ref + "/ref")}") {FONT}) {body})')
