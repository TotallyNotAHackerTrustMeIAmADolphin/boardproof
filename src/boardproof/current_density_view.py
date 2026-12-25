"""Pictures of the current density behind ``report_copper_resistance`` (GitHub issue 704): one PNG per copper layer of the net.

The colour of a pixel is the current density of the triangle at its centre, taken from the same meshes and currents
(``sheet_current.Solution``) as the figures of the path. Nothing is solved, averaged or smoothed here. All layers of a path have
one region and one colour scale. For looking, never evidence: the figures are in the result.
"""

from __future__ import annotations

import io
import math
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import numpy as np

from boardproof import sheet_current as sc

LONG_SIDE_PX = 1400
MAX_PX_PER_MM = 100.0
DECADES = 3  # the scale runs from a thousandth of its top to its top, logarithmic
_MARGIN_MM = 1.0
_NOTHING = 1e-6  # of the path's peak: a loop at one potential carries only the rounding of the solution
_WIDTH_PX = 900  # at least, so that the text has room
_RAMP = np.array([(68, 1, 84), (59, 82, 139), (33, 145, 140), (94, 201, 98), (253, 231, 37)], dtype=float)
_STILL, _WHITE, _PAPER, _INK = (205, 205, 205), (255, 255, 255), (240, 240, 240), (20, 20, 20)
_SOURCE, _SINK, _SPOT = (200, 0, 160), (0, 90, 220), (220, 0, 0)
NOTE = ("Pictures for looking, no evidence: use the figures. Colour = current density (A/mm2) of the mesh element at the pixel's centre, from the "
        "solution behind the figures; copper thinner than a pixel can be missing. The layers of a path share one scale and are seen from the "
        "top. carries_current is false for a layer under a millionth of the path's highest density; visible is true when a pixel shows a density "
        "of the layer (false also when it carries none). A measured path without images has no current in a copper layer; a path without a figure has no picture.")


@dataclass
class Subject:
    """What the pictures of one path show. ``ends``: (source shapes, sink shapes) per layer; ``spots``: the listed tightest_spots."""

    solution: sc.Solution
    copper: dict[str, Any]  # every copper layer -> the net's drawn copper
    thickness_mm: dict[str, float]
    current_a: float
    peak_a_per_mm2: float
    ends: dict[str, tuple[list, list]]
    spots: list[dict]
    lines: list[str]  # path, terminals, current, tolerance


def scale_top(peak: float) -> float:
    """The next 1, 2 or 5 times a power of ten that is not under ``peak``."""
    step = 10.0 ** math.floor(math.log10(peak))
    return next(float(f"{m * step:.3g}") for m in (1, 2, 5, 10) if m * step >= peak * (1 - 1e-9))


def colours(density: np.ndarray, top: float) -> np.ndarray:
    """RGB of densities in A/mm2; what is over ``top`` or under its thousandth gets the colour of that end."""
    with np.errstate(divide="ignore"):
        share = 1 + np.log10(np.asarray(density, dtype=float) / top) / DECADES
    place = np.clip(share, 0, 1) * (len(_RAMP) - 1)
    return np.rint(np.stack([np.interp(place, np.arange(len(_RAMP)), _RAMP[:, i]) for i in range(3)], axis=-1)).astype(np.uint8)


def ticks(top: float) -> list[float]:
    """The 1-2-5 values from the bottom of the scale to its top."""
    out, low = [], top / 10 ** DECADES
    for power in range(math.floor(math.log10(low)) - 1, math.ceil(math.log10(top)) + 1):
        out.extend(float(f"{m * 10.0 ** power:.3g}") for m in (1, 2, 5))
    return [t for t in out if low * (1 - 1e-9) <= t <= top * (1 + 1e-9)]


def _region(subject: Subject) -> tuple[float, float, float, float]:
    boxes = [m.sheet.copper.bounds for m in subject.solution.meshes]
    boxes += [shape.bounds for sides in subject.ends.values() for shapes in sides for shape in shapes]
    lows, highs = np.array(boxes)[:, :2].min(axis=0), np.array(boxes)[:, 2:].max(axis=0)
    return tuple(float(v) for v in (*(lows - _MARGIN_MM), *(highs + _MARGIN_MM)))  # type: ignore[return-value]


def _outlines(shape: Any) -> list[Any]:
    parts = [shape] if shape.geom_type == "Polygon" else [p for g in getattr(shape, "geoms", []) for p in _outlines(g)]
    return sorted((p for p in parts if not p.is_empty), key=lambda p: -p.envelope.area)  # a piece in a hole of another comes after it


def _carrying(subject: Subject, layer: str) -> list[Any]:
    """The meshes of ``layer`` with current of this path, by the solution itself and not by what a pixel happens to meet."""
    least = subject.peak_a_per_mm2 * _NOTHING
    return [m for m in subject.solution.meshes if m.sheet.tag == layer
            and float(np.hypot(*m.flow.T).max()) * subject.current_a / subject.thickness_mm[layer] > least]


def headline(layer: str, um: float | None, carries: bool, highest: float) -> str:
    seen = f"up to {highest:.4g} A/mm2 in a pixel" if highest > 0 else "carries current, but no pixel of this picture meets its copper"
    return f"{layer}{f', {um:.4g} um copper' if um else ''}: {seen if carries else 'no current of this path on this layer'}"


def size_px(box: tuple, per_mm: float) -> tuple[int, int]:
    """(width, height) of a picture of ``box``."""
    width, height = (max(1, math.ceil((box[i + 2] - box[i]) * per_mm)) for i in (0, 1))
    return width, height


def _px(ring: Any, box: tuple, per_mm: float) -> list[tuple[float, float]]:
    return [((x - box[0]) * per_mm - 0.5, (y - box[1]) * per_mm - 0.5) for x, y in ring.coords]


def ground(copper: Any, box: tuple, per_mm: float) -> np.ndarray:
    """The pixels of ``copper`` in the colour of copper without a value, on white."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", size_px(box, per_mm), _WHITE)
    draw = ImageDraw.Draw(image)
    for piece in _outlines(copper):
        draw.polygon(_px(piece.exterior, box, per_mm), fill=_STILL)
        for hole in piece.interiors:
            draw.polygon(_px(hole, box, per_mm), fill=_WHITE)
    return np.array(image)


def samples(subject: Subject, layer: str, box: tuple, per_mm: float) -> Iterator[tuple[slice, slice, np.ndarray]]:
    """(rows, columns, A/mm2 at the pixel centres, 0 beside the mesh) for every mesh of ``layer`` with current of this path."""
    width, height = size_px(box, per_mm)
    for mesh in _carrying(subject, layer):
        x0, y0, x1, y1 = mesh.sheet.copper.bounds
        cols = np.arange(max(0, math.floor((x0 - box[0]) * per_mm)), min(width, math.ceil((x1 - box[0]) * per_mm)))
        rows = np.arange(max(0, math.floor((y0 - box[1]) * per_mm)), min(height, math.ceil((y1 - box[1]) * per_mm)))
        gx, gy = np.meshgrid((cols + 0.5) / per_mm + box[0], (rows + 0.5) / per_mm + box[1])
        flow = sc.flow_at(mesh, np.column_stack([gx.ravel(), gy.ravel()]) - mesh.origin).reshape(gx.shape)
        yield slice(rows[0], rows[-1] + 1), slice(cols[0], cols[-1] + 1), flow * subject.current_a / subject.thickness_mm[layer]


def _map(subject: Subject, layer: str, box: tuple, per_mm: float, top: float) -> tuple[Any, float]:
    """(the picture of one layer, the highest density of a pixel in it)."""
    from PIL import Image, ImageDraw

    pixels = ground(subject.copper[layer], box, per_mm)
    highest = 0.0
    for rows, cols, density in samples(subject, layer, box, per_mm):
        part = pixels[rows, cols]
        part[density > 0] = colours(density[density > 0], top)
        highest = max(highest, float(density.max()))
    image = Image.fromarray(pixels)
    draw = ImageDraw.Draw(image)
    for shapes, colour in zip(subject.ends.get(layer, ([], [])), (_SOURCE, _SINK), strict=True):
        for shape in shapes:
            for piece in _outlines(shape):
                draw.line(_px(piece.exterior, box, per_mm), fill=colour, width=2)
    for number, spot in enumerate(subject.spots, 1):
        if spot["layer"] == layer:
            x, y = (spot["x_mm"] - box[0]) * per_mm, (spot["y_mm"] - box[1]) * per_mm
            draw.ellipse((x - 9, y - 9, x + 9, y + 9), outline=_SPOT, width=2)
            draw.text((x + 11, y - 9), str(number), fill=_SPOT, font=_font(15))
    return image, highest


def _font(size: int = 14) -> Any:
    from PIL import ImageFont

    return ImageFont.load_default(size)


def _fitted(text: str, width: float) -> str:
    font = _font()
    if font.getlength(text) <= width:
        return text
    while text and font.getlength(text + " ...") > width:
        text = text[:-1]
    return text + " ..."


def _sheet(picture: Any, head: list[str], per_mm: float, top: float) -> tuple[Any, tuple[int, int]]:
    """The picture with its text above and the scales below; and where its top left pixel is."""
    from PIL import Image, ImageDraw

    row, width = 19, max(picture.width, _WIDTH_PX)
    above = row * len(head) + 8
    out = Image.new("RGB", (width, above + picture.height + 104), _PAPER)
    out.paste(picture, (0, above))
    draw, font = ImageDraw.Draw(out), _font()
    for i, line in enumerate(head):
        draw.text((8, 4 + i * row), _fitted(line, width - 16), font=font, fill=_INK)
    y = above + picture.height + 10
    bar = 480
    shades = colours(top * 10.0 ** (DECADES * (np.arange(bar) / (bar - 1) - 1)), top)
    out.paste(Image.fromarray(np.broadcast_to(shades, (14, bar, 3)).copy()), (30, y))
    for value in ticks(top):
        x = 30 + (bar - 1) * (1 + math.log10(value / top) / DECADES)
        draw.line((x, y + 14, x, y + 19), fill=_INK)
        text = f"{value:g}"
        draw.text((x - font.getlength(text) / 2, y + 20), text, font=font, fill=_INK)
    draw.text((30 + bar + 24, y - 2), "A/mm2 (beyond an end: its colour)", font=font, fill=_INK)
    length = next(m * 10.0 ** p for p in range(3, -4, -1) for m in (5, 2, 1) if m * 10.0 ** p * per_mm <= 200)
    x = 30 + bar + 24
    draw.line((x, y + 28, x + length * per_mm, y + 28), fill=_INK, width=3)
    draw.text((x + length * per_mm + 8, y + 20), f"{length:g} mm", font=font, fill=_INK)
    x, y = 30.0, y + 48
    for text, colour in (("source", _SOURCE), ("sink", _SINK), ("tightest_spots", _SPOT),
                         ("copper of the net without a value here: end pads, barrels, no current", _STILL)):
        draw.rectangle((x, y + 3, x + 12, y + 15), fill=colour)
        draw.text((x + 18, y), text, font=font, fill=_INK)
        x += 18 + font.getlength(text) + 20
    draw.text((30, y + row), _fitted("No evidence: use the figures of the result. Seen from the top. "
                                     f"One pixel is {1 / per_mm:.3g} mm; thinner copper can be missing.", width - 40), font=font, fill=_INK)
    return out, (0, above)


def draw(subject: Subject) -> list[tuple[str, bytes, dict]]:
    """(layer, PNG, what it shows) for every copper layer; none when no copper layer carries the current."""
    if not subject.solution.meshes or not subject.peak_a_per_mm2 > 0:
        return []
    box, top = _region(subject), scale_top(subject.peak_a_per_mm2)
    per_mm = min(MAX_PX_PER_MM, LONG_SIDE_PX / max(box[2] - box[0], box[3] - box[1]))
    out = []
    for layer in subject.copper:
        picture, highest = _map(subject, layer, box, per_mm, top)
        carries = bool(_carrying(subject, layer))
        thick = subject.thickness_mm[layer] * 1000 if layer in subject.thickness_mm else None
        head = [headline(layer, thick, carries, highest), *subject.lines]
        sheet, (left, above) = _sheet(picture, head, per_mm, top)
        data = io.BytesIO()
        sheet.save(data, format="PNG")
        out.append((layer, data.getvalue(), {
            "layer": layer, "carries_current": carries, "visible": highest > 0, "region_mm": [round(v, 4) for v in box], "region_px": [left, above, picture.width, picture.height],
            "scale_a_per_mm2": [top / 10 ** DECADES, top]}))
    return out
