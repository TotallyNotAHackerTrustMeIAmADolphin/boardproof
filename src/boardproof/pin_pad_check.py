"""check_symbol_pins_vs_pads: every placed symbol's pin numbers against its board footprint's copper pads
(issue 460 item 13, part 1). Read-only.

A copper pad whose number no pin of the symbol carries gets no net (KiCad maps pins to pads by number), so a
MOSFET symbol with pins 1-5 on an 8-pad package leaves pads 6, 7, 8 and the exposed pad floating. Pins come
from the schematic's cached ``lib_symbols`` (every ``(pin ... (number ..))`` of the symbol, all units), pads
from the raw ``(pad "<number>" <type> ...)`` tokens of the board footprint with the same reference. Skipped:
``np_thru_hole`` pads and pads with no copper layer. Same-number pads are one connection, so a repeated
number counts as mapped when one is. A symbol whose lib symbol is missing, whose reference is not on the
board, whose reference is on the board twice or on two lib symbols in the schematic, or a project with no
part checked is listed under ``incomplete``, never as clean.
"""

from __future__ import annotations

from typing import Any

from boardproof import field_check, raw_geometry, sheet_editing, sheet_tree, whole_sheets, write_layer


def _pins(lib_symbol: Any) -> set[str]:
    out: set[str] = set()
    stack = [lib_symbol]
    while stack:
        node = stack.pop()
        for child in node.children:
            if child.is_atom:
                continue
            if child.name == "pin":
                out.update(sheet_tree._atom(n, 0) for n in child.find_children("number"))
            else:
                stack.append(child)
    out.discard("")
    return out


def _is_copper(pad: Any) -> bool:
    if len(pad.children) > 1 and pad.children[1].is_atom and str(pad.children[1].value) == "np_thru_hole":
        return False
    return raw_geometry.is_on_copper(pad)


def compare(parts: list[tuple[str, Any]], board: Any) -> dict:
    """``parts``: (reference, lib symbol node or None) per placed symbol with a footprint; ``board``: a parsed
    ``kicad_pcb`` root."""
    footprints: dict[str, list[Any]] = {}
    for fp in board.find_children("footprint"):
        footprints.setdefault(raw_geometry.reference_of(fp), []).append(fp)
    found: list[dict] = []
    incomplete: list[dict] = []
    checked = 0
    by_ref: dict[str, dict[str | None, Any]] = {}
    for ref, lib_symbol in parts:  # units of one part share a lib symbol name; two names on one reference are not guessed
        by_ref.setdefault(ref, {})[None if lib_symbol is None else lib_symbol.get_string(0)] = lib_symbol
    for ref, symbols in sorted(by_ref.items()):
        lib_symbol = next(iter(symbols.values()))
        on_board = footprints.get(ref, [])
        reason = ("duplicate_reference_in_schematic" if len(symbols) > 1 else "lib_symbol_not_found" if lib_symbol is None else "footprint_not_on_board" if not on_board
                  else "duplicate_reference_on_board" if len(on_board) > 1 else None)
        if reason:
            incomplete.append({"ref": ref, "reason": reason})
            continue
        checked += 1
        fp = on_board[0]
        pads = {sheet_tree._atom(p, 0) for p in fp.find_children("pad") if _is_copper(p)}
        pins = _pins(lib_symbol)
        unmapped, missing = sorted(pads - pins, key=_order), sorted(pins - pads, key=_order)
        if unmapped or missing:
            found.append({"ref": ref, "footprint": sheet_tree._atom(fp, 0), "unmapped_pads": unmapped, "pins_without_pad": missing})
    if not checked and not incomplete:
        incomplete.append({"ref": "", "reason": "no_parts_checked"})
    status = "incomplete" if incomplete else "findings" if found else "none_found"
    return {"status": status, "parts": found, "incomplete": incomplete,
            "summary": {"parts_checked": checked, "parts_with_findings": len(found), "parts_incomplete": len(incomplete),
                        "unmapped_pads": sum(len(f["unmapped_pads"]) for f in found),
                        "pins_without_pad": sum(len(f["pins_without_pad"]) for f in found)}}


def _order(number: str) -> tuple[int, str]:
    return (int(number), "") if number.isdigit() else (10**9, number)


def check(sch_path: str, pcb_path: str) -> dict:
    """The whole project: every placed symbol (root sheet ``sch_path`` and its sub-sheets) with a footprint and
    on_board, against the board ``pcb_path``. Writes nothing."""
    try:
        tree = sheet_tree.walk(sch_path)
        if not tree.files:
            return {"status": "error", "reason": f"schematic not readable: {list(tree.problems)}"}
        board = write_layer.load(pcb_path)
        if board.name != "kicad_pcb":
            return {"status": "error", "reason": f"not a kicad_pcb: {pcb_path}"}
        project = whole_sheets.read_project(tree)
        tree = project.tree
        parts: list[tuple[str, Any]] = []
        for _rel, rows in field_check._walk(tree):
            for sym in rows:
                props = field_check._props(sym.node)
                if not props.get("Footprint") or any(sheet_tree._atom(n, 0) == "no" for n in sym.node.find_children("on_board")):
                    continue
                lib_symbol = sheet_editing._lib_symbol(sym.parsed, sym.node)
                parts += [(ref, lib_symbol) for ref in sym.refs if not ref.startswith("#")]
    except Exception as exc:  # an unreadable input is an error, never a clean result
        return {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}
    out = compare(parts, board)
    if tree.problems:
        out["status"] = "incomplete"
    if project.not_read:
        out.update(status="incomplete", reason=project.unread_reason)
    return {**out, **tree.report(), **project.keys()}
