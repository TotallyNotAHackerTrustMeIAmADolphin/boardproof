"""Distance of copper to the solder mask openings of other nets (GitHub issue 740).

Read-only. For every solder mask opening on a side (pads, untented vias, mask graphics), finds the
nearest track (segment or arc), via or zone pour of another net on that side, reporting both the
distance to the mask opening edge and the distance to the opening's copper (when it has copper on
that side), sorted smallest first. A caller-supplied ``min_mm`` marks rows below it. Any foreign
copper item strictly inside a mask opening gets its own row with ``bare: true``.

Reuses ``connector_pin_labels.effective_mask_margin`` (pad, footprint, board setup order),
``reference_text_placement._tented`` (via tenting), ``raw_geometry`` (pads, nets, zones, arcs) and
``changed_copper`` (piece geometry). Never modifies any file and never guesses an unreadable opening:
any opening or copper item that cannot be read sets ``coverage_complete: false`` and
``status: "incomplete"``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from boardproof import (
    changed_copper,
    connector_pin_labels,
    output_detail,
    raw_geometry,
    reference_text_placement,
    write_layer,
)

SIDES: tuple[tuple[str, str, str], ...] = (
    ("front", "F.Cu", "F.Mask"),
    ("back", "B.Cu", "B.Mask"),
)
_MASK_WILDS = ("*.Mask", "F&B.Mask")
_CU_WILDS = ("*.Cu", "F&B.Cu")
_BARE_AREA_EPS = 1e-10
_ROUND_DIGITS = 4

NOT_CHECKED = [
    "Only tracks (segments and arcs), vias and stored zone fills are checked as foreign copper; other pads are not compared here.",
    "Zone pours come from stored filled_polygon entries; refill zones first for up-to-date pours.",
    "Not a verdict on the board and not verify_board.",
]


@dataclass(frozen=True)
class _Opening:
    side: str
    kind: str  # "pad", "via", "graphic"
    label: dict[str, Any]
    net: str
    margin_mm: float
    opening: Any  # Shapely geometry
    copper: Any | None  # Shapely geometry or None (mask-only graphic/pad)


@dataclass(frozen=True)
class _CopperItem:
    side: str
    kind: str  # "track", "arc", "via", "pour"
    label: dict[str, Any]
    net: str
    geom: Any  # Shapely geometry


def _kids(node: Any, *names: str) -> list[Any]:
    return [c for c in node.children if not c.is_atom and c.name in names]


def _same_net(a: str, b: str) -> bool:
    """Two items without a net are never treated as the same net."""
    return bool(a) and a == b


def _error(reason: str, **extra: Any) -> dict[str, Any]:
    return {"status": "error", "reason": reason, **extra}


def _tented_state(node: Any | None, side: str, what: str) -> bool | None:
    """Return True/False if ``(tenting ...)`` clearly covers or uncovers ``side``, None if absent.
    Raises ValueError if a ``(tenting ...)`` token is present but unreadable."""
    if node is None:
        return None
    own = _kids(node, "tenting")
    if not own:
        return None
    if len(own) > 1:
        raise ValueError(f"{what} has multiple (tenting ...) settings")
    tok = own[0]
    atoms = [str(v) for v in tok.values]
    children = [c for c in tok.children if not c.is_atom]
    if not atoms and not children:
        raise ValueError(f"{what} has an empty (tenting) setting")
    if atoms:
        if children:
            raise ValueError(f"{what} has an unreadable (tenting ...) setting for {side}")
        if atoms == ["none"]:
            return False
        if not set(atoms) <= {"front", "back"}:
            raise ValueError(f"{what} has an unreadable (tenting ...) setting for {side}")
        return reference_text_placement._tented(node, side)
    for child in children:
        if child.name not in ("front", "back"):
            raise ValueError(f"{what} has an unreadable (tenting ...) setting for {side}")
        if len(child.values) != 1 or str(child.values[0]) not in ("yes", "no"):
            raise ValueError(f"{what} has an unreadable (tenting ...) setting for {side}")
    return reference_text_placement._tented(node, side)


def _buffer_pad(base: Any, margin_mm: float, is_rect: bool) -> Any:
    if margin_mm == 0.0:
        return base
    return base.buffer(margin_mm, join_style="mitre" if is_rect else "round", quad_segs=64)


def _check_dru(pcb_path: Path, unread: list[dict[str, Any]]) -> None:
    rules = pcb_path.with_suffix(".kicad_dru")
    if not rules.is_file():
        return
    try:
        text = rules.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        unread.append({"kind": "rules", "item": rules.name, "reason": f"could not read {rules.name}: {exc}"})
        return
    if "solder_mask_expansion" in text:
        unread.append({
            "kind": "rules",
            "item": rules.name,
            "reason": f"{rules.name} names solder_mask_expansion, so mask opening sizes are not known from board tokens alone",
        })


def _collect_openings_and_copper(
    root: Any,
    selected_sides: tuple[tuple[str, str, str], ...],
) -> tuple[list[_Opening], list[_CopperItem], list[dict[str, Any]], list[str]]:
    openings: list[_Opening] = []
    copper_items: list[_CopperItem] = []
    unread: list[dict[str, Any]] = []
    notes: list[str] = []

    table = raw_geometry.net_table(root)
    copper_layers = raw_geometry.board_copper_layers(root)
    if copper_layers is None:
        raise raw_geometry.RawGeometryError("the board has no (layers ...) table")
    stack = raw_geometry.copper_stack(root)
    setup = next(iter(_kids(root, "setup")), None)
    side_set = {cu_layer: (side_name, mask_layer) for side_name, cu_layer, mask_layer in selected_sides}

    # Pre-check setup tenting if any selected side cannot be interpreted.
    setup_tented: dict[str, bool | None] = {}
    for side_name, _, _ in selected_sides:
        try:
            setup_tented[side_name] = _tented_state(setup, side_name, "board setup")
        except ValueError as exc:
            setup_tented[side_name] = None
            unread.append({"kind": "setup", "side": side_name, "reason": str(exc)})

    from shapely.geometry import LineString, Point, Polygon

    # 1. Footprints: pads (mask openings) and footprint-level mask graphics
    footprints = _kids(root, "footprint")
    for fp_index, fp_node in enumerate(footprints):
        ref = raw_geometry.reference_of(fp_node)
        fp_label = ref or f"footprint#{fp_index}"
        try:
            fx, fy, fangle = raw_geometry.at_of(fp_node, f"footprint {fp_label}")
        except (ValueError, TypeError, IndexError) as exc:
            unread.append({"kind": "footprint", "reference": ref, "uuid": raw_geometry.direct_uuid(fp_node), "reason": str(exc)})
            continue

        for pad_node in _kids(fp_node, "pad"):
            pad_num = next((str(c.value) for c in pad_node.children if c.is_atom), "")
            pad_uid = raw_geometry.direct_uuid(pad_node)
            try:
                pad = raw_geometry.read_pad(pad_node, (fx, fy), fangle, f"footprint {fp_label}", copper_layers).whole()
                pad_layers = set(pad.layers)
                net = raw_geometry.net_name(pad_node, table)
            except (ValueError, TypeError, IndexError) as exc:
                unread.append({"kind": "pad", "reference": ref, "pad": pad_num, "uuid": pad_uid, "reason": str(exc)})
                continue

            for side_name, cu_layer, mask_layer in selected_sides:
                if not (pad_layers & {mask_layer, *_MASK_WILDS}):
                    continue
                try:
                    margin = connector_pin_labels.effective_mask_margin(pad_node, fp_node, setup)
                    copper_geom = None
                    is_rect = False
                    if pad.may_be_on(cu_layer):
                        cu_entry = pad.copper_on(cu_layer)
                        drawing = raw_geometry.pad_drawing(pad, cu_entry, fp_label)
                        if not drawing.exact:
                            raise ValueError(f"pad shape {cu_entry.shape!r} is not measured exactly")
                        copper_geom = changed_copper.pieces_area(list(drawing.hold), hold=True)
                        base_geom = copper_geom
                        is_rect = cu_entry.shape == "rect" and not cu_entry.chamfered
                    else:
                        base_geom = Polygon(raw_geometry.pad_ring(pad, fp_label))
                        is_rect = pad.shape == "rect"
                    opening_geom = _buffer_pad(base_geom, margin, is_rect)
                    if opening_geom.is_empty:
                        continue
                    openings.append(_Opening(
                        side=side_name,
                        kind="pad",
                        label={"kind": "pad", "reference": ref, "pad": pad_num, "net": net, "uuid": pad_uid},
                        net=net,
                        margin_mm=round(margin, _ROUND_DIGITS),
                        opening=opening_geom,
                        copper=copper_geom,
                    ))
                except (ValueError, TypeError, IndexError) as exc:
                    unread.append({
                        "kind": "pad", "side": side_name, "reference": ref, "pad": pad_num,
                        "net": net, "uuid": pad_uid, "reason": str(exc),
                    })

        # Footprint-level graphics/texts on mask layer
        for node in fp_node.children:
            if node.is_atom or node.name in ("pad", "property") and not (connector_pin_labels._item_layers(node) & {m for _, _, m in selected_sides} | set(_MASK_WILDS)):
                continue
            if node.name == "pad":
                continue
            _read_graphic(node, (fx, fy), fangle, ref, setup, selected_sides, openings, unread)

    # 2. Board-level graphics/texts/zones on mask layer
    for node in root.children:
        if node.is_atom or node.name in ("footprint", "via", "segment", "arc", "setup", "layers", "net"):
            continue
        _read_graphic(node, (0.0, 0.0), 0.0, "", setup, selected_sides, openings, unread)

    # 3. Tracks (segments & arcs)
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc"):
            continue
        kind = "track" if node.name == "segment" else "arc"
        uid = raw_geometry.direct_uuid(node)
        try:
            net = raw_geometry.net_name(node, table)
            layer_names = [str(v) for found in _kids(node, "layer", "layers") for v in found.values]
            on_cu = [n for n in layer_names if n in side_set]
            if not on_cu:
                continue
            pts = [changed_copper._xy(node, "start"), changed_copper._xy(node, "end")]
            if node.name == "arc":
                pts = changed_copper._arc_points(pts[0], changed_copper._xy(node, "mid"), pts[1])
            width = changed_copper._num(node, "width")
            core = Point(pts[0]) if len(set(pts)) == 1 else LineString(pts)
            geom = core.buffer(width / 2, quad_segs=64)
            for cu_layer in on_cu:
                side_name, mask_layer = side_set[cu_layer]
                label = {"kind": kind, "net": net, "layer": cu_layer, "width_mm": round(width, _ROUND_DIGITS), "uuid": uid}
                copper_items.append(_CopperItem(side=side_name, kind=kind, label=label, net=net, geom=geom))
                if set(layer_names) & {mask_layer, *_MASK_WILDS}:
                    margin = connector_pin_labels.effective_mask_margin(node, setup)
                    opening_geom = core.buffer(max(0.0, width / 2 + margin), quad_segs=64)
                    if not opening_geom.is_empty:
                        openings.append(_Opening(
                            side=side_name,
                            kind="graphic",
                            label=label,
                            net=net,
                            margin_mm=round(margin, _ROUND_DIGITS),
                            opening=opening_geom,
                            copper=geom,
                        ))
        except (ValueError, TypeError, IndexError, AttributeError) as exc:
            unread.append({"kind": kind, "uuid": uid, "reason": str(exc)})

    # 4. Vias (both as copper items and as untented mask openings)
    for node in _kids(root, "via"):
        uid = raw_geometry.direct_uuid(node)
        try:
            net = raw_geometry.net_name(node, table)
            at = changed_copper._xy(node, "at")
            size_nodes = _kids(node, "size")
            if not size_nodes:
                raise ValueError("via has no (size ...)")
            size = raw_geometry.num(size_nodes[0].values[0], "via size")
            names = [str(v) for found in _kids(node, "layer", "layers") for v in found.values]
            span = names or ([stack[0], stack[-1]] if stack else [])
            if len(span) < 2 or not {span[0], span[-1]} <= set(stack):
                raise raw_geometry.RawGeometryError(f"via names layers {span} that the board lacks")
            own_entries = {str(entry.values[0]): entry for ps in _kids(node, "padstack") for entry in _kids(ps, "layer") if entry.values}
            for side_name, cu_layer, _mask_layer in selected_sides:
                if cu_layer not in (span[0], span[-1]):
                    continue
                entry = own_entries.get(cu_layer)
                across = size
                if entry is not None:
                    shapes = [str(v) for s_node in _kids(entry, "shape") for v in s_node.values]
                    if shapes and shapes != ["circle"]:
                        raise ValueError(f"via {uid} has non-circular padstack shape {shapes!r} on {cu_layer}")
                    s_nodes = _kids(entry, "size")
                    if s_nodes:
                        if len(s_nodes[0].values) != 1:
                            raise ValueError(f"via {uid} has non-circular padstack size on {cu_layer}")
                        across = raw_geometry.num(s_nodes[0].values[0], "via size")
                cu_geom = Point(at).buffer(across / 2, quad_segs=64)
                label = {"kind": "via", "net": net, "at": [round(at[0], _ROUND_DIGITS), round(at[1], _ROUND_DIGITS)], "size_mm": round(across, _ROUND_DIGITS), "uuid": uid}
                copper_items.append(_CopperItem(side=side_name, kind="via", label=label, net=net, geom=cu_geom))
                own_tented = _tented_state(node, side_name, f"via {uid}")
                tented = setup_tented.get(side_name) if own_tented is None else own_tented
                if not tented:
                    margin = connector_pin_labels.effective_mask_margin(node, setup)
                    open_radius = across / 2 + margin
                    if open_radius > 0.0:
                        openings.append(_Opening(
                            side=side_name,
                            kind="via",
                            label=label,
                            net=net,
                            margin_mm=round(margin, _ROUND_DIGITS),
                            opening=Point(at).buffer(open_radius, quad_segs=64),
                            copper=cu_geom,
                        ))
        except (ValueError, TypeError, IndexError, AttributeError) as exc:
            unread.append({"kind": "via", "uuid": uid, "reason": str(exc)})

    # 5. Zone pours (stored filled_polygon entries)
    zone_nodes = _kids(root, "zone")
    for node, geometry in zip(zone_nodes, raw_geometry.read_zones(root), strict=False):
        if _kids(node, "keepout"):
            continue
        uid = raw_geometry.direct_uuid(node)
        try:
            net = raw_geometry.net_name(node, table)
            wider = raw_geometry.fill_read_wider_mm(root, node)
            filled_layers: set[str] = set()
            for fill in _kids(node, "filled_polygon"):
                layer_node = raw_geometry.child(fill, "layer")
                if layer_node is None or not layer_node.values:
                    raise ValueError("filled_polygon has no layer")
                layer = str(layer_node.values[0])
                filled_layers.add(layer)
                if layer not in side_set:
                    continue
                pts_node = raw_geometry.child(fill, "pts")
                if pts_node is None:
                    raise ValueError("filled_polygon has no pts")
                ring = [(raw_geometry.num(p.values[0], "fill x"), raw_geometry.num(p.values[1], "fill y")) for p in pts_node.children if not p.is_atom]
                if len(ring) < 3:
                    raise ValueError(f"filled_polygon on {layer} has fewer than 3 points ({len(ring)})")
                poly = Polygon(ring).buffer(wider)
                if not poly.is_empty:
                    side_name, _ = side_set[layer]
                    label = {"kind": "pour", "net": net, "layer": layer, "uuid": uid}
                    copper_items.append(_CopperItem(side=side_name, kind="pour", label=label, net=net, geom=poly))
            for cu_layer in raw_geometry.zone_copper_layers(geometry.layers, stack):
                if cu_layer in side_set and cu_layer not in filled_layers:
                    unread.append({
                        "kind": "zone",
                        "layer": cu_layer,
                        "net": net,
                        "uuid": uid,
                        "reason": f"zone {uid or '?'} on {cu_layer} (net {net!r}) has no stored fill; refill zones for pour distances",
                    })
        except (ValueError, TypeError, IndexError, AttributeError) as exc:
            unread.append({"kind": "zone", "uuid": uid, "reason": str(exc)})

    return openings, copper_items, unread, notes


def _read_graphic(
    node: Any,
    origin: tuple[float, float],
    angle: float,
    ref: str,
    setup: Any,
    selected_sides: tuple[tuple[str, str, str], ...],
    openings: list[_Opening],
    unread: list[dict[str, Any]],
) -> None:
    if node.name == "zone" and _kids(node, "keepout"):
        return
    on = connector_pin_labels._item_layers(node)
    if not on:
        return
    if node.name in connector_pin_labels._TEXTS and connector_pin_labels._hidden(node):
        return
    uid = raw_geometry.direct_uuid(node)
    for side_name, cu_layer, mask_layer in selected_sides:
        if not (on & {mask_layer, *_MASK_WILDS}):
            continue
        try:
            kind = node.name.removeprefix("gr_").removeprefix("fp_")
            if node.name not in connector_pin_labels._TEXTS and kind not in connector_pin_labels._SHAPES:
                raise ValueError(f"mask item {node.name!r} is not measured")
            shape = connector_pin_labels._shape_geometry(node, origin, angle, ref)
            on_copper = bool(on & {cu_layer, *_CU_WILDS})
            margin = connector_pin_labels.effective_mask_margin(node, setup) if on_copper else 0.0
            opening = shape.buffer(margin, quad_segs=64) if margin != 0.0 else shape
            if opening.is_empty:
                continue
            label = {"kind": "graphic", "item": node.name, "reference": ref, "net": "", "uuid": uid}
            openings.append(_Opening(
                side=side_name,
                kind="graphic",
                label=label,
                net="",
                margin_mm=round(margin, _ROUND_DIGITS),
                opening=opening,
                copper=shape if on_copper else None,
            ))
        except (ValueError, TypeError, IndexError, AttributeError) as exc:
            unread.append({"kind": "graphic", "item": node.name, "side": side_name, "reference": ref, "uuid": uid, "reason": str(exc)})


def _round_or_none(val: float | None) -> float | None:
    return None if val is None else round(val, _ROUND_DIGITS)


def report_mask_opening_distances(
    pcb_path: str | Path,
    min_mm: float | None = None,
    side: str | None = None,
    detail: bool = False,
) -> dict[str, Any]:
    """Report, for every solder mask opening (pads, untented vias, mask graphics), the nearest track,
    via or zone pour of another net on that side, with distance to the opening and to the pad copper.

    Copper strictly inside an opening of another net is emitted as its own row with ``bare: true``.
    Rows are sorted smallest distance first (bare rows first). When ``min_mm`` is provided, rows with
    ``distance_to_opening_mm < min_mm`` (and all bare rows) are marked ``below_min: true``.
    Any unreadable opening, copper item, or ``.kicad_dru`` with ``solder_mask_expansion`` sets
    ``coverage_complete: false`` and ``status: "incomplete"``.
    """
    path = Path(pcb_path)
    if not path.is_file():
        return _error(f"board file not found: {path}")
    if side not in (None, "front", "back"):
        return _error(f"side must be 'front', 'back', or omitted; got {side!r}")
    if min_mm is not None and (not isinstance(min_mm, (int, float)) or isinstance(min_mm, bool) or not math.isfinite(min_mm) or min_mm < 0):
        return _error(f"min_mm must be a finite number >= 0; got {min_mm!r}")

    selected_sides = SIDES if side is None else tuple(s for s in SIDES if s[0] == side)
    unread: list[dict[str, Any]] = []
    _check_dru(path, unread)

    try:
        root = write_layer.load(path)
        openings, copper_items, item_unread, notes = _collect_openings_and_copper(root, selected_sides)
        unread.extend(item_unread)
    except Exception as exc:  # noqa: BLE001 - fail closed as incomplete/error
        return _error(f"could not read board {path}: {exc}")

    from shapely import STRtree

    copper_by_side: dict[str, list[_CopperItem]] = {s[0]: [] for s in selected_sides}
    for cu in copper_items:
        copper_by_side[cu.side].append(cu)
    trees = {s_name: STRtree([cu.geom for cu in items]) for s_name, items in copper_by_side.items() if items}

    rows: list[dict[str, Any]] = []
    for op in openings:
        side_items = copper_by_side.get(op.side, [])
        if not side_items:
            continue
        tree = trees[op.side]

        bare_rows: list[dict[str, Any]] = []
        # Any copper item touching/intersecting op.opening is a candidate for bare
        for idx in tree.query(op.opening, predicate="intersects"):
            cu = side_items[int(idx)]
            if _same_net(op.net, cu.net):
                continue
            if op.opening.intersection(cu.geom).area > _BARE_AREA_EPS:
                d_cu = op.copper.distance(cu.geom) if op.copper is not None else None
                bare_rows.append({
                    "side": op.side,
                    "opening": op.label,
                    "margin_mm": op.margin_mm,
                    "copper": cu.label,
                    "distance_to_opening_mm": 0.0,
                    "distance_to_copper_mm": _round_or_none(d_cu),
                    "bare": True,
                    "below_min": True if min_mm is not None else None,
                })

        rows.extend(bare_rows)

        # Nearest non-bare foreign copper item
        best: tuple[float, float | None, _CopperItem] | None = None
        bare_cu_ids = {r["copper"]["uuid"] for r in bare_rows if r["copper"].get("uuid")}
        for cu in side_items:
            if _same_net(op.net, cu.net):
                continue
            if cu.label.get("uuid") and cu.label["uuid"] in bare_cu_ids and cu.kind != "pour":
                continue
            if op.opening.intersection(cu.geom).area > _BARE_AREA_EPS:
                continue
            d_open = op.opening.distance(cu.geom)
            if best is None or d_open < best[0]:
                d_cu = op.copper.distance(cu.geom) if op.copper is not None else None
                best = (d_open, d_cu, cu)

        if best is not None:
            d_open, d_cu, cu = best
            d_open_r = round(d_open, _ROUND_DIGITS)
            rows.append({
                "side": op.side,
                "opening": op.label,
                "margin_mm": op.margin_mm,
                "copper": cu.label,
                "distance_to_opening_mm": d_open_r,
                "distance_to_copper_mm": _round_or_none(d_cu),
                "bare": False,
                "below_min": (d_open < min_mm - 1e-9) if min_mm is not None else None,
            })

    rows.sort(
        key=lambda r: (
            0 if r["bare"] else 1,
            r["distance_to_opening_mm"],
            r["distance_to_copper_mm"] if r["distance_to_copper_mm"] is not None else math.inf,
            r["side"],
            r["opening"]["kind"],
            r["opening"].get("reference", ""),
            r["opening"].get("pad", ""),
            r["opening"].get("uuid", ""),
            r["copper"].get("uuid", ""),
        )
    )

    coverage_complete = not unread
    capped = output_detail.capped("rows", rows, detail, kind_key=None)
    return {
        "status": "complete" if coverage_complete else "incomplete",
        "coverage_complete": coverage_complete,
        "pcb_path": str(path),
        "min_mm": min_mm,
        "opening_count": len(openings),
        "copper_count": len(copper_items),
        "bare_count": sum(1 for r in rows if r["bare"]),
        "below_min_count": sum(1 for r in rows if r["below_min"] is True) if min_mm is not None else 0,
        **capped,
        "unread": unread,
        "notes": notes,
        "not_checked": NOT_CHECKED,
    }
