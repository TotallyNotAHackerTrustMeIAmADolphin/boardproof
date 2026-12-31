"""What ``check_connectivity`` reports, read from the raw sheet (GitHub issue 109).

``kicad_tools``' ``analyze_schematic`` builds a wire graph and nothing else. Measured on a sheet that
kicad-cli 10.0.7 accepts with 0 ERC violations and a clean netlist, it gave these false findings:

* a pin with a no-connect marker on it (or an electrical type ``no_connect``) was an unconnected pin;
* a pin that touches another symbol's pin, a label or a sheet pin directly, without a wire, was an
  unconnected pin;
* a wire end that lands on a symbol pin or a sheet pin was a ``possible_floating_wire``;
* an invisible ``power_in`` pin of an ordinary symbol, which KiCad joins to the net of its pin name
  without a wire, was an unconnected pin (issue 118);
* a symbol of a project library whose lib_id is not ``power:...`` but whose library symbol is a power
  symbol (``(power)``), such as the ground and supply symbols and ``PWR_FLAG`` of a project library,
  was ``missing_from_netlist`` although kicad-cli never lists power symbols in a netlist.

It also missed one real defect: a pin that only lies on the middle of a wire (no wire end, no junction)
counted as connected, but joins nothing (measured for issue 86).

And it listed what KiCad joins off the wire ends (issue 889, measured with kicad-cli 10.0.9, netlist and ERC):

* a label of any kind or a sheet pin on the middle of a wire (or on a crossing) joins that wire, unless a pin or a
  no-connect marker lies on the same point;
* a no-connect marker on a wire end, corner or junction that an open pin's wires lead to marks that pin;
* a wire end on a bus entry whose other end lies on a bus, or under a directive label, is not dangling;
* the same pin number on another unit of a part is a member of its net like any other pin.

The functions here read the raw nodes only (``sheet_editing.pin_positions`` and the ``(at ...)`` of
the sheet's items), never ``kicad_tools``' position properties. Two points match when they lie within
``sheet_editing.TOL`` (1 micrometre) of each other, because KiCad connects by exact internal units.
"""

from __future__ import annotations

from typing import Any

from kicad_tools.sexp import SExp

from boardproof import sheet_editing as se
from boardproof import version_reading  # it imports this module back and reads it only in its functions

FLOATING_NOTE = (
    "no symbol pin, sheet pin, label, junction, no-connect marker, second wire end or bus entry to a bus lies "
    "on this wire end, so it joins nothing"
)
BODY_NOTE = (
    "this wire end lies on the middle of another wire without a junction; KiCad 10 joins nothing there "
    "(measured with kicad-cli 10.0.7; KiCad 11.0.0-rc1 joins it), so add a junction (add_junctions) or end that wire here"
)


def _placed(root: SExp) -> list[SExp]:
    return [s for s in se._kids(root, "symbol") if s.find_children("lib_id")]


def is_power(root: SExp, symbol: SExp) -> bool:
    """True when the embedded library symbol of ``symbol`` carries the ``(power)`` flag."""
    lib = se._lib_symbol(root, symbol)
    return lib is not None and bool(lib.find_children("power"))


def _dnp(symbol: SExp) -> bool:
    found = symbol.find_children("dnp")
    return bool(found) and bool(found[0].children) and str(found[0].children[0].value) == "yes"


def _value(symbol: SExp) -> str:
    prop = se._property(symbol, "Value")
    return (prop.get_string(1) or "") if prop is not None else ""


def _any(point: tuple[float, float], points: list) -> bool:
    return any(se._same(point, p) for p in points)


def _hidden_power_in(pin: dict) -> bool:
    """True for an invisible ``power_in`` pin, which KiCad ties by name."""
    return pin.get("type") == "power_in" and bool(pin.get("hidden"))


def _alternates(symbol: SExp) -> set[str]:
    """The numbers of the pins of this placed symbol that have an alternate function selected (its type is not read)."""
    return {p.get_string(0) for p in symbol.find_children("pin") if p.find_children("alternate")}


def _labels(root: SExp) -> list[SExp]:
    return se.Sheet(root).labels


def _unit(symbol: SExp) -> int:
    found = symbol.find_children("unit")
    return (found[0].get_int(0) if found else 1) or 1


def _lies_on(a: tuple[float, float], b: tuple[float, float], p: tuple[float, float]) -> bool:
    """``p`` is an end of the wire or bus ``a``-``b``, or on its middle as KiCad hits it (to one internal unit;
    ``se.TOL`` there would take a point beside the line for joined)."""
    return se._same(p, a) or se._same(p, b) or version_reading._on_middle(
        (version_reading._iu(*a), version_reading._iu(*b)), version_reading._iu(*p))


def _entry_ends(root: SExp) -> list[tuple[float, float]]:
    """The ends of the bus entries whose other end lies on a bus: the wire end there is not dangling."""
    buses = [ends for ends in (se._wire_ends(n) for n in se._kids(root, "bus")) if len(ends) >= 2]
    found: list[tuple[float, float]] = []
    for entry in se._kids(root, "bus_entry"):
        x, y, _angle = se._at(entry)
        size = se._kids(entry, "size")[0]
        ends = (x, y), (x + size.get_float(0), y + size.get_float(1))
        found += [end for end, other in (ends, ends[::-1]) if any(_lies_on(a[0], a[-1], other) for a in buses)]
    return found


class Points:
    """Everything that can sit on a point of one sheet, read from the raw nodes."""

    def __init__(self, root: SExp) -> None:
        self.root = root
        sheet = se.Sheet(root)
        self.wires: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for wire in sheet.wires:
            ends = se._wire_ends(wire)
            if len(ends) >= 2:
                self.wires.append((ends[0], ends[-1]))
        self.wire_ends = [end for pair in self.wires for end in pair]
        self.pins: list[tuple[str, str, float, float, int]] = []  # (reference, number, x, y, unit)
        self.names: dict[tuple[str, str], str] = {}  # (reference, number) -> pin name
        # what can prove a hidden power pin connected (``hidden_proven``)
        self.proof_pins: list[tuple[str, str, tuple[float, float], int]] = []  # (reference, number, point, unit)
        self.named: list[tuple[tuple[float, float], str, bool]] = []  # (point, global net name, on a power symbol)
        for symbol in _placed(root):
            power = is_power(root, symbol)
            alternates = _alternates(symbol)
            unit = _unit(symbol)
            for pin in se.pin_positions(root, symbol, with_type=True, with_hidden=True):
                point = (pin["x"], pin["y"])
                if power:
                    if pin.get("type") == "power_in" and _value(symbol):
                        self.named.append((point, _value(symbol), True))
                elif pin["number"] not in alternates:
                    if _hidden_power_in(pin) and pin["name"] not in ("", "~"):
                        self.named.append((point, pin["name"], False))
                    if _hidden_power_in(pin) or (not pin.get("hidden") and pin.get("type") != "no_connect"):
                        self.proof_pins.append((se._ref(symbol), pin["number"], point, unit))
            for pin in se.pin_positions(root, symbol):
                self.pins.append((se._ref(symbol), pin["number"], pin["x"], pin["y"], unit))
                self.names[(se._ref(symbol), pin["number"])] = pin["name"]
        self.labels = [se._at(n)[:2] for n in sheet.labels]
        self.junctions = [se._at(n)[:2] for n in sheet.junctions]
        self.no_connects = [se._at(n)[:2] for n in sheet.no_connects]
        self.sheet_pins = [se._at(p)[:2] for s in sheet.sheets for p in se._kids(s, "pin")]
        # where a wire passing over is joined: a junction, and a label or sheet pin with no pin or marker on its point
        blocked = [(x, y) for _r, _n, x, y, _u in self.pins] + self.no_connects
        self.ties = self.junctions + [p for p in self.labels + self.sheet_pins if not _any(p, blocked)]
        self.wire_end_marks = [se._at(n)[:2] for n in se._kids(root, "netclass_flag")] + _entry_ends(root)

    def _itself(self, reference: str, number: str, point: tuple[float, float]) -> set[tuple[str, str, int]]:
        """What names the pin at ``point`` itself. The same number on another unit of the part is not among them:
        KiCad's ERC counts it as a member of the net like any other pin (measured with kicad-cli 10.0.9, issue 889)."""
        return {(r, n, unit) for r, n, x, y, unit in self.pins if (r, n) == (reference, number) and se._same((x, y), point)}

    def pin_joined(self, point: tuple[float, float], reference: str, number: str) -> bool:
        """True when another pin, a label or a sheet pin lies on ``point`` or is reached from it over wires
        (wire ends meet, or a junction, label or sheet pin joins a wire passing over it: ``ties``). A wire that leads nowhere is a
        dangling stub and joins nothing: ERC flags the pin (measured with kicad-cli 10.0.7, issue 183).
        A pin stacked on this one (same symbol, same point, same name; KiCad's ``SCH_PIN::IsStacked``)
        is no other connection: ERC flags the stack (measured)."""
        seen, todo = set(), [point]
        itself = self._itself(reference, number, point)
        while todo:
            p = todo.pop()
            key = (round(p[0], 4), round(p[1], 4))
            if key in seen:
                continue
            seen.add(key)
            if _any(p, self.labels) or _any(p, self.sheet_pins):
                return True
            if any(se._same(p, (x, y)) for r, n, x, y, unit in self.pins
                     if (r, n, unit) not in itself and not self.stacked(reference, number, r, n, (x, y), point)):
                return True
            todo += self._onward(p)
        return False

    def marker_on_its_wires(self, point: tuple[float, float]) -> bool:
        """True when a no-connect marker lies on a wire end, corner or junction that the wires from ``point`` lead
        to. KiCad's ERC then accepts the open pin, also with a further dangling branch; a marker on the middle of a
        wire without a junction does not count (measured with kicad-cli 10.0.9, issue 889). A bus entry is not
        followed: KiCad also accepts a marker behind one that reaches no bus, and such a pin stays listed."""
        seen, todo = set(), [point]
        while todo:
            p = todo.pop()
            key = (round(p[0], 4), round(p[1], 4))
            if key in seen:
                continue
            seen.add(key)
            if _any(p, self.no_connects):
                return True
            todo += self._onward(p)
        return False

    def _onward(self, p: tuple[float, float]) -> list[tuple[float, float]]:
        """The points that the wires at ``p`` lead to."""
        found: list[tuple[float, float]] = []
        tie = _any(p, self.ties)
        for a, b in self.wires:
            if se._same(p, a) or se._same(p, b) or (tie and _lies_on(a, b, p)):
                found += [a, b] + [t for t in self.ties if _lies_on(a, b, t)]
        return found

    def stacked(self, reference: str, number: str, other_ref: str, other_number: str,
                other_point: tuple[float, float], point: tuple[float, float]) -> bool:
        """True when the other pin is stacked on the pin ``(reference, number)`` at ``point``."""
        return (other_ref == reference and se._same(other_point, point)
                and self.names.get((other_ref, other_number)) == self.names.get((reference, number)))

    def wire_end_attached(self, point: tuple[float, float], own: tuple[int, int]) -> bool:
        """True when a pin, a sheet pin, a label (a directive label too), a junction, a no-connect marker, a bus
        entry that reaches a bus or the end of a second wire lies on ``point``. ``own`` is (wire index, end index) of the wire end under test,
        which does not count."""
        if any(se._same(point, (x, y)) for _r, _n, x, y, _u in self.pins):
            return True
        groups = (self.sheet_pins, self.labels, self.junctions, self.no_connects, self.wire_end_marks)
        if any(_any(point, group) for group in groups):
            return True
        return any(
            (i, j) != own and se._same(point, end) for i, pair in enumerate(self.wires) for j, end in enumerate(pair)
        )

    def hidden_proven(self, point: tuple[float, float], reference: str, number: str) -> bool:
        """True when the net of an invisible ``power_in`` pin holds something that proves it connected (issue 118).

        KiCad joins such a pin to the net of its pin name without a wire (``SCH_PIN::IsGlobalPower`` and
        ``CONNECTION_GRAPH::generateGlobalPowerPinSubGraphs`` in eeschema/sch_pin.cpp and
        eeschema/connection_graph.cpp). The net is followed over wires and over names, on this sheet only, because
        kicad-cli ERC counts one sheet at a time: the names are those of such pins and of the ``power_in`` pins of power
        symbols (their Value), so wires can merge two names.

        Proof is: a visible pin of a part that is not of type ``no_connect``, another invisible ``power_in`` pin (not
        stacked on this one; the same number on another unit of the part counts), a label (any kind on the wires; a plain or global one whose text is a name of the net), a
        sheet pin, or a no-connect marker on a power symbol's pin. A power symbol, a PWR_FLAG included, proves nothing
        by itself (measured with kicad-cli 10.0.9, issue 553; dangling stubs, issue 183). A hidden pin of another type
        and a pin with an alternate function selected are not proof: not measured or not read, so the pin is listed."""
        todo, seen, names = [point], set(), set()
        itself = self._itself(reference, number, point)
        texts = {n.get_string(0) for n in _labels(self.root) if n.name in ("global_label", "label")}
        while todo:
            p = todo.pop()
            key = (round(p[0], 4), round(p[1], 4))
            if key in seen:
                continue
            seen.add(key)
            if _any(p, self.labels) or _any(p, self.sheet_pins):
                return True
            if any(se._same(p, at) for r, n, at, unit in self.proof_pins
                   if (r, n, unit) not in itself
                   and not self.stacked(reference, number, r, n, at, point)):
                return True
            for at, name, power in self.named:
                if not se._same(p, at):
                    continue
                if name in texts or (power and _any(at, self.no_connects)):
                    return True
                if name not in names:
                    names.add(name)
                    todo += [other for other, other_name, _power in self.named if other_name == name]
            todo += self._onward(p)
        return False

    def on_wire_body(self, point: tuple[float, float]) -> bool:
        """True when ``point`` lies on a wire without being one of its ends."""
        return any(
            not se._same(point, a) and not se._same(point, b) and se._segment_contains(a, b, point)
            for a, b in self.wires
        )


def unconnected_pins(root: SExp, sheet_name: str, fallback: list[Any]) -> tuple[list[dict], list[dict]]:
    """The unconnected pins of one sheet and the pins left out because they are marked no-connect.

    Skips ``power:`` symbols (``analyze_schematic`` skips them by default). A do-not-place symbol whose
    library symbol is embedded is read like any other and its entries say ``dnp`` (kicad-cli's ERC flags
    its open pins). A pin counts as connected when another symbol's pin, a label or a sheet pin lies on
    it or is reached from it over wires (``Points.pin_joined``; a dangling stub joins nothing). An invisible ``power_in`` pin
    counts only when its net is proven (``Points.hidden_proven``, issue 118; kicad-cli's ERC counts the members of the sheet
    only, even though the netlist joins the sheets). A pin is
    left out of the findings (and listed apart, with ``via``) when a no-connect marker lies on it, or it is open
    and one lies on its wires (``marker_on_its_wires``), or its
    electrical type is ``no_connect`` and nothing is attached (KiCad's ERC accepts both); a marked pin
    that also reaches another pin, a label or a sheet pin (``pin_joined``) says ``attached`` true. A symbol whose library symbol is not
    embedded in the sheet cannot be read here, so the ``kicad_tools`` records for it (``fallback``) stand;
    ``analyze_schematic`` drops do-not-place symbols, so the open pins of such a symbol are not listed
    although ERC flags them."""
    points = Points(root)
    found: list[dict] = []
    marked: list[dict] = []
    for symbol in _placed(root):
        lib_id = symbol.find_children("lib_id")[0].get_string(0) or ""
        if lib_id.startswith("power:"):
            continue
        reference = se._ref(symbol)
        if se._lib_symbol(root, symbol) is None:
            found += [_as_dict(r, se._at(symbol)[:2]) for r in fallback if r.reference == reference and r.sheet == sheet_name]
            continue
        for pin in se.pin_positions(root, symbol, with_type=True, with_hidden=True):
            point = (pin["x"], pin["y"])
            record = {
                "reference": reference, "pin_number": pin["number"], "pin_name": pin["name"],
                "pin_type": pin["type"], "symbol_value": _value(symbol), "lib_id": lib_id,
                "position": [pin["x"], pin["y"]], "sheet": sheet_name,
            }
            if _dnp(symbol):
                record["dnp"] = True  # ERC flags the open pins of a do-not-place part like any other (measured, issue 184)
            if _any(point, points.no_connects):
                marked.append({**record, "via": "no_connect_marker", "attached": points.pin_joined(point, reference, pin["number"])})
            elif (points.hidden_proven if _hidden_power_in(pin) else points.pin_joined)(point, reference, pin["number"]):
                continue
            elif points.marker_on_its_wires(point):
                marked.append({**record, "via": "no_connect_marker", "attached": False})
            elif pin["type"] == "no_connect":
                marked.append({**record, "via": "pin_type_no_connect"})
            else:
                stack = [f for f in found if f["reference"] == reference and f["pin_name"] == pin["name"]
                         and se._same(point, tuple(f["position"]))]
                if not stack:
                    found.append(record)
                elif _number_key(pin["number"]) < _number_key(stack[0]["pin_number"]):
                    found[found.index(stack[0])] = record  # one pin per stack, as ERC (measured, issue 183); ERC picks either pin, here the lowest number
    return found, marked


def _number_key(number: str) -> tuple:
    return (0, int(number), "") if number.isdigit() else (1, 0, number)


def _as_dict(record: Any, position: tuple[float, float]) -> dict:
    return {
        "reference": record.reference, "pin_number": record.pin_number, "pin_name": record.pin_name,
        "pin_type": record.pin_type, "symbol_value": record.symbol_value, "lib_id": record.lib_id,
        "position": list(position), "sheet": record.sheet,
    }


def refine_issues(root: SExp, issues: list[Any], sheet_name: str) -> list[Any]:
    """The issues of one sheet with the ``possible_floating_wire`` ones read again from the raw wires:
    one for every wire end that has no pin, sheet pin, label, junction, no-connect marker or second wire
    end on it, with a text that says why it is a finding. Other issue types (stacked symbols) stand."""
    from kicad_tools.cli.sch_find_unconnected import ConnectionIssue

    points = Points(root)
    kept = [i for i in issues if i.type != "possible_floating_wire"]
    for index, pair in enumerate(points.wires):
        for end_index, point in enumerate(pair):
            if points.wire_end_attached(point, (index, end_index)):
                continue
            note = BODY_NOTE if points.on_wire_body(point) else FLOATING_NOTE
            kept.append(
                ConnectionIssue(
                    type="possible_floating_wire",
                    description=f"Wire endpoint is not connected: {note}",
                    position=point,
                    sheet=sheet_name,
                )
            )
    return kept


def unembedded_references(root: SExp) -> set[str]:
    """References of the placed non-power symbols whose library symbol is not embedded in the sheet: their pins
    come from the ``kicad_tools`` records only."""
    return {se._ref(s) for s in _placed(root)
            if not (s.find_children("lib_id")[0].get_string(0) or "").startswith("power:") and se._lib_symbol(root, s) is None}


def power_symbol_references(root: SExp) -> set[str]:
    """References of the placed symbols whose library symbol is a power symbol; kicad-cli never
    lists them in a netlist."""
    return {se._ref(s) for s in _placed(root) if is_power(root, s)}
