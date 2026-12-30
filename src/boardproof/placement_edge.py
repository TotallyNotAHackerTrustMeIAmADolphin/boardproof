"""The edge rules of the placement checks, judged against the board's real area (issue 838).

``kicad_tools``' placement analyzer compares footprints with one bounding box and says nothing when it has none.
Its other rows are used as they are. Its edge rows (``edge_clearance``, ``off_board``, ``edge_connector_placement``)
stay where the board is exactly that box. On every other outline they are replaced: the same courtyard and pad boxes
of each footprint, measured against the area ``copper_edge`` reads from the raw Edge.Cuts. With no area that can be
relied on, they are dropped and the caller is told why.

Not measured: a footprint with neither courtyard nor pads; the footprint is compared as its courtyard and pad boxes,
not its outlines, so a cut-out under a part counts as the edge; arcs are polylines up to 0.5 um inside.
"""

from __future__ import annotations

from typing import Any

from kicad_tools.optim.edge_placement import _is_connector
from kicad_tools.placement import DesignRules, PlacementAnalyzer
from kicad_tools.placement.conflict import Conflict, ConflictSeverity, ConflictType
from kicad_tools.placement.conflict import Point as ConflictPoint
from shapely import LineString, box
from shapely.affinity import translate
from shapely.ops import unary_union

from boardproof import copper_edge, raw_geometry, silk_overlap

EDGE_TYPES = (ConflictType.EDGE_CLEARANCE, ConflictType.OFF_BOARD, ConflictType.EDGE_CONNECTOR_PLACEMENT)


def _board_area(root: Any) -> Any:
    """``copper_edge``'s area of the board in page coordinates; ValueError where it cannot be relied on."""
    holders = [root, *(n for n in root.children if not n.is_atom and n.name == "footprint")]
    for node in (c for h in holders for c in h.children if not c.is_atom):
        if (node.name in ("gr_rect", "fp_rect") and raw_geometry._on_edge_cuts(node)
                and any(not c.is_atom and c.name == "radius" for c in node.children)):
            raise ValueError(f"an Edge.Cuts {node.name} with a corner radius is not read")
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


def _is_the_library_box(area: Any, edge: Any) -> bool:
    if edge is None:
        return False
    rect = box(edge.min_x, edge.min_y, edge.max_x, edge.max_y)
    return area.symmetric_difference(rect).area < 1e-6 and max(
        abs(a - b) for a, b in zip(area.bounds, rect.bounds, strict=True)) < 1e-6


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
                type=ConflictType.EDGE_CONNECTOR_PLACEMENT, severity=ConflictSeverity.WARNING,
                message=(f"off-board connector {comp.reference} is {inset:.1f}mm inside the board; it must sit at the "
                         "perimeter with the mating face accessible"),
                actual_clearance=inset, required_clearance=rules.edge_connector_max_inset,
                **{**common, "location": ConflictPoint(x, y)}))
    return rows


def conflicts(board: Any, rules: DesignRules) -> tuple[list[Conflict], str | None]:
    """The analyzer's conflicts of the loaded ``board`` with the edge rows judged here, and why the edge rules were
    not checked (None when they were). Without a check no edge row is returned."""
    analyzer = PlacementAnalyzer()
    analyzer._load_pcb_from_instance(board, rules.courtyard_margin)
    found = analyzer._find_conflicts_internal(rules)
    others = [c for c in found if c.type not in EDGE_TYPES]
    try:
        ox, oy = board.board_origin
        area = translate(_board_area(board._sexp), -ox, -oy)  # the frame the analyzer's footprints are in
        if _is_the_library_box(area, analyzer.get_board_edge()):
            return found, None
        rows = others + _edge_rows(analyzer.get_components(), area, rules)
    except Exception as exc:  # noqa: BLE001 - unknown means not checked
        return others, str(exc) or type(exc).__name__
    rows.sort(key=lambda c: (c.severity.value, c.location.x, c.location.y))
    return rows, None
