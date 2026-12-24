"""Quick copper check of only the items a stage changed (GitHub issue 382). Read-only, not a gate.

The changed items (uuids of tracks, arcs, vias, pads, zones or footprints, or the uuids a confirm result
names) are measured against all foreign copper and every hole, with real shapes read from the raw tokens
(hard rule 2): a track is its centre line with round caps of half its width, a via or round pad a disc, an
oval pad or slot a stadium, a roundrect its shrunk rectangle plus the corner radius; rect, chamfered,
trapezoid and custom pads are their bounding rectangle (larger than the copper, so they can only flag more).
The distance between two shapes is the distance between their cores less both radii, which is exact for
discs, stadiums and rounded corners.

Required clearance per pair, in the order KiCad's rule engine resolves it (behaviour ported from
pcbnew/drc/drc_engine.cpp and drc_test_provider_copper_clearance.cpp):
1. a pad's or footprint's own clearance (the larger of the two items') is an override: it decides alone, before
   any custom rule or net class, and can lower the class value, but never below the board's ``min_clearance``
   (copper) or ``min_hole_clearance`` (copper against a hole);
2. otherwise a custom rule of the project's ``.kicad_dru``, in file order: one whose condition holds for the
   two nets replaces the values before it; one that may hold (``dru.matches`` gives None, or it is limited to a
   layer) adds its value as a candidate;
3. otherwise the larger net-class clearance of the two nets, never below ``min_clearance``; copper against a
   hole of another net uses ``min_hole_clearance``.
Below every candidate is a violation, at or above every candidate is clear, between them is
``rule_dependent`` (never clear). KiCad subtracts its DRC epsilon before comparing; this check does not, so it
flags at most one epsilon more than DRC.

Fail closed (P9): a uuid not found is an error, and so is a confirm result that names no uuid; an unreadable
project, net class or rules file, copper graphics on a copper layer, or a zone with no stored fill on one of
its copper layers makes the result ``incomplete``. The full
DRC (``pcb_run_drc``) and ``verify_board`` still decide; this result is never evidence of done.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from boardproof import dru, raw_geometry, write_layer

NOT_A_GATE = (
    "A quick pre-check of the changed items only, not a gate: the full DRC (pcb_run_drc) and verify_board still decide. "
    "It reads the stored zone fill, does not apply KiCad's DRC epsilon (it may flag up to one epsilon more), and does not check "
    "hole-to-hole, edge, courtyard, silk or creepage rules, net ties or copper graphics."
)
ROW_LIMIT = 200
_ARC_TOL = 1e-4  # mm: the arc polyline's largest sagitta; subtracted from every distance to an arc
_COPPER_GRAPHICS = {"gr_line", "gr_rect", "gr_circle", "gr_arc", "gr_poly", "gr_curve", "gr_text", "gr_text_box",
                    "fp_line", "fp_rect", "fp_circle", "fp_arc", "fp_poly", "fp_curve", "fp_text", "fp_text_box"}


class _Item:
    __slots__ = ("uuid", "kind", "net", "owner", "shapes", "holes", "local_clearance", "arc")

    def __init__(self, uuid: str, kind: str, net: str, owner: str = "") -> None:
        self.uuid, self.kind, self.net, self.owner = uuid, kind, net, owner
        self.shapes: list[tuple[str, Any, float]] = []  # (copper layer, core geometry, radius)
        self.holes: list[tuple[list[str] | None, Any, float]] = []  # (layers or None for all, core, radius)
        self.local_clearance: float | None = None
        self.arc = False


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason, "note": NOT_A_GATE}


def _num(node: Any, name: str, index: int = 0) -> float:
    child = node.find(name)
    if child is None or len(child.values) <= index:
        raise raw_geometry.RawGeometryError(f"({node.name} ...) has no ({name} ...) value {index}")
    return raw_geometry.num(child.values[index], f"({node.name} {name})")


def _xy(node: Any, name: str) -> tuple[float, float]:
    return _num(node, name, 0), _num(node, name, 1)


def _stadium(centre: tuple[float, float], size: tuple[float, float], angle: float) -> tuple[Any, float]:
    """An oval (KiCad: a stadium) as a core segment plus radius."""
    from shapely.geometry import LineString, Point

    w, h = size
    r = min(w, h) / 2
    half = (max(w, h) - min(w, h)) / 2
    if half <= 1e-9:
        return Point(centre), r
    a, b = ((-half, 0.0), (half, 0.0)) if w >= h else ((0.0, -half), (0.0, half))
    return LineString([raw_geometry.place(centre, angle, a), raw_geometry.place(centre, angle, b)]), r


def _rect(centre: tuple[float, float], size: tuple[float, float], angle: float) -> Any:
    from shapely.geometry import LineString, Point, Polygon

    w, h = size
    if w <= 1e-9 and h <= 1e-9:
        return Point(centre)
    corners = [raw_geometry.place(centre, angle, (sx * w / 2, sy * h / 2)) for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
    if w <= 1e-9 or h <= 1e-9:
        return LineString(corners[:2] if h <= 1e-9 else [corners[0], corners[3]])
    return Polygon(corners)


def _pad_shape(pad: raw_geometry.PadGeometry, copper: raw_geometry.PadCopper) -> tuple[Any, float]:
    from shapely.geometry import Point

    centre = raw_geometry.place(pad.at_mm, pad.angle_deg, pad.offset_mm)
    w, h = copper.size_mm
    if copper.shape == "circle":
        return Point(centre), w / 2
    if copper.shape == "oval":
        return _stadium(centre, (w, h), pad.angle_deg)
    if copper.shape == "roundrect" and not pad.chamfered:
        r = pad.rratio * min(w, h)
        return _rect(centre, (w - 2 * r, h - 2 * r), pad.angle_deg), r
    if copper.shape == "trapezoid":  # a side can grow by its delta (< the size): twice the box holds it
        return _rect(centre, (2 * w, 2 * h), pad.angle_deg), 0.0
    if copper.shape == "custom" and pad.custom_box is not None:
        x0, y0, x1, y1 = pad.custom_box
        half_w = max(w / 2, abs(x0), abs(x1))
        half_h = max(h / 2, abs(y0), abs(y1))
        return _rect(centre, (2 * half_w, 2 * half_h), pad.angle_deg), 0.0
    return _rect(centre, (w, h), pad.angle_deg), 0.0  # rect, chamfered roundrect, unknown: the bounding box


def _drill(node: Any, at: tuple[float, float], angle: float) -> tuple[Any, float] | None:
    """A pad's raw ``(drill [oval] w [h] (offset ..))`` hole at the pad's (at): None without a drill."""
    from shapely.geometry import Point

    drill = node.find("drill")
    if drill is None:
        return None
    vals = [c.value for c in drill.children if c.is_atom and c.value != "oval"]  # not the (offset ..): an SMD pad can carry that alone
    sizes = [raw_geometry.num(v, "(drill)") for v in vals[:2]]
    if not sizes or sizes[0] <= 0:
        return None
    if len(sizes) == 2 and "oval" in [str(v) for v in drill.values]:
        return _stadium(at, (sizes[0], sizes[1]), angle)
    return Point(at), sizes[0] / 2


def _arc_points(s, m, e) -> list[tuple[float, float]]:
    d = 2 * (s[0] * (m[1] - e[1]) + m[0] * (e[1] - s[1]) + e[0] * (s[1] - m[1]))
    if abs(d) < 1e-12:
        return [s, e]
    ux = ((s[0] ** 2 + s[1] ** 2) * (m[1] - e[1]) + (m[0] ** 2 + m[1] ** 2) * (e[1] - s[1]) + (e[0] ** 2 + e[1] ** 2) * (s[1] - m[1])) / d
    uy = ((s[0] ** 2 + s[1] ** 2) * (e[0] - m[0]) + (m[0] ** 2 + m[1] ** 2) * (s[0] - e[0]) + (e[0] ** 2 + e[1] ** 2) * (m[0] - s[0])) / d
    r = math.hypot(s[0] - ux, s[1] - uy)
    a0, am, a1 = (math.atan2(p[1] - uy, p[0] - ux) for p in (s, m, e))
    tau = 2 * math.pi
    sweep = -((a0 - a1) % tau) if (am - a0) % tau > (a1 - a0) % tau else (a1 - a0) % tau
    step = 2 * math.acos(max(-1.0, 1 - _ARC_TOL / r)) if r > _ARC_TOL else math.pi
    n = max(2, int(abs(sweep) / step) + 1)
    return [(ux + r * math.cos(a0 + sweep * i / n), uy + r * math.sin(a0 + sweep * i / n)) for i in range(n + 1)]


def _read_items(root: Any, notes: list[str]) -> tuple[dict[str, _Item], dict[str, list[str]], list[str]]:
    """uuid -> item, footprint uuid -> the item uuids of every footprint that has it, and the board's copper layer names."""
    from shapely.geometry import LineString, Point, Polygon

    table = raw_geometry.net_table(root)
    copper = raw_geometry.board_copper_layers(root)
    if copper is None:
        raise raw_geometry.RawGeometryError("the board has no (layers ...) table")
    layers = [name for name, _ in copper]
    items: dict[str, _Item] = {}
    groups: dict[str, list[str]] = {}

    def add(item: _Item) -> None:
        if not item.uuid:
            notes.append(f"a {item.kind} without a uuid is checked as foreign copper but cannot be named as changed")
            item.uuid = f"no-uuid-{len(items)}"
        if item.uuid in items:
            raise raw_geometry.RawGeometryError(f"uuid {item.uuid} is carried by two items")
        items[item.uuid] = item

    for fp in [c for c in root.children if not c.is_atom and c.name == "footprint"]:
        ref = raw_geometry.reference_of(fp)
        x, y, angle = raw_geometry.at_of(fp, f"footprint {ref}")
        fp_uuid = raw_geometry.direct_uuid(fp)
        members: list[str] = []
        local = [c for c in fp.children if not c.is_atom and c.name == "clearance" and c.values]
        fp_clear = raw_geometry.num(local[0].values[0], "footprint clearance") if local else None
        for node in [c for c in fp.children if not c.is_atom and c.name == "pad"]:
            pad = raw_geometry.read_pad(node, (x, y), angle, f"footprint {ref}", copper)
            item = _Item(pad.uuid, "pad", raw_geometry.net_name(node, table), f"{ref} pad {pad.number}")
            own = [c for c in node.children if not c.is_atom and c.name == "clearance" and c.values]
            if own:
                item.local_clearance = raw_geometry.num(own[0].values[0], "pad clearance")
            elif fp_clear is not None:
                item.local_clearance = fp_clear
            if pad.carries_copper:
                for layer in layers:
                    try:
                        entry = pad.copper_on(layer)
                    except raw_geometry.RawGeometryError:
                        named = layer in pad.layers or "*.Cu" in pad.layers or ("F&B.Cu" in pad.layers and layer in ("F.Cu", "B.Cu"))
                        if not named:
                            continue
                        # unresolved flashing (remove_unused_layers, a padstack gap): the largest entry, which can only flag more
                        entry = max(pad.copper, key=lambda c: c.size_mm[0] * c.size_mm[1])
                    core, r = _pad_shape(pad, entry)
                    item.shapes.append((layer, core, r))
            hole = _drill(node, pad.at_mm, pad.angle_deg)
            if hole is not None:
                item.holes.append((None, *hole))
            add(item)
            members.append(item.uuid)
        if fp_uuid:
            groups.setdefault(fp_uuid, []).extend(members)  # footprints may share a uuid: all are checked (issue 606)

    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc", "via"):
            continue
        item = _Item(raw_geometry.direct_uuid(node), {"segment": "track"}.get(node.name, node.name), raw_geometry.net_name(node, table))
        if node.name == "via":
            at, size = _xy(node, "at"), _num(node, "size")
            span = node.find("layers")
            names = [str(v) for v in span.values] if span is not None and span.values else [layers[0], layers[-1]]
            if names[0] not in layers or names[-1] not in layers:
                raise raw_geometry.RawGeometryError(f"via {item.uuid} names layers {names} that the board lacks")
            lo, hi = sorted(layers.index(n) for n in (names[0], names[-1]))
            on = layers[lo: hi + 1]
            item.shapes = [(layer, Point(at), size / 2) for layer in on]
            item.holes.append((on, Point(at), _num(node, "drill") / 2))
        else:
            layer_node = node.find("layer")
            layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
            pts = [_xy(node, "start"), _xy(node, "end")]
            if node.name == "arc":
                pts = _arc_points(_xy(node, "start"), _xy(node, "mid"), _xy(node, "end"))
                item.arc = True
            core = Point(pts[0]) if pts[0] == pts[-1] and len(pts) == 2 else LineString(pts)
            item.shapes.append((layer, core, _num(node, "width") / 2))
        add(item)

    zone_nodes = [(z, None) for z in root.children if not z.is_atom and z.name == "zone"]
    for fp in [c for c in root.children if not c.is_atom and c.name == "footprint"]:
        zone_nodes += [(z, raw_geometry.direct_uuid(fp)) for z in fp.children if not z.is_atom and z.name == "zone"]
    for node, fp_uuid in zone_nodes:
        if node.find("keepout") is not None:
            continue
        item = _Item(raw_geometry.direct_uuid(node), "zone", raw_geometry.net_name(node, table))
        for fill in [c for c in node.children if not c.is_atom and c.name == "filled_polygon"]:
            layer = fill.find("layer")
            pts = fill.find("pts")
            if layer is None or pts is None:
                continue
            ring = [(raw_geometry.num(p.values[0], "fill x"), raw_geometry.num(p.values[1], "fill y")) for p in pts.children if not p.is_atom and p.name == "xy"]
            if len(ring) >= 3:
                item.shapes.append((str(layer.values[0]), Polygon(ring).buffer(0), 0.0))
        declared: set[str] = set()
        for tag in ("layer", "layers"):
            found = node.find(tag)
            for v in (found.values if found is not None else []):
                name = str(v)
                declared |= set(layers) if name == "*.Cu" else {"F.Cu", "B.Cu"} & set(layers) if name == "F&B.Cu" else {name} & set(layers)
        missing = sorted(declared - {s[0] for s in item.shapes})
        if missing:  # unknown copper there: its distance to anything is not measured (P9)
            name = node.find("name")
            label = str(name.values[0]) if name is not None and name.values else ""
            notes.append(f"zone {label} {item.uuid or '(no uuid)'} has no stored fill on {missing}: refill it, its copper is not checked")
        add(item)
        if fp_uuid in groups:
            groups[fp_uuid].append(item.uuid)

    stack = [root]
    graphics = 0
    while stack:
        node = stack.pop()
        for child in node.children:
            if child.is_atom:
                continue
            if child.name in _COPPER_GRAPHICS:
                layer = child.find("layer")
                if layer is not None and layer.values and str(layer.values[0]).endswith(".Cu"):
                    graphics += 1
            elif child.name in ("footprint",):
                stack.append(child)
    if graphics:
        notes.append(f"{graphics} copper graphic(s) or text on a copper layer are not checked")
    return items, groups, layers


def _confirm_uuids(result: Any) -> list[str]:
    """Every uuid a confirm result names under a key "uuid", "uuids" or "*_uuid(s)", except under keys for removed items."""
    found: list[str] = []

    def walk(value: Any, key: str = "") -> None:
        if key.startswith(("remov", "delet")):
            return
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, str(k))
        elif isinstance(value, list):
            for v in value:
                walk(v, key)
        elif isinstance(value, str) and (key == "uuid" or key.endswith(("_uuid", "uuids"))):
            found.append(value)

    walk(result)
    return found


class PairClearances:
    """The clearance KiCad requires between two items, from the board's own project and custom rules (the order is
    in the module docstring). Raises when the project cannot be read; what stays unresolved is appended to
    ``incomplete``. Shared with ``testpoint_placement`` (issue 522)."""

    def __init__(self, src: Path, incomplete: list[str]) -> None:
        from boardproof import board_rules

        self.data = board_rules._read_project(src.with_suffix(".kicad_pro"))
        self.board_min = board_rules._constraint_before(self.data, "min_clearance")[0] or 0.0
        self.hole_min = board_rules._constraint_before(self.data, "min_hole_clearance")[0] or 0.0
        self.incomplete = incomplete
        rules: list[dru.Rule] = []
        dru_path = src.with_suffix(dru.DRU_SUFFIX)
        if dru_path.is_file():
            try:
                rules, _version, problems = dru.parse(dru_path.read_bytes().decode("utf-8"))  # bytes: a lone CR is no line end for KiCad
            except Exception as exc:  # noqa: BLE001
                rules, problems = [], [str(exc)]
            if problems:
                incomplete.append(f"the custom rules file is not readable as KiCad loads it: {problems}")
        self.rules = rules
        self.copper_rules = [(r, r.clearance()) for r in rules if r.clearance() is not None and r.clearance().min_mm is not None]
        self.hole_rules = [(r, c) for r in rules for c in r.constraints if c.kind == "hole_clearance" and c.min_mm is not None]
        self._ctx: dict[str, Any] = {}

    def ctx(self, net: str) -> Any:
        from boardproof import board_rules

        if net not in self._ctx:
            try:
                chain = tuple(board_rules._netclass_chain(self.data, net))
                value = board_rules._net_value(self.data, net, "clearance")[0]
                self._ctx[net] = (dru.NetCtx(net, chain), value)
            except Exception as exc:  # noqa: BLE001 - an unresolved class is no clearance at all
                self._ctx[net] = (None, None)
                self.incomplete.append(f"net {net!r}: net class not resolved: {exc}")
        return self._ctx[net]

    def candidates(self, a: _Item, b: _Item, hole: bool) -> tuple[list[tuple[float, str]], bool] | None:
        """(clearance, source) candidates, and whether a custom rule may apply; None: unresolved."""
        (ca, va), (cb, vb) = self.ctx(a.net), self.ctx(b.net)
        if ca is None or cb is None:
            return None
        floor = self.hole_min if hole else self.board_min
        # drc_engine.cpp: a pad's or footprint's own clearance (the larger of the two items') is returned before
        # any custom rule or net class is read; it can lower the class value, never below the board minimum
        override = max((v for v in (a.local_clearance, b.local_clearance) if v), default=0.0)
        if override > 0:
            return [(max(override, floor), "local clearance override" if override >= floor else
                     ("board min_hole_clearance" if hole else "board min_clearance"))], False
        if hole:
            base = [(self.hole_min, "board min_hole_clearance")]
            pool = self.hole_rules
        else:
            cls = max(v for v in (va, vb, 0.0) if v is not None)
            base = [(max(cls, self.board_min), "net class clearance" if cls >= self.board_min else "board min_clearance")]
            pool = self.copper_rules
        ruled = False
        for rule, constraint in pool:  # file order: a later rule that holds overrides the ones before (drc_engine.cpp)
            hit = None if rule.layer else dru.matches(rule.condition, ca, cb)
            if hit is False:
                continue
            value = (max(constraint.min_mm, floor), f"custom rule {rule.name!r}")
            base = [value] if hit is True else [*base, value]
            ruled = True
        return base, ruled

    def reach(self, items: Any) -> float:
        """The largest clearance any pair of ``items`` can need."""
        items = list(items)
        return max([self.board_min, self.hole_min] + [c.min_mm for _r, c in self.copper_rules + self.hole_rules]
                   + [v for v in (self.ctx(it.net)[1] for it in items) if v is not None]
                   + [it.local_clearance for it in items if it.local_clearance is not None])


def check_changed_copper(pcb_path: str | Path, uuids: list[str] | None = None, confirm_result: dict | None = None) -> dict:
    from shapely import STRtree

    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    wanted = list(uuids or [])
    if confirm_result is not None:
        if not isinstance(confirm_result, dict):
            return _error("confirm_result must be the dict a confirm tool returned")
        named = _confirm_uuids(confirm_result)
        if not named:  # a confirm result in another shape must not pass as "nothing changed"
            return _error('confirm_result names no uuid under a "uuid", "*_uuid" or "*uuids" key; pass the changed items as uuids')
        wanted += named
    if not all(isinstance(u, str) and u for u in wanted):
        return _error("uuids must be non-empty strings")
    wanted = list(dict.fromkeys(wanted))
    if not wanted:
        return _error("no changed items: give uuids or a confirm_result that names uuids")

    notes: list[str] = []
    incomplete: list[str] = []
    try:
        items, groups, layers = _read_items(write_layer.load(src), notes)
    except Exception as exc:  # noqa: BLE001 - geometry not read is no check at all
        return _error(f"could not read the board's copper from the raw tokens: {exc}")
    incomplete += [n for n in notes if "copper graphic" in n or "no stored fill" in n]

    changed: list[str] = []
    missing = []
    for u in wanted:
        named = [u] * (u in items) + groups.get(u, [])  # an item and a footprint may share the uuid: both are checked
        changed += named
        if u not in items and u not in groups:
            missing.append(u)
    if missing:
        return _error(f"uuids not found on the board (a changed item is never skipped): {missing}")
    changed = list(dict.fromkeys(changed))

    try:
        clearances = PairClearances(src, incomplete)
    except Exception as exc:  # noqa: BLE001
        return _error(f"could not read the project's rules: {exc}")
    candidates, reach = clearances.candidates, clearances.reach(items.values())
    max_r = max([r for it in items.values() for _l, _c, r in it.shapes] + [r for it in items.values() for _l, _c, r in it.holes] + [0.0])

    per_layer: dict[str, list[tuple[Any, _Item, float]]] = {}
    holes: list[tuple[list[str] | None, Any, _Item, float]] = []
    for it in items.values():
        for layer, core, r in it.shapes:
            per_layer.setdefault(layer, []).append((core, it, r))
        for on, core, r in it.holes:
            holes.append((on, core, it, r))
    trees = {layer: STRtree([s[0] for s in shapes]) for layer, shapes in per_layer.items()}
    hole_tree = STRtree([h[1] for h in holes]) if holes else None

    violations: list[dict] = []
    dependent: list[dict] = []
    seen: set[tuple] = set()
    checked = 0

    def judge(a: _Item, b: _Item, layer: str, distance: float, hole: str | None) -> None:
        nonlocal checked
        key = (tuple(sorted((a.uuid, b.uuid))), layer, hole)
        if key in seen:
            return
        seen.add(key)
        checked += 1
        found = candidates(a, b, hole is not None)
        if found is None:
            dependent.append(_row(a, b, layer, distance, hole, None, "net class not resolved"))
            return
        values, _ruled = found
        hi = max(values)
        lo = min(values)
        if distance >= hi[0]:
            return
        if distance < lo[0]:
            violations.append(_row(a, b, layer, distance, hole, hi, None))
        else:
            dependent.append(_row(a, b, layer, distance, hole, hi, "a custom rule whose condition may hold sets a different clearance", values))

    for uuid in changed:
        a = items[uuid]
        for layer, core, r in a.shapes:
            if layer not in trees:
                continue
            shapes = per_layer[layer]
            for idx in trees[layer].query(core, predicate="dwithin", distance=r + max_r + reach):
                other_core, b, rb = shapes[int(idx)]
                if b is a or (b.net == a.net and a.net != ""):
                    continue
                d = core.distance(other_core) - r - rb - (_ARC_TOL if a.arc or b.arc else 0.0)
                judge(a, b, layer, d, None)
            if hole_tree is not None:  # this copper against foreign holes on this layer
                for idx in hole_tree.query(core, predicate="dwithin", distance=r + max_r + reach):
                    on, hcore, b, rb = holes[int(idx)]
                    if b is a or (b.net == a.net and a.net != "") or (on is not None and layer not in on):
                        continue
                    judge(a, b, layer, core.distance(hcore) - r - rb, "other")
        for on, hcore, rh in a.holes:  # this item's holes against foreign copper
            for layer in on or layers:
                if layer not in trees:
                    continue
                shapes = per_layer[layer]
                for idx in trees[layer].query(hcore, predicate="dwithin", distance=rh + max_r + reach):
                    other_core, b, rb = shapes[int(idx)]
                    if b is a or (b.net == a.net and a.net != ""):
                        continue
                    judge(a, b, layer, hcore.distance(other_core) - rh - rb, "changed")

    violations.sort(key=lambda v: v["distance_mm"])
    dependent.sort(key=lambda v: v["distance_mm"] if v["distance_mm"] is not None else 0.0)
    status = "incomplete" if incomplete else "complete"
    return {
        "status": status,
        "gate": "not_a_gate",
        "note": NOT_A_GATE,
        "summary": {"changed_items": len(changed), "pairs_checked": checked, "violations": len(violations), "rule_dependent": len(dependent)},
        "violations": violations[:ROW_LIMIT],
        "rule_dependent": dependent[:ROW_LIMIT],
        "truncated": len(violations) > ROW_LIMIT or len(dependent) > ROW_LIMIT,
        "incomplete_reasons": incomplete,
        "notes": [n for n in notes if n not in incomplete],
    }


def _row(a: _Item, b: _Item, layer: str, distance: float, hole: str | None, req: tuple[float, str] | None, why: str | None,
         values: list | None = None) -> dict:
    row = {
        "kind": "hole_clearance" if hole else "clearance",
        "layer": layer,
        "distance_mm": round(distance, 4),
        "required_mm": round(req[0], 4) if req else None,
        "source": req[1] if req else None,
        "changed": {"uuid": a.uuid, "kind": a.kind, "net": a.net, "owner": a.owner or None},
        "other": {"uuid": b.uuid, "kind": b.kind, "net": b.net, "owner": b.owner or None},
    }
    if hole:
        row["hole_of"] = hole
    if why:
        row["reason"] = why
    if values:
        row["candidates"] = [{"clearance_mm": round(v, 4), "source": s} for v, s in values]
    return row
