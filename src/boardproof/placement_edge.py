"""The placement checks' conflicts: the pair rules of ``placement_conflicts`` and the edge rules here (issues 838, 893).

The edge rows (``edge_clearance``, ``off_board``, ``edge_connector_placement``) measure each footprint's courtyard and pad
boxes against the area ``copper_edge`` reads from the raw Edge.Cuts. With no area that can be relied on, they are dropped
and the caller is told why. The connector rule guesses from the reference letter, so its row has severity info: a hint.

Not measured: a footprint with neither courtyard nor pads; the footprint is compared as its courtyard and pad boxes,
not its outlines, so a cut-out under a part counts as the edge; arcs are polylines up to 0.5 um inside.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from kicad_tools.optim.edge_placement import _is_connector
from kicad_tools.placement import DesignRules
from kicad_tools.placement.conflict import Conflict, ConflictSeverity, ConflictType
from kicad_tools.placement.conflict import Point as ConflictPoint
from shapely import LineString, box
from shapely.ops import unary_union

from boardproof import copper_edge, placement_conflicts, raw_geometry, silk_overlap

EDGE_TYPES = (ConflictType.EDGE_CLEARANCE, ConflictType.OFF_BOARD, ConflictType.EDGE_CONNECTOR_PLACEMENT)


def _board_area(root: Any) -> Any:
    """``copper_edge``'s area of the board in page coordinates; ValueError where it cannot be relied on."""
    area = copper_edge._board_area(root)
    # A crossing, a branch or a doubled line still bounds faces, but KiCad calls such an outline invalid
    lines = silk_overlap._edge_lines(raw_geometry.read_board_outline(root))
    union = unary_union(lines)
    ends: dict = {}
    for part in getattr(union, "geoms", [union]):
        for point in (part.coords[0], part.coords[-1]):
            ends[point] = ends.get(point, 0) + 1
    if sum(line.length for line in lines) - union.length > 1e-6 or any(n != 2 for n in ends.values()):
        raise ValueError("the Edge.Cuts outline crosses, branches or lies on itself")
    return area


def _edge_rows(components: list, area: Any, rules: DesignRules) -> list[Conflict]:
    rows: list[Conflict] = []
    slack = area.buffer(copper_edge._SLACK)
    outer = unary_union([LineString(face.exterior.coords) for face in getattr(area, "geoms", [area])])
    for comp in components:
        if not (cy := comp.courtyard):
            continue
        shape = box(cy.min_x, cy.min_y, cy.max_x, cy.max_y)
        common = {"component1": comp.reference, "component1_id": comp.physical_id, "component2": "board_outline",
                  "location": cy.center}
        if not slack.covers(shape):
            fully = shape.intersection(area).area <= 1e-9
            pads = comp.pads_bbox
            on_board = pads is not None and slack.covers(box(pads.min_x, pads.min_y, pads.max_x, pads.max_y))
            if not fully and on_board:
                severity, text = ConflictSeverity.WARNING, "courtyard overhangs the board edge but all pads are on the board"
            else:
                severity, text = ConflictSeverity.ERROR, f"courtyard {'fully' if fully else 'partially'} outside the board"
            rows.append(Conflict(type=ConflictType.OFF_BOARD, severity=severity, message=text, **common))
            continue
        gap = shape.distance(area.boundary)
        if gap < rules.min_edge_clearance - 1e-9:
            rows.append(Conflict(
                type=ConflictType.EDGE_CLEARANCE, severity=ConflictSeverity.WARNING,
                message=f"board edge clearance {gap:.3f}mm (min {rules.min_edge_clearance:.3f}mm)",
                actual_clearance=gap, required_clearance=rules.min_edge_clearance, **common))
        inset = shape.distance(outer)
        if inset > rules.edge_connector_max_inset and _is_connector(comp.reference, comp.footprint):
            x, y = cy.center.x, cy.center.y
            rows.append(Conflict(
                type=ConflictType.EDGE_CONNECTOR_PLACEMENT, severity=ConflictSeverity.INFO,
                message=(f"off-board connector {comp.reference} is {inset:.1f}mm inside the board; it must sit at the "
                         "perimeter with the mating face accessible"),
                actual_clearance=inset, required_clearance=rules.edge_connector_max_inset,
                **{**common, "location": ConflictPoint(x, y)}))
    return rows


def _edge_rules(components: list, area: Any, found: list[Conflict], pending: tuple) -> list[str]:
    """A custom edge rule that is not applied, with a footprint within its distance that has no edge finding."""
    listed = {c.component1 for c in found}
    return [f"footprint {comp.reference}: within {rule.min_mm:g} mm of the board edge, where the custom rule {rule.name!r} "
            "(edge_clearance) may apply"
            for rule in pending if rule.kind == "edge_clearance" and rule.min_mm is not None
            for comp in components if comp.courtyard and comp.reference not in listed
            and box(comp.courtyard.min_x, comp.courtyard.min_y, comp.courtyard.max_x,
                    comp.courtyard.max_y).distance(area.boundary) < rule.min_mm - 1e-9]


def conflicts(root: Any, rules: DesignRules, origin: tuple[float, float], *, distances: Any = None,
              name_of: Callable[[Any, str], str] = lambda _node, ref: ref,
              ) -> tuple[list[Conflict], str | None, list[str]]:
    """``(conflicts, edge_doubt, unread)`` of the raw tree ``root``; locations are page minus ``origin``. ``edge_doubt``:
    why the edge rules were not checked (None when they were; without a check no edge row is returned). ``unread``: what
    the pair rules could not prove."""
    feet, unread = placement_conflicts.read(root, rules.courtyard_margin, name_of)
    distances = distances or placement_conflicts.Distances(rules.min_pad_clearance, 0.25)
    rows, more = placement_conflicts.conflicts(feet, rules, distances)
    doubt = None
    try:
        area = _board_area(root)
        edge = [SimpleNamespace(reference=f.name, physical_id="", footprint=f.geo.lib_id, courtyard=f.edge_box,
                                pads_bbox=f.pads_box) for f in feet]
        rows += (found := _edge_rows(edge, area, rules))
        more += _edge_rules(edge, area, found, distances.pending)
    except Exception as exc:  # noqa: BLE001 - unknown means not checked
        doubt = str(exc) or type(exc).__name__
    for row in rows:
        row.location = ConflictPoint(row.location.x - origin[0], row.location.y - origin[1])
    rows.sort(key=lambda c: (c.severity.value, c.location.x, c.location.y))
    return rows, doubt, unread + more
