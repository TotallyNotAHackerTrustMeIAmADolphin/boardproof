"""What a footprint takes on the board, as a shape, for the test against the outline (GitHub issue 862).

Collisions between parts keep their own measure (``placement_anchor``). Here the shape is on the safe side: it holds
all of what it stands for, so a part is never said to be on the board when it may not be.

- With a courtyard or a pad: each courtyard layer by its real outline, turned with the footprint (measured in the
  footprint's own frame and then placed, arcs and circles widened by the curve band of the board outline), every pad
  by all the copper it may hold (``raw_geometry.pad_drawing``) and every drill, and the copper it draws besides
  (shapes, zones and texts on copper layers). A courtyard that makes no usable outline (open, crossing itself, a
  curve) counts as the box of its items.
- With neither: the box of its drawn shapes on any layer, zones and copper texts; with no shape and zone, a generous
  box of all its visible texts.
- With nothing drawn at all: None.

A child's layers are read from its ``(layer)`` and its ``(layers)``. Anything that has to be measured and cannot be
raises, naming the kinds: the caller refuses the footprint.
"""

from __future__ import annotations

import math
from dataclasses import astuple
from typing import Any

import shapely
from shapely.ops import unary_union

from boardproof import courtyard_area, edge_loops, raw_geometry

_BAND = edge_loops.CURVE_BAND_MM
_SAG = 5e-4
_COURTYARDS = ("F.CrtYd", "B.CrtYd")
# footprint children that draw nothing (a rule area is no drawing); anything else unknown is unmeasured
_NOT_DRAWN = {
    "at", "attr", "autoplace_cost90", "autoplace_cost180", "clearance", "component_classes", "descr", "duplicate_pad_numbers_are_jumpers",
    "embedded_files", "embedded_fonts", "generator", "generator_version", "group", "jumper_pad_groups", "layer", "locked", "model",
    "net_tie_pad_groups", "path", "placed", "point", "private_layers", "property", "sheetfile", "sheetname", "solder_mask_margin",
    "solder_paste_margin", "solder_paste_margin_ratio", "solder_paste_ratio", "stackup", "tags", "tedit", "teardrops", "thermal_bridge_angle",
    "thermal_gap", "thermal_width", "tstamp", "units", "uuid", "variant", "version", "zone", "zone_connect",
}


def _on_page(shape: Any, at: tuple[float, float], angle: float) -> Any:
    cos, sin = raw_geometry.angle_cos_sin(angle)
    return shapely.transform(shape, lambda c: c @ [[cos, -sin], [sin, cos]] + at)


def _curves(node: Any, layer: str) -> list[Any]:
    """The curved items of one courtyard layer, footprint frame, each widened by the band."""
    out = []
    for child in node.children:
        if child.is_atom or not (child.name or "").startswith("fp_") or courtyard_area.node_layer(child) != layer:
            continue
        if child.name[3:] not in raw_geometry._SHAPES:
            continue
        item = raw_geometry._outline_item(child, "fp_", node, (0.0, 0.0), 0.0)
        if item.kind == "arc":
            out.append(shapely.LineString(courtyard_area.arc_points(*item.points, _SAG)))
        elif item.kind == "circle":
            center, rim = item.points
            out.append(shapely.Point(center).buffer(math.dist(center, rim), quad_segs=256))
        elif item.kind == "poly":
            out += [shapely.LineString(courtyard_area.arc_points(*astuple(a), _SAG))
                    for a in item.contour.items if isinstance(a, raw_geometry.Arc)]
        elif item.kind == "rect" and raw_geometry.child(child, "radius") is not None:  # its straight sides are those of the two corners
            out.append(shapely.MultiPoint(item.points).envelope)
    return [shape.buffer(_BAND) if shape.geom_type != "Polygon" or len(shape.exterior.coords) > 5 else shape for shape in out]


def _layers(node: Any) -> list[str]:
    """What ``(layer ...)`` and ``(layers ...)`` name: a shape on copper and mask is written with the second."""
    one, several = raw_geometry.child(node, "layer"), raw_geometry.child(node, "layers")
    if several is not None:
        return [str(v) for v in several.values]
    return [str(v) for v in one.values[:1]] if one is not None else []


def _on_layers(node: Any, layers: tuple[str, ...]) -> list[Any]:
    """The footprint's graphic children on ``layers``."""
    out = []
    for child in node.children:
        if child.is_atom:
            continue
        found = _layers(child)
        if any(f in layers for f in found):
            out.append(child)
    return out


def _shape_box(node: Any, child: Any, at: tuple[float, float], angle: float) -> Any:
    """The box of one drawn shape on the page, its stroke included."""
    item = raw_geometry._outline_item(child, "fp_", node, at, angle)
    points = raw_geometry.extent(item)
    if points is None:
        raise raw_geometry.RawGeometryError(f"a collinear arc in {child.name}")
    x0, y0, x1, y1 = shapely.MultiPoint(points).bounds
    half = item.width_mm / 2
    return shapely.box(x0 - half, y0 - half, x1 + half, y1 + half)


def _courtyard(node: Any, at: tuple[float, float], angle: float, unread: list[str]) -> list[Any]:
    out = []
    for layer in _COURTYARDS:
        items = [c for c in _on_layers(node, (layer,)) if (c.name or "").startswith("fp_") and c.name[3:] in raw_geometry._SHAPES]
        if not items:
            continue
        try:
            area, broken, _rings = courtyard_area.side_area(node, (0.0, 0.0), 0.0, layer, _SAG)
            if area is not None and not broken:
                filled = [shapely.Polygon(p.exterior) for p in getattr(area, "geoms", [area])]
                out.append(_on_page(unary_union([*filled, *_curves(node, layer)]), at, angle))
                continue
        except Exception:  # noqa: BLE001 - the items are read one by one below
            pass
        boxes = []  # no outline to go by: the box, which holds every courtyard point that can be read
        for child in items:
            try:
                boxes.append(_shape_box(node, child, at, angle).bounds)
            except Exception:  # noqa: BLE001
                unread.append(child.name)
        if boxes:
            out.append(shapely.box(min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)))
    return out


def _copper_of(pad: raw_geometry.PadGeometry, owner: str) -> list[Any]:
    shapes = []
    for copper in pad.copper:
        for piece in raw_geometry.pad_drawing(pad, copper, owner).hold:
            if len(piece.points) == 1:
                core = shapely.Point(piece.points[0])
            elif piece.filled:
                core = shapely.Polygon(piece.points)
            else:
                core = shapely.LineString(piece.points)
            shapes.append(core.buffer(piece.radius + 2e-3, quad_segs=64) if piece.radius > 0 else core)
    return shapes


def _drill(node: Any, at: tuple[float, float], angle: float) -> list[Any]:
    """The hole of pad ``node`` in a footprint at ``at`` and ``angle``."""
    drill = raw_geometry.child(node, "drill")
    sizes = [float(c.value) for c in drill.children if c.is_atom and c.value != "oval"][:2] if drill is not None else []
    if not sizes:
        return []
    x, y, pad_angle = raw_geometry.at_of(node, "a pad")
    centre = raw_geometry.place(at, angle, (x, y))
    if not any(c.is_atom and c.value == "oval" for c in drill.children):
        return [shapely.Point(centre).buffer(sizes[0] / 2 + 2e-3, quad_segs=64)]
    w, h = sizes[0] / 2, sizes[-1] / 2
    return [shapely.Polygon([raw_geometry.place(centre, pad_angle, c) for c in ((-w, -h), (w, -h), (w, h), (-w, h))])]


def _pads(root: Any, node: Any, at: tuple[float, float], angle: float, owner: str, unread: list[str]) -> list[Any]:
    """One shape per pad, in file order: its copper and its drill."""
    out = []
    for child in node.children:
        if child.is_atom or child.name != "pad":
            continue
        shapes, failed = [], False
        for read in (lambda child=child: _copper_of(raw_geometry.read_pad(child, at, angle, owner, raw_geometry.board_copper_layers(root)), owner),
                     lambda child=child: _drill(child, at, angle)):
            try:
                shapes += read()
            except Exception:  # noqa: BLE001
                failed = True
        if failed:
            unread.append("pad")
        out.append(unary_union(shapes))
    return out


def _visible(node: Any) -> bool:
    for holder in (node, raw_geometry.child(node, "effects")):
        if holder is None:
            continue
        for child in holder.children:
            if (child.is_atom and child.value == "hide") or (not child.is_atom and child.name == "hide" and child.values[:1] != ["no"]):
                return False
    return True


def _on_copper(node: Any) -> bool:
    return any(layer.endswith(".Cu") for layer in _layers(node))


def _text_box(node: Any, value: str, at: tuple[float, float], angle: float, fields: dict[str, str]) -> Any:
    """A box round a text that holds it at any justification and angle: a character counts as one and a half its width."""
    for name, legacy, field in (("REFERENCE", "%R", fields.get("Reference")), ("VALUE", "%V", fields.get("Value"))):
        if field is not None:
            value = value.replace("${" + name + "}", field).replace(legacy, field)
    if not value:
        return None
    if "${" in value:
        raise raw_geometry.RawGeometryError(f"the text {value!r} holds a variable, so its size is not known")
    font = raw_geometry.child(raw_geometry.child(node, "effects"), "font")
    if raw_geometry.child(font, "face") is not None:
        raise raw_geometry.RawGeometryError(f"the text {value!r} is drawn in an outline font, whose width is not known")
    size, thickness = raw_geometry.child(font, "size"), raw_geometry.child(font, "thickness")
    height, width = float(size.values[0]), float(size.values[1])
    stroke = float(thickness.values[0]) if thickness is not None else height / 5
    lines = value.replace("\\n", "\n").split("\n")
    reach = max(len(line.expandtabs()) for line in lines) * width * 1.5 + len(lines) * height * 2 + stroke
    local = raw_geometry.child(node, "at")
    x, y = raw_geometry.place(at, angle, (float(local.values[0]), float(local.values[1])))
    return shapely.box(x - reach, y - reach, x + reach, y + reach)


def _zone_boxes(child: Any) -> list[Any]:
    """A copper zone's polygons, which are stored in page coordinates."""
    outlines = [n for tag in ("polygon", "filled_polygon") for n in child.children if not n.is_atom and n.name == tag]
    if not outlines:
        raise raw_geometry.RawGeometryError("a zone without a polygon")
    out = []
    for one in outlines:
        points = raw_geometry.contour_extent(raw_geometry._contour(raw_geometry.child(one, "pts"), "a zone of the footprint"))
        if points is None:
            raise raw_geometry.RawGeometryError("a collinear arc in a zone of the footprint")
        out.append(shapely.box(*shapely.MultiPoint(points).bounds))
    return out


def _drawn(node: Any, at: tuple[float, float], angle: float, children: list[Any], copper_only: bool, unread: list[str]) -> list[Any]:
    """The boxes of what ``children`` draw: shapes and copper zones, copper texts, and, unless ``copper_only``, every
    visible text when there is no shape and no zone."""
    fields = {str(c.values[0]): str(c.values[1]) for c in node.children
              if not c.is_atom and c.name == "property" and len(c.values) >= 2}
    boxes, texts = [], []
    for child in children:
        name = child.name or ""
        try:
            if name.startswith("fp_") and name[3:] in raw_geometry._SHAPES:
                boxes.append(_shape_box(node, child, at, angle))
            elif name in ("fp_text", "property"):
                if raw_geometry.child(child, "at") is not None and len(child.values) >= 2 and _visible(child):
                    texts.append((child, str(child.values[1])))
            elif name == "zone":
                if raw_geometry.child(child, "keepout") is None:  # a rule area is no drawing
                    boxes += _zone_boxes(child)
            elif name not in _NOT_DRAWN:
                unread.append(name)
        except Exception:  # noqa: BLE001
            unread.append(name)
    drawn = bool(boxes)
    for child, value in texts:
        if not copper_only and drawn and not _on_copper(child):
            continue
        try:
            box = _text_box(child, value, at, angle, fields)
        except Exception:  # noqa: BLE001
            unread.append(child.name)
            continue
        if box is not None:
            boxes.append(box)
    return boxes


def footprint(root: Any, reference: str) -> tuple[Any, list[Any]]:
    """``(shape, pad shapes)`` of the first footprint ``reference`` of the parsed board ``root`` (the one a move takes,
    issue 568); the shape is None when it draws nothing at all. Raises when something of it cannot be measured."""
    node = next(n for n in root.children
                if not n.is_atom and n.name == "footprint" and raw_geometry.reference_of(n) == reference)
    x, y, angle = raw_geometry.at_of(node, f"footprint {reference}")
    at, unread = (x, y), []
    # a shape, not a text: a text on a courtyard layer is no courtyard and must not hide what else is drawn
    has_courtyard = any((c.name or "").startswith("fp_") and c.name[3:] in raw_geometry._SHAPES for c in _on_layers(node, _COURTYARDS))
    has_pad = any(not c.is_atom and c.name == "pad" for c in node.children)
    if has_courtyard or has_pad:
        pads = _pads(root, node, at, angle, reference, unread)
        # every child but the pads and what states layers without copper among them: what states none is not proven bare
        rest = [c for c in node.children if not c.is_atom and c.name != "pad" and (_on_copper(c) or not _layers(c))]
        copper = _drawn(node, at, angle, rest, True, unread)
        shapes = [*_courtyard(node, at, angle, unread), *pads, *copper]
    else:
        pads = []
        shapes = _drawn(node, at, angle, [c for c in node.children if not c.is_atom], False, unread)
    if unread:
        raise raw_geometry.RawGeometryError(f"it holds items that cannot be measured: {', '.join(sorted(set(unread)))}")
    return (unary_union(shapes) if shapes else None), pads
