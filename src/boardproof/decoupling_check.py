"""Decoupling placement check: a capacitor on a supply net sits next to an IC supply pin (GitHub issue 26).

Read-only and batch: one call looks at every capacitor of the board. The measure is the one build ticket 114 used
for the rung-1 board (``evals/rung1/build_rung1_layout.py``, ``MAX_PAD_GAP_MM``): the distance between the edge of
the capacitor's supply pad and the edge of the IC's supply pad, both read from the raw ``(at)``, ``(size)`` and
pad angle tokens (``raw_geometry``; the angle is stored board-absolute). Nothing here is a verdict on layout
quality, a route, an inductance or a datasheet rule: it checks one geometric statement, and it says which nets
it treated as supply nets and why, so nothing is guessed silently.

How nets are classified (``classification`` in the result):
  * ground net: the last path segment of the net name matches GND, AGND, DGND, PGND ..., VSS ...;
  * supply net: the caller named it in ``power_nets`` (basis ``caller``), or (unless ``use_name_patterns`` is false)
    its last path segment matches one of ``POWER_NAME_PATTERNS`` (basis ``name_pattern: <regex>``): a voltage
    such as +3V3, +5V, 12V, +1V8 (with a suffix only of the rail form, see ``_VOLTAGE_RAIL_SUFFIX``), or VCC, VDD, VBUS,
    VBAT, VIN with an optional suffix;
  * any other net that a capacitor pad and an IC pad share is listed under ``unclassified_shared_nets`` and NOT
    checked: pass it in ``power_nets`` to check it;
  * every other net that starts with a voltage and is neither supply nor ground, on any pad, is listed under
    ``unrecognised_voltage_nets`` and makes the coverage incomplete.
An IC is a footprint whose reference matches ``U<digits>`` and a capacitor one matching ``C<digits>`` (the caller
can name both sets). A supply pin is any pad of an IC on a supply net; the board file carries no pin type, so
this is by net, never by what the datasheet says the pin is.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from boardproof import fab_assembly, raw_geometry, write_layer

# The rung-1 placement rule of build ticket 114: the same bound, the same pad-edge measure. A test pins the two
# values equal (tests/test_decoupling_check.py).
MAX_PAD_GAP_MM = 1.5
DEFAULT_LIMIT = 200
MAX_LIMIT = 2000

# A voltage rail name may carry a single domain letter (+3V3A, 3V3D) or an underscore plus a rail-domain suffix
# (+5V_USB, 3V3_ANA, +3V3_AON). Signals such as 3V3_EN, 5V_PGOOD, 12V_FB or 12V_ADC are not matched (fail closed: pass
# power_nets).
_VOLTAGE_RAIL_SUFFIX = (
    r"(?:[ADPSF]|_(?:[ADPSF]|ANA|ANALOG|DIG|DIGITAL|PWR|POWER|IO|USB|BUS|BAT|BATT|MCU|CPU|SOC|SOM"
    r"|CORE|SYS|AUX|AON|STBY|STB|MAIN|SEC|PRI|EXT|IN|OUT|REG|LDO|FILT|FILTERED|ISO|DRV|MOT|MOTOR"
    r"|MEM|DDR|SRAM|FLASH|LED|LCD|DISP|PLL|RF|WIFI|BLE|GPS|LTE|CELL|CAN|ETH|SD|FMC|M2"
    r"|AMP|AUDIO|MIC|SPK|LOGIC|LOAD|PROT|FUSED|BKP|BACKUP|RTC|RAW|UNREG|CLEAN|HV|LV|RAIL"
    r"|VCC|VDD|AVDD|DVDD)\d*)?"
)
POWER_NAME_PATTERNS = (
    rf"^[+-]?\d+(\.\d+)?V\d*{_VOLTAGE_RAIL_SUFFIX}$",
    r"^[ADP]?V(CC|DD|BUS|BAT|BATT|IN)\w*$",
)
# Starts with a voltage: far too wide to treat a net as a supply, but one that is neither supply nor ground is named and
# never reads as covered (issue 760).
VOLTAGE_NAME_PATTERN = r"^[+-]?\d+(\.\d+)?V"
GROUND_NAME_PATTERN = r"^([ADPCS]?GND\w*|VSS\w*|0V)$"
_IC_REF = re.compile(r"^U\d+\w*$")
_CAP_REF = re.compile(r"^C\d+\w*$")

NOT_CHECKED = [
    "A bulk capacitor of another part is not judged and is listed in skipped: a capacitor of 47 uF or more, more than 10 mm from every IC supply pin of its net and "
    "nearer to an L, Q, D or J pad of that net, is taken to belong to that part.",
    "This is not a verdict on layout quality and it is not verify_board: a board can pass this check and be a bad "
    "layout, and the reverse.",
    "Only one geometric statement is checked per capacitor and supply pin: the pad-edge gap and the board side. Not "
    "checked: the route or its inductance, vias, return paths, the capacitor value, how many capacitors a pin needs, "
    "which capacitor serves which pin beyond the nearest, datasheet placement rules.",
    "Supply nets are found by name (or named by the caller), supply pins are any pad of a U<digits> footprint on such a "
    "net: the board file has no pin type. Check classification.unclassified_shared_nets for nets that were skipped.",
    "Rect, trapezoid and custom pads are measured by their copper (pad_boxes: exact); roundrect, oval and circle pads, and a shape that is not "
    "drawn exactly, by the bounding rectangle of their copper (pad_boxes: bounding), which can read a smaller gap than the copper has. Where the "
    "exact outline of a chamfer or curve would decide, or copper is not measured, the row is incomplete.",
]


# Issue 914: a bulk capacitor that belongs to something else than the IC it would be measured to. All three must hold: its
# value is at least BULK_MIN_UF, every IC supply pin on the net is more than BULK_MIN_IC_GAP_MM away, and an inductor,
# transistor, diode or connector pad on the net is nearer than the nearest of them. Such a supply pad is not judged: it is
# listed in "skipped", never counted as checked or within the bound.
BULK = "bulk_capacitor_of_another_part"
BULK_MIN_UF = 47.0
BULK_MIN_IC_GAP_MM = 10.0
_BULK_SERVED_REF = re.compile(r"^(L|Q|D|J)\d+\w*$")
_MICROFARADS = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:[u\u00b5\u03bc]F?|mF)(?![A-Za-z0-9])")


def microfarads(value: str) -> float | None:
    """The capacitance a Value field states in uF or mF ("330u", "470uF/16V"), None when it states none in this form."""
    found = _MICROFARADS.match(value)
    if not found:
        return None
    return float(found.group(1)) * (1000.0 if found.group(0).rstrip().endswith("mF") else 1.0)


# issue 355: rows listed by default, worst first, as FINDINGS_CAP in toolsets/verification.py (issue 354)
FINDINGS_CAP = 50


def _error(reason: str, **extra: Any) -> dict:
    return {"status": "error", "reason": reason, **extra}


# --- geometry: exact gap between two rectangles (axis-aligned or turned by any angle) ------------------------------


def rect(centre: tuple[float, float], size: tuple[float, float], angle_deg: float) -> list[tuple[float, float]]:
    """The four corners, page frame (y down), of a pad: its raw size turned by its board-absolute angle."""
    w, h = size
    return [raw_geometry.place(centre, angle_deg, (sx * w / 2, sy * h / 2)) for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]


def _cross(o, a, b) -> float:
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def point_in_polygon(p, poly) -> bool:
    """Whether ``p`` is inside the polygon; a point on its edge can count either way (its distance is 0)."""
    inside = False
    for a, b in zip(poly, [*poly[1:], poly[0]], strict=True):
        if (a[1] > p[1]) != (b[1] > p[1]) and p[0] < (b[0] - a[0]) * (p[1] - a[1]) / (b[1] - a[1]) + a[0]:
            inside = not inside
    return inside


def _segments_cross(a, b, c, d) -> bool:
    d1, d2 = _cross(a, b, c), _cross(a, b, d)
    d3, d4 = _cross(c, d, a), _cross(c, d, b)
    return ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)) and 0 not in (d1, d2, d3, d4)


def _closest_on_segment(p, a, b) -> tuple[float, float]:
    ax, ay = a
    bx, by = b
    vx, vy = bx - ax, by - ay
    length2 = vx * vx + vy * vy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((p[0] - ax) * vx + (p[1] - ay) * vy) / length2))
    return ax + t * vx, ay + t * vy


def rect_gap(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> tuple[float, float, float]:
    """(distance, |dx|, |dy|) between the closest points of two polygons; zero when they touch or overlap."""
    return _piece_gap(raw_geometry.Piece(tuple(a), 0.0, True), raw_geometry.Piece(tuple(b), 0.0, True))


def _sides(piece: raw_geometry.Piece) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    pts = piece.points
    return list(zip(pts, pts[1:] + pts[:1], strict=True)) if piece.filled else list(zip(pts, pts[1:], strict=False)) or [(pts[0], pts[0])]


def _piece_gap(a: raw_geometry.Piece, b: raw_geometry.Piece) -> tuple[float, float, float]:
    """``rect_gap`` for two pieces of copper."""
    if (b.filled and any(point_in_polygon(p, b.points) for p in a.points)) or (a.filled and any(point_in_polygon(p, a.points) for p in b.points)):
        return 0.0, 0.0, 0.0
    sides_a, sides_b = _sides(a), _sides(b)
    if any(_segments_cross(*s, *t) for s in sides_a for t in sides_b):
        return 0.0, 0.0, 0.0
    best = (math.inf, 0.0, 0.0)
    for points, sides in ((a.points, sides_b), (b.points, sides_a)):
        for p in points:
            for side in sides:
                q = _closest_on_segment(p, *side)
                d = math.hypot(p[0] - q[0], p[1] - q[1])
                if d < best[0] - 1e-12:
                    best = (d, abs(p[0] - q[0]), abs(p[1] - q[1]))
    d = best[0] - a.radius - b.radius
    return (0.0, 0.0, 0.0) if d <= 0 else (d, best[1] * d / best[0], best[2] * d / best[0])


@dataclass(frozen=True)
class PadOutline:
    """A pad's copper on one outer layer for a gap: ``hold`` covers all of it (the gap reads no larger than it is), ``sure``
    lies inside it (no smaller). ``label``: "exact", or "bounding" where ``hold`` is a box round the copper."""

    hold: tuple[raw_geometry.Piece, ...]
    sure: tuple[raw_geometry.Piece, ...]
    label: str


def pad_outlines(pad: raw_geometry.PadGeometry, owner: str = "") -> dict[str, PadOutline]:
    """The pad on each outer copper layer it is on (one on inner layers only: under "F.Cu"), at that layer's own offset. A
    circle, oval or roundrect is held by its bounding rectangle, the measure of the rung-1 rule; a trapezoid and a custom pad
    are drawn. Raises ``RawGeometryError`` for copper that is not measured."""
    out = {}
    for layer in [name for name in ("F.Cu", "B.Cu") if pad.may_be_on(name)] or ["F.Cu"]:
        entry = pad._entry(layer, f"{owner} pad {pad.number}")
        drawing = raw_geometry.pad_drawing(pad, entry, owner)
        if not pad.surely_on(layer):  # a second drill takes the ring there, or may: nothing is sure
            drawing = raw_geometry.PadDrawing((), drawing.hold, False)
        if entry.shape in ("trapezoid", "custom"):
            out[layer] = PadOutline(drawing.hold, drawing.sure, "exact" if drawing.exact else "bounding")
            continue
        box = rect(raw_geometry.place(pad.at_mm, pad.angle_deg, entry.offset_mm), entry.extent_mm, pad.angle_deg)
        held = (raw_geometry.Piece(tuple(box), 0.0, True),)
        plain = entry.shape in ("circle", "oval", "roundrect") and not entry.chamfered
        out[layer] = PadOutline(held, held if pad.surely_on(layer) and (plain or drawing.exact) else drawing.sure, "exact" if entry.shape == "rect" and drawing.exact else "bounding")
    return out


def outline_gap(a: dict[str, PadOutline], b: dict[str, PadOutline]) -> tuple[tuple[float, float, float], float, str]:
    """``(smallest gap as in rect_gap, the gap that is surely not exceeded, label)`` of two pads: on the layers both are on,
    else between the layers each is on."""
    pairs = [(a[k], b[k]) for k in a if k in b] or [(x, y) for x in a.values() for y in b.values()]
    low = min(_piece_gap(p, q) for x, y in pairs for p in x.hold for q in y.hold)
    high = min((_piece_gap(p, q)[0] for x, y in pairs for p in x.sure for q in y.sure), default=math.inf)
    return low, high, "exact" if all(o.label == "exact" for pair in pairs for o in pair) else "bounding"


def octilinear_length(dx: float, dy: float) -> float:
    """The shortest run that uses horizontal, vertical and 45-degree segments over (dx, dy)."""
    return max(dx, dy) + (math.sqrt(2) - 1) * min(dx, dy)


# --- reading the board ---------------------------------------------------------------------------------------------


def pad_net(pad_node: Any, table: dict[int, str]) -> str:
    return raw_geometry.net_name(pad_node, table)  # an unknown net form raises RawGeometryError


def _pin_function(pad_node: Any) -> str | None:
    node = pad_node.find("pinfunction")
    return str(node.values[0]) if node is not None and node.values else None


def _last_segment(net: str) -> str:
    return net.rsplit("/", 1)[-1]


def is_voltage_name(net: str) -> bool:
    """Whether the name starts with a voltage, recognised as a supply or not."""
    return re.match(VOLTAGE_NAME_PATTERN, _last_segment(net), re.IGNORECASE) is not None


def classify_net(net: str, caller: set[str], patterns: bool) -> tuple[str, str]:
    """("ground" | "power" | "other", basis)."""
    if net in caller:
        return "power", "caller"
    name = _last_segment(net)
    if re.match(GROUND_NAME_PATTERN, name, re.IGNORECASE):
        return "ground", f"name_pattern: {GROUND_NAME_PATTERN}"
    if patterns:
        for pattern in POWER_NAME_PATTERNS:
            if re.match(pattern, name, re.IGNORECASE):
                return "power", f"name_pattern: {pattern}"
    return "other", ""


def _valid_float(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def check_decoupling_placement(
    pcb_path: str | Path,
    *,
    max_pad_gap_mm: float = MAX_PAD_GAP_MM,
    power_nets: list[str] | None = None,
    use_name_patterns: bool = True,
    capacitors: list[str] | None = None,
    ics: list[str] | None = None,
    offset: int = 0,
    limit: int = DEFAULT_LIMIT,
    detail: bool = False,
    board_root: Any = None,
    every: dict | None = None,
    bulk_rule: bool = True,
    pins: dict | None = None,
) -> dict:
    """``board_root``: the raw tree of ``pcb_path`` when the caller has read it; it is only read. ``every``, when given,
    also gets the report with ``detail=True`` and every row, from the same run (issue 792). ``bulk_rule`` False: for a caller
    that was told which capacitors to judge; none is then taken as a bulk capacitor of another part. ``pins``, when given,
    gets ``pins``: (IC, pad number, net) -> the measured capacitors as (gap, gap surely not exceeded, reference), bulk
    ones too, none that is not fitted; one not proven to go to ground only within the bound, with no sure gap; ``bulk``: the bulk capacitors of another part, and ``unsure_nets``: the nets with a capacitor or pad that
    was not measured (issue 924)."""
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if not _valid_float(max_pad_gap_mm):
        return _error("max_pad_gap_mm must be a finite number of at least 0")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return _error("offset must be a non-negative integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        return _error(f"limit must be an integer in [1, {MAX_LIMIT}]")
    if not isinstance(detail, bool):
        return _error("detail must be true or false")
    if not detail and (offset != 0 or limit != DEFAULT_LIMIT):
        return _error("offset and limit apply only with detail=true")
    for name, value in (("power_nets", power_nets), ("capacitors", capacitors), ("ics", ics)):
        if value is not None and (not isinstance(value, list) or not all(isinstance(v, str) for v in value)):
            return _error(f"{name} must be a list of strings")
    try:
        root = write_layer.load(src) if board_root is None else board_root
        footprints = raw_geometry.read_footprints(root)
        table = raw_geometry.net_table(root)
        nodes = [c for c in root.children if c.name == "footprint"]
        pad_lists = [[c for c in node.children if c.name == "pad"] for node in nodes]
        pad_nets = [[pad_net(n, table) for n in pads] for pads in pad_lists]
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    caller_power = set(power_nets or [])

    Pads = list[tuple[raw_geometry.PadGeometry, str, Any]]
    all_fps: list[tuple[raw_geometry.FootprintGeometry, Pads, Pads]] = []  # footprint, usable pads, unnumbered pads
    for fp, pad_nodes, nets in zip(footprints, pad_lists, pad_nets, strict=True):
        both = [(p, net, n) for p, net, n in zip(fp.pads, nets, pad_nodes, strict=True) if p.kind != "np_thru_hole"]
        all_fps.append((fp, [t for t in both if t[0].number], [t for t in both if not t[0].number]))

    count: dict[str, int] = {}
    for fp, _pads, _un in all_fps:
        count[fp.reference] = count.get(fp.reference, 0) + 1
    by_ref = {fp.reference: (fp, pads) for fp, pads, _un in all_fps if fp.reference and count[fp.reference] == 1}

    def selected(ref: str, rule: Any, given: list[str] | None) -> bool:
        return ref in given if given is not None else bool(rule.match(ref))

    unknown = sorted({r for r in (capacitors or []) + (ics or []) if r not in count})
    cap_refs = [r for r in by_ref if selected(r, _CAP_REF, capacitors)]
    ic_refs = [r for r in by_ref if selected(r, _IC_REF, ics)]

    kinds: dict[str, tuple[str, str]] = {}
    for _fp, pads, unnumbered in all_fps:
        for _p, net, _n in pads + unnumbered:
            if net and net not in kinds:
                kinds[net] = classify_net(net, caller_power, use_name_patterns)
    power = {n: b for n, (k, b) in kinds.items() if k == "power"}
    ground = sorted(n for n, (k, _b) in kinds.items() if k == "ground")

    skipped: list[dict] = []
    duplicated: set[str] = set()
    for ref, n in sorted(count.items()):
        if ref and n > 1 and (selected(ref, _CAP_REF, capacitors) or selected(ref, _IC_REF, ics)):
            duplicated.add(ref)
            uuids = [fp.uuid for fp, _p, _u in all_fps if fp.reference == ref]
            skipped.append({"reference": ref, "reason": "duplicate_reference", "count": n, "uuids": uuids})
    for fp, pads, unnumbered in all_fps:
        if not fp.reference:
            on_supply = sorted({net for _p, net, _n in pads + unnumbered if net in power})
            if on_supply:
                skipped.append({"reference": "", "reason": "empty_reference", "uuid": fp.uuid, "nets": on_supply})
        elif fp.reference in cap_refs or fp.reference in ic_refs:
            bad = sorted({net for _p, net, _n in unnumbered if net in power})
            if bad:
                skipped.append({"reference": fp.reference, "reason": "unnumbered_pad_on_supply_net", "nets": bad})
    excluded = sorted(
        {
            fp.reference
            for fp, pads, unnumbered in all_fps
            if fp.reference and fp.reference not in cap_refs and fp.reference not in ic_refs
            and fp.reference not in duplicated
            and any(net in power for _p, net, _n in pads + unnumbered)
        }
    )

    ic_pins: dict[str, list[tuple[str, Any, Any, str | None]]] = {}
    for ref in ic_refs:
        fp, pads = by_ref[ref]
        for p, net, n in pads:
            if net in power:
                ic_pins.setdefault(net, []).append((ref, fp, p, _pin_function(n)))
    seen = {(ic, p.number, net): [] for net, found in ic_pins.items() for ic, _fp, p, _function in found}

    shared: dict[str, dict[str, set[str]]] = {}
    for ref in cap_refs:
        for _p, net, _n in by_ref[ref][1]:
            if net and kinds[net][0] == "other":
                shared.setdefault(net, {"capacitors": set(), "ics": set()})["capacitors"].add(ref)
    for ref in ic_refs:
        for _p, net, _n in by_ref[ref][1]:
            if net in shared:
                shared[net]["ics"].add(ref)
    unclassified = [
        {"net": n, "capacitors": sorted(v["capacitors"]), "ics": sorted(v["ics"])}
        for n, v in sorted(shared.items())
        if v["capacitors"] and v["ics"]
    ]

    # any pad of any footprint, whatever its reference: a supply left out of the patterns must not read as covered
    unrecognised = sorted({net for nets in pad_nets for net in nets if net and net not in caller_power
                           and classify_net(net, caller_power, use_name_patterns)[0] == "other" and is_voltage_name(net)})

    outlines: dict[int, dict[str, PadOutline] | str] = {}  # id(pad) -> its copper, or why it is not measured

    def outline(p: raw_geometry.PadGeometry, owner: str) -> dict[str, PadOutline] | str:
        if id(p) not in outlines:
            try:
                outlines[id(p)] = pad_outlines(p, owner)
            except raw_geometry.RawGeometryError as exc:
                outlines[id(p)] = str(exc)
        return outlines[id(p)]

    values = {raw_geometry.reference_of(node): fab_assembly.value_of(node) for node in nodes}
    not_fitted = {raw_geometry.reference_of(node) for node in nodes
                  for attr in [node.find("attr")] if attr is not None and "dnp" in [str(v) for v in attr.values]}
    served: dict[str, list[tuple[str, Any]]] = {}  # net -> the pads a bulk capacitor can belong to
    for ref, (_fp, pads) in by_ref.items():
        if _BULK_SERVED_REF.match(ref):
            for p, net, _n in pads:
                if net in power:
                    served.setdefault(net, []).append((ref, p))

    def bulk_of(ref: str, net: str, cbox: dict[str, PadOutline], ic_gap: float) -> dict | None:
        """Why the row is a bulk capacitor of something else, or None."""
        value = values.get(ref, "")
        farads = microfarads(value)
        if farads is None or farads < BULK_MIN_UF or ic_gap <= BULK_MIN_IC_GAP_MM:
            return None
        found = []
        for other, pad in served.get(net, []):
            box = outline(pad, other)
            if not isinstance(box, str):
                found.append((round(outline_gap(cbox, box)[0][0], 4), other))
        if not found or min(found)[0] >= ic_gap:
            return None
        gap, other = min(found)
        return {"value": value, "nearer": other, "nearer_gap_mm": gap}

    rows: list[dict] = []
    for ref in cap_refs:
        fp, pads = by_ref[ref]
        supply = [(p, net) for p, net, _n in pads if net in power]
        if not supply:
            continue
        nets = {net for _p, net, _n in pads if net}
        if len(pads) == 2 and len(nets) == 1:
            skipped.append({"reference": ref, "reason": "both_pads_on_one_net", "net": next(iter(nets))})
            continue
        for cpad, net in supply:  # each supply pad and its net is judged on its own
            cbox = outline(cpad, ref)
            others = [other for p, other, _n in pads if p is not cpad and other != net]
            to_ground = bool(others) and all(other and kinds[other][0] == "ground" for other in others)
            pairs = []
            sure_gaps: dict[int, float] = {}  # id(pair) -> the gap its copper surely does not exceed
            unmeasured: list[str] = []
            for ic_ref, ic_fp, ipad, function in ic_pins.get(net, []):
                ibox = outline(ipad, ic_ref)
                if isinstance(cbox, str) or isinstance(ibox, str):
                    unmeasured.append(cbox if isinstance(cbox, str) else ibox)
                    continue
                (gap, dx, dy), sure_gap, label = outline_gap(cbox, ibox)
                gap = round(gap, 4)  # the figure shown is the figure compared with the bound
                both_sides = cpad.kind == "thru_hole" or ipad.kind == "thru_hole"
                pairs.append({
                    "net": net,
                    "ic": ic_ref,
                    "pin": ipad.number,
                    "pin_function": function,
                    "capacitor_pad": cpad.number,
                    "gap_mm": gap,
                    "path_estimate_mm": round(octilinear_length(dx, dy), 4),
                    "manhattan_mm": round(dx + dy, 4),
                    "centre_distance_mm": round(math.hypot(cpad.at_mm[0] - ipad.at_mm[0], cpad.at_mm[1] - ipad.at_mm[1]), 4),
                    "same_side": both_sides or fp.side == ic_fp.side,
                    "capacitor_side": fp.side,
                    "ic_side": ic_fp.side,
                    "over_threshold": gap > max_pad_gap_mm,
                    "pad_boxes": label,
                })
                sure_gaps[id(pairs[-1])] = round(sure_gap, 4) if math.isfinite(sure_gap) else math.inf
                if gap <= max_pad_gap_mm < sure_gaps[id(pairs[-1])]:  # only then: the pair may be farther apart than the bound
                    pairs[-1]["outline_not_exact"] = True
                # Only a fitted capacitor from the supply to ground is proven to serve a pin. Any other fitted one within
                # the bound may or may not (gap surely not exceeded: never), and one farther away is not this pin's.
                if ref not in not_fitted and (to_ground or gap <= max_pad_gap_mm):
                    seen[(ic_ref, ipad.number, net)].append((gap, sure_gaps[id(pairs[-1])] if to_ground else math.inf, ref))
            if unmeasured:
                skipped.append({"reference": ref, "reason": "pad_copper_not_measured", "net": net, "details": sorted(set(unmeasured))})
                if not pairs:
                    continue
            if not pairs:
                skipped.append({"reference": ref, "reason": "no_supply_pin_on_net", "nets": [net]})
                continue
            pairs.sort(key=lambda p: (p["gap_mm"], p["ic"], p["pin"]))
            same = [p for p in pairs if p["same_side"]]
            nearest = (same or pairs)[0]
            reasons = []
            if not same:
                reasons.append("different_side")
            if nearest["gap_mm"] > max_pad_gap_mm:
                reasons.append("too_far")
            status = "different_side" if not same else "too_far" if reasons else "ok"
            if status == "ok" and all(sure_gaps[id(p)] > max_pad_gap_mm for p in same):
                status, reasons = "incomplete", ["pad_outline_not_exact"]
            elif status != "ok" and unmeasured:  # the pin that is not measured can be the near one
                status, reasons = "incomplete", [*reasons, "pad_copper_not_measured"]
            bulk = None
            if bulk_rule and status in ("too_far", "different_side") and not unmeasured:
                bulk = bulk_of(ref, net, cbox, min(p["gap_mm"] for p in pairs))
            if bulk:  # not judged, so not a row: named among the skipped, and coverage says so
                skipped.append({"reference": ref, "reason": BULK, "net": net, "supply_pad": cpad.number, **bulk,
                                "ic": nearest["ic"], "pin": nearest["pin"], "gap_mm": nearest["gap_mm"]})
                continue
            rows.append({
                "capacitor": ref,
                "supply_pad": cpad.number,
                "net": net,
                "side": fp.side,
                "status": status,
                "reasons": reasons,
                "nearest": nearest,
                "pairs_total": len(pairs),
                "pairs": pairs,
            })

    rows.sort(key=lambda r: (r["status"] == "ok", -r["nearest"]["gap_mm"], r["capacitor"], r["supply_pad"]))
    flagged = sum(1 for r in rows if r["status"] != "ok")
    gaps = []
    if not rows:
        gaps.append("nothing_checked")
    if any(s["reason"] != BULK for s in skipped):
        gaps.append("skipped")
    if any(s["reason"] == BULK for s in skipped):
        gaps.append("bulk_capacitors_not_judged")
    if unclassified:
        gaps.append("unclassified_shared_nets")
    if unrecognised:
        gaps.append("unrecognised_voltage_nets")
    if any(r["status"] == "incomplete" for r in rows):
        gaps.append("incomplete_rows")
    if excluded:
        gaps.append("excluded_footprints_on_supply_nets")
    def report(detail: bool, offset: int, limit: int) -> dict:
        page = rows[offset: offset + limit] if detail else rows[:FINDINGS_CAP]
        # issue 282: the list of pairs only on request; nearest is the default view
        page = [{**{k: v for k, v in r.items() if k != "pairs"}, "pairs_cut": not detail and r["pairs_total"] > 1,
                 **({"pairs": r["pairs"]} if detail else {})} for r in page]
        end = offset + len(page)
        pairs_cut = any(r["pairs_cut"] for r in page)
        return {
            "status": "ok" if rows else "nothing_checked",
            "threshold_mm": max_pad_gap_mm,
            "measure": "gap between the capacitor's supply pad edge and the IC supply pad edge, raw pad tokens",
            "verdict_is_layout_quality": False,
            "summary": {
                "checked": len(rows),
                "counts_by_status": {st: sum(1 for r in rows if r["status"] == st) for st in ("too_far", "different_side", "incomplete", "ok")},
                "flagged": flagged,
                "ok": len(rows) - flagged,
                "skipped": len(skipped),
                # true only when something was checked and every checked supply pad met the bound and the side rule; it
                # says nothing about what was skipped or not classified: read coverage_complete beside it
                "all_checked_within_bound": bool(rows) and flagged == 0,
                # false whenever nothing was checked, something was skipped, a shared net was not classified, a voltage net is
                # unrecognised, or a footprint on a supply net was left out by the reference rule (nothing there may stay unjudged)
                "coverage_complete": not gaps,
                "coverage_gaps": gaps,
            },
            "classification": {
                "power_nets": [{"net": n, "basis": b} for n, b in sorted(power.items())],
                "ground_nets": ground,
                "unclassified_shared_nets": unclassified,
                "unrecognised_voltage_nets": unrecognised,
                "capacitors": sorted(cap_refs),
                "ics": sorted(ic_refs),
                "unknown_references": unknown,
                "excluded_by_reference_rule_on_supply_nets": excluded,
                "supply_pin_rule": "any pad of an IC footprint on a supply net (the board file carries no pin type)",
                "use_name_patterns": use_name_patterns,
                "name_patterns": list(POWER_NAME_PATTERNS) if use_name_patterns else [],
            },
            "skipped": skipped,
            "capacitors": {
                "total": len(rows),
                **({"offset": offset, "returned": len(page), "all_listed": end >= len(rows), "next_offset": end if end < len(rows) else None}
                   if detail else {"listed_count": len(page), "truncated": len(page) < len(rows)}),
                "pairs_cut": pairs_cut,
                **({"pairs_note": "rows carry only nearest, not the list of pairs (pairs_total counts them); detail=true adds pairs to every row"}
                   if pairs_cut else {}),
                # issue 355: by default only the worst rows; detail=true lists every row (paged by offset, limit) with its pairs
                ("items" if detail else "worst"): page,
            },
            "not_checked": NOT_CHECKED,
        }

    if pins is not None:
        # a footprint that may be a capacitor and was not measured can be the near one of any pin of its nets
        unsure = {s["net"] for s in skipped if s["reason"] == "pad_copper_not_measured"}
        unsure |= {net for s in skipped if s["reason"] in ("empty_reference", "unnumbered_pad_on_supply_net") for net in s["nets"]}
        unsure |= {net for fp, pads_, unnumbered in all_fps if fp.reference in duplicated and selected(fp.reference, _CAP_REF, capacitors)
                   for _p, net, _n in pads_ + unnumbered if net in power}
        pins.update(pins=seen, unsure_nets=unsure, bulk={s["reference"] for s in skipped if s["reason"] == BULK})
    if every is not None:
        every.update(report(True, 0, MAX_LIMIT))
    return report(detail, offset, limit)
