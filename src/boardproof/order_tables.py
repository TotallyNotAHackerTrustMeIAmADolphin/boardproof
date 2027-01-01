"""An existing parts list or placement file with other columns, compared with the fresh one part by part (issue 914).

``order_file_shift`` takes a table only as this project's export writes it. A table of another writer is read here by its
column names: a placement file needs a designator, x, y, rotation and side; a parts list a designator and an LCSC or MPN
column. Anything else (an unknown side word, a reference twice, a range, a number that is none, positions without a
decimal) raises ``NotRead``, and the file then counts as different, as before.

Compared: which parts there are, their part numbers, side, rotation and, moved by the offset the Gerber and drill files
prove, their position within the rounding of the two files. Every column that is not compared is named.
"""

from __future__ import annotations

import csv
import io
import math
import re
from dataclasses import dataclass
from typing import Any

from boardproof import order_file_shift

_REFERENCE = ("designator", "ref", "reference", "references", "refs", "refdes", "part/designator")
_XY = tuple((x.lower(), y.lower()) for x, y in order_file_shift.POSITION_COLUMNS) + (("x", "y"), ("pos x", "pos y"))
_ROTATION = ("rotation", "rot")
_SIDE = ("layer", "side")
_SIDES = {"top": "top", "t": "top", "f.cu": "top", "front": "top", "bottom": "bottom", "b": "bottom", "b.cu": "bottom", "back": "bottom"}
_LCSC = ("lcsc part #", "lcsc", "lcsc part", "lcsc part number", "jlcpcb part #")
_MPN = ("mpn", "mfr. part #", "manufacturer part number", "manufacturer part number/seeed sku")
_VALUE = ("comment", "value", "description/value")
_FOOTPRINT = ("footprint", "package", "package/footprint")
_QUANTITY = ("qty", "quantity")
# columns that do not decide what is fitted where when the part number agrees: named, and no warning
_PLAIN = frozenset((*_VALUE, *_QUANTITY, "footprint", "package", "package/footprint", "item", "manufacturer"))
_NUMBER = re.compile(r"(-?\d+(?:\.(\d+))?)(?:mm)?")
_ONE_REFERENCE = re.compile(r"[A-Za-z_#]+\d+[A-Za-z]?")
_ROTATION_TOLERANCE = 0.05  # half of the one decimal this project writes
_NAMED = 10  # differences a sentence names; the item lists all


class NotRead(ValueError):
    """The table is not one this module reads; the text says why."""


@dataclass(frozen=True)
class Table:
    placement: bool
    parts: dict[str, dict[str, Any]]
    unread: tuple[str, ...]  # header names of the columns that are not compared
    decimals: int = 0  # of the positions


def _column(header: list[str], names: tuple[str, ...]) -> int | None:
    found = [i for i, h in enumerate(header) if h in names]
    if len(found) > 1:
        raise NotRead(f"two columns could be {names[0]}")
    return found[0] if found else None


def _number(text: str, row: int) -> tuple[float, int]:
    found = _NUMBER.fullmatch(text.strip())
    if not found:
        raise NotRead(f"row {row}: {text[:40]!r} is no number")
    return float(found[1]), len(found[2] or "")


def read(data: bytes, *, placement: bool) -> Table:
    try:
        rows = [r for r in csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True) if any(c.strip() for c in r)]
    except (UnicodeDecodeError, csv.Error) as exc:
        raise NotRead(f"it cannot be read as a UTF-8 table ({type(exc).__name__})") from exc
    if len(rows) < 2:
        raise NotRead("it lists no part")
    names = [h.strip() for h in rows[0]]
    header = [h.lower() for h in names]
    reference = _column(header, _REFERENCE)
    if reference is None:
        raise NotRead("no designator column")
    for number, row in enumerate(rows[1:], 2):
        if len(row) != len(header):
            raise NotRead(f"row {number} has {len(row)} cells, the header {len(header)}")
    return _placement(names, header, rows, reference) if placement else _bom(names, header, rows, reference)


def _placement(names: list[str], header: list[str], rows: list[list[str]], reference: int) -> Table:
    pairs = [(x, y) for x, y in _XY if x in header and y in header]
    rotation, side = _column(header, _ROTATION), _column(header, _SIDE)
    if len(pairs) != 1 or rotation is None or side is None:
        raise NotRead("it needs one pair of position columns, a rotation and a side")
    x, y = (_column(header, (name,)) for name in pairs[0])
    parts: dict[str, dict[str, Any]] = {}
    decimals = 0
    for number, row in enumerate(rows[1:], 2):
        ref = row[reference].strip()
        if not _ONE_REFERENCE.fullmatch(ref) or ref in parts:
            raise NotRead(f"row {number}: {ref[:40]!r} is no single designator that occurs once")
        word = _SIDES.get(row[side].strip().lower())
        if word is None:
            raise NotRead(f"row {number}: the side {row[side][:40]!r} is not known")
        (px, dx), (py, dy) = _number(row[x], number), _number(row[y], number)
        decimals = max(decimals, dx, dy)
        parts[ref] = {"x": px, "y": py, "rotation": _number(row[rotation], number)[0], "side": word}
    if not decimals:
        raise NotRead("its positions have no decimals, too coarse to compare")
    used = {reference, x, y, rotation, side}
    return Table(True, parts, tuple(n for i, n in enumerate(names) if i not in used), decimals)


def _bom(names: list[str], header: list[str], rows: list[list[str]], reference: int) -> Table:
    lcsc, mpn = _column(header, _LCSC), _column(header, _MPN)
    values = [i for i, h in enumerate(header) if h in _VALUE]
    packages = [i for i, h in enumerate(header) if h in _FOOTPRINT]
    footprint = packages[0] if len(packages) == 1 else None  # two: which one is meant is not known
    quantity = _column(header, _QUANTITY)
    if lcsc is None and mpn is None:
        raise NotRead("no LCSC or MPN column")
    parts: dict[str, dict[str, Any]] = {}
    for number, row in enumerate(rows[1:], 2):
        refs = [r for r in re.split(r"[,;\s]+", row[reference]) if r]
        if not refs or not all(map(_ONE_REFERENCE.fullmatch, refs)) or len(set(refs)) != len(refs) or set(refs) & set(parts):
            raise NotRead(f"row {number}: {row[reference][:40]!r} is no list of designators that occur once")
        if quantity is not None and row[quantity].strip() != str(len(refs)):
            raise NotRead(f"row {number}: the quantity is not the number of its designators")
        entry = {key: row[i].strip() for key, i in (("lcsc", lcsc), ("mpn", mpn)) if i is not None}
        entry["values"] = tuple(row[i].strip() for i in values)
        if footprint is not None:
            entry["footprint"] = row[footprint].strip().split(":", 1)[-1]
        parts |= {ref: entry for ref in refs}
    used = {reference, lcsc, mpn}
    return Table(False, parts, tuple(n for i, n in enumerate(names) if i not in used))


def _numbers_differ(old: dict[str, Any], new: dict[str, Any]) -> str | None:
    """Why the two entries of a part are not shown to be the same part, else None."""
    for key in ("lcsc", "mpn"):
        if key in old and old[key] != new.get(key, ""):
            return f"{key.upper()} number {old[key] or '(none)'} instead of {new.get(key) or '(none)'}"
    if any(old.get(k) and new.get(k) for k in ("lcsc", "mpn")):
        return None
    if new.get("lcsc") or new.get("mpn"):
        return f"its part number {new.get('lcsc') or new.get('mpn')} is not in the existing list"
    # neither names a number: value and footprint are all that says what is bought, so both have to be there and agree
    wanted = set(new["values"])
    if not (old["values"] and wanted and old.get("footprint") and new.get("footprint")):
        return "no part number in either list, and value and footprint are not both there to compare"
    if set(old["values"]) != wanted or old["footprint"] != new["footprint"]:
        return (f"no part number in either list, and {'/'.join(old['values'])} in {old['footprint']} is not "
                f"{'/'.join(wanted)} in {new['footprint']}")
    return None


def differences(old: Table, new: Table, offset: dict[str, float] | None) -> list[str]:
    """One line per difference. ``offset``: fresh minus existing in mm, Y up; only for placement files."""
    what = "placement file" if old.placement else "parts list"
    out = [f"{ref}: only in the existing {what}" for ref in sorted(set(old.parts) - set(new.parts))]
    out += [f"{ref}: not in the existing {what}" for ref in sorted(set(new.parts) - set(old.parts))]
    for ref in sorted(set(old.parts) & set(new.parts)):
        a, b = old.parts[ref], new.parts[ref]
        if not old.placement:
            if why := _numbers_differ(a, b):
                out.append(f"{ref}: {why}")
            continue
        found = []
        if a["side"] != b["side"]:
            found.append(f"on the {a['side']} instead of the {b['side']}")
        turned = (a["rotation"] - b["rotation"]) % 360.0
        if min(turned, 360.0 - turned) > _ROTATION_TOLERANCE + 1e-9:
            found.append(f"rotation {a['rotation']:g} instead of {b['rotation']:g}")
        allowed = (10.0 ** -old.decimals + 10.0 ** -new.decimals) / 2 + 1e-9
        dx, dy = a["x"] - (b["x"] - offset["x"]), a["y"] - (b["y"] - offset["y"])
        if abs(dx) > allowed or abs(dy) > allowed:
            found.append(f"position {math.hypot(dx, dy):.3g} mm off")
        if found:
            out.append(f"{ref}: {', '.join(found)}")
    return out


def _own_form(data: bytes) -> bool:
    """Whether ``order_file_shift`` reads the placement file, as it does what this project writes."""
    try:
        order_file_shift.offset_between(data.decode("latin-1"), data.decode("latin-1"), "table")
    except order_file_shift.NotRead:
        return False
    return True


def _header_of(data: bytes) -> bytes:
    return data.split(b"\n", 1)[0].strip()


def foreign(pairs: list[tuple[str, str, bytes, str, bytes]], different: set[str]) -> dict[str, tuple[Table, Table]]:
    """{where: (existing, fresh)} of the differing tables of another writer, which are compared by part: of ``pairs`` (name,
    where, existing bytes, fresh kind, fresh bytes) the placement files that ``order_file_shift`` reads fresh but not existing,
    and the parts lists with another header than the fresh one, where both are read here."""
    out = {}
    for _, where, old, kind, new in pairs:
        if kind != "table" or where not in different:
            continue
        placement = order_file_shift.has_positions(new.decode("latin-1"))
        # a table written as this project writes it stays with the byte comparison, which proves more
        if placement:
            ours = _own_form(old) or not _own_form(new)
        else:
            ours = _header_of(old) == _header_of(new)
        if ours:
            continue
        try:
            out[where] = (read(old, placement=placement), read(new, placement=placement))
        except NotRead:
            continue
    return out


def judge(tables: dict[str, tuple[Table, Table]], offset: dict[str, float] | None) -> tuple[list[tuple[str, str]], dict[str, Any], list[str]]:
    """``(parts, report, not_judged)``: the (state, reason) parts, the differences by file, and the placement files that
    cannot be judged because no offset is proven."""
    parts: list[tuple[str, str]] = []
    report: dict[str, Any] = {}
    not_judged: list[str] = []
    for where, (old, new) in sorted(tables.items()):
        if old.placement and offset is None:
            not_judged.append(where)
            continue
        found = differences(old, new, offset)
        unknown = [n for n in old.unread if n.lower() not in _PLAIN]
        report[where] = {"parts": len(old.parts), "differences": found, "columns_not_compared": list(old.unread)}
        compared = "part number and designator"
        if old.placement:
            moved = f"({offset['x']:g}, {offset['y']:g}) mm"
            compared = f"side, rotation and position moved by {moved}, to {old.decimals} decimal(s)"
        head = f"{where}, compared with the fresh file part by part ({compared})"
        if old.unread:
            head += f"; columns not compared: {', '.join(old.unread)}"
        if found:
            more = f"; and {len(found) - _NAMED} more" if len(found) > _NAMED else ""
            parts.append(("findings", f"{len(found)} part(s) differ in {'; '.join(found[:_NAMED])}{more}. That is {head}"))
        else:
            parts.append(("warnings" if unknown else "no_findings", f"all {len(old.parts)} part(s) agree: {head}"))
    return parts, report, not_judged
