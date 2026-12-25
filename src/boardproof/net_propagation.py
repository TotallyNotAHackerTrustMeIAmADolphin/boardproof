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
    ``{"ok": False, "reason": ..., "net_differences": [...]}`` (a via's row carries a ``cause``,
    ``via_contact.add_causes``); any failure to check is ``ok: False`` too, never a pass. ``save`` replaces kicad-cli (tests only)."""
    from boardproof.verify_board import _graded_copy  # the gate's project copy; lazy: verify_board imports us

    pcb_path = Path(pcb_path)
    if not ids:
        return {"ok": True, "net_differences": []}
    try:
        with _graded_copy(pcb_path) as scratch:
            if save is None:
                kicad_cli.refill_and_save(scratch, compare_only=True)
            else:
                save(scratch)
            found = saved_differences(pcb_path, scratch, ids)
    except Exception as exc:  # noqa: BLE001 - fail closed: unchecked is never clean
        return {"ok": False, "reason": f"KiCad's net propagation could not be checked ({type(exc).__name__}: {exc})",
                "net_differences": []}
    if not found:
        return {"ok": True, "net_differences": []}
    from boardproof import via_contact  # lazy: it reads the board's copper through changed_copper

    via_contact.add_causes(pcb_path, found)
    names = "; ".join(f"{d['uuid']}: written {d['written_net']!r}, KiCad {d['kicad_net']!r}" for d in found)
    hints = []
    for d in found:
        if d.get("cause", {}).get("kind") == "in_pour_without_own_copper":
            hint = (f"via {d['uuid']} lies in a zone of net {d['kicad_net']!r} and touches no track of its own net "
                    f"{d['written_net']!r}: add the track first, ending where the via is to sit, then add or move the via")
            d["reason"] += f"; {hint}"
            hints.append(f"; {hint}")
    return {"ok": False,
            "reason": f"{REASON} for {len(found)} written item(s) ({names}); nothing was corrected{''.join(hints)}",
            "net_differences": found}


# Tool-text sentence for every writer wired through with_net_check (issue 429).
SENTENCE = (
    "When the write added or changed copper, one kicad-cli DRC with zone refill on a scratch copy compares the "
    "net KiCad gives each added or changed track, arc, via and copper shape (every one of them when the write "
    "removed copper or added, changed or removed a zone) with "
    "the net in the file; a difference, or a check that could not run, makes the result status incomplete "
    "with net_differences (uuid, written net, KiCad's net, and in_source: true when the source board already "
    "had that same difference, false when this write made it; when the source could not be checked, "
    "in_source is left out and in_source_note says why; for a via also cause, whose kind is "
    "in_pour_without_own_copper (it lies in the stored fill of pour_net and touches no track, pad or via; resolved_by "
    "says what helps), touches_other_copper (listed) or not_determined) and the reason; the written board stays as "
    "written and nothing is corrected."
)


def _copper_text(root: Any) -> dict[str, str]:
    """``{uuid: node text}`` of the items :func:`copper_nets` reads."""
    ids = copper_nets(root)  # raises on a missing or repeated id, as the comparison would
    return {_item_id(n): n.to_string() for n in root.children if _item_id(n) in ids}


def changed_ids(before: Any, after: Any) -> set[str]:
    """Ids of ``after``'s copper items that are new or differ from ``before``; every copper
    item of ``after`` when any item of ``before`` is gone or any zone was added, changed or removed
    (either can re-cluster the rest)."""
    old, new = _copper_text(before), _copper_text(after)

    def zones(root: Any) -> list[str]:
        return sorted(n.to_string() for n in root.children if getattr(n, "name", None) == "zone")

    if old.keys() - new.keys() or zones(before) != zones(after):
        return set(new)
    return {u for u, text in new.items() if old.get(u) != text}


def source_differences(before: Any, written: str | Path, ids: set[str]) -> list[dict]:
    """:func:`differences` of the source board's loaded tree ``before`` for ``ids``, by the same
    scratch-copy ``kicad-cli pcb drc --refill-zones --save-board`` as :func:`check_written`: the
    tree is saved into a scratch copy of ``written``'s project first. Raises when it cannot run."""
    from boardproof.verify_board import _graded_copy  # lazy: verify_board imports us

    # The source is graded with the written project's rules files (.kicad_pro, .kicad_dru).
    with _graded_copy(Path(written)) as scratch:
        write_layer.save(before, scratch)
        kicad_cli.refill_and_save(scratch, compare_only=True)
        return differences(before, write_layer.load(scratch), ids)


def _mark_in_source(check: dict, before: Any, written: str | Path) -> None:
    """Give each difference ``in_source``: the source already had it (same uuid, written net and
    KiCad net). Fail closed: when the source cannot be checked, no ``in_source`` and a note."""
    found = check["net_differences"]
    try:
        old = source_differences(before, written, {d["uuid"] for d in found})
    except Exception as exc:  # noqa: BLE001 - never guess: an unchecked source marks nothing
        check["in_source_note"] = (f"in_source is left out: the source board's nets could not be checked "
                                   f"({type(exc).__name__}: {exc})")
        return
    seen = {(d["uuid"], d["written_net"], d["kicad_net"]) for d in old}
    for d in found:
        d["in_source"] = (d["uuid"], d["written_net"], d["kicad_net"]) in seen


def with_net_check(result: dict, before: Any, written: str | Path) -> dict:
    """The writers' shared step: ``result`` unchanged when KiCad gives every new or changed
    copper item of ``written`` its written net, else status ``incomplete`` with the reason and
    ``net_differences``. ``before`` is the board before the write: its loaded tree, or the path of
    an untouched source (a writer of a new revision)."""
    try:
        if isinstance(before, (str, Path)):
            before = write_layer.load(before)
        ids = changed_ids(before, write_layer.load(written))
    except Exception as exc:  # noqa: BLE001 - fail closed: unchecked is never clean
        check = {"ok": False, "reason": f"KiCad's net propagation could not be checked ({type(exc).__name__}: {exc})",
                 "net_differences": []}
    else:
        check = check_written(written, ids)
    if check["ok"]:
        return result
    if check["net_differences"]:
        _mark_in_source(check, before, written)
    out = {**result, "status": "incomplete", "reason": check["reason"], "net_differences": check["net_differences"]}
    if "in_source_note" in check:
        out["in_source_note"] = check["in_source_note"]
    if "ok" in result:
        out["ok"] = False
    return out
