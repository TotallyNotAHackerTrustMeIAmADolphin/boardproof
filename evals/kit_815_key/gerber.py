"""Copper Gerbers as KiCad writes them: what they draw, and a picture of a window of it.

`draws` gives the drawing commands with every aperture written out, so that two files compare by what they draw
and not by their aperture numbers, comments or attributes. A command it does not know raises `Unreadable`:
nothing is assumed equal. `picture` draws a window for a person; rounded and free shapes are approximated, the
same way for both files that are compared.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from PIL import Image, ImageDraw


class Unreadable(ValueError):
    pass


def draws(text: str) -> Counter:
    macros: dict[str, str] = {}
    apertures: dict[str, tuple] = {}
    for block in re.findall(r"%(.*?)%", text, re.DOTALL):
        words = [w.strip() for w in block.split("*") if w.strip()]
        head = words[0] if words else ""
        if head.startswith("AM"):
            macros[head[2:]] = "*".join(words[1:])
        elif head.startswith("ADD"):
            got = re.fullmatch(r"ADD(\d+)([^,]+)(?:,(.*))?", head)
            if not got:
                raise Unreadable(head)
            name, params = got[2], tuple(float(v) for v in got[3].split("X")) if got[3] else ()
            apertures[got[1]] = (name, macros.get(name, ""), params)
        elif not (head.startswith(("TF", "TA", "TO", "TD")) or head in ("MOMM", "LPD", "LPC")
                  or re.fullmatch(r"FSLAX\d6Y\d6", head)):
            raise Unreadable(head)
    scale = re.search(r"FSLAX\d(\d)Y\d\1", text)
    if not scale or "MOMM" not in text:
        raise Unreadable("no format in millimetres")
    unit = 10.0 ** -int(scale[1])

    out: Counter = Counter()
    aperture, polarity, mode, region, contour = None, "D", "G01", False, []
    x = y = 0.0
    body = re.sub(r"%(.*?)%", lambda m: m[0][1:-1] if m[1] in ("LPD*", "LPC*") else "", text, flags=re.DOTALL)
    for word in (w.strip() for w in body.split("*")):
        if not word or word.startswith("G04") or word in ("M02", "G75", "G74"):
            continue
        if word in ("LPD", "LPC"):
            polarity = word[2]
        elif word in ("G01", "G02", "G03"):
            mode = word
        elif word == "G36":
            region, contour = True, []
        elif word == "G37":
            out[("region", polarity, tuple(contour))] += 1
            region = False
        elif re.fullmatch(r"(G54)?D[1-9]\d+", word):
            aperture = apertures[word.split("D")[1]]
        else:
            got = re.fullmatch(r"(G0[123])?(?:X(-?\d+))?(?:Y(-?\d+))?(?:I(-?\d+))?(?:J(-?\d+))?D0([123])", word)
            if not got:
                raise Unreadable(word)
            mode = got[1] or mode
            start = (x, y)
            x = x if got[2] is None else round(int(got[2]) * unit, 6)
            y = y if got[3] is None else round(int(got[3]) * unit, 6)
            arc = None if mode == "G01" else (mode, round(int(got[4] or 0) * unit, 6), round(int(got[5] or 0) * unit, 6))
            if region:
                contour.append((got[6], (x, y), arc if got[6] == "1" else None))
            elif got[6] == "1":
                out[("line", polarity, aperture, start, (x, y), arc)] += 1
            elif got[6] == "3":
                out[("flash", polarity, aperture, (x, y))] += 1
    return out


def layer_of(text: str) -> int | None:
    got = re.search(r"TF\.FileFunction,Copper,L(\d+)", text[:3000])
    return int(got[1]) if got else None


def picture(drawn: Counter, window: tuple[float, float, float, float], path: Path, per_mm: int = 60) -> None:
    """The window (x0, y0, x1, y1 in Gerber millimetres) as a PNG: copper dark on white."""
    x0, y0, x1, y1 = window
    per_mm = min(per_mm, int(2400 / max(x1 - x0, y1 - y0)))
    image = Image.new("RGB", (int((x1 - x0) * per_mm), int((y1 - y0) * per_mm)), "white")
    pen = ImageDraw.Draw(image)

    def at(point):
        return ((point[0] - x0) * per_mm, (y1 - point[1]) * per_mm)

    def dot(point, radius, fill):
        cx, cy = at(point)
        pen.ellipse([cx - radius * per_mm, cy - radius * per_mm, cx + radius * per_mm, cy + radius * per_mm], fill=fill)

    def stroke(a, b, width, fill):
        pen.line([at(a), at(b)], fill=fill, width=max(1, int(width * per_mm)))
        dot(a, width / 2, fill)
        dot(b, width / 2, fill)

    for item in sorted(drawn.elements(), key=lambda i: i[1] == "C"):  # cleared areas after the dark ones
        fill = "white" if item[1] == "C" else (150, 60, 20)
        if item[0] == "region" and len(item[2]) > 2:
            pen.polygon([at(p) for _, p, _ in item[2]], fill=fill)
        elif item[0] == "line":
            stroke(item[3], item[4], item[2][2][0] if item[2][2] else 0.1, fill)
        elif item[0] == "flash":
            (name, _, params), (px, py) = item[2], item[3]
            if name == "C":
                dot(item[3], params[0] / 2, fill)
            elif name in ("R", "O"):
                w, h = params[0] / 2, params[1] / 2
                box = [at((px - w, py + h)), at((px + w, py - h))]
                if name == "R":
                    pen.rectangle(box, fill=fill)
                else:
                    pen.rounded_rectangle(box, radius=min(w, h) * per_mm, fill=fill)
            elif name == "RoundRect":
                radius, corners = params[0], [(px + params[i], py + params[i + 1]) for i in (1, 3, 5, 7)]
                pen.polygon([at(c) for c in corners], fill=fill)
                for i, corner in enumerate(corners):
                    stroke(corner, corners[(i + 1) % 4], 2 * radius, fill)
            else:
                dot(item[3], 0.3, fill)
    for item in drawn:  # a via inside a pad adds no copper: its ring is drawn over, so that it can be seen
        if item[0] == "flash" and item[2][0] == "C":
            (cx, cy), radius = at(item[3]), item[2][2][0] / 2 * per_mm
            pen.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], outline="white", width=2)
    image.save(path)
