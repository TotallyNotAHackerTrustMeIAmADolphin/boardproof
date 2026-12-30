"""Symbol flags against footprint attributes (GitHub issue 290), read-only.

This module lists, for every placed symbol at once, where the symbol's flags disagree with the attributes of its footprint (the
case behind the parity message "exclude from BOM differs"):

* symbol ``(in_bom no)``  <->  footprint ``(attr exclude_from_bom)``
* symbol ``(dnp yes)``    <->  footprint ``(attr dnp)``
* symbol ``(on_board no)`` with a footprint of that reference on the board (kicad-cli's parity DRC calls it "Extra footprint").

A footprint attribute ``board_only`` is not compared: kicad-cli 10's parity DRC says nothing about it (measured, issue 290).
A symbol with ``on_board yes`` and no footprint on the board is a ``no_footprint`` row (kicad-cli: missing footprint), not a difference.

The attributes are read from the board's footprints when a ``.kicad_pcb`` is given or sits next to the root sheet (source
``board``), else from the library file of the symbol's Footprint field (source ``library``, KiCad's resolution through
``schematic_import``'s resolver). The result names the source it used. A symbol is matched to its footprint BY REFERENCE; KiCad's
parity check matches by the footprint's path (the symbol's uuid), so a footprint with a stale path can differ between the two.
An empty board (``project_create`` writes one beside the sheet) makes every symbol a ``no_footprint`` row and the status incomplete.

Everything is read from raw S-expressions and nothing is written. Unknown is never ok (CLAUDE.md P9): an unreadable sheet tree,
board or flag node, a reference two footprints or two differing symbol copies share, a symbol with no footprint to compare with and
an unresolved library are rows of status ``incomplete``, ``unresolved`` or ``no_footprint`` and make the top status ``incomplete``.
``footprint_dirs`` is a test seam (the MCP tool never passes it).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from boardproof import sheet_tree, whole_sheets, write_layer
from boardproof.schematic_import import Resolver
from boardproof.sheet_authoring import SheetAuthoringError
from boardproof.sheet_flags import read_flag

_ATTR = {"in_bom": ("exclude_from_bom", False), "dnp": ("dnp", True)}  # flag -> (attribute, flag value when the attribute is present)


def _attrs(fp: Any) -> set[str]:
    return {str(c.value) for attr in fp.find_children("attr") for c in attr.children if c.is_atom}


def _board_reference(fp: Any) -> str:
    for prop in fp.find_children("property"):
        if len(prop.values) > 1 and str(prop.values[0]) == "Reference":
            return str(prop.values[1])
    return ""


def _symbols(tree: sheet_tree.SheetTree) -> tuple[dict[str, list[dict]], list[dict]]:
    """Per reference the flags of every placed unit and sheet use, and the rows that could not be read."""
    by_ref: dict[str, list[dict]] = {}
    gaps: list[dict] = []
    records = {(r["sheet"], r["uuid"], r["path"]): r for r in sheet_tree.placed_instances(tree)}
    for sheet, use_path in tree.uses:
        for symbol in sheet_tree.parsed_sheet(tree, sheet).find_children("symbol"):
            uuid = (symbol.find_children("uuid")[0].get_string(0) or "") if symbol.find_children("uuid") else ""
            rec = records.get((tree.rel(sheet), uuid, use_path))
            if rec is None:  # a symbol use the instance reader has no record of: its reference is unknown, never skipped
                ref_prop = [p for p in symbol.find_children("property") if p.get_string(0) == "Reference"]
                gaps.append({"reference": (ref_prop[0].get_string(1) or "") if ref_prop else "", "status": "incomplete", "sheet": tree.rel(sheet),
                             "reason": "the instance reader has no record of this symbol use, so its reference is not proven"})
                continue
            if rec["ref"].startswith("#"):  # power symbols have no footprint
                continue
            if rec["stale_only"] == "yes" or rec["unproven_paths"] or rec["live_entries"]:
                gaps.append({"reference": rec["ref"], "status": "incomplete", "sheet": rec["sheet"],
                             "reason": "its instance data is stale, unproven or ambiguous, so the reference KiCad uses is not proven"})
                continue
            try:
                flags = {n: read_flag(symbol, n) for n in ("in_bom", "dnp", "on_board")}
            except SheetAuthoringError as exc:
                gaps.append({"reference": rec["ref"], "status": "incomplete", "sheet": rec["sheet"], "reason": str(exc)})
                continue
            by_ref.setdefault(rec["ref"], []).append({**flags, "sheet": rec["sheet"], "footprint": rec["footprint"]})
    return by_ref, gaps


def check(root_sch: str | Path, pcb_path: str | Path | None = None, footprint_dirs: list[str | Path] | None = None) -> dict[str, Any]:
    """List every placed symbol whose in_bom, dnp or on_board flag disagrees with its footprint's attributes. Read-only."""
    root = Path(root_sch)
    if not root.is_file() or root.suffix != ".kicad_sch":
        return {"status": "incomplete", "reason": f"{root.name} is not a readable .kicad_sch"}
    tree = sheet_tree.walk(root)
    if tree.problems or not tree.uses:
        return {"status": "incomplete", "reason": "the sheet tree could not be read completely: " + "; ".join(tree.problems or ("no sheet",))}
    project = whole_sheets.read_project(tree)
    tree = project.tree
    pcb = Path(pcb_path) if pcb_path else root.with_suffix(".kicad_pcb")
    boards: dict[str, list[Any]] | None = None
    if pcb_path or pcb.is_file():
        try:
            board = write_layer.load(pcb)
        except Exception as exc:  # noqa: BLE001 - an unreadable board is incomplete, never clean
            return {"status": "incomplete", "reason": f"cannot read {pcb.name}: {exc}"}
        boards = {}
        for fp in board.find_children("footprint"):
            boards.setdefault(_board_reference(fp), []).append(fp)
    try:
        by_ref, rows = _symbols(tree)
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"cannot read the placed symbols: {exc}"}
    resolver = Resolver(root.resolve().parent, footprint_dirs)
    consistent = mismatches = 0
    for ref in sorted(by_ref):
        copies = by_ref[ref]
        base = {"reference": ref, "sheet": copies[0]["sheet"]}
        if any({k: c[k] for k in ("in_bom", "dnp", "on_board")} != {k: copies[0][k] for k in ("in_bom", "dnp", "on_board")} for c in copies):
            rows.append({**base, "status": "incomplete", "reason": "its units or sheet uses carry different flags; KiCad's choice among them is undetermined"})
            continue
        flags = copies[0]
        if boards is not None:
            found = boards.get(ref, [])
            if len(found) > 1:
                rows.append({**base, "status": "incomplete", "reason": f"{len(found)} footprints on the board carry this reference"})
                continue
            attrs = _attrs(found[0]) if found else None
        else:
            lib_id = flags["footprint"]
            path, _, reason = resolver.resolve(lib_id)
            attrs = None
            if not lib_id:  # an empty Footprint field: nothing to compare, fine only for an off-board symbol
                if flags["on_board"]:
                    rows.append({**base, "status": "no_footprint", "reason": reason})
                else:
                    consistent += 1
                continue
            if path is None:
                rows.append({**base, "status": "unresolved", "reason": reason})
                continue
            try:
                attrs = _attrs(write_layer.load(path))
            except Exception as exc:  # noqa: BLE001
                rows.append({**base, "status": "unresolved", "reason": f"cannot read {path.name}: {exc}"})
                continue
        if attrs is None:  # no footprint of this reference on the board
            if flags["on_board"]:
                rows.append({**base, "status": "no_footprint", "reason": "no footprint with this reference on the board, nothing to compare"})
            else:
                consistent += 1
            continue
        diffs = []
        if not flags["on_board"] and boards is not None:
            diffs.append({"flag": "on_board", "symbol": "no", "footprint": "a footprint with this reference is on the board"})
        for flag, (attr, when_present) in _ATTR.items():
            if flags["on_board"] and flags[flag] != ((attr in attrs) == when_present):
                diffs.append({"flag": flag, "symbol": "yes" if flags[flag] else "no", "footprint": f"attribute {attr} {'present' if attr in attrs else 'absent'}"})
        if diffs:
            rows.append({**base, "status": "differs", "differences": diffs})
            mismatches += 1
        else:
            consistent += 1
    gaps = [r for r in rows if r["status"] != "differs"]
    if not rows and not consistent:
        status = "nothing_checked"
    elif gaps:
        status = "incomplete"
    else:
        status = "differences" if mismatches else "none_found"
    if project.not_read:
        status = "incomplete"
    return {
        **project.keys(),
        **({"reason": project.unread_reason} if project.not_read else {}),
        "status": status,
        "measurement_only": True,
        "source": "board" if boards is not None else "library",
        "source_file": pcb.name if boards is not None else None,
        "checked": mismatches + consistent,
        "different_count": mismatches,
        "unresolved_or_incomplete_count": len(gaps),
        "consistent_count": consistent,
        "symbols": sorted(rows, key=lambda r: (r["status"] != "differs", r["reference"])),
        "note": "a comparison of symbol flags with footprint attributes (in_bom with exclude_from_bom, dnp with dnp, on_board no with a footprint "
        "on the board), not a verdict. Symbols are matched to footprints by reference, KiCad's parity check by footprint path. "
        "Fix the symbol side with set_symbol_flags, or update the board from the schematic. "
        "incomplete, unresolved and no_footprint rows are never 'no difference'; nothing_checked means no symbol was compared.",
    }
