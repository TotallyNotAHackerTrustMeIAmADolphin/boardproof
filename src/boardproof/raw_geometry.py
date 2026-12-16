"""Geometry readers on raw tokens: the sanctioned source for position and geometry facts on a
``.kicad_pcb`` (build ticket 43; CLAUDE.md hard rule 2, docs/ARCHITECTURE.md decision 1).

Every value here is evaluated from the board's own S-expression tokens (``(at ...)``,
``(size ...)``, ``(polygon ...)``, the Edge.Cuts ``gr_*``/``fp_*`` items), never from a
``kicad_tools`` convenience property: ``Footprint.position`` and ``Zone.polygon`` are
board-local (page minus the Edge.Cuts bounding-box corner) and ``Pad.position`` is
footprint-local, so each has been mistaken for a page position before (P4-11).

**Frame.** All positions are in the file's own frame, the one KiCad stores and pcbnew reports:
page millimetres, x to the right, **y down**, angles in degrees counter-clockwise as seen on
screen. To compare with ``kicad-cli`` exports, negate y (they are y up) and, for
``--use-drill-file-origin`` and IPC-D-356, subtract the aux origin first
(:func:`read_origins`).

**Footprints and pads.** A footprint's ``(at x y angle)`` is its page position and rotation.
A pad's ``(at x y angle)`` holds x, y in the footprint's own (unrotated) frame, and an angle
that is **board-absolute** (KiCad writes footprint rotation plus the pad's own rotation; an
omitted angle means 0 absolute, not 0 relative). The page position is
``fp + R(fp_angle) * (x, y)`` with ``R`` KiCad's screen-CCW rotation on a y-down axis:
``X = fx + x cos(a) + y sin(a)``, ``Y = fy - x sin(a) + y cos(a)``. Back-side footprints are
stored already mirrored, so the same formula holds. Proven against ``kicad-cli pcb export pos``,
``kicad-cli pcb export ipcd356`` and KiCad's ``pcbnew`` on KiCad's own demo boards
(``tests/test_raw_geometry.py``).

Readers take a path or an already parsed ``kicad_pcb`` root (``write_layer.load``).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

Point = tuple[float, float]


class RawGeometryError(ValueError):
    """A token the reader needs is missing or malformed; the message names it."""


@dataclass(frozen=True)
class PadCopper:
    """One copper entry of a pad as stored: ``layer`` is "F.Cu" for the pad's own
    ``(shape)``/``(size)``, else the padstack's ``(layer ...)`` name ("Inner", "B.Cu",
    "In<n>.Cu").

    Not exposed (a note for ticket 44's callers): a roundrect's ``roundrect_rratio``, a
    chamfered rect's ``chamfer_ratio`` and ``(chamfer ...)`` corners (KiCad writes a chamfered
    rect as ``roundrect`` plus those tokens), a trapezoid's ``rect_delta``, a custom pad's
    primitives and the pad offset. ``shape`` and ``size_mm`` are the pad's bounding rectangle
    in its own frame, not its exact outline."""

    layer: str
    shape: str  # circle, rect, oval, trapezoid, roundrect, custom (a chamfered rect is roundrect)
    size_mm: Point  # in the pad's own frame (before its rotation)


_STACK_MODES = ("normal", "front_inner_back", "custom")


def _is_inner(layer: str) -> bool:
    return layer.startswith("In") and layer.endswith(".Cu") and layer[2:-3].isdigit() and int(layer[2:-3]) > 0


@dataclass(frozen=True)
class PadGeometry:
    number: str  # "" for an unnumbered pad (a mounting hole, an NPTH)
    uuid: str
    kind: str  # thru_hole, smd, connect, np_thru_hole
    shape: str  # the pad's own (F.Cu) shape: circle, rect, oval, trapezoid, roundrect, custom
    at_mm: Point  # PAGE frame, y down: the footprint's placement applied
    # The raw (at x y): the footprint's own frame, unrotated and, on a back-side footprint,
    # already mirrored (KiCad stores the flipped footprint).
    local_mm: Point
    angle_deg: float  # BOARD-ABSOLUTE, as stored (footprint rotation included)
    local_angle_deg: float  # relative to the footprint, in [0, 360)
    # The pad's own (size w h), in its own frame (before its rotation). This is KiCad's F.Cu
    # entry, also on a back-side footprint: with a padstack the copper on any other layer can
    # differ, so ask copper_on(layer).
    size_mm: Point
    custom_box: tuple[float, float, float, float] | None = None  # custom pad: its primitives' box, pad-local (before the pad's angle)
    stack_mode: str = "normal"  # normal, front_inner_back, custom: KiCad 10's (padstack (mode))
    copper: tuple[PadCopper, ...] = ()  # the F.Cu entry first, then the padstack's, as stored
    layers: tuple[str, ...] = ()  # the pad's (layers ...) as stored: "*.Cu", "F&B.Cu", names
    # The board's copper layers from its (layers ...) table, in stack order, as (canonical name,
    # user name or ""); None when the board has no table.
    board_copper: tuple[tuple[str, str], ...] | None = None
    remove_unused_layers: bool = False  # (remove_unused_layers yes); a bare token means yes
    keep_end_layers: bool = False  # (keep_end_layers yes): F.Cu and B.Cu stay flashed
    zone_layer_connections: tuple[str, ...] = ()  # layers a zone connects it on, as stored
    rratio: float = 0.25  # the pad's own (roundrect_rratio r); KiCad's default when absent
    chamfered: bool = False  # the pad has (chamfer_ratio ...) or (chamfer ...): its outline is not a plain roundrect
    offset_mm: Point = (0.0, 0.0)  # (drill (offset x y)): the copper centre is (at) plus this, turned with the pad
    # carries_copper decides from the front copper only, while KiCad's PAD::FlashLayer decides per layer. Kept on
    # purpose: measured in the issue 425 review, an NPTH 2 mm pad on a 2 mm drill with a 4 mm B.Cu padstack circle at
    # the board edge gets no report from KiCad 10 DRC and none from copper_edge. Do not "fix" this into a divergence.
    carries_copper: bool = True  # False only for an np_thru_hole pad KiCad flashes nowhere (npth_ring)

    def copper_on(self, layer: str) -> PadCopper:
        """The pad's copper shape and size on the copper ``layer`` (a canonical name: "F.Cu",
        "In<n>.Cu", "B.Cu"), resolved as KiCad does by ``stack_mode``.

        Raises ``RawGeometryError`` naming the pad where the file does not put copper there,
        or does not say: a layer that is not copper or not on the board; a layer outside the
        pad's ``(layers ...)`` (wildcards ``*.Cu`` and ``F&B.Cu`` resolved against the board's
        table; only canonical names count: a board user layer name there is KiCad's Rescue
        layer, not copper, and it and any other token naming copper refuse every layer); an
        ``np_thru_hole`` pad KiCad flashes nowhere (``npth_ring``) or one with a padstack; a ``remove_unused_layers`` pad on a
        layer neither ``keep_end_layers`` nor ``zone_layer_connections`` keeps (KiCad flashes it
        only where a track or via connects, which the file does not state); a layer a
        front_inner_back padstack holds no entry for (a custom one falls back to the pad's own shape)."""
        what = f"pad {self.number or '?'} ({self.uuid or 'no uuid'})"
        if layer != "F.Cu" and layer != "B.Cu" and not _is_inner(layer):
            raise RawGeometryError(f"{what}: {layer!r} is not a copper layer")
        if self.board_copper is None:
            raise RawGeometryError(f"{what}: the board has no (layers ...) table, so its copper layers are unknown")
        board = [name for name, _ in self.board_copper]
        if layer not in board:
            raise RawGeometryError(f"{what}: the board has no copper layer {layer!r} (it has {board})")
        if layer not in self._on_copper(what):
            raise RawGeometryError(f"{what} is not on {layer!r} (its layers: {list(self.layers)})")
        if self.kind == "np_thru_hole" and (not self.carries_copper or self.stack_mode != "normal"):
            raise RawGeometryError(
                f"{what} is np_thru_hole: " + ("no larger than its hole, so KiCad flashes no copper" if not self.carries_copper
                                               else "its per-layer padstack copper is not resolved"))
        if self.remove_unused_layers and layer not in self.zone_layer_connections and not (
                self.keep_end_layers and layer in ("F.Cu", "B.Cu")):
            raise RawGeometryError(
                f"{what}: with (remove_unused_layers yes) KiCad flashes {layer!r} only where a track "
                "or via connects, which the file does not state")
        if self.stack_mode == "normal" or layer == "F.Cu":
            return self.copper[0]
        key = "Inner" if self.stack_mode == "front_inner_back" and _is_inner(layer) else layer
        for entry in self.copper[1:]:
            if entry.layer == key:
                return entry
        if self.stack_mode == "custom":
            # PADSTACK::EffectiveLayerFor (pcbnew/padstack.cpp): custom mode with no entry for the layer uses
            # ALL_LAYERS (== F_Cu, the pad's own shape); front_inner_back always holds all sides, so a gap stays unread.
            return self.copper[0]
        raise RawGeometryError(f"{what}: its {self.stack_mode} padstack holds no {key!r} entry")

    def _on_copper(self, what: str) -> set[str]:
        """The board copper layers the pad's ``(layers ...)`` puts it on."""
        board = self.board_copper or ()
        names = {name for name, _ in board}
        users = {user for _, user in board if user}
        on: set[str] = set()
        for token in self.layers:
            if token == "*.Cu":
                on |= names
            elif token == "F&B.Cu":
                on |= names & {"F.Cu", "B.Cu"}
            elif token in names:
                on.add(token)
            elif token in users:  # KiCad 10.0.7: not that copper layer (delta review 2)
                raise RawGeometryError(
                    f"{what}: pad layer {token!r} is a board user layer name; KiCad reads a user layer "
                    "name in a pad's layers as the Rescue layer, not as copper")
            elif token.endswith(".Cu"):  # "*In.Cu", a legacy "Inner1.Cu", a layer the board lacks
                raise RawGeometryError(
                    f"{what}: pad layer {token!r} is not resolved against the board's copper {sorted(names)}")
        return on


@dataclass(frozen=True)
class FootprintGeometry:
    reference: str  # "" when the footprint has none
    uuid: str
    lib_id: str
    side: str  # "front" or "back" (the footprint's (layer ...))
    at_mm: Point  # page frame, y down
    angle_deg: float  # as stored
    pads: tuple[PadGeometry, ...] = ()


def _root(board: Any) -> Any:
    if isinstance(board, (str, Path)):
        from boardproof import write_layer

        board = write_layer.load(board)
    if getattr(board, "name", None) != "kicad_pcb":
        raise RawGeometryError(f"not a kicad_pcb root: {getattr(board, 'name', board)!r}")
    from boardproof import write_layer

    write_layer.check_file_version(board)  # a parsed tree not made by write_layer.load is checked too
    return board


def num(value: Any, what: str) -> float:
    try:
        number = float(value) if not isinstance(value, bool) else math.nan
    except (TypeError, ValueError):
        number = math.nan
    if not math.isfinite(number):  # nan or inf would poison every box built from it
        raise RawGeometryError(f"{what}: {value!r} is not a finite number")
    return number


def _children(node: Any, name: str) -> list[Any]:
    return [c for c in node.children if not c.is_atom and c.name == name]


def at_of(node: Any, what: str) -> tuple[float, float, float]:
    own = _children(node, "at")  # direct children only: find() also returns a nested pad's or text's (at)
    at = own[0] if own else None
    if at is None or len(at.values) < 2:
        raise RawGeometryError(f"{what} has no (at x y)")
    values = at.values
    angle = num(values[2], f"{what} (at) angle") if len(values) > 2 else 0.0
    return num(values[0], f"{what} (at) x"), num(values[1], f"{what} (at) y"), angle


def reference_of(footprint: Any) -> str:
    for child in footprint.children:
        if child.is_atom or len(child.children) < 2:
            continue
        if child.name == "property" and child.children[0].value == "Reference":
            return str(child.children[1].value)
        if child.name == "fp_text" and child.children[0].value == "reference":
            return str(child.children[1].value)
    return ""


def _uuid(node: Any) -> str:
    uuid = node.find("uuid")
    return str(uuid.values[0]) if uuid is not None and uuid.values else ""


def _side(footprint: Any) -> str:
    layer = footprint.find("layer")
    return "back" if layer is not None and layer.values and layer.values[0] == "B.Cu" else "front"


def read_footprints(board: Any, only: set[str] | None = None) -> list[FootprintGeometry]:
    """Every footprint on the board (or only those whose reference is in ``only``; the others are
    not read, so a footprint that cannot be measured does not matter), in file order."""
    root = _root(board)
    copper = board_copper_layers(root)
    out = []
    for fp in _children(root, "footprint"):
        reference = reference_of(fp)
        if only is not None and reference not in only:
            continue
        lib_id = str(fp.children[0].value) if fp.children and fp.children[0].is_atom else ""
        what = f"footprint {reference or lib_id or '?'}"
        x, y, angle = at_of(fp, what)
        pads = tuple(_pad(pad, (x, y), angle, what, copper) for pad in _children(fp, "pad"))
        out.append(FootprintGeometry(reference, _uuid(fp), lib_id, _side(fp), (x, y), angle, pads))
    return out


def place(origin: Point, angle_deg: float, local: Point) -> Point:
    """A point in a footprint's own frame, placed on the page: KiCad's rotation on a y-down
    axis (counter-clockwise on screen) by the footprint's angle, then the translation."""
    cos, sin = angle_cos_sin(angle_deg)
    lx, ly = local
    return (origin[0] + lx * cos + ly * sin + 0.0, origin[1] - lx * sin + ly * cos + 0.0)


def board_copper_layers(root: Any) -> tuple[tuple[str, str], ...] | None:
    """The copper rows of the board's ``(layers (0 "F.Cu" signal ["user name"]) ...)`` table,
    in file order, as (canonical name, user name or ""); None without a table."""
    tables = _children(root, "layers")
    if not tables:
        return None
    rows = []
    for row in tables[0].children:
        values = [] if row.is_atom else row.values
        name = str(values[0]) if values else ""
        if name in ("F.Cu", "B.Cu") or _is_inner(name):
            rows.append((name, str(values[2]) if len(values) > 2 else ""))
    return tuple(rows)


def _yes_no(pad: Any, name: str, what: str) -> bool:
    """A pad flag such as ``(remove_unused_layers yes)``: absent is no, a bare token is yes
    (KiCad's parser reads it so)."""
    found = _children(pad, name)
    if not found:
        return False
    values = found[0].values
    if not values:
        return True
    if str(values[0]) not in ("yes", "no") or len(found) > 1:
        raise RawGeometryError(f"{what}: ({name} {' '.join(map(str, values))}) is not one yes or no")
    return str(values[0]) == "yes"


def primitive_box(node: Any) -> tuple[float, float, float, float]:
    """The pad-local box of one custom-pad primitive, with half its line width."""

    def xy(name: str) -> tuple[float, float]:
        child = node.find(name)
        if child is None or len(child.values) < 2:
            raise RawGeometryError(f"a ({node.name} ...) primitive has no ({name} x y)")
        return float(child.values[0]), float(child.values[1])

    kind = node.name
    if kind in ("gr_line", "gr_rect"):
        points = [xy("start"), xy("end")]
    elif kind == "gr_circle":
        (cx, cy), (ex, ey) = xy("center"), xy("end")
        r = math.hypot(ex - cx, ey - cy)
        points = [(cx - r, cy - r), (cx + r, cy + r)]
    elif kind == "gr_arc":
        points = arc_extent(xy("start"), xy("mid"), xy("end")) or [xy("start"), xy("mid"), xy("end")]
    elif kind in ("gr_poly", "gr_curve", "gr_bezier"):
        pts = node.find("pts")
        points = [
            (float(c.values[0]), float(c.values[1]))
            for c in (pts.children if pts is not None else [])
            if not c.is_atom and c.name == "xy" and len(c.values) >= 2
        ]
        if not points:
            raise RawGeometryError(f"a ({kind} ...) primitive has no points")
    else:
        raise RawGeometryError(f"a custom pad primitive ({kind} ...) is not measured")
    width = node.find("width")
    half = abs(float(width.values[0])) / 2 if width is not None and width.values else 0.0
    return (
        min(p[0] for p in points) - half, min(p[1] for p in points) - half,
        max(p[0] for p in points) + half, max(p[1] for p in points) + half,
    )  # fmt: skip


def _custom_box(pad: Any, shape: str) -> tuple[float, float, float, float] | None:
    """Pad-local hull of a custom pad's primitives; None for any other shape. Raises for a primitive not measured."""
    if shape != "custom":
        return None
    prims = pad.find("primitives")
    boxes = [primitive_box(c) for c in (prims.children if prims is not None else []) if not c.is_atom]
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def _pad(pad: Any, fp_at: Point, fp_angle: float, owner: str,
         board_copper: tuple[tuple[str, str], ...] | None = None) -> PadGeometry:
    atoms = [c.value for c in pad.children if c.is_atom]
    number = str(atoms[0]) if atoms else ""
    what = f"{owner} pad {number or '?'}"
    lx, ly, angle = at_of(pad, what)
    shape = str(atoms[2]) if len(atoms) > 2 else ""
    front = PadCopper("F.Cu", shape, _size(pad, what))
    mode, stack = _padstack(pad, what)
    return PadGeometry(
        number=number,
        uuid=_uuid(pad),
        kind=str(atoms[1]) if len(atoms) > 1 else "",
        shape=shape,
        at_mm=place(fp_at, fp_angle, (lx, ly)),
        local_mm=(lx, ly),
        angle_deg=angle,
        local_angle_deg=(angle - fp_angle) % 360.0 + 0.0,
        size_mm=front.size_mm,
        custom_box=_custom_box(pad, shape),
        stack_mode=mode,
        copper=(front, *stack),
        layers=_strings(pad, "layers"),
        board_copper=board_copper,
        remove_unused_layers=_yes_no(pad, "remove_unused_layers", what),
        keep_end_layers=_yes_no(pad, "keep_end_layers", what),
        zone_layer_connections=_strings(pad, "zone_layer_connections"),
        rratio=_rratio(pad, what),
        chamfered=any(not c.is_atom and c.name in ("chamfer", "chamfer_ratio") for c in pad.children),
        offset_mm=_drill_offset(pad, what),
        carries_copper=atoms[1:2] != ["np_thru_hole"] or npth_ring(
            shape, front.size_mm[0] / 2, front.size_mm[1] / 2, drill := pad.find("drill"),
            drill.find("offset") if drill is not None else None),
    )


def read_pad(pad: Any, fp_at: Point, fp_angle: float, owner: str,
             board_copper: tuple[tuple[str, str], ...] | None) -> PadGeometry:
    """One raw ``(pad ...)`` node of a footprint placed at ``fp_at``/``fp_angle``, as ``read_footprints`` reads it."""
    return _pad(pad, fp_at, fp_angle, owner, board_copper)


def _rratio(pad: Any, what: str) -> float:
    node = pad.find("roundrect_rratio")
    return num(node.values[0], f"{what} roundrect_rratio") if node is not None and node.values else 0.25


def npth_ring(shape: str, a: float, b: float, drill: Any, offset: Any) -> bool:
    """Whether KiCad gives an np_thru_hole pad copper, as ``PAD::IsOnCopperLayer`` does (issue 422,
    measured with kicad-cli 10.0 fp export svg) and ``PAD::FlashLayer`` decides: none only for a
    circle pad on a round drill or an oval pad on an oblong drill, centred and no larger than it;
    any other shape pairing, an offset or an unreadable drill counts as copper."""
    values = drill.values if drill is not None else []
    sizes = [float(v) for v in values if not isinstance(v, str)]
    if not sizes or (offset is not None and any(float(v) for v in offset.values)):
        return True
    oblong = "oval" in values
    dx, dy = sizes[0], sizes[1] if len(sizes) > 1 else sizes[0]
    if shape == "circle" and not oblong:
        return 2 * a > dx
    if shape == "oval" and oblong:
        return 2 * a > dx or 2 * b > dy
    return True


def _drill_offset(pad: Any, what: str) -> Point:
    drill = pad.find("drill")
    offset = drill.find("offset") if drill is not None else None
    if offset is None or len(offset.values) < 2:
        return (0.0, 0.0)
    return (num(offset.values[0], f"{what} drill offset"), num(offset.values[1], f"{what} drill offset"))


def pad_covers(pad: PadGeometry, layer: str, point: Point) -> bool | None:
    """Whether ``point`` (page frame) on copper ``layer`` lies on the pad's copper, edge included.

    False when the pad's ``(layers ...)`` does not put it on ``layer`` or the point is outside even the pad's
    bounding circle; True or False from the exact outline of a circle, oval, rect or roundrect (its rratio), turned
    by the pad's board-absolute angle about its copper centre (``(at)`` plus the drill offset). None (not proven)
    for any other shape (custom, trapezoid, a chamfered rect), a padstack roundrect (its per-layer ratio is not
    read), and every case ``copper_on`` refuses (an np_thru_hole pad with no copper or a padstack, remove_unused_layers, an unresolved layer)."""
    cos, sin = angle_cos_sin(pad.angle_deg)
    cx, cy = place(pad.at_mm, pad.angle_deg, pad.offset_mm)
    dx, dy = point[0] - cx, point[1] - cy
    lx, ly = dx * cos - dy * sin, dx * sin + dy * cos  # the inverse of place's rotation
    box = pad.custom_box or (0.0, 0.0, 0.0, 0.0)
    reach = max([math.hypot(*c.size_mm) / 2 for c in pad.copper]
                + [math.hypot(box[i], box[j]) for i in (0, 2) for j in (1, 3)])
    if math.hypot(lx, ly) > reach + _EDGE_EPS_MM:
        return False
    try:
        if layer not in pad._on_copper("pad"):
            return False
        copper = pad.copper_on(layer)
    except RawGeometryError:
        return None
    w, h = copper.size_mm
    if copper.shape == "circle":
        return math.hypot(lx, ly) <= w / 2 + _EDGE_EPS_MM
    if pad.chamfered and copper.shape == "roundrect":
        return None
    if copper.shape == "rect":
        r = 0.0
    elif copper.shape == "oval":
        r = min(w, h) / 2
    elif copper.shape == "roundrect" and copper.layer == "F.Cu":
        r = min(max(pad.rratio, 0.0), 0.5) * min(w, h)
    else:
        return None
    ex, ey = max(abs(lx) - (w / 2 - r), 0.0), max(abs(ly) - (h / 2 - r), 0.0)
    return math.hypot(ex, ey) <= r + _EDGE_EPS_MM


_EDGE_EPS_MM = 1e-6


def pads_cover(pads: list[PadGeometry], layer: str, point: Point) -> bool | None:
    """True when any pad covers ``point`` on ``layer``; None when none does but one is not proven; else False."""
    seen = [pad_covers(p, layer, point) for p in pads]
    return True if True in seen else None if None in seen else False


def _strings(node: Any, name: str) -> tuple[str, ...]:
    found = _children(node, name)
    return tuple(str(v) for v in found[0].values) if found else ()


def _size(node: Any, what: str) -> Point:
    size = node.find("size")
    if size is None or len(size.values) < 2:
        raise RawGeometryError(f"{what} has no (size w h)")
    return (num(size.values[0], f"{what} size"), num(size.values[1], f"{what} size"))


def _padstack(pad: Any, what: str) -> tuple[str, tuple[PadCopper, ...]]:
    """KiCad 10's ``(padstack (mode m) (layer "<name>" (shape s) (size w h) ...) ...)``:
    front_inner_back holds "Inner" and "B.Cu", custom one entry per inner layer and "B.Cu".
    Any other form is refused, naming the pad: a guessed copper size is a wrong one."""
    stacks = _children(pad, "padstack")
    if not stacks:
        return "normal", ()
    if len(stacks) > 1:
        raise RawGeometryError(f"{what} has {len(stacks)} (padstack ...) nodes")
    node = stacks[0]
    mode_node = node.find("mode")
    mode = str(mode_node.values[0]) if mode_node is not None and mode_node.values else ""
    if mode not in _STACK_MODES:
        raise RawGeometryError(f"{what}: padstack mode {mode or '(none)'!r} is not one of {_STACK_MODES}")
    entries: list[PadCopper] = []
    for layer in _children(node, "layer"):
        name = str(layer.values[0]) if layer.values else ""
        # A custom "F.Cu" entry is refused although KiCad accepts it: parsePadstack (pcb_io_kicad_sexpr_parser.cpp,
        # case T_layer) takes any copper layer and its props replace the pad's own F_Cu shape (issue 426).
        allowed = (name in ("Inner", "B.Cu") if mode == "front_inner_back"
                   else mode == "custom" and (name == "B.Cu" or _is_inner(name)))
        if not allowed:
            raise RawGeometryError(f"{what}: a {mode} padstack cannot hold layer {name!r}")
        if any(e.layer == name for e in entries):
            raise RawGeometryError(f"{what}: padstack layer {name!r} is given twice")
        shape = layer.find("shape")
        if shape is None or not shape.values:
            raise RawGeometryError(f"{what}: padstack layer {name!r} has no (shape ...)")
        entries.append(PadCopper(name, str(shape.values[0]), _size(layer, f"{what} padstack layer {name!r}")))
    return mode, tuple(entries)


def angle_cos_sin(angle_deg: float) -> tuple[float, float]:
    """cos and sin of a KiCad angle, exact at multiples of 90 degrees."""
    quarter = angle_deg / 90.0
    if quarter == int(quarter):
        return ((1.0, 0.0), (0.0, 1.0), (-1.0, 0.0), (0.0, -1.0))[int(quarter) % 4]
    rad = math.radians(angle_deg)
    return math.cos(rad), math.sin(rad)


@dataclass(frozen=True)
class BoardOrigins:
    """The origins in ``(setup ...)``, page frame; (0, 0) when KiCad omitted the token."""

    aux_axis_mm: Point  # the drill/place origin: kicad-cli's --use-drill-file-origin, IPC-D-356
    grid_mm: Point


def read_origins(board: Any) -> BoardOrigins:
    root = _root(board)
    setup = root.find("setup")

    def point(name: str) -> Point:
        node = setup.find(name) if setup is not None else None
        if node is None:
            return (0.0, 0.0)
        if len(node.values) < 2:
            raise RawGeometryError(f"(setup ({name} ...)) needs x and y")
        return (num(node.values[0], name) + 0.0, num(node.values[1], name) + 0.0)

    return BoardOrigins(point("aux_axis_origin"), point("grid_origin"))


@dataclass(frozen=True)
class Arc:
    """A three-point arc as KiCad stores it (start, a point on the arc, end), page frame."""

    start: Point
    mid: Point
    end: Point


@dataclass(frozen=True)
class Contour:
    """One closed contour in file order: plain corner points and arcs, exactly as the
    ``(pts (xy ...) (arc (start ...) (mid ...) (end ...)))`` tokens hold them."""

    items: tuple[Point | Arc, ...]

    def corners(self) -> tuple[Point, ...]:
        """The contour's points with each arc reduced to its start and end (arc bulges are
        left out; use :func:`extent` for the exact bounding box)."""
        out: list[Point] = []
        for item in self.items:
            out += [item.start, item.end] if isinstance(item, Arc) else [item]
        return tuple(out)


@dataclass(frozen=True)
class ZoneGeometry:
    uuid: str
    name: str
    net: str  # "" for a rule area or a zone without a net
    layers: tuple[str, ...]  # as stored; may hold a wildcard such as "*.Cu" or "F&B.Cu"
    keepout: bool  # a rule area (keepout)
    outline: Contour  # KiCad reads the first (polygon ...) as the outline
    holes: tuple[Contour, ...]  # and every further one as a hole in it
    footprint_uuid: str | None = None  # set for a zone inside a footprint
    footprint_reference: str | None = None


def _point(node: Any, what: str) -> Point:
    if node is None or len(node.values) < 2:
        raise RawGeometryError(f"{what} needs x and y")
    return (num(node.values[0], what) + 0.0, num(node.values[1], what) + 0.0)


def _contour(pts: Any, what: str, to_page: Any = None) -> Contour:
    """A ``(pts ...)`` node. ``to_page`` maps a footprint-local point onto the page; zones are
    stored in page coordinates already, footprint polygons are not."""
    move = to_page or (lambda p: p)
    items: list[Point | Arc] = []
    for child in pts.children if pts is not None else []:
        if child.is_atom:
            continue
        if child.name == "xy":
            items.append(move(_point(child, f"{what} (xy)")))
        elif child.name == "arc":
            items.append(Arc(*(move(_point(child.find(k), f"{what} (arc {k})")) for k in ("start", "mid", "end"))))
        else:
            raise RawGeometryError(f"{what}: unknown point token ({child.name} ...)")
    if not items:
        raise RawGeometryError(f"{what} has no points")
    return Contour(tuple(items))


def _zone(node: Any, owner: Any) -> ZoneGeometry:
    uuid = _uuid(node)
    name_node = node.find("name")
    name = str(name_node.values[0]) if name_node is not None and name_node.values else ""
    what = f"zone {name or uuid or '?'}"
    net_name = node.find("net_name")
    net = node.find("net")
    if net_name is not None and net_name.values:
        net_text = str(net_name.values[0])
    elif net is not None and net.values and isinstance(net.values[0], str):
        net_text = net.values[0]
    else:
        net_text = ""
    layers: list[str] = []
    for tag in ("layer", "layers"):
        found = node.find(tag)
        if found is not None:
            layers += [str(v) for v in found.values]
    polygons = _children(node, "polygon")
    if not polygons:
        raise RawGeometryError(f"{what} has no (polygon ...)")
    contours = [_contour(p.find("pts"), what) for p in polygons]
    return ZoneGeometry(
        uuid=uuid, name=name, net=net_text, layers=tuple(layers),
        keepout=node.find("keepout") is not None,
        outline=contours[0], holes=tuple(contours[1:]),
        footprint_uuid=_uuid(owner) if owner is not None else None,
        footprint_reference=reference_of(owner) if owner is not None else None,
    )


def read_zones(board: Any) -> list[ZoneGeometry]:
    """Every zone and rule area: the board's own in file order, then those inside footprints
    (stored in page coordinates, with the footprint's placement already applied)."""
    root = _root(board)
    zones = [_zone(z, None) for z in _children(root, "zone")]
    for fp in _children(root, "footprint"):
        zones += [_zone(z, fp) for z in _children(fp, "zone")]
    return zones


def _is_int(value: Any) -> bool:
    return isinstance(value, int)  # the parser yields no bool


def direct_uuid(node: Any) -> str:
    """The node's own ``(uuid ...)``; ``find`` would also return a descendant's, so look at children."""
    for child in node.children:
        if not child.is_atom and child.name == "uuid" and child.values:
            return str(child.values[0])
    return ""


def align_raw(models: list, raws: list, what: str, same: Any = None) -> list:
    """The raw node of each model object. By uuid where the model's uuid names exactly one raw
    node's own uuid, else by file order; the counts must agree, a uuid both sides carry must
    match and ``same(model, raw)`` (a second key: reference, layer) must hold, otherwise
    RawGeometryError (some boards have objects with no own uuid)."""
    if len(models) != len(raws):
        raise RawGeometryError(f"the model has {len(models)} {what}s, the raw board {len(raws)}")
    own = [direct_uuid(r) for r in raws]
    out = []
    for model, raw, ru in zip(models, raws, own, strict=True):
        mu = getattr(model, "uuid", "") or ""
        if mu and ru and mu != ru:
            if own.count(mu) != 1:
                raise RawGeometryError(f"{what} {mu!r} is not in the raw board at its place")
            raw = raws[own.index(mu)]
        if same is not None and not same(model, raw):
            raise RawGeometryError(f"a {what} of the model does not match the raw {what} it was paired with")
        out.append(raw)
    return out


def net_table(root: Any) -> dict[int, str]:
    """The top-level ``(net N "name")`` declarations of a parsed ``kicad_pcb``; ``{}`` for KiCad 10
    (file version 20260206), which writes none. A declaration of any other shape raises
    :class:`RawGeometryError`, so a name is never guessed."""
    table: dict[int, str] = {}
    for node in _children(root, "net"):
        values = node.values
        if len(values) != 2 or not _is_int(values[0]) or not isinstance(values[1], str):
            raise RawGeometryError(f"net declaration of an unknown form: (net {_show(values)})")
        if values[0] in table:  # KiCad loads it, but which name it keeps was not reproducible: never guess
            raise RawGeometryError(f"net number {values[0]} is declared twice ({table[values[0]]!r}, {values[1]!r})")
        table[values[0]] = values[1]
    return table


def net_name(node: Any, table: dict[int, str] | None = None) -> str:
    """The net name of a pad, track, via or zone node, in every form KiCad writes (measured, see
    the known facts of the architecture notes): ``(net "name")`` (KiCad 10), ``(net N "name")`` (KiCad 9 and older, pads) and
    ``(net N)`` (older tracks, vias, zones; the name comes from ``table``, see :func:`net_table`).
    A node with no ``(net ...)`` child is on no net (""). Net 0 is KiCad's "no net" (""). Any other
    form, or a number the table does not declare, raises :class:`RawGeometryError`: unknown is
    never read as an empty or a guessed name."""
    net = node.find("net")
    return "" if net is None else net_node_name(net, table)


def net_node_name(net: Any, table: dict[int, str] | None = None) -> str:
    """:func:`net_name` for the ``(net ...)`` node itself (a reader that walks the whole tree)."""
    values = net.values
    if len(values) == 1 and isinstance(values[0], str):
        return values[0]
    if len(values) == 2 and _is_int(values[0]) and isinstance(values[1], str):
        return values[1]
    if len(values) == 1 and _is_int(values[0]):
        if values[0] == 0:
            return ""
        if table is not None and values[0] in table:
            return table[values[0]]
        raise RawGeometryError(f"net {values[0]} is not declared in the net table")
    raise RawGeometryError(f"net node of an unknown form: (net {_show(values)})")


def _show(values: Any) -> str:
    return " ".join(repr(v) for v in values)


@dataclass(frozen=True)
class OutlineItem:
    """One Edge.Cuts shape, page frame. ``points`` by kind: line (start, end), arc (start, mid,
    end), circle (center, a point on the rim), rect (start, end), curve (start, control 1,
    control 2, end); a poly has its points in ``contour`` instead."""

    kind: str  # line, arc, circle, rect, poly, curve
    uuid: str
    points: tuple[Point, ...]
    width_mm: float  # the stroke; the board edge is the centre line
    contour: Contour | None = None
    footprint_uuid: str | None = None  # set for an fp_* item inside a footprint
    footprint_reference: str | None = None


@dataclass(frozen=True)
class BoardOutline:
    items: tuple[OutlineItem, ...]  # the board's gr_* items in file order, then footprints' fp_*
    bbox_mm: tuple[float, float, float, float] | None  # (x0, y0, x1, y1); None: no outline
    problems: tuple[str, ...]  # what kept the box from being exact; () when it is exact


_SHAPES = ("line", "arc", "circle", "rect", "poly", "curve")


def courtyard_extent(footprint: Any, layer: str = "F.CrtYd") -> list[Point]:
    """Points whose box is the footprint's courtyard on ``layer``, in the footprint's own frame from the raw
    ``fp_*`` shapes, centre lines only (stroke width ignored). Empty when there is none; RawGeometryError for an
    item on that layer that is no shape or an arc that cannot be read (issue 433)."""
    points: list[Point] = []
    for node in footprint.children:
        lay = None if node.is_atom else node.find("layer")
        if lay is None or not lay.values or str(lay.values[0]) != layer or not (node.name or "").startswith("fp_"):
            continue
        if node.name[3:] not in _SHAPES:
            raise RawGeometryError(f"{node.name} on {layer} is not a shape")
        found = extent(_outline_item(node, "fp_", None, (0.0, 0.0), 0.0))
        if found is None:
            raise RawGeometryError(f"a collinear arc on {layer}")
        points += found
    return points


def _on_edge_cuts(node: Any) -> bool:
    layer = node.find("layer")
    return layer is not None and bool(layer.values) and layer.values[0] == "Edge.Cuts"


def _width(node: Any) -> float:
    stroke = node.find("stroke")
    width = stroke.find("width") if stroke is not None else None
    if width is None:
        width = node.find("width")
    return num(width.values[0], "stroke width") if width is not None and width.values else 0.0


def _outline_item(node: Any, prefix: str, owner: Any, fp_at: Point, fp_angle: float) -> OutlineItem:
    kind = node.name[len(prefix):]
    what = f"{node.name} {_uuid(node) or '?'}"

    def move(p: Point) -> Point:
        return place(fp_at, fp_angle, p) if owner is not None else p

    def pt(tag: str) -> Point:
        return move(_point(node.find(tag), f"{what} ({tag})"))

    contour = None
    if kind == "line":
        points: tuple[Point, ...] = (pt("start"), pt("end"))
    elif kind == "arc":
        if node.find("mid") is None:
            raise RawGeometryError(f"{what} has no (mid ...): the legacy centre/angle arc is not read")
        points = (pt("start"), pt("mid"), pt("end"))
    elif kind == "circle":
        points = (pt("center"), pt("end"))
    elif kind == "rect":
        start = _point(node.find("start"), f"{what} (start)")
        end = _point(node.find("end"), f"{what} (end)")
        if owner is not None and fp_angle % 90:
            # A rectangle turned off the axes is no longer a rectangle: its four corners.
            corners = [start, (end[0], start[1]), end, (start[0], end[1])]
            kind, points = "poly", ()
            contour = Contour(tuple(move(c) for c in corners))
        else:
            points = (move(start), move(end))
    elif kind == "curve":
        pts = _contour(node.find("pts"), what, move).items
        if len(pts) != 4 or any(isinstance(p, Arc) for p in pts):
            raise RawGeometryError(f"{what} needs exactly four (xy ...) points")
        points = tuple(p for p in pts if not isinstance(p, Arc))
    else:  # poly
        points = ()
        contour = _contour(node.find("pts"), what, move)
    return OutlineItem(
        kind=kind, uuid=_uuid(node), points=points, width_mm=_width(node), contour=contour,
        footprint_uuid=_uuid(owner) if owner is not None else None,
        footprint_reference=reference_of(owner) if owner is not None else None,
    )


def read_board_outline(board: Any) -> BoardOutline:
    """Every Edge.Cuts shape: the board's ``gr_*`` items and, placed on the page, the ``fp_*``
    items of every footprint (KiCad's board outline includes both). ``bbox_mm`` is the exact
    centre-line extent: arc bulges, circles and curve extremes included. A ``gr_*``/``fp_*``
    item on Edge.Cuts this reader cannot measure (text, a legacy arc without a mid point, a
    collinear arc) is named in ``problems``, and then the box is not KiCad's. A ``dimension``
    on Edge.Cuts is skipped without a problem: KiCad leaves it out of the outline too."""
    root = _root(board)
    items: list[OutlineItem] = []
    problems: list[str] = []

    def take(node: Any, prefix: str, owner: Any = None, at: Point = (0.0, 0.0), angle: float = 0.0) -> None:
        if node.is_atom or not (node.name or "").startswith(prefix) or not _on_edge_cuts(node):
            return
        where = f" in footprint {reference_of(owner) or _uuid(owner)}" if owner is not None else ""
        if node.name[len(prefix):] not in _SHAPES:
            problems.append(f"{node.name}{where} on Edge.Cuts is not an outline shape")
            return
        try:
            items.append(_outline_item(node, prefix, owner, at, angle))
        except RawGeometryError as exc:
            problems.append(f"{exc}{where}")

    for node in root.children:
        take(node, "gr_")
    for fp in _children(root, "footprint"):
        x, y, angle = at_of(fp, f"footprint {reference_of(fp) or '?'}")
        for node in fp.children:
            take(node, "fp_", fp, (x, y), angle)
    points: list[Point] = []
    for item in items:
        found = extent(item)
        if found is None:
            problems.append(f"collinear arc in {item.kind} {item.uuid or '?'}: KiCad cannot read it")
            continue
        points += found
    box = None
    if points:
        box = (min(p[0] for p in points), min(p[1] for p in points),
               max(p[0] for p in points), max(p[1] for p in points))
    return BoardOutline(tuple(items), box, tuple(problems))


def arc_extent(start: Point, mid: Point, end: Point) -> list[Point] | None:
    """Points whose bounding box is the arc's exactly: its three points plus every axis extreme
    of its circle that the arc sweeps through. None for a collinear (degenerate) arc."""
    (x1, y1), (x2, y2), (x3, y3) = start, mid, end
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return None
    s1, s2, s3 = x1 * x1 + y1 * y1, x2 * x2 + y2 * y2, x3 * x3 + y3 * y3
    cx = (s1 * (y2 - y3) + s2 * (y3 - y1) + s3 * (y1 - y2)) / d
    cy = (s1 * (x3 - x2) + s2 * (x1 - x3) + s3 * (x2 - x1)) / d
    radius = math.dist((cx, cy), start)
    tau = 2 * math.pi
    a_start, a_mid, a_end = (math.atan2(y - cy, x - cx) for x, y in (start, mid, end))
    span = (a_end - a_start) % tau
    if (a_mid - a_start) % tau <= span:
        low = a_start
    else:
        low, span = a_end, (a_start - a_end) % tau
    points = [start, mid, end]
    for k in range(4):
        angle = k * math.pi / 2
        if (angle - low) % tau <= span:
            points.append((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))
    return points


def _bezier(p0: Point, p1: Point, p2: Point, p3: Point, t: float) -> Point:
    u = 1 - t
    a, b, c, d = u * u * u, 3 * u * u * t, 3 * u * t * t, t * t * t
    return (a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1])


def _curve_extent(p0: Point, p1: Point, p2: Point, p3: Point) -> list[Point]:
    """The end points plus the cubic Bezier's axis extremes (roots of its derivative)."""
    out = [p0, p3]
    for axis in (0, 1):
        a0, a1, a2, a3 = p0[axis], p1[axis], p2[axis], p3[axis]
        # The derivative divided by 3 is qa t^2 + qb t + qc.
        qa = -a0 + 3 * a1 - 3 * a2 + a3
        qb = 2 * (a0 - 2 * a1 + a2)
        qc = a1 - a0
        roots: list[float] = []
        if abs(qa) < 1e-12:
            if abs(qb) > 1e-12:
                roots.append(-qc / qb)
        else:
            disc = qb * qb - 4 * qa * qc
            if disc >= 0:
                r = math.sqrt(disc)
                roots += [(-qb + r) / (2 * qa), (-qb - r) / (2 * qa)]
        out += [_bezier(p0, p1, p2, p3, t) for t in roots if 0 < t < 1]
    return out


def extent(item: OutlineItem) -> list[Point] | None:
    """Points whose bounding box is the item's exact centre-line box (None: a collinear arc)."""
    if item.kind in ("line", "rect"):
        return list(item.points)
    if item.kind == "arc":
        return arc_extent(*item.points)
    if item.kind == "circle":
        center, rim = item.points
        r = math.dist(center, rim)
        return [(center[0] - r, center[1] - r), (center[0] + r, center[1] + r)]
    if item.kind == "curve":
        return _curve_extent(*item.points)
    return contour_extent(item.contour)


def contour_extent(contour: Contour | None) -> list[Point] | None:
    """Points whose bounding box is the contour's exactly, arc bulges included (None: a
    collinear arc in it)."""
    out: list[Point] = []
    for part in contour.items if contour is not None else ():
        if isinstance(part, Arc):
            found = arc_extent(part.start, part.mid, part.end)
            if found is None:
                return None
            out += found
        else:
            out.append(part)
    return out


def arc_axis_extremes(s: tuple[float, float], m: tuple[float, float], e: tuple[float, float]) -> list[tuple[float, float]]:
    """The points at 0, 90, 180 and 270 degrees that lie on the start-mid-end arc's sweep
    (none for a collinear arc): the arc can bulge past its three points there."""
    d = 2 * (s[0] * (m[1] - e[1]) + m[0] * (e[1] - s[1]) + e[0] * (s[1] - m[1]))
    if abs(d) < 1e-12:
        return []
    q = [p[0] ** 2 + p[1] ** 2 for p in (s, m, e)]
    ux = (q[0] * (m[1] - e[1]) + q[1] * (e[1] - s[1]) + q[2] * (s[1] - m[1])) / d
    uy = (q[0] * (e[0] - m[0]) + q[1] * (s[0] - e[0]) + q[2] * (m[0] - s[0])) / d
    r = math.hypot(s[0] - ux, s[1] - uy)
    a0, am, a1 = (math.atan2(p[1] - uy, p[0] - ux) for p in (s, m, e))
    tau = 2 * math.pi
    sweep = (a1 - a0) % tau
    ccw = (am - a0) % tau < sweep  # the sweep from start to end that passes through mid
    out = []
    for k in range(4):
        t = k * math.pi / 2
        if ((t - a0) % tau < sweep) if ccw else ((a0 - t) % tau < tau - sweep):
            out.append((round(ux + r * math.cos(t), 6), round(uy + r * math.sin(t), 6)))  # KiCad stores 1 nm
    return out
