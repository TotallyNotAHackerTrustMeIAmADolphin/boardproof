"""Refill every zone of a board and store the fill in a new board revision (propose/confirm; issue 384).

KiCad itself computes the fill: ``kicad-cli pcb drc --refill-zones --save-board`` on a scratch copy of
the project (``verify_board.kicad_refill_in_place``). Only the ``filled_polygon`` nodes of each copper
zone are then carried, by zone uuid, into a copy of the original through the write layer, so KiCad's
save never rewrites anything else of the board.

Self-check before the revision is moved into place: the reloaded revision with every
``filled_polygon`` removed equals the original with every ``filled_polygon`` removed (raw
S-expression), and ``verify_board.stored_fill_comparison`` of the revision against a second fresh
refill is ``matches`` (every copper zone filled on every intended layer and equal within the gate's
tolerance). Anything else, a failed or timed-out refill included, writes nothing.

Test seam ``fill`` is a keyword of the Python functions only; the tool layer must not expose it.
"""

from __future__ import annotations

import tempfile
from collections import Counter
import time
from pathlib import Path
from typing import Any

from boardproof import checkpoint, rule_files, write_layer
from boardproof import verify_board as gate

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_zone_refill"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_OUTPUT_SUFFIX = "_refilled"


def _is_yes(node: Any) -> bool:
    return node.is_atom and str(node.value) == "yes"


def without_fill(node: Any) -> Any:
    """``node`` with every ``filled_polygon`` and every zone's fill flag (the ``yes`` atom of a
    zone's ``(fill ...)``; KiCad's parser marks a zone filled only on it) removed at any depth, in
    place; returns it. The ``yes`` of a graphic's ``(fill yes)`` stays: only zones are refilled."""
    stack = [node]
    while stack:
        n = stack.pop()
        if n.is_atom:
            continue
        n.children[:] = [c for c in n.children if c.is_atom or c.name != "filled_polygon"]
        if n.name == "zone":
            for fill in n.find_all("fill"):
                fill.children[:] = [c for c in fill.children if not _is_yes(c)]
        stack.extend(n.children)
    return node


def _duplicates(uuids: list[str]) -> list[str]:
    return sorted(u for u, n in Counter(uuids).items() if n > 1)


def _zone_uuids(root: Any) -> list[str]:
    """Copper zone uuids, board-level and footprint-nested, keepouts left out (as
    ``verify_board._zone_nodes`` reads them, but as a list so that duplicates show)."""
    nodes = [c for c in root.children if c.name == "zone"]
    for footprint in root.children:
        if footprint.name == "footprint":
            nodes.extend(c for c in footprint.children if c.name == "zone")
    out = []
    for zone in nodes:
        uuid = zone.find("uuid")
        if zone.find("keepout") is None and uuid is not None and uuid.values:
            out.append(str(uuid.values[0]))
    return out


def _stripped(pcb: Path) -> str:
    return write_layer.serialise(without_fill(write_layer.load(pcb)), compact=True)


def propose_zone_refill(pcb_path: str | Path, output_dir: str | Path | None = None) -> dict:
    """Dry run: lists the copper zones whose fill the confirm would recompute and store. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "revision_token": None, "reason": f"file not found: {pcb_path}"}
    if refused := rule_files.refusal(src, "the zone refill"):
        return {**refused, "revision_token": None}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else resolved.parent.parent / f"{resolved.parent.name}{_OUTPUT_SUFFIX}"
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
    if any(not z["uuid"] for z in zones):
        return {"status": "blocked", "revision_token": None, "reason": "a copper zone has no uuid", "zones": zones}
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


def _transplant(target: Any, refilled: Any) -> None:
    """Replace the ``filled_polygon`` nodes of each copper zone of ``target`` with those of the
    same-uuid zone of ``refilled`` (appended at the zone's end, where KiCad writes them), and set
    the ``yes`` flag of the refilled ``(fill ...)`` in the zone's own ``(fill ...)``, whose settings
    stay as the original wrote them (KiCad's save rewrites defaults there, issue 395)."""
    dup = _duplicates(_zone_uuids(target)) or _duplicates(_zone_uuids(refilled))
    if dup:
        raise checkpoint.Failed("blocked", f"several copper zones share a uuid ({', '.join(dup)}): nothing was written")
    fresh = gate._zone_nodes(refilled)
    for uuid, zone in gate._zone_nodes(target).items():
        source = fresh.get(uuid)
        if source is None:
            raise checkpoint.Failed("error", f"the refilled copy has no zone {uuid}: nothing was written")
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
    write_layer.save(root, tmp_pcb)
    return tmp_pcb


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
            "reloaded from disk: only filled_polygon nodes differ from the original, and the stored fill "
            "matches a second fresh kicad-cli refill"
        )
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
    return built
