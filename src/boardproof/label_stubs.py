"""A label never sits directly on a pin (GitHub issue 523): find it, stub it, and prove that the nets stay.

The rule: at least one schematic grid pitch (``MIN_STUB_MM``, 1.27 mm) of wire lies between a visible pin of a part (or of a
hierarchical sheet symbol) and a net label of any kind. Three users share this module and so one measure of that distance:

- ``find_overlaps`` kind ``label_on_pin`` (``nearest_pin``);
- ``propose_label_stubs`` / ``confirm_label_stubs``: the bulk fix of one sheet (``Planner``, the pipeline ``sheet_editing.run``);
- the defaults of ``add_labels`` (``plan_specs``, ``SpecStubs``) and of ``connect_pins`` for ``net_label`` (``label_spot``).

``add_labels`` stubs a label that lands on a pin only: one placed on a wire under 1.27 mm from a pin stays there, and ``find_overlaps`` reports it.

What a stub is: the label moves outward along the pin's own axis (raw library angle, turned and mirrored with the symbol; the side
of the edge for a sheet pin) and a wire joins the pin to it. A pin that already has a straight wire of at least 1.27 mm gets no
second one: the label slides along that wire. A stub touches nothing: no pin, label, junction, marker, directive, wire, bus (a crossing
counts) or body of another part, and it enters no rule area its pin is not in. Lengths are tried from the wanted one down to 1.27 mm;
when none is free the pin is blocked, with the reason. A name KiCad may read as a bus is blocked too: a stub is a plain wire. So is every
pin of a sheet that holds an item kind this module does not know (``_CONNECTS_NOTHING``, ``_READ``: the kinds of KiCad 10's sheet parser).

The proof: kicad-cli's netlist with the stubs equals the netlist with the labels on the pins, net name by net name, pin by pin and net
class by net class, and the geometry of the staged sheet is read again (each label off the pins and joined to its pin by wire).
"""

from __future__ import annotations

import heapq
import math
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import checkpoint, pin_wiring, sheet_authoring, sheet_tree, write_layer
from boardproof import sheet_editing as se
from boardproof.sheet_authoring import SheetAuthoringError

MIN_STUB_MM = se.GRID  # one schematic grid pitch, the shortest wire between a pin and its label
DEFAULT_STUB_MM = 2 * se.GRID

Point = tuple[float, float]
Wire = tuple[Point, Point]


# --------------------------------------------------------------------------- how far a label is from a pin


def wire_steps(at: Point, wires: list[Wire], junctions: list[Point], label: bool = False) -> list[tuple[float, Point]]:
    """``(length, point)`` of every point one wire away from ``at``. KiCad joins wires where their ends meet or where a junction sits;
    a label also joins the wire whose middle it sits on (``label``)."""
    dotted = label or any(se._same(at, j) for j in junctions)
    out = []
    for a, b in wires:
        if not (se._same(at, a) or se._same(at, b) or (dotted and se._segment_contains(a, b, at))):
            continue
        for point in (a, b, *(j for j in junctions if se._segment_contains(a, b, j))):
            if not se._same(point, at):
                out.append((math.hypot(point[0] - at[0], point[1] - at[1]), point))
    return out


def nearest_pin(at: Point, pins: list[Point], wires: list[Wire], junctions: list[Point], limit: float = MIN_STUB_MM) -> tuple[float, int] | None:
    """``(wire length, index into pins)`` of the pin nearest to a label at ``at`` along the wires, when that is less than ``limit``
    (0 when the label sits on the pin), else None."""
    heap: list[tuple[float, Point]] = [(0.0, at)]
    seen: list[Point] = []
    while heap:
        length, point = heapq.heappop(heap)
        if any(se._same(point, s) for s in seen):
            continue
        seen.append(point)
        for i, pin in enumerate(pins):
            if se._same(pin, point):
                return length, i
        for step, far in wire_steps(point, wires, junctions, label=len(seen) == 1):
            if length + step < limit - se.TOL:
                heapq.heappush(heap, (length + step, far))
    return None


# --------------------------------------------------------------------------- the pins and bodies of a sheet

_EXIT_BY_ANGLE = {0: (1, 0), 90: (0, -1), 180: (-1, 0), 270: (0, 1)}  # a sheet pin's stored angle: right, top, left, bottom edge (issue 91)


@dataclass
class Pin:
    """A visible pin of a part or a pin of a sheet symbol; power symbols have none here."""

    name: str                       # "R1.2", or the sheet symbol pin's own text
    point: Point
    exit: tuple[int, int] | None    # the axis direction on the sheet (y down) in which a wire leaves the pin
    owner: str                      # uuid of the symbol or sheet symbol
    kind: str                       # "symbol" or "sheet"
    number: str = ""
    refs: tuple[str, ...] = ()      # every reference the symbol carries: its property and its per-use instance data


@dataclass
class Body:
    name: str
    uuid: str
    box: tuple[float, float, float, float]


def _references(symbol: SExp) -> tuple[str, ...]:
    refs = [se._ref(symbol)]
    for block in symbol.find_children("instances"):
        for project in block.find_children("project"):
            for use in project.find_children("path"):
                refs += [r.get_string(0) or "" for r in use.find_children("reference")]
    return tuple(dict.fromkeys(refs))


def read_parts(root: SExp) -> tuple[list[Pin], list[Body], list[str]]:
    """The pins a label must keep away from, the boxes a stub must not enter, and the symbols whose library geometry is not
    in the sheet file (their pins are unknown)."""
    from boardproof import sheet_align, sheet_overlaps  # lazy: sheet_overlaps imports this module

    pins: list[Pin] = []
    bodies: list[Body] = []
    unread: list[str] = []
    for sym in se._kids(root, "symbol"):
        if not sym.find_children("lib_id"):
            continue
        ref, uid = se._ref(sym), se._uuid(sym)
        box = sheet_align.symbol_box(root, sym)
        if box is None:
            unread.append(ref or uid)
            continue
        bodies.append(Body(ref, uid, box))
        if sheet_overlaps._is_power(root, sym):
            continue
        refs = _references(sym)
        pins += [Pin(f"{ref}.{p['number']}", (p["x"], p["y"]), tuple(p["exit"]), uid, "symbol", p["number"], refs)
                 for p in se.pin_positions(root, sym, with_exit=True, with_hidden=True) if not p["hidden"]]
    for node in se._kids(root, "sheet"):
        x, y, _a = se._at(node)
        size = node.find_children("size")[0]
        uid = se._uuid(node)
        bodies.append(Body("sheet symbol", uid, (x, y, x + size.get_float(0), y + size.get_float(1))))
        for pin in se._kids(node, "pin"):
            px, py, angle = se._at(pin)
            pins.append(Pin(pin.get_string(0) or "", (px, py), _EXIT_BY_ANGLE.get(int(round(angle)) % 360), uid, "sheet"))
    return pins, bodies, unread


# --------------------------------------------------------------------------- what else a sheet holds

# The top-level kinds KiCad 10's ParseSchematic reads. A kind in neither set blocks every stub of the sheet.
_CONNECTS_NOTHING = frozenset({
    "version", "generator", "generator_version", "host", "uuid", "paper", "page", "title_block", "lib_symbols", "group", "image", "polyline",
    "arc", "circle", "rectangle", "bezier", "text", "text_box", "table", "sheet_instances", "symbol_instances", "bus_alias", "embedded_fonts",
    "embedded_files"})
_READ = frozenset({"symbol", "sheet", "junction", "no_connect", "bus_entry", "wire", "bus", *se.LABEL_TAGS, "netclass_flag", "directive_label", "rule_area"})

_ESCAPE = re.compile(r"(?<![~_^$])\{(?:dblquote|quote|lt|gt|backslash|slash|bar|comma|colon|space|dollar|tab|return)\}")  # {brace} is an opening brace
_MARKUP = re.compile(r"[~_^]\{([^{}]*)\}")  # overbar, subscript and superscript
_RANGE = re.compile(r"\[\d*\.\.")


def may_be_bus(text: str) -> bool:
    """False only for a name that is proven to be no bus. KiCad's ``ParseBusGroup`` needs an opening brace that no ``~``, ``_`` or ``^``
    precedes, and ``ParseBusVector`` a ``[`` with digits or nothing up to ``..``. So a name whose braces are all markup (``~{RESET}``)
    or escapes (``{slash}``), and that has no such ``[``, is none. Every other brace counts, that of a text variable (its value may be a
    bus name) included, and so does a range KiCad rejects further on (``D[3..0]X``)."""
    plain = _ESCAPE.sub(" ", text)
    while (shorter := _MARKUP.sub(r"(\1)", plain)) != plain:  # the closing mark stays: in ~{X_}{A B} the second brace is no markup
        plain = shorter
    return "{" in plain or _RANGE.search(plain) is not None


def directive_points(root: SExp) -> list[Point]:
    """Where the net class directives join a wire."""
    return [se._at(n)[:2] for tag in ("netclass_flag", "directive_label") for n in se._kids(root, tag)]


def rule_areas(root: SExp) -> list[list[Point]]:
    """The corner points of every rule area (an arc of an outline by its three points)."""
    out = []
    for area in se._kids(root, "rule_area"):
        for line in area.find_children("polyline"):
            points = []
            for pts in line.find_children("pts"):
                for node in pts.children:
                    corners = [node] if node.name == "xy" else [k for k in node.children if not k.is_atom]
                    points += [(c.get_float(0), c.get_float(1)) for c in corners]
            out.append(points)
    return out


def _in_area(point: Point, area: list[Point]) -> bool:
    """Inside the outline or on it."""
    inside = False
    for a, b in zip(area, [*area[1:], area[0]], strict=True):
        if se._segment_contains(a, b, point):
            return True
        if (a[1] > point[1]) != (b[1] > point[1]) and point[0] < a[0] + (point[1] - a[1]) * (b[0] - a[0]) / (b[1] - a[1]):
            inside = not inside
    return inside


def _enters(a: Point, b: Point, area: list[Point]) -> bool:
    """Whether the segment ``a`` to ``b`` touches the area."""
    if _in_area(a, area) or _in_area(b, area) or any(se._segment_contains(a, b, corner) for corner in area):
        return True

    def side(p: Point, q: Point, r: Point) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    return any(side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0 for c, d in zip(area, [*area[1:], area[0]], strict=True))


# --------------------------------------------------------------------------- planning


@dataclass
class Stub:
    """One stub: the labels of one pin point go to ``to``; ``wire`` is the new wire's ends, None when the label slides along a wire."""

    pin: Point
    pins: list[Pin]
    to: Point
    length: float
    wire: Wire | None

    def report(self) -> dict[str, Any]:
        return {"pin": self.pins[0].name, "from": se._round_pt(*self.pin), "to": se._round_pt(*self.to), "length": se._r(self.length),
                "wire_drawn": self.wire is not None}


class Blocked(Exception):
    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def lengths(longest: float) -> list[float]:
    """The lengths to try: ``longest``, then one grid pitch less each time, the last one exactly ``MIN_STUB_MM``."""
    out = []
    while longest > MIN_STUB_MM + se.TOL:
        out.append(longest)
        longest -= se.GRID
    return [*out, MIN_STUB_MM]


class Planner:
    """Plans stubs on one sheet; every stub it returns is an obstacle for the next one."""

    def __init__(self, root: SExp, taken: list[tuple[str, Point]] | None = None) -> None:
        self.sheet = se.Sheet(root)
        world = pin_wiring.World(self.sheet)
        world.connectors += taken or []
        self.buses: list[Wire] = []  # pin_wiring.World does not know buses: a stub neither touches nor crosses one
        for node in se._kids(root, "bus"):
            ends = se._wire_ends(node)
            self.buses += list(zip(ends, ends[1:], strict=False))
        for node in se._kids(root, "bus_entry"):
            (x, y, _a), size = se._at(node), node.find_children("size")[0]
            world.connectors += [("bus entry", (x, y)), ("bus entry", (x + size.get_float(0), y + size.get_float(1)))]
        world.connectors += [("net class directive", at) for at in directive_points(root)]
        self.areas = rule_areas(root)
        self.unknown = sorted({n.name for n in root.children if not n.is_atom and n.name not in _READ and n.name not in _CONNECTS_NOTHING})
        self._connectors, self._wires = tuple(world.connectors), tuple(world.wires)
        self.world = world
        self.junctions = [se._at(j)[:2] for j in self.sheet.junctions]
        self.pins, self.bodies, self.unread = read_parts(root)
        self.points = [p.point for p in self.pins]

    def reset(self) -> None:
        self.world.connectors, self.world.wires = list(self._connectors), list(self._wires)

    def segments(self) -> list[Wire]:
        return [(a, b) for _u, a, b in self.world.wires]

    def near(self, at: Point) -> Point | None:
        """The pin point a label at ``at`` sits on, or is joined to by less than one grid pitch of wire."""
        hit = nearest_pin(at, self.points, self.segments(), self.junctions)
        return None if hit is None else self.points[hit[1]]

    def pins_at(self, point: Point) -> list[Pin]:
        return [p for p in self.pins if se._same(p.point, point)]

    def _run(self, point: Point, way: tuple[int, int]) -> tuple[float, list[int]]:
        """How far straight wires joined to ``point`` run in direction ``way``, and which wires those are."""
        reach, used = 0.0, []
        while True:
            at = (point[0] + way[0] * reach, point[1] + way[1] * reach)
            dotted = any(se._same(at, j) for j in self.junctions)
            best = reach
            for i, (_u, a, b) in enumerate(self.world.wires):
                if not (se._same(at, a) or se._same(at, b) or (dotted and se._segment_contains(a, b, at))):
                    continue
                for end in (a, b):
                    if pin_wiring._dir(at, end) == way:
                        best = max(best, (end[0] - point[0]) * way[0] + (end[1] - point[1]) * way[1])
                        used.append(i)
            if best <= reach + se.TOL:
                return reach, used
            reach = best

    def _slide_problem(self, to: Point, used: list[int]) -> str | None:
        """Why a label cannot sit at ``to`` on the wires ``used``: it would join something they are not joined to, or sit on another item."""
        for what, at in self.world.connectors:
            if what != "junction" and se._same(at, to):
                return f"{what} at {se._round_pt(*to)}"
        if any(se._segment_contains(a, b, to) for a, b in self.buses):
            return f"a bus at {se._round_pt(*to)}"
        dotted = any(se._same(to, j) for j in self.junctions)
        ends_here = any(se._same(to, e) for i in used for e in self.world.wires[i][1:])
        for i, (uid, a, b) in enumerate(self.world.wires):
            if i in used or dotted or not se._segment_contains(a, b, to):
                continue
            if not (ends_here and (se._same(a, to) or se._same(b, to))):
                return f"wire {uid} at {se._round_pt(*to)}"
        return None

    def _wire_problem(self, start: Point, to: Point, owners: set[str]) -> str | None:
        """What a new wire from ``start`` to a label at ``to`` would touch, cross or enter; ``owners``: the parts it may run beside,
        those whose pin points this way."""
        found = self.world.blockers([start, to], start, start)
        if found:
            return f"{found[0]['what']} at {found[0]['at']}"
        crossed = self.world.crossed([start, to])
        if crossed:
            return f"wire {crossed[0]} (crossed)"
        for a, b in self.buses:
            touching = any(se._segment_contains(a, b, p) for p in (start, to)) or any(se._segment_contains(start, to, p) for p in (a, b))
            if touching or pin_wiring._crossing(start, to, a, b):
                return f"a bus at {se._round_pt(*a)} to {se._round_pt(*b)}"
        if any(_enters(start, to, area) and not _in_area(start, area) for area in self.areas):
            return "a rule area"
        from boardproof import sheet_overlaps  # lazy: sheet_overlaps imports this module

        for body in self.bodies:
            inner = sheet_overlaps._shrink(body.box, sheet_overlaps.BODY_MM)
            if body.uuid not in owners and inner is not None and sheet_overlaps._length_inside(start, to, inner) > se.TOL:
                return f"the body of {body.name}"
        return None

    def plan(self, point: Point, labels_at: list[Point], longest: float, texts: tuple[str, ...] = ()) -> Stub:
        """The stub for the labels ``texts`` at ``labels_at`` that belong to the pin point ``point``; raises ``Blocked``."""
        pins = self.pins_at(point)
        if self.unknown:
            raise Blocked([f"the sheet holds items of a kind this tool does not know ({', '.join(self.unknown)})"])
        for text in (*texts, *(p.name for p in pins if p.kind == "sheet")):
            if may_be_bus(text):
                raise Blocked([f"KiCad may read {text!r} as a bus, which needs a bus line and not a wire; draw it in KiCad"])
        wires = self.segments()
        dotted = any(se._same(point, j) for j in self.junctions)
        if not dotted and any(se._segment_contains(a, b, point) and not se._same(a, point) and not se._same(b, point) for a, b in wires):
            raise Blocked(["a wire runs over the pin without ending there or having a junction"])
        touching = [(a, b) for a, b in wires if se._segment_contains(a, b, point)]
        ways = {pin_wiring._dir(point, end) for a, b in touching for end in (a, b) if not se._same(end, point)}
        exits = list(dict.fromkeys(p.exit for p in pins if p.exit is not None))
        reasons: list[str] = [] if exits else ["the direction of the pin is not known"]
        for way in [*exits, *sorted(w for w in ways if w is not None and w not in exits)]:
            reach, used = self._run(point, way)

            def out(length: float, way: tuple[int, int] = way) -> Point:
                return (se._r(point[0] + way[0] * length), se._r(point[1] + way[1] * length))

            slide = reach >= MIN_STUB_MM - se.TOL
            if slide:
                tries = [v for v in lengths(longest) if v <= reach + se.TOL]
            elif way not in exits:
                continue
            elif ways - {way}:
                reasons.append("the pin already has a wire in another direction and none of 1.27 mm to put the label on")
                continue
            else:
                tries = lengths(longest)
            start = out(reach)
            for length in tries:
                to = out(length)
                if not all(se._segment_contains(point, to, at) for at in labels_at):
                    reasons.append("the short wire the label sits on does not run along the pin axis")
                    break
                if slide:
                    problem = self._slide_problem(to, used)
                else:
                    problem = self._wire_problem(start, to, {p.owner for p in pins if p.exit == way})
                    if problem is None and reach > 0 and any(se._same(e, start) for i, w in enumerate(wires) if i not in used for e in w):
                        problem = f"the short wire of the pin ends on another wire at {se._round_pt(*start)}"
                if problem is None:
                    hit = nearest_pin(to, self.points, wires if slide else [*wires, (start, to)], self.junctions)
                    problem = None if hit is None else f"pin {self.pins[hit[1]].name} is only {se._r(hit[0])} mm of wire away from {se._round_pt(*to)}"
                if problem is None:
                    return Stub(point, pins, to, length, None if slide else (start, to))
                reasons.append(f"{se._r(length)} mm to {se._round_pt(*to)}: {problem}")
        raise Blocked(list(dict.fromkeys(reasons)))

    def keep(self, stub: Stub, text: str) -> None:
        if stub.wire is not None:
            self.world.wires.append(("of a stub of this call", *stub.wire))
        self.world.connectors.append((f"label {text!r} of this call", stub.to))

    def batch(self, groups: list[tuple[Point, list[Point], tuple[str, ...]]], longest: float) -> tuple[dict[int, Stub], dict[int, list[str]]]:
        """Stubs for all ``groups`` (pin point, label points, label texts): ``(planned, blocked)`` by index. Two pins that face each
        other may both fit with shorter stubs only, so every length is tried as the longest one; the plan that blocks the fewest wins."""
        best: tuple[dict[int, Stub], dict[int, list[str]]] | None = None
        for cap in lengths(longest):
            self.reset()
            planned: dict[int, Stub] = {}
            blocked: dict[int, list[str]] = {}
            for i, (point, labels_at, texts) in enumerate(groups):
                try:
                    planned[i] = self.plan(point, labels_at, cap, texts)
                    self.keep(planned[i], texts[0])
                except Blocked as exc:
                    blocked[i] = exc.reasons
            if best is None or len(blocked) < len(best[1]):
                best = (planned, blocked)
            if not blocked:
                break
        assert best is not None
        return best


# --------------------------------------------------------------------------- the self-check of a staged sheet


def staged_problems(root: SExp, moved: list[tuple[str, Stub]]) -> list[str]:
    """What is wrong with the staged sheet, read again from its raw nodes: each label ``(uuid, stub)`` is at the end of its stub,
    at least one grid pitch of wire from every pin and joined to its own pin by wire."""
    planner = Planner(root)
    at = {se._uuid(node): se._at(node)[:2] for node in planner.sheet.labels}
    problems = []
    for uid, stub in moved:
        where = at.get(uid)
        if where is None or not se._same(where, stub.to):
            problems.append(f"the label of pin {stub.pins[0].name} is at {where}, not at {se._round_pt(*stub.to)}")
        elif planner.near(where) is not None:
            problems.append(f"the label of pin {stub.pins[0].name} is still on a pin or under {MIN_STUB_MM} mm of wire from one")
        elif nearest_pin(where, [stub.pin], planner.segments(), planner.junctions, limit=stub.length + 1.0) is None:
            problems.append(f"no wire joins the label at {se._round_pt(*where)} to pin {stub.pins[0].name}")
    return problems


def net_differences(before: dict[str, Any], after: dict[str, Any], _removed: Any = None) -> list[dict[str, Any]]:
    """Every net whose name or pins differ between two netlists (net name -> its nodes); empty when they are equal."""
    out = []
    for name in sorted(before.keys() | after.keys()):
        if before.get(name) != after.get(name):
            out.append({"type": "net_differs", "net": name, "before": _pins(before.get(name)), "after": _pins(after.get(name))})
    return out


def _pins(nodes: Any) -> list[str] | None:
    return None if nodes is None else sorted(f"{r}.{p}" for r, p in nodes)


def unproven_pins(stub: Stub, nodes: set[tuple[str, str]]) -> list[str]:
    """The symbol pins of ``stub`` that kicad-cli's netlist does not list, so it cannot show that they keep their net. A sheet pin
    is no node of any netlist; its stub rests on the geometry check and on the unchanged nets."""
    return [p.name for p in stub.pins if p.kind == "symbol" and not any((ref, p.number) in nodes for ref in p.refs)]


# --------------------------------------------------------------------------- the bulk fix of one sheet

_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "drift_detected: a file of the project changed since the proposal; propose again"
MAX_STUB_MM = 25.4


def _clock() -> float:
    return time.monotonic()


def _shift(label: SExp, to: Point) -> None:
    """Move a label and the texts it carries (a global label's sheet references)."""
    x, y, _a = se._at(label)
    se._set_at(label, *to)
    for prop in se._kids(label, "property"):
        if prop.find_children("at"):
            px, py, _pa = se._at(prop)
            se._set_at(prop, px + to[0] - x, py + to[1] - y)


def _fix(selectors: Any, stub_mm: float):
    """The ``mutate`` of ``sheet_editing.run``: every (selected) label on a pin goes to the end of a stub."""

    def mutate(sheet: se.Sheet, root: SExp) -> se.Outcome:
        chosen = sheet.labels if selectors is None else se.select(sheet, "label", selectors)
        planner = Planner(root)
        groups: list[tuple[Point, list[SExp]]] = []
        off = 0
        for label in chosen:
            point = planner.near(se._at(label)[:2])
            if point is None:
                off += 1
                continue
            group = next((g for g in groups if se._same(g[0], point)), None)
            if group is None:
                groups.append((point, [label]))
            else:
                group[1].append(label)
        planned, blocked = planner.batch([(p, [se._at(n)[:2] for n in nodes], tuple(n.get_string(0) or "" for n in nodes)) for p, nodes in groups], stub_mm)
        outcome = se.Outcome(no_change=True, check_nets=False, compare=net_differences, keep_classes=True, pins_stay=True)
        nodes_before = {node for nodes in sheet.nets_before().values() for node in nodes} if planned else set()
        for i in list(planned):  # what the netlist cannot show is not moved
            if missing := unproven_pins(planned[i], nodes_before):
                blocked[i] = [f"kicad-cli's netlist does not list {', '.join(missing)} (not annotated, or excluded from the board), so its net cannot be compared"]
                del planned[i]
        moved, listed = [], []
        for i, stub in sorted(planned.items()):
            uid = None
            if stub.wire is not None:
                node = pin_wiring.wire_node(*stub.wire)
                root.children.append(node)
                uid = se._uuid(node)
                outcome.added.add(uid)
            for label in groups[i][1]:
                was = se._round_pt(*se._at(label)[:2])
                _shift(label, stub.to)
                outcome.changed.add(se._uuid(label))
                moved.append((se._uuid(label), stub))
                listed.append({"text": label.get_string(0), "uuid": se._uuid(label), **stub.report(), "from": was, "wire": uid})
        if problems := staged_problems(root, moved):
            raise SheetAuthoringError("write_not_verified", "check stub_reaches_label: " + "; ".join(problems[:10]) + "; nothing was written",
                                      check="stub_reaches_label", problems=problems[:se.MAX_LISTED])
        if moved:
            outcome.no_change, outcome.check_nets = False, True
        outcome.report = {
            "moved": listed, "count": len(listed), "wires_added": len(outcome.added), "stub_mm": stub_mm,
            "blocked": [{"text": n.get_string(0), "uuid": se._uuid(n), "pin": planner.pins_at(groups[i][0])[0].name, "at": se._round_pt(*se._at(n)[:2]),
                         "reasons": reasons} for i, reasons in sorted(blocked.items()) for n in groups[i][1]],
            "labels_read": len(chosen), "not_on_a_pin": off, "unread_symbols": planner.unread,
        }
        return outcome

    return mutate


def _no_override(result: dict[str, Any]) -> dict[str, Any]:
    """The refusal of ``sheet_editing.run`` without the parameter it names: these tools have no ``allow_connectivity_change``."""
    if result.get("code") == "connectivity_changed":
        result["reason"] = result["reason"].split(" Check the list")[0] + " This tool has no way to allow it; narrow selectors or try another stub_mm."
    return result


def _finish(result: dict[str, Any]) -> dict[str, Any]:
    """``partial`` and ``ok`` false when a label stays on a pin or a symbol's pins are unknown: never reported as all fixed."""
    left, unread = len(result["blocked"]), result["unread_symbols"]
    result["blocked_count"] = left
    result["all_moved"] = not left and not unread
    if not result["all_moved"]:
        parts = ([f"{left} label(s) stay on their pin (blocked lists why)"] if left else []) + (
            [f"the pins of {', '.join(unread[:10])} are unknown (no library geometry in the sheet file)"] if unread else [])
        result.update(status="partial", ok=False, reason="; ".join(parts))
    return result


def _check_length(stub_mm: Any) -> float:
    if not se.is_mm(stub_mm) or not MIN_STUB_MM - se.TOL <= stub_mm <= MAX_STUB_MM:
        raise SheetAuthoringError("invalid_spec", f"stub_mm must be a number from {MIN_STUB_MM} to {MAX_STUB_MM}, got {stub_mm!r}")
    return max(float(stub_mm), MIN_STUB_MM)


def _signature(result: dict[str, Any]) -> list[tuple]:
    return sorted((m["uuid"], tuple(m["to"])) for m in result["moved"])


def propose(sch_path: str, selectors: Any = None, stub_mm: Any = DEFAULT_STUB_MM, root_sch: str | None = None) -> dict[str, Any]:
    """See the tool text of ``propose_label_stubs``: the whole fix as a dry run, and a token for ``confirm``."""
    try:
        length = _check_length(stub_mm)
        path = Path(sch_path)
        result = se.run(sch_path, root_sch, _fix(selectors, length), allow_connectivity_change=False, dry_run=True)
        if not result.get("ok"):
            return _no_override(result)
        signature = _signature(result)
        result = _finish(result)
        result["would_move"] = [{k: v for k, v in m.items() if k != "wire"} for m in result.pop("moved")]  # the confirm draws its own wires
        result["revision_token"] = None
        if signature:
            tree, _alone = se._tree_for(path, root_sch)
            payload = {"selectors": selectors, "stub_mm": length, "root_sch": root_sch, "signature": signature}
            try:
                result["revision_token"] = _PENDING.issue(path, payload, extra_files=tree.files)
            except checkpoint.Refused as exc:
                return {"status": "incomplete", "ok": False, "written": False, "code": "no_project_hash", "reason": str(exc)}
        return result
    except SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)


def confirm(sch_path: str, revision_token: str, root_sch: str | None = None) -> dict[str, Any]:
    """Apply a proposal: the plan is made again on the unchanged files, must be the proposed one, and is written after every check.
    Locked are the sheet and the sheets its symbols use, never one above it (the lock order of ``sheet_pins._run``)."""
    from boardproof import sheet_pins

    try:
        path = Path(sch_path)
        if not path.is_file():
            raise SheetAuthoringError("file_not_found", f"sheet not found: {path}")
        tree, _alone = se._tree_for(path, root_sch)
        with write_layer.path_lock([path.resolve(), *sheet_pins._child_files(tree, path.resolve())]):
            payload, refusal = _PENDING.claim(revision_token, path, drift_reason=_DRIFT)
            if refusal is not None:
                return {**refusal, "ok": False, "written": False, **({"code": "drift_detected"} if refusal["reason"] == _DRIFT else {})}
            result = _apply(sch_path, payload)
        if result.get("written"):
            _PENDING.spend(revision_token)
        return result
    except SheetAuthoringError as exc:
        return {**sheet_authoring.refusal(exc), "written": False}
    except write_layer.WriteLayerError as exc:
        if (locked := write_layer.as_lock_refusal(exc)) is not None:
            return locked
        return {"status": "incomplete", "ok": False, "written": False, "code": exc.code, "reason": str(exc), **exc.details}


def _apply(sch_path: str, payload: dict[str, Any]) -> dict[str, Any]:
    fix = _fix(payload["selectors"], payload["stub_mm"])

    def mutate(sheet: se.Sheet, root: SExp) -> se.Outcome:
        outcome = fix(sheet, root)
        if _signature(outcome.report) != payload["signature"]:
            raise SheetAuthoringError("write_not_verified", "check same_plan: the plan differs from the proposed one; nothing was written; propose again", check="same_plan")
        return outcome

    result = se.run(sch_path, payload["root_sch"], mutate, allow_connectivity_change=False, dry_run=False)
    return _finish(result) if result.get("ok") else _no_override(result)


# --------------------------------------------------------------------------- the default stub of add_labels

LABEL_SPEC_KINDS = tuple(se.LABEL_KINDS)


def add_symbols_of(root: SExp, other: SExp) -> None:
    """Put the placed symbols of ``other`` that ``root`` lacks (by uuid) into ``root``, with the library symbols it lacks."""
    have = {se._uuid(s) for s in se._kids(root, "symbol")}
    root.children.extend(s for s in se._kids(other, "symbol") if se._uuid(s) not in have)
    libs = root.find_children("lib_symbols")
    if not libs:
        libs = [SExp.list("lib_symbols")]
        root.children += libs
    known = {e.get_string(0) for e in libs[0].find_children("symbol")}
    libs[0].children.extend(e for block in other.find_children("lib_symbols") for e in block.find_children("symbol") if e.get_string(0) not in known)


def plan_specs(root: SExp, specs: list[dict], landed: list[Point]) -> dict[int, Stub]:
    """The stubs for the specs of an ``add_labels`` call: spec ``i`` lands on ``landed[i]``, and a label of any kind that lands on a
    visible pin gets one unless its ``stub`` is false. One blocked label refuses the call (``stub_blocked``)."""
    for i, spec in enumerate(specs):
        if "stub" in spec and (not isinstance(spec["stub"], bool) or spec.get("kind") not in LABEL_SPEC_KINDS):
            raise SheetAuthoringError("invalid_spec", f"specs[{i}].stub must be true or false and is for kind label, global or hier only; nothing was written")
    wanted = [i for i, spec in enumerate(specs) if spec.get("kind") in LABEL_SPEC_KINDS and spec.get("stub", True)]
    if not wanted:
        return {}
    pins = read_parts(root)[0]
    groups: list[tuple[Point, list[int]]] = []
    for i in wanted:
        if not any(se._same(p.point, landed[i]) for p in pins):
            continue
        group = next((g for g in groups if se._same(g[0], landed[i])), None)
        if group is None:
            groups.append((landed[i], [i]))
        else:
            group[1].append(i)
    if not groups:
        return {}
    stubbed = {i for _p, members in groups for i in members}
    taken = [(f"specs[{i}] of this call", landed[i]) for i in range(len(specs)) if i not in stubbed]
    planner = Planner(root, taken)
    planned, blocked = planner.batch([(p, [p], tuple(str(specs[i].get("text", "")) for i in members)) for p, members in groups], DEFAULT_STUB_MM)
    if blocked:
        listed = [{"spec": i, "text": specs[i].get("text"), "pin": planner.pins_at(groups[g][0])[0].name, "reasons": reasons}
                  for g, reasons in sorted(blocked.items()) for i in groups[g][1]]
        first = listed[0]
        raise SheetAuthoringError(
            "stub_blocked", f"{len(listed)} label(s) would sit on a pin and no stub of {MIN_STUB_MM} mm or more fits there (first: specs[{first['spec']}] "
            f"{first['text']!r} on pin {first['pin']}: {'; '.join(first['reasons'])}); nothing was written. Free the space, give the label another point, "
            "or pass stub false in that spec to put the label on the pin.", blocked=listed[:se.MAX_LISTED])
    return {i: planned[g] for g, (_p, members) in enumerate(groups) for i in members}


def new_wires(stubs: dict[int, Stub]) -> list[Wire]:
    """The wires to draw, one per pin (several labels of one pin share its stub)."""
    out: list[Wire] = []
    for stub in stubs.values():
        if stub.wire is not None and stub.wire not in out:
            out.append(stub.wire)
    return out


_ROUNDED_MM = 0.0051  # kicad_tools rounds a coordinate to 0.01 mm


def _copy_with_sub_sheets(sheet: Path, folder: Path) -> Path:
    """Copy ``sheet`` and every sheet file below it into ``folder`` in their layout, one above the sheet's own folder included
    (``sheet_tree.walk`` from the sheet leaves that out); returns the copy of ``sheet``."""
    sheet = sheet.resolve()
    files, todo = {sheet}, [sheet]
    while todo:
        source = todo.pop()
        for node in write_layer.load(source).find_children("sheet"):
            name = sheet_tree.sheet_file_property(node)[0]
            target = (source.parent / name.replace("\\", "/")).resolve() if name else None
            if target is not None and target.is_file() and target not in files:
                files.add(target)
                todo.append(target)
    base = Path(os.path.commonpath([str(f.parent) for f in files]))
    for source in files:
        copy = folder / source.relative_to(base)
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, copy)
    return folder / sheet.relative_to(base)


class SpecStubs:
    """The stubs of one ``add_labels`` call: ``draw`` puts them into the staged text's tree, ``problems`` proves the staged file.
    ``census(file)`` is kicad-cli's netlist of the sheet and those below it with ``file`` in the place of the sheet: ``exact_nets``
    (net name -> count of each node, unannotated parts included) and ``net_classes`` (net name -> class)."""

    def __init__(self, source: Path, specs: list[dict], stubs: dict[int, Stub], census: Any) -> None:
        self.source, self.specs, self.stubs, self.census = source, specs, stubs, census
        self.had = {se._uuid(n) for n in write_layer.load(source).children if not n.is_atom}

    def _labels(self, root: SExp, tolerance: float) -> dict[int, SExp]:
        """The new label of each spec, by kind, text and place."""
        free = [n for n in se.Sheet(root).labels if se._uuid(n) not in self.had]
        out = {}
        for i, stub in self.stubs.items():
            tag, text = se.LABEL_KINDS[self.specs[i]["kind"]], self.specs[i]["text"]
            node = next((n for n in free if n.name == tag and n.get_string(0) == text
                         and all(abs(got - want) <= tolerance for got, want in zip(se._at(n)[:2], stub.to, strict=True))), None)
            if node is not None:
                free = [n for n in free if n is not node]
                out[i] = node
        return out

    def draw(self, root: SExp) -> None:
        for i, node in self._labels(root, _ROUNDED_MM).items():
            _shift(node, self.stubs[i].to)
        root.children.extend(pin_wiring.wire_node(*wire) for wire in new_wires(self.stubs))

    def problems(self, written: Path, after: dict[str, Any]) -> list[str]:
        """What ``written`` does not prove. The control is the same sheet with the stubs taken out again and the labels put on their
        pins; its netlist must equal ``after``, the one of ``written``."""
        root = write_layer.load(written)
        labels = self._labels(root, se.TOL)
        out = [f"specs[{i}]: no new label {self.specs[i]['text']!r} at {se._round_pt(*self.stubs[i].to)}" for i in self.stubs if i not in labels]
        drawn = []
        for a, b in new_wires(self.stubs):
            found = [w for w in root.find_children("wire") if se._uuid(w) not in self.had
                     and {se._key(*e) for e in se._wire_ends(w)} == {se._key(*a), se._key(*b)}]
            if len(found) != 1:
                out.append(f"{len(found)} new wires from {se._round_pt(*a)} to {se._round_pt(*b)}, expected 1")
            drawn += found
        out += staged_problems(root, [(se._uuid(node), self.stubs[i]) for i, node in labels.items()])
        nodes = {node for net in after["exact_nets"].values() for node in net}
        for name in dict.fromkeys(n for stub in self.stubs.values() for n in unproven_pins(stub, nodes)):
            out.append(f"kicad-cli's netlist does not list {name}, so its net cannot be compared (stub false puts the label on the pin)")
        if out:
            return out
        for i, node in labels.items():
            _shift(node, self.stubs[i].pin)
        se._remove(root, drawn)
        with tempfile.TemporaryDirectory(prefix="boardproof-stub-control-") as tmp:
            try:
                control = _copy_with_sub_sheets(self.source, Path(tmp) / "p")  # KiCad loads it with its sub-sheets only
                sheet_authoring._save(root, control)
            except (write_layer.WriteLayerError, OSError, ValueError) as exc:
                return [f"the control sheet to compare with could not be built: {exc} (stub false puts the label on the pin)"]
            before = self.census(control)
        return [f"net {d['net']}: with the labels on the pins {d['before']}, with the stubs {d['after']}"
                for d in (*net_differences(before["exact_nets"], after["exact_nets"]), *se.class_changes(before["net_classes"], after["net_classes"]))]


# --------------------------------------------------------------------------- the net_label of connect_pins


def label_spot(path: list[Point], first: tuple[Point, int], pins: list[Point], wires: list[Wire], junctions: list[Point], grid: float,
               others: list[Wire]) -> tuple[Point, int] | None:
    """Where a label on the drawn ``path`` keeps one grid pitch of wire from every pin: ``first`` (point, angle), else the nearest
    corner or step of ``grid`` from either end of a leg, else the nearest end or middle of a stretch that has room (the stretches end
    where the distance to a pin is exactly that pitch, at a corner, at a junction, at a crossing or where a line along the path ends). A point on a wire or bus the path only crosses (``others``) is
    never taken: a label there joins the two. None when nothing is left."""
    on_grid: list[tuple[Point, int]] = []
    between: list[tuple[Point, int]] = []
    for a, b in zip(path, path[1:], strict=False):
        angle = 0 if abs(a[1] - b[1]) <= se.TOL else 90
        span = math.hypot(b[0] - a[0], b[1] - a[1])
        if span <= se.TOL:
            continue

        def at(length: float, a: Point = a, b: Point = b, span: float = span) -> Point:
            return (se._r(a[0] + (b[0] - a[0]) * length / span), se._r(a[1] + (b[1] - a[1]) * length / span))

        steps = [k * grid for k in range(int((span + se.TOL) / grid) + 1)]
        on_grid += [(at(length), angle) for length in {*steps, *(span - s for s in steps)}]
        marks = {0.0, span, *(m for line in others for m in _meets(a, b, line))}
        for node in (a, b, *(j for j in junctions if se._segment_contains(a, b, j))):
            hit = nearest_pin(node, pins, wires, junctions)
            place, room = math.hypot(node[0] - a[0], node[1] - a[1]), 0.0 if hit is None else MIN_STUB_MM - hit[0]
            marks |= {m for m in (place - room, place + room) if -se.TOL <= m <= span + se.TOL}
        ends = sorted(marks)
        between += [(at(length), angle) for length in (*ends, *((m + n) / 2 for m, n in zip(ends, ends[1:], strict=False)))]

    def nearness(spot: tuple[Point, int]) -> tuple:
        return (abs(spot[0][0] - first[0][0]) + abs(spot[0][1] - first[0][1]), spot)

    def free(point: Point) -> bool:
        return nearest_pin(point, pins, wires, junctions) is None and not any(se._segment_contains(a, b, point) for a, b in others)

    return next((s for s in (first, *sorted(on_grid, key=nearness), *sorted(between, key=nearness)) if free(s[0])), None)


def _meets(a: Point, b: Point, line: Wire) -> list[float]:
    """How far from ``a`` the segment ``a`` to ``b`` meets ``line``: where they cross, or the ends of a line that runs along it."""
    (cx, cy), (dx, dy) = line
    ux, uy, vx, vy = b[0] - a[0], b[1] - a[1], dx - cx, dy - cy
    det = ux * vy - uy * vx
    if abs(det) < 1e-12:
        return [math.hypot(end[0] - a[0], end[1] - a[1]) for end in line if se._segment_contains(a, b, end)]
    t = ((cx - a[0]) * vy - (cy - a[1]) * vx) / det
    w = ((cx - a[0]) * uy - (cy - a[1]) * ux) / det
    return [t * math.hypot(ux, uy)] if 0 <= t <= 1 and 0 <= w <= 1 else []


def crossed_lines(root: SExp, path: list[Point], wires: list[Wire]) -> list[Wire]:
    """The wires the path crosses without joining them, and every bus of the sheet: a label on such a point would join the two."""
    legs = list(zip(path, path[1:], strict=False))
    out = [w for w in wires if any(pin_wiring._crossing(a, b, *w) for a, b in legs)]
    for bus in se._kids(root, "bus"):
        ends = se._wire_ends(bus)
        out += zip(ends, ends[1:], strict=False)
    return out
