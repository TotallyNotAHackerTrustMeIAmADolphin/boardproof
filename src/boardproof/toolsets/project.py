"""Project scaffolding toolset: create/open KiCad projects.

Built entirely on top of `kicad-tools` (see docs/ARCHITECTURE.md — depend on it
rather than reimplement KiCad file I/O): `create_minimal_project` for the
`.kicad_pro` JSON project file (saved by the write layer's `save_project`), the high-level
`kicad_tools.schematic.models.schematic.Schematic` builder for a blank
schematic, and `kicad_tools.schema.PCB.create` for a blank board (saved by the write layer).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from boardproof import sheet_authoring, write_layer


def _set_root_sheet_instance_path(root: Any) -> None:
    """kicad_tools writes the root (sheet_instances (path "/<sheet uuid>")); KiCad writes "/" and
    the KiCad 11 nightly rejects the uuid form (issue 211). Replace that one atom, quoted."""
    paths = [
        p
        for si in root.children
        if not si.is_atom and si.name == "sheet_instances"
        for p in si.children
        if not p.is_atom and p.name == "path"
    ]
    if len(paths) != 1:
        raise write_layer.WriteLayerError(
            "root_sheet_instance_missing",
            f"expected one root (sheet_instances (path ...)) in the new schematic, found {len(paths)}; nothing was written",
        )
    write_layer.set_string(paths[0], 0, "/")


NEEDS_KICAD = (
    f"KiCad 10: the schematic is of its file version {sheet_authoring.SCHEMATIC_VERSION}, which KiCad 9 and older do not open"
)


def _project_create(
    directory: str,
    name: str,
    width_mm: float = 100.0,
    height_mm: float = 100.0,
    layers: int = 2,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Scaffold a new KiCad project: a .kicad_pro, a blank schematic, and a blank PCB.

    The schematic is of KiCad 10's file version (issue 679): KiCad 9 and older do not open it, and
    `needs_kicad` in the answer says so. create_sheets gives a new sheet the version of its root.

    Refuses to touch an existing project at the same path unless `overwrite`
    is explicitly True -- see archived backlog P1-13: this used to silently
    replace all three files (destroying any edits made since they were
    created), bypassing the dry-run/confirm pattern the rest of the
    architecture relies on for destructive operations.

    Args:
        directory: Directory to create the project in (created if missing).
        name: Project name — used as the base filename for all three files.
        width_mm: Initial PCB board outline width in millimeters.
        height_mm: Initial PCB board outline height in millimeters.
        layers: Number of copper layers on the initial PCB.
        overwrite: Must be True to replace an already-existing project at
            this path. Defaults to False so the common case (a genuinely
            new path) stays a single plain call while an existing project
            is protected by default.

    Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
    it would write; close the file in KiCad, then retry. Refuses with file_read_only, writing
    nothing, if one of the three files exists and is read-only.

    With overwrite, the three files as they were are first copied into a boardproof-backups folder
    beside them; `replaced` in the answer names them and the copies. When one of the three writes
    fails, the files already written get their old content back (restore_failed names one that
    could not).
    """
    from kicad_tools.core.project_file import create_minimal_project
    from kicad_tools.schema import PCB
    from kicad_tools.schematic.models.schematic import Schematic

    dir_path = Path(directory)

    project_path = dir_path / f"{name}.kicad_pro"
    schematic_path = dir_path / f"{name}.kicad_sch"
    pcb_path = dir_path / f"{name}.kicad_pcb"
    write_layer.check_writable(project_path, schematic_path, pcb_path)  # raises before the directory is made
    dir_path.mkdir(parents=True, exist_ok=True)
    targets = (project_path, schematic_path, pcb_path)

    with write_layer.path_lock(targets):  # what is read below is what is written over
        existing = [p for p in targets if p.exists()]
        if existing and not overwrite:
            return {
                "status": "error",
                "reason": (
                    f"project already exists at {directory}/{name}.* "
                    f"({', '.join(p.name for p in existing)}); pass overwrite=True to replace it"
                ),
            }

        try:  # all three before the first write: a read-only one must not leave the project half replaced
            write_layer.check_not_read_only(project_path, schematic_path, pcb_path)
        except (write_layer.ReadOnlyFileError, write_layer.LinkedFileError) as exc:
            return write_layer.lock_refusal_result(exc)

        # build and check the schematic tree first: a refusal here must leave no file behind
        schematic = Schematic(title=name, project_name=name)
        root = write_layer.parse_string(schematic.to_sexp())
        _set_root_sheet_instance_path(root)
        # kicad_tools states 20231120 (KiCad 8); nothing it writes into a blank sheet reads otherwise in the newest version
        write_layer.set_number(root.find_children("version")[0], 0, sheet_authoring.SCHEMATIC_VERSION)

        project_data = create_minimal_project(name)
        pcb = PCB.create(width=width_mm, height=height_mm, layers=layers, title=name)  # all three are built before the first write

        written: list[Path] = []
        copies: dict[Path, Path] = {}
        try:
            originals, copies = write_layer.keep_copies(targets)
            write_layer.save_project(project_data, project_path)
            written.append(project_path)
            write_layer.save(root, schematic_path)
            written.append(schematic_path)
            write_layer.save_pcb(pcb, pcb_path)
            written.append(pcb_path)
        except BaseException as failure:
            try:
                if written:
                    sheet_authoring.put_back(originals, written, failure, copies=copies)
            except sheet_authoring.SheetAuthoringError as stuck:
                return sheet_authoring.refusal(stuck)
            if isinstance(failure, Exception):  # after an interrupt the copies stay
                write_layer.drop_copies(copies)
            if isinstance(failure, write_layer.WriteLayerError) and failure.code in (write_layer.CHANGED_CODE, "backup_failed"):
                return {**write_layer.lock_refusal_result(failure), "written": False}
            raise

        result: dict[str, Any] = {
            "status": "created",
            "name": name,
            "project_path": str(project_path),
            "schematic_path": str(schematic_path),
            "pcb_path": str(pcb_path),
            "needs_kicad": NEEDS_KICAD,
        }
        if copies:
            result["replaced"] = write_layer.replaced_note(copies)
        return result


MAX_SYMBOLS_NAMED = 5


def _version_findings(tree: Any) -> dict[str, Any]:
    """The sheets of ``tree`` whose file version is not the root's, and those that hold a copy of a library symbol which their version
    is known not to hold (``symbol_version.holds``; a sheet below 20231120 is not judged). Only what there is to name."""
    from boardproof import symbol_version

    versions = {file: sheet_authoring.file_version(tree.parsed[file]) for file in tree.files if file in tree.parsed}
    root = versions.get(tree.root.resolve())
    out: dict[str, Any] = {}
    if other := [{"sheet": tree.rel(f), "file_version": v} for f, v in versions.items() if root is not None and v != root]:
        out["sheets_of_other_version"] = {
            "root_file_version": root, "sheets": other,
            "note": "KiCad 10 reads them all. A KiCad that is too old for a sheet leaves that sheet and its parts out of the netlist without an error, "
                    "so a sheet newer than the root is lost there. kicad-cli sch upgrade <root sheet> rewrites every sheet of the tree in the version of that KiCad "
                    "(an older KiCad cannot open the project afterwards).",
        }
    held = []
    judged: dict[tuple[int, str], bool] = {}  # sheets repeat their symbols

    def holds(entry: Any, version: int) -> bool:
        key = (version, write_layer.serialise(entry, compact=True))
        if key not in judged:
            judged[key] = symbol_version.holds(entry, version)
        return judged[key]

    for file, version in versions.items():
        names = [entry.get_string(0) or "" for table in tree.parsed[file].find_children("lib_symbols") for entry in table.find_children("symbol")
                 if not holds(entry, version)]
        if names:
            more = [f"... and {len(names) - MAX_SYMBOLS_NAMED} more"] if len(names) > MAX_SYMBOLS_NAMED else []
            held.append({"sheet": tree.rel(file), "file_version": version, "symbols": [*names[:MAX_SYMBOLS_NAMED], *more]})
    if held:
        out["sheets_with_newer_symbols"] = {
            "sheets": held,
            "note": "These copies of library symbols are written with tokens newer than their sheet's file version, so a KiCad of that version does not "
                    "open the sheet or reads the symbol otherwise. refresh_lib_symbols on the sheet writes them as that version reads them, or says why it cannot.",
        }
    return out


def _project_open(path: str) -> dict[str, Any]:
    """Open an existing KiCad project and summarize its schematic and PCB. ``_version_findings`` names the sheets of another file
    version than the root's and those with newer library symbols, only when there are any.

    Args:
        path: Path to a directory containing a .kicad_pro, or the .kicad_pro
            file itself.
    """
    from kicad_tools.schema import Schematic as SchematicFile

    input_path = Path(path)

    if input_path.is_dir():
        candidates = sorted(input_path.glob("*.kicad_pro"))
        if not candidates:
            return {"error": f"no .kicad_pro file found in directory: {path}"}
        project_path = candidates[0]
    elif input_path.suffix == ".kicad_pro":
        project_path = input_path
    else:
        return {"error": f"expected a directory or a .kicad_pro path, got: {path}"}

    if not project_path.exists():
        return {"error": f"project file does not exist: {project_path}"}

    name = project_path.stem
    schematic_path = project_path.with_suffix(".kicad_sch")
    pcb_path = project_path.with_suffix(".kicad_pcb")

    result: dict[str, Any] = {
        "status": "opened",
        "name": name,
        "project_path": str(project_path),
        "schematic_path": None,
        "pcb_path": None,
    }
    if input_path.is_dir() and len(candidates) > 1:  # issue 837: which of them was opened is never left unsaid
        result["project_files"] = [c.name for c in candidates]
        result["project_files_note"] = f"the folder holds {len(candidates)} .kicad_pro files; {project_path.name} was opened"

    from boardproof import sheet_tree, whole_sheets

    if schematic_path.exists():
        # The whole sheet tree from the root, never the root file alone and never a glob
        # (build ticket 26): symbol_count counts every placed instance, power symbols included.
        write_layer.load_model(SchematicFile, schematic_path)  # the root must load
        project = whole_sheets.read_project(sheet_tree.walk(schematic_path))
        tree = project.tree
        placed = sheet_tree.placed_references(tree)
        result["schematic_path"] = str(schematic_path)
        result["symbol_count"] = len(placed)
        result["references"] = sorted({ref for ref, _ in placed if not ref.startswith("#")})
        result.update(tree.report())
        result.update(project.keys())
        result.update(_version_findings(tree))
        problems = [*tree.problems, *([project.unread_reason] if project.not_read else [])]
        if problems:  # a sheet that could not be read: the summary is not the project's
            result["status"] = "incomplete"
            result["reason"] = "the sheet tree is incomplete: " + "; ".join(problems)
    else:  # no sheet of the project's name: further top-level sheets may still be there, and they are not counted
        try:
            tops = whole_sheets.further_top_sheets(schematic_path)
            unread = f"{schematic_path.name} does not exist, so these top-level sheets were not read: " + ", ".join(t.name for t in tops) if tops else ""
        except ValueError as exc:
            unread = str(exc)
        if unread:
            result["status"] = "incomplete"
            result["reason"] = unread
    if pcb_path.exists():
        pcb = write_layer.load_pcb(pcb_path)
        result["pcb_path"] = str(pcb_path)
        result["footprint_count"] = pcb.footprint_count
        result["net_count"] = pcb.net_count

    return result


PROJECT_CREATE_LOCK_NOTE = (
    "For this tool the refusal is a tool error (the call fails with the file_open_in_kicad text), not a result dictionary."
)


def build(mcp: MCPServer) -> list[str]:
    """Register this toolset's tools onto `mcp`. Returns the registered tool names."""
    mcp.add_tool(
        _project_create,
        name="project_create",
        description=(
            "Scaffold a new KiCad project: .kicad_pro, blank .kicad_sch, blank .kicad_pcb. "
            "The schematic needs KiCad 10 (needs_kicad in the answer). "
            "With overwrite, `replaced` in the answer names the files written over and the copies kept of them; the copies stay until the user deletes them."
            + " " + write_layer.LOCK_SENTENCE + " " + PROJECT_CREATE_LOCK_NOTE
        ),
        annotations={
            # archived backlog P1-13: calling this again at an existing path now
            # refuses by default (returns status="error") instead of
            # silently overwriting -- destructiveHint stays True because
            # the tool *can* still replace an existing project when the
            # caller explicitly passes overwrite=True, which is exactly
            # what this hint exists to warn about. idempotentHint stays
            # True: repeated calls with the same arguments always leave
            # the same end state (either "created once, then refused" or,
            # with overwrite=True, "replaced with the same fresh scaffold
            # every time") -- it never leaves things in a different state
            # depending on how many times it's called.
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    mcp.add_tool(
        _project_open,
        name="project_open",
        description="Open an existing KiCad project and summarize its schematic/PCB contents. Names the sheets whose file version is not the root's "
                    "(sheets_of_other_version) and those that hold library symbols newer than their file version (sheets_with_newer_symbols), if there are any.",
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    return ["project_create", "project_open"]
