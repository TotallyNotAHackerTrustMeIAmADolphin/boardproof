"""Fast short check: tracks, arcs and vias against foreign pads, tracks and vias, zones excluded (GitHub issue 409).

Read-only. Every figure comes from the raw ``(segment)``, ``(arc)``, ``(via)`` and pad tokens (``raw_geometry``), never
from a ``kicad_tools`` convenience property; coordinates are the stored page frame, mm, y down. Built for seconds after
each routing or editing step, before the full DRC; it is not a DRC and not a ``verify_board`` verdict.

* ``short``: copper of two nets touches or overlaps (gap 0) on a shared copper layer.
* ``clearance``: the copper gap is above 0 and below the pair's clearance as KiCad applies it (``_limits_reader``), by
  more than the 0.0005 mm KiCad's DRC allows.
* ``clearance_within_curve_error``: the same, short by no more than KiCad's error for curves (``copper_edge``).

P9: an unreadable item, a pad whose outline is not proven within the search margin, a clearance that is not resolved for
a pair within the margin, a pair of items between two possible clearances (``not_decided``), or a named net not on the board makes the result ``incomplete``; findings found anyway stay
listed. The ``unconnected_estimate`` uses the same data and is not gate evidence (zones are not read).
"""

from __future__ import annotations

import functools
import math
from pathlib import Path
from typing import Any

from boardproof import board_rules, output_detail, raw_geometry, rule_files, write_layer
from boardproof.edge_loops import point_segment_distance, shape_distance
from boardproof.track_jogs import _box, _clearance_reader, _error, _fmt, _Grid, _pad_distance, _pt

SEARCH_MARGIN_MM = 1.0  # copper farther apart than this is not measured
ARC_SAGITTA_MM = 1e-4  # an arc is measured as chords; the chord error is at most this
TOUCH_MM = 1e-6  # KiCad stores whole nanometres
# KiCad's DRC reports a gap only when it falls short by more than this (measured with kicad-cli 10.0.9)
KICAD_ALLOWED_MM = 0.0005

NOT_CHECKED = [
    f"A gap short of the clearance by {KICAD_ALLOWED_MM} mm or less is not listed: KiCad's DRC allows that much.",
    "Zones and zone fills are not read: neither their shorts nor the connections they make.",
    "Pad to pad and anything involving graphic copper, text or footprint graphics are not checked.",
    f"Copper farther apart than the larger of {SEARCH_MARGIN_MM} mm and the largest net-class clearance is not measured.",
    "A local (clearance) on a pad or footprint is not read: the result is incomplete and only shorts are listed there.",
    "Hole clearance (KiCad's hole_clearance: copper against a drilled hole) is not checked.",
    f"Arcs are measured as chords within {ARC_SAGITTA_MM} mm of the arc.",
    "A via is copper on every layer of its (layers a b) span, and a pad on every layer it is on, also where a backdrill, counterbore or "
    "countersink takes the ring; unused-layer removal on vias is not read.",
    "Not a DRC and not a verify_board verdict; only a verify_board PASS certifies a board.",
]


def _coupled(a: str, b: str) -> bool:
    """Whether KiCad takes the two nets for one differential pair (measured, as ``DRC_ENGINE::MatchDpSuffix``): read from
    the end over digits and underscores, the first other character is + or -, P or N, and ``b`` is ``a`` with the other one."""
    i = len(a.rstrip("0123456789_")) - 1
    other = {"+": "-", "-": "+", "P": "N", "N": "P"}.get(a[i]) if i >= 0 else None
    return other is not None and b == a[:i] + other + a[i + 1:]


def _limits_reader(pcb: Path, root: Any) -> Any:
    """``limits(net_a, net_b) -> (low, high, why)``: the clearance KiCad applies lies in ``low``..``high``, the two equal
    where it is decided; ``(None, None, why)`` where it is not resolved at all. Measured with kicad-cli 10.0.9: a custom
    rule comes first (not evaluated here: not resolved); else, for the two nets of a differential pair, the pair gap of a
    net's class where it is below that class's own clearance, in place of both clearances; else the larger class
    clearance; never below the board minimum. Two such pair gaps that differ, a negative one or a tuning profile are not
    decided."""
    if any(not c.is_atom and c.name == "net_class" for c in root.children):
        said = "the board file carries its own net class, which KiCad applies in place of the project's"
        return lambda _a, _b: (None, None, said)
    required = _clearance_reader(pcb)
    data, _why = rule_files.load_clearances(pcb.with_suffix(".kicad_pro"))

    @functools.cache
    def limits(a: str, b: str) -> tuple[float | None, float | None, str | None]:
        need, why = required(a, b)
        if need is None or data is None or not _coupled(a, b):
            return need, need, why
        floor = board_rules._constraint_before(data, "min_clearance")[0] or 0.0
        gaps: list[float] = []
        for net in (a, b):
            names = [*board_rules._netclass_chain(data, net), "Default"]
            gap = board_rules._net_value(data, net, "diff_pair_gap")[0]
            if any((board_rules._class_by_name(data, n) or {}).get("tuning_profile") for n in names) or (gap is not None and gap < 0):
                return floor, need, None
            own = board_rules._net_value(data, net, "clearance")[0]
            if gap is not None and own is not None and gap < own:
                gaps.append(max(gap, floor))
        return (min(gaps), max(gaps), None) if gaps else (need, need, None)

    return limits


def _arc_points(s: tuple, m: tuple, e: tuple) -> list[tuple[float, float]]:
    ax, ay = s
    bx, by = m
    cx, cy = e
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return [s, m, e]
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    r = math.dist((ux, uy), s)
    a0, am, a1 = (math.atan2(p[1] - uy, p[0] - ux) for p in (s, m, e))
    sweep = (a1 - a0) % (2 * math.pi)
    if (am - a0) % (2 * math.pi) > sweep:  # the arc runs the other way through mid
        sweep -= 2 * math.pi
    step = 2 * math.acos(max(-1.0, 1 - ARC_SAGITTA_MM / r)) if r > ARC_SAGITTA_MM else math.pi
    n = max(2, math.ceil(abs(sweep) / step))
    return [s] + [(ux + r * math.cos(a0 + sweep * k / n), uy + r * math.sin(a0 + sweep * k / n)) for k in range(1, n)] + [e]


def _gap(pa: list, pb: list) -> float:
    """Centreline distance between two polylines; a one-point list is a point."""
    if len(pa) == 1 and len(pb) == 1:
        return math.dist(pa[0], pb[0])
    if len(pa) == 1:
        pa, pb = pb, pa
    if len(pb) == 1:
        return min(point_segment_distance(pb[0], pa[i], pa[i + 1]) for i in range(len(pa) - 1))
    return shape_distance(pa, False, pb, False)


def _pad_gap(pad: Any, layer: str, pts: list) -> float | tuple[float] | None:
    edges = [(pts[0], pts[0])] if len(pts) == 1 else list(zip(pts, pts[1:], strict=False))
    found = [_pad_distance(pad, layer, s, e) for s, e in edges]
    if any(d is None for d in found):
        return None
    if any(isinstance(d, tuple) for d in found):
        return (min(d[0] if isinstance(d, tuple) else d for d in found),)
    return min(found)  # type: ignore[type-var]


def find_copper_shorts(pcb_path: str | Path, nets: list[str] | None = None, detail: bool = False) -> dict:
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if nets is not None and (not isinstance(nets, list) or not nets or not all(isinstance(n, str) for n in nets)):
        return _error("nets must be a non-empty list of net names, or omitted for every net")
    unreadable: list[str] = []
    try:
        root = write_layer.load(src)
        table = raw_geometry.net_table(root)
        board_copper = raw_geometry.board_copper_layers(root)
        footprints = raw_geometry.read_footprints(root)
        fp_nodes = [n for n in root.children if not n.is_atom and n.name == "footprint"]
        pads: list[tuple[str, str, Any]] = []  # (net, "REF.number", pad)
        netted: list[tuple[str, Any]] = []  # (net, raw node) of each of them
        local: set[str] = set()  # pads under a pad or footprint (clearance) override
        for fp, node in zip(footprints, fp_nodes, strict=True):
            pad_nodes = [c for c in node.children if not c.is_atom and c.name == "pad"]
            for pad, pnode in zip(fp.pads, pad_nodes, strict=True):
                label = f"{fp.reference or '?'}.{pad.number or '?'}"
                # its own, the footprint's or that of a padstack layer; not the (options (clearance outline)) of a custom pad
                holders = [node, pnode, *(la for ps in raw_geometry._children(pnode, "padstack") for la in raw_geometry._children(ps, "layer"))]
                if any(raw_geometry.child(h, "clearance") is not None for h in holders):
                    local.add(label)
                try:
                    pads.append((raw_geometry.net_name(pnode, table), label, pad))
                    netted.append((pads[-1][0], pnode))
                except raw_geometry.RawGeometryError as exc:
                    unreadable.append(f"pad {label}: {exc}")
    except Exception as exc:  # noqa: BLE001 - the message names the file or token
        return _error(f"could not read the board: {exc}")
    if not board_copper:
        return _error("the board has no (layers ...) table, so its copper layers are unknown")
    order = [name for name, _user in board_copper]
    limits = _limits_reader(src, root)
    from boardproof import copper_edge  # lazy: it imports checkpoint, which imports verify_board

    curve = copper_edge.curve_error(src)

    # movers: tracks, arcs and vias as (kind, net, layers, centreline points, half width, description)
    movers: list[tuple[str, str, frozenset, list, float, dict]] = []
    gone: dict[int, set[str]] = {}  # number in ``movers`` -> layers where the ring of the via is or may be drilled away: no connection
    unknown_rings = {net for net, node in netted if raw_geometry.unknown_rings(node, order)}  # with a pad or via that does not say what it still joins
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc", "via"):
            continue
        uid = raw_geometry.direct_uuid(node) or "no uuid"
        try:
            net = raw_geometry.net_name(node, table)
            if node.name == "via":
                at = _pt(node, "at")
                size = node.find("size")
                if node.find("padstack") is not None:  # KiCad 9+: a size per layer
                    raise raw_geometry.RawGeometryError("its per-layer padstack sizes are not read")
                if size is None or not size.values:
                    raise raw_geometry.RawGeometryError("no (size d)")
                span = [str(v) for v in (raw_geometry.child(node, "layers").values if raw_geometry.child(node, "layers") is not None else [])]
                if len(span) != 2 or not set(span) <= set(order):
                    raise raw_geometry.RawGeometryError(f"layers {span} are not two copper layers of the board")
                i, j = sorted(order.index(x) for x in span)
                if raw_geometry.unknown_rings(node, order):
                    unknown_rings.add(net)
                gone[len(movers)] = raw_geometry.unsure_rings(node, order)
                movers.append(("via", net, frozenset(order[i:j + 1]), [at], raw_geometry.num(size.values[0], "via size") / 2,
                               {"kind": "via", "net": net, "uuid": uid, "at": list(at)}))
                continue
            layer_node = node.find("layer")
            layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
            if layer not in order:
                raise raw_geometry.RawGeometryError(f"layer {layer!r} is not a copper layer of the board")
            width = node.find("width")
            if width is None or not width.values:
                raise raw_geometry.RawGeometryError("no (width w)")
            half = raw_geometry.num(width.values[0], "width") / 2
            s, e = _pt(node, "start"), _pt(node, "end")
            desc: dict = {"kind": "track" if node.name == "segment" else "arc", "net": net, "uuid": uid, "start": list(s), "end": list(e)}
            if node.name == "arc":
                m = _pt(node, "mid")
                desc["mid"] = list(m)
                pts = _arc_points(s, m, e)
            else:
                pts = [s, e]
            movers.append((desc["kind"], net, frozenset([layer]), pts, half, desc))
        except (raw_geometry.RawGeometryError, ValueError) as exc:
            unreadable.append(f"{node.name} {uid}: {exc}")

    grid = _Grid()
    for k, (_kind, _net, _layers, pts, half, _d) in enumerate(movers):
        grid.add(_box(pts, half), ("m", k))
    for k, (_net, _label, pad) in enumerate(pads):
        grid.add(_box([raw_geometry.front_centre(pad)], raw_geometry.pad_reach(pad)), ("p", k))

    # KiCad 10 writes no net table: a net that has only pads is named on its pads alone
    declared = (set(table.values()) | {m[1] for m in movers} | {p[0] for p in pads}) - {""}
    unknown = sorted(set(nets or []) - declared)
    # a pair's clearance is at most the larger of the two nets' own values, so the largest over single nets bounds it
    own = {n: limits(n, n) for n in declared}
    margin = max([SEARCH_MARGIN_MM] + [high for _low, high, _why in own.values() if high is not None])
    no_rule: set[str] = {why or "clearance not resolved" for _low, high, why in own.values() if high is None}
    # an unresolved clearance may exceed any search margin: the result is incomplete whatever the distance
    findings: list[dict] = []
    unproven: list[str] = []
    undecided: list[dict] = []
    parent = list(range(len(movers) + len(pads)))  # union-find for the unconnected estimate, pads after movers

    def root_of(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, (_kind, net, layers, pts, half, desc) in enumerate(movers):
        for tag, k in grid.near(_box(pts, half + margin)):
            if tag == "m" and k <= i:
                continue
            if tag == "m":
                okind, onet, olayers, opts, ohalf, odesc = movers[k]
                shared = sorted(layers & olayers, key=order.index)
                if not shared:
                    continue
                gaps = {shared[0]: _gap(pts, opts) - half - ohalf}  # the same plan gap on every shared layer
                joins = set(shared) - gone.get(i, set()) - gone.get(k, set())
                other = k
            else:
                onet, label, pad = pads[k]
                odesc = {"kind": "pad", "net": onet, "ref": label, "uuid": pad.uuid, "at": list(pad.at_mm)}
                gaps = {}
                for layer in sorted(layers, key=order.index):
                    d = _pad_gap(pad, layer, pts)
                    if isinstance(d, tuple):
                        if d[0] - half < margin and (onet != net or d[0] - half <= TOUCH_MM):
                            unproven.append(f"{desc['kind']} {desc['uuid']} near pad {label} on {layer}")
                    elif d is not None:
                        gaps[layer] = d - half
                joins = {la for la, g in gaps.items() if g <= TOUCH_MM and la not in gone.get(i, set()) and pad.surely_on(la)}
                other = len(movers) + k
            if not gaps:
                continue
            layer, gap = min(gaps.items(), key=lambda lg: (lg[1], order.index(lg[0])))
            if onet == net:
                if gap <= TOUCH_MM and net and joins:
                    parent[root_of(i)] = root_of(other)
                continue
            if nets is not None and net not in nets and onet not in nets:
                continue
            low, high, why = limits(net, onet)
            # the chords of an arc may lie farther from the other copper than the arc itself does
            least = gap - ARC_SAGITTA_MM * sum(d["kind"] == "arc" for d in (desc, odesc))
            doubt = False
            if gap <= TOUCH_MM:
                found = "short"
            elif tag == "p" and label in local:
                continue  # its local clearance overrides the net class (incomplete_reasons names it)
            elif low is None:
                no_rule.add(why or "clearance not resolved")
                continue
            elif round(low - least, 6) > KICAD_ALLOWED_MM:
                # judged against the larger possible clearance: a small shortfall of the lower one may be a large one
                found = "clearance_within_curve_error" if copper_edge.within_curve_error(least, high, curve) else "clearance"
            elif round(high - least, 6) > KICAD_ALLOWED_MM:
                found, doubt = "not_decided", True
            else:
                continue
            gap = max(gap, 0.0)
            item = {"kind": found, "layer": layer, "gap_mm": round(gap, 6), "a": desc, "b": odesc}
            item.update({"between_mm": [low, high]} if doubt else {"required_mm": low})
            where = _fmt(tuple(desc.get("start") or desc["at"]))
            item["line"] = (f"{found}\t{layer}\t{net or '(no net)'} {desc['kind']} {where}\t{onet or '(no net)'} "
                            f"{odesc.get('ref') or odesc['kind']}\tgap {gap:.4f} mm")
            if found == "clearance_within_curve_error":
                item["line"] += f"\tbelow {low:g} mm by no more than KiCad's error for curves ({curve:g} mm)"
            (undecided if doubt else findings).append(item)
    findings.sort(key=lambda f: f["line"])
    undecided.sort(key=lambda f: f["line"])

    reasons: list[str] = []
    if unreadable:
        reasons.append(f"{len(unreadable)} item(s) could not be read (see unreadable)")
    if unproven:
        reasons.append(f"{len(unproven)} item(s) lie near a pad whose outline is not proven (see unproven)")
    if no_rule:
        reasons.append(f"the clearance is not resolved (only shorts are certain): {sorted(no_rule)}")
    if local:
        reasons.append(f"a local clearance on a pad or its footprint is not read (only shorts are certain there): "
                       f"{sorted(local)}")
    if undecided:
        reasons.append(f"{len(undecided)} pair(s) of items lie between two clearances KiCad may apply to a differential pair "
                       "(different pair gaps, or a tuning profile; see not_decided)")
    if unknown:
        reasons.append(f"net(s) not on the board: {unknown}")
    checked = [m for m in movers if nets is None or m[1] in nets]
    if findings:
        status = "findings"
    elif reasons:
        status = "incomplete"
    elif not checked:
        status = "nothing_checked"
    else:
        status = "none_found"

    zone_nets: set[str] = set()
    for z in [n for n in root.children if not n.is_atom and n.name == "zone"]:
        try:
            zone_nets.add(raw_geometry.net_name(z, table))
        except raw_geometry.RawGeometryError:
            pass
    clusters: dict[str, set[int]] = {}
    for k, (net, _label, _pad) in enumerate(pads):
        if net and net not in zone_nets | unknown_rings:
            clusters.setdefault(net, set()).add(root_of(len(movers) + k))
    by_net = {n: len(c) - 1 for n, c in sorted(clusters.items()) if len(c) > 1}
    result = {
        "status": status,
        **output_detail.capped("findings", findings, detail, "kind"),
        "not_decided_count": len(undecided),
        "not_decided": undecided,
        "unreadable": unreadable,
        "unproven": sorted(set(unproven)),
        "incomplete_reasons": reasons,
        "unknown_nets": unknown,
        "summary": {"tracks_arcs_vias": len(movers), "pads": len(pads), "coverage_complete": status == "none_found"
                    or (status == "findings" and not reasons)},
        "unconnected_estimate": {
            "total": sum(by_net.values()),
            "by_net": by_net,
            "nets_with_zones_not_counted": sorted(zone_nets - {""}),
            "nets_with_unknown_rings_not_counted": sorted(unknown_rings - zone_nets - {""}),
            "note": ("A fast estimate, not gate evidence: pads of a net joined by touching tracks, arcs and vias; zones "
                     "are not read, so nets with a zone are left out, and so are nets with a pad or via that does "
                     "not say which layers it still joins (counterbored, countersunk, or a second drill to a layer the board lacks). A ring that a backdrill takes joins nothing. Only verify_board counts unconnected items."),
        },
        "parameters": {"search_margin_mm": margin, "arc_sagitta_mm": ARC_SAGITTA_MM,
                       "kicad_allowed_mm": KICAD_ALLOWED_MM, "curve_error_mm": curve},
        "not_checked": NOT_CHECKED,
        "note": ("Read-only; coordinates are the stored page frame in mm. This is not a DRC and not a verify_board "
                 "verdict: only a verify_board PASS certifies a board."),
    }
    if status == "findings" and reasons:
        result["status_note"] = "findings are listed; the coverage is incomplete (see incomplete_reasons)"
    return result
