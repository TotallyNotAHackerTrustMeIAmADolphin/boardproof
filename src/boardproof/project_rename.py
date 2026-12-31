"""propose_rename_project / confirm_rename_project (issue 557): rename a KiCad project in place.

What changes together: the project's own files (``FILE_SUFFIXES``), the ``(project "<name>" ...)`` block of every symbol
and sheet instance in every sheet of the tree, the root sheet's file name on the board's footprints, and the project's
own file names inside ``.kicad_pro`` and ``.kicad_prl``. Everything else that mentions the old name (symbol and footprint
libraries, titles, scripts, documents) is listed and never changed.

Measured on kicad-cli 10.0.9: a sheet whose instance blocks still name the old project gives the SAME netlist, ERC and
DRC as a renamed one, so kicad-cli alone cannot show a missed block. The proof is therefore two things: a leaf by leaf
comparison of each saved file with its original (``_check_leaves``: only the intended leaves changed, no old block is
left), and netlist, ERC and DRC with schematic parity compared before and after on two scratch copies.

The proposal does all of that on scratch copies and records the sha256 of every file it staged. Confirm refuses on
drift, holds byte copies of the originals in a folder beside them, writes the new files, and requires exactly the bytes
that were proven before it deletes the old names. Any failure puts every original back.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import tempfile
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from boardproof import checkpoint, drc_compare, kicad_cli, sheet_authoring, sheet_tree, write_layer
from boardproof.sheet_authoring import SheetAuthoringError

FILE_SUFFIXES = (".kicad_pro", ".kicad_prl", ".kicad_dru", ".kicad_pcb", ".kicad_sch")
HOLD_PREFIX = ".boardproof-rename-"
MAX_DRC_RUNS = 3  # DRC clearance counts can differ between runs on one unchanged file (docs/ARCHITECTURE.md)
MAX_MENTION_FILES = 200
MAX_MENTION_LINES = 20
MAX_SEARCH_BYTES = 5 * 1024 * 1024
_SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules"}
_FORBIDDEN = set('<>:"/\\|?*$')
_RESERVED = {"con", "prn", "aux", "nul", *(f"{p}{n}" for p in ("com", "lpt") for n in range(1, 10))}
_DRIFT = "drift_detected: a file of the project changed since the proposal; propose again"
_REPORT_NOISE = ("$schema", "date", "source", "kicad_version", "library_tables")


def _clock() -> float:
    return time.monotonic()


_PENDING = checkpoint.Pending(clock=lambda: _clock())


def _refuse(code: str, reason: str, **details: Any) -> SheetAuthoringError:
    return SheetAuthoringError(code, reason, **details)


@dataclass
class _Plan:
    folder: Path
    old: str
    new: str
    files: list[str]  # the project's own files that exist, by name
    sheets: list[str]  # every sheet of the tree, relative to the folder; the root first
    other_projects: dict[str, int] = field(default_factory=dict)  # instance blocks of other project names, left alone

    def renamed(self, name: str) -> str:
        return self.new + name[len(self.old):]

    @property
    def subs(self) -> list[str]:
        return self.sheets[1:]

    @property
    def touched(self) -> list[Path]:
        return [self.folder / n for n in (*self.files, *self.subs)]

    @property
    def results(self) -> list[Path]:
        return [self.folder / n for n in (*(self.renamed(f) for f in self.files), *self.subs)]


# --------------------------------------------------------------------------- what is accepted


def _check_name(new: Any, old: str) -> str:
    def bad(why: str) -> SheetAuthoringError:
        return _refuse("invalid_name", f"new_name {new!r} {why}; nothing was written")

    if not isinstance(new, str) or not new:
        raise bad("must be a non-empty text")
    if any(c in _FORBIDDEN or (c != " " and unicodedata.category(c)[0] in "CZ") for c in new):
        raise bad('holds a character a file name cannot carry on every system (< > : " / \\ | ? * $, a control character or a space other than U+0020)')
    if new != new.strip() or new[0] in ".~" or new[-1] == ".":
        raise bad("starts or ends with a space or a dot, or starts with ~")
    if new.lower().endswith(FILE_SUFFIXES):
        raise bad("ends with a KiCad file extension: give the project name only")
    if new.split(".")[0].lower() in _RESERVED:
        raise bad("is a reserved device name on Windows")
    if len(new.encode("utf-8")) > 200:
        raise bad("is longer than 200 bytes")
    if new == old:
        raise bad("is the current name")
    if new.casefold() == old.casefold():
        raise _refuse("case_only_rename", f"{old!r} and {new!r} differ only in letter case: on a file system that ignores case they are one "
                      "file. Rename to an intermediate name first; nothing was written")
    return new


def _project_file(path: Any) -> Path:
    given = Path(path)
    folder = given if given.is_dir() else given.parent
    leftovers = sorted(p.name for p in folder.glob(HOLD_PREFIX + "*"))
    if leftovers:  # before anything else: after a kill the project file or its name may be gone, or there may be two
        raise _refuse("unfinished_rename", f"{', '.join(leftovers)} holds the original files of a rename that did not end; compare them with the "
                      "project, put back what is missing and remove the folder first; nothing was written", folders=leftovers)
    if given.is_dir():
        found = sorted(given.glob("*.kicad_pro"))
        if len(found) != 1:
            raise _refuse("project_not_found" if not found else "several_projects",
                          f"{given} holds {len(found)} .kicad_pro files; name the .kicad_pro to rename", projects=[p.name for p in found])
        given = found[0]
    if given.suffix != ".kicad_pro" or not given.is_file():
        raise _refuse("project_not_found", f"expected a .kicad_pro file or a folder that holds one, got {path}")
    return Path(os.path.abspath(given))


def _search_root(folder: Path) -> Path:
    """The git work tree the project lies in, else the project folder."""
    for directory in (folder, *folder.parents):
        if os.path.lexists(directory / ".git"):
            return directory
    return folder


def _walk_files(root: Path, skipped: list[str] | None = None) -> Iterator[Path]:
    """Every file under ``root``; the folders it does not enter (``_SKIP_DIRS`` and links) go to ``skipped``, .git apart."""
    def failed(exc: OSError) -> None:
        raise _refuse("search_incomplete", f"a folder could not be listed ({exc}), so whether another project uses these sheets is unknown; nothing was written")

    for current, dirs, names in os.walk(root, onerror=failed):
        closed = {d for d in dirs if d in _SKIP_DIRS or os.path.islink(os.path.join(current, d))}
        if skipped is not None:
            skipped += sorted((Path(current) / d).relative_to(root).as_posix() for d in closed - {".git"})
        dirs[:] = sorted(set(dirs) - closed)
        for name in sorted(names):
            yield Path(current) / name


def _top_level_sheets(data: dict) -> list[str]:
    """The root sheets a .kicad_pro names (KiCad 10); empty when it names none."""
    schematic = data.get("schematic")
    return [t["filename"] for t in (schematic.get("top_level_sheets") if isinstance(schematic, dict) else None) or []]


def _loaded_by(path: Path, names: set[str]) -> list[str]:
    """The sheet files a schematic outside the tree, or another project file, loads."""
    if path.suffix.lower() == ".kicad_pro":
        return _top_level_sheets(_load_json(path))
    text = path.read_bytes().decode("utf-8", "replace").casefold()
    if not any(n in text for n in names):
        return []
    return [sheet_tree.sheet_file_property(s)[0] or "" for s in write_layer.load(path).find_children("sheet")]


def _refuse_shared_sheets(tree: sheet_tree.SheetTree, project: Path, root: Path) -> None:
    """Refuse when a schematic outside the tree, or another project file, anywhere under ``root`` loads one of the tree's sheets."""
    ours = {f.resolve() for f in tree.files}
    own = ours | {project.resolve()}
    names = {f.name.casefold() for f in ours}
    users: list[dict[str, str]] = []
    for path in _walk_files(root):
        if path.suffix.lower() not in (".kicad_sch", ".kicad_pro") or path.resolve() in own:
            continue
        label = path.relative_to(root).as_posix()
        try:
            hits = [(path.parent / name.replace("\\", "/")).resolve() for name in _loaded_by(path, names) if name]
        except Exception as exc:  # noqa: BLE001 - an unread file may be a user: fail closed
            raise _refuse("sheet_unreadable", f"{label} does not belong to this project and could not be read ({exc}), so whether it "
                          "shares a sheet is unknown; nothing was written", file=label) from exc
        users += [{"user": label, "sheet": tree.rel(hit)} for hit in hits if hit in ours]
    if users:
        raise _refuse("sheet_used_elsewhere", "sheets of this project are also loaded from outside it: "
                      + ", ".join(f"{u['user']} loads {u['sheet']}" for u in users[:10]) + "; nothing was written", users=users)


def _not_json(constant: str) -> None:
    raise ValueError(f"{constant} is not JSON")


def _load_json(path: Path) -> dict:
    def pairs(items: list[tuple[str, Any]]) -> dict:
        keys = [k for k, _ in items]
        if len(keys) != len(set(keys)):
            raise ValueError("a key is given twice")
        return dict(items)

    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs, parse_constant=_not_json)
    except (OSError, ValueError, RecursionError) as exc:
        raise _refuse("project_file_unreadable", f"{path.name} could not be read as JSON ({exc}); nothing was written", file=path.name) from exc
    if not isinstance(data, dict):
        raise _refuse("project_file_unreadable", f"{path.name} is not a JSON object; nothing was written", file=path.name)
    return data


def _make_plan(path: Any, new_name: Any) -> _Plan:
    project = _project_file(path)
    folder, old = project.parent, project.stem
    new = _check_name(new_name, old)
    plan = _Plan(folder, old, new, [old + s for s in FILE_SUFFIXES if os.path.lexists(folder / (old + s))], [])
    linked = [n for n in plan.files if (folder / n).is_symlink() or not (folder / n).is_file()]
    if linked:
        raise _refuse("not_a_plain_file", f"{', '.join(linked)} is a link or not a file; nothing was written", files=linked)
    if old + ".kicad_sch" not in plan.files:
        raise _refuse("no_root_sheet", f"{old}.kicad_sch does not exist, so the rename could not be proven; nothing was written")
    wanted = {(new + s).casefold() for s in FILE_SUFFIXES}
    if taken := sorted(p.name for p in folder.iterdir() if p.name.casefold() in wanted):
        raise _refuse("target_exists", f"{', '.join(taken)} already exists; nothing was written", files=taken)
    baseline = folder / ".boardproof" / f"{old}.rule_baseline.json"
    if os.path.lexists(baseline):
        raise _refuse("rule_baseline_pinned", f".boardproof/{baseline.name} is pinned for the board under its old name. Grade the board with "
                      "verify_board against it first, then move it away, rename, and pin again with pin_rule_baseline; nothing was written",
                      file=f".boardproof/{baseline.name}")

    data = _load_json(project)
    tops = data.get("schematic", {}).get("top_level_sheets") if isinstance(data.get("schematic"), dict) else None
    if tops and [t.get("filename") if isinstance(t, dict) else t for t in tops] != [old + ".kicad_sch"]:
        raise _refuse("several_top_level_sheets", f"the project names other top-level sheets than {old}.kicad_sch alone, which this tool does not "
                      "follow; nothing was written", top_level_sheets=tops)

    tree = sheet_tree.walk(folder / (old + ".kicad_sch"))
    if tree.problems:
        raise _refuse("sheet_tree_incomplete", "the sheet tree could not be read completely: " + "; ".join(tree.problems) + "; nothing was written",
                      sheet_problems=list(tree.problems))
    plan.sheets = [tree.rel(f) for f in tree.files]
    if twins := [s for s in plan.subs if Path(s).name.casefold() == (old + ".kicad_sch").casefold()]:
        raise _refuse("same_named_sheet", f"{', '.join(twins)} has the file name of the root sheet; a board footprint names only the file, so it "
                      "could not be told which of them it belongs to; nothing was written", sheets=twins)
    clash = []
    for file in tree.files:
        for node in _project_nodes(tree.parsed[file]):
            name = node.get_string(0) or ""
            if name == new:
                clash.append(tree.rel(file))
            elif name != old:
                plan.other_projects[name] = plan.other_projects.get(name, 0) + 1
    if clash:
        raise _refuse("new_name_in_use", f"symbol or sheet instances already carry data for a project {new!r} ({len(clash)} in "
                      f"{', '.join(sorted(set(clash)))}); the two could not be told apart after the rename; nothing was written", sheets=sorted(set(clash)))
    _refuse_shared_sheets(tree, project, _search_root(folder))
    write_layer.check_writable(*plan.touched, *plan.results)
    write_layer.check_not_read_only(*plan.touched)
    sheet_authoring.require_checkable(tree)  # before anything is saved into a copy (issue 829)
    return plan


# --------------------------------------------------------------------------- the change


def _project_nodes(node: Any) -> Iterator[Any]:
    """Every ``(project "<name>" ...)`` inside an ``(instances ...)`` block, at any depth."""
    for child in node.children:
        if child.is_atom:
            continue
        if node.name == "instances" and child.name == "project":
            yield child
        yield from _project_nodes(child)


def _sheet_file_atoms(board: Any) -> Iterator[tuple[Any, int]]:
    """(node, index of the file name) of each board footprint's ``(sheetfile ...)`` or Sheetfile property."""
    for footprint in (*board.find_children("footprint"), *board.find_children("module")):
        for child in footprint.children:
            if child.is_atom:
                continue
            if child.name == "sheetfile" and child.children:
                yield child, 0
            elif child.name == "property" and len(child.children) > 1 and child.get_string(0) in sheet_tree.SHEET_FILE_KEYS:
                yield child, 1


def _edit_tree(root: Any, old: str, new: str) -> int:
    """Rename in a parsed sheet or board, in place; the number of leaves changed."""
    if root.name == "kicad_sch":
        spots = [(n, 0, new) for n in _project_nodes(root) if n.get_string(0) == old]
    else:
        spots = [(n, i, new + ".kicad_sch") for n, i in _sheet_file_atoms(root) if n.get_string(i) == old + ".kicad_sch"]
    for node, index, value in spots:
        write_layer.set_string(node, index, value)
    return len(spots)


def _edit_json(data: Any, old: str, new: str) -> tuple[Any, list[str]]:
    """``data`` with the project's own file names, and KiCad's copies of the project name, renamed; the changed keys."""
    names = {old + s: new + s for s in FILE_SUFFIXES}
    changed: list[str] = []

    def is_name(at: tuple) -> bool:  # the places where KiCad stores the bare project name
        return at == ("meta", "filename") or (at[:2] == ("schematic", "top_level_sheets") and at[-1] == "name") \
            or (len(at) == 3 and at[0] == "sheets" and at[1:] == (0, 1))

    def visit(value: Any, at: tuple) -> Any:
        if isinstance(value, dict):
            return {k: visit(v, (*at, k)) for k, v in value.items()}
        if isinstance(value, list):
            return [visit(v, (*at, i)) for i, v in enumerate(value)]
        if isinstance(value, str) and (value in names or (value == old and is_name(at))):
            changed.append(".".join(map(str, at)))
            return names.get(value, new)
        return value

    return visit(data, ()), changed


def _leaves(node: Any, where: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], str]]:
    here = (*where, node.name or "")
    yield here, "("
    for child in node.children:
        if child.is_atom:
            yield here, write_layer.atom_text(child)
        else:
            yield from _leaves(child, here)


def _check_leaves(before: Any, after: Any, old: str, new: str, count: int, file: str) -> None:
    """The self-check of one saved sheet or board: ``after`` is ``before`` with ``count`` renamed leaves and no other
    difference, and no instance block of the old project is left."""
    kind = "kicad_sch" if before.name == "kicad_sch" else "kicad_pcb"
    want = (write_layer.quote(old), write_layer.quote(new)) if kind == "kicad_sch" else (
        write_layer.quote(old + ".kicad_sch"), write_layer.quote(new + ".kicad_sch"))
    a, b = list(_leaves(before)), list(_leaves(after))
    differing = [(x, y) for x, y in zip(a, b, strict=False) if x != y]  # a difference in length is refused below
    wrong = [(x, y) for x, y in differing if x[0] != y[0] or (x[1], y[1]) != want]
    if len(a) != len(b) or wrong or len(differing) != count:
        shown = "; ".join(f"{'/'.join(x[0][-3:])}: {x[1][:60]} became {y[1][:60]}" for x, y in wrong[:5])
        raise _refuse("write_not_verified", f"check only_the_name_changed: {file} reloaded with other differences than the {count} intended ones "
                      f"({shown or 'the number of nodes differs'})", check="only_the_name_changed", file=file)
    if kind == "kicad_sch" and any(n.get_string(0) == old for n in _project_nodes(after)):
        raise _refuse("write_not_verified", f"check no_old_project_left: {file} still has an instance block of {old!r}", check="no_old_project_left", file=file)


def _changed_by_others(names: list[str]) -> SheetAuthoringError:
    return _refuse("changed_during_rename", f"{', '.join(names)} was changed by another program while the rename was written; the change is "
                   "kept and the project has its old name; propose again", files=names)


def _apply(plan: _Plan, folder: Path, written: dict[Path, str | None], originals: dict[Path, str | None]) -> dict[str, Any]:
    """Write every renamed file into ``folder`` (the project or a copy of it). The old names stay in place.

    ``originals`` holds the sha256 every file had when the rename began. The last step before each replace (the write
    layer's ``verify``, after its kicad-cli run) compares the file with it, looks again for a new name that appeared, and
    puts the sha256 of what is about to be written into ``written``: so a change by another program refuses the call, and
    the way back can tell what this call wrote from what it did not, also after an interrupt."""
    changes: dict[str, Any] = {}
    for name in (*plan.subs, *plan.files):  # the sub-sheets first: the parse check of the root sheet loads them
        source = folder / name
        target = folder / (plan.renamed(name) if name in plan.files else name)

        def last_look(temp: Path, source: Path = source, target: Path = target, name: str = name) -> None:
            if checkpoint._digest(source) != originals[source]:
                raise _changed_by_others([name])
            if target != source and os.path.lexists(target):
                raise _refuse("target_exists", f"{target.name} appeared meanwhile; it was not touched", files=[target.name])
            written[target] = checkpoint._digest(temp)

        if source.suffix in (".kicad_sch", ".kicad_pcb"):
            root = write_layer.load(source)
            before = write_layer.load(source)
            changes[name] = count = _edit_tree(root, plan.old, plan.new)
            if not count and target == source:
                continue

            def check(temp: Path, before: Any = before, count: int = count, file: str = target.name, look: Callable = last_look) -> None:
                _check_leaves(before, write_layer.load(temp), plan.old, plan.new, count, file)
                look(temp)

            write_layer.save(root, target, verify=check)
        elif source.suffix == ".kicad_dru":
            data = source.read_bytes()

            def check_bytes(temp: Path, data: bytes = data, look: Callable = last_look) -> None:
                write_layer.same_bytes(temp, data)
                look(temp)

            write_layer.save_bytes(data, target, verify=check_bytes)
        else:
            edited, changes[name] = _edit_json(_load_json(source), plan.old, plan.new)
            write_layer.save_project(edited, target, verify=last_look)
        if target != source:
            shutil.copymode(source, target)
    return changes


# --------------------------------------------------------------------------- the proof with kicad-cli


def _without_folder(text: str, folder: Path) -> str:
    """``text`` (JSON or a quoted atom) with the absolute path of the copy it was read from replaced: kicad-cli names a
    missing library by its full path, and the copies lie in different folders."""
    for spelling in sorted({str(folder), folder.as_posix(), str(folder.resolve()), folder.resolve().as_posix()}, key=len, reverse=True):
        text = text.replace(json.dumps(spelling, ensure_ascii=False)[1:-1], "<project>")
    return text


def _report(report: dict, folder: Path) -> dict:
    return json.loads(_without_folder(json.dumps(report, ensure_ascii=False), folder))


def _netlist_facts(path: Path, folder: Path) -> list[tuple[tuple[str, ...], str]]:
    root = write_layer.load(path)
    return [(at, _without_folder(text, folder)) for at, text in _leaves(root) if at not in (("export", "design", "date"), ("export", "design", "tool"), ("export", "design", "source"))]


def _follows(before: str, after: str, plan: _Plan) -> bool:
    return before == after or before.replace(plan.old, plan.new) == after


def _netlist_differences(before: list, after: list, plan: _Plan) -> list[str]:
    """What differs apart from the project name. A net name and a reference must be equal, name or not."""
    if len(before) != len(after):
        return [f"the netlist has {len(after)} entries, not {len(before)}"]
    out = []
    for (at, x), (to, y) in zip(before, after, strict=True):
        exact = "nets" in at or at[-1] == "ref"
        if at != to or (x != y if exact else not _follows(x, y, plan)):
            out.append(f"{'/'.join(at)}: {x[:80]} became {y[:80]}")
    return out


def _findings(report: Any, at: tuple = ()) -> Iterator[tuple]:
    """Every fact of an ERC or DRC report as a hashable entry; a list of findings gives one entry per finding."""
    if isinstance(report, dict) and not at:
        for key, value in report.items():
            if key not in _REPORT_NOISE:
                yield from _findings(value, (key,))
    elif isinstance(report, list) and len(at) == 1:
        for item in report:
            if at == ("sheets",) and isinstance(item, dict):
                where = (*at, str(item.get("path")))
                yield (*where, json.dumps({k: v for k, v in item.items() if k != "violations"}, sort_keys=True))
                for finding in item.get("violations", []):
                    yield (*where, json.dumps(finding, sort_keys=True))
            else:
                yield (*at, json.dumps(item, sort_keys=True))
    else:
        yield (*at, json.dumps(report, sort_keys=True))


def _report_differences(before: list[dict], after: list[dict], plan: _Plan) -> list[str]:
    """Findings that one side has more often than the other, the project name apart. KiCad can report one finding several
    times, so they are counted; over several runs the highest count of a side is taken."""
    left: Counter = Counter()
    right: Counter = Counter()
    for side, reports in ((left, before), (right, after)):
        for report in reports:
            side |= Counter(_findings(report))
    same = left & right
    left, right = left - same, right - same
    # what is left may differ by the name; inside JSON text it is escaped, so it is replaced in its escaped form
    old, new = (json.dumps(n)[1:-1] for n in (plan.old, plan.new))
    moved: Counter = Counter()
    for finding, number in left.items():
        moved[(*finding[:-1], finding[-1].replace(old, new))] += number
    gone, added = moved - right, right - moved
    return [f"only before: {' '.join(f)[:300]}" for f in sorted(gone)] + [f"only after: {' '.join(f)[:300]}" for f in sorted(added)]


def _count(report: dict, *sections: str) -> int:
    return sum(len(report[s]) for s in sections)


def _prove(plan: _Plan, before: Path, after: Path) -> tuple[dict[str, Any], list]:
    """Netlist, ERC and DRC with parity of the two copies; (the counts, the netlist facts of the renamed one)."""
    sides = ((before, plan.old), (after, plan.new))
    has_board = plan.old + ".kicad_pcb" in plan.files

    def drc(folder: Path, name: str) -> dict:
        report, board = kicad_cli.run_drc(folder / f"{name}.kicad_pcb", schematic_parity=True), folder / f"{name}.kicad_pcb"
        try:
            drc_compare.refuse_cut_lists(report, board)
            drc_compare.refuse_cut_lists(report, board, kinds=("unconnected_items",))
        except checkpoint.Failed as exc:
            raise _refuse("drc_list_cut", exc.reason) from exc
        return _report(report, folder)

    def look(side: tuple[Path, str]) -> tuple[list, dict, dict | None]:
        folder, name = side
        sheet = folder / f"{name}.kicad_sch"
        netlist = kicad_cli.export_netlist(sheet, folder.parent / f"{folder.name}.net")
        return _netlist_facts(netlist, folder), _report(kicad_cli.run_erc(sheet), folder), drc(folder, name) if has_board else None

    with ThreadPoolExecutor(2) as pool:  # two folders, so the two runs share no project file
        (net_a, erc_a, drc_a), (net_b, erc_b, drc_b) = pool.map(look, sides)
        differences = {"netlist": _netlist_differences(net_a, net_b, plan), "erc": _report_differences([erc_a], [erc_b], plan)}
        runs_a, runs_b = [drc_a], [drc_b]
        if has_board:
            while (left := _report_differences(runs_a, runs_b, plan)) and len(runs_a) < MAX_DRC_RUNS:
                again = list(pool.map(lambda side: drc(*side), sides))
                runs_a.append(again[0])
                runs_b.append(again[1])
            differences["drc"] = left
    if any(differences.values()):
        raise _refuse("result_differs", "kicad-cli reports more than a changed name after the rename ("
                      + ", ".join(f"{k}: {len(v)}" for k, v in differences.items() if v) + "); nothing was written",
                      differences={k: {"count": len(v), "items": v[:20]} for k, v in differences.items() if v})
    proof: dict[str, Any] = {
        "netlist": {"same": True, "components": sum(1 for at, t in net_a if at == ("export", "components", "comp") and t == "("),
                    "nets": sum(1 for at, t in net_a if at == ("export", "nets", "net") and t == "(")},
        "erc": {"same": True, "violations": sum(len(s["violations"]) for s in erc_a["sheets"])},
        "drc": {"same": None, "reason": "the project has no board"},
    }
    if has_board:
        proof["drc"] = {"same": True, "violations": _count(drc_a, "violations"), "unconnected_items": _count(drc_a, "unconnected_items"),
                        "schematic_parity": _count(drc_a, "schematic_parity"), "runs": len(runs_a)}
    return proof, net_b


def _copy(plan: _Plan, dest: Path) -> Path:
    from boardproof import verify_board

    board = plan.folder / (plan.old + (".kicad_pcb" if plan.old + ".kicad_pcb" in plan.files else ".kicad_pro"))
    try:
        checkpoint.copy_project(board, dest, max_bytes=verify_board._MAX_COPY_BYTES)
    except (OSError, ValueError, shutil.Error) as exc:
        raise _refuse("copy_failed", f"the project could not be copied for the check ({exc}); nothing was written") from exc
    if missing := [n for n in (*plan.files, *plan.subs) if not (dest / n).is_file()]:
        raise _refuse("copy_failed", f"the scratch copy lacks {', '.join(missing)} (a backup folder is not copied); nothing was written", files=missing)
    return dest


def _digests(paths: list[Path]) -> list[str | None]:
    return [checkpoint._digest(p) for p in paths]


# --------------------------------------------------------------------------- who else mentions the old name


def _lines_with(path: Path, name: str, limit: int | None) -> list[int] | None:
    """The numbers of the lines of a text file that hold ``name``, as it is or with JSON's \\u escapes; None when the file
    was not searched."""
    try:
        if limit is not None and path.stat().st_size > limit:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data:
        return None
    forms = {name.encode("utf-8"), json.dumps(name)[1:-1].encode("ascii")}
    return [i for i, line in enumerate(data.split(b"\n"), 1) if any(f in line for f in forms)]


def _mentions(plan: _Plan, staged: Path) -> dict[str, Any]:
    """Who still says the old name: other files under the search root, and the renamed files themselves (read from the
    staged copy, so only what the rename keeps is listed)."""
    root = _search_root(plan.folder)
    own = {p.resolve() for p in plan.touched}
    outside: list[dict[str, Any]] = []
    named: list[str] = []
    unread: list[str] = []
    skipped: list[str] = []

    def row(label: str, hits: list[int]) -> dict[str, Any]:
        return {"file": label, "count": len(hits), "lines": hits[:MAX_MENTION_LINES]}

    for path in _walk_files(root, skipped):
        if path.resolve() in own:
            continue
        label = path.relative_to(root).as_posix()
        if plan.old in path.name:
            named.append(label)
        hits = _lines_with(path, plan.old, MAX_SEARCH_BYTES)
        if hits is None:
            unread.append(label)
        elif hits:
            outside.append(row(label, hits))
    kept = []
    for result in plan.results:
        label = result.relative_to(plan.folder).as_posix()
        if hits := _lines_with(staged / label, plan.old, None) or []:
            kept.append(row(label, hits))
    return {
        "searched_from": "the git work tree" if os.path.lexists(root / ".git") else "the project folder",
        "mentions": {"count": len(outside), "files": outside[:MAX_MENTION_FILES]},
        "files_with_the_name": {"count": len(named), "files": named[:MAX_MENTION_FILES]},
        "kept_in_project_files": kept,
        "not_searched": {"count": len(unread), "files": unread[:MAX_MENTION_FILES], "folders": skipped[:MAX_MENTION_FILES]},
    }


# --------------------------------------------------------------------------- propose and confirm


def _result(plan: _Plan, changes: dict[str, Any]) -> dict[str, Any]:
    return {
        "old_name": plan.old, "new_name": plan.new,
        "renamed_files": [{"from": f, "to": plan.renamed(f)} for f in plan.files],
        "instance_blocks": {s: changes.get(s, 0) for s in plan.sheets},
        "board_sheet_names": changes.get(plan.old + ".kicad_pcb", 0),
        "project_file_keys": {f: changes[f] for f in plan.files if f.endswith((".kicad_pro", ".kicad_prl"))},
        "other_project_names": plan.other_projects,
    }


def _answer(call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run ``call``; every refusal becomes a result with ``ok: false``."""
    try:
        return call()
    except SheetAuthoringError as exc:
        return {"written": False, **sheet_authoring.refusal(exc)}
    except kicad_cli.KicadCliError as exc:
        if isinstance(exc, kicad_cli.SheetsNotWholeError) and not exc.no_answer:  # its own code and text (issue 829)
            return {"status": "incomplete", "ok": False, "written": False, "code": "sheet_tree_incomplete",
                    "reason": f"the rename is not proven and nothing was written: {exc}. Repair that sheet or put it back, then call again"}
        return {"status": "incomplete", "ok": False, "written": False, "code": "kicad_cli_failed",
                "reason": f"kicad-cli failed, so the rename is not proven and nothing was written: {exc}"}
    except write_layer.WriteLayerError as exc:
        if (locked := write_layer.as_lock_refusal(exc)) is not None:
            return {**locked, "written": False}
        return {"status": "incomplete", "ok": False, "written": False, "code": exc.code, "reason": str(exc), **exc.details}


def _board_of(path: str) -> Path:
    """The board of the project ``path`` (a folder or the project file) names."""
    given = Path(path)
    if not given.is_dir():
        return given.with_suffix(".kicad_pcb")
    (project,) = given.glob("*.kicad_pro")
    return project.with_suffix(".kicad_pcb")


@drc_compare.names_checks_off(_board_of, warnings=True, links=True)
@checkpoint.reads_before_issue
def propose_rename_project(path: str, new_name: Any) -> dict[str, Any]:
    return _answer(lambda: _propose(path, new_name))


def _propose(path: str, new_name: Any) -> dict[str, Any]:
    from boardproof import verify_board

    if isinstance(path, str) and path:  # anything else is refused by name by the plan
        given = Path(path)
        folder = given if given.is_dir() else given.parent
        try:
            if any(folder.glob("*.kicad_pro")):
                if verify_board._directory_size(folder) > verify_board._MAX_COPY_BYTES:  # before every file of it is hashed
                    raise _refuse("copy_failed", "the project folder is too large to copy for the check; nothing was written")
                checkpoint.mark_tree(folder)
        except OSError as exc:
            raise _refuse("copy_failed", f"the project could not be copied for the check ({exc}); nothing was written") from exc
    plan = _make_plan(path, new_name)
    project = plan.folder / (plan.old + ".kicad_pro")
    payload: dict[str, Any] = {"new": plan.new}
    try:  # bound to the hashes taken before the plan read anything, so a change since then is drift
        token = _PENDING.issue(project, payload, extra_files=plan.touched)
    except checkpoint.Refused as exc:
        raise _refuse("no_project_hash", str(exc)) from exc
    try:
        with tempfile.TemporaryDirectory(prefix="boardproof_rename_") as scratch:
            before, after = _copy(plan, Path(scratch) / "before"), _copy(plan, Path(scratch) / "after")
            changes = _apply(plan, after, {}, {p: checkpoint._digest(p) for p in (after / n for n in (*plan.files, *plan.subs))})
            for name in plan.files:
                (after / name).unlink()
            staged = [after / p.relative_to(plan.folder) for p in plan.results]
            payload["digests"] = _digests(staged)
            payload["mentions"] = _mentions(plan, after)
            proof, payload["netlist"] = _prove(plan, before, after)
        payload["proof"] = proof
    except BaseException:
        _PENDING.spend(token)
        raise
    return {"status": "ok", "ok": True, "written": False, "revision_token": token, **_result(plan, changes), "proof": proof, **payload["mentions"]}


@drc_compare.names_checks_off(_board_of, warnings=True, links=True)
def confirm_rename_project(path: str, revision_token: str) -> dict[str, Any]:
    return _answer(lambda: _confirm(path, revision_token))


def _confirm(path: str, revision_token: str) -> dict[str, Any]:
    project = _project_file(path)
    tree = sheet_tree.walk(project.with_suffix(".kicad_sch"))
    with write_layer.path_lock([*tree.files, *(project.with_suffix(s) for s in FILE_SUFFIXES)]):
        payload, refusal = _PENDING.claim(revision_token, project, drift_reason=_DRIFT)
        if refusal is not None:
            return {**refusal, "ok": False, "written": False}
        plan = _make_plan(project, payload["new"])  # a target or a lock may have appeared since
        changes, leftover = _install(plan, payload)
    _PENDING.spend(revision_token)
    result = {"status": "ok", "ok": True, "written": True, "project_path": str(plan.folder / (plan.new + ".kicad_pro")),
              **_result(plan, changes), "proof": payload["proof"], **payload["mentions"]}
    if leftover:
        result["leftover_folder"] = leftover
    return result


def _check_installed(plan: _Plan, payload: dict[str, Any]) -> None:
    """The files in the project are the proven ones, and kicad-cli reads the proven netlist from them."""
    if (now := _digests(plan.results)) != payload["digests"]:
        wrong = [p.name for p, a, b in zip(plan.results, now, payload["digests"], strict=True) if a != b]
        raise _refuse("write_not_verified", f"check installed_is_proven: {', '.join(wrong)} is not the file that was checked", check="installed_is_proven", files=wrong)
    with tempfile.TemporaryDirectory(prefix="boardproof_rename_") as scratch:  # a copy: kicad-cli writes a .kicad_prl beside the sheet
        copy = _copy(plan, Path(scratch) / "installed")
        facts = _netlist_facts(kicad_cli.export_netlist(copy / (plan.new + ".kicad_sch"), Path(scratch) / "installed.net"), copy)
    if facts != payload["netlist"]:
        raise _refuse("write_not_verified", "check installed_netlist: kicad-cli reads another netlist from the renamed project than from the checked copy",
                      check="installed_netlist")


def _changed_meanwhile(held: list[tuple[Path, Path]], written: dict[Path, str | None]) -> list[Path]:
    """The project's files that are neither the held original nor what this call wrote: someone else changed them."""
    expected = {original: checkpoint._digest(copy) for copy, original in held} | written
    return [p for p, digest in expected.items() if checkpoint._digest(p) != digest]


def _install(plan: _Plan, payload: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Write the renamed project and delete the old names; on any failure put every original back. A file that another
    program changed meanwhile is never deleted or overwritten."""
    hold = plan.folder / f"{HOLD_PREFIX}{secrets.token_hex(4)}"
    held: list[tuple[Path, Path]] = []
    written: dict[Path, str | None] = {}
    try:
        hold.mkdir()
        for number, original in enumerate(plan.touched):
            shutil.copy2(original, hold / f"{number}-{original.name}")
            held.append((hold / f"{number}-{original.name}", original))
        changes = _apply(plan, plan.folder, written, {original: checkpoint._digest(copy) for copy, original in held})
        _check_installed(plan, payload)
        write_layer.check_writable(*plan.touched, *plan.results)  # KiCad may have opened the project meanwhile
        if changed := _changed_meanwhile(held, written):
            raise _changed_by_others([p.relative_to(plan.folder).as_posix() for p in changed])
        for name in plan.files:
            (plan.folder / name).unlink()
    except BaseException as failure:
        not_restored, foreign = _restore(held, written)
        if not_restored:
            raise _refuse("restore_failed", f"the rename failed ({failure}) and these files could NOT be put back: {', '.join(not_restored)}; "
                          f"their originals are in {hold.name}", files=not_restored, originals=str(hold), written=True) from failure
        if foreign:
            reason = f"another program changed {', '.join(foreign)} after the rename had written it. The change is kept and every other file is back"
            details: dict[str, Any] = {"files": foreign, "written": True}
            if any(p.name in foreign for p in plan.touched):
                reason += f"; the original is in {hold.name}: merge the change by hand, then remove that folder"
                details["originals"] = str(hold)
            else:
                shutil.rmtree(hold, ignore_errors=True)
            raise _refuse("changed_during_rename", reason, **details) from failure
        shutil.rmtree(hold, ignore_errors=True)
        if isinstance(failure, write_layer.FileChangedError):  # the write layer saw it first (issue 857): the same answer
            raise _changed_by_others([Path(failure.details["file"]).name]) from failure
        if isinstance(failure, OSError) and not isinstance(failure, write_layer.WriteLayerError):
            raise _refuse("write_failed", f"the rename failed ({failure}); every original file is back in place") from failure
        raise
    shutil.rmtree(hold, ignore_errors=True)
    return changes, str(hold) if hold.exists() else None


def _restore(held: list[tuple[Path, Path]], written: dict[Path, str | None]) -> tuple[list[str], list[str]]:
    """Put the held originals back and remove the new files; (the names that could not be, the names that another program
    changed after this call wrote them, which are left alone). A changed file this call never wrote is simply kept."""
    failed, foreign = [], []
    originals = {original for _, original in held}
    for copy, original in held:
        try:
            now = checkpoint._digest(original)
            if now == checkpoint._digest(copy):
                continue
            if not os.path.lexists(original) or now == written.get(original):
                write_layer.replace_file(copy, original)
            elif original in written:
                foreign.append(original.name)
        except Exception:  # noqa: BLE001 - reported by the caller, never swallowed
            failed.append(original.name)
    for path, digest in written.items():
        if path in originals or not os.path.lexists(path):
            continue
        try:
            if checkpoint._digest(path) == digest:
                path.unlink()
            else:
                foreign.append(path.name)
        except OSError:
            failed.append(path.name)
    return failed, foreign
