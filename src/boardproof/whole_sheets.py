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

import dataclasses
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, NamedTuple

from boardproof import sheet_tree, write_layer


class _Reads(dict):
    """The memo of one walk of the question: it takes what the caller has parsed, gives the caller what it parses itself,
    and answers from ``sheet_tree.read_of`` (a reduced node, which stays here and never reaches the caller)."""

    def __init__(self, caller: dict[Path, Any] | None) -> None:
        super().__init__(caller or {})
        self.caller = caller

    def __contains__(self, key: object) -> bool:
        if super().__contains__(key):
            return True
        known = sheet_tree.read_of(key) if isinstance(key, Path) else None
        if known is None:
            return False
        super().__setitem__(key, known)
        return True

    def __setitem__(self, key: Path, value: Any) -> None:
        super().__setitem__(key, value)
        if self.caller is not None:
            self.caller[key] = value


class NoAnswer(str):
    """The reason of ``problem`` when KiCad gave no answer: that says nothing about a sheet (issue 829)."""


class BadList(str):
    """The reason of ``problem`` when the list of the project file is at fault (``ListedTwice``) and no sheet."""


def _cannot_load(exc: BaseException | None) -> bool:
    """KiCad's own answer that it cannot load a file, which is the one failure of the check that is about a sheet."""
    return getattr(exc, "code", "") == "parse_check_failed" and not isinstance(exc.__cause__, subprocess.TimeoutExpired)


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
                return found if isinstance(found, NoAnswer) else f"top-level sheet {top.name}: {found}"
    except ValueError as exc:  # a project file that does not say: its own words
        return BadList(exc) if isinstance(exc, ListedTwice) else str(exc)
    except Exception as exc:  # noqa: BLE001 - what cannot be checked is not proven
        reason = f"the sheets could not be checked ({type(exc).__name__}: {exc})"
        return reason if _cannot_load(exc) else NoAnswer(reason)
    return None


def _below(sheet: Path, without_file_is_whole: bool, parsed: dict[Path, Any] | None) -> str | None:
    with tempfile.TemporaryDirectory(prefix="boardproof-whole-") as tmp:
        try:
            _copy, tree = sheet_tree.copy_as_kicad_reads(sheet, Path(tmp), None, _Reads(parsed))
        except sheet_tree.SheetsNotWhole as exc:  # the tree's own finding (no cause), or a load check that failed
            cause = exc.__cause__
            return str(exc) if cause is None or _cannot_load(cause) else NoAnswer(str(cause))
    # What is left of the tree's problems after that call is only the sheets without a file.
    return None if without_file_is_whole or not tree.problems else "; ".join(tree.problems)


class Project(NamedTuple):
    """What a reader of a whole project reads (issue 837). ``tree``: the root's sheet tree joined with those of the further
    top-level sheets (files and sheet uses of all of them; ``tree`` itself where there are none). ``read``: the names of
    the further top-level sheets in it. ``not_read``: "name: why" of each one that is not, which a reader has to name."""

    tree: sheet_tree.SheetTree
    read: tuple[str, ...] = ()
    not_read: tuple[str, ...] = ()

    @property
    def unread_reason(self) -> str:
        return "top-level sheet(s) of the project not read: " + "; ".join(self.not_read) if self.not_read else ""

    def keys(self) -> dict[str, list[str]]:
        """The keys an answer gets; none for a project with one root."""
        found = {"top_level_sheets_read": list(self.read), "top_level_sheets_not_read": list(self.not_read)}
        return {key: value for key, value in found.items() if value}


def read_project(tree: sheet_tree.SheetTree) -> Project:
    """THE question of every tool that walks a project from its root: which further top-level sheets does the project file
    name, and what do they hold. ``tree`` is the root's walk. Whatever cannot be read whole is in ``not_read``."""
    try:
        tops = further_top_sheets(tree.root)
    except ValueError as exc:
        return Project(tree, not_read=(str(exc),))
    if tops and (why := _list_not_proven(tree)):  # how KiCad reads such a list is not proven: nothing of it is read
        return Project(tree, not_read=tuple(f"{name}: {why}" for name in dict.fromkeys([*(top.name for top in tops), *why.about])))
    read: list[Path] = []
    trees: list[sheet_tree.SheetTree] = []
    not_read: list[str] = []
    for top in tops:
        try:
            if not top.is_file():
                raise ValueError("there is no such file")
            if top.parent.resolve() != tree.project_dir:
                raise ValueError("it does not lie in the folder of the root sheet's file")
            other = sheet_tree.walk(top, dict(tree.parsed))
            if other.problems:
                raise ValueError("; ".join(other.problems))
            if sheet_tree.parsed_sheet(other, other.files[0]).find_children("symbol_instances"):
                raise ValueError("it holds a KiCad 6 symbol_instances table, which is read for the root only")
        except Exception as exc:  # noqa: BLE001 - whatever could not be read is named
            not_read.append(f"{top.name}: {exc}")
            continue
        read.append(top)
        trees.append(other)
    if trees:
        every = [tree, *trees]
        files = tuple(dict.fromkeys(f for one in every for f in one.files))
        reached = {tree.rel(f) for f in files}
        tree = dataclasses.replace(
            tree, files=files,
            legacy_files=tuple(dict.fromkeys(f for one in every for f in one.legacy_files)),
            uses=tuple(dict.fromkeys(u for one in every for u in one.uses)),
            unreferenced=tuple(name for name in tree.unreferenced if name not in reached),
            parsed={key: node for one in reversed(every) for key, node in one.parsed.items()},
            links={key: link for one in reversed(every) for key, link in one.links.items()},
            names={key: names for one in reversed(every) for key, names in one.names.items()},
            unfollowed=tuple(dict.fromkeys(p for one in every for p in one.unfollowed)))
    return Project(tree, tuple(top.name for top in read), tuple(not_read))


class _Unproven(str):
    """Why the list is not in the proven form. ``about``: a file to name beside the further sheets (the root, where its own
    entry is wrong)."""

    about: tuple[str, ...] = ()


_NIL = "00000000-0000-0000-0000-000000000000"  # KiCad's own for the first sheet of a project it migrates: the sheet's uuid stays


def _list_not_proven(tree: sheet_tree.SheetTree) -> _Unproven | None:
    """The one form of ``top_level_sheets`` whose further sheets are read (issue 837): it names the root's file and each
    further file, each exactly once, and each entry's uuid is that sheet's own or all zero. KiCad reads the root alone when
    the list does not name it, and takes the instance paths of a sheet from its entry's uuid. Asked only where
    ``further_top_sheets`` found one, so the project file reads."""
    entries = json.loads(tree.root.with_suffix(".kicad_pro").read_bytes())["schematic"]["top_level_sheets"]
    names = [str(entry["filename"]) for entry in entries]
    if tree.root.name not in names:
        return _Unproven(f"the project file does not name {tree.root.name} among its top-level sheets, so KiCad reads that sheet alone")
    if twice := [name for name in names if names.count(name) > 1]:
        return _Unproven(f"the project file names {twice[0]} more than once")
    for entry in entries:
        path = tree.root.with_name(str(entry["filename"]))
        stated = str(entry.get("uuid")).lower()
        if stated == _NIL or not path.is_file():  # a missing file is named on its own
            continue
        try:
            own = sheet_tree._uuid(sheet_tree.parsed_sheet(tree, path.resolve()) if path.resolve() in tree.parsed else write_layer.load(path))  # noqa: SLF001
        except Exception:  # noqa: BLE001 - a sheet that does not read is named on its own
            continue
        if not own or stated != own.lower():
            why = _Unproven(f"the project file names {path.name} under a uuid other than the sheet's own, so KiCad may read other references for it")
            why.about = (tree.root.name,) if path.name == tree.root.name else ()
            return why
    return None


class ListedTwice(ValueError):
    """``further_top_sheets``: the list of the project file names the sheet itself twice. No sheet is at fault."""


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
    if not further and paths.count(own) > 1:  # measured, kicad-cli 10.0.9 (issue 843)
        raise ListedTwice(f"{project.name} names {sheet.name} more than once among its top-level sheets, and kicad-cli then lists "
                         "its parts twice")
    if other := [p for p in further if os.path.lexists(p) and (os.path.islink(p) or not os.path.isfile(p))]:
        raise ValueError(f"{project.name} names the top-level sheet {other[0].name}, which is a link or not a file, so it is not "
                         "known what KiCad reads for it")
    return further


class Holders(NamedTuple):
    """Which projects hold a sheet below a further top-level sheet (issue 844). ``held``: (project file, top-level
    sheet). ``unknown``: why it is not known for a project of the sheet itself. ``notes``: the same for a project file
    further up whose tree does not hold the sheet, which says nothing about it."""

    held: tuple[tuple[Path, Path], ...] = ()
    unknown: tuple[tuple[Path, str], ...] = ()
    notes: tuple[str, ...] = ()


MAX_FOLDERS_UP = 12


def further_holders(sheet: str | Path, walked: dict[Path, Any] | None = None) -> Holders:
    """THE question of every tool that writes (issue 844): is ``sheet`` below a top-level sheet other than a project's
    own, so that a call given it does not see the whole project? Every project file in its folder and up to
    ``MAX_FOLDERS_UP`` above is asked. One that lists fewer than two sheets has one top-level sheet and is not walked.
    ``walked``: this call's memo (top-level sheet -> its tree)."""
    given = Path(os.path.abspath(sheet))
    here = given.resolve()
    folders = dict.fromkeys(f for start in (given.parent, here.parent) for f in (start, *list(start.parents)[:MAX_FOLDERS_UP]))
    memo = {} if walked is None else walked
    held: list[tuple[Path, Path]] = []
    unknown: list[tuple[Path, str]] = []
    notes: list[str] = []
    for folder in folders:
        for project in sorted(folder.glob("*.kicad_pro")):
            why = _ask_project(project, here, memo, held)
            if why is None:
                continue
            if project.parent.resolve() == here.parent or _holds(project.with_suffix(".kicad_sch"), here, memo):
                unknown.append((project, why))
            else:
                notes.append(f"{project}: {why}")
    return Holders(tuple(held), tuple(unknown), tuple(notes))


def _walked(top: Path, memo: dict[Path, Any]) -> sheet_tree.SheetTree:
    if top not in memo:
        memo[top] = sheet_tree.walk(top)
    return memo[top]


def _holds(top: Path, here: Path, memo: dict[Path, Any]) -> bool:
    try:
        return top.is_file() and here in {f.resolve() for f in _walked(top, memo).files}
    except Exception:  # noqa: BLE001 - a tree that does not read holds nothing that is shown
        return False


def _ask_project(project: Path, here: Path, memo: dict[Path, Any], held: list[tuple[Path, Path]]) -> str | None:
    """Add to ``held`` the further top-level sheets of ``project`` that hold ``here``; why it is not known, or None."""
    root = project.with_suffix(".kicad_sch")
    try:
        data = project.read_bytes()
        if not data.strip():  # an empty file lists nothing
            return None
        listed = (json.loads(data).get("schematic") or {}).get("top_level_sheets") or []
        if len({str(entry["filename"]) for entry in listed}) < 2:
            return None
        tops = further_top_sheets(root)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"it cannot be read as a list of top-level sheets ({exc})"
    why = None
    for top in tops:
        try:
            if not os.path.lexists(top):  # holds nothing
                continue
            if top.resolve() == here:
                held.append((project, top))
                continue
            tree = _walked(top, memo)
            if here in {f.resolve() for f in tree.files}:
                held.append((project, top))
            elif unread := [p for p in tree.problems if p not in {f[0] for f in tree.fileless}]:
                why = f"its top-level sheet {top.name} is not read whole: " + "; ".join(unread)
        except Exception as exc:  # noqa: BLE001 - what cannot be checked is not proven
            why = f"its top-level sheet {top.name} could not be read ({type(exc).__name__}: {exc})"
    return why


def beyond_root(root: Path, walked: sheet_tree.SheetTree | None = None) -> tuple[list[dict], str]:
    """The placed symbols that only the further top-level sheets of ``root``'s project hold, and why they are not known
    ("" when they are). A writer that gives or accepts a reference must not take the root's tree for the project
    (issue 844). A project with one top-level sheet: nothing, and nothing is walked."""
    try:
        if not further_top_sheets(root):
            return [], ""
    except ValueError as exc:
        return [], str(exc)
    tree = walked if walked is not None else sheet_tree.walk(root)
    project = read_project(tree)
    if project.not_read:
        return [], project.unread_reason
    own = {(r["path"], r["uuid"]) for r in sheet_tree.placed_instances(tree)}
    return [r for r in sheet_tree.placed_instances(project.tree) if (r["path"], r["uuid"]) not in own], ""
