"""Quick copper check of only the items a stage changed (GitHub issue 382). Read-only, not a gate.

The changed items (uuids of tracks, arcs, vias, pads, zones or footprints, or the uuids a confirm result
names) are measured against all foreign copper and every hole, with real shapes read from the raw tokens
(hard rule 2): a track is its centre line with round caps of half its width, a via or round pad a disc, an
oval pad or slot a stadium, a roundrect its shrunk rectangle plus the corner radius, any other pad the copper of
``raw_geometry.pad_drawing``, each layer at its own offset. A pad that has only a box round its copper (an odd chamfer, a curve, a
rounded rectangle primitive) is clear where the box is; nearer it is ``rule_dependent``, never a violation. A pad whose copper is not
measured makes the result ``incomplete``.
The distance between two shapes is the distance between their cores less both radii, which is exact for
discs, stadiums and rounded corners.

Required clearance per pair, in the order KiCad's rule engine resolves it (behaviour ported from
pcbnew/drc/drc_engine.cpp and drc_test_provider_copper_clearance.cpp):
1. a pad's or footprint's own clearance (the larger of the two items') is an override: it decides alone, before
   any custom rule or net class, and can lower the class value, but never below the board's ``min_clearance``
   (copper) or ``min_hole_clearance`` (copper against a hole);
2. otherwise a custom rule of the project's ``.kicad_dru``, in file order: one whose condition holds for the
   two nets replaces the values before it; one that may hold (``dru.matches`` gives None, or it is limited to a
   layer) adds its value as a candidate; one that can match neither item (``dru.cannot_match``: item type,
   reference, library link) is left out;
3. otherwise the larger net-class clearance of the two nets, never below ``min_clearance``; copper against a
   hole of another net uses ``min_hole_clearance``.
Below every candidate is a violation, at or above every candidate is clear, between them is
``rule_dependent`` (never clear). KiCad subtracts its DRC epsilon before comparing; this check does not, so it
flags at most one epsilon more than DRC.

Items may share a uuid, and KiCad keeps it so (issue 575): each is an item of its own here, and a named uuid stands for every
item and footprint that has it, in any spelling KiCad reads as the same.

Fail closed (P9): a uuid not found is an error, and so is a confirm result that names no uuid; an unreadable
project or one KiCad does not apply as written, an unresolved net class, an unreadable rules file, copper graphics on a copper layer, or a zone with no stored fill on one of
its copper layers or with a copper layer name that is not proven makes the result ``incomplete``. The full
DRC (``pcb_run_drc``) and ``verify_board`` still decide; this result is never evidence of done.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

from boardproof import dru, raw_geometry, rule_files, write_layer
from boardproof.raw_geometry import _as_one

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
    __slots__ = ("uuid", "kind", "net", "owner", "shapes", "holes", "local_clearance", "arc", "node", "parent", "at", "sharers", "boxed")

    def __init__(self, uuid: str, kind: str, net: str, owner: str = "", node: Any = None, parent: Any = None) -> None:
        self.uuid, self.kind, self.net, self.owner = uuid, kind, net, owner
        self.node, self.parent = node, parent  # the raw node, and the footprint it lies in
        self.at: tuple[float, float] | None = None  # page mm: a pad's or via's (at), a track's or arc's (start)
        self.sharers = 1  # how many copper items have this uuid, this one included
        self.shapes: list[tuple[str, Any, float]] = []  # (copper layer, core geometry, radius)
        self.holes: list[tuple[list[str] | None, Any, float]] = []  # (layers or None for all, core, radius)
        self.local_clearance: float | None = None
        self.arc = False
        self.boxed: set[str] = set()  # layers where a pad's shape is a box round its copper (``raw_geometry.pad_drawing``)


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


def piece_core(piece: raw_geometry.Piece) -> Any:
    """The core of a piece as shapely geometry, without its radius."""
    from shapely.geometry import LineString, Point, Polygon

    return Point(piece.points[0]) if len(piece.points) == 1 else Polygon(piece.points) if piece.filled else LineString(piece.points)


def pieces_area(pieces: Any, hold: bool = False) -> Any:
    """The area of pieces of copper; round edges are drawn by chords inside them, with ``hold`` outside them, at most ``_ARC_TOL`` off."""
    from shapely.ops import unary_union

    def area(p: raw_geometry.Piece) -> Any:
        if p.radius <= 0:
            return piece_core(p)
        half = math.acos(max(1 - _ARC_TOL / p.radius, 0.7)) / 1.01  # half the angle of a chord; the 1.01 covers the growth itself
        quad = math.ceil(math.pi / 4 / half)
        return piece_core(p).buffer(p.radius / math.cos(math.pi / 4 / quad) if hold else p.radius, quad_segs=quad)

    return unary_union([area(p) for p in pieces])


def _pad_shape(pad: raw_geometry.PadGeometry, *entries: raw_geometry.PadCopper) -> tuple[Any, float]:
    """All copper the pad may have by ``entries``, each at its own offset, as one core and radius. Raises
    ``raw_geometry.UnmeasuredCopper`` for an entry that is not measured."""
    pieces = list(dict.fromkeys(p for entry in entries for p in raw_geometry.pad_drawing(pad, entry).hold))
    return (piece_core(pieces[0]), pieces[0].radius) if len(pieces) == 1 else (pieces_area(pieces, hold=True), 0.0)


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


def _stored_ids(node: Any) -> list[str]:
    """Every uuid the node itself carries, as stored (an unquoted ``(tstamp 5E123456)`` is a number to the parser, so its text is read)."""
    found = [c.children[0].to_string().strip('"') for c in node.children if not c.is_atom and c.name in ("uuid", "tstamp") and c.values]
    return [uid for uid in found if uid]


def _ids(node: Any) -> list[str]:
    """The same in one spelling. KiCad writes one uuid per item; of several it takes the last, so here all of them count."""
    return [_as_one(uid) for uid in _stored_ids(node)]


def _read_items(root: Any, notes: list[str]) -> tuple[dict[str, _Item], dict[str, list[str]], list[str]]:
    """``(items, named, layers)``: every copper item under a key of its own, for each uuid in the form of ``_as_one`` the keys of
    every item it names (the items that carry it and those in a footprint that does), and the board's copper layer names.
    The key is the item's uuid unless another item carries it too: a shared uuid is no key, so looking it up finds nothing
    instead of one of the items (issue 575)."""
    from shapely.geometry import LineString, Point, Polygon

    table = raw_geometry.net_table(root)
    copper, layers = raw_geometry.board_copper_layers(root), raw_geometry.copper_stack(root)
    if copper is None:
        raise raw_geometry.RawGeometryError("the board has no (layers ...) table")
    everything: list[_Item] = []

    def add(item: _Item) -> None:
        own = _stored_ids(item.node)  # the text: the parser reads unquoted 5E1234 and 6E2345 both as infinity
        if not own:
            notes.append(f"a {item.kind} without a uuid is checked as foreign copper but cannot be named as changed")
        item.uuid = own[0] if own else f"no-uuid-{len(everything)}"
        everything.append(item)

    for fp in [c for c in root.children if not c.is_atom and c.name == "footprint"]:
        ref = raw_geometry.reference_of(fp)
        x, y, angle = raw_geometry.at_of(fp, f"footprint {ref}")
        local = [c for c in fp.children if not c.is_atom and c.name == "clearance" and c.values]
        fp_clear = raw_geometry.num(local[0].values[0], "footprint clearance") if local else None
        for node in [c for c in fp.children if not c.is_atom and c.name == "pad"]:
            pad = raw_geometry.read_pad(node, (x, y), angle, f"footprint {ref}", copper).whole()  # all copper there may be
            item = _Item(pad.uuid, "pad", raw_geometry.net_name(node, table), f"{ref} pad {pad.number}", node, fp)
            item.at = pad.at_mm
            own = [c for c in node.children if not c.is_atom and c.name == "clearance" and c.values]
            if own:
                item.local_clearance = raw_geometry.num(own[0].values[0], "pad clearance")
            elif fp_clear is not None:
                item.local_clearance = fp_clear
            if pad.carries_copper:
                for layer in layers:
                    try:
                        entries = (pad.copper_on(layer),)
                    except raw_geometry.RawGeometryError:
                        if not pad.may_be_on(layer):
                            continue
                        entries = pad.copper  # unresolved flashing (remove_unused_layers, a padstack gap): all of them, which can only flag more
                    core, r = _pad_shape(pad, *entries)
                    if not all(raw_geometry.pad_drawing(pad, entry).exact for entry in entries):
                        item.boxed.add(layer)
                    item.shapes.append((layer, core, r))
            hole = _drill(node, pad.at_mm, pad.angle_deg)
            if hole is not None:
                item.holes.append((None, *hole))
            add(item)

    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc", "via"):
            continue
        item = _Item(raw_geometry.direct_uuid(node), {"segment": "track"}.get(node.name, node.name), raw_geometry.net_name(node, table), node=node)
        if node.name == "via":
            at, size = _xy(node, "at"), _num(node, "size")
            item.at = at
            span = raw_geometry.child(node, "layers")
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
            item.at = pts[0]
            if node.name == "arc":
                pts = _arc_points(_xy(node, "start"), _xy(node, "mid"), _xy(node, "end"))
                item.arc = True
            core = Point(pts[0]) if pts[0] == pts[-1] and len(pts) == 2 else LineString(pts)
            item.shapes.append((layer, core, _num(node, "width") / 2))
        add(item)

    zone_nodes = [(z, None) for z in root.children if not z.is_atom and z.name == "zone"]
    for fp in [c for c in root.children if not c.is_atom and c.name == "footprint"]:
        zone_nodes += [(z, fp) for z in fp.children if not z.is_atom and z.name == "zone"]
    for node, parent in zone_nodes:
        if node.find("keepout") is not None:
            continue
        item = _Item(raw_geometry.direct_uuid(node), "zone", raw_geometry.net_name(node, table), node=node, parent=parent)
        for fill in [c for c in node.children if not c.is_atom and c.name == "filled_polygon"]:
            layer = fill.find("layer")
            pts = fill.find("pts")
            if layer is None or pts is None:
                continue
            ring = [(raw_geometry.num(p.values[0], "fill x"), raw_geometry.num(p.values[1], "fill y")) for p in pts.children if not p.is_atom and p.name == "xy"]
            if len(ring) >= 3:
                item.shapes.append((str(layer.values[0]), Polygon(ring).buffer(0), 0.0))
        stated = [str(v) for tag in ("layer", "layers") for found in [raw_geometry.child(node, tag)] if found is not None for v in found.values]
        try:
            declared = set(raw_geometry.zone_copper_layers(stated, layers))
        except raw_geometry.RawGeometryError as exc:
            declared = {name for name in layers if raw_geometry.pad_on_layer("smd", tuple(stated), name)}  # the proven ones
            notes.append(f"zone {item.uuid or '(no uuid)'}: {exc}, so its copper is not fully checked")
        missing = sorted(declared - {s[0] for s in item.shapes})
        if missing:  # unknown copper there: its distance to anything is not measured (P9)
            name = node.find("name")
            label = str(name.values[0]) if name is not None and name.values else ""
            notes.append(f"zone {label} {item.uuid or '(no uuid)'} has no stored fill on {missing}: refill it, its copper is not checked")
        add(item)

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
    carried = Counter(uid for item in everything for uid in set(_ids(item.node)))
    items: dict[str, _Item] = {}
    named: dict[str, list[str]] = {uid: [] for fp in root.children if not fp.is_atom and fp.name == "footprint" for uid in _ids(fp)}
    for n, item in enumerate(everything):
        own = set(_ids(item.node))
        item.sharers = max((carried[uid] for uid in own), default=1)
        key = item.uuid if item.sharers == 1 else f"{item.uuid} (item {n})"
        if key in items:
            raise raw_geometry.RawGeometryError(f"two items would be read as one: {key}")
        items[key] = item
        for uid in own | set(_ids(item.parent) if item.parent is not None else []):
            named.setdefault(uid, []).append(key)
    return items, named, layers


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


def _facts(item: _Item) -> dru.ItemCtx:
    kind = {"track": "Track", "arc": "Track", "via": "Via", "pad": "Pad", "zone": "Zone"}[item.kind]
    if item.parent is None:
        return dru.ItemCtx(kind, in_footprint=kind == "Pad")  # a pad without its footprint: its fields are unknown
    if kind != "Pad":
        return dru.ItemCtx(kind, True)  # a footprint's zone: not measured
    library = str(item.parent.values[0]) if item.parent.values else None
    return dru.ItemCtx(kind, True, raw_geometry.reference_of(item.parent) or None, library)


def required_words(row: dict) -> str:
    """The required distance of a row of ``check_changed_copper`` in words; never a missing number."""
    if row.get("candidates"):
        asked = ", ".join(f"{c['source']} {c['clearance_mm']} mm" for c in row["candidates"])
        return f"the required distance depends on a custom rule ({asked})"
    if row.get("required_mm") is None:
        return f"the required distance is not known: {row.get('reason') or 'not resolved'}"
    why = row.get("reason") or row.get("source")
    return f"required {row['required_mm']} mm" + (f" ({why})" if why else "")


class ProjectNotApplied(ValueError):
    """The project is unreadable or states a value KiCad is not shown to apply as written (``rule_files.load_applied``)."""


class PairClearances:
    """The clearance KiCad requires between two items, from the board's own project and custom rules (the order is
    in the module docstring). Raises when the project cannot be read; what stays unresolved is appended to
    ``incomplete``. Shared with ``testpoint_placement`` (issue 522)."""

    def __init__(self, src: Path, incomplete: list[str]) -> None:
        from boardproof import board_rules

        data, why = rule_files.load_applied(src.with_suffix(".kicad_pro"))
        if data is None:
            raise ProjectNotApplied(why)
        self.data = data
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
        fa, fb = replace(ca, item=_facts(a)), replace(cb, item=_facts(b))
        for rule, constraint in pool:  # file order: a later rule that holds overrides the ones before (drc_engine.cpp)
            hit = None if rule.layer else dru.matches(rule.condition, ca, cb)
            if hit is False or dru.cannot_match(rule.condition, fa, fb):  # the items' own facts only rule out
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

    def by_uuid(items: dict[str, _Item], named: dict[str, list[str]], notes: list[str]) -> list[str] | dict:
        changed: list[str] = []
        missing = []
        for u in wanted:
            if _as_one(u) not in named:
                missing.append(u)
                continue
            keys = named[_as_one(u)]  # every item with the uuid and every item of each footprint with it: all are checked
            changed += keys
            if any(items[k].sharers > 1 for k in keys):
                notes.append(f"uuid {u} names {len(keys)} items, among them some that share a uuid: all of them were checked, whichever one was changed")
        if missing:
            return _error(f"uuids not found on the board (a changed item is never skipped): {missing}")
        return changed

    return _check(src, lambda: write_layer.load(src), by_uuid, ROW_LIMIT)


def check_items(src: Path, root: Any, select: Any) -> dict:
    """The same check on a tree in memory, for a caller that has not written the change: ``src`` gives the project and the
    custom rules, ``select(items, named)`` the keys of the changed items. Every row is returned."""
    return _check(src, lambda: root, lambda items, named, _notes: select(items, named), None)


def _check(src: Path, read_root: Any, select: Any, row_limit: int | None) -> dict:
    from shapely import STRtree

    notes: list[str] = []
    incomplete: list[str] = []
    try:
        items, named, layers = _read_items(read_root(), notes)
    except raw_geometry.UnmeasuredCopper as exc:
        return {"status": "incomplete", "reason": str(exc), "incomplete_reasons": [str(exc)], "note": NOT_A_GATE}
    except Exception as exc:  # noqa: BLE001 - geometry not read is no check at all
        return _error(f"could not read the board's copper from the raw tokens: {exc}")
    incomplete += [n for n in notes if "copper graphic" in n or "no stored fill" in n or "copper layers are not known" in n]

    changed = select(items, named, notes)
    if isinstance(changed, dict):
        return changed
    changed = list(dict.fromkeys(changed))

    try:
        clearances = PairClearances(src, incomplete)
    except Exception as exc:  # noqa: BLE001 - no rules, no check (issue 614)
        why = f"could not read the project's rules: {exc}"
        return {"status": "incomplete", "reason": why, "incomplete_reasons": [why], "note": NOT_A_GATE}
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
    nearest: dict[tuple, tuple] = {}

    def measured(a: _Item, b: _Item, layer: str, distance: float, hole: str | None) -> None:
        """Keep the smallest distance of the two items on the layer: a zone's stored fill can have several pieces there."""
        key = (frozenset((id(a), id(b))), layer, hole)  # not by uuid: items may share one
        if key not in nearest or distance < nearest[key][3]:
            nearest[key] = (a, b, layer, distance, hole)

    def judge(a: _Item, b: _Item, layer: str, distance: float, hole: str | None) -> None:
        found = candidates(a, b, hole is not None)
        if found is None:
            dependent.append(_row(a, b, layer, distance, hole, None, "net class not resolved"))
            return
        values, _ruled = found
        hi = max(values)
        lo = min(values)
        if distance >= hi[0]:
            return
        if (hole != "changed" and layer in a.boxed) or (hole != "other" and layer in b.boxed):  # a hole is exact
            dependent.append(_row(a, b, layer, distance, hole, hi, "a pad is measured by a box round its copper, so the distance can read too small"))
        elif distance < lo[0]:
            violations.append(_row(a, b, layer, distance, hole, hi, None))
        else:
            dependent.append(_row(a, b, layer, distance, hole, hi, "a custom rule whose condition may hold sets a different clearance", values))

    for key in changed:
        a = items[key]
        for layer, core, r in a.shapes:
            if layer not in trees:
                continue
            shapes = per_layer[layer]
            for idx in trees[layer].query(core, predicate="dwithin", distance=r + max_r + reach):
                other_core, b, rb = shapes[int(idx)]
                if b is a or (b.net == a.net and a.net != ""):
                    continue
                d = core.distance(other_core) - r - rb - (_ARC_TOL if a.arc or b.arc else 0.0)
                measured(a, b, layer, d, None)
            if hole_tree is not None:  # this copper against foreign holes on this layer
                for idx in hole_tree.query(core, predicate="dwithin", distance=r + max_r + reach):
                    on, hcore, b, rb = holes[int(idx)]
                    if b is a or (b.net == a.net and a.net != "") or (on is not None and layer not in on):
                        continue
                    measured(a, b, layer, core.distance(hcore) - r - rb, "other")
        for on, hcore, rh in a.holes:  # this item's holes against foreign copper
            for layer in on or layers:
                if layer not in trees:
                    continue
                shapes = per_layer[layer]
                for idx in trees[layer].query(hcore, predicate="dwithin", distance=rh + max_r + reach):
                    other_core, b, rb = shapes[int(idx)]
                    if b is a or (b.net == a.net and a.net != ""):
                        continue
                    measured(a, b, layer, hcore.distance(other_core) - rh - rb, "changed")
    for pair in nearest.values():
        judge(*pair)

    violations.sort(key=lambda v: v["distance_mm"])
    dependent.sort(key=lambda v: v["distance_mm"] if v["distance_mm"] is not None else 0.0)
    status = "incomplete" if incomplete else "complete"
    return {
        "status": status,
        "gate": "not_a_gate",
        "note": NOT_A_GATE,
        "summary": {"changed_items": len(changed), "pairs_checked": len(nearest), "violations": len(violations), "rule_dependent": len(dependent)},
        "violations": violations[:row_limit],
        "rule_dependent": dependent[:row_limit],
        "truncated": row_limit is not None and (len(violations) > row_limit or len(dependent) > row_limit),
        "incomplete_reasons": incomplete,
        "notes": [n for n in notes if n not in incomplete],
    }


def _named_in_row(item: _Item) -> dict:
    out = {"uuid": item.uuid, "kind": item.kind, "net": item.net, "owner": item.owner or None}
    if item.sharers > 1:  # the uuid does not say which one: its place does
        out |= {"at_mm": [round(v, 6) for v in item.at] if item.at else None, "items_with_uuid": item.sharers}
    return out


def _row(a: _Item, b: _Item, layer: str, distance: float, hole: str | None, req: tuple[float, str] | None, why: str | None,
         values: list | None = None) -> dict:
    row = {
        "kind": "hole_clearance" if hole else "clearance",
        "layer": layer,
        "distance_mm": round(distance, 4),
        "required_mm": round(req[0], 4) if req else None,
        "source": req[1] if req else None,
        "changed": _named_in_row(a),
        "other": _named_in_row(b),
    }
    if hole:
        row["hole_of"] = hole
    if why:
        row["reason"] = why
    if values:
        row["candidates"] = [{"clearance_mm": round(v, 4), "source": s} for v, s in values]
    return row
