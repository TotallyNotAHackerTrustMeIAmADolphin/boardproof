"""Polarised parts that may lie the wrong way round, or whose direction cannot be seen (issue 913).

Read from the board's own tokens: each pad's net and ``(pinfunction)`` (the symbol's pin name), and the lines and texts the
footprint draws. Three faults, each a thing to look at and never a verdict:

* ``circuit``: the plus pad of a capacitor on the lower of two nets whose names give their order; a diode straight between
  ground and a supply the way it conducts (an LED: the way it never lights). Only this proven wrong case is told: a name gives
  its place only as ground, with a stated voltage, or as exactly VCC, VDD, VBUS, VBAT or VIN.
* ``footprint``: the footprint marks one pad as cathode or plus and the symbol's pin name on it says the other.
* ``unseen``: no mark on the silkscreen, or one only inside the body outline drawn on the fab layer.

A mark is what is drawn: a ``K``, ``A``, ``+`` or ``-`` text, a ``+`` of two crossing lines, and for a diode a bar across the
axis of the two pads with no counterpart on the other side. A pad number alone is never a proof. Of ``footprint`` and ``unseen``
every recognised part gets a line, is proven fine, or is listed in ``not_judged`` with the reason.

Not looked at: the rotation a fab needs in the placement file (no file of the project holds it), and marks drawn on the
board outside the footprint.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable

from boardproof import decoupling_check, footprint_silk, raw_geometry
from boardproof.output_detail import listing
from boardproof.owner_report import JUDGE, NOT_KNOWN, Said

Point = tuple[float, float]

_TOLERANCE_MM = 0.15  # two bars this far from the bisector are each other's counterpart
_SAME_MM = 0.08  # two drawn places this close are the same place: the flat side of a 3 mm LED is 0.11 mm
_NAMED = 5  # references named in the sentence on what was not judged; all are in the details
_LEFT, _RIGHT = 0, 1  # the side of the first and of the second pad
_PAIRS = ({"cathode", "anode"}, {"plus", "minus"})
_NAMES = {"k": "cathode", "cathode": "cathode", "anode": "anode", "+": "plus", "-": "minus"}
# "a" and "c" also name the pins of jumpers, gates and packages: they count on a diode, or beside the other pole
_SHORT_NAMES = {"a": ("anode", "cathode"), "c": ("cathode", "anode")}
_SUPPLIES = frozenset(("VCC", "VDD", "VBUS", "VBAT", "VIN"))  # a supply without a stated voltage that is surely above ground
_BIDIRECTIONAL = ({"A1", "A2"}, {"K1", "K2"})
_TEXTS = {"K": ("cathode", True), "A": ("cathode", False), "+": ("plus", True), "-": ("plus", False)}  # what, and whether its side has it
_DIODE_LIBRARY = re.compile(r"(^|[:_])(diode|led|d)([_-]|$)", re.IGNORECASE)
_DIODE_REFERENCE = re.compile(r"^(D|CR|LED|LD)\d")
_CAPACITOR_LIBRARY = re.compile(r"(^|[:_])(cp|c_pol|c_tantal|elko)[_-]|tantal|c_elec", re.IGNORECASE)
_LED = re.compile(r"(^|[:_ -])led|^ld\d", re.IGNORECASE)
_VOLTS = re.compile(r"^([+-])?(\d+)(?:\.(\d+))?V(\d*)", re.IGNORECASE)


@dataclass(frozen=True)
class _Part:
    reference: str
    lib_id: str
    value: str
    numbers: tuple[str, str]
    nets: tuple[str, str]
    names: tuple[str, str]  # the pin names, without KiCad's "_<pin number>"
    axis: tuple[Point, Point]  # the two pad centres in the footprint's own frame

    def along(self, p: Point) -> tuple[float, float]:
        """``p`` as (distance from the bisector towards the second pad, distance from the axis)."""
        (ax, ay), (bx, by) = self.axis
        length = math.hypot(bx - ax, by - ay)
        ux, uy = (bx - ax) / length, (by - ay) / length
        x, y = p[0] - (ax + bx) / 2, p[1] - (ay + by) / 2
        return x * ux + y * uy, y * ux - x * uy


@dataclass
class _Drawing:
    lines: dict[str, list[list[Point]]]  # "silk" and "fab": each shape as a polyline in the along() frame
    texts: list[tuple[str, str, Point]]  # (layer, text, place in the along() frame)


def _text(node: Any) -> str:
    return str(node.values[0]) if node is not None and node.values else ""


def _drawing(footprint: Any, part: _Part) -> _Drawing:
    side = "B" if _text(raw_geometry.child(footprint, "layer")) == "B.Cu" else "F"
    layers = {f"{side}.SilkS": "silk", f"{side}.Silkscreen": "silk", f"{side}.Fab": "fab"}
    out = _Drawing({"silk": [], "fab": []}, [])
    for node in footprint.children:
        if node.is_atom:
            continue
        layer = layers.get(_text(raw_geometry.child(node, "layer")))
        if layer is None:
            continue
        if node.name in ("fp_text", "property"):
            effects = raw_geometry.child(node, "effects")
            hidden = any(n is not None and (raw_geometry.child(n, "hide") is not None or any(c.is_atom and c.value == "hide" for c in n.children))
                         for n in (node, effects))
            if not hidden and len(node.values) > 1 and str(node.values[1]).strip() in _TEXTS:
                x, y, _ = raw_geometry.at_of(node, f"a text of {part.reference}")
                out.texts.append((layer, str(node.values[1]).strip(), part.along((x, y))))
        elif node.name in ("fp_line", "fp_rect", "fp_circle", "fp_arc", "fp_poly", "fp_curve"):
            points, closed, _ = footprint_silk._points(node)
            if closed:
                points = [*points, points[0]]
            out.lines[layer].append([part.along(p) for p in points])
    return out


def _segments(shapes: list[list[Point]]) -> list[tuple[Point, Point]]:
    return [(a, b) for shape in shapes for a, b in zip(shape, shape[1:], strict=False)]


def _crosses(shapes: list[list[Point]]) -> list[Point]:
    """The centres of each "+": two lines of the same length, at right angles, crossing at both middles."""
    short = [(s[0], s[1]) for s in shapes if len(s) == 2 and 0.1 < math.dist(s[0], s[1]) <= 2.5]
    found = []
    for i, (a, b) in enumerate(short):
        for c, d in short[i + 1:]:
            mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            if (math.dist(mid, ((c[0] + d[0]) / 2, (c[1] + d[1]) / 2)) < 0.06 and abs(math.dist(a, b) - math.dist(c, d)) < 0.1
                    and abs((b[0] - a[0]) * (d[0] - c[0]) + (b[1] - a[1]) * (d[1] - c[1])) < 0.02 * math.dist(a, b) * math.dist(c, d)):
                found.append(mid)
    return found


def _bars(shapes: list[list[Point]]) -> set[int]:
    """The sides that hold a line across the axis with no counterpart on the other side. The base of a drawn triangle is no
    bar: it lies at the anode."""
    segments = _segments(shapes)
    ends = [(a, b) for a, b in segments] + [(b, a) for a, b in segments]

    def reached(p: Point) -> list[Point]:
        return [b for a, b in ends if math.dist(a, p) < 0.02 and abs(b[0] - p[0]) >= 0.05 and abs(b[1] - p[1]) >= 0.05]

    crossings = [a[0] for a, b in segments
                 if math.dist(a, b) >= 0.25 and abs(a[0] - b[0]) < 0.02 and min(a[1], b[1]) < -0.05 and max(a[1], b[1]) > 0.05
                 and not any(math.dist(p, q) < 0.02 for p in reached(a) for q in reached(b))]
    return {_RIGHT if d > 0 else _LEFT for d in crossings
            if abs(d) > _TOLERANCE_MM and not any(abs(d + other) <= _TOLERANCE_MM for other in crossings)}


def _side(d: float) -> int | None:
    return None if abs(d) <= _TOLERANCE_MM else (_RIGHT if d > 0 else _LEFT)


def _marks(drawing: _Drawing, what: str) -> set[int]:
    """The sides the drawing marks as ``what`` ("cathode" or "plus"): none when it draws no mark, two when marks disagree."""
    sides = set()
    for _, text, (d, _n) in drawing.texts:
        meant, here = _TEXTS[text]
        if meant == what and (side := _side(d)) is not None:
            sides.add(side if here else 1 - side)
    for shapes in drawing.lines.values():
        if what == "plus":
            sides |= {side for d, _n in _crosses(shapes) if (side := _side(d)) is not None}
        else:
            sides |= _bars(shapes)
    return sides


def _shown(drawing: _Drawing) -> str:
    """Whether the silkscreen shows a direction: "shown", "hidden" (only inside the body drawn on the fab layer), "none", or
    "unknown" (something differs between the ends, and no body is drawn that says whether the part covers it)."""
    silk = _segments(drawing.lines["silk"])
    body = [p for a, b in _segments(drawing.lines["fab"]) if abs(a[1]) > 0.02 or abs(b[1]) > 0.02 for p in (a, b)]  # no lead on the axis
    box = (min(x for x, _ in body), min(y for _, y in body), max(x for x, _ in body), max(y for _, y in body)) if body else None

    def outside(p: Point) -> bool:
        return box is not None and not (box[0] - 0.05 <= p[0] <= box[2] + 0.05 and box[1] - 0.05 <= p[1] <= box[3] + 0.05)

    found = "none"
    for p in (place for layer, _mark, place in drawing.texts if layer == "silk"):
        if outside(p):
            return "shown"
        found = "hidden"
    for a, b in silk:
        steps = max(1, int(math.dist(a, b) / 0.1))
        for i in range(steps):
            t = (i + 0.5) / steps
            p = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
            if abs(p[0]) <= _SAME_MM or any(_distance((-p[0], p[1]), c, d) <= _SAME_MM for c, d in silk):
                continue
            if outside(p):
                return "shown"
            found = "hidden"
    return "unknown" if box is None and found == "hidden" else found


def _distance(p: Point, a: Point, b: Point) -> float:
    vx, vy = b[0] - a[0], b[1] - a[1]
    length = vx * vx + vy * vy
    t = 0.0 if length == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / length))
    return math.dist(p, (a[0] + t * vx, a[1] + t * vy))


def _rank(net: str) -> tuple[int, float | None] | None:
    """(-1 negative rail, 0 ground, 1 positive rail; volts when the name gives them), else None: the name gives no place."""
    kind, _ = decoupling_check.classify_net(net, set(), True)
    if kind == "ground":
        return 0, 0.0
    name = net.rsplit("/", 1)[-1]
    if name.upper() in _SUPPLIES:
        return 1, None
    volts = _VOLTS.match(name) if kind == "power" else None
    if volts is None:
        return None
    sign, whole, point, after = volts.groups()
    value = float(f"{whole}.{point or after or 0}")
    return (-1, -value) if sign == "-" else (1, value)


def _lower(net: str, than: str) -> bool | None:
    """Whether ``net`` is surely below ``than``; None when the names do not give their order."""
    a, b = _rank(net), _rank(than)
    if a is None or b is None:
        return None
    if a[0] != b[0]:
        return a[0] < b[0]
    if a[1] is None or b[1] is None or a[1] == b[1]:
        return None
    return a[1] < b[1]


def _finding(fault: str, part: _Part, i: int, why: str) -> dict[str, str]:
    return {"fault": fault, "reference": part.reference, "pad": part.numbers[i], "net": part.nets[i], "why": why}


def _is_diode(reference: str, lib_id: str) -> bool:
    return bool(_DIODE_REFERENCE.match(reference) or _DIODE_LIBRARY.search(lib_id))


def _poles(names: list[str], diode: bool) -> list[str | None]:
    """The pole each pin name reads as, else None."""
    lower = [name.strip().lower() for name in names]
    strong = {_NAMES.get(name) for name in lower}
    return [_NAMES.get(name) or (_SHORT_NAMES[name][0] if name in _SHORT_NAMES and (diode or _SHORT_NAMES[name][1] in strong) else None)
            for name in lower]


def _read_part(footprint: Any, table: dict[int, str], reference: str) -> tuple[_Part | None, str | None]:
    """(the two-pole part, None), or (None, why a part that may be polarised is not judged), or (None, None)."""
    lib_id = str(footprint.children[0].value) if footprint.children and footprint.children[0].is_atom else ""
    pads: dict[str, tuple[str, str, Point]] = {}
    for pad in (c for c in footprint.children if not c.is_atom and c.name == "pad"):
        number = str(pad.values[0]) if pad.values else ""
        if not number:
            continue
        name = _text(raw_geometry.child(pad, "pinfunction")).removesuffix(f"_{number}")
        x, y, _ = raw_geometry.at_of(pad, f"a pad of {reference}")
        pads.setdefault(number, (raw_geometry.net_name(pad, table), name, (x, y)))
    names = [name for _, name, _ in pads.values()]
    by_kind = _is_diode(reference, lib_id) or bool(_CAPACITOR_LIBRARY.search(lib_id))
    if len(pads) != 2:
        spelled = {name.strip().lower() for name in names} & {"cathode", "anode"}
        return None, (f"it has {len(pads)} pads, and only a part with two is judged" if by_kind or spelled else None)
    if set(names) in _BIDIRECTIONAL:
        return None, None
    numbers = tuple(sorted(pads))
    value = next((str(p.values[1]) for p in footprint.children
                  if not p.is_atom and p.name == "property" and len(p.values) > 1 and p.values[0] == "Value"), "")
    (net_a, name_a, at_a), (net_b, name_b, at_b) = pads[numbers[0]], pads[numbers[1]]
    if math.dist(at_a, at_b) < 0.01:
        return None, ("its two pads lie on one place" if by_kind or any(_poles(names, by_kind)) else None)
    return _Part(reference, lib_id, value, numbers, (net_a, net_b), (name_a, name_b), (at_a, at_b)), None


def _judge(footprint: Any, part: _Part, findings: list[dict], unjudged: Callable[[str], None]) -> bool:
    """One two-pad footprint: whether it is recognised as polarised; its lines and what of it is not judged."""
    diode = _is_diode(part.reference, part.lib_id)
    poles = _poles(list(part.names), diode)
    drawing = _drawing(footprint, part)
    paired = set(poles) in _PAIRS
    if set(poles) == {"cathode", "anode"}:
        what = "cathode"
    elif set(poles) == {"plus", "minus"}:
        what = "plus"
    elif diode:  # it may be bidirectional: without both names nothing is said of its drawing
        unjudged("the pin names do not say which pad is the cathode")
        return True
    elif _CAPACITOR_LIBRARY.search(part.lib_id) or _marks(drawing, "plus"):
        what = "plus"
    elif any(poles):
        unjudged("the pin names do not say which two poles it has")
        return True
    else:
        return False
    marked = _marks(drawing, what)
    named = poles.index(what) if paired else None
    if len(marked) > 1:
        unjudged("the footprint's marks disagree")
    elif named is None:
        unjudged(f"the pin names do not say which pad is {what}")
    elif not marked:
        unjudged("no mark of the footprint could be read to compare with the pin names")
    elif marked != {named}:
        drawn = next(iter(marked))
        findings.append(_finding("footprint", part, drawn, f"the footprint marks pad {part.numbers[drawn]} as {what}, and the "
                                 f"symbol's pin name says pad {part.numbers[named]} is the {what}"))
    shown = _shown(drawing)
    if shown == "unknown":
        unjudged("no body outline on the fab layer says whether the part covers the mark")
    elif shown != "shown":
        findings.append(_finding("unseen", part, named or 0, "no mark on the silkscreen shows its direction" if shown == "none"
                                 else "the only mark on the silkscreen lies inside the body outline, under the part"))
    if what == "cathode":
        _across_rails(part, poles.index("cathode"), findings)
        return True
    plus = named if named is not None else (next(iter(marked)) if len(marked) == 1 else None)
    if plus is not None and _lower(part.nets[plus], part.nets[1 - plus]):
        findings.append(_finding("circuit", part, plus, f"its plus pad is on the lower net: the other pad is on {part.nets[1 - plus]}"))
    return True


def check(root: Any) -> dict[str, Any]:
    """``{"polarised": n, "findings": [...], "not_judged": [{"reference", "why", "part"}]}`` of a parsed board; ``part``
    tells footprints apart that share a reference."""
    table = raw_geometry.net_table(root)
    findings: list[dict] = []
    not_judged: list[dict] = []
    polarised = 0
    footprints = (c for c in root.children if not c.is_atom and c.name == "footprint")
    for number, footprint in enumerate(footprints):
        reference = raw_geometry.reference_of(footprint) or "?"

        def unjudged(why: str, reference: str = reference, number: int = number) -> None:
            not_judged.append({"reference": reference, "why": why, "part": number})

        try:
            part, why = _read_part(footprint, table, reference)
            if part is not None:
                polarised += _judge(footprint, part, findings, unjudged)
            elif why:
                polarised += 1
                unjudged(why)
        except (raw_geometry.RawGeometryError, footprint_silk.SilkError, ValueError, IndexError) as exc:
            polarised += 1
            unjudged(f"it could not be read: {exc}")
    return {"polarised": polarised, "findings": findings, "not_judged": not_judged}


def _led(part: _Part) -> bool:
    return any(_LED.search(text) for text in (part.reference, part.lib_id, part.value))


def _across_rails(part: _Part, cathode: int, findings: list[dict]) -> None:
    """A diode straight between ground and a supply."""
    anode_net, cathode_net = part.nets[1 - cathode], part.nets[cathode]
    ranks = _rank(anode_net), _rank(cathode_net)
    if None in ranks or 0 not in (ranks[0][0], ranks[1][0]) or ranks[0][0] == ranks[1][0]:
        return
    conducts = ranks[0][0] > ranks[1][0]
    if _led(part) != conducts:
        findings.append(_finding("circuit", part, cathode, f"its anode is on {anode_net} and its cathode on {cathode_net}: "
                                 + ("an LED this way round never lights" if _led(part) else "it conducts straight from supply to ground")))


def item(board: Any, detail: bool = False) -> dict[str, Any]:
    """The item of ``run_pre_order_check`` as ``parts`` (state, reason) and its details: one reason per line, for a person to
    judge; one sentence that counts what was not judged, with which the item is incomplete; and without either, what was
    looked at."""
    report = check(board)
    count = report["polarised"]
    parts = [("warnings", Said(f"{f['reference']} pad {f['pad']} ({f['net'] or 'no net'}): {f['why']}", kind=JUDGE))
             for f in report["findings"]]
    if left := report["not_judged"]:
        whys = Counter(n["why"] for n in left)
        names = list(dict.fromkeys(n["reference"] for n in left))
        sentence = (f"{len({n['part'] for n in left})} of {count} part(s) that are or may be polarised were not judged in full ("
                    + "; ".join(f"{why}: {n}" for why, n in whys.items()) + f"), among them {', '.join(names[:_NAMED])}")
        parts.append(("incomplete", Said(sentence, kind=NOT_KNOWN)))
    elif not parts:
        parts.append(("no_findings", Said(f"the marks of {count} polarised part(s) were looked at" if count
                                          else "no part was recognised as polarised")))
    return {"parts": parts, "polarised": count, **listing("findings", report["findings"], detail),
            **listing("not_judged", [{"reference": n["reference"], "why": n["why"]} for n in left], detail)}
