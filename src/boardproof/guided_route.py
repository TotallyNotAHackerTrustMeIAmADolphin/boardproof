"""propose_guided_route / confirm_guided_route: steerable A* single-net router (GitHub issue 489).

Routes one or more nets sequentially on a 45-degree grid anchored at each net's start pad centre,
with optional waypoints, allowed layers, track width, and start direction.

Differences from the reference script (research 484):
- All pad positions, copper shapes, foreign zones, keepouts and the board edge are read from raw
  S-expression tokens (CLAUDE.md hard rule 2).
- Clearances come from the project's own ``.kicad_pro`` and ``.kicad_dru`` via
  ``changed_copper.PairClearances`` (issue 480); never hard-coded per-class values.
- Foreign zones (stored fills), keepout zones (``tracks not_allowed`` / ``vias not_allowed``) and
  the Edge.Cuts outline (including cutouts) are obstacles.
- Output goes through the ``add_traces`` write path (``board.add_trace`` / ``board.add_via`` +
  ``write_layer.save_pcb``) inside a ``checkpoint.build_revision`` new revision, never a ``pcbnew``
  save and never an in-place overwrite.
- An unreachable net is listed in ``no_path`` with its ``blocking_window`` and is never partly
  written.

A clean proposal or confirm result is NOT "routed" or "done": only a ``verify_board`` PASS counts
(CLAUDE.md hard rule 3).
"""

from __future__ import annotations

import heapq
import json
import math
import tempfile
import time
from pathlib import Path
from typing import Any

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union
from shapely.prepared import prep

from boardproof import placement_anchor, track_lock
from boardproof import (
    board_rules,
    changed_copper,
    checkpoint,
    copper_edge,
    drc_compare,
    net_groups,
    raw_geometry,
    spec_check,
    track_edit as te,
    write_layer,
)
from boardproof.dangling_copper import _drc

DEFAULT_GRID_MM = 0.1
MAX_GRID_MM = 2.0
DEFAULT_BEND_COST = 0.5
DEFAULT_VIA_COST = 5.0
DEFAULT_MAX_NODES = 100_000
MAX_MAX_NODES = 500_000
_COORD_TOL_MM = 1e-5
_BLOCK_PAD_MM = 2.0

_DIRECTIONS: tuple[tuple[int, int], ...] = (
    (1, 0),
    (1, 1),
    (0, 1),
    (-1, 1),
    (-1, 0),
    (-1, -1),
    (0, -1),
    (1, -1),
)
_DIR_NAMES: dict[str, tuple[int, int]] = {
    "E": (1, 0),
    "NE": (1, -1),
    "N": (0, -1),
    "NW": (-1, -1),
    "W": (-1, 0),
    "SW": (-1, 1),
    "S": (0, 1),
    "SE": (1, 1),
}

_PENDING = checkpoint.Pending(clock=time.time)
_DRIFT = "the board or its project/rule files changed since propose_guided_route; re-run propose_guided_route"
_NOT_ROUTED_NOTE = (
    "This is not a routing or done claim: only a verify_board PASS on the new revision may be reported as routed or done."
)
_KICAD_HOLE_TO_HOLE_MM = 0.25  # what KiCad applies when the project states no min_hole_to_hole
_HOLE_MARGIN_MM = 0.001  # covers the chord error of a buffered circle
# Findings about a footprint and its library: no footprint changes here (_verify_written), and many boards have KiCad's limit of them.
_UNCHANGED_BY_COPPER = ("lib_footprint_issues", "lib_footprint_mismatch")
# Checks of a footprint alone, which new copper cannot change. Every other check KiCad lists as ignored is judged as a warning.
_FOOTPRINT_CHECKS = frozenset({"missing_courtyard", "footprint_filters_mismatch", "footprint_type_mismatch", *_UNCHANGED_BY_COPPER})
# Findings of silk and text that no track or via takes part in, so a list of them at KiCad's limit hides nothing new.
# silk_over_copper is judged: a via with a mask opening can cause one.
_TEXT_ONLY = ("silk_edge_clearance", "text_height", "text_thickness", "mirrored_text_on_front_layer", "nonmirrored_text_on_back_layer")
_ROUTE_KEYS = frozenset({"net", "start", "end", "waypoints", "layers", "width_mm", "start_direction"})


def _valid_positive(value: Any, *, high: float | None = None) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    f = float(value)
    return math.isfinite(f) and f > 0.0 and (high is None or f <= high)


def _valid_nonneg(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    f = float(value)
    return math.isfinite(f) and f >= 0.0


def _parse_direction(raw: Any) -> tuple[int, int] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        key = raw.strip().upper()
        if key not in _DIR_NAMES:
            raise ValueError(f"start_direction {raw!r} must be one of {sorted(_DIR_NAMES)} or a [dx, dy] pair")
        return _DIR_NAMES[key]
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        dx, dy = raw
        if not (isinstance(dx, (int, float)) and not isinstance(dx, bool) and isinstance(dy, (int, float)) and not isinstance(dy, bool)):
            raise ValueError("start_direction [dx, dy] entries must be numbers")
        if not (math.isfinite(dx) and math.isfinite(dy)) or (dx == 0 and dy == 0):
            raise ValueError("start_direction [dx, dy] must be a finite non-zero vector")
        angle = math.atan2(float(dy), float(dx))  # screen axes (+y is down), snapped to the nearest 45 degrees
        idx = int(round(angle / (math.pi / 4.0))) % 8
        cos_v = math.cos(idx * math.pi / 4.0)
        sin_v = math.sin(idx * math.pi / 4.0)
        return (int(round(cos_v)), int(round(sin_v)))
    raise ValueError("start_direction must be a compass name or a [dx, dy] pair")


def _parse_ref_pad(spec: Any, field: str) -> tuple[str, str]:
    if not isinstance(spec, str) or "." not in spec:
        raise ValueError(f"{field} must be in REF.PAD form, got {spec!r}")
    ref, pad = spec.split(".", 1)
    ref, pad = ref.strip(), pad.strip()
    if not ref or not pad:
        raise ValueError(f"{field} must be in REF.PAD form, got {spec!r}")
    return ref, pad


def _read_pads(root: Any, board_layers: list[str]) -> dict[tuple[str, str], dict[str, Any]]:
    """Map (REF, PAD) -> {net, at, layers, copper, uuid} from raw S-expression tokens."""
    table = raw_geometry.net_table(root)
    copper = raw_geometry.board_copper_layers(root)
    pads: dict[tuple[str, str], dict[str, Any]] = {}
    for fp in root.children:
        if fp.is_atom or fp.name != "footprint":
            continue
        ref = raw_geometry.reference_of(fp)
        if not ref:
            continue
        x, y, angle = raw_geometry.at_of(fp, f"footprint {ref}")
        for node in fp.children:
            if node.is_atom or node.name != "pad" or not node.values:
                continue
            pad = raw_geometry.read_pad(node, (x, y), angle, f"footprint {ref}", copper).whole()
            net = raw_geometry.net_name(node, table)
            layers: list[str] = []
            copper_by_layer: dict[str, Any] = {}
            if pad.carries_copper:
                for layer in board_layers:
                    try:
                        entries = (pad.copper_on(layer),)
                    except raw_geometry.RawGeometryError:
                        if not pad.may_be_on(layer):
                            continue
                        entries = pad.copper
                    layers.append(layer)
                    try:
                        core, radius = changed_copper._pad_shape(pad, *entries)
                    except (raw_geometry.RawGeometryError, raw_geometry.UnmeasuredCopper) as exc:
                        raise checkpoint.Failed(
                            "incomplete", f"pad {ref}.{pad.number} copper on {layer} cannot be measured safely: {exc}"
                        ) from exc
                    copper_by_layer[layer] = core.buffer(radius) if radius > 0 else core
            key = (ref, str(pad.number))
            if key in pads:
                pads[key]["nets"].add(net)
                pads[key]["ambiguous"] = True  # which pad is meant cannot be told; refused only when a route names it
                continue
            pads[key] = {
                "ambiguous": False,
                "ref_pad": f"{ref}.{pad.number}",
                "net": net,
                "nets": {net},
                "at": (float(pad.at_mm[0]), float(pad.at_mm[1])),
                "layers": layers,
                "copper": copper_by_layer,
                "uuid": pad.uuid,
            }
    return pads


def _read_keepouts(root: Any, board_layers: list[str]) -> list[dict[str, Any]]:
    """Read keepout zones (rule areas) from top-level and footprint-nested raw ``(zone ...)`` nodes.

    Fails closed (``checkpoint.Failed("incomplete", ...)``) on any restricting keepout whose layers,
    polygon, or vertices cannot be parsed safely.
    """
    keepouts: list[dict[str, Any]] = []
    zone_nodes: list[Any] = [z for z in root.children if not z.is_atom and z.name == "zone"]
    for fp in root.children:
        if not fp.is_atom and fp.name == "footprint":
            zone_nodes.extend(z for z in fp.children if not z.is_atom and z.name == "zone")
    for node in zone_nodes:
        ko = raw_geometry.child(node, "keepout")
        if ko is None:
            continue
        tracks_node = raw_geometry.child(ko, "tracks")
        vias_node = raw_geometry.child(ko, "vias")
        no_tracks = tracks_node is not None and tracks_node.values and str(tracks_node.values[0]) == "not_allowed"
        no_vias = vias_node is not None and vias_node.values and str(vias_node.values[0]) == "not_allowed"
        if not no_tracks and not no_vias:
            continue
        ko_id = raw_geometry.direct_uuid(node) or "(no uuid)"
        stated = [
            str(v)
            for tag in ("layer", "layers")
            for found in [raw_geometry.child(node, tag)]
            if found is not None
            for v in found.values
        ]
        try:
            ko_layers = list(raw_geometry.zone_copper_layers(stated, board_layers))
        except raw_geometry.RawGeometryError as exc:
            raise checkpoint.Failed("incomplete", f"keepout zone {ko_id} has unreadable layers {stated}: {exc}") from exc
        if not ko_layers:
            raise checkpoint.Failed("incomplete", f"keepout zone {ko_id} resolves to no copper layers from {stated}")
        outlines = [c for c in node.children if not c.is_atom and c.name == "polygon"]
        if not outlines:
            raise checkpoint.Failed("incomplete", f"keepout zone {ko_id} has no (polygon ...) token")
        shapes = []
        for poly_node in outlines:  # KiCad enforces every outline, not only the first
            pts_node = raw_geometry.child(poly_node, "pts")
            if pts_node is None:
                raise checkpoint.Failed("incomplete", f"keepout zone {ko_id} has no (pts ...) token")
            if any(not p.is_atom and p.name == "arc" for p in pts_node.children):
                raise checkpoint.Failed("incomplete", f"keepout zone {ko_id} contains an unsupported (arc ...) vertex")
            ring = [
                (raw_geometry.num(p.values[0], "keepout x"), raw_geometry.num(p.values[1], "keepout y"))
                for p in pts_node.children
                if not p.is_atom and p.name == "xy"
            ]
            if len(ring) < 3:
                raise checkpoint.Failed("incomplete", f"keepout zone {ko_id} polygon has fewer than 3 vertices ({len(ring)})")
            shape = Polygon(ring).buffer(0)
            if shape.is_empty:
                raise checkpoint.Failed("incomplete", f"keepout zone {ko_id} polygon encloses no area")
            shapes.append(shape)
        poly = unary_union(shapes)
        keepouts.append({
            "layers": ko_layers,
            "polygon": poly,
            "no_tracks": no_tracks,
            "no_vias": no_vias,
        })
    return keepouts


def _read_board_edge(root: Any) -> Any:
    return copper_edge._board_area(root)


def _octile(a: tuple[float, float], b: tuple[float, float]) -> float:
    dx = abs(a[0] - b[0])
    dy = abs(a[1] - b[1])
    return max(dx, dy) + (math.sqrt(2.0) - 1.0) * min(dx, dy)


def _blocking_window(closest: tuple[float, float], target: tuple[float, float], grid_mm: float) -> dict[str, float]:
    pad = max(_BLOCK_PAD_MM, 5.0 * grid_mm)
    return {
        "min_x": round(min(closest[0], target[0]) - pad, 4),
        "min_y": round(min(closest[1], target[1]) - pad, 4),
        "max_x": round(max(closest[0], target[0]) + pad, 4),
        "max_y": round(max(closest[1], target[1]) + pad, 4),
    }


def _simplify_path(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge consecutive collinear same-layer, same-width, same-net segments into one segment."""
    if not segments:
        return []
    out: list[dict[str, Any]] = [dict(segments[0])]
    for seg in segments[1:]:
        prev = out[-1]
        if (
            prev["layer"] == seg["layer"]
            and prev["net"] == seg["net"]
            and abs(prev["width_mm"] - seg["width_mm"]) < 1e-9
            and math.hypot(prev["end"][0] - seg["start"][0], prev["end"][1] - seg["start"][1]) < 1e-7
        ):
            dx1, dy1 = prev["end"][0] - prev["start"][0], prev["end"][1] - prev["start"][1]
            dx2, dy2 = seg["end"][0] - seg["start"][0], seg["end"][1] - seg["start"][1]
            l1, l2 = math.hypot(dx1, dy1), math.hypot(dx2, dy2)
            if l1 > 1e-9 and l2 > 1e-9:
                cross = abs(dx1 * dy2 - dy1 * dx2) / (l1 * l2)
                dot = (dx1 * dx2 + dy1 * dy2) / (l1 * l2)
                if cross < 1e-6 and dot > 0.0:
                    prev["end"] = seg["end"]
                    continue
        out.append(dict(seg))
    return out


class _LayerObstacles:
    """Pre-buffered obstacle geometries and valid board area for one route net."""

    def __init__(
        self,
        net: str,
        layers: list[str],
        width_mm: float,
        via_size_mm: float,
        edge_clearance: float,
        board_area: Any,
        items: dict[str, changed_copper._Item],
        keepouts: list[dict[str, Any]],
        clearances: changed_copper.PairClearances,
        extra_segments: list[dict[str, Any]],
        extra_vias: list[dict[str, Any]],
        *,
        board_layers: list[str] | None = None,
        via_drill_mm: float = 0.0,
        hole_to_hole_mm: float = 0.0,
    ) -> None:
        self.net = net
        self.layers = layers
        self.board_layers = list(board_layers) if board_layers is not None else list(layers)
        self.half_w = width_mm / 2.0
        self.via_r = via_size_mm / 2.0
        self.via_spacing = via_drill_mm + hole_to_hole_mm + _HOLE_MARGIN_MM  # between two vias of the path being searched
        probe_track = changed_copper._Item("", "track", net)
        probe_via = changed_copper._Item("", "via", net)

        track_obs: dict[str, list[Any]] = {layer: [] for layer in layers}
        # Through-vias span all copper layers of the board, so check every board layer (not only allowed_layers).
        via_obs: dict[str, list[Any]] = {layer: [] for layer in self.board_layers}

        def req(probe: changed_copper._Item, other: changed_copper._Item, hole: bool) -> float:
            found = clearances.candidates(probe, other, hole)
            if found is None:
                raise checkpoint.Failed("incomplete", f"clearance unresolved for net {net!r} against net {other.net!r}")
            cands, _ruled = found
            return max(v for v, _src in cands)

        def _zone_clearance(item: changed_copper._Item) -> float:
            if item.kind != "zone" or item.node is None:
                return 0.0
            # KiCad's ZONE_SETTINGS defaults when omitted (verified against kicad-cli DRC in test_foreign_filled_zone_is_obstacle):
            # zone clearance 0.5 mm, min_thickness 0.25 mm (half stroke 0.125 mm outside filled_polygon centreline).
            cp = raw_geometry.child(item.node, "connect_pads")
            cl = raw_geometry.child(cp, "clearance") if cp is not None else None
            zc = raw_geometry.num(cl.values[0], "zone clearance") if (cl is not None and cl.values) else 0.5
            mt = raw_geometry.child(item.node, "min_thickness")
            half_stroke = (raw_geometry.num(mt.values[0], "zone min_thickness") / 2.0) if (mt is not None and mt.values) else 0.125
            return zc + half_stroke

        for item in items.values():
            if item.net == net:
                continue
            zc = _zone_clearance(item)
            c_track = max(req(probe_track, item, False), zc)
            c_via = max(req(probe_via, item, False), zc)
            for layer, core, radius in item.shapes:
                if layer in track_obs:
                    t_buf = radius + self.half_w + c_track
                    track_obs[layer].append(core.buffer(t_buf) if t_buf > 0 else core)
                if layer in via_obs:
                    v_buf = radius + self.via_r + c_via
                    via_obs[layer].append(core.buffer(v_buf) if v_buf > 0 else core)
            for h_layers, core, radius in item.holes:
                h_track = req(probe_track, item, True)
                h_via = req(probe_via, item, True)
                t_targets = layers if h_layers is None else [la for la in h_layers if la in track_obs]
                v_targets = self.board_layers if h_layers is None else [la for la in h_layers if la in via_obs]
                for layer in t_targets:
                    t_buf = radius + self.half_w + h_track
                    track_obs[layer].append(core.buffer(t_buf) if t_buf > 0 else core)
                for layer in v_targets:
                    v_buf = radius + self.via_r + h_via
                    via_obs[layer].append(core.buffer(v_buf) if v_buf > 0 else core)

        # Segments and vias already placed by earlier nets in the same batch call.
        for seg in extra_segments:
            if seg["net"] == net:
                continue
            other = changed_copper._Item("", "track", seg["net"])
            c_track = req(probe_track, other, False)
            c_via = req(probe_via, other, False)
            line = LineString([seg["start"], seg["end"]])
            r = seg["width_mm"] / 2.0
            if seg["layer"] in track_obs:
                track_obs[seg["layer"]].append(line.buffer(r + self.half_w + c_track))
            if seg["layer"] in via_obs:
                via_obs[seg["layer"]].append(line.buffer(r + self.via_r + c_via))
        for via in extra_vias:
            if via["net"] == net:
                continue
            other = changed_copper._Item("", "via", via["net"])
            c_track = req(probe_track, other, False)
            c_via = req(probe_via, other, False)
            h_track = req(probe_track, other, True)
            h_via = req(probe_via, other, True)
            pt = Point(via["x"], via["y"])
            r = via["size_mm"] / 2.0
            hr = via["drill_mm"] / 2.0
            span = self.board_layers  # through-vias span all board layers
            for layer in span:
                if layer in track_obs:
                    track_obs[layer].append(pt.buffer(max(r + c_track, hr + h_track) + self.half_w))
                if layer in via_obs:
                    via_obs[layer].append(pt.buffer(max(r + c_via, hr + h_via) + self.via_r))

        # Drill to drill: KiCad checks it whatever the net, and only warns, so a via keeps its distance from every hole,
        # those of its own net too.
        gap = via_drill_mm / 2.0 + hole_to_hole_mm + _HOLE_MARGIN_MM
        first = self.board_layers[0]  # via_ok asks every board layer, so one layer holds these
        for item in items.values():
            via_obs[first].extend(core.buffer(radius + gap) for _on, core, radius in item.holes)
        via_obs[first].extend(Point(v["x"], v["y"]).buffer(v["drill_mm"] / 2.0 + gap) for v in extra_vias)

        for ko in keepouts:
            poly = ko["polygon"]
            for layer in ko["layers"]:
                if ko["no_tracks"] and layer in track_obs:
                    track_obs[layer].append(poly.buffer(self.half_w))
                if ko["no_vias"] and layer in via_obs:
                    via_obs[layer].append(poly.buffer(self.via_r))

        # Shrink valid board area by copper half-width + edge clearance (conservative against Edge.Cuts and cutouts).
        track_valid = board_area.buffer(-(self.half_w + edge_clearance))
        via_valid = board_area.buffer(-(self.via_r + edge_clearance))
        self._track_valid = None if track_valid.is_empty else prep(track_valid)
        self._via_valid = None if via_valid.is_empty else prep(via_valid)
        self._track_obs = {
            layer: (None if not geoms else prep(unary_union(geoms)))
            for layer, geoms in track_obs.items()
        }
        self._via_obs = {
            layer: (None if not geoms else prep(unary_union(geoms)))
            for layer, geoms in via_obs.items()
        }

    def track_point_ok(self, p: tuple[float, float], layer: str) -> bool:
        if self._track_valid is None:
            return False
        pt = Point(p)
        if not self._track_valid.contains(pt):
            return False
        obs = self._track_obs.get(layer)
        return obs is None or not obs.intersects(pt)

    def track_seg_ok(self, a: tuple[float, float], b: tuple[float, float], layer: str) -> bool:
        if self._track_valid is None:
            return False
        line = LineString([a, b])
        if not self._track_valid.contains(line):
            return False
        obs = self._track_obs.get(layer)
        return obs is None or not obs.intersects(line)

    def via_ok(self, p: tuple[float, float], _layer_a: str, _layer_b: str) -> bool:
        if self._via_valid is None:
            return False
        pt = Point(p)
        if not self._via_valid.contains(pt):
            return False
        for layer in self.board_layers:
            obs = self._via_obs.get(layer)
            if obs is not None and obs.intersects(pt):
                return False
        return True


def _route_leg(
    origin: tuple[float, float],
    start_world: tuple[float, float],
    start_layers: list[str],
    target_world: tuple[float, float],
    target_layers: list[str],
    target_copper: dict[str, Any] | None,
    allowed_layers: list[str],
    obstacles: _LayerObstacles,
    grid_mm: float,
    bend_cost: float,
    via_cost: float,
    max_nodes: int,
    start_direction: tuple[int, int] | None = None,
    drilled: tuple[tuple[float, float], ...] = (),
) -> tuple[list[tuple[tuple[float, float], str]], dict[str, Any] | None]:
    """A* on a 45-degree grid anchored at ``origin``.

    Returns ``(path, None)`` where ``path`` is a list of ``((x, y), layer)`` vertices from start to
    target, or ``([], failure_info)`` with ``blocking_window`` when no path is found.
    """
    ox, oy = origin
    layer_idx = {name: i for i, name in enumerate(allowed_layers)}
    valid_starts = [la for la in start_layers if la in layer_idx and obstacles.track_point_ok(start_world, la)]
    valid_targets = [la for la in target_layers if la in layer_idx]
    if not valid_starts:
        return [], {
            "reason": "start point is blocked by obstacles, keepout or board edge",
            "blocking_window": _blocking_window(start_world, target_world, grid_mm),
            "closest_mm": round(math.hypot(start_world[0] - target_world[0], start_world[1] - target_world[1]), 4),
            "explored_nodes": 0,
        }
    if not valid_targets:
        return [], {
            "reason": "target pad has no layer in allowed layers",
            "blocking_window": _blocking_window(target_world, target_world, grid_mm),
            "closest_mm": round(math.hypot(start_world[0] - target_world[0], start_world[1] - target_world[1]), 4),
            "explored_nodes": 0,
        }
    if not any(obstacles.track_point_ok(target_world, la) for la in valid_targets):
        return [], {
            "reason": "target point is blocked by obstacles, keepout or board edge",
            "blocking_window": _blocking_window(target_world, target_world, grid_mm),
            "closest_mm": round(math.hypot(start_world[0] - target_world[0], start_world[1] - target_world[1]), 4),
            "explored_nodes": 0,
        }

    # Direct shortcut if start and target share a layer and are clear along a straight line?
    # Keep A* authoritative when start_direction is requested; otherwise still run grid search.
    sx_i = int(round((start_world[0] - ox) / grid_mm))
    sy_i = int(round((start_world[1] - oy) / grid_mm))

    def to_world(ix: int, iy: int) -> tuple[float, float]:
        return (round(ox + ix * grid_mm, 6), round(oy + iy * grid_mm, 6))

    target_set = set(valid_targets)
    snap_radius = max(grid_mm * 1.5, 0.15)
    target_poly = {la: prep(target_copper[la]) for la in valid_targets if target_copper and la in target_copper}

    def can_snap(pt: tuple[float, float], layer: str) -> bool:
        if layer not in target_set:
            return False
        d = math.hypot(pt[0] - target_world[0], pt[1] - target_world[1])
        inside = layer in target_poly and target_poly[layer].contains(Point(pt))
        if d <= snap_radius or inside:
            if d < 1e-7:
                return True
            return obstacles.track_seg_ok(pt, target_world, layer)
        return False

    # State: (ix, iy, l_idx, dir_idx) where dir_idx = -1 means no prior direction (start state)
    open_heap: list[tuple[float, float, int, int, int, int, int]] = []
    g_score: dict[tuple[int, int, int, int], float] = {}
    came_from: dict[tuple[int, int, int, int], tuple[int, int, int, int]] = {}
    vias_to: dict[tuple[int, int, int, int], tuple[tuple[float, float], ...]] = {}  # the vias of the best path to a state
    pt_ok_cache: dict[tuple[int, int, int], bool] = {}
    seg_ok_cache: dict[tuple[int, int, int, int, int], bool] = {}
    via_ok_cache: dict[tuple[int, int, int, int], bool] = {}

    def pt_ok(ix: int, iy: int, li: int) -> bool:
        key = (ix, iy, li)
        if key not in pt_ok_cache:
            pt_ok_cache[key] = obstacles.track_point_ok(to_world(ix, iy), allowed_layers[li])
        return pt_ok_cache[key]

    def seg_ok(ix1: int, iy1: int, ix2: int, iy2: int, li: int) -> bool:
        key = (ix1, iy1, ix2, iy2, li)
        if key not in seg_ok_cache:
            seg_ok_cache[key] = obstacles.track_seg_ok(to_world(ix1, iy1), to_world(ix2, iy2), allowed_layers[li])
        return seg_ok_cache[key]

    def via_ok(ix: int, iy: int, li: int, lj: int) -> bool:
        key = (ix, iy, min(li, lj), max(li, lj))
        if key not in via_ok_cache:
            via_ok_cache[key] = obstacles.via_ok(to_world(ix, iy), allowed_layers[li], allowed_layers[lj])
        return via_ok_cache[key]

    counter = 0
    for la in valid_starts:
        li = layer_idx[la]
        st = (sx_i, sy_i, li, -1)
        g_score[st] = 0.0
        vias_to[st] = drilled
        h = _octile(to_world(sx_i, sy_i), target_world)
        heapq.heappush(open_heap, (h, 0.0, counter, sx_i, sy_i, li, -1))
        counter += 1

    closest_pt = start_world
    closest_dist = math.hypot(start_world[0] - target_world[0], start_world[1] - target_world[1])
    expanded = 0
    goal_state: tuple[int, int, int, int] | None = None

    while open_heap and expanded < max_nodes:
        _f, g, _cnt, ix, iy, li, di = heapq.heappop(open_heap)
        state = (ix, iy, li, di)
        if g > g_score.get(state, math.inf) + 1e-12:
            continue
        expanded += 1
        cur_pt = to_world(ix, iy)
        cur_layer = allowed_layers[li]
        dist_t = math.hypot(cur_pt[0] - target_world[0], cur_pt[1] - target_world[1])
        if dist_t < closest_dist:
            closest_dist = dist_t
            closest_pt = cur_pt

        # Goal check: snap cleanly into target pad centre when within reach and unobstructed.
        if (di != -1 or start_direction is None) and can_snap(cur_pt, cur_layer):
            goal_state = state
            break

        # 8 planar 45-degree moves.
        for ndi, (dx, dy) in enumerate(_DIRECTIONS):
            if di == -1 and start_direction is not None and (dx, dy) != start_direction:
                continue
            nx, ny = ix + dx, iy + dy
            if not pt_ok(nx, ny, li):
                continue
            if not seg_ok(ix, iy, nx, ny, li):
                continue
            step = grid_mm * (math.sqrt(2.0) if dx != 0 and dy != 0 else 1.0)
            bend = bend_cost if (di != -1 and ndi != di) else 0.0
            ng = g + step + bend
            nstate = (nx, ny, li, ndi)
            if ng + 1e-12 < g_score.get(nstate, math.inf):
                g_score[nstate] = ng
                came_from[nstate] = state
                vias_to[nstate] = vias_to[state]
                h = _octile(to_world(nx, ny), target_world)
                heapq.heappush(open_heap, (ng + h, ng, counter, nx, ny, li, ndi))
                counter += 1

        # Layer transitions via through-via (only after leaving start pad when start_direction is forced).
        if di != -1 or start_direction is None:
            for lj in range(len(allowed_layers)):
                if lj == li:
                    continue
                if not pt_ok(ix, iy, lj):
                    continue
                if not via_ok(ix, iy, li, lj):
                    continue
                if any(math.dist(cur_pt, via) < obstacles.via_spacing for via in vias_to[state]):
                    continue
                ng = g + via_cost
                nstate = (ix, iy, lj, di)
                if ng + 1e-12 < g_score.get(nstate, math.inf):
                    g_score[nstate] = ng
                    came_from[nstate] = state
                    vias_to[nstate] = (*vias_to[state], cur_pt)
                    h = _octile(cur_pt, target_world)
                    heapq.heappush(open_heap, (ng + h, ng, counter, ix, iy, lj, di))
                    counter += 1

    if goal_state is None:
        why = "node limit reached" if expanded >= max_nodes else "search exhausted"
        return [], {
            "reason": why,
            "blocking_window": _blocking_window(closest_pt, target_world, grid_mm),
            "closest_mm": round(closest_dist, 4),
            "explored_nodes": expanded,
        }

    # Reconstruct path.
    rev: list[tuple[tuple[float, float], str]] = []
    cur: tuple[int, int, int, int] | None = goal_state
    while cur is not None:
        ix, iy, li, _di = cur
        rev.append((to_world(ix, iy), allowed_layers[li]))
        cur = came_from.get(cur)
    rev.reverse()
    if math.hypot(rev[0][0][0] - start_world[0], rev[0][0][1] - start_world[1]) > 1e-7:
        if not obstacles.track_seg_ok(start_world, rev[0][0], rev[0][1]):
            return [], {
                "reason": "off-grid entry segment from start/waypoint is blocked",
                "blocking_window": _blocking_window(start_world, rev[0][0], grid_mm),
                "closest_mm": round(closest_dist, 4),
                "explored_nodes": expanded,
            }
        rev.insert(0, (start_world, rev[0][1]))
    if math.hypot(rev[-1][0][0] - target_world[0], rev[-1][0][1] - target_world[1]) > 1e-7:
        rev.append((target_world, rev[-1][1]))
    return rev, None


def _path_to_copper(
    path: list[tuple[tuple[float, float], str]],
    net: str,
    width_mm: float,
    via_size_mm: float,
    via_drill_mm: float,
    board_layers: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    segments: list[dict[str, Any]] = []
    vias: list[dict[str, Any]] = []
    via_layers = [board_layers[0], board_layers[-1]] if len(board_layers) >= 2 else list(board_layers)
    for (p1, l1), (p2, l2) in zip(path, path[1:], strict=False):
        if l1 != l2:
            vias.append({
                "x": round(p1[0], 6),
                "y": round(p1[1], 6),
                "size_mm": via_size_mm,
                "drill_mm": via_drill_mm,
                "layers": via_layers,
                "net": net,
            })
        elif math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-7:
            segments.append({
                "start": [round(p1[0], 6), round(p1[1], 6)],
                "end": [round(p2[0], 6), round(p2[1], 6)],
                "width_mm": width_mm,
                "layer": l1,
                "net": net,
            })
    return _simplify_path(segments), vias


def _write_plan(src: Path, segments: list[dict[str, Any]], vias: list[dict[str, Any]], out_dir: Path,
                locked: bool = False) -> dict[str, Any]:
    """Copy project files into ``out_dir`` and write segments/vias via the ``add_traces`` write path."""
    from boardproof.toolsets import routing as routing_toolset

    checkpoint.copy_project(src, out_dir, skip_suffixes=(".kicad_net",), max_bytes=te._MAX_COPY_BYTES)
    dst = out_dir / src.name
    board = write_layer.load_pcb(dst)
    ox, oy = board.board_origin
    before_ids = {id(c) for c in board._sexp.children}
    local_traces = [
        {
            "start": [s["start"][0] - ox, s["start"][1] - oy],
            "end": [s["end"][0] - ox, s["end"][1] - oy],
            "width_mm": s["width_mm"],
            "layer": s["layer"],
            "net": s["net"],
        }
        for s in segments
    ]
    local_vias = [
        {
            "x": v["x"] - ox,
            "y": v["y"] - oy,
            "size_mm": v["size_mm"],
            "drill_mm": v["drill_mm"],
            "layers": v["layers"],
            "net": v["net"],
        }
        for v in vias
    ]
    applied = routing_toolset._apply_specs_to_board(board, local_traces, local_vias, **({"locked": True} if locked else {}))
    added_uuids: list[str] = []
    for c in board._sexp.children:
        if id(c) in before_ids or c.is_atom or c.name not in ("segment", "via"):
            continue
        u = raw_geometry.child(c, "uuid")
        if u is None or not u.values or not str(u.values[0]).strip():
            raise checkpoint.NotVerified(
                "CRITICAL: newly added copper node has no uuid token",
                [checkpoint.mismatch(dst.name, c.name, "non-empty uuid", "missing")],
            )
        added_uuids.append(str(u.values[0]))
    write_layer.save_pcb(board, dst)
    return {"pcb": dst, "added_uuids": added_uuids, "duplicates_skipped": applied["duplicates_skipped"]}


def _segment_key(start: Any, end: Any, width: float, layer: str, net: str) -> tuple[Any, ...]:
    ends = sorted((round(float(p[0]), 6), round(float(p[1]), 6)) for p in (start, end))
    return (*ends, round(float(width), 6), layer, net)


def _copper_snapshot(root: Any) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]], list[str]]:
    """Return canonical raw (segments, vias, non_copper_tokens) for exact reload-and-compare verification."""
    table = raw_geometry.net_table(root)
    segs: list[tuple[Any, ...]] = []
    vias: list[tuple[Any, ...]] = []
    others: list[str] = []
    for node in root.children:
        if node.is_atom:
            continue
        if node.name == "segment":
            s = changed_copper._xy(node, "start")
            e = changed_copper._xy(node, "end")
            w = changed_copper._num(node, "width")
            ln = raw_geometry.child(node, "layer")
            layer = str(ln.values[0]) if ln is not None and ln.values else ""
            net = raw_geometry.net_name(node, table)
            u = raw_geometry.child(node, "uuid")
            uid = str(u.values[0]) if u is not None and u.values else ""
            segs.append((round(s[0], 6), round(s[1], 6), round(e[0], 6), round(e[1], 6), round(w, 6), layer, net, uid))
        elif node.name == "via":
            at = changed_copper._xy(node, "at")
            size = changed_copper._num(node, "size")
            drill = changed_copper._num(node, "drill")
            ln = raw_geometry.child(node, "layers")
            layers = tuple(str(v) for v in ln.values) if ln is not None else ()
            net = raw_geometry.net_name(node, table)
            u = raw_geometry.child(node, "uuid")
            uid = str(u.values[0]) if u is not None and u.values else ""
            vias.append((round(at[0], 6), round(at[1], 6), round(size, 6), round(drill, 6), layers, net, uid))
        else:
            others.append(node.to_string())
    return segs, vias, others


def _verify_written(
    pcb: Path,
    segments: list[dict[str, Any]],
    vias: list[dict[str, Any]],
    src_pcb: Path | None = None,
    added: list[str] | None = None,
    locked: bool = False,
) -> list[dict[str, Any]]:
    """Reload raw S-expressions from ``pcb`` and verify exact copper delta, via layers, and unchanged source nodes."""
    root = write_layer.load(pcb)
    after_segs, after_vias, after_others = _copper_snapshot(root)
    mismatches: list[dict[str, Any]] = []

    if src_pcb is not None:
        src_segs, src_vias, src_others = _copper_snapshot(write_layer.load(src_pcb))
        if src_others != after_others:
            mismatches.append(checkpoint.mismatch(pcb.name, "non_copper", "unchanged from source", "modified"))
        rem_segs = list(after_segs)
        for s in src_segs:
            if s in rem_segs:
                rem_segs.remove(s)
            else:
                mismatches.append(checkpoint.mismatch(pcb.name, "existing_segment", s, "missing or altered"))
        rem_vias = list(after_vias)
        for v in src_vias:
            if v in rem_vias:
                rem_vias.remove(v)
            else:
                mismatches.append(checkpoint.mismatch(pcb.name, "existing_via", v, "missing or altered"))
        new_segs = rem_segs
        new_vias = rem_vias
    else:
        new_segs = after_segs
        new_vias = after_vias

    if src_pcb is not None and len(new_segs) != len(segments):
        mismatches.append(checkpoint.mismatch(pcb.name, "segment_count", len(segments), len(new_segs)))
    if src_pcb is not None and len(new_vias) != len(vias):
        mismatches.append(checkpoint.mismatch(pcb.name, "via_count", len(vias), len(new_vias)))

    for seg in segments:
        sx, sy = seg["start"]
        ex, ey = seg["end"]
        hit = next(
            (
                i
                for i, (fsx, fsy, fex, fey, w, layer, net, uid) in enumerate(new_segs)
                if uid
                and net == seg["net"]
                and layer == seg["layer"]
                and abs(w - seg["width_mm"]) <= _COORD_TOL_MM
                and (
                    (math.hypot(fsx - sx, fsy - sy) <= _COORD_TOL_MM and math.hypot(fex - ex, fey - ey) <= _COORD_TOL_MM)
                    or (math.hypot(fsx - ex, fsy - ey) <= _COORD_TOL_MM and math.hypot(fex - sx, fey - sy) <= _COORD_TOL_MM)
                )
            ),
            None,
        )
        if hit is None:
            mismatches.append(checkpoint.mismatch(pcb.name, "segment", seg, "not found in reloaded board"))
        elif src_pcb is not None:
            new_segs.pop(hit)

    for via in vias:
        vx, vy = via["x"], via["y"]
        exp_layers = tuple(via["layers"])
        hit = next(
            (
                i
                for i, (ax, ay, size, drill, vlayers, net, uid) in enumerate(new_vias)
                if uid
                and net == via["net"]
                and vlayers == exp_layers
                and math.hypot(ax - vx, ay - vy) <= _COORD_TOL_MM
                and abs(size - via["size_mm"]) <= _COORD_TOL_MM
                and abs(drill - via["drill_mm"]) <= _COORD_TOL_MM
            ),
            None,
        )
        if hit is None:
            mismatches.append(checkpoint.mismatch(pcb.name, "via", via, "not found in reloaded board"))
        elif src_pcb is not None:
            new_vias.pop(hit)

    if added is not None:
        for node in track_lock.items(write_layer.load(pcb)):
            if raw_geometry.direct_uuid(node) in added and placement_anchor.is_locked(node) != locked:
                mismatches.append(checkpoint.mismatch(pcb.name, str(node.name), "locked" if locked else "unlocked", "the other"))
    return mismatches


def _exempt(pcb: Path) -> tuple[str, ...]:
    """The finding kinds of ``pcb`` that new copper cannot change. ``silk_overlap`` is one only while KiCad tests silk against
    silk alone: a silk clearance above 0, of the project or of a custom rule, makes it test tracks and vias too."""
    kinds = (*_UNCHANGED_BY_COPPER, *_TEXT_ONLY)
    clearances = changed_copper.PairClearances(pcb, incomplete := [])
    silk = board_rules._constraint_before(clearances.data, "min_silk_clearance")[0]
    ruled = any(c.kind == "silk_clearance" for r in clearances.rules for c in r.constraints)
    return kinds if incomplete or ruled or silk not in (None, 0) else (*kinds, "silk_overlap")


def _ignored(report: dict) -> list[str]:
    """The checks ``report`` did not run and that copper can violate."""
    listed = report.get("ignored_checks")
    if not isinstance(listed, list):
        raise checkpoint.Failed("incomplete", "the DRC report does not say which checks the project ignores, so the copper cannot be proven")
    keys = [str(c.get("key")) if isinstance(c, dict) else str(c) for c in listed]
    return sorted(k for k in keys if k not in _FOOTPRINT_CHECKS)


def _measure(pcb: Path, drc: Any) -> dict[str, dict[str, Any]]:
    """kicad-cli DRC of a scratch copy of ``pcb``, per state of the zone fill: ``stored`` is the fill in the file (what a plot
    reads), ``refilled`` what KiCad fills anew (run only where the board has a zone). A stale stored fill can hide a split pour.
    A check the project ignores proves nothing, so the copy's project (never the user's) sets it to warning; a check that is
    ignored all the same refuses by name."""
    measured: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix="guided_route_drc_") as tmp:
        copy = checkpoint.copy_project(pcb, Path(tmp) / "judged", skip_suffixes=(".kicad_net",), max_bytes=te._MAX_COPY_BYTES)
        root = write_layer.load(copy)
        zones = any(not n.is_atom and n.name == "zone" for n in root.children)
        exempt = _exempt(copy)
        for state, refill in (("stored", False), ("refilled", True)):
            if refill and not zones:
                continue
            report = _drc(drc, copy, refill)
            if muted := _ignored(report):
                project = copy.with_suffix(".kicad_pro")
                data = json.loads(project.read_text(encoding="utf-8"))
                settings = data.setdefault("board", {}).setdefault("design_settings", {})
                settings.setdefault("rule_severities", {}).update(dict.fromkeys(muted, "warning"))
                write_layer.save_project(data, project)
                report = _drc(drc, copy, refill)
                if left := _ignored(report):
                    raise checkpoint.Failed(
                        "incomplete", f"KiCad still ignores the check(s) {', '.join(left)}, so the copper cannot be proven"
                    )
            measured[state] = {
                "run": drc_compare.judged_run(report, copy, root, warnings=True, exempt=exempt),
                "unconnected": net_groups.open_links(report, copy, root, refill),
            }
    return measured


def _shown(measured: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        state: {"findings": len(m["run"]["violations"]), "unconnected": sum(ng.links for ng in m["unconnected"].values())}
        for state, m in measured.items()
    }


def _pads_connected_on_board(pcb: Path, net: str, start_ref_pad: str, end_ref_pad: str) -> bool:
    """Exact geometric check that start and end pads share a connected copper component on ``net``."""
    root = write_layer.load(pcb)
    notes: list[str] = []
    items, _named, board_layers = changed_copper._read_items(root, notes)
    if notes:
        return False
    pads = _read_pads(root, board_layers)
    s_key = _parse_ref_pad(start_ref_pad, "start")
    e_key = _parse_ref_pad(end_ref_pad, "end")
    if s_key not in pads or e_key not in pads:
        return False
    # net_groups' grouping of the net's joined copper (the one the open links are compared by), keyed by uuid; a pour joins
    # by its refilled copper, never by a stale stored fill.
    group_of = net_groups.groups_of(root, {net: 0}, refill=pcb)[net].group_of
    found = [group_of.get(drc_compare._as_one(pads[key]["uuid"])) for key in (s_key, e_key)]
    return found[0] is not None and found[0] == found[1]


def _proof_problems(
    after_pcb: Path,
    added_uuids: list[str],
    before: dict[str, Any],
    drc: Any,
    routed_info: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    name = after_pcb.name
    problems: list[dict[str, Any]] = []
    expected_copper = sum(r["segments"] + r["vias"] for r in routed_info)
    if expected_copper > 0 and not added_uuids:
        problems.append(checkpoint.mismatch(name, "added_uuids", expected_copper, 0))
    if added_uuids:
        copper = changed_copper.check_changed_copper(after_pcb, uuids=added_uuids)
        if copper.get("status") != "complete" or copper["summary"]["violations"] or copper["summary"]["rule_dependent"]:
            problems.append(
                checkpoint.mismatch(
                    name,
                    "check_changed_copper",
                    "complete, no violation, no rule_dependent row",
                    {k: copper.get(k) for k in ("status", "summary", "reason")},
                )
            )
    else:
        copper = {"status": "complete", "summary": {"violations": 0, "rule_dependent": 0}, "violations": [], "rule_dependent": [], "incomplete_reasons": []}

    after = _measure(after_pcb, drc)
    for state, now in after.items():  # the same states before and after: a route adds and removes no zone
        was = before[state]
        problems += net_groups.mismatches(net_groups.opened(was["unconnected"], now["unconnected"]), name)
        problems += drc_compare.new_finding_mismatches(drc_compare.new_findings(was["run"], now["run"], name), name)

    # Confirm each routed net's start and end pad share the same connected copper component (exact, handles 3+ pad nets).
    for info in routed_info:
        net = info["net"]
        if not _pads_connected_on_board(after_pcb, net, info["start"], info["end"]):
            problems.append(
                checkpoint.mismatch(name, f"connectivity:{net}", f"{info['start']} joined to {info['end']}", "disconnected")
            )

    shown = {
        "clearance": {k: copper.get(k) for k in ("status", "summary", "violations", "rule_dependent", "incomplete_reasons", "reason")},
        "drc_before": _shown(before),
        "drc_after": _shown(after),
        "note": "kicad-cli DRC counts (findings of every severity except the footprint-library ones and the silk and text ones that copper cannot change) on the stored and, where the board has a zone, the refilled zone fill before and after guided routing; not a verdict on the board and not verify_board.",
    }
    return problems, shown


def _validate_and_plan(
    src: Path,
    routes: Any,
    grid_mm: float,
    via_size_mm: float | None,
    via_drill_mm: float | None,
    bend_cost: float,
    via_cost: float,
    max_nodes: int,
) -> dict[str, Any]:
    if not isinstance(routes, list) or not routes:
        raise checkpoint.Failed("error", "routes must be a non-empty list of route specs")
    if not _valid_positive(grid_mm, high=MAX_GRID_MM):
        raise checkpoint.Failed("error", f"grid_mm must be a finite number above 0 and at most {MAX_GRID_MM}")
    if not _valid_nonneg(bend_cost):
        raise checkpoint.Failed("error", "bend_cost must be a finite non-negative number")
    if not _valid_nonneg(via_cost):
        raise checkpoint.Failed("error", "via_cost must be a finite non-negative number")
    if isinstance(max_nodes, bool) or not isinstance(max_nodes, int) or max_nodes < 1 or max_nodes > MAX_MAX_NODES:
        raise checkpoint.Failed("error", f"max_nodes must be an integer between 1 and {MAX_MAX_NODES}")
    if via_size_mm is not None and not _valid_positive(via_size_mm):
        raise checkpoint.Failed("error", "via_size_mm must be a finite positive number")
    if via_drill_mm is not None and not _valid_positive(via_drill_mm):
        raise checkpoint.Failed("error", "via_drill_mm must be a finite positive number")

    for idx, spec in enumerate(routes):  # a wrong key is said before the board is judged
        if not isinstance(spec, dict):
            raise checkpoint.Failed("error", f"routes[{idx}] must be an object")
        if bad := spec_check.unknown(spec, _ROUTE_KEYS):
            raise checkpoint.Failed("error", f"routes[{idx}] has {bad}")

    incomplete: list[str] = []
    try:
        clearances = changed_copper.PairClearances(src, incomplete)
    except changed_copper.ProjectNotApplied as exc:
        raise checkpoint.Failed("incomplete", f"project rules cannot be applied safely (issue 480): {exc}") from exc
    if incomplete:
        raise checkpoint.Failed("incomplete", "; ".join(incomplete))

    if muted_rules := [r.name for r in clearances.rules if r.severity == "ignore"]:
        raise checkpoint.Failed(
            "incomplete",
            f"custom rule(s) {', '.join(map(repr, muted_rules))} set severity ignore, so KiCad does not report what they forbid: "
            "set a reported severity first",
        )

    root = write_layer.load(src)
    item_notes: list[str] = []
    items, _named, board_layers = changed_copper._read_items(root, item_notes)
    if item_notes:
        raise checkpoint.Failed("incomplete", "; ".join(item_notes))
    if not board_layers:
        raise checkpoint.Failed("incomplete", "board has no copper layers")

    try:
        board_area = _read_board_edge(root)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.Failed("incomplete", f"board Edge.Cuts outline cannot be read safely: {exc}") from exc

    keepouts = _read_keepouts(root, board_layers)
    pads = _read_pads(root, board_layers)
    # KiCad 10 writes no top-level net table: the names then stand on the items only.
    known_nets = {n for p in pads.values() for n in p["nets"]} | {i.net for i in items.values()} | set(raw_geometry.net_table(root).values())
    known_nets.discard("")

    edge_clearance = board_rules._constraint_before(clearances.data, "min_copper_edge_clearance")[0]
    min_track_width = board_rules._constraint_before(clearances.data, "min_track_width")[0]
    min_via_diameter = board_rules._constraint_before(clearances.data, "min_via_diameter")[0]
    min_via_drill = board_rules._constraint_before(clearances.data, "min_via_drill")[0]
    if edge_clearance is None or not _valid_nonneg(edge_clearance):
        raise checkpoint.Failed("incomplete", "project .kicad_pro does not specify a valid min_copper_edge_clearance")
    if min_track_width is None or not _valid_nonneg(min_track_width):
        raise checkpoint.Failed("incomplete", "project .kicad_pro does not specify a valid min_track_width")
    edge_clearance = float(edge_clearance)
    min_track_width = float(min_track_width)

    hole_to_hole = board_rules._constraint_before(clearances.data, "min_hole_to_hole")[0]
    if hole_to_hole is None:
        hole_to_hole = _KICAD_HOLE_TO_HOLE_MM
    if not _valid_nonneg(hole_to_hole):
        raise checkpoint.Failed("incomplete", "project .kicad_pro does not specify a valid min_hole_to_hole")
    # A custom rule may ask for more; its condition is not judged here, so the largest one holds everywhere.
    hole_to_hole = max(
        [float(hole_to_hole)]
        + [c.min_mm for r in clearances.rules for c in r.constraints if c.kind == "hole_to_hole" and c.min_mm is not None]
    )
    # Copper the board already has, and copper of earlier routes: written once.
    present = {_segment_key(x[0:2], x[2:4], x[4], x[5], x[6]) for x in _copper_snapshot(root)[0]}

    all_segments: list[dict[str, Any]] = []
    all_vias: list[dict[str, Any]] = []
    routed: list[dict[str, Any]] = []
    no_path: list[dict[str, Any]] = []

    for idx, spec in enumerate(routes):
        net = spec.get("net")
        if not isinstance(net, str) or not net:
            raise checkpoint.Failed("error", f"routes[{idx}].net must be a non-empty string")
        if net not in known_nets:
            raise checkpoint.Failed("error", f"routes[{idx}].net {net!r} does not exist on the board")
        try:
            start_key = _parse_ref_pad(spec.get("start"), f"routes[{idx}].start")
            end_key = _parse_ref_pad(spec.get("end"), f"routes[{idx}].end")
            direction = _parse_direction(spec.get("start_direction"))
        except ValueError as exc:
            raise checkpoint.Failed("error", str(exc)) from exc
        if start_key not in pads:
            raise checkpoint.Failed("error", f"routes[{idx}].start {spec.get('start')!r} not found on board")
        if end_key not in pads:
            raise checkpoint.Failed("error", f"routes[{idx}].end {spec.get('end')!r} not found on board")
        spad = pads[start_key]
        epad = pads[end_key]
        for named in (spad, epad):
            if named["ambiguous"]:
                raise checkpoint.Failed(
                    "incomplete", f"routes[{idx}]: duplicate pad identifier {named['ref_pad']}: more than one pad of the board carries it"
                )
        if spad["net"] != net:
            raise checkpoint.Failed("error", f"routes[{idx}].start {spad['ref_pad']!r} belongs to net {spad['net']!r}, not {net!r}")
        if epad["net"] != net:
            raise checkpoint.Failed("error", f"routes[{idx}].end {epad['ref_pad']!r} belongs to net {epad['net']!r}, not {net!r}")
        if start_key == end_key:
            raise checkpoint.Failed("error", f"routes[{idx}]: start and end pad are identical ({spad['ref_pad']})")

        raw_layers = spec.get("layers")
        if raw_layers is None:
            allowed_layers = list(board_layers)
        elif isinstance(raw_layers, list) and raw_layers and all(isinstance(la, str) for la in raw_layers):
            bad = [la for la in raw_layers if la not in board_layers]
            if bad:
                raise checkpoint.Failed("error", f"routes[{idx}].layers has unknown copper layer(s): {bad}")
            allowed_layers = list(dict.fromkeys(raw_layers))
        else:
            raise checkpoint.Failed("error", f"routes[{idx}].layers must be a non-empty list of copper layer names")

        raw_w = spec.get("width_mm")
        if raw_w is None:
            width_mm = board_rules._net_value(clearances.data, net, "track_width")[0]
            if not _valid_positive(width_mm):
                raise checkpoint.Failed("incomplete", f"routes[{idx}]: no valid net class track_width for net {net!r}")
            width_mm = float(width_mm)
        else:
            if not _valid_positive(raw_w):
                raise checkpoint.Failed("error", f"routes[{idx}].width_mm must be a finite positive number")
            width_mm = float(raw_w)
        if width_mm + 1e-9 < min_track_width:
            raise checkpoint.Failed(
                "error", f"routes[{idx}].width_mm {width_mm} is below board min_track_width {min_track_width}"
            )

        v_size = via_size_mm
        if v_size is None:
            v_size = board_rules._net_value(clearances.data, net, "via_diameter")[0]
            if v_size is None:
                v_size = min_via_diameter
        v_drill = via_drill_mm
        if v_drill is None:
            v_drill = board_rules._net_value(clearances.data, net, "via_drill")[0]
            if v_drill is None:
                v_drill = min_via_drill
        if len(allowed_layers) > 1:
            if min_via_diameter is None or not _valid_nonneg(min_via_diameter):
                raise checkpoint.Failed("incomplete", "project .kicad_pro does not specify a valid min_via_diameter")
            if min_via_drill is None or not _valid_nonneg(min_via_drill):
                raise checkpoint.Failed("incomplete", "project .kicad_pro does not specify a valid min_via_drill")
            if not (_valid_positive(v_size) and _valid_positive(v_drill)):
                raise checkpoint.Failed(
                    "incomplete",
                    f"routes[{idx}]: no valid via size/drill for net {net!r} (size={v_size}, drill={v_drill})",
                )
            v_size = float(v_size)
            v_drill = float(v_drill)
            if v_size + 1e-9 < float(min_via_diameter):
                raise checkpoint.Failed(
                    "error", f"routes[{idx}]: via_size_mm {v_size} is below board min_via_diameter {min_via_diameter}"
                )
            if v_drill + 1e-9 < float(min_via_drill):
                raise checkpoint.Failed(
                    "error", f"routes[{idx}]: via_drill_mm {v_drill} is below board min_via_drill {min_via_drill}"
                )
            if v_drill >= v_size:
                raise checkpoint.Failed(
                    "error", f"routes[{idx}]: via_drill_mm {v_drill} must be smaller than via_size_mm {v_size}"
                )
        else:
            v_size = float(v_size) if _valid_positive(v_size) else width_mm
            v_drill = float(v_drill) if _valid_positive(v_drill) else v_size * 0.5

        raw_wps = spec.get("waypoints") or []
        waypoints: list[tuple[float, float]] = []
        if not isinstance(raw_wps, list):
            raise checkpoint.Failed("error", f"routes[{idx}].waypoints must be a list of [x_mm, y_mm] pairs")
        for wi, wp in enumerate(raw_wps):
            if (
                not isinstance(wp, (list, tuple))
                or len(wp) != 2
                or any(isinstance(c, bool) or not isinstance(c, (int, float)) or not math.isfinite(float(c)) for c in wp)
            ):
                raise checkpoint.Failed("error", f"routes[{idx}].waypoints[{wi}] must be [x_mm, y_mm]")
            waypoints.append((float(wp[0]), float(wp[1])))

        obstacles = _LayerObstacles(
            net=net,
            layers=allowed_layers,
            width_mm=width_mm,
            via_size_mm=v_size,
            edge_clearance=edge_clearance,
            board_area=board_area,
            items=items,
            keepouts=keepouts,
            clearances=clearances,
            extra_segments=all_segments,
            extra_vias=all_vias,
            board_layers=board_layers,
            via_drill_mm=v_drill,
            hole_to_hole_mm=hole_to_hole,
        )

        # Build leg sequence: start -> wp1 -> wp2 -> ... -> end (grid always anchored at start pad centre).
        origin = spad["at"]
        targets = [*waypoints, epad["at"]]
        cur_pt = spad["at"]
        cur_layers = spad["layers"]
        full_path: list[tuple[tuple[float, float], str]] = []
        failed_leg: dict[str, Any] | None = None
        for leg_i, tgt_pt in enumerate(targets):
            is_final = leg_i == len(targets) - 1
            tgt_layers = epad["layers"] if is_final else allowed_layers
            tgt_copper = epad["copper"] if is_final else None
            leg_dir = direction if leg_i == 0 else None
            leg_path, failure = _route_leg(
                origin=origin,
                start_world=cur_pt,
                start_layers=cur_layers,
                target_world=tgt_pt,
                target_layers=tgt_layers,
                target_copper=tgt_copper,
                allowed_layers=allowed_layers,
                obstacles=obstacles,
                grid_mm=grid_mm,
                bend_cost=bend_cost,
                via_cost=via_cost,
                max_nodes=max_nodes,
                start_direction=leg_dir,
                drilled=tuple(a for (a, la), (_b, lb) in zip(full_path, full_path[1:], strict=False) if la != lb),
            )
            if failure is not None:
                failed_leg = failure
                break
            if not full_path:
                full_path.extend(leg_path)
            else:
                if full_path[-1][1] != leg_path[0][1]:
                    full_path.append((leg_path[0][0], leg_path[0][1]))
                full_path.extend(leg_path[1:])
            cur_pt = leg_path[-1][0]
            cur_layers = [leg_path[-1][1]]

        if failed_leg is not None:
            no_path.append({
                "net": net,
                "start": spad["ref_pad"],
                "end": epad["ref_pad"],
                "status": "no_path",
                **failed_leg,
            })
            continue

        segs, vias = _path_to_copper(full_path, net, width_mm, v_size, v_drill, board_layers)
        new_segs = []
        for seg in segs:
            key = _segment_key(seg["start"], seg["end"], seg["width_mm"], seg["layer"], seg["net"])
            if key not in present:
                present.add(key)
                new_segs.append(seg)
        segs = new_segs
        all_segments.extend(segs)
        all_vias.extend(vias)
        routed.append({
            "net": net,
            "start": spad["ref_pad"],
            "end": epad["ref_pad"],
            "width_mm": width_mm,
            "segments": len(segs),
            "vias": len(vias),
            "layers": allowed_layers,
        })

    return {
        "routed": routed,
        "no_path": no_path,
        "segments": all_segments,
        "vias": all_vias,
    }


@checkpoint.reads_before_issue
def propose_guided_route(
    pcb_path: str | Path,
    routes: list[dict[str, Any]],
    *,
    grid_mm: float = DEFAULT_GRID_MM,
    via_size_mm: float | None = None,
    via_drill_mm: float | None = None,
    bend_cost: float = DEFAULT_BEND_COST,
    via_cost: float = DEFAULT_VIA_COST,
    max_nodes: int = DEFAULT_MAX_NODES,
    output_dir: str | Path | None = None,
    drc: Any = None,
    locked: bool = False,
) -> dict[str, Any]:
    """Dry run: plan guided A* routes on a 45-degree grid, verify on a scratch copy. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "error", "revision_token": None, "reason": f"file not found: {pcb_path}"}
    if not isinstance(locked, bool):
        return {"status": "error", "revision_token": None, "reason": f"locked must be true or false, got {locked!r}"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_guided_route")
    problem = checkpoint.output_dir_problem(src, out_dir, what="the guided route")
    if problem:
        return {"status": "error", "revision_token": None, "reason": problem, **te.frame(src)}
    try:
        plan = _validate_and_plan(src, routes, grid_mm, via_size_mm, via_drill_mm, bend_cost, via_cost, max_nodes)
    except checkpoint.Failed as exc:
        return {"status": exc.status, "revision_token": None, "reason": exc.reason, **te.frame(src)}
    except raw_geometry.RawGeometryError as exc:
        return {"status": "blocked", "revision_token": None, "reason": f"the board cannot be read safely: {exc}", **te.frame(src)}

    summary = {
        "routed": plan["routed"],
        "no_path": plan["no_path"],
        "segment_count": len(plan["segments"]),
        "via_count": len(plan["vias"]),
    }
    if not plan["segments"] and not plan["vias"]:
        if plan["routed"]:
            return {
                "status": "refused",
                "revision_token": None,
                **summary,
                "reason": "the board already has every segment of the planned route(s); nothing to write",
                **te.frame(src),
            }
        return {
            "status": "no_path",
            "revision_token": None,
            **summary,
            "reason": "no route could be found for any requested net (see no_path blocking windows)",
            **te.frame(src),
        }

    try:
        with tempfile.TemporaryDirectory(prefix="guided_route_") as tmp:
            tmp_path = Path(tmp)
            base_dir = tmp_path / "before"
            checkpoint.copy_project(src, base_dir, skip_suffixes=(".kicad_net",), max_bytes=te._MAX_COPY_BYTES)
            before = _measure(base_dir / src.name, drc)
            written = _write_plan(src, plan["segments"], plan["vias"], tmp_path / "after", *([True] if locked else []))
            mismatches = _verify_written(written["pcb"], plan["segments"], plan["vias"], src_pcb=src,
                                         added=written["added_uuids"], locked=locked)
            if mismatches:
                raise checkpoint.NotVerified("CRITICAL: the scratch guided route failed read-back verification", mismatches)
            problems, proof = _proof_problems(written["pcb"], written["added_uuids"], before, drc, plan["routed"])
    except checkpoint.NotVerified as exc:
        return {"status": "incomplete", "revision_token": None, "reason": str(exc), "mismatches": exc.mismatches, **summary, **te.frame(src)}
    except checkpoint.Failed as exc:
        return {"status": exc.status, "revision_token": None, "reason": exc.reason, **summary, **te.frame(src)}
    except Exception as exc:  # noqa: BLE001 - a check that cannot run proves nothing
        return {"status": "incomplete", "revision_token": None, "reason": f"the clearance or DRC check could not run: {exc}", **summary, **te.frame(src)}

    if problems:
        return {
            "status": "refused",
            "revision_token": None,
            **summary,
            **proof,
            "mismatches": problems,
            "reason": "the guided route fails the proof: " + "; ".join(str(p) for p in problems) + "; nothing was written",
            **te.frame(src),
        }

    try:
        token = _PENDING.issue(
            src,
            {
                "out_dir": str(out_dir),
                "segments": plan["segments"],
                "vias": plan["vias"],
                "routed": plan["routed"],
                "no_path": plan["no_path"],
                "before": before,
                "locked": locked,
            },
        )
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "revision_token": None, "reason": str(exc), **summary, **te.frame(src)}

    return {
        "status": "proposed",
        "revision_token": token,
        "output_pcb": str(out_dir / src.name),
        **summary,
        **proof,
        "note": "creates a new board revision; the original is untouched. Call confirm_guided_route to apply. " + _NOT_ROUTED_NOTE,
        **te.frame(src),
    }


def confirm_guided_route(pcb_path: str | Path, revision_token: str, *, drc: Any = None) -> dict[str, Any]:
    """Apply a propose_guided_route proposal onto a new revision, read back and DRC-checked before keeping."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return {**refused, **te.frame(src)}
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the guided route")
    if problem:
        return {"status": "error", "reason": problem, **te.frame(src)}

    def write(tmp: Path) -> dict[str, Any]:
        return _write_plan(src, entry["segments"], entry["vias"], tmp, *([True] if entry["locked"] else []))

    def verify(tmp: Path, state: dict[str, Any]) -> dict[str, Any]:
        mismatches = _verify_written(state["pcb"], entry["segments"], entry["vias"], src_pcb=src,
                                     added=state["added_uuids"], locked=entry["locked"])
        if mismatches:
            raise checkpoint.NotVerified("CRITICAL: the written guided route failed read-back verification", mismatches)
        try:
            problems, proof = _proof_problems(state["pcb"], state["added_uuids"], entry["before"], drc, entry["routed"])
        except (checkpoint.NotVerified, checkpoint.Failed):
            raise
        except Exception as exc:  # noqa: BLE001 - a check that cannot run proves nothing
            raise checkpoint.NotVerified(
                f"CRITICAL: the clearance or DRC check could not run: {exc}",
                [checkpoint.mismatch(state["pcb"].name, "proof", "a run", str(exc))],
            ) from exc
        if problems:
            raise checkpoint.NotVerified("CRITICAL: the written guided route fails the clearance or DRC proof", problems)
        return {"added_uuids": state["added_uuids"], "duplicates_skipped": state["duplicates_skipped"], **proof}

    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=write,
        verify=verify,
        success="applied",
        before_verified="guided route failed before a revision was verified",
        note=_NOT_ROUTED_NOTE,
    )
    if built["status"] == "applied":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["routed"] = entry["routed"]
        built["no_path"] = entry["no_path"]
        built["segment_count"] = len(entry["segments"])
        built["via_count"] = len(entry["vias"])
        built["note"] = _NOT_ROUTED_NOTE
    return {**built, **te.frame(src)}
