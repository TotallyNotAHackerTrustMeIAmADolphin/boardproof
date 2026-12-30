"""Remove orphaned footprints from a board (propose/confirm; build ticket 227).

An orphan is a footprint whose reference has no symbol in the schematic (the kicad-cli netlist is
the only source, as in ``schematic_import``). Since ticket 224 the schematic import refuses while a
net hangs only on orphans; this pair removes them first, as a new revision beside the source.

Only a footprint that is not locked and has no copper is removed. "No copper" is read from the raw
board: no pad of it is on a net that carries a segment, arc, via or zone, and the footprint holds
no zone of its own. Anything else stays and is listed with its reason. Nothing is guessed: a pad net
that cannot be read blocks that footprint, a reference shared by two footprints blocks both.

Reused, not copied: the netlist load and schematic checks, the pad-net and copper readers of
``schematic_import``, ``placement_anchor.is_locked``, and the checkpoint helper
(``checkpoint.Pending``, ``build_revision``, ``copy_project``). Test seam ``netlist_exporter`` is a
keyword of the Python functions only; the tool layer must not expose it.
"""

from __future__ import annotations

import hashlib
import os
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from boardproof import checkpoint, write_layer
from boardproof import schematic_import as si
from boardproof.placement_anchor import is_locked
from boardproof.raw_geometry import RawGeometryError
from boardproof.sheet_tree import _read_as_written, property_parts, sheet_file_property

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board or schematic changed since the proposal was made: re-run propose_orphan_footprint_removal"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_COPPER = ("segment", "arc", "via", "zone")
# bounds of the scan for sheet files: reaching one offers nothing, it never stops the scan quietly
_MAX_FOLDERS = 5000
_MAX_SHEET_FILES = 500
_MAX_SHEET_BYTES = 256 * 1024 * 1024

ORPHAN_SENTENCE = (
    "Orphans are footprints whose reference has no symbol in the schematic. Only an unlocked "
    "footprint that is not a group member and none of whose pad nets carries a track, via or zone, "
    "also one inside another footprint (and that holds no zone of its own) is removed; every other orphan stays, listed with its reason. Net declarations are not "
    "touched: the schematic import drops unused ones. A footprint also stays when a .kicad_sch file that is not a sheet of "
    "the schematic read holds its reference or the symbol its path names: every such file below the board's folder, the "
    "schematic's folder and the folders links lead to (not VCS, cache or *-backups folders) is looked at. Nothing is offered "
    "when KiCad cannot load one of them or there are too many to look at. scanned names the folders, the number of sheet "
    "files and those that keep a footprint. The judgement is only as good as the sheet files that lie there: copy a board "
    "and one sheet alone into a folder and the parts of the other sheets read as orphans; warning, when present, says that "
    "more than half of the footprints have no symbol here."
)


def _footprints(root: Any) -> list[Any]:
    return [n for n in root.children if n.name == "footprint"]


def _sheet_files(pcb: Path, sch: Path, exclude: Path | None = None) -> tuple[list[str], dict[str, str]]:
    """``(folders, {sheet file: digest})`` of every ``.kicad_sch`` below the board's and the schematic's folder and where
    their links lead. Whatever cannot be listed or read raises ``_Blocked``, its name first."""
    pending = list(dict.fromkeys(Path(os.path.abspath(p)).parent for p in (pcb, sch, pcb.resolve(), sch.resolve())))
    folders = [str(f) for f in pending]
    seen: set[str] = set()
    found: dict[str, str] = {}
    size = 0

    def too_many(what: str) -> si._Blocked:
        return si._Blocked(f"{', '.join(folders)}: more than {what} to look at for sheets that may hold a footprint's symbol, "
                           "so nothing is offered")

    def unlisted(exc: OSError) -> None:
        raise si._Blocked(f"{exc.filename}: the folder cannot be listed ({exc.strerror}), so nothing is offered")

    while pending:
        for current, dirs, files in os.walk(pending.pop(0), followlinks=True, onerror=unlisted):
            real = os.path.realpath(current)
            if real in seen or (exclude is not None and Path(real) == exclude.resolve()):
                dirs[:] = []
                continue
            seen.add(real)
            if len(seen) > _MAX_FOLDERS:
                raise too_many(f"{_MAX_FOLDERS} folders")
            dirs[:] = sorted(d for d in dirs if d not in checkpoint._SKIP_DIRS and not d.endswith("-backups"))  # noqa: SLF001
            for name in sorted(files):
                if not name.lower().endswith(".kicad_sch") or name.startswith(("_autosave-", "~")):
                    continue
                path = Path(current) / name
                if path.is_symlink():  # the folder a linked sheet lies in is one of the project's too
                    pending.append(path.resolve().parent)
                if not path.is_file():
                    raise si._Blocked(f"{path}: not a readable sheet file, so nothing is offered")
                key = str(path.resolve())
                if key in found:
                    continue
                if len(found) >= _MAX_SHEET_FILES:
                    raise too_many(f"{_MAX_SHEET_FILES} sheet files")
                size += path.stat().st_size
                if size > _MAX_SHEET_BYTES:
                    raise too_many(f"{_MAX_SHEET_BYTES} bytes of sheet files")
                found[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    return folders, found


def _symbol_id(text: str) -> str:
    """The last id of a footprint's path, or a symbol's uuid, in one spelling."""
    return text.rstrip("/").rsplit("/", 1)[-1].strip("{}").replace("-", "").lower()


def _used_sheets(path: str, root: Any) -> list[Path]:
    """The sheet files ``root`` (of ``path``) uses. One that is not there, or that KiCad may read as another file, raises."""
    used = []
    for sheet in root.find_children("sheet"):
        name = sheet_file_property(sheet)[0]
        if not name:
            continue
        child = Path(path).parent / name.replace("\\", "/")
        if not _read_as_written(name) or not child.is_file():
            raise si._Blocked(f"{path}: the sheet file {name!r} it uses cannot be read, so what it holds is not known and "
                              "nothing is offered")
        used.append(child)
    return used


def _held_by(path: str) -> tuple[set[str], set[str], list[Path]]:
    """``(references, symbol ids, sheet files used)`` of one sheet file that is not part of the schematic read: every instance's reference
    and the property's, and the KiCad 6 table's. An unannotated reference (``R?``) names no part."""
    try:
        shown = path if path.endswith(".kicad_sch") else f"{path}.kicad_sch"  # kicad-cli upgrades no other name
        write_layer.parse_check(path, "sch", target=shown, sub_sheets=False)  # the sheets it uses are looked at here too
        root = write_layer.load(path)
    except Exception as exc:  # noqa: BLE001 - what cannot be read may hold anything
        raise si._Blocked(f"{path}: KiCad cannot load this sheet file, or it cannot be read, so what it holds is not known "
                          f"and nothing is offered ({exc})") from exc
    refs: set[str] = set()
    ids: set[str] = set()
    for symbol in root.find_children("symbol"):
        ids.update(_symbol_id(u.get_string(0) or "") for u in symbol.find_children("uuid"))
        refs.update(value for name, value, _ in map(property_parts, symbol.find_children("property")) if name == "Reference")
        for instances in symbol.find_children("instances"):
            for project in instances.find_children("project"):
                for entry in project.find_children("path"):
                    refs.update(r.get_string(0) or "" for r in entry.find_children("reference"))
    for table in root.find_children("symbol_instances"):
        for entry in table.find_children("path"):
            ids.add(_symbol_id(entry.get_string(0) or ""))
            refs.update(r.get_string(0) or "" for r in entry.find_children("reference"))
    return {r for r in refs if r and "?" not in r}, ids - {""}, _used_sheets(path, root)


def _outside_the_schematic(sheets: dict[str, str], read: set[str]) -> dict[str, tuple[set[str], set[str]]]:
    """``{sheet file: (references, symbol ids)}`` of every file of ``sheets`` whose content is not one of ``read``, and of
    the files these use, wherever they lie (added to ``sheets``)."""
    held: dict[str, tuple[set[str], set[str]]] = {}
    pending = [path for path, digest in sheets.items() if digest not in read]
    while pending:
        path = pending.pop(0)
        refs, ids, used = _held_by(path)
        held[path] = (refs, ids)
        for child in used:
            key = str(child.resolve())
            if key in sheets:
                continue
            if len(sheets) >= _MAX_SHEET_FILES:
                raise si._Blocked(f"{path}: more than {_MAX_SHEET_FILES} sheet files to look at, so nothing is offered")
            sheets[key] = hashlib.sha256(child.read_bytes()).hexdigest()
            if sheets[key] not in read:
                pending.append(key)
    return held


def _plan(pcb: Path, sch: Path, netlist_exporter: Any, originals: tuple[Path, Path] | None = None, exclude: Path | None = None) -> dict:
    """``originals``: the board and schematic whose folders are scanned, where ``pcb`` and ``sch`` are copies."""
    netlist, raw, nodes = si._load_netlist(sch, netlist_exporter)
    tree = si._check_schematic(sch, netlist, raw, nodes)
    folders, sheets = _sheet_files(*(originals or (pcb, sch)), exclude=exclude)
    read = {hashlib.sha256(f.read_bytes()).hexdigest() for f in tree.files}  # by content: a copy holds nothing more
    others = _outside_the_schematic(sheets, read)
    keeping: dict[str, list[str]] = {}
    root = write_layer.load(pcb)  # a full parse: the locked token and the copper must all be there
    components = {c.reference for c in netlist.components}
    fps = _footprints(root)
    count = Counter(si._reference_of(f) for f in fps)
    # every copper node anywhere in the tree: a zone inside another footprint carries a net too
    carriers: list[Any] = []
    members: set[str] = set()
    stack = list(root.children)
    while stack:
        node = stack.pop()
        if node.is_atom:
            continue
        if node.name in _COPPER:
            carriers.append(node)
        elif node.name == "members":
            members.update(str(v) for v in node.values)
        stack.extend(node.children)
    shim = SimpleNamespace(children=root.children, copper_children=lambda: carriers)
    pads = si._pad_nets(root)  # raises RawGeometryError on a net form it does not know
    removable: list[str] = []
    kept: dict[str, list[str]] = {}
    unknown = 0  # footprints the schematic should have a symbol for and has none
    for fp in fps:
        ref = si._reference_of(fp)
        if ref in components or si._is_board_only(fp):  # issue 428: KiCad never deletes FP_BOARD_ONLY
            continue
        unknown += 1
        why: list[str] = []
        if not ref:
            why.append("it has no readable reference")
        if count[ref] > 1:
            why.append(f"{count[ref]} footprints share the reference {ref!r}")
        if is_locked(fp):
            why.append("it is locked")
        uuid = fp.find("uuid")
        if uuid is not None and uuid.values and str(uuid.values[0]) in members:
            why.append("it is a group member")
        links = {_symbol_id(c.get_string(0) or "") for c in fp.children if c.name == "path"} - {""}
        holding = [path for path, (refs, ids) in others.items() if ref in refs or links & ids]
        if holding:
            why.append(f"a sheet file outside the schematic read holds its reference or symbol: {', '.join(holding[:5])}")
            for path in holding:
                keeping.setdefault(path, []).append(ref or "(no reference)")
        if any(c.name == "zone" for c in fp.children):
            why.append("it holds a zone of its own")
        nets = {n for (r, _), ns in pads.items() if r == ref for n in ns} - {""}
        hits = si._copper_on_nets(shim, nets) if nets else []
        if hits:
            why.append(f"copper on its nets: {', '.join(hits[:5])}")
        if why:
            kept[ref or "(no reference)"] = why
        else:
            removable.append(ref)
    removable.sort(key=si._natural_key)
    listed = sum(not si._is_board_only(f) for f in fps)
    return {"removable": removable, "kept": kept, "footprints": len(fps), "components": len(components), "sheets": sheets,
            "scanned": {"folders": folders, "sheet_files": len(sheets), "keeping_footprints": keeping},
            "doubt": f"{unknown} of {listed} footprints have no symbol in {sch.name}: is this the schematic of this board?"
            if 2 * unknown > listed else ""}


@checkpoint.reads_before_issue
def propose_orphan_footprint_removal(
    pcb_path: str | Path,
    schematic_path: str | Path | None = None,
    output_dir: str | Path | None = None,
    *,
    netlist_exporter: Any = None,
) -> dict:
    """Dry run: lists the orphans that would go and the ones that stay with the reason. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    sch = Path(schematic_path) if schematic_path else src.with_suffix(".kicad_sch")
    checkpoint.mark_file(sch)
    if not sch.is_file():
        return {"status": "incomplete", "reason": f"schematic not found: {sch}"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_orphans_removed")
    problem = checkpoint.output_dir_problem(src, out_dir, what="the orphan removal")
    if problem:
        return {"status": "error", "reason": problem}
    try:
        plan = _plan(src, sch, netlist_exporter)
    except si._Blocked as exc:
        return {"status": "blocked", "revision_token": None, "reason": str(exc)}
    except RawGeometryError as exc:
        return {"status": "blocked", "revision_token": None, "reason": f"the net names on the board cannot be read: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"could not plan the removal: {exc}"}
    base = {"orphans_removed": plan["removable"], "orphans_kept": plan["kept"], "scanned": plan["scanned"]}
    warning = {"warning": plan["doubt"]} if plan["doubt"] else {}  # first: it is to be read before the lists
    if not plan["removable"]:
        return {**warning, "status": "nothing_to_do", "revision_token": None, "reason": "no removable orphaned footprint", **base}
    payload = {"sch": str(Path(os.path.abspath(sch))), "out_dir": str(out_dir), "removable": plan["removable"],
               "sheets": plan["sheets"]}
    try:
        token = _PENDING.issue(src, payload, extra_files=(sch,))
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        **warning,
        "status": "proposed",
        "revision_token": token,
        "output_pcb": str(out_dir / src.name),
        "note": "creates a new board revision; the original is untouched. Call confirm_orphan_footprint_removal to apply.",
        **base,
    }


def _snapshot(root: Any) -> tuple[list[str], list[str]]:
    """(compact text of every footprint in order, of every other top-level node in order)."""
    fp, rest = [], []
    for n in root.children:
        (fp if n.name == "footprint" else rest).append(write_layer.serialise(n, compact=True))
    return fp, rest


def _write(src: Path, sch: Path, entry: dict, tmp: Path, netlist_exporter: Any) -> dict:
    tmp_pcb = checkpoint.copy_project(
        src, tmp, outputs=(f"{src.parent.name}_orphans_removed",), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES
    )
    try:  # against the copy: one consistent snapshot; the sheet files are looked for again where they lie
        plan = _plan(tmp_pcb, tmp / sch.name, netlist_exporter, originals=(src, sch), exclude=tmp)
    except si._Blocked as exc:
        raise checkpoint.Failed("blocked", str(exc)) from exc
    if plan["sheets"] != entry["sheets"]:
        raise checkpoint.Failed(
            "error",
            "a sheet file was added, changed or removed since the proposal was made: re-run propose_orphan_footprint_removal",
            note="nothing was written; the proposal is stale and its revision_token is spent",
            stale=True,
        )
    if plan["removable"] != entry["removable"]:
        raise checkpoint.Failed(
            "error",
            "the orphans that can be removed changed since the proposal was made: re-run propose_orphan_footprint_removal",
            note="nothing was written; the proposal is stale and its revision_token is spent",
            stale=True,
        )
    root = write_layer.load(tmp_pcb)
    gone = set(plan["removable"])
    drop = {id(f) for f in _footprints(root) if si._reference_of(f) in gone}
    if len(drop) != len(gone):
        raise checkpoint.Failed("error", f"expected to remove {len(gone)} footprint(s) and found {len(drop)}: nothing was written")
    kept_fp = [write_layer.serialise(f, compact=True) for f in _footprints(root) if id(f) not in drop]
    rest = _snapshot(root)[1]
    root.children[:] = [c for c in root.children if id(c) not in drop]  # the write layer's low-level path
    write_layer.save(root, tmp_pcb)
    return {"pcb": tmp_pcb, "gone": sorted(gone), "kept_fp": kept_fp, "rest": rest}


def _verify(tmp: Path, state: dict) -> dict:
    """From a fresh parse of the saved file: exactly the planned footprints are gone, every other
    footprint and every other top-level node is unchanged."""
    pcb: Path = state["pcb"]
    try:
        fresh = write_layer.load(pcb)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(
            f"CRITICAL: file failed to re-parse: {exc}", [checkpoint.mismatch(pcb.name, "board", "a board that parses", str(exc))]
        ) from exc
    fp, rest = _snapshot(fresh)
    refs = {si._reference_of(f) for f in _footprints(fresh)}
    leftover = sorted(set(state["gone"]) & refs)
    if leftover:
        raise checkpoint.NotVerified(
            f"CRITICAL: orphan(s) still on the board: {leftover}",
            [checkpoint.mismatch(pcb.name, "footprint set", "without " + ", ".join(state["gone"]), sorted(refs))],
        )
    if fp != state["kept_fp"]:
        raise checkpoint.NotVerified(
            f"CRITICAL: footprints after reload are not exactly the kept ones ({len(fp)} found, {len(state['kept_fp'])} expected)",
            [checkpoint.mismatch(pcb.name, "kept footprints", len(state["kept_fp"]), len(fp))],
        )
    if rest != state["rest"]:
        raise checkpoint.NotVerified(
            "CRITICAL: a top-level node other than a footprint changed",
            [checkpoint.mismatch(pcb.name, "other top-level nodes", len(state["rest"]), len(rest))],
        )
    return {"orphans_removed": state["gone"]}


def confirm_orphan_footprint_removal(pcb_path: str | Path, revision_token: str, *, netlist_exporter: Any = None) -> dict:
    """Apply a proposal onto a new revision, reload it and verify before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    sch, out_dir = Path(entry["sch"]), Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the orphan removal")
    if problem:
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=lambda tmp: _write(src, sch, entry, tmp, netlist_exporter),
        verify=_verify,
        success="removed",
        before_verified="orphan removal failed before a revision was verified",
        note=_KEPT,
    )
    if built.get("stale"):
        _PENDING.spend(revision_token)
    if built["status"] == "removed":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["verified"] = "reloaded from disk: the planned footprints are gone, nothing else changed"
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
    return built

