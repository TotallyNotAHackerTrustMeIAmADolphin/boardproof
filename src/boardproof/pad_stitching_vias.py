"""A stitching via for each ground SMD pad with no layer change near it (propose/confirm; GitHub issue 488).

``stitching_vias`` places a via per pour area that tracks cut off; here the target is a pad. A ground pad can be joined to its
pour and still reach the ground plane on the other side only through a long way over its own layer; DRC says nothing.

Propose writes nothing beside the board: it copies the project to a temporary folder, lets kicad-cli refill the zones there with the
board's own project and rules, and reads that copy from raw tokens. For each SMD pad of a chosen net it measures the shortest way
through the copper of that net on the pad's own layer (stored fill, tracks, arcs, vias, pads), from the pad's edge to the nearest
layer change, on a ``GRID_MM`` grid. A layer change is a via or a plated pad of the net that meets a track or stored fill of the net
on another layer. A pad within ``max_path_mm`` needs nothing. For another pad one through via (size and drill of its net class) is
planned at the point nearest by that way where

1. the whole via lies in stored fill of the net that connects pads, on the pad's layer and on at least one other layer;
2. the via keeps the board's own rules (``testpoint_placement._Board.copper_blocked``: clearance, hole, hole-to-hole and board-edge
   minimums, rule areas) from every other item, pads and vias of its own net included, so it is never in a pad. Fill of another
   net is no obstacle: the refill moves it back.

A planned via is a layer change for the pads after it. A pad that gets no via is listed with its reason.

What is not proven only lengthens a way, so it can add a via and never hide a pad: a pad whose outline is not a plain circle, oval,
rectangle or rounded rectangle, and copper KiCad may not flash (``remove_unused_layers``), are no way and no layer change.

Confirm copies the project into a new revision, refills the unchanged copy (the baseline), adds the vias through the write layer,
refills, reloads and refuses (``write_not_verified``) unless ``CHECK_SENTENCE`` holds.

The confirm also applies the proposals of ``via_grid`` (issue 683): their vias carry ``grid`` in place of ``for_pad`` and cover no pad.

Test seams ``fill`` and ``drc`` are keywords of the Python functions only; the tool layer must not expose them.
"""

from __future__ import annotations

import math
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import board_rules, changed_copper, checkpoint, drc_compare, kicad_cli, net_groups, raw_geometry, rule_files, write_layer, placement_anchor, track_lock
from boardproof import testpoint_placement as tpp
from boardproof.decoupling_check import classify_net
from boardproof.stitching_vias import _fill_changes, _read_via, _refuse_lost_fill, _via_node, _zone_fills, shared_uuid_trial

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_pad_stitching_vias or propose_via_grid"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_OUT_SUFFIX = "_pads_stitched"
_WHAT = "stitching pads (it refills and saves the zones)"

DEFAULT_MAX_PATH_MM = 5.0
MIN_PATH_MM, MAX_PATH_MM = 0.5, 20.0
GRID_MM = 0.1
_PLAIN = ("circle", "oval", "rect", "roundrect")
_TOUCH_MM = 1e-6
_QUAD_SEGS = 32
_ROUNDING_MM = 1e-3  # more than a polygon approximation of the via's radius can lose
_CHUNK = 256  # points tried at a time, nearest first
# The DRC checks a project may ignore here: those a new via cannot break, and the five CHECK_SENTENCE names, which it can but which KiCad
# ignores or gives a warning by default (warnings are not compared). Any other ignored check, an unknown one included, refuses: its findings are missing.
_MAY_BE_IGNORED = frozenset((
    "courtyards_overlap", "duplicate_footprints", "extra_footprint", "footprint", "footprint_filters_mismatch", "footprint_symbol_field_mismatch",
    "footprint_symbol_mismatch", "footprint_type_mismatch", "invalid_outline", "lib_footprint_issues", "lib_footprint_mismatch", "malformed_courtyard",
    "microvia_drill_out_of_range", "mirrored_text_on_front_layer", "missing_courtyard", "missing_footprint", "nonmirrored_text_on_back_layer",
    "npth_inside_courtyard", "pth_inside_courtyard", "silk_edge_clearance", "silk_overlap", "text_height", "text_on_edge_cuts", "text_thickness",
    "through_hole_pad_without_hole", "track_dangling", "track_not_centered_on_via", "tuning_profile_track_geometries", "unresolved_variable",
    "connection_width", "copper_sliver", "isolated_copper", "silk_over_copper",
))

CHECK_SENTENCE = (
    "The confirm refills the unchanged copy with kicad-cli as the baseline, adds the vias, refills again, reloads and refuses (ok false, "
    "nothing written) unless: every via reads back exactly from its raw at, size, drill, layers and net tokens; nothing else but zone fill "
    "changed; every pad a propose_pad_stitching_vias plan covers now has a layer change within max_path_mm; no fill of a stitched net shrank; no new via is in a "
    "via_dangling finding; there is no new error-level DRC finding (compared one by one; new warnings are not compared); and no "
    "unconnected item opened (" + net_groups.OPENED_CLAUSE + "). It also refuses when the project ignores a DRC check a new via can break or this tool does not know, but for connection_width, "
    "copper_sliver, isolated_copper, silk_over_copper and track_not_centered_on_via, and when KiCad cut a list it relies on at its limit."
)


def _error(reason: str, **extra: Any) -> dict:
    return {"status": "error", "reason": reason, **extra}


def _flashed(node: Any, layer: str) -> bool:
    """Whether a via surely has its ring on ``layer``: not one with a padstack, and with ``remove_unused_layers`` only its kept ends."""
    if node.find("padstack") is not None:
        return False

    def flag(name: str) -> bool:
        found = node.find(name)
        return found is not None and (not found.values or str(found.values[0]) != "no")
    return not flag("remove_unused_layers") or (flag("keep_end_layers") and layer in ("F.Cu", "B.Cu"))


class _Pad:
    def __init__(self, reference: str, pad: raw_geometry.PadGeometry, item: Any) -> None:
        self.reference, self.pad, self.item = reference, pad, item
        self.name = f"{reference}.{pad.number}"

    def row(self) -> dict:
        layers = [la for la, _c, _r in self.item.shapes]
        return {"pad": self.name, "uuid": self.item.uuid, "net": self.item.net, "layer": layers[0] if len(layers) == 1 else layers,
                "at": [round(v, 6) for v in self.pad.at_mm]}


class _Copper:
    """The copper of the board per net and layer, as ways and as layer changes, over ``testpoint_placement``'s board."""

    def __init__(self, pcb: Path, root: Any) -> None:
        self.board = tpp._Board(pcb, root, courtyards=False)
        # by node, not by uuid: pads may share one (issue 575)
        pads = {id(n): (part.reference, p) for part in self.board.parts
                for n, p in zip([c for c in part.node.children if not c.is_atom and c.name == "pad"], part.pads, strict=True) if p.uuid}
        self.smd: list[_Pad] = []
        self.shapes: dict[tuple[str, str], list[tuple[str, Any]]] = {}  # (net, layer) -> (item uuid, copper that is surely there)
        self.runs: dict[tuple[str, str], list[Any]] = {}  # (net, layer) -> tracks, arcs and fill alone
        self.through: set[str] = set()  # vias and plated pads
        for uid, item in self.board.items.items():
            if not item.net:
                continue
            reference, pad = pads.get(id(item.node), ("", None))
            if item.kind == "pad":
                if pad is None:
                    raise raw_geometry.RawGeometryError(f"{item.owner} on net {item.net} could not be matched to its footprint")
                if pad.kind in ("smd", "connect") and item.shapes:
                    self.smd.append(_Pad(reference, pad, item))
                elif pad.kind == "thru_hole":
                    self.through.add(uid)
            elif item.kind == "via":
                self.through.add(uid)
            gone = raw_geometry.unsure_rings(item.node, self.board.layers) if item.kind == "via" else set()
            for layer, core, r in item.shapes:
                if item.kind == "pad" and not _plain(pad, layer):
                    continue
                if item.kind == "via" and (layer in gone or not _flashed(item.node, layer)):
                    continue
                shape = core.buffer(r, quad_segs=_QUAD_SEGS) if r else core  # its chords lie inside the true outline
                self.shapes.setdefault((item.net, layer), []).append((uid, shape))
                if item.kind in ("track", "arc", "zone"):
                    self.runs.setdefault((item.net, layer), []).append(shape)
        self._way: dict[tuple[str, str], Any] = {}
        self._changes: dict[tuple[str, str], list[Any]] = {}

    def way(self, net: str, layer: str) -> Any:
        import shapely

        if (net, layer) not in self._way:
            self._way[net, layer] = shapely.union_all([g for _u, g in self.shapes.get((net, layer), [])])
        return self._way[net, layer]

    def changes(self, net: str, layer: str) -> list[Any]:
        """The copper on ``layer`` of every via and plated pad of ``net`` that meets a track or fill of the net on another layer."""
        import shapely

        if (net, layer) not in self._changes:
            joined: set[str] = set()
            for other in self.board.layers:
                runs = self.runs.get((net, other))
                if other == layer or not runs:
                    continue
                tree = shapely.STRtree(runs)
                joined |= {u for u, g in self.shapes[net, other] if u in self.through and len(tree.query(g, predicate="dwithin", distance=_TOUCH_MM))}
            self._changes[net, layer] = [g for u, g in self.shapes.get((net, layer), []) if u in joined]
        return self._changes[net, layer]

    def add_via(self, via: dict) -> None:
        """Make a planned via current: an obstacle, a way and a layer change."""
        import shapely

        item = _via_item(f"planned via {len(self.board.items)}", via, self.board.layers)
        self.board.items[item.uuid] = item
        disc = shapely.Point(via["x"], via["y"]).buffer(via["size"] / 2, quad_segs=_QUAD_SEGS)
        for layer in self.board.layers:
            self.changes(via["net"], layer).append(disc)
            self._way[via["net"], layer] = self.way(via["net"], layer).union(disc)

    def reach(self, pad: _Pad, limit: float) -> tuple[Any, Any, float | None] | None:
        """``(points, way length to each, way length to the nearest layer change)`` within ``limit`` of the pad's edge through the
        copper of its net on its layer; the last is None when no layer change is that near. None: the pad has no grid point."""
        import numpy as np
        import shapely
        from scipy.sparse import coo_matrix
        from scipy.sparse.csgraph import dijkstra

        [(layer, core, r)] = pad.item.shapes
        own = core.buffer(r, quad_segs=_QUAD_SEGS) if r else core
        x0, y0, x1, y1 = own.bounds
        frame = shapely.box(x0 - limit, y0 - limit, x1 + limit, y1 + limit)
        inside = own.representative_point()
        # only the piece the pad is on
        piece = next((p for p in shapely.get_parts(self.way(pad.item.net, layer).intersection(frame)) if p.intersects(inside)), None)
        if piece is None:
            return None
        xs = np.arange(math.floor(frame.bounds[0] / GRID_MM), math.ceil(frame.bounds[2] / GRID_MM) + 1) * GRID_MM
        ys = np.arange(math.floor(frame.bounds[1] / GRID_MM), math.ceil(frame.bounds[3] / GRID_MM) + 1) * GRID_MM
        gx, gy = np.meshgrid(xs, ys)
        shapely.prepare(piece)
        mask = shapely.contains_xy(piece, gx, gy)
        points = np.stack([gx[mask], gy[mask]], axis=-1)
        start = np.nonzero(shapely.contains_xy(own, points))[0] if len(points) else []
        if not len(start):
            return None
        index = np.full(mask.shape, -1)
        index[mask] = np.arange(len(points))
        rows, cols, steps = [], [], []
        h, w = mask.shape
        for dy, dx in ((0, 1), (1, 0), (1, 1), (1, -1)):
            a = index[: h - dy, max(0, -dx): w - max(0, dx)]
            b = index[dy:, max(0, dx): w - max(0, -dx)]
            both = (a >= 0) & (b >= 0)
            rows.append(a[both])
            cols.append(b[both])
            steps.append(np.full(int(both.sum()), GRID_MM * math.hypot(dx, dy)))
        a, b, step = np.concatenate(rows), np.concatenate(cols), np.concatenate(steps)
        stays = _stays_in(piece, points, np.argwhere(mask), mask.shape, (xs[0], ys[0]), a, b)
        graph = coo_matrix((step[stays], (a[stays], b[stays])), shape=(len(points),) * 2).tocsr()
        length = dijkstra(graph, directed=False, indices=start, min_only=True, limit=limit)
        nearest = math.inf
        for change in self.changes(pad.item.net, layer):
            if change.intersects(frame):
                on = shapely.contains_xy(change, points)
                nearest = min(nearest, float(length[on].min(initial=math.inf)))
        return points, length, nearest if math.isfinite(nearest) else None


def _stays_in(piece: Any, points: Any, cells: Any, shape: tuple[int, int], origin: tuple[float, float], a: Any, b: Any) -> Any:
    """Whether the straight step from point ``a[i]`` to ``b[i]`` lies in ``piece`` all the way. Both ends lie in it, so only a step the
    outline crosses can leave it: the steps near the outline are checked exactly, the others cannot be crossed."""
    import numpy as np
    import shapely

    outline = shapely.get_coordinates(shapely.segmentize(shapely.boundary(piece), GRID_MM / 2))
    at = np.round((outline - origin) / GRID_MM).astype(int)
    near = np.zeros(shape, dtype=bool)
    for dy in range(-2, 3):  # a crossing is at most 1.42 grid steps from either end, and a quarter step from an outline point
        for dx in range(-2, 3):
            y, x = at[:, 1] + dy, at[:, 0] + dx
            ok = (y >= 0) & (y < shape[0]) & (x >= 0) & (x < shape[1])
            near[y[ok], x[ok]] = True
    check = np.nonzero(near[cells[a, 0], cells[a, 1]])[0]
    stays = np.ones(len(a), dtype=bool)
    stays[check] = shapely.covers(piece, shapely.linestrings(np.stack([points[a[check]], points[b[check]]], axis=1)))
    return stays


def _held(board: Any, net: str, layer: str, at: Any, size: float, frame: Any = None) -> Any:
    """Which points hold a whole via of ``size`` in the net's stored fill on ``layer``; ``frame`` limits the fill that is read."""
    import shapely

    fill = shapely.union_all([p for _la, p in board.fills(net, {layer})])
    fill = (fill if frame is None else fill.intersection(frame)).buffer(-(size / 2 + _ROUNDING_MM), quad_segs=_QUAD_SEGS)
    shapely.prepare(fill)
    return shapely.contains_xy(fill, at)


def _plain(pad: raw_geometry.PadGeometry, layer: str) -> bool:
    """Whether the pad surely has copper on ``layer`` with exactly the outline ``changed_copper`` gives it."""
    if pad.chamfered:
        return False
    try:
        return pad.copper_on(layer).shape in _PLAIN
    except raw_geometry.RawGeometryError:
        return False


def _via_item(name: str, via: dict, layers: list[str]) -> Any:
    import shapely

    item = changed_copper._Item(name, "via", via["net"])
    at = shapely.Point(via["x"], via["y"])
    item.shapes = [(la, at, via["size"] / 2) for la in layers]
    item.holes = [(list(layers), at, via["drill"] / 2)]
    return item


def _via_size(board: Any, net: str) -> tuple[float, float] | str:
    """Diameter and drill of the net's class, or why no via of that size may be placed."""
    data = board.rules.data
    size, drill = (board_rules._net_value(data, net, k)[0] for k in ("via_diameter", "via_drill"))
    if size is None or drill is None or not 0 < drill < size:
        return "its net class gives no usable via diameter and drill"
    for key, value in (("min_via_diameter", size), ("min_through_hole_diameter", drill), ("min_via_annular_width", (size - drill) / 2)):
        least = board_rules._constraint_before(data, key)[0]
        if least is not None and value < least - 1e-9:
            return f"the via of its net class ({size}/{drill} mm) breaks the board's {key} of {least} mm"
    return size, drill


def _place(copper: _Copper, pad: _Pad, points: Any, length: Any, limit: float) -> tuple[dict | None, str]:
    """The via for ``pad`` nearest by way, or why there is none."""
    import numpy as np
    import shapely

    board, net = copper.board, pad.item.net
    sizes = _via_size(board, net)
    if isinstance(sizes, str):
        return None, sizes
    size, drill = sizes
    [(layer, _core, _r)] = pad.item.shapes
    near = np.nonzero(np.isfinite(length))[0]
    near = near[np.argsort(length[near], kind="stable")]
    at = points[near]
    x0, y0, x1, y1 = pad.item.shapes[0][1].bounds
    grow = pad.item.shapes[0][2] + limit + 2 * size  # so the frame's own edge is beyond every point

    frame = shapely.box(x0 - grow, y0 - grow, x1 + grow, y1 + grow)
    here = _held(board, net, layer, at, size, frame)
    if not here.any():
        return None, f"no point within {limit} mm of way on {layer} has the whole via in stored fill of its net that connects pads"
    others = {la: _held(board, net, la, at, size, frame) for la in board.layers if la != layer}
    both = here & np.any([np.zeros(len(at), dtype=bool), *others.values()], axis=0)
    if not both.any():
        return None, f"where the via would fit into the fill on {layer}, no other layer has stored fill of its net that connects pads"
    found = np.nonzero(both)[0]
    item = _via_item("new via", {"net": net, "x": 0.0, "y": 0.0, "size": size, "drill": drill}, board.layers)
    # items too far away to matter are left out of the search; the margin is more than any clearance the rules can ask for
    margin = grow + board.reach + board.hole_to_hole + 1.0
    zone = shapely.box(x0 - margin, y0 - margin, x1 + margin, y1 + margin)
    far = {u for u, i in board.items.items() if not any(c.distance(zone) <= r for _la, c, r in [*i.shapes, *i.holes])}
    for k in range(0, len(found), _CHUNK):
        some = found[k: k + _CHUNK]
        free = np.nonzero(~board.copper_blocked(item, at[some], far)[0])[0]
        if len(free):
            i = some[free[0]]
            return {"x": round(float(at[i][0]), 6), "y": round(float(at[i][1]), 6), "size": size, "drill": drill,
                    "layers": [board.layers[0], board.layers[-1]], "net": net,
                    "on_fill_of": [layer, *(la for la, ok in others.items() if ok[i])]}, ""
    return None, (f"each of the {len(found)} grid points in the fill of its net on both sides breaks a clearance, hole, edge or rule-area rule of the "
                  "board, or lies on or too near a pad or via of its own net")


def _select(copper: _Copper, nets: list[str] | None, pads: list[str] | None, exclude: list[str] | None) -> tuple[list[_Pad], list[str]]:
    """The pads to look at, and every asked-for name that matches no SMD pad on the chosen nets."""
    on = [p for p in copper.smd if (p.item.net in nets if nets is not None else classify_net(p.item.net, set(), True)[0] == "ground")]
    known = {n for p in on for n in (p.reference, p.name)}
    missing = [n for n in dict.fromkeys(nets or []) if not any(p.item.net == n for p in on)]
    missing += [n for n in dict.fromkeys([*(pads or []), *(exclude or [])]) if n not in known]
    chosen = [p for p in on if (pads is None or {p.reference, p.name} & set(pads)) and not {p.reference, p.name} & set(exclude or [])]
    return sorted(chosen, key=lambda p: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", p.name)]), missing


def _measure(copper: _Copper, pad: _Pad, limit: float) -> tuple[tuple[Any, Any, float | None] | None, str]:
    """The pad's reach, or why its way cannot be measured."""
    if len(pad.item.shapes) != 1:
        return None, "it has copper on more than one layer"
    if not _plain(pad.pad, pad.item.shapes[0][0]):
        return None, "its outline is not a plain circle, oval, rectangle or rounded rectangle, so its contact with copper cannot be measured"
    reach = copper.reach(pad, limit)
    return reach, "" if reach else f"no point of the {GRID_MM} mm grid lies on it"


def _plan(copper: _Copper, chosen: list[_Pad], limit: float) -> dict:
    near, served, waiting, without, vias = [], [], [], [], []
    for pad in chosen:
        reach, why = _measure(copper, pad, limit)
        if reach is None:
            without.append(pad.row() | {"reason": why})
        elif reach[2] is not None:
            near.append({"pad": pad.name, "path_mm": round(reach[2], 2)})
        elif pad.item.sharers > 1:  # the confirm finds the pad of a planned via again by its uuid
            without.append(pad.row() | {"reason": "it shares its uuid with another item, so the confirm could not tell the two apart"})
        else:
            waiting.append(pad)
    failed = []
    for pad in waiting:
        points, length, path = copper.reach(pad, limit)  # again: a via planned for a pad before may be near enough
        if path is not None:
            served.append(pad.row() | {"path_mm": round(path, 2)})
            continue
        via, why = _place(copper, pad, points, length, limit)
        if via is None:
            failed.append((pad, why))
            continue
        copper.add_via(via)
        vias.append(via | {"for_pad": pad.name, "pad_uuid": pad.item.uuid, "path_mm": round(copper.reach(pad, limit)[2], 2)})
    for pad, why in failed:
        path = copper.reach(pad, limit)[2]
        if path is None:
            without.append(pad.row() | {"reason": why})
        else:
            served.append(pad.row() | {"path_mm": round(path, 2)})
    return {"vias": vias, "served_by_a_planned_via": served, "without_via": without, "near_a_layer_change": near}


def _refilled(src: Path, folder: Path, fill: Any) -> Path:
    pcb = checkpoint.copy_project(src, folder, outputs=(f"{src.parent.name}{_OUT_SUFFIX}",), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    (fill or kicad_cli.refill_and_save)(pcb)
    return pcb


@drc_compare.names_checks_off(links=True, judged=("via_dangling",))
@checkpoint.reads_before_issue
def propose_pad_stitching_vias(
    pcb_path: str | Path,
    nets: list[str] | None = None,
    pads: list[str] | None = None,
    exclude_pads: list[str] | None = None,
    max_path_mm: float = DEFAULT_MAX_PATH_MM,
    output_dir: str | Path | None = None,
    *,
    fill: Any = None,
    locked: bool = False,
) -> dict:
    """Dry run: the via of each SMD pad on ``nets`` (None: every net named like ground) without a layer change near it."""
    src = Path(pcb_path)
    problem = tpp._names(nets, "nets") or tpp._names(pads, "pads") or tpp._names(exclude_pads, "exclude_pads")
    if problem:
        return _error(problem)
    if not isinstance(locked, bool):
        return _error(f"locked must be true or false, got {locked!r}")
    if isinstance(max_path_mm, bool) or not isinstance(max_path_mm, (int, float)) or not MIN_PATH_MM <= max_path_mm <= MAX_PATH_MM:
        return _error(f"max_path_mm must be a number in [{MIN_PATH_MM}, {MAX_PATH_MM}]")
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if refused := rule_files.refusal(src, _WHAT):
        return {**refused, "revision_token": None}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, _OUT_SUFFIX)
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the pad stitching"):
        return _error(problem)
    limit = float(max_path_mm)
    before = checkpoint._design_hash(src)
    try:
        with tempfile.TemporaryDirectory(prefix="pad_stitching_") as tmp:
            pcb = _refilled(src, Path(tmp) / "copy", fill)
            copper = _Copper(pcb, write_layer.load(pcb))
            chosen, missing = _select(copper, nets, pads, exclude_pads)
            plan = _plan(copper, chosen, limit)
    except Exception as exc:  # noqa: BLE001 - what cannot be read or refilled gives no proposal
        return {"status": "incomplete", "revision_token": None, "reason": f"no proposal: {exc}"}
    base = {"summary": {"pads_checked": len(chosen), "vias": len(plan["vias"]), **{k: len(plan[k]) for k in ("served_by_a_planned_via", "without_via", "near_a_layer_change")}},
            "nets": sorted({p.item.net for p in chosen}), "max_path_mm": limit, **plan, "not_found": missing, "not_measured": copper.board.notes}
    if not plan["vias"]:
        if not chosen:
            return {"status": "nothing_checked", "revision_token": None, "reason": "no SMD pad on the chosen nets: name them in nets when their names do not read as ground", **base}
        if plan["without_via"] or missing:
            return {"status": "incomplete", "revision_token": None, "reason": "no via can be planned, and not every pad asked for has a layer change near it: see without_via and not_found", **base}
        return {"status": "nothing_to_do", "revision_token": None, "reason": f"every checked pad has a layer change within {limit} mm", **base}
    covered = [{"pad": v["for_pad"], "uuid": v["pad_uuid"]} for v in plan["vias"]] + [{"pad": r["pad"], "uuid": r["uuid"]} for r in plan["served_by_a_planned_via"]]
    if before is None or checkpoint._design_hash(src) != before:
        return {"status": "incomplete", "revision_token": None, "reason": "the project could not be hashed, or changed while it was read: run it again"}
    entry = {"out_dir": str(out_dir), "vias": plan["vias"], "covered": covered, "without_via": plan["without_via"], "limit": limit, "locked": locked}
    if refused := shared_uuid_trial(src, lambda tmp: _write(src, entry, tmp, fill, None), _verify):
        return {**refused, **base}
    try:
        token = _PENDING.issue(src, entry)
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "revision_token": None, "reason": str(exc)}
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
            "note": "creates a new board revision; the original is untouched. Call confirm_pad_stitching_vias to apply.", **base}


# --------------------------------------------------------------------------- confirm


def ignored_reason(checks: list[str]) -> str:
    return f"the project ignores DRC checks a new via can break, or that this tool does not know, so they did not run: {', '.join(checks)}. Set their severity to error or warning first"


def _named(via: dict) -> str:
    return f"via for {via['for_pad']}" if "for_pad" in via else f"via of grids[{via['grid']}] at {via['x']}, {via['y']}"


def _way_out(vias: list[dict], pads: str) -> str:
    """What the caller can change: ``pads`` for a proposal by pads, else the grid."""
    return pads if "for_pad" in vias[0] else "Change the grid so that no via lies there (pitch, pad_distance, or an outline that leaves the place out)"


def _add_vias(root: Any, vias: list[dict]) -> list[dict]:
    """Append each via to the board, with the net token in the board's own form; the vias with their new uuids."""
    table = raw_geometry.net_table(root)
    numbers = {name: num for num, name in table.items()}  # KiCad 9 and older: (net N); KiCad 10: (net "name")
    out = [v | {"uuid": str(uuid.uuid4())} for v in vias]
    for v in out:
        net = SExp.list("net", write_layer.number(numbers[v["net"]]) if table else write_layer.string(v["net"]))
        root.append(_via_node(v, net, v["uuid"]))
        if v.get("locked"):
            track_lock.set_lock(root.children[-1], True)
    return out


def _board_state(pcb: Path, root: Any, drc: Any) -> dict:
    """What the confirm compares (``testpoint_placement._measure``, with the errors as ``drc_compare.new_findings`` takes them) and the uuids
    in a ``via_dangling`` finding."""
    report = (drc or kicad_cli.run_drc)(pcb)
    ignored = report.get("ignored_checks")
    if not isinstance(ignored, list):
        raise tpp._Incomplete("the DRC report does not say which checks the project ignores")
    if off := sorted({str(c.get("key") if isinstance(c, dict) else c) for c in ignored} - _MAY_BE_IGNORED):
        raise tpp._Incomplete(ignored_reason(off))
    state = tpp._measure(pcb, root, lambda _pcb: report, set())
    state["fills"] = _zone_fills(root)
    drc_compare.refuse_cut_lists(report, pcb, kinds=("via_dangling",))  # a new via that dangles could stay unseen
    state["dangling"] = {str(i.get("uuid")) for v in report["violations"] if isinstance(v, dict) and v.get("type") == "via_dangling" for i in v.get("items") or []}
    return state


def _write(src: Path, entry: dict, tmp: Path, fill: Any, drc: Any) -> dict:
    pcb = _refilled(src, tmp, fill)  # the baseline: KiCad's own refill of the unchanged copy
    root = write_layer.load(pcb)
    before = _board_state(pcb, root, drc)
    before["rest"] = tpp._rest(root, set(), set())
    vias = _add_vias(root, [v | {"locked": True} for v in entry["vias"]] if entry.get("locked") else entry["vias"])
    write_layer.save(root, pcb)
    (fill or kicad_cli.refill_and_save)(pcb)
    return {"pcb": pcb, "before": before, "vias": vias, "drc": drc, "entry": entry}


def _read_back(name: str, root: Any, vias: list[dict], before: dict) -> list[dict]:
    """Every difference between the reloaded board and the plan."""
    table = raw_geometry.net_table(root)
    nodes = {raw_geometry.direct_uuid(n): n for n in root.children if not n.is_atom and n.name == "via"}
    wrong = []
    for v in vias:
        want = {k: v[k] for k in ("x", "y", "size", "drill", "layers", "net")}
        got = _read_via(nodes[v["uuid"]], table) if v["uuid"] in nodes else None
        if got != want:
            wrong.append(checkpoint.mismatch(name, _named(v), want, got))
        elif placement_anchor.is_locked(nodes[v["uuid"]]) != v.get("locked", False):
            wrong.append(checkpoint.mismatch(name, _named(v), "locked" if v.get("locked") else "unlocked", "the other"))
    rest = tpp._rest(root, set(), {v["uuid"] for v in vias})
    return wrong + [checkpoint.mismatch(name, "another node", "unchanged", text[:200]) for text in (rest - before["rest"]) + (before["rest"] - rest)]


def _verify(tmp: Path, state: dict) -> dict:
    pcb: Path = state["pcb"]
    name, vias, before, entry = pcb.name, state["vias"], state["before"], state["entry"]
    mm = checkpoint.mismatch
    root = tpp._checked(name, "the reload", lambda: write_layer.load(pcb))
    wrong = tpp._checked(name, "the read-back", lambda: _read_back(name, root, vias, before))
    if wrong:
        graphic = any(str(m).count("(gr_") for m in wrong)
        raise checkpoint.NotVerified(f"CRITICAL: {len(wrong)} item(s) do not read back as planned" + (
            "; one is a graphic: KiCad gives a copper graphic a new via touches the net of the via, and the proposal does not read graphics. "
            + _way_out(vias, "Leave out the pads whose vias touch it with exclude_pads") if graphic else ""), wrong)

    def paths() -> dict[str, float | None]:
        if not entry["covered"]:  # a grid
            return {}
        copper = _Copper(pcb, root)
        by_uuid = {p.item.uuid: p for p in copper.smd}
        reached = {}
        for c in entry["covered"]:
            reach = _measure(copper, by_uuid[c["uuid"]], entry["limit"])[0] if c["uuid"] in by_uuid else None
            reached[c["uuid"]] = reach[2] if reach else None
        return reached
    reached = tpp._checked(name, "the path check", paths)
    if still := [c for c in entry["covered"] if reached[c["uuid"]] is None]:
        raise checkpoint.NotVerified(f"CRITICAL: {len(still)} pad(s) of the plan still have no layer change within {entry['limit']} mm; refused",
                                     [mm(name, c["pad"], f"a layer change within {entry['limit']} mm", "none") for c in still])
    after = tpp._checked(name, "kicad-cli DRC", lambda: _board_state(pcb, root, state["drc"]))
    stitched = {v["net"] for v in vias}
    change = _fill_changes(before["fills"], after["fills"])
    _refuse_lost_fill([c for c in change if c["net"] in stitched], name)
    if loose := [v for v in vias if v["uuid"] in after["dangling"]]:
        raise checkpoint.NotVerified(f"CRITICAL: {len(loose)} new via(s) dangle after the refill; refused",
                                     [mm(name, _named(v), "connected (no via_dangling)", "via_dangling") for v in loose])
    if new := drc_compare.new_findings(before["errors"], after["errors"], name):
        raise checkpoint.NotVerified(f"CRITICAL: {drc_compare.new_finding_reason(new)}; refused. {_way_out(vias, 'Leave the pads whose vias they name out with exclude_pads')}",
                                     drc_compare.new_finding_mismatches(new, name))
    net_groups.refuse_opened(before["groups"], after["groups"], name)
    if "left_out" in entry:  # a grid can have thousands of vias: the uuids are what the checks after it need
        added = {"vias_added_count": len(vias), "via_uuids": [v["uuid"] for v in vias], "left_out": entry["left_out"]}
    else:
        added = {"vias_added": vias, "pads_covered": [c | {"path_mm": round(reached[c["uuid"]], 2)} for c in entry["covered"]], "without_via": entry["without_via"]}
    return {**added,
            "fill_area_change": [{"net": c["net"], "layer": c["layer"], "zone": c["zone"], "change_mm2": round(c["after"] - c["before"], 4)}
                                 | ({"loss_possible": True} if c["loss_possible"] else {})
                                 for c in change if c["loss_possible"] or round(c["after"] - c["before"], 4)],
            "unconnected_after": {n: len(p) for n, p in sorted(after["unconnected"].items()) if p}}


@drc_compare.names_checks_off(links=True, judged=("via_dangling",))
def confirm_pad_stitching_vias(pcb_path: str | Path, revision_token: str, *, fill: Any = None, drc: Any = None) -> dict:
    """Apply a proposal onto a new revision, refill, reload and verify before it is moved into place."""
    src = Path(pcb_path)
    if refused := rule_files.refusal(src, _WHAT):
        return refused
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the pad stitching"):
        return _error(problem)
    built = checkpoint.build_revision(out_dir, source_pcb=src, write=lambda tmp: _write(src, entry, tmp, fill, drc), verify=_verify,
                                      success="stitched", before_verified="the stitching failed before a revision was verified", note=_KEPT)
    if built["status"] == "stitched":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
    return built
