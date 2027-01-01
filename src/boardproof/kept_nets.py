"""Whether a save by KiCad kept the net of all copper (issue 919).

KiCad gives a track, via or copper shape the net of the pads it touches when it loads a board, and a save writes that
(``docs/known-facts/verification.md``, issues 328 and 919). So a file that went through a KiCad save can hold other nets
than the file before, on copper no one meant to touch. :func:`changes` compares the two, from raw tokens (hard rule 2),
and counts copper that had no net and has one now. ``checkpoint.build_revision`` runs it for every revision in which
KiCad saved a board, ``import_ses_with_kicad`` for the copy KiCad's SES import saved. Nothing is repaired.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from boardproof import changed_copper, raw_geometry, via_contact, write_layer
from boardproof.raw_geometry import _as_one

ROUTER_KINDS = ("segment", "arc", "via")  # what an import carries out of KiCad's saved copy
_LISTED_IN_REASON = 5
_PADS_LISTED = 5
_GEOMETRY = ("at", "start", "mid", "end", "center", "pts", "layer", "layers")


class NotCompared(ValueError):
    """The nets of the two boards cannot be compared: never read as unchanged."""


class Unreadable(NotCompared):
    """The board KiCad saved cannot be read back."""


def _on_copper(node: Any) -> bool:
    return any(str(v).endswith(".Cu") for tag in ("layer", "layers") for found in [raw_geometry.child(node, tag)] if found is not None for v in found.values)


def _copper(root: Any) -> tuple[dict[tuple[str, str], list[tuple[str, str]]], dict[tuple[str, str], str]]:
    """``{(kind, uuid): [(net, geometry), ...]}`` of the board's tracks, arcs, vias and copper shapes, those in footprints
    included, and each uuid as the file spells it. A list, because KiCad keeps a uuid that two items share."""
    table = raw_geometry.net_table(root)
    nodes = [n for n in root.children if not n.is_atom and (n.name in ROUTER_KINDS or n.name.startswith("gr_"))]
    for footprint in root.children:
        if not footprint.is_atom and footprint.name == "footprint":
            nodes += [n for n in footprint.children if not n.is_atom and n.name.startswith("fp_")]
    out: dict[tuple[str, str], list[tuple[str, str]]] = {}
    spelled: dict[tuple[str, str], str] = {}
    for node in nodes:
        if node.name not in ROUTER_KINDS and raw_geometry.child(node, "net") is None and not _on_copper(node):
            continue
        ids = changed_copper._ids(node)
        if not ids:
            raise NotCompared(f"a {node.name} on copper has no uuid, so it cannot be found again after KiCad's save")
        where = " ".join(c.to_string() for c in node.children if not c.is_atom and c.name in _GEOMETRY)
        out.setdefault((node.name, ids[-1]), []).append((raw_geometry.net_name(node, table), where))
        spelled[node.name, ids[-1]] = changed_copper._stored_ids(node)[-1]
    return out, spelled


def changes(before: Any, after: Any, *, kinds: tuple[str, ...] | None = None, gone_is_change: bool = True) -> list[dict]:
    """``[{uuid, kind, old_net, new_net}]`` for the copper of ``before`` (of ``kinds``, or all) whose net ``after`` does not
    keep. ``new_net`` None: ``after`` has one item fewer under this uuid and none with another net, which
    ``gone_is_change=False`` leaves to the caller. Items only ``after`` has are the writer's own and are its to check.
    Items that share a uuid and differ in net are told apart by their places; where those changed too, raises
    :class:`NotCompared`."""
    (old, spelled), new = _copper(before), _copper(after)[0]
    found = []
    for key, items in sorted(old.items()):
        kind, uuid = key[0], spelled[key]
        if kinds is not None and kind not in kinds:
            continue
        now = new.get(key, [])
        mixed = len({net for net, _where in items}) > 1  # then only its place says which item is which
        was, is_ = (Counter(e if mixed else (e[0], "") for e in side) for side in (items, now))
        lost, came = was - is_, is_ - was
        if not lost or (not came and not gone_is_change):
            continue
        if mixed and {w for _n, w in came} - {w for _n, w in lost}:
            raise NotCompared(f"items share the uuid {uuid} and differ in net, and their places changed")
        for (net, where), count in sorted(lost.items()):
            there = sorted(n for n, w in came if w == where)
            found += [{"uuid": uuid, "kind": kind, "old_net": net, "new_net": there[0] if there else None}] * count
    return found


def add_pads(after: Any, found: list[dict]) -> None:
    """Give each change ``pads``: the nearest pads of the new net that its copper reaches through tracks, vias and pads of
    ``after``. Where none is found there is ``pad_note`` instead, which says so."""
    try:
        items = changed_copper._read_items(after, [])[0]
    except Exception as exc:  # noqa: BLE001 - the change stands; only its cause is then unknown
        items, failed = {}, f"not determined: the copper could not be read ({exc})"
    else:
        failed = "not determined: no pad of that net is found touching it"
    by_uuid: dict[str, list[Any]] = {}
    for item in items.values():
        for uid in changed_copper._ids(item.node):
            by_uuid.setdefault(uid, []).append(item)
    solid = [i for i in items.values() if i.kind != "zone"]
    for change in found:
        seen = {id(i): i for i in by_uuid.get(_as_one(change["uuid"]), []) if i.kind != "zone"}
        front, pads = list(seen.values()), []
        while front and not pads and change["new_net"]:
            front = list({id(t): t for item in front for t, _layer in via_contact.touching(solid, item) if id(t) not in seen}.values())
            seen |= {id(i): i for i in front}
            pads = [i for i in front if i.kind == "pad" and i.net == change["new_net"]]
        if pads:
            change["pads"] = [{"pad": p.owner, "uuid": p.uuid} for p in pads[:_PADS_LISTED]]
            continue
        zones = [i for i in items.values() if i.kind == "zone" and i.net == change["new_net"]]
        own = by_uuid.get(_as_one(change["uuid"]), [])
        in_fill = any(via_contact.touching(zones, item) for item in own)
        if change["kind"] in ROUTER_KINDS:
            change["pad_note"] = f"no pad: it lies in the stored fill of net {change['new_net']!r}" if in_fill else failed
        else:
            change["pad_note"] = "not determined: the outline of a copper graphic is not read"


def _net(name: str | None) -> str:
    return "gone" if name is None else name or "no net"


def said(found: list[dict]) -> str:
    """The changes as one sentence part: item, old net, new net and the pad."""
    rows = []
    for c in found[:_LISTED_IN_REASON]:
        cause = ", ".join(p["pad"] for p in c.get("pads", [])) or c.get("pad_note", "")
        kind = c["kind"] if c["kind"] in ROUTER_KINDS else f"copper graphic {c['kind']}"
        rows.append(f"{kind} {c['uuid']}: {_net(c['old_net'])} -> {_net(c['new_net'])} ({cause})")
    more = f"; and {len(found) - _LISTED_IN_REASON} more" if len(found) > _LISTED_IN_REASON else ""
    return "; ".join(rows) + more


def between(source: Path, written: Path) -> list[dict]:
    """:func:`changes` of two board files, with :func:`add_pads`. Raises :class:`Unreadable` for ``written``."""
    try:
        after = write_layer.load(written)
    except Exception as exc:
        raise Unreadable(str(exc)) from exc
    found = changes(write_layer.load(source), after)
    if found:
        add_pads(after, found)
    return found
