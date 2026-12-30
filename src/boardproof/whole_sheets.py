"""Are all sheets a project names there and readable? (issue 821)

kicad-cli 10.0.9 leaves out a sheet it cannot find or load and exits 0: ERC then reports no finding of it and the
netlist, BOM and pictures lack its parts. ``kicad_cli`` asks this question before every ``sch erc`` and
``sch export``, so no caller reads kicad-cli's messages for it.

The answer is the existing sheet tree's: ``sheet_tree.copy_as_kicad_reads`` walks it, refuses a file name KiCad may
read as another and load-checks each sheet below the root. Added here: a sheet symbol without a file counts, and so do
the further top-level sheets ``.kicad_pro`` names, which kicad-cli loads too (measured) and no tree reaches.
Whatever cannot be decided is a problem.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import sheet_tree, write_layer


# sha256 of a sheet file's bytes -> what this question reads of it (its uuid and sheet nodes, copied), so that a scratch
# copy of a sheet already read is not parsed again. The same bytes read the same.
_KNOWN: dict[str, Any] = {}
_KNOWN_MAX = 512


def _digest(file: Path) -> str | None:
    try:
        return hashlib.sha256(Path(file).read_bytes()).hexdigest()
    except OSError:
        return None


def remember(file: Path, parsed: Any) -> None:
    """``parsed`` is what the file at ``file`` holds, byte for byte: a later question about these bytes reads this."""
    digest = _digest(file)
    if digest is None:
        return
    if len(_KNOWN) >= _KNOWN_MAX:
        _KNOWN.clear()
    kept = [copy.deepcopy(c) for c in parsed.children if not c.is_atom and c.name in ("uuid", "sheet")]
    _KNOWN[digest] = SExp.list("kicad_sch", *kept)


class _Reads(dict):
    """The memo of one walk of the question: it takes what the caller has parsed, gives the caller what it parses itself,
    and answers from ``_KNOWN`` (a reduced node, which stays here and never reaches the caller)."""

    def __init__(self, caller: dict[Path, Any] | None) -> None:
        super().__init__(caller or {})
        self.caller = caller

    def __contains__(self, key: object) -> bool:
        if super().__contains__(key):
            return True
        digest = _digest(key) if _KNOWN and isinstance(key, Path) else None
        if digest not in _KNOWN:
            return False
        super().__setitem__(key, _KNOWN[digest])
        return True

    def __setitem__(self, key: Path, value: Any) -> None:
        super().__setitem__(key, value)
        if self.caller is not None:
            self.caller[key] = value


def problem(sheet: str | Path, *, without_file_is_whole: bool = False, parsed: dict[Path, Any] | None = None) -> str | None:
    """Why kicad-cli would not read the whole project from ``sheet``, or None. ``without_file_is_whole`` accepts a
    sheet symbol whose file does not exist or is not named: for a caller that reports those sheets itself. ``parsed``
    is the caller's memo of the sheets this call has read (resolved path -> parsed): they are not read again."""
    sheet = Path(sheet)
    try:
        found = _below(sheet, without_file_is_whole, parsed)
        if found:
            return found
        for top in further_top_sheets(sheet):
            found = _below(top, without_file_is_whole, parsed)
            if found is None:  # the tree load-checks the sheets below a root, and this one is no root of the export
                # ``sch upgrade`` takes only a .kicad_sch file; kicad-cli reads a top-level sheet of any name
                shown = top if top.suffix == ".kicad_sch" else top.with_name(top.name + ".kicad_sch")
                write_layer.parse_check(top, "sch", target=shown, sub_sheets=False)
            else:
                return f"top-level sheet {top.name}: {found}"
    except ValueError as exc:  # a project file that does not say: its own words
        return str(exc)
    except Exception as exc:  # noqa: BLE001 - what cannot be checked is not proven
        return f"the sheets could not be checked ({type(exc).__name__}: {exc})"
    return None


def _below(sheet: Path, without_file_is_whole: bool, parsed: dict[Path, Any] | None) -> str | None:
    with tempfile.TemporaryDirectory(prefix="boardproof-whole-") as tmp:
        try:
            _copy, tree = sheet_tree.copy_as_kicad_reads(sheet, Path(tmp), None, _Reads(parsed))
        except sheet_tree.SheetsNotWhole as exc:
            return str(exc)
    # What is left of the tree's problems after that call is only the sheets without a file.
    return None if without_file_is_whole or not tree.problems else "; ".join(tree.problems)


def further_top_sheets(sheet: Path) -> list[Path]:
    """The top-level sheets other than ``sheet`` that its project file names. Raises ``ValueError`` when it is not known
    what KiCad reads: the project file cannot be read, a name has a folder or is one KiCad may rewrite, or the sheet is
    a link or not a file."""
    project = sheet.with_suffix(".kicad_pro")
    if not project.is_file():  # none, or a path kicad-cli can read no project file from: it loads no further sheet
        return []
    try:
        tops = (json.loads(project.read_bytes()).get("schematic") or {}).get("top_level_sheets") or []
        names = [str(entry["filename"]) for entry in tops]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"{project.name} cannot be read as a project file, so its top-level sheets are not known") from exc
    if odd := [n for n in names if not sheet_tree._read_as_written(n)]:  # noqa: SLF001 - the tree's own rule
        raise ValueError(f"{project.name} names a top-level sheet KiCad may read as another file: {odd[0]!r}")
    # Measured: for a name with a folder in it, kicad-cli reads the file of that base name in the project folder.
    if in_folder := [n for n in names if "/" in n or "\\" in n]:
        raise ValueError(f"{project.name} names the top-level sheet {in_folder[0]!r} with a folder, and KiCad may read another file "
                         "for it: only a plain file name in the project folder is accepted")
    own = os.path.abspath(sheet)
    paths = [os.path.normpath(os.path.join(os.path.dirname(own), name)) for name in names]
    further = [Path(p) for p in dict.fromkeys(paths) if p != own]
    if other := [p for p in further if os.path.lexists(p) and (os.path.islink(p) or not os.path.isfile(p))]:
        raise ValueError(f"{project.name} names the top-level sheet {other[0].name}, which is a link or not a file, so it is not "
                         "known what KiCad reads for it")
    return further
