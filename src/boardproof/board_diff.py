"""Read-only comparison of two revisions of a KiCad PCB (issue 739, rebuilt by issue 762).

Rows describe what differs in the top-level copper tracks (`segment`), arcs (`arc`), vias (`via`) and
zones (`zone`), read from the raw S-expressions (`write_layer.load` and `raw_geometry`, CLAUDE.md hard
rule 2). The named fields are compared by value; every other token of a matched item, except the stored
zone fill, is compared as written and named in the row.

"none_found" does not rest on those rows. It needs the two parsed boards to be equal node for node
(``_canon``), where only the order of the top-level nodes, the direction of a track or arc and the order
of a via's layers do not count. ``not_compared`` names kinds of difference that no row covers; it is a
help to the reader and not proven complete. Only "none_found" says that nothing differs.

Matching order per item kind:
1. Items sharing a UUID with another item of the same kind in the same file
   are never matched by guess; they are listed in `unmatched` with
   `reason: "shared_uuid"` and mark coverage incomplete.
2. Unique non-empty UUID match across both files.
3. Match by place for the items left (e.g. when a router assigns new UUIDs): same layers, every point
   within `pos_tol_mm` (at least 0.001 mm). Items equal in all but their id pair first, then two that are
   each other's only neighbour. An item that still has a free neighbour is listed in `unmatched` as
   `ambiguous_position`. A `tstamp` that several items carry is no id.

An item left over is not called removed or added when the other side has an unreadable item of its kind,
or a shared-uuid item on its layers within the tolerance of the place match. Only the two board files are read. Not a DRC
run and not `verify_board`.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from boardproof import raw_geometry, write_layer

_MAX_CHANGES_SUMMARY = 50
_DIM_TOL_MM = 1e-6
_ITEM_TAGS = ("segment", "arc", "via", "zone")
_FILL_TAGS = ("filled_polygon", "fill_segments")
_NOTE = (
    "Read-only comparison of raw board S-expressions. Rows cover tracks, arcs, vias and zones (stored zone fill is "
    "not compared); not_compared names what differs without a row. Not a DRC run and not verify_board."
)
_CHANGE_BY_FIELD = {
    "net": "net_changed",
    "layer": "layer_changed",
    "width": "width_changed",
    "size": "size_changed",
    "drill": "drill_changed",
    "moved": "moved",
    "outline": "outline_changed",
    "keepout": "keepout_changed",
    "other": "other_changed",
}


@dataclass(frozen=True)
class _Item:
    kind: str  # "track", "arc", "via", "zone"
    uuid: str
    net: str
    layers: tuple[str, ...]
    coords: tuple[Any, ...]
    width_mm: float | None = None
    size_mm: float | None = None
    drill_mm: float | None = None
    outline: tuple[tuple[tuple[float, float], ...], ...] | None = None
    shape: tuple[str, ...] = ()
    keepout: bool = False
    node: Any = field(default=None, compare=False, repr=False)
    stamped: bool = False  # its id is a (tstamp ...), which is not unique on every old board


def _canon(node: Any) -> tuple[Any, ...]:
    """A node as a value: every name, list and atom, numbers as they are written."""
    if node.is_atom:
        raw = getattr(node, "_original_str", None)
        return ("", type(node.value).__name__, str(node.value) if raw is None else raw)
    return (str(node.name), *(_canon(c) for c in node.children))


def _canon_top(node: Any) -> tuple[Any, ...]:
    """``_canon``, with the ends of a track or arc and the layers of a via in one order."""
    if node.is_atom or node.name not in ("segment", "arc", "via"):
        return _canon(node)
    parts = [_canon(c) for c in node.children]
    if node.name == "via":
        parts = [(p[0], *sorted(p[1:])) if p[0] == "layers" else p for p in parts]
    else:
        ends = {p[0]: i for i, p in reversed(list(enumerate(parts))) if p[0] in ("start", "end")}
        if len(ends) == 2:
            first, second = sorted((parts[ends["start"]][1:], parts[ends["end"]][1:]), key=repr)
            parts[ends["start"]], parts[ends["end"]] = ("start", *first), ("end", *second)
    return (str(node.name), *parts)


def _residual(node: Any, *, keepout: bool = True) -> Counter:
    """The tokens of an item that no named field covers. A field's node is left out once, and only in its plain
    form, so a second one or one with more in it is still compared. The net is compared by its name."""
    plain = {
        "uuid": 1, "tstamp": 1, "width": 1, "size": 1, "drill": 1, "layer": 1,
        "start": 2, "mid": 2, "end": 2, "at": 2,
    }  # fmt: skip
    taken: set[str] = set()
    rest: Counter = Counter()
    for c in node.children:
        if c.is_atom:
            rest[_canon(c)] += 1
            continue
        name = str(c.name)
        if name in _FILL_TAGS or (node.name == "zone" and name == "polygon") or (name == "keepout" and not keepout):
            continue
        atoms = all(v.is_atom for v in c.children)
        covered = atoms and (name in ("net", "net_name", "layers") or plain.get(name) == len(c.children))
        if covered and name not in taken:
            taken.add(name)
            continue
        rest[_canon(c)] += 1
    return rest


def _changed_tokens(a: _Item, b: _Item) -> list[str]:
    keepout = a.keepout == b.keepout
    ra, rb = _residual(a.node, keepout=keepout), _residual(b.node, keepout=keepout)
    return sorted({part[0] or "flag" for part in (ra - rb) + (rb - ra)})


def _fill(item: _Item) -> list[Any]:
    return [_canon(c) for c in item.node.children if not c.is_atom and c.name in _FILL_TAGS]


def _error(reason: str) -> dict[str, Any]:
    return {"status": "error", "ok": False, "reason": reason, "note": _NOTE}


def _round_mm(val: float, decimals: int = 4) -> float:
    r = round(float(val), decimals)
    return 0.0 if r == 0.0 else r


def _parse_xy(node: Any, name: str) -> tuple[float, float]:
    c = raw_geometry.child(node, name)
    if c is None or len(c.values) < 2:
        raise raw_geometry.RawGeometryError(f"missing or malformed ({name} x y)")
    return (raw_geometry.num(c.values[0], f"{name}.x"), raw_geometry.num(c.values[1], f"{name}.y"))


def _parse_float(node: Any, name: str) -> float:
    c = raw_geometry.child(node, name)
    if c is None or not c.values:
        raise raw_geometry.RawGeometryError(f"missing or malformed ({name} value)")
    return raw_geometry.num(c.values[0], name)


def _parse_layers(node: Any, *, allow_single: bool, allow_multi: bool) -> tuple[str, ...]:
    if allow_single:
        single = raw_geometry.child(node, "layer")
        if single is not None and single.values:
            return (str(single.values[0]),)
    if allow_multi:
        multi = raw_geometry.child(node, "layers")
        if multi is not None and multi.values:
            return tuple(sorted(str(v) for v in multi.values))
    raise raw_geometry.RawGeometryError("missing layer/layers")


def _canon_pair(a: tuple[float, float], b: tuple[float, float]) -> tuple[tuple[float, float], tuple[float, float]]:
    return (a, b) if a <= b else (b, a)


def _parse_zone_outline(node: Any) -> tuple[tuple[tuple[tuple[float, float], ...], ...], tuple[str, ...]]:
    """The points of each outline polygon (an arc gives its start, mid and end) and what each is made of."""
    polys: list[tuple[tuple[float, float], ...]] = []
    shape: list[str] = []
    for child in node.children:
        if child.is_atom or child.name != "polygon":
            continue
        pts_node = raw_geometry.child(child, "pts")
        if pts_node is None:
            raise raw_geometry.RawGeometryError("zone polygon missing (pts ...)")
        pts: list[tuple[float, float]] = []
        kinds: list[str] = []
        for p in pts_node.children:
            if not p.is_atom and p.name == "arc":
                pts.extend(_parse_xy(p, name) for name in ("start", "mid", "end"))
            elif p.is_atom or p.name != "xy":
                raise raw_geometry.RawGeometryError(f"zone polygon has a ({p.name} ...) that is not read")
            elif len(p.values) < 2:
                raise raw_geometry.RawGeometryError("zone polygon has malformed (xy ...)")
            else:
                pts.append((raw_geometry.num(p.values[0], "xy.x"), raw_geometry.num(p.values[1], "xy.y")))
            kinds.append(str(p.name))
        if len(pts) < 3:
            raise raw_geometry.RawGeometryError("zone polygon has fewer than 3 points")
        polys.append(tuple(pts))
        shape.append(" ".join(kinds))
    if not polys:
        raise raw_geometry.RawGeometryError("zone outline has no polygons")
    return tuple(polys), tuple(shape)


def _item_id(node: Any) -> str:
    """The item's ``(uuid ...)``, or the ``(tstamp ...)`` KiCad 6 and 7 wrote for it."""
    old = raw_geometry.child(node, "tstamp")
    return raw_geometry.direct_uuid(node) or (str(old.values[0]) if old is not None and old.values else "")


def _parse_item(node: Any, table: dict[int, str]) -> _Item:
    item = _parse_fields(node, table)
    return replace(item, stamped=bool(item.uuid) and not raw_geometry.direct_uuid(node))


def _parse_fields(node: Any, table: dict[int, str]) -> _Item:
    tag = node.name
    uuid = _item_id(node)
    net = raw_geometry.net_name(node, table)
    if tag == "segment":
        start = _parse_xy(node, "start")
        end = _parse_xy(node, "end")
        width = _parse_float(node, "width")
        layers = _parse_layers(node, allow_single=True, allow_multi=True)
        p1, p2 = _canon_pair(start, end)
        return _Item(kind="track", uuid=uuid, net=net, layers=layers, coords=(p1, p2), width_mm=width, node=node)
    if tag == "arc":
        start = _parse_xy(node, "start")
        mid = _parse_xy(node, "mid")
        end = _parse_xy(node, "end")
        width = _parse_float(node, "width")
        layers = _parse_layers(node, allow_single=True, allow_multi=True)
        p1, p2 = _canon_pair(start, end)
        return _Item(kind="arc", uuid=uuid, net=net, layers=layers, coords=(p1, mid, p2), width_mm=width, node=node)
    if tag == "via":
        at = _parse_xy(node, "at")
        size = _parse_float(node, "size")
        drill = _parse_float(node, "drill")
        layers = _parse_layers(node, allow_single=False, allow_multi=True)
        return _Item(kind="via", uuid=uuid, net=net, layers=layers, coords=(at,), size_mm=size, drill_mm=drill, node=node)
    if tag == "zone":
        layers = _parse_layers(node, allow_single=True, allow_multi=True)
        outline, shape = _parse_zone_outline(node)
        keepout = raw_geometry.child(node, "keepout") is not None
        return _Item(kind="zone", uuid=uuid, net=net, layers=layers, coords=outline, outline=outline, shape=shape, keepout=keepout, node=node)
    raise raw_geometry.RawGeometryError(f"unsupported item tag {tag!r}")


def _read_root_items(root: Any, side: str) -> tuple[list[_Item], list[dict[str, Any]]]:
    if root.name != "kicad_pcb":
        raise raw_geometry.RawGeometryError(f"not a board: the file is a ({root.name} ...)")
    table = raw_geometry.net_table(root)
    items: list[_Item] = []
    unreadable: list[dict[str, Any]] = []
    for node in root.children:
        if node.is_atom or node.name not in _ITEM_TAGS:
            continue
        try:
            items.append(_parse_item(node, table))
        except Exception as exc:  # noqa: BLE001 - report every unreadable item as incomplete
            try:
                uid = _item_id(node)
            except Exception:  # noqa: BLE001
                uid = ""
            kind = "track" if node.name == "segment" else str(node.name)
            unreadable.append({"side": side, "kind": kind, "uuid": uid, "reason": str(exc)})
    return items, unreadable


def _pt_dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _unshared_stamps(items: list[_Item]) -> list[_Item]:
    """``items``, where a tstamp that several of one kind carry is no id."""
    seen = Counter((i.kind, i.uuid) for i in items if i.stamped)
    return [replace(i, uuid="") if i.stamped and seen[i.kind, i.uuid] > 1 else i for i in items]


def _cell(pos_tol_mm: float) -> float:
    return max(pos_tol_mm, 0.001)


def _near(a: _Item, b: _Item, tol: float) -> bool:
    """Same layers and every point within ``tol``; a track or arc also with its ends the other way round."""
    if a.layers != b.layers or len(a.coords) != len(b.coords):
        return False
    pa, pb = (
        (i.coords if i.kind != "zone" else tuple(p for poly in i.coords for p in poly)) for i in (a, b)
    )
    if len(pa) != len(pb):
        return False
    ways = (pb,) if a.kind in ("zone", "via") else (pb, pb[::-1])
    return any(all(_pt_dist(p, q) <= tol for p, q in zip(pa, way, strict=True)) for way in ways)


def _content(item: _Item) -> str:
    """The item as written, without its id."""
    return repr([part for part in _canon_top(item.node)[1:] if part[0] not in ("uuid", "tstamp")])


def _match_by_place(
    before: list[_Item], after: list[_Item], tol: float
) -> tuple[list[tuple[_Item, _Item]], set[int]]:
    """Pairs of the items left after the id match, and the ``id()`` of those whose counterpart is not known.

    An item's neighbours are the other side's items at its place. Items equal in all but their id pair first;
    then two that are each other's only neighbour. What still has a free neighbour is neither removed nor added."""
    cell = _cell(tol)
    grid: dict[tuple[Any, ...], list[_Item]] = defaultdict(list)

    def key(item: _Item, point: tuple[float, float], dx: int = 0, dy: int = 0) -> tuple[Any, ...]:
        return (item.layers, math.floor(point[0] / cell) + dx, math.floor(point[1] / cell) + dy)

    def points(item: _Item) -> tuple[tuple[float, float], ...]:
        return item.coords if item.kind != "zone" else tuple(p for poly in item.coords for p in poly)

    for item in after:
        for point in {points(item)[0], points(item)[-1]}:
            grid[key(item, point)].append(item)
    near: dict[int, list[_Item]] = {}
    for item in before:
        found = {
            id(o): o
            for dx in (-1, 0, 1)
            for dy in (-1, 0, 1)
            for o in grid.get(key(item, points(item)[0], dx, dy), ())
            if _near(item, o, cell)
        }
        near[id(item)] = list(found.values())

    pairs: list[tuple[_Item, _Item]] = []
    used: set[int] = set()

    def pair(a: _Item, b: _Item) -> None:
        pairs.append((a, b))
        used.update((id(a), id(b)))

    for item in before:
        content = _content(item)
        same = next((o for o in near[id(item)] if id(o) not in used and _content(o) == content), None)
        if same is not None:
            pair(item, same)
    wanted: Counter[int] = Counter(id(o) for item in before if id(item) not in used for o in near[id(item)] if id(o) not in used)
    for item in before:
        free = [o for o in near[id(item)] if id(o) not in used]
        if id(item) not in used and len(free) == 1 and wanted[id(free[0])] == 1:
            pair(item, free[0])
    doubt: set[int] = set()
    for item in before:
        free = [o for o in near[id(item)] if id(o) not in used]
        if id(item) not in used and free:
            doubt.add(id(item))
            doubt.update(id(o) for o in free)
    return pairs, doubt


def _format_coords(item: _Item) -> Any:
    if item.kind == "via":
        return [_round_mm(item.coords[0][0]), _round_mm(item.coords[0][1])]
    if item.kind in ("track", "arc"):
        return [[_round_mm(p[0]), _round_mm(p[1])] for p in item.coords]
    polys = [[[_round_mm(p[0]), _round_mm(p[1])] for p in poly] for poly in (item.outline or ())]
    return polys[0] if len(polys) == 1 else polys


def _item_summary(item: _Item) -> dict[str, Any]:
    out: dict[str, Any] = {
        "uuid": item.uuid,
        "net": item.net,
        "layers": list(item.layers),
        "position": _format_coords(item),
    }
    if item.width_mm is not None:
        out["width_mm"] = _round_mm(item.width_mm, 6)
    if item.size_mm is not None:
        out["size_mm"] = _round_mm(item.size_mm, 6)
    if item.drill_mm is not None:
        out["drill_mm"] = _round_mm(item.drill_mm, 6)
    if item.kind == "zone":
        out["keepout"] = item.keepout
    return out


def _diff_fields(a: _Item, b: _Item, pos_tol_mm: float) -> list[str]:
    changed: list[str] = []
    if a.net != b.net:
        changed.append("net")
    if a.layers != b.layers:
        changed.append("layer")
    if a.width_mm is not None and b.width_mm is not None and abs(a.width_mm - b.width_mm) > _DIM_TOL_MM:
        changed.append("width")
    if a.size_mm is not None and b.size_mm is not None and abs(a.size_mm - b.size_mm) > _DIM_TOL_MM:
        changed.append("size")
    if a.drill_mm is not None and b.drill_mm is not None and abs(a.drill_mm - b.drill_mm) > _DIM_TOL_MM:
        changed.append("drill")
    if a.kind == "zone":
        if a.keepout != b.keepout:
            changed.append("keepout")
        oa, ob = a.outline or (), b.outline or ()
        if a.shape != b.shape or len(oa) != len(ob) or any(
            len(pa) != len(pb) or any(_pt_dist(p, q) > pos_tol_mm for p, q in zip(pa, pb, strict=True))
            for pa, pb in zip(oa, ob, strict=True)
        ):
            changed.append("outline")
    else:
        ways = (b.coords,) if a.kind == "via" else (b.coords, b.coords[::-1])
        if len(a.coords) != len(b.coords) or all(
            any(_pt_dist(p, q) > pos_tol_mm for p, q in zip(a.coords, way, strict=True)) for way in ways
        ):
            changed.append("moved")
    return changed


def _line_for(row: dict[str, Any]) -> str:
    return f"{row['kind']}\t{row['change']}\t{row['net']}\t{row['uuid']}\t{row['position']}"


def _validate_args(pos_tol_mm: float, nets: list[str] | None) -> dict[str, Any] | None:
    if isinstance(pos_tol_mm, bool) or not isinstance(pos_tol_mm, (int, float)) or not math.isfinite(pos_tol_mm) or pos_tol_mm < 0:
        return _error(f"pos_tol_mm must be a finite number >= 0, got {pos_tol_mm!r}")
    if nets is not None and (not isinstance(nets, list) or not all(isinstance(n, str) for n in nets)):
        return _error("nets must be a list of net name strings or null")
    return None


def compare_board_roots(
    before_root: Any,
    after_root: Any,
    *,
    before_pcb: str = "<before>",
    after_pcb: str = "<after>",
    pos_tol_mm: float = 0.001,
    nets: list[str] | None = None,
    detail: bool = False,
) -> dict[str, Any]:
    """Compare two parsed board trees (see the module docstring)."""
    if err := _validate_args(pos_tol_mm, nets):
        return err

    try:
        before_items, before_bad = _read_root_items(before_root, "before")
    except Exception as exc:  # noqa: BLE001
        return _error(f"could not read before_pcb_path: {exc}")
    try:
        after_items, after_bad = _read_root_items(after_root, "after")
    except Exception as exc:  # noqa: BLE001
        return _error(f"could not read after_pcb_path: {exc}")

    if nets is not None:
        unknown = sorted(set(nets) - _net_names(before_root) - _net_names(after_root))
        if unknown:
            return _error(f"nets names no net of either board: {unknown}")

    before_tops = Counter(_canon_top(n) for n in before_root.children)
    after_tops = Counter(_canon_top(n) for n in after_root.children)

    return _diff_items(
        before_items,
        after_items,
        before_bad + after_bad,
        before_pcb=before_pcb,
        after_pcb=after_pcb,
        pos_tol_mm=pos_tol_mm,
        nets=nets,
        detail=detail,
        gone=before_tops - after_tops,
        new=after_tops - before_tops,
    )


def _net_names(root: Any) -> set[str]:
    """Every net a node of the board names, and "" for no net."""
    table = raw_geometry.net_table(root)
    names = {"", *table.values()}
    nodes = [n for top in root.children if not top.is_atom for n in (top, *(top.children if top.name == "footprint" else ()))]
    for node in nodes:
        net = None if node.is_atom else raw_geometry.child(node, "net")
        if net is None:
            continue
        try:
            names.add(raw_geometry.net_node_name(net, table))
        except raw_geometry.RawGeometryError:
            continue
    return names


def compare_board_revisions(
    before_pcb_path: str,
    after_pcb_path: str,
    pos_tol_mm: float = 0.001,
    nets: list[str] | None = None,
    detail: bool = False,
) -> dict[str, Any]:
    """``compare_board_roots`` on two board files."""
    if err := _validate_args(pos_tol_mm, nets):
        return err

    before_path = Path(before_pcb_path)
    after_path = Path(after_pcb_path)
    for label, p in (("before_pcb_path", before_path), ("after_pcb_path", after_path)):
        if not p.is_file():
            return _error(f"{label} not found: {p}")

    try:
        before_root = write_layer.load(before_path)
    except Exception as exc:  # noqa: BLE001
        return _error(f"could not load before_pcb_path: {exc}")
    try:
        after_root = write_layer.load(after_path)
    except Exception as exc:  # noqa: BLE001
        return _error(f"could not load after_pcb_path: {exc}")

    return compare_board_roots(
        before_root,
        after_root,
        before_pcb=str(before_path),
        after_pcb=str(after_path),
        pos_tol_mm=pos_tol_mm,
        nets=nets,
        detail=detail,
    )


def _diff_items(
    before_items: list[_Item],
    after_items: list[_Item],
    unreadable: list[dict[str, Any]],
    *,
    before_pcb: str,
    after_pcb: str,
    pos_tol_mm: float,
    nets: list[str] | None,
    detail: bool,
    gone: Counter,
    new: Counter,
) -> dict[str, Any]:
    unmatched: list[dict[str, Any]] = []
    changes: list[dict[str, Any]] = []
    incomplete_reasons: list[str] = []
    if unreadable:
        incomplete_reasons.append(f"{len(unreadable)} item(s) could not be read")

    net_filter = set(nets) if nets is not None else None

    def _keep(item: _Item, other: _Item | None = None) -> bool:
        if net_filter is None:
            return True
        if item.net in net_filter:
            return True
        return other is not None and other.net in net_filter

    by_kind_before: dict[str, list[_Item]] = defaultdict(list)
    by_kind_after: dict[str, list[_Item]] = defaultdict(list)
    for it in _unshared_stamps(before_items):
        by_kind_before[it.kind].append(it)
    for it in _unshared_stamps(after_items):
        by_kind_after[it.kind].append(it)

    shared_uuid_count = 0
    doubtful = 0
    notes: Counter[str] = Counter()
    for kind in ("track", "arc", "via", "zone"):
        b_list = by_kind_before.get(kind, [])
        a_list = by_kind_after.get(kind, [])

        b_uuid_counts = Counter(it.uuid for it in b_list if it.uuid)
        a_uuid_counts = Counter(it.uuid for it in a_list if it.uuid)
        for u in unreadable:
            if u["kind"] == kind and u["uuid"]:
                (b_uuid_counts if u["side"] == "before" else a_uuid_counts)[u["uuid"]] += 1
        dup_uuids = {u for u, c in b_uuid_counts.items() if c > 1} | {u for u, c in a_uuid_counts.items() if c > 1}

        b_rem: list[_Item] = []
        a_rem: list[_Item] = []
        for it in b_list:
            if it.uuid and it.uuid in dup_uuids:
                unmatched.append({"side": "before", "kind": kind, **_item_summary(it), "reason": "shared_uuid"})
                shared_uuid_count += 1
            else:
                b_rem.append(it)
        for it in a_list:
            if it.uuid and it.uuid in dup_uuids:
                unmatched.append({"side": "after", "kind": kind, **_item_summary(it), "reason": "shared_uuid"})
                shared_uuid_count += 1
            else:
                a_rem.append(it)

        # Step 2: unique UUID match
        b_by_uuid = {it.uuid: it for it in b_rem if it.uuid}
        a_by_uuid = {it.uuid: it for it in a_rem if it.uuid}
        matched_b: set[int] = set()
        matched_a: set[int] = set()
        pairs: list[tuple[_Item, _Item, str]] = []
        for uid, bit in b_by_uuid.items():
            if uid in a_by_uuid:
                ait = a_by_uuid[uid]
                matched_b.add(id(bit))
                matched_a.add(id(ait))
                pairs.append((bit, ait, "uuid"))

        b_left = [it for it in b_rem if id(it) not in matched_b]
        a_left = [it for it in a_rem if id(it) not in matched_a]

        # Step 3: match by place
        placed, ambiguous = _match_by_place(b_left, a_left, pos_tol_mm)
        pairs.extend((bit, ait, "position_layer") for bit, ait in placed)
        matched_b2 = {id(bit) for bit, _ in placed}
        matched_a2 = {id(ait) for _, ait in placed}

        for bit, ait, matched_by in pairs:
            fields = _diff_fields(bit, ait, pos_tol_mm)
            tokens = _changed_tokens(bit, ait)
            if tokens:
                fields.append("other")
            if _fill(bit) != _fill(ait):
                notes["zone stored fill"] += 1
            if bit.uuid != ait.uuid:
                notes["uuid"] += 1
            if not fields and (bit.coords, bit.width_mm, bit.size_mm, bit.drill_mm) != (ait.coords, ait.width_mm, ait.size_mm, ait.drill_mm):
                notes["within tolerance"] += 1
            if not _keep(bit, ait):
                if fields:
                    notes["outside the nets filter"] += 1
                continue
            if not fields:
                continue
            change = _CHANGE_BY_FIELD[fields[0]] if len(fields) == 1 else "modified"
            changes.append({
                "kind": kind,
                "change": change,
                "changed_fields": fields,
                "changed_tokens": tokens,
                "matched_by": matched_by,
                "uuid": ait.uuid or bit.uuid,
                "net": ait.net,
                "position": _format_coords(ait),
                "before": _item_summary(bit),
                "after": _item_summary(ait),
            })

        for side, change, left, matched, others in (
            ("before", "removed", b_left, matched_b2, a_list),
            ("after", "added", a_left, matched_a2, b_list),
        ):
            other_side = "after" if side == "before" else "before"
            unread = any(u["side"] == other_side and u["kind"] == kind for u in unreadable)
            shared = [o for o in others if o.uuid in dup_uuids]
            for it in left:
                if id(it) in matched:
                    continue
                reason = "counterpart_unreadable" if unread else "counterpart_shared_uuid" if any(_near(it, o, _cell(pos_tol_mm)) for o in shared) else "ambiguous_position" if id(it) in ambiguous else ""
                if reason:
                    unmatched.append({"side": side, "kind": kind, **_item_summary(it), "reason": reason})
                    doubtful += 1
                    continue
                if not _keep(it):
                    notes["outside the nets filter"] += 1
                    continue
                changes.append({
                    "kind": kind,
                    "change": change,
                    "changed_fields": [change],
                    "changed_tokens": [],
                    "matched_by": None,
                    "uuid": it.uuid,
                    "net": it.net,
                    "position": _format_coords(it),
                    "before": _item_summary(it) if side == "before" else None,
                    "after": _item_summary(it) if side == "after" else None,
                })

    if shared_uuid_count:
        incomplete_reasons.append(f"{shared_uuid_count} item(s) with shared uuid were not matched by guess")

    if doubtful:
        incomplete_reasons.append(f"{doubtful} item(s) may have a counterpart that was not read or not matched")

    # What differs outside the items: the other top-level nodes, by name.
    others = sorted({str(k[0]) for k in (*gone, *new) if k[0] not in _ITEM_TAGS})
    not_compared = [
        {"what": name, "before": sum(n for k, n in gone.items() if k[0] == name), "after": sum(n for k, n in new.items() if k[0] == name)}
        for name in others
    ] + [{"what": what, "items": n} for what, n in sorted(notes.items())]
    identical = not gone and not new
    if not identical and not (changes or unmatched or not_compared or unreadable):
        not_compared = [{"what": "the order or form of tokens", "items": sum(gone.values())}]
    if not_compared:
        incomplete_reasons.append("something differs that no row covers: " + ", ".join(e["what"] for e in not_compared))

    changes.sort(key=lambda r: (r["kind"], r["change"], r["net"], r["uuid"], str(r["position"])))
    by_change = dict(sorted(Counter(r["change"] for r in changes).items()))
    by_kind = dict(sorted(Counter(r["kind"] for r in changes).items()))
    by_net_counts: dict[str, Counter[str]] = defaultdict(Counter)
    for r in changes:
        by_net_counts[r["net"]][r["change"]] += 1
        if r["before"] is not None and r["before"]["net"] != r["net"]:
            by_net_counts[r["before"]["net"]][r["change"]] += 1
    by_net = {net: dict(sorted(cnt.items())) for net, cnt in sorted(by_net_counts.items())}

    coverage_complete = not unreadable and not unmatched and not not_compared
    if changes or unmatched:
        status = "findings"
    elif unreadable or not identical:
        status = "incomplete"
    else:
        status = "none_found"

    truncated = not detail and len(changes) > _MAX_CHANGES_SUMMARY
    shown = changes if detail else changes[:_MAX_CHANGES_SUMMARY]
    return {
        "status": status,
        "before_pcb": before_pcb,
        "after_pcb": after_pcb,
        "summary": {
            "total_changes": len(changes),
            "by_change": by_change,
            "by_kind": by_kind,
            "unmatched_shared_uuid": shared_uuid_count,
            "unreadable_items": len(unreadable),
            "coverage_complete": coverage_complete,
        },
        "changes": shown,
        "changes_count": len(changes),
        "changes_truncated": truncated,
        "by_net": by_net,
        "unmatched": unmatched,
        "not_compared": not_compared,
        "unreadable_items": unreadable,
        "incomplete_reasons": incomplete_reasons,
        "lines": [_line_for(r) for r in shown],
        "note": _NOTE,
    }
