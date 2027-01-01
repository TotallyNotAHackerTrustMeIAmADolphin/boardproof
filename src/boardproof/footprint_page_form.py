"""A library footprint in the form a board stores it, and the check of a board's footprint zones (GitHub issue 939).

In a ``.kicad_mod`` everything is relative to the footprint. In a ``.kicad_pcb`` KiCad stores some of it in page
coordinates or with the footprint's angle added: the points of a zone or rule area and a ``point`` item are on the page,
the angle of a field or text is absolute. ``kicad_tools``' ``add_footprint_from_file`` turns the pad angles only, so
``to_page`` does the rest. What it does is compared with KiCad's own ``pcbnew`` in ``tests/test_footprint_page_form.py``.

A token outside ``_PROVEN`` is not passed over: ``unproven`` names it and the caller refuses the footprint. A dimension
and an image are among them.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from boardproof import raw_geometry, write_layer

# Top-level tokens of a footprint whose board form is known: either it is stored as in the library, or to_page writes it.
_PROVEN = frozenset({
    # written by to_page
    "zone", "point", "property", "fp_text",
    # stored as in the library (pads: kicad_tools turns their angle)
    "pad", "fp_line", "fp_rect", "fp_circle", "fp_arc", "fp_poly", "fp_curve", "fp_text_box",
    # no position
    "at", "attr", "autoplace_cost90", "autoplace_cost180", "clearance", "component_classes", "descr",
    "duplicate_pad_numbers_are_jumpers", "embedded_files", "embedded_fonts", "generator", "generator_version", "group",
    "jumper_pad_groups", "layer", "locked", "model", "net_tie_pad_groups", "path", "placed", "private_layers",
    "sheetfile", "sheetname", "solder_mask_margin", "solder_paste_margin", "solder_paste_margin_ratio",
    "solder_paste_ratio", "tags", "tedit", "thermal_gap", "thermal_width", "tstamp", "units", "uuid", "version",
    "zone_connect",
})
_ZONE_PROVEN = frozenset({
    "polygon", "filled_polygon",  # points: written by to_page
    "attr", "connect_pads", "fill", "filled_areas_thickness", "hatch", "keepout", "layer", "layers", "min_thickness", "name",
    "net", "net_name", "placement", "priority", "tstamp", "uuid",
})
_TOLERANCE_MM = 0.002  # KiCad's and this module's rounding of a turned point (1 nm grid), with room


class Unproven(ValueError):
    """A footprint holds something whose board form is not proven."""


def _lists(node: Any) -> list[Any]:
    return [c for c in node.children if not c.is_atom]


def _points_of(zone: Any, names: tuple[str, ...]) -> list[Any]:
    """The coordinate nodes of a zone's ``polygon`` (and ``filled_polygon``) point lists; an arc gives its three."""
    found: list[Any] = []
    for holder in _lists(zone):
        if holder.name not in names:
            continue
        pts = [c for c in _lists(holder) if c.name == "pts"]
        if len(pts) != 1:
            raise Unproven(f"a zone ({holder.name} ...) without exactly one (pts ...)")
        for item in pts[0].children:
            if not item.is_atom and item.name == "xy":
                found.append(item)
                continue
            parts = {} if item.is_atom or item.name != "arc" else {c.name: c for c in _lists(item)}
            if set(parts) != {"start", "mid", "end"}:
                raise Unproven(f"a zone point that is no (xy ...) and no (arc ...) of start, mid and end in ({holder.name} ...)")
            found += [parts["start"], parts["mid"], parts["end"]]
    return found


def zone_points(footprint: Any) -> list[tuple[float, float]]:
    """The outline points of the footprint's own zones and rule areas, in the coordinates they are stored in."""
    return [_xy(p) for zone in _lists(footprint) if zone.name == "zone" for p in _points_of(zone, ("polygon",))]


def _xy(node: Any) -> tuple[float, float]:
    values = [c.value for c in node.children if c.is_atom]
    if len(values) < 2:
        raise Unproven(f"a ({node.name} ...) without two numbers")
    try:
        return raw_geometry.num(values[0], node.name), raw_geometry.num(values[1], node.name)
    except raw_geometry.RawGeometryError as exc:
        raise Unproven(str(exc)) from exc


def unproven(footprint: Any) -> list[str]:
    """What of ``footprint`` (library form) has no proven board form, by name; empty when all of it has."""
    found = {f"({c.name} ...)" for c in _lists(footprint) if c.name not in _PROVEN}
    for child in _lists(footprint):
        if child.name == "zone":
            found |= {f"({c.name} ...) in a zone" for c in _lists(child) if c.name not in _ZONE_PROVEN}
            try:
                for point in _points_of(child, ("polygon", "filled_polygon")):
                    _xy(point)
            except Unproven as exc:
                found.add(str(exc))
        elif child.name == "fp_text_box" and any(c.name == "angle" for c in _lists(child)):
            found.add("(angle ...) in (fp_text_box ...)")
        elif child.name == "point":
            if not any(c.name == "at" for c in _lists(child)):
                found.add("a (point ...) without (at ...)")
    return sorted(found)


def _placement(footprint: Any) -> tuple[tuple[float, float], float, bool]:
    """``((x, y), angle, back)`` of a footprint on a board."""
    at = [c for c in _lists(footprint) if c.name == "at"]
    layer = [c for c in _lists(footprint) if c.name == "layer"]
    if len(at) != 1 or len(layer) != 1 or not layer[0].values or str(layer[0].values[0]) not in ("F.Cu", "B.Cu"):
        raise Unproven("the footprint has no single (at ...) and (layer F.Cu or B.Cu)")
    values = [c.value for c in at[0].children if c.is_atom]
    try:
        angle = raw_geometry.num(values[2], "at") if len(values) > 2 else 0.0
    except raw_geometry.RawGeometryError as exc:
        raise Unproven(str(exc)) from exc
    return _xy(at[0]), angle, str(layer[0].values[0]) == "B.Cu"


def to_page(footprint: Any) -> None:
    """Bring ``footprint``, just added to a board on F.Cu with its (at ...) set and its content still as in the library,
    into the board's form, in place. ``Unproven``: nothing was changed."""
    if problems := unproven(footprint):
        raise Unproven(", ".join(problems))
    at, angle, back = _placement(footprint)
    if back:
        raise Unproven("a footprint on the back side: add it on F.Cu and flip it")

    def move(node: Any) -> None:
        new = raw_geometry.place(at, angle, _xy(node))
        for i in (0, 1):
            write_layer.set_number(node, i, round(new[i], 6) + 0.0)

    for child in _lists(footprint):
        if child.name == "zone":
            for point in _points_of(child, ("polygon", "filled_polygon")):
                move(point)
        elif child.name == "point":
            move(next(c for c in _lists(child) if c.name == "at"))
        elif child.name in ("property", "fp_text") and angle:
            for own in (c for c in _lists(child) if c.name == "at"):
                values = [c.value for c in own.children if c.is_atom]
                old = values[2] if len(values) > 2 and isinstance(values[2], (int, float)) else 0.0
                write_layer.set_number(own, 2, round((old + angle) % 360.0, 4) % 360.0)


# --- the check ------------------------------------------------------------------------------------------------------


def _same(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> bool:
    """Every point of ``a`` has one of ``b`` at its place and the other way round, and the counts agree."""
    def covered(one: list[tuple[float, float]], other: list[tuple[float, float]]) -> bool:
        return all(any(math.dist(p, q) <= _TOLERANCE_MM for q in other) for p in one)

    return len(a) == len(b) and covered(a, b) and covered(b, a)


def zone_problem(placed: Any, library: Any) -> str | None:
    """Why the outlines of the zones and rule areas of ``placed`` (a footprint on a board) are not where ``library``
    puts them at the footprint's place, angle and side; None when they are. ``Unproven``: it cannot be told.
    Only outlines are compared: no layers, no fill, no keepout settings."""
    zones = [c for c in _lists(placed) if c.name == "zone"]
    wanted = [c for c in _lists(library) if c.name == "zone"]
    if not zones and not wanted:
        return None
    at, angle, back = _placement(placed)
    expected = []
    for zone in wanted:
        local = [_xy(p) for p in _points_of(zone, ("polygon",))]
        expected.append([raw_geometry.place(at, angle, (x, -y if back else y)) for x, y in local])
    if len(zones) != len(expected):
        return f"the footprint on the board has {len(zones)} zone(s) or rule area(s), the library footprint has {len(expected)}"
    left = list(expected)
    for zone in zones:
        points = [_xy(p) for p in _points_of(zone, ("polygon",))]
        match = next((i for i, other in enumerate(left) if _same(points, other)), None)
        if match is None:
            first = f" (first point at {points[0][0]:g}, {points[0][1]:g} mm)" if points else ""
            return f"a zone or rule area of the footprint{first} does not lie where the library footprint puts it"
        del left[match]
    return None


def _zoned(footprint: Any) -> bool:
    return any(c.name == "zone" for c in _lists(footprint))


def check_board(root: Any, project_dir: Path) -> dict:
    """``{"findings": [...], "not_checked": [...], "checked": n}`` over the footprints of the board tree ``root`` that
    hold a zone or rule area, or whose library footprint holds one. A footprint without a zone whose library cannot be
    read is in neither list: nothing says it should have one."""
    from boardproof.schematic_import import Resolver

    resolver = Resolver(project_dir, None)
    libraries: dict[str, Any] = {}
    findings: list[dict] = []
    not_checked: list[dict] = []
    checked = 0
    for node in _lists(root):
        if node.name != "footprint":
            continue
        name = str(node.values[0]) if node.values else ""
        row = {"reference": raw_geometry.reference_of(node), "footprint": name}
        if name not in libraries:
            try:
                file, _, reason = resolver.resolve(name)
                libraries[name] = reason if file is None else write_layer.load(file)
            except Exception as exc:  # noqa: BLE001 - a library that cannot be read is "not checked", never clean
                libraries[name] = f"the library footprint cannot be read: {type(exc).__name__}: {exc}"
        library = libraries[name]
        if isinstance(library, str):
            if _zoned(node):
                not_checked.append({**row, "reason": f"not checked: {library}"})
            continue
        if not _zoned(node) and not _zoned(library):
            continue
        try:
            problem = zone_problem(node, library)
        except Exception as exc:  # noqa: BLE001
            not_checked.append({**row, "reason": f"not checked: {exc}"})
            continue
        checked += 1
        if problem:
            findings.append({**row, "reason": problem})
    return {"findings": findings, "not_checked": not_checked, "checked": checked}
