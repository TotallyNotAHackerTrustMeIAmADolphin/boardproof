"""Which parts of a project a symbol of a sheet is (issue 892).

A sheet used more than once holds one symbol for several parts, and a sheet alone does not say how often it is used. Every
tool that writes symbols asks here. The projects asked are those that hold the sheet (``sheet_authoring.discover_projects``:
in its folder or above) and the one ``root_sch`` names, each with its further top-level sheets
(``whole_sheets.read_project``). A project elsewhere is not found.

A write is refused where the file shows that the sheet was placed below another sheet (an instance path of two ids or more,
or a KiCad 6 sheet with no sheet table of its own, which keeps no instance data) and either no project asked holds it or one
around could not be read. A readable project that leaves the sheet out, with every project around readable, means it is
attached nowhere, as ``add_symbols`` takes it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from boardproof import read_guard, sheet_authoring, sheet_tree, whole_sheets, write_layer

_INSTANCES_SINCE = 20221002  # a sheet below this version keeps no (instances ..) in its symbols


@dataclass
class Uses:
    """``parts``: symbol uuid -> the reference of every use in every project asked, one per use (a project that uses the
    sheet once adds nothing that another already named). ``roots``: the root sheets asked that hold the sheet.
    ``unproven``: why ``parts`` may be short, or "". ``refuse``: a write must not go ahead on that (nor on ``failed``). ``uses``: the most uses
    of the sheet in one project."""

    parts: dict[str, list[str]]
    roots: list[Path]
    unproven: str
    refuse: bool
    uses: int
    failed: bool = False  # the question itself raised: ``unproven`` says with what

    def shared(self, uuid: str) -> list[str]:
        """The references of the parts ``uuid`` is, when it is more than one."""
        refs = self.parts.get(uuid, [])
        return refs if len(refs) > 1 else []


def parts_of(sheet: Path, root_sch: str | None = None) -> Uses:
    with read_guard.unrecorded():  # asked to name parts, not a read of the tool's (issue 880)
        try:
            return _parts_of(Path(sheet), root_sch)
        except Exception as exc:  # noqa: BLE001 - what cannot be asked is not proven
            why = f"which parts the symbols of {Path(sheet).name} are could not be asked ({type(exc).__name__}: {exc})"
            return Uses({}, [], why, False, 0, failed=True)


def _parts_of(sheet: Path, root_sch: str | None) -> Uses:
    here = sheet.resolve()
    found = sheet_authoring.projects_of(sheet)
    holders = {root.resolve(): (root, tree) for root, tree in found["contains"]}
    failed: list[str] = list(found["unreadable"])
    if root_sch:
        try:
            tree = sheet_tree.walk(Path(root_sch))
            if here in {f.resolve() for f in whole_sheets.read_project(tree).tree.files}:
                holders[Path(root_sch).resolve()] = (Path(root_sch), tree)
        except Exception as exc:  # noqa: BLE001 - the pipeline refuses a root that does not read; here it proves nothing
            failed.append(f"{root_sch}: {exc}")
    per_holder: list[dict[str, list[str]]] = []
    uses = 0
    for _root, tree in holders.values():
        project = whole_sheets.read_project(tree)
        failed += project.not_read
        full = project.tree
        uses = max(uses, sum(1 for used, _path in full.uses if used.resolve() == here))
        names = {full.rel(f) for f in full.files if f.resolve() == here}
        refs: dict[str, list[str]] = {}
        for record in sheet_tree.placed_instances(full):
            if record["sheet"] in names and not record["ref"].startswith("#"):
                refs.setdefault(record["uuid"], []).append(record["ref"])
        per_holder.append(refs)
    parts: dict[str, list[str]] = {}
    for refs in sorted(per_holder, key=lambda r: -max(map(len, r.values()), default=0)):
        for uuid, names_here in refs.items():
            have = parts.setdefault(uuid, [])
            if not have:
                have += names_here
            else:  # another project: its parts are others only where it calls them otherwise
                have += [n for n in names_here if n not in have]
    unproven, refuse = "", False
    attached_nowhere = not holders and found["excluded"] and not failed
    if not root_sch and (failed or not (holders or attached_nowhere)):
        child = was_a_child(sheet)
        if failed:
            unproven = f"not every project around {sheet.name} could be read, so it may be used by one more: {'; '.join(failed)}"
        elif child:
            unproven = (f"{sheet.name} was placed below another sheet, and no project that was read holds it, so it is not known "
                        "which parts its symbols are")
        if unproven:
            unproven += "; give root_sch (the project's root sheet), or make the call on the root sheet's project"
            refuse = child
    return Uses({uuid: sorted(refs) for uuid, refs in parts.items()}, [root for root, _tree in holders.values()], unproven, refuse, uses)


def was_a_child(sheet: Path) -> bool:
    root = write_layer.load(sheet)
    for symbol in root.find_children("symbol"):
        for instances in symbol.find_children("instances"):
            for project in instances.find_children("project"):
                for path in project.find_children("path"):
                    key = sheet_tree.path_key(path.get_string(0) or "")
                    if key is None or len(key) > 1:
                        return True
    return (not root.find_children("sheet_instances") and not root.find_children("symbol_instances")
            and sheet_authoring.file_version(root) < _INSTANCES_SINCE)
