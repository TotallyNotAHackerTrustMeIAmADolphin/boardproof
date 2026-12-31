"""What a footprint takes on the board, as a shape, for the test against the outline (GitHub issue 862).

Collisions between parts keep their own measure (``placement_anchor``). Here the shape is on the safe side: it holds
all of what it stands for, so a part is never said to be on the board when it may not be.

- With a courtyard or a pad: each courtyard layer by its real outline, turned with the footprint (measured in the
  footprint's own frame and then placed, arcs and circles widened by the curve band of the board outline), every pad
  by all the copper it may hold (``raw_geometry.pad_drawing``) and every drill. A courtyard that makes no usable
  outline (open, crossing itself, a curve) counts as the box of the part along the page axes.
- With neither: the box of its drawn shapes on any layer; with no shape, a generous box of its visible texts.
- With nothing drawn at all: None. Something drawn that cannot be measured raises.
"""

from __future__ import annotations

import math
from dataclasses import astuple
from typing import Any

import shapely
from shapely.ops import unary_union

from boardproof import courtyard_area, edge_loops, placement_anchor, raw_geometry

_BAND = edge_loops.CURVE_BAND_MM
_SAG = 5e-4
_COURTYARDS = ("F.CrtYd", "B.CrtYd")
# footprint children that draw nothing (a rule area is no drawing); anything else unknown is unmeasured
_NOT_DRAWN = {
    "at", "attr", "autoplace_cost90", "autoplace_cost180", "clearance", "component_classes", "descr", "duplicate_pad_numbers_are_jumpers",
    "embedded_files", "embedded_fonts", "generator", "generator_version", "group", "jumper_pad_groups", "layer", "locked", "model",
    "net_tie_pad_groups", "path", "placed", "point", "private_layers", "property", "sheetfile", "sheetname", "solder_mask_margin",
    "solder_paste_margin", "solder_paste_margin_ratio", "solder_paste_ratio", "stackup", "tags", "tedit", "teardrops", "thermal_bridge_angle",
    "thermal_gap", "thermal_width", "tstamp", "units", "uuid", "version", "zone", "zone_connect",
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


def _courtyard(part: placement_anchor.Part) -> list[Any]:
    out = []
    for layer in _COURTYARDS:
        if not placement_anchor._courtyard_points(part.node, part.at, part.angle, (layer,)):
            continue
        area, broken, _rings = courtyard_area.side_area(part.node, (0.0, 0.0), 0.0, layer, _SAG)
        if area is None or broken:  # no outline to go by: the box, which holds every courtyard point
            out.append(shapely.box(*part.box))
            continue
        filled = [shapely.Polygon(p.exterior) for p in getattr(area, "geoms", [area])]
        out.append(_on_page(unary_union([*filled, *_curves(part.node, layer)]), part.at, part.angle))
    return out


def _pad(node: Any, pad: raw_geometry.PadGeometry, owner: str) -> Any:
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
    drill = raw_geometry.child(node, "drill")
    sizes = [float(c.value) for c in drill.children if c.is_atom and c.value != "oval"][:2] if drill is not None else []
    if sizes:
        if any(c.is_atom and c.value == "oval" for c in drill.children):
            w, h = sizes[0] / 2, sizes[-1] / 2
            shapes.append(shapely.Polygon([raw_geometry.place(pad.at_mm, pad.angle_deg, c) for c in ((-w, -h), (w, -h), (w, h), (-w, h))]))
        else:
            shapes.append(shapely.Point(pad.at_mm).buffer(sizes[0] / 2 + 2e-3, quad_segs=64))
    return unary_union(shapes)


def pads(part: placement_anchor.Part) -> list[Any]:
    """One shape per pad of ``part``, in file order."""
    nodes = [c for c in part.node.children if not c.is_atom and c.name == "pad"]
    return [_pad(n, p, part.reference) for n, p in zip(nodes, part.pads, strict=True)]


def _visible(node: Any) -> bool:
    for holder in (node, raw_geometry.child(node, "effects")):
        if holder is None:
            continue
        for child in holder.children:
            if (child.is_atom and child.value == "hide") or (not child.is_atom and child.name == "hide" and child.values[:1] != ["no"]):
                return False
    return True


def _on_copper(node: Any) -> bool:
    layer = raw_geometry.child(node, "layer")
    return layer is not None and bool(layer.values) and str(layer.values[0]).endswith(".Cu")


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


def _drawing(node: Any, at: tuple[float, float], angle: float) -> Any:
    """The box of what a footprint without courtyard and pads draws: its shapes, zones and copper texts, and every
    visible text when it draws no shape and no zone; None when it draws nothing."""
    boxes, texts = [], []
    fields = {str(c.values[0]): str(c.values[1]) for c in node.children
              if not c.is_atom and c.name == "property" and len(c.values) >= 2}
    for child in node.children:
        if child.is_atom:
            continue
        name = child.name or ""
        if name.startswith("fp_") and name[3:] in raw_geometry._SHAPES:
            item = raw_geometry._outline_item(child, "fp_", node, at, angle)
            points = raw_geometry.extent(item)
            if points is None:
                raise raw_geometry.RawGeometryError(f"a collinear arc in {name}")
            (x0, y0), (x1, y1) = shapely.MultiPoint(points).bounds[:2], shapely.MultiPoint(points).bounds[2:]
            half = item.width_mm / 2
            boxes.append((x0 - half, y0 - half, x1 + half, y1 + half))
        elif name == "fp_text" and _visible(child):
            texts.append((child, str(child.values[1])))
        elif name == "property" and raw_geometry.child(child, "at") is not None and _visible(child) and len(child.values) >= 2:
            texts.append((child, str(child.values[1])))
        elif name == "zone" and raw_geometry.child(child, "keepout") is None:  # copper, stored in page coordinates
            outlines = [n for tag in ("polygon", "filled_polygon") for n in child.children if not n.is_atom and n.name == tag]
            if not outlines:
                raise raw_geometry.RawGeometryError("it holds a zone without a polygon")
            for one in outlines:
                points = raw_geometry.contour_extent(raw_geometry._contour(raw_geometry.child(one, "pts"), "a zone of the footprint"))
                if points is None:
                    raise raw_geometry.RawGeometryError("a collinear arc in a zone of the footprint")
                boxes.append(shapely.MultiPoint(points).bounds)
        elif name not in _NOT_DRAWN and name != "fp_text":
            raise raw_geometry.RawGeometryError(f"it holds a ({name} ...) that is not measured")
    drawn = bool(boxes)
    boxes += [b.bounds for t, value in texts if (not drawn or _on_copper(t)) and (b := _text_box(t, value, at, angle, fields)) is not None]
    if not boxes:
        return None
    return shapely.box(min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def footprint(root: Any, reference: str) -> tuple[Any, list[Any]]:
    """``(shape, pad shapes)`` of the first footprint ``reference`` of the parsed board ``root`` (the one a move takes,
    issue 568); ``(None, [])`` when it draws nothing at all. Raises for what cannot be measured."""
    unmeasured: list[str] = []
    for part in placement_anchor.read_parts(root, {reference}, unmeasured=unmeasured):
        if part.copy == 1:
            each = pads(part)
            return unary_union([*_courtyard(part), *each]), each
    node = next(n for n in root.children
                if not n.is_atom and n.name == "footprint" and raw_geometry.reference_of(n) == reference)
    x, y, angle = raw_geometry.at_of(node, f"footprint {reference}")
    return _drawing(node, (x, y), angle), []
