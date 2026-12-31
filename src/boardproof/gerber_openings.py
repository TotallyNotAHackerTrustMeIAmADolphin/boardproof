"""The openings of the solder mask and solder paste layers, as KiCad itself plots them (GitHub issue 467).

Whether a hole is open or covered depends on pad mask margins, tenting defaults and overrides, paste ratios, mask
zones, graphics and text. Instead of rebuilding those rules from tokens, ``read_openings`` lets ``kicad-cli pcb export
gerbers`` plot the layers into a temporary folder and reads the dark area: on a mask or paste layer dark is an opening.

The reader takes only the constructs KiCad writes with ``--no-x2 --no-netlist --disable-aperture-macros``: standard
apertures C, R, O and P without a hole, straight and circular strokes with a round aperture, flashes and regions,
polarity LPD and LPC. Any other command, a missing end mark or a missing file raises ``GerberError``: an opening that
is not understood must never read as "no opening".

Points come back in the board file's own frame (page mm, y down). Arcs are drawn with 128 segments per full circle, so an
outline is off by at most 0.03 percent of its radius.
"""

from __future__ import annotations

import math
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from boardproof import kicad_cli

LAYERS = ("F.Mask", "B.Mask", "F.Paste", "B.Paste")
_QUAD = 32  # segments per quarter circle
_WORD = re.compile(r"([XYIJ])([+-]?\d+)")
_OPERATION = re.compile(r"^((?:[XYIJ][+-]?\d+)*)D0?([123])$")
_APERTURE = re.compile(r"^ADD(\d+)([A-Z]),([0-9.X+-]+)$")
_IGNORED_ATTRIBUTE = re.compile(r"^T[FAOD]")


class GerberError(ValueError):
    """The plot cannot be read completely; the message says why."""


def _arc(start: tuple[float, float], end: tuple[float, float], centre: tuple[float, float], clockwise: bool) -> list:
    """Points from after ``start`` to ``end`` (Gerber frame, y up); equal ends are a full circle (G75)."""
    radius = math.dist(start, centre)
    if radius <= 0 or abs(radius - math.dist(end, centre)) > 0.001 + 0.001 * radius:
        raise GerberError("an arc whose ends are not on one circle")
    a0 = math.atan2(start[1] - centre[1], start[0] - centre[0])
    sweep = math.atan2(end[1] - centre[1], end[0] - centre[0]) - a0
    if clockwise:
        sweep = sweep - 2 * math.pi if sweep >= 0 else sweep
    else:
        sweep = sweep + 2 * math.pi if sweep <= 0 else sweep
    steps = max(1, math.ceil(abs(sweep) / (math.pi / 2 / _QUAD)))
    inner = [
        (centre[0] + radius * math.cos(a0 + sweep * k / steps), centre[1] + radius * math.sin(a0 + sweep * k / steps))
        for k in range(1, steps)
    ]
    return [*inner, end]


def _aperture(kind: str, text: str) -> tuple[str, list[float]]:
    try:
        sizes = [float(v) for v in text.split("X")]
    except ValueError:
        raise GerberError(f"aperture {kind},{text} has an unreadable size") from None
    wanted = {"C": (1,), "R": (2,), "O": (2,), "P": (2, 3)}.get(kind)
    if wanted is None or len(sizes) not in wanted:  # more values mean a hole in the aperture
        raise GerberError(f"aperture {kind},{text} is not supported")
    if any(not math.isfinite(v) for v in sizes) or min(sizes[:2]) < 0:
        raise GerberError(f"aperture {kind},{text} has an impossible size")
    return kind, sizes


def _flash(aperture: tuple[str, list[float]], at: tuple[float, float]) -> Any:
    from shapely.geometry import LineString, Point, Polygon, box

    kind, sizes = aperture
    x, y = at
    if kind == "C":
        return Point(at).buffer(sizes[0] / 2, quad_segs=_QUAD)
    if kind == "R":
        return box(x - sizes[0] / 2, y - sizes[1] / 2, x + sizes[0] / 2, y + sizes[1] / 2)
    if kind == "O":
        w, h = sizes
        half = abs(w - h) / 2
        ends = [(x - half, y), (x + half, y)] if w >= h else [(x, y - half), (x, y + half)]
        return (LineString(ends) if half else Point(at)).buffer(min(w, h) / 2, quad_segs=_QUAD)
    corners = int(sizes[1])
    if corners != sizes[1] or not 3 <= corners <= 12:
        raise GerberError(f"a polygon aperture with {sizes[1]} corners")
    turn = math.radians(sizes[2]) if len(sizes) > 2 else 0.0
    return Polygon([(x + sizes[0] / 2 * math.cos(turn + 2 * math.pi * k / corners),
                     y + sizes[0] / 2 * math.sin(turn + 2 * math.pi * k / corners)) for k in range(corners)])


def _commands(text: str) -> list[tuple[bool, str]]:
    """(extended, command) in file order; ``%...%`` blocks can hold several commands."""
    out: list[tuple[bool, str]] = []
    parts = text.split("%")
    if len(parts) % 2 == 0:
        raise GerberError("an extended command is not closed")
    for k, part in enumerate(parts):
        *commands, rest = part.split("*")
        if rest.strip():
            raise GerberError(f"the file ends inside a command: {rest.strip()[:40]!r}")
        out.extend((bool(k % 2), "".join(c.split("\n")).replace("\r", "").strip()) for c in commands)
    return out


def parse(text: str, centres: list | None = None) -> Any:
    """The dark area of one Gerber file as a shapely geometry, page mm, y down. With ``centres``, it also takes every point
    of every stroke and region contour (page mm, y down), the centre lines without the pen width; a flash is then refused."""
    from shapely import make_valid
    from shapely.geometry import LineString, Point, Polygon
    from shapely.ops import unary_union

    apertures: dict[str, tuple[str, list[float]]] = {}
    current: tuple[str, list[float]] | None = None
    scale: float | None = None
    millimetres = dark = True
    units_seen = ended = region = multi_quadrant = False
    mode: str | None = None  # G01, G02, G03
    at: tuple[float, float] | None = None
    contour: list[tuple[float, float]] = []
    batch: list[Any] = []
    batch_dark = True
    area: Any = Polygon()

    def flush() -> None:
        nonlocal area, batch
        if batch:
            shape = unary_union(batch)
            area = area.union(shape) if batch_dark else area.difference(shape)
            batch = []

    def add(shape: Any) -> None:
        nonlocal batch_dark
        if batch_dark != dark:
            flush()
            batch_dark = dark
        batch.append(shape)

    def close_contour() -> None:
        nonlocal contour
        if len(contour) > 1:
            if math.dist(contour[0], contour[-1]) > 0.001 or len(contour) < 4:
                raise GerberError("a region contour that is not closed")
            add(make_valid(Polygon(contour)))
        contour = []

    for extended, command in _commands(text):
        if ended:
            raise GerberError("commands after the end mark")
        if not command:
            continue
        if extended:
            if match := re.match(r"^FSLAX(\d)(\d)Y(\d)(\d)$", command):
                if match.group(1, 2) != match.group(3, 4):
                    raise GerberError(f"format {command} differs between X and Y")
                scale = 10.0 ** -int(match.group(2))
            elif command in ("MOMM", "MOIN"):
                millimetres, units_seen = command == "MOMM", True
            elif command in ("LPD", "LPC"):
                dark = command == "LPD"
            elif match := _APERTURE.match(command):
                apertures[match.group(1)] = _aperture(match.group(2), match.group(3))
            elif not _IGNORED_ATTRIBUTE.match(command):
                raise GerberError(f"command %{command[:40]}*% is not supported")
            continue
        if command.startswith("G04"):
            continue
        if match := re.match(r"^G0?([123])(?=$|[XYIJD])", command):
            mode = f"G0{match.group(1)}"
            command = command[match.end():]
            if not command:
                continue
        if command == "G75":
            multi_quadrant = True
        elif command == "G36":
            if region:
                raise GerberError("a region inside a region")
            region, contour = True, []
        elif command == "G37":
            if not region:
                raise GerberError("a region end without a region")
            close_contour()
            region = False
        elif command in ("M02", "M2"):
            if region:
                raise GerberError("the file ends inside a region")
            ended = True
        elif match := re.match(r"^D([1-9]\d+)$", command):
            if match.group(1) not in apertures:
                raise GerberError(f"aperture D{match.group(1)} is not defined")
            current = apertures[match.group(1)]
        elif match := _OPERATION.match(command):
            if scale is None or not units_seen:
                raise GerberError("coordinates before the format and the unit")
            if not millimetres:
                raise GerberError("the plot is in inches, KiCad was asked for its default millimetres")
            words = {k: int(v) * scale for k, v in _WORD.findall(match.group(1))}
            if at is None and not {"X", "Y"} <= set(words):
                raise GerberError("a first point without both coordinates")
            before = at
            here = (words.get("X", before[0] if before else 0.0), words.get("Y", before[1] if before else 0.0))
            at = here
            operation = match.group(2)
            if operation == "2":
                if region:
                    close_contour()
                    contour = [here]
                continue
            if operation == "3":
                if region or current is None:
                    raise GerberError("a flash inside a region or without an aperture")
                if centres is not None:
                    raise GerberError("a flash, which has no centre line")
                add(_flash(current, here))
                continue
            if before is None or mode is None:
                raise GerberError("a stroke without a start point or an interpolation mode")
            if mode == "G01":
                path = [here]
            else:
                if not multi_quadrant:
                    raise GerberError("an arc without G75")
                path = _arc(before, here, (before[0] + words.get("I", 0.0), before[1] + words.get("J", 0.0)), mode == "G02")
            if centres is not None:
                centres.extend((x, -y) for x, y in [before, *path])
            if region:
                if not contour:
                    raise GerberError("a region stroke without a start point")
                contour.extend(path)
                continue
            if current is None or current[0] != "C":
                raise GerberError("a stroke with an aperture that is not round")
            points = [before, *path]
            line = Point(before) if all(p == before for p in points) else LineString(points)
            add(line.buffer(current[1][0] / 2, quad_segs=_QUAD))
        else:
            raise GerberError(f"command {command[:40]!r} is not supported")
    if not ended:
        raise GerberError("the end mark M02 is missing: the plot is cut off")
    flush()
    from shapely.affinity import scale as mirror

    return mirror(area, xfact=1.0, yfact=-1.0, origin=(0, 0))


def read_openings(pcb_path: str | Path, layers: tuple[str, ...] = LAYERS, centres: list | None = None) -> dict[str, Any]:
    """{layer: dark area} for the four mask and paste layers of the board (or ``layers``; F.Cu and B.Cu: the copper), plotted by kicad-cli into a temporary
    folder. Raises ``GerberError`` or ``kicad_cli.KicadCliError``; never returns a layer it could not read. The plot runs on
    a copy of the board and its project file: kicad-cli leaves a ``.kicad_prl`` beside the board it plots."""
    source = Path(pcb_path)
    with tempfile.TemporaryDirectory(prefix="boardproof-openings-") as scratch:
        board = Path(scratch) / "board" / source.name
        board.parent.mkdir()
        for file in (source, source.with_suffix(".kicad_pro")):
            if file is source or file.is_file():
                shutil.copyfile(file, board.with_suffix(file.suffix))
        files = kicad_cli.export_gerber_layers(board, Path(scratch) / "plots", layers)
        out = {}
        for layer in layers:
            try:
                out[layer] = parse(files[layer].read_text(encoding="utf-8"), centres=centres if layer == "Edge.Cuts" else None)
            except (GerberError, UnicodeDecodeError) as exc:
                raise GerberError(f"the {layer} plot: {exc}") from exc
        return out
