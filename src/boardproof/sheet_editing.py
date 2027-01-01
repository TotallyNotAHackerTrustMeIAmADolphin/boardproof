"""Delete and move what a schematic sheet holds (GitHub issue 84).

The schematic toolset could only add. Reworking a sheet meant resetting it to its skeleton and
sending every coordinate again. This module holds the batch tools that change a sheet in place:

- ``delete_symbols`` / ``delete_wires`` / ``delete_labels`` / ``delete_junctions``
- ``move_symbols`` / ``move_labels``
- ``set_text`` (the text of existing labels and free text objects, GitHub issue 114)
- ``set_property_positions`` (position, angle and justification of a symbol's property texts)
- ``replace_symbols`` (issue 112: a placed symbol becomes another lib_id in place; the checks are at the function)
- ``set_properties`` (issue 120: set, add and remove the properties of placed symbols)

Decision 1 (docs/ARCHITECTURE.md): nothing here edits KiCad text. A sheet is loaded with
``write_layer.load`` into ``kicad_tools``' low-level ``SExp`` tree, changed by removing nodes and
by ``write_layer.set_number`` / typed atoms, and saved with ``write_layer.save`` (kicad-cli parse
check, reload-and-compare, ``os.replace``). Decision 4, the order of work for every call:

1. select the items (``select_*``; a selector that matches nothing, or a listed reference, text or
   uuid that does not exist, refuses the whole call);
2. change a copy of the tree in memory;
3. staged check: every node the call did not mean to touch is unchanged;
4. kicad-cli's netlist of the project before and after, from scratch copies, compared net by net
   (``compare_nets``): a split net, a merged net, a pin left with nothing else on its net, a
   renamed net or a vanished named net is a connectivity change; the call is refused with
   ``connectivity_changed`` (nothing written, the changes listed) unless
   ``allow_connectivity_change`` is true, and then the result lists them anyway. Where the project's own netlists cannot
   tell every pin apart (a shared or unannotated reference), scratch copies with a reference per symbol are compared
   instead, and what cannot be proven there is refused with ``connectivity_unverifiable`` (``tell_apart``);
5. only then the real write, with the reload check.

The facts the tool texts state, and docs/ARCHITECTURE.md records:

- a wire, junction or label a delete leaves dangling is reported (``dangling_after``, only what
  the call itself made dangling); ``remove_dangling`` removes dangling wires and junctions
  (repeatedly, until none the call made is left), never labels;
- a moved symbol drags the wire ends, junctions, labels and no-connect markers that sit exactly on
  its pins (``move_wires``, default true); a wire whose other end stays put becomes slanted if the
  move is not along it, and the result says so (``slanted``);
- every moved position is snapped to ``grid`` (1.27 mm by default; ``snap`` false turns it off) and
  the result lists what was snapped;
- positions only change: the instance data of a symbol, on the root sheet or on a sheet a parent
  uses (issue 79), is not touched.
"""

from __future__ import annotations

import copy
import dataclasses
import fnmatch
import math
import os
import re
import secrets
import tempfile
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import _self_check, kicad_cli, output_detail, sheet_authoring, sheet_tree, sheet_uses, spec_check, whole_sheets, write_layer
from boardproof import version_reading  # it imports this module back and reads it only in its functions
from boardproof.sheet_authoring import SheetAuthoringError

GRID = 1.27
TOL = 1e-3  # mm: KiCad connects by exact internal units (1 nm); a micrometre is far above any rounding of ours
LABEL_TAGS = ("label", "global_label", "hierarchical_label")
LABEL_KINDS = {"label": "label", "global": "global_label", "hier": "hierarchical_label"}
MAX_LISTED = 50
MAX_MM = 1e6  # a coordinate, offset, pitch or grid beyond this many mm is refused (and NaN or infinity always)


# --------------------------------------------------------------------------- small helpers


def _kids(node: SExp, tag: str) -> list[SExp]:
    return [c for c in node.children if not c.is_atom and c.name == tag]


def _uuid(node: SExp) -> str:
    found = node.find_children("uuid")
    return (found[0].get_string(0) or "") if found else ""


def _at(node: SExp) -> tuple[float, float, float]:
    at = node.find_children("at")[0]
    return at.get_float(0), at.get_float(1), (at.get_float(2) if len(at.children) > 2 else 0.0) or 0.0


def _set_at(node: SExp, x: float, y: float) -> None:
    at = node.find_children("at")[0]
    write_layer.set_number(at, 0, _r(x))
    write_layer.set_number(at, 1, _r(y))


def _r(value: float) -> float:
    """Round to a micrometre-and-a-tenth (KiCad stores nanometres); no float noise in the file."""
    out = round(value + 0.0, 4)
    return 0.0 if out == 0 else out


def _key(x: float, y: float) -> tuple[float, float]:
    return (round(x / TOL) * TOL, round(y / TOL) * TOL)


def _same(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return abs(a[0] - b[0]) <= TOL and abs(a[1] - b[1]) <= TOL


def _wire_ends(wire: SExp) -> list[tuple[float, float]]:
    pts = wire.find_children("pts")[0]
    return [(xy.get_float(0), xy.get_float(1)) for xy in pts.find_children("xy")]


def _diagonal(ends: list[tuple[float, float]]) -> bool:
    return len(ends) >= 2 and abs(ends[0][0] - ends[-1][0]) > TOL and abs(ends[0][1] - ends[-1][1]) > TOL


def _set_wire_end(wire: SExp, index: int, x: float, y: float) -> None:
    xy = wire.find_children("pts")[0].find_children("xy")[index]
    write_layer.set_number(xy, 0, _r(x))
    write_layer.set_number(xy, 1, _r(y))


def _property(symbol: SExp, name: str) -> SExp | None:
    return next((p for p in _kids(symbol, "property") if p.get_string(0) == name), None)


def _ref(symbol: SExp) -> str:
    prop = _property(symbol, "Reference")
    return (prop.get_string(1) or "") if prop is not None else ""


def _remove(parent: SExp, doomed: list[SExp]) -> None:
    ids = {id(n) for n in doomed}
    parent.children[:] = [c for c in parent.children if id(c) not in ids]


def _round_pt(x: float, y: float) -> list[float]:
    return [_r(x), _r(y)]


# --------------------------------------------------------------------------- pins


def _lib_symbol(root: SExp, symbol: SExp) -> SExp | None:
    lib = symbol.find_children("lib_name")
    name = lib[0].get_string(0) if lib else (symbol.find_children("lib_id")[0].get_string(0) if symbol.find_children("lib_id") else None)
    for table in _kids(root, "lib_symbols"):
        for entry in _kids(table, "symbol"):
            if entry.get_string(0) == name:
                return entry
    return None


def _mirror(symbol: SExp) -> str:
    found = symbol.find_children("mirror")
    return (found[0].children[0].value if found and found[0].children else "") or ""


def place(px: float, py: float, rotation: float, mirror: str) -> tuple[float, float]:
    """A library coordinate (Y up) as an offset on the sheet (Y down) for a symbol rotated
    ``rotation`` degrees counter-clockwise and then mirrored about the x or y axis (``mirror``).
    The order, rotate then mirror, was measured against kicad-cli's netlist for the four rotations
    and both mirrors (tests/test_sheet_editing.py)."""
    rad = math.radians(rotation)
    x = px * math.cos(rad) - py * math.sin(rad)
    y = px * math.sin(rad) + py * math.cos(rad)
    if mirror == "x":
        y = -y
    elif mirror == "y":
        x = -x
    return x, -y


def _pin_hidden(pin: SExp) -> bool:
    """True when a library pin is invisible: ``(hide yes)`` (KiCad 8 and later) or a bare ``hide`` atom."""
    for child in pin.children:
        if child.is_atom and str(child.value) == "hide":
            return True
        if not child.is_atom and child.name == "hide":
            return not child.children or str(child.children[0].value) != "no"
    return False


def pin_positions(
    root: SExp, symbol: SExp, *, with_type: bool = False, with_exit: bool = False, with_hidden: bool = False
) -> list[dict[str, Any]]:
    """Where the pins of one placed ``symbol`` (a unit of it) sit on the sheet, from the raw
    ``(at ...)`` of the symbol and of the pins in the embedded library symbol. Each entry:
    ``number``, ``name``, ``x``, ``y`` (and ``type``, the electrical type word of the pin, when
    ``with_type``; and ``exit``, when ``with_exit``: the unit vector ``[dx, dy]`` on the sheet
    (Y down) along which a wire leaves the pin, away from the symbol body, rounded to the nearest
    axis; and ``hidden``, when ``with_hidden``: the library pin carries ``(hide yes)`` or a bare ``hide``). The library angle of a pin is the direction in which its line runs from the connection
    point into the body, so the wire leaves the opposite way. An unreadable library symbol gives
    an empty list."""
    lib = _lib_symbol(root, symbol)
    if lib is None:
        return []
    sx, sy, rot = _at(symbol)
    mirror = _mirror(symbol)
    unit = (symbol.find_children("unit")[0].get_int(0) if symbol.find_children("unit") else 1) or 1
    style = (symbol.find_children("body_style")[0].get_int(0) if symbol.find_children("body_style") else 1) or 1
    out = []
    for sub in [lib, *_kids(lib, "symbol")]:
        if sub is not lib:
            parts = (sub.get_string(0) or "").rsplit("_", 2)
            if len(parts) < 3 or not (parts[1].isdigit() and parts[2].isdigit()):
                continue
            if int(parts[1]) not in (0, unit) or int(parts[2]) not in (0, style):
                continue
        for pin in _kids(sub, "pin"):
            at = pin.find_children("at")
            if not at:
                continue
            dx, dy = place(at[0].get_float(0), at[0].get_float(1), rot, mirror)
            name = pin.find_children("name")
            number = pin.find_children("number")
            entry = {"number": number[0].get_string(0) if number else "", "name": name[0].get_string(0) if name else "",
                     "x": _r(sx + dx), "y": _r(sy + dy)}
            if with_type:
                entry["type"] = str(pin.children[0].value) if pin.children and pin.children[0].is_atom else ""
            if with_hidden:
                entry["hidden"] = _pin_hidden(pin)
            if with_exit:
                angle = math.radians(at[0].get_float(2) if len(at[0].children) > 2 else 0.0)
                ex, ey = place(-math.cos(angle), -math.sin(angle), rot, mirror)
                entry["exit"] = ([1 if ex > 0 else -1, 0] if abs(ex) >= abs(ey) else [0, 1 if ey > 0 else -1])
            out.append(entry)
    return out


def _attachments(root: SExp) -> tuple[Any, int]:
    """``(of, unreadable)``: ``of(point)`` lists the kinds (wire, junction, label) with an end or span on the
    point (issue 268); ``own`` is the uuid of the symbol the pin belongs to, so another part's pin on the point adds ``pin``.
    ``unreadable`` counts wire, junction and label nodes whose position could not be read."""
    wires: list[tuple[tuple[float, float], tuple[float, float]]] = []
    points: list[tuple[str, tuple[float, float]]] = []
    unreadable = 0
    for node in _kids(root, "wire"):
        try:
            ends = _wire_ends(node)
            wires += list(zip(ends, ends[1:], strict=False)) if len(ends) >= 2 else []
            unreadable += len(ends) < 2
        except (IndexError, ValueError, TypeError):
            unreadable += 1
    for node in root.children:
        kind = "junction" if not node.is_atom and node.name == "junction" else "label" if not node.is_atom and node.name in LABEL_TAGS else None
        if kind:
            try:
                points.append((kind, _at(node)[:2]))
            except (IndexError, ValueError, TypeError):
                unreadable += 1

    from boardproof import sheet_overlaps  # lazy: sheet_overlaps imports this module

    others: list[tuple[str, tuple[float, float]]] = []  # pins another part could touch: visible pins (as pin_on_pin reads them), every power pin
    for sym in (c for c in _kids(root, "symbol") if c.find_children("lib_id")):
        power = sheet_overlaps._is_power(root, sym)
        others += [(_uuid(sym), (p["x"], p["y"])) for p in pin_positions(root, sym, with_hidden=True) if power or not p["hidden"]]
    for sheet in _kids(root, "sheet"):
        try:
            others += [(_uuid(sheet), _at(pin)[:2]) for pin in _kids(sheet, "pin")]
        except (IndexError, ValueError, TypeError):
            unreadable += 1

    def of(point: tuple[float, float], own: str = "") -> list[str]:
        found = ["wire"] if any(_segment_contains(a, b, point) for a, b in wires) else []
        found += [k for k in ("junction", "label") if any(kk == k and _same(pt, point) for kk, pt in points)]
        return found + (["pin"] if any(u != own and _same(pt, point) for u, pt in others) else [])  # a different part (unit), as pin_on_pin

    return of, unreadable


def get_symbol_pins(path: str, references: Any = None, uuids: Any = None, with_connection: bool = False,
                    compact: bool = False, detail: bool = False) -> dict[str, Any]:
    """Read-only (issue 92): the pins of every placed symbol whose Reference property matches one
    of ``references`` (shell patterns allowed, ``"*"`` for all on this sheet) or whose uuid is in
    ``uuids`` (selectors are ORed; at least one must be non-empty), one entry per placed symbol,
    so a multi-unit part gives one entry per unit placed. Positions are the ``pin_positions``
    maths on the raw ``(at ...)`` nodes; nothing is written and no lock is taken.

    Issue 268: ``with_connection`` keeps the pins that have a wire (end or span), junction or label
    on their point (each pin then carries ``attached``); ``compact`` returns a flat ``pins`` list of
    reference, number, x, y; without ``detail`` the symbols (the pins, in compact mode) that only a
    pattern selected are cut to the first 20, while a symbol named by an exact reference or uuid is
    always listed in full."""
    try:
        file = Path(path)
        if not file.is_file():
            raise SheetAuthoringError("file_not_found", f"sheet not found: {file}")
        references = [] if references is None else references
        uuids = [] if uuids is None else uuids
        for name, value in (("references", references), ("uuids", uuids)):
            if not isinstance(value, list) or not all(isinstance(r, str) and r for r in value):
                raise SheetAuthoringError("invalid_spec", f"{name} must be a list of non-empty strings")
        if not references and not uuids:
            raise SheetAuthoringError("invalid_spec", "give references (shell patterns allowed) or uuids, at least one non-empty")
        root = write_layer.load(file)
        if root.name != "kicad_sch":
            raise SheetAuthoringError("invalid_spec", f"{file.name} is not a schematic sheet")
        placed = [s for s in _kids(root, "symbol") if s.find_children("lib_id")]
        missing = [r for r in references if not any(fnmatch.fnmatchcase(_ref(s), r) for s in placed)]
        missing += [u for u in uuids if not any(_uuid(s) == u for s in placed)]
        if missing:
            raise SheetAuthoringError("not_found", f"no placed symbol on this sheet matches: {', '.join(map(repr, missing))}", not_found=missing)
        attached, unreadable = _attachments(root) if with_connection else (None, 0)
        glob = [r for r in references if any(c in r for c in "*?[")]
        out, named, not_measured = [], set(), []
        for symbol in placed:
            if not (_uuid(symbol) in uuids or any(fnmatch.fnmatchcase(_ref(symbol), r) for r in references)):
                continue
            x, y, rot = _at(symbol)
            unit = (symbol.find_children("unit")[0].get_int(0) if symbol.find_children("unit") else 1) or 1
            lib_id = symbol.find_children("lib_id")[0].get_string(0)
            pins = pin_positions(root, symbol, with_type=True)
            entry = {"reference": _ref(symbol), "uuid": _uuid(symbol), "lib_id": lib_id, "unit": unit,
                     "at": _round_pt(x, y), "rotation": rot, "mirror": _mirror(symbol), "pins": pins,
                     "pin_count": len(pins), **({} if pins else {"warning": "the sheet holds no library symbol with pins for this lib_id"})}
            if with_connection:
                if not pins:
                    not_measured.append({"reference": entry["reference"], "uuid": entry["uuid"], "reason": "no library symbol with pins on this sheet"})
                for pin in pins:
                    found = attached((pin["x"], pin["y"]), entry["uuid"])
                    pin["attached"] = found or ("not_measured" if unreadable else [])
                entry["pins"] = [p for p in pins if p["attached"]]
                entry["pins_total"] = len(pins)
                entry["pin_count"] = len(entry["pins"])
            exact = _uuid(symbol) in uuids or any(fnmatch.fnmatchcase(_ref(symbol), r) for r in references if r not in glob)
            if exact:
                named.add(_uuid(symbol))
            if not with_connection or entry["pins"]:
                out.append(entry)
        out.sort(key=lambda e: (e["reference"], e["unit"], e["uuid"]))
        result: dict[str, Any] = {"status": "ok", "ok": True}
        if compact:
            items = [({"reference": e["reference"], "number": p["number"], "x": p["x"], "y": p["y"],
                       **({"attached": p["attached"]} if with_connection else {})}, e["uuid"] in named)
                     for e in out for p in e["pins"]]
            name, count = "pins", len(items)
        else:
            items = [(e, e["uuid"] in named) for e in out]
            name, count = "symbols", len(items)
        shown, cut = [], 0
        for item, is_named in items:
            if detail or is_named or cut < 20:
                shown.append(item)
                cut += not is_named
        result["count" if name == "symbols" else "pins_count"] = count
        result[name] = shown
        if len(shown) < count:
            result[f"{name}_truncated"] = True
            result["note"] = "Pattern-selected lists are cut to the first 20 items; pass detail=true for every item. Symbols named by exact reference or uuid are always full."
        if with_connection and (not_measured or unreadable):
            result["not_measured"] = {"symbols": not_measured, "unreadable_items": unreadable,
                                      "reason": "a symbol without pins, or a wire, junction or label whose position could not be read; a pin with no attachment found then reads not_measured, never unattached"}
        return result
    except SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)


# --------------------------------------------------------------------------- the sheet's items


class Sheet:
    """Index of the items of a sheet's root node by kind."""

    def __init__(self, root: SExp, nets_before: Any = None, erc_for: Any = None) -> None:
        self.root = root
        self.nets_before = nets_before  # callable -> kicad-cli's netlist of the project before the change (memoised)
        self.erc_for = erc_for  # callable(tree or None) -> kicad-cli's ERC census of the project with that sheet tree (None: as it is on disk)
        self.tree: sheet_tree.SheetTree | None = None  # the sheet tree the call checks connectivity in (set by ``_run``)
        self.told: Told | None = None  # the two netlists ``Outcome.compare`` gets (set by ``_run`` before it)
        self.told_before: Any = None  # callable -> ``Told`` of the project before the change; raises connectivity_unverifiable
        self.standalone = ""  # why the sheet is checked alone, "" in its project (set by ``_run``, issue 393)
        self.symbols = _kids(root, "symbol")
        self.wires = _kids(root, "wire")
        self.junctions = _kids(root, "junction")
        self.labels = [c for c in root.children if not c.is_atom and c.name in LABEL_TAGS]
        self.no_connects = _kids(root, "no_connect")
        self.sheets = _kids(root, "sheet")


def _segment_contains(a: tuple[float, float], b: tuple[float, float], p: tuple[float, float]) -> bool:
    (ax, ay), (bx, by), (px, py) = a, b, p
    cross = (bx - ax) * (py - ay) - (by - ay) * (px - ax)
    length = math.hypot(bx - ax, by - ay)
    if length < TOL:
        return _same(a, p)
    if abs(cross) / length > TOL:
        return False
    dot = (px - ax) * (bx - ax) + (py - ay) * (by - ay)
    return -TOL * length <= dot <= length * length + TOL * length


def _connectors(sheet: Sheet) -> list[tuple[float, float]]:
    """Points where something other than a wire sits: symbol pins, labels, no-connect markers,
    sheet pins and junctions."""
    pts: list[tuple[float, float]] = []
    for sym in sheet.symbols:
        pts += [(p["x"], p["y"]) for p in pin_positions(sheet.root, sym)]
    for node in (*sheet.labels, *sheet.no_connects, *sheet.junctions):
        x, y, _ = _at(node)
        pts.append((x, y))
    for node in sheet.sheets:
        for pin in _kids(node, "pin"):
            x, y, _ = _at(pin)
            pts.append((x, y))
    return pts


def dangling(sheet: Sheet) -> dict[str, list[str]]:
    """The uuids of the wires with an end that touches nothing (no pin, label, marker, junction,
    other wire end or wire body), of the junctions where fewer than three wire ends or pins meet,
    and of the labels that touch no wire and no pin."""
    wires = [(w, _wire_ends(w)) for w in sheet.wires]
    pins = [(p["x"], p["y"]) for sym in sheet.symbols for p in pin_positions(sheet.root, sym)]
    for node in sheet.sheets:
        pins += [(_at(pin)[0], _at(pin)[1]) for pin in _kids(node, "pin")]
    others = [(*_at(n)[:2],) for n in (*sheet.labels, *sheet.no_connects, *sheet.junctions)]

    def touching_wire(point, skip=None) -> bool:
        for w, ends in wires:
            if w is skip:
                continue
            if len(ends) >= 2 and _segment_contains(ends[0], ends[1], point):
                return True
        return False

    def touching_others(point) -> bool:
        return any(_same(point, o) for o in (*pins, *others))

    bad_wires = []
    for wire, ends in wires:
        for end in (ends[0], ends[-1]) if len(ends) >= 2 else ends:
            if not (touching_wire(end, skip=wire) or touching_others(end)):
                bad_wires.append(_uuid(wire))
                break
    bad_junctions = []
    for junction in sheet.junctions:
        x, y, _ = _at(junction)
        degree = sum(1 for p in pins if _same((x, y), p))
        for _w, ends in wires:
            if len(ends) < 2:
                continue
            if _same(ends[0], (x, y)) or _same(ends[-1], (x, y)):
                degree += 1
            elif _segment_contains(ends[0], ends[-1], (x, y)):
                degree += 2
        if degree < 3:
            bad_junctions.append(_uuid(junction))
    bad_labels = []
    for label in sheet.labels:
        x, y, _ = _at(label)
        if not (touching_wire((x, y)) or any(_same((x, y), p) for p in pins)):
            bad_labels.append(_uuid(label))
    return {"wires": bad_wires, "junctions": bad_junctions, "labels": bad_labels}


# --------------------------------------------------------------------------- selection

_SELECTOR_KEYS = {
    "symbol": {"references", "uuids", "pattern", "region", "lib_id"},
    "wire": {"uuids", "region", "net"},
    "label": {"texts", "uuids", "pattern", "region", "kind"},
    "junction": {"uuids", "region", "net", "points"},
    "no_connect": {"uuids", "region", "points", "references", "pins"},
}
_MOVE_ONLY_KEYS = {"symbol": {"to", "offset"}, "label": {"to", "offset", "angle", "justify"}}  # what a move takes besides its selector
_POSITION_KEYS = ("at", "offset", "angle", "justify", "as_drawn", "size")  # one property change of set_property_positions
_LIST_KEYS = {"references", "uuids", "texts", "points", "pins"}


def _region(value: Any, where: str) -> tuple[float, float, float, float]:
    ok = isinstance(value, (list, tuple)) and len(value) == 4 and all(
        isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in value)
    if not ok:
        raise SheetAuthoringError("invalid_spec", f"{where}.region must be [x1, y1, x2, y2] in mm (finite numbers), got {value!r}")
    x1, y1, x2, y2 = (float(v) for v in value)
    return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)


def _inside(region, x: float, y: float) -> bool:
    return region[0] - TOL <= x <= region[2] + TOL and region[1] - TOL <= y <= region[3] + TOL


def _net_wires(sheet: Sheet, text: str) -> set[int]:
    """Indexes of the wires of this sheet joined, wire to wire, to a label whose text is ``text``."""
    wires = [(i, _wire_ends(w)) for i, w in enumerate(sheet.wires)]
    seeds = []
    for label in sheet.labels:
        if label.get_string(0) == text:
            x, y, _ = _at(label)
            seeds += [i for i, e in wires if len(e) >= 2 and _segment_contains(e[0], e[-1], (x, y))]
    found, todo = set(seeds), list(seeds)
    while todo:
        i = todo.pop()
        ends = wires[i][1]
        for j, other in wires:
            if j in found or len(other) < 2:
                continue
            if any(_segment_contains(other[0], other[-1], e) for e in (ends[0], ends[-1])) or any(
                    _segment_contains(ends[0], ends[-1], e) for e in (other[0], other[-1])):
                found.add(j)
                todo.append(j)
    return found


def _check_selectors(kind: str, selectors: Any) -> list[dict]:
    if not isinstance(selectors, list) or not selectors:
        raise SheetAuthoringError("invalid_spec", "selectors must be a non-empty list of selector objects")
    allowed = _SELECTOR_KEYS[kind]
    for i, sel in enumerate(selectors):
        if not isinstance(sel, dict) or not sel or set(sel) - allowed:
            raise SheetAuthoringError(
                "invalid_spec", f"selectors[{i}] must be a non-empty object with keys from {sorted(allowed)}, got {sel!r}{spec_check.hint(sel, allowed)}")
        for key in _LIST_KEYS & set(sel):
            if not isinstance(sel[key], list) or not sel[key]:
                raise SheetAuthoringError("invalid_spec", f"selectors[{i}].{key} must be a non-empty list")
            if key == "points":
                if not all(isinstance(p, (list, tuple)) and len(p) == 2 and all(is_mm(v) for v in p) for p in sel[key]):
                    raise SheetAuthoringError("invalid_spec", f"selectors[{i}].points must be a list of [x, y] in mm (finite, within {MAX_MM:g}), got {sel[key]!r}")
            elif not all(isinstance(v, str) for v in sel[key]):
                raise SheetAuthoringError("invalid_spec", f"selectors[{i}].{key} must be a list of strings, got {sel[key]!r}")
        if "pattern" in sel and not (isinstance(sel["pattern"], str) and sel["pattern"]):
            raise SheetAuthoringError("invalid_spec", f"selectors[{i}].pattern must be a non-empty string")
        if "net" in sel and not (isinstance(sel["net"], str) and sel["net"]):
            raise SheetAuthoringError("invalid_spec", f"selectors[{i}].net must be a non-empty string (a label text)")
        if "kind" in sel and not (isinstance(sel["kind"], str) and sel["kind"] in LABEL_KINDS):
            raise SheetAuthoringError("invalid_spec", f"selectors[{i}].kind must be one of {sorted(LABEL_KINDS)}")
    return selectors


def _marker_pins(sheet: Sheet, sel: dict, i: int, missing: list[str]) -> dict[tuple[float, float], str]:
    """For a no-connect selector with ``references`` and ``pins``: the pin points (raw library
    ``(at ...)`` maths) of those pins, point -> "REF.PIN". A reference that matches no placed symbol,
    a pin the matched symbols do not have, and a pin with no marker on its point go into ``missing``."""
    if "references" not in sel or "pins" not in sel:
        raise SheetAuthoringError("invalid_spec", f"selectors[{i}]: references and pins go together (a reference plus the pin numbers whose marker is meant)")
    for key in ("references", "pins"):
        if not all(isinstance(v, str) and v for v in sel[key]):
            raise SheetAuthoringError("invalid_spec", f"selectors[{i}].{key} must be a list of non-empty strings")
    placed = [s for s in sheet.symbols if s.find_children("lib_id")]
    found: dict[tuple[float, float], str] = {}
    matched_pins: set[str] = set()
    for pattern in sel["references"]:
        nodes = [s for s in placed if fnmatch.fnmatchcase(_ref(s), pattern)]
        if not nodes:
            missing.append(f"reference {pattern!r}")
        for node in nodes:
            for pin in pin_positions(sheet.root, node):
                if pin["number"] in sel["pins"]:
                    matched_pins.add(pin["number"])
                    found[(pin["x"], pin["y"])] = f"{_ref(node)}.{pin['number']}"
    missing += [f"pin {n!r} on {sel['references']!r}" for n in sel["pins"] if n not in matched_pins]
    marked = [_at(n)[:2] for n in sheet.no_connects]
    for pt, label in found.items():
        if not any(_same(pt, m) for m in marked):
            missing.append(f"no-connect marker on pin {label}")
    return found


def select(sheet: Sheet, kind: str, selectors: Any) -> list[SExp]:
    """The nodes of ``kind`` ("symbol", "wire", "label", "junction" or "no_connect") the ``selectors`` pick.

    A selector is an object; all keys in it must match (AND), and the selectors are joined (OR).
    Keys: ``references`` (symbol references; every unit), ``texts`` (label texts, exact),
    ``uuids``, ``pattern`` (shell pattern on a reference or a label text, case sensitive),
    ``region`` ([x1, y1, x2, y2] in mm: a symbol's, label's or junction's own position inside it;
    a wire only when both ends are), ``lib_id``, ``kind`` (label, global or hier), ``net`` (the
    wires, or junctions on them, joined wire to wire to a label of that text on this sheet),
    ``points`` (junction or marker positions), and for ``no_connect`` ``references`` plus ``pins`` (the
    markers sitting on those pins of those symbols). Raises ``not_found`` for a listed reference, text, uuid,
    net or point that matches nothing, and ``selector_matched_nothing`` for a selector that
    selects nothing."""
    selectors = _check_selectors(kind, selectors)
    nodes = {"symbol": sheet.symbols, "wire": sheet.wires, "label": sheet.labels, "junction": sheet.junctions,
             "no_connect": sheet.no_connects}[kind]
    chosen: list[SExp] = []
    missing: list[str] = []
    for i, sel in enumerate(selectors):
        region = _region(sel["region"], f"selectors[{i}]") if "region" in sel else None
        by_pin: dict[tuple[float, float], str] | None = None
        if kind == "no_connect" and ("references" in sel or "pins" in sel):
            by_pin = _marker_pins(sheet, sel, i, missing)
        net_wires = _net_wires(sheet, sel["net"]) if "net" in sel else None
        if net_wires is not None and not net_wires:
            missing.append(f"net {sel['net']!r}")
        net_ends = None
        if net_wires is not None:
            net_ends = [_wire_ends(sheet.wires[j]) for j in net_wires]
        hit: Counter = Counter()
        picked = []
        for idx, node in enumerate(nodes):
            if kind == "symbol":
                name = _ref(node)
                x, y, _a = _at(node)
                ids = {"references": name}
                if "lib_id" in sel and (node.find_children("lib_id")[0].get_string(0) if node.find_children("lib_id") else None) != sel["lib_id"]:
                    continue
            elif kind == "label":
                name = node.get_string(0) or ""
                x, y, _a = _at(node)
                ids = {"texts": name}
                if "kind" in sel and node.name != LABEL_KINDS[sel["kind"]]:
                    continue
            elif kind in ("junction", "no_connect"):
                name = ""
                x, y, _a = _at(node)
                ids = {}
                if by_pin is not None and not any(_same((x, y), pt) for pt in by_pin):
                    continue
            else:
                name = ""
                ends = _wire_ends(node)
                x = y = 0.0
                ids = {}
            if any(key in sel and ids[key] not in sel[key] for key in ids):
                continue
            if "uuids" in sel and _uuid(node) not in sel["uuids"]:
                continue
            if "pattern" in sel and not fnmatch.fnmatchcase(name, sel["pattern"]):
                continue
            if "points" in sel and not any(_same((x, y), (float(p[0]), float(p[1]))) for p in sel["points"]):
                continue
            if region is not None:
                if kind == "wire":
                    if not all(_inside(region, ex, ey) for ex, ey in ends):
                        continue
                elif not _inside(region, x, y):
                    continue
            if net_wires is not None:
                if kind == "wire":
                    if idx not in net_wires:
                        continue
                elif not any(len(e) >= 2 and _segment_contains(e[0], e[-1], (x, y)) for e in net_ends):
                    continue
            picked.append(node)
            for key in ids:
                if key in sel:
                    hit[ids[key]] += 1
            if "uuids" in sel:
                hit[_uuid(node)] += 1
        for key in ("references", "texts", "uuids"):
            if key in sel and not (key == "references" and by_pin is not None):
                missing += [f"{key[:-1]} {v!r}" for v in sel[key] if hit[v] == 0]
        if "points" in sel:
            missing += [f"point {p!r}" for p in sel["points"] if not any(
                _same(_at(n)[:2], (float(p[0]), float(p[1]))) for n in nodes)]
        if not picked and not missing:
            raise SheetAuthoringError("selector_matched_nothing", f"selectors[{i}] ({sel!r}) selects no {kind}; nothing was written")
        chosen += [n for n in picked if all(n is not c for c in chosen)]
    if missing:
        raise SheetAuthoringError(
            "not_found", f"not found on this sheet: {', '.join(missing)}; nothing was written", not_found=missing)
    return chosen


# --------------------------------------------------------------------------- nets


def _is_auto(name: str) -> bool:
    return name.startswith(("Net-(", "unconnected-(")) or "/Net-(" in name or "/unconnected-(" in name


def read_nets(tree: sheet_tree.SheetTree, sheet: Path, replacement: SExp | None, capture: dict | None = None) -> dict[str, frozenset]:
    """kicad-cli's netlist of the project, from a scratch copy of the tree in which ``sheet``
    holds ``replacement`` (when given): net name -> the ``(reference, pin)`` nodes on it,
    unannotated (``?``) references left out. ``capture``, when given, receives the components of
    the same export under ``"components"`` (``_components_of``) and the class of each net under ``"net_classes"``."""
    with tempfile.TemporaryDirectory(prefix="boardproof-sheet-edit-") as tmp:
        scratch = Path(tmp) / "p"
        root = sheet_authoring._copy_project(tree, [], scratch)
        if replacement is not None:
            sheet_authoring._save_in_copy(tree, scratch, sheet.resolve(), replacement)
        return nets_from(root, capture)


def _components_of(parsed: SExp) -> list[dict[str, Any]]:
    """The components of a parsed kicad-cli netlist: ``ref``, ``value``, ``fields`` (name -> value; KiCad lists
    every property but Reference and Value there, Footprint, Datasheet and Description included) and ``properties``
    (the names of the component's flag properties, ``exclude_from_bom`` and ``dnp``, which carry no value)."""
    def text(node: SExp, tag: str) -> str:
        found = node.find_children(tag)
        return str(found[0].children[0].value) if found and found[0].children else ""

    out = []
    for block in parsed.find_children("components"):
        for comp in block.find_children("comp"):
            fields: dict[str, str] = {}
            for group in comp.find_children("fields"):
                for fld in group.find_children("field"):
                    atoms = [v for v in fld.values if isinstance(v, (str, int, float))]
                    fields[text(fld, "name")] = str(atoms[0]) if atoms else ""
            # ``properties``: the flags, the (property (name X)) nodes with no (value ..); a custom field of the same name
            # (a field "dnp") is also a (property (name "dnp") (value ..)) node and is no flag (measured, issue 273)
            flags = [text(p, "name") for p in comp.find_children("property") if not p.find_children("value")]
            out.append({"ref": text(comp, "ref"), "value": text(comp, "value"), "fields": fields, "properties": flags})
    return out


def net_classes_of(parsed: SExp) -> dict[str, str]:
    """Net name -> its class text (``HV,Default``) in a parsed kicad-cli netlist, "" when a net states none."""
    out: dict[str, str] = {}
    for block in parsed.find_children("nets"):
        for net in block.find_children("net"):
            stated = net.find_children("class")
            out[str(net.find("name").children[0].value)] = str(stated[0].children[0].value) if stated and stated[0].children else ""
    return out


def class_changes(before: dict[str, str], after: dict[str, str]) -> list[dict[str, Any]]:
    """The nets of both netlists whose class differs (a net that is in one only is a difference of the nets themselves)."""
    return [{"type": "net_class_differs", "net": name, "before": f"class {before[name]}", "after": f"class {after[name]}"}
            for name in sorted(before.keys() & after.keys()) if before[name] != after[name]]


def nets_from(root: Path, capture: dict | None = None) -> dict[str, frozenset]:
    """kicad-cli's netlist of the project whose root sheet is ``root`` (a scratch copy: the CLI
    writes beside it): net name -> the ``(reference, pin)`` nodes on it, unannotated references left out."""

    from boardproof import kicad_cli

    with tempfile.TemporaryDirectory(prefix="boardproof-sheet-net-") as tmp:
        parsed = write_layer.load(kicad_cli.export_netlist(root, Path(tmp) / "check.net"))
    if capture is not None:
        capture["components"] = _components_of(parsed)
        capture["net_classes"] = net_classes_of(parsed)
    nets: dict[str, frozenset] = {}
    for block in parsed.find_children("nets"):
        for net in block.find_children("net"):
            name = net.find("name").children[0].value
            nodes = frozenset(
                (str(n.find("ref").children[0].value), str(n.find("pin").children[0].value))
                for n in net.find_children("node") if not str(n.find("ref").children[0].value).endswith("?"))
            nets[str(name)] = nodes
    return nets


def compare_nets(before: dict[str, frozenset], after: dict[str, frozenset], removed_refs: set[str] = frozenset()) -> list[dict]:
    """The connectivity changes between two netlists, ignoring the pins of ``removed_refs``
    (deleted symbols): ``split`` (pins of one net on several nets), ``merged`` (pins of several
    nets on one), ``orphaned`` (a pin that had company now has none), ``renamed`` (a named net,
    not an automatic ``Net-(..)``, under another name) and ``net_removed`` (a named net with no
    pin left). A net that lists no pin before (its pins are all unannotated, which ``nets_from`` leaves out) is
    removed only when its name is gone (issue 831)."""
    where_after = {node: name for name, nodes in after.items() for node in nodes}
    changes: list[dict] = []
    group_of: dict[str, set[str]] = {}
    for name, nodes in before.items():
        rest = {n for n in nodes if n[0] not in removed_refs}
        pins = sorted(f"{r}.{p}" for r, p in rest)
        if not rest:
            if not _is_auto(name) and (nodes or name not in after):
                changes.append({"type": "net_removed", "net": name, "pins": []})
            continue
        landed = {where_after.get(n) for n in rest}
        if None in landed:
            changes.append({"type": "pin_lost", "net": name, "pins": pins})
            landed.discard(None)
        if len(landed) > 1:
            changes.append({"type": "split", "net": name, "pins": pins, "now_on": sorted(landed)})
        for n in rest:
            group_of.setdefault(where_after.get(n, ""), set()).add(name)
        if len(landed) == 1:
            (now,) = landed
            if now != name and not (_is_auto(name) and _is_auto(now)):
                changes.append({"type": "renamed", "net": name, "now": now, "pins": pins})
        if len(nodes) > 1 and len(rest) >= 1:
            for n in rest:
                if len(after.get(where_after.get(n, ""), ())) <= 1:
                    changes.append({"type": "orphaned", "net": name, "pins": [f"{n[0]}.{n[1]}"]})
    for now, names in group_of.items():
        if now and len(names) > 1:
            changes.append({"type": "merged", "nets": sorted(names), "now": now})
    return changes


def net_change(before: dict[str, frozenset], after: dict[str, frozenset]) -> dict[str, Any]:
    """The net change a staged edit would make, read from two netlists (net name -> ``(reference, pin)`` nodes;
    GitHub issue 124). Every net of ``after`` is classed by the nets its old pins came from: ``created`` (no
    old pin: a new symbol's pins), ``merged`` (old pins of several nets: ``nets`` and ``now``), ``renamed`` (one
    old net under another name, unless both names are automatic) and ``extended`` (one old net that gained
    pins: ``added_pins``); a net of ``before`` whose pins end on several nets is ``split`` and one with no pin
    left is ``removed``. ``changed`` is true when any list is not empty. Lists are bounded like the other
    previews (``MAX_LISTED``; ``truncated`` says so)."""
    before_of = {node: name for name, nodes in before.items() for node in nodes}
    after_of = {node: name for name, nodes in after.items() for node in nodes}
    created: list[dict] = []
    merged: list[dict] = []
    renamed: list[dict] = []
    extended: list[dict] = []
    split: list[dict] = []
    removed: list[dict] = []

    def pins(nodes: Any) -> list[str]:
        return sorted(f"{r}.{p}" for r, p in nodes)

    for name in sorted(after):
        nodes = after[name]
        if not nodes:
            continue
        old = sorted({before_of[n] for n in nodes if n in before_of})
        fresh = [n for n in nodes if n not in before_of]
        if not old:
            created.append({"net": name, "pins": pins(nodes)})
        elif len(old) > 1:
            merged.append({"nets": old, "now": name, "pins": pins(nodes)})
        else:
            if old[0] != name and not (_is_auto(old[0]) and _is_auto(name)):
                renamed.append({"net": old[0], "now": name, "pins": pins(nodes)})
            if fresh:
                extended.append({"net": name, "added_pins": pins(fresh)})
    for name in sorted(before):
        nodes = before[name]
        landed = {after_of.get(n) for n in nodes}
        if nodes and landed == {None}:
            removed.append({"net": name, "pins": pins(nodes)})
        elif len(landed) > 1:
            split.append({"net": name, "pins": pins(nodes), "now_on": sorted(x for x in landed if x)})
    lists = {"created": created, "merged": merged, "renamed": renamed, "extended": extended, "split": split, "removed": removed}
    return {
        "nets_before": len(before), "nets_after": len(after),
        "changed": any(lists.values()),
        **{key: items[:MAX_LISTED] for key, items in lists.items()},
        "truncated": any(len(items) > MAX_LISTED for items in lists.values()),
    }


def _bounded(changes: list[dict]) -> dict[str, Any]:
    return {"count": len(changes), "items": changes[:MAX_LISTED], "truncated": len(changes) > MAX_LISTED}


# --------------------------------------------------------------------------- telling every pin apart (issues 514 and 567)

# A netlist is keyed by (reference, pin) and ``nets_from`` leaves ``?`` pins out, so a comparison of the project's own
# netlists proves something only when no symbols but the units of one part share a reference, kicad-cli lists exactly the
# tree's references, none of them ``?`` (a stale or doubled instance entry can make it read another one), and no pin is on
# two nets. ``tell_apart`` answers with those netlists then, else with the netlists of scratch copies in which every symbol
# unit has a reference of its own and a pin number that a unit has twice a number per pin; whatever cannot be proven there is ``Unverifiable``. ``_run`` asks it for every tool that goes
# through the pipeline; the tools with a pipeline of their own call it themselves.
# A random part keeps the mapping back to the real references away from the project's own net names.
_UNIQUE_PREFIX = f"BPU{secrets.token_hex(4)}N"
_PIN_MARK = f"BPU{secrets.token_hex(4)}P"  # after the number of the second, third, ... pin of one unit with the same number

# The text variables KiCad fills in from the title block, the sheet or the project, never from a reference. A text variable of
# the project file with one of these names is ignored (measured for each with kicad-cli 10.0.9; KICAD_VERSION is not ignored).
_VARIABLES_WITHOUT_REFERENCE = frozenset({
    "INTERSHEET_REFS", "TITLE", "REVISION", "ISSUE_DATE", "CURRENT_DATE", "COMPANY", "SHEETNAME", "SHEETPATH", "FILENAME",
    "PROJECTNAME", "#", "##", *(f"COMMENT{i}" for i in range(1, 10))})


class Unverifiable(Exception):
    """Netlists that cannot tell pins apart cannot be compared; the text is the reason, ``advice`` what the caller can do."""

    advice = ""


class _CannotRename(Exception):
    """Why the renamed copies prove nothing (the text completes "..., and <why>")."""


@dataclass
class Told:
    """Netlists in which every pin is told apart: the project's own (``renamed`` false), or those of the renamed copies."""

    nets: list[dict[str, frozenset]]
    renamed: bool = False
    names: list[dict[tuple[str, str, str], str]] = field(default_factory=list)  # per netlist: (sheet, use path, uuid) -> reference in it
    sheet: str = ""  # the edited sheet file, as in the keys of ``names``: a copied sheet file holds the same uuids
    real: dict[str, str] = field(default_factory=dict)  # reference in it -> the project's reference

    def refs(self, node: SExp, side: int = 0) -> list[str]:
        """The references under which the pins of a symbol of the edited sheet are in ``nets[side]``: one per use of the
        sheet, in the order of the uses' paths. They come from the instance data, as kicad-cli reads them, never from the
        Reference property, which can differ."""
        return [name for (sheet, _use, uid), name in sorted(self.names[side].items()) if (sheet, uid) == (self.sheet, _uuid(node))]

    def gone(self, uuids: set[str]) -> set[str]:
        """The references of the first netlist that only the symbols ``uuids`` of the edited sheet had and the last netlist lacks."""
        return {name for key, name in self.names[0].items() if key[0] == self.sheet and key[2] in uuids} - set(self.names[-1].values())

    def show(self, value: Any) -> Any:
        """``value`` with the project's references in the place of those of the renamed copies."""
        return _real_names(value, self.real) if self.renamed else value


def _shared_references(records: list[dict]) -> list[str]:
    """The references of symbols that are not the units of one part (one lib_id, different units). ``#`` symbols have
    no netlist component and ``?`` references are left out of ``nets_from``."""
    groups: dict[str, list[dict]] = {}
    for record in records:
        if not record["ref"].startswith("#") and not record["ref"].endswith("?"):
            groups.setdefault(record["ref"], []).append(record)
    def one_part(group: list[dict]) -> bool:
        if len({r["lib_id"] for r in group}) > 1 or len({r["unit"] for r in group}) != len(group):
            return False
        # one symbol in two uses of its sheet, one of them without an entry: the unit read there is a guess, no other unit
        return len({(r["sheet"], r["uuid"]) for r in group}) == len(group) or all(r["stale_only"] == "no" for r in group)

    return sorted(ref for ref, group in groups.items() if not one_part(group))


def _on_two_nets(nets: dict[str, frozenset]) -> set[str]:
    """The references with a pin that the netlist puts on more than one net."""
    seen = Counter(node for nodes in nets.values() for node in nodes)
    return {ref for (ref, _pin), count in seen.items() if count > 1}


def _under_off_board_sheets(tree: sheet_tree.SheetTree, records: list[dict]) -> list[dict]:
    """``records`` with ``on_board`` "no" also below a sheet symbol marked ``(on_board no)``: kicad-cli's netlist leaves
    those symbols out too."""
    off = {_uuid(sheet).lower() for file in tree.files for sheet in sheet_tree.parsed_sheet(tree, file).find_children("sheet")
           if any(n.get_string(0) == "no" for n in sheet.find_children("on_board"))}
    return [{**r, "on_board": "no"} if off & set(r["path"].lower().split("/")) else r for r in records]


def _unaccounted(records: list[dict], listed: set[str]) -> set[str]:
    """The references on which the sheet tree and kicad-cli's components (``listed``) do not agree, and the ``?`` ones.
    ``#`` symbols and off-board ones have no component."""
    tree = {r["ref"] for r in records if r["on_board"] != "no" and not r["ref"].startswith("#")}
    return (tree ^ listed) | {ref for ref in tree | listed if ref.endswith("?")}


def _unique_names(records: list[dict], given: dict[tuple, str] | None = None) -> tuple[dict[tuple[str, str, str], str], dict[str, str]]:
    """``{(sheet, use path, uuid): own reference}`` and ``{own reference: real one}``. Each placed unit has its own, also
    those of one part: KiCad draws the pins common to all units with every unit, and they can sit on different nets.
    ``given``, when passed, carries the names from one netlist to the next, so a symbol has one name in all of them."""
    names: dict[tuple[str, str, str], str] = {}
    given = {} if given is None else given
    real: dict[str, str] = {}
    live = {(r["sheet"], r["uuid"]) for r in records if r["stale_only"] == "no"}
    for record in sorted(records, key=lambda r: (r["sheet"], r["path"], r["uuid"])):
        # a use without an entry of its own is given one by _renamed_nets when another use of the sheet has it
        if (record["stale_only"] == "yes" and (record["sheet"], record["uuid"]) not in live) or record["unproven_paths"]:  # a doubled entry: see "no single instance reference"
            raise _CannotRename(f"a symbol on {record['sheet']} has a stale or unproven instance path")
        ref, key = record["ref"], (record["sheet"], record["path"], record["uuid"])
        if ref.startswith("#"):
            continue
        if not record["unit_count"]:
            raise _CannotRename(f"the unit count of {ref} on {record['sheet']} is unknown (no readable library symbol on its sheet)")
        names[key] = given.setdefault(key, f"{_UNIQUE_PREFIX}{len(given) + 1}")
        real[names[key]] = ref
    return names, real


def _net_naming_texts(root: SExp) -> list[str]:
    """Every text of a sheet that can name a net: labels, sheet names and pins, bus aliases, the values of power symbols and
    the pin names of the library symbols (a hidden power pin). A variable in any other text reaches a net only through a
    variable in one of these, see ``_net_name_may_hold_a_reference``."""
    texts = [write_layer.serialise(n, compact=True) for n in root.find_children("bus_alias")]
    texts += [n.get_string(0) or "" for tag in LABEL_TAGS for n in _kids(root, tag)]
    for sheet in _kids(root, "sheet"):
        texts += [sheet_tree.sheet_name_property(sheet) or "", *(p.get_string(0) or "" for p in _kids(sheet, "pin"))]
    for symbol in _kids(root, "symbol"):
        lib, value = _lib_symbol(root, symbol), _property(symbol, "Value")
        if value is not None and (lib is None or lib.find_children("power") or _ref(symbol).startswith("#")):
            texts.append(value.get_string(1) or "")
    for table in _kids(root, "lib_symbols"):
        texts += [name.get_string(0) or "" for entry in _kids(table, "symbol") for block in _kids(entry, "symbol")
                  for pin in _kids(block, "pin") for name in _kids(pin, "name")]
    return texts


def _net_name_may_hold_a_reference(sheets: list[SExp]) -> bool:
    """Whether a net name of the project can depend on the reference of a part. Without a variable in a net-naming text it
    cannot. With one, any variable, every text of every sheet counts: ``${COMMENT1}`` in a label takes its value from the
    title block or from a field of the label, the power symbol or the parent's sheet symbol, and ``${R5:VALUE}`` can sit there."""
    if not any("${" in text for sheet in sheets for text in _net_naming_texts(sheet)):
        return False
    text = "\n".join(write_layer.serialise(sheet, compact=True) for sheet in sheets)
    return text.count("${") != sum(name in _VARIABLES_WITHOUT_REFERENCE for name in re.findall(r"\$\{([^${}]*)\}", text))


def _number_pins_apart(entry: SExp) -> None:
    """Give the pins of a library symbol that share a number within one drawn unit a number each: the first keeps it, the
    others get ``_PIN_MARK`` and a count (each number of a stacked pin ``[1,2]``). A placed unit draws its own blocks and those of unit 0, in one body style and 0."""
    from boardproof.sheet_style import _pin_numbers

    blocks = []
    for block in _kids(entry, "symbol"):
        parts = (block.get_string(0) or "").rsplit("_", 2)
        unit, style = (int(parts[1]), int(parts[2])) if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit() else (0, 0)
        blocks.append((unit, style, block))
    last: dict[tuple[int, int], dict[str, int]] = {}  # (unit, style) -> number -> the highest count given there
    for unit, style, block in blocks:
        for pin in _kids(block, "pin"):
            node = pin.find_children("number")[0]
            numbers = _pin_numbers(str(node.get_string(0) or ""))
            count = 1 + max((seen.get(n, 0) for (u, s), seen in last.items() if (not u or not unit or u == unit) and (not s or not style or s == style)
                             for n in numbers), default=0)
            last.setdefault((unit, style), {}).update(dict.fromkeys(numbers, count))
            if count > 1:
                marked = [f"{n}{_PIN_MARK}{count}" for n in numbers]
                write_layer.set_string(node, 0, marked[0] if len(marked) == 1 else f"[{','.join(marked)}]")


def _draws_a_number_twice(entry: SExp) -> bool:
    """Whether a unit of the library symbol has two pins of one number (``_number_pins_apart`` would mark one)."""
    marked = copy.deepcopy(entry)
    _number_pins_apart(marked)
    return write_layer.serialise(marked, compact=True) != write_layer.serialise(entry, compact=True)


def _renamed_nets(tree: sheet_tree.SheetTree, changed: dict[Path, SExp], names: dict[tuple[str, str, str], str],
                  listed: set[str]) -> dict[str, frozenset]:
    """The netlist of a scratch copy of ``tree`` in which the sheets ``changed`` hold the given trees and the instance
    references are ``names``. ``listed`` is what the netlist's components must then be, exactly, and no (reference, pin)
    may be on two nets."""
    with tempfile.TemporaryDirectory(prefix="boardproof-sheet-unique-") as tmp:
        scratch = Path(tmp) / "p"
        root = sheet_authoring._copy_project(tree, [], scratch)
        for file, node in changed.items():
            sheet_authoring._save_in_copy(tree, scratch, file, node)
        sheets = {source: write_layer.load(scratch / tree.rel(source)) for source in tree.files}
        if _net_name_may_hold_a_reference(list(sheets.values())):
            held = {tree.rel(source): [v for text in _net_naming_texts(parsed) for v in re.findall(r"\$\{[^${}]*\}|\$\{", text)]
                    for source, parsed in sheets.items()}
            where = ", ".join(rel for rel, found in held.items() if found)
            variables = ", ".join(sorted({v for found in held.values() for v in found})[:10])
            raise _CannotRename(f"a text that can name a net on {where} holds a text variable ({variables}), which may depend on a reference")
        for source, parsed in sheets.items():
            for table in parsed.find_children("lib_symbols"):
                for entry in _kids(table, "symbol"):
                    _number_pins_apart(entry)
            rel = tree.rel(source)
            uses = {sheet_tree.path_key(use): use for file, use in tree.uses if file == source}
            for symbol in parsed.find_children("symbol"):
                wanted = {use: names[(rel, use, _uuid(symbol))] for use in uses.values() if (rel, use, _uuid(symbol)) in names}
                done: Counter = Counter()
                live: list[tuple[SExp, SExp]] = []
                for instances in symbol.find_children("instances"):
                    for project in instances.find_children("project"):
                        for entry in project.find_children("path"):
                            use = uses.get(sheet_tree.path_key(entry.get_string(0) or ""))
                            for node in entry.find_children("reference") if use in wanted else []:
                                write_layer.set_string(node, 0, wanted[use])
                                done[use] += 1
                                live.append((project, entry))
                if live and all(_unit_of(entry) == _unit_of(symbol) for _project, entry in live):  # else the missing use's unit is unknown
                    for use in wanted.keys() - done.keys():
                        project, entry = live[0][0], copy.deepcopy(live[0][1])
                        write_layer.set_string(entry, 0, use)
                        write_layer.set_string(entry.find_children("reference")[0], 0, wanted[use])
                        project.children.append(entry)
                        done[use] += 1
                if any(done[use] != 1 for use in wanted):
                    raise _CannotRename(f"a symbol on {rel} has no single instance reference for a sheet use")
            for name in tree.copy_names(source):  # the walk and the export judge the sheets below; a sheet without a file is no error
                sheet_authoring._save(parsed, scratch / name, False)
        capture: dict = {}
        if found := whole_sheets.problem(root, without_file_is_whole=True):  # a sheet without a file holds nothing to compare
            raise _CannotRename(f"the renamed copy is not whole: {found}")
        with kicad_cli.sheets_asked_by_the_caller():
            nets = nets_from(root, capture)
    if (got := {c["ref"] for c in capture["components"]}) != listed:
        sheet_of = {new: key[0] for key, new in names.items()}
        absent = sorted({sheet_of[ref] for ref in listed - got})
        raise _CannotRename("kicad-cli's netlist of the renamed copy does not list exactly the renamed components"
                            + (f" (missing: parts on {', '.join(absent)})" if absent else "")
                            + (f" (also listed: {', '.join(sorted(got - listed)[:10])})" if got - listed else ""))
    seen = Counter(node for nodes in nets.values() for node in nodes)
    if wrong := [node[0] for node, count in seen.items() if count > 1 or node[0] not in listed]:
        on = sorted({key[0] for key, new in names.items() if new in wrong})
        raise _CannotRename("a pin is on two nets, or belongs to no component, in the renamed copy" + (f" (parts on {', '.join(on)})" if on else ""))
    return nets


def _shape(nets: dict[str, frozenset], real: dict[str, str]) -> Counter:
    """The nets with the real references, automatic names (they hold a reference) left out."""
    out: Counter = Counter()
    for name, nodes in nets.items():
        kept = frozenset((real.get(r, r), re.sub(_PIN_MARK + r"\d+$", "", p)) for r, p in nodes if not real.get(r, r).endswith("?"))
        if kept:
            out[(None if _is_auto(name) else name, kept)] += 1
    return out


def _real_names(value: Any, real: dict[str, str]) -> Any:
    if isinstance(value, str):
        return re.sub(_PIN_MARK + r"\d+", "", re.sub(_UNIQUE_PREFIX + r"\d+", lambda m: real.get(m.group(0), m.group(0)), value))
    if isinstance(value, dict):
        return {k: _real_names(v, real) for k, v in value.items()}
    return [_real_names(v, real) for v in value] if isinstance(value, list) else value


def _records(tree: sheet_tree.SheetTree) -> list[dict]:
    return _under_off_board_sheets(tree, sheet_tree.placed_instances(tree))


def with_sheets(tree: sheet_tree.SheetTree, changed: dict[Path, SExp]) -> sheet_tree.SheetTree:
    """``tree`` with other content in the sheets ``changed`` (resolved path -> root node)."""
    return sheet_tree.walk(tree.root, {**tree.parsed, **changed}) if changed else tree


def project_trees(tree: sheet_tree.SheetTree, changed: dict[Path, SExp] | None = None) -> list[sheet_tree.SheetTree]:
    """Every sheet tree kicad-cli reads for the project of ``tree`` (issue 831): ``tree``, then that of each further top-level
    sheet its project file names, all with the sheets ``changed``. One whose file does not exist holds nothing (as in
    ``sheet_authoring._copy_project``). Raises ``Unverifiable`` where it is not known what one of them holds."""
    changed = changed or {}
    trees = [with_sheets(tree, changed)]
    try:
        tops = whole_sheets.further_top_sheets(tree.root)
    except ValueError as exc:
        raise Unverifiable(f"connectivity cannot be verified: {exc}") from exc
    for top in tops:
        if not os.path.lexists(top):
            continue
        one = sheet_tree.walk(top, {**tree.parsed, **changed})
        if unread := [p for p in one.problems if p not in {f[0] for f in one.fileless}]:
            raise Unverifiable(f"connectivity cannot be verified: top-level sheet {top.name}: " + "; ".join(unread))
        if one.uses and one.uses[0] in trees[0].uses:  # ``tree`` is a reader's joined one (issue 837): never counted twice
            continue
        trees.append(one)
    return trees


def project_records(trees: list[sheet_tree.SheetTree]) -> list[dict]:
    """The placed symbols of all of ``project_trees``."""
    return [record for one in trees for record in _records(one)]


def _records_of_project(tree: sheet_tree.SheetTree) -> list[dict]:
    """``project_records`` for a check of a writer, which refuses by name."""
    try:
        return [record for one in project_trees(tree) for record in sheet_tree.placed_instances(one)]
    except Unverifiable as exc:
        raise unverifiable_refusal(exc) from exc


def _joined(trees: list[sheet_tree.SheetTree]) -> sheet_tree.SheetTree:
    """One view of ``project_trees`` for the renamed copy: the files, the sheet uses and the names of all, the root of the first."""
    return dataclasses.replace(
        trees[0], files=tuple(dict.fromkeys(f for one in trees for f in one.files)),
        uses=tuple(dict.fromkeys(u for one in trees for u in one.uses)),
        names={key: names for one in reversed(trees) for key, names in one.names.items()},
        parsed={key: node for one in reversed(trees) for key, node in one.parsed.items()})


def doubtful_references(records: list[dict], nets: dict[str, frozenset], components: list[dict] | None) -> set[str]:
    """The references whose pins this netlist cannot tell apart: shared by symbols that are not one part, ``?``, read
    differently by kicad-cli, or with a pin on two nets. ``components`` are those of the netlist."""
    listed = {c["ref"] for c in components or []}
    return set(_shared_references(records)) | _on_two_nets(nets) | _unaccounted(records, listed)


def tell_apart(tree: sheet_tree.SheetTree, sides: list[tuple[dict[Path, SExp], dict[str, frozenset], list[dict] | None]]) -> Told:
    """Netlists of the project that tell every pin apart, one per entry of ``sides``: the sheets it changes (resolved path
    -> root node; empty for the project as it is), the netlist ``nets_from`` read for it and that netlist's components.
    Raises ``Unverifiable``. No side may change the reference of a symbol that another side holds too."""
    trees = [project_trees(tree, changed) for changed, _nets, _components in sides]
    records = [project_records(t) for t in trees]
    doubtful = sorted(set().union(*(doubtful_references(r, nets, components) for r, (_c, nets, components) in zip(records, sides, strict=True))))
    if not doubtful:
        return Told([nets for _changed, nets, _components in sides],
                    names=[{(r["sheet"], r["path"], r["uuid"]): r["ref"] for r in side if not r["ref"].startswith("#")} for side in records])
    told = Told([], renamed=True)
    given: dict[tuple, str] = {}
    try:
        for side_trees, side_records, (changed, original, _components) in zip(trees, records, sides, strict=True):
            names, real = _unique_names(side_records, given)
            listed = {names[(r["sheet"], r["path"], r["uuid"])] for r in side_records
                      if (r["sheet"], r["path"], r["uuid"]) in names and r["on_board"] != "no"}
            nets = _renamed_nets(_joined(side_trees), changed, names, listed)
            got, wanted = _shape(nets, real), _shape(original, {})
            if got != wanted:
                refs = {ref for _name, nodes in (got - wanted) + (wanted - got) for ref, _pin in nodes}
                on = sorted({key[0] for key, new in names.items() if real[new] in refs})
                raise _CannotRename("the renamed copy does not reproduce the project's netlist" + (f" (differing parts on {', '.join(on)})" if on else ""))
            told.nets.append(nets)
            told.names.append(names)
            told.real.update(real)
    except _CannotRename as exc:
        failure = Unverifiable(
            f"connectivity cannot be verified: the netlist cannot tell apart the pins of {', '.join(ref or '(empty)' for ref in doubtful[:10])} "
            "(a reference is shared by symbols that are not one part, unannotated, or read differently by kicad-cli, "
            f"or a pin is on two nets), and {exc}"
            + (f" (top-level sheets read: {', '.join(t.root.name for t in trees[0])})" if len(trees[0]) > 1 else ""))
        # annotating is named only where it ends the doubt: every reference its own, after which no pin is on two nets and no
        # netlist disagrees. Stale instance data and a pin number that one unit draws twice can outlast it, so then it is not named.
        stale = any(record["stale_only"] == "yes" for r in records for record in r)
        doubled = any(_draws_a_number_twice(entry) for views in trees for one in views for file in one.files
                      for table in sheet_tree.parsed_sheet(one, file).find_children("lib_symbols") for entry in _kids(table, "symbol"))
        if not stale and not doubled and any(_shared_references(r) or _unaccounted(r, {c["ref"] for c in components or []})
                                             for r, (_c, _nets, components) in zip(records, sides, strict=True)):
            failure.advice = _ANNOTATE
        raise failure from exc
    return told


# what a caller can do about ``Unverifiable``; fix_annotation repairs reused sheets and power symbols, no tool splits two parts
_ANNOTATE = "; give every part a reference of its own first (fix_annotation for a sheet used more than once, else KiCad's annotation)"


def unverifiable_refusal(exc: Unverifiable) -> SheetAuthoringError:
    return SheetAuthoringError("connectivity_unverifiable", f"{exc}{exc.advice}; nothing was written")


# --------------------------------------------------------------------------- the pipeline


@dataclass
class Outcome:
    """What one mutation of the in-memory tree did."""

    report: dict[str, Any] = field(default_factory=dict)
    removed_refs: set[str] = field(default_factory=set)   # references whose every unit is gone
    deleted: set[str] = field(default_factory=set)         # uuids of removed nodes
    changed: set[str] = field(default_factory=set)         # uuids of nodes changed in place
    dangling_before: dict[str, list[str]] = field(default_factory=dict)
    check_nets: bool = True
    added: set[str] = field(default_factory=set)           # uuids of nodes the call added on purpose
    # (before, after, removed_refs) -> changes; default compare_nets. The netlists tell every pin apart (``Sheet.told`` holds
    # the references in them); with an unverifiable connectivity that the caller allows it gets two empty ones
    compare: Any = None
    # where pins cannot be told apart, compare the project's own netlists as they are instead of refusing: for an edit that
    # joins and parts nothing (texts, no-connect markers, a sheet's name), or a tool whose own checks prove by geometry and by
    # whole nets which pins it moves (move_nets_to_pins, replicate_group, label stubs)
    pins_stay: bool = False
    must_tell: bool = False                                # refuse an unverifiable connectivity also when a change is allowed
    post_check: Any = None                                 # (before, after) -> None, raises to refuse (self-check)
    no_change: bool = False                                # nothing to write: return after the checks
    preview_nets: bool = False                             # add the net change (``net_change``) to the result as ``nets`` (issue 124)
    post_netlist: Any = None                               # (components of the staged netlist) -> None, raises to refuse (issue 120)
    keep_classes: bool = False                             # a net whose class changes counts as a change of connectivity (issue 523)
    classes_judged: bool = False                           # the tool judges the net classes itself (rename_sheet, issue 701)
    judge_before: dict | None = None                       # set by compare: the old netlist with the new pin numbers (replace_symbols)
    lib_added: set[str] = field(default_factory=set)       # names of lib_symbols entries the call added on purpose (issue 112)
    lib_removed: set[str] = field(default_factory=set)     # names of lib_symbols entries the call dropped on purpose
    lib_changed: set[str] = field(default_factory=set)     # names of lib_symbols entries the call rewrote in place on purpose (issue 115)


def _staged_check(original: SExp, new: SExp, outcome: Outcome) -> None:
    """Every top-level node the call did not mean to touch is unchanged; deleted nodes are gone;
    changed nodes are still there. Raises ``write_not_verified`` (nothing is written yet)."""
    track_lib = bool(outcome.lib_added or outcome.lib_removed or outcome.lib_changed)

    def table(root: SExp) -> tuple[dict[str, str], Counter, dict[str, list[str]]]:
        keyed: dict[str, str] = {}
        plain: Counter = Counter()
        libs: dict[str, list[str]] = {}
        for child in root.children:
            if child.is_atom:
                plain[write_layer.serialise(child, compact=True)] += 1
            elif track_lib and child.name == "lib_symbols":
                for entry in child.children:
                    if not entry.is_atom and entry.name == "symbol":
                        libs.setdefault(entry.get_string(0) or "", []).append(write_layer.serialise(entry, compact=True))
                    else:
                        plain[write_layer.serialise(entry, compact=True)] += 1
            elif _uuid(child) and child.name != "lib_symbols":
                keyed[_uuid(child)] = write_layer.serialise(child, compact=True)
            else:
                plain[write_layer.serialise(child, compact=True)] += 1
        return keyed, plain, libs

    old_keyed, old_plain, old_libs = table(original)
    new_keyed, new_plain, new_libs = table(new)
    problems = []
    if track_lib:
        for name in outcome.lib_removed:
            if name in new_libs:
                problems.append(f"library symbol {name} should be dropped but is still there")
        for name in outcome.lib_added:
            if name not in new_libs:
                problems.append(f"library symbol {name} should have been added but is missing")
        for name, text in old_libs.items():
            if name in outcome.lib_removed:
                continue
            if name not in new_libs:
                problems.append(f"library symbol {name} is gone but was not selected")
            elif new_libs[name] != text and name not in outcome.lib_changed:
                problems.append(f"library symbol {name} changed")
        for name in new_libs.keys() - old_libs.keys():
            if name not in outcome.lib_added:
                problems.append(f"library symbol {name} is new")
    if old_plain != new_plain:
        problems.append("a node without a uuid (title block, library symbols, paper, ...) changed")
    for uid in outcome.deleted:
        if uid in new_keyed:
            problems.append(f"{uid} should be deleted but is still there")
    for uid, text in old_keyed.items():
        if uid in outcome.deleted:
            continue
        if uid not in new_keyed:
            problems.append(f"{uid} is gone but was not selected")
        elif uid not in outcome.changed and new_keyed[uid] != text:
            problems.append(f"{uid} changed but was not selected")
    for uid in new_keyed.keys() - old_keyed.keys():
        if uid not in outcome.added:
            problems.append(f"{uid} is new")
    for uid in outcome.added - new_keyed.keys():
        problems.append(f"{uid} should have been added but is missing")
    if problems:
        raise SheetAuthoringError(
            "write_not_verified", "the edited sheet differs from the original beyond the selection: "
            + "; ".join(problems[:10]) + "; nothing was written", problems=problems[:MAX_LISTED])


def _expected_verify(new: SExp):
    """The reload check of the real write: the file read back from the temporary sibling is the
    tree that was serialised."""
    expected = write_layer.serialise(new, compact=True)

    def verify(written: Path) -> None:
        reloaded = write_layer.load(written)
        if write_layer.serialise(reloaded, compact=True) != expected:
            raise SheetAuthoringError(
                "write_not_verified",
                f"check reload_equals_serialised: {written.name} did not reload as the edited tree; nothing was replaced: "
                + (_self_check.describe_tree_difference(new, reloaded) or "the node order or the header differs"),
                check="reload_equals_serialised")

    return verify


def _tree_for(path: Path, root_sch: str | None) -> tuple[sheet_tree.SheetTree, str]:
    """The sheet tree to check connectivity in: the project's, or the sheet alone when it is no
    part of one (a new sheet no sheet symbol points at yet, or no project root is found for it).
    The second value is "" for the project, else why the sheet is checked alone (truthy)."""
    try:
        root = sheet_authoring.find_root(path, root_sch)
    except SheetAuthoringError as exc:
        if root_sch:
            raise
        # issue 393: no project root found, so the sheet is checked alone and its ERC is not the project's
        return sheet_authoring._require_tree(path), str(exc)
    tree = sheet_authoring._require_tree(root)
    if path.resolve() in {f.resolve() for f in tree.files}:
        return tree, ""
    if root_sch:
        raise SheetAuthoringError("parent_not_in_tree", f"{path.name} is not reached from the root sheet {Path(root_sch).name}", **tree.report())
    return sheet_authoring._require_tree(path), f"{path.name} is not reached from the project root {root.name}"


def _tree_for_properties(path: Path, root_sch: str | None) -> tuple[sheet_tree.SheetTree, str]:
    """``_tree_for`` of set_properties: a sheet of a further top-level sheet's tree belongs to the project of ``root_sch`` too
    (issue 843)."""
    try:
        tree, alone = _tree_for(path, root_sch)
        if alone or not (found := whole_sheets.further_holders(path)).held and not found.unknown:
            return tree, alone
        project = whole_sheets.read_project(tree)  # issue 844: the root's tree reaches it, and a further sheet does too
        if project.not_read:
            raise SheetAuthoringError("sheet_tree_incomplete", f"{project.unread_reason}; nothing was written", **tree.report())
        return project.tree, ""
    except SheetAuthoringError as exc:
        if not root_sch or exc.code != "parent_not_in_tree":
            raise
        tree = sheet_authoring._require_tree(sheet_authoring.find_root(path, root_sch))
        project = whole_sheets.read_project(tree)
        if path.resolve() not in {f.resolve() for f in project.tree.files}:
            if not project.not_read:
                raise
            raise SheetAuthoringError("parent_not_in_tree", f"{path.name} is not reached from the root sheet {Path(root_sch).name}; "
                                      f"{project.unread_reason}", **tree.report()) from exc
        if project.not_read:  # a part of an item could be on one that is not read
            raise SheetAuthoringError("sheet_tree_incomplete", f"{project.unread_reason}; nothing was written", **tree.report()) from exc
        return project.tree, ""


def run(path: str, root_sch: str | None, mutate, *, allow_connectivity_change: bool, dry_run: bool,
        tree_for=_tree_for) -> dict[str, Any]:
    """The shared pipeline; ``mutate(Sheet, new_root)`` changes the tree and returns an ``Outcome``."""
    try:
        with sheet_authoring.remembering_projects():
            return _run(Path(path), root_sch, mutate, allow_connectivity_change, dry_run, tree_for)
    except SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)
    except write_layer.WriteLayerError as exc:
        if (locked := write_layer.as_lock_refusal(exc)) is not None:
            return locked
        return {"status": "incomplete", "ok": False, "code": exc.code, "reason": str(exc), **exc.details}
    except kicad_cli.KicadCliError as exc:
        return sheet_authoring.kicad_cli_refusal(exc, path)


def _run(path: Path, root_sch: str | None, mutate, allow: bool, dry_run: bool, tree_for) -> dict[str, Any]:
    if not path.is_file():
        raise SheetAuthoringError("file_not_found", f"sheet not found: {path}")
    if not isinstance(allow, bool) or not isinstance(dry_run, bool):
        raise SheetAuthoringError("invalid_spec", "allow_connectivity_change and dry_run must be true or false")
    if not dry_run:
        write_layer.check_writable(path)
    tree, standalone = tree_for(path, root_sch)
    sheet_authoring.parsed_memo().update(tree.parsed)  # what names the parts below does not parse these again
    write_layer.check_not_linked(path, tree.named(path))  # before the staged checks, which would fail on a link without naming it (issue 811)
    original = write_layer.load(path)
    new = write_layer.load(path)
    normalised = {} if dry_run else write_layer.layout_normalisation(path)  # issue 216: the first write lays the sheet out
    if original.name != "kicad_sch":
        raise SheetAuthoringError("invalid_spec", f"{path.name} is not a schematic sheet")
    memo: dict[str, dict[str, frozenset]] = {}
    captured: dict[str, Any] = {}  # what the export of nets_before says beside the nets

    def nets_before() -> dict[str, frozenset]:
        if "nets" not in memo:
            memo["nets"] = read_nets(tree, path, None, captured)
        return memo["nets"]

    erc_memo: dict[str, Any] = {}

    def erc_for(replacement: SExp | None) -> Any:
        """kicad-cli's ERC census of the project from a scratch copy, with ``replacement`` in the place of this sheet."""
        if replacement is None and "old" in erc_memo:
            return erc_memo["old"]
        with tempfile.TemporaryDirectory(prefix="boardproof-sheet-erc-") as tmp:
            scratch = Path(tmp) / "p"
            copied = sheet_authoring._copy_project(tree, [], scratch)
            if replacement is not None:
                sheet_authoring._save_in_copy(tree, scratch, path.resolve(), replacement)
            census = sheet_authoring.erc_census(copied)
        if replacement is None:
            erc_memo["old"] = census
        return census

    def told_before() -> Told:
        if "told" not in told_memo:
            nets = nets_before()
            try:
                told_memo["told"] = tell_apart(tree, [({}, nets, captured.get("components"))])
                told_memo["told"].sheet = tree.rel(path)
            except Unverifiable as exc:
                raise unverifiable_refusal(exc) from exc
        return told_memo["told"]

    told_memo: dict[str, Told] = {}
    sheet_index = Sheet(new, nets_before, erc_for)
    sheet_index.told_before = told_before
    sheet_index.tree = tree
    sheet_index.standalone = standalone
    try:
        outcome: Outcome = mutate(sheet_index, new)
    except write_layer.NonFiniteNumberError as exc:  # NaN or inf; the tree is a scratch copy, nothing is written yet
        raise SheetAuthoringError("invalid_spec", f"a number in the request is not finite: {exc}; nothing was written") from exc
    _staged_check(original, new, outcome)
    shared = {} if outcome.no_change else _shared_symbols(path, root_sch, original, new, outcome)

    result: dict[str, Any] = {"status": "ok", "ok": True, "written": False, **outcome.report, **shared}
    if standalone:
        result["standalone_sheet"] = True
    if outcome.check_nets:
        before = nets_before()
        capture: dict[str, Any] = {}
        after = read_nets(tree, path, new, capture)
        if outcome.post_netlist is not None:
            outcome.post_netlist(capture["components"])
        if outcome.post_check is not None:
            outcome.post_check(before, after)
        compare = outcome.compare or compare_nets
        try:
            told = tell_apart(tree, [({}, before, captured.get("components")), ({path.resolve(): new}, after, capture.get("components"))])
        except Unverifiable as exc:
            if outcome.must_tell or (not outcome.pins_stay and not allow):
                raise unverifiable_refusal(exc) from exc
            told = None
            changes = compare(before, after, outcome.removed_refs) if outcome.pins_stay else [
                {"type": "not_checked", "reason": str(exc)}, *(outcome.compare({}, {}, set()) if outcome.compare else [])]
        else:
            sheet_index.told = told
            told.sheet = tree.rel(path)
            try:
                changes = told.show(compare(*told.nets, told.gone(outcome.deleted) if told.renamed else outcome.removed_refs))
            except SheetAuthoringError as exc:
                raise SheetAuthoringError(exc.code, told.show(str(exc)), **told.show(exc.details)) from exc
        if outcome.keep_classes:
            changes = [*changes, *class_changes(captured["net_classes"], capture["net_classes"])]
        lost, report = [], {}
        if outcome.classes_judged:  # rename_sheet judged this root itself (it refuses an untold one); other projects are not judged
            from boardproof import sheet_rename

            scope, why = sheet_rename.class_scope(tree, changed={path.resolve(): new})
            if scope in ("partial", "unprovable"):
                result.update(sheet_rename.not_compared(why))
        else:
            lost, report = _judge_classes(tree, standalone, {path.resolve(): new}, outcome, told,
                                          (before, captured.get("net_classes", {})), (after, capture.get("net_classes", {})))
            result.update(report)
        result["connectivity"] = {"nets_before": len(before), "nets_after": len(after), "changed": bool(changes),
                                  "changes": _bounded(changes)}
        if outcome.preview_nets and told:
            result["nets"] = {**told.show(net_change(*told.nets)), "scope": "project"}  # read_nets walks the project from its root
        if changes and not allow:
            raise SheetAuthoringError(
                "connectivity_changed",
                f"the change would alter connectivity ({len(changes)} change(s), first: {changes[0]}); nothing was written. "
                "Check the list, then repeat with allow_connectivity_change true if it is meant.",
                connectivity=result["connectivity"], **report,
                **{k: v for k, v in outcome.report.items() if k in ("would_delete", "would_move", "warnings")})
        if lost and not allow:  # nobody asked for it: no change of connectivity was allowed (issue 777)
            from boardproof import sheet_rename

            raise SheetAuthoringError("net_rule_orphaned", sheet_rename.orphan_refusal_text(lost), **report)
    result.update(version_reading.added_places([(path, new)]))  # issue 881, a dry run too
    if dry_run:
        return result
    if outcome.no_change:
        return result
    write_layer.save(new, path, verify=_expected_verify(new))
    reloaded = write_layer.load(path)
    if write_layer.serialise(reloaded, compact=True) != write_layer.serialise(new, compact=True):
        raise SheetAuthoringError(
            "write_not_verified",
            f"check reload_equals_serialised: {path.name} does not read back as the edited tree: "
            + (_self_check.describe_tree_difference(new, reloaded) or "the node order or the header differs"),
            check="reload_equals_serialised")
    result["written"] = True
    if normalised:
        result["layout_normalised"], result["normalised_lines"] = True, normalised
    return result


def _shared_symbols(path: Path, root_sch: str | None, original: SExp, new: SExp, outcome: Outcome) -> dict[str, Any]:
    """The keys that name every part of each symbol this call changes, adds or deletes that is more than one (issue 892);
    refuses where the parts cannot be proven, unless the caller asked for the sheet alone (``standalone``)."""
    before = {_uuid(n): n for n in _kids(original, "symbol")}
    after = {_uuid(n): n for n in _kids(new, "symbol")}
    touched = {uuid: node for uuid, node in {**before, **after}.items()
               if uuid in outcome.changed | outcome.added | outcome.deleted or _library_name(node) in outcome.lib_changed}
    return shared_keys(path, root_sch, touched, set(after) - set(before), alone_asked="part_checked_standalone" in outcome.report)


def _library_name(node: SExp) -> str:
    found = node.find_children("lib_name") or node.find_children("lib_id")
    return (found[0].get_string(0) or "") if found else ""


def shared_keys(path: Path, root_sch: str | None, touched: dict[str, SExp], added: set[str], *, alone_asked: bool = False,
                uses: sheet_uses.Uses | None = None) -> dict[str, Any]:
    """``shared_symbols`` for the symbol nodes ``touched`` (uuid -> node) of the sheet ``path``; power symbols are no parts."""
    touched = {uuid: node for uuid, node in touched.items() if not _ref(node).startswith("#")}
    if not touched:
        return {}
    uses = uses or sheet_uses.parts_of(path, root_sch)
    if uses.refuses(set(touched) - added) and not alone_asked:
        raise SheetAuthoringError("sheet_uses_unproven", f"{uses.refusal}; nothing was written")
    rows = []
    for uuid, node in touched.items():
        proven = [_ref(node)] * uses.uses if uuid in added and uses.uses > 1 else uses.shared(uuid)
        own = uses.own_data(uuid)
        if proven or own:
            refs = sorted(proven or uses.parts.get(uuid, [])) + [ref for ref in own if ref not in proven]
            rows.append({"reference": _ref(node), "uuid": uuid, "references": refs, **({"by_the_sheets_own_data": own} if own else {})})
    out: dict[str, Any] = {}
    if rows:
        out["shared_symbols"] = rows[:MAX_LISTED]
        out["shared_symbols_count"] = len(rows)
        out["shared_symbols_note"] = ("each symbol listed is more than one part (references lists them), and the change is a "
                                      "change of all of them; those under by_the_sheets_own_data are not proven by a project that "
                                      "was read (old data of a project that is gone can stand there)")
    if len(uses.roots) > 1:  # the same references in two projects are still two parts
        out["projects_sharing_the_sheet"] = sorted(str(root) for root in uses.roots)
    if uses.unproven:
        out["parts_unproven"] = uses.unproven
    return out


def merge_shared_keys(into: dict[str, Any], keys: dict[str, Any]) -> None:
    """Add the ``shared_keys`` of one more sheet to ``into``."""
    for key, value in keys.items():
        if key == "shared_symbols":
            into[key] = (into.get(key, []) + value)[:MAX_LISTED]
        elif key == "shared_symbols_count":
            into[key] = into.get(key, 0) + value
        elif key == "projects_sharing_the_sheet":
            into[key] = sorted({*into.get(key, []), *value})
        elif key == "parts_unproven" and key in into:
            into[key] = into[key] if value in into[key] else f"{into[key]}; {value}"
        else:
            into[key] = value


def _judge_classes(tree: sheet_tree.SheetTree, standalone: str, changed: dict[Path, SExp], outcome: Outcome, told: Told | None,
                   before: tuple[dict, dict], after: tuple[dict, dict]) -> tuple[list[dict], dict[str, Any]]:
    """The one judgement of the net classes for every tool of this pipeline (issue 777, ``sheet_rename.follow_classes``):
    the changes, and the keys of the answer. ``before`` and ``after``: (netlist, classes) of the project."""
    from boardproof import sheet_rename

    scope, why = sheet_rename.class_scope(tree, standalone, changed)
    if scope == "unprovable":
        return [], sheet_rename.not_compared(why)
    sides = []
    for names, classes in (before, after):
        side = sheet_rename._Nets(names)
        side.classes = classes
        sides.append(side)
    if told is None:  # the pins cannot be told apart
        if scope == "nothing" and all(c == "Default" for side in sides for c in side.classes.values()):
            return [], {}
        return [], sheet_rename.not_compared("; ".join(filter(None, ["the pins of the netlists cannot be told apart", why])))
    removed = told.gone(outcome.deleted) if told.renamed else outcome.removed_refs
    pins = sheet_rename.told_pins(told, outcome.judge_before if outcome.judge_before is not None else told.nets[0], told.nets[1])
    lost, condition = sheet_rename.follow_classes(tree, *sides, removed=removed, pins=pins)
    return lost, {**sheet_rename.class_report(lost, condition), **(sheet_rename.not_compared(why) if scope == "partial" else {})}


# --------------------------------------------------------------------------- deletes


def _dangling_report(before: dict[str, list[str]], sheet: Sheet) -> tuple[dict[str, list[str]], dict[str, int]]:
    now = dangling(sheet)
    new = {k: [u for u in now[k] if u not in before[k]] for k in now}
    return new, {k: len(before[k]) for k in before}


def _describe(kind: str, node: SExp) -> dict[str, Any]:
    uid = _uuid(node)
    if kind == "symbol":
        x, y, a = _at(node)
        return {"reference": _ref(node), "uuid": uid, "lib_id": node.find_children("lib_id")[0].get_string(0), "at": _round_pt(x, y)}
    if kind == "wire":
        return {"uuid": uid, "points": [_round_pt(*e) for e in _wire_ends(node)]}
    x, y, _a = _at(node)
    if kind == "label":
        return {"text": node.get_string(0), "kind": node.name, "uuid": uid, "at": _round_pt(x, y)}
    return {"uuid": uid, "at": _round_pt(x, y)}


def _short_echo(result: dict[str, Any], *lists: tuple[str, str, Any]) -> dict[str, Any]:
    """``result`` of a call that did not refuse, with its echo of the items cut as ``output_detail.listing`` cuts (issue 512).
    ``lists`` holds ``(key, name of the count per kind, items -> count per kind or None)``. It works on the finished answer:
    the checks, the self-check and the write are done, and nothing else in the answer changes. The counts per kind and the
    note come only with a list that was cut; the note says how to get the rest, which a call that has written cannot repeat."""
    cut = []
    for key, by_name, by_kind in lists:
        items = result[key]
        result.update(output_detail.listing(key, items, False))
        if result.get(f"{key}_truncated"):
            cut.append(f"{key} ({output_detail.LIMIT} of {len(items)} listed)")
            if by_kind is not None:
                result[f"{key}_{by_name}"] = dict(sorted(by_kind(items).items()))
    if cut:
        result["detail_note"] = f"Cut: {', '.join(cut)}. " + (
            "This call has written, so its full list cannot be listed afterwards: to see every item, pass detail=true with the "
            "call itself, or call with dry_run true and detail=true before it." if result.get("written") else "Pass detail=true for every item.")
    return result


def delete(kind: str, path: str, selectors: list[dict], root_sch: str | None, *, remove_dangling: bool,
           allow_connectivity_change: bool, dry_run: bool, detail: bool = True) -> dict[str, Any]:
    """Delete the ``kind`` items the ``selectors`` pick (see ``select``). ``detail`` false cuts the echo of the deleted
    items (``_short_echo``; issues 512 and 608)."""

    def mutate(sheet: Sheet, root: SExp) -> Outcome:
        if not isinstance(remove_dangling, bool):
            raise SheetAuthoringError("invalid_spec", "remove_dangling must be true or false")
        if not isinstance(detail, bool):
            raise SheetAuthoringError("invalid_spec", "detail must be true or false")
        picked = select(sheet, kind, selectors)
        before = dangling(sheet)
        listed = [_describe(kind, n) for n in picked]
        outcome = Outcome(deleted={_uuid(n) for n in picked}, dangling_before=before)
        if kind == "symbol":
            outcome.removed_refs = {_ref(n) for n in picked}
            left = {_ref(n) for n in sheet.symbols if all(n is not p for p in picked)}
            outcome.removed_refs -= left  # a unit of a reference still placed elsewhere keeps its pins
        _remove(root, picked)
        removed_extra: list[dict[str, Any]] = []
        now = Sheet(root)
        new_dangling, preexisting = _dangling_report(before, now)
        if remove_dangling:
            for _ in range(len(now.wires) + len(now.junctions) + 1):
                fresh, _ = _dangling_report(before, now)
                doomed = [n for n in (*now.wires, *now.junctions) if _uuid(n) in set(fresh["wires"] + fresh["junctions"])]
                if not doomed:
                    break
                removed_extra += [{"kind": n.name, **_describe(n.name, n)} for n in doomed]
                outcome.deleted |= {_uuid(n) for n in doomed}
                _remove(root, doomed)
                now = Sheet(root)
            new_dangling, preexisting = _dangling_report(before, now)
        plural = {"symbol": "symbols", "wire": "wires", "label": "labels", "junction": "junctions", "no_connect": "no-connect markers"}[kind]
        outcome.report = {
            "deleted": listed, "count": len(listed),
            "dangling_after": {k: v for k, v in new_dangling.items()},
            "dangling_removed": removed_extra,
            "dangling_before_untouched": preexisting,
            "dangling_note": ("dangling wires and junctions the delete made were removed; labels are never removed" if remove_dangling
                              else "report only: nothing is removed besides the markers" if kind == "no_connect"
                              else f"report only: pass remove_dangling true to remove dangling wires and junctions left by deleting {plural}"),
        }
        return outcome

    result = run(path, root_sch, mutate, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)
    if result.get("ok") and dry_run:
        result["would_delete"] = result.pop("deleted")
    if result.get("ok") and not detail:
        _short_echo(result, ("would_delete" if dry_run else "deleted", "", None),
                    ("dangling_removed", "by_kind", lambda items: Counter(i["kind"] for i in items)))
    return result


# --------------------------------------------------------------------------- moves


def _snap(value: float, grid: float) -> float:
    return _r(round(value / grid) * grid)


def is_mm(value: Any) -> bool:
    """A real number of mm: not a bool, finite, and within MAX_MM of the origin."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and abs(value) <= MAX_MM


def _check_move_args(snap: Any, grid: Any, move_wires: Any) -> None:
    if not isinstance(snap, bool) or not isinstance(move_wires, bool):
        raise SheetAuthoringError("invalid_spec", "snap and move_wires must be true or false")
    if not is_mm(grid) or grid <= 0:
        raise SheetAuthoringError("invalid_spec", f"grid must be a positive, finite number of mm (at most {MAX_MM:g}), got {grid!r}")


# A working call of move_labels, run by a test (issue 267); the registered description quotes it.
MOVE_LABELS_EXAMPLE = '[{"texts": ["VCC"], "offset": [0, 2.54], "angle": 180, "justify": "right bottom"}]'


def _raw_justify(node: SExp) -> list[str]:
    return [str(a.value) for e in node.find_children("effects") for j in _kids(e, "justify") for a in j.children]


def _check_label_justify(items: list[tuple[SExp, str]]) -> None:
    """Self-check (issue 267): the raw (justify ..) of every moved label that asked for one holds exactly the asked words.
    It reads the in-memory nodes just written, not a re-parse; the reload of the serialised file is checked by the write layer after it."""
    wrong = [f"{_uuid(n)}: expected {want!r}, found {' '.join(_raw_justify(n))!r}" for n, want in items if " ".join(_raw_justify(n)) != want]
    if wrong:
        raise SheetAuthoringError("write_not_verified", "check label_justify: " + "; ".join(wrong[:10]) + "; nothing was written",
                                  check="label_justify", problems=wrong[:MAX_LISTED])


def _move_hint(kind: str) -> str:
    if kind != "label":
        return ""
    return ("; a label move holds selector keys (texts, uuids, pattern, region, kind), exactly one of 'to' or 'offset' and optionally 'angle' and "
            f"'justify' (an item with only angle or justify turns the label in place); example: {MOVE_LABELS_EXAMPLE}")


def _plan_moves(kind: str, moves: Any, sheet: Sheet, snap: bool, grid: float) -> list[tuple[SExp, float, float, dict]]:
    """Per node: the node, its delta and a record of what was asked and snapped."""
    if not isinstance(moves, list) or not moves:
        raise SheetAuthoringError("invalid_spec", "moves must be a non-empty list of {selector keys..., to | offset}")
    planned: list[tuple[SExp, float, float, dict]] = []
    seen: set[int] = set()
    for i, move in enumerate(moves):
        if not isinstance(move, dict):
            raise SheetAuthoringError("invalid_spec", f"moves[{i}] must be an object")
        spec = dict(move)
        to, offset, angle = spec.pop("to", None), spec.pop("offset", None), spec.pop("angle", None)
        justify = spec.pop("justify", None) if kind == "label" else None
        turn_only = kind == "label" and (angle is not None or justify is not None) and to is None and offset is None
        if (to is None) == (offset is None) and not turn_only:
            raise SheetAuthoringError("invalid_spec", f"moves[{i}] needs exactly one of 'to' (absolute [x, y]) or 'offset' (relative [dx, dy]){_move_hint(kind)}"
                                      f"{spec_check.hint(spec, _SELECTOR_KEYS[kind] | _MOVE_ONLY_KEYS[kind])}")
        if not spec or set(spec) - _SELECTOR_KEYS[kind]:  # the same words as above, not select()'s "selectors[0]" (issue 267 review)
            raise SheetAuthoringError("invalid_spec", f"moves[{i}] must hold selector keys from {sorted(_SELECTOR_KEYS[kind])} and no other key "
                                      f"(unknown: {sorted(map(str, set(spec) - _SELECTOR_KEYS[kind]))}), got {move!r}{spec_check.hint(spec, _SELECTOR_KEYS[kind] | _MOVE_ONLY_KEYS[kind])}; it also needs exactly one of 'to' or 'offset'{_move_hint(kind)}")
        if angle is not None and (kind != "label" or isinstance(angle, bool) or not isinstance(angle, (int, float)) or angle not in (0, 90, 180, 270)):
            raise SheetAuthoringError("invalid_spec", f"moves[{i}].angle is for labels only and must be 0, 90, 180 or 270")
        for name, val in (("to", to), ("offset", offset)):
            if val is not None and not (isinstance(val, (list, tuple)) and len(val) == 2 and all(is_mm(v) for v in val)):
                raise SheetAuthoringError("invalid_spec", f"moves[{i}].{name} must be [x, y] in mm (finite, within {MAX_MM:g}), got {val!r}")
        nodes = select(sheet, kind, [spec])
        if to is not None and len(nodes) != 1:
            raise SheetAuthoringError("invalid_spec", f"moves[{i}]: 'to' needs a selector that picks exactly one {kind}, it picked {len(nodes)}; use 'offset'")
        for node in nodes:
            if id(node) in seen:
                raise SheetAuthoringError("invalid_spec", f"moves[{i}] picks a {kind} that an earlier move already moves ({_uuid(node)})")
            seen.add(id(node))
            x, y, _a = _at(node)
            if to is None and offset is None:
                # an angle-only item (checked above: a label with an angle): the label turns where it is, never snapped
                want = got = (x, y)
            else:
                want = (float(to[0]), float(to[1])) if to is not None else (x + float(offset[0]), y + float(offset[1]))
                got = (_snap(want[0], grid), _snap(want[1], grid)) if snap else (_r(want[0]), _r(want[1]))
            record = {"asked": _round_pt(*want), "snapped": [_r(got[0]), _r(got[1])] if snap and not _same(want, got) else None}
            if angle is not None:
                record["angle"] = int(angle)
            if justify is not None:
                record["justify"] = " ".join(_justify_words(justify, f"moves[{i}]", clears=False))
                if not record["justify"]:
                    raise SheetAuthoringError("invalid_spec", f"moves[{i}].justify must hold at least one word")
            planned.append((node, got[0] - x, got[1] - y, record))
    return planned


def _run_points(sheet: Sheet) -> list[tuple[tuple[float, float], str]]:
    """Every place something other than a wire body connects, with its owner: ``""`` for a pin, no-connect marker, junction
    or sheet pin, the wire's uuid for a wire end. Labels are left out: KiCad connects a label on the middle of a wire, and the
    netlist comparison reports that only when the label changes a net's pins or name (``connectivity_changed``); a label that only
    joins a wire of the same net is not reported."""
    pts: list[tuple[tuple[float, float], str]] = []
    for sym in sheet.symbols:
        pts += [((p["x"], p["y"]), "") for p in pin_positions(sheet.root, sym)]
    for node in (*sheet.no_connects, *sheet.junctions):
        pts.append((_at(node)[:2], ""))
    for node in sheet.sheets:
        pts += [(_at(pin)[:2], "") for pin in _kids(node, "pin")]
    for wire in sheet.wires:
        ends = _wire_ends(wire)
        pts += [(ends[0], _uuid(wire)), (ends[-1], _uuid(wire))]
    return pts


def _run_crossings(sheet: Sheet) -> dict[tuple[str, tuple[float, float]], str]:
    """``(wire uuid, point) -> owner`` for every point that lies on a wire's run without being one of its ends. kicad-cli
    does not connect a pin or a wire end to the middle of a wire, so such a point is a drawing that looks connected and is
    not, and the netlist comparison cannot see it (issue 529; the same test as ``sheet_orient._crossings``, over every wire)."""
    found: dict[tuple[str, tuple[float, float]], str] = {}
    points = _run_points(sheet)
    for wire in sheet.wires:
        ends = _wire_ends(wire)
        a, b = ends[0], ends[-1]
        for point, owner in points:
            if owner == _uuid(wire) or _same(point, a) or _same(point, b):
                continue
            if _segment_contains(a, b, point):
                found[(_uuid(wire), _key(*point))] = owner
    return found


def _fresh_crossings(before: dict, after: dict, sheet: Sheet, stubs: set[str]) -> list[tuple[str, tuple[float, float]]]:
    """The crossings the move created. One kind is excused: a stub drawn from an old pin position to the moved pin lies on
    its own old wire when the move runs along that wire (a straight stub of the same net: both wires share the old pin end).
    Two stubs never excuse each other: two moved items that shared a point could leave one's pin on the other's stub (issue 531)."""
    by_uuid = {_uuid(w): _wire_ends(w) for w in sheet.wires}

    def joined(u: str, v: str) -> bool:
        return u != v and (u in stubs) != (v in stubs) and any(_same(p, q) for p in (by_uuid[u][0], by_uuid[u][-1]) for q in (by_uuid[v][0], by_uuid[v][-1]))

    fresh = []
    for (wire, point), owner in after.items():
        if (wire, point) in before:
            continue
        others = [owner] if owner else [u for u in stubs if _same(point, by_uuid[u][0]) or _same(point, by_uuid[u][-1])]
        if any(joined(wire, o) for o in others):
            continue
        fresh.append((wire, point))
    return sorted(fresh)


WIRE_MODES = ("drag", "elbow", "stub")


def move(kind: str, path: str, moves: list[dict], root_sch: str | None, *, move_wires: bool, snap: bool, grid: float,
         allow_connectivity_change: bool, dry_run: bool, wire_mode: str = "drag") -> dict[str, Any]:
    """Move symbols or labels (``kind`` "symbol" or "label")."""
    return move_pipeline(kind, lambda sheet: (_plan_moves(kind, moves, sheet, snap, float(grid)), {}), path, root_sch,
                         move_wires=move_wires, snap=snap, grid=grid,
                         allow_connectivity_change=allow_connectivity_change, dry_run=dry_run, wire_mode=wire_mode)


def move_pipeline(kind: str, planner, path: str, root_sch: str | None, *, move_wires: bool, snap: bool, grid: float,
                  allow_connectivity_change: bool, dry_run: bool, wire_mode: str = "drag") -> dict[str, Any]:
    """The move machinery shared by ``move`` and the align and distribute tools (issue 90):
    ``planner(sheet)`` returns ``(planned, extra_report)`` where ``planned`` is the list of
    ``(node, dx, dy, record)`` of ``_plan_moves``; everything after that (drag of wire ends,
    junctions, labels and no-connect markers, property texts, staged check, netlist comparison,
    write layer) is the move's."""

    def mutate(sheet: Sheet, root: SExp) -> Outcome:
        _check_move_args(snap, grid, move_wires)
        if wire_mode not in WIRE_MODES or (wire_mode != "drag" and (kind != "symbol" or not move_wires)):
            raise SheetAuthoringError("invalid_spec", f"wire_mode must be one of {list(WIRE_MODES)}; elbow and stub are for symbols and need move_wires true, got {wire_mode!r}")
        planned, extra = planner(sheet)
        outcome = Outcome(dangling_before=dangling(sheet), no_change=not planned)
        crossings_before = _run_crossings(sheet)
        follow = move_wires and wire_mode != "stub"  # stub leaves every wire end where it is (issue 531)
        anchors: dict[tuple[float, float], tuple[float, float]] = {}
        listed = []
        label_justify: list[tuple[SExp, str]] = []
        pins_before: list[tuple[SExp, list[dict]]] = []
        for node, dx, dy, record in planned:
            x, y, a = _at(node)
            moved_pins_before: list[dict] = pin_positions(root, node) if kind == "symbol" else []
            pins_before.append((node, moved_pins_before))
            entry: dict[str, Any] = {"uuid": _uuid(node), "from": _round_pt(x, y), "to": _round_pt(x + dx, y + dy), **record}
            if kind == "symbol":
                entry["reference"] = _ref(node)
            else:
                entry["text"] = node.get_string(0)
            outcome.changed.add(_uuid(node))
            anchor_list = [(p["x"], p["y"]) for p in moved_pins_before] if kind == "symbol" else [(x, y)]
            for point in anchor_list:
                key = _key(*point)
                if follow and key in anchors and not (abs(anchors[key][0] - dx) <= TOL and abs(anchors[key][1] - dy) <= TOL):
                    raise SheetAuthoringError(
                        "ambiguous_drag", f"two moved items sit at {list(point)} and move differently, so the wire ends there cannot follow both; "
                        "move them in separate calls or with move_wires false")
                anchors[key] = (dx, dy)
            if abs(dx) > TOL / 10 or abs(dy) > TOL / 10:
                _set_at(node, x + dx, y + dy)
            if "angle" in record:
                write_layer.set_number(node.find_children("at")[0], 2, record["angle"])
            if "justify" in record:
                _set_justify(node, record["justify"].split())
                label_justify.append((node, record["justify"]))
            if kind == "symbol":
                for prop in _kids(node, "property"):
                    px, py, _pa = _at(prop)
                    _set_at(prop, px + dx, py + dy)
                entry["pins"] = pin_positions(root, node)
            listed.append(entry)
        _check_label_justify(label_justify)
        followed: dict[str, list] = {"wires": [], "junctions": [], "labels": [], "no_connects": []}
        slanted = []
        elbows: list[dict] = []
        stubs: list[dict] = []
        if wire_mode == "stub":
            from boardproof import pin_wiring

            # the wiring stays where it is; a wire from each old pin position to the moved pin joins the two (issue 269)
            attached = [*(e for w in sheet.wires for e in (_wire_ends(w)[0], _wire_ends(w)[-1])), *(_at(n)[:2] for n in (*sheet.junctions, *sheet.labels))]
            for node, old_pins in pins_before:
                new_pins = {p["number"]: p for p in pin_positions(root, node)}
                for old in old_pins:
                    new = new_pins[old["number"]]
                    a_pt, b_pt = (old["x"], old["y"]), (new["x"], new["y"])
                    if _same(a_pt, b_pt) or not any(_same(a_pt, pt) for pt in attached):
                        continue
                    if abs(a_pt[0] - b_pt[0]) > TOL and abs(a_pt[1] - b_pt[1]) > TOL:
                        raise SheetAuthoringError("invalid_spec", f"wire_mode stub needs the move of pin {old['number']} of {_ref(node)} to run along one axis, "
                                                  f"it goes from {_round_pt(*a_pt)} to {_round_pt(*b_pt)}; move in x or in y, or use wire_mode elbow")
                    wire = pin_wiring.wire_node(a_pt, b_pt)
                    root.children.append(wire)
                    outcome.added.add(_uuid(wire))
                    stubs.append({"reference": _ref(node), "pin": old["number"], "from": _round_pt(*a_pt), "to": _round_pt(*b_pt), "uuid": _uuid(wire)})
        if follow and anchors:
            def delta_at(px: float, py: float):
                return anchors.get(_key(px, py))

            moved_ids = {_uuid(n) for n, *_ in planned}
            for wire in sheet.wires:
                ends = _wire_ends(wire)
                new_ends = list(ends)
                for idx in (0, len(ends) - 1):
                    d = delta_at(*ends[idx])
                    if d is not None and (abs(d[0]) > TOL / 10 or abs(d[1]) > TOL / 10):
                        new_ends[idx] = (ends[idx][0] + d[0], ends[idx][1] + d[1])
                changed_idx = [i for i in (0, len(ends) - 1) if new_ends[i] != ends[i]]
                if (wire_mode == "elbow" and len(ends) == 2 and len(changed_idx) == 1 and _diagonal(new_ends)
                        and not _diagonal(ends)):
                    # a right-angle jog instead of a slant: the leg at the fixed end keeps its direction (issue 269)
                    m = changed_idx[0]
                    fixed = ends[1 - m]
                    corner = (fixed[0], new_ends[m][1]) if abs(ends[0][0] - ends[1][0]) <= TOL else (new_ends[m][0], fixed[1])
                    from boardproof import pin_wiring

                    jog = pin_wiring.wire_node(corner, new_ends[m])
                    root.children.append(jog)
                    outcome.added.add(_uuid(jog))
                    elbows.append({"wire": _uuid(wire), "corner": _round_pt(*corner), "added": _uuid(jog)})
                    new_ends[m] = corner
                if new_ends != ends:
                    outcome.changed.add(_uuid(wire))
                    for idx in (0, len(ends) - 1):
                        if new_ends[idx] != ends[idx]:
                            _set_wire_end(wire, idx, *new_ends[idx])
                    rec = {"uuid": _uuid(wire), "was": [_round_pt(*e) for e in ends], "now": [_round_pt(*e) for e in new_ends]}
                    followed["wires"].append(rec)
                    if _diagonal(new_ends):
                        slanted.append(_uuid(wire))
            for group, nodes in (("junctions", sheet.junctions), ("labels", sheet.labels), ("no_connects", sheet.no_connects)):
                for node in nodes:
                    if _uuid(node) in moved_ids:
                        continue
                    x, y, _a = _at(node)
                    d = delta_at(x, y)
                    if d is not None and (abs(d[0]) > TOL / 10 or abs(d[1]) > TOL / 10):
                        _set_at(node, x + d[0], y + d[1])
                        outcome.changed.add(_uuid(node))
                        followed[group].append({"uuid": _uuid(node), "was": _round_pt(x, y), "now": _round_pt(x + d[0], y + d[1])})
        after_sheet = Sheet(root)
        fresh = _fresh_crossings(crossings_before, _run_crossings(after_sheet), after_sheet, {s["uuid"] for s in stubs})
        if fresh:
            raise SheetAuthoringError(
                "drag_crosses_connection", f"the move would leave {len(fresh)} wire(s) over a pin, no-connect marker, junction, sheet pin or wire end that is not theirs, "
                f"or a pin on the body of a wire (first: wire {fresh[0][0]} over {_round_pt(*fresh[0][1])}); kicad-cli does not connect a pin or a wire end to the middle "
                "of a wire, so the drawing could look connected where it is not, or draw wires over each other; nothing was written. Move to a free spot, move the other item first, "
                "or use another wire_mode.",
                crossings=[{"wire": u, "point": _round_pt(*p)} for u, p in fresh[:MAX_LISTED]])
        outcome.report = {
            "moved": listed, "count": len(listed),
            "grid": float(grid) if snap else None,
            "snapped": [e["uuid"] for e in listed if e.get("snapped")],
            "move_wires": move_wires, "wire_mode": wire_mode, "followed": followed, "slanted": slanted, "elbows": elbows, "stubs": stubs,
            "move_wires_note": ("wire ends, junctions, labels and no-connect markers that sat exactly on a moved pin (or on a moved label) moved with it"
                                if move_wires else "move_wires is false: nothing attached was moved; wires that ended on a moved pin now end where the pin was"),
            **extra,
        }
        return outcome

    result = run(path, root_sch, mutate, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)
    if result.get("ok") and dry_run:
        result["would_move"] = result.pop("moved")
    return result


# --------------------------------------------------------------------------- property texts

_OPPOSITE_SIDE = ("left", "right", "top", "bottom")
_JUSTIFY_WORDS = ("left", "right", "top", "bottom", "mirror")


def _justify_words(value: Any, where: str, *, clears: bool = True) -> list[str]:
    """``clears``: whether '' is meaningful to the caller (property texts: it removes the justify; labels refuse it)."""
    if not isinstance(value, str):
        raise SheetAuthoringError("invalid_spec", f"{where}.justify must be a string such as 'left bottom'" + (" ('' clears it)" if clears else ""))
    words = value.split()
    if any(w not in _JUSTIFY_WORDS for w in words) or len(set(words)) != len(words):
        raise SheetAuthoringError("invalid_spec", f"{where}.justify words must be drawn once each from {list(_JUSTIFY_WORDS)}, got {value!r}")
    if "left" in words and "right" in words or "top" in words and "bottom" in words:
        raise SheetAuthoringError("invalid_spec", f"{where}.justify holds two opposite words: {value!r}")
    order = {"left": 0, "right": 0, "top": 1, "bottom": 1, "mirror": 2}
    return sorted(words, key=lambda w: order[w])


def _property_justify_words(value: Any, where: str) -> list[str]:
    """Property texts only: "center" names an axis that has no word (KiCad stores centre as no word), at most once per axis not otherwise named."""
    if isinstance(value, str):
        tokens = value.split()
        centres = tokens.count("center")
        named = (any(w in ("left", "right") for w in tokens), any(w in ("top", "bottom") for w in tokens))
        if centres > named.count(False):
            raise SheetAuthoringError("invalid_spec", f"{where}.justify: 'center' stands for an axis with no other word, once per axis; got {value!r}")
        value = " ".join(w for w in tokens if w != "center")
    return _justify_words(value, where)


def _set_size(prop: SExp, size: float) -> None:
    """Set both numbers of the ``(font (size h w))`` of a property's effects."""
    effects = prop.find_children("effects")[0]
    font = _kids(effects, "font")
    node = _kids(font[0], "size")[0] if font and _kids(font[0], "size") else None
    if node is None:
        raise SheetAuthoringError("write_not_verified", "a property text has no (font (size ..)) to set; nothing was written")
    write_layer.set_number(node, 0, size)
    write_layer.set_number(node, 1, size)


def _set_justify(prop: SExp, words: list[str]) -> None:
    """Replace the ``(justify ..)`` of a property's effects with ``words`` (already ordered; none removes it)."""
    effects = prop.find_children("effects")[0]
    _remove(effects, _kids(effects, "justify"))
    if words:
        font = [k for k, c in enumerate(effects.children) if not c.is_atom and c.name == "font"]
        effects.children.insert((font[0] + 1) if font else 0, SExp.list("justify", *(write_layer.symbol(w) for w in words)))


# The default result of set_property_positions lists at most this many property entries (issue 193).
PROPERTY_SAMPLE = 20


def _property_outcome(outcome: Outcome, listed: list[dict], detail: bool, extra: dict[str, Any]) -> Outcome:
    refs = sorted({e["reference"] for e in listed})
    shown = listed if detail else [{k: v for k, v in e.items() if k not in ("symbol_at", "pins")} for e in listed[:PROPERTY_SAMPLE]]
    outcome.report = {"updated": shown, "count": len(listed), "symbols": len({e["uuid"] for e in listed}), "changed_references": refs,
                      "truncated": len(shown) < len(listed), "detail": detail,
                      "note": ("fields_autoplaced is removed from each edited symbol; "
                               + ("each entry carries the symbol's at and its pins" if detail else
                                  f"the list holds the first {PROPERTY_SAMPLE} entries without the symbol's at and pins; "
                                  "detail=true lists every entry with them")), **extra}
    return outcome


def set_property_positions(
    path: str, items: list[dict] | None, root_sch: str | None, *, dry_run: bool, detail: bool = False, arrange: dict | None = None,
) -> dict[str, Any]:
    """Set position, angle and justification of symbol property texts.

    The default result is short (issue 193): counts, every changed reference and the first PROPERTY_SAMPLE
    entries without the symbol position and pins. ``detail`` returns every entry with both.
    """

    def mutate(sheet: Sheet, root: SExp) -> Outcome:
        if not isinstance(detail, bool):
            raise SheetAuthoringError("invalid_spec", f"detail must be true or false, got {detail!r}")
        if arrange is not None:
            if items is not None:
                raise SheetAuthoringError("invalid_spec", "give items or arrange, not both")
            from boardproof import sheet_property_arrange

            selector, gap = sheet_property_arrange.check_spec(arrange)
            outcome = Outcome(check_nets=False)
            listed, extra = sheet_property_arrange.arrange(sheet, root, selector, gap, outcome, detail)
            outcome.no_change = not listed
            return _property_outcome(outcome, listed, detail, extra)
        if not isinstance(items, list) or not items:
            raise SheetAuthoringError("invalid_spec", "items must be a non-empty list of {selector keys..., properties: {...}} (or give arrange)")
        outcome = Outcome(check_nets=False)
        listed, seen = [], set()
        for i, item in enumerate(items):
            if unknown := spec_check.unknown(item, _SELECTOR_KEYS["symbol"] | {"properties"}):
                raise SheetAuthoringError("invalid_spec", f"items[{i}] has {unknown}")
            if not isinstance(item, dict) or not isinstance(item.get("properties"), dict) or not item["properties"]:
                raise SheetAuthoringError("invalid_spec", f"items[{i}] needs 'properties': {{name: {{offset|at, angle, justify}}}}")
            spec = {k: v for k, v in item.items() if k != "properties"}
            nodes = select(sheet, "symbol", [spec])
            for name, change in item["properties"].items():
                where = f"items[{i}].properties[{name!r}]"
                if not isinstance(change, dict) or not change or set(change) - set(_POSITION_KEYS):
                    raise SheetAuthoringError("invalid_spec", f"{where} must be an object with keys from {list(_POSITION_KEYS)}{spec_check.hint(change, _POSITION_KEYS)}")
                if "at" in change and "offset" in change:
                    raise SheetAuthoringError("invalid_spec", f"{where} takes 'at' (absolute) or 'offset' (from the symbol's origin), not both")
                for key in ("at", "offset"):
                    if key in change and not (isinstance(change[key], (list, tuple)) and len(change[key]) == 2 and all(
                            is_mm(v) for v in change[key])):
                        raise SheetAuthoringError("invalid_spec", f"{where}.{key} must be [x, y] in mm (finite, within {MAX_MM:g})")
                if "at" in change and len(nodes) != 1:
                    raise SheetAuthoringError("invalid_spec", f"{where}: 'at' needs a selector that picks one symbol node; use 'offset'")
                if "angle" in change and (isinstance(change["angle"], bool) or change["angle"] not in (0, 90, 180, 270)):
                    raise SheetAuthoringError("invalid_spec", f"{where}.angle must be 0, 90, 180 or 270")
                words = _property_justify_words(change["justify"], where) if "justify" in change else None
                if "as_drawn" in change and (not isinstance(change["as_drawn"], bool) or "justify" not in change):
                    raise SheetAuthoringError("invalid_spec", f"{where}.as_drawn must be true or false and goes with 'justify'")
                if "size" in change and not (is_mm(change["size"]) and 0.1 <= change["size"] <= 50.0):
                    raise SheetAuthoringError("invalid_spec", f"{where}.size must be a number of mm from 0.1 to 50, got {change['size']!r}")
                for node in nodes:
                    if (id(node), name) in seen:
                        raise SheetAuthoringError("invalid_spec", f"{where} is set twice for {_ref(node)}")
                    seen.add((id(node), name))
                    prop = _property(node, name)
                    if prop is None:
                        raise SheetAuthoringError(
                            "property_not_found", f"{_ref(node)} has no property {name!r} (it has {[p.get_string(0) for p in _kids(node, 'property')]}); nothing was written")
                    ox, oy, _a = _at(node)
                    _px, _py, pa = _at(prop)
                    if "at" in change:
                        _set_at(prop, float(change["at"][0]), float(change["at"][1]))
                    elif "offset" in change:
                        _set_at(prop, ox + float(change["offset"][0]), oy + float(change["offset"][1]))
                    if "angle" in change:
                        write_layer.set_number(prop.find_children("at")[0], 2, change["angle"])
                    stored = words  # per symbol: `words` is the asked list and must not change from one symbol to the next
                    if change.get("as_drawn") and words and any(w in _OPPOSITE_SIDE for w in words):
                        from boardproof import sheet_property_arrange as spa

                        upright = 90 if round(_at(node)[2]) % 180 == 90 else 0
                        if round(_at(prop)[2]) % 360 != upright:
                            raise SheetAuthoringError(
                                "invalid_spec", f"{where}: as_drawn is measured only for a text drawn upright; on {_ref(node)} that is angle {upright}, "
                                f"but its text is at angle {_at(prop)[2]:g} after this change (give 'angle': {upright} for it, in an item of its own "
                                "when the symbols of this item are turned differently, or leave 'angle' out so each text keeps its own); nothing was written")
                        stored = spa._flip(words, *spa._upright_flips(_at(node)[2], _mirror(node)))
                    if stored is not None:
                        _set_justify(prop, stored)
                    if "size" in change:
                        _set_size(prop, change["size"])
                    outcome.changed.add(_uuid(node))
                    for auto in _kids(node, "fields_autoplaced"):
                        _remove(node, [auto])  # the texts are no longer where KiCad's auto-placement put them
                    px, py, pa = _at(prop)
                    justify = [w for j in _kids(prop.find_children("effects")[0], "justify") for w in (a.value for a in j.children)]
                    listed.append({"reference": _ref(node), "uuid": _uuid(node), "property": name, "at": _round_pt(px, py), "angle": pa,
                                   "justify": " ".join(justify), **({"size": change["size"]} if "size" in change else {}), "symbol_at": _round_pt(ox, oy), "pins": pin_positions(root, node)})
        return _property_outcome(outcome, listed, detail, {})

    result = run(path, root_sch, mutate, allow_connectivity_change=False, dry_run=dry_run)
    if result.get("ok") and dry_run:
        result["would_update"] = result.pop("updated")
    return result


# --------------------------------------------------------------------------- set_text

TEXT_KINDS = {**LABEL_KINDS, "text": "text"}
_TEXT_ITEM_KEYS = {"uuid", "kind", "old_text", "point", "text"}


def _text_nodes(sheet: Sheet) -> list[SExp]:
    """The labels and the free text objects of a sheet, in file order."""
    return [c for c in sheet.root.children if not c.is_atom and c.name in (*LABEL_TAGS, "text")]


def _kind_of(node: SExp) -> str:
    return next(k for k, tag in TEXT_KINDS.items() if tag == node.name)


# KiCad sets no length limit (parser and text dialog); the cap counts all characters of a text, line breaks
# included: 1000 characters at the 0.1 mm minimum size is already about 100 mm, so more is a mistake
MAX_TEXT_LEN = 1000
# letters and symbols that draw nothing (Hangul fillers, the blank Braille pattern); not Cf, so named here
_BLANK_GLYPHS = frozenset("\u3164\u115f\u1160\u2800\uffa0")


def check_visible_text(text: str, where: str) -> None:
    """Refuse a text that draws nothing (empty_text) or is longer than MAX_TEXT_LEN (invalid_spec); add_text and set_text."""
    if not "".join(ch for ch in text if unicodedata.category(ch) != "Cf" and ch not in _BLANK_GLYPHS).strip():
        raise SheetAuthoringError("empty_text", f"{where}.text is empty or invisible (only whitespace, format characters such as "
                                  "U+200B and blank glyphs such as U+3164); a label or text object cannot be given no text; nothing was written")
    if len(text) > MAX_TEXT_LEN:
        raise SheetAuthoringError("invalid_spec", f"{where}.text has {len(text)} characters, more than {MAX_TEXT_LEN}; nothing was written")


def _check_text_items(items: Any) -> list[dict]:
    if not isinstance(items, list) or not items:
        raise SheetAuthoringError("invalid_spec", "items must be a non-empty list of {uuid | kind + old_text [+ point], text}")
    for i, item in enumerate(items):
        where = f"items[{i}]"
        if not isinstance(item, dict) or set(item) - _TEXT_ITEM_KEYS:
            raise SheetAuthoringError("invalid_spec", f"{where} must be an object with keys from {sorted(_TEXT_ITEM_KEYS)}, got {item!r}{spec_check.hint(item, _TEXT_ITEM_KEYS)}")
        if "text" not in item:
            raise SheetAuthoringError("invalid_spec", f"{where} needs 'text', the new text")
        if not isinstance(item["text"], str):
            raise SheetAuthoringError("invalid_spec", f"{where}.text must be a string, got {item['text']!r}")
        check_visible_text(item["text"], where)
        if "uuid" in item:
            if not (isinstance(item["uuid"], str) and item["uuid"]):
                raise SheetAuthoringError("invalid_spec", f"{where}.uuid must be a non-empty string")
        elif "kind" not in item or "old_text" not in item:
            raise SheetAuthoringError("invalid_spec", f"{where} needs 'uuid' or both 'kind' and 'old_text' (and 'point' when several match)")
        if "kind" in item and not (isinstance(item["kind"], str) and item["kind"] in TEXT_KINDS):
            raise SheetAuthoringError("invalid_spec", f"{where}.kind must be one of {sorted(TEXT_KINDS)}")
        if "old_text" in item and not (isinstance(item["old_text"], str) and item["old_text"]):
            raise SheetAuthoringError("invalid_spec", f"{where}.old_text must be a non-empty string")
        if "point" in item and not (isinstance(item["point"], (list, tuple)) and len(item["point"]) == 2 and all(
                is_mm(v) for v in item["point"])):
            raise SheetAuthoringError("invalid_spec", f"{where}.point must be [x, y] in mm (finite, within {MAX_MM:g})")
    return items


def _resolve_text_items(sheet: Sheet, items: list[dict]) -> list[SExp]:
    """One node per item: by uuid, or by kind, current text and (when several match) point."""
    nodes = _text_nodes(sheet)
    picked: list[SExp] = []
    missing: list[str] = []
    for i, item in enumerate(items):
        if "uuid" in item:
            found = [n for n in nodes if _uuid(n) == item["uuid"] and ("kind" not in item or _kind_of(n) == item["kind"])
                     and ("old_text" not in item or n.get_string(0) == item["old_text"])]
        else:
            found = [n for n in nodes if _kind_of(n) == item["kind"] and n.get_string(0) == item["old_text"]]
        if "point" in item:
            px, py = float(item["point"][0]), float(item["point"][1])
            found = [n for n in found if _same(_at(n)[:2], (px, py))]
        if not found:
            asked = {k: v for k, v in item.items() if k != "text"}
            missing.append(f"items[{i}] {asked!r}")
            continue
        if len(found) > 1:
            raise SheetAuthoringError(
                "ambiguous", f"items[{i}] matches {len(found)} objects; add 'point' or use 'uuid'; nothing was written",
                candidates=[{"uuid": _uuid(n), "kind": _kind_of(n), "text": n.get_string(0), "at": _round_pt(*_at(n)[:2])} for n in found[:MAX_LISTED]])
        if any(found[0] is p for p in picked):
            raise SheetAuthoringError("invalid_spec", f"items[{i}] picks an object an earlier item already picked ({_uuid(found[0])})")
        picked.append(found[0])
    if missing:
        raise SheetAuthoringError("not_found", f"not found on this sheet: {', '.join(missing)}; nothing was written", not_found=missing)
    return picked


def _pin_mismatch_warnings(path: Path, root_sch: str | None, renames: list[tuple[str, str]], new_root: SExp) -> list[dict]:
    """For each renamed hierarchical label, the sheet pins of the parent sheet symbols that point at
    this file and still carry the old name: the call leaves them alone, so pin and label now disagree."""
    tree, standalone = _tree_for(path, root_sch)
    if standalone:
        return []
    labels_now = {c.get_string(0) for c in _kids(new_root, "hierarchical_label")}
    out: list[dict] = []
    for parent in tree.files:
        if parent.resolve() == path.resolve():
            continue
        for sheet in sheet_tree.parsed_sheet(tree, parent).find_children("sheet"):
            rel = sheet_tree.sheet_file_property(sheet)[0]
            if not rel or (parent.parent / rel).resolve() != path.resolve():
                continue
            pins = {p.get_string(0) for p in sheet.find_children("pin")}
            for old, new in renames:
                if old in pins and old not in labels_now and new not in pins:
                    out.append({"code": "pin_name_mismatch", "parent_sheet": tree.rel(parent),
                                "sheet_name": sheet_tree.sheet_name_property(sheet), "pin": old, "label": new,
                                "note": "the sheet pin keeps its old name and was not changed; rename it (remove_sheet_pins, then add_sheet_pins) "
                                        "or ERC reports the pin and the label as unmatched"})
    return out


def set_text(path: str, items: list[dict], root_sch: str | None, *, allow_connectivity_change: bool, dry_run: bool) -> dict[str, Any]:
    """Change the text of existing labels (local, global, hierarchical) and free text objects."""

    def mutate(sheet: Sheet, root: SExp) -> Outcome:
        specs = _check_text_items(items)
        nodes = _resolve_text_items(sheet, specs)
        outcome = Outcome(check_nets=False)
        listed, renames, hier_renames, whitespace = [], [], [], []
        for i, (item, node) in enumerate(zip(specs, nodes, strict=True)):
            if node.name in LABEL_TAGS:
                if sheet_authoring.has_label_break(item["text"]):
                    raise SheetAuthoringError(
                        "invalid_spec", f"items[{i}].text holds a control character, line break, tab, line separator, DEL or Unicode format character; a label is one line "
                        "without them (only a free text object may hold them); nothing was written")
                # an unchanged padded label warns too: a caller restating it learns it is not the trimmed net
                if item["text"] != item["text"].strip():
                    whitespace.append({"code": "label_whitespace", "uuid": _uuid(node), "text": item["text"],
                                       "note": "a label with a leading or trailing space is a different net from the trimmed name"})
        for item, node in zip(specs, nodes, strict=True):
            old, new = node.get_string(0), item["text"]
            x, y, _a = _at(node)
            entry = {"uuid": _uuid(node), "kind": _kind_of(node), "from": old, "to": new, "at": _round_pt(x, y)}
            if old == new:
                entry["unchanged"] = True
            else:
                try:
                    write_layer.set_string(node, 0, new)
                except write_layer.InvalidStringError as exc:
                    raise SheetAuthoringError("invalid_spec", f"text {new!r} cannot be written: {exc}") from exc
                outcome.changed.add(_uuid(node))
                if node.name in LABEL_TAGS:
                    renames.append({"type": "label_renamed", "kind": entry["kind"], "uuid": _uuid(node), "from": old, "to": new})
                    if node.name == "hierarchical_label":
                        hier_renames.append((old, new))
            listed.append(entry)
        outcome.no_change = not outcome.changed
        outcome.report = {"changed": listed, "count": len(listed), "unchanged": sum(1 for e in listed if e.get("unchanged"))}
        if renames:
            outcome.check_nets = True

            def compare(before, after, removed):
                # A renamed label always counts: the netlist shows a rename only on a net that has pins.
                return compare_nets(before, after, removed) + renames

            outcome.compare = compare
        warnings = list(whitespace)
        if hier_renames:
            warnings += _pin_mismatch_warnings(Path(path), root_sch, hier_renames, root)
        if warnings:
            outcome.report["warnings"] = warnings
        return outcome

    result = run(path, root_sch, mutate, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)
    if result.get("ok") and dry_run:
        result["would_change"] = result.pop("changed")
    return result


# --------------------------------------------------------------------------- replace_symbols (issue 112)

_NO_NUMBER = ("", "~")
_REPLACE_KEYS = {"reference", "uuid", "lib_id", "pin_map", "library_fields"}


def _placed(sheet: Sheet) -> list[SExp]:
    return [s for s in sheet.symbols if s.find_children("lib_id")]


def _lib_name_of(symbol: SExp) -> str:
    lib = symbol.find_children("lib_name")
    if lib:
        return lib[0].get_string(0) or ""
    return symbol.find_children("lib_id")[0].get_string(0) or ""


def _unit_of(symbol: SExp) -> int:
    return (symbol.find_children("unit")[0].get_int(0) if symbol.find_children("unit") else 1) or 1


def _library_units(entry: SExp) -> set[int]:
    """The unit numbers a library symbol draws (from its ``<name>_<unit>_<style>`` children; 0 is shared)."""
    units: set[int] = set()
    for sub in _kids(entry, "symbol"):
        parts = (sub.get_string(0) or "").rsplit("_", 2)
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            units.add(int(parts[1]))
    return units


def _require_unit_block_names(entry: SExp, lib_id: str) -> None:
    """KiCad 10 loads a library symbol only when each drawing block is named ``<symbol name>_<unit>_<style>`` (unit 0 =
    shared by all units): measured, a block named otherwise (``Name_A``, ``Name_1``, another symbol's prefix) makes
    kicad-cli refuse the library and every sheet that embeds it. Say so instead of the generic parse failure."""
    base = (entry.get_string(0) or lib_id).split(":", 1)[-1]
    bad = [n for n in (sub.get_string(0) or "" for sub in _kids(entry, "symbol"))
           if not (n.startswith(base + "_") and len(n.rsplit("_", 2)) == 3 and n[len(base) + 1:].count("_") == 1
                   and all(part.isdigit() for part in n[len(base) + 1:].split("_")))]
    if bad:
        raise SheetAuthoringError.unwritten(
            "unit_block_name_invalid",
            f"{lib_id} has drawing block(s) named {bad} but KiCad needs each to be named '{base}_<unit>_<style>' "
            f"(for example '{base}_1_1'; unit 0 is shared by all units)",
            lib_id=lib_id)


def _hint(sheet_path: Path, lib_id: str) -> str:
    from boardproof import symbol_libs

    hint = symbol_libs.embedded_hint(sheet_path, [lib_id])
    return f".{hint}" if hint else ""


def _load_library_entry(sheet_path: Path, lib_id: str, embed_in: SExp | None = None, left_out: dict[str, list[str]] | None = None) -> list[SExp]:
    """The embeddable ``(symbol "Lib:Name" ...)`` node of ``lib_id`` read from its library file (the
    project's tables first, then KiCad's own folder), the same source ``add_symbols`` seeds from.
    A symbol that extends another is flattened (issue 607); a caller that embeds it gives the sheet's root as ``embed_in``:
    the copy then holds only what the sheet's file version knows (``symbol_version.fit``), and that of a symbol that extends another is
    proven to read in that sheet as KiCad reads the library symbol; else it is refused. So is that of a symbol which KiCad may read
    otherwise there than in its older library (``symbol_libs.needs_proof``).
    ``left_out`` receives the private fields the copy lacks."""
    from kicad_tools.schematic.models.symbol import SymbolDef

    from boardproof import symbol_libs

    resolution = symbol_libs.resolve_symbol_libraries(sheet_path, [lib_id])
    if resolution.problems:
        raise SheetAuthoringError.unwritten("lib_unresolved", f"cannot resolve {lib_id!r}: {resolution.reason}", lib_id=lib_id)
    nick = lib_id.split(":", 1)[0]
    folders = [resolution.files[nick].parent] if nick in resolution.files else symbol_libs.kicad_symbol_dirs()
    last: Exception | None = None
    for folder in folders:
        try:
            definition = SymbolDef.from_library(lib_id, lib_paths=[folder])
            derived = symbol_libs.extends_another(definition)
        except SheetAuthoringError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported as a refusal naming the library
            last = exc
            continue
        try:
            nodes = [] if derived else symbol_libs.embeddable_nodes(definition)
        except Exception as exc:  # noqa: BLE001 - reported as a refusal naming the library
            last = exc
            continue
        if derived:
            from boardproof import lib_refresh

            if embed_in is not None:
                return [lib_refresh.embeddable(sheet_path, [lib_id], _root_version(embed_in), left_out)[lib_id]]
            return [lib_refresh.flattened_text(write_layer.load(folder / f"{nick}.kicad_sym"), lib_id)]
        if nodes:
            for node in nodes:
                _require_unit_block_names(node, lib_id)
            if embed_in is not None and any(symbol_libs.needs_proof(node, folder / f"{nick}.kicad_sym", _root_version(embed_in)) for node in nodes):
                from boardproof import lib_refresh

                return [lib_refresh.embeddable(sheet_path, [lib_id], _root_version(embed_in), left_out)[lib_id]]
            if embed_in is not None:
                from boardproof import symbol_version

                if left_out is not None and (names := [n for node in nodes for n in symbol_version.private_fields_left_out(node, _root_version(embed_in))]):
                    left_out[lib_id] = names
                return [symbol_version.fit(node, _root_version(embed_in), lib_id) for node in nodes]
            return nodes
    raise SheetAuthoringError.unwritten("lib_unresolved", f"cannot read {lib_id!r} from its library: {last}", _hint(sheet_path, lib_id), lib_id=lib_id)


def _attached(sheet: Sheet, point: tuple[float, float], own: SExp) -> list[str]:
    """What sits exactly on ``point`` besides the pins of ``own``: wire ends, labels, junctions,
    no-connect markers, other symbols' pins and sheet pins. A wire that only runs over it joins nothing in KiCad 10."""
    found = []
    for wire in sheet.wires:
        ends = _wire_ends(wire)
        if ends and (_same(ends[0], point) or _same(ends[-1], point)):
            found.append(f"wire {_uuid(wire)}")
    for group, nodes in (("label", sheet.labels), ("junction", sheet.junctions), ("no_connect", sheet.no_connects)):
        for node in nodes:
            x, y, _a = _at(node)
            if _same((x, y), point):
                found.append(f"{group} {_uuid(node)}")
    for sym in sheet.symbols:
        if sym is own or not sym.find_children("lib_id"):
            continue
        for pin in pin_positions(sheet.root, sym):
            if _same((pin["x"], pin["y"]), point):
                found.append(f"pin {_ref(sym)}.{pin['number']}")
    for node in sheet.sheets:
        for pin in _kids(node, "pin"):
            x, y, _a = _at(pin)
            if _same((x, y), point):
                found.append(f"sheet pin {pin.get_string(0)}")
    return found


def _pair_pins(old: list[dict], new: list[dict], pin_map: dict[str, str], who: str) -> tuple[list[tuple[dict, dict]], list[dict]]:
    """Pair the old pins with the new ones: the explicit ``pin_map`` (old number -> new number) first,
    then the same pin number, then, for a pin that has no number, the same pin name. Returns the pairs
    and the old pins with no counterpart. Several old pins may name one new pin; ``_check_joined_pins`` decides on the nets."""
    old_numbers = {p["number"] for p in old}
    new_by_number: dict[str, dict] = {}
    for p in new:
        new_by_number.setdefault(p["number"], p)
    new_by_name: dict[str, dict] = {}
    for p in new:
        if p["number"] in _NO_NUMBER:
            new_by_name.setdefault(p["name"], p)
    bad_keys = sorted(k for k in pin_map if k not in old_numbers)
    if bad_keys:
        raise SheetAuthoringError("invalid_pin_map", f"{who}: pin_map names pins the old symbol does not have: {bad_keys} (it has {sorted(old_numbers)}); nothing was written")
    bad_values = sorted(v for v in pin_map.values() if v not in new_by_number)
    if bad_values:
        raise SheetAuthoringError("invalid_pin_map", f"{who}: pin_map names pins the new symbol does not have: {bad_values} (it has {sorted(new_by_number)}); nothing was written")
    pairs: list[tuple[dict, dict]] = []
    unmapped: list[dict] = []
    taken = set(pin_map.values())
    taken_ids: set[int] = set()
    for o in old:
        if o["number"] in pin_map:
            target = new_by_number[pin_map[o["number"]]]
        elif o["number"] not in _NO_NUMBER and o["number"] in new_by_number and o["number"] not in taken:
            target = new_by_number[o["number"]]
            taken.add(o["number"])
        elif o["number"] in _NO_NUMBER and o["name"] in new_by_name and id(new_by_name[o["name"]]) not in taken_ids:
            target = new_by_name[o["name"]]
            taken_ids.add(id(target))
        else:
            unmapped.append(o)
            continue
        pairs.append((o, target))
    return pairs, unmapped


_DROPPED = " (old symbol)"  # after the number of an old pin without a counterpart: it is no pin of the new symbol (issue 621)


def _bare(pin: str) -> str:
    """The project's number of a pin of a netlist: without the mark of a second pin with the same number (``tell_apart``)."""
    return re.sub(_PIN_MARK + r"\d+$", "", pin)


def netlist_numbers(number: str) -> list[str]:
    """The pin numbers under which kicad-cli's netlist lists a pin of the sheet: each number of a stack ``[1-3]``, else the number itself."""
    from boardproof.sheet_style import _pin_numbers

    return _pin_numbers(number)


def pin_nodes(ref: str, number: str) -> set[tuple[str, str]]:
    """The netlist nodes ``(reference, pin)`` of one pin of the sheet (``netlist_numbers``)."""
    return {(ref, n) for n in netlist_numbers(number)}


def pin_net(net_of: dict[tuple[str, str], str], ref: str, number: str) -> str | None:
    """The net of a pin of the sheet from ``net_of`` (node -> net). None when the netlist leaves out one of its nodes or has them on
    different nets, so nothing is proven about the pin."""
    nets = {net_of.get(node) for node in pin_nodes(ref, number)}
    return nets.pop() if len(nets) == 1 else None


def _nets_of_pin(told: Told, node: SExp, number: str) -> list[set[str]] | None:
    """The nets of a pin of a placed symbol before the change, one set per use of the sheet: every pin of that number, and
    every number of a stacked ``[1,2]``. None when the netlist does not show one of them, so its net cannot be told."""
    from boardproof.sheet_style import _pin_numbers

    refs, wanted = told.refs(node), set(_pin_numbers(number))
    out = []
    for ref in refs:
        seen = [(_bare(p), name) for name, nodes in told.nets[0].items() for r, p in nodes if r == ref and _bare(p) in wanted]
        if {p for p, _name in seen} != wanted:
            return None
        out.append({name for _p, name in seen})
    return out or None


def _one_net(nets: list[list[set[str]] | None]) -> bool:
    """Whether these pins (``_nets_of_pin`` each) are all on one net in every use of the sheet; an unknown net is no."""
    if any(n is None for n in nets):
        return False
    return all(len(set().union(*use)) == 1 for use in zip(*nets, strict=True))


def _check_joined_pins(sheet: Sheet, node: SExp, pairs: list[tuple[dict, dict]], who: str) -> None:
    """Several old pins that the map sends to one new pin must be on one net before the change (issue 621), else the swap
    would join their nets. No permission of a connectivity change lifts this."""
    groups: dict[str, list[str]] = {}
    for o, n in pairs:
        if o["number"] not in _NO_NUMBER:
            groups.setdefault(n["number"], []).append(o["number"])
    for target, numbers in groups.items():
        if len(numbers) < 2 or set(numbers) == {target}:  # a number drawn twice that stays as it is: the netlists compare it
            continue
        told = sheet.told_before()  # refuses (connectivity_unverifiable) when the netlist cannot tell the pins apart
        nets = {number: _nets_of_pin(told, node, number) for number in dict.fromkeys(numbers)}
        if _one_net(list(nets.values())):
            continue
        shown = ", ".join(f"{number} ({'net cannot be told' if found is None else ', '.join(sorted(set().union(*found)))})" for number, found in nets.items())
        raise SheetAuthoringError(
            "invalid_pin_map", told.show(f"{who}: pin_map sends several old pins to the new pin {target}, but the netlist does not show them on one net: "
                                         f"{shown}; nothing was written"))


def _other_unit_numbers(entry: SExp, unit: int, drawn: list[dict]) -> set[str]:
    """The pin numbers that a library symbol draws only in units other than ``unit``; ``drawn`` are the pins of the placed unit."""
    from boardproof.sheet_style import _pin_numbers

    out: set[str] = set()
    for sub in _kids(entry, "symbol"):
        parts = (sub.get_string(0) or "").rsplit("_", 2)
        if len(parts) == 3 and parts[1].isdigit() and int(parts[1]) not in (0, unit):
            out.update(n for pin in _kids(sub, "pin") for number in pin.find_children("number") for n in _pin_numbers(number.get_string(0) or ""))
    return out - {n for p in drawn for n in _pin_numbers(p["number"])}


def _drawn_elsewhere(numbers: set[str], points: list[tuple[float, float]], pairs: list[tuple[dict, dict]], new: list[dict],
                     other_units: set[str]) -> list[tuple[str, dict | None]]:
    """The pins of the new symbol with one of ``numbers`` that no old pin goes to and that lie on none of ``points``, and
    (with None) the numbers that only another unit draws: they do not get their net from a pin joined with another."""
    from boardproof.sheet_style import _pin_numbers

    targets = {id(n) for _o, n in pairs}
    return [(number, p) for p in new if id(p) not in targets and not any(_same((p["x"], p["y"]), point) for point in points)
            for number in _pin_numbers(p["number"]) if number in numbers] + [(number, None) for number in sorted(numbers & other_units)]


def _not_joined(pairs: list[tuple[dict, dict]], absorbed: list[tuple[dict, dict, dict]], new: list[dict], other_units: set[str]) -> list[tuple[str, dict | None]]:
    """``_drawn_elsewhere`` for every new pin that several old numbers go to (named by the map, written ``[1,2]`` or
    absorbed): the comparison takes them all for that one pin, so it cannot see that such a number is still drawn apart (issue 621)."""
    from boardproof.sheet_style import _pin_numbers

    joined: dict[int, tuple[dict, set[str]]] = {}
    for o, n in [*pairs, *((o, n) for o, _m, n in absorbed)]:
        if o["number"] not in _NO_NUMBER:
            joined.setdefault(id(n), (n, set()))[1].update(_pin_numbers(o["number"]))
    return [hit for n, numbers in joined.values() if len(numbers) > 1
            for hit in _drawn_elsewhere(numbers, [(n["x"], n["y"])], pairs, new, other_units)]


def _absorb(sheet: Sheet, node: SExp, pairs: list[tuple[dict, dict]], unmapped: list[dict], new: list[dict],
            other_units: set[str]) -> tuple[list[tuple[dict, dict, dict]], list[dict]]:
    """The old pins without a counterpart that lie on the same point and the same net as a paired pin: they go where that pin
    goes (issue 621). Returns ``(pin, paired pin, new pin)`` for each and the pins that are left; an unknown net absorbs nothing.
    A pin whose number the new symbol still has is absorbed only when every new pin of that number is the counterpart of an old
    pin or lies on the same point: on another point, or in another unit (``other_units``), it would not get its net from the stack."""
    from boardproof.sheet_style import _pin_numbers

    absorbed: list[tuple[dict, dict, dict]] = []
    left: list[dict] = []
    told: Told | None = None
    asked = False
    for o in unmapped:
        partners = [] if o["number"] in _NO_NUMBER or _drawn_elsewhere(set(_pin_numbers(o["number"])), [(o["x"], o["y"])], pairs, new, other_units) else [
            (m, n) for m, n in pairs if m["number"] not in _NO_NUMBER and n["number"] not in _NO_NUMBER and _same((m["x"], m["y"]), (o["x"], o["y"]))]
        if partners and not asked:
            asked = True
            try:
                told = sheet.told_before()
            except SheetAuthoringError as exc:
                if exc.code != "connectivity_unverifiable":
                    raise
        hit = next(((m, n) for m, n in partners if _one_net([_nets_of_pin(told, node, o["number"]), _nets_of_pin(told, node, m["number"])])), None) if told else None
        if hit:
            absorbed.append((o, *hit))
        else:
            left.append(o)
    return absorbed, left


def _new_numbers(pairs: list[tuple[dict, dict]], absorbed: list[tuple[dict, dict, dict]], left: list[dict],
                 new: list[dict]) -> dict[str, str | None]:
    """Old pin number -> its number in the netlist after the change, for the comparison: None for a pin without a
    counterpart, which must never be taken for the new pin of its number (issue 621). A pin that keeps its number is not
    listed, nor is a pin without a number, nor one that ``new`` draws on the same point in the other notation (``[1,2]`` for 1 and 2) for no other old pin."""
    from boardproof.sheet_style import _pin_numbers

    out: dict[str, str | None] = {}
    targets = {id(n) for _o, n in pairs}
    free = [(p, _pin_numbers(p["number"])) for p in new if id(p) not in targets]
    for o in left:
        out.update((number, None) for number in _pin_numbers(o["number"])
                   if not any(number in numbers and _same((o["x"], o["y"]), (p["x"], p["y"])) for p, numbers in free))
    kept: set[str] = set()
    for o, n in pairs:
        old, new = _pin_numbers(o["number"]), _pin_numbers(n["number"])
        if old == new:
            kept.update(old)
        else:
            out.update(dict.fromkeys(old, new[0]))
    for number in kept:
        out.pop(number, None)
    for o, _m, n in absorbed:
        out.update(dict.fromkeys(_pin_numbers(o["number"]), _pin_numbers(n["number"])[0]))
    for number in _NO_NUMBER:
        out.pop(number, None)
    return out


def _footprint_pad_numbers(resolver: Any, footprint: str) -> tuple[set[str] | None, str]:
    """The numbers of the copper pads of the library footprint, from its raw ``(pad ...)`` tokens; ``(None, why)`` when the
    footprint cannot be resolved or read. Unnumbered and ``np_thru_hole`` pads can carry no net and are left out."""
    from boardproof import footprint_proof, part_adoption, pin_pad_check

    try:
        file = resolver.resolve(footprint)
        root = write_layer.load(file)
        if root.name not in ("footprint", "module"):
            return None, f"{file.name} is not a footprint file"
        numbers = {part_adoption._pad_number_and_type(p)[0] for p in root.find_children("pad") if pin_pad_check._is_copper(p)}
    except footprint_proof.Unproven as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001 - an unreadable footprint is reported as unknown, never as fine
        return None, f"footprint {footprint!r} cannot be read: {type(exc).__name__}: {exc}"
    return numbers - {""}, ""


def _pad_checks(sheet: Sheet, path: str, root_sch: str | None, uids: list[str], components: list[dict],
                before: dict[str, frozenset], after: dict[str, frozenset]) -> dict[str, list[dict]]:
    """Per replaced symbol (by uuid) and sheet use: the footprint pads that get no net from the new symbol (issue 516).

    Pins are those of kicad-cli's netlist of the staged project, the footprint is the one that netlist carries, the pads
    are those of the library footprint. ``status`` is ``ok``, ``pads_without_net``, ``unknown`` (with ``reason``) or
    ``not_applicable`` (the netlist leaves the symbol out on purpose)."""
    from boardproof import footprint_proof, pin_pad_check

    records = _instance_records(sheet, path)
    every = _records_of_project(sheet.tree)
    resolver: Any = None
    out: dict[str, list[dict]] = {}
    for uid in uids:
        unproven = unreadable_instance_problem(uid, records)
        if unproven:
            out[uid] = [{"uuid": uid, "reference": None, "status": "unknown", "footprint": None, "reason": unproven}]
            continue
        out[uid] = []
        for record in records[uid]:
            ref = record["ref"]
            check: dict[str, Any] = {"uuid": uid, "reference": ref, "status": "unknown", "footprint": None}
            out[uid].append(check)
            if ref.startswith("#") or record.get("on_board") == "no":
                check.update(status="not_applicable", reason="a power symbol or a symbol excluded from the board is not in KiCad's netlist")
                continue
            if sum(r["ref"] == ref for r in every) != 1:
                check["reason"] = (f"the reference {ref!r} is on more than one placed symbol of the project (other units or a duplicate), "
                                   "so the netlist does not tell which pins and footprint are this symbol's")
                continue
            if ref.endswith("?"):  # the netlist lists the component, but its pins are dropped on reading (nets_from)
                check["reason"] = f"the reference {ref!r} is not annotated, so its pins cannot be told from the netlist (run fix_annotation first)"
                continue
            comps = [c for c in components if c["ref"] == ref]
            if len(comps) != 1:
                check["reason"] = f"kicad-cli's netlist has {len(comps)} components {ref!r}, expected one"
                continue
            footprint = comps[0]["fields"].get("Footprint", "")
            check["footprint"] = footprint
            if not footprint:
                check["reason"] = "no footprint is assigned to the symbol, so there are no pads to compare"
                continue
            if sheet.standalone:
                check["reason"] = "no project holds this sheet, so its project library table cannot be told"
                continue
            try:
                given = [str(p) for p in (path, root_sch) if p]
                resolver = resolver or footprint_proof.ProvenResolver(sheet.tree.project_dir, given)
            except Exception as exc:  # noqa: BLE001 - without the version or configuration folder nothing is proven
                check["reason"] = f"the library tables cannot be located: {type(exc).__name__}: {exc}"
                continue
            pads, reason = _footprint_pad_numbers(resolver, footprint)
            if pads is None:
                check["reason"] = reason
                continue
            now = {pin for nodes in after.values() for r, pin in nodes if r == ref}
            had = {pin: name for name, nodes in before.items() if not name.startswith("unconnected-(") for r, pin in nodes if r == ref}
            missing = sorted(pads - now, key=pin_pad_check._order)
            if not missing:
                check["status"] = "ok"
                continue
            lost = [{"pad": n, "net": had[n]} for n in missing if n in had]
            check.update(status="pads_without_net", pads_without_pin=missing[:MAX_LISTED], pads_without_pin_count=len(missing),
                         pads_losing_net=lost[:MAX_LISTED], pads_losing_net_count=len(lost))
    return out


def _renumber(nets: dict[str, frozenset], renames: dict[tuple, tuple]) -> dict[str, frozenset]:
    """The old netlist with each replaced symbol's paired pins under their new numbers (issue 337), so a pure
    renumbering compares equal; only the ``(reference, old pin)`` nodes named in ``renames`` change."""
    return {name: frozenset(renames.get(n, n) for n in nodes) for name, nodes in nets.items()}


def _check_replace_specs(replacements: Any) -> list[dict]:
    if not isinstance(replacements, list) or not replacements:
        raise SheetAuthoringError("invalid_spec", "replacements must be a non-empty list of {reference | uuid, lib_id, pin_map?} objects")
    for i, spec in enumerate(replacements):
        if not isinstance(spec, dict):
            raise SheetAuthoringError("invalid_spec", f"replacements[{i}] must be an object")
        if unknown := spec_check.unknown(spec, _REPLACE_KEYS):
            raise SheetAuthoringError("invalid_spec", f"replacements[{i}] has {unknown}")
        if ("reference" in spec) == ("uuid" in spec):
            raise SheetAuthoringError("invalid_spec", f"replacements[{i}] needs exactly one of reference and uuid")
        for key in ("reference", "uuid", "lib_id"):
            if key in spec and not (isinstance(spec[key], str) and spec[key]):
                raise SheetAuthoringError("invalid_spec", f"replacements[{i}].{key} must be a non-empty string")
        if "lib_id" not in spec or ":" not in spec["lib_id"]:
            raise SheetAuthoringError("invalid_spec", f"replacements[{i}].lib_id must be of the form Library:Symbol")
        pm = spec.get("pin_map", {})
        if not isinstance(pm, dict) or not all(isinstance(k, str) and isinstance(v, str) and k and v for k, v in pm.items()):
            raise SheetAuthoringError("invalid_spec", f"replacements[{i}].pin_map must map old pin numbers to new pin numbers (strings)")
        if not isinstance(spec.get("library_fields", False), bool):
            raise SheetAuthoringError("invalid_spec", f"replacements[{i}].library_fields must be true or false")
    return replacements


def _uses(sheet: Sheet, name: str) -> list[str]:
    return [_ref(s) for s in _placed(sheet) if _lib_name_of(s) == name]


def _swap_symbol_library(node: SExp, lib_id: str, new_numbers: list[str], pin_uuids: dict[str, str]) -> None:
    """The only change to the placed symbol: its ``lib_id`` (and ``lib_name``, which would keep naming the old
    entry), and its ``(pin "n" (uuid ..))`` list, which follows the new library symbol's pins."""
    import uuid as _uuidlib

    write_layer.set_string(node.find_children("lib_id")[0], 0, lib_id)
    for stale in node.find_children("lib_name"):
        _remove(node, [stale])
    old_pins = _kids(node, "pin")
    if old_pins:
        anchor = node.children.index(old_pins[0])
    elif node.find_children("instances"):
        anchor = node.children.index(node.find_children("instances")[0])
    else:
        anchor = len(node.children)
    _remove(node, old_pins)
    fresh = [SExp.list("pin", write_layer.string(n), SExp.list("uuid", write_layer.string(pin_uuids.get(n) or str(_uuidlib.uuid4())))) for n in new_numbers]
    node.children[anchor:anchor] = fresh


def _swap_check(node: SExp, before: list[str], lib_id: str, who: str) -> None:
    """Self-check: every child of the placed symbol except ``lib_id``, ``lib_name`` and the pin list is byte-equal to before."""
    now = [write_layer.serialise(c, compact=True) for c in node.children if c.is_atom or c.name not in ("lib_id", "lib_name", "pin")]
    if now != before or node.find_children("lib_id")[0].get_string(0) != lib_id:
        raise SheetAuthoringError(
            "write_not_verified", f"check symbol_children_unchanged: {who}: the replaced symbol differs from the original beyond lib_id, lib_name and pins; nothing was written",
            check="symbol_children_unchanged", subject=who)


def replace_symbols(path: str, replacements: Any, root_sch: str | None, *, allow_connectivity_change: bool, dry_run: bool,
                    detail: bool = True) -> dict[str, Any]:
    """Replace placed symbols by another ``lib_id`` in place (issue 112): same uuid, reference, position, rotation,
    mirror, unit, properties and instance data; the embedded library symbol is added (or reused) and the old one
    dropped when no other symbol uses it. Wires are never dragged."""
    from boardproof import symbol_libs

    own_refs: set[str] = set()  # every reference a replaced part has, for the cut of the connectivity changes
    moved_pins: set[str] = set()  # pins that did not stay with the rest of their net: never cut

    def mutate(sheet: Sheet, root: SExp) -> Outcome:
        if not isinstance(detail, bool):
            raise SheetAuthoringError("invalid_spec", "detail must be true or false")
        specs = _check_replace_specs(replacements)
        placed = _placed(sheet)
        table = next(iter(_kids(root, "lib_symbols")), None)
        if table is None:
            raise SheetAuthoringError("invalid_spec", "the sheet has no lib_symbols table")
        chosen: list[tuple[SExp, dict]] = []
        seen: set[str] = set()
        for i, spec in enumerate(specs):
            if "uuid" in spec:
                hits = [s for s in placed if _uuid(s) == spec["uuid"]]
            else:
                hits = [s for s in placed if _ref(s) == spec["reference"]]
            label = spec.get("uuid") or spec.get("reference")
            if not hits:
                raise SheetAuthoringError("not_found", f"replacements[{i}]: no placed symbol on this sheet matches {label!r}; nothing was written", not_found=[label])
            if len(hits) > 1:
                raise SheetAuthoringError("ambiguous_reference", f"replacements[{i}]: {label!r} matches {len(hits)} placed symbols; select one by uuid; nothing was written")
            node = hits[0]
            if _uuid(node) in seen:
                raise SheetAuthoringError("invalid_spec", f"replacements[{i}]: {_ref(node)} ({_uuid(node)}) is picked twice")
            seen.add(_uuid(node))
            others = [s for s in placed if s is not node and _ref(s) == _ref(node) and _unit_of(s) != _unit_of(node)]
            if others:
                raise SheetAuthoringError(
                    "multi_unit_symbol", f"{_ref(node)} has other units placed on this sheet (units {sorted(_unit_of(s) for s in others)}); "
                    "replace_symbols changes one placed unit per symbol, so a multi-unit part would be left half replaced; nothing was written")
            chosen.append((node, spec))

        outcome = Outcome()
        report: list[dict] = []
        extras: list[dict] = []
        unmapped_wired: list[dict] = []
        old_names: list[str] = []
        taken_expected: list[dict] = []
        renames: list[tuple[SExp, dict[str, str | None]]] = []  # (symbol, ``_new_numbers``), applied to the old netlist only
        added: dict[str, str] = {}  # lib_id -> "added" | "reused"
        left_out: dict[str, list[str]] = {}
        for node, spec in chosen:
            ref, uid, lib_id = _ref(node), _uuid(node), spec["lib_id"]
            who = f"{ref} ({uid})"
            old_lib_id = node.find_children("lib_id")[0].get_string(0)
            if lib_id == old_lib_id and _lib_name_of(node) == lib_id:  # with a lib_name it uses a copy of another name (issue 581)
                raise SheetAuthoringError(
                    "same_lib_id", f"{who} already uses {lib_id}; nothing was written. To bring the sheet's copy of it up to date with the library "
                    f"call refresh_lib_symbols with lib_ids [{lib_id!r}].")
            old_pins = pin_positions(root, node, with_type=True)
            old_name = _lib_name_of(node)
            if lib_id not in added:
                if (copy_in_sheet := next((e for e in _kids(table, "symbol") if e.get_string(0) == lib_id), None)) is not None:
                    symbol_libs.require_whole_copy(copy_in_sheet, lib_id)
                    added[lib_id] = "reused"
                else:
                    for entry in _load_library_entry(Path(path), lib_id, embed_in=root, left_out=left_out):
                        table.children.append(entry)
                        outcome.lib_added.add(entry.get_string(0) or lib_id)
                    added[lib_id] = "added"
            entry = next((e for e in _kids(table, "symbol") if e.get_string(0) == lib_id), None)
            if entry is None:
                raise SheetAuthoringError("lib_unresolved", f"the library file of {lib_id!r} has no symbol of that name; nothing was written", lib_id=lib_id)
            unit = _unit_of(node)
            real_units = _library_units(entry) - {0}  # a unit-less symbol keeps its pins in unit 0 and is placed as unit 1
            if unit not in real_units and not (unit == 1 and not real_units):
                raise SheetAuthoringError("unit_missing", f"{who} is unit {unit} but {lib_id} has units {sorted(_library_units(entry) - {0})}; nothing was written")
            snapshot = [write_layer.serialise(c, compact=True) for c in node.children if c.is_atom or c.name not in ("lib_id", "lib_name", "pin")]
            old_pin_uuids = {p.get_string(0): _uuid(p) for p in _kids(node, "pin")}
            # swap first with no pin list, then read the new pin points with the maths get_symbol_pins uses
            _swap_symbol_library(node, lib_id, [], {})
            new_pins = pin_positions(root, node, with_type=True)
            pairs, unmapped = _pair_pins(old_pins, new_pins, spec.get("pin_map", {}), who)
            _check_joined_pins(sheet, node, pairs, who)
            other_units = _other_unit_numbers(entry, unit, new_pins)
            absorbed, unmapped = _absorb(sheet, node, pairs, unmapped, new_pins, other_units)
            extras += [{"type": "pin_not_joined", "reference": ref, "pin": number, "at": [p["x"], p["y"]] if p else None,
                        "note": "the old pin of this number goes to another new pin, and the new pin of this number "
                                + ("lies on another point" if p else "is in another unit")}
                       for number, p in _not_joined(pairs, absorbed, new_pins, other_units)]
            keep_uuid = {n["number"]: old_pin_uuids[o["number"]] for o, n in reversed(pairs) if old_pin_uuids.get(o["number"])}  # the first of several
            renames.append((node, _new_numbers(pairs, absorbed, unmapped, new_pins)))
            _swap_symbol_library(node, lib_id, [p["number"] for p in new_pins], keep_uuid)
            _swap_check(node, snapshot, lib_id, who)
            outcome.changed.add(uid)
            fields_taken: dict[str, str] = {}
            if spec.get("library_fields"):  # issue 162: adopt every field of the new library symbol (never Reference or Value)
                before = _field_values(node)
                fields_taken = take_library_fields(node, entry, keep_filled=True)
                taken_expected.append({"uuid": uid, "set": dict(fields_taken), "remove": [],
                                       "keep": {n: v for n, v in before.items() if n not in fields_taken}})

            fields_kept = {n: v for n, (v, _private) in _field_values(node).items() if n not in fields_taken and v.strip() not in ("", "~")}
            for o in unmapped:
                found = _attached(sheet, (o["x"], o["y"]), node)
                if found:
                    unmapped_wired.append({"reference": ref, "pin": o["number"], "name": o["name"], "at": [o["x"], o["y"]], "attached": found[:5]})
            pair_report = []
            for o, n in pairs:
                found = _attached(sheet, (o["x"], o["y"]), node)
                moved = not _same((o["x"], o["y"]), (n["x"], n["y"]))
                pair_report.append({"old_pin": o["number"], "new_pin": n["number"], "name": n["name"], "was": [o["x"], o["y"]], "now": [n["x"], n["y"]],
                                    "wired": bool(found), "moved": moved})
                if found and moved:
                    extras.append({"type": "pin_moved", "reference": ref, "old_pin": o["number"], "new_pin": n["number"],
                                   "was": [o["x"], o["y"]], "now": [n["x"], n["y"]], "attached": found[:5],
                                   "note": "the wires stay where they are; the new pin is not on them"})
            paired_new = {n["number"] for _o, n in pairs}
            for n in new_pins:
                if n["number"] in paired_new:
                    continue
                found = _attached(sheet, (n["x"], n["y"]), node)
                if found:
                    extras.append({"type": "new_pin_attached", "reference": ref, "pin": n["number"], "at": [n["x"], n["y"]], "attached": found[:5]})
            if old_name not in old_names:
                old_names.append(old_name)
            x, y, rot = _at(node)
            report.append({
                "reference": ref, "uuid": uid, "old_lib_id": old_lib_id, "lib_id": lib_id, "library_symbol": added[lib_id],
                "at": _round_pt(x, y), "rotation": rot, "mirror": _mirror(node), "unit": unit,
                "pin_map": pair_report, "library_fields_taken": fields_taken, "fields_kept": fields_kept,
                "absorbed_old_pins": [{"pin": o["number"], "name": o["name"], "with": m["number"], "new_pin": n["number"]} for o, m, n in absorbed],
                "unmapped_old_pins": [{"pin": o["number"], "name": o["name"], "at": [o["x"], o["y"]]} for o in unmapped],
                "pins": new_pins,
            })
        if unmapped_wired and not allow_connectivity_change:
            raise SheetAuthoringError(
                "pin_unmapped", f"{len(unmapped_wired)} wired pin(s) of the old symbol have no counterpart on the new one "
                f"(first: {unmapped_wired[0]['reference']}.{unmapped_wired[0]['pin']}); give a pin_map, or repeat with "
                "allow_connectivity_change true if dropping them is meant; nothing was written", unmapped=unmapped_wired[:MAX_LISTED])
        dropped, kept = [], []
        for name in old_names:
            if name in added:
                continue
            entry = next((e for e in _kids(table, "symbol") if e.get_string(0) == name), None)
            if entry is None:
                continue
            users = _uses(sheet, name)
            if users:
                kept.append({"library_symbol": name, "still_used_by": users[:MAX_LISTED]})
            else:
                _remove(table, [entry])
                outcome.lib_removed.add(name)
                dropped.append(name)
        warnings: list[dict] = []
        outcome.report = {
            "replaced": report, "count": len(report), "dropped_library_symbols": dropped, "kept_library_symbols": kept,
            "unmapped_wired_pins": unmapped_wired, "warnings": warnings, **({"private_fields_left_out": left_out} if left_out else {}),
            "note": "uuid, reference, position, rotation, mirror, unit, instance data and every property not in library_fields_taken are unchanged; "
                    "wires are not moved, so a wired pin whose counterpart lies elsewhere is reported as connectivity_changed; fields_kept lists the filled "
                    "fields that still hold the text of the old part (Value and order numbers too): change them with set_properties"}

        def compare(before: dict[str, frozenset], after: dict[str, frozenset], removed: set[str]) -> list[dict]:
            by_ref = {ref: new for node, new in renames for ref in (sheet.told.refs(node) if sheet.told else [])}
            own_refs.update(by_ref, sheet.told.show(sorted(by_ref)) if sheet.told else ())
            numbers = {(ref, pin): (ref, pin + _DROPPED if by_ref[ref][_bare(pin)] is None else by_ref[ref][_bare(pin)])
                       for nodes in before.values() for ref, pin in nodes if _bare(pin) in by_ref.get(ref, {})}
            renumbered = _renumber(before, numbers)
            outcome.judge_before = renumbered
            moved = _moved_pins(renumbered, after)
            moved_pins.update(moved, sheet.told.show(sorted(moved)) if sheet.told else ())
            return [*extras, *compare_nets(renumbered, after, removed)]

        outcome.compare = compare
        follows = None
        if taken_expected:  # the netlist must carry the adopted fields (issue 162, the check of set_properties)
            follows = _netlist_follows(taken_expected, _instance_records(sheet, path), _root_version(root))
        components: list[dict] = []

        def read_components(found: list[dict]) -> None:
            if follows:
                follows(found)
            components.extend(found)

        def pads(before: dict[str, frozenset], after: dict[str, frozenset]) -> None:  # issue 516
            checks = _pad_checks(sheet, path, root_sch, [e["uuid"] for e in report], components, before, after)
            for entry in report:
                entry["pad_check"] = checks[entry["uuid"]]
                warnings.extend(c for c in entry["pad_check"] if c["status"] in ("pads_without_net", "unknown"))

        outcome.post_netlist, outcome.post_check = read_components, pads
        return outcome

    result = run(path, root_sch, mutate, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)
    if result.get("ok") and dry_run:
        result["would_replace"] = result.pop("replaced")
    if detail is False:
        rows = result.get("would_replace" if dry_run else "replaced", [])
        own_refs.update(row["reference"] for row in rows)
        _short_replace(result, "would_replace" if dry_run else "replaced", own_refs, moved_pins)
    return result


def _moved_pins(before: dict[str, frozenset], after: dict[str, frozenset]) -> set[str]:
    """The pins of ``before`` that left their net: those on no net afterwards, and of a split net every pin whose net has
    another name afterwards (all of them when no part keeps the name). A net renamed as a whole has lost no pin."""
    where = {node: name for name, nodes in after.items() for node in nodes}
    moved: set[str] = set()
    for name, nodes in before.items():
        parts: dict[str | None, list] = {}
        for node in nodes:
            parts.setdefault(where.get(node), []).append(node)
        lost = parts.pop(None, [])
        if len(parts) > 1:
            lost += [node for now, part in parts.items() if now != name for node in part]
        moved.update(f"{r}.{p}" for r, p in lost)
    return moved


def _short_replace(result: dict[str, Any], key: str, own_refs: set[str], moved_pins: set[str] = frozenset()) -> None:
    """The short answer of ``replace_symbols`` (issue 608), made on the finished answer. A connectivity change keeps its type,
    net names, the pins of the replaced parts and every pin that left its net; the other pins, which stayed together, are
    counted. An ``orphaned`` change is never cut: its pin is the one that lost its net."""
    cut: list[str] = []
    others = 0
    for change in result.get("connectivity", {}).get("changes", {}).get("items", []):
        pins = change.get("pins", [])
        if change.get("type") == "orphaned":
            continue
        kept = [p for p in pins if p in moved_pins or any(p.startswith(f"{ref}.") for ref in own_refs)]
        if len(kept) < len(pins):
            change["pins"], change["other_pins_count"] = kept, len(pins) - len(kept)
            others += len(pins) - len(kept)
    if others:
        cut.append(f"{others} pins of other parts that stayed together are counted (other_pins_count)")
    if key in result:
        for row in result[key]:
            row["pins_count"] = len(row.pop("pins"))
            row["library_fields_taken"] = sorted(row["library_fields_taken"])
            row.update(output_detail.listing("pin_map", row["pin_map"], False))
        total = len(result[key])
        cut.append("pins per part are counted and library_fields_taken holds the names only")
        result.update(output_detail.listing(key, result[key], False))
        if total > output_detail.LIMIT:
            cut.append(f"{key} ({output_detail.LIMIT} of {total} listed)")
    if cut:
        result["detail_note"] = f"Cut: {'; '.join(cut)}. " + (
            "This call has written, so its full answer cannot be listed afterwards: pass detail=true with the call itself, or "
            "call with dry_run true and detail=true before it." if result.get("written") else "Pass detail=true for everything.")


# --------------------------------------------------------------------------- set_properties (issue 120)

_PROPERTY_ITEM_KEYS = {"reference", "uuid", "set", "remove"}
_UNREMOVABLE = ("Reference", "Value", "uuid")


def _property_name(name: Any, where: str) -> str:
    if not isinstance(name, str) or not name or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        raise SheetAuthoringError("invalid_spec", f"{where}: a property name must be a non-empty string without control characters, got {name!r}")
    if name != name.strip():
        raise SheetAuthoringError(
            "invalid_spec", f"{where}: a property name must not start or end with white space (ERC reports field_name_whitespace), got {name!r}")
    return name


def _property_value(spec: Any, where: str) -> tuple[str, bool | None]:
    """``(value, hidden or None)`` of one ``set`` entry: a string, or ``{value, hidden?}``."""
    hidden = None
    if isinstance(spec, dict):
        if "value" not in spec or set(spec) - {"value", "hidden"}:
            raise SheetAuthoringError("invalid_spec", f"{where} must be a string or an object with 'value' and optionally 'hidden', got {spec!r}{spec_check.hint(spec, ('value', 'hidden'))}")
        value = spec["value"]
        if "hidden" in spec:
            hidden = spec["hidden"]
            if not isinstance(hidden, bool):
                raise SheetAuthoringError("invalid_spec", f"{where}.hidden must be true or false, got {hidden!r}")
    else:
        value = spec
    if not isinstance(value, str):
        raise SheetAuthoringError("invalid_spec", f"{where}: a property value must be a string (numbers are not converted), got {value!r}")
    try:
        write_layer.check_text(value)
    except write_layer.InvalidStringError as exc:
        raise SheetAuthoringError("invalid_spec", f"{where}: {exc}") from exc
    return value, hidden


def _reference_hidden_only(spec: Any, where: str) -> bool:
    """The ``hidden`` flag of a ``set`` entry for the Reference (issue 202): exactly ``{"hidden": true|false}``. The text
    of the Reference stays with fix_annotation, so any value (a string, or a ``value`` key) is ``reference_not_settable``."""
    if isinstance(spec, str) or (isinstance(spec, dict) and "value" in spec):
        raise SheetAuthoringError(
            "reference_not_settable",
            f"{where}: the Reference text cannot be set here (fix_annotation owns references); only its visibility, "
            f"as {{\"hidden\": true|false}}; nothing was written")
    if not isinstance(spec, dict) or set(spec) != {"hidden"} or not isinstance(spec["hidden"], bool):
        raise SheetAuthoringError("invalid_spec", f"{where} must be exactly {{\"hidden\": true|false}}, got {spec!r}{spec_check.hint(spec, ('hidden',))}")
    return spec["hidden"]


def _check_property_items(items: Any) -> list[dict]:
    """Validate every item before anything is selected; returns ``[{selector, set, remove}]``."""
    if not isinstance(items, list) or not items:
        raise SheetAuthoringError("invalid_spec", "items must be a non-empty list of {reference | uuid, set: {...}, remove: [...]}")
    checked = []
    for i, item in enumerate(items):
        where = f"items[{i}]"
        if not isinstance(item, dict) or set(item) - _PROPERTY_ITEM_KEYS:
            raise SheetAuthoringError("invalid_spec", f"{where} must be an object with keys from {sorted(_PROPERTY_ITEM_KEYS)}, got {item!r}{spec_check.hint(item, _PROPERTY_ITEM_KEYS)}")
        if ("reference" in item) == ("uuid" in item):
            raise SheetAuthoringError("invalid_spec", f"{where} needs exactly one of 'reference' and 'uuid'")
        key = "reference" if "reference" in item else "uuid"
        if not isinstance(item[key], str) or not item[key]:
            raise SheetAuthoringError("invalid_spec", f"{where}.{key} must be a non-empty string")
        sets: dict[str, tuple[str | None, bool | None]] = {}  # a value of None: the Reference, whose hidden state only is set
        if "set" in item:
            if not isinstance(item["set"], dict) or not item["set"]:
                raise SheetAuthoringError("invalid_spec", f"{where}.set must be a non-empty object {{property name: value | {{value, hidden}}}}")
            for name, spec in item["set"].items():
                name = _property_name(name, f"{where}.set")
                if name == "Reference":
                    sets[name] = (None, _reference_hidden_only(item["set"][name], f"{where}.set['Reference']"))
                    continue
                if name == "uuid":
                    raise SheetAuthoringError("invalid_spec", f"{where}.set: 'uuid' is the identity of the symbol, not a property")
                sets[name] = _property_value(spec, f"{where}.set[{name!r}]")
        removes: list[str] = []
        if "remove" in item:
            if not isinstance(item["remove"], list) or not item["remove"]:
                raise SheetAuthoringError("invalid_spec", f"{where}.remove must be a non-empty list of property names")
            for name in item["remove"]:
                name = _property_name(name, f"{where}.remove")
                if name in _UNREMOVABLE:
                    raise SheetAuthoringError(
                        "property_not_removable",
                        f"{where}: {name!r} cannot be removed" + ("; set a new value instead" if name == "Value" else "") + "; nothing was written")
                if name in sets:
                    raise SheetAuthoringError("invalid_spec", f"{where}: {name!r} is both set and removed")
                if name not in removes:
                    removes.append(name)
        if not sets and not removes:
            raise SheetAuthoringError("invalid_spec", f"{where} needs 'set' or 'remove'")
        selector = {"references" if key == "reference" else "uuids": [item[key]]}
        checked.append({"selector": selector, "set": sets, "remove": removes})
    return checked


def _hidden(prop: SExp) -> bool:
    """Whether a property is hidden, in either file form (see ``library_hidden``)."""
    return library_hidden(prop)


def _set_hidden(prop: SExp, hidden: bool) -> None:
    effects = prop.find_children("effects")
    if not effects:
        font = SExp.list("font", SExp.list("size", write_layer.number(1.27), write_layer.number(1.27)))
        prop.children.append(SExp.list("effects", font))
        effects = prop.find_children("effects")
    node = effects[0]
    _remove(node, _kids(node, "hide"))
    _remove(prop, _kids(prop, "hide"))  # the KiCad 10 form, a direct child of the property (issue 190)
    node.children[:] = [c for c in node.children if not (c.is_atom and c.value == "hide")]
    if hidden:
        node.children.append(SExp.list("hide", write_layer.symbol("yes")))


def library_hidden(prop: SExp) -> bool:
    """Whether a property is hidden. KiCad 10 writes ``(hide yes)`` as a direct child of the property (its stock
    libraries: every Description and ki_* field), KiCad 9 and older write it inside ``(effects ..)`` as ``(hide yes)``
    or a bare ``hide``; all three count (issue 190: the direct form was not read, so a hidden library field was
    copied as visible). Rule: a direct ``(hide ..)`` decides and effects is not looked at (a direct ``(hide no)`` reads as
    shown even if effects says hide; KiCad does not write such a file)."""
    for kid in prop.children:
        if not kid.is_atom and kid.name == "hide":
            return not kid.children or kid.children[0].value != "no"
    effects = prop.find_children("effects")
    if not effects:
        return False
    for kid in effects[0].children:
        if kid.is_atom:
            if kid.value == "hide":
                return True
        elif kid.name == "hide":
            return not kid.children or kid.children[0].value != "no"
    return False


# KiCad's parser reads these library properties into the symbol's keywords and footprint filters, not into fields, so a
# symbol placed in KiCad never carries them (issue 342; SCH_IO_KICAD_SEXPR_PARSER::parseProperty).
LIBRARY_ONLY_FIELDS = ("ki_keywords", "ki_fp_filters")


def library_fields(entry: SExp) -> list[tuple[str, str, bool, tuple[float, float]]]:
    """``(name, value, hidden, (x, y))`` of every property of an embedded library symbol except Reference, Value and the
    library-only ki_keywords and ki_fp_filters, in file order; ``(x, y)`` is the raw library ``(at)`` (Y up), (0, 0) when it has none."""
    out = []
    for p in _kids(entry, "property"):
        if p.get_string(0) in ("Reference", "Value", *LIBRARY_ONLY_FIELDS):
            continue
        at = p.find_children("at")
        pos = (at[0].get_float(0), at[0].get_float(1)) if at and len(at[0].children) >= 2 else (0.0, 0.0)
        out.append((p.get_string(0), p.get_string(1) or "", library_hidden(p), pos))
    return out


_PLACED_TEXTS = ("Reference", "Value")


def _library_text_place(root: SExp, node: SExp, name: str) -> tuple[float, float, float, list[str]] | None:
    """(x, y, angle, justify) of the field ``name`` of the placed symbol ``node`` as its embedded library symbol has it, the place
    turned and mirrored with the symbol; None when the library symbol has no such field or no place for it. KiCad does the same
    when it places a symbol (``SCH_SYMBOL::UpdateFields``; its later automatic field placement is not done here)."""
    lib = _lib_symbol(root, node)
    prop = _property(lib, name) if lib is not None else None
    found = prop.find_children("at") if prop is not None else []
    if not found or len(found[0].children) < 2:
        return None
    at = found[0]
    x, y, rotation = _at(node)
    dx, dy = place(at.get_float(0), at.get_float(1), rotation, _mirror(node))
    return _r(x + dx), _r(y + dy), (at.get_float(2) or 0.0) if len(at.children) > 2 else 0.0, _raw_justify(prop)


def place_library_texts(root: SExp, node: SExp) -> None:
    """Put the Reference and Value texts of a symbol just placed where its library symbol has them (issue 721); a text the library
    symbol does not place stays where it is."""
    for name in _PLACED_TEXTS:
        target, prop = _library_text_place(root, node, name), _property(node, name)
        if target is None or prop is None:
            continue
        at = prop.find_children("at")[0]
        for index, number in enumerate(target[:3]):
            write_layer.set_number(at, index, number)
        _set_justify(prop, target[3])


def library_text_faults(root: SExp, node: SExp) -> list[str]:
    """The texts of ``node`` that are not where ``place_library_texts`` puts them, one sentence each."""
    wrong = []
    for name in _PLACED_TEXTS:
        target, prop = _library_text_place(root, node, name), _property(node, name)
        if target is not None and prop is not None and (*_at(prop), _raw_justify(prop)) != target:
            wrong.append(f"the {name} text is at {_at(prop)} {_raw_justify(prop)}, not at {target[:3]} {target[3]} as in the library symbol")
    return wrong


def take_library_fields(node: SExp, entry: SExp, skip: frozenset[str] = frozenset(), keep_filled: bool = False) -> dict[str, str]:
    """Copy every library field (Footprint, Datasheet, Description, LCSC and any custom one) from the embedded library
    symbol ``entry`` into the placed symbol ``node`` as KiCad does when it places a symbol (issue 162): the value and
    the hidden state of the library field; a field the instance lacks is added, one it has is overwritten; names in
    ``skip`` are left alone; with ``keep_filled`` an empty or ``~`` library text does not replace a filled field of the instance (replace_symbols: an
    assigned Footprint survives a library that has none; a new symbol's placeholder fields are replaced as before); a field added is put at the library offset, rotated and mirrored like the symbol
    (its text angle stays 0, not measured); Reference and Value are never touched; ki_keywords and ki_fp_filters stay in the library
    symbol, as in KiCad (issue 342); a field the library lacks is neither added nor
    removed. Returns name -> value of the fields written."""
    done: dict[str, str] = {}
    _x, _y, rot = _at(node)
    for name, value, hidden, (lx, ly) in library_fields(entry):
        if name in skip:
            continue
        prop = _property(node, name)
        if prop is None:
            _new_property(node, name, value, hidden, place(lx, ly, rot, _mirror(node)))
        else:
            # "~" counts as empty: older sheet files read it as empty (_CAUSES["tilde"]), and standard libraries use it
            if keep_filled and value in ("", "~") and (prop.get_string(1) or "") not in ("", "~"):
                continue
            if (prop.get_string(1) or "") != value:
                write_layer.set_string(prop, 1, value)
            if _hidden(prop) != hidden:
                _set_hidden(prop, hidden)
        done[name] = value
    return done


def _new_property(symbol: SExp, name: str, value: str, hidden: bool, offset: tuple[float, float] = (0.0, 0.0)) -> SExp:
    """A property node at the own ``(at)`` of the symbol (plus ``offset`` on the sheet) with the usual font, after its last property."""
    x, y, _angle = _at(symbol)
    x, y = x + offset[0], y + offset[1]
    prop = SExp.list("property", write_layer.string(name), write_layer.string(value),
                     SExp.list("at", write_layer.number(_r(x)), write_layer.number(_r(y)), write_layer.number(0)),
                     SExp.list("effects", SExp.list("font", SExp.list("size", write_layer.number(1.27), write_layer.number(1.27)))))
    if hidden:
        _set_hidden(prop, True)
    last = max((k for k, c in enumerate(symbol.children) if not c.is_atom and c.name == "property"), default=len(symbol.children) - 1)
    symbol.children.insert(last + 1, prop)
    return prop


def _unit(node: SExp) -> int:
    found = node.find_children("unit")
    return int(found[0].get_float(0)) if found else 1


def _part_of(sheet: Sheet, nodes: list[SExp], by_uuid: bool, where: str) -> list[SExp]:
    """The symbols one item edits together: the units of one multi-unit part.

    KiCad reads the fields of a part from one unit's copy, so the copies must stay in step. Units are
    symbols with the same Reference text and lib_id and different unit numbers; lib_name is
    ignored, as KiCad's netlist has one component for units that differ only in it (vme-wren IC20, issue 183). Several symbols that are
    not units of one part (equal unit numbers, other lib_ids) are ``ambiguous_reference``."""
    if by_uuid:
        node = nodes[0]
        group = [node] + [n for n in sheet.symbols if n is not node and _ref(n) == _ref(node)
                          and _plain_lib_id(n) == _plain_lib_id(node) and _unit(n) != _unit(node)]
    else:
        group = list(nodes)
    if len({_plain_lib_id(n) for n in group}) != 1 or len({_unit(n) for n in group}) != len(group):
        ids = [f"{_uuid(n)} (unit {_unit(n)}, at {_round_pt(*_at(n)[:2])})" for n in group]
        raise SheetAuthoringError.unwritten(
            "ambiguous_reference",
            f"{where}: {_ref(group[0])!r} is the reference of {len(group)} symbols that are not the units of one part ({'; '.join(ids)}); "
            "select one by uuid", matches=ids)
    return sorted(group, key=_unit)


def _part_index(path: str, root_sch: str | None, standalone: bool, tree_for=_tree_for) -> tuple[dict | None, str | None]:
    """The symbols on the other sheets of the project of ``path``, keyed by ``(reference, lib identity)``, read once per call.

    KiCad reads the fields of a part from one unit's copy wherever the units sit in the tree, so a part with a
    unit on another sheet cannot be kept in step by an edit of this sheet alone. The sheet must therefore be
    tied to ONE readable project tree that holds it: the one ``root_sch`` names, or the one project in the folder
    of the sheet or up to ``MAX_PARENTS_SEARCHED`` folders above it whose tree holds it. Anything else proves
    nothing (no project found, several holding it, a tree that does not read whole; a project without a
    ``.kicad_pro`` is not found at all) and is refused with ``root_not_found`` unless the caller passed
    ``standalone``: then the sheet is checked alone, ``(None, note)`` is returned, and the note says that units on
    other sheets were not checked."""
    if root_sch:
        if standalone:
            raise SheetAuthoringError("invalid_spec", "standalone and root_sch exclude each other: with a root sheet the units on the other sheets are looked for")
        tree, _alone = tree_for(Path(path), root_sch)
    else:
        found = sheet_authoring.discover_projects(Path(path))
        if len(found["contains"]) == 1 and (standalone or not found["unreadable"]):
            tree = found["contains"][0][1]  # one holder is known: standalone does not bypass it
        else:
            named = [str(r) for r, _t in found["contains"]]
            levels = sheet_authoring.MAX_PARENTS_SEARCHED
            why = (f"several projects hold it: {', '.join(named)}" if named else
                   f"no readable project whose sheet tree holds it was found in its folder or up to {levels} levels above"
                   + (f" (readable projects that do not hold it: {', '.join(found['excluded'])})" if found["excluded"] else ""))
            why += (f"; projects that do not read whole: {'; '.join(found['unreadable'])}" if found["unreadable"] else "")
            why += "; a project without a .kicad_pro file is not found"
            if not standalone:
                raise SheetAuthoringError(
                    "root_not_found",
                    f"cannot tell which project holds {Path(path).name}, so units of a part on other sheets cannot be ruled out ({why}); "
                    "pass root_sch (the root sheet of the project), or standalone true to edit this sheet without looking for units on "
                    "other sheets (KiCad may then keep reading the copy of the other unit, so the netlist may not follow the edit, "
                    "and the call is refused as write_not_verified); nothing was written", candidates=named, unreadable=found["unreadable"], searched_levels=levels)
            return None, (f"part_checked_standalone: units on other sheets were not checked ({why}); "
                          "the edit applies to this sheet only")
    index: dict = {}
    this_sheet = tree.rel(Path(path))
    for record in _records_of_project(tree):
        if record["sheet"] != this_sheet:  # the reference of KiCad's netlist (instance data of the use), not the Reference text
            index.setdefault((record["ref"], record["lib_id"]), []).append(
                {"sheet": record["sheet"], "unit": record["unit"], "uuid": record["uuid"]})
    return index, None


def _plain_lib_id(node: SExp) -> str:
    found = node.find_children("lib_id")
    return (found[0].get_string(0) or "") if found else ""


def _instance_records(sheet: Sheet, path: str) -> dict[str, list[dict]]:
    """The placed-instance records (one per sheet use) of the symbols of this sheet, by symbol uuid: ``ref`` is
    the reference of the instance data of the use, the one KiCad's netlist carries."""
    this_sheet = sheet.tree.rel(Path(path))
    out: dict[str, list[dict]] = {}
    for record in sheet_tree.placed_instances(sheet.tree):
        if record["sheet"] == this_sheet:
            out.setdefault(record["uuid"], []).append(record)
    return out


def _check_part_on_one_sheet(index: dict | None, part: list[SExp], records: dict[str, list[dict]], where: str) -> None:
    """Refuse (``part_spans_sheets``) a part whose instance reference is also on another sheet of the project.
    References starting with # are not checked: the netlist has no component for them (issue 514)."""
    for node in part:
        refs = sorted({r["ref"] for r in records.get(_uuid(node), [])} or {_ref(node)})
        for ref in refs:
            if ref.startswith("#"):
                continue  # power symbols and flags: the netlist has no component for them (issue 514), and #FLG01 can be on several sheets (for example sheets numbered separately)
            found_units = (index or {}).get((ref, _plain_lib_id(node)))
            if found_units:
                raise SheetAuthoringError.unwritten(
                    "part_spans_sheets",
                    f"{where}: the reference {ref!r} (the instance reference of the project, which may differ from the Reference text "
                    f"{_ref(node)!r}) is also on another sheet of the project "
                    f"({', '.join('unit %s on %s' % (u['unit'], u['sheet']) for u in found_units)}): units of one part, or a duplicate reference "
                    "(run fix_annotation first). KiCad reads the fields of a part from one unit's copy, so an edit of one sheet cannot keep them in step",
                    other_units=found_units)


_STANDARD_FIELDS = ("Footprint", "Datasheet", "Description")

_CAUSES = {
    "count": "the reference is not exactly one component in the netlist (a duplicate or unannotated reference that the netlist keeps once, "
             "or a symbol that the netlist leaves out, for example a lib_name without a library symbol)",
    "instance": "an instance path of the symbol matches no sheet use (stale, unproven or missing), so no netlist component can be read back; annotate in KiCad, or pass root_sch",
    "space": "KiCad trims white space at the ends of Value, Datasheet, Description and Footprint",
    "variable": "KiCad expands a text variable such as ${REFERENCE} in the netlist",
    "tilde": "KiCad reads the placeholder ~ as an empty field in a sheet file below file version 20250318 (from 20250318 on ~ stays literal text)",
    "case": "a field name that differs from Footprint, Datasheet or Description only by case is one of those fields to KiCad",
    "elsewhere": "KiCad may read the part from a copy elsewhere (another sheet or another unit)",
}


_TILDE_LITERAL_FROM = 20250318  # measured, tests/test_kicad_field_rules.py


def _cause(name: str, asked: str, got: str | None, version: int | None = None) -> str:
    """The class of the likeliest cause of a mismatch of one field (a key of ``_CAUSES``)."""
    if name.lower() in {f.lower() for f in _STANDARD_FIELDS} and name not in _STANDARD_FIELDS:
        return "case"
    if "${" in asked:
        return "variable"
    if asked == "~" and got in (None, "") and (version is not None and version < _TILDE_LITERAL_FROM):
        return "tilde"
    if asked != asked.strip() and got == asked.strip():
        return "space"
    return "elsewhere"


def _empty_tilde(asked: str, got: str | None, version: int | None) -> bool:
    """A field set to ``~`` in a sheet below ``_TILDE_LITERAL_FROM``: KiCad reads it as an empty field, an ordinary edit
    (issue 183, former 161). Any field, not only the standard ones: parseSchField in KiCad's
    eeschema/sch_io/kicad_sexpr/sch_io_kicad_sexpr_parser.cpp maps every raw ``~`` to empty below that version, which
    supersedes the standard-fields-only coordinator decision of 2026-12-15. An unknown version claims nothing."""
    return (asked == "~" and got in (None, "")
            and version is not None and version < _TILDE_LITERAL_FROM)


def _root_version(root: SExp) -> int | None:
    """The file version of a sheet root, None when it is missing or not a number (an unknown version claims nothing)."""
    nodes = root.find_children("version")
    try:
        return int(nodes[0].get_float(0)) if nodes else None
    except (TypeError, ValueError):
        return None


def unreadable_instance_problem(uuid: str, records: dict[str, list[dict]]) -> str | None:
    """Why no netlist component can be proven for the symbol ``uuid``, or None (issues 273 and 291; shared by the staged netlist checks).

    No instance path of the symbol resolves to a sheet use: nothing can be read back. A stale or unproven instance path
    makes the record's reference a guess, so the read-back is not proven either."""
    recs = records.get(uuid)
    if not recs:
        return f"{uuid}: no instance of this symbol on the sheet tree (its instance path matches no sheet use), nothing to read back"
    if any(r.get("stale_only") == "yes" or r.get("unproven_paths") for r in recs):
        return (f"{uuid}: it has an instance path that matches no sheet use (stale or unproven), so the read-back "
                "of its netlist component is not proven")
    return None


def _field_values(node: SExp) -> dict[str, tuple[str, bool]]:
    """Every property of a symbol by raw name: (value, private), Reference left out: what an edit must leave as it was.

    A private field is written ``(property private "name" "value" ...)``; KiCad leaves it out of the netlist."""
    out: dict[str, tuple[str, bool]] = {}
    for p in _kids(node, "property"):
        atoms = [c.value for c in p.children[:3] if c.is_atom]
        private = len(atoms) == 3 and atoms[0] == "private"
        name, value = (atoms[1], atoms[2]) if private else (p.get_string(0), p.get_string(1) or "")
        if name != "Reference":
            out[name] = (value, private)
    return out


def _kept_matches(kept: str, got: str, version: int | None) -> bool:
    """A field the call did not name still reads as before: each ``${...}`` may stand for any text KiCad expands it to."""
    if _empty_tilde(kept, got, version):
        return True
    pattern = ".*".join(re.escape(part) for part in re.split(r"\$\{[^}]*\}", kept))
    return re.fullmatch(pattern, got, re.DOTALL) is not None


def _netlist_follows(expected: list[dict], records: dict[str, list[dict]], version: int | None = None):
    """The staged-netlist check (issue 120): kicad-cli's netlist of the edited project must carry the fields the call asked for.

    Whatever the reason (a unit KiCad reads from another sheet, a Reference text that differs from the instance
    reference, a duplicate reference that the netlist keeps once, a library variant), an edit the netlist does not
    follow is refused with ``write_not_verified``. Compared, per edited symbol and per sheet use, with the one
    netlist component of the instance reference: ``Value`` with the value of the component, every other set field with
    its entry in the fields of the component (KiCad lists Footprint, Datasheet and Description there too), a removed
    standard field as empty and a removed custom field as absent. Every field the call did not name (``keep``, Reference
    left out) is compared the same way with its value before the edit, each ``${...}`` in it matching any text; a
    kept field the netlist lacks is a change, unless it is private (KiCad leaves private fields out). Not compared: power symbols (``#`` references)
    and symbols marked off-board, which are not in the netlist."""
    def check(components: list[dict]) -> None:
        by_ref: dict[str, list[dict]] = {}
        for comp in components:
            by_ref.setdefault(comp["ref"], []).append(comp)
        problems: list[str] = []
        causes: list[str] = []
        for item in expected:
            unproven = unreadable_instance_problem(item["uuid"], records)
            if unproven:
                problems.append(unproven)
                causes.append("instance")
                continue
            for record in records[item["uuid"]]:
                ref = record["ref"]
                if ref.startswith("#") or record.get("on_board") == "no":
                    continue
                comps = by_ref.get(ref, [])
                if len(comps) != 1:
                    problems.append(f"{ref}: {len(comps)} components in the netlist, expected one")
                    causes.append("count")
                    continue
                comp = comps[0]
                for name, value in item["set"].items():
                    got = comp["value"] if name == "Value" else comp["fields"].get(name)
                    if got != value and not _empty_tilde(value, got, version):
                        problems.append(f"{ref}: {name} asked {value!r}, netlist has " + (repr(got) if got is not None else "no such field"))
                        causes.append(_cause(name, value, got, version))
                for name, (value, private) in item.get("keep", {}).items():  # a field the call did not name must not change either
                    if private:
                        continue  # KiCad leaves private fields out of the netlist
                    got = comp["value"] if name == "Value" else comp["fields"].get(name)
                    if got is None or not _kept_matches(value, got, version):
                        problems.append(f"{ref}: {name} not asked to change, was {value!r}, netlist has "
                                        + (repr(got) if got is not None else "no such field"))
                        causes.append(_cause(name, value, got, version))
                for name in item["remove"]:
                    got = comp["fields"].get(name)
                    if (got not in (None, "")) if name in _STANDARD_FIELDS else (got is not None):
                        problems.append(f"{ref}: {name} removed, netlist still has {got!r}")
                        causes.append("case" if name.lower() in {f.lower() for f in _STANDARD_FIELDS} and name not in _STANDARD_FIELDS else "elsewhere")
        if problems:
            raise SheetAuthoringError(
                "write_not_verified",
                "check netlist_follows_edit: kicad-cli's netlist of the edited project does not carry what was asked ("
                + "; ".join(problems[:10]) + "); likely cause: " + "; ".join(_CAUSES[c] for c in dict.fromkeys(causes))
                + "; nothing was written",
                check="netlist_follows_edit", problems=problems[:MAX_LISTED], causes=list(dict.fromkeys(causes)))

    return check


# issue 514: the reference conflicts of one set_properties item; that item is skipped and reported, the others are applied.
# An allow list: every other refusal refuses the whole call.
_SKIPPABLE_ITEM_REFUSALS = frozenset({"ambiguous_reference", "part_spans_sheets"})


def set_properties(path: str, items: list[dict], root_sch: str | None, *, allow_connectivity_change: bool, dry_run: bool,
                   standalone: bool = False, detail: bool = False,
                   seen: list[tuple[str, str, dict[str, str]]] | None = None) -> dict[str, Any]:
    """Set, add or remove instance properties of placed symbols (GitHub issue 120). Without ``detail`` the echo of the
    edited symbols is cut (``_short_echo``, issue 512)."""

    def mutate(sheet: Sheet, root: SExp) -> Outcome:
        checked = _check_property_items(items)
        if not isinstance(standalone, bool):
            raise SheetAuthoringError("invalid_spec", "standalone must be true or false")
        if not isinstance(detail, bool):
            raise SheetAuthoringError("invalid_spec", "detail must be true or false")
        part_index, standalone_note = _part_index(path, root_sch, standalone, _tree_for_properties)  # once per call, not per item
        records = _instance_records(sheet, path)
        outcome = Outcome()
        taken: set[int] = set()
        listed = []
        # select everything first: a refusal comes before any edit (a reference conflict skips its item only)
        applied: list[dict] = []
        parts = []
        skipped: list[dict] = []
        conflicts: list[SheetAuthoringError] = []
        notes: list[str] = [standalone_note] if standalone_note else []
        for i, item in enumerate(checked):
            by_uuid = "uuids" in item["selector"]
            try:
                part = _part_of(sheet, select(sheet, "symbol", [item["selector"]]), by_uuid, f"items[{i}]")
                if any(id(n) in taken for n in part):
                    raise SheetAuthoringError("invalid_spec", f"items[{i}] selects {_ref(part[0])} again; put all its changes in one item")
                taken.update(id(n) for n in part)  # before the conflict checks: a skipped part selected twice is refused too
                # any lib_id: the netlist keys components by reference alone
                # the instance reference (the netlist's), as _check_part_on_one_sheet reads it
                refs = {r["ref"] for n in part for r in records.get(_uuid(n), [])} or {_ref(part[0])}
                unannotated = sorted(r for r in refs if r.endswith("?"))
                twins = [n for n in sheet.symbols if ({r["ref"] for r in records.get(_uuid(n), [])} or {_ref(n)}) & set(unannotated) and all(n is not m for m in part)]
                twins += [u for (ref, _lib), units in (part_index or {}).items() if ref in unannotated for u in units]
                if twins:
                    raise SheetAuthoringError(
                        "shared_unannotated_reference",
                        f"items[{i}]: the unannotated reference {', '.join(map(repr, unannotated))} is shared with {len(twins)} other symbol(s) of the project; "
                        "KiCad's netlist keeps one component per reference, so the edit cannot be checked; run fix_annotation first; "
                        "nothing was written")
                _check_part_on_one_sheet(part_index, part, records, f"items[{i}]")
            except SheetAuthoringError as exc:
                if exc.code not in _SKIPPABLE_ITEM_REFUSALS:
                    raise
                conflicts.append(exc)
                given = items[i]
                skipped.append({"index": i, "selector": {k: given[k] for k in ("reference", "uuid") if k in given},
                                "code": exc.code, "reason": sheet_authoring.why_of(exc)})
                continue
            for name in item["remove"]:
                if not any(_property(n, name) is not None for n in part):
                    raise SheetAuthoringError(
                        "property_not_found",
                        f"items[{i}]: {_ref(part[0])} has no property {name!r} to remove (it has "
                        f"{[p.get_string(0) for p in _kids(part[0], 'property')]}); nothing was written")
            applied.append(item)
            parts.append(part)
        # issue 844: a sheet a further top-level sheet uses too holds each part under more than one reference
        beyond = {r["uuid"] for r in whole_sheets.beyond_root(sheet.tree.root)[0] if r["sheet"] == sheet.tree.rel(Path(path))}
        everything = _records_of_project(sheet.tree)
        # no item can be applied, or the netlist leaves unannotated symbols out (a move of their pins would go unseen
        # beside a partial result): the call is refused as for the first conflict
        if conflicts and (not parts or any(r["ref"].endswith("?") and not r["ref"].startswith("#") for r in everything)):
            raise conflicts[0]
        any_change = False
        expected: list[dict] = []
        for item, part in zip(applied, parts, strict=True):
            for node in part:
                rows = []
                before = _field_values(node)
                for name, (value, hidden) in item["set"].items():
                    prop = _property(node, name)
                    if value is None:  # the Reference: its visibility only, never its text (issue 202)
                        if prop is None:
                            raise SheetAuthoringError("property_not_found", f"{_ref(node)} has no Reference property; nothing was written")
                        was_hidden = _hidden(prop)
                        if hidden != was_hidden:
                            _set_hidden(prop, hidden)
                        any_change |= hidden != was_hidden
                        rows.append({"name": name, "action": "changed" if hidden != was_hidden else "unchanged",
                                     "value": _ref(node), "previous": _ref(node), "hidden": _hidden(prop)})
                        continue
                    if prop is None:
                        new_hidden = True if hidden is None else hidden
                        _new_property(node, name, value, new_hidden)
                        rows.append({"name": name, "action": "added", "value": value, "hidden": new_hidden})
                        any_change = True
                        continue
                    previous = prop.get_string(1) or ""
                    was_hidden = _hidden(prop)
                    if previous != value:
                        write_layer.set_string(prop, 1, value)
                    if hidden is not None and hidden != was_hidden:
                        _set_hidden(prop, hidden)
                    now_hidden = _hidden(prop)
                    changed = previous != value or now_hidden != was_hidden
                    any_change |= changed
                    rows.append({"name": name, "action": "changed" if changed else "unchanged", "value": value, "previous": previous,
                                 "hidden": now_hidden})
                for name in item["remove"]:
                    doomed = [p for p in _kids(node, "property") if p.get_string(0) == name]
                    if not doomed:
                        rows.append({"name": name, "action": "absent"})
                        continue
                    rows.append({"name": name, "action": "removed", "previous": doomed[0].get_string(1) or ""})
                    _remove(node, doomed)
                    any_change = True
                    if name == "Footprint":
                        notes.append("Footprint was removed: the netlist then carries an empty footprint for that symbol, "
                                     "and a board made from it has no footprint to place; assign_footprints sets one again.")
                outcome.changed.add(_uuid(node))
                expected.append({"uuid": _uuid(node), "set": {n: v for n, (v, _h) in item["set"].items() if v is not None}, "remove": list(item["remove"]),
                                 "keep": {n: v for n, v in before.items() if n not in item["set"] and n not in item["remove"]}})
                named = {"references": sorted({r["ref"] for r in records[_uuid(node)]})} if _uuid(node) in beyond else {}
                listed.append({"reference": _ref(node), **named, "uuid": _uuid(node), "unit": _unit(node), "properties": rows})
        if seen is not None:  # issue 930: the parts of this sheet as edited, under the references of the tree just read
            for node in root.find_children("symbol"):
                if node.find_children("lib_id"):
                    refs = [_ref(node)] if part_index is None else [r["ref"] for r in records.get(_uuid(node), [])] or [_ref(node)]
                    props = {n: v for n, v, _ in map(sheet_tree.property_parts, reversed(node.find_children("property")))}
                    seen.extend((ref, _uuid(node), props) for ref in dict.fromkeys(refs))
        outcome.report = {"updated": listed, "count": len(listed)}
        if skipped:  # "partial" with ok true: the pipeline's ok false means refused with nothing written
            outcome.report.update(status="partial", skipped=skipped, skipped_count=len(skipped))
            notes.insert(0, f"PARTIAL: {len(skipped)} of {len(checked)} items were skipped and are NOT applied (see skipped).")
        outcome.post_netlist = _netlist_follows(expected, records, _root_version(root))
        if len(listed) > len(parts):
            notes.append("A reference shared by the units of one part is edited in every unit, because KiCad reads the fields "
                         "from one unit's copy; the units are listed with their unit numbers.")
        if not any_change:
            outcome.no_change = True
            outcome.check_nets = False
            which = " of the applied items" if skipped else ""
            notes.append(f"every property{which} already had the asked value; nothing was written")
        if any(n.startswith("part_checked_standalone") for n in notes):
            outcome.report["part_checked_standalone"] = True
        if notes:
            outcome.report["note"] = " ".join(dict.fromkeys(notes))
        return outcome

    result = run(path, root_sch, mutate, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run, tree_for=_tree_for_properties)
    if result.get("ok") and dry_run:
        result["would_update"] = result.pop("updated")
    if result.get("ok") and not detail:
        _short_echo(result, ("would_update" if dry_run else "updated", "by_action",
                             lambda items: Counter(row["action"] for i in items for row in i["properties"])))
    return result
