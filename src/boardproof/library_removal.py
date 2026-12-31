"""Remove symbols and footprints that nothing uses from a project library, a footprint with its 3D model (GitHub issue 696).

An entry is removed only when every file of the project that can name it was read and none does. What names what:

* a symbol: ``lib_id`` and ``lib_name`` of a placed symbol, a symbol embedded in a sheet (placed or not), ``extends`` in the same
  library;
* a footprint: the id of a placed footprint, a Footprint field (of a placed, embedded or library symbol, of one instance, of a
  variant), a footprint filter without a wildcard. A filter with a wildcard selects footprints and names none: it is listed in the
  proposal and does not keep the footprint;
* a 3D model: a ``(model ...)`` path with that file name without its ending, wherever the path leads: a missing ``.wrl`` can be drawn from
  a STEP file of the same name;
* any of them: ``nick:name``, or the model's file name, in any other text of these files, and in the files that are not
  S-expressions (rules, project settings, job sets, sheets of KiCad 5).

Letter case does not count. ``nick:name`` under another nickname is no use only when ``library_names.Nicknames`` proves that the
nickname is another library. Read are the files below the project folder (links followed, other boards and projects in it too, but
not the folders a revision leaves out, such as backups: ``folders_not_searched``), the sheets and equivalence files a sheet refers to and the libraries the project's tables point to outside it, KiCad's own installed ones left out.
A file that is not there or cannot be read could name anything, so it keeps every entry. A text variable in a Footprint field
keeps every footprint, one in a model's file name every model.

Entries that name each other are removed together; an entry that stays keeps what it names. The result is a new project revision
(``checkpoint.build_revision``). The confirm searches again, compares the hash of every file it read with the proposal, and
checks that exactly the planned files are gone and every other file and library symbol is as it was. Test seam ``_clock`` only.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from boardproof import checkpoint, gate_state, kicad_cli, library_names, model_paths, output_detail, raw_geometry, sheet_tree, write_layer
from boardproof.library_pad_sizes import board_problem, left_out_boards

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "a file of the project changed since the proposal was made: re-run propose_library_removal"
_KEPT = "nothing was written and the revision_token is still valid"
_STALE = "nothing was written; the proposal is stale and its revision_token is spent"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_PARSED = {".kicad_sch": "sheets", ".kicad_pcb": "boards", ".kicad_sym": "symbol_libraries", ".kicad_mod": "footprint_files"}
_BARE_TEXT = {".kicad_dru", ".sch", ".lib", ".dcm", ".equ", ".cmp", ".mod", ".brd"}  # a name can stand there without a library
_TEXT = _BARE_TEXT | {".kicad_pro", ".kicad_prl", ".kicad_wks", ".kicad_jobset", ".pro"}
_WORD = r"[\w.+\-]"
_WILD = re.compile(r"[*?]")


class _Refuse(Exception):
    """The call or one entry is refused; the message says why."""


Entry = tuple[str, str]  # ("symbol", name) or ("footprint", name) of the library


@dataclass
class _Search:
    """What names the wanted entries. ``uses`` holds ``(entry or model, owner entry, file, what)``."""

    project: Path
    symbols: dict[str, list[str]]  # plain name -> names in the library
    footprints: dict[str, list[str]]
    models: dict[str, list[str]]  # plain file name without its ending -> model files below the project
    nicks: dict[str, library_names.Nicknames]
    uses: list[tuple[tuple[str, str], Entry | None, str, str]] = field(default_factory=list)
    filters: dict[str, set[str]] = field(default_factory=dict)
    filter_owners: dict[tuple[str, str], set[Entry | None]] = field(default_factory=dict)
    unread: list[dict] = field(default_factory=list)
    sheets: list[tuple[Path, str]] = field(default_factory=list)
    path: Path = Path()  # the file being read

    def __post_init__(self) -> None:
        names = sorted({*self.symbols, *self.footprints}, key=len, reverse=True)
        one = "|".join(re.escape(n) for n in names) or r"(?!)"
        self._qualified = re.compile(rf"([^\s\"':,;()=]*):({one})(?!{_WORD})")
        self._bare = re.compile(rf"(?<!{_WORD})({one})(?!{_WORD})")
        self._files = {library_names.plain(Path(m).name): m for ms in self.models.values() for m in ms}

    # -- one use ---------------------------------------------------------------------------------

    def _use(self, kind: str, names: list[str], owner: Entry | None, file: str, what: str) -> None:
        self.uses += [((kind, name), owner, file, what) for name in names]

    def _wanted(self, kind: str) -> dict[str, list[str]]:
        return self.symbols if kind == "symbol" else self.footprints

    def name(self, kind: str, text: str, owner: Entry | None, file: str, what: str) -> None:
        """A text that is the id of a symbol or footprint, with or without its library."""
        text = text.strip()
        if kind == "footprint" and ("$" in text or "@{" in text):
            for names in self.footprints.values():
                self._use(kind, names, owner, file, f"{what} is {text!r}: what the variable holds is not known")
            return
        nick, sep, name = text.partition(":")
        name = name if sep else nick
        names = self._wanted(kind).get(library_names.plain(name))
        state = self.nicks[kind].state(nick, self.path) if names and sep else library_names.THIS
        if names and state != library_names.OTHER:
            doubt = f"; whether {nick!r} is this library is not known" if state == library_names.UNKNOWN else ""
            self._use(kind, names, owner, file, f"{what} is {text!r}{doubt}")

    def text(self, text: str, owner: Entry | None, file: str, what: str, *, bare: bool = False) -> None:
        """Any other text: ``nick:name`` in it, a model's file name and, with ``bare``, the name alone."""
        low = library_names.plain(text)
        for match in self._qualified.finditer(low):
            whole = match.start() == 0 or low[match.start() - 1] in "\"'"  # else the nickname may begin further left
            for kind in ("symbol", "footprint"):
                names = self._wanted(kind).get(match[2])
                if names and not (whole and self.nicks[kind].state(match[1], self.path) == library_names.OTHER):
                    self._use(kind, names, owner, file, f"{what} holds {match[0]!r}")
        if bare:
            for match in self._bare.finditer(low):
                for kind in ("symbol", "footprint"):
                    self._use(kind, self._wanted(kind).get(match[1], []), owner, file, f"{what} holds {match[0]!r}")
        for name, model in self._files.items():
            if name in low:
                self._use("model", [model], owner, file, f"{what} names {name!r}")

    def filter(self, text: str, owner: Entry | None, file: str, what: str) -> None:
        for pattern in text.split():
            nick, sep, rest = library_names.plain(pattern).rpartition(":")
            if not _WILD.search(rest):  # with a wildcard for the library it still names one footprint
                self.name("footprint", rest if _WILD.search(nick) else pattern, owner, file, what)
                continue
            if sep and not _WILD.search(nick) and self.nicks["footprint"].state(nick, self.path) == library_names.OTHER:
                continue
            low = rest.replace("[", "[[]")
            for name, names in self.footprints.items():
                if fnmatch.fnmatchcase(name, low):
                    for n in names:
                        self.filters.setdefault(n, set()).add(pattern)
                        self.filter_owners.setdefault((n, pattern), set()).add(owner)

    def model(self, text: str, owner: Entry | None, file: str) -> None:
        if text.startswith(model_paths._EMBEDDED):
            return  # data in the footprint or board, not a file of the project
        last = re.split(r"[\\/:]", text)[-1]
        found = [m for ms in self.models.values() for m in ms] if "$" in last or "%" in last or "{" in last else self.models.get(_stem(last), [])
        self._use("model", found, owner, file, f"a 3D model path is {text!r}")

    # -- one file --------------------------------------------------------------------------------

    def read(self, path: Path, raw: bytes, target_symbols: Path, target_footprints: Path) -> None:
        """Every use in one file; a problem is raised."""
        self.path = path
        file, suffix = library_names.shown(path, self.project), path.suffix.casefold()
        if suffix in _TEXT:
            if b"\0" in raw:
                raise ValueError("it is not a text file")
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("latin-1")
            self.text(text, None, file, "its text", bare=suffix in _BARE_TEXT)
            if suffix == ".kicad_pro":
                self._project_file(path, json.loads(text))
            if suffix == ".sch":  # a sheet of KiCad 5 names its sub-sheets so
                self.sheets += [(path, name) for name in re.findall(r'^F1 "([^"]*)"', text, re.MULTILINE)]
            return
        root = write_layer.load(path)
        if root.name not in ("kicad_sch", "kicad_pcb", "kicad_symbol_lib", "footprint", "module"):
            raise ValueError(f"its root is ({root.name} ...)")
        seen = 0
        library = path == target_symbols
        extends = library or suffix != ".kicad_sym" or self.nicks["symbol"].shared_folder  # else it names a symbol of another library
        owner: Entry | None = ("footprint", path.stem) if path.parent == target_footprints and suffix == ".kicad_mod" else None
        stack: list[tuple[Any, str, Entry | None]] = [(root, "", owner)]
        while stack:
            node, parent, owner = stack.pop()
            if library and node.name == "symbol" and parent == "kicad_symbol_lib":
                owner = ("symbol", str(node.get_string(0)))
            seen += self._node(node, parent, owner, file, path, extends)
            if node.name != "embedded_files":  # data inside this file, no file of the project
                stack += [(c, node.name, owner) for c in node.children if not c.is_atom]
        if seen < len(self._qualified.findall(library_names.plain(raw.decode("utf-8")))):
            raise ValueError("its text names an entry in a place that the reader does not see")

    def _project_file(self, path: Path, data: dict) -> None:
        """The root sheets and equivalence files a project file lists; they can lie outside the folder."""
        for sheet in (data.get("schematic") or {}).get("top_level_sheets") or []:
            self.sheets.append((path, str(sheet["filename"])))
        own = "KIPRJMOD" not in (data.get("text_variables") or {})  # a text variable of that name would win
        for name in (data.get("cvpcb") or {}).get("equivalence_files") or []:
            self.sheets.append((path, re.sub(r"^\$(\{KIPRJMOD\}|\(KIPRJMOD\))/", "", str(name)) if own else str(name)))

    def _node(self, node: Any, parent: str, owner: Entry | None, file: str, path: Path, extends: bool) -> int:
        """The uses in the values of one node; returns how often a wanted ``nick:name`` stands in them."""
        name = node.name or ""
        texts = [str(c.value) for c in node.children if c.is_atom and isinstance(c.value, str)]
        if name in ("property", "field"):
            self._field(node, name, parent, owner, file, path)
        elif name in ("name", "value") and parent == "field":
            pass  # read with its field
        elif texts and (name == "lib_id" and parent == "symbol" or name == "lib_name" or name == "symbol" and parent == "lib_symbols"):
            self.name("symbol", texts[0], owner, file, "an embedded symbol" if name == "symbol" else f"a placed symbol's {name}")
        elif texts and name == "extends":
            if extends:
                self.name("symbol", texts[0], owner, file, "a symbol's extends")
        elif texts and name in ("footprint", "module"):
            if parent or not file.casefold().endswith(".kicad_mod"):  # a library footprint's own name names nothing
                self.name("footprint", texts[0], owner, file, "a placed footprint" if parent == "kicad_pcb" else "an instance's footprint")
        elif texts and name == "model":
            self.model(texts[0], owner, file)
        elif name not in ("uuid", "data", "embedded_files") and parent != "embedded_files":
            for text in texts:
                self.text(text, owner, file, f"({name} ...)")
        return sum(len(self._qualified.findall(library_names.plain(t))) for t in texts)

    def _field(self, node: Any, name: str, parent: str, owner: Entry | None, file: str, path: Path) -> None:
        if name == "property":
            key, value, _private = sheet_tree.property_parts(node)
        else:
            key, value = (str(part.get_string(0) or "") if part is not None else "" for part in (raw_geometry.child(node, "name"), raw_geometry.child(node, "value")))
        what = f"the field {key!r}" + (" of a variant" if parent == "variant" else "")
        if key.casefold() == "footprint":
            if value:
                self.name("footprint", value, owner, file, what)
        elif key == "ki_fp_filters":
            self.filter(value, owner, file, "a footprint filter")
        else:
            self.text(value, owner, file, what)
        self.text(key, owner, file, "a field name")
        if parent == "sheet" and key in sheet_tree.SHEET_FILE_KEYS:
            self.sheets.append((path, value))


def _stem(name: str) -> str:
    return model_paths._stem(library_names.plain(name))


# --- the files to read --------------------------------------------------------------------------


def _external(nicks: dict[str, library_names.Nicknames], known: set[str]) -> tuple[list[Path], list[dict]]:
    """The files of the libraries that the project's tables point to outside its folder. KiCad's installed ones are left out."""
    stock = (kicad_cli.locate_kicad_cli().absolute().parent.parent / "share" / "kicad").resolve()
    out: list[Path] = []
    unread: list[dict] = []
    for kind, one in nicks.items():
        unread += one.unread
        suffix = ".kicad_sym" if kind == "symbol" else ".kicad_mod"
        for library in one.libraries:
            if library.resolve().is_relative_to(stock):
                continue
            if library.is_dir():
                files = sorted(p for p in library.iterdir() if p.suffix.casefold() == suffix)
            elif library.suffix.casefold() == suffix:
                files = [library]
            else:
                files = []
                unread.append({"file": str(library), "reason": f"it is not a {suffix} library"})
            out += [f for f in files if os.path.realpath(f) not in known]
    return out, unread


def _hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _read_all(search: _Search, files: list[Path], target_symbols: Path, target_footprints: Path) -> dict[str, dict[str, str]]:
    """Read every file and the sheets they refer to; ``{class: {file: sha}}`` of what was read."""
    read: dict[str, dict[str, str]] = {name: {} for name in (*_PARSED.values(), "other_files")}
    queue, done = list(files), set()
    while queue:
        path = queue.pop(0)
        suffix, real = path.suffix.casefold(), os.path.realpath(path)
        if (suffix not in _PARSED and suffix not in _TEXT) or (real in done and path != target_symbols and path.parent != target_footprints):
            continue
        done.add(real)
        shown = library_names.shown(path, search.project)
        try:
            raw = path.read_bytes()
            read[_PARSED.get(suffix, "other_files")][shown] = _hash(raw)
            search.read(path, raw, target_symbols, target_footprints)
        except Exception as exc:  # noqa: BLE001 - what cannot be read could name anything
            search.unread.append({"file": shown, "reason": f"it cannot be read: {type(exc).__name__}: {exc}"})
        for parent, name in search.sheets:
            sheet = Path(os.path.normpath(parent.parent / name.replace("\\", "/")))
            if "$" in name:
                search.unread.append({"file": library_names.shown(parent, search.project), "reason": f"the file {name!r} it refers to holds a path variable that is not resolved"})
            elif not name or not sheet.is_file():
                search.unread.append({"file": library_names.shown(parent, search.project), "reason": f"the file {name!r} it refers to is not found"})
            elif sheet.suffix.casefold() not in (".kicad_sch", ".sch", ".equ"):
                search.unread.append({"file": library_names.shown(sheet, search.project), "reason": "it is used as a sheet and has no .kicad_sch ending"})
            else:
                queue.append(sheet)
        search.sheets.clear()
    return read


# --- the plan -----------------------------------------------------------------------------------


def _model_file(resolver: model_paths._Models, project: Path, text: str, library: str) -> Path | None:
    """The file below the project that KiCad reads for a model path; None for data embedded in the footprint. Else refused."""
    if text.startswith(model_paths._EMBEDDED):
        return None
    try:
        resolver.find(text, library, set())
        found = resolver._path(text, "the path") if text.startswith(("${", "$(")) else Path(os.path.normpath(project / text))
    except Exception as exc:  # noqa: BLE001 - which file it is, is not proven
        raise _Refuse(f"which file it is cannot be told: {exc}") from exc
    try:
        path = project / found.relative_to(resolver.project_dir)
    except ValueError:
        path = found
    if problem := library_names.own_file_problem(project, path):
        raise _Refuse(problem)
    if not path.is_file() or not library_names.exact_case(path):
        raise _Refuse("KiCad finds it in another place than the project folder")
    if not path.name.lower().endswith((*model_paths._STEP, *model_paths._WRL)):
        raise _Refuse("its ending is not one of a 3D model file")
    if any(gate_state._skipped_dir(part) for part in path.relative_to(project).parts[:-1]):
        raise _Refuse("it lies in a folder that a new revision leaves out")
    return path


def _targets(project: Path, library_name: str, library_dir: str) -> tuple[Path, Path]:
    base = project / Path(*library_dir.replace("\\", "/").split("/"))
    return base / f"{library_name}.kicad_sym", base / f"{library_name}.pretty"


def _library_symbols(file: Path, project: Path) -> dict[str, list[Any]]:
    if not library_names.exact_case(file):
        raise _Refuse(f"there is no library {file.name}")
    if problem := library_names.own_file_problem(project, file):
        raise _Refuse(f"the library {file.name} is not changed: {problem}")
    out: dict[str, list[Any]] = {}
    for node in write_layer.load(file).children:
        if not node.is_atom and node.name == "symbol":
            out.setdefault(str(node.get_string(0)), []).append(node)
    return out


def _requested(project: Path, symbols: list[str], footprints: list[str], sym: Path, pretty: Path) -> tuple[dict, dict, list[dict]]:
    """``({symbol: ...}, {footprint: its tree}, kept)``: the entries that exist and are files of the project itself."""
    kept: list[dict] = []
    found_symbols: dict[str, Any] = {}
    found_footprints: dict[str, Any] = {}
    if symbols:
        library = _library_symbols(sym, project)
        for name in dict.fromkeys(symbols):
            if len(library.get(name, [])) == 1:
                found_symbols[name] = library[name][0]
            else:
                kept.append({"kind": "symbol", "name": name, "reason": f"{sym.name} has {len(library.get(name, []))} symbols of this name"})
    if footprints and not pretty.is_dir():
        raise _Refuse(f"there is no library {pretty.name}")
    for name in dict.fromkeys(footprints):
        file = pretty / f"{name}.kicad_mod"
        problem = library_names.own_file_problem(project, file) if library_names.exact_case(file) else f"it is not in {pretty.name}"
        if problem is None:
            try:
                found_footprints[name] = write_layer.load(file)
                continue
            except Exception as exc:  # noqa: BLE001
                problem = f"the footprint cannot be read: {exc}"
        kept.append({"kind": "footprint", "name": name, "reason": problem})
    return found_symbols, found_footprints, kept


def _by_plain(names: Any) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for name in names:
        out.setdefault(library_names.plain(name), []).append(name)
    return out


def _plan(src: Path, symbols: list[str], footprints: list[str], library_name: str, library_dir: str) -> dict:
    """Read-only: what is removed, what stays and why, and every file that was read with its hash."""
    project = src.parent
    sym, pretty = _targets(project, library_name, library_dir)
    found_symbols, found_footprints, kept = _requested(project, symbols, footprints, sym, pretty)
    folder = library_names.walk(project)
    nicks = {"symbol": library_names.Nicknames(project, folder, "sym", sym), "footprint": library_names.Nicknames(project, folder, "fp", pretty)}

    models: dict[str, list[tuple[str, Path | None, str]]] = {}  # footprint -> (path text, file, why it stays)
    if found_footprints:
        resolver = model_paths._Models(src, set())
        for name, root in found_footprints.items():
            for node in root.find_children("model"):
                text = str(node.get_string(0) or "")
                try:
                    models.setdefault(name, []).append((text, _model_file(resolver, project, text, library_name), ""))
                except _Refuse as exc:
                    models.setdefault(name, []).append((text, None, str(exc)))
    model_files = {library_names.shown(f, project): f for rows in models.values() for _t, f, _w in rows if f is not None}
    stems: dict[str, list[str]] = {}
    for shown in model_files:
        stems.setdefault(_stem(Path(shown).name), []).append(shown)

    footprint_names = _by_plain(found_footprints)
    for name, root in found_footprints.items():  # KiCad goes by the file name; the name in the file counts as well
        inner = library_names.plain(str(root.get_string(0) or "").rpartition(":")[2])
        if inner and name not in footprint_names.setdefault(inner, []):
            footprint_names[inner].append(name)
    search = _Search(project, _by_plain(found_symbols), footprint_names, stems, nicks)
    outside, unread = _external(nicks, {os.path.realpath(f) for f in folder.files})
    read = _read_all(search, folder.files + outside, sym, pretty)
    search.unread += folder.unread + unread
    if not any(f.parent == project and f.suffix.casefold() == ".kicad_sch" for f in folder.files):
        search.unread.append({"file": src.name, "reason": "there is no sheet beside the board, so what the schematic uses is not known"})

    planned: set[Entry] = {("symbol", n) for n in found_symbols} | {("footprint", n) for n in found_footprints}
    if search.unread:
        kept += [{"kind": k, "name": n, "reason": "not every file of the project could be read (not_read), so a use cannot be ruled out"} for k, n in sorted(planned)]
        planned.clear()
    used: dict[tuple[str, str], list[tuple[Entry | None, str, str]]] = {}
    for what, owner, file, why in search.uses:
        used.setdefault(what, []).append((owner, file, why))

    def uses(what: tuple[str, str]) -> list[dict]:
        rows = {(file, why) for owner, file, why in used.get(what, []) if owner not in planned}
        return [{"file": file, "use": why} for file, why in sorted(rows)]

    while blocked := {entry: rows for entry in sorted(planned) if (rows := uses(entry))}:
        planned -= set(blocked)
        for (kind, name), _rows in blocked.items():
            kept.append({"kind": kind, "name": name, "reason": "it is used"})
    for row in kept:
        if row["reason"] == "it is used":  # with what the entries that stay name
            row.update(output_detail.listing("named_by", uses((row["kind"], row["name"])), False))

    gone_models, model_rows = set(), {}
    for name in sorted(n for k, n in planned if k == "footprint"):
        for text, file, why in models.get(name, []):
            if file is None:
                if why:
                    kept.append({"kind": "model", "name": text, "reason": why})
                continue
            shown = library_names.shown(file, project)
            if rows := uses(("model", shown)):
                kept.append({"kind": "model", "name": shown, "reason": "it is used", **output_detail.listing("named_by", rows, False)})
            else:
                gone_models.add(shown)
                model_rows.setdefault(name, []).append(shown)
    unique = {json.dumps(k, sort_keys=True): k for k in kept}
    remove = {
        "symbols": sorted(n for k, n in planned if k == "symbol"),
        "footprints": [{"footprint": n, "models": sorted(set(model_rows.get(n, [])))} for n in sorted(n for k, n in planned if k == "footprint")],
        "models": sorted(gone_models),
    }
    selects = {n: sorted(p for p in ps if search.filter_owners[(n, p)] - planned) for n, ps in sorted(search.filters.items()) if ("footprint", n) in planned}
    return {
        "remove": remove, "kept": list(unique.values()), "read": read, "not_read": search.unread,
        "filters": {n: ps for n, ps in selects.items() if ps}, "left_out": folder.left_out,
        "model_hashes": {shown: _hash(model_files[shown].read_bytes()) for shown in sorted(gone_models)},
        "library_children": _children(sym) if remove["symbols"] else [],
    }  # fmt: skip


def _children(library: Path) -> list[tuple[str | None, str]]:
    """``(symbol name or None, text)`` of every node of a symbol library."""
    return [(str(n.get_string(0)) if not n.is_atom and n.name == "symbol" else None, write_layer.serialise(n, compact=True))
            for n in write_layer.load(library).children]


def _digest(plan: dict) -> str:
    """What the confirm compares. The bytes of KiCad's view file do not count (a check of the project writes it); a name in it that
    keeps an entry is in ``remove``."""
    read = {kind: {f: sha for f, sha in files.items() if not f.casefold().endswith(".kicad_prl")} for kind, files in plan["read"].items()}
    return hashlib.sha256(json.dumps([plan["remove"], read, plan["not_read"], plan["model_hashes"]], sort_keys=True).encode()).hexdigest()


def _report(plan: dict, detail: bool) -> dict:
    searched: dict[str, Any] = {}
    for name, files in plan["read"].items():
        if name in ("footprint_files", "other_files"):
            searched.update(output_detail.counted(name, sorted(files), detail))
        else:
            searched.update(output_detail.listing(name, sorted(files), detail))
    return {
        "remove": plan["remove"], "kept": plan["kept"], "filters_that_select": plan["filters"], "searched": searched,
        **output_detail.listing("not_read", plan["not_read"], detail), "folders_not_searched": plan["left_out"],
    }  # fmt: skip


# --- propose, confirm ---------------------------------------------------------------------------


def _list_problem(names: Any, what: str) -> str | None:
    if names is None:
        return None
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
        return f"{what} must be a list of names"
    if what == "footprints" and (bad := [n for n in names if n in (".", "..") or any(c in n for c in "/\\:")]):
        return f"footprint name {bad[0]!r} must be a plain name without a path or a library"
    return None


@checkpoint.reads_before_issue
def propose_library_removal(
    pcb_path: str | Path, symbols: list[str] | None = None, footprints: list[str] | None = None, library_name: str = "project_parts",
    library_dir: str = "lib", output_dir: str | Path | None = None, detail: bool = False,
) -> dict:
    """Dry run: which of the entries nothing names, and what names the others. Writes nothing."""
    src = Path(pcb_path).absolute()
    if refusal := board_problem(src):
        return refusal
    problem = library_names.library_problem(library_name, library_dir) or _list_problem(symbols, "symbols") or _list_problem(footprints, "footprints")
    if problem is None and not (symbols or footprints):
        problem = "name at least one entry in symbols or footprints"
    if problem:
        return {"status": "error", "reason": problem}
    resolved = src.resolve()
    out_dir = Path(output_dir).absolute() if output_dir else checkpoint.default_output_dir(resolved, "_library_cleaned")
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the removal"):
        return {"status": "error", "reason": problem}
    request = {"symbols": list(symbols or []), "footprints": list(footprints or []), "library_name": library_name, "library_dir": library_dir}
    try:
        plan = _plan(src, **request)
    except _Refuse as exc:
        return {"status": "error", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"could not search the project: {type(exc).__name__}: {exc}"}
    report = _report(plan, detail)
    if not plan["remove"]["symbols"] and not plan["remove"]["footprints"]:
        status = "incomplete" if plan["not_read"] else "nothing_to_do"
        return {"status": status, "revision_token": None, "reason": "no listed entry can be removed", **report}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "request": request, "digest": _digest(plan)})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
        "note": "creates a new project revision without the entries in remove; the original is untouched. Call confirm_library_removal to apply. "
                "Searched is this project only: another project that uses this library by its path is not seen.",
        **({"boards_not_in_the_revision": left} if (left := left_out_boards(src)) else {}), **report,
    }  # fmt: skip


def _tree(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): _hash(p.read_bytes()) for p in sorted(folder.rglob("*")) if p.is_file()}


def _write(src: Path, entry: dict, tmp: Path) -> dict:
    plan = _plan(src, **entry["request"])  # the source: a revision leaves out the project's other boards
    if _digest(plan) != entry["digest"]:
        raise checkpoint.Failed("error", _DRIFT, note=_STALE, stale=True)
    checkpoint.copy_project(src, tmp, max_bytes=_MAX_COPY_BYTES)
    before, remove = _tree(tmp), plan["remove"]
    sym, pretty = _targets(tmp, entry["request"]["library_name"], entry["request"]["library_dir"])
    hashes = {**plan["read"]["footprint_files"], **plan["read"]["symbol_libraries"], **plan["model_hashes"]}
    gone = [(pretty / f"{row['footprint']}.kicad_mod").relative_to(tmp).as_posix() for row in remove["footprints"]] + remove["models"]
    library = sym.relative_to(tmp).as_posix()
    for name in [*gone, *([library] if remove["symbols"] else [])]:
        if before.get(name) is None or before[name] != hashes.get(name):  # it changed between the search and the copy
            raise checkpoint.Failed("error", _DRIFT, note=_STALE, stale=True)
    if remove["symbols"]:
        root = write_layer.load(sym)
        root.children[:] = [n for n in root.children if n.is_atom or n.name != "symbol" or str(n.get_string(0)) not in remove["symbols"]]
        write_layer.save(root, sym)
    for name in gone:
        (tmp / name).unlink()
    return {"before": before, "gone": gone, "library": library, "plan": plan, "src": src, "entry": entry}


def _verify(tmp: Path, state: dict) -> dict:
    remove, before = state["plan"]["remove"], state["before"]
    after = _tree(tmp)
    changed = {state["library"]} if remove["symbols"] else set()
    bad = [checkpoint.mismatch(name, "file", "removed", "still there") for name in state["gone"] if name in after]
    for name, sha in before.items():
        if name not in state["gone"] and name not in changed and after.get(name) != sha:
            bad.append(checkpoint.mismatch(name, "file", "unchanged", "changed" if name in after else "missing"))
    bad += [checkpoint.mismatch(name, "file", "absent", "new") for name in sorted(set(after) - set(before))]
    if remove["symbols"]:
        want = [(name, text) for name, text in state["plan"]["library_children"] if name not in remove["symbols"]]
        try:
            children = _children(tmp / state["library"])
        except Exception as exc:  # noqa: BLE001
            children = [(None, str(exc))]
        if children != want:
            bad.append(checkpoint.mismatch(state["library"], "symbols", "every other symbol unchanged and the planned ones gone", "a difference"))
    if bad:
        raise checkpoint.NotVerified(f"{len(bad)} difference(s) between the plan and the new revision (first: {bad[0]['file']}); nothing is written", bad)
    if _digest(_plan(state["src"], **state["entry"]["request"])) != state["entry"]["digest"]:
        raise checkpoint.Failed("error", _DRIFT, note=_STALE, stale=True)
    return {"removed": remove, "kept": state["plan"]["kept"], "filters_that_select": state["plan"]["filters"]}


def confirm_library_removal(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal onto a new project revision; verified before it is moved into place."""
    src = Path(pcb_path).absolute()
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the removal"):
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=lambda tmp: _write(src, entry, tmp), verify=_verify, success="written",
        before_verified="the removal failed before a revision was verified", note=_KEPT,
    )  # fmt: skip
    if built.get("stale") or built["status"] == "written":
        _PENDING.spend(revision_token)
    if built["status"] == "written":
        built["output_pcb"] = str(out_dir / src.name)
        built["note"] = "Only the listed library entries and model files are gone; every other file of the revision is a copy. This is not a routing or done claim."
        if left := left_out_boards(src):
            built["boards_not_in_the_revision"] = left
    return built
