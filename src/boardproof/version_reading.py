"""Places of a project that KiCad 10 and KiCad 11 read as different connections (GitHub issue 879).

The rule, read in the source and measured on small drawings (netlists of 10.0.9 and 11.0.0-rc1, issue 879):
**KiCad 11 joins every pin (not one of type no_connect), label, sheet pin and wire end that lies anywhere on a wire; KiCad 10 joins at ends
and junction dots.** 11 reads with a new engine (``eeschema/connectivity/``, on by default).

What KiCad 10 connects is not rebuilt here: ``kicad-cli`` 10 says it. Geometry only finds the **candidates**, the
points where something lies on the middle of a wire with no dot. With none, nothing runs. Else a scratch copy of
the sheets gets a junction dot at every candidate, which makes 10 join what 11 joins there (measured), and the two
netlists are compared. Equal netlists: nothing to say. So names, hidden pins, bus entries, pins of type
no_connect and the other sheets are all KiCad's reading. Coordinates are whole internal units (0.1 um).
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any, NamedTuple

from kicad_tools.sexp import SExp

from boardproof import connectivity_check, kicad_cli, sheet_authoring, write_layer
from boardproof import sheet_editing as se

Point = tuple[int, int]
IU = 10_000  # internal units per mm
KIND = "read_differently_by_kicad_11"
UNCHECKED = "kicad_11_reading_not_checked"
MAX_SINGLE_RUNS = 8  # above this the places are listed together, without a run for each
MAX_NETS, MAX_PINS, MAX_PLACES = 20, 50, 50
_LABELS = ("label", "global_label", "hierarchical_label")


# top-level nodes of a sheet that KiCad never connects; every other node but a wire, bus, symbol or sheet (their
# connection points are read by themselves) counts with all its points, a kind not known here included
_DRAWING_ONLY = ("text", "text_box", "table", "image", "polyline", "rectangle", "circle", "arc", "bezier", "group", "rule_area",
                 "title_block", "lib_symbols", "sheet_instances", "symbol_instances")


class Candidate(NamedTuple):
    point: Point
    kind: str


class NotReadable(ValueError):
    """The sheet holds something whose connections cannot be read."""


def _iu(x: float, y: float) -> Point:
    return round(x * IU), round(y * IU)


def _on_middle(ends: tuple[Point, Point], p: Point) -> bool:
    """``p`` on the segment within one internal unit (``SCH_LINE::HitTest( p, -1 )``) and at neither end. A wire of no
    length has no middle."""
    a, b = ends
    if p in ends:
        return False
    dx, dy, px, py = b[0] - a[0], b[1] - a[1], p[0] - a[0], p[1] - a[1]
    length2 = dx * dx + dy * dy
    if not length2:
        return False
    cross = px * dy - py * dx
    return 0 <= px * dx + py * dy <= length2 and cross * cross <= length2


def _collinear(a: tuple[Point, Point], b: tuple[Point, Point]) -> bool:
    dx, dy = a[1][0] - a[0][0], a[1][1] - a[0][1]
    return all(dx * (y - a[0][1]) == dy * (x - a[0][0]) for x, y in b)


def _points_of(node: SExp) -> set[Point]:
    """Every ``(at x y ..)`` and ``(xy x y)`` of ``node`` and below."""
    found: set[Point] = set()
    for child in node.children:
        if child.is_atom:
            continue
        if child.name in ("at", "xy"):
            found.add(_iu(child.get_float(0), child.get_float(1)))
        else:
            found |= _points_of(child)
    return found


Wire = tuple[str, tuple[Point, Point], str]  # (layer, ends, stroke)


class _Index:
    """The wires and buses of one sheet, found by point: a level one under its y, an upright one under its x (each
    also one unit beside, the reach of ``_on_middle``), the slanted ones in one list; and all under their ends."""

    def __init__(self, wires: list[Wire]) -> None:
        self.level: dict[int, list[Wire]] = {}
        self.upright: dict[int, list[Wire]] = {}
        self.slanted: list[Wire] = []
        self.ending: dict[Point, list[Wire]] = {}
        for wire in wires:
            (ax, ay), (bx, by) = wire[1]
            if ay == by or ax == bx:
                table, at = (self.level, ay) if ay == by else (self.upright, ax)
                for near in (at - 1, at, at + 1):
                    table.setdefault(near, []).append(wire)
            else:
                self.slanted.append(wire)
            for end in set(wire[1]):
                self.ending.setdefault(end, []).append(wire)

    def under(self, p: Point, layer: str) -> list[Wire]:
        """The wires of ``layer`` that run through ``p``."""
        near = (*self.level.get(p[1], ()), *self.upright.get(p[0], ()), *self.slanted)
        return [w for w in near if w[0] == layer and _on_middle(w[1], p)]


def candidates(root: SExp) -> list[Candidate]:
    """The points of one sheet where KiCad 11 may join what KiCad 10 does not.

    On a wire: a pin or sheet pin, a label that shares its point with one (10 gives such a label to the pin alone),
    an end of a bus entry, a wire's end. On a bus: a bus's end only (a dot there would make 10 join a wire that
    ends on a bus, which 11 does not). One point is left out: where **exactly two ends** of one line's pieces meet and
    **nothing else** is on it, 11 merges the pieces before it joins anything."""
    wires: list[tuple[str, tuple[Point, Point], str]] = []  # (layer, ends, stroke)
    entries: set[Point] = set()
    for node in root.children:
        if node.is_atom:
            continue
        if node.name in ("wire", "bus"):
            ends = se._wire_ends(node)
            if len(ends) != 2:
                raise NotReadable(f"a {node.name} without two points")
            stroke = se._kids(node, "stroke")
            wires.append((node.name, (_iu(*ends[0]), _iu(*ends[1])), stroke[0].to_string() if stroke else ""))
        elif node.name == "bus_entry":
            x, y, _angle = se._at(node)
            size = se._kids(node, "size")[0]
            entries |= {_iu(x, y), _iu(x + size.get_float(0), y + size.get_float(1))}
    pins: set[Point] = set()  # every pin and sheet pin
    joining: set[Point] = {_iu(*se._at(p)[:2]) for s in se._kids(root, "sheet") for p in se._kids(s, "pin")}
    pins |= joining
    for symbol in connectivity_check._placed(root):
        if se._lib_symbol(root, symbol) is None:
            raise NotReadable(f"the library symbol of {se._ref(symbol)} is not embedded in the sheet, so its pins are unknown")
        alternates = connectivity_check._alternates(symbol)  # an alternate function has its own type, which is not read
        for pin in se.pin_positions(root, symbol, with_type=True, with_hidden=True):
            point = _iu(pin["x"], pin["y"])
            pins.add(point)
            if pin["type"] != "no_connect" or pin["number"] in alternates:  # a no_connect pin joins nothing in either
                joining.add(point)
    labels = {_iu(*se._at(n)[:2]) for n in root.children if not n.is_atom and n.name in _LABELS}
    dots = {_iu(*se._at(n)[:2]) for n in se._kids(root, "junction")}
    others = pins | entries  # what can sit on a point beside wire and bus ends
    for node in root.children:
        if not node.is_atom and node.name not in ("wire", "bus", "symbol", "sheet", *_DRAWING_ONLY):
            others |= _points_of(node)

    index = _Index(wires)
    found: dict[Point, str] = {}
    for points, kind in ((joining | (labels & pins), "wire_over_pin_end"), (entries, "bus_entry_on_wire")):
        for p in points:
            if index.under(p, "wire"):
                found.setdefault(p, kind)
    for layer, ends, _stroke in wires:
        for end in ends:
            under = index.under(end, layer)
            if not under:
                continue
            ending = index.ending[end]
            here = [w for w in ending if w[0] == layer]
            other_layer = len(here) != len(ending)
            if (len(here) == 2 and end not in others and not other_layer and here[0][2] == here[1][2]
                    and _collinear(here[0][1], here[1][1]) and max(min(here[0][1]), min(here[1][1])) == min(max(here[0][1]), max(here[1][1]))):
                continue
            along = any(_collinear(w[1], ends) for w in under)
            found.setdefault(end, "bus_end_on_bus" if layer == "bus" else "wires_along_each_other" if along else "wire_end_on_wire")
    return [Candidate(p, kind) for p, kind in sorted(found.items()) if p not in dots]


# ------------------------------------------------------------------------------------- KiCad 10's two readings

Nets = dict[str, tuple[tuple[str, str], ...]]  # net name -> its (reference, pin) pairs


def _nets(root_sheet: Path, folder: Path) -> Nets:
    """The nets of kicad-cli's netlist of ``root_sheet``, the ``unconnected-(..)`` ones of open pins included, so
    that a pin which one reading leaves open is named in that reading too.
    Raises unless a KiCad 10 wrote it: the dots stand for KiCad 11 only when KiCad 10 reads them."""
    netlist = write_layer.load(kicad_cli.export_netlist(root_sheet, folder / "netlist.net"))

    def text(node: SExp, tag: str) -> str:
        return str(se._kids(node, tag)[0].children[0].value)

    tool = text(se._kids(netlist, "design")[0], "tool")
    version = re.search(r"(\d+)\.\d+", tool)
    if version is None or version.group(1) != "10":
        raise NotReadable(f"the comparison needs kicad-cli 10, and the netlist was written by {tool!r}")
    nets: Nets = {}
    for net in (n for block in se._kids(netlist, "nets") for n in se._kids(block, "net")):
        name = text(net, "name")
        nets[name] = tuple(sorted((text(node, "ref"), text(node, "pin")) for node in se._kids(net, "node")))
    return nets


def _dotted_nets(tree: Any, places: list[tuple[Path, Candidate]], folder: Path) -> Nets:
    """The nets of a scratch copy of the project with a junction dot at each of ``places``."""
    top = sheet_authoring._copy_project(tree, [], folder / "project")
    for file in {f for f, _c in places}:
        for name in tree.copy_names(file):
            copy = folder / "project" / name
            root = write_layer.load(copy)
            for _f, c in (p for p in places if p[0] == file):
                root.append(sheet_authoring._n(
                    "junction", sheet_authoring._n("at", sheet_authoring._num(c.point[0] / IU), sheet_authoring._num(c.point[1] / IU)),
                    sheet_authoring._n("diameter", sheet_authoring._num(0)),
                    sheet_authoring._n("color", *[sheet_authoring._num(0)] * 4), sheet_authoring._uuid()))
            write_layer.save(root, copy, sub_sheets=False)
    return _nets(top, folder)


def _changed(before: Nets, after: Nets) -> tuple[Nets, Nets]:
    """``(what only 10 reads, what only 11 reads)``."""
    return ({n: p for n, p in before.items() if after.get(n) != p}, {n: p for n, p in after.items() if before.get(n) != p})


def _accounted(new: Nets, singles: list[Nets]) -> bool:
    """Whether every net 11 alone reads is what the runs of single places add up to (their nets that share a pin)."""
    parts = [set(pins) for one in singles for pins in one.values()]
    for pins in new.values():
        reached, rest = set(), [p for p in parts if p <= set(pins)]
        if rest:
            reached = rest.pop(0)
        while more := [p for p in rest if p & reached]:
            reached = reached.union(*more)
            rest = [p for p in rest if p not in more]
        if reached != set(pins):
            return False
    return True


# --------------------------------------------------------------------------------------------------- the entries

_WHAT = {
    "wire_over_pin_end": "A wire runs over a pin end without a junction",
    "bus_entry_on_wire": "A bus entry ends on the middle of a wire without a junction",
    "wire_end_on_wire": "A wire ends on the middle of another wire without a junction",
    "wires_along_each_other": "Two wires lie along each other",
    "bus_end_on_bus": "A bus ends on the middle of another bus without a junction",
}
_WAY_OUT = {
    "wire_over_pin_end": "move the wire off this point",
    "bus_entry_on_wire": "move the bus entry or the wire off this point",
    "wire_end_on_wire": "move the wire's end off the other wire",
    "wires_along_each_other": "delete the overlapping wires (delete_wires) and draw them again so they do not lie along each other",
    "bus_end_on_bus": "move the bus's end off the other bus",
}


def _listed(nets: Nets) -> list[dict[str, Any]]:
    return [{"net": name, "pins": [f"{r}.{p}" for r, p in pins[:MAX_PINS]], "pin_count": len(pins)}
            for name, pins in sorted(nets.items())[:MAX_NETS]]


def _said(nets: Nets) -> str:
    shown = []
    for n in _listed(nets)[:6]:
        more = f" and {n['pin_count'] - 8} more" if n["pin_count"] > 8 else ""
        shown.append(f"{n['net']} ({', '.join(n['pins'][:8])}{more})")
    return "; ".join(shown) + (f"; and {len(nets) - 6} more nets" if len(nets) > 6 else "") or "no such net"


def _entry(places: list[tuple[str, Candidate]], old: Nets, new: Nets) -> dict[str, Any]:
    """One entry for ``places`` (sheet name, candidate): one place, or several that could not be told apart."""
    kinds = sorted({c.kind for _s, c in places})
    sheets = {s for s, _c in places}
    head = (_WHAT[kinds[0]] if len(places) == 1 else
            f"{len(places)} places where something lies on the middle of a wire, listed together (under places); the "
            "difference comes from one or more of them")
    way = _WAY_OUT[kinds[0]] if len(kinds) == 1 else "move what lies on the wire off the point"
    return {
        "type": KIND, "severity": "warning", "sheet": sheets.pop() if len(sheets) == 1 else "",
        "position": [places[0][1].point[0] / IU, places[0][1].point[1] / IU],
        "places": [{"sheet": s, "position": [c.point[0] / IU, c.point[1] / IU], "kind": c.kind} for s, c in places[:MAX_PLACES]],
        "place_count": len(places),
        "nets": {"kicad_10": _listed(old), "kicad_11": _listed(new), "kicad_10_count": len(old), "kicad_11_count": len(new)},
        "description": (f"{head}. KiCad 10 reads: {_said(old)}. KiCad 11.0.0-rc1 reads, by KiCad 10's netlist with a junction "
                        f"dot there (measured on small drawings; the final release may differ): {_said(new)}. If 11's reading "
                        f"is meant, add the junction (add_junctions); if not, {way}."),
    }


def _unchecked(sheet_name: str, why: Any) -> dict[str, Any]:
    return {"type": UNCHECKED, "severity": "warning", "sheet": sheet_name, "position": None,
            "description": f"Whether KiCad 11 reads this drawing as KiCad 10 does was not checked: {why}"}


def issues(tree: Any) -> list[dict[str, Any]]:
    """The entries of ``connection_issues`` for the project of ``tree`` (``sheet_tree.walk``; read only, the sheets
    are written in a scratch copy). Whatever cannot be read, copied or compared is an entry of type ``UNCHECKED``."""
    root_resolved = tree.root.resolve()
    entries: list[dict[str, Any]] = []
    places: list[tuple[Path, Candidate]] = []
    names: dict[Path, str] = {}
    for file in tree.files:
        names[file] = "" if file.resolve() == root_resolved else tree.rel(file)
        try:
            places += [(file, c) for c in candidates(write_layer.load(file))]
        except Exception as exc:  # noqa: BLE001 - what cannot be read is named, never taken as free of such places
            entries.append(_unchecked(names[file], exc))
    if not places:
        return entries
    try:
        with tempfile.TemporaryDirectory(prefix="boardproof-kicad11-") as tmp:
            scratch = Path(tmp)
            (scratch / "as_is").mkdir()
            before = _nets(sheet_authoring._copy_project(tree, [], scratch / "as_is" / "project"), scratch / "as_is")
            (scratch / "all").mkdir()
            old, new = _changed(before, _dotted_nets(tree, places, scratch / "all"))
            if not old and not new:
                return entries
            singles: list[tuple[tuple[Path, Candidate], Nets, Nets]] = []
            if 1 < len(places) <= MAX_SINGLE_RUNS:
                for i, place in enumerate(places):
                    (scratch / str(i)).mkdir()
                    one_old, one_new = _changed(before, _dotted_nets(tree, [place], scratch / str(i)))
                    if one_old or one_new:
                        singles.append((place, one_old, one_new))
    except Exception as exc:  # noqa: BLE001 - a netlist that cannot be made or compared is never a clean answer
        return [*entries, _unchecked("", exc)]
    # each place by itself, when that accounts for everything the common run changed; else all together
    if singles and _accounted(new, [s[2] for s in singles]):
        return entries + [_entry([(names[f], c)], o, n) for (f, c), o, n in singles]
    return [*entries, _entry([(names[f], c) for f, c in places], old, new)]


# ----------------------------------------------------------------------- what a drawing tool added (issue 881)

ADDED_KEY = "places_without_junction"
MAX_ADDED = 10
# what lies there, true of every candidate of the kind; whether KiCad 10 joins it is not said (a sheet pin or a label
# there joins, and the two may be joined elsewhere)
_LIES = {
    "wire_over_pin_end": "a pin or sheet pin lies on the middle of a wire",
    "bus_entry_on_wire": "an end of a bus entry lies on the middle of a wire",
    "wire_end_on_wire": "a wire ends on the middle of another wire",
    "wires_along_each_other": "two wires lie along each other",
    "bus_end_on_bus": "a bus ends on the middle of another bus",
}
_ADVICE = ("This call added these points, with no junction dot there. Where the items belong together, add one "
           "(add_junctions); where not, move them apart. check_connectivity says what KiCad 11 makes of the drawing.")


def added_places(sheets: list[tuple[Path, SExp]]) -> dict[str, Any]:
    """The warning of a drawing tool, to merge into its answer: the candidates each sheet of ``sheets`` (its file as
    it is, its tree as the call writes it) holds at points that were none before. Geometry only, no kicad-cli.
    ``{}`` when the call added none; ``not_checked`` when the two cannot be compared. It never stops a write."""
    found: list[dict[str, Any]] = []
    try:
        for path, after in sheets:
            before = {c.point for c in candidates(write_layer.load(path))}
            found += [{"sheet": str(path), "position": [c.point[0] / IU, c.point[1] / IU], "what": _LIES[c.kind]}
                      for c in candidates(after) if c.point not in before]
    except Exception as exc:  # noqa: BLE001 - a warning that cannot be made is said, the write goes on
        return {ADDED_KEY: {"not_checked": f"whether this call added a point without a junction dot was not checked: {exc}"}}
    if not found:
        return {}
    return {ADDED_KEY: {"severity": "warning", "count": len(found), "places": found[:MAX_ADDED], "advice": _ADVICE}}
