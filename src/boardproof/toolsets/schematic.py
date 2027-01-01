"""Schematic toolset: symbol placement, wiring, labels, footprint
assignment, annotation fixing, and connectivity checking.

Per docs/ARCHITECTURE.md's two-API split: uses the high-level
`kicad_tools.schematic.models.schematic.Schematic` builder for
authoring (its `add_symbol`/`add_wire`/`add_label`/etc. also work fine
against an *existing* schematic loaded via `.load()`, not just a blank
one -- confirmed by inspection, 2026-09-02), and the low-level
`kicad_tools.schema.Schematic` for read-only inspection (connectivity
checking).

Every tool is batch-oriented (accepts a list of specs), never
one-item-per-call, per this project's standing convention. Every tool
is evidence-gated: a failure is reported as `{"status": "incomplete"/
"error", "reason": ...}`, never raised past the tool boundary.
"""

from __future__ import annotations

import contextlib
import dataclasses
import enum
import inspect
import io
import json
import math
import os
import re
import secrets
import tempfile
import threading
from pathlib import Path
from collections.abc import Mapping
from typing import Any

from mcp.server.mcpserver import MCPServer

from boardproof import connectivity_check, label_stubs, output_detail, outside_changes, pin_wiring, power_values, spec_check, symbol_libs, version_reading, write_layer
from boardproof.kicad_cli import ensure_kicad_cli_on_path, find_kicad_cli
from boardproof import kicad_cli

_symbol_dir_checked = False


def _ensure_kicad_symbol_dir_set() -> None:
    """Point kicad_tools at KiCad's standard symbol libraries (power:GND,
    Device:R, etc.) via the KICAD_SYMBOL_DIR env var it already honors.

    Upstream gap found 2026-09-02: kicad_tools.schematic.grid's
    get_symbol_search_paths() has platform defaults for macOS, Linux, and
    user-local dirs, but NONE for Windows -- so on this OS, adding any
    stock-library symbol (add_symbol("power:GND", ...), "Device:C", etc.)
    to a freshly-created Schematic fails with "Library not found", since
    there's no local_symbol_libs set and the global fallback search finds
    nothing. Worked around here (can't edit kicad_cli.py from this
    ticket's scope) by deriving the symbols dir from the same
    already-working find_kicad_cli() resolution used elsewhere in this
    project, rather than duplicating KiCad-install-path detection.
    Candidate for an upstream PR per docs/ARCHITECTURE.md's contribution policy.
    """
    global _symbol_dir_checked
    if _symbol_dir_checked or os.environ.get("KICAD_SYMBOL_DIR"):
        return
    _symbol_dir_checked = True
    try:
        cli_path = find_kicad_cli()
    except Exception:  # noqa: BLE001 - best-effort; let the real error surface downstream if this fails
        return
    symbol_dir = cli_path.parent.parent / "share" / "kicad" / "symbols"
    if symbol_dir.is_dir():
        os.environ["KICAD_SYMBOL_DIR"] = str(symbol_dir)


def _to_jsonable(value: Any) -> Any:
    """Recursively convert kicad_tools result objects into JSON-safe values.

    Duplicated from toolsets/verification.py's helper of the same name
    (not shared, to keep this ticket's file-ownership scope clean while
    other work lands in parallel) -- worth deduping into a shared
    boardproof._jsonable module later.
    """
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, (list, tuple, set)):
        return [_to_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    if hasattr(value, "x") and hasattr(value, "y") and not isinstance(value, (str, bytes)):
        return {"x": value.x, "y": value.y}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


# kicad_tools 0.25's run_fix_annotation counts every symbol whose library entry carries the
# (power) flag as a power symbol and renumbers 33 references of the unmodified complex_hierarchy
# demo; 0.24.0 counts only `power:` ids and changes none (issue 35). fix_annotation keeps the
# 0.24.0 rule by pinning the library's predicate for the length of one call, and checks the
# library's own dry-run plan against the stock rule before it writes.
_STOCK_POWER_PREFIX = "power:"
_pin_lock = threading.Lock()


def _stock_power_predicate(sym: dict) -> bool:
    return str(sym.get("lib_id", "")).startswith(_STOCK_POWER_PREFIX)


_TAKEN_PREFIX = "taken:"


def _taken_aware(original: Any, taken: frozenset[str]) -> Any:
    """``build_rename_plan`` that also knows the references symbols outside the stock rule hold (issue 184).

    The library plans from the power symbols its predicate selects, so a number a project-library power symbol
    (or any other unit) already holds looks free and a stock symbol was renumbered onto it. Each taken
    ``#PWR``/``#FLG`` reference goes in front of the list as a stand-in stock symbol: the first holder keeps its
    number and reserves it, the real stock symbols get another one. A stand-in is never part of the plan."""
    def build(ordered: list[dict]) -> dict:
        stand_ins = [
            {"reference": ref, "lib_id": "power:PWR_FLAG" if ref.startswith("#FLG") else "power:GND",
             "uuid": f"{_TAKEN_PREFIX}{i}"}
            for i, ref in enumerate(sorted(taken)) if re.fullmatch(r"#(PWR|FLG)\d{2,}", ref)
        ]
        plan = original(stand_ins + ordered)
        return {uid: v for uid, v in plan.items() if not str(uid).startswith(_TAKEN_PREFIX)}

    return build


@contextlib.contextmanager
def _stock_power_rule(module: Any, taken: frozenset[str] = frozenset()):
    """Pin ``module._is_power_symbol`` to the stock-library rule (and make the plan avoid ``taken``
    references); yields False (and pins nothing) when the installed kicad_tools has no such attribute.
    Restored on exit."""
    with _pin_lock:
        original = getattr(module, "_is_power_symbol", None)
        if original is None:
            yield False
            return
        module._is_power_symbol = _stock_power_predicate
        builder = getattr(module, "build_rename_plan", None)
        if builder is not None and taken:
            module.build_rename_plan = _taken_aware(builder, taken)
        try:
            yield True
        finally:
            module._is_power_symbol = original
            if builder is not None:
                module.build_rename_plan = builder


def _held_by_others(tree: Any) -> frozenset[str]:
    """Every reference a placed unit of the tree holds in a use, except the stock power symbols' own."""
    from boardproof import sheet_tree

    stock = _stock_power_uuids(tree)
    return frozenset(r["ref"] for r in sheet_tree.placed_instances(tree) if r["uuid"] not in stock)


def _dry_run_plan(run: Any, path: Path, capture: io.StringIO) -> int:
    """The library's dry run (JSON plan into ``capture``, kept out of the server's stdout)."""
    with contextlib.redirect_stdout(capture):
        return run(path, dry_run=True, backup=False, format="json")


def _stock_power_uuids(tree: Any) -> set[str]:
    """uuids of the placed symbols, on every sheet of ``tree``, whose lib_id is in the stock power: library."""
    out: set[str] = set()
    for sheet in tree.files:
        for node in write_layer.load(sheet).children:
            if node.is_atom or node.name != "symbol":
                continue
            lib_id, uuid = node.find("lib_id"), node.find("uuid")
            if lib_id is not None and uuid is not None and str(lib_id.children[0].value).startswith(
                _STOCK_POWER_PREFIX
            ):
                out.add(str(uuid.children[0].value))
    return out


def _annotation_left(tree: Any) -> list[dict]:
    """References still wrong after fix_annotation (issue 184): a placed unit whose reference ends in ``?``
    (``unannotated``) and a reference two units of the tree share with the same unit number or another
    library symbol (``duplicate``). kicad-cli 10.0.7's ERC reports neither, so this is the only reading."""
    from boardproof import sheet_tree

    records = sheet_tree.placed_instances(tree)
    out: list[dict] = []
    by_ref: dict[str, list[dict]] = {}
    for rec in records:
        by_ref.setdefault(rec["ref"], []).append(rec)
    for ref, group in sorted(by_ref.items()):
        if ref.endswith("?"):
            kind = "unannotated"
        elif len({r["unit"] for r in group}) < len(group) or len({r["lib_id"] for r in group}) > 1:
            kind = "duplicate"
        else:
            continue
        out.append({"reference": ref, "kind": kind,
                    "at": [{"sheet": r["sheet"], "uuid": r["uuid"], "unit": r["unit"]} for r in group]})
    return out


def _per_use_plan(records: list[dict], held: set[str]) -> dict[tuple[str, str], str]:
    """New references for the later uses of a reused sheet: {(symbol uuid, use path): reference}.

    A part of a sheet file (its reference there, every unit) that carries the same reference at several uses
    keeps it at the first use in tree order; each later use gets the prefix with the lowest number no placed
    symbol holds, the same for every unit of the part at that use (KiCad's SCH_REFERENCE_LIST::
    ReannotateDuplicates keeps the first and takes the first unused number the same way). Power symbols (#),
    unannotated references (?) and a duplicate of two different symbols are not touched here."""
    paths: dict[tuple[str, str], list[str]] = {}  # (sheet, reference) -> its use paths, in tree order
    for rec in records:
        ref = rec["ref"]
        if not ref or ref.startswith("#") or ref.endswith("?"):
            continue
        uses = paths.setdefault((rec["sheet"], ref), [])
        if rec["path"] not in uses:
            uses.append(rec["path"])
    taken = set(held)
    new_ref: dict[tuple[str, str, str], str] = {}  # (sheet, reference, later path) -> new reference
    bad = _merged_parts(records)
    for (sheet, ref), uses in paths.items():
        if ref in bad:  # two different parts share it: left to annotation_left, never renumbered into one
            continue
        prefix = re.sub(r"\d+$", "", ref)
        for path in uses[1:]:
            n = 1
            while f"{prefix}{n}" in taken:
                n += 1
            taken.add(f"{prefix}{n}")
            new_ref[(sheet, ref, path)] = f"{prefix}{n}"
    return {(r["uuid"], r["path"]): new_ref[(r["sheet"], r["ref"], r["path"])]
            for r in records if (r["sheet"], r["ref"], r["path"]) in new_ref}


def _merged_parts(records: list[dict]) -> set[str]:
    """References that at one use stand for more than one part: units with another lib_id or a unit number
    twice. One part's units share lib_id (a lib_name may differ, as _plain_lib_id) and have distinct units."""
    at: dict[tuple[str, str], list[dict]] = {}
    for rec in records:
        at.setdefault((rec["path"], rec["ref"]), []).append(rec)
    return {ref for (_path, ref), group in at.items()
            if len({r["lib_id"] for r in group}) > 1 or len({r["unit"] for r in group}) < len(group)}


def _annotate_uses(root: Path) -> dict:
    """Write ``_per_use_plan`` into the instance entries through sheet_rename's checked run (lock, scratch
    netlist, reload compare, byte restore). The netlist after, with every new reference mapped back to its
    old one, must equal the netlist before, and must hold each annotated reference once."""
    from collections import Counter

    from boardproof import sheet_editing, sheet_rename, sheet_tree
    from boardproof.sheet_authoring import SheetAuthoringError

    def plan(session: Any, before: dict, before_components: list[dict]) -> dict:
        tree = session.tree
        records = sheet_tree.placed_instances(tree, tree.root.stem)
        planned = _per_use_plan(records, {r["ref"] for r in records})
        by_rel = {tree.rel(f): f.resolve() for f in tree.files}
        back: dict[str, str] = {}
        units = []
        for rec in records:
            new = planned.get((rec["uuid"], rec["path"]))
            if new is None:
                continue
            if rec["unproven_paths"] or rec["live_entries"] or rec["stale_only"] == "yes":
                raise SheetAuthoringError(
                    "instance_data_unproven",
                    f"the instance data of {rec['ref']!r} on {rec['sheet']} at the use {rec['path']} cannot be proven to be "
                    f"the entry KiCad reads ({rec['unproven_paths'] or rec['live_entries'] or 'no entry at this use'}); "
                    "no per-use reference was written", sheet=rec["sheet"], uuid=rec["uuid"], path=rec["path"])
            file = by_rel[rec["sheet"]]
            symbol = next((s for s in sheet_rename._kids(session.news[file], "symbol") if sheet_editing._uuid(s) == rec["uuid"]), None)
            entry = sheet_rename._instance_entry(symbol, rec["path"]) if symbol is not None else None
            refs = entry.find_children("reference") if entry is not None else []
            if len(refs) != 1:
                raise SheetAuthoringError(
                    "instance_data_unproven",
                    f"{rec['ref']!r} on {rec['sheet']} has no single (reference ..) instance entry at the use {rec['path']}; "
                    "no per-use reference was written", sheet=rec["sheet"], uuid=rec["uuid"], path=rec["path"])
            write_layer.set_string(refs[0], 0, new)  # the Reference property stays: it is the first use's text
            session.touch(file, symbol)
            back[new] = rec["ref"]
            units.append({"sheet": rec["sheet"], "uuid": rec["uuid"], "unit": rec["unit"], "sheet_use": rec["path"],
                          "old": rec["ref"], "new": new})

        body: dict[str, Any] = {"per_use": {"count": len(units), "units": units[:20]}}
        sheet_rename._add_condition_warning(body, tree)

        def verify(sess: Any, changed: list[Path], b_nets: dict, b_comp: list[dict]) -> None:
            if not changed:
                return
            after, after_comp = sheet_rename._nets_and_components(sess.tree, {f: sess.news[f] for f in changed})
            mapped = {frozenset((back.get(r, r), p) for r, p in nodes) for nodes in after.values()}
            problems = []
            # per symbol and use, not kicad-cli's components: its netlist lists a reference once even when two
            # parts carry it, so a merge is seen only here (review B1)
            parsed = {f.resolve(): sess.news[f] for f in changed}
            written = sheet_tree.placed_instances(sheet_tree.walk(sess.tree.root, parsed), sess.tree.root.stem)
            touched = set(back) | set(back.values())
            merged = sorted(_merged_parts([r for r in written if r["ref"] in touched]))
            spread = sorted(ref for ref in back if len({r["path"] for r in written if r["ref"] == ref}) > 1)
            if merged or spread:
                problems.append(f"the written sheets give one reference to more than one part: {merged + spread}")
            if any(planned.get((r["uuid"], r["path"]), r["ref"]) != r["ref"] for r in written):
                problems.append("a symbol does not carry its planned reference at its use")
            if mapped != set(b_nets.values()):
                problems.append("a net holds other pins than before, with the new references mapped back")
            # a set, not a multiset: kicad-cli 10.0.7 lists a multi-unit part duplicated across uses once (measured)
            if set(sheet_rename._comp_table(after_comp, back)) != set(sheet_rename._comp_table(b_comp)):
                problems.append("the components (value, fields) of the netlist are not the components before")
            counts = Counter(c["ref"] for c in after_comp)
            dup = sorted(r for r in back if counts[r] > 1)  # new references only, as spread
            if dup:
                problems.append(f"the netlist still holds the reference(s) {dup} more than once")
            if problems:
                raise SheetAuthoringError(
                    "write_not_verified", "the per-use annotation is not shown by the result: " + "; ".join(problems)
                    + "; no per-use reference was written (the power-symbol repairs of this call stay written; "
                    "the sheets before the call are in backup_dir)", differences=problems)
            # named, not refused: the repair needs new references, and an automatic net name is made from one
            data = sheet_rename._project_data(sess.tree)
            renames = sheet_rename._auto_renames(b_nets, after, back)
            sheet_rename._add_judgement(body, sheet_rename.judge_net_rules(renames, b_nets, after, data, data, refuse=False))

        return {"result": body, "verify": verify}

    return sheet_rename._guarded(str(root), None, False, plan)


def _fix_annotation_plan(run: Any, path: Path, tree: Any, taken: frozenset[str] = frozenset()) -> dict | None:
    """Dry-run the library under the pin and refuse when it plans a rename outside the stock rule.

    Returns None when every planned rename names a stock ``power:`` symbol, else the refusal dict."""
    from kicad_tools.cli import sch_fix_annotation as module

    captured = io.StringIO()
    with _stock_power_rule(module, taken) as pinned:
        if not pinned:
            return {
                "status": "incomplete",
                "error": "fix_annotation_unpinnable",
                "reason": "the installed kicad_tools has no _is_power_symbol predicate in cli.sch_fix_annotation "
                "to restrict to the stock power: library; nothing was written",
            }
        exit_code = _dry_run_plan(run, path, captured)
    if exit_code != 0:
        return _incomplete(f"run_fix_annotation dry run exited with code {exit_code}")
    try:
        plan = json.loads(captured.getvalue())
        renames = plan["renames"]
    except (ValueError, KeyError, TypeError):
        return _incomplete("could not read run_fix_annotation's dry-run plan; nothing was written")
    stock = _stock_power_uuids(tree)
    strays = [r for r in renames if str(r.get("uuid")) not in stock]
    if not strays:
        return None
    return {
        "status": "incomplete",
        "error": "fix_annotation_out_of_scope",
        "reason": "kicad_tools planned to renumber references of symbols outside the stock power: library "
        f"({len(strays)}); fix_annotation changes only stock power symbols' references. Nothing was written.",
        "out_of_scope": {"count": len(strays), "items": strays[:20]},
    }



@contextlib.contextmanager
def _check_repair_writes(module: Any, tree: Any):
    """fix_annotation writes in two phases, so every sheet of BOTH is checked for read-only, linked and
    meanwhile changed (issue 857: kicad_tools writes them in place, past the write layer) before
    the first write (issue 534): the sheets the per-use step will renumber, and the sheets the
    library's repair is about to write, read from the file map it builds before writing. A library
    without that step has every sheet checked. Use inside ``_stock_power_rule`` (it holds the pin lock)."""
    from boardproof import sheet_tree

    records = sheet_tree.placed_instances(tree, tree.root.stem)
    planned = _per_use_plan(records, {r["ref"] for r in records})
    per_use_rels = {r["sheet"] for r in records if (r["uuid"], r["path"]) in planned}
    per_use = [f for f in tree.files if tree.rel(f) in per_use_rels]
    original = getattr(module, "_apply_plan_to_texts", None)
    if original is None:
        write_layer.check_not_read_only(*map(tree.named, tree.files))
        yield
        return

    def checked(*args: Any, **kwargs: Any) -> Any:
        modified = original(*args, **kwargs)
        write_layer.check_not_read_only(*map(tree.named, (*modified, *per_use)))
        return modified

    module._apply_plan_to_texts = checked
    try:
        yield
    finally:
        module._apply_plan_to_texts = original


_LINK_SENTENCE = (
    "A file this call (for a propose: its confirm) would write that is a symbolic link is refused, nothing written, also in a "
    "dry run: linked_file (linked_board for a board), or the code of a check that comes first (sheet_tree_incomplete, drift_detected)."
)


def _incomplete(reason: str, **extra: Any) -> dict:
    return {"status": "incomplete", "reason": reason, **extra}


def _carriage_returns(value: Any, where: str) -> list[str]:
    """Paths (``specs[0].text``) of every input string that holds a carriage return.

    kicad_tools up to 0.24.0 writes a CR inside a string raw and its parser reads it back as a line feed, so
    the text would not survive. Since issue 216 ``_schematic_text`` lays the text out through the write layer,
    which writes the CR as the escape backslash-r (KiCad loads and keeps it, measured on 10.0.7), so a CR no
    longer reaches the file raw. The up-front refusal stays as the guard for user text (a CR in a label or
    value is not wanted); the check in ``_write_schematic_utf8`` is a backstop against a regression of the
    serialiser.
    """
    if isinstance(value, str):
        return [where] if "\r" in value else []
    if isinstance(value, dict):
        return [hit for key, item in value.items() for hit in _carriage_returns(item, f"{where}.{key}")]
    if isinstance(value, (list, tuple)):
        return [hit for i, item in enumerate(value) for hit in _carriage_returns(item, f"{where}[{i}]")]
    return []


def _refuse_carriage_returns(value: Any, where: str) -> dict | None:
    hits = _carriage_returns(value, where)
    if not hits:
        return None
    return _incomplete(
        f"carriage return in {', '.join(hits)}: a raw carriage return is refused in schematic text (use a plain "
        "line break or a space instead); nothing was written"
    )


def _root_sheet_hint(tree: Any) -> str:
    """For a tree with a sheet file outside the folder of its root: what to call instead (issue 616). These tools take that
    folder as the project's, which is wrong for a child sheet in a subfolder."""
    from boardproof import sheet_authoring

    if not any(p.startswith("sheet file outside the project: ") for p in tree.problems):
        return ""
    here = tree.root.resolve()
    roots = [str(r) for r, _t in sheet_authoring.discover_projects(tree.root)["contains"] if Path(r).resolve() != here]
    return (f". This tool takes the folder of the sheet it gets as the project folder, and {tree.root.name} is a child sheet: call it on "
            f"the project's root sheet, {' or '.join(roots)}" if roots else
            f". This tool takes the folder of the sheet it gets as the project folder: if {tree.root.name} is a child sheet, call it on the "
            "project's root sheet")


def _sheet_tree_refusal(tree: Any, *, kicad_tools_writes: bool) -> dict | None:
    """Why a tool must not run on the project ``tree`` describes (build ticket 26), or None.

    kicad_tools' own hierarchy walk (``sch_set_footprint._collect_schematic_files``,
    0.20.0 and 0.23.0) follows only ``Sheetfile`` and skips a missing sheet without a word,
    so a tool that lets kicad_tools write refuses a tree with a problem or with a sheet
    reached only through KiCad 6's ``Sheet file`` key, before anything is written."""
    if tree.problems:
        return _incomplete(
            f"the sheet tree from {tree.root.name} is incomplete: " + "; ".join(tree.problems) + _root_sheet_hint(tree), **tree.report()
        )
    if kicad_tools_writes and tree.legacy_files:
        names = ", ".join(tree.rel(f) for f in tree.legacy_files)
        return _incomplete(
            f"kicad_tools follows only the 'Sheetfile' key, so it would skip {names} (reached through "
            "KiCad 6's 'Sheet file' key); nothing was written. Saving the project once in KiCad 7 "
            "or later rewrites the key.",
            **tree.report(),
        )
    return None


BACKUP_DIR_ENV = "BOARDPROOF_BACKUP_DIR"


def backup_root() -> Path:
    """Where schematic backups go: ``$BOARDPROOF_BACKUP_DIR``, else a durable per-user data
    directory, not the temp directory (which the OS may clear):
    ``%LOCALAPPDATA%\\boardproof\\schematic-backups`` on Windows,
    ``$XDG_DATA_HOME/boardproof/schematic-backups`` (default ``~/.local/share``) elsewhere.
    Nothing is created here; a root inside the project is refused by ``_backup_root_refusal``."""
    override = os.environ.get(BACKUP_DIR_ENV)
    if override:
        root = Path(override)
    elif os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        root = Path(os.environ["LOCALAPPDATA"]) / "boardproof" / "schematic-backups"
    else:
        data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        root = Path(data) / "boardproof" / "schematic-backups"
    return root


def _backup_root_refusal(tree: Any) -> dict | None:
    """A backup root inside the project (or the project directory itself) would put copies
    of the sheets where a directory scan takes them for live sheets, the stray copies of
    build ticket 26: refused before anything is written."""
    root = backup_root().resolve()
    project = tree.project_dir
    if root == project or project in root.parents:
        return _incomplete(
            f"the backup directory {root} is inside the project {project}: its copies would be stray "
            f"sheets; nothing was written. Point {BACKUP_DIR_ENV} outside the project.",
            **tree.report(),
        )
    return None


def _backup_outside_project(tree: Any) -> Path:
    """Copy every sheet of ``tree`` to a new directory under ``backup_root()`` and return it.
    kicad_tools' own backups (``<stem>_backup_<time>.kicad_sch``) land beside the sheet,
    inside the project, where any directory scan would take them for a live sheet."""
    import shutil
    import tempfile
    import time

    if (refused := _backup_root_refusal(tree)) is not None:  # callers check first; never write inside
        raise RuntimeError(refused["reason"])
    root = backup_root()
    root.mkdir(parents=True, exist_ok=True)
    target = Path(tempfile.mkdtemp(prefix=f"{tree.root.stem}-{time.strftime('%Y%m%d_%H%M%S')}-", dir=root))
    for sheet in tree.files:
        dest = target / tree.rel(sheet)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sheet, dest)
    return target


class FootprintWriteNotVerified(RuntimeError):
    """A sheet ``assign_footprints`` wrote did not reload as the tree it serialised.
    ``mismatches`` lists each footprint that did not land (file, symbol uuid, references,
    expected, actual); ``write_check`` is ``_self_check.reload_differences`` of the sheet."""

    def __init__(self, message: str, mismatches: list[dict[str, Any]], write_check: dict) -> None:
        super().__init__(message)
        self.mismatches = mismatches
        self.write_check = write_check


@dataclasses.dataclass
class _FootprintStage:
    """What ``_stage_footprints`` found: ``refused`` (a mapping KiCad cannot hold, nothing may
    be written), ``changed`` (sheet, in-memory root, ``{uuid: (id, references)}`` set there)
    and ``reasons`` (per reference that cannot be set, why)."""

    refused: list[str]
    changed: list[tuple[Path, Any, dict[str, tuple[str, list[str]]]]]
    reasons: dict[str, str]


def _times(n: int) -> str:
    return {1: "once", 2: "twice"}.get(n, f"{n} times")


def _symbol_uuid(node: Any) -> str:
    found = node.find("uuid")
    return str(found.children[0].value) if found is not None and found.children else ""


def _footprint_of(node: Any) -> Any:
    """The ``(property "Footprint" ...)`` node of a placed symbol, or None."""
    for p in node.children:
        if not p.is_atom and p.name == "property" and len(p.children) >= 2 and p.children[0].value == "Footprint":
            return p
    return None


def _stage_footprints(tree: Any, mapping: dict[str, str]) -> _FootprintStage:
    """Set, in memory, the ``Footprint`` property of every placed symbol an instance reference
    of which is a key of ``mapping``, on each sheet of ``tree`` loaded through the write layer
    (build ticket 25). Nothing is written here.

    A key is resolved through the symbol's ``(instances (project (path P (reference R))))``
    entries for the paths the sheet tree uses (``sheet_tree.placed_instances``), never through
    its ``Reference`` property: on a sheet used twice that property holds the first use's
    reference only (fix round 2, delta review 1 blocker 1). KiCad keeps one ``Footprint`` per
    symbol, shared by every use of the sheet, so a mapping that names only some of a symbol's
    instances, or gives them different ids, would change an instance it does not name or
    cannot hold: both are refused by name. Every unit of a multi-unit part is its own placed
    symbol with its own property, and each is set.

    The id is a typed string atom (``write_layer.set_string``), so the layer's serialiser
    escapes it: a backslash stays a backslash. kicad_tools' ``run_set_footprint`` used it as a
    ``re.sub`` replacement template (``\\n`` became a raw LF, ``\\g<0>`` inserted the match),
    and read and wrote each sheet with universal newlines (a raw CR already in a string became
    a raw LF): either dropped a sub-sheet from the design with exit 0. ``write_layer.load``
    reads without newline translation, so every other value of the sheet survives. Raises
    ``write_layer.InvalidStringError`` for an id the layer refuses (a control character)."""
    from boardproof import sheet_tree, write_layer

    instances: dict[tuple[str, str], list[str]] = {}  # (sheet, symbol uuid) -> its references
    for record in sheet_tree.placed_instances(tree):
        refs = instances.setdefault((record["sheet"], record["uuid"]), [])
        if record["ref"] not in refs:
            refs.append(record["ref"])
    uses: dict[str, int] = {}
    for sheet, _ in tree.uses:
        uses[tree.rel(sheet)] = uses.get(tree.rel(sheet), 0) + 1

    refused: list[str] = []
    targets: dict[str, dict[str, tuple[str, list[str]]]] = {}
    found: set[str] = set()
    for (sheet, uuid), refs in instances.items():
        named = [r for r in refs if r in mapping]
        if not named:
            continue
        found.update(named)
        where = f"sheet {Path(sheet).stem} used {_times(uses.get(sheet, 1))}"
        ids = sorted({mapping[r] for r in named})
        if left_out := [r for r in refs if r not in mapping]:
            what = "both" if len(refs) == 2 else "all of them"
            refused.append(
                f"{', '.join(named)} {'shares' if len(named) == 1 else 'share'} its symbol with "
                f"{', '.join(left_out)} ({where}): map {what} to the same id"
            )
        elif len(ids) > 1:
            refused.append(
                f"{' and '.join(refs)} share one symbol ({where}), which holds one footprint, but the "
                f"mapping gives them {', '.join(repr(i) for i in ids)}: map them to the same id"
            )
        else:
            targets.setdefault(sheet, {})[uuid] = (ids[0], refs)
    reasons = {ref: "no placed instance in the sheet tree has this reference" for ref in mapping if ref not in found}
    if refused:
        return _FootprintStage(list(dict.fromkeys(refused)), [], reasons)  # a part's units repeat it

    changed: list[tuple[Path, Any, dict[str, tuple[str, list[str]]]]] = []
    for sheet in tree.files:
        wanted = targets.get(tree.rel(sheet))
        if not wanted:
            continue
        root = write_layer.load(sheet)
        setting: dict[str, tuple[str, list[str]]] = {}
        for node in root.children:
            if node.is_atom or node.name != "symbol" or node.find("lib_id") is None:
                continue  # placed symbols only; lib_symbols holds the library copies
            if (uuid := _symbol_uuid(node)) not in wanted:
                continue
            footprint_id, refs = wanted[uuid]
            if (footprint := _footprint_of(node)) is None:
                reasons.update(dict.fromkeys(refs, "the symbol has no Footprint property"))
            elif footprint.children[1].value != footprint_id:
                write_layer.set_string(footprint, 1, footprint_id)
                setting[uuid] = (footprint_id, refs)
        if setting:
            changed.append((sheet, root, setting))
    return _FootprintStage([], changed, reasons)


def _other_uses(path: Path, tree: Any, mapping: dict[str, str]) -> tuple[dict | None, dict | None]:
    """(the keys for the answer, None) or (None, the refusal) for the symbols the mapping names (issue 892). Refused: the
    parts cannot be proven (``sheet_uses``), or the call is on a child sheet that a project uses more often than the call,
    which reads it as its own root, sees. The references of other projects are named, not asked for."""
    from boardproof import sheet_authoring, sheet_editing, sheet_tree, sheet_uses

    own: dict[str, dict[str, list[str]]] = {}
    for record in sheet_tree.placed_instances(tree):
        own.setdefault(record["sheet"], {}).setdefault(record["uuid"], []).append(record["ref"])
    child = sheet_uses.was_a_child(path)  # a root is the caller's own project; a child given alone is not
    said: dict = {}
    for sheet in tree.files:
        symbols = own.get(tree.rel(sheet), {})
        if not any(ref in mapping for refs in symbols.values() for ref in refs):
            continue
        uses = sheet_uses.parts_of(sheet, None if child else str(path))
        touched = {sheet_editing._uuid(n): n for n in write_layer.load(sheet).find_children("symbol")  # noqa: SLF001
                   if any(ref in mapping for ref in symbols.get(sheet_editing._uuid(n), []))}  # noqa: SLF001
        try:
            keys = sheet_editing.shared_keys(sheet, None, touched, set(), uses=uses)
        except sheet_authoring.SheetAuthoringError as exc:
            return None, _incomplete(str(exc), error=exc.code, **tree.report())
        seen = sum(1 for used, _path in tree.uses if used.resolve() == sheet.resolve())
        more_often = [r for r, n in uses.uses_by_root.items() if n > seen] if child else []
        for uuid in touched:
            refs, theirs = symbols[uuid], uses.parts.get(uuid, [])
            if (more := sorted(set(theirs) - set(refs))) and more_often:
                roots = ", ".join(str(r) for r in more_often)
                return None, _incomplete(
                    f"{', '.join(dict.fromkeys(refs))} on {tree.rel(sheet)} is also {', '.join(more)} in {roots}: one symbol "
                    f"holds one footprint, so call assign_footprints on {roots} and name every reference it has there; "
                    "nothing was written", error="sheet_used_elsewhere", **tree.report())
        sheet_editing.merge_shared_keys(said, keys)
    return said, None


def _footprint_warnings(tree: Any, assigned: dict[str, str]) -> dict:
    """``warnings`` naming each assigned footprint id that no library found here holds (issue 892)."""
    from boardproof import board_outline

    missing = [f"{ref}: no footprint library found here has {fp!r}; it is written as given" for ref, fp in sorted(assigned.items())
               if fp and board_outline.footprint_file(fp, tree.root.parent) is None]
    return {"warnings": missing[:20]} if missing else {}


def _writable(text: str) -> bool:
    """Whether the write layer takes ``text`` as a new string value."""
    from boardproof import write_layer

    try:
        write_layer.check_text(text)
    except write_layer.InvalidStringError:
        return False
    return True


def _save_footprint_sheet(sheet: Path, root: Any, setting: dict[str, tuple[str, list[str]]], label: str) -> None:
    """Save one sheet ``_stage_footprints`` changed (``setting``: uuid to (id, references))
    through the write layer. Before the move, the temporary file is reloaded and must
    serialise exactly as the tree did (self-check, decision 4); otherwise
    ``FootprintWriteNotVerified`` with the mismatches and ``sheet`` is untouched. ``label`` is
    the sheet's path in the tree, for the mismatch list."""
    from boardproof import _self_check, write_layer

    expected = write_layer.serialise(root, compact=True)

    def verify(written: Path) -> None:
        reloaded = write_layer.load(written)
        if write_layer.serialise(reloaded, compact=True) == expected:
            return
        source = write_layer.load(sheet)

        def set_here(tree: Any) -> list[Any]:
            return [n for n in tree.children if not n.is_atom and n.name == "symbol" and _symbol_uuid(n) in setting]

        landed = {_symbol_uuid(n): _footprint_of(n) for n in set_here(reloaded)}
        mismatches = []
        for uuid, (footprint_id, refs) in setting.items():
            prop = landed.get(uuid)
            actual = None if prop is None else str(prop.children[1].value)
            if actual != footprint_id:
                mismatches.append(
                    {"file": label, "symbol": uuid, "references": refs, "expected": footprint_id, "actual": actual}
                )
        write_check = _self_check.reload_differences(
            source=source, removed=set_here(source), written=set_here(root), memory=root, reloaded=reloaded
        )
        raise FootprintWriteNotVerified(
            f"{label} did not reload as the tree that was serialised: " + (_self_check.describe(write_check) or "text differs"),
            mismatches,
            write_check,
        )

    write_layer.save(root, sheet, verify=verify)


def _node_names(node: Any) -> dict[str, int]:
    """How many list nodes of each name ``node`` holds, itself included, at any depth."""
    counts: dict[str, int] = {}
    stack = [node]
    while stack:
        current = stack.pop()
        if current.is_atom:
            continue
        counts[current.name] = counts.get(current.name, 0) + 1
        stack.extend(current.children)
    return counts


def _old_format_refusal(path: Path) -> dict | None:
    """The refusal for a sheet the builder tools would rewrite from kicad_tools' model, or None.

    kicad_tools 0.24.0's ``Schematic.load`` keeps a sheet's source only when its raw
    ``(version N)`` is at least ``KICAD_SCH_FORMAT_VERSION`` (20231120, KiCad 8); an older
    sheet (or one without a readable version) is regenerated wholesale from the model and
    restamped (``io_mixin.load``, kept so deliberately upstream). On vme-wren's KiCad 7 sheet
    that dropped every bus, bus entry and text box, most symbol fields, title-block comments
    and stroke widths (build ticket 38). ``would_drop`` is how many nodes of each name the
    in-memory regeneration has fewer of than the file; nothing is written here."""
    from kicad_tools.core.version import KICAD_SCH_FORMAT_VERSION
    from kicad_tools.schematic.models.schematic import Schematic

    from boardproof import write_layer

    try:
        root = write_layer.load(path)
    except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
        return _incomplete(f"could not read {path.name}: {exc}; nothing was written")
    node = root.find("version")
    try:
        version = int(str(node.children[0].value))
    except (AttributeError, IndexError, ValueError):
        version = 0
    if version >= KICAD_SCH_FORMAT_VERSION:
        return None
    try:
        regenerated = write_layer.parse_string(write_layer.load_model(Schematic, path).to_sexp())
        after, before = _node_names(regenerated), _node_names(root)
        would_drop = {name: n - after.get(name, 0) for name, n in before.items() if n > after.get(name, 0)}
        would_drop = dict(sorted(would_drop.items(), key=lambda item: (-item[1], item[0])))

        def top(tree: Any) -> dict[str, int]:
            counts: dict[str, int] = {}
            for child in tree.children:
                if not child.is_atom:
                    counts[child.name] = counts.get(child.name, 0) + 1
            return counts

        top_after = top(regenerated)
        top_drop = {name: n - top_after.get(name, 0) for name, n in top(root).items() if n > top_after.get(name, 0)}
        parts = [f"{n} {name}" for name, n in sorted(top_drop.items(), key=lambda item: (-item[1], item[0]))]
        nested = sum(would_drop.values()) - sum(top_drop.values())
        if nested > 0:
            parts.append(
                f"{nested} nodes nested in what stays ({would_drop.get('property', 0)} of them property "
                "fields; would_drop tallies every name)"
            )
        what = ", ".join(parts) or "nodes it does not model"
    except Exception as exc:  # noqa: BLE001 - the refusal stands without the tally
        would_drop, what = None, f"nodes it does not model (the tally failed: {exc})"
    return _incomplete(
        f"{path.name} is format {version or 'unknown'}, older than kicad_tools' {KICAD_SCH_FORMAT_VERSION} "
        f"(KiCad 8): kicad_tools rewrites such a sheet from its model, which would drop {what} and "
        f"restamp it; nothing was written. Saving the sheet once in KiCad 8 or later updates its format.",
        error="old_sheet_format",
        version=version,
        would_drop=would_drop,
    )


def _schematic_text(sch: Any) -> str:
    """The text ``_write_schematic_utf8`` writes: kicad_tools' tokens in the write layer's KiCad layout.

    GitHub issue 216: kicad_tools' own ``to_sexp()`` line breaking differs from KiCad's (issue 194), and a
    tool that wrote it as it was flipped a KiCad-saved sheet by about 3000 lines. Every write path starts
    from this text, so one serialiser lays out every sheet we write.
    """
    return write_layer.serialise(write_layer.parse_string(sch.to_sexp())) + chr(10)


def _layout_notice(path: Path) -> dict:
    """``{"layout_normalised": True, "normalised_lines": N}`` when the sheet on disk is not in KiCad's layout (the
    first write of such a sheet lays all of it out; GitHub issue 216), else ``{}`` (the keys are absent). Call it
    before the write: afterwards the sheet is in the layout."""
    lines = write_layer.layout_normalisation(path)
    return {"layout_normalised": True, "normalised_lines": lines} if lines else {}


class SchematicWriteNotVerified(RuntimeError):
    """A sheet a builder tool wrote failed the self-check before the move (build ticket 38).
    ``mismatches`` lists each finding (file, expected, actual); ``write_check`` is the token
    view (``missing``: source nodes absent from the written text); ``netlist_check`` holds
    kicad-cli's netlist counts before and after, or None when the token check failed first."""

    def __init__(self, message: str, mismatches: list[dict[str, Any]], write_check: dict, netlist_check: dict | None) -> None:
        super().__init__(message)
        self.mismatches = mismatches
        self.write_check = write_check
        self.netlist_check = netlist_check


class ConnectivityUnverifiable(SchematicWriteNotVerified):
    """The net change of an edit cannot be told (issue 567): the netlist cannot tell every pin apart."""


class CensusNotWhole(SchematicWriteNotVerified):
    """kicad-cli's netlist would leave out a sheet below the edited one, so the write cannot be checked (issue 616)."""


def _not_verified_result(exc: SchematicWriteNotVerified) -> dict:
    """Decision 4 and 9: a failed self-check is ``ok: false`` with ``write_not_verified``."""
    from boardproof import _self_check

    if isinstance(exc, ConnectivityUnverifiable):
        return {"ok": False, "status": "incomplete", "code": "connectivity_unverifiable", "reason": str(exc)}
    if isinstance(exc, CensusNotWhole):
        return {"ok": False, "status": "incomplete", "code": "sheet_tree_incomplete", "reason": str(exc)}
    return {
        "ok": False,
        "status": "error",
        "error": "write_not_verified",
        "reason": f"{exc}; the sheet was left unchanged",
        "mismatches": {"count": len(exc.mismatches), "items": exc.mismatches[:20]},
        "write_check": _self_check.bounded(exc.write_check),
        "netlist_check": exc.netlist_check,
    }


def _kept_nodes(root: Any) -> Any:
    """``root``'s top-level nodes a builder write must keep unchanged, as a multiset of
    ``(compact text, label)``: every node but ``paper`` (``auto_size_paper`` may enlarge it,
    asked for by no one but the writer) and ``lib_symbols``, whose children count one by
    one (an added symbol adds its library copy)."""
    from collections import Counter

    from boardproof import _self_check

    kept: Counter = Counter()
    for child in root.children:
        if child.is_atom or child.name == "paper":
            continue
        if child.name == "lib_symbols":
            kept.update(
                (_self_check.node_text(s), f"lib_symbols/{_self_check.node_label(s)}") for s in child.children if not s.is_atom
            )
        else:
            kept[(_self_check.node_text(child), _self_check.node_label(child))] += 1
    return kept


def _netlist_census(sheet: Path, replacement: Path | None = None) -> dict[str, Any]:
    """kicad-cli's netlist of ``sheet`` read as the root, exported from scratch copies of it and
    every sheet file below it (``sheet_tree.copy_as_kicad_reads``; the export writes a
    ``.kicad_prl`` beside the root, build ticket 77), with ``replacement``'s text standing in for
    ``sheet``. Where ``sheet``'s project file names further top-level sheets, kicad-cli reads those too (issue 824): they
    and the sheets below them are copied, and the project file with them. Raises ``CensusNotWhole`` when kicad-cli would
    leave one of all these out, or it is not known which they are. Returns
    ``components`` (count), ``refs`` (references, as a list), ``nets`` (each net's
    ``(ref, pin)`` nodes, unannotated ``?`` references left out), ``tree`` (the tree of ``sheet``) and ``further`` (the
    trees of the further top-level sheets)."""
    import shutil
    import tempfile

    from boardproof import kicad_cli, sheet_tree, whole_sheets

    with tempfile.TemporaryDirectory(prefix="boardproof-sch-check-") as tmp:
        try:
            tops = whole_sheets.further_top_sheets(sheet)
            root, tree = sheet_tree.copy_as_kicad_reads(sheet, Path(tmp) / "p", replacement, further=tops)
            if tops:  # without it kicad-cli reads none of them from the copy
                shutil.copyfile(sheet.with_suffix(".kicad_pro"), root.with_suffix(".kicad_pro"))
        except ValueError as exc:  # SheetsNotWhole, or a project file that does not say which sheets are top-level
            raise CensusNotWhole(f"kicad-cli's netlist of {sheet.name} would not hold every sheet below it, so the change cannot be "
                                 f"checked: {exc}; nothing was written", [], {}, None) from exc
        with kicad_cli.sheets_asked_by_the_caller():  # copy_as_kicad_reads above proved it; no file: sheets_without_file
            parsed = write_layer.load(kicad_cli.export_netlist(root, Path(tmp) / "check.net"))
    refs = [
        str(comp.find("ref").children[0].value)
        for block in parsed.find_children("components")
        for comp in block.find_children("comp")
    ]
    nets = []
    named: dict[str, frozenset] = {}
    exact: dict[str, dict] = {}  # issue 523: net -> count of every node, unannotated references included
    for block in parsed.find_children("nets"):
        for net in block.find_children("net"):
            nodes = set()
            counted = exact.setdefault(str(net.find("name").children[0].value), {})
            for node in net.find_children("node"):
                ref, pin = str(node.find("ref").children[0].value), str(node.find("pin").children[0].value)
                counted[(ref, pin)] = counted.get((ref, pin), 0) + 1
                if not ref.endswith("?"):
                    nodes.add((ref, pin))
            nets.append(frozenset(nodes))
            named[str(net.find("name").children[0].value)] = frozenset(nodes)
    from boardproof import sheet_editing

    top_trees = [sheet_tree.walk(top, tree.parsed, anywhere=True) for top in tops]
    return {"tree": tree, "further": top_trees, "components": len(refs), "refs": refs, "nets": nets, "named_nets": named, "exact_nets": exact,
            "net_classes": sheet_editing.net_classes_of(parsed),
            "component_records": sheet_editing._components_of(parsed)}


def _clip(text: str, limit: int = 160) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _describe_lost_node(label: str, source_root: Any, written_root: Any) -> tuple[str, str]:
    """``(subject, actual)`` for a top-level node of the source that the written text does not
    hold unchanged (``label`` as ``_self_check.node_label`` names it): the subject names a
    symbol by reference and uuid, ``actual`` says whether the node is absent or changed in
    place and which of its children differ (expected text against the text read back)."""
    from collections import Counter

    from boardproof import _self_check

    def find(root: Any) -> Any:
        return next((c for c in root.children if not c.is_atom and _self_check.node_label(c) == label), None)

    src, got = find(source_root), find(written_root)
    subject = label
    if src is not None and src.name == "symbol" and (ref := _self_check._reference(src)):
        subject = f"symbol {ref} ({_self_check._child_value(src, 'uuid')})"
    if got is None:
        return subject, "absent from the written text (no node with that uuid)"
    have, want = Counter(_self_check.node_text(c) for c in got.children), Counter(_self_check.node_text(c) for c in src.children)
    lost = [c for c in src.children if want[_self_check.node_text(c)] > have[_self_check.node_text(c)]]
    gained = [c for c in got.children if have[_self_check.node_text(c)] > want[_self_check.node_text(c)]]
    names = sorted({c.name if not c.is_atom else "atom" for c in lost + gained})
    expected_text = _clip("; ".join(_self_check.node_text(c) for c in lost))
    read_text = _clip("; ".join(_self_check.node_text(c) for c in gained))
    return subject, (
        f"changed in place: {', '.join(names) or 'unknown part'} differ; expected {expected_text or 'nothing'}, "
        f"read back {read_text or 'nothing'}"
    )


def _told_apart(path: Path, written_root: Any, before: dict, after: dict) -> tuple[Any, Path | None]:
    """``(sheet_editing.Told, the root of another sheet whose project netlist it read, or None)`` of a builder write, or
    ``(None, None)`` when the two
    censuses of ``path`` tell every pin apart (issue 567). Else the project's netlists are read, because a sheet that a
    parent uses has its instance data at the parent's path. Raises ``ConnectivityUnverifiable``."""
    from boardproof import sheet_authoring, sheet_editing

    here = path.resolve()
    if not any(sheet_editing.doubtful_references(
            [r for tree in (census["tree"], *census.get("further", ())) for r in sheet_editing._records(tree)],
            census["named_nets"], census["component_records"]) for census in (before, after)):
        return None, None
    try:
        tree, _why = sheet_editing._tree_for(path, None)
        sides = []
        for changed, census in (({}, before), ({here: written_root}, after)):
            if tree.root.resolve() == here:
                sides.append((changed, census["named_nets"], census["component_records"]))
            else:
                capture: dict = {}
                sides.append((changed, sheet_editing.read_nets(tree, here, changed.get(here), capture), capture["components"]))
        root = tree.root if tree.root.resolve() != here else None
        return sheet_editing.tell_apart(tree, sides), root
    except sheet_editing.Unverifiable as exc:
        raise ConnectivityUnverifiable(str(sheet_editing.unverifiable_refusal(exc)), [], {}, None) from exc
    except sheet_authoring.SheetAuthoringError as exc:
        raise ConnectivityUnverifiable(f"connectivity cannot be verified: the sheet holds a shared or unannotated reference, and its project "
                                       f"cannot be read ({exc}); nothing was written", [], {}, None) from exc


def _pins_doubtful(census: dict) -> bool:
    """Whether the further top-level sheets hold symbols and this netlist cannot tell every pin of the project apart: a
    reference is shared, unannotated or read differently. Such a write is compared with every pin told apart (issue 831)."""
    from boardproof import sheet_editing

    tops = [r for tree in census.get("further", ()) for r in sheet_editing._records(tree)]
    return bool(tops) and bool(sheet_editing.doubtful_references(
        sheet_editing._records(census["tree"]) + tops, census["named_nets"], census["component_records"]))


def _compared(path: Path, further: tuple[str, ...], project_root: Path | None) -> str:
    """The ``compared`` line of a writer's answer (issue 824; the tool texts explain it): the sheets read for its net
    comparison, and nothing that would have to be inferred, such as whether ``path`` is a whole project. ``further``: the
    further top-level sheets the census copied;
    ``project_root``: the other root whose netlist told pins apart."""
    text = f"{path.name} as root"
    if further:
        text += f"; top-level sheets also read: {', '.join(further)}"
    if project_root is not None:
        text += f"; nets from the project netlist of {project_root.name}"
    return text


def _verify_schematic_write(path: Path, written: Path, added_refs: set[str], expected_fields: dict[str, dict[str, str]] | None = None,
                            stub_check: Any = None, tell_nets: bool = False, notice: dict | None = None) -> dict:
    """The builder tools' self-check (decision 4, build ticket 38), on the temporary file
    ``written`` before it replaces ``path``; raises ``SchematicWriteNotVerified``.

    1. Tokens: every top-level node of ``path`` (``_kept_nodes``) is in ``written``
       unchanged: the tools only add.
    2. kicad-cli's netlist of each, read as the root: every component before is still there
       and the count rises by exactly the new references in ``added_refs`` (``#`` power
       references are not components); every net before lies within one net after (a new
       wire may join two nets; nothing may split one or lose a pin).
    3. Fields (issue 162, ``expected_fields``: reference -> field name -> value): the netlist component of each
       new reference carries those fields (``~`` counts as empty in a sheet below file version 20250318, as in KiCad).
    4. Stubs (issue 523, ``stub_check``: (written, its census) -> problems): the nets with add_labels' default stubs
       are those with the labels on the pins.

    Returns the net change of ``written`` against ``path`` (``sheet_editing.net_change`` of the two named netlists,
    GitHub issue 124): the checks above already read both, so the preview of a dry run and the ``nets`` of a real
    call cost no kicad-cli run of their own. ``tell_nets``: the caller reports that change, so where a reference is shared
    or unannotated the nets of check 2 and the change are read with every pin told apart (``_told_apart``), or refused.
    ``notice``, when given, receives ``sheets_without_file`` when a sheet symbol below has none (issue 616)."""
    from collections import Counter

    from boardproof import write_layer

    source_root, written_root = write_layer.load(path), write_layer.load(written)
    source_kept, written_kept = _kept_nodes(source_root), _kept_nodes(written_root)
    missing = sorted(label for (_text, label), n in (source_kept - written_kept).items() for _ in range(n))
    write_check = {"missing": missing, "unexpected": [], "tolerated": []}
    if missing:
        details = [_describe_lost_node(label, source_root, written_root) for label in missing]
        raise SchematicWriteNotVerified(
            f"write_not_verified: check top_level_nodes_unchanged on {path.name}: {len(missing)} node(s) of the sheet "
            f"would not survive the write ({'; '.join(f'{d[0]}: {d[1]}' for d in details[:5])}"
            f"{'; and more' if len(details) > 5 else ''})",
            [
                {"file": path.name, "check": "top_level_nodes_unchanged", "subject": subject,
                 "expected": f"{label} present and unchanged", "actual": actual}
                for label, (subject, actual) in zip(missing, details, strict=True)
            ],
            write_check,
            None,
        )

    before, after = _netlist_census(path), _netlist_census(path, written)
    fileless = [f for tree in (before["tree"], *before.get("further", ())) for f in tree.fileless]
    if notice is not None and fileless:
        notice["sheets_without_file"] = [{"sheet": sheet, "in": holder, "file": file} for _p, sheet, holder, file in dict.fromkeys(fileless)]
    new_refs = sorted(r for r in added_refs if not r.startswith("#") and r not in before["refs"])
    expected = before["components"] + len(new_refs)
    netlist_check = {
        "before": {"components": before["components"], "nets": len(before["nets"])},
        "after": {"components": after["components"], "nets": len(after["nets"])},
        "expected_components": expected,
    }
    mismatches = []
    if lost := sorted((Counter(before["refs"]) - Counter(after["refs"])).elements()):
        mismatches.append({"file": path.name, "expected": f"components {', '.join(lost[:10])}", "actual": None})
    if after["components"] != expected:
        absent = [r for r in new_refs if r not in after["refs"]]
        mismatches.append({
            "file": path.name,
            "expected": f"{expected} components (added: {', '.join(new_refs) or 'none'})",
            "actual": f"{after['components']} components" + (f"; not found: {', '.join(absent)}" if absent else ""),
        })
    from boardproof import sheet_editing

    version = sheet_editing._root_version(written_root)
    for ref, wanted in (expected_fields or {}).items():
        comps = [c for c in after.get("component_records", []) if c["ref"] == ref]
        if ref in before["refs"] or len(comps) != 1:  # a duplicate reference: the netlist keeps one of the two, not ours to guess
            continue  # also: absent (off-board symbol, count already checked above) or not unique
        for name, value in wanted.items():
            got = comps[0]["fields"].get(name)
            if "${" in value or (got or "") == value or sheet_editing._empty_tilde(value, got, version):
                continue
            cause = sheet_editing._cause(name, value, got, version)  # the same cause classes as set_properties
            mismatches.append({"file": path.name, "check": "netlist_follows_fields", "expected": f"{ref} field {name} = {value!r}",
                               "actual": ("no such field" if got is None else repr(got))
                               + ("" if cause == "elsewhere" else f" (likely cause: {sheet_editing._CAUSES[cause]})")})
    told, project_root = (_told_apart(path, written_root, before, after)
                          if tell_nets or any(_pins_doubtful(census) for census in (before, after)) else (None, None))
    nets_before, nets_after = [list(n.values()) for n in told.nets] if told else (before["nets"], after["nets"])
    net_of = {node: i for i, net in enumerate(nets_after) for node in net}
    split_refs: set[str] = set()
    for net in nets_before:
        landed = {net_of.get(node) for node in net}
        if None in landed or len(landed) > 1:
            net = {(told.show(r), told.show(p)) for r, p in net} if told else net
            pins = ", ".join(f"{r}.{p}" for r, p in sorted(net)[:6])
            mismatches.append({"file": path.name, "expected": f"one net holding {pins}", "actual": "split or pin lost"})
            split_refs.update(r for r, _ in net)
    if mismatches:
        dupes = _duplicate_references(path, split_refs) if split_refs else []
        raise SchematicWriteNotVerified(
            f"write_not_verified: kicad-cli's netlist of {path.name} after the write does not match before: "
            + "; ".join(f"expected {m['expected']}, got {m['actual'] or 'nothing'}" for m in mismatches[:5])
            + (f"; likely cause: the sheet already holds the duplicate reference(s) {', '.join(dupes)}, which kicad-cli "
               "assigns pins to unpredictably; run fix_annotation first" if dupes else ""),
            mismatches,
            write_check,
            netlist_check,
        )
    if stub_check is not None and (unproven := stub_check(written, after)):
        raise SchematicWriteNotVerified(
            f"write_not_verified: check stubs_keep_the_nets on {path.name}: " + "; ".join(unproven[:5]),
            [{"file": path.name, "check": "stubs_keep_the_nets", "expected": "the nets of the labels on their pins", "actual": u} for u in unproven],
            write_check, netlist_check)
    if notice is not None:
        further = tuple(tree.root.name for tree in before.get("further", ()))
        notice["compared"] = _compared(path, further, project_root)
    return told.show(sheet_editing.net_change(*told.nets)) if told else sheet_editing.net_change(before["named_nets"], after["named_nets"])


def _power_reference(number: int, prefix: str = "#PWR") -> str:
    """A power symbol's reference as KiCad writes it: ``#PWR01`` .. ``#PWR099``, then ``#PWR0100`` and up
    (kicad_tools' own ``#PWR{n:02d}`` gave ``#PWR604``, issue 121); ``prefix`` ``#FLG`` for a PWR_FLAG (issue 183)."""
    return f"{prefix}{number:02d}" if number < 100 else f"{prefix}0{number}"


class _ReferenceScanUnreadable(Exception):
    """The sheet tree around a sheet cannot be read whole, so the highest reference number of the tree is unknown."""


def _highest_power_numbers(path: Path) -> dict[str, int]:
    """The highest ``#PWR<n>`` and ``#FLG<n>`` numbers (``0`` when there is none) among the symbols of ``path`` and of
    every sheet of the tree ``_reattach_to_tree`` re-keys the new symbols into, so a power symbol or PWR_FLAG added
    next gets a reference new tree-wide.

    The tree is the one ``sheet_authoring.discover_projects`` finds, as in ``_reattach_to_tree``: the one other project
    whose tree holds the sheet (also when the sheet has a ``.kicad_pro`` of its own beside it), else the sheet's own
    project, else the sheet alone (no project holds it, or the project's root does not reach it: an orphan sheet's
    numbers do not count for the tree). A project around the sheet that does not read whole, two projects holding it,
    a lookup that raises, or a tree file that fails to load raises ``_ReferenceScanUnreadable``: a lower number from a
    partial read could repeat a reference (P9, issue 183)."""
    import re

    from boardproof import sheet_authoring

    here = path.resolve()
    try:
        found = sheet_authoring.discover_projects(path)
    except Exception as exc:  # noqa: BLE001 - named, not swallowed
        raise _ReferenceScanUnreadable(f"the projects around {path.name} could not be looked up: {exc}") from exc
    parents = [(r, t) for r, t in found["contains"] if Path(r).resolve() != here]
    own = [(r, t) for r, t in found["contains"] if Path(r).resolve() == here]
    own_unreadable = [u for u in found["unreadable"] if u.startswith(f"{here}: ")]
    unreadable = [u for u in found["unreadable"] if u not in own_unreadable]
    if unreadable:
        raise _ReferenceScanUnreadable(f"a project around {path.name} does not read whole: {'; '.join(unreadable)}")
    if len(parents) > 1:
        raise _ReferenceScanUnreadable(f"several projects hold {path.name} ({', '.join(str(r) for r, _t in parents)})")
    if parents:
        files = list(parents[0][1].files)
    elif own:
        files = list(own[0][1].files)
    elif own_unreadable:
        raise _ReferenceScanUnreadable(f"the sheet tree of {path.name} does not read whole: {'; '.join(own_unreadable)}")
    else:
        files = [path]
    if chosen := (parents or own):  # issue 844: the numbers of the further top-level sheets are taken too
        from boardproof import whole_sheets

        # one that is not read stops nothing: a power or flag number is in no parts list and on no board, and the answer
        # names the sheets that were not read (issues 831, 832)
        files = list(whole_sheets.read_project(chosen[0][1]).tree.files)
    highest = {"#PWR": 0, "#FLG": 0}
    for file in files:
        try:
            nodes = write_layer.load(Path(file)).children
        except Exception as exc:  # noqa: BLE001 - a sheet that cannot be read hides its numbers
            raise _ReferenceScanUnreadable(f"sheet {Path(file).name} of the sheet tree could not be read: {exc}") from exc
        for node in nodes:
            if node.is_atom or node.name != "symbol":
                continue
            for prop in node.find_children("property"):
                match = re.fullmatch(r"(#PWR|#FLG)0*(\d+)", prop.get_string(1)) if prop.get_string(0) == "Reference" else None
                if match:
                    highest[match.group(1)] = max(highest[match.group(1)], int(match.group(2)))
    return highest


class _ReferencePrefixUnknown(Exception):
    """The Reference field of the library definition about to be placed could not be read."""


def _reference_prefix(sch: Any, lib_id: str) -> str:
    """``#FLG`` or ``#PWR``: the start of the Reference field of the symbol definition ``sch`` will place for ``lib_id``
    (the definition kicad_tools embeds in the staged sheet, loaded by the same call ``add_symbol`` makes and kept in
    its cache). A flag (PWR_FLAG, or a project-library symbol whose Reference starts with ``#FLG``) is numbered apart
    from the power symbols, as KiCad does. A definition that cannot be loaded, parsed or has no such field raises
    ``_ReferencePrefixUnknown`` (never a silent ``#PWR``, issue 183)."""
    try:
        definition = sch._symbol_defs.get(lib_id) or sch._load_symbol_def(lib_id)
        sch._symbol_defs[lib_id] = definition
        node = write_layer.parse_string(definition.get_embedded_sexp())
        refs = [p.get_string(1) for p in node.find_children("property") if p.get_string(0) == "Reference"]
    except Exception as exc:  # noqa: BLE001 - a library that fails to load ends as a structured refusal
        raise _ReferencePrefixUnknown(f"the symbol {lib_id} could not be loaded: {exc}") from exc
    if not refs or not refs[0]:
        raise _ReferencePrefixUnknown(f"the library symbol {lib_id} has no Reference field")
    return "#FLG" if refs[0].startswith("#FLG") else "#PWR"


def _stale_instance_refs(path: Path, old_uuids: Any) -> list[str] | None:
    """References of the symbols that were on ``path`` before a call (``old_uuids``) and still carry
    instance data keyed on the sheet's own uuid although a parent sheet uses the sheet (GitHub issue
    107): add_symbols re-keys only what it adds and lists these. The parent is found as _reattach_to_tree finds it
    (``_parent_projects``): ``[]`` when no other project holds the sheet (its own root, not attached, a lone sheet);
    ``None`` (unknown, former issue 161 point 5) where that lookup refuses or the parent names no use path."""
    try:
        parents, _own, _excluded = _parent_projects(path)
    except InstanceDataUnproven:
        return None
    if not parents:
        return []
    if not [u for f, u in parents[0][1].uses if f == path.resolve()]:
        return None
    sheet = write_layer.load(path)
    own = "/" + (sheet.find("uuid").get_string(0) if sheet.find("uuid") is not None else "")
    stale = []
    for node in sheet.children:
        if node.is_atom or node.name != "symbol" or node.find("uuid") is None or node.find("uuid").get_string(0) not in old_uuids:
            continue
        paths = [p.get_string(0).lower() for i in node.find_children("instances") for pr in i.find_children("project")
                 for p in pr.find_children("path")]
        if own.lower() in paths:
            ref = next((q.get_string(1) for q in node.find_children("property") if q.get_string(0) == "Reference"), None)
            stale.append(ref or node.find("uuid").get_string(0))
    return sorted(stale)


class InstanceDataUnproven(RuntimeError):
    """The project's sheet tree cannot say where the symbols of this call belong (GitHub issue 187): the write is
    refused, because instance data keyed on the sheet's own uuid is stale once a parent uses the sheet."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _instance_refusal(exc: InstanceDataUnproven) -> dict:
    from boardproof import sheet_authoring

    return sheet_authoring.refusal(sheet_authoring.SheetAuthoringError(
        "unproven_instance_data", f"{exc}; nothing was written", instance_reason=exc.reason))


def _sheet_symbol_uuids(path: Path) -> set[str]:
    """The uuids of the symbols on ``path`` now (empty when it cannot be read)."""
    try:
        return {
            str(c.find("uuid").values[0])
            for c in write_layer.load(path).children
            if not c.is_atom and c.name == "symbol" and c.find("uuid") is not None and c.find("uuid").values
        }
    except OSError:
        return set()


def _parent_projects(path: Path) -> tuple[list, bool, Any]:
    """``(parents, own_root, excluded)`` of ``path`` from ``discover_projects`` (GitHub issue 187): ``parents`` the
    ``(root_sch, tree)`` of the other projects whose tree holds the sheet (at most one), ``own_root`` whether a project
    has the sheet as its own root, ``excluded`` the readable projects that do not hold it. Raises
    ``InstanceDataUnproven`` (``walk_failed``, ``tree_problems``, ``root_not_found``) where the tree cannot prove it."""
    from boardproof import sheet_authoring

    here = path.resolve()
    try:
        found = sheet_authoring.discover_projects(path)
    except Exception as exc:  # noqa: BLE001 - named, not swallowed: the caller refuses
        raise InstanceDataUnproven("walk_failed", f"the projects around {path.name} could not be looked up: {exc}") from exc
    # A project whose root is this very sheet (a .kicad_pro beside it, KiCad makes one when a sub-sheet is opened alone)
    # is not a parent: the parents are the other projects whose tree holds the sheet (GitHub issue 187, review).
    parents = [(root, tree) for root, tree in found["contains"] if Path(root).resolve() != here]
    own_unreadable = [u for u in found["unreadable"] if u.startswith(f"{here}: ")]  # the sheet's own project: its tree is not needed
    unreadable = [u for u in found["unreadable"] if u not in own_unreadable]
    if unreadable:
        raise InstanceDataUnproven(
            "tree_problems", f"a project around {path.name} does not read whole, so nothing is proven about where the "
                              f"sheet is used: {'; '.join(unreadable)}")
    if len(parents) > 1:
        raise InstanceDataUnproven(
            "root_not_found", f"several projects hold {path.name} ({', '.join(str(r) for r, _t in parents)}): "
                              "the instance paths depend on which one is meant")
    own_root = bool(own_unreadable) or any(Path(r).resolve() == here for r, _t in found["contains"])
    return parents, own_root, found["excluded"]


def _reattach_to_tree(content: str, path: Path) -> tuple[str, dict]:
    """``(text, instance_data)``: ``content`` (the text about to replace ``path``) with the instance data of the
    symbols keyed on the sheet's own uuid moved to every use path of the project's sheet tree (GitHub issue 79), by
    ``sheet_authoring.rewrite_child_instances``, the rewrite ``add_sheet_symbols`` makes. ``instance_data`` is
    ``{"reattached": bool, "reason": ..., "note": ...}`` and goes into the tool's result.

    The parents are found with ``discover_projects`` (every project in the sheet's folder and above whose tree holds it,
    other than a project whose root is the sheet itself). Not reattached, and said so, where the own-uuid path is
    right: ``root_sheet`` (a project's own root and no other project uses it), ``not_attached`` (a readable project
    exists, none holds the sheet), ``no_project`` (no readable project at all, also a ``.kicad_pro`` whose root sheet
    is missing), ``no_new_symbols``. Where the tree cannot prove it, the call raises ``InstanceDataUnproven`` and
    nothing is written: ``tree_problems`` (a project around the sheet does not read whole), ``root_not_found``
    (several projects hold the sheet), ``walk_failed`` (the lookup raised)."""
    from boardproof import sheet_authoring, write_layer

    def keep(reason: str, note: str) -> tuple[str, dict]:
        return content, {"reattached": False, "reason": reason, "note": note}

    here = path.resolve()
    parents, own_root, excluded = _parent_projects(path)
    if not parents:
        if own_root:
            # issue 183: kicad_tools writes the project name "project"; a root sheet names its own project (the
            # .kicad_pro beside it), at the same own-uuid path. Only the symbols this call adds are touched.
            node = write_layer.parse_string(content)
            own_path = "/" + node.find_children("uuid")[0].get_string(0)
            if sheet_authoring.rewrite_child_instances(node, here.stem, [own_path], frozenset(_sheet_symbol_uuids(path))):
                content = write_layer.serialise(node) + chr(10)
            return content, {"reattached": False, "reason": "root_sheet",
                             "note": "the sheet is a project's own root sheet and no other project uses it: it keeps the "
                                     f"sheet's own uuid path, under the project name {here.stem!r}"}
        if excluded:
            return keep("not_attached", f"a readable project exists and no sheet symbol of its tree uses {path.name}: the "
                                        "symbols carry the sheet's own uuid path, which add_sheet_symbols re-keys when a "
                                        "parent sheet uses the sheet")
        return keep("no_project", "no readable project's sheet tree holds this sheet: the symbols carry the sheet's own "
                                  "uuid path, which add_sheet_symbols re-keys when a parent sheet uses the sheet")
    root_sch, tree = parents[0]
    uses = [use for file, use in tree.uses if file == here]
    if not uses:
        raise InstanceDataUnproven("tree_problems", f"{Path(root_sch).name}'s tree holds {path.name} but names no use path for it")
    node = write_layer.parse_string(content)
    # Only the symbols this call adds are re-keyed: an old symbol is kept unchanged (the "tools only add"
    # check refuses a changed one), stale instance data on it is the sheet's own business (GitHub issue 107).
    old = _sheet_symbol_uuids(path)
    if not sheet_authoring.rewrite_child_instances(node, Path(root_sch).stem, uses, frozenset(old)):
        return keep("no_new_symbols", "this call placed no symbol, so there is no instance data to re-key")
    return write_layer.serialise(node) + chr(10), {
        "reattached": True, "reason": "reattached",
        "note": f"the new symbols' instance data is keyed on {len(uses)} use path(s) of {path.name} in {Path(root_sch).name}'s tree"}


_AXIS = spec_check.one_of("horizontal", "vertical")
_SHEET_MM = 3048.0  # KiCad's largest page is 120000 mil a side: a coordinate beyond it is on no sheet


def _far_refusal(places: Any) -> dict | None:
    """Refuse the (name, number) pairs of ``places`` that lie on no sheet (issue 892)."""
    from boardproof import sheet_authoring

    far = [name for name, value in places if isinstance(value, (int, float)) and not abs(value) <= _SHEET_MM]
    if not far:
        return None
    return {**sheet_authoring.refusal(sheet_authoring.SheetAuthoringError(
        "invalid_spec", f"{', '.join(far[:10])}: more than {_SHEET_MM:g} mm from the origin, which is on no sheet; nothing was written")), "count": 0}


_WIRE_SHAPE = {
    "p1": spec_check.need(spec_check.point), "p2": spec_check.need(spec_check.point),
    "route": spec_check.may(spec_check.one_of("orthogonal", "direct")), "snap": spec_check.may(spec_check.flag),
    "first": spec_check.may(_AXIS, null=True), "p1_axis": spec_check.may(_AXIS, null=True), "p2_axis": spec_check.may(_AXIS, null=True),
}
_LABEL_SHAPE = {
    "kind": spec_check.need(spec_check.one_of("label", "global", "hier", "power", "no_connect")),
    "x": spec_check.need(spec_check.number), "y": spec_check.need(spec_check.number), "text": spec_check.may(spec_check.string),
    "rotation": spec_check.may(spec_check.number), "snap": spec_check.may(spec_check.flag),
    "shape": spec_check.may(spec_check.one_of("input", "output", "bidirectional", "tri_state", "passive")), "value": spec_check.may(spec_check.string),
    "justify": spec_check.may(spec_check.anything), "stub": spec_check.may(spec_check.anything),  # checked below, by kind
}


def _label_kind_faults(spec: Mapping) -> list[str]:
    """What depends on the kind of an add_labels spec; an unknown kind is the shape's fault to name."""
    kind, found = spec.get("kind"), []
    if _LABEL_SHAPE["kind"].kind(kind) is not None:
        return found
    if kind == "no_connect":
        if spec.get("text"):
            found.append(".text has no meaning for kind no_connect")
    elif "text" not in spec:
        found.append(" lacks the required key 'text'")
    elif spec["text"] == "":
        found.append(".text must not be empty")
    if "shape" in spec and kind not in ("global", "hier"):
        found.append(".shape is for kind global or hier only")
    if "value" in spec and kind != "power":
        found.append(".value is for kind power only")
    elif isinstance(spec.get("value"), str) and (fault := power_values.value_fault(spec["value"])) is not None:
        found.append(f".value {fault}")
    return found


def _wire_or_label_refusal(specs: Any, shape: spec_check.Shape) -> dict | None:
    """Why ``specs`` (add_wires, add_labels input) is refused as a whole before anything is read or written (issue 638)."""
    from boardproof import sheet_authoring

    reason = spec_check.problems(specs, shape, "specs", empty=True, extra=_label_kind_faults if shape is _LABEL_SHAPE else None)
    if reason is None:
        return None
    return {**sheet_authoring.refusal(sheet_authoring.SheetAuthoringError("invalid_spec", reason + "; nothing was written")), "count": 0}


_ADD_SYMBOL_KEYS = frozenset({"lib_id", "x", "y", "ref", "value", "rotation", "footprint", "unit", "in_bom", "dnp", "snap", "mirror", "properties"})
_MIRROR_AXES = ("x", "y")


def _symbol_spec_refusal(specs: Any) -> dict | None:
    """Why ``specs`` (add_symbols input) is refused before anything is read or written (GitHub issue 111), or None.

    Unknown keys are refused by name (a mistyped ``mirrr`` used to be dropped without a word); ``lib_id``, ``x``,
    ``y`` and ``ref`` are required; ``mirror`` is "x", "y" or "" (none)."""
    from boardproof import sheet_authoring

    def refuse(message: str) -> dict:
        return sheet_authoring.refusal(sheet_authoring.SheetAuthoringError("invalid_spec", message + "; nothing was written"))

    if not isinstance(specs, list):
        return refuse("specs must be a list of objects")
    mirrors: dict[tuple[str, int], str] = {}
    field_sets: dict[tuple[str, str], str] = {}
    for i, spec in enumerate(specs):
        if not isinstance(spec, dict):
            return refuse(f"specs[{i}] must be an object, got {spec!r}")
        if unknown := spec_check.unknown(spec, _ADD_SYMBOL_KEYS):
            return refuse(f"specs[{i}] has {unknown}")
        missing = [k for k in ("lib_id", "x", "y", "ref") if k not in spec]
        if missing:
            return refuse(f"specs[{i}] lacks required key(s) {', '.join(missing)}")
        for key in ("x", "y"):
            if isinstance(spec[key], bool) or not isinstance(spec[key], (int, float)) or not math.isfinite(spec[key]):
                return refuse(f"specs[{i}].{key} must be a finite number in mm, got {spec[key]!r}{spec_check.sent_as_text(spec[key])}")
        for key in ("lib_id", "ref"):
            if not isinstance(spec[key], str) or not spec[key]:
                return refuse(f"specs[{i}].{key} must be a non-empty string, got {spec[key]!r}")
        rotation = spec.get("rotation", 0)
        if isinstance(rotation, bool) or not isinstance(rotation, (int, float)) or rotation not in (0, 90, 180, 270):
            return refuse(f"specs[{i}].rotation must be 0, 90, 180 or 270, got {rotation!r}{spec_check.sent_as_text(rotation)}")
        unit = spec.get("unit", 1)
        if isinstance(unit, bool) or not isinstance(unit, int) or unit < 1:
            return refuse(f"specs[{i}].unit must be a whole number from 1, got {unit!r}{spec_check.sent_as_text(unit)}")
        for key in ("in_bom", "dnp", "snap"):  # "false" would count as true
            if key in spec and not isinstance(spec[key], bool):
                return refuse(f"specs[{i}].{key} must be true or false, got {spec[key]!r}")
        for key in ("value", "footprint"):
            if spec.get(key) is not None and not isinstance(spec[key], str):
                return refuse(f"specs[{i}].{key} must be a text, got {spec[key]!r} (write it in quotes)")
        mirror = spec.get("mirror", "")
        if not (isinstance(mirror, str) and mirror in ("", *_MIRROR_AXES)):
            return refuse(f"specs[{i}].mirror must be \"x\", \"y\" or \"\" (none), got {mirror!r}")
        if "properties" in spec:
            try:
                checked = _check_symbol_properties(spec["properties"], f"specs[{i}].properties")
            except sheet_authoring.SheetAuthoringError as exc:
                return refuse(str(exc))
            if "Footprint" in checked and spec.get("footprint"):
                return refuse(f"specs[{i}] gives the footprint twice (footprint and properties.Footprint); give one")
        # KiCad's netlist reads one unit's copy of a part's fields, so the units of one symbol must ask for the same fields
        fieldset = repr((spec.get("footprint") or "", sorted((spec.get("properties") or {}).items(), key=repr)))
        if not spec["ref"].endswith("?") and field_sets.setdefault((spec["ref"], spec["lib_id"]), fieldset) != fieldset:
            return refuse(f"specs[{i}] places another unit of {spec['ref']} of the same symbol with a different footprint or properties; "
                          "the units of one symbol share their fields, so give the same ones")
        asked = mirrors.setdefault((spec["ref"], unit), mirror)
        if asked != mirror and not spec["ref"].endswith("?"):  # unannotated specs are separate placements
            return refuse(f"specs[{i}] places {spec['ref']} unit {unit} again with a different mirror ({asked!r} before, {mirror!r} now)")
    return None


def _check_symbol_properties(properties: Any, where: str) -> dict[str, tuple[str, bool | None]]:
    """The per-entry field overrides of an add_symbols spec (issue 162): ``{name: value | {value, hidden}}``."""
    from boardproof import sheet_authoring, sheet_editing

    if not isinstance(properties, dict):
        raise sheet_authoring.SheetAuthoringError("invalid_spec", f"{where} must be an object {{property name: value | {{value, hidden}}}}")
    out: dict[str, tuple[str, bool | None]] = {}
    for name, value in properties.items():
        name = sheet_editing._property_name(name, where)
        if name in ("Reference", "Value", "uuid"):
            raise sheet_authoring.SheetAuthoringError(
                "invalid_spec", f"{where}: {name!r} is not an override here (use the spec's ref and value keys)")
        out[name] = sheet_editing._property_value(value, f"{where}[{name!r}]")
    return out


class _FieldPairingError(ValueError):
    """The new symbols in the text do not pair one to one with the specs (raised only after the other write checks)."""


def _library_field_overrides(specs: list[dict]) -> list[dict]:
    """Per spec, in spec order (the placement, not the reference: two ``R?`` specs are two placements): the field names the
    spec fixes itself (``skip``), the override values and whether it gave a value."""
    out: list[dict] = []
    for spec in specs:
        props = _check_symbol_properties(spec.get("properties", {}), "properties")
        skip = set(props)
        if spec.get("footprint"):
            skip.add("Footprint")
        out.append({"skip": frozenset(skip), "properties": props, "value_given": bool(spec.get("value"))})
    return out


def _empty_placeholders(root: Any, old_uuids: set[str]) -> bool:
    """kicad_tools gives every symbol it places the Datasheet ``~``, an empty field below file version 20250318 and a text from it
    on (issue 679): there this one field of a symbol this call placed becomes empty. The library's Datasheet and that of the spec's properties come after this."""
    from boardproof import sheet_authoring, sheet_editing, symbol_version

    if sheet_authoring.file_version(root) < symbol_version.TILDE_IS_TEXT:
        return False
    found = [p for n in _new_symbol_nodes(root, old_uuids) for p in sheet_editing._kids(n, "property") if p.get_string(0) == "Datasheet" and p.get_string(1) == "~"]
    for prop in found:
        write_layer.set_string(prop, 1, "")
    return bool(found)


def _apply_library_fields(root: Any, overrides: list[dict], old_uuids: set[str]) -> dict[str, dict[str, str]]:
    """Give each symbol this call added every field of its embedded library symbol, as KiCad does (issue 162), then the
    spec's own overrides. Returns ref -> {field name: value} of every field the netlist should carry (Reference and Value
    aside)."""
    from boardproof import sheet_editing

    expected: dict[str, dict[str, str]] = {}
    seen: dict[str, dict[str, str]] = {}
    conflicting: set[str] = set()
    new_nodes = [n for n in root.children
                 if not n.is_atom and n.name == "symbol" and n.find_children("lib_id") and n.find_children("uuid")
                 and n.find_children("uuid")[0].get_string(0) not in old_uuids]
    if len(new_nodes) != len(overrides):  # the new symbols come in spec order, one per spec; anything else is not guessed
        raise _FieldPairingError(f"{len(new_nodes)} new symbol(s) in the text for {len(overrides)} spec(s); the sheet was left unchanged")
    for node, asked in zip(new_nodes, overrides, strict=True):
        ref = sheet_editing._ref(node)
        entry = sheet_editing._lib_symbol(root, node)
        if entry is not None:
            sheet_editing.take_library_fields(node, entry, asked["skip"])
            lib_value = sheet_editing._property(entry, "Value")
            value = sheet_editing._property(node, "Value")
            if not asked["value_given"] and lib_value is not None and value is not None and (lib_value.get_string(1) or ""):
                if value.get_string(1) != lib_value.get_string(1):
                    write_layer.set_string(value, 1, lib_value.get_string(1))
        for name, (text, hidden) in asked["properties"].items():
            prop = sheet_editing._property(node, name)
            if prop is None:
                sheet_editing._new_property(node, name, text, True if hidden is None else hidden)
                continue
            write_layer.set_string(prop, 1, text)
            if hidden is not None:
                sheet_editing._set_hidden(prop, hidden)
        if not ref.startswith("#"):
            fields = {p.get_string(0): p.get_string(1) or "" for p in sheet_editing._kids(node, "property")
                      if p.get_string(0) not in ("Reference", "Value")}
            if seen.setdefault(ref, fields) != fields:
                conflicting.add(ref)  # KiCad reads one copy of a part's fields; which one is not ours to guess
            expected[ref] = fields
    for ref in conflicting:
        expected.pop(ref, None)
    return expected


def _duplicate_reference_refusal(path: Path, specs: list[dict]) -> dict | None:
    """Refuse (``duplicate_reference``, former issue 170) a spec whose annotated reference and unit is already placed on
    this sheet or appears twice in this call. Unannotated references (``?``) and another unit of a placed reference are no duplicates. Only this sheet is read:
    a reference on another sheet of the project is not looked for here (fix_annotation reports it)."""
    from boardproof import sheet_authoring, sheet_editing

    try:
        root = write_layer.load(path)
    except Exception:  # noqa: BLE001 - the write path reports an unreadable sheet itself
        return None
    held = {(sheet_editing._ref(n), _unit_of(n)) for n in root.children
            if not n.is_atom and n.name == "symbol" and n.find_children("lib_id")}
    clash = []
    for s in specs:
        key = (s["ref"], s.get("unit", 1))
        if s["ref"].endswith("?"):
            continue
        if key in held:
            clash.append(f"{key[0]} unit {key[1]}")
        held.add(key)
    if not clash:
        return _further_reference_refusal(path, specs)
    return sheet_authoring.refusal(sheet_authoring.SheetAuthoringError(
        "duplicate_reference", f"{', '.join(clash)} already on the sheet or earlier in this call: a second symbol with the same reference and unit would be a "
        "duplicate reference; use another reference, or the next unit of the part; nothing was written"))


def _unit_refusal(sch: Any, specs: list[dict]) -> dict | None:
    """Refuse a spec whose unit its library symbol, as the sheet would embed it, does not have (issue 892)."""
    from boardproof import sheet_authoring, sheet_tree

    counts = sheet_tree._unit_counts(write_layer.parse_string(sch.to_sexp()))  # noqa: SLF001
    for i, spec in enumerate(specs):
        have, unit = counts.get(spec["lib_id"]), spec.get("unit", 1)
        if have is None or not 1 <= unit <= have:
            units = "its number of units cannot be read" if have is None else f"it has units 1 to {have}"
            return sheet_authoring.refusal(sheet_authoring.SheetAuthoringError(
                "invalid_spec", f"specs[{i}] asks unit {unit} of {spec['lib_id']}, and {units}; nothing was written"))
    return None


def _junction_refusal(path: Path, points: Any) -> dict | None:
    """Why ``points`` (add_junctions input) is refused before anything is read into the model (issue 892)."""
    from boardproof import sheet_authoring, sheet_editing

    def refused(reason: str) -> dict:
        return {**sheet_authoring.refusal(sheet_authoring.SheetAuthoringError("invalid_spec", reason + "; nothing was written")), "count": 0}

    if not isinstance(points, list) or not all(
            isinstance(p, (list, tuple)) and len(p) == 2 and all(sheet_editing.is_mm(v) for v in p) for p in points):
        return refused("points must be a list of [x, y] pairs of numbers")
    if (far := _far_refusal((f"points[{i}]", v) for i, p in enumerate(points) for v in p)) is not None:
        return far
    have = [sheet_editing._at(j)[:2] for j in write_layer.load(path).find_children("junction")]  # noqa: SLF001
    for i, point in enumerate(points):
        if any(sheet_editing._same(point, other) for other in have):  # noqa: SLF001
            return refused(f"points[{i}] {list(point)} already has a junction, on the sheet or earlier in this call")
        have.append((point[0], point[1]))
    return None


def _further_reference_refusal(path: Path, specs: list[dict]) -> dict | None:
    """Refuse a spec whose annotated reference a further top-level sheet of the sheet's project holds (issue 844)."""
    from boardproof import sheet_authoring, sheet_tree, whole_sheets

    try:
        root = sheet_authoring._find_root(path, None)  # noqa: SLF001
        beyond, unread = whole_sheets.beyond_root(root)
        # a sheet the root does not reach is no part of it yet: add_sheet_symbols asks when it is attached
        if not (beyond or unread) or path.resolve() not in {f.resolve() for f in sheet_tree.walk(root).files}:
            return None
    except sheet_authoring.SheetAuthoringError:  # no project is found for the sheet, so there are no further sheets to ask
        return None
    except Exception as exc:  # noqa: BLE001 - what the further sheets hold is then not known (issue 892)
        return sheet_authoring.refusal(sheet_authoring.SheetAuthoringError(
            "sheet_tree_incomplete", f"the further top-level sheets could not be asked ({type(exc).__name__}: {exc}); nothing was written"))
    if unread and any(not s["ref"].startswith("#") and not s["ref"].endswith("?") for s in specs):  # a part with its own reference
        return sheet_authoring.refusal(sheet_authoring.SheetAuthoringError(
            "sheet_tree_incomplete", f"{unread}; which references the project holds is not known; nothing was written"))
    held = {r["ref"] for r in beyond}
    if not (clash := sorted({s["ref"] for s in specs if not s["ref"].endswith("?") and s["ref"] in held})):
        return None
    return sheet_authoring.refusal(sheet_authoring.SheetAuthoringError(
        "duplicate_reference", f"{', '.join(clash)} already held below a further top-level sheet of the project; use another reference; nothing was written"))


def _duplicate_references(path: Path, among: set[str]) -> list[str]:
    """Annotated references in ``among`` (the pins of the nets that split) placed twice with the same unit on ``path``
    (the census of ``_duplicate_reference_refusal``); empty when the sheet or a symbol does not read: the caller only
    adds a hint to a refusal (issue 457)."""
    from collections import Counter

    from boardproof import sheet_editing

    try:
        root = write_layer.load(path)
        held = Counter((sheet_editing._ref(n), _unit_of(n)) for n in root.children
                       if not n.is_atom and n.name == "symbol" and n.find_children("lib_id"))
    except Exception:  # noqa: BLE001 - a hint only; the refusal stands without it
        return []
    return sorted({ref for (ref, _), k in held.items()
                   if k > 1 and ref in among and ref and not ref.endswith("?") and not ref.startswith("#")})


def _unit_of(node: Any) -> int:
    unit = node.find_children("unit")
    return (int(unit[0].get_float(0)) if unit else 1) or 1


def _new_symbol_nodes(root: Any, old_uuids: set[str]) -> list[Any]:
    """The placed-symbol nodes of ``root`` this call added (uuid not in ``old_uuids``), in file order, which is the order of the specs."""
    return [n for n in root.children
            if not n.is_atom and n.name == "symbol" and n.find_children("lib_id") and n.find_children("uuid")
            and n.find_children("uuid")[0].get_string(0) not in old_uuids]


def _apply_mirrors(root: Any, mirrors: list[str], old_uuids: set[str]) -> None:
    """Give the i-th symbol node this call added (uuid not in ``old_uuids``) the i-th entry of ``mirrors`` (spec order, "" for none) as a
    ``(mirror x|y)`` node right after ``(at ..)``, where KiCad writes it, through the write layer. Paired by position, not by
    reference: two ``R?`` specs are two placements."""
    for node, axis in zip(_new_symbol_nodes(root, old_uuids), mirrors, strict=False):
        if not axis or node.find_children("mirror"):
            continue
        at = node.find_children("at")[0]
        node.children.insert(node.children.index(at) + 1, write_layer.SExp.list("mirror", write_layer.symbol(axis)))


def _check_mirrors(content: str, mirrors: list[str], old_uuids: set[str]) -> None:
    """Self-check (decision 4): the text about to be written holds the mirror each new symbol was asked for."""
    from boardproof import sheet_editing

    nodes = _new_symbol_nodes(write_layer.parse_string(content), old_uuids)
    wrong = []
    for i, axis in enumerate(mirrors):
        if not axis:
            continue
        node = nodes[i] if i < len(nodes) else None
        actual = None if node is None else (node.find_children("mirror")[0].children[0].value if node.find_children("mirror") else "")
        if actual != axis:
            wrong.append({"reference": f"{sheet_editing._ref(node)} unit {_unit_of(node)}" if node is not None else f"spec {i}",
                          "expected": axis, "actual": actual})
    if wrong:
        raise SchematicWriteNotVerified(
            f"the mirror of {len(wrong)} new symbol(s) did not survive into the text; the sheet was left unchanged",
            [{"file": "sheet", "check": "mirror", "subject": w["reference"], "expected": w["expected"], "actual": w["actual"]} for w in wrong],
            {"missing": [w["reference"] for w in wrong], "unexpected": [], "tolerated": []}, None)


_LABEL_TAG = {"label": "label", "global": "global_label", "hier": "hierarchical_label"}


def _new_label_nodes(root: Any, tag: str, old_uuids: set[str]) -> list[Any]:
    """The label nodes of ``tag`` this call added (uuid not in ``old_uuids``), in file order."""
    return [n for n in root.children if not n.is_atom and n.name == tag and n.find_children("uuid")
            and n.find_children("uuid")[0].get_string(0) not in old_uuids]


def _label_justify_words(node: Any) -> list[str]:
    return [str(a.value) for e in node.find_children("effects") for j in e.find_children("justify") for a in j.children]


def _apply_label_justify(root: Any, justify: list[tuple[str, str, list[str], int]], old_uuids: set[str]) -> None:
    """Issue 267: write the asked justify words into the raw ``(justify ..)`` of the labels this call added.
    ``justify`` holds (kind, text, words, n) per spec that asked for one; n counts the specs of its kind before it (asking or not),
    which is the place of its node among the new nodes of that kind's tag (kicad_tools' add_label takes no justify and stores
    its own default)."""
    from boardproof import sheet_editing

    for kind, _text, words, k in justify:
        nodes = _new_label_nodes(root, _LABEL_TAG[kind], old_uuids)
        if k < len(nodes):
            sheet_editing._set_justify(nodes[k], words)


def _check_label_justify(content: str, justify: list[tuple[str, str, list[str], int]], old_uuids: set[str]) -> None:
    """Self-check (decision 4): the text about to be written holds, in the raw node, the text and justify words each new label was asked for."""
    root = write_layer.parse_string(content)
    wrong: list[dict] = []
    for kind, text, words, k in justify:
        nodes = _new_label_nodes(root, _LABEL_TAG[kind], old_uuids)
        node = nodes[k] if k < len(nodes) else None
        actual = None if node is None else " ".join(_label_justify_words(node))
        if node is None or node.get_string(0) != text or actual != " ".join(words):
            wrong.append({"subject": text, "expected": " ".join(words), "actual": actual})
    if wrong:
        raise SchematicWriteNotVerified(
            f"the justify of {len(wrong)} new label(s) did not survive into the text; the sheet was left unchanged",
            [{"file": "sheet", "check": "label_justify", **w} for w in wrong],
            {"missing": [w["subject"] for w in wrong], "unexpected": [], "tolerated": []}, None)


def _hide_power_references(root: Any, old_uuids: set[str]) -> int:
    """Hide the Reference text of each symbol this call added whose Reference starts with ``#`` (a power symbol or a
    PWR_FLAG), as KiCad does when it places one (issue 202; measured: no ``#`` reference of the installed demo sheets is
    visible). Symbols already on the sheet are never touched. Returns how many were hidden."""
    from boardproof import sheet_editing

    done = 0
    for node in root.children:
        if node.is_atom or node.name != "symbol" or not node.find_children("lib_id") or not node.find_children("uuid"):
            continue
        if node.find_children("uuid")[0].get_string(0) in old_uuids or not sheet_editing._ref(node).startswith("#"):
            continue
        prop = sheet_editing._property(node, "Reference")
        if prop is not None and not sheet_editing._hidden(prop):
            sheet_editing._set_hidden(prop, True)
            done += 1
    return done


def _place_symbol_texts(content: str, old_uuids: set[str]) -> str:
    """``content`` with the Reference and Value texts of each symbol this call added where its library symbol has them, checked
    on the text that is returned."""
    from boardproof import sheet_authoring, sheet_editing

    node = write_layer.parse_string(content)
    for symbol in _new_symbol_nodes(node, old_uuids):
        sheet_editing.place_library_texts(node, symbol)
    content = write_layer.serialise(node) + chr(10)
    node = write_layer.parse_string(content)
    if wrong := [f"{sheet_editing._ref(n)}: {fault}" for n in _new_symbol_nodes(node, old_uuids) for fault in sheet_editing.library_text_faults(node, n)]:
        raise sheet_authoring.SheetAuthoringError("write_not_verified", f"check symbol_texts: {'; '.join(wrong[:5])}; nothing was written",
                                                  check="symbol_texts", problems=wrong[:sheet_editing.MAX_LISTED])
    return content


_NO_NET_NAME = frozenset({"create_sheets", "set_title_block", "set_paper", "confirm_rename_project", "confirm_assembly_variants"})
_CLASS_VIEW = """        Net classes are judged in the root sheet this call works with. net_classes_checked false in the answer says they
        were not, or not completely, with the reason in net_class_note: for example the project root is not told, or
        another project in the sheet's folder or in a folder above uses the sheet (check again with that project's root
        sheet) or cannot be read. A project elsewhere that uses the sheet is not found."""


def _field_class_changes(path: Path, changed: dict) -> tuple[dict | None, dict]:
    """(refusal, keys of the answer) for a write of symbol fields, which can rename or re-class a net through a text
    variable. A class change is refused before anything is written: nobody asked for a net to change (issue 777). Where the
    classes cannot be compared at all (the project root is not told), the answer says so and nothing is refused."""
    from boardproof import sheet_authoring, sheet_editing, sheet_rename, write_layer

    try:
        tree, standalone = sheet_editing._tree_for(path, None)
        lost, report = sheet_rename.staged_class_changes(tree, changed, standalone)
    except (sheet_authoring.SheetAuthoringError, write_layer.WriteLayerError, OSError) as exc:
        if getattr(exc, "scratch_copy", False):  # the tool's own write and self-check run, and answer
            return None, sheet_rename.not_compared(f"{sheet_rename.SCRATCH_NOT_WRITTEN} ({sheet_authoring.why_of(exc)})")
        if not isinstance(exc, sheet_authoring.SheetAuthoringError):
            raise
        return sheet_authoring.refusal(exc), {}
    if lost:
        error = sheet_authoring.SheetAuthoringError("net_rule_orphaned", sheet_rename.orphan_refusal_text(lost), **report)
        return sheet_authoring.refusal(error), {}
    return None, report


def _added_class_changes(path: Path, written: Path) -> dict:
    """What the staged ``written`` does to the net classes of the project against ``path`` (issue 777). Named, not
    refused: the call asks for what is added, and a join or a new name of an automatic net is part of it."""
    from boardproof import sheet_authoring, sheet_editing, sheet_rename, write_layer

    try:
        tree, standalone = sheet_editing._tree_for(path, None)
        return sheet_rename.staged_class_changes(tree, {path.resolve(): write_layer.load(written)}, standalone)[1]
    except sheet_authoring.SheetAuthoringError as exc:
        return sheet_rename.not_compared(exc)


def _per_use_class_scope(path: Path) -> dict:
    """The keys of fix_annotation's answer when its per-use step judged ``path`` as a root it is not known to be."""
    from boardproof import sheet_authoring, sheet_editing, sheet_rename

    try:
        tree, standalone = sheet_editing._tree_for(path, None)
    except sheet_authoring.SheetAuthoringError as exc:
        return sheet_rename.not_compared(exc)
    if not standalone and tree.root.resolve() != path.resolve():
        standalone = f"{path.name} is not the root sheet {tree.root.name}"
    scope, why = sheet_rename.class_scope(tree, standalone, edited=tree.files)
    return sheet_rename.not_compared(why) if scope in ("unprovable", "partial") else {}


def _write_schematic_utf8(
    sch: Any, path: Path, *, added_refs: set[str] = frozenset(), reattach: bool = False,
    mirrors: list[str] | None = None, old_uuids: set[str] = frozenset(),
    field_overrides: list[dict] | None = None, hide_power_references: bool = False, dry_run: bool = False,
    report: dict | None = None, label_justify: list[tuple[str, str, list[str], int]] | None = None,
    old_label_uuids: set[str] = frozenset(), stubs: label_stubs.SpecStubs | None = None, proven: dict[str, Any] | None = None,
    notice: dict | None = None, power: Any = None,
) -> dict | None:
    """Write a kicad_tools high-level ``Schematic`` to ``path`` as UTF-8.

    Replaces ``sch.write(path)`` (build ticket 12). kicad_tools 0.20.0's
    ``Schematic.write()`` calls ``Path.write_text(content)`` without an
    encoding, so on Windows it writes the platform code page (cp1252 here).
    A character cp1252 lacks (``Ω``) raised after the file was truncated and
    left a 0-byte ``.kicad_sch``; one it has (``µ``) was written as a single
    byte that is not UTF-8, and KiCad read that label back as an empty
    string. KiCad files are UTF-8.

    The text goes to a temporary sibling first and is read back; only a
    read-back equal to what was written replaces the original with
    ``os.replace``. Any failure (an unencodable lone surrogate, a short
    write) raises and leaves the original byte-identical. Before the move,
    ``_verify_schematic_write`` checks the content (build ticket 38): every
    top-level node of the original unchanged, and kicad-cli's netlist with
    every component and net it had plus the ``added_refs``; a mismatch raises
    ``SchematicWriteNotVerified``. Newlines are translated as before
    (``write_text`` default, CRLF on Windows). Build ticket 44 moves this onto
    the write layer.

    ``dry_run`` (GitHub issue 124) runs this same path up to the move and stops there: the text is staged in a
    temporary folder instead of beside the sheet, every check runs on it as for a real write, and ``path`` is never
    replaced, so no lock check is made (nothing is written). ``report``, when given, receives ``nets`` (the net
    change of the staged text against ``path``, ``sheet_editing.net_change``) and ``content`` (the staged text).
    ``notice``, when given, receives what the caller adds to its answer (``_verify_schematic_write``).
    ``power`` (``power_values.PowerValues``, issue 701) sets the values of the new power symbols and says their nets.
    Returns the instance data of the re-attachment (``None`` without ``reattach``).
    """
    write_layer.check_not_linked(path)  # a dry run too: it refuses what the real call would refuse (issue 811)
    if not dry_run:
        write_layer.check_writable(path)  # nothing is touched while KiCad holds the sheet (GitHub issue 68)
        write_layer.check_not_read_only(path)
    if getattr(sch, "_synthesized_pwr_defs", None):
        # write() would also emit kicad_tools_pwr sidecars, with the platform
        # encoding. This toolset never synthesizes power symbols (add_power
        # uses the stock power: library), so refuse rather than skip them.
        raise RuntimeError("synthesized power symbols need kicad_tools' sidecar files; not written")
    sch.auto_size_paper()  # what write() does by default
    content = _schematic_text(sch)
    instance_data: dict | None = None
    if reattach:
        content, instance_data = _reattach_to_tree(content, path)
    if mirrors and any(mirrors):  # GitHub issue 111: kicad_tools' add_symbol has no mirror parameter
        node = write_layer.parse_string(content)
        _apply_mirrors(node, mirrors, set(old_uuids))
        content = write_layer.serialise(node) + chr(10)
        _check_mirrors(content, mirrors, set(old_uuids))
    if stubs:  # issue 523: the wires, and the exact place of the labels (kicad_tools rounds to 0.01 mm, a pin may need 0.005)
        node = write_layer.parse_string(content)
        stubs.draw(node)
        content = write_layer.serialise(node) + chr(10)
    if label_justify:  # GitHub issue 267: kicad_tools' add_label has no justify parameter
        node = write_layer.parse_string(content)
        _apply_label_justify(node, label_justify, set(old_label_uuids))
        content = write_layer.serialise(node) + chr(10)
        _check_label_justify(content, label_justify, set(old_label_uuids))
    if hide_power_references:  # only add_symbols and the power symbols of add_labels place symbols
        node = write_layer.parse_string(content)
        if _empty_placeholders(node, set(old_uuids)):
            content = write_layer.serialise(node) + chr(10)
    expected_fields: dict[str, dict[str, str]] | None = None
    deferred: Exception | None = None
    if field_overrides is not None:  # GitHub issue 162: take over every field of the library symbol, as KiCad does
        node = write_layer.parse_string(content)
        try:
            expected_fields = _apply_library_fields(node, field_overrides, set(old_uuids))
            content = write_layer.serialise(node) + chr(10)
        except _FieldPairingError as exc:
            deferred = exc  # raised after the token and netlist checks, so a damaged text is reported by those first
    if hide_power_references:  # GitHub issue 202: KiCad hides the Reference of every power symbol it places
        from boardproof import sheet_flags

        node = write_layer.parse_string(content)
        stated, left_out = sheet_flags.state_new_symbols(node, set(old_uuids), path)  # GitHub issue 672: KiCad 10 states (in_pos_files ..)
        if left_out and report is not None:
            report["position_flag_not_stated"] = left_out
        if _hide_power_references(node, set(old_uuids)) or stated:
            content = write_layer.serialise(node) + chr(10)
    if field_overrides is not None:  # issue 721: add_symbols; power.apply does this for add_labels
        content = _place_symbol_texts(content, set(old_uuids))
    if power is not None:
        node = write_layer.parse_string(content)
        power.apply(node)
        content = write_layer.serialise(node) + chr(10)
        power.check(content)
    if proven:  # GitHub issue 607: the copy of a symbol that extends another is the one proven to be KiCad's
        symbol_libs.check_embedded(write_layer.parse_string(content), proven)
    if "\r" in content:  # backstop: the tools refuse \r in their input before this
        raise ValueError("carriage return in the schematic text; kicad_tools would write it unescaped")
    if notice is not None:  # issue 881, a dry run too
        notice.update(version_reading.added_places([(path, write_layer.parse_string(content))]))
    scratch = tempfile.TemporaryDirectory(prefix="boardproof-sch-dry-") if dry_run else None
    tmp = (Path(scratch.name) if scratch is not None else path.parent) / f"{path.name}.{secrets.token_hex(6)}.utf8.tmp"  # per call (issue 857)
    try:
        write_layer.reserve_temp(tmp, path)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(content)
            write_layer.to_disk(fh)
        if tmp.read_text(encoding="utf-8") != content:
            raise OSError(f"read-back of the written schematic differs from its content; {path.name} left unchanged")
        nets = _verify_schematic_write(path, tmp, set(added_refs), expected_fields, **({"stub_check": stubs.problems} if stubs else {}),
                                       **({"tell_nets": True} if report is not None else {}),
                                       **({"notice": notice} if notice is not None else {}))
        if notice is not None:  # every caller of this function passes one and puts it into its answer
            notice.update(_added_class_changes(path, tmp))
        if deferred is not None:
            raise deferred
        if power is not None:
            power.tell(content, (notice or {}).get("compared"))
        if report is not None:
            report["nets"], report["content"] = nets, content
        if not dry_run:
            write_layer.check_writable(path)  # KiCad may have opened the sheet while the checks ran
            write_layer.replace_file(tmp, path)  # retries a transient sharing denial, then file_busy
    finally:
        tmp.unlink(missing_ok=True)
        if scratch is not None:
            scratch.cleanup()
    return instance_data


# --------------------------------------------------------------------------
# Orthogonal wire routing (archived backlog P2-06)
#
# Found by real visual inspection of a rendered golden-path schematic
# (2026-09-03), not by any automated check: kicad_tools' add_wire() draws a
# SINGLE straight segment between p1 and p2 regardless of angle, so any
# non-axis-aligned pair produces a diagonal slash across the sheet. ERC is
# perfectly happy with that (a diagonal wire is electrically identical to an
# L-shaped one -- same two endpoints), which is exactly why nobody caught it
# until a human looked at the PDF. Universal schematic convention is
# horizontal/vertical runs with right-angle corners.
#
# kicad_tools *does* ship a private Schematic._route_orthogonal(), but it is
# unusable here for three reasons, so this module computes its own path and
# emits the segments via the public add_wire_path():
#   1. it calls add_wire() WITHOUT forwarding snap -- i.e. it hardcodes the
#      exact grid-snap bug this module has already had to fix twice (see the
#      WARNINGs on add_wires/add_labels below);
#   2. it only ever produces an L (one corner), never a Z, so two pins that
#      face the same direction get a wire that leaves one of them sideways;
#   3. it's private, and its "auto" rule ignores pin orientation entirely.
# Worth an upstream PR per docs/ARCHITECTURE.md's kicad-tools contribution policy.
# --------------------------------------------------------------------------

HORIZONTAL = "horizontal"
VERTICAL = "vertical"
_AXES = (HORIZONTAL, VERTICAL)
_ROUTE_MODES = ("direct", "orthogonal")

#: kicad_tools' own Schematic.POINT_TOLERANCE -- the distance within which a
#: coordinate is considered to be "on" a pin.
_POINT_TOLERANCE = 0.1

Point = tuple[float, float]


def _close(a: float, b: float, tol: float = 1e-6) -> bool:
    return abs(a - b) <= tol


def _grid_round(value: float, grid: float) -> float:
    if not grid:
        return value
    return round(round(value / grid) * grid, 4)


def _dedupe(points: list[Point]) -> list[Point]:
    """Drop consecutive coincident waypoints (a grid-rounded dogleg can
    collapse onto an endpoint), so no zero-length wire segment is emitted."""
    out: list[Point] = []
    for pt in points:
        if not out or not (_close(out[-1][0], pt[0]) and _close(out[-1][1], pt[1])):
            out.append(pt)
    return out


def plan_orthogonal_route(
    p1: Point,
    p2: Point,
    *,
    axis1: str | None = None,
    axis2: str | None = None,
    first: str | None = None,
    grid: float = 1.27,
) -> list[Point]:
    """Compute a Manhattan (right-angle-only) waypoint path from p1 to p2.

    Pure geometry -- no schematic mutation, no I/O. Returns the full waypoint
    list *including* both endpoints, so ``len(result) - 1`` segments are
    needed. The endpoints are returned exactly as given: routing changes only
    the drawn path, never where the wire lands, so it can never alter
    connectivity relative to a direct wire.

    Args:
        p1/p2: endpoints.
        axis1/axis2: the axis the wire should leave p1 / enter p2 along
            (``"horizontal"``/``"vertical"``), where known -- normally derived
            from the pin each endpoint sits on, so the wire leaves a pin along
            the pin's own stub rather than sideways.
        first: explicit override for the first leg's direction; wins over
            axis1/axis2.
        grid: schematic grid, used to keep a Z-path's dogleg on-grid.

    Shapes produced:
        * already axis-aligned -> one straight segment (identical to
          ``route="direct"`` for such a pair);
        * endpoints facing *different* axes, or only one axis known -> an
          **L** (one corner);
        * endpoints facing the *same* axis -> a **Z** (two corners, dogleg at
          the midpoint), because an L would have to leave one of the two pins
          sideways;
        * nothing known -> L, leaving along whichever axis has the longer run
          (most symbol pins point left/right, so a predominantly horizontal
          connection most often wants to leave horizontally).
    """
    x1, y1 = float(p1[0]), float(p1[1])
    x2, y2 = float(p2[0]), float(p2[1])
    p1 = (x1, y1)
    p2 = (x2, y2)

    if _close(x1, x2) or _close(y1, y2):
        return [p1, p2]

    if first in _AXES:
        axis1, axis2 = first, None
    if axis1 not in _AXES:
        axis1 = None
    if axis2 not in _AXES:
        axis2 = None

    if axis1 is not None and axis2 is not None and axis1 == axis2:
        # Z path: both endpoints face the same way, so a single corner would
        # necessarily leave one of them sideways. Dogleg halfway between.
        if axis1 == HORIZONTAL:
            mid = _grid_round((x1 + x2) / 2.0, grid)
            if not min(x1, x2) < mid < max(x1, x2):
                mid = (x1 + x2) / 2.0
            return _dedupe([p1, (mid, y1), (mid, y2), p2])
        mid = _grid_round((y1 + y2) / 2.0, grid)
        if not min(y1, y2) < mid < max(y1, y2):
            mid = (y1 + y2) / 2.0
        return _dedupe([p1, (x1, mid), (x2, mid), p2])

    if axis1 is None:
        if axis2 is not None:
            # An L that enters p2 along axis2 leaves p1 along the other axis.
            axis1 = VERTICAL if axis2 == HORIZONTAL else HORIZONTAL
        else:
            axis1 = HORIZONTAL if abs(x2 - x1) >= abs(y2 - y1) else VERTICAL

    corner = (x2, y1) if axis1 == HORIZONTAL else (x1, y2)
    return _dedupe([p1, corner, p2])


def _pin_axis_index(sch: Any) -> list[tuple[Point, str | None]]:
    """Best-effort map of absolute pin position -> the axis that pin points
    along, for every placed symbol in ``sch``.

    A pin's ``angle`` is the direction its graphic extends into the symbol
    body; the wire therefore runs along that same axis (mod 180), and the
    symbol's own rotation adds to it. The library's Y-up -> schematic Y-down
    flip negates the angle, which cannot change an axis taken mod 180, so it
    is safely ignored here.

    Two different pins landing on the same point with conflicting axes yields
    ``None`` (unknown) for that point rather than an arbitrary pick. Entirely
    best-effort: any symbol whose definition can't be resolved is skipped, and
    routing simply falls back to its geometric heuristic.
    """
    index: dict[Point, set[str]] = {}
    for symbol in getattr(sch, "symbols", []) or []:
        symbol_def = getattr(symbol, "symbol_def", None)
        pins = getattr(symbol_def, "pins", None) or []
        for pin in pins:
            try:
                pos = symbol.pin_position(pin.number or pin.name)
            except Exception:  # noqa: BLE001 - best-effort hint only
                continue
            axis = HORIZONTAL if (float(pin.angle) + float(symbol.rotation)) % 180 == 0 else VERTICAL
            index.setdefault((round(pos[0], 2), round(pos[1], 2)), set()).add(axis)
    return [(pos, next(iter(axes)) if len(axes) == 1 else None) for pos, axes in index.items()]


def _axis_at(index: list[tuple[Point, str | None]], point: Point, tol: float = _POINT_TOLERANCE) -> str | None:
    for pos, axis in index:
        if abs(pos[0] - point[0]) <= tol and abs(pos[1] - point[1]) <= tol:
            return axis
    return None



def _attribute_records(tree: Any, root_path: Path, records: list) -> tuple[list, list]:
    """Records of ``kicad_tools`` name a sheet by "" (the root) or its file's base name. Return (records with
    the sheet renamed to the path relative to the project root, records whose base name two sheet files
    share): such a record is never guessed onto one of them (issue 184)."""
    root_resolved = root_path.resolve()
    by_name: dict[str, list[str]] = {}
    for sheet in tree.files:
        if sheet.resolve() != root_resolved:
            by_name.setdefault(sheet.name, []).append(tree.rel(sheet))
    kept: list = []
    ambiguous: list = []
    for record in records:
        targets = by_name.get(getattr(record, "sheet", ""), [])
        if len(targets) > 1:
            ambiguous.append(record)
        elif targets and dataclasses.is_dataclass(record):
            kept.append(dataclasses.replace(record, sheet=targets[0]))
        else:
            kept.append(record)
    return kept, ambiguous


def _refine_connectivity(tree: Any, root_path: Path, unconnected: list, issues: list, missing: list, own: tuple[list, list] = ([], [])):
    """Replace the unconnected pins and floating-wire findings of ``kicad_tools`` by the raw reading
    of ``connectivity_check`` and drop power symbols from ``missing`` (they are never in a netlist).
    A sheet is named by its path relative to the project root, "" for the root (issue 184); a
    ``kicad_tools`` record that names only a base name shared by two sheet files is attributed to neither:
    it makes the check incomplete when it could matter (a missing_from_netlist entry, an issue other than
    possible_floating_wire, or a pin of a symbol whose library symbol is not embedded)."""
    found: list[dict] = []
    marked: list[dict] = []
    kept_issues: list = []
    power: set[tuple[str, str]] = set()
    root_resolved = root_path.resolve()
    unconnected, amb_unconnected = _attribute_records(tree, root_path, unconnected)
    issues, amb_issues = _attribute_records(tree, root_path, issues)
    missing, amb_missing = _attribute_records(tree, root_path, missing)
    unconnected += own[0]  # read by this code per sheet file, already named by relative path: never ambiguous
    issues += own[1]
    amb_issues = [i for i in amb_issues if getattr(i, "type", "") != "possible_floating_wire"]  # re-read raw for every sheet
    names = {}
    amb_libless: set[str] = set()
    for sheet in tree.files:
        name = "" if sheet.resolve() == root_resolved else tree.rel(sheet)
        names[sheet] = name
        raw = write_layer.load(sheet)
        sub_found, sub_marked = connectivity_check.unconnected_pins(raw, name, unconnected)
        found += sub_found
        marked += sub_marked
        kept_issues += connectivity_check.refine_issues(raw, [i for i in issues if getattr(i, "sheet", "") == name], name)
        power |= {(name, ref) for ref in connectivity_check.power_symbol_references(raw)}
        if any(u.reference in connectivity_check.unembedded_references(raw) and u.sheet == sheet.name for u in amb_unconnected):
            amb_libless.add(sheet.name)
    if amb_missing or amb_issues or amb_libless:
        raise ValueError(
            "a kicad_tools record names only a base name that two sheet files share, so it cannot be attributed to one sheet: "
            + ", ".join(sorted({r.sheet for r in amb_missing + amb_issues} | amb_libless))
        )
    known = set(names.values())
    kept_issues += [i for i in issues if getattr(i, "sheet", "") not in known]
    missing = [m for m in missing if (m.sheet, m.reference) not in power]
    return found, marked, kept_issues, missing


def _as_dry_run(result: dict, renames: dict[str, str]) -> dict:
    """A tool's result as a dry run's (GitHub issue 124): the result the real call would give, with the keys in
    ``renames`` renamed (``placed`` to ``would_place``, the repo's would_* convention), ``written`` false and
    ``dry_run`` true."""
    out = {renames.get(key, key): value for key, value in result.items()}
    out.update(written=False, dry_run=True)
    return out


def _read_only(tool_fn):
    """Mark a tool function of ``build`` as read-only (``readOnlyHint`` true). Every function defined
    in ``build`` is a tool and is registered by the end of ``build`` (issue 147), except one whose name
    starts with an underscore, which is a helper and is never registered (issue 447): there is no list
    to add a new tool to. A tool without this mark is a writing tool (destructive, not read-only)."""
    tool_fn._kicad_read_only = True
    return tool_fn


def _tool_functions(build_locals: dict) -> list:
    """The tools among ``build``'s locals: every function defined in ``build`` (issue 147) except one whose
    name starts with an underscore, which is a helper and is never registered (issue 447)."""
    return [
        tool_fn for name, tool_fn in build_locals.items()
        if inspect.isfunction(tool_fn) and tool_fn.__qualname__.startswith("build.<locals>.")
        and not name.startswith("_")  # the binding name: functools.wraps copies __name__
    ]


def _nets_shown(nets: dict, detail: bool) -> dict:
    """The net change of add_symbols (issue 261): the new pins' nets (``created``) are expected and cut to the
    first 20 without ``detail``; extended (a new pin landing on an existing net can be accidental), merged, renamed,
    split and removed change existing connectivity and stay in full. The counts are of the lists as sheet_editing bounds them
    (at most 50 each; its ``truncated`` says more exist)."""
    if detail:
        return nets
    out = dict(nets)
    out.update(output_detail.listing("created", nets.get("created", []), False))
    return out


def _connectivity_of(sch_path: str) -> dict:
    """``check_connectivity``'s engine, also for ``run_pre_order_check`` (through ``project_check``)."""
    path = Path(sch_path)
    if not path.is_file():
        return _incomplete(f"file not found: {sch_path}")
    try:
        from kicad_tools.cli.sch_find_unconnected import analyze_schematic
        from kicad_tools.schema import Schematic

        # analyze_schematic's netlist-export cross-check shells out to
        # kicad-cli internally (same Windows-discovery gap as run_erc and
        # run_fix_annotation -- this is the fifth site in this project).
        # Without this the cross-check silently degrades. Found 2026-09-04
        # while tracking down why a full test run kept rewriting
        # tests/fixtures/*-netlist.kicad_net: that export is this call's
        # side effect, written next to the *input* schematic.
        ensure_kicad_cli_on_path()
        from kicad_tools.cli.sch_set_footprint import _collect_schematic_files

        from boardproof import sheet_tree, whole_sheets

        tree = sheet_tree.walk(path)
        if (refused := _sheet_tree_refusal(tree, kicad_tools_writes=False)) is not None:
            return refused
        try:  # analyze_schematic runs kicad-cli past our wrappers (issue 821)
            kicad_cli.require_whole_sheets(path)
        except kicad_cli.SheetsNotWholeError as exc:
            return _incomplete(f"connectivity check could not complete: {exc}", error="sheet_tree_incomplete", **tree.report())
        schematic = write_layer.load_model(Schematic, path)
        unconnected, issues, missing_from_netlist = analyze_schematic(schematic, root_path=path)
        # kicad_tools walks the tree itself but follows only "Sheetfile": a sheet reached
        # through KiCad 6's "Sheet file" is analysed here, sheet by sheet (build ticket 26).
        walked = {p.resolve() for p in _collect_schematic_files(path)}
        if walked - set(tree.files):
            return _incomplete(
                "kicad_tools read a sheet the root does not reference: "
                + ", ".join(sorted(str(p) for p in walked - set(tree.files))),
                **tree.report(),
            )
        project = whole_sheets.read_project(tree)  # issue 837: the further top-level sheets are analysed too
        if project.not_read:
            return _incomplete(f"connectivity check could not complete: {project.unread_reason}", error="sheet_tree_incomplete",
                               **tree.report(), **project.keys())
        tree = project.tree
        for name in project.read:  # their parts against the netlist KiCad exports with that sheet as root
            top = path.with_name(name)
            _u, _i, missed = analyze_schematic(write_layer.load_model(Schematic, top), root_path=top)
            missing_from_netlist += [dataclasses.replace(m, sheet=m.sheet or name) for m in missed]
        analysed = [tree.rel(f) for f in tree.files if f in walked]
        own: tuple[list, list] = ([], [])
        for sheet in tree.files:
            if sheet in walked:
                continue
            analysed.append(tree.rel(sheet))
            sub_unconnected, sub_issues, _ = analyze_schematic(write_layer.load_model(Schematic, sheet), root_path=None)
            own[0].extend(dataclasses.replace(u, sheet=tree.rel(sheet)) for u in sub_unconnected)
            own[1].extend(dataclasses.replace(i, sheet=tree.rel(sheet)) if hasattr(i, "sheet") else i for i in sub_issues)
        # kicad_tools' wire graph knows nothing of no-connect markers, direct pin-to-pin touches,
        # wire ends on pins and project-library power symbols (issue 109): re-read each sheet raw.
        unconnected, no_connect_pins, issues, missing_from_netlist = _refine_connectivity(
            tree, path, unconnected, issues, missing_from_netlist, own
        )
        # issue 879: the places KiCad 11 reads as another circuit than KiCad 10
        issues = [*issues, *version_reading.issues(tree)]
    except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
        return _incomplete(f"connectivity check could not complete: {exc}")
    return {
        **tree.report(),
        **project.keys(),
        "analysed_sheets": analysed,
        "status": "ok",
        "unconnected_pins": _to_jsonable(unconnected),
        "unconnected_count": len(unconnected),
        "no_connect_pins": no_connect_pins,
        "no_connect_count": len(no_connect_pins),
        "connection_issues": _to_jsonable(issues),
        "missing_from_netlist": _to_jsonable(missing_from_netlist),
    }


def build(mcp: MCPServer) -> list[str]:
    """Register the schematic toolset. See toolsets/registry.py for the contract."""

    def add_symbols(sch_path: str, specs: list[dict], dry_run: bool = False, detail: bool = False) -> dict:
        """Place one or more symbols onto an existing schematic in one call.

        Each spec: lib_id, x, y, ref (required); value, rotation, footprint,
        unit, in_bom, dnp, snap, mirror, properties (optional). Batch-oriented -- never loop this one
        symbol at a time.

        A symbol this call places whose reference starts with # (a power symbol, a PWR_FLAG) gets its Reference
        text hidden, as KiCad does when it places one (issue 202); other references stay visible. There is deliberately no opt-out
        (a visible #PWR text is clutter KiCad never draws, and a spec key for it would be one more thing to get wrong):
        add_symbols and add_labels always hide a # Reference, and set_properties shows one afterwards. Existing symbols
        are not touched.

        The Reference and Value texts of each new symbol are put where its library symbol has them (place, angle and
        justification, turned and mirrored with the symbol), for power symbols and all others; a text the library symbol
        does not place stays above the origin. KiCad's automatic field placement, which may move the texts afterwards, is not
        applied; set_property_positions moves them.

        In a sheet of file version 20260101 or later (KiCad 10) each new symbol states in_pos_files, as in KiCad: the library
        symbol's value, yes when that has none. A unit of a multi-unit part already placed in the project takes the value its placed
        units state; where they differ, state nothing or cannot be read (no one readable project holds the sheet), it states nothing
        and position_flag_not_stated lists the reference (the key is absent otherwise). An older
        sheet cannot hold it, so there the symbol states nothing; set_symbol_flags sets it and says how
        to upgrade the sheet.

        A sheet older than version 20260101 gets the library symbol as that version can read it: tokens it does not know are written in
        its words, or left out where drawing, parts and nets stay the same (in_pos_files, for example). private_fields_left_out
        lists, by lib_id, the private fields that a copy added by this call lacks (absent when there are none; a copy the sheet already holds is not
        looked at; KiCad's ERC lists a part with such a copy as lib_symbol_mismatch). A symbol that needs a newer version (stacked pin numbers like
        [1,3], a local power symbol, jumper pins, hatched fills, rounded rectangles, text box margins) is refused as symbol_needs_newer_sheet with what it needs, nothing written.

        A spec whose ref (not ending in ?) and unit are already on the sheet is refused as duplicate_reference, nothing written.

        Library fields (issue 162): like a symbol placed by hand in KiCad, each new instance takes over every
        field of its library symbol -- Footprint, Datasheet, Description, LCSC and any custom field -- with the
        library's hidden state, and the library's Value unless the spec gives `value`. A field the library
        lacks stays absent. ki_keywords and ki_fp_filters stay in the library symbol, as in KiCad (issue 342). Overrides win: `footprint` (as before) and `properties`, an object
        {field name: text | {value, hidden}} that sets or adds fields (a field the library lacks is added
        hidden unless "hidden": false; Reference, Value and a name with edge white space are refused as
        invalid_spec; giving the footprint in both `footprint` and `properties` is refused; units of one
        symbol must ask for the same fields). Before the sheet is replaced, kicad-cli's netlist of the
        project must carry those fields on every new component, else the call is refused
        as a failed write check (check netlist_follows_fields) and the sheet stays unchanged. Fields of existing symbols change with set_properties, and replace_symbols
        takes a new library symbol's fields with library_fields true.

        mirror (issue 111): "x", "y" or "" (none; the default). KiCad applies the rotation first and
        then the mirror: "y" flips the symbol left to right (a connector's pins that were on its left
        are on its right, each pin keeping its row), "x" flips it top to bottom. It is stored as
        (mirror x|y) after (at ..) and read back in `symbols` as `mirror`, with the pin points already
        transformed. rotation is the number 0, 90, 180 or 270 and unit a whole number from 1, both as JSON
        numbers (a string such as "90" or "1", or unit 1.0, is refused, not converted). A key that is not listed,
        a missing required key, a non-numeric x or y or any other mirror value is refused as invalid_spec naming it (nothing written).

        Positions are placed as given (issue 86): the origin is NOT rounded to the 1.27 mm grid
        unless a spec carries "snap": true, because existing callers place at arbitrary
        coordinates. The result reads back every symbol and unit that was written, from the raw
        sheet: `symbols` ({reference, uuid, lib_id, unit, at, rotation, mirror, asked, pin_count,
        off_grid_pins}, and pins [{number, name, x, y}] ONLY with detail=true), `snapped` (what "snap": true
        moved), `grid`. The default answer carries no pin points: with detail=true use them, or wire by pin with
        connect_pins, or read them with get_symbol_pins, and do not compute them.

        Size (issue 230): without detail (the default) the answer lists placed and symbols for the first 20 symbols only
        (placed_count and symbols_count are the full counts, `*_truncated: true` says a list was cut) and a symbol entry
        has pin_count and off_grid_pins but not its pins list; every symbol with an off-grid pin is listed in full under
        off_grid_symbols ({reference, off_grid_pins}) and snapped are never cut; stale_instance_symbols lists its
        first 20 references with stale_instance_symbols_count (the full count) and stale_instance_symbols_truncated. In nets, created
        (the nets of the new pins) lists its first 20 entries with created_count and created_truncated; extended,
        merged, renamed, split, removed and the counts stay in full. detail=true
        gives every symbol with its pins ({number, name, x, y}).

        A lib_id's library nickname is resolved as KiCad does: the project's sym-lib-table
        first (${KIPRJMOD} is the project folder), then the user's global sym-lib-table, then
        KiCad's own symbol folder; a nickname a table declares is decided by that table. The
        library file must be named <nickname>.kicad_sym and lie inside the project or the KiCad
        install. An unknown nickname is refused (nothing written) with the tables searched.

        A library symbol that extends another (issue 607) is embedded with everything it extends, over any number of levels,
        as KiCad does it: a Footprint, Datasheet, Description, ki_keywords or ki_fp_filters it leaves empty takes the parent's
        text, any other empty field stays empty. kicad-cli must read the copy in this sheet as it reads the library symbol; when that cannot be shown (a parent
        that is missing or that KiCad does not load, a circle, a sheet version that cannot hold it) the call is refused, the code says
        which (library_symbol_unproven, symbol_not_found, unsupported_symbol, unit_block_name_invalid), nothing written. Only the symbol
        and what it extends are checked, not the rest of the library file. Also refused is a lib_id whose copy in the sheet still
        extends another symbol: KiCad gives such a part no pin (refresh_lib_symbols with allow_connectivity_change true repairs the copy).

        On a sheet that a parent sheet uses (add_sheet_symbols), each new symbol's instance data
        gets the project's name and one path per use of the sheet in the tree; on the root sheet,
        or a sheet no sheet symbol uses yet, it keeps the sheet's own uuid path. Symbols already on
        the sheet are never re-keyed; those that still carry the sheet's own uuid path are listed
        in `stale_instance_symbols` (references, first 20 unless detail=true, with stale_instance_symbols_count; empty
        when none; where the root cannot be told or the sheet tree cannot be read the call is refused, and
        `stale_instance_note` "not checked" is only a fallback for a tree that changes during the call).
        The result's `instance_data` says which of these happened: {reattached, reason, note}; reattached
        false with reason root_sheet (a project's own root sheet), no_project (no readable project's tree holds the
        sheet), not_attached (a readable project exists and no sheet symbol uses the sheet) or no_new_symbols is
        correct as it stands. When the project's tree cannot prove where the sheet is used (a project around the
        sheet that does not read whole, several projects that hold it, a failing walk), the call is refused with
        unproven_instance_data and instance_reason (tree_problems, root_not_found, walk_failed) and nothing is
        written, because the new symbols would carry instance paths KiCad later treats as stale. This holds also for
        an unrelated project with an unreadable tree in a folder above the sheet (up to 12 levels): its sheet files
        cannot be read, so it cannot be shown not to hold the sheet; repair or move it, then retry.

        Refuses a sheet older than KiCad 8's format (error old_sheet_format, nothing
        written): kicad_tools would rewrite it and drop what it does not model. Before
        the sheet is replaced, every node it had must be unchanged (the paper size
        aside, which the write may enlarge) and kicad-cli's netlist must keep every
        component and every connection; otherwise the result is ok: false and lists
        each mismatch, and the sheet stays unchanged.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for nets (the sheet's project is
        read then); where that cannot be proven, the call is refused as connectivity_unverifiable, nothing written.

        Refuses with sheet_tree_incomplete, nothing written, when kicad-cli's netlist would leave out a sheet file below
        this sheet, wherever it lies (for example one KiCad cannot load, or a cycle). A sheet symbol whose file does not exist
        or has no name is no refusal: it holds no part yet, and sheets_without_file lists it ({sheet, in, file}).
        compared names what the net comparison read: the sheet as root (with all sheets below it), then the further top-level
        sheets of its own project file, if any. It also names another
        root whose project netlist `nets` comes from.
        The refusal as unproven_instance_data above stays: in a project with such a sheet symbol, nothing is placed on a child sheet.

        A net that joins another or gets another name by this call, and so changes its net class, is listed in
        net_class_changes (net, new_name, old_class, new_class); it is not refused. net_classes_checked false says that the
        classes could not be compared, for example
        because the project root of the sheet is not told.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        dry_run (GitHub issue 124): true runs this call's own code path up to the write and stops there. It makes the
        same checks and the same refusals as the real call (every refusal above, the staged text's self-check and
        kicad-cli's netlist of the staged sheet), writes nothing (no file, no backup, no scratch file beside the
        sheet; the sheet's bytes stay as they are) and returns the result the real call would, with `written` false,
        `dry_run` true and `would_place` (the references) in place of `placed`. One difference: the lock file of an open KiCad does not stop a preview (nothing
        is written), while the real call is refused with file_open_in_kicad. Both calls, dry or real, return `nets`,
        the net change of the sheet as it would be written against the sheet on disk, read from kicad-cli's netlist
        of scratch copies: nets_before and nets_after (counts), changed, and the lists created ({net, pins}: nets of
        new pins), merged ({nets, now, pins}: pins of several nets now on one), renamed ({net, now, pins}), extended
        ({net, added_pins}: an existing net that gained pins), split and removed (a refusal when they occur, as
        before), truncated. The netlist is read with the edited sheet as root (`compared` says which sheets); unless it names a project netlist,
        a join through any other sheet, such as a parent's global label or a hierarchical pin, is not seen and may show as a rename. Net names are kicad-cli's choice
        (a second label with another name on a net that already has one leaves the old name: no change is shown).
        Repeat the call without dry_run to write.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.

        On a sheet used more than once each new symbol is one part per use, all with the same reference: shared_symbols names
        them. Refused: sheet_uses_unproven (a project that was
        not read reaches the sheet and unproven_instance_data did not already stop the call; repair it or take it out of the
        folder; one that shows no use is named in parts_unproven), a unit the library
        symbol lacks, and x or y beyond 3048 mm from the origin.

        Led by order_field_warning and order_field_disagreements (reference, group, fields, settle) when fields of one part it wrote name different parts; nothing else is changed.
        """
        path = Path(sch_path)
        if not path.is_file():
            return _incomplete(f"file not found: {sch_path}")
        if (refused := _symbol_spec_refusal(specs)) is not None:
            return refused
        if (refused := _far_refusal((f"specs[{i}].{k}", s[k]) for i, s in enumerate(specs) for k in ("x", "y"))) is not None:
            return refused
        if (refused := _refuse_carriage_returns(specs, "specs")) is not None:
            return refused
        _ensure_kicad_symbol_dir_set()
        if (refused := _old_format_refusal(path)) is not None:
            return refused
        if (refused := _duplicate_reference_refusal(path, specs)) is not None:
            return refused
        from boardproof import sheet_authoring

        lib_ids = [spec.get("lib_id") for spec in specs]
        libs = symbol_libs.resolve_symbol_libraries(path, lib_ids)
        if libs.problems:
            return _incomplete(libs.reason)
        try:
            sch = symbol_libs.load_sheet_model(path)
            left_out: dict[str, list[str]] = {}
            proven = symbol_libs.seed_symbol_defs(sch, path, libs, lib_ids, left_out)
            placed = []
            from boardproof import sheet_editing, sheet_uses

            uses = sheet_uses.parts_of(path)
            parts_placed = any(not str(spec["ref"]).startswith("#") for spec in specs)
            before_uuids = pin_wiring.symbol_uuids(write_layer.load(path))
            grid = float(getattr(sch, "grid", 1.27) or 1.27)
            snapped_refs: list[dict] = []
            for index, spec in enumerate(specs):
                x, y = spec["x"], spec["y"]
                if spec.get("snap", False):  # opt in only: callers place at arbitrary coordinates today
                    sx, sy = pin_wiring.snap_value(float(x), grid), pin_wiring.snap_value(float(y), grid)
                    if (sx, sy) != (x, y):
                        snapped_refs.append({"spec": index, "ref": spec["ref"], "asked": [x, y], "now": [sx, sy]})
                    x, y = sx, sy
                instance = sch.add_symbol(
                    lib_id=spec["lib_id"],
                    x=x,
                    y=y,
                    ref=spec["ref"],
                    value=spec.get("value"),
                    rotation=spec.get("rotation", 0),
                    footprint=spec.get("footprint", ""),
                    unit=spec.get("unit", 1),
                    in_bom=spec.get("in_bom", True),
                    dnp=spec.get("dnp", False),
                )
                placed.append(instance.reference)
            if refused := _unit_refusal(sch, specs):
                return refused
            stage: dict = {}
            notice = {} if dry_run else _layout_notice(path)
            if uses.refuses(()) and parts_placed:  # the instance-data check speaks first: it names its own reason
                _write_schematic_utf8(sch, path, added_refs=set(placed), reattach=True,
                                      mirrors=[spec.get("mirror", "") for spec in specs], old_uuids=before_uuids,
                                      field_overrides=_library_field_overrides(specs), hide_power_references=True, dry_run=True, report={}, proven=proven, notice={})
                return sheet_authoring.refusal(sheet_authoring.SheetAuthoringError("sheet_uses_unproven", f"{uses.refusal}; nothing was written"))
            instance_data = _write_schematic_utf8(sch, path, added_refs=set(placed), reattach=True,
                                  mirrors=[spec.get("mirror", "") for spec in specs], old_uuids=before_uuids,
                                  field_overrides=_library_field_overrides(specs), hide_power_references=True, dry_run=dry_run, report=stage, proven=proven, notice=notice)
        except SchematicWriteNotVerified as exc:
            return _not_verified_result(exc)
        except kicad_cli.KicadCliError as exc:  # the netlist check runs before the file is replaced (issue 183)
            return sheet_authoring.kicad_cli_refusal(exc, path)
        except InstanceDataUnproven as exc:
            return _instance_refusal(exc)
        except sheet_authoring.SheetAuthoringError as exc:  # a library symbol that extends another and is not proven (issue 607)
            return sheet_authoring.refusal(exc)
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            if (locked := write_layer.as_lock_refusal(exc)) is not None:
                return locked
            return _incomplete(f"could not add symbols: {exc}{libs.after}")
        # a dry run reads back the staged text: the sheet on disk is unchanged
        symbols = pin_wiring.read_back(write_layer.parse_string(stage["content"]) if dry_run else write_layer.load(path), before_uuids, grid)
        # the new symbol nodes come back in the order the specs were written: one per spec
        by_spec = len(symbols) == len(specs)
        moved = {r["spec"] for r in snapped_refs}
        for index, entry in enumerate(symbols):
            entry["spec"] = index if by_spec else None
            entry["asked"] = [specs[index]["x"], specs[index]["y"]] if by_spec else None
            entry["snapped"] = index in moved if by_spec else None
        shown = symbols if detail else [{k: v for k, v in e.items() if k != "pins"} for e in symbols[:output_detail.LIMIT]]
        stale = _stale_instance_refs(path, before_uuids)
        written_root = write_layer.parse_string(stage["content"]) if dry_run else write_layer.load(path)
        new_nodes = {sheet_editing._uuid(n): n for n in _new_symbol_nodes(written_root, before_uuids)}
        # refused above where it must be; after the write nothing is refused any more
        shared = sheet_editing.shared_keys(path, None, new_nodes, set(new_nodes), alone_asked=True, uses=uses)
        result = {"status": "ok", **output_detail.listing("placed", placed, detail), "count": len(placed),
                  "symbols": shown, "symbols_count": len(symbols),
                  **({"symbols_truncated": True} if len(shown) < len(symbols) else {}),
                  **({} if detail else {"off_grid_symbols": [{"reference": e["reference"], "off_grid_pins": e["off_grid_pins"]}
                                                             for e in symbols if e["off_grid_pins"]],
                                        "detail_note": "symbols lack their pins list. " + output_detail.DETAIL_NOTE}),
                  "grid": grid,
                  "snapped": snapped_refs,
                  **output_detail.listing("stale_instance_symbols", stale or [], detail),
                  **({} if stale is not None else {"stale_instance_note": "not checked: the project root could not be "
                      "told or its sheet tree does not read whole, so stale instance data of the older symbols is unknown"}),
                  "instance_data": instance_data,
                  "grid_note": "Positions are NOT snapped to the grid unless a spec says \"snap\": true; "
                               "off_grid_pins lists the pin numbers whose point is off the grid. "
                               "Wire by pin with connect_pins." + ("" if detail else " This answer carries no pin points: "
                               "use connect_pins, get_symbol_pins or detail=true; do not compute them."),
                  "nets": _nets_shown(stage["nets"], detail), "written": not dry_run, **notice,
                  **{k: stage[k] for k in ("position_flag_not_stated",) if k in stage},
                  **({"private_fields_left_out": left_out} if left_out else {}),
                  **shared}
        if dry_run:
            return _as_dry_run(result, {"placed": "would_place", "placed_count": "would_place_count", "placed_truncated": "would_place_truncated"})
        from boardproof import field_check

        return field_check.notice_after_write(result, sch_path, None, {str(spec["ref"]): spec.get("properties") or {} for spec in specs})

    def add_wires(sch_path: str, specs: list[dict], dry_run: bool = False, auto_junction: bool = False) -> dict:
        """Add one or more wires to an existing schematic in one call,
        drawn with right-angle corners (no diagonals) by default.

        Each spec:
          * `p1` [x, y], `p2` [x, y]  (required)
          * `route`: "orthogonal" (default) | "direct".
          * `snap`: bool, default True -- see SNAP below.
          * `first`: "horizontal" | "vertical" (optional) -- force the first
            leg's direction instead of letting the router infer it.
          * `p1_axis` / `p2_axis`: "horizontal" | "vertical" (optional) --
            declare the axis the wire must leave p1 / enter p2 along, when
            the endpoint isn't on a pin this tool can look up itself.
            `first`, `p1_axis` and `p2_axis` do nothing with route "direct".
        One bad spec refuses the whole call with nothing written (invalid_spec, naming each
        fault; of more than 10 bad specs the first 10 and a count of the rest): an unknown key
        (with a close match), a missing p1 or p2, a value of the wrong type.

        ROUTING (archived backlog P2-06, found by looking at a rendered PDF, not by
        any automated check): kicad_tools' add_wire() draws one straight
        segment between the two points whatever their angle, so any
        non-axis-aligned pair came out as a diagonal slash across the sheet.
        ERC never complains -- a diagonal is electrically identical -- but it
        violates universal schematic convention and is hard for a human to
        read. `"route": "orthogonal"` (the default) instead emits a connected
        2-3 segment L or Z path. The endpoints are never moved by routing, so
        a spec's connectivity is identical either way; only the drawn path
        changes. Where an endpoint sits on a symbol pin, the router leaves
        along that pin's own axis (a wire leaving a pin sideways looks wrong
        even when it's orthogonal), using a Z-dogleg when both pins face the
        same way. Use `"route": "direct"` only when you deliberately want the
        old single-segment behavior.

        SNAP (issue 86; behind it the bug of 2026-09-02: kicad_tools' own snap moved a wire end
        that sat exactly on an off-grid pin off the pin, so the connection never existed). `snap`
        (default true) rounds p1 and p2 to the 1.27 mm grid, one coordinate at a time, EXCEPT a
        point within 0.01 mm of something already on the sheet: a pin, a label, a junction, a sheet
        pin, a no-connect marker or the end of a wire. What is there wins: the point lands exactly on
        it, on the grid or not (a point that already equals it stays). The result says what
        happened: `snapped` ({spec, point, asked, now}) for the points the grid moved,
        `landed_on_pin` for the points moved onto such a connector point (despite the key's name, a label, a
        junction, a sheet pin, a no-connect marker or the end of a wire counts, not only a symbol pin; the wires
        of earlier specs of the same call count too), and `grid`. A request that was vertical or horizontal stays
        so: a free end the grid moved follows the other end's coordinate; when both ends land on different
        connectors the result carries `warnings` (the wire is not axis-aligned: diagonal with route direct, a small jog otherwise). The corners of an L or Z derive from the
        two end points. With "snap": false NOTHING is moved or rounded,
        not even next to a pin (for a free wire end that is off the grid on purpose). Take a pin's coordinates from get_symbol_pins, or better wire by pin with
        connect_pins.

        auto_junction (default false: nothing changes by itself): true adds a junction at each end of a wire
        this call draws that lands on the middle of a wire already on the sheet or drawn by this call (KiCad
        joins such an end only with a junction), unless a junction is already there; the points are listed
        under `junctions_added` ([x, y] each, empty when none was needed). Wire ends on a wire end or a pin
        need none and get none.

        Returns `count` (specs drawn), `segments` (wire segments actually
        emitted, >= count once any spec takes an L or Z path), `grid`, `snapped`,
        `landed_on_pin` and, when there is one, `warnings`.

        Refuses a sheet older than KiCad 8's format (error old_sheet_format, nothing
        written): kicad_tools would rewrite it and drop what it does not model. Before
        the sheet is replaced, every node it had must be unchanged (the paper size
        aside, which the write may enlarge) and kicad-cli's netlist must keep every
        component and every connection; otherwise the result is ok: false and lists
        each mismatch, and the sheet stays unchanged.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for nets (the sheet's project is
        read then); where that cannot be proven, the call is refused as connectivity_unverifiable, nothing written.

        Refuses with sheet_tree_incomplete, nothing written, when kicad-cli's netlist would leave out a sheet file below
        this sheet, wherever it lies (for example one KiCad cannot load, or a cycle). A sheet symbol whose file does not exist
        or has no name is no refusal: it holds no part yet, and sheets_without_file lists it ({sheet, in, file}).
        compared names what the net comparison read: the sheet as root (with all sheets below it), then the further top-level
        sheets of its own project file, if any. It also names another
        root whose project netlist `nets` comes from.

        A net that joins another or gets another name by this call, and so changes its net class, is listed in
        net_class_changes (net, new_name, old_class, new_class); it is not refused. net_classes_checked false says that the
        classes could not be compared, for example
        because the project root of the sheet is not told.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        dry_run (GitHub issue 124): true runs this call's own code path up to the write and stops there. It makes the
        same checks and the same refusals as the real call (every refusal above, the staged text's self-check and
        kicad-cli's netlist of the staged sheet), writes nothing (no file, no backup, no scratch file beside the
        sheet; the sheet's bytes stay as they are) and returns the result the real call would, with `written` false,
        `dry_run` true and `would_add` ({wires, segments}) in place of `count` and `segments` (`nets` is not returned when no wire could be added). One difference: the lock file of an open KiCad does not stop a preview (nothing
        is written), while the real call is refused with file_open_in_kicad. Both calls, dry or real, return `nets`,
        the net change of the sheet as it would be written against the sheet on disk, read from kicad-cli's netlist
        of scratch copies: nets_before and nets_after (counts), changed, and the lists created ({net, pins}: nets of
        new pins), merged ({nets, now, pins}: pins of several nets now on one), renamed ({net, now, pins}), extended
        ({net, added_pins}: an existing net that gained pins), split and removed (a refusal when they occur, as
        before), truncated. The netlist is read with the edited sheet as root (`compared` says which sheets); unless it names a project netlist,
        a join through any other sheet, such as a parent's global label or a hierarchical pin, is not seen and may show as a rename. Net names are kicad-cli's choice
        (a second label with another name on a net that already has one leaves the old name: no change is shown).
        Repeat the call without dry_run to write.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.

        A wire of length 0 (after snap) and a point beyond 3048 mm from the origin refuse the whole call.
        """
        path = Path(sch_path)
        if not path.is_file():
            return _incomplete(f"file not found: {sch_path}")
        if (refused := _wire_or_label_refusal(specs, _WIRE_SHAPE)) is not None:
            return refused
        if (refused := _far_refusal((f"specs[{i}].{k}", v) for i, s in enumerate(specs) for k in ("p1", "p2") for v in s[k])) is not None:
            return refused
        if (refused := _refuse_carriage_returns(specs, "specs")) is not None:
            return refused
        if (refused := _old_format_refusal(path)) is not None:
            return refused
        try:

            from boardproof import sheet_editing

            sch = symbol_libs.load_sheet_model(path)
            pin_axes = _pin_axis_index(sch)
            raw = write_layer.load(path)
            pins = pin_wiring.connector_points(raw)
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            return _incomplete(f"could not load schematic: {exc}")
        if not isinstance(auto_junction, bool):
            return _incomplete("auto_junction must be true or false")
        grid = float(getattr(sch, "grid", 1.27) or 1.27)
        # the wires and junctions the sheet already has, read from the raw tree (hard rule 2), for auto_junction
        old_wires = [sheet_editing._wire_ends(w) for w in raw.find_children("wire")]
        have_junctions = [sheet_editing._at(j)[:2] for j in raw.find_children("junction")]
        drawn: list[list[tuple[float, float]]] = []
        empty_wires: list[str] = []

        added, segments = 0, 0
        errors: list[dict] = []
        snapped: list[dict] = []
        landed: list[dict] = []
        warnings: list[str] = []
        for i, spec in enumerate(specs):
            try:
                p1 = (float(spec["p1"][0]), float(spec["p1"][1]))
                p2 = (float(spec["p2"][0]), float(spec["p2"][1]))
                snap_on = bool(spec.get("snap", True))
                asked_pts = (p1, p2)
                got_pts, hows = [], []
                for asked in asked_pts:
                    got, how = pin_wiring.land(asked, pins, grid, snap_on)
                    got_pts.append(got)
                    hows.append(how)
                if snap_on and (warning := pin_wiring.keep_aligned(asked_pts, got_pts, (hows[0], hows[1]))) is not None:
                    warnings.append(f"spec {i}: {warning}")
                for label, asked, got, how in zip(("p1", "p2"), asked_pts, got_pts, hows, strict=True):
                    if how != "unchanged" or got != asked:
                        (landed if how == "pin" else snapped).append(
                            {"spec": i, "point": label, "asked": [asked[0], asked[1]], "now": [got[0], got[1]]})
                p1, p2 = got_pts
                if sheet_editing._same(p1, p2):
                    empty_wires.append(f"specs[{i}]")
                    continue
                route = spec.get("route", "orthogonal")
                if route not in _ROUTE_MODES:
                    raise ValueError(f"unknown route mode {route!r} (expected one of {list(_ROUTE_MODES)})")
                if route == "direct":
                    points = [p1, p2]
                else:
                    points = plan_orthogonal_route(
                        p1,
                        p2,
                        axis1=spec.get("p1_axis") or _axis_at(pin_axes, p1),
                        axis2=spec.get("p2_axis") or _axis_at(pin_axes, p2),
                        first=spec.get("first"),
                        grid=getattr(sch, "grid", 1.27) or 1.27,
                    )
                # The end points were landed on a pin or rounded to the grid above (issue 86) and the
                # route corners derive from them, so kicad_tools must not snap again: it would move a
                # pin-exact end off an off-grid pin. Do NOT pass snap=True here.
                sch.add_wire_path(*points, snap=False)
                drawn.append(list(points))
                pins = [*pins, *points]  # a later spec lands on an end this one drew
                segments += len(points) - 1
                added += 1
            except Exception as exc:  # noqa: BLE001 - evidence-gated, per-spec
                errors.append({"index": i, "reason": str(exc)})

        if empty_wires:
            return _incomplete(f"{', '.join(empty_wires[:10])}: a wire of length 0 (both ends on one point); nothing was written",
                               error="invalid_spec", count=0, segments=0)
        junctions_added: list[list[float]] = []
        if auto_junction:
            segs = [(a, b) for ends in old_wires for a, b in zip(ends, ends[1:], strict=False)]
            segs += [(a, b) for pts in drawn for a, b in zip(pts, pts[1:], strict=False)]
            for pt in dict.fromkeys(pt for pts in drawn for pt in (pts[0], pts[-1])):
                inside = any(not (sheet_editing._same(a, pt) or sheet_editing._same(b, pt)) and sheet_editing._segment_contains(a, b, pt)
                             for a, b in segs)
                if inside and not any(sheet_editing._same(pt, j) for j in have_junctions):
                    try:
                        sch.add_junction(pt[0], pt[1])
                    except Exception as exc:  # noqa: BLE001 - evidence-gated, nothing is written yet
                        return _incomplete(f"could not add the junction at {list(pt)}: {exc}")
                    have_junctions.append(pt)
                    junctions_added.append([round(pt[0], 4), round(pt[1], 4)])
        stage: dict = {}
        notice: dict = {}
        if added:
            try:
                notice = {} if dry_run else _layout_notice(path)
                _write_schematic_utf8(sch, path, dry_run=dry_run, report=stage, notice=notice)
            except SchematicWriteNotVerified as exc:
                return {**_not_verified_result(exc), "errors": errors}
            except kicad_cli.KicadCliError as exc:  # the netlist check runs before the file is replaced (issue 183)
                from boardproof import sheet_authoring
                return sheet_authoring.kicad_cli_refusal(exc, path)
            except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
                if (locked := write_layer.as_lock_refusal(exc)) is not None:
                    return locked
                return _incomplete(f"could not write schematic: {exc}", errors=errors)
        if not added:
            if not specs:
                empty = {"status": "ok", "count": 0, "segments": 0}
                return _as_dry_run({**empty, "would_add": {"wires": 0, "segments": 0}}, {}) if dry_run else empty
            return _incomplete("no wires could be added", errors=errors, count=0, segments=0)
        result = {"status": "partial" if errors else "ok", "count": added, "segments": segments,
                  "grid": grid, "snapped": snapped, "landed_on_pin": landed, "nets": stage["nets"], "written": not dry_run, **notice}
        if auto_junction:
            result["junctions_added"] = junctions_added
        if warnings:
            result["warnings"] = warnings
        if errors:
            result["errors"] = errors
        if dry_run:
            result["would_add"] = {"wires": result.pop("count"), "segments": result.pop("segments")}
            return _as_dry_run(result, {})
        return result

    def add_junctions(sch_path: str, points: list[list[float]], dry_run: bool = False) -> dict:
        """Add one or more junctions to an existing schematic in one call.

        `points` is a list of [x, y] pairs. Batch-oriented. A junction where wires only cross joins their nets:
        `nets`, as add_wires returns it (nets_before, nets_after, changed, merged, renamed, extended, split, removed),
        says which. dry_run true makes the same checks and returns the same `nets` with `written` false, `dry_run`
        true and `would_add` ({junctions}) in place of `count`, and writes nothing. Refused as invalid_spec: a point
        that already has a junction or is given twice, and a point beyond 3048 mm from the origin.

        Refuses a sheet older than KiCad 8's format (error old_sheet_format, nothing
        written): kicad_tools would rewrite it and drop what it does not model. Before
        the sheet is replaced, every node it had must be unchanged (the paper size
        aside, which the write may enlarge) and kicad-cli's netlist must keep every
        component and every connection; otherwise the result is ok: false and lists
        each mismatch, and the sheet stays unchanged.

        Refuses with sheet_tree_incomplete, nothing written, when kicad-cli's netlist would leave out a sheet file below
        this sheet, wherever it lies (for example one KiCad cannot load, or a cycle). A sheet symbol whose file does not exist
        or has no name is no refusal: it holds no part yet, and sheets_without_file lists it ({sheet, in, file}).
        compared names what the net comparison read: the sheet as root (with all sheets below it), then the further top-level
        sheets of its own project file, if any. A join through
        a sheet it does not name is not seen, apart from the sheets below the root.

        A net that joins another or gets another name by this call, and so changes its net class, is listed in
        net_class_changes (net, new_name, old_class, new_class); it is not refused. net_classes_checked false says that the
        classes could not be compared, for example
        because the project root of the sheet is not told.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        path = Path(sch_path)
        if not path.is_file():
            return _incomplete(f"file not found: {sch_path}")
        if (refused := _old_format_refusal(path)) is not None:
            return refused
        if (refused := _junction_refusal(path, points)) is not None:
            return refused
        stage: dict = {}
        try:
            sch = symbol_libs.load_sheet_model(path)
            for x, y in points:
                sch.add_junction(x, y)
            notice = {} if dry_run else _layout_notice(path)
            _write_schematic_utf8(sch, path, dry_run=dry_run, report=stage, notice=notice)
        except SchematicWriteNotVerified as exc:
            return _not_verified_result(exc)
        except kicad_cli.KicadCliError as exc:  # the netlist check runs before the file is replaced (issue 183)
            from boardproof import sheet_authoring
            return sheet_authoring.kicad_cli_refusal(exc, path)
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            if (locked := write_layer.as_lock_refusal(exc)) is not None:
                return locked
            return _incomplete(f"could not add junctions: {exc}")
        result = {"status": "ok", "count": len(points), "nets": stage["nets"], "written": not dry_run, **notice}
        if dry_run:
            result["would_add"] = {"junctions": result.pop("count")}
            return _as_dry_run(result, {})
        return result

    def add_labels(sch_path: str, specs: list[dict], dry_run: bool = False) -> dict:
        """Add one or more labels/power symbols/no-connects to an existing
        schematic in one call.

        Each spec: kind ("label"|"global"|"hier"|"power"|"no_connect"),
        x, y (required); text (required for label/global/hier/power -- for
        "power" it's the power symbol lib_id, e.g. "power:GND", resolved through the project
        sym-lib-table, then the global one, then KiCad's folder, as add_symbols does (a symbol that extends another is flattened or refused as there, and one with tokens newer than the sheet's file version is adapted or refused as there); the symbol is placed as
        add_symbols places a power lib_id (its #PWR Reference text is hidden, issue 202), so its instance data is the same: the project's name and the
        use path(s) on an attached sheet, and a reference #PWR01.. that is new in the whole sheet tree (a flag symbol, power:PWR_FLAG or a library symbol whose Reference field starts with #FLG, gets #FLG01.., counted apart, as KiCad does); a call with a
        power spec is refused as unproven_instance_data (instance_reason tree_problems, nothing written) when the sheet tree cannot be read whole, so the next number is not known, and also when the project's tree cannot prove where the sheet is used,
        and its result carries `instance_data` {reattached, reason, note} as add_symbols' does; labels, no-connects
        and the other kinds hold no instance data and do not depend on the tree; kind no_connect puts a marker at the
        given point and looks up no pin: a marker off a pin silences nothing, and add_no_connects, which picks pins from
        the netlist and compares ERC before and after, is the path that looks at pins), value (power only, optional -- see POWER), rotation (does nothing on a no_connect),
        shape (global/hier label direction), justify (label, global and hier only: one or more of the words left, right, top, bottom, mirror, such as "right bottom",
        never both left and right or both top and bottom, never empty; written, its words in KiCad order (left or right, then top or bottom, then mirror: "bottom right" is stored as "right bottom"), into the raw (justify ..) of
        the label and read back from the text before the write, a mismatch refuses the call and writes nothing; without justify the
        label keeps kicad_tools' default: "left bottom" for a local label, "left" for a global or hier label), snap (optional bool, default
        True -- see SNAP), stub (label, global and hier only: optional bool, default true -- see STUB).
        One bad spec refuses the whole call with nothing written (invalid_spec, naming each fault; of more than 10 bad specs the first 10 and a count of the rest): an unknown key
        (with a close match), a missing required key, a value of the wrong type (a text for a number; stub and justify are
        checked after the rest, and only the first fault there is named), shape on
        another kind, text on a no_connect.

        POWER (issue 701): the value of a power symbol names its net, not its lib_id. value sets it, e.g. {"kind": "power", "text":
        "power:+3.3VA", "value": "+3V3A", "x": 50.8, "y": 50.8}; without value it is the symbol's name in its library. A value that
        KiCad reads as another text (@{1+1}, {colon}) is refused. The value text goes where the library symbol has it (stock
        symbols: 3.556 mm above the origin for most supplies, 3.81 mm below for GND), turned and mirrored with the symbol, as in add_symbols;
        the hidden Reference text goes to its library place too.
        The result's `power` has one entry per lib_id, value and net: lib_id, value, specs (their indexes), nets (the net kicad-cli's netlist
        gives the symbol, one per use of the sheet; null when it is not known; empty for a symbol that names no net, such as PWR_FLAG), other_values
        ({value: count} of the same lib_id on the other symbols of the sheets read: check which one is meant), library_value (the library's own
        value when it differs and you gave none) and note. nets and other_values come from the sheets `compared` names, not surely the
        whole project; a row read from other sheets (the project root's, for a sheet below it) names them in sheets_read.

        STUB (issue 523): a net label never sits directly on a pin. A label that lands on a visible pin of a part or of a sheet
        symbol goes 2.54 mm outward along the pin's axis (1.27 mm when that is not free) and a wire joins it to the pin; a pin that
        already has a straight wire of 1.27 mm or more gets no second one, its label goes onto that wire. `stubs` lists each: spec, pin,
        from (the pin), to (where the label is), length, wire_drawn. The rotation and justify you give are kept. Labels of
        one call on one pin share its stub. A new stub wire touches no other pin, label, junction, marker, net class directive, wire, bus or body of
        another part (power symbols of this call included) and enters no rule area. When none fits, or the name may be a bus (D[0..7], USB{DP DM}, a
        text variable: that needs a bus line, draw it in KiCad), the whole call is refused as stub_blocked (nothing written; blocked lists spec, pin and
        what is in the way). kicad-cli's netlist with the stubs must equal, net name by net name, pin by pin and net class by net class, that of the
        same sheet with these labels on their pins, else write_not_verified; that is also the answer for a part the netlist does not list
        (excluded from the board). "stub": false in a spec puts that label exactly on the pin (find_overlaps then lists it as label_on_pin). Kinds power
        and no_connect get no stub, and a label given a point beside a pin stays there, on a wire under 1.27 mm from the pin too.

        SNAP (issue 86; behind it the bug of 2026-09-02: kicad_tools' own snap moved a label or
        power flag that sat exactly on an off-grid pin off the pin, onto a phantom net). `snap`
        (default true) rounds x and y to the 1.27 mm grid EXCEPT a point within 0.01 mm of something
        already on the sheet (a pin, label, junction, sheet pin, no-connect marker or wire end): that
        wins, the item lands exactly on it, on the grid or not. The result lists `snapped` ({spec,
        asked, now}), `landed_on_pin` and `grid`. With "snap": false NOTHING is moved, not even next
        to a pin.

        Refuses a sheet older than KiCad 8's format (error old_sheet_format, nothing
        written): kicad_tools would rewrite it and drop what it does not model. Before
        the sheet is replaced, every node it had must be unchanged (the paper size
        aside, which the write may enlarge) and kicad-cli's netlist must keep every
        component and every connection; otherwise the result is ok: false and lists
        each mismatch, and the sheet stays unchanged.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for nets (the sheet's project is
        read then); where that cannot be proven, the call is refused as connectivity_unverifiable, nothing written.

        Refuses with sheet_tree_incomplete, nothing written, when kicad-cli's netlist would leave out a sheet file below
        this sheet, wherever it lies (for example one KiCad cannot load, or a cycle). A sheet symbol whose file does not exist
        or has no name is no refusal: it holds no part yet, and sheets_without_file lists it ({sheet, in, file}).
        compared names what the net comparison read: the sheet as root (with all sheets below it), then the further top-level
        sheets of its own project file, if any. It also names another
        root whose project netlist `nets` comes from.
        The refusal of a power spec as unproven_instance_data above stays for a project with such a sheet symbol.

        A net that joins another or gets another name by this call, and so changes its net class, is listed in
        net_class_changes (net, new_name, old_class, new_class); it is not refused. net_classes_checked false says that the
        classes could not be compared, for example
        because the project root of the sheet is not told.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        dry_run (GitHub issue 124): true runs this call's own code path up to the write and stops there. It makes the
        same checks and the same refusals as the real call (every refusal above, the staged text's self-check and
        kicad-cli's netlist of the staged sheet), writes nothing (no file, no backup, no scratch file beside the
        sheet; the sheet's bytes stay as they are) and returns the result the real call would, with `written` false,
        `dry_run` true and `would_place` (the kinds) in place of `placed`. One difference: the lock file of an open KiCad does not stop a preview (nothing
        is written), while the real call is refused with file_open_in_kicad. Both calls, dry or real, return `nets`,
        the net change of the sheet as it would be written against the sheet on disk, read from kicad-cli's netlist
        of scratch copies: nets_before and nets_after (counts), changed, and the lists created ({net, pins}: nets of
        new pins), merged ({nets, now, pins}: pins of several nets now on one), renamed ({net, now, pins}), extended
        ({net, added_pins}: an existing net that gained pins), split and removed (a refusal when they occur, as
        before), truncated. The netlist is read with the edited sheet as root (`compared` says which sheets); unless it names a project netlist,
        a join through any other sheet, such as a parent's global label or a hierarchical pin, is not seen and may show as a rename. Net names are kicad-cli's choice
        (a second label with another name on a net that already has one leaves the old name: no change is shown).
        Repeat the call without dry_run to write.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.

        x or y beyond 3048 mm from the origin refuses the whole call.
        """
        path = Path(sch_path)
        if not path.is_file():
            return _incomplete(f"file not found: {sch_path}")
        if (refused := _wire_or_label_refusal(specs, _LABEL_SHAPE)) is not None:
            return refused
        if (refused := _far_refusal((f"specs[{i}].{k}", s[k]) for i, s in enumerate(specs) for k in ("x", "y"))) is not None:
            return refused
        if (refused := _refuse_carriage_returns(specs, "specs")) is not None:
            return refused
        _ensure_kicad_symbol_dir_set()
        if (refused := _old_format_refusal(path)) is not None:
            return refused
        power_ids = [spec.get("text") for spec in specs if spec.get("kind") == "power"]
        label_justify: list[tuple[str, str, list[str], int]] = []
        # local like the other handlers: build() imports sheet_authoring locally, so a module-level name is shadowed
        from boardproof import sheet_authoring

        for i, spec in enumerate(specs):
            if spec.get("kind") in ("label", "global", "hier") and sheet_authoring.has_label_break(str(spec.get("text", ""))):
                return _incomplete(f"specs[{i}].text holds a control character, line break, tab, line separator, DEL or Unicode format character; a label is one line without them; nothing was written")
            if "justify" not in spec:
                continue
            if spec.get("kind") not in ("label", "global", "hier"):
                return _incomplete(f"specs[{i}].justify is for kind label, global or hier only; nothing was written")
            try:
                from boardproof import sheet_editing

                words = sheet_editing._justify_words(spec["justify"], f"specs[{i}]", clears=False)
                if not words:
                    return _incomplete(f"specs[{i}].justify must hold at least one word; nothing was written")
            except Exception as exc:  # noqa: BLE001 - SheetAuthoringError carries the reason
                return _incomplete(f"{exc}; nothing was written")
            label_justify.append((spec["kind"], spec.get("text", ""), words, sum(1 for o in specs[:i] if o.get("kind") == spec["kind"])))
        libs = symbol_libs.resolve_symbol_libraries(path, power_ids)
        if libs.problems:
            return _incomplete(libs.reason)
        try:
            sch = symbol_libs.load_sheet_model(path)
            left_out: dict[str, list[str]] = {}
            proven = symbol_libs.seed_symbol_defs(sch, path, libs, power_ids, left_out)
            pins = pin_wiring.connector_points(write_layer.load(path))
            grid = float(getattr(sch, "grid", 1.27) or 1.27)
            prefixes = {t: _reference_prefix(sch, t) for t in power_ids}
            next_numbers = _highest_power_numbers(path) if power_ids else {"#PWR": 0, "#FLG": 0}  # labels hold no references
            before_uuids = pin_wiring.symbol_uuids(write_layer.load(path))
            before_labels = {n.find_children("uuid")[0].get_string(0) for n in write_layer.load(path).children
                             if not n.is_atom and n.name in _LABEL_TAG.values() and n.find_children("uuid")}
            placed = []
            snapped: list[dict] = []
            landed: list[dict] = []
            # issue 523: a label that lands on a pin goes to the end of a stub, unless its spec says stub false
            spots = [pin_wiring.land((float(s["x"]), float(s["y"])), pins, grid, bool(s.get("snap", True)))[0] for s in specs]
            plan_root = write_layer.load(path)
            if power_ids:  # the power symbols of this call are in the way of its stubs like those of the sheet
                preview = symbol_libs.load_sheet_model(path)
                preview._symbol_defs.update({t: sch._symbol_defs[t] for t in power_ids})
                for n, (spec, spot) in enumerate(zip(specs, spots, strict=True)):
                    if spec["kind"] == "power":
                        preview.add_symbol(lib_id=spec["text"], x=spot[0], y=spot[1], ref=f"specs[{n}] ({spec['text']})", rotation=spec.get("rotation", 0), snap=False)
                label_stubs.add_symbols_of(plan_root, write_layer.parse_string(preview.to_sexp()))
            stubs = label_stubs.plan_specs(plan_root, specs, spots)
            for i, spec in enumerate(specs):
                kind = spec["kind"]
                x, y = spec["x"], spec["y"]
                rotation = spec.get("rotation", 0)
                # issue 86: the grid applies here and pins win; kicad_tools is told not to snap again
                got, how = pin_wiring.land((float(x), float(y)), pins, grid, bool(spec.get("snap", True)))
                if how != "unchanged":
                    (landed if how == "pin" else snapped).append({"spec": i, "asked": [x, y], "now": [got[0], got[1]]})
                    x, y = got
                if i in stubs:
                    x, y = stubs[i].to
                snap = False
                if kind == "label":
                    sch.add_label(spec["text"], x, y, rotation=rotation, snap=snap)
                elif kind == "global":
                    sch.add_global_label(spec["text"], x, y, shape=spec.get("shape", "bidirectional"), rotation=rotation, snap=snap)
                elif kind == "hier":
                    sch.add_hier_label(spec["text"], x, y, shape=spec.get("shape", "input"), rotation=rotation, snap=snap)
                elif kind == "power":
                    # issue 121: placed exactly as add_symbols places a power lib_id (same instance data:
                    # the project's name, the sheet-tree use paths), with a reference that is new tree-wide.
                    prefix = prefixes[spec["text"]]  # a flag is numbered apart, as KiCad does
                    next_numbers[prefix] += 1
                    sch.add_symbol(lib_id=spec["text"], x=x, y=y, ref=_power_reference(next_numbers[prefix], prefix),
                                   rotation=rotation, snap=snap)
                elif kind == "no_connect":
                    sch.add_no_connect(x, y, snap=snap)
                else:
                    return {"status": "error", "reason": f"unknown label kind: {kind!r}"}
                placed.append(kind)
            # only a power symbol carries instance data; labels, markers and wires do not, so a call without one
            # does not depend on the project's sheet tree
            stage: dict = {}
            notice = {} if dry_run else _layout_notice(path)
            power = power_values.PowerValues(
                path, before_uuids, [(i, s["text"], s.get("value")) for i, s in enumerate(specs) if s["kind"] == "power"],
                lambda root, further: _compared(root, further, None)) if power_ids else None
            instance_data = _write_schematic_utf8(sch, path, reattach=bool(power_ids), old_uuids=before_uuids, power=power,
                                                  hide_power_references=bool(power_ids), dry_run=dry_run, report=stage,
                                                  label_justify=label_justify, old_label_uuids=before_labels, proven=proven, notice=notice,
                                                  stubs=label_stubs.SpecStubs(
                                                      path, specs, stubs, lambda control: _netlist_census(path, control)) if stubs else None)
        except SchematicWriteNotVerified as exc:
            return _not_verified_result(exc)
        except kicad_cli.KicadCliError as exc:  # the netlist check runs before the file is replaced (issue 183)
            from boardproof import sheet_authoring
            return sheet_authoring.kicad_cli_refusal(exc, path)
        except InstanceDataUnproven as exc:
            return _instance_refusal(exc)
        except _ReferencePrefixUnknown as exc:
            return _incomplete(f"{exc}{libs.after}; nothing was written", code="reference_prefix_unknown")
        except sheet_authoring.SheetAuthoringError as exc:  # stub_blocked or a bad stub value (issue 523)
            return sheet_authoring.refusal(exc)
        except _ReferenceScanUnreadable as exc:
            from boardproof import sheet_authoring  # same refusal family as the instance data: the tree is not proven
            return sheet_authoring.refusal(sheet_authoring.SheetAuthoringError(
                "unproven_instance_data", f"{exc}; the next power reference cannot be numbered tree-wide; nothing was written",
                instance_reason="tree_problems"))
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            if (locked := write_layer.as_lock_refusal(exc)) is not None:
                return locked
            return _incomplete(f"could not add labels: {exc}{libs.after}")
        result = {"status": "ok", "placed": placed, "count": len(placed), "grid": grid, "snapped": snapped, "landed_on_pin": landed,
                  "stubs": [{"spec": i, **stubs[i].report()} for i in sorted(stubs)], "instance_data": instance_data, "nets": stage["nets"], "written": not dry_run, **notice,
                  **({"power": power.report} if power is not None else {}),
                  **({"private_fields_left_out": left_out} if left_out else {})}
        return _as_dry_run(result, {"placed": "would_place"}) if dry_run else result

    def assign_footprints(sch_path: str, mapping: dict[str, str]) -> dict:
        """Assign footprints to symbols by reference designator in one call.

        `mapping` is {reference: footprint_id}. Batch-oriented -- assigns
        every footprint a design needs in one call, not one call per part.
        Before writing, it copies every sheet to the returned `backup_dir`, outside the project.

        A net whose name holds a text variable of a field can be renamed by this call. When a net would then change its
        net class (through its name, or through a variable in a directive label's Netclass field), the call is refused
        (net_rule_orphaned, net_class_changes) and nothing is written. net_classes_checked false says that the classes could not be compared and
        nothing was refused for them.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        Refused as sheet_used_elsewhere when a named symbol is also a part that this call's sheet does not see (a call on a
        sheet used more than once): the reason names the root sheet to call. References that other projects have for the same
        symbol are named in shared_symbols, not asked for. Refused as sheet_uses_unproven when a project that was not read
        reaches the sheet, or the symbol's own data names it or a path no read project has; otherwise it is written and
        parts_unproven names what was not read. warnings names each assigned footprint id that no library found here holds (it is written as given).
        """
        path = Path(sch_path)
        if not path.is_file():
            return _incomplete(f"file not found: {sch_path}")
        if (refused := _refuse_carriage_returns(mapping, "mapping")) is not None:
            return refused
        # A footprint id is one line. The write layer would escape a LF, but no footprint id
        # holds one (build ticket 25: kicad_tools' text substitution wrote it raw and the
        # sub-sheet fell out of the design, 68 to 10 components).
        if line_feeds := [f"mapping.{ref}" for ref, fp in mapping.items() if "\n" in f"{ref}{fp}"]:
            return _incomplete(f"line feed in {', '.join(line_feeds)}: a footprint id is one line; nothing was written")
        backup_dir: Path | None = None
        written: list[Path] = []
        current: Path | None = None
        try:
            from boardproof import _self_check, sheet_tree, write_layer

            tree = sheet_tree.walk(path)
            # Before kicad-cli runs (it leaves a .kicad_prl behind) and before the backup: a sheet of
            # the tree that KiCad holds stops the call with nothing touched (GitHub issue 68).
            write_layer.check_writable(*tree.files)
            # kicad_tools_writes=True keeps build ticket 26's refusal of a tree reached through
            # KiCad 6's "Sheet file" key, although kicad_tools no longer writes here (ticket 25).
            if (refused := _sheet_tree_refusal(tree, kicad_tools_writes=True) or _backup_root_refusal(tree)) is not None:
                return refused
            said, refused = _other_uses(path, tree, mapping)
            if refused is not None:
                return refused
            try:
                stage = _stage_footprints(tree, mapping)
            except write_layer.InvalidStringError as exc:
                bad = [f"mapping.{ref}" for ref, fp in mapping.items() if not _writable(fp)]
                return _incomplete(f"{', '.join(bad) or 'mapping'}: {exc}; nothing was written", **tree.report())
            if stage.refused:
                return _incomplete(
                    "; ".join(stage.refused) + ". KiCad keeps one footprint per symbol, shared by every use of "
                    "its sheet; nothing was written",
                    refused=stage.refused,
                    **tree.report(),
                )
            reasons = stage.reasons
            # kicad-cli's netlist of the root before and after: one component per placed
            # instance on every sheet of the tree (the root file alone misses sub-sheet symbols).
            # every sheet this writes, before the first write (issue 534)
            write_layer.check_not_read_only(*(tree.named(sheet) for sheet, _, _ in stage.changed))
            refused, classes = _field_class_changes(path, {sheet.resolve(): root for sheet, root, _ in stage.changed})
            if refused is not None:
                return {**refused, **tree.report()}
            before = {c["ref"]: c["footprint"] for c in sheet_tree.netlist_components(path)}
            backup_dir = _backup_outside_project(tree)
            for current, root, setting in stage.changed:
                _save_footprint_sheet(current, root, setting, tree.rel(current))
                written.append(current)
            footprints = {c["ref"]: c["footprint"] for c in sheet_tree.netlist_components(path)}
            assigned = {ref: fp for ref, fp in mapping.items() if footprints.get(ref) == fp}
            missing = [ref for ref in mapping if ref not in assigned]
        except FootprintWriteNotVerified as exc:
            return {
                "ok": False,
                "status": "error",
                "error": "write_not_verified",
                "reason": f"write_not_verified: {exc}; {tree.rel(current)} was left unchanged",
                "mismatches": {"count": len(exc.mismatches), "items": exc.mismatches[:20]},
                "write_check": _self_check.bounded(exc.write_check),
                "written_sheets": [tree.rel(s) for s in written],
                "backup_dir": str(backup_dir),
                **tree.report(),
            }
        except write_layer.WriteLayerError as exc:  # str(exc) is "<code>: <message>"
            if (locked := write_layer.as_lock_refusal(exc)) is not None:
                return {
                    **locked,
                    "written_sheets": [tree.rel(s) for s in written],
                    "backup_dir": str(backup_dir) if backup_dir is not None else None,
                    **tree.report(),
                }
            return _incomplete(
                f"{exc}; {tree.rel(current) if current else 'no sheet'} was left unchanged",
                error=exc.code,
                written_sheets=[tree.rel(s) for s in written],
                backup_dir=str(backup_dir),
                **tree.report(),
            )
        except kicad_cli.SheetsNotWholeError as exc:  # the netlist was refused: the other writers' code (issue 821)
            return _incomplete(
                f"could not assign footprints: {exc}",
                error="sheet_tree_incomplete",
                written_sheets=[tree.rel(s) for s in written],
                backup_dir=str(backup_dir) if backup_dir is not None else None,
                **tree.report(),
            )
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            # after a write the backup is the way back: never drop it from the answer
            extra = {"backup_dir": str(backup_dir)} if backup_dir is not None else {}
            return _incomplete(f"could not assign footprints: {exc}", **extra)
        # Backstop: a component outside the mapping must read back with the footprint it had.
        # Staging changes only the symbols the mapping names in full, so this does not fire
        # unless the write itself went wrong; then the backup is the way back.
        if strays := [
            {"ref": ref, "before": fp, "after": footprints.get(ref)}
            for ref, fp in sorted(before.items())
            if ref not in mapping and footprints.get(ref) != fp
        ]:
            return {
                "ok": False,
                "status": "error",
                "error": "footprint_changed_outside_mapping",
                "reason": "kicad-cli's netlist after the write shows a footprint the mapping does not name "
                f"changed: {', '.join(s['ref'] for s in strays[:20])}; every sheet as it was is in backup_dir",
                "changed_outside_mapping": {"count": len(strays), "items": strays[:20]},
                "written_sheets": [tree.rel(s) for s in written],
                "backup_dir": str(backup_dir),
                **tree.report(),
            }
        status = "ok" if not missing else "partial"
        result = {
            "status": status,
            "assigned": assigned,
            "not_assigned": missing,
            "backup_dir": str(backup_dir),
            **classes,
            **_footprint_warnings(tree, assigned),
            **said,
            **tree.report(),
        }
        if missing:
            result["reasons"] = {
                ref: reasons.get(ref, f"kicad-cli's netlist of the root shows {footprints.get(ref)!r}")
                for ref in missing
            }
        return result

    def fix_annotation(sch_path: str) -> dict:
        """Repair the references of stock-library power symbols (`power:` ids: grounds, rails and
        PWR_FLAG) across the whole schematic in one call: duplicates across the sheets, missing or
        net-name styled ones (`#GNDD`, `#PWR?`), and their instance data.
        A sheet file used more than once (several sheet symbols of one file) gets its own references per use:
        a part that carries the same reference at several uses keeps it at the first use, and each later use
        gets the lowest free number of the same prefix, written into the symbol's instance entry at that use's
        path (every unit of the part alike; two different parts that share a reference at one use are not renumbered and stay under annotation_left); kicad-cli's netlist must then hold each of these references once
        and the same nets, and each symbol must carry its planned reference at its use, or nothing of this step is written (write_not_verified; power repairs made before stay written); instance data that cannot be
        shown to be the entry KiCad reads is refused (instance_data_unproven). The result lists them under per_use.
        A new reference changes the automatic net names made from it (Net-(R1-Pad1)). kicad-cli's netlist class of every
        net and its netclass_assignments entry are compared before and after; a net that changes its class is named
        in warnings (net_rule_orphaned) and in note, never refused, and a .kicad_dru with a condition gives
        rules_file_not_checked. A project file that cannot be read refuses this step (project_file_unreadable).
        Apart from that, the reference of any other symbol is never changed, and neither is that of a power symbol of a
        project library (a library symbol flagged `(power)` under another id): a resistor with two
        `R1` on one sheet (or on two sheet files) is not renumbered here, and an unannotated `R?` stays. Such references are listed under
        `annotation_left` and the call answers status incomplete, code annotation_left (the power
        repairs it made stay written); kicad-cli 10.0.7's ERC reports no annotation finding at all, so
        an ERC without annotation findings proves nothing about annotation. Renumber them with rename_ref. Before it writes, it checks the library's plan and refuses
        (`fix_annotation_out_of_scope`, nothing written) when the plan names any other symbol.
        Before writing, it copies every sheet to the returned `backup_dir`, outside the project.
        kicad-cli runs on the project's own file, so it can write <name>.kicad_prl (KiCad's local view settings) beside it.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        Refuses with file_read_only, changing no sheet, when a sheet it would write is read-only.
        Refuses, changing no sheet, a project whose project file names further top-level sheets (further_top_level_sheets);
        annotate such a project in KiCad's Schematic Editor, over the whole project.
        """
        path = Path(sch_path)
        if not path.is_file():
            return _incomplete(f"file not found: {sch_path}")
        backup_dir: Path | None = None
        try:
            from kicad_tools.cli import sch_fix_annotation as fix_annotation_module
            from kicad_tools.cli.sch_fix_annotation import run_fix_annotation

            from boardproof import sheet_tree, whole_sheets

            tree = sheet_tree.walk(path)
            if (refused := _sheet_tree_refusal(tree, kicad_tools_writes=True) or _backup_root_refusal(tree)) is not None:
                return refused
            try:  # a list that does not say which sheets there are is not reported as further sheets (issue 843)
                whole_sheets.further_top_sheets(tree.root)
            except ValueError as exc:
                return _incomplete(f"{exc}; nothing was written", error="sheet_tree_incomplete", **tree.report())
            project = whole_sheets.read_project(tree)  # issue 837: a number given here could be one a further sheet holds
            if project.read or project.not_read:
                names = ", ".join([*project.read, *project.not_read])
                return _incomplete(f"the project has further top-level sheets ({names}), which this tool does not repair or count; "
                                   "nothing was written; annotate it in KiCad's Schematic Editor, over the whole project", error="further_top_level_sheets", **tree.report(), **project.keys())
            try:  # its netlist gate runs kicad-cli past our wrappers (issue 821): asked before the backup
                kicad_cli.require_whole_sheets(path)
            except kicad_cli.SheetsNotWholeError as exc:
                return _incomplete(str(exc), error="sheet_tree_incomplete", **tree.report())
            # run_fix_annotation's own "net-neutrality gate" shells out to
            # kicad-cli internally and, like Schematic.run_erc() before it
            # (archived backlog P1-14's fix), only checks bundled KiCad 7/8
            # Windows install paths -- doesn't find KiCad 9/10 on its own.
            ensure_kicad_cli_on_path()
            # every placed instance of every sheet, not the root file's symbols only
            before_refs = sorted(ref for ref, _ in sheet_tree.placed_references(tree))
            write_layer.check_writable(*tree.files)  # before the backup and before the in-place write
            taken = _held_by_others(tree)
            planned = _fix_annotation_plan(run_fix_annotation, path, tree, taken)
            if planned is not None:
                return {**planned, **tree.report()}
            backup_dir = _backup_outside_project(tree)
            with _stock_power_rule(fix_annotation_module, taken) as pinned:
                if not pinned:  # unreachable after the plan check; kept so a pin is never skipped
                    return _incomplete("the predicate pin was lost between the plan and the write", backup_dir=str(backup_dir))
                with _check_repair_writes(fix_annotation_module, tree), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        outside_changes.running(*tree.files):  # the library prints its report; stdout is the server's
                    exit_code = run_fix_annotation(path, dry_run=False, backup=False)
            if exit_code != 0:
                return _incomplete(
                    f"run_fix_annotation exited with code {exit_code}", backup_dir=str(backup_dir), **tree.report()
                )
            records = sheet_tree.placed_instances(sheet_tree.walk(path))
            per_use = {"ok": True, "per_use": {"count": 0, "units": []}}
            if _per_use_plan(records, {r["ref"] for r in records}):  # no reused-sheet duplicate: no extra kicad-cli run
                per_use = _annotate_uses(path)
            if not per_use.get("ok"):
                return {**_incomplete(per_use.get("reason", "the per-use annotation failed")),
                        "error": per_use.get("code", "per_use_failed"), "code": per_use.get("code", "per_use_failed"), "backup_dir": str(backup_dir),
                        **{k: v for k, v in per_use.items() if k not in ("status", "ok", "code", "reason")}}
            unjudged = _per_use_class_scope(path) if per_use["per_use"]["count"] else {}
            after_refs = sorted(ref for ref, _ in sheet_tree.placed_references(sheet_tree.walk(path)))
        except write_layer.WriteLayerError as exc:
            extra = {"backup_dir": str(backup_dir)} if backup_dir is not None else {}
            return {**write_layer.lock_refusal_result(exc), **extra}
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            extra = {"backup_dir": str(backup_dir)} if backup_dir is not None else {}
            return _incomplete(f"could not fix annotation: {exc}", **extra)
        result = {
            "status": "ok",
            "references_before": before_refs,
            "references_after": after_refs,
            "changed": before_refs != after_refs,
            "per_use": per_use["per_use"],
            **{k: per_use[k] for k in ("warnings", "note") if k in per_use},
            **unjudged,
            "backup_dir": str(backup_dir),
            **tree.report(),
        }
        try:
            left = _annotation_left(sheet_tree.walk(path))
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            return {**result, **_incomplete(f"could not read the references left after the run: {exc}")}
        if left:
            result.update(
                status="incomplete", code="annotation_left", annotation_left=left,
                reason=f"{len(left)} reference(s) not repaired: fix_annotation repairs stock power: symbols only, so a "
                "duplicated or unannotated ordinary symbol stays as it is (see annotation_left). kicad-cli 10.0.7's ERC "
                "reports no annotation finding at all, so an ERC without annotation findings does not show the sheet is annotated; "
                "renumber these with rename_ref.",
            )
        return result

    def create_sheets(root_sch: str, specs: list[dict]) -> dict:
        """Create one or more new, empty sub-sheets (.kicad_sch) inside an existing project in one call.

        root_sch: the project's root sheet. Each spec: file (required; a path relative to the root
        sheet's folder, forward slashes, ending in .kicad_sch, inside the project), title (optional).
        The new file is a blank sheet of the root sheet's file version (file_version in the result): an older KiCad
        leaves out a sheet newer than itself without an error. add_symbols, add_wires and add_labels can
        work on it, except below version 20231120 (KiCad 7 and older), where they refuse every sheet. It is unreferenced until add_sheet_symbols points a
        sheet symbol at it: the result lists it under awaiting_reference. Refuses (ok: false, a code,
        nothing written) when the sheet tree of the project is incomplete (a missing, unparseable or
        cyclic sheet: sheet_tree_incomplete), when a file already exists (sheet_exists) or lies
        outside the project (sheet_outside_project), or on a malformed spec (invalid_spec).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        from boardproof import sheet_authoring

        return sheet_authoring.create_sheets(root_sch, specs)

    def add_sheet_symbols(parent_sch: str, specs: list[dict], root_sch: str | None = None) -> dict:
        """Insert one or more hierarchical sheet symbols, with their sheet pins, into a parent sheet
        in one call, and create the matching hierarchical labels in each child sheet.

        parent_sch: the sheet that receives the symbols. root_sch: the project's root sheet (optional
        when parent_sch is the root or the only .kicad_pro of the folder names it). Each spec: file
        (the child sheet, already created with create_sheets and not yet referenced; relative to
        parent_sch's folder, so ../name.kicad_sch is a file above it; outside the project is refused:
        sheet_outside_project), x, y (mm, top-left corner of the symbol; a multiple of 1.27),
        pins (required, a list), name (the sheet name; default the file's stem), width (default
        30.48), height (default fits the pins). Each pin: name, direction (input, output,
        bidirectional or passive), side (left, right, top or bottom; default left for input,
        bidirectional and passive, right for output), offset (mm along that border from its start,
        a multiple of 1.27 strictly inside the border; default the next free 2.54 mm step). Every
        pin gets a hierarchical label of the same name and direction in the child (a label the
        child already has with the same name and direction is reused; a different direction is
        refused: label_direction_mismatch). The result lists each pin's position so a wire can
        be drawn to it.

        Symbols the child already holds are re-attached: the instance data of each (its project
        and path, written while the sheet stood alone) is rewritten to the project's name and the
        new sheet use's path (parent path plus the sheet symbol's uuid), keeping reference, unit
        and value; the result reports symbols_reattached per sheet. A child whose instance data
        does not match the hierarchy after that is refused (write_not_verified, naming the
        instance data). add_symbols on a sheet that is already attached
        writes the new symbols' instance data the same way: the project's name and one path per
        use of the sheet in the tree.

        A child that has sheets of its own is added with them. Refused (sheet_tree_incomplete),
        naming the file: a sheet below it does not read, leaves the project folder, is reached
        through a link, holds symbols with instance data (they are not re-attached), is already in
        the project or is shared with another sheet of the call, or the child holds the parent or
        a sheet above it. KiCad saves instance data with its symbols, so a child whose sub-sheets
        hold parts is usually refused.

        Before any file is written the change is built on a scratch copy and checked: the sheet
        tree must be whole (no missing file, no unreferenced sheet), every pin must have its label
        with the same direction, kicad-cli's ERC must show no new violation type beyond the
        unconnected sheet pins (pin_not_connected) and unconnected labels (label_dangling) the new
        interface has until it is wired, and kicad-cli's netlist export must list the sheet.
        Otherwise the result is ok: false with code write_not_verified and nothing is changed.
        Other refusals (ok: false, a code, nothing written): sheet_tree_incomplete,
        sheet_file_missing, sheet_already_referenced, parent_not_in_tree, invalid_spec.
        The sheet symbol holds only what KiCad of the parent's file version reads; needs_kicad in the
        result names the one exception (a parent of KiCad 6, which KiCad 6 cannot open afterwards).

        A net that joins another or gets another name by this call, and so changes its net class, is listed in
        net_class_changes (net, new_name, old_class, new_class); it is not refused. net_classes_checked false says that the
        classes could not be compared, for example
        because the project root of the sheet is not told.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        from boardproof import sheet_authoring

        return sheet_authoring.add_sheet_symbols(parent_sch, specs, root_sch)

    def add_sheet_pins(
        parent_sch: str, specs: list[dict], root_sch: str | None = None,
        allow_connectivity_change: bool = False, dry_run: bool = False,
    ) -> dict:
        """Add sheet pins to sheet symbols that are already on a parent sheet, in one call, and create
        (or reuse) the matching hierarchical labels in the child sheets. add_sheet_symbols only takes
        sheet files no sheet symbol uses yet; this is for the symbol that already exists.

        parent_sch: the sheet that holds the sheet symbols. root_sch: the project's root sheet (optional
        when parent_sch is the root or the only .kicad_pro of the folder names it). Each spec: sheet (the
        sheet name; a uuid also matches) or uuid, and pins (a non-empty list). Each pin: name, direction
        (input, output, bidirectional, tri_state or passive), side (left, right, top or bottom; default
        left, right for output), offset (mm along that edge from its start; snapped so the pin sits on the
        1.27 mm grid of the page, strictly inside the edge; default the next free 2.54 mm step). A pin
        never lands on another pin.

        The child sheet gets one hierarchical label per pin, of the same name and direction: a label it
        already has with that name and direction is reused (the result says created or reused, with the
        label's position in the child); a label of the same name with another direction is refused:
        label_direction_mismatch. A pin name the sheet symbol already has is refused: duplicate_pin_name.

        The result lists, per sheet symbol and pin, side, offset and at: the pin's absolute position on
        the parent sheet. get_symbol_pins and connect_pins cannot address a sheet pin (it has no reference
        or pin number); draw to the listed point with add_wires, which lands a point within 0.01 mm of a
        sheet pin exactly on it.

        Before anything is written the change is built on scratch copies and checked: every node the call
        did not select is unchanged (the child sheet's symbols and their instance data included),
        kicad-cli's ERC shows no violation type the project did not show before besides one unconnected
        pin (pin_not_connected) per new pin and one dangling label (label_dangling) per created label,
        and kicad-cli's netlist before and after is compared net by net. A new pin that lands on a wire
        end, label or symbol pin is a connectivity change: connectivity_changed, nothing written, unless
        allow_connectivity_change is true. dry_run true computes and returns everything and writes nothing.
        Other refusals (ok: false, a code, nothing written): sheet_not_found, pin_off_edge,
        pin_position_taken, no_room_on_edge, sheet_file_shared, invalid_spec.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        from boardproof import sheet_pins

        return sheet_pins.add_sheet_pins(parent_sch, specs, root_sch, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    def remove_sheet_pins(
        parent_sch: str, specs: list[dict], root_sch: str | None = None, remove_child_labels: bool = False,
        allow_connectivity_change: bool = False, dry_run: bool = False,
    ) -> dict:
        """Remove sheet pins from sheet symbols on a parent sheet, in one call. A sheet symbol may end up
        with no pins.

        Each spec: sheet (the sheet name; a uuid also matches) or uuid, and pins (exact pin names) and/or
        pattern (a shell pattern on the pin names). A name that is not a pin, or a pattern that matches
        none, refuses the whole call: pin_not_found.

        The hierarchical label of each pin in the child sheet is LEFT as it is, unless remove_child_labels
        is true; a label with no pin is an ERC error (hier_label_mismatch) until it is removed or its pin
        is added again (add_sheet_pins reuses it). The result says left, removed or absent per pin.

        A pin with something attached (a wire end, label, junction or symbol pin exactly on it; with
        remove_child_labels also on the child's label) is a connectivity change: connectivity_changed,
        nothing written, the attached items listed, unless allow_connectivity_change is true. The netlist
        before and after is compared net by net as well. dry_run true computes and returns everything and
        writes nothing. A sheet file that several sheet symbols use is refused with remove_child_labels
        (sheet_file_shared).

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        from boardproof import sheet_pins

        return sheet_pins.remove_sheet_pins(parent_sch, specs, root_sch, remove_child_labels=remove_child_labels,
                                            allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    def move_sheet_pins(
        parent_sch: str, specs: list[dict], root_sch: str | None = None,
        allow_connectivity_change: bool = False, dry_run: bool = False,
    ) -> dict:
        """Move sheet pins of sheet symbols on a parent sheet along their edge or to another side, in one
        call. Each spec: sheet (the sheet name; a uuid also matches) or uuid, and pins, a list of objects
        {name, side?, offset?}: side is left, right, top or bottom (default the pin's own), offset is mm
        along that edge from its start (snapped to the 1.27 mm grid of the page, strictly inside the edge;
        without it a pin that changes side takes the next free 2.54 mm step). At least one of side and
        offset is required. A pin never lands on another pin; pin_position_taken, pin_off_edge,
        no_room_on_edge and pin_not_found refuse the whole call. The pin keeps its name, direction and
        uuid; its angle and text justification follow the side. The child sheet is not touched.

        A wire is NOT dragged along: a pin that has something attached at its old point (a wire end,
        label, junction or symbol pin) is a connectivity change, and so is a new point that lands on such
        an item: connectivity_changed, nothing written, the items listed, unless allow_connectivity_change
        is true. The netlist before and after is compared net by net as well. dry_run true computes and
        returns everything and writes nothing. The result lists each pin's old and new absolute position.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        from boardproof import sheet_pins

        return sheet_pins.move_sheet_pins(parent_sch, specs, root_sch, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    def move_sheet_symbols(
        parent_sch: str, moves: list[dict], root_sch: str | None = None, wire_mode: str = "drag",
        allow_connectivity_change: bool = False, dry_run: bool = False,
    ) -> dict:
        """Move and resize hierarchical sheet symbols that are already on a parent sheet, and place their name and file
        texts, in one call. find_overlaps (outside_page) lists the ones that hang off the page.

        moves: a list of objects, each with sheet (the sheet name; a uuid also matches) or uuid, and at least one of: to
        ([x, y] in mm, the new top-left corner) or offset ([dx, dy]); width, height (mm); name_at, file_at ([x, y]: the
        final position of the Sheetname and the Sheetfile text, not snapped). Example:
        [{"sheet": "MCU", "to": [50.8, 63.5], "width": 40.64}, {"sheet": "Power", "offset": [-25.4, 0]}]
        Snapping to the 1.27 mm grid, for x and y each: a coordinate you do not change stays as it is; when that coordinate of a pin
        is on the grid the symbol moves by whole grid steps, so it stays there; otherwise the corner is snapped to the grid. An
        edge given a new size is snapped too (snapped_from holds what was asked when it differs). Colours, line style and the file a symbol points to are not changed.

        Pins keep their edge and their distance from its start; a pin on the right or bottom edge follows that edge to
        the new size. An edge too short for one of its pins is refused (pin_off_edge). The texts move with the symbol, a
        text below or right of it with that edge. The child sheets are not touched.

        wire_mode says what the wiring of the pins does. drag (default): wiring that ends only on pins this call moves by
        the same step (a stub with its label, wires between two symbols moved together) moves whole (wiring.moved_whole);
        of other wiring the wire ends, labels and junctions that sit on a moved pin follow it (wiring.ends_dragged), which
        can leave a slanted wire (wiring.slanted). elbow: the same, with a right-angle jog where one end of a wire
        moved and it would slant (wiring.elbows; a wire whose two ends moved differently stays slanted); use it when a label sits on the middle of a wire that would slant away from it. leave: no wiring moves.

        Checked on a scratch copy before the write: kicad-cli's netlist before and after, what is joined on the
        parent sheet by geometry (it also covers wiring with no symbol pin on it) and kicad-cli's ERC. A change of what is
        joined is refused with connectivity_changed and listed, unless allow_connectivity_change is true. Always refused:
        a pin, marker, bus entry or wire end that would come to lie on the body of a wire where nothing joins it
        (drag_crosses_connection) and a wire that would shrink to a point (wire_collapses). More ERC violations of a type than the
        project had are refused (write_not_verified); only with a connectivity change you allowed are the types for loose ends
        (pin_not_connected, unconnected_wire_endpoint, isolated_pin_label, label_dangling, hier_label_mismatch) written and
        listed in erc_new_violations. A refusal writes nothing. dry_run true returns the same report (would_move) and writes nothing. root_sch: the project's root
        sheet, needed only when it cannot be found from parent_sch (root_not_found).

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        from boardproof import sheet_symbols

        return sheet_symbols.move_sheet_symbols(parent_sch, moves, root_sch, wire_mode=wire_mode,
                                                allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    def rename_sheet(
        parent_sch: str, renames: list[dict], root_sch: str | None = None, allow_orphaned_net_rules: bool = False,
        dry_run: bool = False,
    ) -> dict:
        """Rename hierarchical sheet symbols (their Sheetname) on a parent sheet in one call, and report every net whose
        name changes with it: a local net of a sheet is named by the sheet path, so /Old/SDA becomes /New/SDA.

        renames: a list of {sheet, new} or {uuid, new}: sheet is the current name (a uuid also matches), new the new one.
        Two names can be swapped in one call. The sheet file keeps its name; the parent sheet is written, and the project file's
        list of sheet names, which KiCad itself writes anew only at its next save of the schematic. project_file says what became of that list:
        sheet_list updated (entries: how many), already_current, no_project_file, or not_updated with the reason (a sheet the list does not hold, or a project file of another root sheet, for example). A sheet that has the asked name
        already is put right in the list too. other_project_files names project files of other root sheets that hold this sheet too, or may (their
        sheets do not read whole); their lists are not changed. Nothing
        else in the project file changes. When it cannot be written, the sheet gets its old content back and the call is not ok.
        Refused: a name another sheet symbol on this sheet has, compared without regard to case as KiCad does
        (sheet_name_taken), and a name with a slash, a text variable, a line break or outer spaces (invalid_spec). A name that
        KiCad shows differently than typed (an escape word such as {colon}, an expression) is refused too (write_not_verified).

        The result lists paths (each sheet path that changes as kicad-cli lists it, those of nested sheets and of every use of the
        parent included) and nets_renamed: net, now, pins and cause, both names read from kicad-cli's netlist. cause path: the sheet path
        in the name changed. cause other_driver: KiCad now takes the net's name from another of its labels or sheets, which can
        also happen to a net named after a sheet you did not rename. At most 50 nets are listed (nets_renamed_count, nets_renamed_truncated).

        The net rules of the project file, the custom rules and the board are not changed. Net classes: the class kicad-cli's
        netlist states for every net is compared before and after, by its new name, and a netclass_assignments entry, which the
        netlist does not show, must be the same under the new name. A lost, gained or changed class is refused (net_rule_orphaned;
        net_class_changes lists net, new_name, old_class, new_class) unless allow_orphaned_net_rules is true; then the same list is a
        warning. A netlist that states no class refuses (net_rules_unproven). The condition of a custom rule is not judged: a
        .kicad_dru with one gives the warning rules_file_not_checked, named in note. Other warning: rules_file_mentions_sheet.
        The board keeps its old net names until it is updated from the schematic.

        Checked on a scratch copy before the write: kicad-cli must group the pins as before (else connectivity_changed),
        list the sheet under its new path, and report no more ERC violations of any type (else write_not_verified). A refusal writes
        nothing. dry_run true returns the same report (would_rename) and writes nothing. root_sch: the project's
        root sheet, needed only when it cannot be found from parent_sch (root_not_found).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        from boardproof import sheet_symbols

        return sheet_symbols.rename_sheet(parent_sch, renames, root_sch, allow_orphaned_net_rules=allow_orphaned_net_rules, dry_run=dry_run)

    @_read_only
    def compare_sheet_pins(parent_sch: str, sheets: list[str] | None = None, root_sch: str | None = None) -> dict:
        """Read-only, in one call: compare the sheet pins of the sheet symbols on a parent sheet with the
        hierarchical labels of their child sheets, direction included. It writes nothing and takes no
        write lock. sheets: sheet names (a uuid also matches) to compare; omitted, every sheet symbol of
        parent_sch. root_sch: the project's root sheet (optional when parent_sch is the root or the only
        .kicad_pro of the folder names it).

        Per sheet symbol the result lists every difference: missing_pins (a hierarchical label in the child
        with no pin of that name: name, direction of the label, label_at), missing_labels (a pin with no
        label in the child: name, pin_direction, pin_at), direction_mismatches (name, pin_direction,
        label_direction; kicad-cli's ERC does not report a different direction) and duplicate_labels
        (the same label name twice in the child). pins_in_sync names the pins that agree; differences and
        in_sync summarise, and the top level counts differences and sheets_in_sync. A sheet name that
        matches nothing refuses the whole call: sheet_not_found.

        To make the pins that are missing, call sync_sheet_pins.
        """
        from boardproof import sheet_pins

        return sheet_pins.compare_sheet_pins(parent_sch, sheets, root_sch)

    def sync_sheet_pins(
        parent_sch: str, sheets: list[str] | None = None, root_sch: str | None = None,
        allow_connectivity_change: bool = False, dry_run: bool = False,
    ) -> dict:
        """Create, in one call, the sheet pins that the hierarchical labels of the child sheets ask for: every
        label with no pin of that name gets a pin of the same name and direction on its sheet symbol (side
        and position as add_sheet_pins chooses them: left, right for output, the next free 2.54 mm step on
        the 1.27 mm grid). sheets: sheet names (a uuid also matches); omitted, every sheet symbol of
        parent_sch. Run compare_sheet_pins first to see the differences without a lock.

        This tool never creates or removes a hierarchical label, never changes a direction and never removes
        a pin: which side is right is for the caller to decide. What it leaves comes back under unresolved:
        missing_labels (a pin with no label), direction_mismatches (pin and label disagree; use
        remove_sheet_pins and add_sheet_pins, or change the label with the label tools), duplicate_labels
        and unsupported_directions, with differences_left counting them. While differences_left is not 0
        the result is ok false, status incomplete, code differences_left, even when pins were written
        (written true). A second call with nothing to create writes nothing (count 0).

        The same safety as add_sheet_pins: the change is built on scratch copies, every node not selected
        stays unchanged, kicad-cli's ERC may show no new violation type besides the unconnected new pins,
        and kicad-cli's netlist before and after is compared net by net: a new pin that lands on a wire end,
        label or symbol pin is connectivity_changed, nothing written, unless allow_connectivity_change is
        true. dry_run true computes and returns everything and writes nothing. The result lists each pin's
        absolute position (at) like add_sheet_pins.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        from boardproof import sheet_pins

        return sheet_pins.sync_sheet_pins(parent_sch, sheets, root_sch, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    def delete_symbols(
        sch_path: str, selectors: list[dict], allow_connectivity_change: bool = False,
        remove_dangling: bool = False, dry_run: bool = False, root_sch: str | None = None,
        detail: bool = False,
    ) -> dict:
        """Delete placed symbols (parts and power symbols) from a sheet in one call.

        Selectors (`selectors`, a list of objects; the keys of one object must all match, the objects are
        joined): references (symbol references; every unit), uuids, pattern (shell pattern on the reference, case sensitive), region [x1, y1, x2, y2] (the symbol's origin inside it, mm), lib_id. A selector that selects nothing, or a listed reference or uuid that does not exist on
        the sheet, refuses the whole call (selector_matched_nothing, not_found; nothing written).

        Connectivity: before anything is written, kicad-cli's netlist of the project is read from a scratch
        copy before and after the change and compared net by net. A split net, two nets merged, a pin left
        with nothing else on its net, a renamed net or a vanished named net refuses the call with
        connectivity_changed (nothing written; the changes are listed under connectivity). Pass
        allow_connectivity_change true when that is meant; the result then lists the changes. The pins of
        deleted symbols are not counted, only what their going does to the rest. dry_run true computes and
        returns the same answer and writes nothing.

        Dangling items: the result lists under dangling_after the wires with an end that touches
        nothing, the junctions where fewer than three wire ends or pins meet, and the labels that
        touch no wire and no pin, as far as this delete made them so (dangling_before_untouched counts
        those that were already there). Default is report only; remove_dangling true also removes the
        dangling wires and junctions this delete made (repeatedly, until none is left; listed under
        dangling_removed), never labels. The removals are part of the connectivity comparison.

        Refuses a failed self-check (write_not_verified, the sheet unchanged) and a project whose sheet
        tree cannot be read (sheet_tree_incomplete). root_sch names the project's root sheet when sch_path
        is a sub-sheet and its folder holds several projects; a sheet no sheet symbol uses yet is checked
        alone. Instance data of the symbols is never touched.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        Returns deleted (reference, uuid, lib_id, at), count, dangling_after, dangling_removed, connectivity (nets_before,
        nets_after, changed, changes) and written.
        By default deleted (would_delete) and dangling_removed list the first 20, with counts and detail_note; detail=true lists
        everything (issue 608). dangling_after and connectivity are not cut.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.

        On a sheet used more than once one symbol is several parts: shared_symbols names each with the references of all of them
        (dry_run too); by_the_sheets_own_data lists references that only the symbol's own data holds. parts_unproven names each
        project around that was not read whole, or says that no project holds a sheet that was placed below another: the write
        goes on. Refused as sheet_uses_unproven, root_sch or not, when such a project reaches the sheet, or the symbol's data
        names it or a path no read project has. A project outside the folders above the sheet is found only through root_sch.
        """
        from boardproof import sheet_editing

        return sheet_editing.delete("symbol", sch_path, selectors, root_sch, remove_dangling=remove_dangling,
                                    allow_connectivity_change=allow_connectivity_change, dry_run=dry_run, detail=detail)

    def delete_wires(
        sch_path: str, selectors: list[dict], allow_connectivity_change: bool = False,
        remove_dangling: bool = False, dry_run: bool = False, root_sch: str | None = None, detail: bool = False,
    ) -> dict:
        """Delete wire segments from a sheet in one call.

        Selectors (`selectors`, a list of objects; the keys of one object must all match, the objects are
        joined): uuids, region [x1, y1, x2, y2] (both ends inside it), net (every wire joined, wire to wire on this sheet, to a label with that text). A selector that selects nothing, or a listed uuid or net that does not exist on
        the sheet, refuses the whole call (selector_matched_nothing, not_found; nothing written).

        Connectivity: before anything is written, kicad-cli's netlist of the project is read from a scratch
        copy before and after the change and compared net by net. A split net, two nets merged, a pin left
        with nothing else on its net, a renamed net or a vanished named net refuses the call with
        connectivity_changed (nothing written; the changes are listed under connectivity). Pass
        allow_connectivity_change true when that is meant; the result then lists the changes. dry_run true
        computes the same answer and writes nothing.

        Dangling items: the result lists under dangling_after the wires with an end that touches
        nothing, the junctions where fewer than three wire ends or pins meet, and the labels that
        touch no wire and no pin, as far as this delete made them so (dangling_before_untouched counts
        those that were already there). Default is report only; remove_dangling true also removes the
        dangling wires and junctions this delete made (repeatedly, until none is left; listed under
        dangling_removed), never labels. The removals are part of the connectivity comparison.

        Refuses a failed self-check (write_not_verified, the sheet unchanged) and a project whose sheet
        tree cannot be read (sheet_tree_incomplete). root_sch names the project's root sheet when sch_path
        is a sub-sheet and its folder holds several projects; a sheet no sheet symbol uses yet is checked
        alone. Instance data of the symbols is never touched.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        Returns deleted (uuid, points), count, dangling_after, dangling_removed, connectivity (nets_before,
        nets_after, changed, changes) and written. Of deleted (would_delete with dry_run) and of dangling_removed only the
        first 20 items are listed: deleted_count, would_delete_count and dangling_removed_count are the full counts, a cut list has
        deleted_truncated (would_delete_truncated, dangling_removed_truncated) true, a cut dangling_removed also
        dangling_removed_by_kind, and detail_note says what was cut. Every selected wire is deleted, listed or not.
        detail=true lists every item; a call that has written cannot list them afterwards, so pass it with that call or
        call with dry_run true and detail=true first. dangling_after and refusals are never cut by this (connectivity
        lists at most 50 changes, with count and truncated).

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        from boardproof import sheet_editing

        return sheet_editing.delete("wire", sch_path, selectors, root_sch, remove_dangling=remove_dangling,
                                    allow_connectivity_change=allow_connectivity_change, dry_run=dry_run, detail=detail)

    def delete_labels(
        sch_path: str, selectors: list[dict], allow_connectivity_change: bool = False,
        remove_dangling: bool = False, dry_run: bool = False, root_sch: str | None = None,
        detail: bool = False,
    ) -> dict:
        """Delete net labels, global labels and hierarchical labels from a sheet in one call.

        Selectors (`selectors`, a list of objects; the keys of one object must all match, the objects are
        joined): texts (exact label texts), uuids, pattern (shell pattern on the text), region [x1, y1, x2, y2], kind (label, global or hier). A selector that selects nothing, or a listed text or uuid that does not exist on
        the sheet, refuses the whole call (selector_matched_nothing, not_found; nothing written).

        Connectivity: before anything is written, kicad-cli's netlist of the project is read from a scratch
        copy before and after the change and compared net by net. A split net, two nets merged, a pin left
        with nothing else on its net, a renamed net or a vanished named net refuses the call with
        connectivity_changed (nothing written; the changes are listed under connectivity). Pass
        allow_connectivity_change true when that is meant; the result then lists the changes. dry_run true
        computes and returns the same answer and writes nothing.

        Dangling items: the result lists under dangling_after the wires with an end that touches
        nothing, the junctions where fewer than three wire ends or pins meet, and the labels that
        touch no wire and no pin, as far as this delete made them so (dangling_before_untouched counts
        those that were already there). Default is report only; remove_dangling true also removes the
        dangling wires and junctions this delete made (repeatedly, until none is left; listed under
        dangling_removed), never labels. The removals are part of the connectivity comparison.

        Refuses a failed self-check (write_not_verified, the sheet unchanged) and a project whose sheet
        tree cannot be read (sheet_tree_incomplete). root_sch names the project's root sheet when sch_path
        is a sub-sheet and its folder holds several projects; a sheet no sheet symbol uses yet is checked
        alone. Instance data of the symbols is never touched.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        Returns deleted (text, kind, uuid, at), count, dangling_after, dangling_removed, connectivity (nets_before,
        nets_after, changed, changes) and written.
        By default deleted (would_delete) and dangling_removed list the first 20, with counts and detail_note; detail=true lists
        everything (issue 608). dangling_after and connectivity are not cut.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        from boardproof import sheet_editing

        return sheet_editing.delete("label", sch_path, selectors, root_sch, remove_dangling=remove_dangling,
                                    allow_connectivity_change=allow_connectivity_change, dry_run=dry_run, detail=detail)

    def delete_junctions(
        sch_path: str, selectors: list[dict], allow_connectivity_change: bool = False,
        remove_dangling: bool = False, dry_run: bool = False, root_sch: str | None = None,
    ) -> dict:
        """Delete junction dots from a sheet in one call.

        Selectors (`selectors`, a list of objects; the keys of one object must all match, the objects are
        joined): uuids, region [x1, y1, x2, y2], points ([[x, y], ...] exact positions), net (junctions on the wires of that net). A selector that selects nothing, or a listed uuid or point that does not exist on
        the sheet, refuses the whole call (selector_matched_nothing, not_found; nothing written).

        Connectivity: before anything is written, kicad-cli's netlist of the project is read from a scratch
        copy before and after the change and compared net by net. A split net, two nets merged, a pin left
        with nothing else on its net, a renamed net or a vanished named net refuses the call with
        connectivity_changed (nothing written; the changes are listed under connectivity). Pass
        allow_connectivity_change true when that is meant; the result then lists the changes. dry_run true
        computes and returns everything and writes nothing.

        Dangling items: the result lists under dangling_after the wires with an end that touches
        nothing, the junctions where fewer than three wire ends or pins meet, and the labels that
        touch no wire and no pin, as far as this delete made them so (dangling_before_untouched counts
        those that were already there). Default is report only; remove_dangling true also removes the
        dangling wires and junctions this delete made (repeatedly, until none is left; listed under
        dangling_removed), never labels. The removals are part of the connectivity comparison.

        Refuses a failed self-check (write_not_verified, the sheet unchanged) and a project whose sheet
        tree cannot be read (sheet_tree_incomplete). root_sch names the project's root sheet when sch_path
        is a sub-sheet and its folder holds several projects; a sheet no sheet symbol uses yet is checked
        alone. Instance data of the symbols is never touched.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        Returns deleted (uuid, at), count, dangling_after, dangling_removed, connectivity (nets_before,
        nets_after, changed, changes) and written.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        from boardproof import sheet_editing

        return sheet_editing.delete("junction", sch_path, selectors, root_sch, remove_dangling=remove_dangling,
                                    allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    def add_no_connects(
        sch_path: str, selectors: list[dict] | None = None, allow_connectivity_change: bool = False,
        dry_run: bool = False, root_sch: str | None = None,
    ) -> dict:
        """Put no-connect markers on pins, by reference and pin, in one call.

        Selectors (`selectors`, a list of objects): references (symbol references, shell patterns allowed)
        and/or uuids, plus pins: a list of pin numbers (strings, as get_symbol_pins lists them) or
        "unconnected" (the default). With "unconnected" the marker goes on every open pin of the picked
        symbols. With no selectors at all, every placed symbol of this sheet is picked (child sheets are not
        followed). A reference, uuid or pin number that does not exist refuses the whole call (not_found).

        Open means: kicad-cli's netlist of the project lists the pin alone on an automatically named
        unconnected-(..) net. The netlist decides, not the geometry: a wire that runs over a pin without
        ending there joins nothing, so that pin is open. "unconnected" leaves out pins whose electrical type is
        no_connect and power symbols and flags (references that start with #). Hidden pins of one name are
        tied by KiCad into a shared net, so they sit in a net with other pins and are not listed open; a hidden
        pin on an open net would be marked. A pin named explicitly that is wired, labelled or tied to another pin (including a
        hidden pin of the same name) is refused as pin_connected, a hidden pin as pin_hidden, a pin of a power symbol as
        power_symbol_pin (nothing written).
        A pin that already has a marker on its point is skipped and listed under already_marked.

        The marker sits exactly on the pin point, computed from the raw (at ...) of the symbol and of the pin
        in the embedded library symbol (rotation, mirror and unit applied). Marked pins no longer show as
        pin_not_connected in ERC.

        Checks before anything is written: the netlist of the project, read from a scratch copy before and
        after, must show no change (a marker joins nothing; connectivity_changed otherwise, unless
        allow_connectivity_change), and kicad-cli's ERC of the project before and after must show exactly as
        many fewer pin_not_connected as pins were marked and no violation type that grew; otherwise the call is
        refused as write_not_verified and the sheet is unchanged. dry_run true computes and returns everything
        (would_add) and writes nothing. A sheet used more than once and an unannotated reference are refused
        as pin_not_in_netlist. root_sch names the project's root sheet when sch_path is a sub-sheet and its
        folder holds several projects. Instance data and every other node are never touched.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file it
        would write; close the file in KiCad, then retry.

        Returns added (reference, pin, name, type, at, uuid; two pins on one point share one marker and its
        uuid, the second entry has marker "shared with another pin on the same point"), count, already_marked,
        silenced_other_erc (count and pins of the types input and power_in: a marker also silences
        pin_not_driven or power_pin_not_driven for that pin), connected_pins_left_alone,
        connectivity (nets_before, nets_after, changed, changes) and written.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        from boardproof import no_connects

        return no_connects.add_no_connects(sch_path, selectors, root_sch, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    def delete_no_connects(
        sch_path: str, selectors: list[dict], allow_connectivity_change: bool = False,
        dry_run: bool = False, root_sch: str | None = None,
    ) -> dict:
        """Delete no-connect markers from a sheet in one call.

        Selectors (`selectors`, a list of objects; the keys of one object must all match, the objects are
        joined): uuids, region [x1, y1, x2, y2] (the marker's point inside it), points ([[x, y], ...] exact
        positions), or references plus pins (the markers sitting on those pin numbers of those symbols;
        shell patterns allowed in references, the two keys go together). A selector that selects nothing, a
        listed uuid, point, reference or pin that does not exist on the sheet, or a pin without a marker,
        refuses the whole call (selector_matched_nothing, not_found; nothing written).

        A marker joins nothing, so the netlist of the project does not change; it is still read from a
        scratch copy before and after and compared net by net (connectivity_changed unless
        allow_connectivity_change). The pins become open again; this tool does not run ERC, so run sch_run_erc
        to see the pin_not_connected reports. dry_run true computes and returns everything (would_delete) and writes nothing.

        Refuses a failed self-check (write_not_verified, the sheet unchanged) and a project whose sheet tree
        cannot be read (sheet_tree_incomplete). root_sch names the project's root sheet when sch_path is a
        sub-sheet and its folder holds several projects. Instance data and every other node are never touched.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file it
        would write; close the file in KiCad, then retry.

        Returns deleted (uuid, at), count, dangling_after, connectivity (nets_before, nets_after, changed,
        changes) and written.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        from boardproof import sheet_editing

        return sheet_editing.delete("no_connect", sch_path, selectors, root_sch, remove_dangling=False,
                                    allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    def move_symbols(
        sch_path: str, moves: list[dict], move_wires: bool = True, snap: bool = True, grid: float = 1.27,
        allow_connectivity_change: bool = False, dry_run: bool = False, root_sch: str | None = None, wire_mode: str = "drag",
    ) -> dict:
        """Move placed symbols on a sheet in one call, absolute or relative.

        moves: a list of objects; each holds selector keys (all must match) and exactly one of `to`
        [x, y] (absolute position of the symbol's origin, mm; the selector must pick exactly one symbol
        node) or `offset` [dx, dy] (relative, mm, any number of symbols). Selector keys: references, uuids,
        pattern (shell pattern on the reference), region [x1, y1, x2, y2] (the symbol's origin inside it),
        lib_id. A reference the sheet does not have, or a selector that selects nothing, refuses the call
        (not_found, selector_matched_nothing). A symbol may be picked by one move only.

        move_wires (default true): the wire ends, junctions, labels and no-connect markers that sit
        exactly on a moved symbol's pin move with it by the same offset, so the wiring follows. A wire
        whose other end stays becomes slanted when the move is not along it: the result lists those
        wires under slanted, and every dragged item with its old and new position under followed. A
        mirrored symbol ((mirror x|y), set by add_symbols) is moved like any other: its pins are read with
        rotation and mirror applied, so the wires on them follow; the mirror itself is kept. With
        move_wires false nothing attached moves (and the connectivity comparison below will usually
        refuse the call).

        wire_mode (default "drag", which is the behaviour above; needs move_wires true for the other two):
        "elbow" drags the same wire ends but turns a wire that would be slanted into a right-angle jog: the
        moved end keeps the fixed end's direction to a corner and a new wire runs from the corner to the
        moved pin (listed under elbows: wire, corner, added; a wire that was not horizontal or vertical
        before, or whose two ends both move, stays as in drag and is listed under slanted). "stub" leaves
        every wire, junction and label where it is and draws one new wire from each moved pin's old
        position to its new one, for a pin that had a wire end, junction or label there (listed under
        stubs: reference, pin, from, to, uuid); a stub needs that pin's move to run along x or y, else the
        call is refused as invalid_spec. Both modes go through the same connectivity comparison.

        snap (default true) and grid (default 1.27 mm): the new position of each symbol's origin is
        rounded to the grid; moved lists what was asked and what it became (snapped), and snapped lists
        the uuids that changed by it. The symbol's property texts move by the same offset; instance data
        (references and unit paths, on the root sheet or on a sheet a parent sheet uses) is not touched.

        Returns moved: per symbol, reference, uuid, from, to, asked, snapped and pins (number, name, x, y:
        the pin positions on the sheet after the move, read from the raw symbol and library geometry, so a
        wire can be drawn to them), followed, slanted, connectivity and written.

        Connectivity: before anything is written, kicad-cli's netlist of the project is read from a
        scratch copy before and after the change and compared net by net. A split net, two nets merged, a
        pin left alone on its net, a renamed net or a vanished named net refuses the call with
        connectivity_changed (nothing written; the changes are listed under connectivity). Pass
        allow_connectivity_change true when that is meant. dry_run true computes and returns everything and
        writes nothing.

        Refuses a failed self-check (write_not_verified, the sheet unchanged), with move_wires true and wire_mode
        drag or elbow two moved items at one wire end that move differently (ambiguous_drag), a move that leaves a pin on the body of a wire or
        runs a wire over a pin, no-connect marker, junction, sheet pin or wire end that is not its own (a label met by a
        wire is not counted: KiCad connects it, and the connectivity comparison reports that only when the label changes a net's
        pins or name) (drag_crosses_connection, in every
        wire_mode and with move_wires false; kicad-cli does not connect a pin or a wire end to the middle of a wire, so the netlist
        comparison cannot see it; crossings lists the wire and the point; nothing is written, allow_connectivity_change
        does not lift it) and a project with a missing, unparseable or cyclic
        sheet (sheet_tree_incomplete). root_sch names the project's root sheet when sch_path is a sub-sheet and
        its folder holds several projects.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.

        On a sheet used more than once one symbol is several parts: shared_symbols names each with the references of all of them
        (dry_run too); by_the_sheets_own_data lists references that only the symbol's own data holds. parts_unproven names each
        project around that was not read whole, or says that no project holds a sheet that was placed below another: the write
        goes on. Refused as sheet_uses_unproven, root_sch or not, when such a project reaches the sheet, or the symbol's data
        names it or a path no read project has. A project outside the folders above the sheet is found only through root_sch.
        """
        from boardproof import sheet_editing

        return sheet_editing.move("symbol", sch_path, moves, root_sch, move_wires=move_wires, snap=snap, grid=grid,
                                  allow_connectivity_change=allow_connectivity_change, dry_run=dry_run, wire_mode=wire_mode)

    def move_labels(
        sch_path: str, moves: list[dict], move_wires: bool = True, snap: bool = True, grid: float = 1.27,
        allow_connectivity_change: bool = False, dry_run: bool = False, root_sch: str | None = None,
    ) -> dict:
        """Move net labels, global labels and hierarchical labels on a sheet in one call, absolute or relative.

        moves: a list of objects; each holds selector keys (all must match) and one of `to` [x, y]
        (absolute, mm; the selector must pick exactly one label) or `offset` [dx, dy] (relative, mm), and
        optionally `angle` (0, 90, 180 or 270, the label's text direction) and `justify` (one or more of the words left, right, top, bottom, mirror, such as
        "right bottom", never both left and right or both top and bottom, never empty; written, its words in KiCad order (left or right, then top or bottom, then mirror: "bottom right" is stored as "right bottom"), into the raw (justify ..) of the
        label and read back before the write, a mismatch refuses the call and writes nothing; a move without justify keeps the stored
        justify). An item with `angle` or `justify` and
        neither `to` nor `offset` only turns the label where it is (position unchanged, not snapped; the
        result lists from equal to to). Example call, moves = [{"texts": ["VCC"], "offset": [0, 2.54], "angle": 180,
        "justify": "right bottom"}]; the refusal of a move without to or offset names these keys. Anything else malformed (a wrong type, NaN, a selector key of the
        wrong type) is refused with invalid_spec and nothing is written. Selector keys: texts (exact
        label texts), uuids, pattern (shell pattern on the text), region [x1, y1, x2, y2], kind (label,
        global or hier). A label may be picked by one move only.

        move_wires (default true): wire ends, junctions and no-connect markers that sit exactly on the
        label's old position move with it, as for move_symbols (followed and slanted in the result). snap
        (default true) and grid (default 1.27 mm) round the new position; moved lists what was asked and
        what it became.

        A label moved off its wire changes the net's name: the connectivity comparison (netlist before and
        after on a scratch copy, as in move_symbols) refuses that with connectivity_changed unless
        allow_connectivity_change is true. dry_run true computes and returns everything and writes nothing.
        Returns moved (text, uuid, from, to, asked, snapped), followed, slanted, connectivity and written.

        A label may sit on the middle of a wire (KiCad connects it there). With move_wires true, a drag that runs a wire
        over a pin, no-connect marker, junction, sheet pin or wire end that is not its own is refused (drag_crosses_connection,
        nothing written).

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        from boardproof import sheet_editing

        return sheet_editing.move("label", sch_path, moves, root_sch, move_wires=move_wires, snap=snap, grid=grid,
                                  allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    def move_nets_to_pins(sch_path: str, items: list[dict], dry_run: bool = False, root_sch: str | None = None) -> dict:
        """Move nets to other pins of the same part in one call: the label, its wire stub and the no-connect
        markers move together.

        items: a list of objects {reference, nets}. nets maps each net to its new pin number, for example
        [{"reference": "U1", "nets": {"SDA": "12", "SCL": {"pin": "13", "from_pin": "4"}}}]. A net is named by its label
        text or its netlist name ("SDA" or "/SDA"). from_pin is needed only when the net is on several pins of the part.
        All moves of a call happen at once, so nets can swap pins or rotate among them when every net involved is in the call.

        What moves: the wires joined end to end from the pin and the labels on them, or a label directly on the pin. They
        move as one rigid piece and turn in steps of 90 degrees when the new pin leaves the symbol in another direction.
        A no-connect marker on a new pin moves to a freed pin; a freed pin without one gets a new marker.

        Refused by name, nothing written: a stub that also touches another pin, power symbol, sheet pin, junction, marker,
        bus, directive label or foreign wire (stub_not_free), or would touch one at the new pin (target_place_not_free); a
        new pin with a net this call does not move away (target_pin_not_free), a hidden one (pin_hidden) or one of the type
        no_connect (target_pin_is_no_connect); a net that is not on the part (net_not_on_part, net_not_on_pin), on several
        pins (net_on_several_pins) or without a label (net_has_no_label); a reference carried by several placed symbols,
        such as the placed units of a multi-unit part (reference_shared); a sheet used more than once (sheet_used_more_than_once) or
        whose project root is not found (root_not_found; pass root_sch); a sheet with a rule area (unsupported_item).
        Also refused is what cannot be proven: a pin number the symbol has twice (pin_ambiguous), a symbol on the sheet without
        its library symbol (no_library_symbol), wires or labels that look attached but that are not clearly joined for KiCad, or a label KiCad reads as a bus beside another label (stub_not_joined), instance data that gives the part another reference (reference_unproven) and a
        part kicad-cli's netlist leaves out (pin_not_in_netlist).
        Wires that cross without joining are not refused and not reported. Texts or bodies drawn over each other are not
        refused either: run find_overlaps after.

        Checks before the write: kicad-cli's netlist of the project must be the old one with exactly the asked pins
        exchanged, and its ERC must show no new open pin, dangling wire or label, or marker on a connected pin; otherwise
        write_not_verified and the sheet is unchanged. Other ERC types that grew, such as pin type conflicts at the
        new pin, do not refuse the call: they are counted in erc_grown, so read it.

        Returns moved (would_move for a dry run): reference, net, from_pin, to_pin (number, name, type, at,
        alternate_functions: the alternate pin functions the symbol lists, often empty, and selected_alternate), turned,
        wires, labels; already_there, freed_pins (each with marker added or moved), silenced_other_erc, erc_grown, erc_open_pins_checked
        (false when the project ignores pin_not_connected or its project file does not read, so ERC is no proof for the
        markers; absent when nothing moved),
        connectivity (the net changes) and written. Whether the new pin can do the job is not checked. A net already on its
        pin is listed in already_there; when all are, nothing is written. dry_run true checks everything and writes nothing.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        from boardproof import net_moves

        return net_moves.move_nets_to_pins(sch_path, items, root_sch, dry_run=dry_run)

    def set_text(
        sch_path: str, items: list[dict], allow_connectivity_change: bool = False, dry_run: bool = False,
        root_sch: str | None = None,
    ) -> dict:
        """Change the text of existing net labels, global labels, hierarchical labels and free text objects
        on a sheet in one call. The object keeps its uuid, position, rotation, shape and effects; only the
        text changes.

        items: a list of objects {uuid | kind + old_text [+ point], text}. `text` is the new text (never
        empty). The object is picked by `uuid`, or by `kind` (label, global, hier, text) and `old_text`
        (its current text, exact); `point` [x, y] (mm) tells apart several objects of the same kind and
        text. More than one match is refused (ambiguous, candidates listed with uuid and position), none is
        refused (not_found), and so is an object picked twice, an unknown key or kind, a text that is not a
        string or holds a control character, and a line break, tab, Unicode line separator, DEL or invisible format character (zero-width space, BOM, direction marks) in a label, however the label is picked
        (invalid_spec; empty_text for an empty, blank or invisible text: only whitespace, format characters
        such as U+200B or blank glyphs; invalid_spec for a text over 1000 characters). Free text may hold several lines; a label is one
        line. Leading or trailing whitespace in a label is written and listed as a label_whitespace warning.

        Renaming a net label (local, global or hierarchical) changes connectivity: kicad-cli's netlist of
        the project is read before and after on scratch copies and compared, and every renamed label is
        also listed as label_renamed. The call is refused with connectivity_changed (nothing written, the
        changes listed) unless allow_connectivity_change is true. A change of free text only never changes
        connectivity, so no netlist is read for it. A text set to what it already is is listed as unchanged.

        A renamed hierarchical label leaves the sheet pin of the parent sheet's sheet symbol alone. When
        the project has a parent that uses this file and its pin still carries the old name, the result
        lists a warnings entry pin_name_mismatch (parent_sheet, sheet_name, pin, label): rename the pin
        with remove_sheet_pins and add_sheet_pins, or ERC reports the two as unmatched. A parent without a pin of
        the old name, or with a pin of the new name, gives no warning.

        Returns changed (uuid, kind, from, to, at), count, unchanged, connectivity (when a label was
        renamed), warnings and written. dry_run true computes and returns everything (would_change) and
        writes nothing. Every other node of the sheet is checked against the original, and the written file
        is reloaded and compared before it replaces the original. Refuses a failed self-check
        (write_not_verified, the sheet unchanged). root_sch names the project's root sheet when sch_path is a
        sub-sheet and its folder holds several projects.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        from boardproof import sheet_editing

        return sheet_editing.set_text(sch_path, items, root_sch, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    def set_title_block(sch_path: str, items: list[dict], dry_run: bool = False, root_sch: str | None = None) -> dict:
        """Set the title block of one or several sheets of a schematic project in one call: title, date,
        revision, company and the comments 1 to 9, with line breaks in any of them.

        items: a list of objects {sheet, title, date, rev, company, comments}. sheet is a sheet of the
        project (its path from the root sheet's folder, or an absolute path; left out it is sch_path
        itself); two items may not name one sheet. Every other key is optional and only the keys given
        are changed. A text of null or "" removes the field (KiCad treats an empty field and none as the
        same, and drops an empty one when it saves). comments is {"1": text, ..., "9": text}; KiCad
        cannot load a comment 0 or a comment above 9, so those are refused (invalid_spec).

        Line breaks: write \\n in a text for a line break; the drawing sheet prints a second line. KiCad
        stores it as the two characters backslash and n, which is what is written, so KiCad's own next
        save of the sheet keeps it. CRLF is written as one line break and listed (line_break_normalised);
        a lone CR, any other control character, a text that is not a string and a text longer than 4000
        characters are refused, and so is a whole call with one bad item (nothing written). Leading or
        trailing white space or a line break at the ends is written and listed (title_block_edge_whitespace).
        A title block with a duplicated field, a second title_block or a child this tool does not know is
        refused (title_block_unusual) instead of guessed at; a sheet with no title block gets one.

        Nothing but the title block changes: every other node of each sheet is compared with the original,
        kicad-cli's netlist of the project is read after the change and must show exactly the asked text on
        each edited sheet (a line break comes back as a line break) with the same nets as before, and the
        ERC violation counts of the project must be the same as before, or the call is refused with
        write_not_verified (nothing written). A field holding a text variable (${...}) is refused and nothing is written: one the project does not define, and ${TITLE} inside a
        title block field, because ERC reports unresolved_variable (named in hint); one the project defines, because kicad-cli's netlist
        shows its value instead of the asked text (check netlist_follows_edit).
        Each written file is reloaded and compared before it replaces
        the original; if one sheet fails, the sheets already written are restored. A title block has no
        position, so the 1.27 mm grid does not apply and nothing on the sheet moves.

        Returns sheets (per sheet: changed with field, from, to and action added, changed or removed;
        unchanged fields), count, connectivity (nets before and after), erc (violation counts before and
        after), warnings, note and written. dry_run true computes and returns everything and writes nothing.
        A call that asks for what is already there writes nothing. root_sch names the project's root sheet
        when sch_path is a sub-sheet and its folder holds several projects. erc.scope is project, or
        sheet_alone when no project root reaches the sheet (standalone_sheet): that count is the sheet
        alone, not the project's ERC; pass root_sch for the project's.

        A net named by a text variable such as ${TITLE} (in a label or a power symbol) follows the title block. An edit that
        would move pins to another net that way is refused (check netlist_unchanged). Where parts share a reference and the
        effect on their pins cannot be shown, the refusal is connectivity_unverifiable.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        from boardproof import title_block

        return title_block.set_title_block(sch_path, items, root_sch, dry_run=dry_run)

    def set_paper(sch_path: str, items: list[dict], dry_run: bool = False, root_sch: str | None = None) -> dict:
        """Set the paper size of one or several sheets of a schematic project in one call, and report which
        objects of each sheet lie outside the new page.

        items: a list of objects {sheet, size, portrait, width, height}. sheet is a sheet of the project (its
        path from the root sheet's folder, or an absolute path; left out it is sch_path itself); two items
        may not name one sheet, and a sheet file used twice in the hierarchy is one file and is changed once.
        size is KiCad's spelling of one of A5 A4 A3 A2 A1 A0, A B C D E, USLetter USLegal USLedger or User
        (anything else, "A6" or "Letter" or "a4" for example, is refused with invalid_spec: KiCad cannot load
        some of them). portrait true turns a named size (A4 is then 210 x 297 mm); it is written as
        (paper "A4" portrait). For User give width and height in mm, from 25.4 to 3048 (KiCad clamps
        anything else silently, so it is refused), as the page really is; portrait is refused with User
        (KiCad reads it as a swap of the two numbers and does not write it back). KiCad rounds a User size
        to a mil (0.0254 mm).

        Result, per sheet: paper_from and paper_to (the raw paper token), page_mm_from and page_mm_to
        (width, height), and fit: the extents of all objects (x1, y1, x2, y2 in mm, origin at the page's
        top left corner), the number of objects, and outside_page: the count, the counts by kind and the
        list (kind, uuid, label, box) of the objects not wholly inside the NEW page, at most 50 listed
        (truncated tells). An object outside the new page is a warning outside_page (never a refusal), so
        dry_run true is the test of a smaller paper: it computes and returns everything and writes nothing.
        An object that cannot be measured at all (a kind or a coordinate this tool cannot read) refuses the
        call with object_not_classified, listing it; so does a sheet whose paper token is not one KiCad reads
        (paper_unusual).

        What the fit measures: a symbol by its origin, its library graphics and its pin ends; a wire or bus
        by its ends; a rectangle, polyline, circle, arc, sheet symbol and text box by their corners;
        junctions, no-connect markers, labels, texts and images by their anchor point only. Not measured
        (listed in not_measured with every result): the extent of any text beyond its anchor (labels, notes,
        Reference and Value fields, pin names), image size, text box rotation and the drawing sheet's
        border margin; a bezier curve counts by its control points, so its box can be slightly too large. An object inside the page by its anchor can still print partly outside.

        Nothing but the paper changes: every other node of each sheet is compared with the original, kicad-cli's
        SVG export of each edited sheet must have the asked page size, its netlist must have the nets it had
        and its ERC violation counts must be the same as before, or the call is refused with write_not_verified
        (nothing written). Each written file is reloaded and compared before it replaces the original; if one
        sheet fails, the sheets already written are restored. A call that asks for the paper already there
        writes nothing. Objects are not moved. root_sch names the project's root sheet when sch_path is a
        sub-sheet and its folder holds several projects. erc.scope is project, or sheet_alone when no project
        root reaches the sheet (standalone_sheet): that count is the sheet alone, not the project's ERC; pass
        root_sch for the project's.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        from boardproof import sheet_paper

        return sheet_paper.set_paper(sch_path, items, root_sch, dry_run=dry_run)

    def add_text(
        sch_path: str, items: list[dict], snap: bool = True, grid: float = 1.27, dry_run: bool = False,
        root_sch: str | None = None,
    ) -> dict:
        """Create free text objects (notes, pin annotations such as "U501.24 VDD") on a sheet in one call.
        A free text is not a label: it names no net and joins nothing, so use it for annotations and never
        add_labels. The new text can be changed later with set_text through the uuid this call returns.

        items: a list of objects {x, y, text [, rotation, size, justify]}. x and y are in mm. `text` is one
        line: a line break, a tab or a Unicode line separator is refused (invalid_spec), an empty, blank or
        invisible text too (empty_text: only whitespace, format characters such as U+200B or blank glyphs),
        and a text over 1000 characters (invalid_spec); leading or trailing whitespace is written and listed as a text_whitespace
        warning. `rotation` is 0 (default) or 90 (KiCad reads 180 and 270 as 0 and 90, so they are refused). `size` is the text height and width in mm
        (default 1.27, from 0.1 to 50). `justify` is words such as "left bottom" (left or right, top or
        bottom, mirror; none by default). Two identical items in one call are refused. One bad item refuses
        the whole call and nothing is written.

        snap (default true) and grid (default 1.27 mm) round the position; each added entry lists asked and
        snapped. With "snap": false the position is written as asked (rounded to 0.0001 mm).

        Checks before anything is written: kicad-cli's netlist of the project, read from a scratch copy
        before and after, must show no change (connectivity_changed otherwise; there is no override), and
        its ERC census of the project must be the same before and after, otherwise the call is refused
        (write_not_verified, the sheet unchanged). A text holding a text variable the project does not define (such as ${FOO}) meets this refusal, because ERC reports
        unresolved_variable (named in hint), and nothing is written; one the project defines (text_variables in the .kicad_pro) is written.
        Every other node of the sheet is checked against the
        original, and the written file is reloaded and compared before it replaces the original. dry_run
        true computes and returns everything (would_add) and writes nothing. Works on a sheet that a parent
        sheet symbol uses (no instance data is touched). root_sch names the project's root sheet when
        sch_path is a sub-sheet and its folder holds several projects.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file it
        would write; close the file in KiCad, then retry.

        Returns added (uuid, text, at, rotation, size, justify, asked, snapped), count, grid, warnings,
        connectivity (nets_before, nets_after, changed, changes) and written.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        from boardproof import add_text as add_text_module

        return add_text_module.add_text(sch_path, items, root_sch, snap=snap, grid=grid, dry_run=dry_run)

    def move_text(
        sch_path: str, moves: list[dict], snap: bool = True, grid: float = 1.27, dry_run: bool = False,
        root_sch: str | None = None,
    ) -> dict:
        """Move or turn free texts (notes made by add_text) and text boxes of a sheet in one call, absolute or
        relative. Net labels are not texts: use move_labels for them.

        moves: a list of objects; each holds selector keys (all must match) and one of `to` [x, y] (absolute,
        mm; the selector must pick exactly one object) or `offset` [dx, dy] (relative, mm), and optionally
        `rotation`. An item with `rotation` and neither `to` nor `offset` only turns the object where it is
        (position unchanged, not snapped). Selector keys: texts (exact texts), uuids, pattern (shell pattern on
        the text), region [x1, y1, x2, y2] (the object's anchor, the `(at)` point, lies inside it; for a text box
        the anchor too, not the whole frame), kind (text or text_box). One call can bring every note that lies
        below the page back onto it: {"region": [0, 215, 420, 300], "offset": [0, -150]}. An object may be picked
        by one move only. A selector that picks nothing, or a listed text or uuid that does not exist on the
        sheet, refuses the whole call (selector_matched_nothing, not_found; nothing written); anything else
        malformed is refused with invalid_spec.

        rotation: a free text keeps 0 and 90 (KiCad reads 180 as 0 and 270 as 90, so those are refused for a
        text); a text box keeps 0, 90, 180 and 270. A text box moves as a whole (its size is not changed).
        snap (default true) and grid (default 1.27 mm) round the new position; each moved entry lists asked and
        snapped.

        Free text joins nothing, and the call proves it: kicad-cli's netlist of the project is read from a scratch
        copy before and after and must be unchanged (connectivity_changed otherwise; there is no override), and
        its ERC census must be the same too (write_not_verified, check erc_unchanged). Every other node of the
        sheet is checked against the original, and the written file is reloaded and compared before it replaces
        the original. dry_run true computes and returns everything (would_move) and writes nothing. Works on a
        sheet that a parent sheet symbol uses. root_sch names the project's root sheet when sch_path is a
        sub-sheet and its folder holds several projects.

        Out-of-page note: outside_page_after lists the moved objects that still lie outside the sheet's paper
        (kind, uuid, label, box in mm, origin at the page's top left corner), page_mm is the page. A text is
        measured by its anchor only (not the extent of its words), a text box by its corners; text box rotation
        is not measured. It is information, never a refusal.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file it would
        write; close the file in KiCad, then retry.

        Returns moved (uuid, kind, text, from, to, rotation_from, rotation, asked, snapped), count, grid,
        snapped, page_mm, outside_page_after, connectivity (nets_before, nets_after, changed, changes) and written.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        from boardproof import text_edit

        return text_edit.move_text(sch_path, moves, root_sch, snap=snap, grid=grid, dry_run=dry_run)

    def delete_text(sch_path: str, selectors: list[dict], dry_run: bool = False, root_sch: str | None = None) -> dict:
        """Delete free texts (notes made by add_text) and text boxes from a sheet in one call. Net labels are
        not texts: use delete_labels for them.

        Selectors (`selectors`, a list of objects; the keys of one object must all match, the objects are
        joined): texts (exact texts), uuids, pattern (shell pattern on the text), region [x1, y1, x2, y2] (the
        object's anchor, the `(at)` point, lies inside it), kind (text or text_box). A selector that selects
        nothing, or a listed text or uuid that does not exist on the sheet, refuses the whole call
        (selector_matched_nothing, not_found; nothing written). dry_run true returns what would be removed
        (would_delete) and writes nothing; look at it first, a delete cannot be undone by this tool.

        Free text joins nothing, and the call proves it: kicad-cli's netlist of the project is read from a scratch
        copy before and after and must be unchanged (connectivity_changed otherwise; there is no override), and
        its ERC census must be the same too (write_not_verified, check erc_unchanged). Every other node of the
        sheet is checked against the original, and the written file is reloaded and compared before it replaces
        the original. root_sch names the project's root sheet when sch_path is a sub-sheet and its folder holds
        several projects.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file it would
        write; close the file in KiCad, then retry.

        A deleted text that is a member of a group is dropped from the group's members (KiCad drops it silently on its next
        save); a group left with no member is removed, as KiCad does. Both are listed: group_members_removed, groups_removed.

        Returns deleted (uuid, kind, text, at, rotation), count, connectivity (nets_before, nets_after, changed,
        changes) and written.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        from boardproof import text_edit

        return text_edit.delete_text(sch_path, selectors, root_sch, dry_run=dry_run)

    def replicate_group(
        sch_path: str, region: dict, copies: int, pitch: dict, numbered_labels: str | list[str] = "auto",
        grid: float = 1.27, dry_run: bool = False, root_sch: str | None = None,
    ) -> dict:
        """Copy a group of symbols with their wires and labels `copies` times at a grid pitch, counting
        references and numbered labels up (a relay with two resistors, ten branches on a pitch of 17.78 mm:
        copies 9, pitch {dx: 17.78, dy: 0}). One call replaces drawing every branch by hand.

        region {x1, y1, x2, y2} (mm): the group is everything that lies wholly inside this closed rectangle:
        symbols, wires, junctions, no-connect markers, local and global labels and free text. An object that
        crosses the boundary (a wire or a symbol with pins on both sides) is refused as crosses_region, never
        copied in half; a bus, bus entry, hierarchical label, sheet symbol or graphic inside the region is
        refused as unsupported_in_region; a part with only some of its units inside is refused (partial_part).
        The original stays as branch 1: `copies` is the number of NEW copies (1 to 100), copy i is moved by
        i x pitch {dx, dy}. The pitch must be a multiple of `grid` (default 1.27 mm), else off_grid.

        References: each source reference gets the next free number of its prefix, counted up from the highest
        used anywhere in the sheet tree (R1 and R2 in the group, R7 elsewhere: copy 1 gets R8 and R9); a multi-unit
        part keeps one reference; power symbols get the next #PWR number. The Reference property and the
        instance data are set together; on a sheet that a parent uses, each use path of the tree gets its own
        new reference (the instance data of a symbol that is not proven at every use refuses the call:
        unproven_instance_data). An unannotated reference (R?) is refused (unannotated_reference).

        Labels: numbered_labels is "auto" (default: every LOCAL label whose text ends in digits), or a list of exact
        label texts of the group (any scope, each must end in digits), or [] for none. A numbered text counts up
        from its own number: OUT1 becomes OUT2, OUT3, ... (leading zeros kept: S01 becomes S02). A label that is not
        numbered keeps its text, so its copies join that net (a global VBUS, a GND symbol, but also a local label
        without trailing digits such as SIG: the result lists each such local label under warnings, code label_shared).
        That is how copies share a rail. Auto numbering refuses a group that holds sequential labels such as IN1 and
        IN2 (label_exists: the count of IN1 runs into IN2); pass numbered_labels naming only the texts that no other
        sequential label follows (here ["IN2"]; IN1 then stays shared and is listed under warnings), or [] for none.
        If a counted text already exists on the sheet (any label kind), or as a global name anywhere in the tree,
        the call is refused as label_exists, because it would join two nets.

        Refused before anything is written: a copy that would touch an existing object outside the group or
        another copy (overlaps_existing, listed; the test uses symbol anchors and pin points, wire ends and label
        points, not symbol graphics, so the region should enclose the symbol bodies) and a copy outside the page
        (outside_page). Every new object gets a new uuid.

        Checks: every node of the sheet that is not new is compared with the original, then kicad-cli's netlist of
        the project must equal the netlist before plus exactly the copies: the new components (value and every
        field of their source), the new nets (a net that already exists, such as a shared global label or ground,
        gains the copy's pins) and nothing else (no old net split, merged or renamed). A difference refuses the
        call (error code write_not_verified, check netlist_follows_plan), nothing is written, and no parameter overrides it. A
        copy whose label joins a net through a hierarchical label of the same text cannot be proven and is
        refused the same way. The written file is reloaded and compared before it replaces the original.
        dry_run true runs every check and returns would_create (per copy: offset, references, labels) and writes
        nothing. root_sch names the project's root sheet when sch_path is a sub-sheet and its folder holds
        several projects.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file it would
        write; close the file in KiCad, then retry.

        Returns created (copies [{copy, offset, references {old: new}, labels {old: new}}], objects, count),
        group, pitch, grid, numbered_labels, sheet_uses, netlist (checked, nets_before, nets_after, new_nets,
        joined_existing_nets, new_components), connectivity and written.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.

        Led by order_field_warning and order_field_disagreements (reference, group, fields, settle) when fields of one part it wrote name different parts; nothing else is changed.
        """
        from boardproof import field_check, sheet_replicate

        held = {uuid for _, uuid, _ in field_check.parts_of_project(sch_path, root_sch)[0]}
        result = sheet_replicate.replicate_group(
            sch_path, region, copies, pitch, numbered_labels, root_sch, grid=grid, dry_run=dry_run)
        if dry_run or not result.get("ok"):
            return result
        new = {uuid: {} for _, uuid, _ in field_check.parts_of_project(sch_path, root_sch)[0] if uuid not in held}
        return field_check.notice_after_write(result, sch_path, root_sch, new)

    @_read_only
    def propose_move_region(
        sch_path: str, offset: dict, region: dict | None = None, references: list[str] | None = None, uuids: list[str] | None = None,
        edge_wires: str = "elbow", grid: float = 1.27, root_sch: str | None = None,
    ) -> dict:
        """Propose moving a block of a sheet as one rigid unit: symbols with their wires, buses, junctions, labels, no-connect
        markers, texts, images and drawn shapes all get the same offset. It is the dry run: every check runs, nothing is
        written, and the revision_token it returns is what confirm_move_region applies. To move single parts use move_symbols.

        offset {dx, dy} in mm (x right, y down) must be a multiple of grid (default 1.27), else off_grid. Choose the block by
        exactly one of:
        - region {x1, y1, x2, y2} (mm): everything wholly inside the rectangle; a symbol counts with its body and pins, a
          label, text or image with its anchor. A symbol, sheet symbol or bus entry partly inside and a bus with one end inside
          are refused (crosses_region). A bus that crosses it with both ends outside stays and is listed in left_in_place, and
          so is a drawn shape or text box partly inside, such as a frame around several blocks.
        - references and/or uuids: these items. A group of wires, junctions, labels and markers joined to them and to nothing
          else comes along whole (a pin, sheet pin, bus or a bus entry that is not named stops it), and so do single junctions, labels
          and markers joined to a named item (came_along). Name power symbols too, by their reference (#PWR05).

        edge_wires says what happens to a wire with one end in the block and one outside; the outside end always stays.
        "elbow" (default) keeps a horizontal or vertical wire right-angled with a jog between its ends, where it touches nothing;
        "drag" stretches it straight, slanted if need be; "refuse" refuses the call (crosses_region). A wire with both ends
        outside stays; if the block is joined to its middle the call is refused, so take such a rail whole or not at all.

        Refused, with no override: a connection between the block and what stays would part (would_disconnect) or a new contact
        would arise, also with the same net (would_connect); no free path for an edge wire (no_clear_path); a new overlap with a
        symbol, sheet symbol, text box, label or text that stays (lands_on_items; text sizes are estimated); an item further
        off the page or its frame (outside_page); a block item or edge wire that
        meets the bounding box of a rule area before or after the move (rule_area); a sheet symbol (move it with
        move_sheet_symbols), table or unknown item in the block (unsupported_item);
        an item that cannot be read or has no uuid (unreadable_item, page_unreadable). kicad-cli's netlist of the project must then be equal
        before and after (connectivity_changed) and no ERC count may grow (erc_grew). Parts that share a
        reference, or have none yet (R?), are told apart on scratch copies for this; where that cannot be proven, the call is
        refused (connectivity_unverifiable).
        Not checked: wires that cross without joining, landing on images, tables, drawn shapes and the texts of directive labels, and
        what an image or a directive label draws beside its anchor: an image and a directive label count by their anchor alone, also at the page
        edge. A drawn shape counts by its box. Small overlaps may be missed: a line counts when more than 0.5 mm of it lies deeper
        than 0.25 mm inside an item, a box when it overlaps by more than 0.5 mm in both directions (0.1 mm between a
        shape, text box or symbol and a symbol, sheet symbol or text box).

        Returns moved (count per kind), symbols (reference, at, to), edge_wires (was, now: the path from the moved to the
        fixed end, added), came_along, left_in_place, warnings (edge_wire_over_text), each at most 50 with came_along_count, left_in_place_count and
        warnings_count, connectivity and revision_token. standalone_sheet
        true means that no project root was found and the sheet was checked alone: pass root_sch.
        """
        from boardproof import sheet_block_move

        return sheet_block_move.propose_move_region(sch_path, offset, region, references, uuids, edge_wires, grid, root_sch)

    def confirm_move_region(sch_path: str, revision_token: str) -> dict:
        """Apply a move from propose_move_region: the same sch_path and its revision_token. Refused when a file of the project
        changed since the proposal (drift_detected; propose again) or the token is unknown, used or older than an hour (invalid_token).
        Every check of the proposal runs again; then the sheet is saved and compared with the intended edit before it replaces
        the original. An item outside the block that changed, or a block item that is not its old self plus the offset, refuses the call
        (write_not_verified) and the sheet stays as it was. Returns the fields of the proposal and written.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        from boardproof import sheet_block_move

        return sheet_block_move.confirm_move_region(sch_path, revision_token)

    def set_property_positions(
        sch_path: str, items: list[dict] | None = None, dry_run: bool = False, root_sch: str | None = None, detail: bool = False,
        arrange: dict | None = None,
    ) -> dict:
        """Set the position, angle, justification and size of the property texts (Reference, Value, Footprint,
        Datasheet, any other field) of placed symbols in one call, for example to move texts off bodies
        and pins.

        items: a list of objects; each holds symbol selector keys (references, uuids, pattern, region
        [x1, y1, x2, y2], lib_id; all must match) and `properties`: {property name: change}. A change is an
        object with `offset` [dx, dy] (mm from the symbol's origin; works for any number of symbols, so one
        item can place the Reference of every R*) or `at` [x, y] (absolute, exactly one symbol), and
        optionally `angle` (0, 90, 180 or 270, as KiCad stores it for the text) and `justify` (words from
        left, right, top, bottom, mirror, for example "left bottom"; "" removes it; "center" for an axis leaves that axis without a word,
        which is how KiCad stores a centred text, so "center top" stores "top", "left center" stores "left" and "center" alone removes it,
        and "center" is not accepted for an axis that another word already names), `as_drawn` (true or false, needs `justify`; true reads the
        left, right, top and bottom words as the sides you see on the sheet and stores the words KiCad needs to draw them there,
        which is the opposite word on each axis where the note below says KiCad swaps that axis; it is measured only for a text drawn upright, which is stored
        angle 0 on a symbol turned 0 or 180 degrees and 90 on one turned 90 or 270, so for a justify with a left, right, top or bottom word any other stored angle after the change is refused
        with invalid_spec and nothing is written; leave `angle` out to keep each text's own angle when the symbols differ) and `size` (the height and width of the text in mm, 0.1 to 50). "left" in a stored justify is the
        text starting at the anchor and running right, but KiCad draws the stored words of a symbol swapped on some
        turns: the stored words are drawn swapped (left runs left, right runs right) on a symbol turned 90 or 180 degrees, with or without
        mirror_items axis x, and on a symbol turned 0 or 270 degrees with axis y; every other turn and mirror draws left and right as
        stored. The stored top and bottom words are drawn swapped on a symbol turned 90 or 180 degrees, with or without mirror_items axis y,
        and on a symbol turned 0 or 270 degrees with axis x; every other turn and mirror draws that axis as stored
        (measured with kicad-cli sch export svg; the tests are tests/test_label_justify.py and tests/test_property_justify_options.py), so choose the stored word
        for the side you see, or give `as_drawn` true and name the side you see. A property the symbol
        does not have is refused (property_not_found).

        arrange (instead of items; giving both is refused): arranges the Reference and Value of many symbols by a
        rule in one call, so their texts no longer overlap. {selector: {references | uuids | pattern | region |
        lib_id}, gap: mm}; leave selector out for every placed symbol of the sheet; gap (default 1.27) is the
        distance from the symbol's box (its raw library geometry placed by the symbol's own position, rotation and
        mirror, so a rotated or mirrored symbol is judged as drawn). A symbol taller than wide is vertical: the
        Reference goes to the left of it, right-justified, the Value to the right, left-justified, both at its
        vertical centre. Any other symbol is horizontal: the Reference above it, bottom-justified, the Value below
        it, top-justified, both at its horizontal centre. "Left", "above" and the like are as drawn on the sheet: KiCad
        takes a field's stored angle relative to a symbol turned 90 or 270 degrees and draws the text of a symbol turned 90 or 180
        degrees or mirrored with the justify words swapped (measured with kicad-cli svg over every turn and mirror), so the stored angle
        is 90 on a symbol turned 90 or 270 degrees (0 otherwise) and the stored justify words may be the opposite ones; the texts are
        drawn upright. Power symbols are left
        alone. A hidden text and a locked text are never moved (KiCad 10.0.7 has no lock on a symbol; the lock of a
        text is its `(do_not_autoplace)` flag): each is listed in `skipped` with its reason (hidden, locked,
        no_property, no_geometry). A text already in place is not touched; a call that
        changes nothing writes nothing. The result has the usual count, symbols, changed_references and updated
        entries (each with `was` and `orientation`), plus text_text_overlaps {before, after, involving_selection,
        listed}: the text_text overlaps of the whole sheet before and after, by the estimated text boxes of
        find_overlaps (the width of the drawn text, estimated from a per-character table measured with kicad-cli, within 0.3 mm or 3 percent on the measured strings; see find_overlaps text_text) placed where KiCad draws a
        symbol's texts, and which of them still involve a selected symbol's text (for example a neighbouring part closer than
        the text is wide; move that part or use items). find_overlaps places its text boxes the same way (issue 223), so
        its text_text count for the sheet agrees with these figures. A multi-unit symbol is arranged per unit node
        (which copy KiCad draws is not measured).

        Returns a short result by default: count (property texts changed), symbols, changed_references (every
        reference, sorted), and updated, the first 20 entries of {reference, uuid, property, at, angle,
        justify, and size when asked}, where justify is the stored word, which under `as_drawn` can differ from the asked word, with truncated true when more were changed. detail true lists every entry and adds the
        symbol's at and its pins (number, name, x, y), so the texts can be put clear of them (one entry
        is about 300 bytes with detail, so a broad selector like every R* is large only on request). The
        flag fields_autoplaced is removed from each edited symbol, because its texts are no longer where
        KiCad's auto-placement put them. No net can change, so no netlist comparison is made; the staged check (nothing but the
        selected symbols differs) and the reload check of the write apply. dry_run true returns what would
        be set and writes nothing.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.

        On a sheet used more than once one symbol is several parts: shared_symbols names each with the references of all of them
        (dry_run too); by_the_sheets_own_data lists references that only the symbol's own data holds. parts_unproven names each
        project around that was not read whole, or says that no project holds a sheet that was placed below another: the write
        goes on. Refused as sheet_uses_unproven, root_sch or not, when such a project reaches the sheet, or the symbol's data
        names it or a path no read project has. A project outside the folders above the sheet is found only through root_sch.
        """
        from boardproof import sheet_editing

        return sheet_editing.set_property_positions(sch_path, items, root_sch, dry_run=dry_run, detail=detail, arrange=arrange)

    def rotate_items(
        sch_path: str, items: list[dict], move_wires: bool = True, property_texts: str = "follow", grid: float = 1.27,
        allow_connectivity_change: bool = False, dry_run: bool = False, root_sch: str | None = None,
    ) -> dict:
        """Rotate placed symbols of a sheet in place, in one call, with the wires and labels on their pins.

        items: a list of objects, each holding symbol selector keys (references, uuids, pattern, region
        [x1, y1, x2, y2], lib_id; all must match; every unit of a reference is picked) and exactly one of
        `by` (90, 180 or 270: degrees counter-clockwise as seen on the screen, so a pin at the top of the
        part goes to its left for 90) or `to` (the stored angle 0, 90, 180 or 270, which add_symbols calls
        rotation; the mirror stays). A symbol may be picked once per call; `to` equal to the present angle
        changes nothing (listed under unchanged).

        The symbol keeps its origin, uuid, reference, unit and instance data; only the stored angle (and,
        for a mirrored symbol, the form of the mirror) changes, computed with the pin geometry measured
        against kicad-cli and checked after the change: the pins of the edited sheet must sit where the old
        pin offsets, turned on the sheet, put them, else the call is refused (write_not_verified, the sheet
        unchanged). A symbol placed at an angle that is not a multiple of 90, or whose library symbol is not in the
        sheet file, is refused (unusual_orientation, no_symbol_geometry).

        move_wires (default true): wire ends, junctions, labels and no-connect markers that sit exactly on
        a pin follow that pin to its new place (every pin has its own offset); wires that end up neither
        horizontal nor vertical are listed under slanted, every dragged item under followed, and anything
        left hanging under dangling_created. With move_wires false nothing attached moves. With move_wires true, two pins at one
        point that move to different places are refused (ambiguous_drag). property_texts (default
        "follow"): the property texts (Reference, Value, ...) keep their offset from the origin turned with
        the symbol; their own angle and justification are not changed (set_property_positions adjusts them);
        "keep" leaves them where they are. KiCad's own rotate command was not run to compare.

        Grid: the origin does not move, so nothing is rounded; the pins whose new position is off the grid
        (default 1.27 mm) are listed under off_grid_pins.

        Connectivity: before anything is written, kicad-cli's netlist of the project is read from a scratch
        copy before and after and compared net by net; a pin that lands on the end of another wire, on
        another pin or on a label, or a wire left behind, refuses the call with connectivity_changed (nothing
        written; the changes are listed) unless allow_connectivity_change is true. A pin that lands in the
        middle of a foreign wire is neither connected by KiCad nor refused. A drag that would lay a wire over
        a pin, label, marker, junction or wire end that is not its own, such as a 180 degree turn of a
        two-pin part wired on both sides, is refused as drag_crosses_connection (no override; use move_wires
        false). dry_run true computes and returns everything (would_rotate) and
        writes nothing. Instance data is not touched. Refuses with file_open_in_kicad, naming the lock file,
        while KiCad holds a lock file for a file it would write; close the file in KiCad, then retry.
        root_sch names the project's root sheet when sch_path is a sub-sheet.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Returns rotated (per symbol: reference, uuid, unit, at, before and after {rotation, mirror}, changed,
        pins with was and now, property_texts with was and now, off_grid_pins), unchanged, followed, slanted,
        dangling_created, grid, connectivity and written.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.

        On a sheet used more than once one symbol is several parts: shared_symbols names each with the references of all of them
        (dry_run too); by_the_sheets_own_data lists references that only the symbol's own data holds. parts_unproven names each
        project around that was not read whole, or says that no project holds a sheet that was placed below another: the write
        goes on. Refused as sheet_uses_unproven, root_sch or not, when such a project reaches the sheet, or the symbol's data
        names it or a path no read project has. A project outside the folders above the sheet is found only through root_sch.
        """
        from boardproof import sheet_orient

        return sheet_orient.rotate(sch_path, items, root_sch, move_wires=move_wires, property_texts=property_texts, grid=grid,
                                   allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    def mirror_items(
        sch_path: str, items: list[dict], move_wires: bool = True, property_texts: str = "follow", grid: float = 1.27,
        allow_connectivity_change: bool = False, dry_run: bool = False, root_sch: str | None = None,
    ) -> dict:
        """Mirror placed symbols of a sheet in place, in one call, with the wires and labels on their pins.

        items: a list of objects, each holding symbol selector keys (references, uuids, pattern, region,
        lib_id; as for rotate_items) and `axis`: "x" swaps top and bottom (the stored (mirror x)), "y" swaps
        left and right (the stored (mirror y)). Mirroring toggles: mirroring a mirrored symbol about the
        same axis undoes it. A mirror and a turn of 180 degrees can be stored two ways; the tool keeps the
        mirror form the symbol already has (a symbol without one gets the axis asked for).

        Everything else is as for rotate_items: the origin, uuid, reference and instance data stay; the
        pins are checked after the change (write_not_verified, the sheet unchanged); move_wires, the
        followed, slanted and dangling_created lists, property_texts (the offsets of the texts are mirrored
        with the symbol, their justification is not flipped), grid and off_grid_pins; the netlist
        comparison (connectivity_changed unless allow_connectivity_change; a pin landing mid-wire is neither
        connected nor refused); a drag that would lay a wire over a pin, label, marker, junction or wire end
        that is not its own, such as a two-pin part wired on both sides and mirrored along its own length,
        is refused as drag_crosses_connection (no override; use move_wires false); dry_run
        (would_mirror); root_sch.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file it
        would write; close the file in KiCad, then retry.

        Returns mirrored (per symbol: reference, uuid, unit, at, before and after {rotation, mirror}, axis,
        pins, property_texts, off_grid_pins), followed, slanted, dangling_created, grid, connectivity and written.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.

        On a sheet used more than once one symbol is several parts: shared_symbols names each with the references of all of them
        (dry_run too); by_the_sheets_own_data lists references that only the symbol's own data holds. parts_unproven names each
        project around that was not read whole, or says that no project holds a sheet that was placed below another: the write
        goes on. Refused as sheet_uses_unproven, root_sch or not, when such a project reaches the sheet, or the symbol's data
        names it or a path no read project has. A project outside the folders above the sheet is found only through root_sch.
        """
        from boardproof import sheet_orient

        return sheet_orient.mirror(sch_path, items, root_sch, move_wires=move_wires, property_texts=property_texts, grid=grid,
                                   allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    def replace_symbols(
        sch_path: str, replacements: list[dict], allow_connectivity_change: bool = False,
        dry_run: bool = False, root_sch: str | None = None, detail: bool = False,
    ) -> dict:
        """Replace placed symbols by another library symbol in one call, for example a placeholder by the
        final part, keeping what the sheet already has: the uuid, the reference, the position, the
        rotation, the mirror, the unit, the property texts and the instance data stay as they are (its Reference text and its hidden state stay as they are too; a replacement places no new symbol, so the hiding of # References that add_symbols does (issue 202) does not apply here).

        replacements: a list of objects {reference | uuid, lib_id, pin_map, library_fields}. reference (exact, one placed
        symbol; use uuid when several share a reference such as "R?") or uuid picks the symbol; lib_id is
        the new Library:Symbol, read from the project's symbol library table or KiCad's own folder (or
        reused when the sheet already embeds it); one that extends another is embedded flattened as KiCad does it, or refused, as in add_symbols; an older sheet gets the copy adapted or refused as there (symbol_needs_newer_sheet, private_fields_left_out). The symbol's own lib_id is refused (same_lib_id: refresh_lib_symbols brings the
        sheet's copy up to date), except for a symbol with a lib_name, which then uses the plain library symbol instead of its own copy; pin_map is optional: {old pin number: new pin number}
        for pins whose numbers differ. Without a pin_map pins are paired by pin number (by pin name for a
        pin that has no number).

        Stacked pins (issue 621): to swap a symbol that draws several pins on one point (an 8-pin FET with 1 to 3 = S,
        4 = G, 5 to 8 = D) for one with fewer pins (1 = G, 2 = S, 3 = D), name one pin per stack: {"1": "2", "4": "1",
        "5": "3"}. An old pin without a counterpart that lies on the same point and the same net as a paired pin goes where
        that pin goes and is listed in absorbed_old_pins (pin, with, new_pin), unless the new symbol has a pin of its number that no
        old pin goes to, on another point or in another unit: that pin would not get its net from the stack. Naming every pin ({"1": "2", "2": "2",
        ...}) works too: several old pins may name one new pin when the netlist shows them all on one net before the change;
        else, or when the netlist does not list one of them, the call is refused as invalid_pin_map with the pins and their nets;
        when the netlist cannot tell the parts apart, as connectivity_unverifiable. allow_connectivity_change lifts neither.
        A new pin that keeps the number of a joined old pin, is no old pin's counterpart and lies on another point or in another unit is
        listed as pin_not_joined and refuses the call as connectivity_changed: it is not joined with the stack, and open unless something is attached to it.
        Neither map needs allow_connectivity_change when the new symbol draws its pins on the same points, every other old
        pin has a counterpart and no pin is listed as pin_not_joined. The tool compares points and nets, not pin
        names: check that the map pairs pins of the same function.

        library_fields (default false, issue 162): true also takes over every field
        of the new library symbol like KiCad's Change Symbol with fields updated (Footprint, Datasheet,
        Description, LCSC and any custom field, with the library's hidden state; Reference and Value are
        never touched, a field only the old symbol has stays, an empty library text never replaces a filled field; ki_keywords and ki_fp_filters stay in the library symbol, as in
        KiCad (issue 342)); the default keeps the symbol's own field
        texts, so a Footprint you assigned survives. The netlist after the change must carry the adopted
        fields, else the call is refused as a failed write check and the sheet stays unchanged; library_fields_taken in the result lists them per symbol.
        fields_kept lists, with their text, the filled fields that were not taken over and still describe the old part (Value,
        and an order number such as LCSC or MPN that the new library symbol does not have): change them with set_properties. A part with several units placed on the sheet is refused
        (multi_unit_symbol); so is a unit the new symbol does not have (unit_missing).

        The embedded library symbol is rewritten: the new one is added, and the old one is dropped only
        when no other symbol on the sheet still uses it (kept_library_symbols says which stayed).

        Short answer (issue 608): by default each part has pins_count instead of pins, library_fields_taken holds names only,
        pin_map and replaced list the first 20 (with counts), and a connectivity change keeps type, net names and the pins of the
        replaced parts and every pin that left its net, while the other parts' pins that stayed together are counted
        (other_pins_count; an orphaned entry is never cut); of replaced parts after the 20th, fields_kept and unmapped_old_pins
        are not listed either; detail_note says what was cut.
        detail=true gives everything.

        Pads left without a net (issue 516): each entry of replaced has pad_check, one record per sheet use
        (a single one when an instance path of the symbol is stale or unproven), each with uuid, reference, status and footprint (reference and footprint are null where they cannot be
        told). It compares the pins KiCad's netlist has for the reference after the change with the numbered
        copper pads of the library footprint the netlist names. status ok: every pad has a pin.
        pads_without_net: pads_without_pin lists the pads that get no net from the schematic (the new symbol has
        no pin of that number, or the pin is on a unit that is not placed) and pads_losing_net those of them that
        were on a net before the change, with the net. unknown, with reason: the pads were not checked; that means
        not checked, not that the pads are fine. The footprint is read only when it is proven to be the one KiCad reads: the project
        fp-lib-table and, for a nickname it does not declare, KiCad's global table are wholly understood and
        declare the nickname once, with an absolute library folder; there is no fallback to the installed
        libraries, and a path variable that is also a project text variable is not trusted. Also unknown: a
        library path that reads differently through a symbolic link than as KiCad collapses its "..", or
        that depends on whether the project is opened through a link or by its real path (judged by the
        paths given to this call). Also unknown: no footprint assigned, an unannotated or repeated reference, a sheet that no
        project holds. not_applicable: a power symbol or a symbol excluded from the board. warnings repeats
        every pads_without_net and unknown record, also on a connectivity_changed refusal. The board file is
        not read, and a warning never refuses the call.

        Wires are never moved. A wired pin of the old symbol with no counterpart on the new one refuses
        the call as pin_unmapped (nothing written, the pins listed) unless allow_connectivity_change is
        true. A wired pin whose counterpart lies at another point, and a new pin that lands on a wire
        end, label, junction or other pin, refuse it as connectivity_changed with the old and new
        positions in the list. Before anything is written, kicad-cli's netlist of the project is read
        from a scratch copy before and after the change and compared net by net; a split net, two nets
        merged, a pin left alone on its net, a renamed net or a vanished named net refuses it as
        connectivity_changed too; an old pin without a counterpart is shown there as "Q1.3 (old symbol)". Pass allow_connectivity_change true only when that is meant. dry_run
        true computes and returns the same answer and writes nothing.

        Returns replaced: per symbol, reference, uuid, old_lib_id, lib_id, library_symbol (added or
        reused), at, rotation, mirror, unit, pin_map (old and new pin, was and now positions, wired,
        moved), absorbed_old_pins, unmapped_old_pins, library_fields_taken, fields_kept and pins (the new pins: number, name, type, x, y, read from the raw
        symbol and library geometry, so a wire can be drawn to them), plus dropped_library_symbols,
        kept_library_symbols, warnings, connectivity and written. With dry_run the list is called would_replace.

        Refuses a failed self-check (write_not_verified, the sheet unchanged) and a project with a
        missing, unparseable or cyclic sheet (sheet_tree_incomplete). root_sch names the project's root
        sheet when sch_path is a sub-sheet and its folder holds several projects.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry, except for a pin_map that sends several old pins to one new pin).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.

        On a sheet used more than once one symbol is several parts: shared_symbols names each with the references of all of them
        (dry_run too); by_the_sheets_own_data lists references that only the symbol's own data holds. parts_unproven names each
        project around that was not read whole, or says that no project holds a sheet that was placed below another: the write
        goes on. Refused as sheet_uses_unproven, root_sch or not, when such a project reaches the sheet, or the symbol's data
        names it or a path no read project has. A project outside the folders above the sheet is found only through root_sch.

        Led by order_field_warning and order_field_disagreements (reference, group, fields, settle) when fields of one part it wrote name different parts; nothing else is changed.
        """
        from boardproof import field_check, sheet_editing

        result = sheet_editing.replace_symbols(sch_path, replacements, root_sch, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run,
                                               detail=detail)
        if dry_run or not result.get("ok"):
            return result
        return field_check.notice_after_write(result, sch_path, root_sch, {r.get("reference") or r.get("uuid"): {} for r in replacements})

    def refresh_lib_symbols(
        sch_path: str, lib_ids: list[str] | None = None, allow_connectivity_change: bool = False,
        dry_run: bool = False, root_sch: str | None = None,
    ) -> dict:
        """Bring the library symbols that a sheet embeds up to date with the library, in one call, after a
        project library symbol changed (a revised pin layout, a moved pin, a renamed pin). A sheet keeps its
        own copy of every library symbol it uses (lib_symbols); that copy does not follow the library, add_symbols
        places a symbol of a lib_id the sheet already embeds with the OLD copy, and KiCad's ERC reports a
        lib_symbol_mismatch warning for each placed symbol whose copy differs from the library. This tool replaces
        the embedded copy of each stale symbol by the library's current symbol, the one add_symbols would embed now (the
        text of the library file (form: library, with body styles and empty texts written out where KiCad reads them only in a file as old as the library), or KiCad's current form (form: kicad) where KiCad would not read that text in this sheet as it reads the library; a symbol that extends another is embedded flattened). It changes no other node: placed symbols, their pin lists, wires, labels and instance data keep their bytes.

        lib_ids: a list of Library:Symbol names to refresh, each read from the project's symbol library table or
        KiCad's own folder; omit it for every library symbol the sheet embeds (a symbol whose library cannot be
        read is then listed under skipped and left as it is; an explicit lib_ids entry that cannot be read refuses
        the call). A symbol is stale, and refreshed, when kicad-cli's ERC names a placed symbol of it in a lib_symbol_mismatch finding
        (read on a scratch copy that also holds the project-local libraries), when its pins (number, name, type,
        position, per unit) differ from the library's, or when anything else differs that the sheet draws or connects from
        the copy and ERC does not report (the visibility of pin numbers and names, a pin's length, shape and hidden state,
        text sizes, graphic texts, alternate pin functions) or a library field's text: kicad-cli reads each with its own file's version,
        rewrites both into its current form and they are compared node by node, so an old and a new spelling of the same thing are equal. found_by says which
        (drawing: only this comparison; file_version: the copy has tokens this sheet's file version does not know, as add_symbols once wrote them, so KiCad of that version cannot open the sheet, and the refresh repairs it), differs lists what. Every other symbol is listed under
        unchanged and is not rewritten, so a sheet KiCad wrote itself is left alone; not_drawn_differences lists those where only the
        place or look of a library field or a flag (in_bom, on_board, in_pos_files, exclude_from_sim) differs, which each placed symbol carries itself, or that lack private fields this sheet's file version cannot hold. A copy that could not be
        compared, one this sheet's file version cannot hold as the library means it (add_symbols says what is adapted to an older sheet; private_fields_left_out is given per refreshed symbol), and a placed symbol whose copy the sheet does not embed are listed under
        undecided with the reason, never under unchanged, and are not rewritten. If kicad-cli's ERC cannot run, the other two comparisons decide and the result says erc_mismatch_read false; a refresh that finds something to write then ends in kicad_cli_failed with nothing written, because the ERC comparison is part of the check. Library symbols are read from the project's
        symbol library table, else KiCad's own symbol folder (a global table row is resolved like a project one). Works on one sheet file per
        call; the other sheet files keep their own copies, so call it again for each.

        Refused, nothing written: a placed pin number the new symbol no longer has (pins_removed, listed per placed
        symbol with its reference, uuid, pin, name and whether a wire sits on it; no override: replace that symbol
        with replace_symbols (pin_map) or delete it, or leave that lib_id out), a placed unit the new symbol lacks
        (unit_missing), a lib_id the sheet does not embed (not_found), a named lib_id whose copy placed symbols of another
        lib_id use too (shared_library_symbol; without lib_ids it is undecided). Pins that moved, were renamed or retyped, and
        pins the new symbol adds, are listed per placed symbol (pins_moved, pins_changed, pins_added), as is an alternate pin function chosen
        on it that the new symbol does not offer (alternates_lost); wires are never dragged. A placed symbol with a lib_name uses
        a copy of another name (KiCad keeps one when the symbol on the sheet differs from the copy of its lib_id, which can be an edit made
        on the sheet). lib_ids addresses every placed symbol of the lib_id, so those copies are refreshed too, in place under their own
        name (embedded_as). Without lib_ids they are not touched and listed in lib_name_symbols_left with differs and not_drawn_differs (and found_by file_version, as above).

        Before anything is written, kicad-cli's netlist of the project is read from a scratch copy before and
        after and compared net by net: a wired pin that moved, a new pin that lands on a wire end and a new
        unconnected pin refuse it as connectivity_changed. kicad-cli's ERC census is compared too: more
        violations of any type than before refuse it as erc_changed (fewer is the point: erc lists what dropped,
        and the lib_symbol_mismatch count before and after). Pass allow_connectivity_change true only when that
        is meant. The refreshed copy, as KiCad reads it in this sheet, is compared with the raw symbol as KiCad reads it in the library file; a difference
        refuses it (write_not_verified, the sheet unchanged). The written file is reloaded and compared before it
        replaces the original. dry_run true computes and returns everything (would_refresh) and writes nothing. A
        sheet with nothing to refresh is not written. A library symbol that extends another is
        flattened as KiCad does it (a field it leaves empty takes the parent's text) for the comparison and the check; where that is not supported it is undecided.

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file it would
        write; close the file in KiCad, then retry. root_sch names the project's root sheet when sch_path is a
        sub-sheet and its folder holds several projects. erc.scope is project, or sheet_alone when no project
        root reaches the sheet (standalone_sheet; erc.note says why): that count is the sheet alone, not the
        project's ERC; pass root_sch for the project's.

        Returns refreshed (per library symbol: embedded_as, found_by, differs, form, placed_symbols and per placed symbol the pins moved,
        changed and added), unchanged, undecided, not_drawn_differences, skipped, lib_name_symbols_left, count, erc, connectivity and written.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        from boardproof import lib_refresh

        return lib_refresh.refresh(sch_path, lib_ids, root_sch, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    def set_properties(
        sch_path: str, items: list[dict], allow_connectivity_change: bool = False, dry_run: bool = False,
        root_sch: str | None = None, standalone: bool = False, detail: bool = False,
    ) -> dict:
        """Set, add or remove the properties (fields: LCSC, MPN, Datasheet, Description, Value, Footprint, any
        custom name) of placed symbols in one call, for example to put the LCSC number on every new instance.

        items: a list of objects, each `{reference | uuid, set: {name: value | {value, hidden}}, remove:
        [names]}`; at least one of set and remove. Exactly one of reference (exact text) and uuid picks the
        symbol. The units of a multi-unit part (same reference and lib_id, different unit numbers) are
        edited together, whichever unit's uuid or the reference is given, because KiCad reads the fields of a
        part from one unit's copy only; every touched symbol is listed with its uuid and unit. Several symbols
        that share a reference but are not units of one part are refused with ambiguous_reference, naming
        their uuids, so pick one by uuid. A part with units on more than one sheet of the project is refused
        (part_spans_sheets, naming the other sheets and units): an edit of one sheet cannot keep the units in
        step. References starting with # (power symbols and flags) are not checked: the netlist has no component for them. Units on other sheets are seen only through the project tree, so the sheet must be tied to one
        readable project that holds it: root_sch (the root sheet of the project) or, without it, the one project
        in the folder of the sheet or up to 12 folders above it whose sheet tree holds it. Otherwise (no project
        found, several holding it, a project that does not read whole, a project root sheet without a .kicad_pro
        file, a project more than 12 levels up, a sheet no sheet symbol uses yet) the call is refused with
        root_not_found and writes nothing; a root_sch whose tree does not reach the sheet is refused
        with parent_not_in_tree. With root_sch, a sheet of a further top-level sheet the project file names is reached too;
        a further sheet that cannot be read then refuses the call (sheet_tree_incomplete). A part of a sheet that a further
        top-level sheet uses too has more than one reference: its entry names them all under references. standalone true (not with root_sch) is the explicit way out: the sheet
        is then edited without looking for units on other sheets, and the result says so (part_checked_standalone
        true and a note); it changes nothing when one project holds the sheet. What it costs: KiCad may keep
        reading the copy of the other unit, so the netlist may not follow the edit, and the call is then refused
        (write_not_verified, the sheet unchanged); it risks a refusal, not a silent edit that has no effect. A value is a
        string (numbers are not converted). A property is only a field: one named "dnp" or "in_bom" becomes a netlist field and does not set the real
        flag of the symbol (set_symbol_flags sets in_bom, dnp, on_board and in_pos_files). Setting a property the symbol has changes only its value text
        (and its hidden flag when `hidden` is given); its position, font and place in the symbol stay as they
        are. Setting a property the symbol lacks adds it after the last one, at the symbol's own (at) with
        angle 0, hidden unless `hidden` is false; a shown new field sits on the symbol's origin, so move it
        with set_property_positions. A property set to the value it already has is reported `unchanged`; when
        nothing changes the file is not written.

        Reference hidden (issue 202): `set: {Reference: {hidden: true|false}}` (exactly that object, no value)
        hides or shows the Reference text of the symbol, every unit of a multi-unit part, and leaves the text,
        its position and the instance data alone; the result row has the symbol's own reference as value and
        previous, and `unchanged` when the state already was the asked one. Use it to hide the visible #PWR text
        of power symbols placed before add_symbols and add_labels hid it themselves.

        Not allowed: setting the Reference text (a string or a `value` key is refused, reference_not_settable:
        fix_annotation owns it) and
        removing the Reference, the Value or the uuid (property_not_removable; set a Value instead). Removing
        a property no unit of the symbol has is property_not_found. Removing the Footprint is allowed, and the
        result carries a note: the netlist then holds an empty footprint. Other refusals: not_found (a
        reference or uuid not on this sheet), invalid_spec (including a property name with leading or
        trailing white space). A refusal writes nothing.

        Partial result: an item refused as ambiguous_reference or part_spans_sheets
        is skipped, and the other items are still applied. The result then has status partial (ok stays true),
        skipped_count and skipped: per item its index, selector, code and reason. Skipped items are NOT applied:
        report or repair them. When every item is such a conflict, the call is refused with the first one's code.
        Any other refusal still refuses the whole call, also one of the checks below on the applied items.
        Nothing is partly applied while the project holds an unannotated symbol (reference ending in ?, power
        symbols aside): the call is then refused.

        Where symbols that are not the units of one part share a reference, a reference is unannotated, kicad-cli
        lists other references than the sheets hold, or one pin is on two nets, connectivity is compared on scratch
        copies with unique references (pins of off-board symbols are in no netlist and are not compared). When that cannot be proven (for example a net name with a text variable
        ${...} that may depend on a reference, an unclear instance path), the call is refused with connectivity_unverifiable, also when it
        only edits other symbols: give every part a reference of its own first.
        allow_connectivity_change true writes anyway, and connectivity.changes then holds a not_checked entry.

        Properties only change text, but the Value of a power symbol names its net: the netlist of the project
        is compared before and after on scratch copies, and a changed net is refused with
        connectivity_changed unless allow_connectivity_change is true. A staged check confirms that
        every top-level node the call did not select is unchanged; the instance data (reference, unit, project
        path) of a selected symbol is never touched. The netlist of the edited project (kicad-cli, scratch copy) must carry every field
        asked for, found by the reference of the instance data of each sheet use (the one KiCad uses, which may
        differ from the Reference text): Value as the component value, the other fields by name, a removed
        standard field as empty and a removed custom field as absent (Footprint, Datasheet or Description set to ~ in a sheet file below version 20250318 is KiCad's empty field and matches an empty one); power symbols and off-board symbols are not
        in the netlist and are not compared. Any mismatch, or a reference that is not exactly one component, is a
        refusal (write_not_verified, the sheet unchanged) that names the reference, the field, the asked value and
        the netlist value. The written file is read back and compared (write_not_verified, the sheet unchanged).

        dry_run true computes the same answer (would_update, skipped) and writes nothing. Returns updated: per
        symbol (a multi-unit part: per unit) its reference, uuid, unit and per property name, action (added, changed, unchanged, removed, absent), value,
        previous and hidden; count, connectivity and written. Only the first 20 symbols are listed: updated_count
        (would_update_count) is the full count; a cut list has updated_truncated (would_update_truncated) true,
        updated_by_action (would_update_by_action: how many property rows of all symbols were added, changed, unchanged,
        removed, absent) and a detail_note. Every item is applied, listed or not, except those under skipped.
        detail=true lists every symbol; a call that has written cannot list them (and the previous values) afterwards, so pass it with
        that call or call with dry_run true and detail=true first. skipped, note and refusals are never cut by this
        (connectivity lists at most 50 changes, with count and truncated).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.

        On a sheet used more than once one symbol is several parts: shared_symbols names each with the references of all of them
        (dry_run too); by_the_sheets_own_data lists references that only the symbol's own data holds. parts_unproven names each
        project around that was not read whole, or says that no project holds a sheet that was placed below another: the write
        goes on. Refused as sheet_uses_unproven, root_sch or not, when such a project reaches the sheet, or the symbol's data
        names it or a path no read project has. A project outside the folders above the sheet is found only through root_sch.

        Led by order_field_warning and order_field_disagreements (reference, group, fields, settle) when fields of one part it wrote name different parts; nothing else is changed.
        """
        from boardproof import field_check, sheet_editing

        symbols: list = []
        result = sheet_editing.set_properties(sch_path, items, root_sch, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run,
                                              standalone=standalone, detail=detail, seen=symbols)
        if dry_run or not result.get("ok"):
            return result
        touched = {i.get("reference") or i.get("uuid"): i.get("set") or {} for i in items}
        if not any(field_check._orders(fields) for fields in touched.values()):
            return result
        notice = field_check.notice_of(symbols, touched)
        if result.get("part_checked_standalone"):
            notice["order_field_check_incomplete"] = "only this sheet was read: fields of units on other sheets were not compared"
        return {**notice, **result}

    def set_symbol_flags(
        sch_path: str, items: list[dict], allow_connectivity_change: bool = False, dry_run: bool = False,
        root_sch: str | None = None, standalone: bool = False, detail: bool = False,
    ) -> dict:
        """Set the real flags in_bom, dnp, on_board and in_pos_files of placed symbols in one call, and report the previous values.
        set_properties cannot do this: a field named dnp or in_bom only becomes a netlist field. Use it, for example, for a
        net-tie symbol whose library footprint has exclude_from_bom (KiCad's parity check then reports "exclude from BOM
        differs"): in_bom false.

        items: a list of objects `{reference | uuid, in_bom?, dnp?, on_board?, in_pos_files?}`; exactly one of reference (exact text) and uuid
        picks the symbol, and at least one flag is given as true or false (a string such as "yes" is invalid_spec).
        in_bom false keeps the part out of the BOM, dnp true marks it do-not-populate, on_board false keeps it out of the
        netlist and the board, in_pos_files false keeps it out of the position files. exclude_from_sim is not offered (no kicad-cli netlist field shows it, so the write could not be
        read back; invalid_spec). The flags belong to the whole part: the units of a multi-unit part (same reference and
        lib_id, different unit numbers) are set together, whichever unit's uuid or the reference is given, because KiCad
        reads one unit's copy; every unit is listed with its uuid and unit. Several symbols that share a reference but are not
        units of one part are refused (ambiguous_reference, naming their uuids; pick one by uuid), a part with units on more
        than one sheet of the project is refused (part_spans_sheets), and the sheet must be tied to one readable project
        (root_sch, or the one project within 12 folders above; otherwise root_not_found) unless standalone true (not with
        root_sch) says units on other sheets are not checked (the result then carries part_checked_standalone). Power symbols
        (a Reference starting with #) are refused (power_symbol_flags): they are not in the netlist. A call that would change
        in_bom, dnp or in_pos_files of a symbol that ends off-board is refused (flag_not_verifiable): the netlist then holds no component
        to show it; set those flags while it is on the board. A symbol without the flag's node (an older sheet format) is
        refused (flag_node_missing) when the call would have to add it; a flag that already has the asked value is reported
        `unchanged`, and when nothing changes the file is not written.

        in_pos_files exists from file version 20260101 (KiCad 10) on. In an older sheet every item that asks for it is refused
        (file_version_lacks_flag, with version_found and version_needed), because KiCad 9 does not load a sheet that holds it: upgrade
        the sheet with KiCad 10 (kicad-cli sch upgrade <sheet>, which writes yes for every symbol without it; KiCad 9 cannot open the sheet afterwards), then repeat the call.
        A symbol without it states nothing: previous is null, and true or false adds it. propose_schematic_import takes over only a stated
        value.

        on_board false removes the component and its pins from the netlist, so the nets change: that is refused with
        connectivity_changed unless allow_connectivity_change is true. in_bom, dnp and in_pos_files never change a net. The netlist of the
        edited project (kicad-cli, scratch copy) must show every asked flag, found by the reference of the instance data of
        each sheet use: in_bom false as exclude_from_bom, dnp true as dnp, in_pos_files false as exclude_from_pos_files, on_board false as no component; a mismatch, or a
        reference that is not exactly one component, is refused (write_not_verified, check netlist_follows_flags, the sheet
        unchanged). A staged check confirms that every node the call did not select is unchanged, and the written file is read
        back and compared. Everything else of the symbol (fields, position, pins, instance data) stays as it is.

        dry_run true computes and returns the same answer (would_update) and writes nothing; the real call (dry_run false) writes.
        Returns updated: per symbol (a multi-unit part: per unit) its reference, uuid, unit and per asked flag previous, value and
        action (changed, unchanged); count, connectivity and written. A flag node that is absent reads as KiCad's default
        (in_bom true, on_board true, dnp false; in_pos_files: null).
        By default updated (would_update) lists the first 20 rows with updated_count; a cut list also carries updated_truncated,
        updated_by_action and detail_note; detail=true lists every row (issue 608).

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable (with allow_connectivity_change it goes on,
        and the changes hold a not_checked entry).

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file it would write; close
        the file in KiCad, then retry.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.

        On a sheet used more than once one symbol is several parts: shared_symbols names each with the references of all of them
        (dry_run too); by_the_sheets_own_data lists references that only the symbol's own data holds. parts_unproven names each
        project around that was not read whole, or says that no project holds a sheet that was placed below another: the write
        goes on. Refused as sheet_uses_unproven, root_sch or not, when such a project reaches the sheet, or the symbol's data
        names it or a path no read project has. A project outside the folders above the sheet is found only through root_sch.
        """
        from boardproof import sheet_flags

        return sheet_flags.set_symbol_flags(sch_path, items, root_sch, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run,
                                            standalone=standalone, detail=detail)

    def rename_net(
        sch_path: str, renames: list[dict], merge: bool = False, allow_orphaned_net_rules: bool = False,
        follow_sheet_pins: bool = False, update_net_rules: bool = False,
        dry_run: bool = False, root_sch: str | None = None,
    ) -> dict:
        """Rename nets in one call, with every place that carries the name changed in the same transaction over the
        whole sheet tree: local labels, hierarchical labels (with the sheet pins of the parent sheet symbols, so the two
        sides stay in step), global labels and the Value of power symbols.

        renames: a list of {old, new}. old is the net as kicad-cli's netlist names it: `VCC` (a global label or a power
        symbol), `/SDA` (a local label on the root sheet), `/Sub/SDA` (a local or hierarchical label on the
        sheet named Sub, the chain of sheet names being the path).
        new is the new name WITHOUT a sheet path: the net keeps its scope, so `/Sub/SDA` renamed to `DATA` becomes
        `/Sub/DATA`. A slash, a bus name, an empty or blank name, a control character and the same old twice are
        refused (invalid_spec, bus_name_unsupported). A name the netlist lacks is refused (not_found, nets named
        alike listed), an automatic name such as Net-(R1-Pad1) is refused (net_not_named: nothing carries it), and
        so is a net no label or power symbol carries (no_label_carries_net: it may be named by a pin, for example a
        hidden power pin, which a rename of labels cannot change).

        What changes, by scope. A name without a leading slash: every global label with that text and every power
        symbol whose Value is that text, on every sheet. `/<path>/<text>`: the local labels and hierarchical labels
        with that text on that sheet, and, for a hierarchical label, the sheet pins of that name on every sheet
        symbol that uses the sheet's file. A sheet pin that is only wired to a renamed label keeps its own name
        unless follow_sheet_pins is true and the renamed label is a local one (a global or hierarchical label
        follows no wire), which also renames each wired sheet pin and its matching hierarchical
        label on the child sheet (following raw coordinates and wire segment endpoints, not mid-segment
        T-junctions; refusing reused sheets with sheet_used_more_than_once). KiCad joins a local label
        and a global label of the same text, so a rename
        that would leave them apart is refused as write_not_verified by the netlist comparison. A label text
        with a slash, typed as A/B or stored as A{slash}B, is named /A{slash}B in the netlist and is renamed by that
        name. A sheet file used by more than one sheet symbol cannot have a local name renamed
        for one use only and is refused (sheet_used_more_than_once). Every touched object keeps its uuid, position and
        effects; the libraries and the board are never touched, and the project file is touched only when
        update_net_rules is true and an exact-name net rule must be updated.

        The name must be free: when the new name already exists (a net of the netlist, or a label or power symbol
        of that text in the scope) the call is refused with name_exists, naming the existing net and its pins. merge
        true is the explicit way to join: the two nets become one, which CHANGES CONNECTIVITY, and the result says so
        under connectivity.merged (from, into, pins_joined); without merge connectivity never changes.

        Net classes: the class kicad-cli's netlist states for every net of the project (not only the renamed ones) is
        compared before and after, by renamed name, and a netclass_assignments entry of the project file, which the
        netlist does not show, must be the same under the new name. A lost, gained or changed class refuses the call
        (net_rule_orphaned; net_class_changes lists net, new_name, old_class, new_class, also for a merge of two
        classes) unless allow_orphaned_net_rules is true; then the same list is a warning. A netlist that states no
        class refuses (net_rules_unproven). update_net_rules true proposes a rewrite of exact-name netclass_patterns
        (when the new name has no wildcard or regex special characters) and of dict netclass_assignments entries (not
        those that would put two different values on one name), saved with a JSON reload-and-diff self-check; the same
        comparison judges it. The condition of a custom rule is not judged: a .kicad_dru with one gives the warning
        rules_file_not_checked, named in note with the conditions that name a net or a net class; a mention of the old
        name is also rules_file_mentions_net. A dry run says would_rename and would_update_net_rules. The board keeps its old net
        names until it is updated from the schematic.

        Proof: kicad-cli's netlist of the project is read before and after on scratch copies, and the netlist after
        must equal the netlist before with the nets renamed (with merge: and the asked join), components included;
        any other difference refuses the call (write_not_verified, the sheet unchanged, differences listed). Every
        node of every sheet the call did not select is checked unchanged, no sheet pin and hierarchical label may
        disagree that did not before, and every written file is reloaded and compared before it replaces the
        original; if a write fails, written sheets are restored byte for byte (and a written project file is
        restored through write_layer.save_project)
        and a file that could not be restored is named in restore_failed. dry_run true runs all
        of this and writes nothing (would_rename). sch_path is any sheet of the project; root_sch names the root
        sheet when it cannot be found. Returns renamed (per net: old, new, merge, targets with sheet, kind,
        uuid, from, to), count,
        connectivity, files_changed, warnings, updated_net_rules (when any) and written.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        from boardproof import sheet_rename

        return sheet_rename.rename_net(
            sch_path, renames, root_sch,
            merge=merge, allow_orphaned_net_rules=allow_orphaned_net_rules,
            follow_sheet_pins=follow_sheet_pins, update_net_rules=update_net_rules,
            dry_run=dry_run,
        )

    def rename_ref(
        sch_path: str, renames: list[dict], dry_run: bool = False, root_sch: str | None = None,
        allow_orphaned_net_rules: bool = False,
    ) -> dict:
        """Rename references in one call over the whole sheet tree: every unit of a multi-unit part, on every sheet,
        in the instance data KiCad reads the reference from and in the Reference property text.

        renames: a list of {old, new}; old is the reference as it stands (exact text), new the new one: no white
        space, quote or question mark, no leading # (power symbols and flags are not parts), the same old twice
        refused (invalid_spec). An old that no placed symbol has is refused (not_found). A new reference that
        another part already has is refused (reference_exists, the holder named); a rename never merges two parts.
        Within one call a reference may be given up and taken (R1 to R2 with R2 to R1 swaps them).

        Each unit of the part is renamed where it sits: a symbol's reference is the (reference ..) of its instance
        entry at the path of its sheet use, so a sheet file that is used twice has one reference per use and only
        the use that carries the old reference changes. The Reference property text follows when it equals the old
        reference. Instance data that cannot be shown to be the entry KiCad reads (several entries at the path, a path
        that matches no sheet use, a KiCad 6 symbol_instances table, a symbol without an entry at its use) is refused
        (instance_data_unproven) and nothing is written. Uuids, positions, values and every other field stay.

        Proof: kicad-cli's netlist of the project is read before and after on scratch copies; the nets must hold
        the same pins with the references mapped, the named nets keep their names, and every component must keep
        its value and fields; any other difference refuses the call (write_not_verified, the sheet unchanged).
        Every other node of every sheet is checked unchanged, and each written file is reloaded and compared
        before it replaces the original; if a write fails the files already written are restored byte for byte
        and a file that could not be restored is named in restore_failed. dry_run true runs
        all of this and writes nothing (would_rename). Connectivity never changes.

        Net classes: an automatic net name such as Net-(R1-Pad1) is made from a reference, so it changes here. The
        class kicad-cli's netlist states for every net is compared before and after (the net followed by its pins), and
        a netclass_assignments entry of the project file, which the netlist does not show, must be the same under the
        new name. A difference refuses (net_rule_orphaned; net_class_changes lists net, new_name, old_class,
        new_class) unless allow_orphaned_net_rules is true; then the same list is a warning. A netlist that states no
        class refuses (net_rules_unproven), a project file that cannot be read too (project_file_unreadable). The
        condition of a custom rule is not judged: a .kicad_dru with one gives the warning rules_file_not_checked,
        named in note. The project file is not written. The board keeps its old
        references until it is updated from the schematic. Returns renamed (per reference: old, new, units with
        sheet, uuid, unit, lib_id, sheet_use, reference_property), count, connectivity, files_changed and written.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        from boardproof import sheet_rename

        return sheet_rename.rename_ref(sch_path, renames, root_sch, allow_orphaned_net_rules=allow_orphaned_net_rules, dry_run=dry_run)

    @_read_only
    def get_symbol_pins(
        sch_path: str, references: list[str] | None = None, uuids: list[str] | None = None,
        with_connection: bool = False, compact: bool = False, detail: bool = False,
    ) -> dict:
        """Read the pins of placed symbols: absolute sheet coordinates, name and electrical type, for
        wiring by pin instead of by hand-computed offsets. Read-only; writes nothing.

        references: a list of reference strings (shell patterns allowed, "*" for every placed symbol on
        this sheet; child sheets are not followed). uuids: a list of symbol uuids, which picks exactly
        one placed symbol even when several share a reference such as "R?". Give at least one of the two;
        the selectors are ORed. A reference, pattern or uuid that matches nothing refuses the whole call
        (not_found, listed).

        Returns symbols, one entry per placed symbol (a multi-unit part such as an op-amp gives one entry
        per unit placed, each with its `unit`): reference (the sheet's own Reference property; on a sheet
        used more than once it is not the per-use reference), uuid, lib_id, unit, at [x, y], rotation, mirror
        and pins, a list of {number, name, type, x, y}. x and y are where a wire end or label must sit to
        connect to that pin (mm, sheet coordinates, Y down), computed from the raw (at ...) of the symbol
        and of the pin in the library symbol embedded in the sheet, with the symbol's rotation and
        mirror applied (rotate, then mirror); the maths is covered by tests against kicad-cli's netlist. type is
        the pin's electrical type from the library (passive, input, output, power_in, ...). A symbol whose
        library symbol is missing from the sheet comes back with no pins and a warning. A pin sits on its
        listed point whether or not that point is on the 1.27 mm grid: pass snap false to add_wires and
        add_labels when using it.

        with_connection=true keeps only the pins that have a wire, junction or label end on the pin (a wire
        that runs over the pin counts) or a pin of another part on the same point (no wire needed); each such
        pin carries attached, a list of wire, junction, label and pin. pin follows pin_on_pin of find_overlaps:
        the other part's pin must be visible, a pin of the same symbol (unit) never counts, and a power
        symbol's pin (usually hidden) on the point counts. A no-connect marker is not an attachment: such a
        pin reads unattached and is dropped. Each symbol then carries pins_total, its pin count before the
        filter, next to pin_count, the pins kept.
        A pin whose position cannot be matched (a symbol without its library symbol, or a wire, junction or
        label that cannot be read) is listed under not_measured, and a pin with no attachment found then
        reads attached "not_measured"; it is never reported as having none. compact=true returns one flat
        pins list of {reference, number, x, y} (plus attached with with_connection) and pins_count instead
        of symbols. Without detail=true, symbols (pins with compact) that only a pattern such as "*"
        selected are cut to the first 20 (count or pins_count is the total, symbols_truncated or
        pins_truncated says so); detail=true lists every one. A symbol named by an exact reference or uuid
        is always listed in full.
        """
        from boardproof import sheet_editing

        return sheet_editing.get_symbol_pins(sch_path, references, uuids, with_connection, compact, detail)

    def connect_pins(
        sch_path: str, connections: list[dict], snap: bool = True, grid: float = 1.27,
        allow_connectivity_change: bool = False, dry_run: bool = False, root_sch: str | None = None,
    ) -> dict:
        """Wire pins to pins in one call: say which pins, not where they are.

        connections: a list of objects {from, to, via?, net_label?, stub?}. `from` and `to` each name one placed pin:
        "R1.2" (reference.pin) or {ref | uuid, pin, unit?}. pin is the pin number, or its name when that is unique
        on the symbol; unit picks the placed unit of a multi-unit part (needed when the pin exists in several
        placed units, else pin_ambiguous); uuid picks one symbol when several share a reference. The tool finds
        each pin point from the raw symbol and library geometry (rotation, mirror and unit applied, as
        get_symbol_pins reports them) and draws an orthogonal path of wire segments: straight, an L, a Z (dogleg)
        or a U (both pins face the same way), the first one that leaves each pin along its own direction (away
        from the symbol body) and touches nothing. `via`: a list of [x, y] waypoints to choose the path yourself
        (every leg horizontal or vertical); then the pin directions are not checked, only what the path touches.
        `net_label`: a net label text placed on the longest segment of the new wire, or on the nearest point of it that has at
        least 1.27 mm of wire to every pin (issue 523). A wire with no such point (as between two pins under 2.54 mm apart; a crossing with another wire or a bus is not free) is refused as
        stub_blocked, nothing written: leave net_label out, or pass `stub` false in that connection to place the label anyway.

        The grid: snap (default true) and grid (default 1.27 mm). A pin point is never moved: it sits where the
        library puts it, on the grid or not, and the wire ends exactly on it. Only the points the tool chooses
        itself are rounded to the grid (the dogleg of a Z, the line of a U, via waypoints, the label spot; a
        waypoint coordinate that equals a pin's is that pin's exact coordinate). Per connection the result lists
        `snapped` ({axis, asked, now}) and `off_grid_endpoints` (pin points off the grid, kept exact). With snap
        false nothing the tool chooses is rounded.

        What is checked: the path must not pass over another pin (the result names it), a label, junction,
        no-connect marker or sheet pin, nor touch a wire (end on route, corner on wire, collinear overlap), also
        one drawn earlier in the same call; it may cross a wire without touching it (listed as crosses_wires).
        Another route of the same pair is tried first; when none is clear the call is refused (no_clear_route,
        blockers listed; no_route when the pin directions allow none; via_not_orthogonal). Symbol bodies are not
        checked: render the sheet. Two parts side by side whose pins face along the same axis the wrong
        way round (for example R1.2 leaving down and R2.1 leaving up, R2 beside R1 and level with it)
        may give no_route or no_clear_route: choose the path with `via` waypoints. A wire end that lands on the middle of another wire gets the junction it needs
        (junctions_added). A pair already on one net (in the project's netlist, or by an earlier
        connection of the same call) is not drawn again (already_connected).

        Connectivity: kicad-cli's netlist of the project is read before and after on scratch copies. Every
        requested pair must end on one net in the edited sheet's netlist; if not, nothing is written and the
        refusal names the pairs. A net that
        merges with another that no requested pair asked for, or two differently named nets joined (even when
        asked for), refuses the call with connectivity_changed (nothing written, the changes listed); pass
        allow_connectivity_change true when that is meant. dry_run true plans, checks and returns everything
        (would_connect, written false, dry_run true) and writes nothing; its refusals are the real call's (the lock
        file of an open KiCad aside: a preview is not stopped by it). Both calls return `nets`, the net change read
        from the project's netlists (scope "project"): nets_before, nets_after, changed and the lists created, merged
        ({nets, now, pins}), renamed ({net, now, pins}), extended ({net, added_pins}), split and removed are listed,
        and refused unless allow_connectivity_change is true (`nets` is absent when every pair was already
        connected). Net names are kicad-cli's choice: a second label with another name on a net that already has one
        leaves the old name and shows no change. junction_candidates lists points where three or more wire ends or
        pins meet without a junction (add_junctions draws the dot).

        Refuses unannotated symbols (unannotated_symbol, run fix_annotation first), a pin or symbol that does not
        exist (not_found, pin_not_found, with the pins listed), a pin the netlist does not list (pin_not_in_netlist),
        a failed self-check (the sheet unchanged) and a project with a missing, unparseable or
        cyclic sheet (sheet_tree_incomplete). root_sch names the project's root sheet when sch_path is a sub-sheet
        and its folder holds several projects. A sheet that a parent uses more than once is not supported (its
        per-use references differ from the sheet's own).

        Parts that share a reference, or have none yet (R?), are told apart on scratch copies for this comparison; where that
        cannot be proven, the call is refused as connectivity_unverifiable, also with
        allow_connectivity_change.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        A sheet that was in another layout than KiCad's is laid out in KiCad's layout as a whole by its first write; the
        result of that write then carries layout_normalised: true and normalised_lines: N (the lines that changed, a
        count, not an error), and both keys are absent when the sheet already had KiCad's layout and for a dry run.
        """
        return pin_wiring.connect_pins(sch_path, connections, root_sch, snap=snap, grid=grid,
                                       allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)

    @_read_only
    def check_symbol_fields(sch_path: str, required_fields: list[str] | None = None, root_sch: str | None = None,
                            include: list[str] | None = None, detail: bool = False) -> dict:
        """Read-only, in one call over the whole sheet tree: list every placed symbol that has a gap in a
        required field, per sheet and by reference and uuid. Neither check_connectivity nor ERC reports an empty
        Footprint, a missing LCSC or a Datasheet of "~", so a wired schematic can still give an
        incomplete BOM. It writes nothing, makes no scratch copy and takes no write lock.

        required_fields: the field names that must hold a real value (exact, case-sensitive names); omitted,
        Footprint, LCSC and Datasheet. sch_path: any sheet of the project; the check always starts at the
        project's root sheet (root_sch, optional when sch_path is the root or the only .kicad_pro of its
        folder names it) and follows the sheet symbols, so every sheet of the tree is read, each file once.

        A field is a gap when the symbol has no such property (problem missing), or its value is empty (empty),
        only white space (blank) or "~" (placeholder; a placeholder gap of Footprint or Datasheet carries meaning: KiCad reads
        ~ as empty in a sheet file below file version 20250318 and keeps it as literal text from that version on; each sheet
        entry states its file_version). A property named footprint (lowercase) is the Footprint field to KiCad: it is
        not a gap when it holds a value (counted in folded_count and folded_by_field; detail=true lists them under the sheet entry's folded), and an empty one is
        a gap that names the property. A missing property that exists under a name that differs
        only in case (for example "Lcsc") lists that name under case_variant. The result: sheets, one entry per
        sheet file with checked, symbols_with_gaps and findings: one row per gap that differs only in the symbol ({field,
        problem, value, ..., count, references}), every reference listed and no finding dropped (issue 608); a reference that
        is not unique on its sheet, or has use_references, is given as {reference, uuid, unit} (with use_references where it has them). With detail=true the sheet
        entry has instead symbols: reference, uuid, unit, lib_id, uses, gaps, each
        {field, problem, value}); a sheet file used twice is listed once, reports the reference of its first
        use and lists the references of every use under use_references; a multi-unit part is checked per placed unit and each
        entry (detail=true) names part_units (the netlist reads one unit's copy, not necessarily unit 1's: it depends on the
        order of the symbols in the file; see multi_unit_note), so fill the field on every unit. Totals:
        placed_symbols, checked, symbols_with_gaps, gap_count and no_gaps (true when no symbol has a gap). Every symbol with a gap and
        every finding is listed. Rows that are no finding (folded, and the power, off_board and dnp rows of skipped) are only
        counted unless detail=true; rows_summed_up then gives their numbers.

        library_only_fields (issue 342, with library_only_fields_count): every checked symbol whose instance carries a
        ki_fp_filters field ({reference, uuid, unit, lib_id, sheet, field, fix}). KiCad keeps it in the library symbol; as an
        instance field it reaches the netlist and the schematic-parity DRC reports it missing on the footprint, which no board
        can satisfy. fix is the set_properties call that removes it. It does not count as a gap. A multi-unit part gives one row
        per unit, each with the same fix; that one call by reference clears the field on every unit.

        Not checked, and listed apart under skipped with a count each (rows: detail=true, no_lib_id always) (the first matching reason): power
        (a power symbol, or a reference starting with #), off_board (marked not on board) and dnp (marked do
        not populate), plus no_lib_id (a symbol node without a library id). placed_symbols = checked + all skipped. include: a list drawn from dnp and off_board;
        a dnp symbol is in the netlist, an off_board symbol is not in the netlist (kicad-cli leaves out parts marked off board);
        both are checked on request only, each entry then carries flags, and neither is skipped. To repair a gap use set_properties; no_gaps is not a verdict on the board.
        alias_variants: one entry per known group of names for one field (LCSC, LCSC Part, LCSC Part #, LCSC#, JLCPCB Part, JLCPCB Part #, LCSC_PN, JLC, JLCPCB;
        MPN, Mfr. Part #, Manufacturer_Part_Number, Manufacturer Part Number, MFR_PN, Manufacturer_PN, PN; Manufacturer, MFR) in which a checked symbol uses a name other
        than the first or holds two values, with names ({name: references}) and the fix. For order-number and maker-number
        names values_agree says whether every part's values agree (case and spaces aside); disagreeing lists the parts where
        they do not (reference, fields), which come first, and the fix is then set_properties, not a rename.
        """
        from boardproof import field_check

        return field_check.check_symbol_fields(sch_path, required_fields, root_sch, include, detail)

    @_read_only
    def get_properties(
        sch_path: str, references: list[str] | None = None, uuids: list[str] | None = None,
        properties: list[str] | None = None, root_sch: str | None = None, detail: bool = False,
    ) -> dict:
        """Read-only, in one call over the whole sheet tree: the values of chosen properties (fields) of the selected
        placed symbols, or of all of them, per sheet file by reference and uuid. It is the read companion of
        set_properties and the way to check a whole design (for example the LCSC number, Footprint, Datasheet,
        Description and Value of every part) in one call. It writes nothing, makes no scratch copy and takes no
        write lock; the values are read from the raw property nodes of each sheet file.

        By default the first 20 symbols are listed (symbols_truncated, symbols_count per sheet, detail_note); detail=true lists
        every symbol (issue 608).

        properties: the names to read (exact, case-sensitive); omitted, Value, Footprint, Datasheet, Description
        and LCSC. references: exact references to select; uuids: symbol uuids to select (uuids are matched without regard to case); both given, a symbol
        matching either is returned; neither given, every placed symbol is selected. sch_path: any sheet of the
        project; the read always starts at the project's root sheet (root_sch, optional when sch_path is the root
        or the only .kicad_pro of its folder names it) and follows the sheet symbols, so every sheet of the tree is
        read, each file once. A reference is matched against the instance reference of the project (what the
        netlist carries) and the Reference text.

        The result: sheets, one entry per sheet file, each with symbols: reference, uuid, unit, lib_id, uses,
        properties ({name: value} of the requested names the symbol has; an empty value is present, as "") and
        absent (the requested names the symbol has no property of, each {name} with case_variant when it exists
        under a name that differs only in case, for example "Lcsc"), plus flags (power, off_board, dnp,
        no_lib_id: those symbols are returned too, not skipped) and, for a sheet file used more than once,
        use_references. A multi-unit part is returned per placed unit, as each unit carries its own copy of the
        fields; KiCad's netlist reads one unit's copy. The values are raw file text: "~" and ${...} are not interpreted,
        and the netlist can differ from them. Measured differences: a literal ~ in Footprint or Datasheet reads as empty in a sheet
        file below file version 20250318 and as the text ~ from it on; KiCad folds a lowercase footprint property into
        Footprint (this tool lists it as absent, with case_variant); and when a multi-unit part has different values on its
        units, the netlist reads one unit's value and unit 1 is not preferred: the order of the symbols in the file and the
        number of units decide (unit 1's value loses in some orders even when every unit is filled, and also when unit 1 is
        empty or not placed). Totals: placed_symbols, returned, absent_count, and
        not_found (the references and uuids that matched no symbol) with all_found.
        alias_variants: one entry per known group of names for one field (LCSC, LCSC Part, LCSC Part #, LCSC#, JLCPCB Part, JLCPCB Part #, LCSC_PN, JLC, JLCPCB;
        MPN, Mfr. Part #, Manufacturer_Part_Number, Manufacturer Part Number, MFR_PN, Manufacturer_PN, PN; Manufacturer, MFR) in which a returned symbol uses a name other
        than the first or holds two values, with names ({name: references}) and the fix. For order-number and maker-number
        names values_agree says whether every part's values agree (case and spaces aside); disagreeing lists the parts where
        they do not (reference, fields), which come first, and the fix is then set_properties, not a rename.

        A selection list must be non-empty and hold distinct strings, and a property name must have no white
        space at the ends (invalid_spec). Other refusals: file_not_found, parent_not_in_tree, root_not_found, and a
        missing, unparseable or cyclic sheet (sheet_tree_incomplete). To change a property use set_properties; to
        list the symbols whose required fields are empty use check_symbol_fields.
        """
        from boardproof import field_check

        return field_check.get_properties(sch_path, references, uuids, properties, root_sch, detail)

    @_read_only
    def propose_rename_property(sch_path: str, old_name: str, new_name: str, root_sch: str | None = None) -> dict:
        """Propose renaming one property (field) name across the whole project in one call, for example "LCSC Part"
        to "LCSC" or "MFR" to "Manufacturer", the fix that check_symbol_fields and get_properties name under
        alias_variants. It writes nothing; it returns a revision_token for confirm_rename_property.

        Covered: every sheet file of the tree (from the root sheet: root_sch, optional when sch_path is the root or
        the only .kicad_pro of its folder names it), each placed symbol and each entry of the sheet's lib_symbols
        table, so no copy of old_name is left. The value is kept. A symbol that already has new_name with the same
        value keeps it and loses the old copy; with a different value the whole call is refused (conflicting_values,
        listing each such symbol with both values). The result: sheets, each with renamed (reference or
        lib_symbols:<name>, uuid, value, library), and renamed_count. Refusals: invalid_spec (equal names, a name
        with white space at the ends, or a KiCad standard field: Reference, Value, Footprint, Datasheet,
        Description), property_not_found (no symbol has old_name), file_not_found, parent_not_in_tree.

        A symbol that is more than one part is named in shared_symbols with all its references (here and at confirm);
        parts_unproven and the refusal sheet_uses_unproven are as for set_properties.
        """
        from boardproof import property_rename

        return property_rename.propose_rename_property(sch_path, old_name, new_name, root_sch)

    def confirm_rename_property(sch_path: str, revision_token: str) -> dict:
        """Apply a rename from propose_rename_property: the same sch_path (the root sheet is found from it) and its
        revision_token. Refused when a sheet of the project changed since the proposal (drift_detected; propose
        again). Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry. Each changed sheet is staged in memory first; when anything else in it
        changed or old_name is still in it, the call is refused (write_not_verified) and no sheet is saved. Then
        each sheet is saved with a reload compare; when a later sheet fails, the sheets already saved are restored. Returns written_sheets and the renamed list.

        A net whose name holds a text variable of a field can be renamed by this call. When a net would then change its
        net class (through its name, or through a variable in a directive label's Netclass field), the call is refused
        (net_rule_orphaned, net_class_changes) and nothing is written. net_classes_checked false says that the classes could not be compared and
        nothing was refused for them.

        Led by order_field_warning and order_field_disagreements (reference, group, fields, settle) when fields of one part it wrote name different parts; nothing else is changed.
        """
        from boardproof import field_check, property_rename

        result = property_rename.confirm_rename_property(sch_path, revision_token)
        if not result.get("ok") or not field_check._orders([result.get("new_name")]):
            return result
        return field_check.notice_after_write(result, sch_path)

    @_read_only
    def propose_label_stubs(
        sch_path: str, selectors: list[dict] | None = None, stub_mm: float = 2.54, root_sch: str | None = None,
    ) -> dict:
        """Propose moving every net label that sits on a pin (find_overlaps kind label_on_pin) out onto a wire stub, for one
        sheet in one call. It writes nothing; it returns would_move and a revision_token for confirm_label_stubs. Run
        find_overlaps with kinds ["label_on_pin"] first: it names the sheets that have such labels; call this once per sheet.

        sch_path: the sheet to change. selectors: omitted, every label of the sheet; else a non-empty list of label selectors
        as delete_labels takes them (texts, uuids, pattern, region [x1, y1, x2, y2], kind label, global or hier; keys of one object
        must all match). stub_mm: the wanted wire length from the pin to the label, 1.27 to 25.4 (default 2.54). root_sch names the
        project's root sheet when sch_path is a sub-sheet and its folder holds several projects.

        Read are labels (local, global, hierarchical) on a visible pin of a part or sheet symbol, or under 1.27 mm of wire from one; pins of
        power symbols and hidden pins are not. Each moves outward along the pin's axis and a wire joins it to the pin; where the pin
        already has a straight wire of 1.27 mm or more the label moves onto that wire and none is drawn (wire_drawn false). Text
        angle and justification stay (turn them with move_labels). A new stub wire touches no other pin, label, junction, marker, net class
        directive, wire, bus or body of another part and enters no rule area; when stub_mm is not free, shorter ones are tried, 1.27 mm
        steps down to 1.27 mm. A label or sheet pin whose name may be a bus (D[0..7], USB{DP DM}, a text variable) is blocked: it needs a bus line, drawn in KiCad.

        Returns would_move (text, uuid, pin, from, to, length, wire_drawn), count, wires_added, blocked (text, uuid, pin, at, reasons), blocked_count,
        not_on_a_pin (labels read that need nothing), unread_symbols, connectivity, all_moved. all_moved true: every label read is
        off the pins once confirmed. When a label is blocked, or a symbol's pins are unknown, status is "partial", ok and
        all_moved are false and reason says why; the token still applies the labels in would_move. A label on a pin
        that kicad-cli's netlist does not list (unannotated: run fix_annotation first; or excluded from the board) is blocked. No token when nothing would move.
        kicad-cli's netlist of the project, read before and after on scratch copies, must be equal net name by net name, pin
        by pin and net class by net class, else connectivity_changed. A sheet pin is no node of that netlist: its stub is checked in the drawing and by the unchanged nets.
        Refusals: invalid_spec, not_found, selector_matched_nothing, file_not_found, sheet_tree_incomplete, write_not_verified.
        """
        return label_stubs.propose(sch_path, selectors, stub_mm, root_sch)

    def confirm_label_stubs(sch_path: str, revision_token: str, root_sch: str | None = None) -> dict:
        """Apply a proposal of propose_label_stubs: the same sch_path (and root_sch, if one was given) and its revision_token.
        Refused as drift_detected when a file of the project changed since the proposal (propose again). The plan is made again and must be the
        proposed one, every check of the proposal runs again (the netlist comparison too), then the sheet is saved with a reload compare; a failed check
        writes nothing. Returns moved (as would_move, plus wire, the uuid of the new wire) and the other fields of the proposal, with written. When labels were blocked it writes the others and says
        so: status "partial", ok false, written true, blocked lists what stays on its pin. Afterwards find_overlaps with kinds
        ["label_on_pin"] lists what is left.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        return label_stubs.confirm(sch_path, revision_token, root_sch)

    @_read_only
    def propose_rename_project(path: str, new_name: str) -> dict:
        """Propose renaming a whole KiCad project in place, for example board_v1.3 to board. It writes nothing in the
        project; it returns a revision_token for confirm_rename_project.

        path: the .kicad_pro, or a folder that holds exactly one. new_name: the new project name without extension.
        Renamed together: the files <name>.kicad_pro, .kicad_prl, .kicad_dru, .kicad_pcb and .kicad_sch (those that
        exist); the project name in every symbol and sheet instance of every sheet; the root sheet's file name on the
        board's footprints; and the project's own file names inside .kicad_pro and .kicad_prl.

        The rename is made on a scratch copy, and kicad-cli compares it with a copy of the original: netlist, ERC and
        DRC with schematic parity must be equal apart from the name, else the call is refused (result_differs, with
        the differences). DRC is repeated up to three times when two runs differ. proof holds the counts; a project
        without a board has drc.same null.

        Never changed, only listed: mentions (other text files that hold the old name, with line numbers, from the git
        work tree or else the project folder), files_with_the_name (libraries and exports named after the project),
        kept_in_project_files (titles, texts, library names and last export paths that still say the old name; line
        numbers in the renamed files),
        other_project_names (instance data of other projects) and not_searched (files that are binary, unreadable or over
        5 MB; folders named node_modules, .venv or __pycache__ and linked folders).

        Refusals: invalid_name, case_only_rename, target_exists, project_not_found, several_projects, no_root_sheet,
        several_top_level_sheets, sheet_tree_incomplete (a sheet is missing, unreadable or outside the project folder),
        same_named_sheet (a sub-sheet in another folder has the root sheet's file name), sheet_used_elsewhere (a schematic
        or another .kicad_pro loads one of the sheets; searched where mentions are, so without git a project outside the
        folder is not seen), sheet_unreadable, new_name_in_use (instances already hold data for the new name), rule_baseline_pinned, unfinished_rename, file_open_in_kicad and file_read_only.
        The proof says that the rename changed nothing else; it is not a verdict on the board (only verify_board is).
        """
        from boardproof import project_rename

        return project_rename.propose_rename_project(path, new_name)

    def confirm_rename_project(path: str, revision_token: str) -> dict:
        """Apply a rename from propose_rename_project: the same path and its revision_token. Refused when a file of the
        project changed since the proposal (drift_detected; propose again). Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file it would write; close the file in KiCad, then retry.

        The new files are written first and must be byte for byte the ones the proposal checked, and kicad-cli must read
        the same netlist from them; only then are the old names deleted. After a failure, whatever its code, the original
        files are put back and written is false. Each file is compared with its original right before it is replaced or
        deleted: when another program changed it meanwhile, the call is refused and the changed file is kept. Two codes can come with written true: restore_failed (a file could
        not be put back) and changed_during_rename (the changed file is one the rename had already written); originals then
        names the folder that holds the originals that are not back. If the server is killed in between, the holding
        folder (.boardproof-rename-*) stays in the project, and both tools refuse with unfinished_rename until it is gone.

        Returns project_path (the new .kicad_pro) and the lists of the proposal; edit the files under mentions yourself. A
        verify_board verdict of the old board does not carry over.
        """
        from boardproof import project_rename

        return project_rename.confirm_rename_project(path, revision_token)

    @_read_only
    def list_assembly_variants(sch_path: str, root_sch: str | None = None) -> dict:
        """List the KiCad 10 assembly variants of a project: each variant's name and description from the
        .kicad_pro (schematic.variants) and every variant name on a symbol or a sheet symbol, in_project_file, and symbols: one entry per reference that differs in that
        variant (including parts whose DNP differs because of a sheet symbol's variant), with dnp (KiCad's effective
        DNP from symbol, sheet symbols and variant, read from kicad-cli sch export bom --exclude-dnp on a scratch
        copy, or null when it cannot be told) and fields (the field values the variant overrides). Every sheet of the
        tree is read (root_sch, optional as for the other sheet tools). When a part's DNP cannot be told (copy
        refused, kicad-cli failed, missing instance entry, placed units disagreeing on DNP, or absent from the BOM
        copy), status is incomplete, dnp_unknown names each variant and reference, incomplete_reasons holds
        project-level reasons, and those entries are not compared on the board. When a .kicad_pcb sits beside the
        root sheet, its variant data is compared with the schematic's: status is differs (when every part's DNP is
        resolved) and board_findings lists each disagreement (a variant missing from the board's list or only on the board, a
        reference with no footprint, a variant DNP that differs, and a base DNP that differs between board and
        schematic). Refusals: file_not_found,
        parent_not_in_tree, project_not_found (no .kicad_pro beside the root sheet).
        """
        from boardproof import assembly_variants

        return assembly_variants.list_assembly_variants(sch_path, root_sch)

    @_read_only
    def propose_assembly_variants(sch_path: str, variants: list[dict], root_sch: str | None = None) -> dict:
        """Propose creating or updating KiCad 10 assembly variants, many symbols per call, for example one variant
        per fab with its own LCSC numbers and DNP parts. It writes nothing; it returns a revision_token for
        confirm_assembly_variants.

        variants: a list of {name, description?, symbols: [{reference, dnp?, fields?: {name: value}}]}; each symbol
        entry needs dnp or fields. An existing variant is updated: the fields given are set, the others it already
        overrides are kept, and so are its other settings (exclude_from_sim, in_bom, on_board, in_pos_files, symbol
        and pin-map overrides), unchanged and in their order; a value equal to the symbol's own is dropped (KiCad
        stores only differences). Every unit and every sheet instance with that reference is covered. reference is
        the instance reference as stored in the file; a file saved by a newer KiCad can store a multi-unit part's
        reference with its unit suffix (U1A), and then U1 is refused with symbol_not_found. Refusals (nothing is written): symbol_not_found
        (a reference matches no placed symbol), field_not_found (the symbol has no such field; add it first with
        set_properties), part_on_further_sheet (a requested reference is placed below a further top-level sheet the project file
        names; variants are written for the root sheet's tree only), sheet_tree_incomplete (a sheet cannot be read), variant_name_case (the name differs only in case from an existing variant), invalid_spec
        (empty or edge-white-space names, line breaks, the name "< Default >", the Reference field, a name or
        reference given twice), file_not_found, parent_not_in_tree, project_not_found. The result lists registry
        (the new schematic.variants) and symbols (variant, reference, dnp, fields, units).
        """
        from boardproof import assembly_variants

        return assembly_variants.propose_assembly_variants(sch_path, variants, root_sch)

    def confirm_assembly_variants(sch_path: str, revision_token: str) -> dict:
        """Apply variants from propose_assembly_variants: the same sch_path and its revision_token. Refused when a
        sheet or the .kicad_pro changed since the proposal (drift_detected; propose again) or a file is open in
        KiCad. Each changed sheet is staged and checked first, then the sheets and the project file are saved with a
        reload compare, and kicad-cli sch export bom --variant is read for each variant (DNP, per placed unit, is what --exclude-dnp leaves out of a
        scratch copy in which every unit has its own reference; a part kept out of the BOM is read from that copy too): when an override or DNP
        does not show, every file is restored and the call is refused (write_not_verified). When a .kicad_pcb sits
        beside the root sheet, the board gets the same variants (its variant list and each footprint's variant DNP and
        fields) and kicad-cli pcb export pos --variant --exclude-dnp is read for each variant: a DNP footprint must be
        left out, the others kept, and the default position file must stay unchanged, or every file is restored
        and the call is refused with the same code. On the board a Value override is read back from the position
        file; other board field overrides are written but not read back. The footprints' exclude_from_bom,
        exclude_from_sim and exclude_from_pos_files settings are kept as they are and cannot be set here. The position
        file exports run on copies in a temporary folder; the schematic BOM export runs in place, and the project's
        .kicad_prl is saved before it and restored afterwards (deleted if it did not exist). A reference with no footprint on the board gives status differs with board_findings,
        never hidden. Returns written_files, registry, symbols and board_findings.
        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        Led by order_field_warning and order_field_disagreements (reference, group, fields, settle) when fields of one part it wrote name different parts; nothing else is changed.
        """
        from boardproof import assembly_variants

        return assembly_variants.confirm_assembly_variants(sch_path, revision_token)

    @_read_only
    def find_overlaps(
        sch_path: str, kinds: list[str] | None = None, root_sch: str | None = None, max_findings: int | None = None, detail: bool = False,
    ) -> dict:
        """Read-only layout check over every sheet of the project in one call: what lies on top of what. It
        writes nothing, makes no scratch copy and takes no write lock. It is the way to find the overlaps
        ERC does not report (ERC reports off-grid endpoints and unconnected pins, not texts on texts or two
        parts drawn over each other); to fix them use move_symbols, move_labels, set_property_positions. A layout aid, not a verdict: a list with no entries says nothing
        about ERC, the netlist or the board (only verify_board gives a verdict on a board).

        kinds: which findings to look for, a non-empty list drawn from symbol_symbol, text_text,
        text_symbol, text_wire, wire_through_pin, outside_page, label_over_own_symbol,
        text_hidden_behind_symbol, text_over_pin_text, pin_on_wire, short_stub_to_power, pin_on_pin, label_on_pin,
        text_over_own_graphics and wire_over_body; omitted, all of them. sch_path: any sheet of the
        project; every sheet file of the tree is read once, starting at the root sheet (root_sch, optional
        when sch_path is the root or the only .kicad_pro of its folder names it). By default 50 findings are
        listed; detail=true lists every one, and max_findings (1 to 5000) sets another limit, also with detail=true.
        No limit touches found, counts or wiring_counts, which are the full numbers. In a cut list (truncated true) the places are shared between the kinds, one finding of each
        kind in turn, so the listed findings are not the first of the project: listed_by_kind says how many
        of each kind are listed, detail_note how to get the rest (detail=true, best with kinds set to the ones wanted; a project
        with hundreds of findings gives a very long answer). skipped is never cut.

        symbol_symbol: the boxes of two placed symbols (or hierarchical sheet symbols) overlap by more than
        0.1 mm in both axes. A symbol's box comes from the raw geometry of its library symbol in the sheet
        file and the raw (at ...) and mirror of the placed symbol: its graphics of the placed unit and body
        style plus the connection points and lines of its visible pins a
        sheet symbol's box is its raw (at) and (size). Power symbols are not compared. Boxes that only
        touch are not an overlap.
        text_text, text_symbol, text_wire: a visible text (Reference, Value and other visible properties of
        symbols, power symbols included, labels, free text) over another text, over the box of a symbol it does
        not belong to, or crossed by a wire (a text over its own symbol is text_over_own_graphics below). Every visible field of a symbol is compared, Footprint, Datasheet,
        Description and ki_* included (issue 809). The box of a text is an ESTIMATE (the font's extent is not in the file; the width
        is the sum of a per-character advance measured with kicad-cli svg (issue 225: a digit 0.95 of the font size, a capital 0.76 to 1.14 (I only 0.48), a
        small letter 0.48 to 1.33 (i j l narrow, m wide), . , : ; ' 0.48) after KiCad's markup is resolved: the escapes it stores such as {slash} are drawn as the
        character, ~{x} (overbar) as x, ^{x} and _{x} as x at 0.8 of the size; on the strings measured at font sizes 1.27 and 2.54 the estimate is within 0.3 mm or 3
        percent of the drawn length; µ Ω ° ± ß ä ö ü Ä Ö Ü are in the table (µ Ω ° ± ß ä Ü measured, ö ü Ä Ö taken from their base letters), any other character outside ASCII counts 1.0 (not measured) and a text variable such as ${NAME} is taken literally (its value is not in the sheet file)), so each of these findings says
        estimated true and a near miss is not reported (two texts that only touch, as lines of text stacked with no gap, are not a finding). The box of a placed symbol's Reference, Value or other
        property is placed as KiCad draws it: the symbol's turn and mirror applied to the field's stored angle and
        justify words (measured with kicad-cli svg over turns 0, 90, 180, 270 and mirrors none, x, y), the same rule
        set_property_positions arrange uses, so the two texts of a part turned 90 or 270 degrees that stand side
        by side are not a finding; the box of a hierarchical sheet symbol's text is not turned. A label is not
        reported against the wire it sits on or a symbol it sits on a pin of. The box of a global or hierarchical
        label is its shape and its text as KiCad draws them (issue 225, measured with kicad-cli svg for the shapes input,
        output, bidirectional, tri_state and passive at 0, 90, 180 and 270 degrees and both justify words): a global label is a
        frame twice the text height high, its text starting 1.125 text heights (input, bidirectional, tri_state) or 0.375 (output,
        passive) from the anchor, the frame ending 1.8 (input, output), 2.6 (bidirectional, tri_state) or 0.9 (passive) text heights
        past the text; a hierarchical label is a marker one text height long at the anchor with its text starting 1.15 text heights
        from the anchor. A global or hierarchical label follows its stored justify by the axis of its angle (measured; add_labels
        writes right at 180 and left at the others): at 0 and 180 left runs right and right runs left, at 90 and 270 left runs up and
        right runs down (left stored at 180 is not measured). A local label keeps
        the box of label_over_own_symbol below (its text drawn about 0.35 mm higher than the box is not corrected: a stated limit). Sheet
        pins of a hierarchical sheet symbol are not read as texts. A free text with no justify (what add_text writes) is drawn and
        boxed centred on its anchor (measured with kicad-cli svg: text-anchor middle), one with a justify from that justify.
        pin_on_wire (issues 262 and 265): a visible pin of a symbol or sheet symbol (not a power symbol) with no stub of its own
        of at least 1.27 mm to the rail: it lies on the middle of a wire (with or without a junction), or two or more wire ends
        meet on it (a rail split at the pin: split true, and shape: straight for two collinear ends, corner for two at an angle,
        branch for three or more, so a caller can filter signal corners from rail pass-throughs; every split is reported), or
        its only wire is shorter than 1.27 mm and ends on a rail (stub, in mm). Items: the part and the wire; pin (x, y),
        junction (true or false: whether a junction sits on the pin). A pin on the inside of a wire is this kind with or without
        a junction; without one it is also a wire_through_pin. A pin with one wire of at least 1.27 mm and the pins of power symbols are not read. check_project
        carries only its count (totals pin_on_wire).
        pin_on_pin (issue 265): a visible pin of one part on the very point of a visible pin of another part (neither a power
        symbol), with no wire touching that point. One finding per point: items lists every part there, parts counts them; pin (x, y). Two pins of one part are not read; a power
        symbol on a pin is short_stub_to_power. check_project carries only its count (totals pin_on_pin).
        short_stub_to_power (issue 265): a visible pin of a symbol or sheet symbol (not a power symbol) joined to the pin of a
        power symbol by less than 1.27 mm of wire, or by no wire (the power symbol sits on the pin, length 0); a power flag (PWR_FLAG) is not a power symbol here. Items: the part
        and the power symbol; pin (x, y), length (mm of wire along the connection, wires that meet end to end are summed). A
        pin with no wire path to a power symbol is not read. check_project carries only its count (totals short_stub_to_power).
        label_on_pin (issue 523): a net label (local, global or hierarchical) on a visible pin of a symbol or sheet symbol (not a
        power symbol), or joined to one by less than 1.27 mm of wire. Items: the label and the part; pin (x, y), length (mm of
        wire to the nearest pin, 0 on the pin). One finding per label; a label on a hidden pin is not read. propose_label_stubs
        moves them, a sheet per call, and lists the ones it cannot move with the reason. check_project carries only its count (totals label_on_pin).
        A text over a power symbol (a label on the power symbol's own pin excepted) is a text_symbol finding with the
        power symbol as second item.
        wire_through_pin: a wire whose middle (not an end) runs over a pin with no junction on that point.
        KiCad 10 joins a pin only to a wire end or a junction, so that pin joins nothing although it looks
        wired (KiCad 11 joins it unless the pin type is no_connect; check_connectivity names such places); split the wire at the pin or add a junction.
        outside_page: a symbol, sheet symbol, label, free text or visible property text whose box reaches
        beyond the drawing frame of its sheet's page, which overlaps nothing and so is found by no other
        kind (a long note run off the sheet). The page is the raw (paper ...) token of that sheet
        (portrait and User sizes included), origin at its top left corner; the frame is the default drawing
        sheet's, 10 mm inside the page edge on every side (measured: kicad-cli draws it there). The
        finding has one item, page_mm, frame_margin_mm, over_frame_mm and over_paper_mm: each a map from
        the sides left, right, top or bottom to the mm the box is over the frame or over the paper edge
        (a side is listed when it is over by more than 0.1 mm for a symbol, 0.5 mm for an estimated
        text); an item between the frame and the paper edge has over_paper_mm empty. A sheet symbol is
        a box on its parent's page, the child sheet is checked on its own page. A sheet whose paper token
        cannot be read is listed in skipped with reason paper_unreadable, never as clear. A project
        that names a custom drawing sheet (page_layout_descr_file) or whose .kicad_pro cannot be read has
        an unknown frame: frame_margin_mm is null, over_frame_mm is empty, only the paper edge is checked
        and skipped lists reason frame_unknown. Wires, junctions and graphic shapes are not checked, the
        title block is not treated as an obstacle, and a text box is an estimate as above.

        label_over_own_symbol: a label whose anchor is on a pin of the symbol (or sheet symbol) and whose
        estimated text box overlaps that part's box by more than 0.5 mm in both axes: the text runs into
        the part it names. The box of a local label follows its stored justification and angle as KiCad draws them
        (measured with kicad-cli): 180 is drawn as 0 and 270 as 90, with no half-turn flip, so left runs
        right or up and right runs left or down, and bottom puts the text above the anchor (left of it when turned), top below it
        (right of it) and no vertical word centres it (a global or hierarchical label: see above); a label on a pin whose text runs away from the part is
        not reported. Items: the label, the part; overlap in mm.
        It replaces text_symbol for that pair (a label on a pin of a part is not a text_symbol finding).
        text_hidden_behind_symbol: the visible Reference, Value or other property text of another symbol, or
        a free text (not a label), partly or wholly inside the box of a symbol, also a DNP one: dnp true
        when the raw (dnp yes) is set, covered_fraction the share of the text box inside the part's box.
        The part's own texts are not read by this kind (a text inside its own body is a design choice; one a line
        crosses is text_over_own_graphics); the bodies of power symbols are not compared (their texts are read). Each such pair is also reported as text_symbol, so found, counts and
        max_findings count such a pair under both kinds; this kind is the one to read for the share and the
        DNP flag. The box of a Reference or Value is the drawn one also on a symbol turned 90, 180 or 270
        degrees or mirrored (see text_text), so covered_fraction has the right shape there; its width stays
        the estimate (see text_text). Not measured: which
        unit copy of a multi-unit symbol KiCad draws (each unit node is read as stored).
        text_over_own_graphics (issue 511): the visible Reference, Value or other property text of a symbol, power
        symbols included, crossed by the lines of that same symbol: more than 0.1 mm of them (summed) inside its estimated
        box shrunk by 0.25 mm on every side (issue 809). The lines are the polylines, rectangle edges, circles, arcs, bezier control
        polygons and visible pin lines of the placed unit and body style in the sheet file, turned and mirrored with the
        symbol. Lines, not the body box: a text inside the body that no line crosses is not reported (also one wholly
        inside a solid filled shape, which it may not be readable on). A graze is not reported either: a line that only enters the outer 0.25 mm of the box, or has 0.1 mm or less inside the shrunk one. Items: the text and its symbol; length_inside in
        mm. Sheet symbols are not read. Measured with kicad-cli svg 10.0.9 (the glyph strokes against the drawn lines)
        on a FET (also mirrored), a resistor, +3V3 and GND.
        text_over_pin_text (issue 225): a label, free text or visible property text (also a part's own Reference
        or Value) whose estimated box overlaps by more than 0.5 mm in both axes the pin number or pin name KiCad
        draws at a visible pin of a placed symbol. Items: the text, and a pin_text item (what: number or name, pin,
        text, reference, box); overlap in mm. Measured with kicad-cli svg over turns and mirrors of a passive, a
        connector and an amplifier: a pin number is centred on the middle of its pin line, 0.36 mm above a horizontal pin
        and left of a vertical one (turned vertical); a pin name starts the library's pin_names offset (0.508 mm when none
        is named) past the inner end of the line and runs into the body. Not obstacles: hidden pins, a library whose
        pin_numbers or pin_names are hidden, empty and ~ names, power symbols. A label that sits on a pin by design is a
        finding only when its text runs along the pin line over the number (the stored justify and angle decide, as in
        label_over_own_symbol); a label running away from the part is not. The same label can be an item of this kind and of
        label_over_own_symbol or text_symbol (its second item differs: the pin text against the part), and found, counts and
        max_findings count each finding. Remaining limits: the names of a symbol whose pin_names offset is 0 (drawn outside the
        body) are not checked (not measured); pin text sizes other than 1.27 mm and the number gap for them are not measured; only
        the placed unit's pins are read, and which unit copy KiCad draws is not measured; boxes, not the ink, are compared.

        wire_over_body (issue 813): more than 0.1 mm of one wire inside the body of a symbol or sheet symbol, 0.1 mm in from
        the body's edge. The body of a symbol is the convex hull of the drawn shapes of its placed unit and body style, turned
        and mirrored (pins and texts are no part of it): a wire past the corner of a triangle, beside a pin line or along an
        edge is none; one between the two plates of a capacitor is one. A sheet symbol's body is its rectangle. Power symbols
        and symbols whose shapes span no area have no body. A wire from one pin of a part to another of its pins that touches the
        body is one, along the hull's edge too (the two pins of a coil; two sheet pins of one sheet symbol). Limits: two wires
        that together join such pins along the edge are not reported; a wire from outside to the part's own visible pin
        of length 0 (a test point) is not reported when 1.27 mm or less of it lies in the body, so that much can be hidden; a
        part whose pins with lines lie inside its own hull (a dual potentiometer) gets a finding also for a wire that in the
        picture ends there from outside; the hull can cover more than the ink of a sparse symbol. Items: the part and the wire;
        length_inside in mm. A library shape or node that cannot be read makes the answer incomplete (body_not_read).

        What a reader sees as one thing over another comes first; the wiring kinds (pin_on_wire, short_stub_to_power, pin_on_pin,
        label_on_pin) come after and are counted apart in wiring_counts. In a cut list each kind still gets its turn, the wiring kinds
        after the others in each round. status incomplete (ok false, findings and counts still given, reason names the kinds that may miss findings) when
        something should have been compared and could not: a symbol whose library symbol is not in the sheet file (no_library_data, every kind), an
        unreadable paper or unknown frame (outside_page), and for the kinds that compare texts an unknown sheet item
        (item_not_read), a visible field with no measured place, such as a label's own field (field_not_placed), and a text
        with a variable or a shown field name (drawn_text_unknown). compared gives, for each kind asked for, the two things it looks at. The search reads the usual visible items only; an empty
        result is no proof that nothing overlaps, so look at a picture of the sheet (render_schematic_diagnostic). not_compared counts such items per sheet. kinds_not_run names the kinds you did not ask for.

        Returns found, found_overlaps, found_wiring, counts (per kind, the full numbers, without the wiring kinds), wiring_counts, findings (each: kind, sheet, at, items with
        their uuid and box or points or text, estimated, fix, and the numbers behind it: overlap in mm,
        length_inside, pin, page_mm, frame_margin_mm, over_frame_mm, over_paper_mm, covered_fraction, dnp), truncated, listed_by_kind and detail_note (cut list only), skipped
        (what could not be compared or judged, each with a reason; no_geometry, a library symbol that draws nothing, does not make
        the answer incomplete) and sheets_read. Refuses with invalid_spec, file_not_found, parent_not_in_tree, root_not_found or a
        missing, unparseable or cyclic sheet (sheet_tree_incomplete). unreferenced_sheets leaves out sheet files inside
        folders whose name starts with a dot (editor backups such as .history); the other tools still list them.
        """
        from boardproof import sheet_overlaps

        result = sheet_overlaps.find_overlaps(sch_path, kinds, root_sch, max_findings, detail)
        if "unreferenced_sheets" in result:  # report only: dot folders (.history) hold editor backups (issue 338)
            result["unreferenced_sheets"] = [r for r in result["unreferenced_sheets"]
                                             if not any(p.startswith(".") for p in r.split("/")[:-1])]
        return result

    @_read_only
    def check_connectivity(sch_path: str) -> dict:
        """Check for unconnected pins and connection issues -- a narrower,
        faster check than full ERC (`sch_run_erc` in the `verification`
        toolset runs KiCad's ERC). Useful right after wiring a schematic,
        before running full ERC. Neither check is a verdict: a clean result
        here or from ERC says nothing about the board, and only verify_board
        gives one. kicad-cli runs on the project's own file, so it can write <name>.kicad_prl (KiCad's local view settings) beside it.

        Reads every sheet's raw nodes. unconnected_pins lists pins that reach no other pin, label or sheet pin, either
        on the pin or over wires (wire ends meet, or a junction, or a label of any kind or a sheet pin with no pin or no-connect marker on its point, joins a wire passing over); a dangling wire stub, a wire that only runs over a pin (in KiCad 10), or a pin stacked on it (same symbol, point and name) joins nothing, so that pin is listed (one per stack). The same pin number on another unit of a part counts as another pin.
        An invisible power_in pin of an ordinary symbol (KiCad joins it to the net of its pin name without a wire)
        is not listed only when its net on the same sheet, followed over wires and names, holds proof: a visible part pin
        not of type no_connect, another such hidden pin, a label (or a plain or global label with a name of the net), a
        sheet pin, or a no-connect marker on a power symbol of the net. A power symbol or PWR_FLAG alone, touching or
        wired, proves nothing. A hidden pin of another type and a pin with an alternate function selected are no proof,
        so the hidden pin is listed although ERC may accept it.
        A pin with a no-connect marker on it, or open with one at a wire end, corner or junction its wires lead to (or an electrical type no_connect) is not a finding and is listed
        apart in no_connect_pins (via says which; attached: true says the marked pin also reaches another pin,
        label or sheet pin). A do-not-place symbol (dnp) whose library symbol is embedded is read like any other and its entries say
        dnp: true, because ERC flags its open pins. A symbol whose library symbol is not embedded in its sheet file cannot
        be read raw: its pins are the kicad_tools records, without the readings above, and those records leave out
        do-not-place symbols, so their open pins are not listed although ERC flags them. connection_issues has possible_floating_wire for a wire end
        that touches no pin, sheet pin, label, junction, no-connect marker, second wire end, directive label or bus entry reaching a bus
        (also where the project's ERC is set to ignore such ends); its description
        says whether the end lies on the middle of another wire (a junction is missing there).
        connection_issues also has read_differently_by_kicad_11 (severity warning): KiCad 11 (measured with 11.0.0-rc1; the
        final release may differ) joins what lies on the middle of a wire (a pin, a wire end, a bus entry, a label on a pin), KiCad
        10 only at ends and junctions, so the same drawing can be another circuit there. Where the sheets have such a point,
        kicad-cli 10 reads a scratch copy with a junction dot at each and an entry is given only when the netlist changes:
        nets (kicad_10 and kicad_11: net names with their pins), sheet, position, places and what to do. More than one
        place gets a run each up to 8 places, above that they are listed together. It changes no status.
        kicad_11_reading_not_checked says what could not be read or compared (kicad-cli 10 is needed). Power symbols
        (library symbol flagged power, whatever the library's name) are never in missing_from_netlist.
        Every entry's sheet is "" for the root sheet and the path of its sheet file relative to the root's folder, with
        forward slashes ("a/power.kicad_sch"), so two sheet files with one base name in different folders stay apart. A
        kicad_tools record that names only a base name two sheet files share is attributed to neither; when it could
        matter (a missing_from_netlist entry, an issue other than possible_floating_wire, or a pin of a symbol whose
        library symbol is not embedded) the status is incomplete and the reason names the base name.
        readability: a warning beside this result, never part of its status: verdict, counts and worst places of
        check_schematic_readability for this sheet and those below it.
        """
        from boardproof import schematic_readability

        out = _connectivity_of(sch_path)
        if Path(sch_path).is_file():
            out["readability"] = schematic_readability.readability_note(sch_path)
        return out

    @_read_only
    def check_project(sch_path: str, root_sch: str | None = None, checks: list[str] | None = None, detail: bool = False) -> dict:
        """Read-only, in one call over the whole sheet tree: check_connectivity and KiCad's ERC of every sheet,
        grouped per sheet, with counts per sheet and in total. It writes nothing and takes no write lock (the connectivity engine, which writes a
        netlist beside its input, and kicad-cli ERC, which writes a .kicad_prl there, both run on a scratch copy of the
        tree that also holds the libraries the project's sym-lib-table and fp-lib-table name under ${KIPRJMOD}, so ERC
        sees the same libraries as on the real folder; a row that leaves the project folder, a link or junction below a row (never followed),
        a row naming the variable in a form not read, or a copy past a bound of 2000 files, 2000 directories or 200 MB, or a library that cannot be read (an OS error), is listed under library_problems and makes covered false);
        it is not a verdict on the board (only verify_board gives one).

        sch_path: any sheet of the project; the check always starts at the project's root sheet (root_sch,
        optional when sch_path is the root or the only .kicad_pro of its folder names it) and follows the
        sheet symbols, then the further top-level sheets the project file names (top_level_sheets_read; one that cannot be
        read is named under top_level_sheets_not_read and makes status incomplete). checks: a non-empty list drawn from "connectivity" and "erc"; omitted, both. The
        connectivity part is check_connectivity's own engine run once over the tree; the ERC part is ONE
        kicad-cli ERC run on the root sheet (all severities), whose report is split per sheet, so the
        cost does not grow with the number of sheets.

        The result: sheets, one entry per sheet file with uses (how often a parent uses it), connectivity
        (unconnected_pins, no_connect_pins, connection_issues, missing_from_netlist, each with its count) and
        erc (violations, each with its sheet_path such as "/Connectors/" and the KiCad severity and type, count and
        by_severity; a sheet file used twice lists the violations of every use, as KiCad reports them; kicad-cli files the findings of several
        checks (library symbol, footprint link, footprint filter, off-grid and others) under the root sheet whatever sheet holds the
        item, so each finding is listed under the sheet file that holds its item, read from the sheet files: sheet_status "remapped"
        (sheet_path is then the corrected use and sheet_reported kicad-cli's), "ambiguous" (the file is used more than once, sheet_path stays
        as reported, sheet_candidates lists the uses, none is picked) or "unresolved" (item not found, kept where kicad-cli filed it), each
        with a sheet_note; erc_sheet_check counts them);
        totals (sheets, unconnected_pins, no_connect_pins, connection_issues, missing_from_netlist,
        erc_violations, erc_by_severity); root and unreferenced_sheets. Totals and every count are always the full numbers. Without detail (the default) a status ok answer cuts, per sheet, unconnected_pins, connection_issues, missing_from_netlist and the non-error ERC violations to the first 20 (name_truncated: true says so), counts no_connect_pins only (no_connect_count), and never cuts an error-severity violation; detail=true lists every item. A status incomplete answer is never cut.

        Nothing is dropped silently. A sheet that cannot be loaded (missing, unparseable, cyclic or outside
        the project) is listed in sheet_problems and makes covered false and status incomplete: with such a
        sheet the connectivity part is not run (checks_not_run says why, as check_connectivity refuses an
        incomplete tree) while the ERC part is still run and reported. A finding that cannot be attributed
        to one sheet file (a base name shared by two files) is listed under connectivity_unattributed and an
        ERC sheet that matches no sheet file under erc_unmapped, both counted in totals; a sheet use that the
        ERC report lacks is marked reported false (erc_unreported_paths). parts_with_disagreeing_order_numbers counts the parts whose order-number or maker-number
        fields differ or hold a brace (order_field_disagreements lists them; null with order_field_check_incomplete: not all were read).
        no_findings is true only when
        covered is true, both checks ran (checks omitted) and nothing was found; covered true means every sheet loaded and every requested check ran, and an ERC run that failed never gives no_findings.

        Out-of-page note (issue 198, always, whatever checks asks for, read from the sheet files): every sheet entry has
        outside_page: the objects of that sheet file that do not lie wholly inside its own paper (page_mm, count, by_kind,
        listed with kind, uuid, label and box in mm, origin at the page's top left corner, at most 50 listed and truncated
        says so), severity warning, and not_measured, what the box does not cover (a text, label or note is measured by its
        anchor point only, not the extent of its words; image size; text box rotation; the drawing sheet's border margin).
        totals.outside_page is the sum. Any object outside a page makes no_findings false; status, ok and covered are not
        changed by it. checked false, with a reason (and the objects under unmeasured), means the sheet's paper is not one
        KiCad reads or an object could not be measured: such a sheet is never read as inside its page, and no_findings is false.
        Bring notes back with move_text, remove them with delete_text, or change the paper with set_paper.

        Pin-on-wire count (issue 262, always, read from the sheet files): every sheet entry has pin_on_wire {severity
        warning, count}, the number of visible pins with no stub of 1.27 mm to the rail (on the middle of a wire, at a node of two or more wire ends,
        or at the end of a shorter stub that meets a rail), and totals.pin_on_wire is the sum;
        a count above 0 makes no_findings false. The pins are listed by find_overlaps with kinds ["pin_on_wire"].
        Short-stub count (issue 265, same shape): short_stub_to_power {severity warning, count} per sheet and in totals, the
        pins with a power symbol under 1.27 mm of wire away; listed by find_overlaps with kinds ["short_stub_to_power"].
        Label count (issue 523, same shape): label_on_pin, the labels on a pin or under 1.27 mm of wire from one; propose_label_stubs moves them.
        Pin-on-pin count (issue 265): pin_on_pin {severity warning, count} per sheet and in totals, listed by find_overlaps with
        kinds ["pin_on_pin"]; a count above 0 makes no_findings false.

        ERC settings (when checks has erc): lowered_checks names every ERC check the project puts below KiCad's default, the
        weakened cells of the pin conflict map included, and makes no_findings false; off_by_default names the checks KiCad
        leaves off itself and leaves no_findings as it is. A report or project file that cannot be read makes status incomplete.
        totals.excluded_count counts the findings the user excluded; they are listed, marked excluded.

        3D model paths (issue 648, whatever checks asks for, when a .kicad_pcb lies beside the root sheet under its name; without one there
        is no model_paths): model_paths lists the (model ..) paths of the board that KiCad does not find, each path in one list with its
        reason and footprints: may_be_replaced (a .wrl path for which kicad-cli may draw a STEP file of the same name: files, which says when
        it is not known which one, state is unresolved or not_checked), unresolved (no file, the model is left out) and not_checked (it
        cannot be told, for example a path variable nobody defines). replacement_search_gaps names what KiCad also searches for such STEP
        files and this check did not (a folder it cannot tell, a linked folder): there may be more of them. all_resolved false comes with a warning: a 3D
        picture of the board is not reliable, and kicad-cli pcb render does not say so. A 2D plot is not affected. Lists are cut to 20
        without detail (never in a status incomplete answer). totals.model_paths_unresolved, model_paths_not_checked and model_paths_may_be_replaced count the paths; any above 0, or a board that cannot
        be read, makes no_findings false and changes neither status, ok nor covered. Only the path is checked, not the content of the file.
        library_model_paths (issue 719, when the project has a footprint library) checks the same way the models of every footprint in the
        .pretty libraries of the project (not those in *-backups, version control,
        cache or virtualenv folders), per library and footprint: unresolved and not_checked. libraries_not_checked names what was
        not read (a library outside the folder, a table that cannot be read); all_resolved false makes no_findings false.
        totals.library_model_paths_unresolved and library_model_paths_not_checked count them. propose_library_model_paths changes one.

        Refusals: file_not_found, root_not_found, parent_not_in_tree, invalid_spec (checks), and a root sheet
        that cannot be loaded at all (sheet_tree_incomplete). check_connectivity and sch_run_erc stay for a
        single sheet or file; sch_run_erc runs ERC on one file of the project.
        """
        from boardproof import project_check

        return project_check.check_project(sch_path, root_sch, checks, check_connectivity, detail)

    @_read_only
    def check_schematic_style(
        sch_path: str, root_sch: str | None = None, rules: list[str] | None = None, thresholds: dict[str, Any] | None = None, detail: bool = False,
    ) -> dict:
        """Read-only house-style check of every sheet of the project in one call, from the root sheet: page, text size, notes,
        overlaps, frame, reference numbers, mandatory fields, ground symbols, labels and sense nets. It writes nothing in the project
        (sense_net_join runs one kicad-cli netlist export on a scratch copy). A style aid:
        it says nothing about ERC (check_project), the netlist or the board (only verify_board gives a verdict on a board).

        sch_path: any sheet of the project; root_sch: the root sheet, optional when sch_path is the root or the only .kicad_pro of
        its folder names it; a sheet with a .kicad_pro of its own name is read as a project of its own, also when a parent uses it, so
        pass the parent's root for the whole project. rules: a non-empty list drawn from the names below; omitted, all. thresholds: an object that replaces
        any of the values in brackets, for example {"paper": "A3", "max_note_lines": 5}. detail: true lists every finding; by
        default the first 50 are listed and the counts are always the full numbers.

        paper_size: the page is not paper ("A4"), in either orientation.
        text_size: a drawn text is smaller than min_text_mm (1.27) in height or width: labels, free texts, text boxes, tables, visible
        properties, sheet pins, and the pin numbers, pin names and texts of a library symbol (one finding per symbol).
        sheet_note: a note has more than max_note_lines (3) lines, a line longer than max_note_line_chars (60), a match of
        ticket_patterns (#12, ticket 12, issue 12, jira 12, bug 12) or a chained calculation (V = 0.8*(1+R1/R2) = 3.3); problems names which.
        A note is a text box (its lines as wrapped, estimated) or a free text with the texts stacked under it at most one text height
        apart, so a column of texts beside pins can count as one note; texts turned by 90 degrees are judged one by one, tables not at all.
        overlap: the kinds symbol_symbol, text_text, text_symbol, text_wire, label_over_own_symbol, text_over_pin_text,
        text_over_own_graphics and pin_on_pin of find_overlaps, which describes them. not_checked names the item kinds it does not compare.
        outside_page: an item beyond the drawing frame or the paper edge: what find_overlaps reads, and wires, buses, junctions,
        no-connect markers, shapes, text boxes, tables, visible Footprint, Datasheet and Description fields and the texts of labels and
        directive labels. frame_margin_mm (null: 10 mm, the default drawing sheet's; a project with its
        own drawing sheet needs the number, else the rule is not measured).
        reference_block: the parts of one sheet use do not share one block of block_size (100) numbers (outside_block), two sheet uses
        share a block (block_shared), or a reference does not end in a number (no_number). The block of a sheet is the one most of its parts are in;
        1 to 99 is a block too. A multi-unit part counts on the first sheet it is on.
        mandatory_fields: a part lacks one of mandatory_fields (Footprint, Datasheet, Source, License, LCSC), or it is empty, blank or
        ~; Source must also name a version (a digit). DNP parts are read; power symbols and parts marked off board are not, nor LCSC on a
        part marked not in the BOM.
        ground_alignment: the ground symbols of one group lie on different Y (more than ground_y_tolerance_mm, 0). A group is the
        parts joined by wires; names, power symbols and sheet symbols join no group. A ground symbol is a power symbol whose Value
        matches ground_patterns (GND, AGND, VSS, Earth, Chassis and the like).
        local_label_in_block: one local label name on two wired pieces of one group (basis same_group), or on two pieces at most
        label_near_mm (25.4) apart of which one hangs on a single part (lone_part_nearby). Labels on bus members are exempt.
        sense_net_join: a net that carries a sense name (sense_patterns: SENSE, SNS, KELVIN, CSP and the like) and a supply or ground name
        (a power symbol, or a label matching power_patterns) with no net tie between them (no_net_tie), or two net ties between the
        same two nets (several_net_ties). A net tie is a symbol whose library name or Footprint matches net_tie_pattern. Nets are
        followed across sheets and compared with the pins and net names of kicad-cli's netlist; a difference makes the rule incomplete.
        Only named nets can be judged: measured.sense_nets lists the sense names found on wires. When no label, sheet pin,
        supply symbol or bus member can be a sense name, this rule has nothing to judge and kicad-cli is not run.
        Patterns are regular expressions, letter case ignored except in ticket_patterns. A net or supply name is judged whole, a slash
        read as an underscore, and each side of a slash is also judged alone; in a sense name a dot also counts as an underscore.
        With the default sense_patterns CSN counts only beside its CSP (the same whole name with P for N); alone it is a chip select.

        Returns counts (per rule), sheets (per sheet file: uses, findings, by_rule, measured), findings (rule, sheet, uuid, at in mm
        from the raw file, message, fix, and the numbers behind it), findings_count, findings_truncated, thresholds as used,
        not_measured and not_checked. status is incomplete, and no_findings false, as soon as anything could not be measured: a sheet that
        is missing or does not parse, a further top-level sheet that the project file names, a child sheet without a .kicad_pro of its own name given as root_sch, a project file that cannot be read, an
        item with an unreadable coordinate or of an unknown kind, a symbol whose library symbol is not in the sheet or that has the legacy
        convert token, a reference KiCad may read differently, an image (overlap, outside_page), a bus entry or bus name off a bus, or a label where a wire meets a bus
        (ground_alignment, local_label_in_block, sense_net_join), a label with a text variable (the last two), a bus that crosses
        sheets or has two names, a sense or supply net without a pin in the netlist, and a netlist that differs or cannot be exported
        (sense_net_join, unless it has nothing to judge). not_measured lists each with sheet, rule (* is every rule), reason and uuids; the findings of what was read are
        still listed. no_findings is true only when nothing was found and nothing is in not_measured.
        Refusals: invalid_spec, file_not_found, root_not_found, parent_not_in_tree, sheet_tree_incomplete (the root does not load).
        """
        from boardproof import sheet_style

        return sheet_style.check_schematic_style(sch_path, root_sch, rules, thresholds, detail)

    @_read_only
    def check_schematic_readability(sch_path: str, root_sch: str | None = None, detail: bool = False) -> dict:
        """Read-only: can a person follow the drawing? Grades every sheet of the project from its root. Run it as the last
        step of drawing; ERC does not answer this. sch_path: any sheet of the project; root_sch: the root sheet,
        optional when sch_path is the root or the only .kicad_pro of its folder names it. detail: true lists every finding.

        Errors (severity error, in counts; they make passed false): symbol_overlap, text_overlap and outside_page, as
        find_overlaps finds them (text boxes are estimates),
        wire_not_orthogonal, wire_off_grid (1.27 mm), net_unlabelled_between_blocks (a long net with no label),
        value_not_visible, model_name_not_visible. One warning (does not change passed, fix it too): label_only_wiring (most
        connected pins are joined by a label and no wire, many to a near pin: draw the wires).

        status incomplete and passed false when something should have been judged and could not (not_measured: a missing or
        unreadable sheet, a text variable, a text box, table or image, an unknown item). compared says what each rule looked
        at; anything else was not checked (for example a power symbol drawn across a part), so a passed answer is not a good
        drawing: also open a render (render_region). Says nothing about ERC, the netlist or a board (only verify_board gives a
        verdict on a board). Writes nothing.
        Refusals: file_not_found, root_not_found, parent_not_in_tree, sheet_tree_incomplete.
        """
        from boardproof import schematic_readability

        return schematic_readability.check_schematic_readability(sch_path, root_sch, detail is True)

    @_read_only
    def diff_schematic(
        before: str, after: str | None = None, before_revision: str | None = None, after_revision: str | None = None,
        root_sch: str | None = None, after_root_sch: str | None = None, limit: int = 200,
    ) -> dict:
        """Read-only: what changed between two states of a schematic project: symbols added, removed, changed
        and moved, per sheet file, and nets added, removed, renamed and with other pins, for the whole project. Use it to review a rework or to see what
        a branch changed without reading thousands of lines of text diff. It writes nothing the caller owns: a state read
        from a git revision is rebuilt in a scratch folder from the object database (nothing is checked out, no working
        file or index is touched), and kicad-cli's netlist of each state runs on a scratch copy.

        Two states, in one of these forms. before + after: two sheet files of two projects (or two copies). before +
        before_revision (and optionally after_revision): the same project at a git revision against its working files (or
        against another revision); the project folder must be inside a git repository and the path must exist in the
        working tree. before is any sheet of the project; the comparison always starts at each state's root sheet
        (root_sch for before, after_root_sch for after, found the way check_project finds it when omitted).
        limit (1 to 5000, default 200) caps each listing; the counts are never capped.

        Symbols are read from the raw sheet files. Within one sheet file a symbol is matched by its uuid, the rest by
        reference and unit; a key that occurs twice is never paired by guess. changed lists, per symbol, each field that
        differs (reference, lib_id, unit, value, footprint, dnp, on_board, mirror, uuid and every other property as
        "property:<name>", with before and after). moved lists symbols whose position or rotation differs by more than
        0.001 mm or degrees (from and to as the raw (at ...) reads, distance_mm, largest first), with the largest move
        in each sheet and in the totals. A symbol that moved to another sheet file shows as removed on one and added
        on the other; a renamed sheet file shows as a removed and an added sheet.

        Nets are read from the kicad-cli netlist of each state. renamed: the same pins under another name (a net with no
        pins is never paired); members_changed: the same name with pins added or removed; added and removed carry their
        pins and an auto flag for the generated Net-(...) names; a generated name that only follows a renumbered reference is not a rename (nets.auto_renamed counts them). Pins of a symbol whose reference changed are translated
        first, so a renumbered part is not a net change (reference_changes lists the translation). Each net carries the
        sheet_path its name starts with ("/Connectors/"; "" for a global or power net) and nets.by_sheet_path counts per
        path. Nets are those of the whole project: a net is not a sheet file. A named net that now carries a generated
        Net-(...) name (it lost its label or power symbol) is a removal and an addition, not a rename.

        A state that does not load (parse error, missing or cyclic sheet, a revision that does not name a commit, a root
        sheet absent at the revision, git missing) is reported under states with its reason; nothing is compared then and
        the result is status incomplete, ok false, compared false. A netlist that fails is checks_not_run.nets: the symbol
        part is still given, status is incomplete. no_symbol_or_net_differences is true only when both states loaded, the
        netlist ran and no symbol and no net differs; it does NOT mean the two sheets are the same: only symbols and nets
        are compared, never labels and texts (except through the nets they change), wires and junctions (likewise), sheet
        symbols and their pins, no-connect markers, graphics, the title block, the paper or the project file (not_compared
        lists them in every result). It compares what the files say, not whether either state is correct: it is no verdict on a board
        (only verify_board gives one) and no ERC.

        Refusals: file_not_found, root_not_found, invalid_spec (limit, revision), nothing_to_compare (the two states are
        the same path and the same revision).
        """
        from boardproof import schematic_diff

        return schematic_diff.diff_schematic(before, after, before_revision, after_revision, root_sch, after_root_sch, limit)

    # add_symbols/add_wires/add_junctions/add_labels/assign_footprints/
    # fix_annotation all mutate the schematic file (.write()/run_*
    # rewrite it) -- destructive in the sense of overwriting prior file
    # content (assign_footprints and fix_annotation copy every sheet to
    # backup_dir under the system temp directory first, outside the project), not
    # idempotent (re-adding the same symbols/wires would duplicate them),
    # and purely local (no network/external-entity interaction).
    _MUTATING_LOCAL = {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    }
    _READ_ONLY_LOCAL = {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    # Every function defined in `build` is a tool (issue 147), except a leading-underscore helper (issue 447): collected here, so a new tool is one new
    # `def` and is not added to any list. `@_read_only` marks the read-only ones; the others are writing
    # tools and need a write-guard case (tests/tool_cases/) and a ratchet entry (tests/ratchets.d/).
    tools = _tool_functions(locals())
    for tool_fn in tools:
        if not getattr(tool_fn, "_kicad_read_only", False) and tool_fn.__name__ not in _NO_NET_NAME:
            tool_fn.__doc__ = f"{(tool_fn.__doc__ or '').rstrip()}\n\n{_CLASS_VIEW}"
    for tool_fn in tools:
        if not getattr(tool_fn, "_kicad_read_only", False) and not tool_fn.__name__.endswith("_rename_project"):  # it has its own refusal
            tool_fn.__doc__ = f"{(tool_fn.__doc__ or '').rstrip()}\n\n{_LINK_SENTENCE}"
    mutating_tools = [tool_fn for tool_fn in tools if not getattr(tool_fn, "_kicad_read_only", False)]
    read_only_tools = [tool_fn for tool_fn in tools if getattr(tool_fn, "_kicad_read_only", False)]
    for tool_fn in mutating_tools:
        mcp.add_tool(tool_fn, annotations=dict(_MUTATING_LOCAL))
    for tool_fn in read_only_tools:
        mcp.add_tool(tool_fn, annotations=dict(_READ_ONLY_LOCAL))
    return [tool_fn.__name__ for tool_fn in (*mutating_tools, *read_only_tools)]
