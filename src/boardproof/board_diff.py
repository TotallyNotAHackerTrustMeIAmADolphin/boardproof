"""Read-only comparison of two revisions of a KiCad PCB (issue 739).

Compares top-level copper tracks (`segment`), arcs (`arc`), vias (`via`), and
zone outlines (`zone`) from the raw S-expressions (`write_layer.load` and
`raw_geometry`, CLAUDE.md hard rule 2). Stored zone fill (`filled_polygon`,
`fill_segments`) is ignored because fill changes on every refill.

Matching order per item kind:
1. Items sharing a UUID with another item of the same kind in the same file
   are never matched by guess; they are listed in `unmatched` with
   `reason: "shared_uuid"` and mark coverage incomplete.
2. Unique non-empty UUID match across both files.
3. Fallback match by exact rounded `(position, layer)` signature for items
   left unmatched after step 2 (e.g. when a router assigns new UUIDs), only
   when the signature is unique on both sides.

Unreadable items are recorded in `unreadable_items` and mark coverage
incomplete (`none_found` is never returned when anything was unreadable or
ambiguous). Not a DRC run and not `verify_board`.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from boardproof import raw_geometry, write_layer

_MAX_CHANGES_SUMMARY = 50
_DIM_TOL_MM = 1e-6
_NOTE = (
    "Read-only comparison of raw board S-expressions (tracks, arcs, vias, and zone outlines; "
    "stored zone fill is ignored). Not a DRC run and not verify_board."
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
    keepout: bool = False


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


def _parse_zone_outline(node: Any) -> tuple[tuple[tuple[float, float], ...], ...]:
    polys: list[tuple[tuple[float, float], ...]] = []
    for child in node.children:
        if child.is_atom or child.name != "polygon":
            continue
        pts_node = raw_geometry.child(child, "pts")
        if pts_node is None:
            raise raw_geometry.RawGeometryError("zone polygon missing (pts ...)")
        pts: list[tuple[float, float]] = []
        for p in pts_node.children:
            if p.is_atom or p.name != "xy" or len(p.values) < 2:
                raise raw_geometry.RawGeometryError("zone polygon has malformed (xy ...)")
            pts.append((raw_geometry.num(p.values[0], "xy.x"), raw_geometry.num(p.values[1], "xy.y")))
        if len(pts) < 3:
            raise raw_geometry.RawGeometryError("zone polygon has fewer than 3 points")
        polys.append(tuple(pts))
    if not polys:
        raise raw_geometry.RawGeometryError("zone outline has no polygons")
    return tuple(polys)


def _parse_item(node: Any, table: dict[int, str]) -> _Item:
    tag = node.name
    uuid = raw_geometry.direct_uuid(node)
    net = raw_geometry.net_name(node, table)
    if tag == "segment":
        start = _parse_xy(node, "start")
        end = _parse_xy(node, "end")
        width = _parse_float(node, "width")
        layers = _parse_layers(node, allow_single=True, allow_multi=False)
        p1, p2 = _canon_pair(start, end)
        return _Item(kind="track", uuid=uuid, net=net, layers=layers, coords=(p1, p2), width_mm=width)
    if tag == "arc":
        start = _parse_xy(node, "start")
        mid = _parse_xy(node, "mid")
        end = _parse_xy(node, "end")
        width = _parse_float(node, "width")
        layers = _parse_layers(node, allow_single=True, allow_multi=False)
        p1, p2 = _canon_pair(start, end)
        return _Item(kind="arc", uuid=uuid, net=net, layers=layers, coords=(p1, mid, p2), width_mm=width)
    if tag == "via":
        at = _parse_xy(node, "at")
        size = _parse_float(node, "size")
        drill = _parse_float(node, "drill")
        layers = _parse_layers(node, allow_single=False, allow_multi=True)
        return _Item(kind="via", uuid=uuid, net=net, layers=layers, coords=(at,), size_mm=size, drill_mm=drill)
    if tag == "zone":
        layers = _parse_layers(node, allow_single=True, allow_multi=True)
        outline = _parse_zone_outline(node)
        keepout = raw_geometry.child(node, "keepout") is not None
        return _Item(kind="zone", uuid=uuid, net=net, layers=layers, coords=outline, outline=outline, keepout=keepout)
    raise raw_geometry.RawGeometryError(f"unsupported item tag {tag!r}")


def _read_root_items(root: Any, side: str) -> tuple[list[_Item], list[dict[str, Any]]]:
    table = raw_geometry.net_table(root)
    items: list[_Item] = []
    unreadable: list[dict[str, Any]] = []
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc", "via", "zone"):
            continue
        try:
            items.append(_parse_item(node, table))
        except Exception as exc:  # noqa: BLE001 - report every unreadable item as incomplete
            try:
                uid = raw_geometry.direct_uuid(node)
            except Exception:  # noqa: BLE001
                uid = ""
            kind = "track" if node.name == "segment" else str(node.name)
            unreadable.append({"side": side, "kind": kind, "uuid": uid, "reason": str(exc)})
    return items, unreadable


def _pt_dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _pos_key(item: _Item, decimals: int = 3) -> tuple[Any, ...]:
    if item.kind == "zone":
        polys = tuple(
            tuple((_round_mm(p[0], decimals), _round_mm(p[1], decimals)) for p in poly)
            for poly in (item.outline or ())
        )
        return (item.kind, item.layers, polys)
    pts = tuple((_round_mm(p[0], decimals), _round_mm(p[1], decimals)) for p in item.coords)
    return (item.kind, item.layers, pts)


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
        if len(oa) != len(ob) or any(
            len(pa) != len(pb) or any(_pt_dist(p, q) > pos_tol_mm for p, q in zip(pa, pb, strict=True))
            for pa, pb in zip(oa, ob, strict=True)
        ):
            changed.append("outline")
    else:
        if len(a.coords) != len(b.coords) or any(
            _pt_dist(p, q) > pos_tol_mm for p, q in zip(a.coords, b.coords, strict=True)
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
    """Compare tracks, arcs, vias, and zone outlines between two parsed board trees."""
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

    return _diff_items(
        before_items,
        after_items,
        before_bad + after_bad,
        before_pcb=before_pcb,
        after_pcb=after_pcb,
        pos_tol_mm=pos_tol_mm,
        nets=nets,
        detail=detail,
    )


def compare_board_revisions(
    before_pcb_path: str,
    after_pcb_path: str,
    pos_tol_mm: float = 0.001,
    nets: list[str] | None = None,
    detail: bool = False,
) -> dict[str, Any]:
    """Compare tracks, arcs, vias, and zone outlines between two PCB revisions."""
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
    for it in before_items:
        by_kind_before[it.kind].append(it)
    for it in after_items:
        by_kind_after[it.kind].append(it)

    shared_uuid_count = 0
    for kind in ("track", "arc", "via", "zone"):
        b_list = by_kind_before.get(kind, [])
        a_list = by_kind_after.get(kind, [])

        b_uuid_counts = Counter(it.uuid for it in b_list if it.uuid)
        a_uuid_counts = Counter(it.uuid for it in a_list if it.uuid)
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

        # Step 3: fallback exact rounded (position, layer) match when unique on both sides
        b_by_key: dict[tuple[Any, ...], list[_Item]] = defaultdict(list)
        a_by_key: dict[tuple[Any, ...], list[_Item]] = defaultdict(list)
        for it in b_left:
            b_by_key[_pos_key(it)].append(it)
        for it in a_left:
            a_by_key[_pos_key(it)].append(it)

        matched_b2: set[int] = set()
        matched_a2: set[int] = set()
        for key, bl in b_by_key.items():
            al = a_by_key.get(key)
            if len(bl) == 1 and al is not None and len(al) == 1:
                bit, ait = bl[0], al[0]
                matched_b2.add(id(bit))
                matched_a2.add(id(ait))
                pairs.append((bit, ait, "position_layer"))

        for bit, ait, matched_by in pairs:
            if not _keep(bit, ait):
                continue
            fields = _diff_fields(bit, ait, pos_tol_mm)
            if not fields:
                continue
            change = _CHANGE_BY_FIELD[fields[0]] if len(fields) == 1 else "modified"
            changes.append({
                "kind": kind,
                "change": change,
                "changed_fields": fields,
                "matched_by": matched_by,
                "uuid": ait.uuid or bit.uuid,
                "net": ait.net,
                "position": _format_coords(ait),
                "before": _item_summary(bit),
                "after": _item_summary(ait),
            })

        for it in b_left:
            if id(it) in matched_b2 or not _keep(it):
                continue
            changes.append({
                "kind": kind,
                "change": "removed",
                "changed_fields": ["removed"],
                "matched_by": None,
                "uuid": it.uuid,
                "net": it.net,
                "position": _format_coords(it),
                "before": _item_summary(it),
                "after": None,
            })
        for it in a_left:
            if id(it) in matched_a2 or not _keep(it):
                continue
            changes.append({
                "kind": kind,
                "change": "added",
                "changed_fields": ["added"],
                "matched_by": None,
                "uuid": it.uuid,
                "net": it.net,
                "position": _format_coords(it),
                "before": None,
                "after": _item_summary(it),
            })

    if shared_uuid_count:
        incomplete_reasons.append(f"{shared_uuid_count} item(s) with shared uuid were not matched by guess")

    changes.sort(key=lambda r: (r["kind"], r["change"], r["net"], r["uuid"], str(r["position"])))
    by_change = dict(sorted(Counter(r["change"] for r in changes).items()))
    by_kind = dict(sorted(Counter(r["kind"] for r in changes).items()))
    by_net_counts: dict[str, Counter[str]] = defaultdict(Counter)
    for r in changes:
        by_net_counts[r["net"]][r["change"]] += 1
        if r["before"] is not None and r["before"]["net"] != r["net"]:
            by_net_counts[r["before"]["net"]][r["change"]] += 1
    by_net = {net: dict(sorted(cnt.items())) for net, cnt in sorted(by_net_counts.items())}

    coverage_complete = not unreadable and shared_uuid_count == 0
    if changes or unmatched:
        status = "findings"
    elif not coverage_complete:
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
        "unreadable_items": unreadable,
        "incomplete_reasons": incomplete_reasons,
        "lines": [_line_for(r) for r in shown],
        "note": _NOTE,
    }
