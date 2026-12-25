"""Move nets to other pins of a part in one call (GitHub issue 546).

Moving nets between the pins of one part took five calls (delete_no_connects, move_labels, add_wires,
delete_wires, add_no_connects) and coordinates worked out by hand. ``move_nets_to_pins`` takes the map of
net to pin and does the rest. Decisions:

- What moves is the **stub**: the wires joined end to end from the pin, and the labels on them (or the
  label that sits directly on the pin). It moves as a rigid piece, turned in steps of 90 degrees when
  the new pin leaves the symbol in another direction, so no wire is stretched or slanted.
- Every move of a call happens at once, so a swap or a ring of nets needs no spare pin.
- **Only a stub that touches nothing else is moved**, before and after the move (``_contacts``): another pin
  (hidden pins and power symbols included), sheet pin, junction, marker, foreign label, wire, bus, bus
  entry or directive label refuses the call by name. Item kinds this module does not know refuse too.
- Markers are moved from the new pins to the freed pins and added where one is missing. None is deleted: a
  call frees at least as many pins as it takes markers from.
- The part must be one placed symbol, once in the project. With a reference shared by several symbols equal
  netlists prove nothing (issue 514), and that includes the units of a multi-unit part for now.
- A net may be asked for by a label's text. That the pin is on it is KiCad's word, not ours: a twin of each label on a
  scratch copy must land on the pin's net (``_check_tied``), and what is drawn must be clearly joined (``_check_drawn``).
- Proof: kicad-cli's netlist after the change must be the netlist before with exactly the asked pins
  exchanged, names included (``_expected``); ERC must show exactly as many fewer ``pin_not_connected`` as open
  unmarked pins were taken, and none of ``_ERC_FORBIDDEN`` may grow. Anything else is ``write_not_verified``.
"""

from __future__ import annotations

import copy
import json
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import no_connects, sheet_authoring, sheet_editing as se, sheet_tree, spec_check, write_layer
from boardproof.sheet_authoring import SheetAuthoringError

Point = tuple[float, float]

UNIT = 1e-4  # mm: KiCad's unit in a schematic; it rounds every stored coordinate to whole units
EXACT = UNIT / 2  # pins and wire ends join at one point: the same unit, for coordinates that are whole units (``_finer_than_unit``)

_ITEM_KEYS = {"reference", "nets"}
_TARGET_KEYS = {"pin", "from_pin"}
# top-level nodes of a sheet that connect nothing and carry no net property
_INERT = frozenset({
    "version", "generator", "generator_version", "host", "uuid", "paper", "title_block", "lib_symbols", "text", "text_box", "table", "image",
    "polyline", "arc", "circle", "rectangle", "bezier", "group", "bus_alias", "sheet_instances", "symbol_instances", "embedded_fonts", "embedded_files"})
_READ = frozenset({"symbol", "sheet", "wire", "bus", "bus_entry", "junction", "no_connect", "netclass_flag", "directive_label", *se.LABEL_TAGS})
_ERC_FORBIDDEN = ("no_connect_connected", "no_connect_dangling", "label_dangling", "wire_dangling", "unconnected_wire_endpoint")


def _refuse(code: str, text: str, **details: Any) -> SheetAuthoringError:
    return SheetAuthoringError(code, f"{text}; nothing was written", **details)


# --------------------------------------------------------------------------- the request


def _parse(items: Any) -> list[tuple[str, str, str, str | None]]:
    """``(reference, net, to pin, from pin or None)`` per asked move."""
    if not isinstance(items, list) or not items:
        raise _refuse("invalid_spec", 'items must be a non-empty list of {"reference": "U1", "nets": {"SDA": "12"}}')
    out: list[tuple[str, str, str, str | None]] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict) or set(item) != _ITEM_KEYS:
            raise _refuse("invalid_spec", f"items[{i}] must be an object with exactly the keys reference and nets, got {item!r}{spec_check.hint(item, _ITEM_KEYS)}")
        ref, nets = item["reference"], item["nets"]
        if not isinstance(ref, str) or not ref:
            raise _refuse("invalid_spec", f"items[{i}].reference must be a non-empty string (one reference, no pattern)")
        if not isinstance(nets, dict) or not nets:
            raise _refuse("invalid_spec", f'items[{i}].nets must be a non-empty object net -> pin number, such as {{"SDA": "12"}}')
        for net, target in nets.items():
            where = f"items[{i}].nets[{net!r}]"
            spec = {"pin": target} if isinstance(target, str) else target
            if not isinstance(spec, dict) or "pin" not in spec or set(spec) - _TARGET_KEYS or not all(isinstance(v, str) and v for v in spec.values()):
                raise _refuse("invalid_spec", f'{where} must be a pin number (a string) or {{"pin": "12", "from_pin": "4"}}, got {target!r}{spec_check.hint(target, _TARGET_KEYS)}')
            if not isinstance(net, str) or not net:
                raise _refuse("invalid_spec", f"items[{i}].nets: a net name must be a non-empty string")
            out.append((ref, net, spec["pin"], spec.get("from_pin")))
    return out


# --------------------------------------------------------------------------- the part


def _part(sheet: se.Sheet, ref: str) -> SExp:
    """The one placed symbol of ``ref``: once on this sheet, once in the project, on a sheet used once."""
    if ref.startswith("#"):
        raise _refuse("power_symbol_pin", f"{ref} is a power symbol or flag, not a part with pins to choose from")
    placed = [s for s in sheet.symbols if s.find_children("lib_id") and se._ref(s) == ref]
    if not placed:
        raise _refuse("not_found", f"no placed symbol with the reference {ref!r} on this sheet", not_found=[ref])
    records = sheet_tree.placed_instances(sheet.tree)
    here = [r for r in records if r["uuid"] == se._uuid(placed[0])]
    if len(placed) == 1 and len(here) > 1:
        raise _refuse("sheet_used_more_than_once", f"the sheet of {ref} is used {len(here)} times in the project, so one edit moves the nets of every use")
    same = [r for r in records if r["ref"] == ref]
    if len(placed) > 1 or len(same) > 1:
        raise _refuse(
            "reference_shared",
            f"{ref!r} is the reference of {max(len(placed), len(same))} placed symbols (units of one part, or a duplicate reference): the netlist cannot tell "
            "them apart, so the move could not be proven", symbols=[{k: r[k] for k in ("sheet", "unit", "uuid")} for r in same])
    if len(here) != 1 or len(same) != 1 or here[0]["stale_only"] == "yes" or here[0]["live_entries"] or here[0]["unproven_paths"]:
        raise _refuse("reference_unproven", f"the instance data of {ref} in the project does not give this symbol exactly the one reference {ref!r}")
    return placed[0]


def _pins(root: SExp, node: SExp, ref: str) -> dict[str, list[dict[str, Any]]]:
    pins: dict[str, list[dict[str, Any]]] = {}
    for pin in se.pin_positions(root, node, with_type=True, with_exit=True, with_hidden=True):
        pins.setdefault(pin["number"], []).append(pin)
    for number, name in _selected(node).items():  # a selected alternate function gives the pin its name and type
        for found in alternates(root, node, number)[0] if number in pins else []:
            if found["name"] == name:
                for pin in pins[number]:
                    pin.update(name=name, type=found["type"])
    if not pins:
        raise _refuse("no_library_symbol", f"the sheet holds no library symbol with pins for {ref}")
    return pins


def _other_units(root: SExp, node: SExp, number: str) -> list[str]:
    """The units of the part other than the placed one whose library pins include ``number``."""
    units = set()
    for sub in se._kids(se._lib_symbol(root, node), "symbol"):
        parts = (sub.get_string(0) or "").rsplit("_", 2)
        if len(parts) == 3 and parts[1] not in ("0", str(se._unit(node))) and any(
                p.find_children("number") and p.find_children("number")[0].get_string(0) == number for p in se._kids(sub, "pin")):
            units.add(parts[1])
    return sorted(units)


def _one_pin(root: SExp, node: SExp, pins: dict[str, list[dict[str, Any]]], ref: str, number: str) -> dict[str, Any]:
    found = pins.get(number, [])
    if not found:
        units = _other_units(root, node, number)
        raise _refuse(
            "not_found", f"{ref} as placed is unit {se._unit(node)}, and pin {number!r} is on unit {', '.join(units)}, which this tool does not reach" if units
            else f"{ref} has no pin number {number!r} (give the number, not the name)", not_found=[f"{ref}.{number}"])
    if len(found) > 1:
        raise _refuse("pin_ambiguous", f"{ref} has {len(found)} pins with the number {number!r}")
    if found[0]["hidden"]:
        raise _refuse("pin_hidden", f"pin {ref}.{number} is hidden in the library symbol; KiCad ties hidden pins by name")
    return found[0]


def _selected(node: SExp) -> dict[str, str]:
    """Pin number -> the alternate function selected on the placed symbol, for the pins that have one selected."""
    return {p.get_string(0) or "": p.find_children("alternate")[0].get_string(0) or "" for p in se._kids(node, "pin") if p.find_children("alternate")}


def alternates(root: SExp, node: SExp, number: str) -> tuple[list[dict[str, str]], str | None]:
    """The alternate functions the embedded library symbol lists for pin ``number`` (``name``, ``type``), and the one the
    placed symbol has selected (None: the pin's own name)."""
    lib = se._lib_symbol(root, node)
    unit, style = se._unit(node), 1
    if node.find_children("body_style"):
        style = node.find_children("body_style")[0].get_int(0) or 1
    listed: list[dict[str, str]] = []
    for sub in [lib, *se._kids(lib, "symbol")] if lib is not None else []:
        if sub is not lib:
            parts = (sub.get_string(0) or "").rsplit("_", 2)
            if len(parts) < 3 or parts[1] not in ("0", str(unit)) or parts[2] not in ("0", str(style)):
                continue
        for pin in se._kids(sub, "pin"):
            if pin.find_children("number") and pin.find_children("number")[0].get_string(0) == number:
                listed += [{"name": a.get_string(0) or "", "type": str(a.children[1].value) if len(a.children) > 1 else ""} for a in se._kids(pin, "alternate")]
    return listed, _selected(node).get(number)


# --------------------------------------------------------------------------- the stub


def _finer_than_unit(root: SExp, node: SExp, number: str, stub: Stub) -> bool:
    """Whether a coordinate the joints of ``stub`` hang on is no whole unit: its wire ends and labels, the symbol ``node`` and its
    library pin ``number``. KiCad rounds each of them by itself, so what lands on one point is not claimed for these."""
    values = [v for w in stub.wires for end in se._wire_ends(w) for v in end]
    values += [v for n in (*stub.labels, node) for v in se._at(n)[:2]]
    values += [v for sub in (se._lib_symbol(root, node), *se._kids(se._lib_symbol(root, node), "symbol")) for p in se._kids(sub, "pin")
               if p.find_children("number") and p.find_children("number")[0].get_string(0) == number for v in se._at(p)[:2]]
    return any(abs(v / UNIT - round(v / UNIT)) > 1e-3 for v in values)


def _label_joins(a: Point, b: Point, p: Point) -> bool:
    """A label at ``p`` is clearly joined to the wire ``a`` to ``b``: at most one and a half of KiCad's units from it. KiCad joins
    some labels a little farther off (under about two units from a slanted wire); which ones hangs on its integer arithmetic, so
    those are not claimed here and the stub is refused."""
    ax, ay, bx, by, px, py = (round(v / UNIT) for v in (*a, *b, *p))
    dx, dy = bx - ax, by - ay
    square = dx * dx + dy * dy
    t = min(1.0, max(0.0, ((px - ax) * dx + (py - ay) * dy) / square)) if square else 0.0
    return (ax + t * dx - px) ** 2 + (ay + t * dy - py) ** 2 <= 1.5 ** 2


class Stub:
    """The wires joined end to end from ``point`` and the labels on them. ``tol`` is the distance under which two points are
    one: ``se.TOL`` to find what looks attached, ``EXACT`` for what KiCad joins (a label then joins a wire by ``_label_joins``)."""

    def __init__(self, sheet: se.Sheet, point: Point, tol: float = se.TOL) -> None:
        self.point = point
        self.tol = tol
        self.wires: list[SExp] = []
        reached, todo = [point], [point]
        while todo:
            at = todo.pop()
            for wire in sheet.wires:
                if any(wire is w for w in self.wires):
                    continue
                ends = se._wire_ends(wire)
                if not any(self._same(at, e) for e in ends):
                    continue
                self.wires.append(wire)
                fresh = [e for e in ends if not any(self._same(e, r) for r in reached)]
                reached += fresh
                todo += fresh
        self.labels = [n for n in sheet.labels if self.holds(se._at(n)[:2])]

    def _same(self, a: Point, b: Point) -> bool:
        return abs(a[0] - b[0]) <= self.tol and abs(a[1] - b[1]) <= self.tol

    def _on(self, a: Point, b: Point, p: Point) -> bool:
        """``p`` lies on the segment ``a`` to ``b``, within ``tol``."""
        dx, dy = b[0] - a[0], b[1] - a[1]
        square = dx * dx + dy * dy
        t = min(1.0, max(0.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / square)) if square else 0.0
        return self._same((a[0] + t * dx, a[1] + t * dy), p)

    def segments(self) -> list[tuple[Point, Point]]:
        ends = [se._wire_ends(w) for w in self.wires]
        return [pair for e in ends for pair in zip(e, e[1:], strict=False)]

    def holds(self, p: Point) -> bool:
        on = _label_joins if self.tol == EXACT else self._on
        return self._same(p, self.point) or any(on(a, b, p) for a, b in self.segments())

    def points(self) -> list[Point]:
        return [self.point, *(e for w in self.wires for e in se._wire_ends(w)), *(se._at(n)[:2] for n in self.labels)]


def _check_drawn(sheet: se.Sheet, node: SExp, pin: str, stub: Stub, asked: str, net: str) -> None:
    """Refuse a net found by a label drawn at ``pin`` ("U1.4") unless every wire and label drawn there is clearly joined to the pin
    by its place. Whether KiCad ties the pin to the label's text is ``_check_tied``. ``net`` is the pin's net in the netlist."""
    if _finer_than_unit(sheet.root, node, pin.removeprefix(f"{se._ref(node)}."), stub):
        raise _refuse(
            "stub_not_joined", f"the part, its pin or the wires and labels at pin {pin} have coordinates finer than KiCad's unit of 0.0001 mm; KiCad rounds each "
            "by itself, so what it joins is not certain. Open and save the sheet in KiCad, or place them on whole units first", pin=pin, net=net)
    exact = Stub(sheet, stub.point, EXACT)
    if {id(n) for n in (*exact.wires, *exact.labels)} != {id(n) for n in (*stub.wires, *stub.labels)}:
        raise _refuse(
            "stub_not_joined", f"the wires and labels drawn at pin {pin} for net {asked!r} are not all clearly joined to it (kicad-cli's netlist has the pin on {net!r}). "
            "KiCad joins pins and wire ends only at one point, and a label to a wire within about 0.0001 mm. Put the wire ends and labels exactly on each other first", pin=pin, net=net)


def _far_right(root: SExp) -> float:
    """An x well to the right of everything on the sheet: a metre is more than a pin or a bus entry reaches from its own coordinates."""
    def walk(node: SExp) -> list[float]:
        own = [node.get_float(0) or 0.0] if node.name in ("at", "xy", "start", "mid", "end", "center") else []
        return own + [x for child in node.children if not child.is_atom for x in walk(child)]

    return float(round(max([0.0, *walk(root)])) + 1000)


def _test_part(like: SExp, ref: str, labels: list[SExp], x: float) -> list[SExp]:
    """For a scratch copy: a symbol ``ref`` in the project instances of ``like``, whose pin i has a copy of ``labels[i]`` on it
    and nothing else. Returns its library symbol, the symbol and the labels."""
    text, word, num, node = write_layer.string, write_layer.symbol, write_layer.number, SExp.list
    spots = [(x, 10.0 * (i + 1)) for i in range(len(labels))]
    pins = [node("pin", word("passive"), word("line"), node("at", num(0), num(-y), num(0)), node("length", num(0)), node("name", text(f"P{i}")), node("number", text(str(i))))
            for i, (_x, y) in enumerate(spots)]
    library = node("symbol", text("boardproof:test"), node("in_bom", word("yes")), node("on_board", word("yes")),
                   node("property", text("Reference"), text("U"), node("at", num(0), num(0), num(0))), node("symbol", text("test_1_1"), *pins))
    placed = node("symbol", node("lib_id", text("boardproof:test")), node("at", num(x), num(0), num(0)), node("unit", num(1)), node("in_bom", word("yes")),
                  node("on_board", word("yes")), node("dnp", word("no")), sheet_authoring._uuid(), node("property", text("Reference"), text(ref), node("at", num(x), num(0), num(0))),
                  *(copy.deepcopy(n) for n in se._kids(like, "instances")))
    for project in [p for n in se._kids(placed, "instances") for p in se._kids(n, "project")]:
        for path in se._kids(project, "path"):
            write_layer.set_string(path.find_children("reference")[0], 0, ref)
            write_layer.set_number(path.find_children("unit")[0], 0, 1)
    copies = []
    for label, spot in zip(labels, spots, strict=True):
        twin = copy.deepcopy(label)
        se._set_at(twin, *spot)
        for old in se._kids(twin, "uuid"):
            write_layer.set_string(old, 0, str(uuid.uuid4()))
        copies.append(twin)
    return [library, placed, *copies]


def _check_tied(sheet: se.Sheet, path: Path, drawn: list[tuple[SExp, str, Stub]]) -> None:
    """Refuse unless KiCad ties each pin to every label drawn at it (``drawn``: part, pin number, stub). KiCad decides: on a
    scratch copy each label gets a twin alone on a pin of a test part, and kicad-cli's netlist must have both pins on one net. That
    fails for a label that joins nothing and for a text KiCad reads as a bus beside another label, without a rule of our own for
    how it reads texts (such rules were wrong twice)."""
    asked = [(part, number, label) for part, number, stub in drawn for label in stub.labels]
    if not asked:
        return
    taken = {r["ref"] for r in sheet_tree.placed_instances(sheet.tree)}
    ref = next(name for name in (f"PROBE{i}" for i in range(1, len(taken) + 2)) if name not in taken)
    scratch = copy.deepcopy(sheet.root)
    library, *rest = _test_part(asked[0][0], ref, [label for _p, _n, label in asked], _far_right(scratch))
    se._kids(scratch, "lib_symbols")[0].children.append(library)
    scratch.children += rest
    net_of = {node: name for name, nodes in se.read_nets(sheet.tree, path, scratch).items() for node in nodes}
    for i, (part, number, label) in enumerate(asked):
        pin, text = f"{se._ref(part)}.{number}", label.get_string(0) or ""
        here, there = se.pin_net(net_of, se._ref(part), number), net_of.get((ref, str(i)))
        if here is None or here != there:
            raise _refuse(
                "stub_not_joined", f"KiCad does not tie pin {pin} to the label {text!r} drawn there: with the same label alone on a test pin of a scratch copy, kicad-cli's netlist has "
                f"the pin on {here!r} and the test pin on {there!r}. The label may be off the pin or wire, or KiCad reads its text, or that of another label at the pin, as a bus", pin=pin, net=here, labels=[text])


def _contacts(sheet: se.Sheet, stub: Stub, own: tuple[str, str]) -> list[str]:
    """What touches ``stub`` besides itself and the pin ``own`` (symbol uuid, pin number) at its point. A crossing of two
    wires without an end on it joins nothing in KiCad and is no contact."""
    found: list[str] = []
    mine = {id(n) for n in (*stub.wires, *stub.labels)}
    points = stub.points()
    for sym in sheet.symbols:
        for pin in se.pin_positions(sheet.root, sym, with_hidden=True):
            at = (pin["x"], pin["y"])
            if stub.holds(at) and not ((se._uuid(sym), pin["number"]) == own and se._same(at, stub.point)):
                found.append(f"pin {se._ref(sym)}.{pin['number']} at {list(at)}")
    for node in sheet.sheets:
        found += [f"sheet pin {p.get_string(0)!r}" for p in se._kids(node, "pin") if stub.holds(se._at(p)[:2])]
    for node in sheet.root.children:
        if node.is_atom or id(node) in mine:
            continue
        if node.name in ("wire", "bus"):
            ends = se._wire_ends(node)
            if any(stub.holds(e) for e in ends) or any(se._segment_contains(a, b, p) for a, b in zip(ends, ends[1:], strict=False) for p in points):
                found.append(f"{node.name} {[se._round_pt(*e) for e in ends]}")
        elif node.name == "bus_entry":
            x, y, _a = se._at(node)
            size = node.find_children("size")[0]
            if stub.holds((x, y)) or stub.holds((x + size.get_float(0), y + size.get_float(1))):
                found.append(f"bus_entry at {se._round_pt(x, y)}")
        elif node.name in ("junction", "no_connect", "netclass_flag", "directive_label", *se.LABEL_TAGS):
            x, y, _a = se._at(node)
            if stub.holds((x, y)):
                text = f" {node.get_string(0)!r}" if node.name in se.LABEL_TAGS else ""
                found.append(f"{node.name}{text} at {se._round_pt(x, y)}")
    return found


def _check_readable(sheet: se.Sheet) -> None:
    """Refuse a sheet with an item whose place or effect on a net this module cannot read."""
    for node in sheet.root.children:
        if node.is_atom:
            continue
        if node.name == "rule_area":
            raise _refuse("unsupported_item", "the sheet has a rule area (it can give nets a net class by position), and whether the move changes that is not checked")
        if node.name not in _INERT and node.name not in _READ:
            raise _refuse("unsupported_item", f"the sheet has an item of the kind {node.name!r}, which this tool cannot check for a connection")
    for sym in sheet.symbols:
        if se._lib_symbol(sheet.root, sym) is None:
            raise _refuse("no_library_symbol", f"the sheet holds no library symbol for {se._ref(sym)}, so where its pins are is unknown")


# --------------------------------------------------------------------------- the move


def _turn(old: list[int], new: list[int]) -> tuple[int, int, int]:
    """``(cos, sin, angle)`` of the turn (sheet axes, y down) from the exit ``old`` to ``new``; ``angle`` is counter-clockwise
    on the screen, as KiCad stores label angles."""
    cos = old[0] * new[0] + old[1] * new[1]
    sin = old[0] * new[1] - old[1] * new[0]
    return cos, sin, {(1, 0): 0, (0, -1): 90, (-1, 0): 180, (0, 1): 270}[(cos, sin)]


def _swap_sides(node: SExp) -> None:
    words = se._raw_justify(node)
    other = {"left": "right", "right": "left"}
    if any(w in other for w in words):
        se._set_justify(node, [other.get(w, w) for w in words])


def _transform(stub: Stub, target: Point, turn: tuple[int, int, int]) -> None:
    cos, sin, angle = turn
    ox, oy = stub.point

    def place(x: float, y: float) -> Point:
        dx, dy = x - ox, y - oy
        return target[0] + cos * dx - sin * dy, target[1] + sin * dx + cos * dy

    for wire in stub.wires:
        for k, end in enumerate(se._wire_ends(wire)):
            se._set_wire_end(wire, k, *place(*end))
    for label in stub.labels:
        x, y, was = se._at(label)
        se._set_at(label, *place(x, y))
        if angle:
            now = (was + angle) % 360
            write_layer.set_number(label.find_children("at")[0], 2, now)
            if (was % 360 >= 180) != (now >= 180):  # KiCad stores 0 and 90 with left, 180 and 270 with right
                _swap_sides(label)
        for prop in se._kids(label, "property"):  # the fields of a label (sheet references, net class)
            if not prop.find_children("at"):
                continue
            px, py, pa = se._at(prop)
            se._set_at(prop, *place(px, py))
            if angle:
                turned = (pa + angle) % 360
                write_layer.set_number(prop.find_children("at")[0], 2, turned % 180)  # a field text is stored at 0 or 90
                if turned >= 180 and prop.find_children("effects"):
                    _swap_sides(prop)


def _expected(before: dict[str, frozenset], moves: list[dict[str, Any]]) -> tuple[dict[str, frozenset], Counter]:
    """The netlist the request asks for, from the netlist before it, in the form of ``_canonical``."""
    freed = [frozenset(se.pin_nodes(m["ref"], m["src"]["number"])) for m in moves]
    sources = frozenset().union(*freed)
    targets = {node: m["net"] for m in moves for node in se.pin_nodes(m["ref"], m["dst"]["number"])}
    nets = {name: frozenset(n for n in nodes if n not in sources and n not in targets) for name, nodes in before.items()}
    for node, name in targets.items():
        nets[name] |= {node}
    named, open_pins = _canonical({n: nodes for n, nodes in nets.items() if nodes or not before[n]})
    open_pins.update(left for nodes in freed if (left := nodes - set(targets)))  # the numbers of a freed stack stay on one net
    return named, open_pins


def _canonical(nets: dict[str, frozenset]) -> tuple[dict[str, frozenset], Counter]:
    """Named nets by name, and the ``unconnected-(..)`` nets, whose names follow their pins, by their pins."""
    loose = {n for n in nets if n.startswith("unconnected-(") or "/unconnected-(" in n}
    return {n: nodes for n, nodes in nets.items() if n not in loose}, Counter(nets[n] for n in loose)


def _check_markers(root: SExp, freed: list[Point], taken: list[Point]) -> None:
    """Self-check: exactly one marker on every freed pin and none on a pin that got a net."""
    markers = [se._at(n)[:2] for n in se._kids(root, "no_connect")]
    wrong = [list(p) for p in freed if sum(se._same(p, m) for m in markers) != 1] + [list(p) for p in taken if any(se._same(p, m) for m in markers)]
    if wrong:
        raise _refuse("write_not_verified", f"check no_connect_markers: the markers at {wrong} are not as planned", check="no_connect_markers")


def move_nets_to_pins(path: str, items: Any, root_sch: str | None, *, dry_run: bool) -> dict[str, Any]:
    """Move nets to other pins of their part (see the tool text)."""

    result_flags: dict[str, bool] = {}

    def mutate(sheet: se.Sheet, root: SExp) -> se.Outcome:
        asked = _parse(items)
        if sheet.standalone:
            raise _refuse("root_not_found", f"the project that holds this sheet is not known ({sheet.standalone}), so what the move changes could not be proven; pass root_sch")
        _check_readable(sheet)
        parts = {ref: _part(sheet, ref) for ref in dict.fromkeys(a[0] for a in asked)}
        pins = {ref: _pins(root, node, ref) for ref, node in parts.items()}
        nets = sheet.nets_before()
        net_of = {node: name for name, nodes in nets.items() for node in nodes}
        stubs: dict[tuple[str, str], Stub] = {}

        def stub_of(ref: str, pin: dict[str, Any]) -> Stub:
            key = (ref, pin["number"])
            if key not in stubs:
                stubs[key] = Stub(sheet, (pin["x"], pin["y"]))
            return stubs[key]

        moves: list[dict[str, Any]] = []
        already: list[dict[str, str]] = []
        drawn: list[tuple[SExp, str, Stub]] = []  # what a label drawn at a pin was taken for, to be proven by ``_check_tied``
        used: dict[str, list[tuple[str, str]]] = {"src": [], "dst": []}
        for ref, net, to, frm in asked:
            on = sorted(number for number, found in pins[ref].items()
                        if se.pin_net(net_of, ref, number) == net or any(n.get_string(0) == net for p in found for n in stub_of(ref, p).labels))
            if frm is not None and frm not in on:
                _one_pin(root, parts[ref], pins[ref], ref, frm)
                raise _refuse("net_not_on_pin", f"net {net!r} is not on pin {ref}.{frm} (it is on, or drawn at: {', '.join(on) or 'no pin of the part'})", pins=on)
            if not on:
                raise _refuse("net_not_on_part", f"net {net!r} is on no pin of {ref} (give the label text or the netlist name)", not_found=[net])
            if frm is None and len(on) > 1:
                raise _refuse("net_on_several_pins", f"net {net!r} is on, or drawn at, the pins {', '.join(on)} of {ref}; name the one to move with from_pin", pins=on)
            src, dst = _one_pin(root, parts[ref], pins[ref], ref, frm or on[0]), _one_pin(root, parts[ref], pins[ref], ref, to)
            for pin in (src, dst):
                if se.pin_net(net_of, ref, pin["number"]) is None:
                    raise _refuse("pin_not_in_netlist", f"pin {ref}.{pin['number']} is not in kicad-cli's netlist of the project (or is a stack in brackets whose numbers are not all on one net), so the move could not be proven")
            used["src"].append((ref, src["number"]))
            used["dst"].append((ref, dst["number"]))
            if src is dst:
                now = se.pin_net(net_of, ref, to)
                if now != net:  # found by a label drawn there, which says nothing until KiCad joins it
                    _check_drawn(sheet, parts[ref], f"{ref}.{to}", stub_of(ref, src), net, now)
                    drawn.append((parts[ref], to, stub_of(ref, src)))
                already.append({"reference": ref, "net": now, "pin": to})
                continue
            moves.append({"ref": ref, "asked": net, "net": se.pin_net(net_of, ref, src["number"]), "src": src, "dst": dst, "stub": stub_of(ref, src)})

        for end, what in (("src", "has its net asked for twice"), ("dst", "is the new pin of two nets")):
            twice = [f"{r}.{n}" for (r, n), k in Counter(used[end]).items() if k > 1]
            if twice:
                raise _refuse("invalid_spec", f"pin {', '.join(twice)} {what} in this call")

        sources = {(m["ref"], m["src"]["number"]) for m in moves}
        targets = {(m["ref"], m["dst"]["number"]) for m in moves}
        marker_at: dict[tuple[str, str], SExp] = {}
        open_unmarked = 0
        for m in moves:
            ref, number = m["ref"], m["dst"]["number"]
            own = (se._uuid(parts[ref]), m["src"]["number"])
            if not m["stub"].labels:
                raise _refuse("net_has_no_label", f"nothing names net {m['net']!r} at pin {ref}.{own[1]}: its wires carry no label, so they are not a stub that can be moved")
            _check_drawn(sheet, parts[ref], f"{ref}.{own[1]}", m["stub"], m["asked"], m["net"])
            drawn.append((parts[ref], own[1], m["stub"]))
            if touching := _contacts(sheet, m["stub"], own):
                raise _refuse(
                    "stub_not_free", f"the wires and labels of net {m['asked']!r} at pin {ref}.{own[1]} are not a stub of their own, they also touch: {', '.join(touching[:10])}",
                    net=m["asked"], pin=f"{ref}.{own[1]}", touches=touching[:se.MAX_LISTED])
            if (ref, number) in sources:
                continue
            name = se.pin_net(net_of, ref, number)
            if not no_connects._is_open(name, nets[name], se.pin_nodes(ref, number)):
                raise _refuse("target_pin_not_free", f"pin {ref}.{number} is on net {name!r}, which this call does not move away", pin=f"{ref}.{number}", net=name)
            if m["dst"]["type"] == "no_connect":
                raise _refuse("target_pin_is_no_connect", f"pin {ref}.{number} has the electrical type no_connect in its symbol", pin=f"{ref}.{number}")
            here = [n for n in sheet.no_connects if se._same(se._at(n)[:2], (m["dst"]["x"], m["dst"]["y"]))]
            if len(here) > 1:
                raise _refuse("target_pin_not_free", f"pin {ref}.{number} has {len(here)} no-connect markers on it", pin=f"{ref}.{number}")
            if here:
                marker_at[(ref, number)] = here[0]
            elif m["dst"]["type"] != "free":  # ERC never reports an open pin of the type free
                open_unmarked += 1

        _check_tied(sheet, Path(path), drawn)
        outcome = se.Outcome(no_change=not moves, check_nets=bool(moves), pins_stay=True)
        listed = []
        for m in moves:
            turn = _turn(m["src"]["exit"], m["dst"]["exit"])
            _transform(m["stub"], (m["dst"]["x"], m["dst"]["y"]), turn)
            outcome.changed |= {se._uuid(n) for n in (*m["stub"].wires, *m["stub"].labels)}
            functions, chosen = alternates(root, parts[m["ref"]], m["dst"]["number"])
            listed.append({
                "reference": m["ref"], "net": m["net"],
                "from_pin": {k: m["src"][k] for k in ("number", "name", "type")},
                "to_pin": {**{k: m["dst"][k] for k in ("number", "name", "type")}, "at": se._round_pt(m["dst"]["x"], m["dst"]["y"]),
                           "alternate_functions": functions, "selected_alternate": chosen},
                "turned": turn[2], "wires": len(m["stub"].wires), "labels": [n.get_string(0) for n in m["stub"].labels]})

        # the markers of the new pins go to the freed pins, the own one first; a freed pin left without one gets a new one
        freed = [m for m in moves if (m["ref"], m["src"]["number"]) not in targets]
        given = {id(m): marker_at.pop((m["ref"], m["dst"]["number"]), None) for m in freed}
        spare = list(marker_at.values())
        marked = []
        for m in freed:
            at = (m["src"]["x"], m["src"]["y"])
            node = given[id(m)] or (spare.pop() if spare else None)
            if node is not None:
                se._set_at(node, *at)
                outcome.changed.add(se._uuid(node))
            else:
                node = no_connects.marker_node(*at)
                root.children.append(node)
                outcome.added.add(se._uuid(node))
            marked.append({"reference": m["ref"], "pin": m["src"]["number"], "name": m["src"]["name"], "type": m["src"]["type"], "at": se._round_pt(*at),
                           "marker": "added" if se._uuid(node) in outcome.added else "moved"})
        _check_markers(root, [(m["src"]["x"], m["src"]["y"]) for m in freed], [(m["dst"]["x"], m["dst"]["y"]) for m in moves])

        after = se.Sheet(root)
        for m in moves:
            landed = Stub(after, (m["dst"]["x"], m["dst"]["y"]))
            touching = _contacts(after, landed, (se._uuid(parts[m["ref"]]), m["dst"]["number"]))
            touching += [f"{n.name} of another net" for n in (*landed.wires, *landed.labels) if all(n is not o for o in (*m["stub"].wires, *m["stub"].labels))]
            if touching:
                raise _refuse(
                    "target_place_not_free", f"at pin {m['ref']}.{m['dst']['number']} the wires and labels of net {m['asked']!r} would touch: {', '.join(touching[:10])}; "
                    "make room there first", net=m["asked"], pin=f"{m['ref']}.{m['dst']['number']}", touches=touching[:se.MAX_LISTED])

        silenced = [f"{e['reference']}.{e['pin']} ({e['type']})" for e in marked if e["type"] in no_connects._SILENCING_TYPES]
        outcome.report = {
            "moved": listed, "count": len(listed), "already_there": already, "freed_pins": marked,
            "silenced_other_erc": {"count": len(silenced), "pins": silenced,
                                   "note": "the marker also silences the ERC types pin_not_driven (input) and power_pin_not_driven (power_in) for these freed pins"},
            "erc_grown": {},
        }
        if not moves:
            outcome.report["note"] = "every net is on its pin already; nothing was written"
            return outcome
        outcome.compare = lambda _before, _after, _removed: [
            {"type": "moved", "net": m["net"], "from": f"{m['ref']}.{m['src']['number']}", "to": f"{m['ref']}.{m['dst']['number']}"} for m in moves]

        def check(before: dict[str, frozenset], now: dict[str, frozenset]) -> None:
            want, got = _expected(before, moves), _canonical(now)
            if want != got:
                names = sorted(n for n in want[0].keys() | got[0].keys() if want[0].get(n) != got[0].get(n))
                loose = sorted(f"{r}.{p}" for nodes in ((want[1] - got[1]) + (got[1] - want[1])) for r, p in nodes)
                raise _refuse(
                    "write_not_verified", "check netlist: kicad-cli's netlist of the edited sheet is not the old one with the asked pins exchanged "
                    f"(nets that differ: {names[:10]}, open pins that differ: {loose[:10]})", check="netlist", nets=names[:se.MAX_LISTED], open_pins=loose[:se.MAX_LISTED])
            grown, checked = _erc(sheet, root, open_unmarked)
            result_flags.update(erc_open_pins_checked=checked)
            outcome.report["erc_grown"].update(grown)

        outcome.post_check = check
        return outcome

    result = se.run(path, root_sch, mutate, allow_connectivity_change=True, dry_run=dry_run)
    if result.get("ok"):
        result.update(result_flags)
    if result.get("ok") and dry_run:
        result["would_move"] = result.pop("moved")
    return result


def _open_pins_ignored(root_sheet: Path) -> bool | None:
    """Whether the project sets the ERC check ``pin_not_connected`` to ignore; None when its .kicad_pro does not read."""
    project = root_sheet.with_suffix(".kicad_pro")
    if not project.is_file():
        return False  # KiCad's default severities
    try:
        return json.loads(project.read_text(encoding="utf-8")).get("erc", {}).get("rule_severities", {}).get("pin_not_connected") == "ignore"
    except (OSError, ValueError, AttributeError):
        return None


def _erc(sheet: se.Sheet, new: SExp, expected_drop: int) -> tuple[dict[str, int], bool]:
    """The ERC self-check. Returns the violation types that grew and are no sign of a failed move, and whether ERC checks open
    pins in this project. Where the project ignores that check the markers are proven by their places alone (``_check_markers``)."""

    def by_type(census: Counter) -> Counter:
        out: Counter = Counter()
        for (kind, _severity), n in census.items():
            out[kind] += n
        return out

    ignored = _open_pins_ignored(sheet.tree.root)
    if ignored:
        expected_drop = 0
    before, after = by_type(sheet.erc_for(None)), by_type(sheet.erc_for(new))
    grown = {k: after[k] - before[k] for k in sorted(after) if after[k] > before[k]}
    drop = before["pin_not_connected"] - after["pin_not_connected"]
    bad = {k: n for k, n in grown.items() if k in _ERC_FORBIDDEN}
    if drop != expected_drop or bad:
        raise _refuse(
            "write_not_verified", f"check erc: kicad-cli's ERC of the edited sheet shows {drop} fewer pin_not_connected, {expected_drop} were expected, and "
            f"violation types that must not grow grew: {bad or 'none'}", check="erc", expected_drop=expected_drop, erc_drop=drop, erc_grown=grown)
    return grown, ignored is False
