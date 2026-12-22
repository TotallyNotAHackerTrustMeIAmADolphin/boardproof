"""A footprint's courtyard must enclose every pad (GitHub issue 228).

Footprints adopted through easyeda2kicad can carry a courtyard of body size while the pads reach
outside it (measured on a peer board: a 1206 capacitor with a courtyard of 3.2 x 1.6 mm against
pads that reach 4.67 x 1.73 mm; packing by courtyard then gave shorting items and solder-mask
bridges in DRC with no courtyard overlap). Everything here reads the raw ``(at)``, ``(size)`` and
courtyard items of the footprint's own S-expression (CLAUDE.md hard rule 2) and changes it through
the write layer's low-level API only.

Shortcut: the courtyard is measured as the bounding box of its items, so an L-shaped courtyard is
treated as its box.

A pad's copper is measured only in the forms listed here (``_copper_box``, issue 543; each checked against the
outline KiCad's ``pcbnew`` gives the pad): rect, oval, roundrect and chamfered pads by their turned ``(size)``
rectangle, a round pad or round custom anchor by its width (KiCad ignores the height), a trapezoid by its corners,
a custom pad by its anchor and its primitives (arcs in a polygon and the 0.1 mm KiCad draws for a missing width
included), all shifted by the drill offset. Arcs that KiCad draws in another way than written are not measured
(``_arc_points``). The box is never smaller than the copper and can be larger for a turned
pad. Any other form, an unknown or repeated token and a ``(padstack)`` included, is not measured: ``check`` raises
``UnmeasuredPads``, which names each such pad with the reason (callers report it as unmeasurable, never as a pass).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from boardproof import footprint_silk, placement_anchor, raw_geometry, write_layer
from boardproof.raw_geometry import RawGeometryError

MARGIN_MM = 0.25  # KLC: 0.25 mm between the pads and the courtyard
GRID_MM = 0.01
LINE_WIDTH_MM = 0.05
_TOL = 1e-6
_COURTYARD_LAYERS = ("F.CrtYd", "B.CrtYd")

Box = list[float]  # [min x, min y, max x, max y], footprint-local mm


def _round(box: tuple[float, float, float, float]) -> Box:
    return [round(v, 6) + 0.0 for v in box]


class UnmeasuredPads(RawGeometryError):
    """The footprint has pads whose copper is not proven measured; ``pads`` lists each as ``{"pad", "reason"}``."""

    def __init__(self, pads: list[dict[str, str]]) -> None:
        self.pads = pads
        super().__init__("; ".join(f"pad {p['pad']} has {p['reason']}: its copper is not measured" for p in pads))


# The forms ``_copper_box`` measures. Lists of what is proven, never of what is bad: a token missing here makes the
# pad unmeasured. The pad tokens other than at, size, drill, rect_delta, options and primitives do not move copper out.
_PAD_TOKENS = frozenset((
    "at size drill property layers remove_unused_layers keep_end_layers zone_layer_connections roundrect_rratio chamfer_ratio "
    "chamfer rect_delta net pinfunction pintype die_length die_delay solder_mask_margin solder_paste_margin "
    "solder_paste_margin_ratio clearance zone_connect thermal_width thermal_bridge_width thermal_bridge_angle thermal_gap "
    "options primitives teardrops tenting covering plugging filling capping front_post_machining back_post_machining "
    "backdrill tertiary_drill uuid tstamp locked"
).split())
_PRIMITIVES = frozenset(("gr_line", "gr_rect", "gr_circle", "gr_arc", "gr_poly", "gr_curve"))
_PRIMITIVE_TOKENS = frozenset(("start", "end", "center", "mid", "pts", "width", "stroke", "fill"))
_MAX_ARC_RADIUS_MM = 100.0  # above it an arc is not measured
_MIDDLE_SHARE, _MIDDLE_ERROR_MM = 0.05, 0.002  # how far the mid of an arc may lie from its middle (``_arc_points``)
_DEFAULT_STROKE_MM = 0.1  # what KiCad draws for a primitive without a width, or with none above zero


def _only(node: Any, allowed: frozenset[str] | set[str], what: str) -> None:
    """Refuse a node with a child token that is not in ``allowed``."""
    if unknown := sorted({str(c.name) for c in node.children if not c.is_atom} - allowed):
        raise RawGeometryError(f"a {unknown[0]} in its {what}" if what else f"a {unknown[0]}")


def _one(node: Any, name: str) -> Any:
    """The direct child ``name`` or None. A repeated one is refused: which of them KiCad uses is not read here."""
    found = raw_geometry._children(node, name)
    if len(found) > 1:
        raise RawGeometryError(f"a repeated {name}")
    return found[0] if found else None


def _pair(node: Any, name: str) -> tuple[float, float]:
    values = [] if node is None else node.values
    if len(values) < 2:
        raise RawGeometryError(f"no readable ({name})")
    return raw_geometry.num(values[0], f"({name})"), raw_geometry.num(values[1], f"({name})")


def _nanometres(value: float) -> int:
    """A coordinate as KiCad keeps it: whole nanometres, a half away from zero (Python's ``round`` takes the even one)."""
    return int(math.copysign(math.floor(abs(value * 1e6) + 0.5), value))


def _arc_points(node: Any, what: str) -> list[tuple[float, float]]:
    """Points whose box holds the three-point arc of ``node``, at the whole nanometres KiCad keeps. Refuses an arc
    KiCad 10.0.9 was measured to draw in another way than its three points say."""
    whole = [tuple(_nanometres(v) for v in _pair(_one(node, k), k)) for k in ("start", "mid", "end")]
    (ax, ay), (bx, by), (cx, cy) = whole
    start, mid, end = ((x / 1e6, y / 1e6) for x, y in whole)
    first, second = math.dist(start, mid), math.dist(mid, end)
    if start == mid == end:  # a dot
        return [start, mid, end]
    if start == end:  # KiCad: a full circle in a polygon, nothing as a gr_arc
        raise RawGeometryError(f"an arc in its {what} that starts and ends at the same point")
    chord = math.dist(start, end)
    cross = abs((bx - ax) * (cy - ay) - (by - ay) * (cx - ax)) / 1e12  # exact in whole nanometres
    radius = first * second * chord / (2 * cross) if cross else math.inf
    if node.name == "fp_arc" and cross and first**2 + second**2 > chord**2 and radius * 1e-6 / chord > _MIDDLE_ERROR_MM:
        # more than half a circle: KiCad rounds the points again after turning a placed copy, and 1 nm moves the circle
        raise RawGeometryError(f"an arc in its {what} that is almost closed")
    if node.name != "arc":  # gr_arc, fp_arc
        # KiCad writes the true middle. Off it by ``off`` along the chord it draws an arc about off**2 / 2r away, and
        # further off the rest of the circle or an arc of another radius.
        off = abs(first**2 - second**2) / (2 * chord)
        if off > _MIDDLE_SHARE * min(radius, chord) or off**2 / (2 * radius) > _MIDDLE_ERROR_MM:
            raise RawGeometryError(f"a {node.name} whose mid is not the middle of the arc")
    if cross == 0:  # on one line: KiCad draws the line
        return [start, mid, end]
    if radius > _MAX_ARC_RADIUS_MM:  # KiCad's numbers end at 2147 mm
        raise RawGeometryError(f"an arc in its {what} with a radius above {_MAX_ARC_RADIUS_MM:g} mm")
    return raw_geometry.arc_extent(start, mid, end) or [start, mid, end]


def _primitive_box(prim: Any) -> tuple[float, float, float, float]:
    """The pad-local box of one custom-pad primitive with its line width as KiCad draws it."""
    if prim.name not in _PRIMITIVES:
        raise RawGeometryError(f"a custom primitive {prim.name}")
    _only(prim, _PRIMITIVE_TOKENS, prim.name)
    parts = {name: _one(prim, name) for name in _PRIMITIVE_TOKENS}
    for name in ("start", "end", "center", "mid"):
        if parts[name] is not None:
            _pair(parts[name], name)
    if parts["width"] is not None and parts["stroke"] is not None:
        raise RawGeometryError(f"both a width and a stroke in its {prim.name}")
    holder = parts["width"] if parts["stroke"] is None else _one(parts["stroke"], "width")
    width = raw_geometry.num(holder.values[0], "(width)") if holder is not None and holder.values else 0.0
    if prim.name in ("gr_poly", "gr_curve", "gr_arc"):  # raw_geometry.primitive_box skips an arc between the points
        points: list[tuple[float, float]] = []
        if prim.name == "gr_arc":
            points = _arc_points(prim, prim.name)
        for part in parts["pts"].children if parts["pts"] is not None else []:
            if part.name == "arc":
                _only(part, {"start", "mid", "end"}, "polygon arc")
                points += _arc_points(part, prim.name)
            elif part.name == "xy":
                points.append(_pair(part, "xy"))
            else:
                raise RawGeometryError(f"a point token {part.name} in its {prim.name}")
        if not points:
            raise RawGeometryError(f"a {prim.name} without points")
        half = abs(width) / 2
        box = _hull([(x - half, y - half, x + half, y + half) for x, y in points])
    else:
        box = raw_geometry.primitive_box(prim)
    closed = prim.name in ("gr_rect", "gr_circle", "gr_poly")
    filled = closed and (parts["fill"] is None or parts["fill"].get_string(0) in ("yes", "solid"))
    grow = _DEFAULT_STROKE_MM / 2 if width < 1e-6 and not filled else 0.0
    return box[0] - grow, box[1] - grow, box[2] + grow, box[3] + grow


def _copper_box(pad: Any, rotation: float) -> tuple[float, float, float, float]:
    """The footprint-local box around one pad's copper, never smaller than it. Raises ``RawGeometryError`` with
    the form that is not proven measured."""
    _only(pad, _PAD_TOKENS, "")
    atoms = [str(c.value) for c in pad.children if c.is_atom]
    shape = atoms[2] if len(atoms) > 2 else ""
    if shape not in ("rect", "oval", "roundrect", "trapezoid", "circle", "custom"):
        raise RawGeometryError(f"shape {shape!r}")
    if words := [a for a in atoms[3:] if a != "locked"]:
        raise RawGeometryError(f"the word {words[0]!r}")
    at, size, drill, delta = (_one(pad, name) for name in ("at", "size", "drill", "rect_delta"))
    x, y = _pair(at, "at")
    angle = (raw_geometry.num(at.values[2], "(at) angle") if len(at.values) > 2 else 0.0) - rotation
    w, h = (abs(v) for v in _pair(size, "size"))
    centre = (x, y)
    if drill is not None:
        _only(drill, {"offset"}, "drill")
        if (offset := _one(drill, "offset")) is not None:  # the copper is shifted from (at), turned with the pad
            centre = raw_geometry.place(centre, angle, _pair(offset, "offset"))
    options, primitives = _one(pad, "options"), _one(pad, "primitives")
    anchor = "circle"  # KiCad's default
    if options is not None:
        _only(options, {"clearance", "anchor"}, "options")
        if (node := _one(options, "anchor")) is not None:
            anchor = str(node.get_string(0))
    if shape == "custom" and anchor not in ("circle", "rect"):
        raise RawGeometryError(f"anchor {anchor!r}")
    corners = [(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]
    boxes = []
    if shape == "circle" or (shape == "custom" and anchor == "circle"):  # KiCad draws the diameter size x
        boxes.append((centre[0] - w / 2, centre[1] - w / 2, centre[0] + w / 2, centre[1] + w / 2))
        corners = []
    elif shape == "trapezoid" and delta is not None and _pair(delta, "rect_delta") != (0.0, 0.0):
        try:
            corners = footprint_silk._trapezoid(pad, w / 2, h / 2, atoms[0])
        except footprint_silk.SilkError as exc:
            raise RawGeometryError(str(exc)) from exc
    if shape == "custom" and primitives is not None:
        for prim in primitives.children:
            if not prim.is_atom:
                x0, y0, x1, y1 = _primitive_box(prim)
                corners += [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    boxes += [(p[0], p[1], p[0], p[1]) for p in (raw_geometry.place(centre, angle, c) for c in corners)]
    return _hull(boxes)


def _own_turn(root: Any, placed: bool) -> float:
    """The turn to take away from the pad angles, which KiCad stores as absolute in a placed footprint. Refused where
    that is not proven: a library file with a turn (``pcbnew`` takes it from the angle of a pad after the ``(at)``,
    ``fp upgrade`` drops that ``(at)`` and keeps the angle), and a turned ``(at)`` after a pad (KiCad adds the turn to
    the angle of a pad it has already read, so that angle is relative)."""
    at = _one(root, "at")
    turn = raw_geometry.num(at.values[2], "the footprint's (at) angle") if at is not None and len(at.values) > 2 else 0.0
    if turn % 360 == 0:
        return 0.0
    if not placed:
        raise RawGeometryError(f"the library footprint is itself turned by {turn:g} degrees: its pad angles are not measured")
    first_pad = next((i for i, c in enumerate(root.children) if c.name == "pad"), len(root.children))
    if any(c is at for c in root.children[first_pad:]):
        raise RawGeometryError("the footprint's turned (at) follows a pad: its pad angles are not measured")
    return turn


def _pads(root: Any, placed: bool = False) -> list[tuple[str, tuple[float, float, float, float]]]:
    """(pad number, box round its copper) of every pad, footprint-local. ``placed``: a footprint on a board, not a
    library file. Raises ``UnmeasuredPads`` naming every pad that cannot be measured, ``RawGeometryError`` for a
    footprint turn that is not proven (``_own_turn``)."""
    rotation = _own_turn(root, placed)
    out, unmeasured = [], []
    for pad in root.find_all("pad"):
        name = str(pad.get_string(0) or "")
        if not name:
            at = pad.find("at")
            name = "(unnumbered pad" + (f" at {at.values[0]:g}, {at.values[1]:g})" if at is not None and len(at.values) > 1 and all(isinstance(v, (int, float)) for v in at.values[:2]) else ")")
        try:
            out.append((name, _copper_box(pad, rotation)))
        except RawGeometryError as exc:
            unmeasured.append({"pad": name, "reason": str(exc)})
    if unmeasured:
        raise UnmeasuredPads(unmeasured)
    return out


def _courtyard(root: Any) -> tuple[float, float, float, float] | None:
    for item in _crtyd_items(root):
        if item.name == "fp_arc":
            _arc_points(item, "courtyard")  # refuses an arc KiCad draws otherwise: its box could be too large
    points = placement_anchor._courtyard_points(root, (0.0, 0.0), 0.0)
    if not points:
        return None
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _hull(boxes: list[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
    return min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)


def _snapped(box: tuple[float, float, float, float], margin: float) -> tuple[float, float, float, float]:
    """``box`` grown by ``margin`` and rounded outward to the 0.01 mm grid."""
    def down(v: float) -> float:
        return math.floor(round(v / GRID_MM, 6)) * GRID_MM

    def up(v: float) -> float:
        return math.ceil(round(v / GRID_MM, 6)) * GRID_MM

    return (round(down(box[0] - margin), 6), round(down(box[1] - margin), 6),
            round(up(box[2] + margin), 6), round(up(box[3] + margin), 6))  # fmt: skip


def check(root: Any, margin: float = MARGIN_MM, placed: bool = False) -> dict:
    """Does the courtyard enclose every pad? ``encloses`` is False without a courtyard when the
    footprint has pads. ``uncovered_pads`` lists the pad numbers; ``will_be_set_to`` is what ``fix``
    would write. Raises ``UnmeasuredPads`` when any pad's copper is not proven measured (no answer for the
    footprint then, not even a partial one) and ``RawGeometryError`` for a courtyard item without numbers,
    a courtyard arc KiCad draws otherwise than written or a turn that is not proven. ``placed``: see ``_pads``."""
    pads = _pads(root, placed)
    court = _courtyard(root)
    uncovered = [
        n for n, b in pads
        if court is None or b[0] < court[0] - _TOL or b[1] < court[1] - _TOL or b[2] > court[2] + _TOL or b[3] > court[3] + _TOL
    ]  # fmt: skip
    pads_box = _hull([b for _, b in pads]) if pads else None
    return {
        "encloses": not uncovered and (court is not None or not pads),
        "uncovered_pads": uncovered,
        "courtyard_box": None if court is None else _round(court),
        "pads_box": None if pads_box is None else _round(pads_box),
        "will_be_set_to": None if pads_box is None else _round(_hull([_snapped(pads_box, margin)] + ([court] if court else []))),
    }


def _crtyd_items(root: Any) -> list[Any]:
    out = []
    for node in root.children:
        if node.is_atom or not (node.name or "").startswith("fp_"):
            continue
        layer = node.find("layer")
        if layer is not None and layer.values and layer.values[0] in _COURTYARD_LAYERS:
            out.append(node)
    return out


def fix(root: Any, margin: float = MARGIN_MM) -> Box | None:
    """Replace the courtyard by one rectangle around the pads plus ``margin`` (on the 0.01 mm grid)
    and the old courtyard's box, so a body larger than the pads stays enclosed. Returns the box, or
    ``None`` and writes nothing for a footprint without pads or whose courtyard already encloses
    every pad (a good courtyard, a circle or a polygon too, is never rewritten)."""
    fit = check(root, margin)
    box = fit["will_be_set_to"]
    if box is None or fit["encloses"]:
        return None
    apply_box(root, box)
    return box


def apply_box(root: Any, box: Box) -> None:
    """Replace the courtyard items of ``root`` by one rectangle ``box`` (footprint-local mm), on the layer of
    the first old courtyard item (``F.CrtYd`` without one). The caller decides the box."""
    old = _crtyd_items(root)
    layer = (old[0].find("layer").values[0] if old else "F.CrtYd")
    for node in old:
        root.children.remove(node)
    x0, y0, x1, y1 = box
    n, s = write_layer.number, write_layer.string
    if root.name == "module":  # the old format has no fp_rect
        for a, b in (((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))):
            root.append(write_layer.SExp.list(
                "fp_line", write_layer.SExp.list("start", n(a[0]), n(a[1])), write_layer.SExp.list("end", n(b[0]), n(b[1])),
                write_layer.SExp.list("layer", write_layer.symbol(layer)), write_layer.SExp.list("width", n(LINE_WIDTH_MM)),
            ))  # fmt: skip
        return
    root.append(write_layer.SExp.list(
        "fp_rect", write_layer.SExp.list("start", n(x0), n(y0)), write_layer.SExp.list("end", n(x1), n(y1)),
        write_layer.SExp.list("stroke", write_layer.SExp.list("width", n(LINE_WIDTH_MM)),
                              write_layer.SExp.list("type", write_layer.symbol("solid"))),
        write_layer.SExp.list("fill", write_layer.symbol("none")), write_layer.SExp.list("layer", s(layer)),
    ))  # fmt: skip


def describe(fit: dict) -> str:
    """One phrase for a failed ``check``: no courtyard at all, or the box that misses pads."""
    if fit["courtyard_box"] is None:
        return "the footprint has no courtyard"
    return f"the courtyard {fit['courtyard_box']} does not enclose pad(s) {', '.join(fit['uncovered_pads'])}"


def _library_problem(library_name: str, library_dir: str) -> str | None:
    text = str(library_dir).replace("\\", "/")
    if not text or text.startswith("/") or ":" in text or any(p in ("", ".", "..") for p in text.split("/")):
        return f"library_dir {library_dir!r} must be a folder below the project, without '..' or a drive"
    if not library_name or library_name in (".", "..") or any(c in str(library_name) for c in "/\\:"):
        return f"library_name {library_name!r} must be a plain library name"
    return None


def list_adopted(
    pcb_path: str | Path, library_name: str = "project_parts", library_dir: str = "lib", margin: float = MARGIN_MM
) -> dict:
    """Read-only: every footprint of the project's adopted library (``<library_dir>/<library_name>.pretty``
    beside the board) whose courtyard does not enclose every pad. Nothing is written."""
    if (problem := _library_problem(library_name, library_dir)) is not None:
        return {"status": "error", "reason": problem}
    base = Path(pcb_path).parent / Path(*library_dir.replace("\\", "/").split("/"))
    pretty = base / f"{library_name}.pretty"
    if not pretty.is_dir():
        return {"status": "incomplete", "reason": f"{pretty.name} is not a folder beside the board: nothing was checked"}
    violations, unreadable = [], []
    files = sorted(pretty.glob("*.kicad_mod"))
    for file in files:
        try:
            result = check(write_layer.load(file), margin)
        except Exception as exc:  # noqa: BLE001 - an unreadable footprint is reported, never counted clean
            unreadable.append({"footprint": file.stem, "reason": str(exc)})
            continue
        if not result["encloses"]:
            violations.append({"footprint": file.stem, "severity": "error", **result})
    return {
        "status": "ok" if not unreadable else "incomplete",
        "library": str(pretty),
        "checked": len(files),
        "violations": violations,
        "unreadable": unreadable,
        "note": "read-only: nothing was changed. propose_courtyard_rewrite/confirm_courtyard_rewrite fix the ones listed here (adoption never overwrites); new adoptions set the courtyard to the pads plus margin.",
    }


def _board_reference(fp: Any) -> str:
    for p in fp.find_all("property"):
        if p.get_string(0) == "Reference" and p.get_string(1):
            return str(p.get_string(1))
    for t in fp.find_all("fp_text"):  # the older format
        if t.get_string(0) == "reference" and t.get_string(1):
            return str(t.get_string(1))
    return ""


def list_board(
    pcb_path: str | Path, library_name: str = "project_parts", library_dir: str = "lib", margin: float = MARGIN_MM
) -> dict:
    """Read-only (issue 483): every footprint placed on the board whose courtyard does not enclose every pad,
    whatever library it came from. A placed footprint's pad angles are board-absolute, so each pad is measured
    against the footprint's own turn (also on the back side: checked against KiCad's own parse). A footprint with no
    courtyard is listed with ``courtyard_box`` null; one that cannot be measured is listed under ``unmeasured``.
    ``proposed_box`` is ``will_be_set_to`` computed on this placed copy: the box that encloses its pads plus the margin,
    joined with its own courtyard, footprint-local. The rewrite sets a copy's courtyard from the library footprint,
    which differs from it when the copy is out of date with its library file.
    ``rewritable`` and ``rewrite_blocker`` come from ``courtyard_rewrite._plan`` itself, the one decision
    ``propose_courtyard_rewrite`` makes, read from the library at ``library_dir`` beside the board: true when that
    tool would take the row, else the reason it would refuse (a footprint of another library: adopt it first).
    ``duplicate_references`` lists a reference used by more than one footprint (rows are then ambiguous)."""
    from boardproof import courtyard_rewrite

    if (problem := _library_problem(library_name, library_dir)) is not None:
        return {"status": "error", "reason": problem}
    root = write_layer.load(pcb_path)
    fps = [n for n in root.children if not n.is_atom and n.name in ("footprint", "module")]
    violations, unmeasured = [], []
    refs: dict[str, int] = {}
    prefix = f"{library_name}:"
    for fp in fps:
        lib_id = str(fp.get_string(0) or "")
        ref = _board_reference(fp)
        refs[ref] = refs.get(ref, 0) + 1
        back = (fp.find("layer").get_string(0) if fp.find("layer") else None) == "B.Cu"
        try:
            result = check(fp, margin, placed=True)
        except Exception as exc:  # noqa: BLE001 - unmeasurable is listed, never counted clean
            unmeasured.append({"reference": ref, "footprint": lib_id, "reason": str(exc)})
            continue
        if not result["encloses"]:
            violations.append({
                "reference": ref, "footprint": lib_id, "severity": "error", "side": "back" if back else "front",
                "adopted": lib_id.startswith(prefix), "proposed_box": result["will_be_set_to"], **result,
            })  # fmt: skip
    names = sorted({v["footprint"][len(prefix):] for v in violations if v["adopted"]})
    blockers: dict[str, str | None] = {}
    plain = [n for n in names if courtyard_rewrite._names_problem([n]) is None]
    for n in names:
        if n not in plain:
            blockers[n] = "the footprint name is not a plain name: propose_courtyard_rewrite refuses it"
    if plain:
        try:
            plan = courtyard_rewrite._plan(Path(pcb_path), plain, library_name, library_dir, margin)
        except Exception as exc:  # noqa: BLE001 - an unreadable library is said, never counted rewritable
            plan = {"rewrite": [], "refused": []}
            blockers.update({n: f"the rewrite could not be planned: {exc}" for n in plain})
        blockers.update({e["footprint"]: None for e in plan["rewrite"]})
        blockers.update({e["footprint"]: e["reason"] for e in plan["refused"]})
    for v in violations:
        blocker = blockers.get(v["footprint"][len(prefix):], "not planned") if v["adopted"] else (
            "not in the adopted library: adopt it first (propose_adopt_parts)")
        v["rewritable"], v["rewrite_blocker"] = blocker is None, blocker
    return {
        "status": "ok" if not unmeasured else "incomplete", "checked": len(fps), "violations": violations,
        "unmeasured": unmeasured, "duplicate_references": sorted(r for r, n in refs.items() if n > 1 and r),
    }
