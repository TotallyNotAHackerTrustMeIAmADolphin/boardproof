"""Set the title block of a board (``.kicad_pcb``) as one propose/confirm pair (issue 722).

``propose_board_title_block`` (dry run) takes the fields to set and, if asked, those of the root sheet;
``confirm_board_title_block`` writes exactly that onto a new board revision. Fields and their form in the file are those of a
sheet (``title_block``, GitHub issue 97). Text variables are written as they are given.

The confirm reloads the revision: every node but the title block as in the source, every field that was not named as it was,
the block exactly as proposed, KiCad's own re-save of it read back, and no DRC count above what the proposal showed. A title
block has no position, but the DRC can differ when a text variable is involved: board texts may draw a field (``${TITLE}``), and a
field whose variable a board cannot resolve is itself a finding (measured, kicad-cli 10.0.9). The proposal shows the difference.
"""

from __future__ import annotations

import shutil
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from boardproof import checkpoint, drc_compare, kicad_cli, spec_check, title_block, write_layer
from boardproof import verify_board as gate
from boardproof.drc_limits import truncated_codes
from boardproof.sheet_authoring import SheetAuthoringError

_KEYS = {*title_block.TEXT_FIELDS, "comments"}
_PENDING = checkpoint.Pending(clock=time.time)
_DRIFT = "the board or the root sheet changed since the proposal was made: re-run propose_board_title_block"
_KEPT = "nothing was written and the revision_token is still valid"
_VARIABLE_NOTE = "written as it is, not resolved; a board and a sheet can resolve a variable differently"


def _edit(root: Any, changes: dict[str, str | None], who: str) -> None:
    """Make ``changes`` in the board's title block; a block that loses its last field goes, as KiCad writes none."""
    title_block.apply_fields(root, changes, who)
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "title_block" or c.children]


def _others(root: Any) -> list[str]:
    return [write_layer.serialise(c, compact=True) for c in root.children if c.is_atom or c.name != "title_block"]


def _unnamed(root: Any, named: set[str]) -> list[str]:
    """The nodes of the title block that no change names, token for token."""
    return [write_layer.serialise(c, compact=True) for block in root.find_children("title_block") for c in block.children
            if title_block._field_name(c) not in named]  # fmt: skip


def _as_read(pcb: Path) -> dict[str, str]:
    """The title block as KiCad reads it: from its own re-save of a scratch copy."""
    with tempfile.TemporaryDirectory(prefix="boardproof-read-") as tmp:
        copy = Path(tmp) / pcb.name
        shutil.copyfile(pcb, copy)
        kicad_cli.resave(copy)
        return title_block.read_fields(write_layer.load(copy), pcb.name)


def _counts(pcb: Path) -> tuple[Counter, set[str]]:
    """KiCad's DRC as findings counted by kind and severity, and the kinds whose list KiCad cuts off."""
    report = kicad_cli.run_drc(pcb)
    for section in ("violations", "unconnected_items"):
        if not isinstance(report.get(section), list):
            raise checkpoint.NotVerified(f"KiCad's DRC report has no readable list {section}, so nothing is known about it")
    counts = Counter(f"{v.get('type')} ({v.get('severity')})" for v in report["violations"])
    if report["unconnected_items"]:
        counts["unconnected_items"] = len(report["unconnected_items"])
    return counts, set(truncated_codes(report))


def _drc(before: Path, after: Path) -> dict:
    (was, cut_was), (now, cut_now) = _counts(before), _counts(after)
    return {
        "before": dict(was), "after": dict(now), "new": dict(now - was), "gone": dict(was - now),
        "not_compared": [f"{kind}: KiCad stops listing there, so a new one may be missing" for kind in sorted(cut_was | cut_now)],
    }  # fmt: skip


def _project_copy(src: Path, dest: Path, out_dir: Path) -> Path:
    return checkpoint.copy_project(src, dest, outputs=(out_dir.name,), max_bytes=gate._MAX_COPY_BYTES)


def _given(fields: Any, warnings: list[dict]) -> dict[str, str | None]:
    if fields is None:
        return {}
    if not isinstance(fields, dict) or set(fields) - _KEYS:
        raise SheetAuthoringError("invalid_spec", f"fields must be an object with keys from {sorted(_KEYS)}, got {fields!r}{spec_check.hint(fields, _KEYS)}")
    return title_block.field_changes(fields, "fields", warnings)


def _from_sheet(root_sheet: Path, warnings: list[dict]) -> dict[str, str | None]:
    """Every field the root sheet states, checked as a given one is."""
    if not root_sheet.is_file():
        raise SheetAuthoringError("file_not_found", f"root sheet not found: {root_sheet}; pass schematic_path")
    sheet = write_layer.load(root_sheet)
    if sheet.name != "kicad_sch":
        raise SheetAuthoringError("invalid_spec", f"{root_sheet.name} is not a schematic sheet")
    return {name: title_block._text(text, f"root sheet {name}", warnings) for name, text in title_block.read_fields(sheet, root_sheet.name).items()}


def _rows(before: dict[str, str], want: dict[str, str], given: dict, copied: dict, copying: bool) -> list[dict]:
    rows = []
    for name in title_block.FIELD_ORDER:
        source = "fields" if name in given else "root_sheet" if name in copied else None
        old, new = before.get(name), want.get(name)
        if source is None and not (copying and old is not None):
            continue
        action = ("kept_the_root_sheet_states_none" if source is None else "unchanged" if old == new
                  else "removed" if new is None else "added" if old is None else "changed")  # fmt: skip
        row = {"field": name, "old": old, "new": new, "action": action}
        if source:
            row["from"] = source
            if "${" in (new or ""):
                row["text_variable"] = _VARIABLE_NOTE
        rows.append(row)
    return rows


@drc_compare.names_checks_off(warnings=True, links=True)
@checkpoint.reads_before_issue
def propose_board_title_block(
    pcb_path: str | Path, fields: dict | None = None, copy_from_root_sheet: bool = False, schematic_path: str | Path | None = None,
    output_dir: str | Path | None = None,
) -> dict:  # fmt: skip
    """Dry run: each field old and new, and KiCad's DRC before and after. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    if schematic_path is not None and not copy_from_root_sheet:
        return {"status": "refused", "revision_token": None, "reason": "schematic_path is read only with copy_from_root_sheet"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_title_block")
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the new board revision"):
        return {"status": "error", "reason": problem}
    root_sheet = Path(schematic_path) if schematic_path else src.with_suffix(".kicad_sch")
    checkpoint.mark_file(root_sheet)
    seen, note = checkpoint._design_hash(src), checkpoint.composite_hash(src)[1]
    board_hash = checkpoint._digest(src)
    warnings: list[dict] = []
    try:
        given = _given(fields, warnings)
        sheet_hash = checkpoint._digest(root_sheet) if copy_from_root_sheet else None
        copied = _from_sheet(root_sheet, warnings) if copy_from_root_sheet else {}
        if copy_from_root_sheet and root_sheet.resolve() != src.with_suffix(".kicad_sch").resolve():
            warnings.append({"code": "root_sheet_not_checked",
                             "note": f"the fields are those of {root_sheet.name}, as named; that it is the project's root sheet was not checked"})
        asked = {**copied, **given}
        if not asked:
            why = f"{root_sheet.name} states no title block field" if copy_from_root_sheet else "name a field in fields, or set copy_from_root_sheet"
            return {"status": "refused", "revision_token": None, "reason": f"nothing to set: {why}"}
        root = write_layer.load(src)
        if root.name != "kicad_pcb":
            return {"status": "refused", "revision_token": None, "reason": f"{src.name} is not a board; set_title_block sets the sheets"}
        before = title_block.read_fields(root, src.name)
        changes = {name: text for name, text in asked.items() if before.get(name) != text}
        want = {name: text for name, text in {**before, **changes}.items() if text is not None}
        rows = _rows(before, want, given, copied, copy_from_root_sheet)
        if not changes:
            return {"status": "nothing_to_do", "revision_token": None, "reason": "every named field already is as asked", "fields": rows}
        with tempfile.TemporaryDirectory(prefix="boardproof-board-title-") as tmp:
            old = _project_copy(src, Path(tmp) / "before", out_dir)
            edited = _project_copy(src, Path(tmp) / "after", out_dir)
            _edit(root, changes, src.name)
            write_layer.save(root, edited)
            if (read := _as_read(edited)) != want:
                return {"status": "refused", "revision_token": None, "reason": f"KiCad would read the title block as {read!r}, not {want!r}"}
            drc = _drc(old, edited)
        payload = {"out_dir": str(out_dir), "changes": changes, "want": want, "drc": drc, "fields": rows, "board_hash": board_hash}
        token = _PENDING.issue(src, payload, extra_files=(root_sheet,) if copy_from_root_sheet else ())
    except SheetAuthoringError as exc:
        return {"status": "refused", "revision_token": None, "code": exc.code, "reason": str(exc)}
    except (checkpoint.NotVerified, checkpoint.Refused) as exc:
        return {"status": "incomplete", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - unreadable, or KiCad did not run: no proposal
        return {"status": "incomplete", "reason": f"could not plan the title block: {exc}"}
    if checkpoint._design_hash(src) != seen or (copy_from_root_sheet and checkpoint._digest(root_sheet) != sheet_hash):
        _PENDING.spend(token)
        return {"status": "incomplete", "reason": f"the project changed while the proposal was made{f' ({note})' if note else ''}: propose again"}
    return {
        "status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name), "fields": rows,
        **({"root_sheet": str(root_sheet)} if copy_from_root_sheet else {}),
        **({"warnings": warnings} if warnings else {}),
        "drc": drc,
        "note": "creates a new board revision; the original is untouched. Call confirm_board_title_block to apply.",
    }  # fmt: skip


def _write(src: Path, entry: dict, tmp: Path) -> dict:
    pcb = _project_copy(src, tmp, Path(entry["out_dir"]))
    if checkpoint._digest(pcb) != entry["board_hash"]:  # changed after the token was checked
        raise checkpoint.Failed("error", _DRIFT, note="nothing was written; the proposal is stale and its revision_token is spent", stale=True)
    root = write_layer.load(pcb)
    named = set(entry["changes"])
    state = {"pcb": pcb, "src": src, "others": _others(root), "unnamed": _unnamed(root, named)}
    _edit(root, dict(entry["changes"]), pcb.name)
    write_layer.save(root, pcb)
    return state


def _verify(state: dict, entry: dict) -> dict:
    """From a fresh parse and from KiCad: see the module's head."""
    pcb: Path = state["pcb"]

    def check(item: str, expected: Any, actual: Any) -> None:
        if expected != actual:
            raise checkpoint.NotVerified(f"CRITICAL: {item} is not as proposed", [checkpoint.mismatch(pcb.name, item, expected, actual)])

    fresh = write_layer.load(pcb)
    check("everything but the title block", state["others"], _others(fresh))
    check("a field that was not named", state["unnamed"], _unnamed(fresh, set(entry["changes"])))
    check("the title block", entry["want"], title_block.read_fields(fresh, pcb.name))
    check("the title block as KiCad reads it", entry["want"], _as_read(pcb))
    with tempfile.TemporaryDirectory(prefix="boardproof-board-title-") as tmp:
        drc = _drc(_project_copy(state["src"], Path(tmp) / "before", Path(entry["out_dir"])), pcb)
    if more := Counter(drc["new"]) - Counter(entry["drc"]["new"]):
        raise checkpoint.NotVerified(f"KiCad's DRC reports findings that the proposal did not show: {dict(more)}",
                                     [checkpoint.mismatch(pcb.name, f"DRC {kind}", "absent, or shown in the proposal", n) for kind, n in more.items()])  # fmt: skip
    return {"fields": entry["fields"], "drc": drc}


@drc_compare.names_checks_off(warnings=True, links=True)
def confirm_board_title_block(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal onto a new board revision, verified before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the new board revision"):
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=lambda tmp: _write(src, entry, tmp), verify=lambda tmp, state: _verify(state, entry), success="applied",
        before_verified="the title block failed before a revision was verified", note=_KEPT,
    )  # fmt: skip
    if built.get("stale") or built["status"] == "applied":
        _PENDING.spend(revision_token)
    if built["status"] == "applied":
        built["output_pcb"] = str(out_dir / src.name)
        built["note"] = "only the named title block fields changed. This is no verdict on the board: only a verify_board PASS is one."
    return built
