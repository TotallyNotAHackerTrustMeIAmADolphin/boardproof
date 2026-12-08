"""Library-side silkscreen measurement (GitHub issue 275): silk too close to its own footprint's pads,
and silk features the fab cannot print. Read-only; it is a measurement, never a pass claim.

A peer board had 258 of 287 silkscreen findings in library footprints (EasyEDA footprints with silk
0.10 to 0.145 mm from the pad at a 0.15 mm rule, pin-1 dots of 0.12 mm diameter and 0.06 mm stroke);
``validate_klc`` does not look at silkscreen. Everything is read from the raw S-expression of the
footprint (CLAUDE.md hard rule 2) in footprint-local mm and nothing is written.

Measured per footprint, against the limits of a manufacturer profile (or explicit overrides):

* ``silk_to_pad``: the edge-to-edge gap between each silk line, rectangle, circle, arc, polygon or
  curve (its stroke included) and each pad on the same side, exact for a rect, circle, roundrect or
  oval pad. Negative means overlap.
* ``line_width``: a silk stroke thinner than the minimum line width.
* ``text_height`` and ``text_stroke``: a visible silk text below the minimum height or the effective
  stroke (clamped to a quarter of the narrower size, as ``silk_minimums`` and KiCad grade it).
* ``small_feature``: a solid filled circle, rectangle or polygon whose outer width is below the
  minimum line width (a pin-1 dot the fab cannot print).

What is approximate is said on the finding (``approximate`` with ``approximate_reason``): a custom pad is
measured by the bounding box of its primitives (a box is never smaller than the pad, so a gap is only
ever too small), a chamfered pad as if its corners were not cut (likewise only too small), a bezier
curve by 32 points. A trapezoid pad is measured exactly, from its corners built as KiCad builds them. Arcs and circles are flattened to a chord error
below 0.0005 mm. A non-plated hole counts as a pad only where it is larger than its drill (issue 422). A filled silk polygon or rectangle is measured by its outline. Not measured: silk
text against pads, a pad with a ``(padstack)``, a footprint on the back of a board. Anything that cannot be
measured is listed in ``unmeasured``, and a limit the profile does not publish in ``not_checked``;
either makes the status ``incomplete``, never clean.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from boardproof import silk_minimums, write_layer
from boardproof.manufacturing_profiles.models import UnknownManufacturerError, UnsupportedConfigurationError
from boardproof.manufacturing_profiles.registry import get_design_rules, list_manufacturer_ids
from boardproof.raw_geometry import RawGeometryError, primitive_box

_EPS = 1e-6
_CHORD_TOL = 0.0005
SILK_LAYERS = ("F.SilkS", "B.SilkS")
_COPPER_OF = {"F.SilkS": ("F.Cu", "*.Cu", "F.Mask", "*.Mask"), "B.SilkS": ("B.Cu", "*.Cu", "B.Mask", "*.Mask")}
_TEXT_KINDS = ("property", "fp_text", "fp_text_box")
_SHAPE_KINDS = ("fp_line", "fp_rect", "fp_circle", "fp_arc", "fp_poly", "fp_curve")
Pt = tuple[float, float]


class SilkError(ValueError):
    """A token that cannot be measured (reported in ``unmeasured``, never skipped silently)."""


def _num(node: Any, what: str) -> float:
    try:
        return float(node.values[0])
    except (AttributeError, IndexError, TypeError, ValueError) as exc:
        raise SilkError(f"{what} is not a number") from exc


def _xy(node: Any, name: str) -> Pt:
    child = node.find(name)
    try:
        return float(child.values[0]), float(child.values[1])
    except (AttributeError, IndexError, TypeError, ValueError) as exc:
        raise SilkError(f"({node.name} ...) has no readable ({name} x y)") from exc


def _width(node: Any) -> float:
    stroke = node.find("stroke")
    holder = stroke.find("width") if stroke is not None else node.find("width")
    if holder is None:
        raise SilkError(f"({node.name} ...) has no stroke width")
    return _num(holder, f"the stroke width of ({node.name} ...)")


def _filled(node: Any) -> bool:
    fill = node.find("fill")
    return fill is not None and bool(fill.values) and str(fill.values[0]) in ("solid", "yes", "true")


# --- pads --------------------------------------------------------------------------------------


class _Pad:
    """A pad as a distance function: ``distance(p)`` is the gap from point ``p`` to the pad's edge
    (0 inside it). ``approximate`` names why the figure is a bound, not exact."""

    def __init__(self, pad: Any, fp_angle: float) -> None:
        atoms = [c.value for c in pad.children if c.is_atom]
        self.number = str(atoms[0]) if atoms else ""
        self.kind = str(atoms[1]) if len(atoms) > 1 else ""
        self.shape = str(atoms[2]) if len(atoms) > 2 else ""
        at, size = pad.find("at"), pad.find("size")
        if at is None or size is None or len(at.values) < 2 or len(size.values) < 2:
            raise SilkError(f"pad {self.number!r} has no readable (at) and (size)")
        self.cx, self.cy = float(at.values[0]), float(at.values[1])
        # a pad's angle in a board footprint is board-absolute: take the footprint's own away
        # KiCad turns counterclockwise on screen with y down: in these y-down coordinates that is the negative angle
        # (kicad-cli fp export svg draws a pad at 30 degrees toward +x, -y; issue 417)
        angle = -math.radians((float(at.values[2]) if len(at.values) > 2 else 0.0) - fp_angle)
        self.cos, self.sin = math.cos(angle), math.sin(angle)
        self.a, self.b = abs(float(size.values[0])) / 2, abs(float(size.values[1])) / 2
        if next((c for c in pad.children if not c.is_atom and c.name == "padstack"), None) is not None:
            raise SilkError(f"pad {self.number!r} has a (padstack): per-layer shapes are not measured")
        drill = next((c for c in pad.children if not c.is_atom and c.name == "drill"), None)
        offset = drill.find("offset") if drill is not None else None
        self.carries_copper = self.kind != "np_thru_hole" or _npth_ring(self.shape, self.a, self.b, drill, offset)
        if offset is not None and len(offset.values) >= 2:
            # the copper is shifted from the hole (the pad's (at)) by the offset, turned with the pad
            ox, oy = float(offset.values[0]), float(offset.values[1])
            self.cx += ox * self.cos - oy * self.sin
            self.cy += ox * self.sin + oy * self.cos
        self.poly: list[Pt] | None = None
        layers = pad.find("layers")
        self.layers = [str(v) for v in layers.values] if layers is not None else []
        self.approximate: str | None = None
        self.radius = 0.0
        if self.shape == "roundrect":
            ratio = pad.find("roundrect_rratio")
            self.radius = (float(ratio.values[0]) if ratio is not None and ratio.values else 0.25) * min(self.a, self.b) * 2
        elif self.shape == "trapezoid":
            self.poly = _trapezoid(pad, self.a, self.b, self.number)
        elif self.shape not in ("rect", "circle", "oval"):
            self.approximate = f"{self.shape or 'unknown'} pad measured by its bounding box"
            self.shape = "rect"
            if "custom" in atoms:
                try:
                    boxes = [primitive_box(c) for c in (pad.find("primitives").children if pad.find("primitives") is not None else []) if not c.is_atom]
                except RawGeometryError as exc:
                    raise SilkError(str(exc)) from exc
                if boxes:
                    x0, y0 = min(-self.a, *(b[0] for b in boxes)), min(-self.b, *(b[1] for b in boxes))
                    x1, y1 = max(self.a, *(b[2] for b in boxes)), max(self.b, *(b[3] for b in boxes))
                    # box centred on the pad origin: the larger reach on each axis, never smaller than the pad
                    self.a, self.b = max(-x0, x1), max(-y0, y1)
                    self.approximate = "custom pad measured by the bounding box of its primitives"

        if any(not c.is_atom and c.name in ("chamfer", "chamfer_ratio") for c in pad.children) and self.approximate is None:
            self.approximate = "chamfered corners measured as square or rounded: the gap may be smaller than the real one"

    def on_side(self, silk_layer: str) -> bool:
        return not self.layers or any(layer in self.layers for layer in _COPPER_OF[silk_layer])

    def distance(self, p: Pt) -> float:
        dx, dy = p[0] - self.cx, p[1] - self.cy
        lx, ly = dx * self.cos + dy * self.sin, -dx * self.sin + dy * self.cos
        if self.poly is not None:
            return _polygon_distance(self.poly, (lx, ly))
        x, y = abs(lx), abs(ly)
        if self.shape == "circle":
            return max(math.hypot(x, y) - self.a, 0.0)
        if self.shape == "oval":
            if self.a >= self.b:
                return max(math.hypot(max(x - (self.a - self.b), 0.0), y) - self.b, 0.0)
            return max(math.hypot(x, max(y - (self.b - self.a), 0.0)) - self.a, 0.0)
        r = self.radius
        return max(math.hypot(max(x - (self.a - r), 0.0), max(y - (self.b - r), 0.0)) - r, 0.0)


def _npth_ring(shape: str, a: float, b: float, drill: Any, offset: Any) -> bool:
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


def _trapezoid(pad: Any, hx: float, hy: float, number: str) -> list[Pt]:
    """The four corners of a trapezoid pad, pad-local, as KiCad builds them from ``(size)`` and
    ``(rect_delta dx dy)``: each delta pushes one pair of opposite edges out by half of it."""
    delta = pad.find("rect_delta")
    if delta is None or len(delta.values) < 2:
        raise SilkError(f"trapezoid pad {number!r} has no (rect_delta dx dy)")
    ddx, ddy = float(delta.values[0]) / 2, float(delta.values[1]) / 2
    corners = [(-hx - ddy, hy + ddx), (-hx + ddy, -hy - ddx), (hx - ddy, -hy + ddx), (hx + ddy, hy - ddx)]
    turns = [
        (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])
        for a, b, c in zip(corners, corners[1:] + corners[:1], corners[2:] + corners[:2], strict=True)
    ]
    if not (all(t > 1e-12 for t in turns) or all(t < -1e-12 for t in turns)):
        raise SilkError(f"trapezoid pad {number!r} has a rect_delta that does not give a convex shape")
    return corners


def _polygon_distance(poly: list[Pt], p: Pt) -> float:
    """Distance from ``p`` to a convex polygon, 0 inside."""
    inside = [(b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0]) for a, b in zip(poly, poly[1:] + poly[:1], strict=True)]
    if all(v >= 0 for v in inside) or all(v <= 0 for v in inside):
        return 0.0
    best = math.inf
    for a, b in zip(poly, poly[1:] + poly[:1], strict=True):
        vx, vy = b[0] - a[0], b[1] - a[1]
        t = max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / (vx * vx + vy * vy)))
        best = min(best, math.hypot(p[0] - a[0] - t * vx, p[1] - a[1] - t * vy))
    return best


def _segment_distance(pad: _Pad, p: Pt, q: Pt) -> float:
    """Least distance from segment pq to the pad: the distance to a convex shape is convex along
    a line, so a ternary search finds it exactly (to 1e-12 mm)."""
    lo, hi = 0.0, 1.0
    def at(t: float) -> float:
        return pad.distance((p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t))
    for _ in range(60):
        m1, m2 = lo + (hi - lo) / 3, hi - (hi - lo) / 3
        if at(m1) <= at(m2):
            hi = m2
        else:
            lo = m1
    return min(at(lo), at(hi), at(0.0), at(1.0))


# --- silk items as polylines -------------------------------------------------------------------


def _arc_points(cx: float, cy: float, r: float, a0: float, sweep: float) -> list[Pt]:
    step = 2 * math.acos(max(-1.0, 1 - _CHORD_TOL / r)) if r > _CHORD_TOL else math.pi
    n = max(2, math.ceil(abs(sweep) / step)) if step > 0 else 2
    return [(cx + r * math.cos(a0 + sweep * i / n), cy + r * math.sin(a0 + sweep * i / n)) for i in range(n + 1)]


def _three_point_arc(s: Pt, m: Pt, e: Pt) -> list[Pt]:
    d = 2 * (s[0] * (m[1] - e[1]) + m[0] * (e[1] - s[1]) + e[0] * (s[1] - m[1]))
    if abs(d) < 1e-12:
        return [s, m, e]  # collinear: a straight line
    ux = ((s[0] ** 2 + s[1] ** 2) * (m[1] - e[1]) + (m[0] ** 2 + m[1] ** 2) * (e[1] - s[1]) + (e[0] ** 2 + e[1] ** 2) * (s[1] - m[1])) / d
    uy = ((s[0] ** 2 + s[1] ** 2) * (e[0] - m[0]) + (m[0] ** 2 + m[1] ** 2) * (s[0] - e[0]) + (e[0] ** 2 + e[1] ** 2) * (m[0] - s[0])) / d
    a0, am, a1 = (math.atan2(p[1] - uy, p[0] - ux) for p in (s, m, e))
    d_mid, d_end = (am - a0) % (2 * math.pi), (a1 - a0) % (2 * math.pi)
    return _arc_points(ux, uy, math.hypot(s[0] - ux, s[1] - uy), a0, d_end if d_mid < d_end else d_end - 2 * math.pi)


def _legacy_arc(center: Pt, start: Pt, angle_deg: float) -> list[Pt]:
    """Old ``(fp_arc (start centre) (end point) (angle a))``: KiCad turns ``end`` about ``start`` by ``a``,
    positive counterclockwise on the screen (y points down)."""
    dx, dy = start[0] - center[0], start[1] - center[1]
    return _arc_points(center[0], center[1], math.hypot(dx, dy), math.atan2(dy, dx), -math.radians(angle_deg))


def _points(node: Any) -> tuple[list[Pt], bool, str | None]:
    """(polyline, closed, approximate reason) of one silk shape, footprint-local."""
    kind = node.name
    if kind == "fp_line":
        return [_xy(node, "start"), _xy(node, "end")], False, None
    if kind == "fp_rect":
        (x0, y0), (x1, y1) = _xy(node, "start"), _xy(node, "end")
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)], True, None
    if kind == "fp_circle":
        c, e = _xy(node, "center"), _xy(node, "end")
        return _arc_points(c[0], c[1], math.hypot(e[0] - c[0], e[1] - c[1]), 0.0, 2 * math.pi)[:-1], True, None
    if kind == "fp_arc":
        if node.find("mid") is not None:
            return _three_point_arc(_xy(node, "start"), _xy(node, "mid"), _xy(node, "end")), False, None
        angle = node.find("angle")
        if angle is None:
            raise SilkError("(fp_arc ...) has neither (mid) nor (angle)")
        return _legacy_arc(_xy(node, "start"), _xy(node, "end"), _num(angle, "the angle of (fp_arc ...)")), False, None
    pts = node.find("pts")
    xy = [(float(c.values[0]), float(c.values[1])) for c in (pts.children if pts is not None else []) if not c.is_atom and c.name == "xy" and len(c.values) >= 2]
    if not xy:
        raise SilkError(f"({kind} ...) has no points")
    if kind == "fp_poly":
        return xy, True, None
    if len(xy) != 4:
        raise SilkError("(fp_curve ...) needs 4 points")
    p0, p1, p2, p3 = xy
    curve = [tuple((1 - t) ** 3 * p0[i] + 3 * (1 - t) ** 2 * t * p1[i] + 3 * (1 - t) * t**2 * p2[i] + t**3 * p3[i] for i in (0, 1)) for t in (k / 32 for k in range(33))]
    return curve, False, "bezier curve sampled at 32 points"  # type: ignore[return-value]


def _min_gap(pad: _Pad, poly: list[Pt], closed: bool) -> float:
    segs = list(zip(poly, poly[1:], strict=False))
    if closed:
        segs.append((poly[-1], poly[0]))
    return min(_segment_distance(pad, p, q) for p, q in segs)


# --- one footprint -----------------------------------------------------------------------------


def _layer(node: Any) -> str | None:
    layer = node.find("layer")
    return str(layer.values[0]) if layer is not None and layer.values else None


def check(root: Any, silk_to_pad: float | None, line_width: float | None, text_height: float | None) -> dict:
    """Measure one ``footprint`` (or old ``module``) node against the three limits (``None`` = not
    published: that check is listed in ``not_checked``, never run)."""
    findings: list[dict] = []
    unmeasured: list[dict] = []
    fp_at = next((c for c in root.children if not c.is_atom and c.name == "at"), None)  # direct child: find() descends
    fp_angle = float(fp_at.values[2]) if fp_at is not None and len(fp_at.values) > 2 else 0.0
    pads: list[_Pad] = []
    for pad in root.find_all("pad"):
        try:
            p = _Pad(pad, fp_angle)
        except (SilkError, ValueError, IndexError, TypeError) as exc:
            unmeasured.append({"item": "pad", "reason": str(exc)})
            continue
        if p.carries_copper:  # a mounting hole no larger than its drill has none
            pads.append(p)
    not_checked = [
        name for name, limit in (("silk_to_pad", silk_to_pad), ("line_width", line_width), ("text_height", text_height)) if limit is None
    ]
    for node in root.children:
        if node.is_atom:
            continue
        layer = _layer(node)
        if layer not in SILK_LAYERS:
            continue
        label = {"item": node.name, "layer": layer}
        if node.name in _TEXT_KINDS:
            _check_text(node, label, line_width, text_height, findings, unmeasured)
            continue
        if node.name not in _SHAPE_KINDS:
            unmeasured.append({**label, "reason": f"({node.name} ...) on a silk layer is not measured"})
            continue
        try:
            poly, closed, approx = _points(node)
            width = _width(node)
            small = _small(node, poly, width, line_width) if _filled(node) else None
        except (SilkError, ValueError, IndexError, TypeError) as exc:
            unmeasured.append({**label, "reason": str(exc)})
            continue
        label["at"] = [round(poly[0][0], 4), round(poly[0][1], 4)]
        if line_width is not None and width < line_width - _EPS:
            findings.append({**label, "check": "line_width", "value_mm": round(width, 4), "required_mm": line_width})
        if small is not None:
            findings.append({**label, "check": "small_feature", "value_mm": round(small, 4), "required_mm": line_width})
        if silk_to_pad is None:
            continue
        for pad in pads:
            if not pad.on_side(layer):
                continue
            gap = _min_gap(pad, poly, closed) - width / 2
            if gap < silk_to_pad - _EPS:
                reason = approx or pad.approximate
                findings.append({
                    **label, "check": "silk_to_pad", "pad": pad.number, "gap_mm": round(gap, 4), "required_mm": silk_to_pad,
                    "approximate": reason is not None, **({"approximate_reason": reason} if reason else {}),
                })  # fmt: skip
    return {"findings": findings, "unmeasured": unmeasured, "not_checked": not_checked}


def _small(node: Any, poly: list[Pt], width: float, line_width: float | None) -> float | None:
    """The outer width of a solid filled circle, rectangle or polygon when it is below the minimum
    line width (a rectangle or polygon by the narrower side of its bounding box)."""
    if line_width is None:
        return None
    xs, ys = [p[0] for p in poly], [p[1] for p in poly]
    if node.name == "fp_circle":  # exact: the flattened polygon's box is a hair smaller
        c, e = _xy(node, "center"), _xy(node, "end")
        outer = 2 * math.hypot(e[0] - c[0], e[1] - c[1]) + width
    else:
        outer = min(max(xs) - min(xs), max(ys) - min(ys)) + width
    return outer if outer < line_width - _EPS else None


def _check_text(node: Any, label: dict, line_width: float | None, text_height: float | None, findings: list, unmeasured: list) -> None:
    got = silk_minimums._record(node, node.name, None)
    if got is None:
        return
    rec = got[0]
    if rec["hidden"]:
        return  # not printed
    label = {**label, "text": rec["text"], "field": rec["field"]}
    if rec["height"] is None or rec["width"] is None:
        unmeasured.append({**label, "reason": "text size missing: not guessed"})
        return
    if text_height is not None and rec["height"] < text_height - _EPS:
        findings.append({**label, "check": "text_height", "value_mm": round(rec["height"], 4), "required_mm": text_height})
    if line_width is None:
        return
    if rec["thickness"] is None:
        unmeasured.append({**label, "reason": "text stroke missing: not guessed"})
    elif silk_minimums._effective_thickness(rec) < line_width - _EPS:
        findings.append({
            **label, "check": "text_stroke", "value_mm": round(silk_minimums._effective_thickness(rec), 4), "required_mm": line_width,
        })  # fmt: skip


# --- files -------------------------------------------------------------------------------------


def _footprints(path: Path) -> tuple[list[dict], list[dict]]:
    """(footprints, unreadable): each ``{name, source, root, instances}``."""
    unreadable: list[dict] = []
    if path.is_dir():
        files = sorted(path.glob("*.kicad_mod"))
    else:
        files = [path]
    if path.suffix == ".kicad_pcb":
        board = write_layer.load(path)
        by_name: dict[str, dict] = {}
        for fp in board.find_all("footprint"):
            name = str(fp.get_string(0) or "")
            layer = _layer(fp)
            entry = by_name.setdefault(name, {"name": name, "source": str(path), "roots": [], "instances": 0, "back": 0})
            entry["instances"] += 1
            if layer == "B.Cu":
                entry["back"] += 1  # a back-side footprint is stored mirrored: not measured
            else:
                entry["roots"].append(fp)
        return [e for e in by_name.values()], unreadable
    out = []
    for file in files:
        try:
            root = write_layer.load(file)
        except Exception as exc:  # noqa: BLE001 - an unreadable footprint is reported, never counted clean
            unreadable.append({"footprint": file.stem, "reason": str(exc)})
            continue
        out.append({"name": file.stem, "source": str(file), "roots": [root], "instances": 1, "back": 0})
    return out, unreadable


def _signature(item: dict) -> str:
    """What makes two findings of different copies the same: all but a reference or value text's content."""
    return repr(sorted((k, v) for k, v in item.items() if not (k == "text" and str(item.get("field", "")).lower() in ("reference", "value"))))


def _measure_copies(fp: dict, limits: list[float | None]) -> dict:
    """Measure every front-side copy of one footprint; identical findings of several copies are one
    entry with ``copies`` (how many copies show it), so per-copy differences (a text resized on one
    placement) are kept and the list stays short."""
    merged: dict[str, dict[str, dict]] = {"findings": {}, "unmeasured": {}}
    not_checked: list[str] = []
    for root in fp["roots"]:
        try:
            got = check(root, *limits)
        except Exception as exc:  # noqa: BLE001 - one bad footprint never hides the others
            got = {"findings": [], "not_checked": [], "unmeasured": [{"item": "footprint", "reason": str(exc)}]}
        not_checked = got["not_checked"]
        for key in merged:
            for item in got[key]:
                hit = merged[key].setdefault(_signature(item), {**item, "copies": 0})
                hit["copies"] += 1
    unmeasured = list(merged["unmeasured"].values())
    if fp["back"]:
        unmeasured.append({"item": "footprint", "copies": fp["back"], "reason": "back-side copies are stored mirrored: not measured"})
    if not fp["roots"] and not fp["back"]:
        unmeasured.append({"item": "footprint", "reason": "no copy to measure"})
    return {"findings": list(merged["findings"].values()), "unmeasured": unmeasured, "not_checked": not_checked, "copies_measured": len(fp["roots"])}


def _limit(override: float | None, profile: float | None, field: str) -> dict:
    if override is not None:
        return {"value": override, "source": "override"}
    return {"value": profile, "source": f"profile {field}" if profile is not None else "not published by the profile"}


def check_path(
    path: str | Path,
    manufacturer: str = "jlcpcb",
    layer_count: int = 2,
    silk_to_pad_mm: float | None = None,
    min_line_width_mm: float | None = None,
    min_text_height_mm: float | None = None,
    config_id: str | None = None,
) -> dict:
    """Measure one ``.kicad_mod``, every ``.kicad_mod`` of a folder (a ``.pretty``) or every distinct
    footprint of a ``.kicad_pcb``. Read-only. A given override replaces the profile's figure."""
    target = Path(path)
    if not target.exists():
        return {"status": "incomplete", "reason": f"not found: {path}"}
    if not target.is_dir() and target.suffix not in (".kicad_mod", ".kicad_pcb"):
        return {"status": "incomplete", "reason": f"{target.name} is not a .kicad_mod, a .kicad_pcb or a folder of footprints"}
    overrides = {"silk_to_pad": silk_to_pad_mm, "line_width": min_line_width_mm, "text_height": min_text_height_mm}
    if any(v is not None and not v > 0 for v in overrides.values()):
        return {"status": "error", "reason": "a limit override must be a number above 0"}
    profile: dict[str, float | None] = {"silk_to_pad": None, "line_width": None, "text_height": None}
    profile_note = None
    try:
        rules = get_design_rules(manufacturer, layer_count, config_id=config_id)
        profile = {"silk_to_pad": rules.min_silkscreen_to_pad_mm, "line_width": rules.min_silkscreen_width_mm, "text_height": rules.min_silkscreen_text_height_mm}
    except (UnknownManufacturerError, UnsupportedConfigurationError) as exc:
        profile_note = f"profile unknown: {exc}; available: {', '.join(list_manufacturer_ids())}"
    limits = {
        "silk_to_pad": _limit(overrides["silk_to_pad"], profile["silk_to_pad"], "min_silkscreen_to_pad_mm"),
        "line_width": _limit(overrides["line_width"], profile["line_width"], "min_silkscreen_width_mm"),
        "text_height": _limit(overrides["text_height"], profile["text_height"], "min_silkscreen_text_height_mm"),
    }
    try:
        footprints, unreadable = _footprints(target)
    except Exception as exc:  # noqa: BLE001 - an unreadable file is incomplete, never clean
        return {"status": "incomplete", "reason": f"cannot read {target.name}: {exc}"}
    if not footprints and not unreadable:
        return {"status": "incomplete", "reason": f"no footprint found in {target.name}: nothing was measured"}
    results, finding_total = [], 0
    incomplete = bool(unreadable) or profile_note is not None and (config_id is not None or any(v["value"] is None for v in limits.values()))
    for fp in footprints:
        entry: dict = {"footprint": fp["name"], "instances": fp["instances"]}
        entry.update(_measure_copies(fp, [limits[k]["value"] for k in ("silk_to_pad", "line_width", "text_height")]))
        entry["finding_count"] = len(entry["findings"])
        finding_total += entry["finding_count"]
        incomplete = incomplete or bool(entry["unmeasured"] or entry["not_checked"])
        results.append(entry)
    return {
        "status": "incomplete" if incomplete else ("findings" if finding_total else "none_found"),
        "measurement_only": True,
        "checked": len(footprints),
        "finding_count": finding_total,
        "limits": limits,
        **({"profile_note": profile_note} if profile_note else {}),
        "footprints": results,
        "unreadable": unreadable,
        "note": "a measurement of the footprint files, not a verdict: none_found means no listed limit was broken for what was measured, and says nothing more about the board. Gaps are edge to edge in mm (negative: overlap). See each finding's approximate flag; the module docstring lists what is not measured.",
    }
