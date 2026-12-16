"""Put each ERC finding on the sheet that holds its item (issue 460, item 17).

``kicad-cli sch erc`` files a finding under the sheet path its marker names. Several checks name none
(KiCad 10.0 ``eeschema/erc/erc.cpp``: ``TestLibSymbolIssues`` for ``lib_symbol_issues`` and
``lib_symbol_mismatch``, ``TestFootprintLinkIssues``, ``TestFootprintFilters``, ``TestSimModelIssues``,
``TestMultiunitFootprints`` for ``different_unit_footprint``, the off-grid and netclass checks, and the
label findings of the connection graph), and ``erc_report.cpp`` then files every such finding under the
FIRST sheet of the hierarchy, the root. Measured with kicad-cli 10.0.9 (the project's earlier
measurements used 10.0.7): a symbol that sits on a sub-sheet is reported with ``sheet: "/"``.

This module is the read-only correction. For each finding it takes the uuid of the first (main) item,
finds which sheet FILE of the sheet tree holds a node with that uuid (the project's own sheet-tree
reader, the raw ``(uuid ...)`` nodes; no position or geometry is read), and compares that file's uses
with the sheet the report named:

* the reported sheet is a use of that file: nothing to say (``None``);
* the file is used once: ``remapped``, the finding belongs to that use;
* the file is used more than once and the report named none of the uses: ``ambiguous``, the file is
  known and the candidate uses are listed, no use is picked (one finding is reported per screen, not per
  use, so the report does not say which);
* no sheet file of the tree holds the uuid, or the first item has none: ``unresolved``, kicad-cli's sheet
  stays and the finding says so.

Nothing here writes a file or runs a program.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from boardproof import sheet_tree

STATUSES = ("remapped", "ambiguous", "unresolved")


def _uuid_files(tree: sheet_tree.SheetTree) -> dict[str, set[Path]]:
    """Every ``(uuid ...)`` value of every sheet file of the tree, with the files that hold it. The embedded
    ``lib_symbols`` are skipped (their nodes are not schematic items)."""
    index: dict[str, set[Path]] = {}
    for file in tree.files:
        root = tree.parsed.get(Path(file).resolve())
        if root is None:
            continue
        for child in root.children:
            if child.name == "lib_symbols":
                continue
            nodes = [child, *child.find_all("uuid")] if child.name == "uuid" else child.find_all("uuid")
            for node in nodes:
                value = node.get_string(0)
                if value:
                    index.setdefault(value, set()).add(Path(file).resolve())
    return index


def resolve(tree: sheet_tree.SheetTree, raw: Any) -> dict[str, Any]:
    """Resolution of every finding of the raw ERC document ``raw`` (the JSON of ``kicad-cli sch erc``).

    Returns ``{"status", "reason", "entries", "counts"}``. ``status`` is ``ok``, ``not_needed`` (the tree has
    one sheet use, so nothing can be on another sheet) or ``unavailable`` (``reason`` says why; every entry is
    None). ``entries`` is a list of ``(sheet_index, finding_index, resolution)`` in report order, where a
    resolution is None (fine) or ``{"status", "reported", "reported_uuid_path", "file", "sheet",
    "uuid_path", "candidates", "note"}``: ``file`` is the resolved ``Path`` of the sheet file when one file
    holds the item, ``sheet`` and ``uuid_path`` the corrected use for ``remapped``, ``candidates`` the
    human-readable paths of the uses of an ``ambiguous`` file."""
    out: dict[str, Any] = {"status": "ok", "reason": "", "entries": [], "counts": {s: 0 for s in STATUSES}}
    sheets = raw.get("sheets") if isinstance(raw, dict) else None
    if not isinstance(sheets, list):
        return {**out, "status": "unavailable", "reason": "the raw ERC report could not be read"}
    if len(tree.uses) <= 1:
        return {**out, "status": "not_needed"}
    path_of: dict[str, str] = {}
    for entry in sheets:
        if not isinstance(entry, dict) or not entry.get("uuid_path"):
            return {**out, "status": "unavailable", "reason": "a sheet entry of the raw ERC report has no uuid_path"}
        path_of[str(entry["uuid_path"])] = str(entry.get("path", ""))
    uses_of: dict[Path, list[str]] = {}
    for file, uuid_path in tree.uses:
        uses_of.setdefault(Path(file).resolve(), []).append(uuid_path)
    index = _uuid_files(tree)
    for si, entry in enumerate(sheets):
        reported_up = str(entry["uuid_path"])
        reported = str(entry.get("path", ""))
        for fi, finding in enumerate(entry.get("violations", []) or []):
            out["entries"].append((si, fi, _resolve_one(finding, reported, reported_up, index, uses_of, path_of, tree)))
    for _si, _fi, r in out["entries"]:
        if r is not None:
            out["counts"][r["status"]] += 1
    return out


def _resolve_one(
    finding: Any, reported: str, reported_up: str, index: dict[str, set[Path]],
    uses_of: dict[Path, list[str]], path_of: dict[str, str], tree: sheet_tree.SheetTree,
) -> dict[str, Any] | None:
    base = {"reported": reported, "reported_uuid_path": reported_up, "file": None, "sheet": reported,
            "uuid_path": reported_up, "candidates": []}
    items = finding.get("items") if isinstance(finding, dict) else None
    first = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
    uuid = str(first.get("uuid") or "")
    if not uuid:
        return {**base, "status": "unresolved", "note": "the finding names no item uuid, so the sheet kicad-cli reported cannot be checked"}
    files = index.get(uuid, set())
    if not files:
        return {**base, "status": "unresolved",
                "note": f"item uuid {uuid} is in no sheet file of the sheet tree, so the sheet kicad-cli reported cannot be checked"}
    all_uses = sorted({u for f in files for u in uses_of.get(f, [])})
    if not all_uses:
        return {**base, "status": "unresolved",
                "note": f"item uuid {uuid} is in a sheet file with no use in the sheet tree, so the sheet kicad-cli reported cannot be checked"}
    if reported_up in all_uses:
        return None
    file = next(iter(files)) if len(files) == 1 else None
    name = tree.rel(file) if file is not None else ", ".join(sorted(tree.rel(f) for f in files))
    if len(all_uses) == 1 and all_uses[0] in path_of:
        target = all_uses[0]
        return {**base, "status": "remapped", "file": file, "sheet": path_of[target], "uuid_path": target,
                "note": f"kicad-cli filed this finding under sheet {reported or '/'}, but its item is in {name}, used once, at {path_of[target]}"}
    candidates = sorted(path_of.get(u, u) for u in all_uses)
    return {**base, "status": "ambiguous", "file": file, "candidates": candidates,
            "note": (f"kicad-cli filed this finding under sheet {reported or '/'}, but its item is in {name}, "
                     f"which is used {len(all_uses)} times ({', '.join(candidates)}); the report does not say which use")}


def annotate(violations: list[dict[str, Any]], resolution: dict[str, Any]) -> None:
    """Apply ``resolution`` to the flat violation list (same order as the raw report). ``remapped`` rewrites
    ``sheet`` and keeps kicad-cli's value in ``sheet_reported``; ``ambiguous`` and ``unresolved`` leave ``sheet``
    as reported. Every one of the three adds ``sheet_status`` and ``sheet_note``."""
    for index, (_si, _fi, r) in enumerate(resolution["entries"]):
        if r is None:
            continue
        v = violations[index]
        v["sheet_status"] = r["status"]
        v["sheet_note"] = r["note"]
        if r["status"] == "remapped":
            v["sheet_reported"] = r["reported"]
            v["sheet"] = r["sheet"]
        if r["status"] == "ambiguous":
            v["sheet_candidates"] = list(r["candidates"])


def summary(resolution: dict[str, Any]) -> dict[str, Any]:
    """The tool-level statement of what the check did."""
    out: dict[str, Any] = {"status": resolution["status"], **resolution["counts"]}
    if resolution["reason"]:
        out["reason"] = resolution["reason"]
    return out
