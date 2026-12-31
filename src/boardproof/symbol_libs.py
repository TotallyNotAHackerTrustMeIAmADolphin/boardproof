"""Resolve a schematic ``lib_id`` nickname through the library tables (build ticket 76).

kicad_tools looks a symbol up only in ``KICAD_SYMBOL_DIR`` plus platform folders, so a project
library such as ``scbe:R`` (a row of the project's ``sym-lib-table``) was never found. This module
adds KiCad's order in front of that search: the project ``sym-lib-table`` (its directory is what
``${KIPRJMOD}`` names), then the user's global ``sym-lib-table``, then KiCad's own symbol folder
(left to kicad_tools). A nickname that a table declares is decided by that table: a miss in its
file is a miss, with no fall-through. A nickname no table declares and KiCad's folder lacks is
reported with every place that was searched, before anything is written.

Reads stay inside the project directory and the KiCad install: a row whose file lies elsewhere is
refused, never read. The libraries are read only; nothing here writes a file.

kicad_tools matches ``<nickname>.kicad_sym`` by file name, so a row whose file name differs from its
nickname is refused with that reason instead of being copied or renamed.
"""

from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from boardproof import write_layer

_VAR = re.compile(r"\$\{([^}]+)\}")
_SYM_ENV = re.compile(r"^KICAD\d*_SYMBOL_DIR$")


def kicad_symbol_dirs() -> list[Path]:
    """KiCad's own symbol folders: ``KICAD_SYMBOL_DIR`` and the install next to ``kicad-cli``."""
    dirs: list[Path] = []
    env = os.environ.get("KICAD_SYMBOL_DIR")
    if env:
        dirs.append(Path(env))
    try:
        from boardproof.kicad_cli import stock_dir

        if stock := stock_dir("symbols"):
            dirs.append(stock)
    except Exception:  # noqa: BLE001 - no install found: the project tables still work
        pass
    out: list[Path] = []
    for d in dirs:
        if d.is_dir() and d not in out:
            out.append(d)
    return out


def project_dir_of(sheet: Path) -> Path:
    """The folder ``${KIPRJMOD}`` names for ``sheet``: the nearest folder, going up, holding a
    ``.kicad_pro``; else the sheet's own folder."""
    start = sheet.resolve().parent
    for folder in (start, *start.parents):
        try:
            if any(folder.glob("*.kicad_pro")):
                return folder
        except OSError:
            break
    return start


def _global_tables() -> list[Path]:
    appdata = os.environ.get("APPDATA")
    config = Path(appdata) / "kicad" if appdata else Path.home() / ".config" / "kicad"
    if not config.is_dir():
        return []
    return sorted(config.glob("*/sym-lib-table"), reverse=True)  # newest KiCad version first


def _expand(uri: str, project: Path, kicad_dirs: list[Path]) -> Path | None:
    def sub(match: re.Match) -> str:
        key = match.group(1)
        if key == "KIPRJMOD":
            return str(project)
        if _SYM_ENV.match(key) and kicad_dirs:
            return str(kicad_dirs[-1])
        return os.environ.get(key, match.group(0))

    out = _VAR.sub(sub, uri)
    if "${" in out:
        return None
    path = Path(out)
    # A relative path is the project's, never the process working directory's.
    return path if path.anchor else project / path


def _rows(table: Path) -> dict[str, str] | None:
    """``nickname -> uri`` of a table (first row of a nickname wins), None when unreadable."""
    try:

        root = write_layer.load(table)
    except Exception:  # noqa: BLE001
        return None
    rows: dict[str, str] = {}
    for lib in root.children:
        if lib.name != "lib":
            continue
        name, uri = lib.find("name"), lib.find("uri")
        if name is None or uri is None or not name.values or not uri.values:
            continue
        rows.setdefault(str(name.values[0]), str(uri.values[0]))
    return rows


def _inside(path: Path, roots: Iterable[Path]) -> bool:
    try:
        real = path.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            real.relative_to(root.resolve())
            return True
        except (ValueError, OSError):
            continue
    return False


@dataclass
class SymbolLibResolution:
    """What ``resolve_symbol_libraries`` found: ``files`` maps a nickname that a table decides to
    its ``.kicad_sym`` (a nickname absent from it is left to KiCad's folder), ``problems`` has one
    sentence per lib_id that cannot be resolved."""

    files: dict[str, Path] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    hint: str = ""  # ``embedded_hint`` of the lib_ids that did not resolve

    @property
    def reason(self) -> str:
        return "; ".join(self.problems) + self.after

    @property
    def after(self) -> str:
        """The hint as it is added to the end of a reason."""
        return f".{self.hint}" if self.hint else ""


def _searched(project_table: Path, project_rows: dict[str, str] | None, globals_: list[Path], kicad_dirs: list[Path]) -> str:
    project = f"project sym-lib-table {project_table}" + ("" if project_rows is not None else " (absent or unreadable)")
    glob = ", ".join(f"global sym-lib-table {g}" for g in globals_) or "no global sym-lib-table"
    kicad = ", ".join(str(d) for d in kicad_dirs) or "none found"
    return f"searched the {project}; {glob}; KiCad's symbol folder ({kicad})"


def resolve_symbol_libraries(sheet: str | Path, lib_ids: Iterable[str]) -> SymbolLibResolution:
    """Resolve the nickname of every ``lib_id`` for a schematic ``sheet`` (see the module doc)."""
    sheet = Path(sheet)
    project = project_dir_of(sheet)
    kicad_dirs = kicad_symbol_dirs()
    roots = [project, *kicad_dirs]
    project_table = project / "sym-lib-table"
    project_rows = _rows(project_table) if project_table.is_file() else None
    globals_ = _global_tables()
    global_rows = [(t, _rows(t)) for t in globals_]

    out = SymbolLibResolution()
    # A table that exists but cannot be read must not be treated as absent: the lookup would fall
    # through to KiCad's folder and place a different symbol than the table names.
    unreadable = [t for t in ([project_table] if project_table.is_file() and project_rows is None else [])]
    unreadable += [t for t, rows in global_rows if rows is None]
    if unreadable:
        out.problems.append("sym-lib-table unreadable (cannot be parsed), nothing resolved: " + ", ".join(str(t) for t in unreadable))
        return out
    global_rows = [(t, rows or {}) for t, rows in global_rows]
    seen: set[str] = set()
    failed: set[str] = set()
    lib_ids = list(lib_ids)
    for lib_id in lib_ids:
        if not isinstance(lib_id, str) or ":" not in lib_id:
            out.problems.append(f"lib_id {lib_id!r} has no Library:Symbol form")
            continue
        nick = lib_id.split(":", 1)[0]
        if nick in seen:
            continue
        seen.add(nick)
        before = len(out.problems)
        if not nick or any(sep in nick for sep in ("/", "\\")) or nick in (".", ".."):
            out.problems.append(f"library nickname {nick!r} in lib_id {lib_id!r} is not a plain name")
            continue

        decided: tuple[str, str, Path | None] | None = None  # (where, uri, expanded)
        if project_rows is not None and nick in project_rows:
            uri = project_rows[nick]
            decided = (f"project sym-lib-table {project_table}", uri, _expand(uri, project, kicad_dirs))
        else:
            for table, rows in global_rows:
                if nick in rows:
                    uri = rows[nick]
                    decided = (f"global sym-lib-table {table}", uri, _expand(uri, project, kicad_dirs))
                    break

        if decided is not None:
            where, uri, path = decided
            if path is None:
                out.problems.append(f"library {nick!r} ({where}) uses {uri!r}, which names a variable that is not set")
            elif not _inside(path, roots):
                out.problems.append(
                    f"library {nick!r} ({where}) points at {path}, outside the project folder {project} "
                    "and the KiCad install; it is not read"
                )
            elif not path.is_file():
                out.problems.append(f"library {nick!r} ({where}) points at {path}, which does not exist")
            elif path.name != f"{nick}.kicad_sym":
                out.problems.append(
                    f"library {nick!r} ({where}) points at {path.name}, but the symbol reader finds a library "
                    f"by the file name {nick}.kicad_sym; register the file under its own name as the nickname"
                )
            else:
                out.files[nick] = path
                out.sources[nick] = where
            if len(out.problems) > before:
                failed.add(nick)
            continue

        if not any((d / f"{nick}.kicad_sym").is_file() for d in kicad_dirs):
            out.problems.append(
                f"unknown library nickname {nick!r} (lib_id {lib_id!r}): "
                + _searched(project_table, project_rows, globals_, kicad_dirs)
            )
            failed.add(nick)
    if failed:
        from boardproof.kicad_cli import stock_left_out

        if left := stock_left_out():
            out.problems.append(left)
    out.hint = embedded_hint(sheet, [i for i in lib_ids if isinstance(i, str) and ":" in i and i.split(":", 1)[0] in failed])
    return out


@dataclass
class _SheetUses:
    """What one sheet file places: ``whole`` are the ``lib_id``s whose copy in ``lib_symbols`` has that very name and extends
    nothing, ``placed`` every ``lib_id``, ``renamed`` those that a part uses under another name (``lib_name``)."""

    file: Path
    whole: set[str]
    placed: set[str]
    renamed: set[str]


def _embedded_uses(sheet: Path, project: Path) -> tuple[list[_SheetUses], dict[Path, set[Path]]]:
    """The uses of ``sheet`` and of the sheet trees of the project's root sheets, and the files of each tree. A sheet or copy
    that cannot be read is left out."""
    from boardproof import sheet_tree, whole_sheets

    memo: dict[Path, Any] = {}
    files = [sheet.resolve()] if sheet.is_file() else []
    trees: dict[Path, set[Path]] = {}
    for pro in sorted(project.glob("*.kicad_pro")):
        root = pro.with_suffix(".kicad_sch")
        if root.is_file():
            trees[root] = set(whole_sheets.read_project(sheet_tree.walk(root, memo)).tree.files)  # further top-level sheets too (837)
            files += sorted(trees[root])
    out: list[_SheetUses] = []
    for file in dict.fromkeys(files):
        try:
            tree = memo.get(file) or write_layer.load(file)
            whole = set()
            for table in tree.find_children("lib_symbols"):
                for entry in table.find_children("symbol"):
                    name = entry.get_string(0) or ""
                    try:
                        if not parent_of(entry, name.split(":", 1)[0]):
                            whole.add(name)
                    except ValueError:  # an extends token that cannot be read
                        continue
            uses = _SheetUses(file, set(), set(), set())
            for node in tree.find_children("symbol"):
                lib_id = [c.get_string(0) for c in node.find_children("lib_id")]
                if not lib_id:
                    continue
                uses.placed.add(lib_id[0])
                if [c.get_string(0) for c in node.find_children("lib_name")] in ([], lib_id):
                    uses.whole.update(whole & {lib_id[0]})
                else:
                    uses.renamed.add(lib_id[0])
            out.append(uses)
        except Exception:  # noqa: BLE001 - nothing is claimed about a sheet that does not read
            continue
    return out, trees


def _way_out(lib_id: str, holders: list[Path], project: Path, opened: Path, others: list[str]) -> str:
    """The steps that make ``lib_id``'s embedded symbol a project library symbol."""
    nick, name = lib_id.split(":", 1)
    taken = set()
    for table in [project / "sym-lib-table", *_global_tables()]:
        taken.update(_rows(table) or {} if table.is_file() else {})
    taken.update(f.stem for d in kicad_symbol_dirs() for f in d.glob("*.kicad_sym"))
    where = [str(h.relative_to(project)) if h.is_relative_to(project) else str(h) for h in holders[:3]]
    found = (f" The sheet(s) {', '.join(where)}{' and more' if len(holders) > 3 else ''} already hold a copy of {lib_id} (lib_symbols), "
             "which a library of the project can be made of: ")
    library = nick
    while library in taken or (project / f"{library}.kicad_sym").exists():
        library += "_vendored"
    path = str(project / f"{library}.kicad_sym")
    text = (f"{found}put a symbol library file that holds {name!r} at {path} and call "
            f"register_library_asset(project_dir={str(project)!r}, symbol_lib_path={path!r}, nickname={library!r}).")
    if others:
        text += (f" KiCad's symbol export keeps one symbol per name and the project also has {', '.join(others[:3])}, so it cannot "
                 "be relied on here; take the file the symbol came from.")
    else:
        text += (f" Without such a file, KiCad writes one: open {opened} in the schematic editor, File > Export > Symbols... "
                 "(for a power symbol tick 'Include power symbols in export'), "
                 f"New Library..., save it as {path} in the project library table, select it and press OK. KiCad adds the table "
                 "row itself then.")
    if library != nick:
        text += f" The symbol is then {library}:{name}."
    return text


def embedded_hint(sheet: str | Path, lib_ids: Iterable[str]) -> str:
    """For each ``lib_id`` that a placed symbol of ``sheet`` or of another sheet of its project uses from an embedded copy: where
    the copy is and how to make a library of it (ticket 508). "" for the others and where this cannot be told: the text only
    adds to a refusal, so it never replaces one with an error of its own."""
    try:
        wanted = [i for i in dict.fromkeys(lib_ids) if isinstance(i, str) and ":" in i]
        if not wanted:
            return ""
        sheet = Path(sheet)
        project = project_dir_of(sheet)
        uses, trees = _embedded_uses(sheet, project)
        out = ""
        for lib_id in wanted:
            holders = [u.file for u in uses if lib_id in u.whole]
            if not holders:
                continue
            name = lib_id.split(":", 1)[1]
            others = sorted({i for u in uses for i in u.placed if i != lib_id and i.split(":", 1)[-1] == name}
                            | {f"another copy of {lib_id}" for u in uses if lib_id in u.renamed})
            opened = next((root for root, files in trees.items() if holders[0] in files), holders[0])
            out += _way_out(lib_id, holders, project, opened, others)
        return out.rstrip(".")  # the reason it is added to goes on with "; nothing was written"
    except Exception:  # noqa: BLE001 - no hint is the honest answer
        return ""


def parent_of(symbol: Any, nickname: str = "") -> str:
    """The name in ``(extends ..)`` of a library symbol, "" for none, for the tools that embed, compare or refresh a library symbol. Only what KiCad reads
    without doubt is accepted: no token, or one with one text (measured: an empty text is no parent). Anything else is refused: no value,
    a number written without quotes or two values, which KiCad does not load, and two tokens. In the copy a sheet holds kicad_tools
    put the library's ``nickname`` in front of the name: ``parts:`` is then the empty name."""
    from boardproof.sheet_authoring import SheetAuthoringError

    found = [c for c in symbol.children if not c.is_atom and c.name == "extends"]
    if not found:
        return ""
    if len(found) != 1 or len(found[0].children) != 1 or not found[0].children[0].is_atom or not isinstance(found[0].children[0].value, str):
        raise SheetAuthoringError.unwritten(
            "library_symbol_unproven", f"the symbol {symbol.get_string(0)!r} has an extends token that is not one text ({' '.join(write_layer.serialise(c, compact=True) for c in found)}), "
            "so what it extends is not known")
    name = found[0].children[0].value
    return "" if nickname and name == f"{nickname}:" else name


def extends_another(definition: Any) -> bool:
    """Whether the kicad_tools ``SymbolDef`` comes from a library symbol that extends another. kicad_tools flattens such a
    symbol in its own way (one level only, an empty field stays empty; issue 607), so its nodes are never embedded."""
    if definition._sexp_node is not None:
        return bool(parent_of(definition._sexp_node))
    if "extends" not in definition.raw_sexp:
        return False
    texts = definition._split_symbol_definitions(definition.raw_sexp)  # the registry hands over text, a parent before its child
    return any(parent_of(write_layer.parse_string(text)) for text in texts)


def embeddable_nodes(definition: Any) -> list[Any]:
    """``definition.to_sexp_nodes()`` of a symbol that extends nothing, under its ``lib_id``: kicad_tools leaves the nickname off a
    name that ends like a drawing block (``Raspberry_Pi_2_3``), and KiCad then finds no library symbol for the part (measured).
    An empty ``(extends "")`` is left out."""
    nodes = definition.to_sexp_nodes()
    for node in nodes:
        node.children[:] = [c for c in node.children if c.is_atom or c.name != "extends"]
        if node.get_string(0) == definition.lib_id.split(":", 1)[1]:
            write_layer.set_string(node, 0, definition.lib_id)
    return nodes


def require_whole_copy(entry: Any, lib_id: str) -> None:
    """Refuse a copy in the sheet that still extends another symbol: KiCad gives a part placed with it no pin (measured)."""
    from boardproof.sheet_authoring import SheetAuthoringError

    if parent_of(entry, lib_id.split(":", 1)[0]):
        raise SheetAuthoringError.unwritten(
            "library_symbol_unproven", f"the sheet's copy of {lib_id} still extends another symbol, so KiCad gives a part that uses it no pin",
            f". Repair the copy first: refresh_lib_symbols with lib_ids [{lib_id!r}] and allow_connectivity_change true, because its parts gain their pins", lib_id=lib_id)


def _library_version(file: Path) -> int | None:
    """The file version of a symbol library from its first words, where KiCad writes it (a large library takes seconds to parse); None
    where it does not stand there: ``symbol_version.reads_otherwise`` then takes the library for the oldest, and the copy is proven."""
    with file.open(encoding="utf-8") as text:
        found = re.match(r"\s*\(kicad_symbol_lib\s*\(version\s+(\d+)\s*\)", text.read(400))
    return int(found[1]) if found else None


def needs_proof(node: Any, file: Path | None, version: int | None) -> bool:
    """Whether the library symbol ``node`` from ``file`` may read otherwise in a sheet of file ``version`` (``symbol_version.reads_otherwise``)."""
    from boardproof import symbol_version

    return symbol_version.reads_otherwise(node, _library_version(file) if file is not None else None, version)


def load_sheet_model(path: Path) -> Any:
    """kicad_tools' ``Schematic`` of a sheet, whose symbol cache holds only what the sheet embeds. For a placed symbol that uses a
    copy of another name (``lib_name``) kicad_tools caches what it finds for the ``lib_id`` in the installed libraries, or an
    empty definition, and takes it for a symbol the sheet has: one placed from that cache got no library symbol (issue 607)."""
    from kicad_tools.schematic.models.schematic import Schematic

    sch = write_layer.load_model(Schematic, path)
    for lib_id in set(sch._symbol_defs) - set(sch._embedded_lib_symbols):
        del sch._symbol_defs[lib_id]
    return sch


def seed_symbol_defs(sch: Any, sheet: Path, resolution: SymbolLibResolution, lib_ids: Iterable[str], left_out: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """Load each library symbol the sheet lacks into ``sch``'s symbol cache, so add_symbol uses it: a project-table symbol from
    its file, and a symbol that extends another as the copy proven for this sheet (``lib_refresh.embeddable``). A symbol with
    tokens the sheet's file version does not know is changed or refused (``symbol_version.fit``); one that KiCad may read
    otherwise in the sheet than in its older library is the copy proven for this sheet too (``needs_proof``). The proven and the changed copies
    are returned by ``lib_id``, for ``check_embedded``. Raises kicad_tools' own symbol errors (library file named) for a missing
    symbol and refuses a symbol whose copy is not proven. ``left_out`` receives the private fields a changed copy lacks, by ``lib_id``."""
    from kicad_tools.schematic.models.symbol import SymbolDef

    from boardproof import lib_refresh, symbol_version
    from boardproof.sheet_authoring import SheetAuthoringError

    derived: list[str] = []
    missing: list[str] = []
    version = None
    fitted: dict[str, Any] = {}
    for lib_id in dict.fromkeys(lib_ids):
        if lib_id in sch._embedded_lib_symbols:
            entry = sch._embedded_lib_symbols[lib_id]
            require_whole_copy(entry, lib_id)
            if lib_id not in sch._symbol_defs:  # kicad_tools caches only a copy that a placed part uses; the sheet's copy is the one KiCad reads
                sch._symbol_defs[lib_id] = _proven_definition(lib_id, entry)
            continue
        if lib_id in sch._symbol_defs:
            continue
        nick = lib_id.split(":", 1)[0]
        path = resolution.files.get(nick)
        try:
            definition = sch._load_symbol_def(lib_id) if path is None else SymbolDef.from_library(lib_id, lib_paths=[path.parent])
        except Exception as exc:  # noqa: BLE001 - re-raised with where the nickname came from
            if path is None:
                missing.append(lib_id)
                resolution.hint = embedded_hint(sheet, missing)  # the caller adds it to the refusal that follows
                continue  # placing it makes the same lookup again and reports this error itself
            hint = embedded_hint(sheet, [lib_id])
            raise ValueError(f"{exc} (library {nick!r} resolved through the {resolution.sources[nick]} to {path}){'.' + hint if hint else ''}") from exc
        sch._symbol_defs[lib_id] = definition
        version = version or lib_refresh._file_version(write_layer.load(sheet))
        if extends_another(definition):
            derived.append(lib_id)
            continue
        nodes = embeddable_nodes(definition)
        if len(nodes) != 1:
            raise SheetAuthoringError.unwritten("library_symbol_unproven", f"{lib_id} gives {len(nodes)} symbols to embed, not one", lib_id=lib_id)
        file = path or next((d / f"{nick}.kicad_sym" for d in kicad_symbol_dirs() if (d / f"{nick}.kicad_sym").is_file()), None)
        if needs_proof(nodes[0], file, version):
            derived.append(lib_id)
            continue
        node = symbol_version.fit(nodes[0], version, lib_id)
        if node is not nodes[0]:
            fitted[lib_id] = node
            if left_out is not None and (names := symbol_version.private_fields_left_out(nodes[0], version)):
                left_out[lib_id] = names
        if node is not nodes[0] or any(n.get_string(0) != lib_id or n.find_children("extends") for n in definition.to_sexp_nodes()):
            sch._symbol_defs[lib_id] = _proven_definition(lib_id, node)
    if not derived:
        return fitted
    proven = lib_refresh.embeddable(sheet, derived, version, left_out)
    for lib_id, node in proven.items():
        sch._symbol_defs[lib_id] = _proven_definition(lib_id, node)
    return {**fitted, **proven}


def _proven_definition(lib_id: str, node: Any) -> Any:
    """A kicad_tools ``SymbolDef`` that embeds ``node`` as it is. (Its own ``to_sexp_nodes`` flattens, and leaves the nickname off a
    symbol whose name ends like a drawing block, ``Name_3_4``.)"""
    from kicad_tools.schematic.models.symbol import SymbolDef

    class Proven(SymbolDef):
        def to_sexp_nodes(self) -> list[Any]:
            return [copy.deepcopy(node)]

    return Proven(lib_id=lib_id, name=lib_id.split(":", 1)[1], raw_sexp=node.to_string(), pins=SymbolDef._parse_pins_sexp(node), _sexp_node=node)


def check_embedded(root: Any, proven: dict[str, Any]) -> None:
    """Self-check of the staged sheet ``root``: it embeds each copy of ``proven`` once, node for node as proven."""
    from boardproof._self_check import node_text
    from boardproof.sheet_authoring import SheetAuthoringError

    entries = [e for table in root.find_children("lib_symbols") for e in table.find_children("symbol")]
    for lib_id, node in proven.items():
        found = [node_text(e) for e in entries if e.get_string(0) == lib_id]
        if found != [node_text(node)]:
            raise SheetAuthoringError(
                "write_not_verified", f"check embedded_is_the_proven_copy: the sheet would hold {len(found)} copies of {lib_id}, or another text than the one proven; nothing was written",
                check="embedded_is_the_proven_copy", subject=lib_id)
