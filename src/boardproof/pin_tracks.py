"""``add_traces`` specs from pad to pad (issue 925), or to a place on a track of a net: ``{"from": "U4.12", "to": "R5.1", "via": [...]}`` becomes straight
``{start, end, width_mm, layer, net}`` segments in the board-local frame of ``add_traces``. Read-only.

Nothing is guessed: a pad name that names no pad or more than one, a pad whose copper on the layer is not proven or
does not hold the pad's own point, pads of two nets and a net class width that cannot be read each refuse the spec by
name. A pad's place is read from the raw tokens (``raw_geometry.read_pad``, hard rule 2).
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from boardproof import copper_path_check, raw_geometry, rule_files, spec_check
from boardproof.edge_loops import point_in_ring, point_segment_distance

Point = tuple[float, float]
_EPS = 2e-6  # mm: two coordinates this close are one (KiCad stores 1 nm)
BENDS = ("straight_first", "diagonal_first", "direct")
_REACH = 0.5  # mm: how far from "near" a track end is looked for
_SAME = 0.01  # mm: two places of tracks that are this close to equally near are not told apart


def _end(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return None
    if isinstance(value, Mapping):
        if set(value) == {"net", "near"} and spec_check.text(value["net"]) is None and spec_check.point(value["near"]) is None:
            return None
    elif spec_check.point(value) is None:
        return None
    return 'a pad name such as "U4.12", a point [x, y] or a place on a track {"net": "GND", "near": [x, y]}'


def _waypoint(value: Any) -> bool:
    if isinstance(value, Mapping):
        return bool(value) and set(value) <= {"dx", "dy"} and all(spec_check.number(v) is None for v in value.values())
    return spec_check.point(value) is None


def _waypoints(value: Any) -> str | None:
    if isinstance(value, (list, tuple)) and all(map(_waypoint, value)):
        return None
    return 'a list of points [x, y] or steps such as {"dx": 1.2} or {"dx": 1, "dy": -1}'


SHAPE = {
    "from": spec_check.need(_end),
    "to": spec_check.need(_end),
    "via": spec_check.may(_waypoints),
    "bend": spec_check.may(spec_check.one_of(*BENDS)),
    "width_mm": spec_check.may(spec_check.positive),
    "layer": spec_check.may(spec_check.text),
    "net": spec_check.may(spec_check.text, null=True),
}


def is_pin_spec(spec: Any) -> bool:
    return isinstance(spec, Mapping) and ("from" in spec or "to" in spec)


class _Refused(Exception):
    pass


class _Board:
    def __init__(self, src: Path, root: Any, origin: Point) -> None:
        rows = raw_geometry.board_copper_layers(root)
        if not rows:
            raise _Refused("the board has no copper rows in its (layers ...) table")
        self.src, self.origin, self.rows, self.root = src, origin, rows, root
        self.layers = [name for name, _ in rows]
        self.table = raw_geometry.net_table(root)
        self.pads: dict[str, list[tuple[Any, Any, str]]] = {}
        for footprint in (c for c in root.children if not c.is_atom and c.name == "footprint"):
            ref = raw_geometry.reference_of(footprint)
            for node in (c for c in footprint.children if not c.is_atom and c.name == "pad"):
                number = str(node.values[0]) if node.values else ""
                if ref and number:
                    self.pads.setdefault(f"{ref}.{number}", []).append((footprint, node, ref))
        self._project: Any = None

    def local(self, page: Point) -> Point:
        return round(page[0] - self.origin[0], 6), round(page[1] - self.origin[1], 6)

    def pad(self, name: str) -> tuple[Any, str]:
        """``(PadGeometry, net)`` of the one pad called ``name``."""
        found = self.pads.get(name, [])
        if not found:
            raise _Refused(f"there is no pad {name!r} on this board{spec_check.did_you_mean(name, self.pads)}")
        x_y = []
        for footprint, node, ref in found:
            x, y, angle = raw_geometry.at_of(footprint, f"footprint {ref}")
            x_y.append((raw_geometry.read_pad(node, (x, y), angle, f"footprint {ref}", self.rows), raw_geometry.net_name(node, self.table)))
        if len(found) > 1:
            places = ", ".join(str(list(self.local(pad.at_mm))) for pad, _ in x_y[:6])
            raise _Refused(f"{name!r} names {len(found)} pads (at {places}): give the point instead of the name")
        return x_y[0]

    def on_track(self, net: str, layer: str, near: Point) -> Point:
        """The one point of the centre line of a straight track of ``net`` on ``layer`` that is nearest to ``near``
        (board-local), among the tracks the board has before this call."""
        at = (near[0] + self.origin[0], near[1] + self.origin[1])
        what = f"net {net!r} on {layer}"
        found: list[tuple[float, Point]] = []
        for node in (c for c in self.root.children if not c.is_atom and c.name in ("segment", "arc")):
            if raw_geometry.net_name(node, self.table) != net:
                continue
            named = [str(v) for tag in ("layer", "layers") if (child := raw_geometry.child(node, tag)) is not None for v in child.values]
            on = [name for name in named if name in self.layers]  # (layers "F.Cu" "F.Mask"): with a solder mask opening
            if len(on) != 1:
                raise _Refused(f"a track of net {net!r} names no one copper layer of the board ({named}): give a point")
            if on[0] != layer:
                continue
            ends = []
            for key in ("start", "end") if node.name == "segment" else ("start", "mid", "end"):
                point = raw_geometry.child(node, key)
                if point is None or len(point.values) < 2:
                    raise _Refused(f"a track of {what} has no readable ({key} x y): give a point")
                ends.append((raw_geometry.num(point.values[0], key), raw_geometry.num(point.values[1], key)))
            if node.name == "arc":
                line = copper_path_check.arc_points(*ends, 0.001)
                if any(point_segment_distance(at, a, b) <= _REACH for a, b in zip(line, line[1:], strict=False)):
                    raise _Refused(f"an arc of {what} lies within {_REACH} mm of {list(near)}: only straight tracks are read, give a point")
                continue
            (ax, ay), (bx, by) = ends
            dx, dy = bx - ax, by - ay
            share = 0.0 if not (dx or dy) else min(1.0, max(0.0, ((at[0] - ax) * dx + (at[1] - ay) * dy) / (dx * dx + dy * dy)))
            point = (ax + share * dx, ay + share * dy)
            found.append((math.dist(at, point), point))
        best = min(found, default=(math.inf, at))
        if best[0] > _REACH:
            raise _Refused(f"no straight track of {what} lies within {_REACH} mm of {list(near)}")
        others = [point for distance, point in found if distance <= best[0] + _SAME and math.dist(point, best[1]) > _SAME]
        if others:
            places = ", ".join(str(list(self.local(point))) for point in (best[1], *others[:3]))
            raise _Refused(f"tracks of {what} are equally near to {list(near)}, at {places}: give a near closer to one")
        return self.local(best[1])

    def width(self, net: str) -> tuple[float, str]:
        """The track width of the net's class and that class's name."""
        from boardproof import board_rules

        if self._project is None:
            self._project = rule_files.load_applied(self.src.with_suffix(".kicad_pro"))
        data, why = self._project
        if data is None:
            raise _Refused(f"the net class width cannot be read ({why}): give width_mm")
        try:
            value, name = board_rules._net_value(data, net, "track_width")
        except Exception as exc:  # noqa: BLE001 - an unresolved class is no width
            raise _Refused(f"the net class width of net {net!r} cannot be read ({exc}): give width_mm") from exc
        if value is None or spec_check.positive(value) is not None:
            raise _Refused(f"no net class gives net {net!r} a track width: give width_mm")
        return value, str(name)


def _holds(pad: Any, layer: str, what: str) -> None:
    """Refuse unless the pad's own point lies in copper the pad surely has on ``layer``."""
    # the track connects there, so KiCad flashes the ring of a remove_unused_layers pad: that is not a reason to refuse
    flashed = dataclasses.replace(pad, remove_unused_layers=False)
    try:
        sure, _hold, _exact = copper_path_check.pad_items(flashed, layer, what)
    except raw_geometry.RawGeometryError as exc:
        raise _Refused(f"pad {what} has no proven copper on {layer}: {exc}") from exc
    x, y = pad.at_mm
    for shape in sure:
        if shape[0] == "poly":
            if point_in_ring((x, y), shape[1]):
                return
            continue
        points = shape[1] if len(shape[1]) > 1 else [shape[1][0], shape[1][0]]
        if any(point_segment_distance((x, y), a, b) <= shape[2] / 2 for a, b in zip(points, points[1:], strict=False)):
            return
    raise _Refused(f"the point of pad {what} is not proven to lie in its copper on {layer}: give a point instead of the name")


def _legs(a: Point, b: Point, bend: str) -> list[Point]:
    """The points after ``a`` up to ``b``: one straight segment, or an orthogonal and a 45 degree one."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    short = min(abs(dx), abs(dy))
    if bend == "direct" or short <= _EPS or abs(abs(dx) - abs(dy)) <= _EPS:
        return [b]
    diagonal = (math.copysign(short, dx), math.copysign(short, dy))
    if bend == "diagonal_first":
        corner = (a[0] + diagonal[0], a[1] + diagonal[1])
    else:
        corner = (b[0] - diagonal[0], b[1] - diagonal[1])
    return [(round(corner[0], 6), round(corner[1], 6)), b]


def _one(board: _Board, spec: Mapping) -> tuple[list[dict], dict]:
    names = {key: spec[key] for key in ("from", "to") if isinstance(spec[key], str)}
    pads = {key: board.pad(name) for key, name in names.items()}
    taps = {key: spec[key] for key in ("from", "to") if isinstance(spec[key], Mapping)}
    nets = {names[key]: net for key, (_, net) in pads.items()}
    nets |= {f"the track end of {key!r}": tap["net"] for key, tap in taps.items()}
    if len(set(nets.values())) > 1:
        raise _Refused("the ends are on different nets: " + ", ".join(f"{name} on {net or '(none)'!r}" for name, net in nets.items()))
    net = next(iter(nets.values()), spec.get("net") or "")
    if nets and not net:
        raise _Refused(f"pad {' and '.join(nets)} is on no net")
    if nets and spec.get("net") not in (None, net):
        raise _Refused(f"net {spec['net']!r} is not the net of the ends, {net!r}")

    layer, layer_from = spec.get("layer"), "spec"
    if layer is None:
        layer_from = "pads" if pads else "default"
        shared = list(board.layers)
        why: list[str] = []
        for key, (pad, _) in pads.items():
            on, refused = [], []
            for name in board.layers:
                try:
                    _holds(pad, name, names[key])
                    on.append(name)
                except _Refused as exc:
                    refused.append(str(exc))
            why += [] if on else refused[:1]
            shared = [name for name in shared if name in on]
        if "F.Cu" in shared:
            layer = "F.Cu"
        elif len(shared) == 1:
            layer = shared[0]
        else:
            raise _Refused("; ".join([f"give layer: the copper layers proven for {' and '.join(names.values())} are {shared}", *why]))
    for key, (pad, _) in pads.items():
        _holds(pad, layer, names[key])

    width, width_from = spec.get("width_mm"), "spec"
    if width is None:
        width, name = board.width(net)
        width_from = f"net class {name}"

    ends = {key: board.local(pads[key][0].at_mm) if key in pads
            else board.on_track(net, layer, (float(taps[key]["near"][0]), float(taps[key]["near"][1]))) if key in taps
            else (float(spec[key][0]), float(spec[key][1])) for key in ("from", "to")}
    stops = [ends["from"]]
    for waypoint in spec.get("via") or []:
        last = stops[-1]
        stops.append((round(last[0] + waypoint.get("dx", 0), 6), round(last[1] + waypoint.get("dy", 0), 6))
                     if isinstance(waypoint, Mapping) else (float(waypoint[0]), float(waypoint[1])))
    stops.append(ends["to"])
    if not all(math.isfinite(v) for stop in stops for v in stop):
        raise _Refused("the steps of via do not end at a finite point")

    points = [stops[0]]
    for i, (a, b) in enumerate(zip(stops, stops[1:], strict=False)):
        if math.dist(a, b) <= _EPS:
            raise _Refused(f"leg {i + 1} has no length: it starts and ends at {list(a)}")
        bend = spec.get("bend")
        if bend is None:  # a leg into a named pad that does not start at one ends straight
            enters_pad = i == len(stops) - 2 and "to" in pads
            leaves_pad = i == 0 and "from" in pads
            bend = "diagonal_first" if enters_pad and not leaves_pad else "straight_first"
        points += _legs(a, b, bend)

    segments = [{"start": list(a), "end": list(b), "width_mm": width, "layer": layer, "net": net or None}
                for a, b in zip(points, points[1:], strict=False)]
    row = {"from": spec["from"], "to": spec["to"], "net": net, "width_mm": width, "width_from": width_from,
           "layer": layer, "layer_from": layer_from, "points": [list(p) for p in points]}
    return segments, row


def expand(specs: list, src: Path, root: Any, origin: Point) -> tuple[list[tuple[int, dict]], list[dict], list[str]]:
    """``(segments as (index of the spec, segment spec), one row per pin spec, faults)``. A spec that is no pin spec
    goes through as it is. With a fault nothing of the call may be written."""
    segments: list[tuple[int, dict]] = []
    rows: list[dict] = []
    faults: list[str] = []
    board: _Board | None = None
    for i, spec in enumerate(specs):
        if not is_pin_spec(spec):
            segments.append((i, spec))
            continue
        if (problem := spec_check.problem(spec, SHAPE, f"specs[{i}]")) is not None:
            faults.append(problem)
            continue
        try:
            board = board or _Board(src, root, origin)
            drawn, row = _one(board, spec)
        except (_Refused, raw_geometry.RawGeometryError) as exc:
            faults.append(f"specs[{i}]: {exc}")
            continue
        segments += [(i, segment) for segment in drawn]
        rows.append({"spec": i, **row})
    return segments, rows, faults
