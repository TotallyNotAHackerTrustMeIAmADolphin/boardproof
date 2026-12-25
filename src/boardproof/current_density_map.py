"""One picture of the whole board per copper layer behind ``report_copper_resistance`` (GitHub issue 738): at every place the highest
current density of all measured paths, each at its own current.

The idea comes from openMPPT's ``currentmap.py``. Its solver is not used: the values are those of the meshes and currents behind the
figures (``current_density_view.samples``). A path without a figure is named in every picture, so pale or missing copper is never
taken for copper without current. For looking, never evidence.
"""

from __future__ import annotations

import io
import math
from typing import Any

import numpy as np

from boardproof import current_density_view as view

LONG_SIDE_PX = 1800
CAP_PERCENTILE = 99.5  # pad corners can be many times over the rest; a scale to their height would leave the map pale
_WRAP = 120
_EDGE = (70, 70, 70)
_RAMP = np.array([(252, 255, 164), (249, 142, 9), (188, 55, 84), (87, 16, 110), (0, 0, 4)], dtype=float)
NOTE = ("The board maps are pictures for looking, no evidence: use the figures of the paths. Colour = the highest current density (A/mm2) of the paths "
        "listed in paths, each at its own current_a; those currents need not flow at the same time and are not added up. missing_paths are not in "
        "the map. highest_a_per_mm2 is the highest pixel. A pixel shows the copper at its centre, or, when none is there, the thin copper that crosses it, "
        "so copper thinner than a pixel is drawn one pixel wide; densities over the end of the scale have its darkest colour.")


def colours(density: np.ndarray, top: float) -> np.ndarray:
    place = np.clip(np.asarray(density, dtype=float) / top, 0, 1) * (len(_RAMP) - 1)
    return np.rint(np.stack([np.interp(place, np.arange(len(_RAMP)), _RAMP[:, i]) for i in range(3)], axis=-1)).astype(np.uint8)


def scale_end(values: list[np.ndarray]) -> float:
    """The next round value over nearly all pixels with current."""
    carrying = np.concatenate([v[v > 0] for v in values])
    return view.scale_top(float(np.percentile(carrying, CAP_PERCENTILE))) if len(carrying) else 1.0


def thin_copper(subject: view.Subject, layer: str, box: tuple, per_mm: float) -> list[tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """(rows, columns, A/mm2) of the mesh triangles so narrow that they can lie between the pixel centres, for each mesh with current.

    ``view.samples`` asks for the density at pixel centres, so it can miss such copper entirely, and the map would show copper with
    current as copper without. Each of these triangles is followed along its longest side in steps of half a pixel."""
    high, wide = view.size_px(box, per_mm)[::-1]
    found = []
    for mesh in view._carrying(subject, layer):
        corners = (mesh.pts[mesh.tri] + mesh.origin - np.array(box[:2])) * per_mm  # in pixels
        sides = np.roll(corners, -1, axis=1) - corners
        length = np.hypot(sides[..., 0], sides[..., 1])
        longest = length.argmax(axis=1)
        row = np.arange(len(corners))
        start, side, most = corners[row, longest], sides[row, longest], length[row, longest]
        area2 = np.abs(sides[:, 0, 0] * sides[:, 1, 1] - sides[:, 0, 1] * sides[:, 1, 0])
        narrow = np.flatnonzero(area2 < math.sqrt(2) * most)  # its height over the longest side is under a pixel's diagonal
        steps = np.ceil(most[narrow] * 2).astype(int) + 1
        which = np.repeat(narrow, steps)
        place = (np.arange(len(which)) - np.repeat(np.cumsum(steps) - steps, steps)) / np.repeat(np.maximum(steps - 1, 1), steps)
        points = start[which] + place[:, None] * side[which]
        points += (corners[which].mean(axis=1) - points) * 1e-6  # inside the triangle, not on the edge it shares
        cols, rows = np.floor(points).astype(int).T
        inside = (rows >= 0) & (rows < high) & (cols >= 0) & (cols < wide)
        density = np.hypot(*mesh.flow.T)[which] * subject.current_a / subject.thickness_mm[layer]
        found.append((rows[inside], cols[inside], density[inside]))
    return found


def _listed(label: str, names: list[str]) -> list[str]:
    """``names`` on as many lines as they need, none cut and none broken."""
    lines = [label]
    for i, name in enumerate(names):
        word = name + ("," if i < len(names) - 1 else "")
        if len(lines[-1]) + 1 + len(word) > _WRAP and lines[-1] != label:
            lines.append("   ")
        lines[-1] += " " + word
    return lines


def headlines(layer: str, um: float | None, highest: float, top: float, shown: list[str], missing: list[str], outline_complete: bool) -> list[str]:
    seen = f"up to {highest:.4g} A/mm2 in a pixel" if highest > 0 else "no current of these paths meets a pixel"
    if highest > top:
        seen += f"; over {top:g} A/mm2 all is the darkest colour"
    out = [f"{layer}{f', {um:.4g} um copper' if um else ''}, whole board: highest current density of the paths below, {seen}"]
    out += _listed("In this map:", shown)
    if missing:
        out += _listed("NOT in this map:", missing)
    if not outline_complete:
        out.append("The board outline could not be read or is not complete.")
    return out


class BoardMap:
    """Takes the measured paths one by one; ``draw`` gives the map of those taken so far."""

    def __init__(self, layers: list[str], outline: Any, nets: list[Any]) -> None:
        self.layers, self.outline = layers, outline
        boxes = [copper.bounds for net in nets for copper in net.copper.values() if not copper.is_empty]
        if outline.bbox_mm:
            boxes.append(outline.bbox_mm)
        corners = np.array(boxes, dtype=float).reshape(-1, 4)
        margin = view._MARGIN_MM
        self.box = (*(corners[:, :2].min(axis=0) - margin), *(corners[:, 2:].max(axis=0) + margin)) if boxes else (0.0, 0.0, 1.0, 1.0)
        wide, high = (self.box[i + 2] - self.box[i] for i in (0, 1))
        self.per_mm = min(view.MAX_PX_PER_MM, LONG_SIDE_PX / max(wide, high))
        shape = view.size_px(self.box, self.per_mm)[::-1]
        self.density = {layer: np.zeros(shape, dtype=np.float32) for layer in layers}
        self.copper = {layer: np.zeros(shape, dtype=bool) for layer in layers}
        self.thickness_mm: dict[str, float] = {}

    def add(self, subject: view.Subject) -> None:
        self.thickness_mm.update(subject.thickness_mm)
        for layer in self.layers:
            self.copper[layer] |= (view.ground(subject.copper[layer], self.box, self.per_mm) == view._STILL).all(axis=2)
            own = np.zeros_like(self.density[layer])
            for rows, cols, density in view.samples(subject, layer, self.box, self.per_mm):
                part = own[rows, cols]
                np.maximum(part, density, out=part)
            between = own == 0  # no copper with current of this path at the pixel's centre
            for rows, cols, density in thin_copper(subject, layer, self.box, self.per_mm):
                free = between[rows, cols]
                np.maximum.at(own, (rows[free], cols[free]), density[free].astype(own.dtype))
            np.maximum(self.density[layer], own, out=self.density[layer])

    def draw(self, shown: list[str], missing: list[str]) -> list[tuple[str, bytes, dict]]:
        """(layer, PNG, what it shows) for every copper layer, on one scale."""
        from PIL import Image

        top = scale_end(list(self.density.values()))
        out = []
        for layer in self.layers:
            density = self.density[layer]
            pixels = np.full((*density.shape, 3), 255, dtype=np.uint8)
            pixels[self.copper[layer]] = view._STILL
            pixels[density > 0] = colours(density[density > 0], top)
            picture = Image.fromarray(pixels)
            self._draw_outline(picture)
            thick, highest = self.thickness_mm.get(layer), float(density.max())
            head = headlines(layer, thick * 1000 if thick else None, highest, top, shown, missing, bool(self.outline.bbox_mm) and not self.outline.problems)
            sheet, (left, above) = self._sheet(picture, head, top)
            data = io.BytesIO()
            sheet.save(data, format="PNG")
            out.append((layer, data.getvalue(), {
                "layer": layer, "highest_a_per_mm2": float(f"{highest:.4g}"), "region_mm": [round(float(v), 4) for v in self.box],
                "region_px": [left, above, picture.width, picture.height], "scale_a_per_mm2": [0, top]}))
        return out

    def _draw_outline(self, picture: Any) -> None:
        from PIL import ImageDraw

        from boardproof.board_routing_view import _outline_points

        pen = ImageDraw.Draw(picture)
        for item in self.outline.items:
            points = [((x - self.box[0]) * self.per_mm - 0.5, (y - self.box[1]) * self.per_mm - 0.5) for x, y in _outline_points(item)]
            if len(points) > 1:
                pen.line(points, fill=_EDGE, width=2)

    def _sheet(self, picture: Any, head: list[str], top: float) -> tuple[Any, tuple[int, int]]:
        from PIL import Image, ImageDraw

        font = view._font()
        legend = ("copper of these nets without a value: end pads, barrels, no current.  No evidence: use the figures. Seen from the top. "
                  f"Pixel {1 / self.per_mm:.3g} mm; thinner copper is drawn one pixel wide.")
        text_px = max(8 + max(font.getlength(line) for line in head), 48 + font.getlength(legend)) + 8
        row, width, bar = 19, max(picture.width, view._WIDTH_PX, math.ceil(text_px)), 480
        above = row * len(head) + 8
        out = Image.new("RGB", (width, above + picture.height + 84), view._PAPER)
        out.paste(picture, (0, above))
        pen = ImageDraw.Draw(out)
        for i, line in enumerate(head):
            pen.text((8, 4 + i * row), line, font=font, fill=view._INK)
        y = above + picture.height + 10
        shades = colours(top * np.arange(bar) / (bar - 1), top)
        out.paste(Image.fromarray(np.broadcast_to(shades, (14, bar, 3)).copy()), (30, y))
        for fifth in range(6):
            x, text = 30 + (bar - 1) * fifth / 5, f"{top * fifth / 5:g}"
            pen.line((x, y + 14, x, y + 19), fill=view._INK)
            pen.text((x - font.getlength(text) / 2, y + 20), text, font=font, fill=view._INK)
        x = 30 + bar + 24
        pen.text((x, y - 2), "A/mm2 (linear; more than the end: its colour)", font=font, fill=view._INK)
        length = next(m * 10.0 ** p for p in range(3, -4, -1) for m in (5, 2, 1) if m * 10.0 ** p * self.per_mm <= 200)
        pen.line((x, y + 28, x + length * self.per_mm, y + 28), fill=view._INK, width=3)
        pen.text((x + length * self.per_mm + 8, y + 20), f"{length:g} mm", font=font, fill=view._INK)
        pen.rectangle((30, y + 51, 42, y + 63), fill=view._STILL)
        pen.text((48, y + 48), legend, font=font, fill=view._INK)
        return out, (0, above)

