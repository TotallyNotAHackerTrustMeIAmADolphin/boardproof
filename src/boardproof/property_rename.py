"""propose_rename_property / confirm_rename_property (issue 407): rename one field across the project.

Every sheet file of the tree (from the root sheet) is covered: the placed symbols and the entries of its
``lib_symbols`` table, so no copy of the old name remains. The value is kept. A part (or library entry) that
already has the new name keeps it when the values agree (the old copy is dropped) and refuses the whole call when
they differ (``conflicting_values``).

Checkpoint pattern (``checkpoint.Pending``): the proposal writes nothing and returns a ``revision_token`` bound to
the root sheet and every sheet file's hash; confirm refuses on drift, then stages every changed sheet in memory, checks
each staged tree (``sheet_editing._staged_check``, and the old name is left nowhere: ``write_not_verified``), and saves each
with ``write_layer.save`` and a reload compare, restoring the files already written, byte for byte, when a later one fails
(``sheet_authoring.put_back``).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from boardproof import checkpoint, field_check, kicad_cli, sheet_authoring, sheet_editing, sheet_tree, write_layer
from boardproof.sheet_authoring import SheetAuthoringError


def _clock() -> float:
    return time.monotonic()


_PENDING = checkpoint.Pending(clock=lambda: _clock())
_PROTECTED = ("Reference", "Value", "Footprint", "Datasheet", "Description")
_DRIFT = "drift_detected: a sheet of the project changed since the proposal; propose again"


def _names(old: Any, new: Any) -> tuple[str, str]:
    old = sheet_editing._property_name(old, "old_name")
    new = sheet_editing._property_name(new, "new_name")
    if old == new:
        raise SheetAuthoringError("invalid_spec", "old_name and new_name are the same")
    if {old.lower(), new.lower()} & {f.lower() for f in _PROTECTED}:
        raise SheetAuthoringError("invalid_spec", "the KiCad standard fields " + ", ".join(_PROTECTED) + " are not renamed by this tool")
    return old, new


def _owners(root: Any) -> list[tuple[str, Any]]:
    """(label, node) of every placed symbol and every lib_symbols entry of one sheet tree."""
    out = [(sheet_editing._ref(s) or sheet_editing._uuid(s), s) for s in root.find_children("symbol")]
    for table in root.find_children("lib_symbols"):
        out += [("lib_symbols:" + (e.get_string(0) or ""), e) for e in table.find_children("symbol")]
    return out


def _rename(root: Any, old: str, new: str) -> tuple[list[dict], list[dict]]:
    """Rename ``old`` to ``new`` in ``root`` in place; (renamed rows, conflicts). Nothing is renamed when there is a conflict."""
    done, conflicts, edits = [], [], []
    for label, node in _owners(root):
        olds = [p for p in node.find_children("property") if sheet_tree.property_parts(p)[0] == old]
        if not olds:
            continue
        value = sheet_tree.property_parts(olds[0])[1]
        news = [p for p in node.find_children("property") if sheet_tree.property_parts(p)[0] == new]
        have = news[0] if news else None
        row = {"reference": label, "uuid": sheet_editing._uuid(node), "value": value, "library": label.startswith("lib_symbols:")}
        values = {sheet_tree.property_parts(p)[1] for p in olds + news}
        if len(values) > 1:  # any copy of either name with another value
            conflicts.append({**row, old: sorted({sheet_tree.property_parts(p)[1] for p in olds}), new: sorted({sheet_tree.property_parts(p)[1] for p in news})})
            continue
        edits.append((node, olds, have))
        done.append(row)
    if not conflicts:
        for node, olds, have in edits:
            if have is None:
                write_layer.set_string(olds[0], int(sheet_tree.property_parts(olds[0])[2]), new)  # a private field's name is atom 1
                olds = olds[1:]
            sheet_editing._remove(node, olds)
    return done, conflicts


def _require_read(project: Any) -> None:
    """A rename of a project that is not read whole could leave the old name on a sheet of it (issue 837)."""
    if project.not_read:
        raise SheetAuthoringError("top_level_sheet_not_read", f"{project.unread_reason}; so the rename could not be complete and nothing was written",
                                  **project.keys())


def _plan(sch_path: str, old: str, new: str, root_sch: str | None) -> tuple[Any, Any, list[dict]]:
    root_file, project = field_check._resolve_project(sch_path, root_sch)
    tree = project.tree
    sheet_authoring.require_checkable(tree)  # for the proposal and the confirm alike (issue 829)
    _require_read(project)  # what KiCad would load but this reader cannot read
    plan, conflicts = [], []
    for path in tree.files:
        done, clash = _rename(write_layer.load(path), old, new)
        conflicts += [{**c, "sheet": tree.rel(path)} for c in clash]
        if done:
            plan.append({"sheet": tree.rel(path), "path": str(path), "renamed": done})
    if conflicts:
        raise SheetAuthoringError("conflicting_values", f"{len(conflicts)} part(s) carry both {old!r} and {new!r} with different values; "
                                  "make them agree (set_properties) or remove one, then propose again; nothing was written", conflicts=conflicts)
    return root_file, tree, plan


def _summary(plan: list[dict]) -> dict[str, Any]:
    out = {"sheets": [{"sheet": p["sheet"], "renamed": p["renamed"]} for p in plan],
           "renamed_count": sum(len(p["renamed"]) for p in plan)}
    libs = sorted({r["reference"].removeprefix("lib_symbols:") for p in plan for r in p["renamed"] if r["library"]})
    if libs:  # issue 474: the embedded copies may now differ from the symbol libraries on disk
        out["lib_symbol_mismatch"] = {
            "lib_ids": libs,
            "note": "the rename gives these embedded lib_symbols copies the new field name; where the symbol library on disk still "
                    "uses the old name, ERC reports lib_symbol_mismatch for them until the library is updated or the symbols are "
                    "updated from it (not compared with the libraries on disk here)",
        }
    return out


def _shared(plan: list[dict], root_file: Path) -> dict[str, Any]:
    """The keys that name every part of each symbol the plan renames a field of; refuses where that cannot be proven (issue 892)."""
    out: dict[str, Any] = {}
    with sheet_authoring.remembering_projects():
        for item in plan:
            path = Path(item["path"])
            ids = {r["uuid"] for r in item["renamed"] if not r["library"]}
            nodes = {sheet_editing._uuid(n): n for n in write_layer.load(path).find_children("symbol") if sheet_editing._uuid(n) in ids}
            sheet_editing.merge_shared_keys(out, sheet_editing.shared_keys(path, str(root_file), nodes, set()))
    return out


def _require_what_the_comparison_copies(tree: Any, plan: list[dict], old: str, new: str) -> None:
    """The confirm compares net classes on scratch copies where ``class_scope`` says so (``_class_changes``)."""
    from boardproof import sheet_rename

    changed = {}
    for item in plan:
        file = Path(item["path"])
        changed[file.resolve()] = write_layer.load(file)
        _rename(changed[file.resolve()], old, new)
    if sheet_rename.class_scope(tree, "", changed)[0] not in ("nothing", "unprovable"):
        sheet_authoring.require_copyable(tree)


@checkpoint.reads_before_issue
def propose_rename_property(sch_path: str, old_name: Any, new_name: Any, root_sch: str | None = None) -> dict[str, Any]:
    try:
        old, new = _names(old_name, new_name)
        root_file, tree, plan = _plan(sch_path, old, new, root_sch)
        if not plan:
            raise SheetAuthoringError("property_not_found", f"no placed symbol or library symbol of the project has a field {old!r}")
        shared = _shared(plan, root_file)
        _require_what_the_comparison_copies(tree, plan, old, new)
        try:  # the sheets the confirm would write: refused now, not after the user confirmed (issue 811)
            write_layer.check_not_linked(*(tree.named(f) for f in tree.files if tree.rel(f) in {row["sheet"] for row in plan}))
        except write_layer.LinkedFileError as exc:
            return write_layer.lock_refusal_result(exc)
        try:
            token = _PENDING.issue(root_file, {"old": old, "new": new, "root_sch": str(root_file)}, extra_files=tree.files)
        except checkpoint.Refused as exc:
            return {"status": "incomplete", "ok": False, "written": False, "code": "no_project_hash", "reason": str(exc)}
        return {"status": "ok", "ok": True, "written": False, "old_name": old, "new_name": new, "revision_token": token,
                "root": tree.rel(root_file), **_summary(plan), **shared}
    except SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)


def _left(root: Any, old: str) -> list[str]:
    return [label for label, node in _owners(root) if any(sheet_tree.property_parts(q)[0] == old for q in node.find_children("property"))]


def _class_changes(tree: Any, changed: dict[Path, Any]) -> dict[str, Any]:
    """A variable such as ``${R1:Code}`` in a net name or in a directive label's Netclass field follows the field's name: a
    class change is refused, nobody asked for a net to change (issue 777). Returns the keys the answer gets otherwise."""
    from boardproof import sheet_rename

    try:
        lost, report = sheet_rename.staged_class_changes(tree, changed)
    except (SheetAuthoringError, write_layer.WriteLayerError, OSError) as exc:
        if not getattr(exc, "scratch_copy", False):
            raise
        return sheet_rename.not_compared(f"{sheet_rename.SCRATCH_NOT_WRITTEN} ({sheet_authoring.why_of(exc)})")  # the write and its self-check answer
    if lost:
        raise SheetAuthoringError("net_rule_orphaned", sheet_rename.orphan_refusal_text(lost), **report)
    return report


def _write(tree: Any, plan: list[dict], old: str, new: str) -> tuple[list[str], dict[str, Any]]:
    """Stage every sheet, self-check the staged trees, then save each with a reload compare; a failure restores the files already written, byte for byte."""
    files = [Path(item["path"]) for item in plan]
    originals = {f: write_layer.load(f) for f in files}
    news = {f: write_layer.load(f) for f in files}
    for f in files:
        done, _ = _rename(news[f], old, new)
        outcome = sheet_editing.Outcome(changed={r["uuid"] for r in done if not r["library"]},
                                        lib_changed={r["reference"].removeprefix("lib_symbols:") for r in done if r["library"]})
        sheet_editing._staged_check(originals[f], news[f], outcome)
        if left := _left(news[f], old):
            raise SheetAuthoringError("write_not_verified", f"check no_old_name_left: {old!r} is still on {tree.rel(f)} "
                                      + ", ".join(left[:10]) + "; nothing was written", check="no_old_name_left")
    classes = _class_changes(tree, {f.resolve(): news[f] for f in files})
    write_layer.check_writable(*files)
    write_layer.check_not_read_only(*map(tree.named, files))  # all sheets before the first write
    original_bytes, copies = write_layer.keep_copies(files)
    written: list[Path] = []
    try:
        for f in files:
            write_layer.save(news[f], f, verify=sheet_editing._expected_verify(news[f]))
            written.append(f)
    except BaseException as failure:
        if sheet_authoring.put_back(original_bytes, written, failure, copies=copies, name=tree.rel):
            write_layer.drop_copies(copies)
        raise
    write_layer.drop_copies(copies)
    return [tree.rel(f) for f in files], classes


def confirm_rename_property(sch_path: str, revision_token: str) -> dict[str, Any]:
    try:
        root_file = sheet_authoring.find_root(Path(sch_path), None)
        _, locked = field_check._resolve_project(sch_path, str(root_file))
        with write_layer.path_lock(sorted({f.resolve() for f in locked.tree.files})):  # claim, plan and write under one lock
            payload, refusal = _PENDING.claim(revision_token, root_file, drift_reason=_DRIFT)
            if refusal is not None:
                return {**refusal, "ok": False, "written": False}
            old, new = payload["old"], payload["new"]
            _, tree, plan = _plan(sch_path, old, new, payload["root_sch"])
            shared = _shared(plan, Path(payload["root_sch"]))
            written, classes = _write(tree, plan, old, new)
        _PENDING.spend(revision_token)
        return {"status": "ok", "ok": True, "written": True, "old_name": old, "new_name": new, "written_sheets": written, **_summary(plan), **classes, **shared}
    except SheetAuthoringError as exc:
        return {"written": False, **sheet_authoring.refusal(exc)}
    except kicad_cli.KicadCliError as exc:  # the netlist export for the net classes
        return {**sheet_authoring.kicad_cli_refusal(exc, sch_path), "written": False}
    except write_layer.WriteLayerError as exc:
        if (locked := write_layer.as_lock_refusal(exc)) is not None:
            return locked
        return {"status": "incomplete", "ok": False, "written": False, "code": exc.code, "reason": str(exc), **exc.details}
