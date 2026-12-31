"""Create sub-sheets and insert hierarchical sheet symbols (GitHub issue 75).

Two batch operations for the schematic toolset, kept out of ``toolsets/schematic.py``:

- ``create_sheets``: new empty ``.kicad_sch`` files inside an existing project, in the file version of
  its root sheet (issue 679): an older KiCad leaves out a sheet of a newer version without an error.
  A new sheet is unreferenced until a sheet symbol points at it, so the result says so and the
  sheet-tree walk's other findings (a missing, unparseable or cyclic sheet) refuse the call.
- ``add_sheet_symbols``: one ``(sheet ...)`` node per spec in a parent sheet, referencing a
  sheet created above, with its sheet pins; and the matching ``(hierarchical_label ...)``
  nodes in the child, so both sides name the same pins in the same direction.

Decision 1 (docs/ARCHITECTURE.md): nothing here edits KiCad text. Nodes are built from typed
atoms (``write_layer.string/symbol/number``) on ``kicad_tools``' low-level ``SExp`` tree, and every
file is saved with ``write_layer.save`` (parse check by kicad-cli, a reload self-check, then
``os.replace``). Verification after the write (decision 4): the sheet-tree walk must be whole,
kicad-cli's ERC of the result may show no violation type that the project did not already show
(besides the dangling pins and labels the new interface has by construction), and kicad-cli's
netlist export must see every new sheet. A failed check restores the files this call changed.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import os
import re
import shutil
import tempfile
import unicodedata
import uuid
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import _self_check, checkpoint, kicad_cli, sheet_tree, spec_check, whole_sheets, write_layer

SCHEMATIC_VERSION = 20260306  # what KiCad 10.0 writes; measured with `kicad-cli sch upgrade`
# the first schematic file version whose KiCad reads the token (its parsers at 6.0.11, 7.0.11, 8.0.9 and 9.0.0, and sch_file_versions.h)
SHEET_INSTANCES_SINCE = 20221110  # (instances ..) in a sheet symbol
VERSION_8 = 20231120  # (generator_version ..) in the file, (fields_autoplaced yes) instead of (fields_autoplaced)
SHEET_FLAGS_SINCE = 20240602  # (exclude_from_sim ..), (in_bom ..), (on_board ..) and (dnp ..) in a sheet symbol
GENERATOR = "eeschema"
GENERATOR_VERSION = "10.0"
GRID = 1.27  # KiCad's default connection grid, in mm
# characters no label text may hold: every line break, tab, DEL, the Unicode line separators and every Unicode format
# character (category Cf, see has_label_break). Measured (kicad-cli 10.0.7 netlist): U+2028, U+2029, U+0085, DEL and
# the Cf characters U+200B, U+200E, U+200F, U+2060 and U+FEFF stay verbatim in the net name, an invisible distinct net
LABEL_BREAKS = frozenset("\t\r\n\x0b\x0c\x1c\x1d\x1e\x1f\x7f\x85  ")


def has_label_break(text: str) -> bool:
    """True when text holds a LABEL_BREAKS member, any C0 control (below U+0020) or a Unicode format character (category Cf)."""
    return any(ch in LABEL_BREAKS or ch < " " or unicodedata.category(ch) == "Cf" for ch in text)


PIN_DIRECTIONS = ("input", "output", "bidirectional", "passive")
SIDES = ("left", "right", "top", "bottom")
DEFAULT_SIDE = {"input": "left", "output": "right", "bidirectional": "left", "passive": "left"}
# sheet-pin angle by border: how KiCad writes (at x y angle) for a pin on that edge
_PIN_ANGLE = {"left": 180, "right": 0, "top": 90, "bottom": 270}
DEFAULT_WIDTH = 30.48
LABEL_X = 25.4
LABEL_Y = 25.4
LABEL_STEP = 2.54
# ERC types the new interface has by construction (measured, kicad-cli 10.0.7): each sheet pin that
# nothing is wired to is one pin_not_connected, each hierarchical label of a newly referenced sheet that
# nothing is wired to is one label_dangling. More of them than that, or any other new type, fails the insert.
EXPECTED_DANGLING_ERC = frozenset({"pin_not_connected", "label_dangling"})


class SheetAuthoringError(RuntimeError):
    """A refusal; ``code`` is machine-readable, ``details`` is the evidence."""

    cause: str | None = None  # the message without "nothing was written", where the raise site keeps them apart

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.details = details

    @classmethod
    def unwritten(cls, code: str, cause: str, advice: str = "", **details: Any) -> SheetAuthoringError:
        """A refusal that reads ``cause; nothing was written``. ``why_of`` gives the cause without that sentence."""
        made = cls(code, f"{cause}; nothing was written{advice}", **details)
        made.cause = cause + advice
        return made


_CLAIMS_NO_WRITE = re.compile(r"nothing (?:(?:was|is|has been) )?(?:written|changed|moved|saved)", re.IGNORECASE)


def why_of(refused: str | BaseException) -> str:
    """Why something was refused, for an answer of a call that may have written (issue 834): the cause, else the message.
    A text that still says that nothing was written is not passed on; only the code of the refusal is."""
    why = getattr(refused, "cause", None) or str(refused)
    if not _CLAIMS_NO_WRITE.search(why):
        return why
    code = getattr(refused, "code", None)
    return "the check was refused" + (f" ({code})" if code else "")


def refusal(exc: SheetAuthoringError) -> dict[str, Any]:
    return {"status": "incomplete", "ok": False, "code": exc.code, "reason": str(exc), **exc.details}


def put_back(originals: dict[Path, bytes | None], written: list[Path], failure: BaseException, *,
             copies: dict[Path, Path] | None = None, name: Any = None, made: dict[Path, bytes] | None = None) -> bool:
    """After a failed write of several files: give each file of ``written`` what the call found there (``originals``, read
    under its path_lock before its first write; None: the call made the file, which is removed). Every file is tried; if one
    cannot be put back, ``restore_failed`` names them all, apart those another program changed after this call wrote them
    (that change is kept), and where ``copies`` (``write_layer.keep_copies``) hold what was there. Else it returns, and the
    caller raises its own failure (issues 857, 866). It returns True when the copies are no longer needed: all are back and
    ``failure`` is no interrupt (an interrupt can follow a move that ``written`` does not name yet).
    ``made`` holds what the call put into files that ``read_guard`` does not judge (a 3D model): one that holds something
    else now was changed by another writer."""
    name = name or (lambda file: file.name)
    stuck: list[Path] = []
    foreign: list[Path] = []
    for file in written:
        try:
            if made and file in made and file.exists() and file.read_bytes() != made[file]:
                raise write_layer.FileChangedError(file)
            write_layer.restore(originals[file], file)
        except write_layer.FileChangedError:
            foreign.append(file)
        except Exception:  # noqa: BLE001 - reported below, never swallowed
            stuck.append(file)
    if (stuck or foreign) and isinstance(failure, Exception):
        parts = []
        if stuck:
            parts.append(f"these files could NOT be put back and hold the new content: {', '.join(map(name, stuck))}")
        if foreign:
            parts.append(f"these files were changed by another program meanwhile and keep that change: {', '.join(map(name, foreign))}")
        details: dict[str, Any] = {"restore_failed": [name(f) for f in (*stuck, *foreign)], "written": True}
        kept = {name(f): str(copies[f]) for f in (*stuck, *foreign) if copies and f in copies}
        if kept:
            details["old_content"] = kept
            parts.append("what was there before is in " + ", ".join(kept.values()))
        raise SheetAuthoringError(
            "restore_failed", f"the write failed ({failure}) and {'; '.join(parts)}; every other written file is as it was",
            **details) from failure
    return not (stuck or foreign) and isinstance(failure, Exception)


def kicad_cli_refusal(exc: Exception, sheet: str | Path) -> dict[str, Any]:
    """The refusal of a sheet tool whose staged check failed in kicad-cli (an unloadable sheet among others, issue 183):
    every netlist and ERC export runs on a scratch copy before the save, so nothing was written."""
    name = Path(sheet).name
    if isinstance(exc, kicad_cli.SheetsNotWholeError) and not exc.no_answer:  # kicad-cli did not run (issue 821)
        return {"status": "incomplete", "ok": False, "code": "sheet_tree_incomplete", "written": False, "sheet": name,
                "reason": f"the change to {name} could not be checked, so nothing was written: {exc}"}
    return {"status": "incomplete", "ok": False, "code": "kicad_cli_failed", "written": False, "sheet": name,
            "reason": f"kicad-cli failed while the change to {name} was being checked, so nothing was written: {exc}"}


# --------------------------------------------------------------------------- node building


def _n(name: str, *children: SExp) -> SExp:
    return SExp.list(name, *children)


def _s(value: str) -> SExp:
    return write_layer.string(value)


def _y(value: str) -> SExp:
    return write_layer.symbol(value)


def _num(value: int | float) -> SExp:
    return write_layer.number(value)


def _at(x: float, y: float, angle: int | float) -> SExp:
    return _n("at", _num(x), _num(y), _num(angle))


def _effects(justify: str | None = None) -> SExp:
    node = _n("effects", _n("font", _n("size", _num(1.27), _num(1.27))))
    if justify:
        node.append(_n("justify", *(_y(word) for word in justify.split())))
    return node


def _uuid() -> SExp:
    return _n("uuid", _s(str(uuid.uuid4())))


def file_version(root: SExp) -> int:
    """The file version of a sheet that ``write_layer.load`` read (it refuses a file without exactly one number there)."""
    return int(root.find_children("version")[0].get_float(0))


def empty_sheet(title: str | None = None, version: int = SCHEMATIC_VERSION) -> SExp:
    """A blank schematic root of file ``version``, by default as KiCad 10 writes one (``kicad-cli sch upgrade`` of a blank sheet)."""
    root = _n(
        "kicad_sch",
        _n("version", _num(version)),
        _n("generator", _s(GENERATOR)),
        *([_n("generator_version", _s(GENERATOR_VERSION))] if version >= VERSION_8 else []),
        _uuid(),
        _n("paper", _s("A4")),
    )
    if title:
        root.append(_n("title_block", _n("title", _s(title))))
    root.append(_n("lib_symbols"))
    return root


# --------------------------------------------------------------------------- checks


def _grid_ok(value: float) -> bool:
    return abs(value / GRID - round(value / GRID)) < 1e-6


def _number(spec: dict, key: str, where: str, *, required: bool = True, default: float | None = None) -> float:
    if key not in spec or spec[key] is None:
        if required:
            raise SheetAuthoringError("invalid_spec", f"{where}: '{key}' is required")
        return default  # type: ignore[return-value]
    value = spec[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SheetAuthoringError("invalid_spec", f"{where}: '{key}' must be a number, not {value!r}")
    return float(value)


def _name(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise SheetAuthoringError("invalid_spec", f"{where} must be a non-empty string without leading or trailing space, got {value!r}")
    if any(ord(c) < 0x20 for c in value) or has_label_break(value) or len(value) > 255:
        raise SheetAuthoringError("invalid_spec", f"{where} holds a control character (a line break among them) or is over 255 characters: {value!r}")
    return value


_DEVICE_NAMES = frozenset({"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))})


def _degenerate(name: str) -> str | None:
    """Why a path ``name`` cannot be a sheet file on Windows or is an empty name, or None."""
    for part in name.split("/"):
        if part == "..":
            continue  # may lead out of the project: _sheet_path checks that
        stem = part[: -len(".kicad_sch")] if part.endswith(".kicad_sch") else part
        if part.endswith(".kicad_sch") and not stem.strip(" ."):
            return f"{part!r} has an empty file name before .kicad_sch"
        if part in ("", ".") or part != part.rstrip(" ."):
            return f"{part!r} is not a usable file or folder name"
        if stem.split(".")[0].upper() in _DEVICE_NAMES:
            return f"{part!r} is a Windows device name"
    return None


def _sheet_path(parent_dir: Path, project_dir: Path, value: Any, where: str) -> Path:
    name = _name(value, where)
    if "\\" in name or name.startswith("/") or (len(name) > 1 and name[1] == ":") or not name.endswith(".kicad_sch"):
        raise SheetAuthoringError("invalid_spec", f"{where} must be a relative path with forward slashes ending in .kicad_sch, got {name!r}")
    if (why := _degenerate(name)) is not None:
        raise SheetAuthoringError("invalid_spec", f"{where}: {why}")
    target = (parent_dir / name).resolve()
    try:
        target.relative_to(project_dir)
    except ValueError:
        raise SheetAuthoringError("sheet_outside_project", f"{where} {name!r} is outside the project directory {project_dir}") from None
    write_layer.check_not_linked(parent_dir / name)  # the link itself, not what it resolves to (issue 811)
    return target


def _require_tree(root: Path) -> sheet_tree.SheetTree:
    if not root.is_file():
        raise SheetAuthoringError("file_not_found", f"root sheet not found: {root}")
    tree = sheet_tree.walk(root)
    if tree.problems:
        raise SheetAuthoringError.unwritten(
            "sheet_tree_incomplete",
            f"the sheet tree from {root.name} is incomplete: " + "; ".join(tree.problems),
            **tree.report(),
        )
    return tree


MAX_PARENTS_SEARCHED = 12


_SEEN_PROJECTS: contextvars.ContextVar[dict | None] = contextvars.ContextVar("seen_projects", default=None)


_PARSED = "parsed"  # the one key that is not a sheet's path: resolved sheet -> parsed node, for every walk of the call


@contextlib.contextmanager
def remembering_projects() -> Iterator[None]:
    """Within one call that writes at its end, ``projects_of`` answers from what ``discover_projects`` already read, and a
    sheet read by one walk is not parsed again by the next (issue 892)."""
    token = _SEEN_PROJECTS.set({_PARSED: {}})
    try:
        yield
    finally:
        _SEEN_PROJECTS.reset(token)


def parsed_memo() -> dict:
    """The parsed sheets of the call inside ``remembering_projects``, for ``sheet_tree.walk``; empty outside it."""
    seen = _SEEN_PROJECTS.get()
    return {} if seen is None else seen[_PARSED]


def projects_of(path: Path) -> dict[str, list]:
    """``discover_projects``, not asked twice within ``remembering_projects``."""
    seen = _SEEN_PROJECTS.get()
    found = None if seen is None else seen.get(path.resolve())
    return found or discover_projects(path)


def discover_projects(path: Path) -> dict[str, list]:
    """Every project around ``path``: the ``.kicad_pro`` files in its folder and in the folders above it
    (at most ``MAX_PARENTS_SEARCHED`` levels), each with the root sheet of the same name, whose sheet tree is walked.

    ``contains``: ``(root sheet, tree)`` of the projects whose tree holds ``path``; ``excluded``: root sheets
    whose tree reads whole and does not hold it; ``unreadable``: ``"root sheet: why"`` for a tree that does
    not read whole (it may hold the sheet or not: nothing is proven about it)."""
    here = path.resolve()
    contains: list = []
    excluded: list = []
    unreadable: list = []
    unread_roots: list = []
    for folder in [here.parent, *list(here.parent.parents)[:MAX_PARENTS_SEARCHED]]:
        for project in sorted(folder.glob("*.kicad_pro")):
            root = project.with_suffix(".kicad_sch")
            if not root.is_file():
                continue
            try:
                tree = sheet_tree.walk(root, parsed_memo())
            except Exception as exc:  # noqa: BLE001 - whatever the walk could not read
                unreadable.append(f"{root}: {exc}")
                unread_roots.append(root)
                continue
            if tree.problems:
                unreadable.append(f"{root}: " + "; ".join(tree.problems))
                unread_roots.append(root)
            elif here in {f.resolve() for f in tree.files}:
                contains.append((root, tree))
            else:
                excluded.append(str(root))
    found = {"contains": contains, "excluded": excluded, "unreadable": unreadable, "unread_roots": unread_roots}
    if (seen := _SEEN_PROJECTS.get()) is not None:
        seen[here] = found
    return found


def find_root(path: Path, root_sch: str | None) -> Path:
    """The project's root sheet: ``root_sch`` if given, else ``path`` itself when a ``.kicad_pro``
    of the same name sits beside it, else the one ``.kicad_pro`` in its folder, else the one project
    in the folders above whose sheet tree holds ``path`` (a child sheet in a subfolder).
    A proposal records the root's hash here, before the caller reads the tree (issue 772)."""
    root = _find_root(path, root_sch)
    checkpoint.mark_read(root)
    return root


def _find_root(path: Path, root_sch: str | None) -> Path:
    if root_sch:
        return Path(root_sch)
    if path.with_suffix(".kicad_pro").is_file():
        return path
    projects = sorted(path.parent.glob("*.kicad_pro"))
    if len(projects) == 1 and projects[0].with_suffix(".kicad_sch").is_file():
        return projects[0].with_suffix(".kicad_sch")
    found = discover_projects(path)
    if len(found["contains"]) == 1:
        return found["contains"][0][0]
    named = [str(r) for r, _t in found["contains"]]
    raise SheetAuthoringError(
        "root_not_found", f"cannot tell which sheet is the project root for {path.name}; pass root_sch"
        + (f" (several projects hold it: {', '.join(named)})" if named else "")
        + (f" (projects that do not read whole, so nothing is proven about them: {'; '.join(found['unreadable'])})" if found["unreadable"] else ""),
        candidates=named, unreadable=found["unreadable"], excluded=found["excluded"])


def _expected_verify(root: SExp):
    expected = write_layer.serialise(root, compact=True)

    def verify(written: Path) -> None:
        reloaded = write_layer.load(written)
        if write_layer.serialise(reloaded, compact=True) != expected:
            raise SheetAuthoringError(
                "write_not_verified",
                f"check reload_equals_serialised: {written.name} did not reload as the tree that was serialised: "
                + (_self_check.describe_tree_difference(root, reloaded) or "the node order or the header differs"),
                check="reload_equals_serialised")

    return verify


def _save(root: SExp, path: Path, sub_sheets: bool = True) -> None:
    write_layer.save(root, path, verify=_expected_verify(root), **({} if sub_sheets else {"sub_sheets": False}))


def _text(node: SExp, index: int = 0) -> str:
    return node.get_string(index) or ""


# --------------------------------------------------------------------------- create_sheets


def _spec_files(folder: Path, specs: Any) -> list[Path]:
    """The ``file`` of every spec as a path under ``folder``, for the lock only: a spec that is not valid is refused
    later, by the validation that needs the sheet tree."""
    if not isinstance(specs, list):
        return []
    out = []
    for spec in specs:
        name = spec.get("file") if isinstance(spec, dict) else None
        if isinstance(name, str) and name:
            out.append((folder / name).resolve())
    return out


def create_sheets(root_sch: str, specs: list[dict]) -> dict[str, Any]:
    """Create each ``{"file": "sub.kicad_sch", "title": optional}`` of ``specs`` as a new blank sheet."""
    try:
        root = Path(root_sch)
        # every file to create, for the whole call (issue 110: ``root_sch`` is not one of the tool wrapper's mutation
        # arguments, so two calls naming one new file both passed the "exists" check). The root is only read, so it is not
        # locked: a call never waits for a file above the one it writes (sheet_pins._run holds the root and then its children).
        with write_layer.path_lock(_spec_files(root.parent, specs)):
            return _create_sheets(root, specs)
    except SheetAuthoringError as exc:
        return refusal(exc)
    except write_layer.WriteLayerError as exc:
        if (locked := write_layer.as_lock_refusal(exc)) is not None:
            return locked
        return {"status": "incomplete", "ok": False, "code": exc.code, "reason": str(exc), **exc.details}


def _create_sheets(root: Path, specs: list[dict]) -> dict[str, Any]:
    if not isinstance(specs, list) or not specs:
        raise SheetAuthoringError("invalid_spec", "specs must be a non-empty list of {file, title?}")
    tree = _require_tree(root)
    targets: list[tuple[Path, str | None]] = []
    for i, spec in enumerate(specs):
        if not isinstance(spec, dict) or set(spec) - {"file", "title"}:
            raise SheetAuthoringError("invalid_spec", f"specs[{i}] must be {{file, title?}}, got {spec!r}{spec_check.hint(spec, ('file', 'title'))}")
        target = _sheet_path(root.parent, tree.project_dir, spec.get("file"), f"specs[{i}].file")
        title = spec.get("title")
        if title is not None:
            title = _name(title, f"specs[{i}].title")
        if target.exists():
            raise SheetAuthoringError("sheet_exists", f"{tree.rel(target)} already exists; nothing was written", file=str(target))
        if not target.parent.is_dir():
            raise SheetAuthoringError("invalid_spec", f"the folder of specs[{i}].file does not exist: {target.parent}")
        if any(target == other for other, _ in targets):
            raise SheetAuthoringError("invalid_spec", f"specs[{i}].file {spec['file']!r} is listed twice")
        targets.append((target, title))
    version = file_version(sheet_tree.parsed_sheet(tree, root))
    write_layer.check_writable(root, *(t for t, _ in targets))
    created: list[Path] = []
    try:
        for target, title in targets:
            _save(empty_sheet(title or target.stem, version), target)
            created.append(target)
        after = sheet_tree.walk(root)
        if after.problems:
            raise SheetAuthoringError("write_not_verified", "the sheet tree is incomplete after the write: " + "; ".join(after.problems))
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    return {
        "status": "ok",
        "created": [tree.rel(t) for t, _ in targets],
        "count": len(targets),
        "file_version": version,
        "awaiting_reference": [tree.rel(t) for t, _ in targets],
        "next": "add_sheet_symbols references each created sheet from a parent sheet; until then the sheet is unreferenced",
        **after.report(),
    }


# --------------------------------------------------------------------------- add_sheet_symbols


def _plan_pins(spec: dict, where: str, width: float, height: float) -> list[dict[str, Any]]:
    pins = spec.get("pins")
    if not isinstance(pins, list) or not pins:
        raise SheetAuthoringError("invalid_spec", f"{where}.pins must be a non-empty list of {{name, direction, side?, offset?}}")
    planned: list[dict[str, Any]] = []
    next_offset: dict[str, float] = {side: 2 * GRID for side in SIDES}
    seen: set[str] = set()
    taken: set[tuple[str, float]] = set()
    for j, pin in enumerate(pins):
        here = f"{where}.pins[{j}]"
        if not isinstance(pin, dict) or set(pin) - {"name", "direction", "side", "offset"}:
            raise SheetAuthoringError("invalid_spec", f"{here} must be {{name, direction, side?, offset?}}, got {pin!r}{spec_check.hint(pin, ('name', 'direction', 'side', 'offset'))}")
        name = _name(pin.get("name"), f"{here}.name")
        if name in seen:
            raise SheetAuthoringError("invalid_spec", f"{here}: pin name {name!r} is used twice in this sheet symbol")
        seen.add(name)
        direction = pin.get("direction")
        if direction not in PIN_DIRECTIONS:
            raise SheetAuthoringError("invalid_spec", f"{here}.direction must be one of {list(PIN_DIRECTIONS)}, got {direction!r}")
        side = pin.get("side") or DEFAULT_SIDE[direction]
        if side not in SIDES:
            raise SheetAuthoringError("invalid_spec", f"{here}.side must be one of {list(SIDES)}, got {side!r}")
        length = height if side in ("left", "right") else width
        if pin.get("offset") is None:
            offset = next_offset[side]
        else:
            offset = _number(pin, "offset", here)
        next_offset[side] = max(next_offset[side], offset + 2 * GRID)
        if not _grid_ok(offset) or not 0 < offset < length:
            raise SheetAuthoringError(
                "invalid_spec",
                f"{here}.offset {offset} must be a multiple of {GRID} mm strictly inside the {side} border (0 to {length} mm)",
            )
        if (side, round(offset, 6)) in taken:
            raise SheetAuthoringError("invalid_spec", f"{here}: another pin already sits at offset {offset} on the {side} border")
        taken.add((side, round(offset, 6)))
        planned.append({"name": name, "direction": direction, "side": side, "offset": offset})
    return planned


def _default_height(pins: list[dict]) -> float:
    left_right = [p["offset"] for p in pins if p["side"] in ("left", "right")]
    return max(4 * GRID, (max(left_right) + 2 * GRID) if left_right else 0.0)


def _geometry(where: str, label: str, value: float, *, positive: bool = False) -> None:
    if positive and value <= 0:
        raise SheetAuthoringError("invalid_spec", f"{where}.{label} {value} must be positive")
    if not _grid_ok(value):
        raise SheetAuthoringError("invalid_spec", f"{where}.{label} {value} must be a multiple of {GRID} mm (a pin off the grid cannot be wired)")


def _plan_sheet(spec: Any, i: int, parent_dir: Path, project_dir: Path) -> dict[str, Any]:
    where = f"specs[{i}]"
    allowed = {"file", "name", "x", "y", "width", "height", "pins"}
    if not isinstance(spec, dict) or set(spec) - allowed:
        raise SheetAuthoringError("invalid_spec", f"{where} must hold only {sorted(allowed)}, got {spec!r}{spec_check.hint(spec, allowed)}")
    file = _sheet_path(parent_dir, project_dir, spec.get("file"), f"{where}.file")
    name = _name(spec.get("name") if spec.get("name") is not None else Path(file).stem, f"{where}.name")
    x, y = _number(spec, "x", where), _number(spec, "y", where)
    width = _number(spec, "width", where, required=False, default=DEFAULT_WIDTH)
    _geometry(where, "x", x), _geometry(where, "y", y), _geometry(where, "width", width, positive=True)
    if spec.get("height") is None:
        provisional = _plan_pins(spec, where, width, 1e6)  # offsets only; the borders are checked below
        height = round(_default_height(provisional) / GRID) * GRID
    else:
        height = _number(spec, "height", where)
    _geometry(where, "height", height, positive=True)
    return {"file": file, "name": name, "x": x, "y": y, "width": width, "height": height,
            "pins": _plan_pins(spec, where, width, height)}


def _sheet_file_text(file: Path, parent_dir: Path) -> str:
    """The Sheetfile text for ``file`` in a sheet that lies in ``parent_dir`` (both resolved, both inside the project), with
    forward slashes. Measured (kicad-cli 10.0.9, issue 599): KiCad reads it against the folder of the sheet that holds the
    symbol, not of the root sheet, and follows ``..``, so a child above that folder is ``../name.kicad_sch``."""
    return Path(os.path.relpath(file, parent_dir)).as_posix()


def _pin_position(plan: dict, pin: dict) -> tuple[float, float]:
    x, y, w, h, o = plan["x"], plan["y"], plan["width"], plan["height"], pin["offset"]
    px, py = {"left": (x, y + o), "right": (x + w, y + o), "top": (x + o, y), "bottom": (x + o, y + h)}[pin["side"]]
    return round(px, 4), round(py, 4)  # KiCad stores nanometres; no float noise in the file


_JUSTIFY = {"left": "left", "right": "right", "top": "right", "bottom": "left"}


def sheet_node(plan: dict, rel_file: str, project: str, instance_pages: list[tuple[str, str]], version: int = SCHEMATIC_VERSION) -> SExp:
    """The ``(sheet ...)`` node for ``plan`` in a parent sheet of file ``version``, as KiCad writes one, without what the KiCad of
    that version does not read (its parser stops there): the four flags, which hold their defaults, and the ``yes`` of
    ``fields_autoplaced``. ``instances`` is written always: ``_add_sheet_symbols`` says what that means below ``SHEET_INSTANCES_SINCE``."""
    x, y = plan["x"], plan["y"]
    font = _n("font", _n("size", _num(1.27), _num(1.27)))
    node = _n(
        "sheet",
        _n("at", _num(x), _num(y)),
        _n("size", _num(plan["width"]), _num(plan["height"])),
        *([_n("exclude_from_sim", _y("no")), _n("in_bom", _y("yes")), _n("on_board", _y("yes")), _n("dnp", _y("no"))]
          if version >= SHEET_FLAGS_SINCE else []),
        _n("fields_autoplaced", *([_y("yes")] if version >= VERSION_8 else [])),
        _n("stroke", _n("width", _num(0.1524)), _n("type", _y("solid"))),
        _n("fill", _n("color", _num(0), _num(0), _num(0), _num(0.0))),
        _uuid(),
        _n("property", _s("Sheetname"), _s(plan["name"]), _at(x, round(y - 0.7116, 4), 0),
           _n("effects", font, _n("justify", _y("left"), _y("bottom")))),
        _n("property", _s("Sheetfile"), _s(rel_file), _at(x, round(y + plan["height"] + 0.5884, 4), 0),
           _n("effects", font, _n("justify", _y("left"), _y("top")))),
    )
    for pin in plan["pins"]:
        px, py = _pin_position(plan, pin)
        node.append(_n("pin", _s(pin["name"]), _y(pin["direction"]), _at(px, py, _PIN_ANGLE[pin["side"]]),
                       _uuid(), _effects(_JUSTIFY[pin["side"]])))
    node.append(_n("instances", _n("project", _s(project),
                                   *(_n("path", _s(path), _n("page", _s(page))) for path, page in instance_pages))))
    return node


def label_node(name: str, direction: str, side: str, x: float, y: float) -> SExp:
    """The hierarchical label in the child that meets the sheet pin ``name``: same name, same direction."""
    facing_left = side != "right"
    return _n("hierarchical_label", _s(name), _n("shape", _y(direction)), _at(x, y, 180 if facing_left else 0),
              _effects("right" if facing_left else "left"), _uuid())


def _children_named(root: SExp, tag: str) -> list[SExp]:
    return [c for c in root.children if not c.is_atom and c.name == tag]


def _next_page(tree: sheet_tree.SheetTree) -> int:
    """One more than the highest numeric page any sheet instance in the project holds."""
    pages = [1]
    for sheet in tree.files:
        root = write_layer.load(sheet)
        for page in root.find_all("page"):
            if _text(page).isdigit():
                pages.append(int(_text(page)))
    return max(pages) + 1


def add_sheet_symbols(parent_sch: str, specs: list[dict], root_sch: str | None = None) -> dict[str, Any]:
    """Insert one sheet symbol per spec into ``parent_sch``; see the module docstring."""
    try:
        parent = Path(parent_sch)
        # the parent and the child files the call rewrites, for the whole call (issue 110: the wrapper holds only
        # ``parent_sch``, so an ``add_labels`` on a child was overwritten by the rewrite of its labels and instances). Not the
        # root: it is only read, and a call never waits for a file above its own parent (a call on the root holds the root and
        # then the parent, so holding the parent and asking for the root deadlocks until the lock timeout).
        # A spec file the tree already references (the root, an ancestor) is refused inside without being written, so it is
        # not locked: waiting for it behind a call on that ancestor would turn sheet_already_referenced into file_busy (issue 183).
        try:
            referenced = {f.resolve() for f in _require_tree(find_root(parent, root_sch)).files}
        except (SheetAuthoringError, OSError):
            referenced = set()  # the locked part reports the problem
        with write_layer.path_lock([parent, *(f for f in _spec_files(parent.parent, specs) if f not in referenced)]):
            return _add_sheet_symbols(parent, specs, root_sch, unlocked=referenced)
    except SheetAuthoringError as exc:
        return refusal(exc)
    except write_layer.WriteLayerError as exc:
        if (locked := write_layer.as_lock_refusal(exc)) is not None:
            return locked
        return {"status": "incomplete", "ok": False, "code": exc.code, "reason": str(exc), **exc.details}
    except kicad_cli.KicadCliError as exc:
        return kicad_cli_refusal(exc, parent_sch)


def _leaves_folder(folder: Path, name: str) -> bool:
    """Whether the sheet file ``name``, read in ``folder`` of the project, is absolute or goes above the project folder on
    its way, also when it comes back: from a copy elsewhere it then names another place (issue 823)."""
    name = name.replace("\\", "/")
    if name.startswith("/") or name[1:2] == ":":
        return True
    depth = len(folder.parts)
    for part in name.split("/"):
        depth += -1 if part == ".." else 0 if part in ("", ".") else 1
        if depth < 0:
            return True
    return False


def _sheets_to_copy(tree: sheet_tree.SheetTree, extra: list[Path]) -> set[tuple[Path, str]]:
    """``(file, its name in the copy)`` of every sheet kicad-cli reads for the project of ``tree``, those of the further
    top-level sheets of its project file included (issue 821). Refused where a copy could not hold one of them: the copy
    holds every such sheet, or there is no copy. A sheet whose file does not exist is none kicad-cli reads."""
    base = tree.project_dir

    def refused(why: str) -> SheetAuthoringError:
        return SheetAuthoringError.unwritten("sheet_tree_incomplete", f"the project cannot be copied whole for a check: {why}",
                                             **tree.report())

    trees = [tree]
    try:
        tops = whole_sheets.further_top_sheets(tree.root)
    except ValueError as exc:
        raise refused(str(exc)) from exc
    for top in tops:
        if not os.path.lexists(top):
            continue  # nothing to hold; kicad-cli reads none, and the copy's project file still names it
        if top.parent.resolve() != base:  # a linked root: KiCad takes the top-level sheets beside the link
            raise refused(f"the top-level sheet {top.name} does not lie in the folder of the root sheet's file")
        other = sheet_tree.walk(top)
        missing = {f[0] for f in other.fileless}
        if unread := [p for p in (*other.unfollowed, *other.problems) if p not in missing]:
            raise refused(f"top-level sheet {top.name}: " + "; ".join(unread))
        trees.append(other)
    found = {(e.resolve(), name) for e in extra for name in tree.copy_names(e.resolve())}
    for one in trees:
        for file in one.files:
            for name in one.copy_names(file):
                held = Path(name)
                for node in sheet_tree.parsed_sheet(one, file).find_children("sheet"):
                    child = sheet_tree.sheet_file_property(node)[0] or ""
                    if _leaves_folder(held.parent, child):
                        raise refused(f"sheet file {child} (in {held.as_posix()}) is absolute or leaves the project folder, so the copy "
                                      "would not hold the sheet KiCad reads; name it by a path inside the folder")
                found.add((file.resolve(), held.as_posix()))
    return found


def _copy_project(tree: sheet_tree.SheetTree, extra: list[Path], scratch: Path) -> Path:
    """Copy the sheets of ``tree`` (and ``extra``), the project file and the library tables into
    ``scratch`` keeping their layout; returns the copy of the root. kicad-cli writes beside the
    root it is given, so every check runs on such a copy.

    A sheet reached through a link is held under every name the project uses for it, as a plain file with the content the
    link leads to: kicad-cli leaves out a sheet it does not find and exits 0 (issue 818). A link that leads to no file, a
    sheet's or one beside the root, refuses the copy by name, so that no reader sees half a project."""
    base = tree.project_dir
    tables = (base / "sym-lib-table", base / "fp-lib-table")
    siblings = (*base.glob("*.kicad_pro"), *tables)
    needed = (base / f"{tree.root.stem}.kicad_pro", *tables)  # another project's file beside them is not this project's
    broken = [*tree.unfollowed, *(f"{s.name}: the link leads to no file" for s in needed if os.path.islink(s) and not s.is_file())]
    if broken:
        raise SheetAuthoringError.unwritten("sheet_tree_incomplete", "the project cannot be copied for a check, because of a symbolic link: "
                                            + "; ".join(broken), **tree.report())
    for source, name in _sheets_to_copy(tree, extra):
        dest = scratch / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
    for sibling in siblings:
        if sibling.is_file():
            shutil.copyfile(sibling, scratch / sibling.name)
    return scratch / tree.rel(tree.root)


def _file_id(path: Path) -> tuple[int, int]:
    """One identity for a file, however two walks spell it (a link, or another case on a file system that ignores case)."""
    found = os.stat(path)
    return found.st_dev, found.st_ino


def _sheets_below(tree: sheet_tree.SheetTree, added: Path, above: set[Path], counted: set[tuple[int, int]],
                  taken: set[tuple[int, int]]) -> list[Path]:
    """The sheet files below ``added``, a sheet that is about to get a sheet symbol (issue 825), for the scratch copies.
    Refused, by name, unless all of them are read and lie in the project folder where their names say, with no link on the
    way; refused too when one is in ``above``, the parent and the sheets that hold it (the sheet would contain itself), when
    one is in ``counted``, the sheets the project's census reads, or in ``taken``, what the call adds otherwise (its ERC
    violations would count twice in the baseline and hide new ones), and when a symbol in one has instance data (it is not
    re-attached)."""
    below = sheet_tree.walk(added, anywhere=True)  # anywhere: its folder is not the project's; the names are judged here
    rel = tree.rel(added)

    def refused(why: str) -> SheetAuthoringError:
        return SheetAuthoringError("sheet_tree_incomplete", f"{rel} cannot be added: {why}; nothing was written", **tree.report())

    for holder in below.files:
        shown = tree.rel(holder)
        for node in sheet_tree.parsed_sheet(below, holder).find_children("sheet"):
            name = (sheet_tree.sheet_file_property(node)[0] or "").replace("\\", "/")
            if not name:
                continue  # the walk lists it as a problem
            if not holder.is_relative_to(tree.project_dir) or _leaves_folder(holder.parent.relative_to(tree.project_dir), name):
                raise refused(f"sheet file {name} (in {shown}) is absolute or leaves the project folder")
            if not sheet_tree._read_as_written(name):
                raise refused(f"sheet file {name!r} (in {shown}) is a name KiCad may rewrite, so it is not known which file it reads")
            target = holder.parent / name
            if os.path.normcase(os.path.realpath(target)) != os.path.normcase(os.path.normpath(target)):
                raise refused(f"sheet file {name} (in {shown}) is reached through a link")
    if problems := (*below.problems, *below.unfollowed):
        raise refused(f"the sheets below it do not read whole (paths as seen from its folder): {'; '.join(dict.fromkeys(problems))}")
    if held := [f for f in below.files if f in above]:
        raise refused(f"it holds {tree.rel(held[0])}, directly or below, so the sheet would contain itself")
    lower = [f for f in below.files if f != added.resolve()]
    for file in lower:
        if _file_id(file) in counted:
            raise refused(f"it holds {tree.rel(file)}, which is already a sheet of this project; a second use of a sheet is not "
                          "checked by this call")
        if _file_id(file) in taken:
            raise refused(f"it holds {tree.rel(file)}, which another sheet of this call holds or is; a sheet used twice is not "
                          "checked by this call")
        symbols = _children_named(sheet_tree.parsed_sheet(below, file), "symbol")
        if any(proj.find_children("path") for sym in symbols for inst in sym.find_children("instances")
               for proj in inst.find_children("project")):
            raise refused(f"symbols in {tree.rel(file)} carry instance data, and this call re-attaches the symbols of an added "
                          "sheet itself, not those of the sheets below it")
    return lower


def require_checkable(tree: sheet_tree.SheetTree) -> None:
    """Refuse, by the sheet's name, a project of which kicad-cli would leave a sheet out (issue 829). A proposal asks it
    where its confirm asks it, so the two refuse the same."""
    from boardproof import kicad_cli

    try:
        kicad_cli.require_whole_sheets(tree.root, parsed=dict(tree.parsed))
    except kicad_cli.SheetsNotWholeError as exc:
        if exc.no_answer:
            raise SheetAuthoringError.unwritten("kicad_cli_failed", str(exc)) from exc
        advice = "Repair the top_level_sheets list of that project file" if exc.bad_list else "Repair that sheet or put it back"
        raise SheetAuthoringError.unwritten("sheet_tree_incomplete", f"{exc}. {advice}, then call again",
                                            **tree.report()) from exc


def require_copyable(tree: sheet_tree.SheetTree) -> None:
    """For a proposal whose confirm compares netlists of scratch copies while the proposal does not: refuse here what
    ``_copy_project`` will refuse there. The copy is thrown away."""
    try:
        with tempfile.TemporaryDirectory(prefix="boardproof-copyable-") as tmp:
            _copy_project(tree, [], Path(tmp) / "p")
    except (OSError, write_layer.WriteLayerError) as exc:  # a proposal refuses, it does not raise
        raise SheetAuthoringError(getattr(exc, "code", "copy_failed"),
                                  f"the project could not be copied for the check ({exc}); nothing was written") from exc


def _save_in_copy(tree: sheet_tree.SheetTree, scratch: Path, file: Path, node: SExp) -> None:
    """Save ``node`` as ``file`` into the copy ``scratch`` of ``tree``, under every name the copy holds it by."""
    for name in tree.copy_names(file):
        _save(node, scratch / name)


def erc_census(root: Path) -> Counter:
    """Violations of kicad-cli's ERC (all severities) of the project at ``root``, as a count per
    ``(type, severity)``. ``root`` must be a scratch copy: the CLI writes beside it."""
    from boardproof import kicad_cli

    report = kicad_cli.run_erc(root)
    counts: Counter = Counter()
    for sheet in report.get("sheets", []):
        for violation in sheet.get("violations", []):
            counts[(violation.get("type", "?"), violation.get("severity", "?"))] += 1
    return counts


def unresolved_variable_hint(before: Counter, after: Counter) -> dict[str, str]:
    """``{"hint": ...}`` when the ERC census (counts per ``(type, severity)``) gained an
    unresolved_variable, else ``{}``: the cause of an erc_unchanged refusal of a text tool (issue 183)."""
    def count(census: Counter) -> int:
        return sum(n for (t, _), n in census.items() if t == "unresolved_variable")
    if count(after) > count(before):
        return {"hint": "unresolved_variable: the text holds a text variable (${...}) kicad-cli cannot resolve, such as one the project does not define; write the text without it"}
    return {}


def netlist_sheet_names(root: Path) -> list[str]:
    """The sheet names kicad-cli's netlist export lists, from ``(design (sheet (name ...)))``."""

    from boardproof import kicad_cli

    with tempfile.TemporaryDirectory(prefix="boardproof-sheet-net-") as tmp:
        parsed = write_layer.load(kicad_cli.export_netlist(root, Path(tmp) / "check.net"))
    return [_text(sheet.find_children("name")[0]) for design in parsed.find_children("design")
            for sheet in design.find_children("sheet") if sheet.find_children("name")]


def interface_mismatches(parent: SExp, child: SExp, sheet_file: str) -> list[str]:
    """Where the sheet symbol of ``sheet_file`` in ``parent`` and the hierarchical labels of ``child``
    disagree: a pin without a label, a label without a pin, or a different direction. kicad-cli's
    ERC reports a missing name (``hier_label_mismatch``) but not a different direction."""
    problems = []
    for node in parent.find_children("sheet"):
        if sheet_tree.sheet_file_property(node)[0] != sheet_file:
            continue
        pins = {_text(p): _text(p, 1) for p in node.find_children("pin")}
        labels = {_text(c): _text(c.find_children("shape")[0]) if c.find_children("shape") else "" for c in _children_named(child, "hierarchical_label")}
        problems += [f"{sheet_file}: pin {n!r} has no hierarchical label" for n in pins if n not in labels]
        problems += [f"{sheet_file}: hierarchical label {n!r} has no pin" for n in labels if n not in pins]
        problems += [f"{sheet_file}: {n!r} is {pins[n]} on the pin and {labels[n]} on the label" for n in pins if n in labels and pins[n] != labels[n]]
    return problems


def rewrite_child_instances(child: SExp, project: str, new_paths: list[str], skip_uuids: frozenset[str] = frozenset()) -> int:
    """Point the instance data of every symbol in ``child`` at the sheet use(s) ``new_paths``.

    A sheet written alone keys its symbols' ``(instances (project .. (path "/<its own uuid>" ..)))``
    on itself; once a sheet symbol references it, KiCad reads them at ``<parent path>/<sheet symbol
    uuid>`` under the project's name, and the project's own check (``sheet_tree.netlist_disagreement``)
    calls the old entries stale. Each entry at the child's own path becomes one entry per new path,
    with its reference, unit and other children kept; entries at any other path are left alone.
    Symbols whose uuid is in ``skip_uuids`` are left as they are (add_symbols re-keys only the symbols it
    adds, GitHub issue 107). Returns the number of symbols changed."""
    own = "/" + (_text(child.find_children("uuid")[0]) if child.find_children("uuid") else "")
    changed = 0
    for symbol in _children_named(child, "symbol"):
        if skip_uuids and symbol.find_children("uuid") and _text(symbol.find_children("uuid")[0]) in skip_uuids:
            continue
        for instances in symbol.find_children("instances"):
            moved = []
            for proj in instances.find_children("project"):
                for path in proj.find_children("path"):
                    if _text(path).lower() == own.lower():
                        moved.append(path)
                        proj.children.remove(path)
            if not moved:
                continue
            for proj in [p for p in instances.find_children("project") if not p.find_children("path")]:
                instances.children.remove(proj)
            target = next((p for p in instances.find_children("project") if _text(p) == project), None)
            if target is None:
                target = _n("project", _s(project))
                instances.append(target)
            for old in moved:
                for new in new_paths:
                    entry = _n("path", _s(new))
                    for extra in old.children[1:]:
                        entry.append(copy.deepcopy(extra))
                    target.append(entry)
            changed += 1
    return changed


def _verify_staged(staged_root: Path, before: Counter, names: list[str], referenced: list[str], allowed: dict[str, int],
                   disagreements_before: list[str] = ()) -> dict[str, Any]:
    """The checks on the scratch copy, before anything real is written. Raises ``write_not_verified``."""
    tree = sheet_tree.walk(staged_root)
    if tree.problems or any(rel in tree.unreferenced for rel in referenced):
        raise SheetAuthoringError(
            "write_not_verified",
            "the sheet tree is not whole after the insert: "
            + "; ".join(tree.problems or [f"{r} is still unreferenced" for r in referenced]),
            **tree.report(),
        )
    after = erc_census(staged_root)
    new = {f"{t}/{s}": n - before[(t, s)] for (t, s), n in after.items() if n > before[(t, s)]}
    unexpected = {k: n for k, n in new.items() if k.split("/")[0] not in EXPECTED_DANGLING_ERC or n > allowed.get(k.split("/")[0], 0)}
    if unexpected:
        expected = {k: v for k, v in allowed.items() if v}
        raise SheetAuthoringError(
            "write_not_verified",
            f"kicad-cli ERC of the result shows more violations than the project and the child sheets had before plus "
            f"the new interface explains: in excess {unexpected} (new in total {new}; the interface explains at most "
            f"{expected}); nothing was written",
            erc_new_violations=new,
        )
    components = sheet_tree.netlist_components(staged_root)
    disagreements = [m for m in sheet_tree.netlist_disagreement(tree, [c["ref"] for c in components]) if m not in disagreements_before]
    if disagreements:
        raise SheetAuthoringError(
            "write_not_verified",
            "the instance data of the symbols does not match the sheet hierarchy after the insert: "
            + "; ".join(disagreements) + "; nothing was written",
            instance_problems=disagreements,
        )
    seen = netlist_sheet_names(staged_root)
    missing = [n for n in names if not any(s.strip("/").split("/")[-1] == n for s in seen)]
    if missing:
        raise SheetAuthoringError(
            "write_not_verified",
            f"kicad-cli's netlist export does not list the sheet(s) {missing} (it lists {seen}); nothing was written",
        )
    return {"erc_new_violations": new, "netlist_sheets": seen}


def _attach_class_changes(tree: sheet_tree.SheetTree, changed: dict[Path, Any], before_root: Path, staged_root: Path) -> dict[str, Any]:
    """What attaching the child sheets does to the net classes: their labels can join nets of the project (issue 777). Named,
    not refused: the call asks for the sheets."""
    from boardproof import sheet_editing, sheet_rename

    # the sheets as they will be, and the staged tree: it holds what the attached sheets bring with them
    scopes = [sheet_rename.class_scope(tree, changed=changed),
              sheet_rename.class_scope(sheet_tree.walk(staged_root), edited=())]  # a scratch copy: the view is judged above
    if why := next((why for scope, why in scopes if scope == "unprovable"), ""):
        return sheet_rename.not_compared(why)
    if all(scope == "nothing" for scope, _why in scopes):
        return {}
    gap = sheet_rename.not_compared(scopes[0][1]) if scopes[0][0] == "partial" else {}
    sides = []
    for root in (before_root, staged_root):
        capture: dict = {}
        nets = sheet_editing.nets_from(root, capture)
        sides.append((nets, capture["components"], capture["net_classes"]))
    try:
        return {**sheet_rename.class_report(*sheet_rename.compare_copies(tree, changed, *sides)), **gap}
    except SheetAuthoringError as exc:
        if exc.code != "net_rules_unproven":
            raise
        return sheet_rename.not_compared(exc)


def _add_sheet_symbols(parent: Path, specs: list[dict], root_sch: str | None, unlocked: set[Path] = frozenset()) -> dict[str, Any]:
    if not isinstance(specs, list) or not specs:
        raise SheetAuthoringError("invalid_spec", "specs must be a non-empty list of sheet symbols")
    if not parent.is_file():
        raise SheetAuthoringError("file_not_found", f"parent sheet not found: {parent}")
    root = find_root(parent, root_sch)
    tree = _require_tree(root)
    parent_key = parent.resolve()
    if parent_key not in {f.resolve() for f in tree.files}:
        raise SheetAuthoringError("parent_not_in_tree", f"{parent.name} is not reached from the root sheet {root.name}", **tree.report())
    plans = [_plan_sheet(spec, i, parent_key.parent, tree.project_dir) for i, spec in enumerate(specs)]
    unreferenced = {(tree.project_dir / rel).resolve() for rel in tree.unreferenced}
    seen_files: set[Path] = set()
    parent_root = write_layer.load(parent_key)
    version = file_version(parent_root)
    existing_names = {sheet_tree.sheet_name_property(s) for s in parent_root.find_children("sheet")}
    for i, plan in enumerate(plans):
        rel = tree.rel(plan["file"])
        if plan["file"] in seen_files:
            raise SheetAuthoringError("invalid_spec", f"specs[{i}].file is listed twice")
        seen_files.add(plan["file"])
        if not plan["file"].is_file():
            raise SheetAuthoringError("sheet_file_missing", f"specs[{i}].file {rel} does not exist; create it with create_sheets first")
        if plan["file"] not in unreferenced or plan["file"] in unlocked:  # unlocked: referenced when the call started, so not locked
            raise SheetAuthoringError(
                "sheet_already_referenced", f"{rel} is already a sheet of this project (or is the parent itself); nothing was written"
            )
        if plan["name"] in existing_names or sum(p["name"] == plan["name"] for p in plans) > 1:
            raise SheetAuthoringError("invalid_spec", f"specs[{i}].name {plan['name']!r} is already used by a sheet in {parent.name}")
    at_parent = [path for file, path in tree.uses if file == parent_key]
    above = {file for file, path in tree.uses if any(use == path or use.startswith(path + "/") for use in at_parent)}
    # every file the census of the project reads, from the function that builds its copy, so the two cannot differ
    counted = {_file_id(file) for file, _name in _sheets_to_copy(tree, [])}
    added: set[tuple[int, int]] = set()
    for i, plan in enumerate(plans):
        if _file_id(plan["file"]) in counted:  # none the root reaches, so a further top-level sheet or one below it
            raise SheetAuthoringError(
                "sheet_already_referenced", f"{tree.rel(plan['file'])} is already a sheet of this project: a top-level sheet of this "
                "project, or a sheet below one; nothing was written")
        if _file_id(plan["file"]) in added:
            raise SheetAuthoringError("invalid_spec", f"specs[{i}].file is listed twice")
        added.add(_file_id(plan["file"]))
    lower: dict[Path, list[Path]] = {}
    for p in plans:
        others = {_file_id(q["file"]) for q in plans if q is not p} | {_file_id(f) for below in lower.values() for f in below}
        lower[p["file"]] = _sheets_below(tree, p["file"], above, counted, others)
    write_layer.check_writable(parent_key, root, *(p["file"] for p in plans))
    write_layer.check_not_read_only(tree.named(parent_key), *(p["file"] for p in plans))  # the files this writes

    for i, plan in enumerate(plans):  # issue 821: the name written below, read where the project names the parent
        text = _sheet_file_text(plan["file"], parent_key.parent)
        for held in tree.copy_names(parent_key):
            if Path(os.path.normpath(tree.project_dir / Path(held).parent / text)).resolve() != plan["file"].resolve():
                raise SheetAuthoringError(
                    "write_not_verified", f"specs[{i}].file: the project reaches {parent.name} through a folder link, as {held}, and KiCad "
                    f"reads '..' against that folder, so the sheet file '{text}' written there would not lead to {tree.rel(plan['file'])}; "
                    "nothing was written", **tree.report())

    project = root.stem
    page = _next_page(tree)
    uses = [path for file, path in tree.uses if file == parent_key]
    child_roots: dict[Path, SExp] = {}
    rewritten: dict[Path, int] = {}
    report = []
    for plan in plans:
        child = write_layer.load(plan["file"])
        have = {_text(label): label for label in _children_named(child, "hierarchical_label")}
        ys = [label.find_children("at")[0].get_float(1) or 0.0 for label in have.values() if label.find_children("at")]
        y = max(ys) + LABEL_STEP if ys else LABEL_Y
        added, reused = [], []
        for pin in plan["pins"]:
            old = have.get(pin["name"])
            if old is not None:
                shape = _text(old.find_children("shape")[0]) if old.find_children("shape") else ""
                if shape != pin["direction"]:
                    raise SheetAuthoringError(
                        "label_direction_mismatch",
                        f"{tree.rel(plan['file'])} already has hierarchical label {pin['name']!r} with direction {shape!r}, "
                        f"not {pin['direction']!r}; nothing was written",
                    )
                reused.append(pin["name"])
                continue
            child.append(label_node(pin["name"], pin["direction"], pin["side"], LABEL_X, round(y, 4)))
            y += LABEL_STEP
            added.append(pin["name"])
        child_roots[plan["file"]] = child
        report.append({
            "sheet": plan["name"], "file": tree.rel(plan["file"]), "pins": len(plan["pins"]),
            "labels_added": added, "labels_reused": reused,
            "pin_positions": {p["name"]: list(_pin_position(plan, p)) for p in plan["pins"]},
        })
        node = sheet_node(plan, _sheet_file_text(plan["file"], parent_key.parent), project, [(path, str(page)) for path in uses], version)
        page += 1
        sheet_uuid = _text(node.find_children("uuid")[0])
        rewritten[plan["file"]] = rewrite_child_instances(child, project, [f"{path}/{sheet_uuid}" for path in uses])
        report[-1]["symbols_reattached"] = rewritten[plan["file"]]
        tail = [i for i, c in enumerate(parent_root.children) if not c.is_atom and c.name in ("sheet_instances", "embedded_fonts", "symbol_instances")]
        parent_root.children.insert(tail[0] if tail else len(parent_root.children), node)

    beyond, unread = whole_sheets.beyond_root(root, tree)  # issue 844: the attached parts keep their references
    brought = {prop.get_string(1) for child in child_roots.values() for symbol in _children_named(child, "symbol")
               for prop in _children_named(symbol, "property") if prop.get_string(0) == "Reference"}
    if unread and any(not ref.startswith("#") for ref in brought):  # power and flag numbers alone stop nothing
        raise SheetAuthoringError("sheet_tree_incomplete", f"{unread}; which references the project holds is not known; nothing was written")
    if clash := sorted(ref for ref in brought & {r["ref"] for r in beyond} if ref and not ref.endswith("?")):
        raise SheetAuthoringError(
            "reference_exists", f"the child sheet holds {', '.join(clash[:10])}, which a further top-level sheet of the project holds "
            "too; renumber one of them in KiCad; nothing was written")

    extra = list(dict.fromkeys(f for p in plans for f in (p["file"], *lower[p["file"]])))
    before_dir = Path(tempfile.mkdtemp(prefix="boardproof-sheet-before-"))
    staged_dir = Path(tempfile.mkdtemp(prefix="boardproof-sheet-staged-"))
    try:
        before_root = _copy_project(tree, extra, before_dir)
        before = erc_census(before_root)
        for p in plans:  # what each child already shows on its own, unattached
            for file in (p["file"], *lower[p["file"]]):  # with the sheets below it, each where its name leads
                held = before_dir / "alone" / file.relative_to(tree.project_dir)
                held.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file, held)
            before += erc_census(before_dir / "alone" / p["file"].relative_to(tree.project_dir))
            shutil.rmtree(before_dir / "alone")
        disagreements_before = sheet_tree.netlist_disagreement(
            sheet_tree.walk(before_root), [c["ref"] for c in sheet_tree.netlist_components(before_root)])
        staged_root = _copy_project(tree, extra, staged_dir)
        for file, child in child_roots.items():
            _save_in_copy(tree, staged_dir, file, child)
        _save_in_copy(tree, staged_dir, parent_key, parent_root)
        staged_parent = write_layer.load(staged_dir / tree.rel(parent_key))
        mismatches = [m for p in plans for m in interface_mismatches(
            staged_parent, write_layer.load(staged_dir / tree.rel(p["file"])), _sheet_file_text(p["file"], parent_key.parent))]
        if mismatches:
            raise SheetAuthoringError("write_not_verified", "sheet pins and hierarchical labels disagree after the insert: " + "; ".join(mismatches))
        # the ERC counts each sheet pin once per use of the parent, but a child label once: the uses share one screen (issue 183)
        allowed = {"pin_not_connected": max(1, len(uses)) * sum(len(p["pins"]) for p in plans),
                   "label_dangling": sum(len(r["labels_added"]) for r in report)}
        proof = _verify_staged(staged_root, before, [p["name"] for p in plans], [tree.rel(p["file"]) for p in plans], allowed,
                               disagreements_before)
        classes = _attach_class_changes(tree, {parent_key: parent_root, **child_roots}, before_root, staged_root)
    finally:
        shutil.rmtree(before_dir, ignore_errors=True)
        shutil.rmtree(staged_dir, ignore_errors=True)

    from boardproof import version_reading  # it imports this module

    added = version_reading.added_places([(parent_key, parent_root), *child_roots.items()])  # issue 881, before the files change
    originals = {file: file.read_bytes() for file in child_roots}
    saved: list[Path] = []
    try:
        for file, child in child_roots.items():
            _save(child, file)
            saved.append(file)
        _save(parent_root, parent_key)
    except BaseException as failure:
        put_back(originals, saved, failure)  # the parent did not change, so the child must not keep labels nothing points at
        raise
    after = sheet_tree.walk(root)
    whole = not after.problems and not any(tree.rel(p["file"]) in after.unreferenced for p in plans)
    return {"status": "ok", "ok": True, "inserted": report, "count": len(plans), **classes, **added,
            **({"needs_kicad": f"KiCad 7: a sheet symbol states its page in (instances ..), known from file version {SHEET_INSTANCES_SINCE} on, "
                f"so KiCad 6 no longer opens {parent.name} (file version {version})"} if version < SHEET_INSTANCES_SINCE else {}),
            "verified": {"sheet_tree_whole": whole, **proof}, **({"top_level_sheets_not_read": [unread]} if unread else {}), **after.report()}
