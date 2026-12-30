"""The list of sheet names in the project file, kept in step with ``rename_sheet`` (GitHub issue 701).

KiCad (source at tag 10.0.7) keeps ``"sheets": [[uuid, name], ...]`` in the ``.kicad_pro``: ``PROJECT_FILE`` (``common/project/project_file.cpp``)
reads and writes it, and the schematic editor builds it anew from the hierarchy, one entry per sheet path, at every save of the schematic
(``SCH_EDIT_FRAME::saveProject``, ``eeschema/files-io.cpp``). kicad-cli does not write it. Only the names of the renamed sheets are
set here; every other entry and every other setting stays as it is, also where the list is out of date for another reason.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from boardproof import sheet_authoring, sheet_editing as se, sheet_tree, write_layer

KICAD_WRITES_IT = "KiCad writes the list anew when it next saves the schematic"


@dataclass
class Change:
    """``report`` goes into the result; ``data`` is the project file to write, None when it is not written."""

    pro: Path
    report: dict[str, Any]
    raw: bytes = b""
    data: dict | None = None


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a key stands twice in one object")
    return out


def _shared(tree: sheet_tree.SheetTree, parent: Path, uuids: set[str]) -> set[str]:
    """Those of ``uuids`` that a sheet symbol in another file of the project has too (a copied sheet file): the list cannot tell them apart."""
    files = {f.resolve() for f in tree.files} - {parent}
    return uuids & {se._uuid(s).lower() for f in files for s in se._kids(sheet_tree.parsed_sheet(tree, f), "sheet")}


def _of_other_roots(tree: sheet_tree.SheetTree, parent: Path) -> tuple[list[str], list[str]]:
    """The project files around ``parent`` whose root is another one than ``tree``'s: those that hold the sheet, and those that may
    (their sheet tree does not read whole)."""
    own = tree.root.resolve()
    found = sheet_authoring.discover_projects(parent)
    return ([root.with_suffix(".kicad_pro").name for root, _t in found["contains"] if root.resolve() != own],
            [Path(text.split(".kicad_sch: ")[0]).name + ".kicad_pro" for text in found["unreadable"] if not text.startswith(f"{own}: ")])


def plan(tree: sheet_tree.SheetTree, parent: Path, names: dict[str, str]) -> Change:
    """What the project file needs when the sheet symbols ``names`` (uuid -> new name) of ``parent`` have these names. The names a sheet
    already had belong in ``names`` too: the list may still hold an older one. Writes nothing."""
    pro = tree.root.resolve().with_suffix(".kicad_pro")
    if (named := tree.named(pro)).suffix == ".kicad_pro":  # a linked root names its sheet here, which is no list to read
        pro = named
    names = {uid.lower(): name for uid, name in names.items()}

    def left(why: str) -> Change:
        return Change(pro, {"file": pro.name, "sheet_list": "not_updated", "reason": f"{why}; {KICAD_WRITES_IT}"})

    holding, unread = _of_other_roots(tree, parent)
    if not pro.is_file():
        if others := [*holding, *unread]:
            return Change(pro, {"file": None, "sheet_list": "not_updated", "reason": f"{tree.root.name} was read as the root sheet and has no project file, but {', '.join(others[:5])} "
                                f"{'holds' if holding else 'may hold'} this sheet under another root sheet; {KICAD_WRITES_IT}"})
        return Change(pro, {"file": None, "sheet_list": "no_project_file"})
    try:
        raw = pro.read_bytes()
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
        json.dumps(data, allow_nan=False)
        listed = data.get("sheets")
        if listed is not None and not (isinstance(listed, list) and all(isinstance(e, list) and len(e) == 2 and all(isinstance(t, str) for t in e) for e in listed)):
            raise ValueError("the sheet list does not hold pairs of a uuid and a name")
    except (OSError, ValueError, AttributeError) as exc:
        return left(f"the project file is not as KiCad writes it ({exc})")
    present = {e[0].lower() for e in listed or []}
    if shared := _shared(tree, parent, names.keys() & present):
        return left(f"another sheet file has a sheet symbol with the same uuid ({', '.join(sorted(shared)[:5])}), and the list tells sheets apart by uuid only")
    changed = 0
    for entry in listed or []:
        new = names.get(entry[0].lower())
        if new is not None and entry[1] != new:
            entry[1] = new
            changed += 1
    missing = sorted(names.keys() - present)
    report: dict[str, Any] = {"file": pro.name, "sheet_list": "updated" if changed else "not_updated", "entries": changed}
    if missing:
        report["reason"] = f"{len(missing)} sheet(s) of this call are not in the list; {KICAD_WRITES_IT}"
    elif not changed:
        report["sheet_list"] = "already_current"
    if holding or unread:
        report["other_project_files"] = [*holding, *unread]  # they hold the sheet too, or may; their lists are not changed
    return Change(pro, report, raw, data if changed else None)


def save_names(change: Change) -> None:
    """Write the planned project file; refuses (``write_not_verified``) when it is no longer the file that was read.
    A symbolic link is refused by the write layer (``linked_file``, issue 811)."""

    def unchanged(_temp: Path) -> None:
        if change.pro.read_bytes() != change.raw:
            raise write_layer.WriteLayerError("write_not_verified", f"check project_file_unchanged: {change.pro.name} was changed by another program meanwhile")

    write_layer.save_project(change.data, change.pro, verify=unchanged)
