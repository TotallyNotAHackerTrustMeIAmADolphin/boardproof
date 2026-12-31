"""Which parts of a project a symbol of a sheet is (issue 892).

A sheet used more than once holds one symbol for several parts, and a sheet alone does not say how often it is used. Every
tool that writes symbols asks here. The projects asked are those in the folder of the sheet or above
(``sheet_authoring.discover_projects``) and the one ``root_sch`` names, each with its further top-level sheets
(``whole_sheets.read_project``). A project elsewhere is not found.

A project is read (whole; a sheet symbol whose file does not exist holds nothing and is no gap) or unread (anything else).
The answer always names an unread one. A write is refused only on a positive sign that it uses the sheet: the part of it
that reads reaches the sheet, or the symbol's own instance data names it or holds a path that no read project explains.
The data KiCad writes into the symbol (one path and reference per use) is also read where no project proves it: such
references are named as the sheet's own, since old data of a project that is gone can stand there too. So a use by an
unread project that neither reaches the sheet nor left data in it is only said, not refused. A question that itself
fails refuses.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from boardproof import read_guard, sheet_authoring, sheet_tree, whole_sheets, write_layer

_INSTANCES_SINCE = 20221002  # a sheet below this version keeps no (instances ..) in its symbols
_REPAIR = "; repair the file that could not be read, or take that project out of the folder"


@dataclass
class Uses:
    """``parts``: symbol uuid -> the reference of every use in every project read, one per use (a project that uses the
    sheet once adds nothing that another already named). ``roots``: the roots of the read projects that hold the sheet.
    ``uses``: the most uses of the sheet in one project. ``unread``: "file: why" of each project not read;
    ``unread_names``: their project names; ``reaches``: one of them reaches the sheet. ``explained``: the instance paths
    that the read projects (and the sheet on its own) account for. ``data``: symbol uuid -> (project, path, reference) of
    its own instance data. ``lone``: why a placed sheet that no project holds is not proven, or "". ``failed``: the question
    itself raised, with this. ``uses_by_root``: the uses of the sheet in each project of ``roots``."""

    parts: dict[str, list[str]] = field(default_factory=dict)
    roots: list[Path] = field(default_factory=list)
    uses: int = 0
    unread: list[str] = field(default_factory=list)
    unread_names: set[str] = field(default_factory=set)
    reaches: bool = False
    explained: set[tuple] = field(default_factory=set)
    data: dict[str, list[tuple]] = field(default_factory=dict)
    lone: str = ""
    failed: str = ""
    uses_by_root: dict[Path, int] = field(default_factory=dict)  # the uses of the sheet in each project of ``roots``

    def shared(self, uuid: str) -> list[str]:
        """The references of the parts ``uuid`` is by the projects read, when it is more than one."""
        refs = self.parts.get(uuid, [])
        return refs if len(refs) > 1 else []

    def own_data(self, uuid: str) -> list[str]:
        """The references that only the symbol's own data holds, when that data holds more than one path."""
        entries = self.data.get(uuid, [])
        if len({path for _project, path, _ref in entries}) < 2:
            return []
        return sorted({ref for _project, path, ref in entries if path not in self.explained and not ref.startswith("#")})

    def refuses(self, uuids: Iterable[str]) -> bool:
        """Whether a write of the symbols ``uuids`` must not go ahead."""
        if self.failed or self.reaches:
            return True
        return bool(self.unread) and any(project in self.unread_names or path not in self.explained
                                         for uuid in uuids for project, path, _ref in self.data.get(uuid, []))

    @property
    def refusal(self) -> str:
        return self.failed or f"{self.unproven}{_REPAIR}"

    @property
    def unproven(self) -> str:
        """Why the parts may be more than the read projects say, or ""."""
        if self.failed:
            return self.failed
        if self.unread:
            return f"not every project around the sheet was read, so it may be used by one more: {'; '.join(self.unread)}"
        return self.lone


def parts_of(sheet: Path, root_sch: str | None = None) -> Uses:
    with read_guard.unrecorded():  # asked to name parts, not a read of the tool's (issue 880)
        try:
            return _parts_of(Path(sheet), root_sch)
        except Exception as exc:  # noqa: BLE001 - what cannot be asked is not proven
            return Uses(failed=f"which parts the symbols of {Path(sheet).name} are could not be asked ({type(exc).__name__}: {exc})")


def _parts_of(sheet: Path, root_sch: str | None) -> Uses:
    here = sheet.resolve()
    out = Uses()
    found = sheet_authoring.projects_of(sheet)
    holders = {root.resolve(): (root, tree) for root, tree in found["contains"]}
    asked = list(found["unread_roots"]) + ([Path(root_sch)] if root_sch else [])
    for root in asked:
        try:
            tree = sheet_tree.walk(root, sheet_authoring.parsed_memo())
        except Exception as exc:  # noqa: BLE001 - whether it holds the sheet is not known
            _unread(out, root, f"{type(exc).__name__}: {exc}")
            continue
        project = whole_sheets.read_project(tree)
        for why in project.not_read:
            _unread(out, root, why)
        holds = here in {f.resolve() for f in project.tree.files}
        if gaps := [p for p in tree.problems if p not in {f[0] for f in tree.fileless}]:
            _unread(out, root, "; ".join(gaps))
            out.reaches |= holds
        elif holds:
            holders.setdefault(root.resolve(), (root, tree))
    own = write_layer.load(sheet)
    out.explained = {sheet_tree.path_key("/" + uuid.get_string(0)) for uuid in own.find_children("uuid")[:1]}
    per_holder: list[dict[str, list[str]]] = []
    for root, tree in holders.values():
        project = whole_sheets.read_project(tree)
        for why in project.not_read:
            _unread(out, root, why)
        full = project.tree
        at = [path for used, path in full.uses if used.resolve() == here]
        out.uses = max(out.uses, len(at))
        out.uses_by_root[root] = len(at)
        out.explained |= {sheet_tree.path_key(path) for path in at}
        names = {full.rel(f) for f in full.files if f.resolve() == here}
        refs: dict[str, list[str]] = {}
        for record in sheet_tree.placed_instances(full):
            if record["sheet"] in names and not record["ref"].startswith("#"):
                refs.setdefault(record["uuid"], []).append(record["ref"])
        per_holder.append(refs)
        out.roots.append(root)
    for refs in sorted(per_holder, key=lambda r: -max(map(len, r.values()), default=0)):
        for uuid, names_here in refs.items():
            have = out.parts.setdefault(uuid, [])
            if not have:
                have += names_here
            else:  # another project: its parts are others only where it calls them otherwise
                have += [n for n in names_here if n not in have]
    out.parts = {uuid: sorted(refs) for uuid, refs in out.parts.items()}
    out.data = _instance_data(own)
    attached_nowhere = not holders and found["excluded"]
    if not root_sch and not holders and not attached_nowhere and _was_a_child(own):
        out.lone = (f"{sheet.name} was placed below another sheet, and no project that was read holds it, so it is not known "
                    "which parts its symbols are (shared_symbols names what the sheet's own data holds)")
    return out


def _unread(out: Uses, root: Path, why: str) -> None:
    if f"{root}: {why}" not in out.unread:
        out.unread.append(f"{root}: {why}")
    out.unread_names.add(root.stem)


def _instance_data(sheet) -> dict[str, list[tuple]]:
    out: dict[str, list[tuple]] = {}
    for symbol in sheet.find_children("symbol"):
        uuid = next((node.get_string(0) for node in symbol.find_children("uuid")), None)
        for instances in symbol.find_children("instances"):
            for project in instances.find_children("project"):
                for path in project.find_children("path"):
                    text = path.get_string(0) or ""
                    ref = next((node.get_string(0) or "" for node in path.find_children("reference")), "")
                    out.setdefault(uuid, []).append((project.get_string(0) or "", sheet_tree.path_key(text) or (text,), ref))
    return out


def _was_a_child(sheet) -> bool:
    """Whether the sheet shows that it was placed below another: an instance path of two ids or more, or a KiCad 6 sheet
    with no sheet table of its own (it keeps no instance data)."""
    if any(len(path) > 1 for entries in _instance_data(sheet).values() for _project, path, _ref in entries):
        return True
    return (not sheet.find_children("sheet_instances") and not sheet.find_children("symbol_instances")
            and sheet_authoring.file_version(sheet) < _INSTANCES_SINCE)


def was_a_child(sheet: Path) -> bool:
    return _was_a_child(write_layer.load(sheet))
