"""Places of a sheet that KiCad 10 and KiCad 11 read as different connections (GitHub issue 879).

The rule, read in the source and measured on small drawings (netlists of 10.0.9 and 11.0.0-rc1, issue 879):
**KiCad 11 joins every pin, label, sheet pin and wire end that lies anywhere on a wire; KiCad 10 joins at ends
and junction dots.** 11 reads with a new engine (``eeschema/connectivity/``, on by default): ``conn_islands.cpp``
adds to every connection point each wire that runs through it, whatever file version. ``PROPAGATES`` there keeps
wires and buses apart, and a pin of type no_connect joins nothing. Before that 11 merges wires that lie along one
line, so two ends that only continue each other are gone.

``places`` reads one sheet from the raw nodes. It joins for KiCad 10 only what is certain, so a doubt names a place
rather than hiding one, and returns the places whose joining in 11 puts two separately used groups on one net.
A group is compared on this sheet only: groups that another sheet joins already are still named. Coordinates are
whole internal units (0.1 um), so the comparisons are exact.
"""

from __future__ import annotations

from typing import Any

from kicad_tools.sexp import SExp

from boardproof import connectivity_check
from boardproof import sheet_editing as se

Point = tuple[int, int]
IU = 10_000  # internal units per mm
_LABELS = ("label", "global_label", "hierarchical_label")


class NotReadable(ValueError):
    """The sheet holds something whose connections cannot be read."""


def _iu(x: float, y: float) -> Point:
    return round(x * IU), round(y * IU)


def _hits(a: Point, b: Point, p: Point) -> bool:
    """``p`` on the segment within one internal unit (``SCH_LINE::HitTest( p, -1 )``)."""
    if p in (a, b):
        return True
    dx, dy = b[0] - a[0], b[1] - a[1]
    px, py = p[0] - a[0], p[1] - a[1]
    length2 = dx * dx + dy * dy
    if not length2:
        return False
    if not 0 <= px * dx + py * dy <= length2:
        return False
    cross = px * dy - py * dx
    return cross * cross <= length2


def _parallel(a: tuple, b: tuple) -> bool:
    (ax, ay), (bx, by) = a
    (cx, cy), (dx, dy) = b
    return (bx - ax) * (dy - cy) == (by - ay) * (dx - cx)


def _collinear(a: tuple, b: tuple) -> bool:
    (ax, ay), (bx, by) = a
    return _parallel(a, b) and all((bx - ax) * (y - ay) == (by - ay) * (x - ax) for x, y in b)


class _Wire:
    def __init__(self, ends: tuple[Point, Point], layer: str, stroke: str) -> None:
        self.ends, self.layer, self.stroke = ends, layer, stroke

    def mergeable(self, other: _Wire) -> bool:
        """``SCH_LINE::MergeOverlap``: same layer and stroke, on one line, overlapping or touching."""
        if self.layer != other.layer or self.stroke != other.stroke or not _collinear(self.ends, other.ends):
            return False
        a, b = sorted(self.ends), sorted(other.ends)
        return max(a[0], b[0]) <= min(a[1], b[1])


class _Sheet:
    def __init__(self, root: SExp, *, lenient: bool = False) -> None:
        self.wires: list[_Wire] = []
        self.entries: list[Point] = []  # both ends of every bus entry
        for node in root.children:
            if node.is_atom:
                continue
            if node.name in ("wire", "bus"):
                ends = se._wire_ends(node)
                if len(ends) != 2:
                    raise NotReadable(f"a {node.name} without two points")
                stroke = se._kids(node, "stroke")
                a, b = _iu(*ends[0]), _iu(*ends[1])
                if a != b:
                    self.wires.append(_Wire((a, b), node.name, stroke[0].to_string() if stroke else ""))
            elif node.name == "bus_entry":
                x, y, _angle = se._at(node)
                size = se._kids(node, "size")[0]
                self.entries += [_iu(x, y), _iu(x + size.get_float(0), y + size.get_float(1))]
        self.junctions = {_iu(*se._at(n)[:2]) for n in se._kids(root, "junction")}
        # (point, shown as, name it joins nets by or None, symbol or sheet it belongs to); no_connect pins join nothing
        self.pins: list[tuple[Point, str, tuple[str, str] | None, int]] = []
        self.sheet_pins: list[tuple[Point, str]] = []  # KiCad 10 joins one on a wire as it does a label
        owner = 0
        for symbol in connectivity_check._placed(root):
            if se._lib_symbol(root, symbol) is None:
                if lenient:
                    continue  # KiCad loads such a symbol without pins
                raise NotReadable(f"the library symbol of {se._ref(symbol)} is not embedded in the sheet, so its pins are unknown")
            owner += 1
            power = connectivity_check.is_power(root, symbol)
            value = connectivity_check._value(symbol)
            alternates = connectivity_check._alternates(symbol)  # an alternate function has its own type, which is not read
            for pin in se.pin_positions(root, symbol, with_type=True, with_hidden=True):
                if pin["type"] == "no_connect" and pin["number"] not in alternates:
                    continue
                named = None
                shown = f"{se._ref(symbol)}.{pin['number']}"
                if power and pin["type"] == "power_in" and value:
                    named, shown = ("global", value), f"power {value}"
                elif not power and pin["type"] == "power_in" and pin["hidden"] and pin["name"] not in ("", "~"):
                    named = ("global", pin["name"])
                self.pins.append((_iu(pin["x"], pin["y"]), shown, named, owner))
        for sheet in se._kids(root, "sheet"):
            for pin in se._kids(sheet, "pin"):
                self.sheet_pins.append((_iu(*se._at(pin)[:2]), f"sheet pin {pin.get_string(0)}"))
        # (point, shown as, name or None, kind)
        self.labels: list[tuple[Point, str, tuple[str, str] | None, str]] = []
        for node in root.children:
            if node.is_atom or node.name not in (*_LABELS, "netclass_flag", "directive_label"):
                continue
            text = node.get_string(0) or ""
            scope = "global" if node.name == "global_label" else "local"
            named = (scope, text) if node.name in _LABELS else None
            self.labels.append((_iu(*se._at(node)[:2]), f"label {text}", named, node.name))

class _Union:
    def __init__(self) -> None:
        self.up: dict[Any, Any] = {}

    def top(self, key: Any) -> Any:
        self.up.setdefault(key, key)
        while self.up[key] != key:
            self.up[key] = self.up[self.up[key]]
            key = self.up[key]
        return key

    def join(self, keys: list) -> None:
        for other in keys[1:]:
            self.up[self.top(other)] = self.top(keys[0])


def _joined_now(sheet: _Sheet) -> _Union:
    """What KiCad 10 connects for certain on this sheet. A node is a point, or ("wire", index), or ("name", scope, text).
    A bus entry on the middle of a wire counts as joined: ``updateItemConnectivity`` gives it a connection point there."""
    nets = _Union()
    for index, w in enumerate(sheet.wires):
        nets.join([("wire", index), *w.ends])
        for p in sheet.junctions:
            if _hits(*w.ends, p):
                nets.join([("wire", index), p])
    for p in sheet.entries:
        for index, w in enumerate(sheet.wires):
            if _hits(*w.ends, p):
                nets.join([("wire", index), p])
    for p, _shown, named, _owner in sheet.pins:
        nets.top(p)
        if named:
            nets.join([p, ("name", *named)])
    for p, _shown, named, _kind in [*sheet.labels, *[(p, s, None, "sheet_pin") for p, s in sheet.sheet_pins]]:
        on = [i for i, w in enumerate(sheet.wires) if _hits(*w.ends, p)]
        alone = not any(at == p for at, _s, _n, _o in sheet.pins)
        if len(on) >= 2 or (len(on) == 1 and alone):
            nets.join([p, *[("wire", i) for i in on]])
        nets.top(p)
        if named:
            nets.join([p, ("name", *named)])
    return nets


def _overlaps(a: _Wire, b: _Wire) -> bool:
    """Two wires of one layer along one line with a common stretch (not only a common end)."""
    if a.layer != b.layer or not _collinear(a.ends, b.ends):
        return False
    first, second = sorted(a.ends), sorted(b.ends)
    return max(first[0], second[0]) < min(first[1], second[1])


def _ports(sheet: _Sheet) -> dict[tuple[Point, str], str]:
    """The points at which KiCad 11 joins what runs through them and KiCad 10 may not: ``(point, "wire")`` for a pin
    or sheet pin, ``(point, layer)`` for a wire's or bus's end (``PROPAGATES``: a wire's end joins wires only, a
    bus's end buses only, a pin no bus). Labels and bus entries under a wire are joined by KiCad 10 too."""
    ports: dict[tuple[Point, str], str] = {(p, "wire"): "wire_over_pin_end" for p, *_ in [*sheet.pins, *sheet.sheet_pins]}
    for w in sheet.wires:
        for end in w.ends:
            if (end, w.layer) in ports or end in sheet.junctions:
                continue
            here = [o for o in sheet.wires if end in o.ends]
            if any(_overlaps(o, x) and end not in x.ends for o in here for x in sheet.wires):
                continue  # KiCad 11 merges the two wires first, and this end is gone
            if len(here) == 2 and here[0].stroke == here[1].stroke and _collinear(here[0].ends, here[1].ends):
                continue  # two pieces of one line: merged likewise
            ports[end, w.layer] = "wire_end_on_wire"
    return ports


def places(root: SExp, *, lenient: bool = False) -> list[dict[str, Any]]:
    """The places of one sheet KiCad 11 joins and KiCad 10 does not, where that changes what is connected."""
    sheet = _Sheet(root, lenient=lenient)
    now = _joined_now(sheet)
    found: list[dict[str, Any]] = []
    for (p, layer), kind in sorted(_ports(sheet).items()):
        for i, w in enumerate(sheet.wires):
            if w.layer == layer and _hits(*w.ends, p) and now.top(p) != now.top(("wire", i)):
                found.append({"point": p, "kind": kind, "layer": w.layer, "keys": [p, ("wire", i)]})
    for i, first in enumerate(sheet.wires):
        for j in range(i + 1, len(sheet.wires)):
            second = sheet.wires[j]
            if _overlaps(first, second) and now.top(("wire", i)) != now.top(("wire", j)):
                point = max(min(first.ends), min(second.ends))
                found.append({"point": point, "kind": "wires_along_each_other", "layer": first.layer,
                              "keys": [("wire", i), ("wire", j)]})

    later = _Union()
    later.up = dict(now.up)
    for place in found:
        later.join(place["keys"])
    content: dict[Any, set[str]] = {}
    for p, shown, _named, _owner in sheet.pins:
        content.setdefault(now.top(p), set()).add(shown)
    for p, shown, named, _kind in sheet.labels:
        if named:
            content.setdefault(now.top(p), set()).add(shown)
    for p, shown in sheet.sheet_pins:
        content.setdefault(now.top(p), set()).add(shown)
    for p in sheet.entries:
        content.setdefault(now.top(p), set()).add("bus entry")
    grouped: dict[Any, set[Any]] = {}
    for group in content:
        grouped.setdefault(later.top(group), set()).add(group)

    out: list[dict[str, Any]] = []
    for place in found:
        nets: list[list[str]] = []
        if place["layer"] == "wire":
            groups = grouped.get(later.top(place["keys"][0]), set())
            if len(groups) < 2:
                continue
            touched = {now.top(k) for k in place["keys"]} & groups
            nets = sorted(sorted(content[g]) for g in (touched if len(touched) > 1 else groups))
        x, y = place["point"]
        entry = {"kind": place["kind"], "position": [x / IU, y / IU], "layer": place["layer"], "nets": nets}
        if entry not in out:
            out.append(entry)
    return out


KIND = "read_differently_by_kicad_11"
UNCHECKED = "kicad_11_reading_not_checked"

_WHAT = {
    "wire_over_pin_end": "A wire runs over a pin end without a junction",
    "wire_end_on_wire": "A wire ends on the middle of another wire without a junction",
    "wires_along_each_other": "Two wires lie along each other",
}


def _description(place: dict[str, Any]) -> str:
    what = _WHAT[place["kind"]]
    if place["layer"] == "bus":
        what = what.replace("wires", "buses").replace("wire", "bus")
        joins = "KiCad 11.0.0-rc1 joins the two buses there and KiCad 10 does not join them on this sheet (their members are not compared)"
    else:
        joins = ("KiCad 11.0.0-rc1 joins these there (the final release may differ) and KiCad 10 does not join them on this sheet: "
                 + " | ".join(", ".join(group[:6]) + (f" and {len(group) - 6} more" if len(group) > 6 else "") for group in place["nets"]))
    if place["kind"] == "wires_along_each_other":
        fix = "delete the overlapping wires (delete_wires) and draw them again so they do not lie along each other"
    else:
        fix = "move the wire off this point"
    return (f"{what}: {joins}. If they belong on one net, connect them with a wire end or a junction "
            f"(add_junctions) that KiCad 10 reads too; if not, {fix}.")


def issues(root: SExp, sheet_name: str) -> list[dict[str, Any]]:
    """The entries of ``connection_issues`` for one sheet: one for each place, or one that says the sheet was not checked."""
    try:
        found = places(root)
    except Exception as exc:  # noqa: BLE001 - what cannot be read is named, never taken as free of such places
        return [{"type": UNCHECKED, "severity": "warning", "sheet": sheet_name, "position": None, "nets": [],
                 "description": f"Whether KiCad 11 reads this sheet as KiCad 10 does was not checked: {exc}"}]
    return [{"type": KIND, "severity": "warning", "sheet": sheet_name, "position": p["position"], "nets": p["nets"],
             "description": _description(p)} for p in found]


def added(before: SExp | None, after: SExp) -> list[dict[str, Any]]:
    """The places ``after`` holds that ``before`` (None: a new sheet) does not: what a write would draw. A place is
    the same one when its kind and groups stayed (it moved), or its kind and point did and its groups hold as
    many members (something in them was renamed)."""
    old = places(before, lenient=True) if before is not None else []
    new = places(after, lenient=True)
    for same in (lambda p: (p["kind"], p["position"], p["nets"]), lambda p: (p["kind"], p["nets"]),
                 lambda p: (p["kind"], p["position"], [len(g) for g in p["nets"]])):
        for place in list(new):
            match = next((o for o in old if same(o) == same(place)), None)
            if match is not None:
                old.remove(match)
                new.remove(place)
    return new


def refusal_text(found: list[dict[str, Any]]) -> str:
    where = "; ".join(f"({p['position'][0]}, {p['position'][1]}): {_WHAT[p['kind']].lower()}"
                      + ("" if not p["nets"] else " (" + " | ".join(", ".join(g[:4]) for g in p["nets"]) + ")") for p in found[:5])
    return (f"the change would draw {len(found)} place(s) that KiCad 11 (measured: 11.0.0-rc1) joins and KiCad 10 does not: {where}. "
            "End the wire at the pin or wire end (or add a junction there first) if they belong together, else keep the wire off the point; "
            "nothing was written")
