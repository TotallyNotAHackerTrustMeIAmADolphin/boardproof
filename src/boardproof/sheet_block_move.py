"""propose_move_region / confirm_move_region: move a block of a schematic sheet as one unit (GitHub issue 509).

``move_symbols`` moves symbols and drags what sits exactly on a pin; the inner corners of the wiring, free labels,
texts and graphics stay behind. Here the *block* moves rigidly: every coordinate of every item in it gets the same offset.

**The block** is chosen in one of two ways.

- ``region``: what lies wholly inside the closed rectangle (a symbol by its body and pins, a wire by its two ends, a
  label, junction, marker, text or image by its anchor, a shape by its box). A symbol, sheet symbol or bus entry that is
  partly inside and a bus with one end inside refuse the call (``crosses_region``); a bus that passes through with both
  ends outside and a drawn shape or text box partly inside stay and are listed (``left_in_place``: a frame around several
  blocks is one).
- ``references`` and ``uuids``: the named items. A group of wires, junctions, labels and markers comes along whole when
  it is joined to named items and to nothing else (a pin, sheet pin, bus or bus entry that is not named stops it); other
  junctions, labels and markers come along when they are joined to a named item. Everything that came along is listed.

**Edge wires** have exactly one end in the block (region: inside the rectangle; list: on a point of a moved item). The
other end stays. ``edge_wires``: ``elbow`` (default) keeps a horizontal or vertical wire right-angled: it leaves both
ends straight and jogs in between, at the first grid position that touches nothing; ``drag`` stretches the wire straight
to its new end, slanted if need be; ``refuse`` refuses the call. A wire with both ends outside stays where it is.

**What must hold**, each a refusal with nothing written (docs/ARCHITECTURE.md decision 4):

1. *Contacts* (``_contacts``): which pin, wire, junction, label, marker, sheet pin, bus and bus entry joins which, read
   from the raw coordinates, is the same before and after. This needs no reference, so it also covers what a netlist
   leaves out (power symbols, parts that are not on the board). A lost contact is ``would_disconnect``, a new one ``would_connect``.
2. *Free place*: no new overlap between a block item and an outside item (``lands_on_items``), nothing further off the
   page or its frame (``outside_page``).
3. kicad-cli's netlist of the project, name by name and pin by pin (``connectivity_changed``), and first that this
   netlist can stand for the project at all: with a shared or unannotated reference it cannot (``connectivity_unverifiable``, issue 567).
4. kicad-cli's ERC: no (type, severity) count grows (``erc_grew``). Counts, not items: for a finding about a net KiCad
   picks the reported pin by position, so the item can differ although nothing changed.
5. Everything outside the block is unchanged (``sheet_editing._staged_check``) and every block item is its old self plus
   the offset (``_check_rigid``), both ``write_not_verified``.

The proposal runs all of it and writes nothing; the confirm refuses on drift, runs all of it again and writes.
"""

from __future__ import annotations

import time
import uuid as uuidlib
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import checkpoint, sheet_authoring, sheet_editing as se, sheet_extents, sheet_overlaps, sheet_replicate, sheet_tree, write_layer
from boardproof.schematic_readability import _overlaps
from boardproof.sheet_authoring import SheetAuthoringError

Point = tuple[float, float]
Box = tuple[float, float, float, float]

EDGE_MODES = ("elbow", "drag", "refuse")
_LABELS = (*se.LABEL_TAGS, "netclass_flag")
_PATHS = ("wire", "bus")
_POINT_KINDS = ("junction", "no_connect", *_LABELS)  # connect at their anchor
_FOLLOWERS = _POINT_KINDS
_SHAPES = ("rectangle", "polyline", "circle", "arc", "bezier", "text_box")  # partly inside: stay and are listed
_MOVABLE = frozenset({"symbol", *_PATHS, "bus_entry", *_POINT_KINDS, "text", "image", *_SHAPES})
_COORDINATES = ("at", "xy", "start", "mid", "end", "center")
_MAX_JOGS = 200
_NAMELESS = ("image", "table", "rule_area")  # KiCad stores some of these without a uuid; staying ones may lack it
_MIN_GRID = 1e-4  # mm, the last decimal that a sheet stores
_DRIFT = "drift_detected: a file of the project changed since the proposal; propose again"


def _clock() -> float:
    return time.monotonic()


_PENDING = checkpoint.Pending(clock=lambda: _clock())


def _refuse(code: str, reason: str, **details: Any) -> SheetAuthoringError:
    return SheetAuthoringError(code, reason + "; nothing was written", **details)


# --------------------------------------------------------------------------- arguments


def _offset(value: Any, grid: float) -> tuple[float, float]:
    if not isinstance(value, dict) or set(value) != {"dx", "dy"} or not all(se.is_mm(v) for v in value.values()):
        raise _refuse("invalid_spec", f"offset must be {{dx, dy}} in mm (finite, within {se.MAX_MM:g}), got {value!r}")
    out = float(value["dx"]), float(value["dy"])
    if abs(out[0]) < se.TOL and abs(out[1]) < se.TOL:
        raise _refuse("invalid_spec", "the offset is zero, there is nothing to move")
    near = [round(v / grid) * grid for v in out]
    if any(abs(v - n) > 1e-6 for v, n in zip(out, near, strict=True)):
        raise _refuse("off_grid", f"offset {list(out)} is not a multiple of the grid {grid:g} mm, so the block would leave the grid", grid=grid, nearest=[se._r(n) for n in near])
    return out


def _names(value: Any, what: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise _refuse("invalid_spec", f"{what} must be a list of non-empty strings, got {value!r}")
    return value


# --------------------------------------------------------------------------- the items of the sheet


class _Item:
    """One drawing object of the sheet with its measured box."""

    def __init__(self, index: int, node: SExp, entry: dict[str, Any]) -> None:
        self.node, self.kind = node, node.name
        self.uuid = se._uuid(node)
        self.id = self.uuid or f"#{index}"
        self.label = entry["label"]
        self.measured = entry["measured"]
        self.box: Box | None = None if entry["x1"] is None else (entry["x1"], entry["y1"], entry["x2"], entry["y2"])

    def row(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "uuid": self.uuid}
        if self.label:
            out["reference" if self.kind == "symbol" else "text"] = self.label
        if self.box is not None:
            out["at"] = se._round_pt(*(se._at(self.node)[:2] if self.kind == "symbol" else self.box[:2]))
        return out

    def __str__(self) -> str:
        at = "" if self.box is None else f" at ({self.box[0]:g}, {self.box[1]:g})"
        return f"{self.kind} {self.label or self.uuid}{at}"


def _items(root: SExp) -> list[_Item]:
    nodes = [n for n in root.children if not n.is_atom and n.name not in sheet_extents.QUIET]
    items, nameless = [], 0
    for node, entry in zip(nodes, sheet_extents.sheet_extents(root), strict=True):
        items.append(_Item(nameless, node, entry))
        nameless += not items[-1].uuid  # counted among themselves: the added wires, which have a uuid, do not shift them
    return items


def _check_readable(root: SExp, items: list[_Item]) -> None:
    """Refuse a sheet in which a contact or a place could not be read: an item of an unknown kind or without coordinates,
    a symbol whose library symbol (its pins) is not in the sheet, a wire or bus without exactly two points, no uuid (but for
    ``_NAMELESS``), a uuid used twice."""
    bad = []
    for item in items:
        if item.measured == "none" and item.kind not in ("rule_area", "table"):
            bad.append(f"{item} (unknown kind or unreadable coordinates)")
        elif item.kind == "symbol" and ((lib := se._lib_symbol(root, item.node)) is None or lib.find_children("extends")):
            bad.append(f"{item} (its library symbol, and so its pins, is not in the sheet)")
        elif item.kind in _PATHS and len(se._wire_ends(item.node)) != 2:
            bad.append(f"{item} (not exactly two points)")
        elif not item.uuid and item.kind not in _NAMELESS:
            bad.append(f"{item} (it has no uuid, so its place before and after the move could not be compared)")
    bad += [f"uuid {u} is used {n} times" for u, n in Counter(i.uuid for i in items if i.uuid).items() if n > 1]
    if bad:
        raise _refuse("unreadable_item", "the sheet holds items whose place or connections cannot be read: " + "; ".join(bad[:10]), items=bad[:se.MAX_LISTED])


# --------------------------------------------------------------------------- contacts


class _Element:
    """Something that connects: ``points`` where it joins, ``segments`` for the body of a wire or bus. An edge wire that was
    split into pieces is one element, because its pieces are one conductor."""

    def __init__(self, id_: tuple, kind: str, points: list[Point], path: bool = False, segments: list | None = None) -> None:
        self.id, self.kind, self.points = id_, kind, points
        self.segments = segments if segments is not None else list(zip(points, points[1:], strict=False)) if path else []

    def shifted(self, dx: float, dy: float) -> _Element:
        def move(p: Point) -> Point:
            return se._r(p[0] + dx), se._r(p[1] + dy)
        return _Element(self.id, self.kind, [move(p) for p in self.points], segments=[(move(a), move(b)) for a, b in self.segments])


def _elements(root: SExp, items: list[_Item], origin: dict[str, str]) -> dict[tuple, _Element]:
    """The connecting elements of the sheet by id. ``origin`` maps the uuid of an added wire piece to the wire it belongs to."""
    out: dict[tuple, _Element] = {}
    for item in items:
        node = item.node
        if item.kind == "symbol":
            for k, pin in enumerate(se.pin_positions(root, node)):
                out[(item.id, k)] = _Element((item.id, k), "pin", [(pin["x"], pin["y"])])
        elif item.kind == "sheet":
            for k, pin in enumerate(se._kids(node, "pin")):
                out[(item.id, k)] = _Element((item.id, k), "sheet pin", [_rounded(se._at(pin)[:2])])
        elif item.kind in _PATHS:
            ends = [_rounded(p) for p in se._wire_ends(node)]
            key = (origin.get(item.id, item.id),)
            if key in out:
                out[key].points += ends
                out[key].segments.append((ends[0], ends[1]))
            else:
                out[key] = _Element(key, item.kind, ends, path=True)
        elif item.kind == "bus_entry":
            x, y = se._at(node)[:2]
            size = node.find_children("size")[0]
            out[(item.id,)] = _Element((item.id,), "bus_entry", [_rounded((x, y)), _rounded((x + size.get_float(0), y + size.get_float(1)))])
        elif item.kind in _POINT_KINDS:
            out[(item.id,)] = _Element((item.id,), item.kind, [_rounded(se._at(node)[:2])])
    return out


def _rounded(p: Point) -> Point:
    return se._r(p[0]), se._r(p[1])


def _joins_on_body(kind: str, body: str) -> bool:
    """Whether an element whose point lies on the middle of a wire or bus is joined to it. KiCad joins a label, a junction and
    (on a bus) a bus entry there, not a pin or a wire end; those only look joined (``touching``)."""
    return kind == "junction" or kind in _LABELS or (kind == "bus_entry" and body == "bus")


class _Index:
    """The elements added so far; ``contacts(e)`` is ``{other id: {"joined", "touching"}}`` for one more element."""

    def __init__(self) -> None:
        self.kinds: dict[tuple, str] = {}
        self.at: dict[Point, list[tuple]] = defaultdict(list)
        self.columns: dict[float, dict[Point, None]] = defaultdict(dict)
        self.rows: dict[float, dict[Point, None]] = defaultdict(dict)
        self.vertical: dict[float, list] = defaultdict(list)
        self.horizontal: dict[float, list] = defaultdict(list)
        self.slanted: list = []

    def add(self, e: _Element) -> None:
        self.kinds[e.id] = e.kind
        for p in e.points:
            self.at[p].append(e.id)
            self.columns[p[0]][p] = None
            self.rows[p[1]][p] = None
        for a, b in e.segments:
            group = self.vertical[a[0]] if a[0] == b[0] else self.horizontal[a[1]] if a[1] == b[1] else self.slanted
            group.append((a, b, e))

    def contacts(self, e: _Element) -> dict[tuple, frozenset[str]]:
        found: dict[tuple, set[str]] = defaultdict(set)
        for p in e.points:
            for other in self.at.get(p, ()):
                found[other].add("joined")
            for a, b, wire in (*self.vertical.get(p[0], ()), *self.horizontal.get(p[1], ()), *self.slanted):
                if p not in wire.points and se._segment_contains(a, b, p):
                    found[wire.id].add("joined" if _joins_on_body(e.kind, wire.kind) else "touching")
        for a, b in e.segments:
            near = self.columns.get(a[0], ()) if a[0] == b[0] else self.rows.get(a[1], ()) if a[1] == b[1] else self.at
            for p in near:
                if p not in e.points and se._segment_contains(a, b, p):
                    for other in self.at[p]:
                        found[other].add("joined" if _joins_on_body(self.kinds[other], e.kind) else "touching")
        return {k: frozenset(v) for k, v in found.items() if k != e.id}


Contacts = dict[frozenset, frozenset[str]]


def _contacts(elements: dict[tuple, _Element]) -> Contacts:
    index, out = _Index(), {}
    for e in elements.values():
        for other, how in index.contacts(e).items():
            out[frozenset((e.id, other))] = how
        index.add(e)
    return out


def _contact_changes(before: Contacts, after: Contacts) -> tuple[list[frozenset], list[frozenset]]:
    """(lost, gained) pairs. A wire that only ran over a pin or wire end (``touching``) and no longer does is no loss."""
    lost = [pair for pair, how in before.items() if "joined" in how and "joined" not in after.get(pair, ())]
    gained = [pair for pair, how in after.items() if how - before.get(pair, frozenset())]
    return lost, gained


def _check_contacts(before: Contacts, after: Contacts, names: dict[tuple, str]) -> None:
    lost, gained = _contact_changes(before, after)
    if not lost and not gained:
        return
    rows = {"lost": [sorted(names[i] for i in p) for p in lost], "gained": [sorted(names[i] for i in p) for p in gained]}
    if lost:
        code, reason = "would_disconnect", (f"the move would part {len(lost)} connection(s) between the block and what stays, first: "
                                            f"{' and '.join(rows['lost'][0])}; take both into the block or neither")
    else:
        code, reason = "would_connect", (f"the moved block or an edge wire would touch {len(gained)} connection point(s) or wire(s) it did not touch before, first: "
                                         f"{' and '.join(rows['gained'][0])}; choose another offset")
    raise _refuse(code, reason, contacts={k: v[:se.MAX_LISTED] for k, v in rows.items()})


# --------------------------------------------------------------------------- the block


class _Block:
    def __init__(self) -> None:
        self.moved: dict[str, _Item] = {}
        self.edges: dict[str, tuple[_Item, int]] = {}  # wire id -> (wire, index of the end that moves)
        self.left: list[_Item] = []
        self.along: list[_Item] = []

    def edge(self, wire: _Item, first: bool, second: bool) -> None:
        """Take a wire by which of its ends move."""
        if first and second:
            self.moved[wire.id] = wire
        elif first or second:
            self.edges[wire.id] = (wire, 0 if first else 1)


def _by_region(items: list[_Item], region: Box) -> _Block:
    block, partly = _Block(), []
    for item in items:
        if item.kind == "wire":
            block.edge(item, *(sheet_replicate._inside((*p, *p), region) for p in se._wire_ends(item.node)))
            continue
        box = item.box
        if box is None:  # a rule area or table (see _check_readable): its points
            points = sheet_replicate._points(item.node)
            box = sheet_replicate._bbox(points) if points else region
        if sheet_replicate._inside(box, region):
            block.moved[item.id] = item
        elif box[2] > region[0] + se.TOL and box[0] < region[2] - se.TOL and box[3] > region[1] + se.TOL and box[1] < region[3] - se.TOL:
            if item.kind in ("symbol", "sheet", "bus_entry"):
                partly.append(item)
            elif item.kind == "bus":
                ends = se._wire_ends(item.node)
                if any(sheet_replicate._inside((*p, *p), region) for p in ends):
                    partly.append(item)
                elif sheet_overlaps._length_inside(*ends, region) > se.TOL:
                    block.left.append(item)
            else:
                block.left.append(item)
    if partly:
        raise _refuse("crosses_region", "these items are partly inside the region (a symbol counts with its body and pins); change the region so that each is wholly "
                      "inside or outside: " + "; ".join(map(str, partly[:10])), crossing=[i.row() for i in partly[:se.MAX_LISTED]])
    return block


def _by_names(items: list[_Item], references: list[str], uuids: list[str], elements: dict[tuple, _Element], contacts: Contacts) -> _Block:
    block = _Block()
    by_id = {i.id: i for i in items}
    missing = [r for r in references if not any(i.kind == "symbol" and se._ref(i.node) == r for i in items)]
    missing += [u for u in uuids if not any(i.uuid == u for i in items)]
    if missing:
        raise _refuse("not_found", f"not on this sheet: {', '.join(map(repr, missing))}", not_found=missing)
    for item in items:
        if item.uuid in uuids or (item.kind == "symbol" and se._ref(item.node) in references):
            block.moved[item.id] = item
    named = set(block.moved)
    joined: dict[str, set[str]] = defaultdict(set)
    for pair, how in contacts.items():
        if "joined" in how:
            a, b = ({e[0] for e in pair} if len({e[0] for e in pair}) == 2 else (None, None))
            if a is not None:
                joined[a].add(b)
                joined[b].add(a)
    # wiring that reaches nothing outside the list: whole groups of wires, junctions, labels and markers
    seen: set[str] = set()
    for start in items:
        if start.id in named or start.id in seen or start.kind not in ("wire", *_FOLLOWERS):
            continue
        group, reaches, todo = {start.id}, set(), [start.id]
        while todo:
            for other in joined[todo.pop()]:
                if other in named or by_id[other].kind not in ("wire", *_FOLLOWERS):
                    reaches.add(other)
                elif other not in group:
                    group.add(other)
                    todo.append(other)
        seen |= group
        if reaches and reaches <= named:
            block.moved.update({i: by_id[i] for i in group})
    for item in items:
        if item.id not in block.moved and item.kind in _FOLLOWERS and joined[item.id] & named:
            block.moved[item.id] = item
    points = {p for e in elements.values() if e.id[0] in block.moved for p in e.points}
    for item in items:
        if item.kind == "wire" and item.id not in block.moved:
            block.edge(item, *(_rounded(p) in points for p in se._wire_ends(item.node)))
    block.along = [i for i in block.moved.values() if i.id not in named]
    return block


def _check_block(root: SExp, items: list[_Item], block: _Block, edge_wires: str, dx: float, dy: float) -> None:
    if not block.moved:
        raise _refuse("empty_block", "the selection holds no item to move")
    foreign = [i for i in block.moved.values() if i.kind not in _MOVABLE]
    if foreign:
        raise _refuse("unsupported_item", "the block holds items this tool does not move (it moves symbols, wires, buses, junctions, labels, directive labels, no-connect markers, "
                      "texts, images and drawn shapes): " + "; ".join(map(str, foreign[:10])), unsupported=[i.row() for i in foreign[:se.MAX_LISTED]])
    if edge_wires == "refuse" and block.edges:
        wires = [w for w, _ in block.edges.values()]
        raise _refuse("crosses_region", f"{len(wires)} wire(s) have one end in the block and one outside, and edge_wires is refuse: " + "; ".join(map(str, wires[:10])),
                      crossing=[w.row() for w in wires[:se.MAX_LISTED]])
    if nameless := [i for i in block.moved.values() if not i.uuid]:  # an image; the other kinds are refused by _check_readable
        raise _refuse("unreadable_item", "images of the block have no uuid, so the result could not be compared: " + "; ".join(map(str, nameless[:10])))
    boxes = [i.box for i in block.moved.values() if i.box is not None]
    _check_rule_areas(items, [*boxes, *(sheet_replicate._shift_box(b, dx, dy) for b in boxes)], "an item of the block")


def _check_rule_areas(items: list[_Item], boxes: list[Box], what: str) -> None:
    """Refuse when one of ``boxes`` (places before and after the move) meets the bounding box of a rule area: the area gives
    net classes and flags to what lies in it, which no check here compares."""
    for area in (i for i in items if i.kind == "rule_area"):
        points = sheet_replicate._points(area.node)
        zone = sheet_replicate._bbox(points) if points else None
        if zone is None or any(sheet_replicate._touches(zone, b) for b in boxes):
            raise _refuse("rule_area", f"before or after the move the bounding boxes of {what} and of a rule area meet; "
                          "a rule area can change net classes and part flags, which no check here sees")


# --------------------------------------------------------------------------- edge wires


def _solids(items: list[_Item], root: SExp) -> dict[str, Box]:
    """The boxes a wire or symbol must not land on: symbol bodies with visible pins, sheet symbols, text boxes."""
    out: dict[str, Box] = {}
    for item in items:
        box = sheet_overlaps.sheet_align.symbol_box(root, item.node) if item.kind == "symbol" else item.box if item.kind in ("sheet", "text_box") else None
        if box is not None:
            out[item.id] = box
    return out


_Texts = tuple[dict[str, Box], dict[str, Box], dict[str, str]]


def _text_boxes(root: SExp, moved: Any, dx: float, dy: float) -> _Texts:
    """The (estimated) boxes of the visible texts, before and after the block moved, and the item each belongs to; all under the same keys."""
    before, after, owner = {}, {}, {}
    for k, text in enumerate(sheet_overlaps._read(root)[1]):
        uid = owner[f"text{k}"] = se._uuid(text.owner or text.node)
        before[f"text{k}"] = text.box
        after[f"text{k}"] = sheet_replicate._shift_box(text.box, dx, dy) if uid in moved else text.box
    return before, after, owner


def _over(segments: list, solids: dict[str, Box]) -> set[str]:
    """The solids that a wire runs through, not only along or up to."""
    found = set()
    for id_, box in solids.items():
        inner = sheet_overlaps._shrink(box, sheet_overlaps.TEXT_INSET_MM)
        if inner is not None and sum(sheet_overlaps._length_inside(a, b, inner) for a, b in segments) > sheet_overlaps.TEXT_WIRE_MM:
            found.add(id_)
    return found


def _routes(a: Point, b: Point, was: tuple[Point, Point], mode: str, grid: float) -> list[list[Point]]:
    """The paths to try from the moved end ``a`` to the fixed end ``b``, the preferred one (jog in the middle) first."""
    level = was[0][1] == was[1][1]
    if a == b:
        return []
    if mode == "drag" or a[0] == b[0] or a[1] == b[1] or not (level or was[0][0] == was[1][0]):
        return [[a, b]]
    start, end = (a[0], b[0]) if level else (a[1], b[1])
    step = grid if end > start else -grid
    count = int(abs(end - start) / grid)
    near = range(max(1, count // 2 - _MAX_JOGS), min(count, count // 2 + _MAX_JOGS) + 1)  # the middle ones: a tiny grid has millions
    inner = [se._r(start + k * step) for k in near]
    inner = sorted((v for v in inner if abs(v - end) > se.TOL), key=lambda v: abs(v - (start + end) / 2))[:_MAX_JOGS]
    paths = []
    for v in (*inner, end, start):
        corners = [(v, a[1]), (v, b[1])] if level else [(a[0], v), (b[0], v)]
        paths.append(list(dict.fromkeys((a, *corners, b))))
    return paths


def _route_edges(block: _Block, before: dict[tuple, _Element], fixed: dict[tuple, _Element], contacts: Contacts, solids_before: dict[str, Box],
                 solids: dict[str, Box], texts: _Texts, names: dict[tuple, str], mode: str, grid: float, dx: float, dy: float) -> dict[str, list[Point]]:
    """A path for every edge wire, moved end first, that keeps its contacts and adds none. Wires are placed one after the
    other, so parallel ones can block each other; a few orders are tried before the call is refused, first with paths that also stay clear of texts."""
    wires = []
    for id_, (_, end) in block.edges.items():
        ends = before[(id_,)].points
        moved = se._r(ends[end][0] + dx), se._r(ends[end][1] + dy)
        wires.append((id_, moved, ends[1 - end], (ends[0], ends[1])))
    want = {id_: {next(iter(pair - {(id_,)})): how for pair, how in contacts.items() if (id_,) in pair} for id_, *_ in wires}
    titles = defaultdict(lambda: "a text", {k[0]: n for k, n in names.items()})
    problem = ("", "")
    for avoid_before, avoid in (({**solids_before, **texts[0]}, {**solids, **texts[1]}), (solids_before, solids)):
        run_over = {id_: _over(before[(id_,)].segments, avoid_before) for id_, *_ in wires}
        for backwards, towards in ((b, t) for b in (False, True) for t in (0, 1, -1)):
            index = _Index()
            for e in fixed.values():
                index.add(e)
            paths: dict[str, list[Point]] = {}
            for id_, a, b, was in sorted(wires, key=lambda w: (w[1][1], w[1][0]), reverse=backwards):
                routes = _routes(a, b, was, mode, grid)
                if towards and len(routes) > 3:  # the jogs in order from one end; the two single corners stay last
                    routes = sorted(routes[:-2], key=lambda r: towards * (r[1][0] + r[1][1])) + routes[-2:]
                why = f"both ends of the wire would lie on ({b[0]:g}, {b[1]:g})"
                for path in routes:
                    e = _Element((id_,), "wire", path, path=True)
                    now = index.contacts(e)
                    asked = {k: v for k, v in want[id_].items() if k in index.kinds}
                    lost, gained = _contact_changes(asked, now)
                    over = _over(e.segments, avoid) - run_over[id_]
                    if not lost and not gained and not over:
                        index.add(e)
                        paths[id_] = path
                        break
                    why = ("it would part from " + names[lost[0]] if lost else "it would touch " + names[gained[0]] if gained
                           else "it would run over " + titles[next(iter(over))])
                else:
                    problem = (id_, why)
                    break
            if len(paths) == len(wires):
                return paths
    raise _refuse("no_clear_path", f"no {'right-angled ' if mode == 'elbow' else ''}path was found for {names[(problem[0],)]}, which has one end in the block and one outside: {problem[1]}; "
                  "choose another offset, take the whole wire into the block, or use another edge_wires mode", wire=problem[0])


def _piece_uuid(wire: str, a: Point, b: Point, used: set[str]) -> str:
    """A uuid for an added piece, the same in the proposal and in the confirm."""
    n = 0
    while (new := str(uuidlib.uuid5(uuidlib.NAMESPACE_URL, f"boardproof:{wire}:{a}:{b}:{n}"))) in used:
        n += 1
    used.add(new)
    return new


# --------------------------------------------------------------------------- the edit and its own check


def _shift(node: SExp, dx: float, dy: float) -> None:
    for sub in sheet_replicate._walk(node):
        if sub.name in _COORDINATES and len(sub.children) >= 2:
            write_layer.set_number(sub, 0, se._r(sub.get_float(0) + dx))
            write_layer.set_number(sub, 1, se._r(sub.get_float(1) + dy))


def _check_rigid(old: dict[str, SExp], root: SExp, dx: float, dy: float) -> None:
    """Every moved item is its old self with each coordinate pair moved by the offset, and nothing else changed."""
    now = {se._uuid(n): n for n in root.children if not n.is_atom}

    def same(a: SExp, b: SExp, moved: bool, k: int = 0) -> bool:
        if a.is_atom or b.is_atom:
            if a.is_atom and b.is_atom and moved and k < 2:
                return abs(float(b.value) - float(a.value) - (dx, dy)[k]) <= 1.01e-4
            return a.is_atom and b.is_atom and a.value == b.value
        return a.name == b.name and len(a.children) == len(b.children) and all(
            same(x, y, a.name in _COORDINATES, i) for i, (x, y) in enumerate(zip(a.children, b.children, strict=True)))

    wrong = [uid for uid, node in old.items() if uid not in now or not same(node, now[uid], False)]
    if wrong:
        raise _refuse("write_not_verified", f"check block_moved_rigidly: {len(wrong)} item(s) of the block are not their old self plus the offset, first {wrong[0]}",
                      check="block_moved_rigidly", problems=wrong[:se.MAX_LISTED])


# --------------------------------------------------------------------------- the place


def _finding_key(finding: dict[str, Any], origin: dict[str, str]) -> tuple:
    return (finding["kind"], *sorted((i["kind"], origin.get(i["uuid"], i["uuid"]) or str(i.get("owner_uuid", "")), str(i.get("property", "")), str(i.get("what", "")), str(i.get("pin", ""))) for i in finding["items"]))


def _grew(over: dict[str, float], before: dict[str, float]) -> bool:
    return any(v > before.get(side, 0.0) + se.TOL for side, v in over.items())


def _landings(before: list[_Item], elements: dict[tuple, _Element], block: _Block, solids_before: dict[str, Box], solids: dict[str, Box], texts: _Texts, dx: float, dy: float) -> set[tuple[str, str, str]]:
    """(kind, moved item, staying item) for each new overlap that neither ``sheet_overlaps._findings`` nor the symbol and wire
    checks of ``_check_place`` cover: a moved text on a text box, and every other moved kind (shape, text box, image, marker,
    junction, class flag, bus, bus entry) on a symbol, sheet symbol, text box, label or text. ``before`` holds the old boxes."""
    was, now, owner = texts
    out = set()
    staying_solids = {k: k for k in solids if k not in block.moved}
    text_boxes = [i.id for i in before if i.kind == "text_box" and i.id in staying_solids]
    staying_texts = {k: uid for k, uid in owner.items() if uid not in block.moved}
    for k, uid in owner.items():
        if uid in block.moved:
            out |= {("text_on_text_box", uid, s) for s in text_boxes
                    if _overlaps(now[k], solids[s], sheet_overlaps.TEXT_MM) and not _overlaps(was[k], solids_before[s], sheet_overlaps.TEXT_MM)}
    for item in before:
        if item.id not in block.moved or item.box is None or item.kind in ("symbol", "wire", "text", *se.LABEL_TAGS):
            continue
        x1, y1, x2, y2 = item.box
        if item.kind in ("bus", "bus_entry"):
            old: Any = tuple(elements[(item.id,)].points)
        elif min(x2 - x1, y2 - y1) <= sheet_overlaps.TEXT_INSET_MM:  # flat, or an anchor point
            old = ((x1, y1), (x2, y2))
        else:
            old = item.box
        new = tuple((x + dx, y + dy) for x, y in old) if len(old) == 2 else sheet_replicate._shift_box(old, dx, dy)
        for targets, boxes_before, boxes, tolerance in ((staying_solids, solids_before, solids, sheet_overlaps.BODY_MM), (staying_texts, was, now, sheet_overlaps.TEXT_MM)):
            if item.kind in ("bus", "text_box") and targets is staying_solids:
                continue  # wire_symbol and symbol_symbol of _check_place
            out |= {(f"{item.kind}_on_item", item.id, uid) for k, uid in targets.items() if _covers(new, boxes[k], tolerance) and not _covers(old, boxes_before[k], tolerance)}
    return out


def _covers(place: Any, box: Box, tolerance: float) -> bool:
    """Whether ``place`` (a box, or a line or point as two points) lies on ``box`` and not only along its edge."""
    if len(place) == 4:  # a small shape cannot reach further in than its own size
        return _overlaps(place, box, min(tolerance, (place[2] - place[0]) / 2, (place[3] - place[1]) / 2))
    inner = sheet_overlaps._shrink(box, sheet_overlaps.TEXT_INSET_MM)
    if inner is None:
        return False
    if place[0] == place[1]:
        return inner[0] <= place[0][0] <= inner[2] and inner[1] <= place[0][1] <= inner[3]
    (ax, ay), (bx, by) = place
    return sheet_overlaps._length_inside(*place, inner) > min(sheet_overlaps.TEXT_WIRE_MM, max(abs(bx - ax), abs(by - ay)) / 2)


def _check_place(root: SExp, items: list[_Item], block: _Block, solids_before: dict[str, Box], solids: dict[str, Box], before: list[_Item], landings: set[tuple[str, str, str]],
                 elements: dict[tuple, _Element], old: list[dict], new: list[dict], origin: dict[str, str]) -> list[dict]:
    """Refuse new overlaps between the block and what stays, and anything further off the page; returns the warnings. ``before`` and
    ``elements`` were read before the edit; the nodes of ``before`` are the edited ones, so only its boxes are the old ones."""
    page = sheet_extents.page_size_mm(root)
    if page is None:
        raise _refuse("page_unreadable", "the paper size of the sheet cannot be read, so it is not known whether the block stays on the page")

    def off(group: list[_Item]) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = defaultdict(dict)
        for i in group:
            for side, v in (sheet_overlaps._sides(i.box, *page, 0.0, se.TOL) if i.box else {}).items():
                key = origin.get(i.id, i.id)
                out[key][side] = max(v, out[key].get(side, 0.0))
        return out

    names = {i.id: str(i) for i in items}
    was = off(before)
    outside = [names[i] for i, over in off(items).items() if _grew(over, was.get(i, {}))]
    old_keys = {_finding_key(f, origin): f for f in old}
    hits: list[dict] = []
    warnings: list[dict] = []
    for f in new:
        prior = old_keys.get(_finding_key(f, origin))
        if f["kind"] == "outside_page":
            if any(_grew(f[k], prior[k] if prior else {}) for k in ("over_paper_mm", "over_frame_mm")):
                outside.append(f"{f['items'][0]['kind']} {f['items'][0].get('reference') or f['items'][0].get('text') or f['items'][0]['uuid']}")
        elif prior is None and f["kind"] in ("text_text", "text_symbol", "text_wire", "text_over_pin_text"):
            row = {k: f[k] for k in ("kind", "at", "items", "estimated")}
            on_edge = f["kind"] == "text_wire" and any(origin.get(i["uuid"], i["uuid"]) in block.edges for i in f["items"])
            (warnings if on_edge else hits).append({"code": "edge_wire_over_text", **row} if on_edge else row)
    if outside:
        raise _refuse("outside_page", "the move would put items off the page or its frame, or further off: " + "; ".join(dict.fromkeys(outside[:10])),
                      outside=list(dict.fromkeys(outside))[:se.MAX_LISTED], page=list(page))

    def pair(kind: str, a: str, b: str) -> dict[str, Any]:
        both = [next(i for i in items if i.id == x) for x in (a, b)]
        return {"kind": kind, "at": both[0].row().get("at"), "items": [i.row() for i in both], "estimated": False}

    stay = [i for i in solids if i not in block.moved]
    for a in (i for i in solids if i in block.moved):
        hits += [pair("symbol_symbol", a, b) for b in stay
                 if _overlaps(solids[a], solids[b], sheet_overlaps.BODY_MM) and not _overlaps(solids_before[a], solids_before[b], sheet_overlaps.BODY_MM)]
    lines = {i.id: [tuple(se._wire_ends(i.node))] for i in items if i.kind in _PATHS and i.id not in block.edges and origin.get(i.id, i.id) == i.id}
    for wire, segments in lines.items():
        others = {k: v for k, v in solids.items() if (k in block.moved) != (wire in block.moved)}
        for hit in _over(segments, others) - _over(elements[(wire,)].segments, {k: solids_before[k] for k in others}):
            hits.append(pair("wire_symbol", wire, hit))
    hits += [pair(*landing) for landing in sorted(landings)]
    if hits:
        first = hits[0]
        what = " and ".join(str(i.get("reference") or i.get("text") or i.get("name") or f"{i['kind']} {i.get('uuid', '')}") for i in first["items"])
        raise _refuse("lands_on_items", f"the block would land on items that stay, {len(hits)} new overlap(s), first: {first['kind']}, {what}"
                      + (" (text sizes are estimated)" if first["estimated"] else "") + "; choose another offset", overlaps=hits[:se.MAX_LISTED])
    return warnings


# --------------------------------------------------------------------------- kicad-cli


def _netlist_stands(tree: sheet_tree.SheetTree):
    """The ``Outcome.post_netlist`` that refuses when kicad-cli's netlist cannot show every net change (issue 567)."""

    def check(components: list[dict]) -> None:
        records = sheet_tree.placed_instances(tree)
        problems = sheet_tree.netlist_disagreement(tree, [c["ref"] for c in components], records=records)
        if open_refs := sorted({r["ref"] or "(empty)" for r in records if r["ref"].endswith("?") or not r["ref"]}):
            problems.append("references that are not annotated: " + ", ".join(open_refs[:10]))
        if problems:
            raise _refuse("connectivity_unverifiable", "kicad-cli's netlist cannot show every net change in this project, so the move cannot be proven: "
                          + "; ".join(problems[:5]) + "; give every part its own reference first (rename_ref, or annotate in KiCad)", problems=problems[:se.MAX_LISTED])

    return check


def _net_changes(sheet: se.Sheet, root: SExp):
    """The ``Outcome.compare``: the netlists must be equal, then no ERC count may grow."""

    def shape(nets: dict[str, frozenset]) -> Counter:
        return Counter((None if se._is_auto(name) else name, nodes) for name, nodes in nets.items())

    def compare(before: dict[str, frozenset], after: dict[str, frozenset], _removed: set[str]) -> list[dict]:
        changes = se.compare_nets(before, after)
        if not changes and shape(before) != shape(after):
            differ = [n for n, _ in (shape(before) - shape(after)) + (shape(after) - shape(before))]
            changes = [{"type": "differs", "nets": sorted(str(n) for n in differ)}]
        if not changes:
            old, new = sheet.erc_for(None), sheet.erc_for(root)
            grown = {f"{kind} ({severity})": n - old[(kind, severity)] for (kind, severity), n in new.items() if n > old[(kind, severity)]}
            if grown:
                raise _refuse("erc_grew", f"kicad-cli's ERC would report more findings after the move: {grown}", erc_grown=grown)
            return []
        # raised here, because the pipeline's own reason offers an override that this tool does not have
        raise _refuse("connectivity_changed", f"the move would alter connectivity ({len(changes)} change(s), first: {changes[0]}); choose another block or offset",
                      connectivity={"nets_before": len(before), "nets_after": len(after), "changed": True, "changes": se._bounded(changes)})

    return compare


# --------------------------------------------------------------------------- the pair


def _move(path: str, spec: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    def mutate(sheet: se.Sheet, root: SExp) -> se.Outcome:
        grid, mode = spec["grid"], spec["edge_wires"]
        se._check_move_args(True, grid, True)
        if grid < _MIN_GRID:
            raise _refuse("invalid_spec", f"grid must be at least 0.0001 mm, the finest step a sheet stores, got {grid!r}")
        if mode not in EDGE_MODES:
            raise _refuse("invalid_spec", f"edge_wires must be one of {list(EDGE_MODES)}, got {mode!r}")
        dx, dy = _offset(spec["offset"], float(grid))
        references, uuids = _names(spec["references"], "references"), _names(spec["uuids"], "uuids")
        if (spec["region"] is None) == (not references and not uuids):
            raise _refuse("invalid_spec", "give either region or references and/or uuids")
        items = _items(root)
        _check_readable(root, items)
        elements = _elements(root, items, {})
        contacts = _contacts(elements)
        block = _by_names(items, references, uuids, elements, contacts) if spec["region"] is None else _by_region(items, sheet_replicate._region(spec["region"]))
        _check_block(root, items, block, mode, dx, dy)
        by_id = {i.id: i for i in items}
        names = {e.id: str(by_id[e.id[0]]) + (f" pin at ({e.points[0][0]:g}, {e.points[0][1]:g})" if len(e.id) > 1 else "") for e in elements.values()}

        fixed = {k: e.shifted(dx, dy) if k[0] in block.moved else e for k, e in elements.items() if k[0] not in block.edges}
        _check_contacts({p: h for p, h in contacts.items() if p <= fixed.keys()}, _contacts(fixed), names)
        solids_before = _solids(items, root)
        solids = {k: sheet_replicate._shift_box(b, dx, dy) if k in block.moved else b for k, b in solids_before.items()}
        texts = _text_boxes(root, block.moved, dx, dy)
        paths = _route_edges(block, elements, fixed, contacts, solids_before, solids, texts, names, mode, float(grid), dx, dy)
        lines = [s for id_, route in paths.items() for s in (*elements[(id_,)].segments, *zip(route, route[1:], strict=False))]
        _check_rule_areas(items, [sheet_replicate._bbox(line) for line in lines], "an edge wire")
        landings = _landings(items, elements, block, solids_before, solids, texts, dx, dy)

        margin = sheet_overlaps._frame_margin(sheet.tree.root)
        found_before, _ = sheet_overlaps._findings("", root, margin, True)
        old_nodes = {i: sheet_replicate._clone(item.node) for i, item in block.moved.items()}
        rows = [{**i.row(), "to": None} for i in block.moved.values() if i.kind == "symbol"]
        outcome = se.Outcome(changed=set(block.moved) | set(block.edges))
        for item in block.moved.values():
            _shift(item.node, dx, dy)
        for row in rows:
            row["to"] = se._round_pt(*se._at(block.moved[row["uuid"]].node)[:2])
        used, origin, edges = {i.uuid for i in items}, {}, []
        for id_, route in paths.items():
            wire, end = block.edges[id_]
            was = [se._round_pt(*p) for p in elements[(id_,)].points]
            for a, b in zip(route, route[1:-1], strict=False):  # every leg but the one at the fixed end is a new wire
                piece = sheet_replicate._clone(wire.node)
                new = _piece_uuid(id_, a, b, used)
                write_layer.set_string(piece.find_children("uuid")[0], 0, new)
                se._set_wire_end(piece, 0, *a)
                se._set_wire_end(piece, 1, *b)
                sheet_replicate._insert(root, piece)
                outcome.added.add(new)
                origin[new] = id_
            se._set_wire_end(wire.node, end, *route[-2])
            edges.append({"uuid": id_, "was": was, "now": [se._round_pt(*p) for p in route], "added": [u for u, o in origin.items() if o == id_]})

        _check_rigid(old_nodes, root, dx, dy)
        now = _items(root)
        _check_contacts(contacts, _contacts(_elements(root, now, origin)), names)
        found_after, _ = sheet_overlaps._findings("", root, margin, True)
        warnings = _check_place(root, now, block, solids_before, _solids(now, root), items, landings, elements, found_before, found_after, origin)

        outcome.post_netlist = _netlist_stands(sheet.tree)
        outcome.compare = _net_changes(sheet, root)
        outcome.report = {
            "offset": se._round_pt(dx, dy), "grid": float(grid), "count": len(block.moved),
            "moved": dict(sorted(Counter(i.kind for i in block.moved.values()).items())),
            "symbols": rows[:se.MAX_LISTED], "symbols_truncated": len(rows) > se.MAX_LISTED,
            "edge_wires": edges, "edge_wires_mode": mode,
            "came_along": [i.row() for i in block.along][:se.MAX_LISTED], "came_along_count": len(block.along),
            "left_in_place": [i.row() for i in block.left][:se.MAX_LISTED], "left_in_place_count": len(block.left),
            "warnings": warnings[:se.MAX_LISTED], "warnings_count": len(warnings),
        }
        return outcome

    return se.run(path, spec["root_sch"], mutate, allow_connectivity_change=False, dry_run=dry_run)


def propose_move_region(sch_path: str, offset: Any, region: Any, references: Any, uuids: Any, edge_wires: Any, grid: Any, root_sch: str | None) -> dict[str, Any]:
    spec = {"offset": offset, "region": region, "references": references, "uuids": uuids, "edge_wires": edge_wires, "grid": grid, "root_sch": root_sch}
    result = _move(sch_path, spec, dry_run=True)
    if not result.get("ok"):
        return {**result, "written": False}
    try:
        tree, _ = se._tree_for(Path(sch_path), root_sch)
        token = _PENDING.issue(sch_path, spec, extra_files=[*tree.files, *tree.project_dir.glob("*.kicad_pro")])
    except SheetAuthoringError as exc:
        return {**sheet_authoring.refusal(exc), "written": False}
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "ok": False, "written": False, "code": "no_project_hash", "reason": str(exc)}
    return {**result, "revision_token": token}


def confirm_move_region(sch_path: str, revision_token: str) -> dict[str, Any]:
    try:
        with write_layer.path_lock([sch_path]):  # claim and write under one lock
            spec, refusal = _PENDING.claim(revision_token, sch_path, drift_reason=_DRIFT)
            if refusal is not None:
                return {**refusal, "ok": False, "written": False, "code": "drift_detected" if refusal["reason"] == _DRIFT else "invalid_token"}
            result = _move(sch_path, spec, dry_run=False)
            if result.get("ok"):
                _PENDING.spend(revision_token)
            return {"written": False, **result}
    except write_layer.WriteLayerError as exc:
        if (locked := write_layer.as_lock_refusal(exc)) is not None:
            return {**locked, "written": False}
        raise
