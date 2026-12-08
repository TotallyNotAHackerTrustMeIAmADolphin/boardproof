"""Copper whose written net differs from KiCad's propagated net (issue 332, research of issue 328).

On every connectivity build KiCad gives each track, arc, via and copper shape in a cluster whose
pads carry one net that pad net, whatever the file says (``connectivity_algo.cpp``,
``propagateConnections``); only the file keeps the written net. A ``kicad-cli pcb drc
--refill-zones --save-board`` writes the propagated net (KiCad saves only with both flags:
``pcbnew_jobs_handler.cpp``, ``if( drcJob->m_refillZones && drcJob->m_saveBoard )``), so comparing a saved SCRATCH copy with the original,
by uuid and from raw tokens (hard rule 2), finds every such item. The user's file is never saved.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from boardproof import kicad_cli, raw_geometry, write_layer

# Top-level board items KiCad may renumber (CanChangeNet); pads and zones never change net.
_TRACKS = {"segment", "arc", "via"}
REASON = "net differs from KiCad's propagated net"


def _item_id(node: Any) -> str | None:
    for key in ("uuid", "tstamp"):
        child = node.find(key)
        if child is not None and child.values:
            return str(child.values[0])
    return None


def copper_nets(root: Any) -> dict[str, tuple[str, str]]:
    """``{uuid: (kind, net name)}`` of the board's tracks, arcs, vias and net-carrying ``gr_*``
    shapes, read from raw tokens. Raises :class:`raw_geometry.RawGeometryError` on an unreadable
    net and ``ValueError`` on an item without an id or with an id that repeats (either could not
    be compared: never one silently overwriting the other)."""
    table = raw_geometry.net_table(root)
    out: dict[str, tuple[str, str]] = {}
    for node in root.children:
        name = getattr(node, "name", None)
        if name not in _TRACKS and not (name or "").startswith("gr_"):
            continue
        if name not in _TRACKS and node.find("net") is None:
            continue
        uuid = _item_id(node)
        if uuid is None:
            raise ValueError(f"a {name} has no uuid: its net cannot be compared with KiCad's")
        if uuid in out:
            raise ValueError(f"uuid {uuid} is used twice: its net cannot be compared with KiCad's")
        out[uuid] = (name, raw_geometry.net_name(node, table))
    return out


def compare(written: Any, saved: Any, ids: set[str] | None = None) -> tuple[list[dict], list[dict]]:
    """``(differences, assigned)`` for the items (of ``ids``, or all) of ``written`` against
    ``saved``, KiCad's saved copy. ``differences``: the file names a net and KiCad gives another
    (a false connection claim); an item missing from the saved copy is one too (KiCad net
    unknown). ``assigned``: the file names no net and KiCad gives one (for example a stitching
    via in a pour): the file claims nothing, so this is information, never a difference."""
    before, after = copper_nets(written), copper_nets(saved)
    out: list[dict] = []
    assigned: list[dict] = []
    for uuid in sorted(before if ids is None else ids & before.keys()):
        kind, net = before[uuid]
        kicad = after.get(uuid, (kind, None))[1]
        if kicad == net:
            continue
        if net == "" and kicad is not None:
            assigned.append({"uuid": uuid, "kind": kind, "kicad_net": kicad})
        else:
            out.append({
                "uuid": uuid, "kind": kind, "written_net": net, "kicad_net": kicad,
                "reason": REASON if kicad is None else (
                    f"{REASON}: KiCad assigns this copper to net {kicad!r} because it touches only "
                    f"net-{kicad} copper; the file says {net!r}"
                ),
            })
    return out, assigned


def differences(written: Any, saved: Any, ids: set[str] | None = None) -> list[dict]:
    """The ``differences`` of :func:`compare`."""
    return compare(written, saved, ids)[0]


def saved_differences(written_path: Path, saved_path: Path, ids: set[str] | None = None) -> list[dict]:
    """:func:`differences` between two board files."""
    return differences(write_layer.load(written_path), write_layer.load(saved_path), ids)


def check_written(
    pcb_path: str | Path, ids: set[str], *, save: Callable[[Path], Any] | None = None
) -> dict:
    """The shared self-check for writers: one ``kicad-cli pcb drc --refill-zones --save-board``
    on a scratch copy of the project (``--save-board`` alone saves nothing), then the nets of ``ids`` compared. ``{"ok": True}`` or
    ``{"ok": False, "reason": ..., "net_differences": [...]}``; any failure to check is
    ``ok: False`` too, never a pass. ``save`` replaces kicad-cli (tests only)."""
    from boardproof.verify_board import _graded_copy  # the gate's project copy; lazy: verify_board imports us

    pcb_path = Path(pcb_path)
    if not ids:
        return {"ok": True, "net_differences": []}
    try:
        with _graded_copy(pcb_path) as scratch:
            (save or kicad_cli.refill_and_save)(scratch)
            found = saved_differences(pcb_path, scratch, ids)
    except Exception as exc:  # noqa: BLE001 - fail closed: unchecked is never clean
        return {"ok": False, "reason": f"KiCad's net propagation could not be checked ({type(exc).__name__}: {exc})",
                "net_differences": []}
    if not found:
        return {"ok": True, "net_differences": []}
    names = "; ".join(f"{d['uuid']}: written {d['written_net']!r}, KiCad {d['kicad_net']!r}" for d in found)
    return {"ok": False, "reason": f"{REASON} for {len(found)} written item(s) ({names}); nothing was corrected",
            "net_differences": found}
