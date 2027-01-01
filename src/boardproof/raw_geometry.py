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
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import Any, Iterable

Point = tuple[float, float]


class RawGeometryError(ValueError):
    """A token the reader needs is missing or malformed; the message names it."""


def _as_one(uid: str) -> str:
    """One form for the spellings KiCad reads as the same uuid: capitals, braces, no dashes, up to eight digits for the end of an
    otherwise zero one."""
    return uid.strip("{}").replace("-", "").lower().rjust(32, "0")


class UnmeasuredCopper(RawGeometryError):
    """The copper is there, but its form is not one that is proven measured."""


@dataclass(frozen=True)
class PadCopper:
    """One copper entry of a pad as stored: ``layer`` is "F.Cu" for the pad's own
    ``(shape)``/``(size)``, else the padstack's ``(layer ...)`` name ("Inner", "B.Cu",
    "In<n>.Cu").

    Not exposed (a note for ticket 44's callers): a roundrect's ``roundrect_rratio``, a
    chamfered rect's ``chamfer_ratio`` and ``(chamfer ...)`` corners (KiCad writes a chamfered
    rect as ``roundrect`` plus those tokens), a trapezoid's ``rect_delta``, a custom pad's
    primitives (``pad_drawing`` reads them from ``node``). ``shape`` and ``size_mm`` are the pad's bounding rectangle
    in its own frame, not its exact outline, and for a circle or trapezoid not always its bounding rectangle
    (``extent_mm``)."""

    layer: str
    shape: str  # circle, rect, oval, trapezoid, roundrect, custom (a chamfered rect is roundrect)
    size_mm: Point  # in the pad's own frame (before its rotation)
    # Width and height that hold the copper of shape and size, where size_mm need not: KiCad draws a circle with the
    # diameter size x and pushes a trapezoid's corners out by (rect_delta). A custom pad's primitives are not in it.
    extent_mm: Point | None = None  # None: not measured, ``unmeasured`` says why
    offset_mm: Point = (0.0, 0.0)  # this layer's own offset from the pad's (at), turned with the pad
    unmeasured: str = "a shape that was not read"
    chamfered: bool = False  # it has a (chamfer ...) or (chamfer_ratio ...): KiCad can draw a chamfered rect, whatever the shape
    node: Any = field(default=None, compare=False, repr=False)  # the raw pad or padstack layer, for ``pad_drawing``

    def box(self, what: str) -> tuple[float, float, float, float]:
        """The box of ``extent_mm`` round the copper centre. Raises, naming ``what``, for copper not proven measured."""
        if self.extent_mm is None:
            raise UnmeasuredCopper(f"{what} has {self.unmeasured}: its copper is not measured")
        w, h = self.extent_mm
        return (-w / 2, -h / 2, w / 2, h / 2)


_STACK_MODES = ("normal", "front_inner_back", "custom")


def _is_inner(layer: str) -> bool:
    return layer.startswith("In") and layer.endswith(".Cu") and layer[2:-3].isdigit() and int(layer[2:-3]) > 0


_COPPER_NAMES = ("F.Cu", "B.Cu", "*.Cu", "F&B.Cu", "*In.Cu")


def pad_on_layer(kind: str, names: tuple[str, ...], layer: str) -> bool | None:
    """Whether KiCad puts a pad of type ``kind`` with ``(layers <names>)`` on ``layer``, a copper layer the board has: a
    plated ``thru_hole`` pad whatever its layers say, any other only where a name says so (measured with ``pcbnew`` 10.0.9,
    issue 617). ``In<n>.Cu`` that the board lacks and a user layer name without .Cu put it nowhere. None (not known) when only
    another name that ends in .Cu could: KiCad reads the old ``Inner<n>.Cu`` as an inner layer (Inner14.Cu is In1.Cu). A
    padstack and removed rings do not matter."""
    if (kind == "thru_hole" or layer in names or "*.Cu" in names
            or ("F&B.Cu" in names and layer in ("F.Cu", "B.Cu")) or ("*In.Cu" in names and _is_inner(layer))):
        return True
    return None if any(n.endswith(".Cu") and n not in _COPPER_NAMES and not _is_inner(n) for n in names) else False


def node_copper_layers(pad: Any, copper: list[str]) -> set[str]:
    """The layers of ``copper`` (the board's) a raw ``(pad ...)`` node is on (``pad_on_layer``). Raises for a pad that is not
    plated and states no layers or one with a copper name that is not proven, and for layers stated twice."""
    kind, layers = _pad_kind(pad), _one(pad, "layers")
    if layers is None and kind != "thru_hole":
        raise RawGeometryError("a pad without (layers ...): its copper layers are not known")
    names = tuple(str(v) for v in layers.values) if layers is not None else ()
    on = {name: pad_on_layer(kind, names, name) for name in copper}
    if None in on.values():
        raise RawGeometryError(f"a pad on {list(names)}: its copper layers are not known")
    return {name for name in copper if on[name]}


def zone_copper_layers(names: Iterable[str], copper: list[str]) -> list[str]:
    """The layers of ``copper`` (the board's, in its order) a zone or rule area with ``(layers <names>)`` is on: KiCad reads
    the names as an unplated pad's (``pad_on_layer``; measured with ``pcbnew`` 10.0.9, issue 644). Raises for a copper name
    that is not proven."""
    given = tuple(names)
    on = {name: pad_on_layer("smd", given, name) for name in copper}
    if None in on.values():
        raise RawGeometryError(f"a zone on {list(given)}: its copper layers are not known")
    return [name for name in copper if on[name]]


def is_on_copper(pad: Any) -> bool:
    """Whether a raw ``(pad ...)`` node is on any copper layer, on the board or not, as KiCad's ``PAD::IsOnCopperLayer`` says
    from its layers (measured, issue 617): plated, without ``(layers ...)``, or with a name that ends in .Cu. A name that ends
    so and is none of KiCad's (``Foo.Cu``, a user layer name) counts too, although KiCad says no."""
    layers = _children(pad, "layers")
    return _pad_kind(pad) == "thru_hole" or not layers or any(str(v).endswith(".Cu") for v in layers[0].values)


def _pad_kind(pad: Any) -> str:
    atoms = [str(c.value) for c in pad.children if c.is_atom]
    return atoms[1] if len(atoms) > 1 else ""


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
    # A custom pad: the box of its primitives, pad-local (before the pad's angle and drill offset). The anchor is not in
    # it (only a round one taller than the size says): use it beside size_mm, never in its place (copper_boxes).
    custom_box: tuple[float, float, float, float] | None = None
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
    layers_stated: bool = True  # False: no (layers ...) token, so where a pad that is not plated has copper is not known
    carries_copper: bool = True  # False only for an np_thru_hole pad KiCad flashes nowhere (npth_ring)
    second_drills: tuple[tuple[str, ...], ...] = ()  # the (layers) of its (backdrill ...) and (tertiary_drill ...), as stored
    machined: bool = False  # a counterbore or countersink (``post_machined``)

    # front_centre and pad_reach, kept on the pad: pads_cover asks every pad about every joint (issue 877).
    @cached_property
    def _centre(self) -> Point:
        return place(self.at_mm, self.angle_deg, self.offset_mm)

    @cached_property
    def _reach(self) -> float:
        ox, oy = self.offset_mm
        try:
            return max(math.hypot(x - ox, y - oy) for x0, y0, x1, y1 in layer_boxes(self) for x in (x0, x1) for y in (y0, y1))
        except RawGeometryError:
            return math.inf

    def whole(self) -> PadGeometry:
        """The same pad without its second drills, counterbore and countersink: for a reader that must not miss copper. KiCad
        too keeps foreign copper off the full ring where a second drill takes it (``PAD::FlashLayer`` stays true there;
        measured with ``pcbnew`` 10.0.9, issue 686)."""
        return replace(self, second_drills=(), machined=False)

    def drilled_away(self, layer: str) -> bool:
        """Whether a second drill takes the ring on ``layer``, a copper layer of the board (``drilled_out``). Raises
        ``UnmeasuredCopper`` where the pad does not say: counterbored or countersunk, or drill layers the board lacks."""
        what = f"pad {self.number or '?'} ({self.uuid or 'no uuid'})"
        stack = [name for name, _ in self.board_copper or ()]
        try:
            if any(layer in _taken(ends, stack, "backdrill or tertiary_drill") for ends in self.second_drills):
                return True
        except RawGeometryError as exc:
            raise UnmeasuredCopper(f"{what}: {exc}") from exc
        if self.machined:
            raise UnmeasuredCopper(f"{what} is counterbored or countersunk: the layers it still has copper on are not read")
        return False

    def surely_on(self, layer: str) -> bool:
        """Whether nothing takes the ring on ``layer``: False where a second drill does and where the pad does not say."""
        try:
            return not self.drilled_away(layer)
        except UnmeasuredCopper:
            return False

    def copper_on(self, layer: str) -> PadCopper:
        """The copper shape and size the pad surely has on the copper ``layer`` (a canonical name: "F.Cu",
        "In<n>.Cu", "B.Cu"), resolved as KiCad does by ``stack_mode``. A reader that needs all copper there may be asks
        ``whole()``.

        Raises ``RawGeometryError`` naming the pad where the file does not put copper there,
        or does not say: a layer that is not copper or not on the board; for a pad that is not a plated
        ``thru_hole`` one (KiCad puts that on every copper layer) a layer outside its ``(layers ...)`` (wildcards ``*.Cu`` and ``F&B.Cu`` resolved against the board's
        table; only canonical names count: a board user layer name there is KiCad's Rescue
        layer, not copper, and it and any other token naming copper refuse every layer); an
        ``np_thru_hole`` pad KiCad flashes nowhere (``npth_ring``) or one with a padstack; a ``remove_unused_layers`` pad on a
        layer neither ``keep_end_layers`` nor ``zone_layer_connections`` keeps (KiCad flashes it
        only where a track or via connects, which the file does not state); a layer a
        front_inner_back padstack holds no entry for (a custom one falls back to the pad's own shape); a layer
        whose ring a second drill takes. ``UnmeasuredCopper`` where that is not known (``drilled_away``)."""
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
        if self.drilled_away(layer):
            raise RawGeometryError(f"{what}: a second drill takes its copper on {layer!r}")
        return self._entry(layer, what)

    def _entry(self, layer: str, what: str) -> PadCopper:
        """The copper entry KiCad uses for the canonical copper ``layer``, wherever the pad has copper."""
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
        """The board copper layers the pad is on (``pad_on_layer``). Raises where the file does not say: a pad with copper on
        a board without a layer table, and for a pad that is not plated no ``(layers ...)`` or a name that is not resolved."""
        board = self.board_copper or ()
        names = {name for name, _ in board}
        if self.kind != "thru_hole" and not self.layers_stated:
            raise RawGeometryError(f"{what} has no (layers ...): its copper layers are not known")
        if not names and (self.kind == "thru_hole" or any(token.endswith(".Cu") for token in self.layers)):
            raise RawGeometryError(f"{what}: the board has no (layers ...) table with copper, so its copper layers are unknown")
        if self.kind == "thru_hole":
            return names
        users = {user for _, user in board if user}
        for token in self.layers:
            if token in ("*.Cu", "F&B.Cu") or token in names:
                continue
            if token in users:  # KiCad 10.0.7: not that copper layer (delta review 2)
                raise RawGeometryError(
                    f"{what}: pad layer {token!r} is a board user layer name; KiCad reads a user layer "
                    "name in a pad's layers as the Rescue layer, not as copper")
            if token.endswith(".Cu"):  # "*In.Cu", a legacy "Inner1.Cu", a layer the board lacks
                raise RawGeometryError(
                    f"{what}: pad layer {token!r} is not resolved against the board's copper {sorted(names)}")
        return {name for name in names if pad_on_layer(self.kind, self.layers, name)}

    def may_be_on(self, layer: str) -> bool:
        """Whether the pad is on ``layer``, a copper layer of the board, or the file does not say. For a reader that must not
        miss copper: False only where KiCad has none."""
        return not self.layers_stated or pad_on_layer(self.kind, self.layers, layer) is not False


@dataclass(frozen=True)
class FootprintGeometry:
    reference: str  # "" when the footprint has none
    uuid: str
    lib_id: str
    side: str  # "front" or "back" (the footprint's (layer ...))
    at_mm: Point  # page frame, y down
    angle_deg: float  # as stored
    pads: tuple[PadGeometry, ...] = ()


def tree_or_none(path: str | Path) -> Any:
    """The raw tree of a board that a call hands to several of its checks (issue 687), or None when it cannot be read. With None each
    check reads the file itself and reports the failure in its own words. The checks only read the tree."""
    from boardproof import write_layer

    try:
        return write_layer.load(path)
    except Exception:  # noqa: BLE001 - reported by every check that needs the board
        return None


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


def child(node: Any, name: str) -> Any | None:
    """The first direct child ``name`` of ``node``, or None: the token of the item itself.

    ``node.find(name)`` of ``kicad_tools`` searches all descendants. KiCad writes tokens of the same name deeper, some before
    the item's own: the ``(layers)`` of a ``(backdrill ...)`` before those of its via or pad, the ``(layer)`` of a via's
    padstack or a zone's fill, the ``(sheetname)`` of a rule area in a footprint (issue 684)."""
    return next((c for c in node.children if not c.is_atom and c.name == name), None)


def track_layer(node: Any) -> str | None:
    """The one copper layer of a top-level track or arc, from its ``(layer "F.Cu")`` or, with a solder mask opening, its
    ``(layers "F.Cu" "F.Mask")`` (issue 928). None where it does not name exactly one: unknown, which a caller never
    reads as clear of anything and never skips."""
    named = [str(v) for tag in ("layer", "layers") if (token := child(node, tag)) is not None for v in token.values]
    copper = [name for name in named if name.endswith(".Cu") and not set("*&") & set(name)]
    return copper[0] if len(copper) == 1 else None


_SECOND_DRILLS = ("backdrill", "tertiary_drill")


def _taken(ends: tuple[str, ...], stack: list[str], name: str) -> list[str]:
    """The layers of ``stack`` from the first to the last of ``ends``, the ``(layers)`` of a second drill."""
    if len(ends) != 2 or not set(ends) <= set(stack):
        raise RawGeometryError(f"the layers {list(ends)} of a ({name} ...) are not two copper layers of the board")
    i, j = sorted(stack.index(e) for e in ends)
    return stack[i: j + 1]


def drilled_out(node: Any, stack: list[str]) -> set[str]:
    """The copper layers of ``stack`` that the ``(backdrill ...)`` and ``(tertiary_drill ...)`` of a via take: from the first
    to the last layer each names, as ``PCB_VIA::IsBackdrilledOrPostMachined``. No ring is left there
    and no zone joins it; KiCad's connectivity still joins a track that ends there, and its DRC reports that track."""
    return {layer for name in _SECOND_DRILLS for drill in _children(node, name) for layer in _taken(_strings(drill, "layers"), stack, name)}


def post_machined(node: Any) -> bool:
    """Whether a counterbore or countersink widens the hole: how many layers it takes depends on the stackup, not read here."""
    return bool(_children(node, "front_post_machining") or _children(node, "back_post_machining"))


def unknown_rings(node: Any, stack: list[str]) -> bool:
    """Whether a via or pad does not say on which layers its ring is left: ``post_machined``, or a second drill to a layer the
    board lacks, which KiCad writes in the first save after the number of layers is reduced."""
    try:
        drilled_out(node, stack)
    except RawGeometryError:
        return True
    return post_machined(node)


def unsure_rings(node: Any, stack: list[str]) -> set[str]:
    """The layers of ``stack`` where a via or pad may have no ring: those ``drilled_out``, all of them with ``unknown_rings``."""
    return set(stack) if unknown_rings(node, stack) else drilled_out(node, stack)


def at_of(node: Any, what: str) -> tuple[float, float, float]:
    own = _children(node, "at")  # direct children only: find() also returns a nested pad's or text's (at)
    at = own[0] if own else None
    if at is None or len(at.values) < 2:
        raise RawGeometryError(f"{what} has no (at x y)")
    if len(own) > 1:  # KiCad takes the last one
        raise RawGeometryError(f"{what} has a repeated at: its position is not read")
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
    in file order, as (canonical name, user name or ""); None without a table. Raises for a table whose rows
    are not the layers they are named after (``copper_stack``): nearly every reader of the table asks here, so none leaves
    the copper of such a row out (issue 663)."""
    names = copper_stack(root)
    if not names:
        return None
    rows = {str(row.values[0]): row.values for row in _children(root, "layers")[0].children if not row.is_atom and row.values}
    return tuple((name, str(rows[name][2]) if len(rows[name]) > 2 else "") for name in names)


_INNER_NAMES = frozenset(f"In{n}.Cu" for n in range(1, 31))  # KiCad's own spelling: it reads In01.Cu as In1.Cu


_TABLE_WAY_OUT = ("run kicad-cli pcb upgrade --force on a copy, which can bring back the usual names, and use the copy only if KiCad opens it; "
                  "otherwise correct the table in the program that wrote it")


def _leading_copper(table: Any) -> tuple[list[list[str]], int]:
    """The rows of a layer table as text, and how many copper rows it begins with."""
    rows = [[str(v) for v in row.values] for row in table.children if not row.is_atom]
    return rows, next((i for i, row in enumerate(rows) if len(row) < 2 or row[1] not in ("signal", "power", "mixed", "jumper")), len(rows))


def _misnamed(names: list[str]) -> dict[str, str]:
    """The leading copper rows KiCad takes for another layer than their names say, each with what it takes it for."""
    out = {}
    for i, name in enumerate(names):
        meant = "F.Cu" if i == 0 else "B.Cu" if i == len(names) - 1 else name if name in _INNER_NAMES else None
        if name != meant:
            out.setdefault(name, meant or f"an inner layer (In{i}.Cu, if it does not know the name)")
    return out


def misnamed_copper_rows(root: Any) -> dict[str, str]:
    """``_misnamed`` for a board, for a text about one layer; empty without exactly one table. No proof that a table can be
    read by name: that is ``copper_stack``."""
    tables = _children(root, "layers")
    if len(tables) != 1:
        return {}
    rows, count = _leading_copper(tables[0])
    return _misnamed([row[0] for row in rows[:count]])


def copper_stack(root: Any) -> list[str]:
    """The names of the board's copper layers, in file order; empty without a table. Raises unless the table is one that KiCad
    reads by these names: a reader that goes by the names otherwise misses the copper of a row.

    KiCad goes by the place of the row, not by its number (measured with ``pcbnew`` 10.0.9, issue 658): the first copper row
    is F.Cu, the last B.Cu, the i-th inner one In<i>.Cu unless its own name is an inner layer's. It also takes a copper name
    that stands after the copper rows, whatever its type; such a table, and a second one, is refused."""
    tables = _children(root, "layers")
    if not tables:
        return []
    way_out = _TABLE_WAY_OUT
    if len(tables) > 1:
        raise RawGeometryError(f"the board has {len(tables)} layer tables, so its copper layers are not known: {way_out}")
    rows, count = _leading_copper(tables[0])
    names = [row[0] for row in rows[:count]]
    late = [row[0] for row in rows[count:] if row and row[0].endswith(".Cu")]
    if late:
        raise RawGeometryError(f"the layer table lists {late} after or not as copper rows, so the copper layers are not known: {way_out}")
    if len(names) < 2:
        raise RawGeometryError("the layer table has fewer than two copper rows, so the copper layers are not known")
    for name, meant in _misnamed(names).items():
        raise RawGeometryError(f"the layer table calls a copper layer {name!r} that KiCad takes for {meant}, so what lies on it cannot be read by name: {way_out}")
    if len(set(names)) != len(names):
        raise RawGeometryError(f"the layer table names a copper layer twice: {names}: {way_out}")
    return names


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
    found = _children(node, name)
    if len(found) > 1:
        raise RawGeometryError(f"a repeated {name}")
    return found[0] if found else None


def _pair(node: Any, name: str) -> tuple[float, float]:
    values = [] if node is None else node.values
    if len(values) < 2:
        raise RawGeometryError(f"no readable ({name})")
    return num(values[0], f"({name})"), num(values[1], f"({name})")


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
    return arc_extent(start, mid, end) or [start, mid, end]


def half_stroke(prim: Any) -> float:
    """Half the line width KiCad draws a custom-pad primitive with: its ``(width)`` or ``(stroke (width))``, and the
    default width when that is zero or absent and the primitive is not filled."""
    width_node, stroke, fill = _one(prim, "width"), _one(prim, "stroke"), _one(prim, "fill")
    if width_node is not None and stroke is not None:
        raise RawGeometryError(f"both a width and a stroke in its {prim.name}")
    holder = width_node if stroke is None else _one(stroke, "width")
    width = num(holder.values[0], "(width)") if holder is not None and holder.values else 0.0
    return abs(width) / 2 + (_DEFAULT_STROKE_MM / 2 if width < 1e-6 and not _is_filled(prim, fill) else 0.0)


def _is_filled(prim: Any, fill: Any) -> bool:
    return prim.name in ("gr_rect", "gr_circle", "gr_poly") and (fill is None or fill.get_string(0) in ("yes", "solid"))


def primitive_box(prim: Any) -> tuple[float, float, float, float]:
    """The pad-local box of one custom-pad primitive with its line width as KiCad draws it, never smaller than the
    copper (issues 543 and 570; checked against the outlines of ``pcbnew``). The box of a ``gr_curve`` is the one of
    its control points. Raises ``RawGeometryError`` for every form that is not proven."""
    if prim.name not in _PRIMITIVES:
        raise RawGeometryError(f"a custom primitive {prim.name}")
    # a radius rounds the corners of a rectangle, inside its box
    _only(prim, _PRIMITIVE_TOKENS | {"radius"} if prim.name == "gr_rect" else _PRIMITIVE_TOKENS, prim.name)
    parts = {name: _one(prim, name) for name in _PRIMITIVE_TOKENS}
    at = {name: _pair(parts[name], name) for name in ("start", "end", "center", "mid") if parts[name] is not None}
    needs = {"gr_line": ("start", "end"), "gr_rect": ("start", "end"), "gr_circle": ("center", "end")}.get(prim.name, ())
    if missing := [name for name in needs if name not in at]:
        raise RawGeometryError(f"a {prim.name} without ({missing[0]})")
    points: list[Point]
    if prim.name == "gr_circle":
        (cx, cy), r = at["center"], math.dist(at["center"], at["end"])
        points = [(cx - r, cy - r), (cx + r, cy + r)]
    elif needs:
        points = [at["start"], at["end"]]
    else:
        points = _arc_points(prim, prim.name) if prim.name == "gr_arc" else []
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
    half = half_stroke(prim)
    return (min(p[0] for p in points) - half, min(p[1] for p in points) - half,
            max(p[0] for p in points) + half, max(p[1] for p in points) + half)  # fmt: skip


def custom_anchor(pad: Any) -> str:
    """The anchor of a custom pad, "circle" (KiCad's default) or "rect". A round anchor has the diameter size x."""
    options, anchor = _one(pad, "options"), "circle"
    if options is not None:
        _only(options, {"clearance", "anchor"}, "options")
        if (node := _one(options, "anchor")) is not None:
            anchor = str(node.get_string(0))
    if anchor not in ("circle", "rect"):
        raise RawGeometryError(f"anchor {anchor!r}")
    return anchor


def _hull(boxes: list[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
    return min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)


def _custom_boxes(pad: Any) -> list[tuple[float, float, float, float]]:
    """The box of a custom pad's anchor, then one for each primitive, before the pad's turn and drill offset."""
    w, h = (abs(v) for v in _pair(_one(pad, "size"), "size"))
    if custom_anchor(pad) == "circle":
        h = max(w, h) if has_chamfer(pad) else w
    primitives = _one(pad, "primitives")
    return [(-w / 2, -h / 2, w / 2, h / 2)] + [
        primitive_box(c) for c in (primitives.children if primitives is not None else []) if not c.is_atom]


def custom_pad_box(pad: Any) -> tuple[float, float, float, float]:
    """The box round a custom pad's copper, its anchor and its primitives together, before the pad's turn and drill
    offset. Raises ``RawGeometryError`` with the form that is not proven measured."""
    return _hull(_custom_boxes(pad))


def _custom_box(pad: Any, shape: str, size: Point, what: str) -> tuple[float, float, float, float] | None:
    """The box of a custom pad's primitives, with the anchor in it where a round one is taller than ``size`` says;
    None for any other shape and without such copper. Raises, naming the pad, for a form that is not measured: a box
    too small would hide an overlap. So does a padstack layer with primitives of its own: this box is the front's."""
    for layer in (n for stack in _children(pad, "padstack") for n in _children(stack, "layer")):
        if any(not c.is_atom for own in _children(layer, "primitives") for c in own.children):
            raise RawGeometryError(f"{what} has primitives on its padstack layer {str(layer.values[0])!r}: their copper is not measured")
    if shape != "custom":
        return None
    try:
        anchor, *boxes = _custom_boxes(pad)
    except RawGeometryError as exc:
        raise RawGeometryError(f"{what} has {exc}: its copper is not measured") from exc
    if anchor[3] > abs(size[1]) / 2:
        boxes.append(anchor)
    return _hull(boxes) if boxes else None


def copper_boxes(pad: PadGeometry) -> list[tuple[float, float, float, float]]:
    """The boxes that together hold the pad's front (F.Cu) copper, before its turn and drill offset: the one of its
    shape and size and, for a custom pad, ``custom_box``. Two boxes, because one round both is larger than their hull
    on a turned pad. A padstack's other layers are not in them. Raises for a shape that is not proven measured."""
    return [pad.copper[0].box(f"pad {pad.number or '?'}")] + ([pad.custom_box] if pad.custom_box else [])


def side_copper(pad: PadGeometry, side: str, owner: str = "") -> tuple[PadCopper, ...]:
    """The copper entries a part on board ``side`` ("front" or "back") can meet: the one of the outer layer, then those of
    the inner layers the board has, when the pad is on one (its copper there is in the way of a drilled pad from either
    side). KiCad puts a plated through-hole pad on every copper layer, whatever its ``(layers ...)`` says (measured,
    ``pcbnew`` 10.0.9). Every entry when the board names no copper layers. The caller knows whether the pad is on ``side`` at all.
    Raises, naming ``owner`` and the pad, for a front_inner_back padstack without the entry."""
    if pad.stack_mode == "normal":
        return pad.copper[:1]
    what = f"{owner} pad {pad.number or '?'}".lstrip()
    try:
        out = [pad._entry("F.Cu" if side == "front" else "B.Cu", what)]
        if pad.kind == "thru_hole" or any(t.endswith(".Cu") and t not in ("F.Cu", "B.Cu", "F&B.Cu") for t in pad.layers):
            inner = [name for name, _ in pad.board_copper or () if _is_inner(name)]
            out += pad.copper if pad.board_copper is None else [pad._entry(name, what) for name in inner]
    except RawGeometryError as exc:
        raise RawGeometryError(f"{exc}: its copper is not measured") from exc
    return tuple(dict.fromkeys(out))


def layer_boxes(pad: PadGeometry, owner: str = "", entries: tuple[PadCopper, ...] | None = None) -> list[tuple[float, float, float, float]]:
    """The boxes that together hold the pad's copper on every layer (or that of ``entries``, from ``side_copper``), in its
    own frame round its ``(at)``: each layer at its own offset, the front with a custom pad's primitives. Raises for a
    layer that is not proven measured, naming ``owner`` (the footprint) and the pad."""
    out = []
    for copper in pad.copper if entries is None else entries:
        ox, oy = copper.offset_mm
        own = [copper.box(f"{owner} pad {pad.number or '?'} on {copper.layer}".lstrip())]
        own += [pad.custom_box] if copper is pad.copper[0] and pad.custom_box else []
        out += [(x0 + ox, y0 + oy, x1 + ox, y1 + oy) for x0, y0, x1, y1 in own]
    return out


def pad_ring(pad: PadGeometry, owner: str = "") -> list[Point]:
    """The corners, on the page, of the turned rectangle that holds the pad's copper on every layer (``layer_boxes``)."""
    x0, y0, x1, y1 = _hull(layer_boxes(pad, owner))
    return [place(pad.at_mm, pad.angle_deg, p) for p in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]


def front_centre(pad: PadGeometry) -> Point:
    """The page point the front copper is centred on: ``(at)`` plus the drill offset."""
    return pad._centre


def pad_reach(pad: PadGeometry) -> float:
    """The radius round ``front_centre`` that holds the pad's copper on every layer; ``inf`` when a layer is not
    measured, so that no distance proves a point clear of it."""
    return pad._reach


def pad_outline(pad: PadGeometry, copper: PadCopper) -> tuple[Point, float, float, float] | None:
    """The exact outline of one copper entry (``copper_on``) as ``(centre, half width, half height, radius)``: the
    rectangle of these half sizes round the page point ``centre``, turned with the pad and grown by ``radius``. None
    (not proven) for a custom pad, a trapezoid, a chamfered pad, an unknown shape and a padstack layer's roundrect,
    whose ratio is not read."""
    if copper.extent_mm is None or copper.chamfered or (pad.chamfered and copper.layer == "F.Cu"):
        return None
    w, h = copper.extent_mm
    if copper.shape == "rect":
        r = 0.0
    elif copper.shape in ("circle", "oval"):
        r = min(w, h) / 2
    elif copper.shape == "roundrect" and copper.layer == "F.Cu":
        r = min(max(pad.rratio, 0.0), 0.5) * min(w, h)
    else:
        return None
    return place(pad.at_mm, pad.angle_deg, copper.offset_mm), w / 2 - r, h / 2 - r, r


@dataclass(frozen=True)
class Piece:
    """Copper as a core grown by ``radius``: the area of the polygon ``points`` when ``filled``, else the open line through
    them (one point: a disc). Of pads as KiCad draws them: a circle is a point, an oval a line, a rounded rectangle a
    smaller rectangle."""

    points: tuple[Point, ...]
    radius: float = 0.0
    filled: bool = False


@dataclass(frozen=True)
class PadDrawing:
    """One copper entry of a pad on the page (``pad_drawing``). ``sure`` lies inside the copper: for a reader that claims a
    connection. ``hold`` together covers all of it: for a reader that must not miss copper. ``exact``: they are the same."""

    sure: tuple[Piece, ...]
    hold: tuple[Piece, ...]
    exact: bool


def pad_drawing(pad: PadGeometry, copper: PadCopper, owner: str = "") -> PadDrawing:
    """The copper of one entry (``copper_on``) as pieces on the page, at the entry's own offset, checked against the
    outlines of ``pcbnew`` 10.0.9 (``tests/test_pad_drawing.py``). Exact to ``_ARC_SAG_MM`` for a circle, oval, rect, roundrect, trapezoid,
    a roundrect with chamfered corners and a custom pad of lines, arcs, circles, rectangles and polygons. Otherwise (another chamfer, a
    curve, a rounded rectangle primitive) ``hold`` has the box and ``sure`` what is left without it; nothing is sure in a pad with a
    polygon that crosses itself.
    Raises ``UnmeasuredCopper``, naming ``owner`` and the pad, for an entry that is not measured."""
    box = copper.box(f"{owner} pad {pad.number or '?'} on {copper.layer}".lstrip())
    sure, exact = _entry_pieces(copper)
    hold = sure if exact else [_box_piece(box)]
    if copper is pad.copper[0] and copper.shape == "custom" and copper.node is not None:
        primitives, crossed = _one(copper.node, "primitives"), False
        for prim in [c for c in (primitives.children if primitives is not None else []) if not c.is_atom]:
            piece = _primitive_piece(prim)
            exact = exact and piece is not None
            sure = sure + ([piece] if piece is not None else [])
            hold = hold + [piece if piece is not None else _box_piece(primitive_box(prim))]
            crossed = crossed or (piece is None and prim.name == "gr_poly")
        if crossed:  # KiCad can take away the other copper of the pad inside a lobe that runs the other way
            sure = []
    ox, oy = copper.offset_mm

    def on_page(pieces: list[Piece]) -> tuple[Piece, ...]:
        return tuple(Piece(tuple(place(pad.at_mm, pad.angle_deg, (x + ox, y + oy)) for x, y in p.points), p.radius, p.filled) for p in pieces)

    return PadDrawing(on_page(sure), on_page(hold), exact)


_ARC_SAG_MM = 0.001  # how far a chord of a drawn arc lies from it


def _box_piece(box: tuple[float, float, float, float]) -> Piece:
    x0, y0, x1, y1 = box
    return Piece(((x0, y0), (x1, y0), (x1, y1), (x0, y1)), 0.0, True)


def _round_rect(w: float, h: float, r: float) -> Piece:
    """The rectangle ``w`` x ``h`` round the origin with the corner radius ``r``."""
    x, y = max(w / 2 - r, 0.0), max(h / 2 - r, 0.0)
    if x < 1e-9 or y < 1e-9:
        return Piece(((-x, -y), (x, y)) if x + y > 1e-9 else ((0.0, 0.0),), r)
    return Piece(((-x, -y), (x, -y), (x, y), (-x, y)), r, True)


def _entry_pieces(copper: PadCopper) -> tuple[list[Piece], bool]:
    """The pieces of an entry's shape and size without primitives, in the pad's frame round its copper centre, that lie
    inside its copper, and whether they are all of it."""
    w, h = copper.extent_mm or (0.0, 0.0)
    small, node, shape = min(w, h), copper.node, copper.shape
    if copper.chamfered:
        cut = _chamfered_rect(copper) if shape == "roundrect" else None
        return ([cut], True) if cut is not None else ([], False)
    if shape == "rect":
        return [_round_rect(w, h, 0.0)], True
    if shape in ("circle", "oval"):
        return [_round_rect(w, h, small / 2)], True
    if shape == "roundrect":
        ratio = _ratio(node, "roundrect_rratio")
        if ratio is None and copper.layer == "F.Cu" and node is not None and not _children(node, "roundrect_rratio"):
            ratio = 0.25  # KiCad's default for the pad's own shape
        return [_round_rect(w, h, min(max(0.5 if ratio is None else ratio, 0.0), 0.5) * small)], ratio is not None
    if shape == "custom" and node is not None:
        if copper.layer != "F.Cu" and _one(node, "options") is None:  # not always the round anchor of a pad without (options)
            return [_round_rect(small_side := min(abs(v) for v in copper.size_mm), small_side, small_side / 2)], False
        if custom_anchor(node) == "circle":  # of the diameter size x, whatever size y says
            across = abs(copper.size_mm[0])
            return [_round_rect(across, across, across / 2)], True
        return [_round_rect(w, h, 0.0)], True
    if shape == "trapezoid" and node is not None:
        delta = _one(node, "rect_delta")
        dh, dw = _pair(delta, "rect_delta") if delta is not None else (0.0, 0.0)
        w, h = (abs(v) for v in copper.size_mm)
        if abs(dh) < h and abs(dw) < w:
            return [Piece(((-(w - dw) / 2, -(h + dh) / 2), ((w - dw) / 2, -(h - dh) / 2),
                           ((w + dw) / 2, (h - dh) / 2), (-(w + dw) / 2, (h + dh) / 2)), 0.0, True)], True  # fmt: skip
    return [], False


def _ratio(node: Any, name: str) -> float | None:
    found = _children(node, name) if node is not None else []
    return num(found[0].values[0], name) if len(found) == 1 and len(found[0].values) == 1 else None


_CORNERS = ("top_left", "top_right", "bottom_right", "bottom_left")


def _chamfered_rect(copper: PadCopper) -> Piece | None:
    """A roundrect with some corners cut, or None for a form of the tokens that is not proven."""
    ratio, rounding, corners = _ratio(copper.node, "chamfer_ratio"), _ratio(copper.node, "roundrect_rratio"), _children(copper.node, "chamfer")
    if ratio is None or rounding is None or not 0 < ratio <= 0.5 or not 0 <= rounding <= 0.5 or len(corners) != 1:
        return None
    named = [str(v) for v in corners[0].values]
    if not named or not set(named) <= set(_CORNERS):
        return None
    w, h = (abs(v) for v in copper.size_mm)
    cut, r = ratio * min(w, h), rounding * min(w, h)
    points: list[Point] = []
    for name, sx, sy, turn in zip(_CORNERS, (-1, 1, 1, -1), (-1, -1, 1, 1), (180, 270, 0, 90), strict=True):
        x, y = sx * w / 2, sy * h / 2
        if name in named:
            ends = [(x, y - sy * cut), (x - sx * cut, y)]
            points += ends if sx * sy > 0 else ends[::-1]
        elif r < 1e-9:
            points.append((x, y))
        else:
            n = _arc_steps(r, math.pi / 2)
            points += [(x - sx * r + r * math.cos(a), y - sy * r + r * math.sin(a))
                       for a in (math.radians(turn) + math.pi / 2 * i / n for i in range(n + 1))]
    return Piece(tuple(points), 0.0, True)


def _arc_steps(radius: float, sweep: float) -> int:
    return max(2, math.ceil(sweep / (2 * math.acos(1 - _ARC_SAG_MM / radius)))) if radius > _ARC_SAG_MM else 2


def _arc_line(node: Any) -> list[Point]:
    """Points along a three-point arc from its start to its end, or its chord when the three lie on one line."""
    s, m, e = (tuple(_nanometres(v) / 1e6 for v in _pair(_one(node, k), k)) for k in ("start", "mid", "end"))
    bx, by, cx, cy = m[0] - s[0], m[1] - s[1], e[0] - s[0], e[1] - s[1]
    d = 2 * (bx * cy - by * cx)
    if abs(d) < 1e-12:
        return [s, e]
    ux, uy = (cy * (bx * bx + by * by) - by * (cx * cx + cy * cy)) / d, (bx * (cx * cx + cy * cy) - cx * (bx * bx + by * by)) / d
    r, start = math.hypot(ux, uy), math.atan2(-uy, -ux)
    to_mid, to_end = ((math.atan2(y - uy, x - ux) - start) % (2 * math.pi) for x, y in ((bx, by), (cx, cy)))
    sweep = to_end if to_mid <= to_end else to_end - 2 * math.pi
    n = _arc_steps(r, abs(sweep))
    inner = [(s[0] + ux + r * math.cos(start + sweep * i / n), s[1] + uy + r * math.sin(start + sweep * i / n)) for i in range(1, n)]
    return [s, *inner, e]


def _primitive_piece(prim: Any) -> Piece | None:
    """The exact copper of one custom-pad primitive in the pad's frame, or None for a form that only has a box. The caller has
    read the pad, so ``primitive_box`` has refused every form that is not measured."""
    half, filled = half_stroke(prim), _is_filled(prim, _one(prim, "fill"))
    if prim.name == "gr_line":
        return Piece((_pair(_one(prim, "start"), "start"), _pair(_one(prim, "end"), "end")), half)
    if prim.name == "gr_arc":
        return Piece(tuple(_arc_line(prim)), half)
    if prim.name == "gr_circle":
        centre = cx, cy = _pair(_one(prim, "center"), "center")
        r = math.dist(centre, _pair(_one(prim, "end"), "end"))
        if filled:
            return Piece((centre,), r + half)
        n = 2 * _arc_steps(r, math.pi)
        return Piece(tuple((cx + r * math.cos(2 * math.pi * i / n), cy + r * math.sin(2 * math.pi * i / n)) for i in range(n + 1)), half)
    if prim.name == "gr_rect" and _one(prim, "radius") is None:
        (x0, y0), (x1, y1) = _pair(_one(prim, "start"), "start"), _pair(_one(prim, "end"), "end")
        ring = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    elif prim.name == "gr_poly":
        ring = []
        for part in _one(prim, "pts").children:
            ring += _arc_line(part) if part.name == "arc" else [_pair(part, "xy")]
        ring = [p for i, p in enumerate(ring) if p != ring[i - 1]] or ring[:1]
    else:
        return None
    if not filled:
        return Piece((*ring, ring[0]), half)
    return Piece(tuple(ring), half, True) if len(ring) > 2 and _is_simple(ring) else None


def _is_simple(ring: list[Point]) -> bool:
    """Whether no two sides of the closed ``ring`` meet but neighbours at their shared corner."""
    n = len(ring)
    sides = sorted((min(a[0], b[0]), max(a[0], b[0]), i, a, b) for i, (a, b) in enumerate(zip(ring, ring[1:] + ring[:1], strict=True)))

    def turn(o: Point, a: Point, b: Point) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    for k, (_x0, x1, i, a, b) in enumerate(sides):
        for x2, _x3, j, c, d in sides[k + 1:]:
            if x2 > x1:
                break
            if min(a[1], b[1]) > max(c[1], d[1]) or max(a[1], b[1]) < min(c[1], d[1]):
                continue
            if (i + 1) % n == j or (j + 1) % n == i:  # neighbours: only one that runs back over the other
                o, p, q = (b, a, d) if (i + 1) % n == j else (a, b, c)
                if turn(o, p, q) == 0 and (p[0] - o[0]) * (q[0] - o[0]) + (p[1] - o[1]) * (q[1] - o[1]) > 0:
                    return False
                continue
            if turn(a, b, c) * turn(a, b, d) <= 0 and turn(c, d, a) * turn(c, d, b) <= 0:
                return False
    return True


def outline_gap(pad: PadGeometry, outline: tuple[Point, float, float, float], point: Point) -> float:
    """The distance from ``point`` (page) to a ``pad_outline``, 0 or below inside it."""
    centre, hx, hy, r = outline
    x, y = pad_local(pad, centre, point)
    return math.hypot(max(abs(x) - hx, 0.0), max(abs(y) - hy, 0.0)) - r


def pad_local(pad: PadGeometry, centre: Point, point: Point) -> Point:
    """``point`` (page) in the pad's own frame round the page point ``centre``: the inverse of ``place``'s rotation."""
    cos, sin = angle_cos_sin(pad.angle_deg)
    dx, dy = point[0] - centre[0], point[1] - centre[1]
    return dx * cos - dy * sin, dx * sin + dy * cos


def has_chamfer(node: Any) -> bool:
    return any(not c.is_atom and c.name in ("chamfer", "chamfer_ratio") for c in node.children)


def refuse_repeats(node: Any) -> None:
    """Refuse a pad or padstack layer that states a geometry token twice: KiCad 10.0.9 takes the last one, the
    readers here the first."""
    for name in ("at", "shape", "size", "offset", "drill", "rect_delta", "layers"):
        _one(node, name)
    if (drill := _one(node, "drill")) is not None:
        _one(drill, "offset")


def _extent(node: Any, shape: str, size: Point) -> Point:
    """The width and height that hold the copper of a pad or padstack layer without its primitives (checked against
    ``pcbnew``). Raises ``RawGeometryError`` for a form that is not proven."""
    w, h = abs(size[0]), abs(size[1])
    if shape in ("rect", "oval", "roundrect"):
        return w, h
    if shape == "circle":  # with a chamfer token KiCad draws the circle or a rectangle of the size: hold both
        return w, max(w, h) if has_chamfer(node) else w
    if shape == "custom":  # a round anchor has the diameter size x; never smaller than the size
        return w, max(w, h) if custom_anchor(node) == "circle" else h
    if shape == "trapezoid":
        delta = _one(node, "rect_delta")
        dx, dy = (abs(v) for v in _pair(delta, "rect_delta")) if delta is not None else (0.0, 0.0)
        return w + dy, h + dx
    raise RawGeometryError(f"shape {shape!r}")


def _copper(node: Any, layer: str, shape: str, size: Point, offset: Point) -> PadCopper:
    try:
        return PadCopper(layer, shape, size, _extent(node, shape, size), offset, chamfered=has_chamfer(node), node=node)
    except RawGeometryError as exc:
        return PadCopper(layer, shape, size, None, offset, str(exc))


# What a padstack layer may hold for its copper to be measured: a list of what is proven, never of what is bad.
_STACK_LAYER_TOKENS = frozenset((
    "shape size offset rect_delta roundrect_rratio chamfer_ratio chamfer options primitives clearance zone_connect "
    "thermal_bridge_width thermal_gap thermal_bridge_angle"
).split())


def _padstack_copper(node: Any, layer: str, shape: str, size: Point) -> PadCopper:
    """One padstack layer. It has its own ``(offset x y)``; the pad's drill offset moves the front copper only."""
    try:
        _only(node, _STACK_LAYER_TOKENS, f"padstack layer {layer!r}")
        refuse_repeats(node)
        offset = _one(node, "offset")
        return _copper(node, layer, shape, size, (0.0, 0.0) if offset is None else _pair(offset, "offset"))
    except RawGeometryError as exc:
        return PadCopper(layer, shape, size, None, (0.0, 0.0), str(exc))


def _pad(pad: Any, fp_at: Point, fp_angle: float, owner: str,
         board_copper: tuple[tuple[str, str], ...] | None = None) -> PadGeometry:
    atoms = [c.value for c in pad.children if c.is_atom]
    number = str(atoms[0]) if atoms else ""
    what = f"{owner} pad {number or '?'}"
    lx, ly, angle = at_of(pad, what)
    shape = str(atoms[2]) if len(atoms) > 2 else ""
    try:
        refuse_repeats(pad)
    except RawGeometryError as exc:
        raise RawGeometryError(f"{what} has {exc}: its copper is not measured") from exc
    size, offset = _size(pad, what), _drill_offset(pad, what)
    front = _copper(pad, "F.Cu", shape, size, offset)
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
        custom_box=_custom_box(pad, shape, front.size_mm, what),
        stack_mode=mode,
        copper=(front, *stack),
        layers=_strings(pad, "layers"),
        layers_stated=bool(_children(pad, "layers")),
        board_copper=board_copper,
        remove_unused_layers=_yes_no(pad, "remove_unused_layers", what),
        keep_end_layers=_yes_no(pad, "keep_end_layers", what),
        zone_layer_connections=_strings(pad, "zone_layer_connections"),
        rratio=_rratio(pad, what),
        chamfered=has_chamfer(pad),
        offset_mm=offset,
        carries_copper=atoms[1:2] != ["np_thru_hole"] or npth_ring(
            shape, front.size_mm[0] / 2, front.size_mm[1] / 2, drill := pad.find("drill"),
            drill.find("offset") if drill is not None else None),
        second_drills=tuple(_strings(d, "layers") for name in _SECOND_DRILLS for d in _children(pad, name)),
        machined=post_machined(pad),
    )


def read_pad(pad: Any, fp_at: Point, fp_angle: float, owner: str,
             board_copper: tuple[tuple[str, str], ...] | None) -> PadGeometry:
    """One raw ``(pad ...)`` node of a footprint placed at ``fp_at``/``fp_angle``, as ``read_footprints`` reads it."""
    return _pad(pad, fp_at, fp_angle, owner, board_copper)


def _rratio(pad: Any, what: str) -> float:
    node = child(pad, "roundrect_rratio")
    return num(node.values[0], f"{what} roundrect_rratio") if node is not None and node.values else 0.25


def drill_atoms(drill: Any) -> list[Any]:
    """The words and sizes of a ``(drill ...)`` node: its ``(offset x y)`` is a child node, never a size."""
    return [c.value for c in drill.children if c.is_atom] if drill is not None else []


def npth_ring(shape: str, a: float, b: float, drill: Any, offset: Any) -> bool:
    """Whether KiCad gives an np_thru_hole pad copper, as ``PAD::IsOnCopperLayer`` does (issue 422,
    measured with kicad-cli 10.0 fp export svg) and ``PAD::FlashLayer`` decides: none only for a
    circle pad on a round drill or an oval pad on an oblong drill, centred and no larger than it;
    any other shape pairing, an offset or an unreadable drill counts as copper."""
    values = drill_atoms(drill)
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

    False when the pad is not on ``layer`` (``pad_on_layer``) or the point is outside even the circle that
    holds the pad's copper on every layer (``pad_reach``); True or False from the exact outline of a circle, oval, rect
    or roundrect (``pad_outline``) at the layer's own offset. None (not proven) for any other shape (custom, trapezoid,
    chamfered), a padstack roundrect, copper that is not measured, every case ``copper_on`` refuses (an np_thru_hole
    pad with no copper or a padstack, remove_unused_layers, an unresolved layer), and a point on the full ring of a layer
    where a second drill, a counterbore or a countersink takes it or may (``PadGeometry.surely_on``)."""
    if math.dist(point, front_centre(pad)) > pad_reach(pad) + _EDGE_EPS_MM:
        return False
    try:
        if layer not in pad._on_copper("pad"):
            return False
        outline = pad_outline(pad, pad.whole().copper_on(layer))
    except RawGeometryError:
        return None
    if outline is None:
        return None
    covered = outline_gap(pad, outline, point) <= _EDGE_EPS_MM
    return None if covered and not pad.surely_on(layer) else covered


_EDGE_EPS_MM = 1e-6

_PAD_CELL_MM = 2.0
_PAD_MOST_CELLS = 400  # a pad over more cells than this is asked about every point instead


class PadIndex:
    """Pads by the grid cells their reach (``pad_reach``) touches, for ``pads_cover``: it asks a point only of the pads
    that could cover it (issue 877). Every other pad answers False by its reach alone, so no answer changes. A pad whose
    reach is unknown (``inf``) or very large is asked about every point."""

    def __init__(self, pads: list[PadGeometry]) -> None:
        self.pads = list(pads)
        self._always: list[PadGeometry] = []
        self._cells: dict[tuple[int, int], list[PadGeometry]] = {}
        for pad in self.pads:
            (x, y), r = front_centre(pad), pad_reach(pad) + 2 * _EDGE_EPS_MM  # above pad_covers' own margin
            if not all(map(math.isfinite, (x, y, r))) or r > _PAD_CELL_MM * _PAD_MOST_CELLS:  # no range that large
                self._always.append(pad)
                continue
            columns, rows = (range(math.floor((v - r) / _PAD_CELL_MM), math.floor((v + r) / _PAD_CELL_MM) + 1) for v in (x, y))
            if len(columns) * len(rows) > _PAD_MOST_CELLS:
                self._always.append(pad)
                continue
            for cell in ((i, j) for i in columns for j in rows):
                self._cells.setdefault(cell, []).append(pad)

    def near(self, point: Point) -> list[PadGeometry]:
        """The pads that may cover ``point``; all of them for a point that is not finite."""
        if not all(map(math.isfinite, point)):
            return self.pads
        cell = (math.floor(point[0] / _PAD_CELL_MM), math.floor(point[1] / _PAD_CELL_MM))
        return self._always + self._cells.get(cell, [])


def pads_cover(pads: list[PadGeometry] | PadIndex, layer: str, point: Point) -> bool | None:
    """True when any pad covers ``point`` on ``layer``; None when none does but one is not proven; else False. A caller
    that asks about many points gives a ``PadIndex``."""
    seen = [pad_covers(p, layer, point) for p in (pads.near(point) if isinstance(pads, PadIndex) else pads)]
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
        entries.append(_padstack_copper(layer, name, str(shape.values[0]), _size(layer, f"{what} padstack layer {name!r}")))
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
        found = child(node, tag)  # find("layer") would give the layer of a fill for a zone on several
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


# KiCad 10.0.9, pcb_io_kicad_sexpr_parser.cpp, parseZONE: isStrokedFill = m_requiredVersion < 20250210.
# Measured on both sides of the limit with kicad-cli 10.0.9 (issues 572 and 600).
PLAIN_FILL_VERSION = 20250210
FILL_FORM = "filled_areas_thickness"
_DEFAULT_MIN_THICKNESS_MM = 0.25  # what KiCad 10.0.9 takes for a zone without (min_thickness ...)


def older_fill_form(root: Any) -> bool:
    """Whether KiCad widens a stored zone fill of this file unless its zone says ``(filled_areas_thickness no)``.
    A file without a version is an old one; one whose version is no number raises ``ValueError``."""
    version = next((c for c in root.children if not c.is_atom and c.name == "version"), None)
    return version is None or int(version.values[0]) < PLAIN_FILL_VERSION


def fill_read_wider_mm(root: Any, zone: Any) -> float:
    """How far KiCad moves the edge of ``zone``'s stored fill outwards when it loads the file: half of
    ``min_thickness`` in the older form, 0 when it reads the fill as stored. One token with ``no`` is enough, in any
    place of the zone. A version inside a footprint is not looked at: KiCad 10.0.9 takes the zones behind such a
    footprint for the newer form, so this is then too strict (KiCad writes no such file)."""
    if not older_fill_form(root) or any(str(v) == "no" for token in zone.find_all(FILL_FORM) for v in token.values):
        return 0.0
    widths = [num(t.values[0], "zone min_thickness") for t in zone.find_all("min_thickness")]
    return max(0.0, widths[-1] if widths else _DEFAULT_MIN_THICKNESS_MM) / 2  # KiCad takes the last one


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
    corner_radius_mm: float = 0.0  # above 0: a rectangle with rounded corners, read as a poly of its four arcs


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


_KICAD_END_MM = 2147.0
_SHARP_MM = 0.001  # a smaller corner radius is read as none: at most 0.4 um of the corner, within the arc chord error


def rounded_corners(node: Any, start: Point, end: Point) -> tuple[float, tuple[tuple[Point, Point, Point], ...]] | None:
    """The radius and the four corner arcs, each as (start, mid, end) in the node's own frame, of a ``gr_rect`` or ``fp_rect`` whose ``(radius ...)``
    KiCad rounds (measured, kicad-cli 10.0.9, issue 839: at most half the shorter side, none when it is zero or negative).
    None for a sharp rectangle. The straight sides are what joins one arc to the next. Raises for a radius that is
    repeated or is not one number."""
    radius = _one(node, "radius")
    if radius is None:
        return None
    if len(radius.values) != 1:
        raise RawGeometryError("its (radius) is not one number")
    (x0, x1), (y0, y1) = (sorted((_nanometres(start[i]), _nanometres(end[i]))) for i in (0, 1))
    wanted = num(radius.values[0], "(radius)")
    if wanted > _KICAD_END_MM:
        raise RawGeometryError(f"its (radius) is above {_KICAD_END_MM:g} mm, where KiCad's numbers end")
    r = min(_nanometres(max(wanted, 0.0)), (x1 - x0) // 2, (y1 - y0) // 2)
    if r < _nanometres(_SHARP_MM):
        return None
    # in whole nanometres and divided once: two arcs that meet without a straight side between them end on the same point
    left, right, top, bottom = (v / 1e6 for v in (x0, x1, y0, y1))
    in_left, in_right, in_top, in_bottom = ((v / 1e6) for v in (x0 + r, x1 - r, y0 + r, y1 - r))
    k = r / 1e6 * (1 - math.sqrt(0.5))  # from the sharp corner's sides to the middle of the arc
    return r / 1e6, (((left, in_top), (left + k, top + k), (in_left, top)), ((in_right, top), (right - k, top + k), (right, in_top)),
                     ((right, in_bottom), (right - k, bottom - k), (in_right, bottom)),
                     ((in_left, bottom), (left + k, bottom - k), (left, in_bottom)))


def _outline_item(node: Any, prefix: str, owner: Any, fp_at: Point, fp_angle: float, rounded: bool = False) -> OutlineItem:
    """``rounded``: give a rectangle with a corner radius its real shape; without it the two corners, for a caller
    that wants the box or reads the radius itself."""
    kind = node.name[len(prefix):]
    what = f"{node.name} {_uuid(node) or '?'}"

    def move(p: Point) -> Point:
        return place(fp_at, fp_angle, p) if owner is not None else p

    def pt(tag: str) -> Point:
        return move(_point(node.find(tag), f"{what} ({tag})"))

    contour, corner_radius = None, 0.0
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
        try:
            found = rounded_corners(node, start, end) if rounded else None
        except RawGeometryError as exc:
            raise RawGeometryError(f"{what}: {exc}") from exc
        if found is not None:
            corner_radius, arcs = found
            kind, points = "poly", ()
            contour = Contour(tuple(Arc(*(move(p) for p in arc)) for arc in arcs))
        elif owner is not None and fp_angle % 90:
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
        corner_radius_mm=corner_radius,
    )


def read_board_outline(board: Any) -> BoardOutline:
    """Every Edge.Cuts shape: the board's ``gr_*`` items and, placed on the page, the ``fp_*``
    items of every footprint (KiCad's board outline includes both). A rectangle with a corner radius
    is a ``poly`` of four arcs with ``corner_radius_mm`` set. ``bbox_mm`` is the exact
    centre-line extent: arc bulges, circles and curve extremes included. A ``gr_*``/``fp_*``
    item on Edge.Cuts this reader cannot measure (text, a legacy arc without a mid point, a
    collinear arc) is named in ``problems``, and then the box is not KiCad's. A ``dimension``
    on Edge.Cuts is skipped without a problem: KiCad leaves it out of the outline too."""
    return outline_of(_root(board))


def outline_of(root: Any) -> BoardOutline:
    """``read_board_outline`` of anything with the board's ``children``, such as a ``board_view.BoardView``."""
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
            items.append(_outline_item(node, prefix, owner, at, angle, rounded=True))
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
    found = contour_extent(item.contour)
    if item.corner_radius_mm and found is not None:  # the fitted circles add float noise to a side KiCad has exactly
        return [(round(x, 9), round(y, 9)) for x, y in found]
    return found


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
