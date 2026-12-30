"""Move footprint silk texts on the board to free positions (build tickets 415 and 520, research note 413).

``propose_reference_text_placement`` (dry run) has two modes. With ``refs`` it looks at the Reference text of
those footprints and moves each one that is closer than ``clearance_mm`` to a mask opening, other silk or the
board edge. Without ``refs`` it asks KiCad: every visible footprint silk text (Reference, Value, other fields,
free text) that a ``silk_overlap``, ``silk_over_copper`` or ``silk_edge_clearance`` finding names is moved.

A field may go anywhere around its footprint (candidate slots along the four sides of the hull of its pads and
silk, nearest first; a slot over another footprint's courtyard only when no other is free, and then named).
Free text (a pin label, a polarity mark) means something where it stands, so it is nudged by at most
``_NUDGE_MM``. By default only the position changes: size, stroke, angle, layer and visibility stay.
With ``show_hidden=True``, hidden Reference texts on a silk layer are made visible and placed; with
``allow_rotate=True``, fields also try the perpendicular (+90 deg) angle when no spot at the original angle is free and
clear of other courtyards.
After the greedy pass, a bounded relocation pass tries moving a single blocking label to another free slot
so that an otherwise unplaced text fits. A text without a free slot is listed in ``not_placed`` with the reason
and stays where it is.

The geometry below only suggests slots; KiCad's DRC decides (``silk_text_proof``). Propose applies the moves to
a scratch copy, runs the DRC before and after, gives up every slot KiCad objects to and plans again, until no
finding is new and no moved text has a silk finding. Confirm repeats both runs on the revision it wrote.

Geometry is read from raw tokens only (hard rule 2): the footprint's and the text's ``(at ...)`` (the text's
position is footprint-local, its angle board-absolute), pads through ``raw_geometry``, silk through
``silk_overlap``'s reader. A text is a box: from KiCad's stroke-font advances for a plain centred line, else
``silk_overlap``'s wider one. A pad counts by its bounding rectangle grown by its mask margin (a custom pad by
the hull of its primitives). A board text whose size does not follow from its characters counts as KiCad plots it
(``drawn_text``); where its length is not certain, no text is moved into its line across the board, and one that
stands there is refused by name; where even its lines are not known, or KiCad cannot plot it, every text of its layer is. Silk and mask items this module cannot measure are listed in ``not_measured``;
only the DRC sees them.
"""

from __future__ import annotations

import math
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from shapely import STRtree
from shapely.geometry import LineString, Point, Polygon

from boardproof import _self_check, checkpoint, copper_edge, drawn_text, drc_compare, footprint_silk, raw_geometry, silk_overlap, silk_text_proof, write_layer
from boardproof import input_prep as ip
from boardproof import verify_board as gate

DEFAULT_CLEARANCE_MM = 0.15
_SIDE_COPPER = {"F.SilkS": ("F.Cu", "F.Mask", "F.CrtYd"), "B.SilkS": ("B.Cu", "B.Mask", "B.CrtYd")}
_GAPS = 12  # candidate rings, 0.25 mm apart
_NUDGE_MM = 0.5  # free text: less than half the 1.27 mm pin pitch, so a label stays at its pin
_ROUNDS = 5  # plans KiCad may object to before an objected text is given up
_DIGITS = 6
_EPS = 1e-6

# KiCad's stroke font: advance of a character in em, measured with pcbnew 10.0.9 (PCB_TEXT.GetEffectiveTextShape,
# the growth of the box over 20 repeats). A centred line reaches half the sum to each side, plus at most 0.09 em
# (0.31 em outside the plain set), and 0.65 em up and down (0.92 em outside it), upright and italic, over 6000
# random strings of each kind.
_ADVANCE = {c: a for a, chars in (
    (0.381, "`"), (0.477, "!',.:;Iij"), (0.524, "l"), (0.572, "^ft"), (0.62, "r"), (0.667, "()[\\]{}"), (0.715, "~"),
    (0.762, ' "*JT_vy'), (0.81, "Lksxz"), (0.858, "?AFVYce"), (0.905, "Eabdghnopqu"), (0.953, "$0123456789SXZ|"),
    (1.0, "#BCDGKPR"), (1.048, "/HNOQUw"), (1.143, "%MW"), (1.239, "&+-<=>"), (1.286, "@"), (1.334, "m"),
) for c in chars}
_PLAIN = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+-.")
_MARKUP = ("~{", "^{", "_{", "${")


def _clock() -> float:
    return time.monotonic()


_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_reference_text_placement"


class _Refused(Exception):
    pass


# --- raw readers -------------------------------------------------------------------------------


def _differs(a: float, b: float, period: float) -> bool:
    """Whether two angles differ modulo ``period``; a rounding difference on either side of 0 does not."""
    d = (a - b) % period
    return min(d, period - d) > _EPS


def _footprints(root: Any) -> list[Any]:
    return [c for c in root.children if not c.is_atom and c.name == "footprint"]


def _is_reference(node: Any) -> bool:
    return not node.is_atom and len(node.values) >= 2 and (
        (node.name == "property" and str(node.values[0]) == "Reference") or (node.name == "fp_text" and str(node.values[0]) == "reference"))


def _locked(node: Any) -> bool:
    """The node's own lock: a footprint is not locked because one of its texts is."""
    if any(c.is_atom and str(c.value) == "locked" for c in node.children[1:]):
        return True
    own = node.find_child("locked")
    return own is not None and (not own.values or str(own.values[0]) == "yes")


def _layers(node: Any) -> set[str]:
    return {str(v) for tag in ("layer", "layers") for c in node.children if not c.is_atom and c.name == tag for v in c.values}


def _geom(shape: dict) -> Any:
    pts = shape["pts"]
    if len(pts) == 1:
        return Point(pts[0]).buffer(shape["half"])
    if shape["closed"] and shape["filled"] and len(pts) >= 3:
        return Polygon(pts).buffer(shape["half"])
    line = pts + [pts[0]] if shape["closed"] else pts
    return LineString(line).buffer(shape["half"])


class _Shape:
    """A graphic node under its footprint name, so that ``footprint_silk``'s readers take a board-level one."""

    def __init__(self, node: Any) -> None:
        self.name, self.find = "fp_" + node.name[3:], node.find


def _graphic(node: Any, pose: tuple[float, float, float]) -> Any:
    """Geometry of an ``fp_*`` or ``gr_*`` line, rectangle, circle, arc, polygon or curve; raises when unreadable."""
    shape = _Shape(node)
    if shape.name == "fp_poly" and node.find("arc") is not None:
        raise ValueError("a polygon with arcs is not measured")
    pts, closed, _ = footprint_silk._points(shape)
    placed = [raw_geometry.place(pose[:2], pose[2], p) for p in pts]
    return _geom({"pts": placed, "closed": closed, "filled": closed and footprint_silk._filled(shape), "half": footprint_silk._width(shape) / 2})


_GRAPHICS = {"line", "rect", "circle", "arc", "poly", "curve"}


def _is_graphic(node: Any) -> bool:
    return node.name[:3] in ("fp_", "gr_") and node.name[3:] in _GRAPHICS


def _field(fp: Any, name: str) -> str:
    for c in fp.children:
        if not c.is_atom and len(c.values) >= 2 and (c.name, str(c.values[0])) in (("property", name), ("fp_text", name.lower())):
            return str(c.values[1])
    return ""


def _text_box(node: Any, ref: str, value: str) -> tuple[list, float, float]:
    """(text-local corners around the anchor, board-absolute angle, half the stroke): the stroke-font box of a plain
    centred line, else ``silk_overlap``'s wider one (which raises for a text it cannot measure)."""
    text = str(node.values[1] if node.name != "gr_text" else node.values[0])
    text = text.replace("${REFERENCE}", ref).replace("${VALUE}", value).replace("%R", ref).replace("%V", value)
    effects = node.find_child("effects")
    font = effects.find_child("font") if effects is not None else None
    size = font.find_child("size") if font is not None else None
    justify = effects.find_child("justify") if effects is not None else None
    sides = {str(v) for v in justify.values} if justify is not None else set()
    board_text = node.name == "gr_text"
    drawn = size is not None and len(size.values) >= 2 and font.find_child("face") is None and "${" not in text and "@{" not in text
    plain = drawn and not sides & {"left", "right", "top", "bottom"} and all(c in _ADVANCE for c in text) and not any(m in text for m in _MARKUP)
    if not plain and not board_text:
        return silk_overlap._text_outline(node, ref)
    if not drawn:
        raise ValueError(f"board text {text[:20]!r} has a TrueType face, a variable, an expression or no size")
    high, wide = (raw_geometry.num(v, "text size") for v in size.values[:2])
    stroke = font.find_child("thickness")  # without one KiCad derives it, at most a fifth of the size
    half = (raw_geometry.num(stroke.values[0], "text thickness") if stroke is not None else min(high, wide) / 5) / 2
    simple, lines = set(text) <= _PLAIN, text.splitlines() or [""]
    hx = (max(sum(_ADVANCE.get(c, 2.0) for c in line) for line in lines) / 2 + (0.09 if simple else 0.31)) * wide
    hy = (0.65 if simple else 0.92 + (len(lines) - 1) * 0.85 * _line_spacing(font)) * high
    if sides & {"left", "right", "top", "bottom"}:  # KiCad's offset from the anchor varies by glyph, up to 0.14 em measured
        half += 0.22 * max(high, wide)
    dx = dy = 0.0  # a board text is drawn as stored (no keep-upright), so its justification says where it lies
    if sides & {"left", "right"}:
        dx = hx - 0.31 * wide if ("left" in sides) != ("mirror" in sides) else 0.31 * wide - hx
    if sides & {"top", "bottom"}:
        dy = hy - 0.4 * high if "top" in sides else 0.4 * high - hy
        hy += 0.4 * high
    return ([(dx - hx, dy - hy), (dx + hx, dy - hy), (dx + hx, dy + hy), (dx - hx, dy + hy)],
            raw_geometry.at_of(node, f"text of {ref or '?'}")[2], half)


def _line_spacing(font: Any) -> float:
    own = font.find_child("line_spacing")
    return raw_geometry.num(own.values[0], "line_spacing") if own is not None else 1.0


class _Text:
    """One visible footprint text on a silk layer that this module can measure."""

    def __init__(self, node: Any, fp: Any, index: int, pose: tuple, ref: str, value: str) -> None:
        self.node, self.index, self.pose, self.ref = node, index, pose, ref
        self.uid = raw_geometry.direct_uuid(node)
        self.layer = str(silk_overlap._layer(node))
        self.kind = str(node.values[0])
        self.fp_locked, self.locked = _locked(fp), _locked(node)
        self.was_hidden = silk_overlap._hidden(node)
        content = str(node.values[1])
        self.field = node.name == "property" or self.kind in ("reference", "value") or content in ("${REFERENCE}", "${VALUE}", "%R", "%V", ref)
        self.at = raw_geometry.at_of(node, f"text of {ref or '?'}")[:2]
        corners, self.angle, self.half = _text_box(node, ref, value)
        self.corners = corners
        self.anchor = raw_geometry.place(pose[:2], pose[2], self.at)
        self.geom = self.placed(self.anchor)

    def placed(self, anchor: tuple[float, float], angle: float | None = None) -> Any:
        use_angle = self.angle if angle is None else angle
        return Polygon([raw_geometry.place(anchor, use_angle, p) for p in self.corners]).buffer(self.half)

    def label(self) -> dict:
        return {"reference": self.ref, "text": "Reference" if self.kind == "reference" else self.kind, "uuid": self.uid}


def _mask_margin(*nodes: Any) -> float:
    """The largest solder-mask expansion any of ``nodes`` (setup, footprint, pad) states, at least 0."""
    found = [n.find_child(tag) for n in nodes if n is not None for tag in ("solder_mask_margin", "pad_to_mask_clearance")]
    return max([0.0, *(raw_geometry.num(f.values[0], "mask margin") for f in found if f is not None and f.values)])


def _tented(node: Any | None, side: str) -> bool | None:
    """Whether ``(tenting ...)`` of a via or the setup covers ``side`` ("front"/"back"); None when it does not say."""
    own = node.find_child("tenting") if node is not None else None
    if own is None:
        return None
    part = own.find_child(side)
    if part is not None and part.values:
        return {"yes": True, "no": False}.get(str(part.values[0]))
    return side in [str(v) for v in own.values]


def _pad_geoms(fp: Any, pose: tuple, copper: Any, layer: str, setup: Any) -> list[Any]:
    out = []
    for node in (c for c in fp.children if not c.is_atom and c.name == "pad"):
        pad = raw_geometry.read_pad(node, pose[:2], pose[2], "pad", copper)
        outer, mask = _SIDE_COPPER[layer][:2]
        if not pad.may_be_on(outer) and not set(pad.layers) & {"*.Mask", "F&B.Mask", mask}:
            continue
        out.append(Polygon(raw_geometry.pad_ring(pad, f"footprint {raw_geometry.reference_of(fp) or '?'}")).buffer(_mask_margin(setup, fp, node)))
    return out


# --- the board as obstacles and texts ------------------------------------------------------------


class _Scene:
    """What a silk text on each side must keep away from, and the texts themselves. ``pcb``, the file of ``root``, lets KiCad plot
    the board texts this module cannot size; without it they are not measured."""

    def __init__(self, root: Any, pcb: Path | None = None, show_hidden: bool = False) -> None:
        try:
            self.board = copper_edge._board_area(root)
        except Exception as exc:  # noqa: BLE001 - an outline that cannot be read refuses the whole call
            raise _Refused(f"the board edge is not understood: {exc}") from exc
        self.pcb = pcb
        self.show_hidden = show_hidden
        self.plotted: list[Any] = []  # board texts measured by KiCad's plot
        self.unsure: list[tuple[str, Any, str]] = []  # silk layer, the line of a board text of uncertain length (None: all of the layer), reason
        self.silk: list[dict] = []  # measured silk: owner, node, uuid, geom, text, layer, index
        self.texts: dict[str, _Text] = {}
        self.not_measured: list[dict] = []
        self.refused: dict[str, str] = {}  # text uuid -> why it cannot be moved
        self.unnamed: list[dict] = []  # visible texts no finding can be matched to by a stored uuid: node, label, reason
        self.unmeasured: list[tuple[Any, dict, bool]] = []  # visible footprint texts among not_measured: node, entry, matchable as stored
        self.blocked: dict[str, list] = {layer: [] for layer in _SIDE_COPPER}
        self.bodies: dict[int, list] = {}
        self.courtyards: dict[str, list] = {layer: [] for layer in _SIDE_COPPER}
        self.references = _reference_report(root)
        self.hidden_off_silk: set[str] = set()
        self.by_ref: dict[str, list[str]] = {}
        setup, copper = root.find_child("setup"), raw_geometry.board_copper_layers(root)
        self.repeated = silk_text_proof.repeated_uuids(root)
        for node in root.children:
            if node.is_atom or node.name in ("footprint", "setup"):
                continue
            if node.name == "via":
                self._via(node, setup)
            else:
                self._item(root, node, -1, (0.0, 0.0, 0.0), "", "", setup)
        self._plot(root)
        for index, fp in enumerate(_footprints(root)):
            ref = raw_geometry.reference_of(fp)
            pose = raw_geometry.at_of(fp, f"footprint {ref or '?'}")
            self.bodies[index] = []
            for node in fp.children:
                if not node.is_atom and node.name != "pad":
                    self._item(fp, node, index, pose, ref, _field(fp, "Value"), setup)
            for layer, (_, _, yard) in _SIDE_COPPER.items():
                pads = _pad_geoms(fp, pose, copper, layer, setup)
                self.blocked[layer] += pads
                self.bodies[index] += pads
                try:
                    pts = raw_geometry.courtyard_extent(fp, yard)
                except raw_geometry.RawGeometryError:
                    pts = []
                if pts:
                    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                    ring = [(min(xs), min(ys)), (max(xs), min(ys)), (max(xs), max(ys)), (min(xs), max(ys))]
                    self.courtyards[layer].append((index, ref, Polygon([raw_geometry.place(pose[:2], pose[2], p) for p in ring])))
        self.fixed, self.moving = {}, {}
        for layer in _SIDE_COPPER:
            graphics = [i["geom"] for i in self.silk if i["layer"] == layer and not i["text"]]
            self.fixed[layer] = STRtree(self.blocked[layer] + graphics)
            texts = [i for i in self.silk if i["layer"] == layer and i["text"]]
            self.moving[layer] = (STRtree([i["geom"] for i in texts]), [i["uuid"] for i in texts])

    def _plot(self, root: Any) -> None:
        """The board texts of ``plotted`` as obstacles; what is not certain about them is in ``not_measured`` too."""
        if not self.plotted:
            return
        side = {layer: silk for silk, (_, mask, _) in _SIDE_COPPER.items() for layer in (silk, mask)}
        drawn = drawn_text.measure(root, self.pcb, self.plotted)
        for layer, area in drawn.areas.items():
            if not area.is_empty:
                self.blocked[side[layer]].append(area)
        for text in drawn.unsure:
            self.blocked[side[text["layer"]]].append(text["geom"])
            self.unsure.append((side[text["layer"]], text["geom"], f"it stands in the line of a text that may be longer than here: {text['reason']}"))
        for text in drawn.unmeasured:  # it may lie anywhere on its layer, and the DRC sees only what this machine draws
            layer = side[str(text["node"].find_child("layer").values[0])]
            self.unsure.append((layer, None, f"{layer} is not fully measured: {text['reason']}"))
        for text in [*drawn.unsure, *drawn.unmeasured]:
            node = text["node"]
            self.not_measured.append({"reference": "", "item": node.name, "uuid": raw_geometry.direct_uuid(node),
                                      "layer": str(node.find_child("layer").values[0]), "reason": text["reason"]})

    def _via(self, node: Any, setup: Any) -> None:
        at, size = raw_geometry.at_of(node, "via"), node.find_child("size")
        r = raw_geometry.num(size.values[0], "via size") / 2 + _mask_margin(setup)
        for layer, side in (("F.SilkS", "front"), ("B.SilkS", "back")):
            own = _tented(node, side)
            if not (_tented(setup, side) if own is None else own):
                self.blocked[layer].append(Point(at[:2]).buffer(r))

    def _item(self, owner: Any, node: Any, index: int, pose: tuple, ref: str, value: str, setup: Any) -> None:
        if node.name == "zone" and node.find_child("keepout") is not None:
            return  # a rule area draws nothing and opens no mask
        on = _layers(node)
        silk = [layer for layer in _SIDE_COPPER if on & {layer, "*.SilkS", "F&B.SilkS"}]
        mask = [layer for layer, (_, m, _) in _SIDE_COPPER.items() if on & {m, "*.Mask", "F&B.Mask"}]
        text = node.name in ("property", "fp_text", "fp_text_box", "gr_text", "gr_text_box")
        hidden = text and silk_overlap._hidden(node)
        want_hidden = hidden and self.show_hidden and _is_reference(node) and bool(silk)
        if hidden and self.show_hidden and _is_reference(node) and not silk:
            self.hidden_off_silk.add(ref)
        if not (silk or mask) or (hidden and not want_hidden):
            return
        uid = raw_geometry.direct_uuid(node)
        if index < 0 and self.pcb is not None and drawn_text.needs_plot(node):
            self.plotted.append(node)
            return
        try:
            if text and node.name != "gr_text" and not str(node.values[1] if len(node.values) > 1 else "").strip():
                return  # an empty field draws nothing
            if node.name in ("property", "fp_text") and silk:
                entry = _Text(node, owner, index, pose, ref, value)
                geom = entry.geom
                knockout = "knockout" in [str(v) for v in node.find_child("layer").values]
                if knockout:  # a filled box with the text cut out of it, wider than the text
                    geom = geom.buffer(0.3)
                    self.refused[uid] = "a knockout text is not measured closely enough to place it"
                if not silk_text_proof.matchable(node) or uid in self.repeated:
                    self.unnamed.append({"node": node, "label": entry.label(), "reason": (
                        "another text on the board has the same uuid" if silk_text_proof.matchable(node) else
                        "the text's uuid is not stored as one uuid in the form KiCad reports (lowercase, with dashes), so KiCad's findings cannot be matched to it; saving the board in KiCad rewrites it" if silk_text_proof.stores_uuid(node) else
                        "the text has no uuid in the board file, so KiCad's findings cannot be matched to it; saving the board in KiCad gives it one")})
                else:
                    self.texts[uid] = entry
                    if entry.kind in ("Reference", "reference"):
                        self.by_ref.setdefault(ref, []).append(uid)
            elif node.name == "gr_text":
                corners, angle, half = _text_box(node, "", "")
                at = raw_geometry.at_of(node, "board text")
                geom = Polygon([raw_geometry.place(at[:2], angle, p) for p in corners]).buffer(half + (0.3 if "knockout" in on else 0.0))
            elif node.name == "zone":
                rings = [[(float(p.values[0]), float(p.values[1])) for p in poly.find_child("pts").children if not p.is_atom and p.name == "xy"]
                         for poly in node.children if not poly.is_atom and poly.name == "polygon"]
                geom = Polygon(rings[0]).buffer(0)
            elif node.name == "segment":  # a track with its mask opened
                ends = [raw_geometry._point(node.find_child(end), end) for end in ("start", "end")]
                geom = LineString(ends).buffer(raw_geometry.num(node.find_child("width").values[0], "width") / 2 + _mask_margin(setup))
            elif _is_graphic(node):
                geom = _graphic(node, pose)
            else:
                raise ValueError(f"({node.name} ...) is not measured")
        except Exception as exc:  # noqa: BLE001 - an item this module cannot measure is reported, and left to the DRC
            self.not_measured.append({"reference": ref, "item": node.name, "uuid": uid, "layer": (silk or mask)[0], "reason": str(exc)})
            if node.name in ("property", "fp_text", "fp_text_box"):
                self.unmeasured.append((node, self.not_measured[-1], silk_text_proof.matchable(node)))
            return
        if not want_hidden:
            for layer in silk:
                self.silk.append({"owner": owner, "node": node, "uuid": uid, "geom": geom, "text": text, "layer": layer, "index": index})
                if not text and index >= 0:
                    self.bodies[index].append(geom)
        for layer in mask:
            self.blocked[layer].append(geom)


def _silk_items(root: Any) -> list[dict]:
    return _Scene(root).silk


def _reference_report(root: Any) -> dict:
    """References a reader of the silkscreen will not find: hidden, on another layer, or absent."""
    hidden, elsewhere, missing = [], [], []
    for fp in _footprints(root):
        ref = raw_geometry.reference_of(fp)
        node = next((c for c in fp.children if _is_reference(c)), None)
        if node is None or not ref.strip() or ref.endswith(("?", "*")):
            missing.append(ref or raw_geometry.direct_uuid(fp))
        elif silk_overlap._hidden(node):
            hidden.append(ref)
        elif silk_overlap._layer(node) not in _SIDE_COPPER:
            elsewhere.append(ref)
    return {"hidden": hidden, "not_on_silk_layer": elsewhere, "missing_or_unannotated": missing}


# --- planning ------------------------------------------------------------------------------------


def _to_local(fp_at: tuple, angle: float, point: tuple) -> tuple[float, float]:
    """Inverse of ``raw_geometry.place``."""
    cos, sin = raw_geometry.angle_cos_sin(angle)
    dx, dy = point[0] - fp_at[0], point[1] - fp_at[1]
    return round(dx * cos - dy * sin, _DIGITS) + 0.0, round(dx * sin + dy * cos, _DIGITS) + 0.0


class _Plan:
    """One pass over the wanted texts. ``barred`` holds the positions (and optional angles) KiCad objected to, per text."""

    def __init__(self, scene: _Scene, clearance: float, barred: dict[str, list], allow_rotate: bool = False) -> None:
        self.scene, self.clearance, self.barred = scene, clearance, barred
        self.allow_rotate = allow_rotate
        self.board = scene.board.buffer(-clearance)
        self.moved: dict[str, tuple] = {}  # uid -> (new local (x, y), geometry, references whose courtyard it covers)
        self.angles: dict[str, float] = {}  # uid -> chosen board-absolute angle

    def _angles(self, text: _Text) -> list[float]:
        if not (self.allow_rotate and text.field):
            return [text.angle]
        perp = round((text.angle + 90.0) % 180.0, _DIGITS) + 0.0
        return [text.angle] if not _differs(perp, text.angle, 180.0) else [text.angle, perp]

    def _is_barred(self, text: _Text, local: tuple[float, float], angle: float) -> bool:
        radius = 0.2 if text.field else 0.05
        for b in self.barred.get(text.uid, []):
            bx, by = b[0], b[1]
            if len(b) >= 3 and _differs(b[2], angle, 180.0):
                continue
            if math.dist(local, (bx, by)) < radius:
                return True
        return False

    def _clear_static(self, text: _Text, geom: Any) -> bool:
        reach = self.clearance + _EPS
        if not self.board.contains(geom) or len(self.scene.fixed[text.layer].query(geom, predicate="dwithin", distance=reach)):
            return False
        tree, uids = self.scene.moving[text.layer]
        return not any(uids[i] != text.uid and uids[i] not in self.moved for i in tree.query(geom, predicate="dwithin", distance=reach))

    def _moved_blockers(self, text: _Text, geom: Any) -> list[str]:
        reach = self.clearance + _EPS
        return [uid for uid, (_, g, _) in self.moved.items()
                if uid != text.uid and self.scene.texts[uid].layer == text.layer and geom.distance(g) < reach]

    def free(self, text: _Text, geom: Any) -> bool:
        return self._clear_static(text, geom) and not self._moved_blockers(text, geom)

    def covered(self, text: _Text, geom: Any) -> list[str]:
        return [ref for index, ref, yard in self.scene.courtyards[text.layer] if index != text.index and yard.intersects(geom)]

    def _slots(self, text: _Text, angle: float | None = None) -> Iterator[tuple[float, float]]:
        if not text.field:
            for step in range(1, 6):
                r = _NUDGE_MM * step / 5
                for k in range(8):
                    yield text.anchor[0] + r * math.cos(k * math.pi / 4), text.anchor[1] + r * math.sin(k * math.pi / 4)
            return
        bounds = [g.bounds for g in self.scene.bodies[text.index]] or [Point(text.pose[:2]).bounds]
        bx0, by0 = min(b[0] for b in bounds), min(b[1] for b in bounds)
        bx1, by1 = max(b[2] for b in bounds), max(b[3] for b in bounds)
        tx0, ty0, tx1, ty1 = text.placed((0.0, 0.0), angle).bounds
        cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2

        def slides(span: float) -> list[float]:
            step = max(0.5, span / 12)
            return [0.0, *(s * step * k for k in range(1, int(span / step) + 1) for s in (-1, 1))]

        across, along = slides((bx1 - bx0 + tx1 - tx0) / 2), slides((by1 - by0 + ty1 - ty0) / 2)
        slots = []
        for k in range(_GAPS):
            g = self.clearance + 0.01 + 0.25 * k
            slots += [(g + 0.3 * abs(s), (cx + s, y)) for y in (by0 - g - ty1, by1 + g - ty0) for s in across]
            slots += [(g + 0.3 * abs(s), (x, cy + s)) for x in (bx0 - g - tx1, bx1 + g - tx0) for s in along]
        yield from (at for _, at in sorted(slots, key=lambda s: s[0]))

    def place(self, text: _Text, *, skip_near: tuple[float, float] | None = None) -> bool:
        fallback = None
        for angle in self._angles(text):
            for slot in self._slots(text, angle):
                local = _to_local(text.pose[:2], text.pose[2], slot)
                if skip_near is not None and math.dist(local, skip_near) < 0.05:
                    continue
                if self._is_barred(text, local, angle):
                    continue
                geom = text.placed(raw_geometry.place(text.pose[:2], text.pose[2], local), angle)
                if not self.free(text, geom):
                    continue
                over = self.covered(text, geom)
                if not over:
                    self.moved[text.uid] = (local, geom, [])
                    self.angles[text.uid] = angle
                    return True
                fallback = fallback or (local, angle, geom, over)
        if fallback:
            local, angle, geom, over = fallback
            self.moved[text.uid] = (local, geom, over)
            self.angles[text.uid] = angle
        return fallback is not None


_REFINE_SLOTS = 24  # cap candidate slots inspected per unplaced text during relocation refinement
_REFINE_PASSES = 2


def _try_relocate(plan: _Plan, text: _Text) -> bool:
    """Try placing ``text`` into a slot blocked only by one other moved text, moving that blocker elsewhere."""
    for angle in plan._angles(text):
        for checked, slot in enumerate(plan._slots(text, angle)):
            if checked >= _REFINE_SLOTS:
                break
            local = _to_local(text.pose[:2], text.pose[2], slot)
            if plan._is_barred(text, local, angle):
                continue
            geom = text.placed(raw_geometry.place(text.pose[:2], text.pose[2], local), angle)
            if not plan._clear_static(text, geom):
                continue
            blockers = plan._moved_blockers(text, geom)
            if len(blockers) != 1:
                continue
            blocker_uid = blockers[0]
            saved = plan.moved.pop(blocker_uid)
            saved_angle = plan.angles.pop(blocker_uid, plan.scene.texts[blocker_uid].angle)
            plan.moved[text.uid] = (local, geom, plan.covered(text, geom))
            plan.angles[text.uid] = angle
            if plan.place(plan.scene.texts[blocker_uid], skip_near=saved[0]):
                return True
            del plan.moved[text.uid]
            plan.angles.pop(text.uid, None)
            plan.moved[blocker_uid] = saved
            plan.angles[blocker_uid] = saved_angle
    return False


def _solve(plan: _Plan, wanted: list[str], partners: dict[str, list[set[str]]]) -> list[str]:
    """Place the wanted texts; returns the uuids left without a slot. A visible text that is free where it stands stays:
    without a finding at once, with one only when every finding's partner is a text that moved away. A hidden reference
    being shown is always recorded in ``plan.moved`` so it is unhidden and checked. A slot that a later move vacates is
    tried again until nothing changes, then a bounded relocation pass tries moving a single blocking label to reduce
    unplaced texts."""
    left = list(wanted)
    while True:
        rest = []
        for uid in left:
            text = plan.scene.texts[uid]
            solved = all(others & set(plan.moved) for others in partners.get(uid, []))
            if not text.was_hidden and solved and not plan.barred.get(uid) and plan.free(text, text.geom):
                continue
            if text.was_hidden and not plan._is_barred(text, text.at, text.angle) and plan.free(text, text.geom):
                plan.moved[uid] = (text.at, text.geom, plan.covered(text, text.geom))
                plan.angles[uid] = text.angle
                continue
            if not plan.place(text):
                rest.append(uid)
        if not rest or len(rest) == len(left):
            break
        left = rest
    for _ in range(_REFINE_PASSES):
        if not rest:
            break
        still = []
        progressed = False
        for uid in rest:
            if _try_relocate(plan, plan.scene.texts[uid]):
                progressed = True
            else:
                still.append(uid)
        rest = still
        if not progressed:
            break
    return rest


def _no_slot(text: _Text, clearance: float, objected: list[str]) -> str:
    if objected:
        return "no free position: KiCad's DRC still reports " + ", ".join(objected) + " at the positions tried"
    if not text.field:
        return f"free text: its position carries its meaning, and no spot within {_NUDGE_MM} mm clears mask openings, silk and the board edge by {clearance} mm"
    return f"no free position: no slot around the footprint clears pads, silk and the board edge by {clearance} mm"


def _set_at(node: Any, x: float, y: float) -> None:
    at = next(c for c in node.children if not c.is_atom and c.name == "at")
    write_layer.set_number(at, 0, x)
    write_layer.set_number(at, 1, y)


def _set_angle(node: Any, angle: float) -> None:
    at = next(c for c in node.children if not c.is_atom and c.name == "at")
    if len(at.values) >= 3:
        write_layer.set_number(at, 2, angle)
    else:
        at.append(write_layer.number(angle))


def _unhide(node: Any) -> bool:
    """Remove every ``hide`` atom or ``(hide yes)`` child that ``silk_overlap._hidden`` reads. Returns True if anything changed."""
    changed = False
    for holder in (node, node.find_child("effects")):
        if holder is None:
            continue
        for child in list(holder.children):
            if child.is_atom and str(child.value) == "hide":
                holder.remove(child)
                changed = True
            elif not child.is_atom and child.name == "hide" and (not child.values or str(child.values[0]) == "yes"):
                holder.remove(child)
                changed = True
    return changed


def _restore_hidden(node: Any, had_hide: list[tuple[str, Any]]) -> None:
    """Re-attach ``hide`` tokens captured on a scratch node before trying another turn."""
    for where, token in had_hide:
        holder = node if where == "node" else node.find_child("effects")
        if holder is not None:
            holder.append(token)


def _capture_hidden(node: Any) -> list[tuple[str, Any]]:
    saved: list[tuple[str, Any]] = []
    for where, holder in (("node", node), ("effects", node.find_child("effects"))):
        if holder is None:
            continue
        for child in holder.children:
            if child.is_atom and str(child.value) == "hide":
                saved.append((where, child))
            elif not child.is_atom and child.name == "hide" and (not child.values or str(child.values[0]) == "yes"):
                saved.append((where, child))
    return saved


def _text_nodes(root: Any) -> dict[str, Any]:
    return {raw_geometry.direct_uuid(c): c for fp in _footprints(root) for c in fp.children
            if not c.is_atom and c.name in ("property", "fp_text")}


def _apply(root: Any, moved: list[dict]) -> None:
    nodes = _text_nodes(root)
    for move in moved:
        node = nodes[move["uuid"]]
        _set_at(node, *move["after"])
        if "angle_after" in move:
            _set_angle(node, move["angle_after"])
        if move.get("shown"):
            _unhide(node)


def _select(scene: _Scene, refs: list[str] | None, named: Counter, clearance: float, show_hidden: bool = False) -> tuple[list[str], list[dict]]:
    """(uuids to look at, the ones refused with the reason)."""
    refused: list[dict] = []
    if refs is None:
        wanted = [uid for uid, t in scene.texts.items() if any(uid in key[2] for key in named) or (show_hidden and t.was_hidden)]
        refused += [{**t["label"], "reason": t["reason"]} for t in scene.unnamed]
    else:
        wanted = []
        for ref in dict.fromkeys(refs):
            uids = scene.by_ref.get(ref, [])
            wanted += uids
            unnamed = [t for t in scene.unnamed if t["label"]["reference"] == ref and t["label"]["text"] == "Reference"]
            refused += [{**t["label"], "reason": t["reason"]} for t in unnamed]
            if not uids and not unnamed:
                refused.append({"reference": ref, "reason": _why_absent(scene, ref, show_hidden=show_hidden)})
    out = []
    for uid in wanted:
        text = scene.texts[uid]
        doubt = [why for layer, line, why in scene.unsure if layer == text.layer and (line is None or line.distance(text.geom) < clearance + _EPS)]
        reason = scene.refused.get(uid) or "; ".join(doubt) or ("the footprint is locked" if text.fp_locked else "the text is locked" if text.locked else None)
        if reason:
            refused.append({**text.label(), "reason": reason})
        else:
            out.append(uid)
    return out, refused


def _why_absent(scene: _Scene, ref: str, show_hidden: bool = False) -> str:
    if show_hidden and (ref in scene.hidden_off_silk or ref in scene.references["not_on_silk_layer"]):
        return "the reference text is not on a silk layer"
    if ref in scene.references["hidden"] and not show_hidden:
        return "the reference text is hidden"
    if ref in scene.references["not_on_silk_layer"]:
        return "the reference text is not on a silk layer"
    for item in scene.not_measured:
        if item["reference"] == ref and item["item"] in ("property", "fp_text"):
            return f"not measured: {item['reason']}"
    return "footprint not found on the board"


def _search(pcb: Path, refs: list[str] | None, clearance: float, show_hidden: bool = False, allow_rotate: bool = False) -> dict:
    """Plan on ``pcb`` (a scratch copy, overwritten) and prove the plan with KiCad's DRC."""
    source = ip._parse(pcb)
    scene = _Scene(source, pcb, show_hidden=show_hidden)
    nameless = [node for node in (*(t["node"] for t in scene.unnamed), *(node for node, _, _ in scene.unmeasured)) if not silk_text_proof.matchable(node)]
    given = silk_text_proof.give_uuids(nameless)
    if given:
        write_layer.save(source, pcb)
    stored = silk_text_proof.stored_uuids(source)
    before = silk_text_proof.run(pcb, stored)
    looked_at = list(scene.texts) if refs is None else [u for r in dict.fromkeys(refs) for u in scene.by_ref.get(r, [])]
    named = silk_text_proof.of_texts(pcb, looked_at, before, _silk_items)
    live = Counter({k: n for k, n in named.items() if k[1] != "exclusion"})
    wanted, not_placed = _select(scene, refs, live, clearance, show_hidden=show_hidden)
    unmeasured = {item["uuid"] for _, item, matchable in scene.unmeasured if matchable}
    if refs is None:  # a named text this module cannot measure is reported, never dropped
        seen = {i for key in silk_text_proof.naming(before, unmeasured, excluded=False) for i in key[2]}
        cut_off = set(before.capped) & set(silk_text_proof.SILK_CODES)
        for node, item, matchable in scene.unmeasured:  # each one, also when two share a uuid or have none KiCad reports
            uid = item["uuid"]
            sure = uid in seen or not matchable or (show_hidden and silk_overlap._hidden(node))
            if sure or cut_off:
                doubt = "" if sure else "; KiCad's list is cut off, so whether a finding names this text is not known"
                not_placed.append({"reference": item["reference"], "text": item["item"], "uuid": uid, "reason": f"not measured: {item['reason']}{doubt}"})
    partners = {uid: [set(key[2]) - {uid} for key in live if uid in key[2]] for uid in wanted}
    saved_hide = {uid: _capture_hidden(scene.texts[uid].node) for uid in wanted if scene.texts[uid].was_hidden}
    saved_at_len = {uid: len(scene.texts[uid].node.find_child("at").values) for uid in wanted}
    barred: dict[str, list] = {}
    objected: dict[str, list[str]] = {}
    given_up: set[str] = set()
    for turn in range(_ROUNDS + len(wanted) + 1):
        plan = _Plan(scene, clearance, barred, allow_rotate=allow_rotate)
        rest = _solve(plan, [u for u in wanted if u not in given_up], partners)
        moved = []
        for uid, (local, _, over) in plan.moved.items():
            text = scene.texts[uid]
            angle = plan.angles.get(uid, text.angle)
            entry = {**text.label(), "layer": text.layer, "before": list(text.at), "after": list(local)}
            if _differs(angle, text.angle, 360.0):
                entry["angle_before"] = text.angle
                entry["angle_after"] = angle
            if text.was_hidden:
                entry["shown"] = True
            if over:
                entry["over_courtyard_of"] = over
            moved.append(entry)
        if not moved:
            drc, objections = _drc_block(before, before, Counter(), Counter()), {}
        else:
            for uid in wanted:  # back to the source's positions, angles and visibility, then this turn's plan
                node = scene.texts[uid].node
                _set_at(node, *scene.texts[uid].at)
                at = node.find_child("at")
                while len(at.values) > saved_at_len[uid]:
                    at.remove(at.children[-1])
                if saved_at_len[uid] >= 3:
                    _set_angle(node, scene.texts[uid].angle)
                if uid in saved_hide and not silk_overlap._hidden(node):
                    _restore_hidden(node, saved_hide[uid])
            _apply(source, moved)
            write_layer.save(source, pcb)
            drc, objections = _judge(pcb, list(plan.moved), before, named, stored)
        if not objections:
            break
        for uid, codes in objections.items():
            local, _, _ = plan.moved[uid]
            angle = plan.angles.get(uid, scene.texts[uid].angle)
            barred.setdefault(uid, []).append((local[0], local[1], angle))
            objected[uid] = codes
            if turn >= _ROUNDS:
                given_up.add(uid)
    else:  # every turn past _ROUNDS gives a text up, so this is unreachable unless KiCad contradicts itself
        raise _Refused("KiCad's DRC kept objecting to the plan")
    stuck = [u for u in wanted if u in rest or u in given_up]
    not_placed += [{**scene.texts[u].label(), "reason": _no_slot(scene.texts[u], clearance, objected.get(u, []))} for u in stuck]
    stayed = [u for u in wanted if u not in plan.moved and u not in stuck]
    return {
        "moved": moved,
        "already_clear": [scene.texts[u].ref for u in stayed],
        "not_placed": not_placed,
        "references": scene.references,
        "not_measured": scene.not_measured,
        "drc": {**drc, "without_footprint_text": _without_text(before, {*scene.texts, *unmeasured, *scene.repeated, *given})},
    }


def _without_text(findings: silk_text_proof.Findings, texts: set[str]) -> dict[str, int]:
    """Silk findings between graphics, pads and the edge only: moving text cannot clear them."""
    out = Counter({code: 0 for code in silk_text_proof.SILK_CODES})
    for (code, _, items), n in findings.counts.items():
        if code in out and not texts & set(items):
            out[code] += n
    return dict(out)


def _drc_block(before: silk_text_proof.Findings, after: silk_text_proof.Findings, gone: Counter, new: Counter) -> dict:
    removed = Counter({code: 0 for code in silk_text_proof.SILK_CODES})
    for (code, _, _), n in gone.items():
        removed[code] += n
    return {"before": before.per_code(), "after": after.per_code(), "removed": dict(removed), "new": sum(new.values()),
            "cut_off_at_kicads_cap": sorted({*before.capped, *after.capped}), "ignored_by_the_project": list(before.ignored)}


def _judge(pcb: Path, moved: list[str], before: silk_text_proof.Findings, named: Counter, stored: set[str]) -> tuple[dict, dict[str, list[str]]]:
    """(the DRC block, {moved text: finding types KiCad reports on it}) for the board with the moves applied.

    ``named`` are the silk findings of the texts before. Only the moved texts differ between the two boards, so a silk
    finding that went away names one of them. Findings that name none are compared one by one when they are no warnings
    (``drc_compare``), and the rest by their number per type: KiCad pairs unconnected items differently from run to run on the
    same file. A new one, or more of a type than before, means the runs cannot be compared, which refuses."""
    after = silk_text_proof.run(pcb, stored)
    mine = set(moved)
    now = silk_text_proof.of_texts(pcb, moved, after, _silk_items)
    was = Counter({k: n for k, n in named.items() if mine & set(k[2])})
    new = (now - was) + Counter({k: n for k, n in (after.counts - before.counts).items()
                                 if k[0] not in silk_text_proof.SILK_CODES and mine & set(k[2])})
    objections: dict[str, list[str]] = {}
    for key in [*now, *new]:
        for uid in mine & set(key[2]):
            codes = objections.setdefault(uid, [])
            if key[0] not in codes:
                codes.append(key[0])
    cut_off = {*before.capped, *after.capped}
    cut_silk = cut_off & set(silk_text_proof.SILK_CODES)
    if before.errors is None or after.errors is None:
        raise _Refused("the errors of the two DRC runs were not collected, so they cannot be compared")
    errors = [{**f.errors, "violations": [v for v in f.errors["violations"] if v.get("type") not in cut_silk]} for f in (before, after)]
    strange = [v for v in drc_compare.new_findings(*errors, pcb.name) if not mine & {i.get("uuid") for i in v["items"]}]
    if strange:
        raise _Refused(f"KiCad's DRC reports {drc_compare.new_finding_reason(strange, 'error(s) after the move that it did not before')}, and they name no moved text "
                       f"(first: {strange[0]['type']}): the runs are not comparable")
    grown = {code: n for code, n in (_unrelated(after, mine) - _unrelated(before, mine)).items() if code not in cut_off}
    if grown:
        raise _Refused(f"KiCad's DRC reports more findings after the move that name no moved text ({grown}): the runs are not comparable")
    return _drc_block(before, after, was - now, new), objections


def _unrelated(findings: silk_text_proof.Findings, moved: set[str]) -> Counter:
    out: Counter = Counter()
    for (code, _, items), n in findings.counts.items():
        if not moved & set(items):
            out[code] += n
    return out


# --- the pair ------------------------------------------------------------------------------------


def _bad_input(refs: Any, clearance: Any, show_hidden: Any = False, allow_rotate: Any = False) -> str | None:
    if refs is not None and (not isinstance(refs, list) or not refs or not all(isinstance(r, str) and r for r in refs)):
        return "refs must be a non-empty list of reference strings, or left out for every text KiCad's DRC names"
    if isinstance(clearance, bool) or not isinstance(clearance, (int, float)) or not math.isfinite(clearance) or clearance < 0:
        return f"clearance_mm must be a finite number >= 0, got {clearance!r}"
    if not isinstance(show_hidden, bool):
        return f"show_hidden must be a boolean, got {show_hidden!r}"
    if not isinstance(allow_rotate, bool):
        return f"allow_rotate must be a boolean, got {allow_rotate!r}"
    return None


@drc_compare.names_checks_off(judged=silk_text_proof.SILK_CODES)
@checkpoint.reads_before_issue
def propose_reference_text_placement(pcb_path: str | Path, refs: list[str] | None = None, output_dir: str | Path | None = None,
                                     clearance_mm: float = DEFAULT_CLEARANCE_MM, show_hidden: bool = False,
                                     allow_rotate: bool = False) -> dict:
    """Dry run: the planned moves with KiCad's DRC before and after; writes nothing but a scratch copy it removes."""
    bad = _bad_input(refs, clearance_mm, show_hidden=show_hidden, allow_rotate=allow_rotate)
    if bad:
        return {"status": "error", "reason": bad}
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(src, "_refs")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = checkpoint.copy_project(src, Path(tmp) / "project", outputs=(out_dir.name,), max_bytes=gate._MAX_COPY_BYTES)
            plan = _search(pcb, refs, float(clearance_mm), show_hidden=show_hidden, allow_rotate=allow_rotate)
    except (_Refused, silk_text_proof.Capped) as exc:
        return {"status": "incomplete", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - unreadable, or no DRC, means incomplete
        return {"status": "incomplete", "reason": f"failed to read or check the board: {exc}"}
    if not plan["moved"]:
        return {"status": "nothing_to_do", **plan, "revision_token": None}
    problem = checkpoint.output_dir_problem(src, out_dir, what="the new board revision")
    if problem:
        return {"status": "error", "reason": problem}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "clearance": float(clearance_mm), "moved": plan["moved"]})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {"status": "proposed", **plan, "output_pcb": str(out_dir / src.name), "revision_token": token,
            "note": "creates a new board revision; the original is untouched. Call "
                    "confirm_reference_text_placement with this revision_token to apply."}


def _write(src: Path, tmp: Path, entry: dict) -> dict:
    tmp_pcb = checkpoint.copy_project(src, tmp, outputs=(Path(entry["out_dir"]).name,), max_bytes=gate._MAX_COPY_BYTES)
    root = write_layer.load(tmp_pcb)
    stored = silk_text_proof.stored_uuids(root)
    before = silk_text_proof.run(tmp_pcb, stored)  # in the same folder as the run after, so both see the same libraries and rules
    named = silk_text_proof.of_texts(tmp_pcb, [m["uuid"] for m in entry["moved"]], before, _silk_items)
    before_counts = ip._tag_counts(root)
    _apply(root, entry["moved"])
    write_layer.save(root, tmp_pcb)
    return {"pcb": tmp_pcb, "src": src, "before_counts": before_counts, "memory": root, "before": before, "named": named, "stored": stored}


def _verify(state: dict, entry: dict) -> dict:
    """From a fresh parse: node counts kept, each moved text at its planned position (and planned angle/visibility
    when changed), every other token of the board as in the source, and KiCad's DRC with nothing new and no silk
    finding on a moved text."""
    name = state["pcb"].name
    fresh = ip._parse(state["pcb"])
    after_counts = ip._tag_counts(fresh)
    if after_counts != state["before_counts"]:
        raise checkpoint.NotVerified("CRITICAL: top-level node counts changed",
                                     [checkpoint.mismatch(name, "top-level counts", dict(state["before_counts"]), dict(after_counts))])
    nodes = _text_nodes(fresh)
    actual = {m["uuid"]: list(raw_geometry.at_of(nodes[m["uuid"]], "text")[:2]) if m["uuid"] in nodes else None for m in entry["moved"]}
    wrong = [m for m in entry["moved"] if actual[m["uuid"]] != m["after"]]
    if wrong:
        raise checkpoint.NotVerified("CRITICAL: a moved text is not at its expected (at) after save+reload", [
            checkpoint.mismatch(name, f"{m['text']} of {m['reference']} (at)", m["after"], actual[m["uuid"]]) for m in wrong])
    wrong_angle = [m for m in entry["moved"] if "angle_after" in m and (
        m["uuid"] not in nodes or _differs(raw_geometry.at_of(nodes[m["uuid"]], "text")[2], m["angle_after"], 360.0))]
    if wrong_angle:
        raise checkpoint.NotVerified("CRITICAL: a rotated text is not at its expected angle after save+reload", [
            checkpoint.mismatch(name, f"{m['text']} of {m['reference']} (angle)", m["angle_after"],
                                raw_geometry.at_of(nodes[m["uuid"]], "text")[2] if m["uuid"] in nodes else None)
            for m in wrong_angle])
    still_hidden = [m for m in entry["moved"] if m.get("shown") and (m["uuid"] not in nodes or silk_overlap._hidden(nodes[m["uuid"]]))]
    if still_hidden:
        raise checkpoint.NotVerified("CRITICAL: a text requested to be shown is still hidden after save+reload", [
            checkpoint.mismatch(name, f"{m['text']} of {m['reference']} (hide)", False, True) for m in still_hidden])
    source = ip._parse(state["src"])  # with the planned edits applied, it must be the revision token for token
    planned = {m["uuid"]: m for m in entry["moved"]}
    for uid, node in _text_nodes(source).items():
        if uid in planned:
            move = planned[uid]
            write_layer.set_number(node.find_child("at"), 0, move["after"][0])
            write_layer.set_number(node.find_child("at"), 1, move["after"][1])
            if "angle_after" in move:
                _set_angle(node, move["angle_after"])
            if move.get("shown"):
                _unhide(node)
    diff = _self_check.reload_differences(source=source, removed=[], written=[], memory=state["memory"], reloaded=fresh)
    if diff["missing"] or diff["unexpected"]:
        raise checkpoint.NotVerified("CRITICAL: the revision differs from the source in more than the moved texts' positions, angles or visibility",
                                     checkpoint.reload_mismatches(name, diff))
    try:
        drc, objections = _judge(state["pcb"], list(actual), state["before"], state["named"], state["stored"])
    except (_Refused, silk_text_proof.Capped) as exc:
        raise checkpoint.Failed("incomplete", str(exc)) from exc
    if objections:
        raise checkpoint.NotVerified("CRITICAL: a moved text is not clear in the saved revision: KiCad's DRC reports a finding on it", [
            checkpoint.mismatch(name, f"{m['text']} of {m['reference']}", "no silk finding, no new finding", objections[m["uuid"]])
            for m in entry["moved"] if m["uuid"] in objections])
    return {"moved": entry["moved"], "drc": drc}


@drc_compare.names_checks_off(judged=silk_text_proof.SILK_CODES)
def confirm_reference_text_placement(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal onto a new revision, verified from a fresh reload before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the new board revision")
    if problem:
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=lambda tmp: _write(src, tmp, entry), verify=lambda tmp, state: _verify(state, entry),
        success="applied", before_verified="text move failed before a revision was verified")
    if built["status"] != "applied":
        return built
    _PENDING.spend(revision_token)
    changed_angle = any("angle_after" in m for m in built["moved"])
    changed_hide = any(m.get("shown") for m in built["moved"])
    what = "positions"
    if changed_angle and changed_hide:
        what = "positions, angles and hidden flags"
    elif changed_angle:
        what = "positions and angles"
    elif changed_hide:
        what = "positions and hidden flags"
    return {"status": "applied", "apply_revision": built["apply_revision"], "output_pcb": str(out_dir / src.name), "moved": built["moved"], "drc": built["drc"],
            "note": f"only the moved texts' {what} changed; run verify_board on the revision."}
