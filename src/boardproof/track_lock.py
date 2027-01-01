"""Lock and unlock tracks, arcs and vias, and the lock state of the board's copper (GitHub issue 920).

The lock is the raw token ``(locked yes)``, where KiCad writes it: before ``(layer ...)`` of a segment or arc, before
``(net ...)`` of a via. A member of a locked group is locked too, whatever its own token says.

Why the router input is locked (:func:`lock_for_router`): KiCadRoutingTools rips up, reroutes and deletes unlocked copper
that is already on the board, and ``confirm_route`` adds the new copper only, so the old copper stays and the new nets run
through it (measured, issue 920). It does none of that to locked copper, and neither does Freerouting, whose export
locks every track in memory already.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import output_detail, placement_anchor, raw_geometry, spec_check, write_layer

COPPER = ("segment", "arc", "via")
_COPPER_TOKEN = re.compile(rb"\(\s*(?:segment|arc|via)(?![\w-])")
_POINTS = {"segment": ("start", "end"), "arc": ("start", "mid", "end"), "via": ("at",)}


class Unreadable(ValueError):
    """An item or a selector that cannot be read; the message names it."""


def items(root: Any) -> list[Any]:
    return [c for c in root.children if not c.is_atom and c.name in COPPER]


def set_lock(node: Any, locked: bool) -> None:
    """Give ``node`` the lock token KiCad writes, or take every form of it away."""
    node.children[:] = [c for c in node.children
                        if not (c.value == "locked" if c.is_atom else c.name == "locked")]
    if locked:
        anchor = raw_geometry.child(node, "net" if node.name == "via" else "layer") or raw_geometry.child(node, "layers")
        index = node.children.index(anchor) if anchor is not None else len(node.children)
        node.children.insert(index, SExp.list("locked", write_layer.symbol("yes")))


def _group_locked_ids(root: Any) -> set[str]:
    """The uuids that a locked group holds, directly or through a group inside it."""
    groups = [c for c in root.children if not c.is_atom and c.name == "group"]
    members: dict[int, list[str]] = {}
    by_uuid: dict[str, Any] = {}
    for group in groups:
        node = raw_geometry.child(group, "members")
        members[id(group)] = [str(v) for v in node.values] if node is not None else []
        own = raw_geometry.child(group, "uuid") or raw_geometry.child(group, "id")
        if own is not None and own.values:
            by_uuid[str(own.values[0])] = group
    found: set[str] = set()
    todo = [g for g in groups if placement_anchor.is_locked(g)]
    while todo:
        for uid in members[id(todo.pop())]:
            if uid not in found:
                found.add(uid)
                if uid in by_uuid:
                    todo.append(by_uuid[uid])
    return found


def locked_items(root: Any) -> list[Any]:
    """The copper that is locked, by its own token or by a locked group."""
    held = _group_locked_ids(root)
    return [n for n in items(root) if placement_anchor.is_locked(n) or raw_geometry.direct_uuid(n) in held]


def _xy(node: Any, tag: str) -> tuple[float, float]:
    point = raw_geometry.child(node, tag)
    try:
        return float(str(point.values[0])), float(str(point.values[1]))
    except (AttributeError, IndexError, ValueError):
        raise Unreadable(f"the ({tag} ...) of the {node.name} {raw_geometry.direct_uuid(node) or '(no uuid)'} "
                         "cannot be read") from None


def describe(node: Any, table: dict[int, str], origin: tuple[float, float] = (0.0, 0.0)) -> dict:
    """uuid, kind, net and points of an item, the points less ``origin``."""
    row = {"uuid": raw_geometry.direct_uuid(node), "kind": str(node.name), "net": raw_geometry.net_name(node, table)}
    for tag in _POINTS[str(node.name)]:
        row[tag] = [round(v - o, 6) for v, o in zip(_xy(node, tag), origin, strict=True)]
    return row


def lock_all(root: Any) -> int:
    """Lock every top-level track, arc and via of ``root``; returns how many were not locked before."""
    count = 0
    for node in items(root):
        if not placement_anchor.is_locked(node):
            set_lock(node, True)
            count += 1
    return count


def lock_for_router(pcb: Path, folder: Path) -> Path:
    """The board to hand to the router: a copy of ``pcb`` in ``folder``, with its project files, in which all copper is
    locked. ``pcb`` itself when it has no unlocked copper."""
    if not _COPPER_TOKEN.search(pcb.read_bytes()):
        return pcb  # no item to lock, whatever else the file is
    root = write_layer.load(pcb)
    if not lock_all(root):
        return pcb
    folder.mkdir(parents=True, exist_ok=True)
    copy = folder / pcb.name
    for suffix in (".kicad_pro", ".kicad_prl", ".kicad_dru"):
        sibling = pcb.with_suffix(suffix)
        if sibling.is_file():
            shutil.copyfile(sibling, copy.with_suffix(suffix))
    write_layer.save(root, copy)
    return copy


# --- the tool -----------------------------------------------------------------

_AREA_SHAPE = {k: spec_check.need(spec_check.number) for k in ("x_min", "y_min", "x_max", "y_max")}


def _refused(reason: str, code: str = "invalid_argument") -> dict:
    return {"status": "error", "ok": False, "code": code, "reason": f"{reason}: nothing was written"}


def _names(value: Any, key: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise Unreadable(f"{key} must be a list of non-empty strings, got {value!r}")
    return list(dict.fromkeys(value))


def _inside(node: Any, box: tuple[float, float, float, float], origin: tuple[float, float]) -> bool:
    """Every point of the item (an arc: start, mid and end) lies in ``box`` (board-local), bounds inclusive."""
    x0, y0, x1, y1 = box
    for tag in _POINTS[str(node.name)]:
        x, y = _xy(node, tag)
        if not (x0 - 1e-6 <= x - origin[0] <= x1 + 1e-6 and y0 - 1e-6 <= y - origin[1] <= y1 + 1e-6):
            return False
    return True


def lock_copper(pcb_path: str, locked: bool, nets: Any, uuids: Any, areas: Any, detail: bool,
                origin_of: Any) -> dict:
    """The body of the ``lock_copper`` tool. ``origin_of(pcb)`` returns ``(origin_mm, problem)``."""
    if not isinstance(locked, bool) or not isinstance(detail, bool):
        return _refused("locked and detail must be true or false")
    try:
        nets, uuids = _names(nets, "nets"), _names(uuids, "uuids")
    except Unreadable as exc:
        return _refused(str(exc))
    if areas is not None and (problem := spec_check.problems(areas, _AREA_SHAPE, "areas", empty=True)) is not None:
        return _refused(problem)
    areas = areas or []
    for i, a in enumerate(areas):
        if a["x_min"] > a["x_max"] or a["y_min"] > a["y_max"]:
            return _refused(f"areas[{i}] has x_min > x_max or y_min > y_max")
    if not (nets or uuids or areas):
        return _refused("give nets, uuids or areas")
    path = Path(pcb_path)
    if not path.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    origin, problem = origin_of(path)
    if areas and origin is None:
        return {"status": "incomplete", "reason": f"areas are board-local and the board's origin is unknown: {problem}"}
    try:
        with write_layer.guarded(path):
            return _lock_and_write(path, locked, nets, uuids, areas, detail, origin)
    except (Unreadable, raw_geometry.RawGeometryError) as exc:
        return {"status": "incomplete", "reason": f"{exc}; nothing was written"}
    except write_layer.WriteLayerError as exc:
        if (refusal := write_layer.as_lock_refusal(exc)) is not None:
            return refusal
        return {"status": "error", "ok": False, "code": exc.code, "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"failed to write the lock state: {exc}"}


def _lock_and_write(path: Path, locked: bool, nets: list[str], uuids: list[str], areas: list[dict], detail: bool,
                    origin: Any) -> dict:
    root = write_layer.load(path)
    table = raw_geometry.net_table(root)
    copper = items(root)
    net_of = [raw_geometry.net_name(n, table) for n in copper] if nets else [""] * len(copper)
    uid_of = [raw_geometry.direct_uuid(n) for n in copper]
    in_area = [[_inside(n, (a["x_min"], a["y_min"], a["x_max"], a["y_max"]), origin) for n in copper] for a in areas]
    chosen = [i for i in range(len(copper))
              if net_of[i] in nets and nets or uid_of[i] in uuids and uid_of[i] or any(hit[i] for hit in in_area)]
    not_found = {"nets": [n for n in nets if n not in net_of], "uuids": [u for u in uuids if u not in uid_of],
                 "areas": [i for i, hit in enumerate(in_area) if not any(hit)]}
    rows = {i: describe(copper[i], table, origin or (0.0, 0.0)) for i in chosen}
    changing = [i for i in chosen if placement_anchor.is_locked(copper[i]) != locked]
    held = _group_locked_ids(root)
    still_locked = [] if locked else [rows[i] for i in chosen if uid_of[i] in held]
    if changing:
        for i in changing:
            set_lock(copper[i], locked)
        want = [write_layer.serialise(c, compact=True) for c in root.children if not c.is_atom]

        def verify(temp: Path) -> None:
            have = [write_layer.serialise(c, compact=True) for c in write_layer.load(temp).children if not c.is_atom]
            if have != want:
                raise write_layer.WriteLayerError(
                    "write_not_verified", "the written board is not the intended change", file=str(path))

        write_layer.save(root, path, verify=verify)
    missed = any(not_found.values()) or bool(still_locked)
    result = {"status": "incomplete" if missed else "ok", "locked": locked,
              **output_detail.capped("changed", [rows[i] for i in changing], detail),
              **output_detail.counted("unchanged", [rows[i] for i in chosen if i not in changing], detail),
              "not_found": not_found, "frame": "page" if origin is None else "board_local"}
    if still_locked:
        result["still_locked_by_group"] = still_locked
    if missed:
        result["reason"] = ("some of what was asked for was not found (not_found)" if any(not_found.values())
                            else "copper of a locked group stays locked (still_locked_by_group)")
    return result
