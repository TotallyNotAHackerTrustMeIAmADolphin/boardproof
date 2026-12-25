"""List the KiCad groups of a board (read only; build ticket 231, slice 2).

A top-level ``(group "name" (uuid ..) (members uuid ..))`` names its members by uuid. Members are resolved against the
top-level nodes' own uuids, read with ``raw_geometry.direct_uuid`` (``find`` would also return a descendant's uuid). A member uuid
that matches no top-level node is listed under ``unresolved``, never dropped.

An item that several groups list belongs to the last of them in the file, as KiCad 10.0.9 reads it (measured: footprint, track,
via, text, zone and group; issue 632). ``resolve`` is the one place that says so: the earlier groups name the item in
``held_elsewhere`` instead of having it. Members and uuids are read as written. An item
leaves a group only where the later member text is in a form KiCad reads and the item is not a group on a cycle of groups; else
every group that lists it keeps it, so a write refuses it and a zone counts as locked.

Where several items of the board have a member's uuid, KiCad takes the last one of the file, whatever its kind, and the choice made
here (the last footprint or zone with it among the top-level nodes) is not certain: ``list_groups`` names them all (issue 575),
and the group tools that write refuse the group (``member_ambiguity``, issue 612).

Reused: ``write_layer.load``, ``raw_geometry.reference_of`` and ``direct_uuid``, ``placement_anchor.is_locked``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from boardproof import drc_compare, placement_anchor, raw_geometry, write_layer


# The texts measured to be read by KiCad 10.0.9 as the uuid they say: the full form, also in braces, or up to eight hex digits for
# the end of an otherwise zero one. It also reads the full form without dashes, which is not
# accepted here; for others (``hello``, ten digits, a digit short) it makes up a new uuid.
_FULL = r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_READ_BY_KICAD = re.compile(_FULL + r"|\{" + _FULL + r"\}|[0-9a-fA-F]{1,8}")
_NO_DASHES = re.compile(r"[0-9a-fA-F]{32}")  # KiCad reads it too; no write takes it (``_names_one``)
HELD_WORDS = ("An item that several groups list belongs to the last of them in the file only, as KiCad counts it: an earlier group "
              "names it under held_by_other_group, with the group that has it")


def _top(root: Any, name: str) -> list[Any]:
    return [c for c in root.children if not c.is_atom and c.name == name]


def _text(atom: Any) -> str:
    """An atom as written, which is what KiCad reads: an unquoted ``0012`` is not the number 12."""
    return atom.to_string().strip('"')


def _members(group: Any) -> list[str]:
    """Member entries of every (members ..) node as written, each once; a list-shaped entry is written out."""
    seen: dict[str, None] = {}
    for node in (c for c in group.children if not c.is_atom and c.name == "members"):
        for child in node.children:
            seen[_text(child) if child.is_atom else write_layer.serialise(child).strip()] = None
    return list(seen)


def holders(root: Any) -> dict[str, list[tuple[Any, Any]]]:
    """Every uuid of the board (in the form of ``drc_compare._as_one``) with the items that have it, in file order, each as
    ``(top-level node, node)``. An item counts under the text of its uuid and under the value it is parsed to (an unquoted 1_0
    is 10), which ``resolve`` and the writes go by, so no other item can be the one they find. Every ``uuid``, ``tstamp`` and ``id`` (an older group's uuid) at any depth counts, a pad's or a text's included."""
    out: dict[str, list[tuple[Any, Any]]] = {}
    for top in root.children:
        stack = [] if top.is_atom else [top]
        while stack:
            node = stack.pop()
            for uid in {drc_compare._as_one(text) for text in (*_own_uuids(node), *(str(c.values[0]) for c in _uuid_nodes(node)))}:
                out.setdefault(uid, []).append((top, node))
            stack += [c for c in reversed(node.children) if not c.is_atom]
    return out


def _uuid_nodes(node: Any) -> list[Any]:
    return [c for c in node.children if not c.is_atom and c.name in ("uuid", "tstamp", "id") and c.values]


def _own_uuids(node: Any) -> set[str]:
    """The uuid texts of ``node`` itself, as written."""
    return {c.children[0].to_string().strip('"') for c in _uuid_nodes(node)}


def _names_one(uid: str, held: dict[str, list[tuple[Any, Any]]]) -> bool:
    """Whether ``uid`` is proven to name one item: one item of the board has it, that item has no other, and both texts are in a
    form KiCad is known to read."""
    found = held.get(drc_compare._as_one(uid), [])
    if len(found) != 1:
        return False
    own = _own_uuids(found[0][1])
    return len(own) == 1 and all(_READ_BY_KICAD.fullmatch(text) for text in (uid, *own))


def _label(top: Any, node: Any) -> str:
    whole = f"{top.name} {raw_geometry.reference_of(top)}" if top.name == "footprint" else top.name
    return whole if node is top else f"{node.name} of {whole}"


def _footprints(found: list[tuple[Any, Any]]) -> list[Any]:
    """The footprints among or around the items, each once."""
    return list({id(top): top for top, _node in found if top.name == "footprint"}.values())


def ambiguity(uuids: list[str], held: dict[str, list[tuple[Any, Any]]], ids: dict[int, dict]) -> dict | None:
    """The refusal of a write to the items that ``uuids`` name, unless each is proven to name one item
    (``_names_one``; ``held``: ``holders``; ``ids``: ``placement_anchor.identities``): KiCad takes the last item of the file with a uuid, and
    the last uuid of an item."""
    why, which = [], []
    for u in uuids:
        if _names_one(u, held):
            continue
        found = held.get(drc_compare._as_one(u), [])
        names = ", ".join(_label(*one) for one in found)
        why.append(f"several items have {u}: {names}" if len(found) > 1 else f"{names} has several uuids, {u} among them"
                   if found and len(_own_uuids(found[0][1])) > 1 else f"{u!r} ({names or 'a member'}) is in no form this tool knows KiCad to read as the uuid of an item")
        which += [ids[id(f)] for f in _footprints(found)]
    if not why:
        return None
    return {"code": "ambiguous_reference", "reason": "a uuid does not say which item is meant: " + "; ".join(why), "which": which}


def member_ambiguity(g: dict, held: dict[str, list[tuple[Any, Any]]], ids: dict[int, dict]) -> dict | None:
    """The ``ambiguity`` of the members of group ``g`` (of ``resolve``); a member that matches nothing is ``unresolved``."""
    if other := [text for n in g["node"].children if not n.is_atom and n.name == "members" for c in n.children
                 if c.is_atom and (text := c.to_string().strip('"')) != str(c.value)]:
        return {"code": "ambiguous_reference", "reason": f"this tool reads the member uuid(s) {other} as another value than their text", "which": []}
    return ambiguity([u for u in g["member_uuids"] if u not in g["unresolved"]], held, ids)


def find(entries: list[dict], ident: str, held: dict[str, list[tuple[Any, Any]]]) -> tuple[dict | None, str]:
    """The one group of ``resolve`` with this uuid or name, or why there is none."""
    hits = [e for e in entries if e["uuid"] == ident] or [e for e in entries if e["name"] == ident]
    if not hits:
        return None, "no group with this name or uuid"
    if len(hits) > 1 and len({e["uuid"] for e in hits}) > 1:
        return None, f"{len(hits)} groups share this name: use a uuid"
    if (uid := hits[0]["uuid"]) and not _names_one(uid, held):  # a group without one is refused by the caller
        return None, f"the uuid {uid} of the group does not name it alone, the group has several, or it is in no form this tool knows KiCad to read"
    return (hits[0], "") if len(hits) == 1 else (None, f"{len(hits)} groups share this name and have no uuid")


def _readable(uid: str) -> bool:
    return bool(_READ_BY_KICAD.fullmatch(uid) or _NO_DASHES.fullmatch(uid))


def member_key(uid: str) -> str:
    """One key for the spellings KiCad reads as the same uuid; any other text stands for itself."""
    return drc_compare._as_one(uid) if _readable(uid) else uid


def _last_uuid(node: Any) -> str:
    """The text of the uuid KiCad goes by where a node has several: the last one (an older ``tstamp`` or ``id`` counts)."""
    found = _uuid_nodes(node)
    return _text(found[-1].children[0]) if found else ""


def node_keys(node: Any) -> set[str]:
    """The keys of every uuid text of the node itself."""
    return {member_key(text) for text in _own_uuids(node)}


def _on_cycle(start: int, inside: dict[int, list[int]]) -> bool:
    todo, seen = list(inside.get(start, [])), set()
    while todo:
        if (node := todo.pop()) == start:
            return True
        if node not in seen:
            seen.add(node)
            todo += inside.get(node, [])
    return False


def resolve(root: Any) -> list[dict]:
    """Every top-level group with the members KiCad counts in it (raw nodes kept for the writing tools). A member that a later
    group lists too is not among them but in ``held_elsewhere``."""
    items: dict[str, Any] = {}  # key of a uuid of a top-level node -> the node
    for node in root.children:
        if not node.is_atom:
            for uid in (raw_geometry.direct_uuid(node), _last_uuid(node)):
                if uid:
                    items[member_key(uid)] = node
    nodes = _top(root, "group")
    # KiCad gives the member list of every group with one uuid to the last group that has it (measured, 10.0.9);
    # one whose uuid it does not read gets a new one, so it stays a group of its own
    identity = {id(g): member_key(uid) if _readable(uid := _last_uuid(g)) else None for g in nodes}
    last = {identity[id(g)]: g for g in nodes if identity[id(g)]}
    owner = {id(g): last.get(identity[id(g)], g) for g in nodes}
    own = {id(g): _members(g) for g in nodes}
    listed = {key: dict.fromkeys(entries) for key, entries in own.items()}
    for g in nodes:
        if owner[id(g)] is not g:
            listed[id(owner[id(g)])].update(dict.fromkeys(own[id(g)]))
    inside = {key: [id(items[k]) for u in entries if (k := member_key(u)) in items and items[k].name == "group"]
              for key, entries in listed.items()}
    holder: dict[str, Any] = {}  # key of an item -> the group node that is proven to have it
    for g in nodes:
        for u in own[id(g)]:
            node = items.get(member_key(u))
            if _readable(u) and node is not None and not (node.name == "group" and _on_cycle(id(node), inside)):
                holder[member_key(u)] = owner[id(g)]
    groups = []
    for g in nodes:
        name = str(g.children[0].value) if g.children and g.children[0].is_atom else ""
        uuids, elsewhere, seen = [], [], set()
        for u in listed[id(g)]:
            key = member_key(u)
            if key in seen:
                continue  # the same item in another spelling
            seen.add(key)
            other_group = holder.get(key, g)
            if other_group is g:
                uuids.append(u)
            else:
                elsewhere.append((u, items[key], other_group))
        found = [(u, items.get(member_key(u))) for u in uuids]
        other: dict[str, int] = {}
        for _u, node in found:
            if node is not None and node.name not in ("footprint", "group"):
                other[node.name] = other.get(node.name, 0) + 1
        groups.append(
            {
                "name": name,
                "uuid": raw_geometry.direct_uuid(g),
                "node": g,
                "members": len(uuids),
                "member_uuids": uuids,
                "footprint_nodes": [n for _u, n in found if n is not None and n.name == "footprint"],
                "zone_nodes": [n for _u, n in found if n is not None and n.name == "zone"],
                "nested_groups": [u for u, n in found if n is not None and n.name == "group"],
                "other_members": other,
                "unresolved": [u for u, n in found if n is None],
                "held_elsewhere": elsewhere,
            }
        )
    return groups


def held_fields(g: dict) -> dict:
    """``{"held_by_other_group": [...]}`` for the members of group ``g`` (of ``resolve``) that another group has; else empty."""
    rows = [{"uuid": u, "kind": node.name, **({"reference": raw_geometry.reference_of(node)} if node.name == "footprint" else {}),
             "group": str(other.children[0].value) if other.children and other.children[0].is_atom else "",
             "group_uuid": raw_geometry.direct_uuid(other)} for u, node, other in g["held_elsewhere"]]
    return {"held_by_other_group": rows} if rows else {}


def which_of(nodes: list[Any], namesakes: dict[int, dict]) -> dict:
    """``{"which": [...]}`` for those of the footprint ``nodes`` whose reference several share, by reference and copy; else empty."""
    found = sorted((namesakes[id(n)] for n in nodes if id(n) in namesakes), key=lambda w: (w["reference"], w["copy"]))
    return {"which": found} if found else {}


def _shared_members(uuids: list[str], held: dict[str, list[tuple[Any, Any]]], namesakes: dict[int, dict]) -> list[dict]:
    """The member uuids that several items have, each with all of these items in file order."""
    return [{"uuid": u, "items": [_label(*one) for one in found], **which_of(_footprints(found), namesakes)}
            for u in uuids if len(found := held.get(drc_compare._as_one(u), [])) > 1]


def list_groups(pcb_path: str | Path) -> dict:
    path = Path(pcb_path)
    if not path.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    try:
        root = write_layer.load(path)
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"failed to load board: {exc}"}
    groups = []
    held, namesakes = holders(root), placement_anchor.namesakes(root)
    for r in resolve(root):
        fps = r["footprint_nodes"]
        groups.append(
            {
                "name": r["name"],
                "uuid": r["uuid"],
                "locked": placement_anchor.is_locked(r["node"]),
                "members": r["members"],
                **held_fields(r),
                "footprints": sorted(raw_geometry.reference_of(f) for f in fps),
                "locked_footprints": sorted(raw_geometry.reference_of(f) for f in fps if placement_anchor.is_locked(f)),
                "nested_groups": r["nested_groups"],
                "other_members": r["other_members"],
                "unresolved": r["unresolved"],
                **which_of(fps, namesakes),
                **({"shared_member_uuids": twice} if (twice := _shared_members(r["member_uuids"], held, namesakes)) else {}),
            }
        )
    result = {"status": "ok", "group_count": len(groups), "groups": groups}
    nodes = _top(root, "footprint") + _top(root, "group")
    if any(not raw_geometry.direct_uuid(n) for n in nodes):
        # older files name nodes (id ..) or (tstamp ..); member uuids then cannot be matched
        result["note"] = "uuid form not recognised on some footprint or group: their members are not matched and show as unresolved"
    return result
