"""Issue 844: a tool that writes is not run on a sheet that is not the whole project.

A project of KiCad 10 can have several top-level sheets. A sheet below a further one has no project file of its own and the
root's tree does not reach it, so a writer given it judged it alone: a number or a reference of the rest of the project
was given again, and a net renamed there kept its old name elsewhere. ``whole_sheets.further_holders`` is the question;
this module asks it in one place, for the schematic arguments of every tool that writes and of every proposal of a write.
Tools that only read are not touched.
"""

from __future__ import annotations

import functools
import inspect
from pathlib import Path
from typing import Any

from boardproof import read_guard, sheet_tree, whole_sheets

CODE = "further_top_level_sheet"
NOTES_KEY = "project_files_not_read"
# a tool with one of these can write sheets; ``schematic_path`` names what a board tool reads, and it writes no sheet
WRITTEN_SHEET_ARGS = ("sch_path", "parent_sch", "root_sch")
SHEET_ARGS = (*WRITTEN_SHEET_ARGS, "schematic_path")
# The lists below hold one entry per operation: ``propose_x`` and ``confirm_x`` are the entry ``x``, so a proposal and its
# confirm cannot be classed differently.
# These write no sheet but the one they are given (the shared pipeline of sheet_editing). Every other tool that can write
# sheets is asked about every sheet of the given sheet's project tree: a sheet shared with a further top-level sheet could
# be written through the root.
GIVEN_SHEET_ONLY = frozenset({
    "add_symbols", "add_wires", "add_junctions", "add_labels", "add_no_connects", "add_text", "connect_pins",
    "delete_symbols", "delete_wires", "delete_labels", "delete_junctions", "delete_no_connects", "delete_text",
    "move_symbols", "move_labels", "move_nets_to_pins", "move_sheet_symbols", "move_text", "mirror_items", "rotate_items",
    "set_property_positions", "set_text", "set_symbol_flags", "replace_symbols", "refresh_lib_symbols", "replicate_group",
    "move_region", "label_stubs",
})
# These read the whole project, the further top-level sheets too (issues 837, 840, 843), and write or refuse by what it
# holds. They are let through for a sheet of the very project they read.
READ_THE_WHOLE_PROJECT = frozenset({"set_properties", "rename_property", "assembly_variants", "orphan_footprint_removal"})
# Writes only the board, and reads a sheet for its title fields alone: not asked.
NOT_ASKED = frozenset({"board_title_block"})


def entry(name: str) -> str:
    """The entry of the lists for tool ``name``."""
    return name.removeprefix("propose_").removeprefix("confirm_")


def install(mcp: Any) -> None:
    """Wrap ``mcp.add_tool``: every writing tool and every proposal with a schematic argument asks first."""
    original = mcp.add_tool

    def add_tool(fn, *args, **kwargs):
        name = kwargs.get("name") or fn.__name__
        if _asks(name, kwargs.get("annotations"), inspect.signature(fn)):
            fn = _guarded(name, fn)
        return original(fn, *args, **kwargs)

    mcp.add_tool = add_tool


def _asks(name: str, annotations: Any, signature: inspect.Signature) -> bool:
    read_only = (annotations.get("readOnlyHint") if isinstance(annotations, dict)
                 else getattr(annotations, "read_only_hint", None) or getattr(annotations, "readOnlyHint", None))
    return entry(name) not in NOT_ASKED and (not read_only or name.startswith("propose_")) and any(a in signature.parameters for a in SHEET_ARGS)


def _guarded(name: str, fn):
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            arguments = dict(signature.bind_partial(*args, **kwargs).arguments)
        except TypeError:
            arguments = dict(kwargs)
        with read_guard.unrecorded():  # what is read to decide whether the tool runs is no read of the tool's (issue 880)
            refusal, notes = check(name, arguments, "schematic_path" in signature.parameters,
                                   any(a in signature.parameters for a in WRITTEN_SHEET_ARGS))
        if refusal is not None:
            return refusal
        result = fn(*args, **kwargs)
        return {**result, NOTES_KEY: notes} if notes and isinstance(result, dict) else result

    return wrapper


def _given(arguments: dict, takes_schematic_path: bool) -> list[Path]:
    paths = [Path(v) for a in SHEET_ARGS if isinstance(v := arguments.get(a), str) and v]
    pcb = arguments.get("pcb_path")
    if takes_schematic_path and not arguments.get("schematic_path") and isinstance(pcb, str) and pcb:
        paths.append(Path(pcb).with_suffix(".kicad_sch"))  # the default of those tools
    return [p for p in paths if p.is_file()]


def _project_root(name: str, arguments: dict) -> Path | None:
    """The root sheet whose project a tool of ``READ_THE_WHOLE_PROJECT`` reads for these arguments."""
    from boardproof import sheet_authoring

    pcb = arguments.get("pcb_path")
    if entry(name) == "orphan_footprint_removal":
        return Path(pcb).with_suffix(".kicad_sch") if isinstance(pcb, str) else None
    try:
        sheet, root = Path(arguments["sch_path"]), arguments.get("root_sch")
        found = sheet_authoring._find_root(sheet, root)  # noqa: SLF001 - not marked as read by a proposal here
        if name == "set_properties":
            # it looks across the further sheets only with root_sch, or where the root's own tree reaches the sheet
            reached = sheet.resolve() in {f.resolve() for f in sheet_tree.walk(found).files}
            if arguments.get("standalone") or not (root or reached):
                return None
        return found
    except Exception:  # noqa: BLE001 - no root is found: nothing is read whole
        return None


def _project_sheets(sheet: Path, root: Any) -> list[Path]:
    """Every sheet of the tree a writer given ``sheet`` may write."""
    from boardproof import sheet_authoring

    try:
        found = sheet_authoring._find_root(sheet, root if isinstance(root, str) else None)  # noqa: SLF001
        files = sheet_tree.walk(found).files
    except Exception:  # noqa: BLE001 - no root is found: the sheet's own tree
        try:
            files = sheet_tree.walk(sheet).files
        except Exception:  # noqa: BLE001 - the tool reports what does not read
            return []
    return [Path(f) for f in files]


def check(name: str, arguments: dict, takes_schematic_path: bool = False,
          writes_sheets: bool = True) -> tuple[dict | None, list[str]]:
    """(the refusal or None, the project files that could not be read and say nothing about these sheets)."""
    memo: dict[Path, Any] = {}
    notes: dict[str, None] = {}
    given = _given(arguments, takes_schematic_path)
    own_root = _project_root(name, arguments) if entry(name) in READ_THE_WHOLE_PROJECT else None
    own = own_root.with_suffix(".kicad_pro").resolve() if own_root is not None else None

    def refused(sheet: Path) -> dict | None:
        found = whole_sheets.further_holders(sheet, memo)
        notes.update(dict.fromkeys(found.notes))
        held = [(p, t) for p, t in found.held if p.resolve() != own]
        unknown = [] if own else list(found.unknown)  # a reader of the whole project names what it does not read
        if held:
            project, top = held[0]
            where = f"{sheet.name} is below {top.name}, a further top-level sheet that {project.name} lists"
            if top.resolve() == sheet.resolve():
                where = f"{sheet.name} is a further top-level sheet that {project.name} lists"
            why, way = where, (f"edit it in KiCad, or, if {project.name} is a left-over file, take it out of the folder {project.parent}")
        elif unknown:
            project, reason = unknown[0]
            why = f"it is not known whether {sheet.name} is below a further top-level sheet: {project.name}: {reason}"
            way = f"repair that file or what it lists, or, if it is a left-over file, take it out of the folder {project.parent}"
        else:
            return None
        return {"status": "incomplete", "ok": False, "written": False, "code": CODE, "error": CODE,
                "reason": f"{why}, so this call would not see the whole project; nothing was written; {way}"}

    for sheet in given:
        if refusal := refused(sheet):
            return refusal, list(notes)
    if writes_sheets and entry(name) not in GIVEN_SHEET_ONLY | READ_THE_WHOLE_PROJECT:
        for sheet in given:
            for other in _project_sheets(sheet, arguments.get("root_sch")):
                if refusal := refused(other):
                    return refusal, list(notes)
    return None, list(notes)
