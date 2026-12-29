"""Refill every zone of a board and store the fill in a new board revision (propose/confirm; issue 384).

KiCad itself computes the fill: ``kicad-cli pcb drc --refill-zones --save-board`` on a scratch copy of
the project (``verify_board.kicad_refill_in_place``). Only the ``filled_polygon`` nodes of each copper
zone are then carried, by zone uuid, into a copy of the original through the write layer, so KiCad's
save never rewrites anything else of the board. In a file older than ``raw_geometry.PLAIN_FILL_VERSION`` each copper
zone also gets ``(filled_areas_thickness no)``, without which KiCad reads the fill too large (issue 572).

Self-check before the revision is moved into place: the reloaded revision without its fill
(``without_fill``) equals the original without its fill (raw S-expression);
``verify_board.stored_fill_comparison`` of the revision against a second fresh refill is ``matches``
(every copper zone filled on every intended layer and equal within the gate's tolerance); and KiCad,
loading and saving a scratch copy without a refill, reads every stored fill point for point as stored
(``_check_reading``). Anything else, a failed or timed-out refill included, writes nothing.

A board with teardrops is refused (issue 602): KiCad 10 saves teardrop zones without a uuid and a refill draws them
anew, so no zone of the refilled copy is the stored teardrop, and the other fills lie around the new ones.

Test seam ``fill`` is a keyword of the Python functions only; the tool layer must not expose it.
"""

from __future__ import annotations

import tempfile
from collections import Counter
import time
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import checkpoint, kicad_cli, raw_geometry, rule_files, write_layer
from boardproof import verify_board as gate

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_zone_refill"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_OUTPUT_SUFFIX = "_refilled"
_FILL_FORM = raw_geometry.FILL_FORM


def _is_yes(node: Any) -> bool:
    return node.is_atom and str(node.value) == "yes"


def without_fill(node: Any) -> Any:
    """``node`` with every ``filled_polygon``, every zone's ``filled_areas_thickness`` (how KiCad reads
    the stored fill) and every zone's fill flag (the ``yes`` atom of a zone's ``(fill ...)``; KiCad's
    parser marks a zone filled only on it) removed at any depth, in place; returns it. The ``yes`` of a graphic's ``(fill yes)`` stays: only zones are refilled."""
    stack = [node]
    while stack:
        n = stack.pop()
        if n.is_atom:
            continue
        n.children[:] = [c for c in n.children if c.is_atom or c.name != "filled_polygon"]
        if n.name == "zone":
            n.children[:] = [c for c in n.children if c.is_atom or c.name != _FILL_FORM]
            for fill in n.find_all("fill"):
                fill.children[:] = [c for c in fill.children if not _is_yes(c)]
        stack.extend(n.children)
    return node


def _duplicates(uuids: list[str]) -> list[str]:
    return sorted(u for u, n in Counter(uuids).items() if n > 1)


def _copper_zones(root: Any) -> list[Any]:
    """Copper zone nodes, board-level and footprint-nested, keepouts left out (as ``verify_board._zones_by_uuid`` reads
    them, but with the zones that have no uuid)."""
    nodes = [c for c in root.children if c.name == "zone"]
    for footprint in root.children:
        if footprint.name == "footprint":
            nodes.extend(c for c in footprint.children if c.name == "zone")
    return [z for z in nodes if z.find("keepout") is None]


def _zone_uuids(root: Any) -> list[str]:
    """The uuids of the copper zones, as a list so that duplicates show."""
    ids = [zone.find("uuid") for zone in _copper_zones(root)]
    return [str(uuid.values[0]) for uuid in ids if uuid is not None and uuid.values]


def _teardrop_reason(root: Any) -> str:
    """Why this board is refused, and the repair, or "" when it has no teardrop zone (issue 602)."""
    count = sum(map(gate._is_teardrop, _copper_zones(root)))
    if not count:
        return ""
    why = f"the board has {count} teardrop zone(s), and KiCad 10 saves teardrop zones without a uuid"
    if gate._legacy_teardrops(root):
        return (f"{why}; it does not redraw legacy teardrops when it fills the zones, so their fill can be neither matched nor "
                f"confirmed: {gate.REPAIR_LEGACY_TEARDROPS}")
    return (f"{why} and draws those of the board anew when it fills the zones, so their fill cannot be matched by uuid: "
            f"{gate.REPAIR_TEARDROPS}. Nothing is left to do when verify_board's stored_fill.comparison is matches")


def _stripped(pcb: Path) -> str:
    return write_layer.serialise(without_fill(write_layer.load(pcb)), compact=True)


@checkpoint.reads_before_issue
def propose_zone_refill(pcb_path: str | Path, output_dir: str | Path | None = None) -> dict:
    """Dry run: lists the copper zones whose fill the confirm would recompute and store. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "revision_token": None, "reason": f"file not found: {pcb_path}"}
    if refused := rule_files.refusal(src, "the zone refill"):
        return {**refused, "revision_token": None}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, _OUTPUT_SUFFIX)
    problem = checkpoint.output_dir_problem(src, out_dir, what="the refill")
    if problem:
        return {"status": "error", "revision_token": None, "reason": problem}
    stored = gate.stored_fill_report(src)
    if stored.get("status") == "unreadable":
        return {"status": "incomplete", "revision_token": None, "reason": "the board's zones could not be read"}
    zones = [
        {"uuid": z["uuid"], "name": z["name"], "net": z["net"], "intended_layers": z["intended_layers"],
         "stored_layers": z["filled_layers"]}
        for z in stored.get("zones", [])
    ]
    if not zones:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "the board has no copper zone", "zones": []}
    if teardrops := _teardrop_reason(write_layer.load(src)):
        return {"status": "blocked", "revision_token": None, "reason": teardrops, "zones": zones}
    if any(not z["uuid"] for z in zones):
        return {"status": "blocked", "revision_token": None, "reason": "a copper zone has no uuid, or more than one", "zones": zones}
    unread = [z for z in stored["zones"] if z.get("unread")]
    if unread:
        return {"status": "blocked", "revision_token": None, "zones": zones,
                "reason": f"zone {unread[0]['uuid']} may hold copper this tool does not read ({unread[0]['unread']}): "
                          "refill and save the board in KiCad 10"}
    dup = _duplicates([z["uuid"] for z in zones])
    if dup:
        return {"status": "blocked", "revision_token": None, "zones": zones,
                "reason": f"several copper zones share a uuid ({', '.join(dup)}): the fill cannot be matched by uuid"}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir)})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "revision_token": None, "reason": str(exc)}
    return {
        "status": "proposed",
        "revision_token": token,
        "output_pcb": str(out_dir / src.name),
        "zones": zones,
        "note": "creates a new board revision; the original is untouched. Call confirm_zone_refill to apply.",
    }


def _mark_fill_form(root: Any) -> None:
    """``(filled_areas_thickness no)`` on every copper zone of a file in the older form (``raw_geometry.older_fill_form``).
    Without it KiCad takes the stored fill of such a file for one drawn with a stroke of
    ``min_thickness`` and widens it by half of that on load: that much closer to all other copper. The
    fill stored here is always KiCad 10's, which has no stroke."""
    if not raw_geometry.older_fill_form(root):
        return
    for zone in gate._zone_nodes(root).values():
        zone.children[:] = [c for c in zone.children if c.is_atom or c.name != _FILL_FORM]
        at = next((i for i, c in enumerate(zone.children) if not c.is_atom and c.name == "polygon"), len(zone.children))
        zone.children.insert(at, SExp.list(_FILL_FORM, write_layer.symbol("no")))


def _transplant(target: Any, refilled: Any) -> None:
    """Replace the ``filled_polygon`` nodes of each copper zone of ``target`` with those of the
    same-uuid zone of ``refilled`` (appended at the zone's end, where KiCad writes them), and set
    the ``yes`` flag of the refilled ``(fill ...)`` in the zone's own ``(fill ...)``, whose settings
    stay as the original wrote them (KiCad's save rewrites defaults there, issue 395)."""
    dup = _duplicates(_zone_uuids(target)) or _duplicates(_zone_uuids(refilled))
    if dup:
        raise checkpoint.Failed("blocked", f"several copper zones share a uuid ({', '.join(dup)}): nothing was written")
    fresh = gate._zone_nodes(refilled)
    own = gate._zone_nodes(target)
    lost = {uuid: zone for uuid, zone in own.items() if uuid not in fresh}
    for uuid, zone in lost.items():  # first: a lost pour is never explained by the teardrops
        if not gate._is_teardrop(zone):
            raise checkpoint.Failed("error", f"the refilled copy has no zone {uuid}: nothing was written")
    if lost:
        raise checkpoint.Failed("blocked", f"{_teardrop_reason(target)}; nothing was written")
    for uuid, zone in own.items():
        source = fresh[uuid]
        zone.children[:] = [c for c in zone.children if c.is_atom or c.name != "filled_polygon"]
        zone.children.extend(source.find_all("filled_polygon"))
        new_fill, old_fill = source.find("fill"), zone.find("fill")
        if new_fill is None:
            continue
        if old_fill is None:
            zone.children.append(new_fill)
            continue
        # Only the flag moves: KiCad 10 rewrites settings it reads as defaults, e.g. it always
        # writes (island_removal_mode 0), which KiCad 9 left out (issue 395).
        flag = next((c for c in new_fill.children if _is_yes(c)), None)
        if flag is not None and not any(_is_yes(c) for c in old_fill.children):
            old_fill.children.insert(0, flag)


def _write(src: Path, tmp: Path, fill: Any) -> Path:
    tmp_pcb = checkpoint.copy_project(
        src, tmp, outputs=(f"{src.parent.name}{_OUTPUT_SUFFIX}",), max_bytes=_MAX_COPY_BYTES
    )
    with tempfile.TemporaryDirectory(prefix="boardproof-refill-") as scratch_dir:
        scratch = checkpoint.copy_project(src, Path(scratch_dir) / "p", max_bytes=_MAX_COPY_BYTES)
        fill(scratch)  # kicad-cli writes the fill; a failure or timeout raises and nothing is written
        refilled = write_layer.load(scratch)
    root = write_layer.load(tmp_pcb)
    _transplant(root, refilled)
    _mark_fill_form(root)
    write_layer.save(root, tmp_pcb)
    return tmp_pcb


def _fill_points(pcb: Path) -> dict[str, list]:
    """``{zone uuid: [(layer, points in nm)]}`` of the raw ``filled_polygon`` nodes of every copper zone. The
    zones without a uuid (KiCad 10 saves teardrops so) share the key ``""``; the polygons are sorted, because
    KiCad may save the zones in another order."""
    root = write_layer.load(pcb)
    zones = [c for c in root.children if c.name == "zone"]
    zones += [c for f in root.children if f.name == "footprint" for c in f.children if c.name == "zone"]
    out: dict[str, list] = {}
    for zone in zones:
        if zone.find("keepout") is not None:
            continue
        gate._fill_geometry(zone)  # raises on an arc or a polygon without layer or points
        uuid = zone.find("uuid")
        out.setdefault(str(uuid.values[0]) if uuid is not None and uuid.values else "", []).extend(
            (str(f.find("layer").values[0]),
             [tuple(round(float(v) * 1e6) for v in p.values) for p in f.find("pts").children])
            for f in zone.find_all("filled_polygon")
        )
    return {uuid: sorted(polygons) for uuid, polygons in out.items()}


def _check_reading(pcb: Path) -> None:
    """KiCad must read every stored fill exactly as stored (issue 572). ``stored_fill_comparison`` knows the one
    change on load that the form of the file shows (issue 600); here KiCad itself loads and saves a scratch
    copy without a refill, and the saved points are what it read."""
    try:
        stored = _fill_points(pcb)
        with gate._graded_copy(pcb) as scratch:
            kicad_cli.upgrade_board(scratch)
            read = _fill_points(scratch)
    except Exception as exc:  # noqa: BLE001 - unknown is never verified
        raise checkpoint.NotVerified(
            f"how KiCad reads the stored fill could not be checked ({type(exc).__name__}: {exc})",
            [checkpoint.mismatch(pcb.name, "stored fill as KiCad reads it", "equal to the stored fill", "unknown")],
        ) from exc
    wrong = sorted(u for u in stored if read.get(u) != stored[u])
    if wrong:
        raise checkpoint.NotVerified(
            f"CRITICAL: KiCad reads the stored fill of {len(wrong)} zone(s) with another outline than the one stored",
            [checkpoint.mismatch(pcb.name, f"stored fill of zone {u or 'without uuid'} as KiCad reads it", "equal to the stored fill",
                                 "differs" if u in read else "no such zone") for u in wrong],
        )


def _verify(src: Path, pcb: Path, fill: Any) -> dict:
    try:
        changed = _stripped(pcb) != _stripped(src)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"CRITICAL: file failed to re-parse: {exc}") from exc
    if changed:
        raise checkpoint.NotVerified(
            "CRITICAL: something other than the zone fill changed",
            [checkpoint.mismatch(pcb.name, "board without filled_polygon", "equal to the original", "differs")],
        )
    _check_reading(pcb)  # before the comparison: it names every zone KiCad reads differently, whatever the cause
    stored = gate.stored_fill_report(pcb)
    comparison = gate.stored_fill_comparison(pcb, stored, fill)  # sets each zone's own comparison
    if comparison["status"] != "matches":
        bad = [
            f"zone {z.get('uuid')} (net {z.get('net') or '?'}, layers {', '.join(z.get('intended_layers') or []) or '?'}): "
            f"{z.get('comparison')}" + (" (no fill stored)" if z.get("comparison") == "none" else "")
            for z in stored.get("zones", []) if z.get("comparison") != "matches"
        ]
        raise checkpoint.NotVerified(
            f"the stored fill does not match a fresh refill ({comparison['status']}; "
            f"{comparison.get('reason') or '; '.join(bad)})",
            [checkpoint.mismatch(pcb.name, "stored_fill.comparison", "matches", comparison["status"])],
        )
    return {"stored_fill_comparison": "matches", "zones": {z["uuid"]: z["comparison"] for z in stored["zones"]}}


def confirm_zone_refill(pcb_path: str | Path, revision_token: str, *, fill: Any = None) -> dict:
    """Refill a scratch copy, store its fill in a new revision, reload and verify before the move."""
    fill = fill or gate.kicad_refill_in_place
    src = Path(pcb_path)
    if refused := rule_files.refusal(src, "the zone refill"):
        return refused
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the refill")
    if problem:
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=lambda tmp: _write(src, tmp, fill),
        verify=lambda _tmp, pcb: _verify(src, pcb, fill),
        success="refilled",
        before_verified="the refill failed before a revision was verified",
        note=_KEPT,
    )
    if built["status"] == "refilled":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["verified"] = (
            "reloaded from disk: only the zone fill differs from the original (filled_polygon, the filled flag and "
            "filled_areas_thickness), the stored fill matches a second fresh kicad-cli refill, and KiCad reads it "
            "with the stored outline"
        )
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
    return built
