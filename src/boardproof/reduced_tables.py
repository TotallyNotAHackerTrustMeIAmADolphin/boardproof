"""A throw-away KiCad configuration whose global library tables hold only what a DRC or ERC can ask for (issue 651).

``kicad-cli`` reads every library of the global tables before each DRC and ERC (about 4 s with KiCad's own 155 and
223), but the checks look up only the nickname before the ``:`` of a library id (source of 10.0.9:
``drc_test_provider_library_parity.cpp``, ``erc.cpp``, ``cvpcb.cpp``). ``prepare`` copies the user's configuration
folder and leaves out the rows no check can ask for. The user's folder is only read. ``kicad_cli._run_report`` is the
one caller.

A row is left out only when its nickname is of ``_PLAIN`` characters and stands before no ``:`` in the raw text of the
board and of every sheet KiCad loads for the run; any word before a colon counts. A library can still be reached in a way
those files do not show, so only libraries proven to need no other one are accepted: every kept row and every row of the
project's tables must be of type ``KiCad`` (a part of an HTTP or database library takes its base symbol from another
library, named only on the server or in the database), with a path of plain ``${NAME}`` variables whose values hold no
further variable. Kept rows keep their text and order, nested tables are written flat in the order KiCad reads them, and rows of
KiCad's package manager (``KICADn_3RD_PARTY``) always stay, because KiCad compares them with the packages on disk.

Whatever is not proven raises, and the caller uses the user's real configuration: a table KiCad or we cannot read, a
form not known, a library of another type, a path variable of a nested table that is not known, a library switched off in KiCad's settings, a
sheet that cannot be followed. ``Reduced.doubt`` looks again after the run: a finding that names a library left out
(a footprint field may be built from a text variable) or tables that KiCad changed make the caller repeat the run
with the real configuration.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from boardproof import copy_measure, kicad_cli
from boardproof.footprint_proof import ProvenResolver, Unproven, _collapsed
from boardproof.toolsets import library

_TABLES = {"fp": "footprint", "sym": "symbol"}
_PLAIN = b"abcdefghijklmnopqrstuvwxyz0123456789_.+-"  # of lower-cased text; KiCad writes these as they are
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_.+-]+")
_PACKAGE_ROW = re.compile(r"KICAD\d*_3RD_PARTY")
_ESCAPE = re.compile(rb"\\(.?)", re.DOTALL)
_KNOWN_ESCAPES = frozenset(b'\\"abfnrtv')  # none of them stands for a _PLAIN character
_SHEET = re.compile(rb"\(\s*sheet(?=[\s()])")
_SHEET_FILE = re.compile(rb'\(\s*property\s+"Sheet ?file"\s+"([^"]*)"')
_MISSING_LIBRARY = frozenset({"lib_footprint_issues", "lib_symbol_issues", "footprint_link_issues"})
_MESSAGE_WORDS = frozenset({"symbol"})  # KiCad's footprint library Symbol, also a word of those findings: always kept
_MAX_CONFIG_BYTES = 20_000_000

_PLAIN_VARIABLE = re.compile(r"\$\{([A-Za-z0-9_]+)\}")

_versions: dict[tuple, str] = {}


@dataclass(frozen=True)
class Reduced:
    """``home`` is the ``KICAD_CONFIG_HOME`` for the run, ``kept`` says how many libraries its tables hold."""

    home: Path
    kept: str
    dropped: frozenset[str]
    tables: dict[str, bytes]
    folder: Path

    def doubt(self, report: dict) -> str | None:
        """Why ``report`` may differ from a run with the user's tables, or None."""
        if [path.name for path in self.home.iterdir()] != [self.folder.name]:
            return "KiCad set up a configuration folder of another version"
        if _table_bytes(self.folder) != self.tables:
            return "KiCad changed the library tables during the run"
        findings = [*report.get("violations", []), *(v for s in report.get("sheets", []) for v in s.get("violations", []))]
        for finding in findings:
            if finding.get("type") in _MISSING_LIBRARY:
                named = self.dropped & {name.lower() for name in _PLAIN_NAME.findall(str(finding.get("description")))}
                if named:
                    return f"a finding names a library that was left out: {sorted(named)[0]}"
        return None


class _Tables(ProvenResolver):
    """The user's global tables and the project's, row by row; path variables are expanded as ``ProvenResolver`` proves them."""

    def _version(self) -> str:
        cli = kicad_cli.find_kicad_cli()
        stat = cli.stat()
        key = (str(cli), stat.st_mtime_ns, stat.st_size)
        if key not in _versions:
            _versions[key] = super()._version()
        return _versions[key]

    def rows(self, folder: Path, kind: str) -> list[library._Row] | None:
        """Every library row in the order KiCad reads them, nested tables included; None without a table."""
        self.kind = kind
        self.text_variables = self._text_variables()
        table = folder / f"{kind}-lib-table"
        return self._flat(table, set()) if os.path.lexists(table) else None

    def check(self, rows: list[library._Row]) -> None:
        """Refuse a library that can need another one, or whose path is not proven to be the same with another
        KICAD_CONFIG_HOME: KiCad expands the value of a variable again, in several spellings."""
        sources = (os.environ, self._configured())  # both are checked, so which one KiCad prefers does not matter
        for row in rows:
            name, uri = row.field("name"), row.field("uri")
            if row.field("type") != "KiCad":
                raise Unproven(f"library {name!r} is of type {row.field('type')!r}, which can need other libraries")
            if any(c in _PLAIN_VARIABLE.sub("", uri) for c in "$%{}"):
                raise Unproven(f"library {name!r} has the uri {uri!r}; only plain variables are known")
            used = set(_PLAIN_VARIABLE.findall(uri))
            if used & self.text_variables:
                raise Unproven(f"library {name!r} uses a path variable that is also a project text variable")
            # KiCad takes a KICADn_ variable of another version when the named one is not set
            for variable in used | {other for source in sources for other in source if used and other.startswith("KICAD")}:
                if any(c in source.get(variable, "") for source in sources for c in "$%"):
                    raise Unproven(f"the path variable {variable} holds a '$' or '%', which KiCad may expand again")

    def _flat(self, table: Path, seen: set[Path]) -> list[library._Row]:
        real = table.resolve()
        if real in seen:
            raise Unproven(f"the library table {table} is named twice")
        seen.add(real)
        if not table.is_file():
            raise Unproven(f"the library table {table} is not a file")
        out: list[library._Row] = []
        for row in library._read_table(table, self.kind).read.rows:
            keys = [key for key, _value in row.members]
            if len(set(keys)) != len(keys) or not all(row.field(key) for key in ("name", "type", "uri")):
                raise Unproven(f"the library table {table} has a row with a repeated item or without a name, type or uri")
            if any(value is not None and '"' in value for _key, value in row.members):
                raise Unproven(f"the library table {table} has a value with a quote")
            if "KICAD_CONFIG_HOME" in row.field("uri").upper():
                raise Unproven(f"the library table {table} uses the variable KICAD_CONFIG_HOME")
            if row.field("type") != "Table":
                out.append(row)
            elif "disabled" in keys:
                raise Unproven(f"the library table {table} has a disabled nested table")
            else:
                out += self._flat(self._path(row.field("uri"), f"the uri of the table nested in {table}"), seen)
        return out


def _raw(path: Path) -> bytes:
    raw = path.read_bytes()
    if b"kicad_config_home" in raw.lower():
        raise Unproven(f"{path.name} uses the variable KICAD_CONFIG_HOME")
    return raw


def _names(raw: bytes, what: str) -> set[bytes]:
    """Every run of ``_PLAIN`` characters that ends at a ``:``, lower-cased."""
    if b"\\" in raw and any(not m[1] or m[1][0] not in _KNOWN_ESCAPES for m in _ESCAPE.finditer(raw)):
        raise Unproven(f"{what} has an escape sequence KiCad does not write")
    return {piece[len(piece.rstrip(_PLAIN)):] for piece in raw.lower().split(b":")[:-1]}


def _sheet_names(root: Path) -> set[bytes]:
    """``_names`` of the sheet ``root`` and of every sheet below it. A sheet that cannot be followed is refused."""
    names: set[bytes] = set()
    todo, seen = [root], set()
    while todo:
        sheet = todo.pop()
        if sheet in seen:
            continue
        seen.add(sheet)
        raw = _raw(sheet)
        names |= _names(raw, sheet.name)
        files = _SHEET_FILE.findall(raw)
        if len(files) != len(_SHEET.findall(raw)):
            raise Unproven(f"{sheet.name} has a sheet whose file cannot be told")
        for file in files:
            name = file.decode("utf-8")
            if not name.endswith(".kicad_sch") or any(c in name for c in "\\$@"):
                raise Unproven(f"{sheet.name} names the sheet file {name!r}, which cannot be followed")
            below = _collapsed(sheet.parent / name, "the sheet path")
            if not below.is_file():
                raise Unproven(f"{sheet.name} names the sheet file {name!r}, which does not exist")
            todo.append(below)
    return names


def _asked_for(source: Path, sheets: bool) -> set[bytes]:
    """The names a run on ``source`` can ask the tables for; ``sheets``: a DRC that also loads the schematic."""
    project = source.with_suffix(".kicad_pro")
    for beside in (project, source.with_suffix(".kicad_dru")):
        if beside.exists():
            _raw(beside)
    schematic = source if source.suffix == ".kicad_sch" else source.with_suffix(".kicad_sch")
    if schematic == source or sheets:
        if project.exists():
            tops = (json.loads(project.read_bytes()).get("schematic") or {}).get("top_level_sheets") or []
            if len(tops) > 1:
                raise Unproven(f"{project.name} has more than one top-level sheet")
        if schematic != source and not schematic.exists() and source.with_suffix(".sch").exists():
            raise Unproven("the schematic is in KiCad's old format")
    if schematic == source:
        return _sheet_names(source)
    if source.suffix != ".kicad_pcb":
        raise Unproven(f"{source.name} is neither a .kicad_pcb nor a .kicad_sch")
    names = _names(_raw(source), source.name)
    return names | _sheet_names(schematic) if sheets and schematic.exists() else names


def _check_settings(config: Path) -> None:
    for name, value in os.environ.items():
        if "KICAD_CONFIG_HOME" in value.upper():
            raise Unproven(f"the environment variable {name} uses the variable KICAD_CONFIG_HOME")
    common = config / "kicad_common.json"
    if not common.is_file():
        raise Unproven("the KiCad configuration folder has no kicad_common.json, so KiCad would set it up anew")
    _raw(common)
    settings = config / "kicad.json"
    if settings.exists() and (json.loads(settings.read_bytes()).get("libraries") or {}).get("overrides"):
        raise Unproven("KiCad's settings switch single libraries of a table off or hide them")


def _copy_settings(config: Path, folder: Path) -> None:
    """The whole configuration folder except the two tables: a setting can change a result."""
    left_out = {str(config / f"{kind}-lib-table") for kind in _TABLES}

    def ignore(parent: str, names: list[str]) -> list[str]:
        return [name for name in names if os.path.join(parent, name) in left_out or name.endswith((".bak", ".lck"))]

    try:  # the user's own settings: a link may lead elsewhere, but the copy is measured as it is read
        copy_measure.measure(config, ignore, _MAX_CONFIG_BYTES, confined=False)
    except copy_measure.CopyRefused as exc:
        raise Unproven(f"the KiCad configuration folder cannot be copied for each run: {exc}") from exc
    shutil.copytree(config, folder, copy_function=shutil.copyfile, ignore=ignore)


def _raise(error: OSError) -> None:
    raise error


def _table_bytes(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.glob("*-lib-table")}


def _text(kind: str, rows: list[library._Row]) -> str:
    lines = ("\t(lib " + " ".join(f"({key})" if value is None else f'({key} "{value}")' for key, value in row.members) + ")\n"
             for row in rows)
    return f"({kind}_lib_table\n\t(version 7)\n{''.join(lines)})\n"


def prepare(source: Path, home: Path, *, sheets: bool) -> Reduced:
    """Write the reduced configuration for a run on ``source`` into the new folder ``home``. Raises when the result
    is not proven to be the one of the user's configuration, or when there is nothing to leave out."""
    source = _collapsed(Path(os.getcwd()) / source, "the path of the file")
    tables = _Tables(source.parent, [source])
    if tables.config.name != "10.0":
        raise Unproven(f"the library tables of KiCad {tables.config.name} have not been measured")
    _check_settings(tables.config)
    for kind in _TABLES:
        tables.check(tables.rows(source.parent, kind) or [])
    every = {kind: rows for kind in _TABLES if (rows := tables.rows(tables.config, kind)) is not None}
    names = _asked_for(source, sheets)
    kept, dropped = {}, set()
    for kind, rows in every.items():
        kept[kind] = []
        for row in rows:
            name = row.field("name").lower()
            needed = name.encode() in names or name in _MESSAGE_WORDS or _PACKAGE_ROW.search(row.field("uri"))
            if _PLAIN_NAME.fullmatch(name) and not needed:
                dropped.add(name)
            else:
                kept[kind].append(row)
        tables.check(kept[kind])
    if not dropped:
        raise Unproven("the library tables hold no library that could be left out")
    folder = home / tables.config.name
    _copy_settings(tables.config, folder)
    for kind, rows in kept.items():
        (folder / f"{kind}-lib-table").write_bytes(_text(kind, rows).encode("utf-8"))
    summary = ", ".join(f"{len(kept[kind])} of {len(rows)} {_TABLES[kind]} libraries" for kind, rows in every.items())
    return Reduced(home, summary, frozenset(dropped), _table_bytes(folder), folder)
