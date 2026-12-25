"""Whether two order files hold the same data from another coordinate origin (issue 628).

``run_pre_order_check`` compares fresh order files with existing ones. When the drill/place origin differs, every
coordinate line differs although nothing else does. ``read`` takes one file apart into its coordinates and everything
else; two files are shifted when everything else is equal and every coordinate differs by one offset.

A file is read in full or not at all: a line of a form that is not listed here raises ``NotRead``, also when both files
hold it, because it could carry a position. Listed is what kicad-cli 10.0.9 writes (Gerber 4.6 with absolute coordinates
in mm, Excellon in mm with a decimal point) and the placement columns of this project's export. Arc centres (I, J) are
relative and count as "everything else". Measured forms: docs/ARCHITECTURE.md, "Pre-order check".

``TF.SameCoordinates`` in a Gerber header is a key KiCad makes from the board's stored plot settings (``pcbnew/pcbplot.cpp``,
10.0.9): the drill/place origin where they use it and neither of its coordinates is 0, else ``Original``. ``kicad-cli`` writes
it whichever origin it plots from, so it neither proves nor refutes an offset: only the coordinates do. It is therefore no
difference of its own, but all Gerbers of a set must carry the same pair (``origin_key``, checked by the caller).

A Gerber holds the exact offset. A drill or placement number is rounded to its last digit by itself, so there the
difference may miss the offset by less than one last digit, and only when the offset is no multiple of that digit.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass

NM = 1_000_000  # per mm


class NotRead(ValueError):
    """The file holds something this module does not know; the text says what."""


@dataclass(frozen=True)
class Content:
    """A file taken apart: its coordinates in nm, the last digit they are written to, and everything else."""

    points: tuple[tuple[int, int], ...]
    unit_nm: int
    rest: tuple[str, ...]


@dataclass(frozen=True)
class Offset:
    """The range of the differences (fresh minus existing, nm) over every coordinate of a file."""

    x: tuple[int, int]
    y: tuple[int, int]
    unit_nm: int  # 1 in a Gerber, which is exact

    def box(self, digits: int = 1) -> Box | None:
        """The offsets less than ``digits`` last digits from every difference; None when there is none. With 1: what rounding
        leaves possible. With 2: what rounding and points moved by one last digit leave possible."""
        reach = digits * self.unit_nm - 1
        axes = [(seen[1] - reach, seen[0] + reach) for seen in (self.x, self.y)]
        return (axes[0], axes[1]) if all(low <= high for low, high in axes) else None

    def agrees(self, offset: tuple[int, int]) -> bool:
        box = self.box()
        return box is not None and _meet(box, _point(offset)) is not None

    def varies(self) -> bool:
        return self.x[0] != self.x[1] or self.y[0] != self.y[1]

    def apart(self, known: Box) -> bool:
        """Whether no offset of ``known`` explains the differences, even with points moved by one last digit."""
        wide = self.box(2)
        return wide is None or _meet(known, wide) is None


Box = tuple[tuple[int, int], tuple[int, int]]  # the possible offsets, (low, high) of x and of y


def _point(offset: tuple[int, int]) -> Box:
    return (offset[0], offset[0]), (offset[1], offset[1])


def _meet(a: Box, b: Box) -> Box | None:
    axes = [(max(p[0], q[0]), min(p[1], q[1])) for p, q in zip(a, b, strict=True)]
    return (axes[0], axes[1]) if all(low <= high for low, high in axes) else None


def origins(offsets: dict[str, Offset]) -> tuple[list[tuple[tuple[int, int], list[str]]], list[str]]:
    """The files by origin, (offset, files) each, and the files that have no one offset. Two files have different origins only
    when no single offset fits both within their rounding. A file whose differences vary cannot tell rounding from a
    single moved point, so it never founds an origin alone and is another one only when it lies clearly apart. The offset named is that of the group's first file: steady ones first, then the finest."""
    groups: list[tuple[Box, tuple[int, int], list[str]]] = []
    without: list[str] = []
    for name, offset in sorted(offsets.items(), key=lambda item: (item[1].varies(), item[1].unit_nm)):
        box = offset.box()
        if box is None:
            without.append(name)
            continue
        for n, (known, own, names) in enumerate(groups):
            if both := _meet(known, box):
                groups[n] = (both, own, [*names, name])
                break
        else:
            if offset.varies() and not (groups and all(offset.apart(known) for known, _, _ in groups)):
                without.append(name)
            else:
                groups.append((box, (offset.x[0], offset.y[0]), [name]))
    return [(own, names) for _, own, names in groups], without


_FORMAT = re.compile(r"%FSLAX(?P<whole>\d)6Y(?P=whole)6\*%")  # 1 nm; with 5 decimals KiCad rounds, and no exact offset is left
_G_EQUAL = re.compile(r"G04[^*%]*\*|%LP[DC]\*%|%ADD\d+[^*%]*\*%|%T[FAOD][^*%]*\*%|G0[123]\*|G3[67]\*|G75\*|D[1-9]\d+\*|M02\*|")
_G_MACRO = re.compile(r"%AM[^*%]+\*(?:[^%]*\*%)?")
_G_POINT = re.compile(r"X(-?\d+)Y(-?\d+)((?:I-?\d+J-?\d+)?D0[123]\*)")


_ORIGIN_KEY = re.compile(r"^%TF\.SameCoordinates,(?:Original|PX[0-9a-f]{1,8}PY[0-9a-f]{1,8})\*%$", re.MULTILINE)
_ANY_ORIGIN = "%TF.SameCoordinates,*%"


def origin_key(text: str) -> str | None:
    """The line of a Gerber that holds KiCad's key for the origin, None without one."""
    key = _ORIGIN_KEY.search(text)
    return key[0] if key else None


def without_origin_key(text: str) -> str:
    return _ORIGIN_KEY.sub(_ANY_ORIGIN, text)


def _gerber(text: str) -> Content:
    points: list[tuple[int, int]] = []
    rest: list[str] = []
    known_format = metric = in_macro = False
    for number, line in enumerate(text.split("\n"), 1):
        if in_macro:
            in_macro = not line.endswith("%")
        elif point := _G_POINT.fullmatch(line):
            if not known_format or not metric:
                raise NotRead(f"line {number}: a coordinate before the format and the unit")
            points.append((int(point[1]), int(point[2])))
            line = "XY" + point[3]
        elif _FORMAT.fullmatch(line):
            known_format = True
        elif line == "%MOMM*%":
            metric = True
        elif _ORIGIN_KEY.fullmatch(line):
            if _ANY_ORIGIN in rest:
                raise NotRead(f"line {number} holds a second origin key")
            line = _ANY_ORIGIN
        elif _G_MACRO.fullmatch(line):
            in_macro = not line.endswith("%")
        elif not _G_EQUAL.fullmatch(line):
            raise NotRead(f"line {number} has a form that is not known: {line[:80]}")
        rest.append(line)
    return Content(tuple(points), 1, tuple(rest))


_N = r"(-?\d+\.\d{1,3})"
_D_HEAD = re.compile(r"M48|;.*|FMAT,2|METRIC|T\d+C\d+\.\d+")
_D_BODY = re.compile(r"G90|G05|T\d+|M15|M16|M30|")
_D_POINT = re.compile(rf"(G00|G01|)X{_N}Y{_N}(?:(G85)X{_N}Y{_N})?")


def _nm(number: str) -> int:
    whole, _, decimals = number.lstrip("-").partition(".")
    value = int(whole) * NM + int(decimals.ljust(6, "0"))
    return -value if number.startswith("-") else value


def _drill(text: str) -> Content:
    points: list[tuple[int, int]] = []
    rest: list[str] = []
    head, seen = True, set()
    for number, line in enumerate(text.split("\n"), 1):
        if head and line == "%":
            head = False
        elif not head and (point := _D_POINT.fullmatch(line)):
            if not {"METRIC", "G90"} <= seen:
                raise NotRead(f"line {number}: a coordinate without METRIC and G90 before it")
            points.append((_nm(point[2]), _nm(point[3])))
            if point[4]:
                points.append((_nm(point[5]), _nm(point[6])))
            line = f"{point[1]}XY{point[4] or ''}"
        elif not (_D_HEAD if head else _D_BODY).fullmatch(line):
            raise NotRead(f"line {number} has a form that is not known: {line[:80]}")
        seen.add(line)
        rest.append(line)
    return Content(tuple(points), NM // 1000, tuple(rest))


# the position columns of the placement files this project writes, for every fab (fab_assembly.cpl_csv)
POSITION_COLUMNS = (("Mid X", "Mid Y"), ("Ref X", "Ref Y"), ("Pad X", "Pad Y"), ("PosX", "PosY"))
_POSITION = re.compile(r"(?:^|[\s_-]|Pos)[XY]$", re.IGNORECASE)
_CELL = re.compile(r"(-?\d+\.(\d{3,6}))(mm)?")


def has_positions(text: str) -> bool:
    """Whether a table's header names a column of positions; True when the header cannot be read."""
    try:
        return any(_POSITION.search(h.strip()) for h in next(csv.reader(io.StringIO(text)), []))
    except csv.Error:
        return True


def _placement(text: str) -> Content:
    rows = list(csv.reader(io.StringIO(text)))
    again = io.StringIO()
    csv.writer(again, lineterminator="\n").writerows(rows)
    if not rows or again.getvalue() != text:
        raise NotRead("the table is not written as this project's export writes it")
    header = rows[0]
    pairs = [(header.index(x), header.index(y)) for x, y in POSITION_COLUMNS if x in header and y in header]
    positions = {i for pair in pairs for i in pair}
    if not pairs or any(_POSITION.search(h) and i not in positions for i, h in enumerate(header)):
        raise NotRead("the table's position columns are not known")
    points: list[tuple[int, int]] = []
    decimals: set[int] = set()
    for number, row in enumerate(rows[1:], 2):
        if len(row) != len(header):
            raise NotRead(f"row {number} has {len(row)} cells, the header {len(header)}")
        for pair in pairs:
            cells = [_CELL.fullmatch(row[i]) for i in pair]
            if None in cells:
                raise NotRead(f"row {number} has a position that is no number with 3 to 6 decimals")
            points.append((_nm(cells[0][1]), _nm(cells[1][1])))
            decimals |= {len(c[2]) for c in cells}
            for i, cell in zip(pair, cells, strict=True):
                row[i] = cell[3] or ""
    if len(decimals) > 1:
        raise NotRead("the positions have different numbers of decimals")
    return Content(tuple(points), 10 ** (6 - max(decimals, default=6)), tuple(repr(row) for row in rows))


READERS = {"gerber": _gerber, "drill": _drill, "table": _placement}


def offset_between(existing: str, fresh: str, kind: str) -> Offset | None:
    """How far the coordinates of ``fresh`` lie from those of ``existing``; None when neither holds one. ``NotRead`` when
    a file is not read in full or the two differ in more than coordinates."""
    try:
        old, new = READERS[kind](existing), READERS[kind](fresh)
    except NotRead:
        raise
    except (ValueError, csv.Error) as exc:  # csv refuses some line ends, int() very long numbers
        raise NotRead(f"the file cannot be read: {str(exc)[:80]}") from exc
    if old.rest != new.rest or old.unit_nm != new.unit_nm or len(old.points) != len(new.points):
        raise NotRead("the files differ in more than coordinates")
    if not old.points:
        return None
    dx = [b[0] - a[0] for a, b in zip(old.points, new.points, strict=True)]
    dy = [b[1] - a[1] for a, b in zip(old.points, new.points, strict=True)]
    return Offset((min(dx), max(dx)), (min(dy), max(dy)), old.unit_nm)


def mm(offset: tuple[int, int]) -> dict[str, float]:
    return {"x": offset[0] / NM, "y": offset[1] / NM}
