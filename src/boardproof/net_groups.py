"""Which items of a net are joined, before and after a write (issue 610).

A tool that moves copper cannot judge its open links by their number per net: one that closes hides one that opens. It
cannot match them one by one either, because KiCad names any item of a group of joined copper as the end of a link. So the
groups themselves are compared: items of one group before the write must be in one group after it.

The report does not name the groups. They are read from a scratch copy that KiCad itself saved (``groups_of``), so whatever the file says is
there as KiCad understood it: its own tokens, and the net KiCad gives a track, via or graphic that touches a pad, or a via in a fill. Two items are
joined by KiCad's rule (``CN_VISITOR``, pcbnew/connectivity/connectivity_algo.cpp: two items of a net whose copper overlaps on a layer; two
fills of different zones where a corner of one lies in or on the other), and only where nothing known speaks against it: the overlap is at least ``_EPS``, every token
of both items is one this module knows (``_KNOWN``), and an arc reaches the other item in a way KiCad cannot miss (``_arc_joins``). An item with any other token or form joins nothing here. A net with ``n`` open links has
``n + 1`` groups in KiCad, so when the number found is the same and no join is read that KiCad does not make, none is missing. That last condition is this module's rules, read from
KiCad's source and compared with KiCad on real and random boards (docs/ARCHITECTURE.md); it is not proven for every board. When it is not, the net is not compared and the write is
refused. Where copper of two nets touches, which net KiCad gives it is not relied on: such a net is not compared either.

An item is known by its uuid. One without a uuid in the file, or whose uuid another item shares, is known only where all
of it but the uuid is unchanged. A pad that is not found that way is known by its reference and number, where one pad of the net has them.
An item that changed and is known by none of these is not compared, and the write is refused.
"""

from __future__ import annotations

import contextlib
import hashlib
import math
import tempfile
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from boardproof import changed_copper, checkpoint, drc_compare, edge_loops, kicad_cli, net_propagation, raw_geometry, write_layer
from boardproof.dangling_copper import net_of_uuids
from boardproof.report_nets import BoardNets

OPENED_CLAUSE = "one that closed does not make up for it, and a net whose joined copper cannot be compared refuses"
ARC_CLAUSE = "an arc is read as joined only where one of its ends is the end of a track or of another arc, or lies in a zone fill"
_LOST = "a new open link: "
_IN_COPY = "KiCad's copy of the board"  # begins each reason that saving the board in KiCad removes
_EPS = 0.005  # mm: an overlap smaller than KiCad's error for a curve drawn as a polygon is not certain
_MAX_COPY_BYTES = 512 * 1024 * 1024
_GRAPHICS = frozenset({"gr_line", "gr_rect", "gr_circle", "gr_arc", "gr_poly", "gr_curve"})
_NO_COPPER = frozenset({"uuid", "tstamp", "net", "net_name", "pinfunction", "pintype", "locked"})
_KNOWN = {
    "track": frozenset({"start", "end", "mid", "width", "layer", "layers", "solder_mask_margin", "net", "uuid", "tstamp", "locked"}),
    "via": frozenset({"at", "size", "drill", "layers", "net", "uuid", "tstamp", "locked", "free", "remove_unused_layers", "keep_end_layers",
                      "zone_layer_connections", "tenting", "covering", "plugging", "filling", "capping", "teardrops"}),
    "pad": frozenset({"at", "size", "drill", "layers", "net", "uuid", "tstamp", "locked", "pinfunction", "pintype", "roundrect_rratio", "chamfer_ratio", "chamfer",
                      "rect_delta", "options", "primitives", "remove_unused_layers", "keep_end_layers", "zone_layer_connections", "property", "die_length", "die_delay",
                      "solder_mask_margin", "solder_paste_margin", "solder_paste_margin_ratio", "clearance", "zone_connect", "thermal_width", "thermal_bridge_width",
                      "thermal_bridge_angle", "thermal_gap", "teardrops", "tenting"}),
    "fill": frozenset({"layer", "pts", "island"}),
}


@dataclass
class _Node:
    key: str  # the uuid in one form, or "=" and the content for an item known by its content only
    label: str
    content: str
    kind: str  # pad, track, arc, via, graphic, fill
    shapes: list[tuple[str, Any, float, bool]] = field(default_factory=list)  # layer, core, radius, whether a fill joins it there
    points: frozenset[tuple[int, int]] = frozenset()  # of a fill: the points of its outline in nm; of a track or an arc: its two ends
    corners: frozenset[tuple[int, int]] = frozenset()  # those of them that are real corners (``_corners``)
    zone: int = -1  # of a fill: which zone of the file
    outline: Any = None  # of a fill: the box round its zone's outline, by which KiCad looks its neighbours up; the fill may reach out of it


@dataclass(frozen=True)
class NetGroups:
    """The joined copper of one net that has open links."""

    links: int
    count: int  # groups found, without the lone fills
    unclear: str  # why the groups are not known; "" when they are KiCad's
    foreign: str  # copper of another net, or of none, that may touch this net; "" when there is none
    group_of: Mapping[str, int]  # item key -> group, fills left out
    labels: Mapping[str, str]
    pads: frozenset[str]  # the keys of the pads
    content: Mapping[str, int]  # every item and fill of the net, by all of it but its uuid


def groups_of(root: Any, links: Mapping[str, int], *, refill: Path | None = None) -> dict[str, NetGroups]:
    """The groups of every net of ``links`` (net -> number of open links, 0 included) on a parsed board, read from a scratch copy KiCad saved.
    ``refill``: the board's path, when the report's run refilled the zones in memory: KiCad then refills the copy too, if one of the nets has a zone."""
    nets = set(links)
    if not nets:
        return {}
    table = raw_geometry.net_table(root)
    filled = refill is not None and any(_net_of(z, table) in nets for z in root.children if not z.is_atom and z.name == "zone" and not _named(z, "keepout"))
    with tempfile.TemporaryDirectory(prefix="net_groups_") as tmp:
        if filled:
            copy = checkpoint.copy_project(refill, Path(tmp) / "filled", skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
            kicad_cli.refill_and_save(copy, compare_only=True)
        else:
            copy = Path(tmp) / "saved.kicad_pcb"
            write_layer.save(root, copy)
            kicad_cli.resave(copy)
        saved = write_layer.load(copy)
    stored = {drc_compare._as_one(u) for u in drc_compare._uuids(root)[0]}  # KiCad gives an item without a uuid a new one each time
    return _groups(saved, links, {u for u in drc_compare._uuids(saved)[0] if drc_compare._as_one(u) in stored}, _renetted(root, saved))


def _groups(root: Any, links: Mapping[str, int], own: Collection[str] | None = None,
            renetted: Mapping[str, str] | None = None) -> dict[str, NetGroups]:
    """``groups_of`` for a board as KiCad saved it. ``own``: the uuids that name one item each. ``renetted``: ``_renetted``."""
    nodes = _read(root, set(links), drc_compare._uuids(root)[0] if own is None else own)
    foreign = _foreign(root, nodes) | {net: f"{_IN_COPY} has no item on it" for net, n in links.items() if n and net not in nodes} | dict(renetted or {})
    return {net: _net_groups(nodes.get(net, []), links[net], foreign.get(net, "")) for net in sorted(links)}


def _renetted(root: Any, saved: Any) -> dict[str, str]:
    """Net -> why, for the net a pad, track, via or graphic has in the file and the one KiCad gave it, where the two differ: the item has left the
    one net for the other, which no open link shows, or KiCad renamed the net. Known by kind, layers and place (a pad by reference and
    number), so an item without a uuid counts too."""
    def nm(value: Any) -> int:
        return int(float(value) * 1e6 + math.copysign(0.5, float(value)))  # as KiCad reads it

    def places(board: Any) -> dict[tuple, list[str]]:
        table, out = raw_geometry.net_table(board), {}
        for node in board.children:
            if not node.is_atom and node.name == "footprint":
                for pad in _named(node, "pad"):  # KiCad may move one by 1 nm when it saves, and it never gives one another net but by name
                    out.setdefault(("pad", (f"{raw_geometry.reference_of(node)} {pad.values[0]}",), ()), []).append(_net_of(pad, table))
            elif not node.is_atom and (node.name in ("segment", "arc", "via") or node.name in _GRAPHICS):
                points = [tuple(nm(v) for v in n.values[:2]) for n in node.iter_all() if not n.is_atom and n.name in ("start", "end", "at", "center", "xy")]
                layers = tuple(sorted(str(v) for name in ("layer", "layers") for n in _named(node, name) for v in n.values)) if node.name != "via" else ()
                out.setdefault((node.name, layers, tuple(points)), []).append(_net_of(node, table))
        return {key: sorted(nets) for key, nets in out.items()}

    def names(board: Any) -> set[str]:
        table = raw_geometry.net_table(board)
        pads = (p for f in _named(board, "footprint") for p in _named(f, "pad"))
        zones = (z for z in _named(board, "zone") if not _named(z, "keepout"))
        return {_net_of(n, table) for n in (*pads, *zones, *(c for c in board.children if not c.is_atom and (c.name in ("segment", "arc", "via") or c.name in _GRAPHICS)))}

    was, now = places(root), places(saved)
    contact, by_name = {}, {}
    gone, new = names(root) - names(saved), names(saved) - names(root)
    renames = {(a, b) for key, nets in was.items() if key[0] == "pad" for a in {*nets} - {*now.get(key, [])} for b in {*now.get(key, [])} - {*nets}}
    if gone and new:  # one of them alone: the last item of a net took another, which the places tell
        text = f"{_IN_COPY} has other net names: {', '.join(sorted(gone)[:3])} in the file, {', '.join(sorted(new)[:3])} in the copy"
        by_name = dict.fromkeys(gone | new, text)
    for key, nets in was.items():
        if (given := now.get(key, [])) != nets:
            place = ", ".join(f"({x / 1e6:g}, {y / 1e6:g})" for x, y in key[2][:2])
            what = f"pad {key[1][0]}" if key[0] == "pad" else f"{ {'segment': 'track'}.get(key[0], key[0]) } at {place}"
            text = f"the file gives the {what} net {' / '.join(nets) or 'none'} and KiCad {' / '.join(given) if given else 'does not keep it as it is'}"
            left, came = {*nets} - {*given}, {*given} - {*nets}
            # no copper that touches a pad changes its net, so there KiCad read the net itself otherwise
            if key[0] == "pad" or not given or all((a, b) in renames or (a in gone and b in new) for a in left for b in came):
                by_name = {net: f"{_IN_COPY} has another net there: {text}" for net in {*nets, *given} if net} | by_name
            else:
                contact |= {net: text for net in {*nets, *given} if net}
    return by_name | contact  # after a contact, saving the board would keep the wrong net


def _net_groups(nodes: list[_Node], links: int, foreign: str = "") -> NetGroups:
    group, unsure = _join(nodes)
    sizes = Counter(group)
    lone = {i for i, n in enumerate(nodes) if n.kind == "fill" and sizes[group[i]] == 1}  # KiCad counts no such fill as open
    count = len(set(group)) - len(lone)
    held = {group[i] for i, n in enumerate(nodes) if n.kind != "fill"}
    unclear = ""
    if foreign:
        unclear = foreign
    elif set(group) - held - {group[i] for i in lone}:  # KiCad versions differ in whether they count it
        unclear = "some of its zone fills are joined to each other and to nothing else"
    elif count != links + 1 and not (count == links == 0):
        unclear = f"KiCad counts {links + 1} groups of joined copper and the board's geometry gives {count}"
        if count > links + 1 and any(n.kind == "arc" for n in nodes):
            unclear += f" ({ARC_CLAUSE})"
    elif any(a in lone and b in lone for a, b in unsure):
        unclear = "two of its zone fills touch and it is not certain that KiCad joins them"
    items = {n.key: group[i] for i, n in enumerate(nodes) if n.kind != "fill"}
    return NetGroups(links, count, unclear, foreign, items, {n.key: n.label for n in nodes if n.kind != "fill"}, frozenset(n.key for n in nodes if n.kind == "pad"), Counter(n.content for n in nodes))


def renamed(before: Mapping[str, NetGroups], net_map: Mapping[str, str]) -> dict[str, NetGroups]:
    """``before`` with the nets named as ``net_map`` renames them. Nets that become one bring their groups side by side: each may stay
    apart from the others, so one open link more per net joined is no new one."""
    sources: dict[str, list[NetGroups]] = {}
    for net, groups in before.items():
        sources.setdefault(net_map.get(net, net), []).append(groups)
    out = {}
    for net, parts in sources.items():
        count = sum(g.count for g in parts)
        items = {key: (i, group) for i, g in enumerate(parts) for key, group in g.group_of.items()}
        number = {group: i for i, group in enumerate(sorted(set(items.values())))}
        out[net] = NetGroups(max(count - 1, 0) if len(parts) > 1 else parts[0].links, count, "; ".join(g.unclear for g in parts if g.unclear), "; ".join(g.foreign for g in parts if g.foreign),
                             {k: number[g] for k, g in items.items()}, {k: v for g in parts for k, v in g.labels.items()},
                             frozenset().union(*(g.pads for g in parts)), sum((Counter(g.content) for g in parts), Counter()))
    return out


def opened(before: Mapping[str, NetGroups], after: Mapping[str, NetGroups]) -> list[dict]:
    """``{net, before, after, text}`` for every net on which a link may have opened, one entry per reason. Empty means that none did, as far as
    the rules of this module are KiCad's: each net has no open link left, or the same copper as before with none of another net at it, or groups that only grew."""
    out: list[dict] = []
    for net, new in after.items():
        if not new.links:
            continue
        old = before.get(net)
        links = old.links if old else 0

        def add(text: str, net: str = net, links: int = links, now: int = new.links) -> None:
            out.append({"net": net, "before": links, "after": now, "text": text})

        if new.links > links:  # so with no groups before, too
            add(f"{new.links} open links, {links} before")
        elif old.foreign or new.foreign or old.content != new.content:
            _compare(old, new, add)
    return out


def opened_items(before: Mapping[str, NetGroups], after: Mapping[str, NetGroups]) -> tuple[list[dict], dict[str, str]]:
    """``(lost, unknown)`` for every net of ``after`` with an open link: ``lost`` names, item by item and also where the number of links
    rose, what was joined and is not any more (``{net, text}``); ``unknown`` says per net why that cannot be told. ``before`` must hold
    every net of ``after`` with an open link; one that it lacks is unknown."""
    lost: list[dict] = []
    unknown: dict[str, str] = {}
    for net, new in after.items():
        if not new.links:
            continue
        old = before.get(net)
        if old is None:
            unknown[net] = "its joined copper before the change was not read"
        elif new.links <= old.links and not old.foreign and not new.foreign and old.content == new.content:
            continue
        elif why := old.foreign or new.foreign or old.unclear or new.unclear:
            unknown[net] = why
        else:
            found: list[str] = []
            _compare(old, new, found.append)
            lost += [{"net": net, "text": text} for text in found if text.startswith(_LOST)]
            if other := [text for text in found if not text.startswith(_LOST)]:
                unknown[net] = other[0]
            elif new.links > old.links and not found:
                unknown[net] = f"{new.links} open links, {old.links} before, and no item was found that lost one"
    return lost, unknown


def _compare(old: NetGroups, new: NetGroups, add: Any) -> None:
    foreign = old.foreign or new.foreign
    first = "clear that contact" if foreign and not foreign.startswith(_IN_COPY) else "let KiCad 10 save the board so that both agree" if foreign else "close the net's open links"
    hint = f"{first} first, or leave the net out of the change"
    if why := foreign or old.unclear or new.unclear:  # the reason the advice is for
        add(f"its {new.links} open link(s) cannot be compared with those before: {why}; {hint}")
        return
    same = _same_items(old, new)
    lost = [g.labels[k] for g, found in ((old, set(same)), (new, set(same.values()))) for k in g.group_of if k.startswith("=") and k not in found]
    if lost:
        add(f"its open links cannot be compared with those before: {lost[0]} changed and has no uuid of its own (none, or one that another item shares); {hint}")
        return
    now: dict[int, dict[int, str]] = {}
    for key, kept in same.items():
        now.setdefault(old.group_of[key], {}).setdefault(new.group_of[kept], kept)
    for parts in now.values():
        keys = sorted(parts.values(), key=lambda k: (k not in new.pads, new.labels[k]))
        for key in keys[1:]:
            add(f"{_LOST}{new.labels[keys[0]]} and {new.labels[key]} were joined and are not any more")
    known = {new.group_of[k] for k in same.values()}
    alone = {g: new.labels[k] for k, g in new.group_of.items() if g not in known}
    for label in alone.values():
        add(f"{_LOST}{label} is new and joined to nothing that was there")


def split_pads(old: NetGroups, new: NetGroups, changed: Collection[str]) -> tuple[list[tuple[list[list[str]], list[str]]], str]:
    """The pads that were joined in one group and are not any more, by identity, leaving out the pads labelled in ``changed``
    ("REF pad N"): per old group that came apart ``(the parts it came apart in, the changed pads it held)``. The second value
    says why that cannot be told ("" when it can): a group that is not KiCad's, or a pad that is not found again."""
    if why := old.foreign or new.foreign or old.unclear or new.unclear:
        return [], why
    same = _same_items(old, new)
    if lost := sorted(old.labels[k] for k in old.pads if old.labels[k] not in changed and k not in same):
        return [], f"{lost[0]} is not found again after the change"
    groups: dict[int, list[str]] = {}
    for key in old.pads:
        groups.setdefault(old.group_of[key], []).append(key)
    out = []
    for keys in groups.values():
        parts: dict[int, list[str]] = {}
        for key in keys:
            if old.labels[key] not in changed:
                parts.setdefault(new.group_of[same[key]], []).append(old.labels[key])
        if len(parts) > 1:
            out.append((sorted(sorted(part) for part in parts.values()), sorted(old.labels[k] for k in keys if old.labels[k] in changed)))
    return sorted(out), ""


def _same_items(old: NetGroups, new: NetGroups) -> dict[str, str]:
    """Item key before -> key after."""
    same = {k: k for k in old.group_of if k in new.group_of}
    names = [Counter(g.labels[k] for k in g.pads) for g in (old, new)]
    left = {new.labels[k]: k for k in new.pads if k not in same}
    for key in old.pads - set(same):
        label = old.labels[key]
        if label in left and names[0][label] == names[1][label] == 1:
            same[key] = left[label]
    return same


# ------------------------------------------------------------------------------------------------------------ reading


def _content(node: Any, *extra: str) -> str:
    """All of a node that decides what it is joined to, as one short text; the caller compares within one net."""
    parts = (write_layer.serialise(c, compact=True) for c in node.children if c.is_atom or c.name not in _NO_COPPER)
    return hashlib.sha256("\0".join((str(node.name), *extra, *parts)).encode()).hexdigest()


def _node(node: Any, own: Collection[str], kind: str, label: str, *extra: str) -> _Node:
    uid = raw_geometry.direct_uuid(node)
    content = _content(node, *extra)
    ids = [c for c in node.children if not c.is_atom and c.name in ("uuid", "tstamp")]
    known = uid in own and len(ids) == 1
    return _Node(drc_compare._as_one(uid) if known else f"={content}", label or f"{kind} {uid or '(no uuid)'}", content, kind)


def _named(node: Any, name: str) -> list[Any]:
    return [c for c in node.children if not c.is_atom and c.name == name]


def _proven(node: Any, kind: str) -> bool:
    """Whether every token of the node is known here, each at most once."""
    names = Counter(c.name for c in node.children if not c.is_atom)
    return not set(names) - _KNOWN[kind] and all(n == 1 or name == "property" for name, n in names.items())


def _stack(root: Any) -> tuple[Any, list[str]]:
    """The copper rows of the layer table, and their names from the front to the back: the file may list them in another order."""
    copper = raw_geometry.board_copper_layers(root)
    names = {name for name, _user in copper or ()}  # none: nothing is joined, so no net with more than one item is compared
    return copper, sorted(names, key=lambda n: (n == "B.Cu", n != "F.Cu", int(n[2:-3]) if n.startswith("In") else 0))


def _yes(node: Any, name: str) -> bool:
    found = _named(node, name)
    return bool(found) and not (found[0].values and str(found[0].values[0]) in ("no", "false"))


def _net_of(node: Any, table: Mapping[int, str]) -> str:
    """The node's net. A zone whose number the board does not declare (a router's output on a KiCad 10 board) goes by its ``(net_name)``."""
    try:
        return raw_geometry.net_name(node, table)
    except raw_geometry.RawGeometryError:
        if named := _named(node, "net_name"):
            return str(named[0].values[0])
        raise


def _read(root: Any, nets: Collection[str], own: Collection[str]) -> dict[str, list[_Node]]:
    """Every item KiCad counts for the open links of ``nets``. One whose copper is not read stays in the list without a shape: it
    joins nothing, so the number of groups does not fit and the net is not compared."""
    table = raw_geometry.net_table(root)
    copper, layers = _stack(root)
    out: dict[str, list[_Node]] = {}

    def net_of(node: Any) -> str | None:
        name = _net_of(node, table)
        return name if name in nets else None

    for index, node in enumerate(root.children):
        if node.is_atom:
            continue
        if node.name == "footprint":
            jumpers = [_content(c) for name in ("duplicate_pad_numbers_are_jumpers", "jumper_pad_groups") for c in _named(node, name)]
            for pad in _named(node, "pad"):
                if (net := net_of(pad)) is not None:
                    item = _pad(pad, node, own, copper, layers, jumpers)
                    if item is not None:
                        out.setdefault(net, []).append(item)
        elif node.name in ("segment", "arc", "via") or node.name in _GRAPHICS:
            if (net := net_of(node)) is not None and (item := _track(node, own, layers)) is not None:
                out.setdefault(net, []).append(item)
        elif node.name == "zone" and not _named(node, "keepout") and (net := net_of(node)) is not None:
            out.setdefault(net, []).extend(_fills(node, layers, index))
    for items in out.values():  # items equal in all but the uuid lie on each other: each needs its own key
        seen: Counter = Counter()
        for item in items:
            seen[item.key] += 1
            if seen[item.key] > 1:
                item.key += f" #{seen[item.key]}"
    return out


def _shrunk(core: Any, radius: float) -> tuple[Any, float]:
    """The shape less ``_EPS`` all round, so that a contact with it is an overlap of at least that."""
    if radius >= _EPS or core.geom_type != "Polygon":
        return core, max(radius - _EPS, 0.0)
    inner = core.buffer(-_EPS, join_style="mitre")
    return (inner, 0.0) if not inner.is_empty else (core.representative_point(), 0.0)


def _track(node: Any, own: Collection[str], layers: list[str]) -> _Node | None:
    from shapely.geometry import LineString, Point

    if node.name in _GRAPHICS:
        # every layer it names: a graphic with a mask opening writes (layers ...)
        on = next((str(v) for tag in ("layer", "layers") for n in _named(node, tag) for v in n.values if str(v) in layers), "")
        return _node(node, own, "graphic", "") if on in layers else None  # its shape is not read
    kind = "track" if node.name == "segment" else node.name
    if kind != "via":
        layer = raw_geometry.track_layer(node) or ""
        item = _node(node, own, kind, f"{kind} {raw_geometry.direct_uuid(node) or '(no uuid)'} on {layer or 'an unread layer'}")
        if not _proven(node, "track") or layer not in layers:
            return item
        ends = [changed_copper._xy(node, "start"), changed_copper._xy(node, "end")]
        points = changed_copper._arc_points(ends[0], changed_copper._xy(node, "mid"), ends[1]) if kind == "arc" else ends
        core = Point(points[0]) if len(points) == 2 and points[0] == points[1] else LineString(points)
        item.points = frozenset((round(x * 1e6), round(y * 1e6)) for x, y in ends)
        if kind == "arc":
            mid = changed_copper._xy(node, "mid")
            if min(math.dist(mid, end) for end in ends) < 0.001:
                return item  # KiCad's centre of so small an arc can be anywhere
        item.shapes.append((layer, *_shrunk(core, changed_copper._num(node, "width") / 2), True))
        return item
    at = changed_copper._xy(node, "at")
    item = _node(node, own, kind, f"via {raw_geometry.direct_uuid(node) or '(no uuid)'} at ({at[0]:g}, {at[1]:g})")
    for layer, ring, hole, joins in _rings(node, layers) or []:
        item.shapes.append((layer, *_shrunk(Point(at), hole if ring is None else ring), joins))
    return item


def _rings(node: Any, layers: list[str]) -> list[tuple[str, float | None, float, bool]] | None:
    """Per layer of a via: the radius of its ring (None where KiCad may leave it out), that of its hole, and whether KiCad joins a
    fill to it. None for a via whose form is not proven."""
    span = node.find_child("layers")
    names = [str(v) for v in span.values] if span is not None and span.values else [*layers[:1], *layers[-1:]]
    if not layers or not _proven(node, "via") or names[0] not in layers or names[-1] not in layers:
        return None
    lo, hi = sorted((layers.index(names[0]), layers.index(names[-1])))
    drill = node.find_child("drill")
    hole = raw_geometry.num(drill.values[0], "(via drill)") / 2 if drill is not None and drill.values else 0.0
    ring = changed_copper._num(node, "size") / 2
    out = []
    for layer in layers[lo:hi + 1]:
        bare = _yes(node, "remove_unused_layers") and not (_yes(node, "keep_end_layers") and layer in (layers[lo], layers[hi]))
        out.append((layer, None if bare else ring, hole, _joins_fill(node, layer, bare)))
    return out


def _joins_fill(node: Any, layer: str, bare: bool) -> bool:
    """Whether KiCad joins a fill to this pad or via on ``layer``: not where the ring may be left out and the file does not list the layer."""
    listed = _named(node, "zone_layer_connections")
    return not bare or not listed or layer in [str(v) for v in listed[0].values]


def _pad(node: Any, footprint: Any, own: Collection[str], copper: Any, layers: list[str], jumpers: list[str]) -> _Node | None:
    ref = raw_geometry.reference_of(footprint)
    x, y, angle = raw_geometry.at_of(footprint, f"footprint {ref}")
    number = str(node.values[0]) if node.values else ""
    item = _node(node, own, "pad", f"{ref} pad {number or '(no number)'}", ref, f"{x} {y} {angle}", *jumpers)
    if not raw_geometry.is_on_copper(node):
        return None  # a paste or mask opening: KiCad does not count it
    if not _proven(node, "pad"):
        return item
    with contextlib.suppress(raw_geometry.RawGeometryError):  # an unread form: no shape at all
        pad = raw_geometry.read_pad(node, (x, y), angle, f"footprint {ref}", copper)
        hole = changed_copper._drill(node, pad.at_mm, pad.angle_deg)
        on = raw_geometry.node_copper_layers(node, layers)
        shapes: list[tuple[str, Any, float, bool]] = []
        for layer in layers:
            if layer not in on:
                continue
            bare = pad.remove_unused_layers and not (pad.keep_end_layers and layer in ("F.Cu", "B.Cu"))
            if not pad.carries_copper:
                return item
            found = ([hole] if hole else []) if bare else _pad_copper(node, pad, pad.copper_on(layer))
            shapes += [(layer, *_shrunk(core, r), _joins_fill(node, layer, bare)) for core, r in found]
            if pad.kind != "thru_hole":
                break  # KiCad looks such a pad up on the first of its copper layers only
        item.shapes = shapes
    return item


def _pad_copper(node: Any, pad: raw_geometry.PadGeometry, entry: raw_geometry.PadCopper) -> list[tuple[Any, float]]:
    """Shapes that lie inside the pad's copper on its one or every layer (a pad with a padstack does not get here). A chamfered or slanted
    pad counts with its middle, a primitive of a custom pad only when it is a filled polygon of straight sides."""
    from shapely.geometry import Point, Polygon

    centre = raw_geometry.place(pad.at_mm, pad.angle_deg, pad.offset_mm)
    w, h = (abs(v) for v in entry.size_mm)
    middle = [(Point(centre), min(w, h) / 4)]
    if pad.chamfered:
        ratio = _named(node, "chamfer_ratio")
        return middle if ratio and 0 <= raw_geometry.num(ratio[0].values[0], "(chamfer_ratio)") <= 0.5 and 0 <= pad.rratio <= 0.5 else []
    if entry.shape == "circle":
        return [(Point(centre), w / 2)]
    if entry.shape == "oval":
        return [changed_copper._stadium(centre, (w, h), pad.angle_deg)]
    if entry.shape == "roundrect":
        return [changed_copper._pad_shape(pad, entry)] if 0 <= pad.rratio <= 0.5 else []
    if entry.shape == "rect":
        return [(changed_copper._rect(centre, (w, h), pad.angle_deg), 0.0)]
    if entry.shape == "trapezoid":
        delta = _named(node, "rect_delta")
        return middle if delta and all(abs(raw_geometry.num(v, "(rect_delta)")) < min(w, h) for v in delta[0].values) else []
    if entry.shape != "custom":
        return []
    shapes = [(changed_copper._rect(centre, (w, h), pad.angle_deg), 0.0) if raw_geometry.custom_anchor(node) == "rect" else (Point(centre), w / 2)]
    for poly in [p for group in _named(node, "primitives") for p in _named(group, "gr_poly")]:
        fill, pts = _named(poly, "fill"), _named(poly, "pts")
        if len(fill) != 1 or str(fill[0].values[0]) not in ("yes", "solid") or len(pts) != 1 or (ring := _straight(pts[0])) is None:
            continue
        area = Polygon([raw_geometry.place(centre, pad.angle_deg, p) for p in ring])
        if area.is_valid:
            shapes.append((area, 0.0))
    return shapes


def _straight(pts: Any) -> list[tuple[float, float]] | None:
    """The points of an outline of straight sides; None for one with an arc or fewer than three points."""
    if any(c.is_atom or c.name != "xy" for c in pts.children) or len(pts.children) < 3:
        return None
    return [(raw_geometry.num(c.values[0], "x"), raw_geometry.num(c.values[1], "y")) for c in pts.children]


def _fills(zone: Any, layers: list[str], index: int) -> list[_Node]:
    """One node per filled polygon, which is what KiCad joins; a zone inside a footprint takes no part in KiCad's open links."""
    from shapely.geometry import MultiPoint, Polygon

    name = zone.find_child("name")
    label = f"zone {str(name.values[0]) if name is not None and name.values else ''} {raw_geometry.direct_uuid(zone) or '(no uuid)'}".replace("  ", " ")
    zone_uuid = raw_geometry.direct_uuid(zone)
    drawn = _named(zone, "polygon")
    marks = [tuple(raw_geometry.num(v, "outline") for v in c.values[:2]) for d in drawn for c in d.iter_all() if not c.is_atom and c.name in ("xy", "start", "mid", "end")]
    outline = MultiPoint(marks).envelope if len(drawn) == 1 and len(marks) > 2 else None  # an arc may reach further: KiCad's box is never smaller
    out = []
    for fill in _named(zone, "filled_polygon"):
        layer = str((fill.find_child("layer") or zone.find_child("layer")).values[0])  # KiCad 5 names it on the zone only
        if layer not in layers:
            continue
        item = _Node("", f"a fill of {label} on {layer}", _content(fill, zone_uuid), "fill", zone=index, outline=outline)
        ring = _straight(fill.find_child("pts")) if outline is not None and _proven(fill, "fill") else None
        area = Polygon(ring).buffer(0) if ring else None
        if area is not None and not area.is_empty and abs(area.area - abs(edge_loops.ring_area(ring))) < 1e-4 * area.area + 1e-6:  # else it crosses itself
            item.shapes.append((layer, area, 0.0, True))
            nm = [(round(x * 1e6), round(y * 1e6)) for x, y in ring]
            item.points, item.corners = frozenset(nm), _corners(nm)
        out.append(item)
    return out


def _foreign(root: Any, nodes: Mapping[str, list[_Node]]) -> dict[str, str]:
    """Per net, a pair of items KiCad may give one net although the file gives them two (or one of them none): a track, via or graphic that may
    touch a pad, track, via or graphic, or a via that may touch a fill. Every shape here holds the item's copper, so a miss is a proof."""
    import shapely

    table, (copper, layers) = raw_geometry.net_table(root), _stack(root)
    by_layer: dict[str, list[tuple[str, str, str, Any, float, float]]] = {}  # net, kind, label, core, radius, a via's radius for a fill (below 0: none joins)
    unread = ""
    for node in root.children:
        if node.is_atom:
            continue
        for item in _named(node, "pad") if node.name == "footprint" else [node]:
            kind = "graphic" if item.name in _GRAPHICS else {"segment": "track"}.get(item.name, item.name)
            if kind not in ("pad", "track", "arc", "via", "graphic", "zone") or (kind == "zone" and _named(item, "keepout")):
                continue
            net = _net_of(item, table)
            label = f"{raw_geometry.reference_of(node)} pad {item.values[0]}" if kind == "pad" else f"{kind} {raw_geometry.direct_uuid(item) or '(no uuid)'}"
            try:
                shapes = _around(item, kind, node, copper, layers)
            except (raw_geometry.RawGeometryError, AttributeError, IndexError):
                unread = unread or f"the copper of {label} is not read, so it may touch the net"
                continue
            for layer, core, radius, *fill in shapes:
                by_layer.setdefault(layer, []).append((net, kind, label, core, radius, *(fill or [0.0])))
    out = dict.fromkeys(nodes, unread) if unread else {}
    changes = ("track", "arc", "via", "graphic")
    for parts in by_layer.values():
        mine = [i for i, part in enumerate(parts) if part[0] in nodes]
        if not mine:
            continue
        cores = [part[3] for part in parts]
        widest = max(max(part[4], part[5]) for part in parts)
        for a, b in shapely.STRtree(cores).query([cores[i] for i in mine], predicate="dwithin", distance=2 * widest + _EPS).T.tolist():
            (net, kind, label, one, ra, fa), (other, kind2, label2, two, rb, fb) = parts[mine[a]], parts[b]
            if net == other or net in out or not (kind in changes or kind2 in changes) or ("zone" in (kind, kind2) and "via" not in (kind, kind2)):
                continue
            if "zone" in (kind, kind2):
                if min(fa, fb) < 0:
                    continue
                ra, rb = fa, fb
            if shapely.distance(one, two) <= ra + rb + _EPS:
                out[net] = f"{label2} of {'net ' + other if other else 'no net'} may touch {label}, and KiCad then gives one the net of the other"
    return out


def _around(node: Any, kind: str, parent: Any, copper: Any, layers: list[str]) -> list[tuple]:
    """Shapes that hold all copper of an item, per layer, and for a via its radius for a fill (below 0 where KiCad joins none); an item off the copper has none. Raises for a form that is not read."""
    from shapely.geometry import LineString, Point, Polygon, box

    num, xy = changed_copper._num, changed_copper._xy
    if kind == "zone":
        fills = [(str((f.find_child("layer") or node.find_child("layer")).values[0]), [tuple(map(float, c.values[:2])) for c in f.find_child("pts").children if c.name == "xy"])
                 for f in _named(node, "filled_polygon")]
        return [(layer, Polygon(ring).buffer(0), 0.0) for layer, ring in fills if layer in layers and len(ring) > 2]
    if kind == "via":
        if (rings := _rings(node, layers)) is not None:
            size = num(node, "size") / 2
            return [(layer, Point(xy(node, "at")), hole if ring is None else ring, size if joins else -1.0) for layer, ring, hole, joins in rings]
        sizes = [float(v) for n in node.iter_all() if not n.is_atom and n.name in ("size", "drill") for v in n.values if isinstance(v, (int, float))]
        return [(layer, Point(xy(node, "at")), max(sizes) / 2, max(sizes) / 2) for layer in layers]
    if kind == "pad":
        x, y, angle = raw_geometry.at_of(parent, "a footprint")
        pad = raw_geometry.read_pad(node, (x, y), angle, "a pad", copper)
        on = raw_geometry.node_copper_layers(node, layers)
        shapes = _custom_around(node, pad) or [changed_copper._pad_shape(pad, entry) for entry in pad.copper]
        if len(pad.copper) > 1:  # a padstack: each layer may have its own offset and corners, so a disc round the pad holds them all
            size = max(math.hypot(*(entry.offset_mm if i else pad.offset_mm)) + math.hypot(*entry.size_mm) for i, entry in enumerate(pad.copper))
            shapes = [*shapes, (Point(pad.at_mm), size)]
        if (hole := changed_copper._drill(node, pad.at_mm, pad.angle_deg)) is not None:
            shapes.append(hole)
        return [(layer, core, radius) for layer in on for core, radius in shapes]
    on = [str(v) for name in ("layer", "layers") for n in _named(node, name) for v in n.values if str(v) in layers]
    if not on:
        return []
    if kind == "track":
        return [(on[0], LineString([xy(node, "start"), xy(node, "end")]), num(node, "width") / 2)]
    if kind == "arc":
        return [(on[0], LineString(changed_copper._arc_points(xy(node, "start"), xy(node, "mid"), xy(node, "end"))), num(node, "width") / 2 + changed_copper._ARC_TOL)]
    points = [tuple(map(float, n.values[:2])) for n in node.iter_all() if not n.is_atom and n.name in ("start", "mid", "end", "center", "xy")]
    wide = max([float(n.values[0]) for n in node.iter_all() if not n.is_atom and n.name == "width"], default=0.0)
    hull = box(min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points))
    bulge = math.hypot(hull.bounds[2] - hull.bounds[0], hull.bounds[3] - hull.bounds[1]) if node.name == "gr_circle" else 0.0
    if node.name == "gr_arc" or any(not n.is_atom and n.name == "arc" for n in node.iter_all()):
        raise raw_geometry.RawGeometryError("an arc in a graphic")
    return [(la, hull, wide / 2 + bulge) for la in on]


def _custom_around(node: Any, pad: raw_geometry.PadGeometry) -> list[tuple[Any, float]]:
    """The anchor and the polygons of a custom pad that has nothing else; empty for any other pad, which counts with its box."""
    from shapely.geometry import Point, Polygon

    primitives = [p for group in _named(node, "primitives") for p in group.children if not p.is_atom]
    if len(pad.copper) != 1 or pad.shape != "custom" or any(p.name != "gr_poly" for p in primitives):
        return []
    centre = raw_geometry.place(pad.at_mm, pad.angle_deg, pad.offset_mm)
    w, h = (abs(v) for v in pad.size_mm)
    shapes = [(changed_copper._rect(centre, (w, h), pad.angle_deg), 0.0), (Point(centre), w / 2)]
    for poly in primitives:
        ring, width = _straight(poly.find_child("pts")), _named(poly, "width")
        if ring is None or not width:
            return []
        area = Polygon([raw_geometry.place(centre, pad.angle_deg, q) for q in ring])
        shapes.append((area if area.is_valid else area.convex_hull, abs(raw_geometry.num(width[0].values[0], "(width)")) / 2))
    return shapes


def _corners(ring: list[tuple[int, int]]) -> frozenset[tuple[int, int]]:
    """The points of a ring where it turns, with more than 1 um to the points beside them. KiCad looks a point up in the triangles of
    a fill; it leaves out points closer than 50 nm to the one before and points on a straight line, so only these are sure to be in one."""
    out = set()
    for a, b, c in zip(ring[-1:] + ring[:-1], ring, ring[1:] + ring[:1], strict=True):
        one, two = (a[0] - b[0], a[1] - b[1]), (c[0] - b[0], c[1] - b[1])
        long = math.hypot(*one) * math.hypot(*two)
        if min(math.hypot(*one), math.hypot(*two)) > 1000 and abs(one[0] * two[1] - one[1] * two[0]) > 0.01 * long:
            out.add(b)
    return frozenset(out)


# ------------------------------------------------------------------------------------------------------------ joining


def _join(nodes: list[_Node]) -> tuple[list[int], list[tuple[int, int]]]:
    """The group of every node, and the pairs of fills that touch without being certainly joined."""
    import shapely

    parent = list(range(len(nodes)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    unsure = []
    by_layer: dict[str, list[tuple[int, Any, float, bool]]] = {}
    for i, node in enumerate(nodes):
        for layer, core, radius, fills in node.shapes:
            by_layer.setdefault(layer, []).append((i, core, radius, fills))
    for parts in by_layer.values():
        cores = [p[1] for p in parts]
        tree = shapely.STRtree(cores)
        reach = 2 * max(p[2] for p in parts)
        for a, b in tree.query(cores, predicate="dwithin", distance=reach + _EPS).T.tolist():
            (i, one, ra, fa), (j, two, rb, fb) = parts[a], parts[b]
            if i >= j or find(i) == find(j):
                continue
            fill = nodes[i].kind == "fill", nodes[j].kind == "fill"
            if any(fill) and not _boxes_meet(nodes[i].outline or one.envelope, nodes[j].outline or two.envelope, 0.0 if all(fill) else ra + rb):
                continue
            if all(fill):
                m, n = nodes[i], nodes[j]
                if m.zone == n.zone:
                    continue  # KiCad joins no two fills of one zone
                joined = bool(m.points & n.corners or n.points & m.corners) or _corner_inside(one, two) or _corner_inside(two, one)
                if not joined and shapely.distance(one, two) <= _EPS:
                    unsure.append((i, j))
            else:
                joined = (fa if fill[1] else fb if fill[0] else True) and shapely.distance(one, two) <= ra + rb
                if joined and nodes[i].kind == "arc":
                    joined = _arc_joins(nodes[i], nodes[j], two, rb, ra)
                elif joined and nodes[j].kind == "arc":
                    joined = _arc_joins(nodes[j], nodes[i], one, ra, rb)
            if joined:
                parent[find(i)] = find(j)
    return [find(i) for i in range(len(nodes))], unsure


def _arc_joins(arc: _Node, other: _Node, core: Any, radius: float, own: float) -> bool:
    """Whether an arc that overlaps ``other`` (its shape there: ``core`` and ``radius``, less ``_EPS``; ``own``: that radius of the arc) is read as joined to it.
    Only by its ends: an end that is an end of the centre line of a track or of another arc, to the nanometre, or an end in a fill. Never to a
    pad or a via, and no other overlap counts, though KiCad joins most of them: the net is then refused, more often than it has to be.
    ``SHAPE_ARC::NearestPoints`` measures to the outline of the other shape, not to its area, and may lose an end of the arc to the rounding of
    its angle, and each looser rule accepted a link that had opened.
    A shared end alone is not enough: ``SHAPE_ARC::Collide(SEG)``, for a track and for an arc so flat that KiCad takes it for one, goes wrong for an
    arc above 180 degrees whose ends are closer to each other than half the width of that track, so the ends have to be further apart. The angle is not
    asked: KiCad computes the centre of a small arc with an error of its own, and one of 164 degrees by its three points was above 180 for it.
    An arc of nanometre size has no shape at all (``_track``)."""
    from shapely.geometry import Point

    def apart(item: _Node, half_width: float) -> bool:
        one, two = min(item.points), max(item.points)
        return math.dist(one, two) / 1e6 >= half_width + 2 * _EPS

    if other.kind == "fill":
        ends = [Point(x / 1e6, y / 1e6) for x, y in arc.points]
        return any(end.distance(core) == 0 and end.distance(core.boundary) > _EPS for end in ends)
    if other.kind not in ("track", "arc") or not arc.points & other.points:
        return False
    return apart(arc, radius) and (other.kind == "track" or apart(other, own))


def _boxes_meet(one: Any, two: Any, reach: float) -> bool:
    """Whether two boxes, one of them larger by ``reach`` all round, touch."""
    a, b = one.bounds, two.bounds
    return all(a[k] - reach <= b[k + 2] and b[k] - reach <= a[k + 2] for k in (0, 1))


def _corner_inside(one: Any, two: Any) -> bool:
    import shapely

    corners = shapely.points(shapely.get_coordinates(one))
    shapely.prepare(two)
    inside = corners[shapely.contains_properly(two, corners)]
    return bool(len(inside)) and bool((shapely.distance(inside, shapely.boundary(two)) > _EPS).any())


# ------------------------------------------------------------------------------------------------------------ for the tools


def open_links(report: dict, pcb: Path, root: Any, refill: bool = False) -> dict[str, NetGroups]:
    """The groups of every net with an unconnected pair in one raw kicad-cli report of ``pcb`` (parsed: ``root``). ``refill``: the run
    refilled the zones in memory. A pair with no single known net refuses (``pairs_per_net``)."""
    pairs = pairs_per_net(report, net_of_uuids(root, raw_geometry.net_table(root)), Path(pcb).name, root=root)
    return groups_of(root, {net: len(p) for net, p in pairs.items()}, refill=pcb if refill else None)


def counts(links: Mapping[str, NetGroups]) -> dict[str, int]:
    return {net: g.links for net, g in sorted(links.items())}


def graded_links(grade: dict, pcb: Path, root: Any) -> dict[str, NetGroups]:
    """``open_links`` for a ``verify_board`` result of ``pcb``: the gate counts on a refilled copy."""
    entries = [e for e in grade["unconnected"] if not e.get("stored_fill_only")]
    links = links_per_net({"unconnected_items": entries}, root, net_of_uuids(root, raw_geometry.net_table(root)), Path(pcb).name)
    return groups_of(root, links, refill=pcb)


def refuse_ignored(report: dict, name: str) -> None:
    ignored = report.get("ignored_checks") or []
    if any((c.get("key") if isinstance(c, dict) else c) == "unconnected_items" for c in ignored):
        raise checkpoint.Failed("incomplete", f"the project of {name} sets the severity of unconnected_items to ignore, so KiCad lists no open link and "
                                "nothing can be proven: set it to error or warning first; nothing was written")


def refuse_opened(before: Mapping[str, NetGroups], after: Mapping[str, NetGroups], name: str) -> None:
    """Raise ``checkpoint.NotVerified`` when ``opened`` finds anything."""
    if found := opened(before, after):
        rose = {f["net"]: f"{f['net']} {f['before']} before, {f['after']} after" for f in found if f["after"] > f["before"]}
        other = [f for f in found if f["net"] not in rose]
        said = [f"unconnected items rose on {len(rose)} net(s) ({'; '.join(list(rose.values())[:5])})"] if rose else []
        said += [f"an unconnected item is new or not proven old, net {other[0]['net']}: {other[0]['text']}"] if other else []
        raise checkpoint.NotVerified(f"CRITICAL: {'; '.join(said)}; refused", mismatches(found, name))


def mismatches(found: list[dict], name: str) -> list[dict]:
    return [checkpoint.mismatch(name, f"unconnected on {f['net']}", f["before"], f"{f['after']}: {f['text']}") for f in found]


def links_per_net(report: dict, root: Any, known: dict[str, str], name: str) -> dict[str, int]:
    """Unconnected items per net. An item's net comes from its uuid (``known``), or, for a pad without a uuid in the file (KiCad
    makes one up per run), from KiCad's ``[net]`` text (``report_nets``). No single known net refuses."""
    refuse_ignored(report, name)
    nets = BoardNets.of_board(root, known)
    counts: Counter = Counter()
    try:
        for entry in report["unconnected_items"]:
            net = nets.of_entry(entry)
            if net is None:
                raise ValueError(f"an unconnected item has no single known net: {entry['items']!r}")
            counts[net] += 1
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise checkpoint.NotVerified("CRITICAL: the unconnected items of the DRC report are unreadable; refused",
                                     [checkpoint.mismatch(name, "unconnected_items", "entries of one known net each", repr(exc))]) from exc
    return dict(counts)


def pairs_per_net(report: dict, nets: dict[str, str], name: str, root: Any = None) -> dict[str, list[str]]:
    """Every unconnected pair of the report, grouped by net. KiCad names any item of an island in a pair, so the pairs are only counted
    (islands minus 1); whether one opened is told by ``opened``. An unreadable list, one at KiCad's limit or a pair with
    no single known net refuses; with ``root`` the refusal names the copper that meets copper of another net there."""
    refuse_ignored(report, name)
    entries = report.get("unconnected_items")
    if not isinstance(entries, list) or not all(isinstance(e, dict) and isinstance(e.get("items"), list) for e in entries):
        raise checkpoint.NotVerified("CRITICAL: the unconnected list of the DRC report is unreadable; refused",
                                     [checkpoint.mismatch(name, "unconnected_items", "a list of entries with an items list",
                                                          type(entries).__name__)])
    drc_compare.refuse_cut_lists(report, Path(name), kinds=("unconnected_items",))
    out: dict[str, list[str]] = {}
    for entry in entries:
        ids = [str(i.get("uuid") or i.get("pos")) for i in entry["items"] if isinstance(i, dict)]
        named = sorted({nets[u] for u in ids if u in nets})
        if len(named) != 1:
            why = "" if root is None else f" ({net_propagation.stands_against(root, ids)})"
            raise checkpoint.NotVerified(f"CRITICAL: an unconnected pair has no single known net{why}; refused",
                                         [checkpoint.mismatch(name, "unconnected pair net", "one known net", " / ".join(ids) or repr(entry))])
        out.setdefault(named[0], []).append(" / ".join(sorted(ids)))
    return out
