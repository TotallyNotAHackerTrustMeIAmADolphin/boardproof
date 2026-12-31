"""The ``.kicad_mod`` file KiCad reads for ``Nickname:Name``, only when that is proven (issue 516).

``schematic_import.Resolver`` skips what it cannot read and falls back to the installed libraries. A check that
says "every pad has a pin" must not: it may then compare against a footprint KiCad does not use. Here only what
KiCad 10 has been shown to accept (measured with kicad-cli's DRC) is accepted, and there is no fallback:

* a table is read with ``toolsets.library``'s reader of KiCad's table grammar (KiCad skips a whole table that the
  grammar rejects: a comment, an escaped quote, a flag with a value, two values of a field, a second version);
* the project ``fp-lib-table``, if present, with every table it nests; or, when it does not declare the nickname,
  the global table of this kicad-cli's version;
* that set of tables declares the nickname exactly once, as an enabled ``KiCad`` library with each field once;
* its ``uri`` expands to an absolute directory that holds the file, using variables from one source: the
  environment, KiCad's settings or KiCad's stock folders, never a name a project text variable also defines
  (KiCad takes the text variable, even for ``KIPRJMOD``);
* every path read reads the same as KiCad reads it: KiCad collapses ``..`` in the text before it opens a path,
  the filesystem follows a link first, so the two must name the same place;
* that holds for every spelling of the project folder in the sheet paths given: KiCad takes ``${KIPRJMOD}``
  from the path the project is opened by, links unresolved.

Everything else raises ``Unproven`` with the reason.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from boardproof import kicad_cli
from boardproof.ipc import discovery
from boardproof.toolsets import library

_VARIABLE = re.compile(r"\$\{([^}]*)\}|\$\(([^)]*)\)")


class Unproven(Exception):
    """Why the footprint file KiCad would read cannot be told."""


def _collapsed(path: str | Path, what: str) -> Path:
    """``path`` (absolute) with ``..`` collapsed in the text, as KiCad opens it; refused where the filesystem, which
    follows a link before a ``..``, would read another place."""
    flat = os.path.normpath(path)
    if os.path.realpath(flat) != os.path.realpath(path):
        raise Unproven(f"{what}, {str(path)!r}, goes up from a link: KiCad and the filesystem read different places")
    return Path(flat)


def _spellings(project_dir: Path, sheets: list) -> list[Path]:
    """The project folder, and every other way the given sheet paths spell it."""
    real = os.path.realpath(project_dir)
    out = [Path(real)]
    for sheet in sheets:
        spelled = _collapsed(os.path.join(os.getcwd(), sheet), "the sheet path")
        found = [parent for parent in spelled.parents if os.path.realpath(parent) == real]
        if not found:
            raise Unproven(f"the sheet {str(spelled)!r} is a link to a place outside the project folder {real!r}, "
                           "so which folder KiCad takes as the project's cannot be told")
        out += [parent for parent in found if parent not in out]
    return out


class ProvenResolver:
    kind = "fp"  # the library tables read: fp-lib-table or sym-lib-table

    def __init__(self, project_dir: Path, sheets: list | tuple = ()) -> None:
        self.project_dirs = _spellings(project_dir, list(sheets))
        self.project_dir = self.project_dirs[0]
        version = re.match(r"(\d+)\.(\d+)", self._version())
        if not version:
            raise Unproven("the version of kicad-cli cannot be read, so its global library table cannot be located")
        if version[1] != "10":
            raise Unproven(f"library tables have been measured with KiCad 10 only, not {version[0]}")
        self.major = version[1]
        home = os.environ.get("KICAD_CONFIG_HOME")
        root = Path(home) if home else discovery._config_root()
        if root is None:
            raise Unproven("the KiCad configuration folder cannot be located")
        if not root.is_absolute():
            raise Unproven(f"the KiCad configuration folder {str(root)!r} is not an absolute path")
        self.config = _collapsed(root / f"{version[1]}.{version[2]}", "the KiCad configuration folder")

    def _version(self) -> str:
        return kicad_cli._run(["version"]).stdout.strip()

    def resolve(self, footprint: str) -> Path:
        # under every spelling of the project folder: each must pass _collapsed, and then all name the same place
        files = []
        for spelling in self.project_dirs:
            self.project_dir = spelling
            files.append(self._resolve(footprint))
        return files[0]

    def _resolve(self, footprint: str) -> Path:
        nick, _sep, name = footprint.partition(":")
        if not _sep:
            raise Unproven(f"footprint {footprint!r} has no library nickname")
        if not nick or not name or any(c in name for c in "/\\:") or name in (".", ".."):
            raise Unproven(f"footprint {footprint!r} is not a plain Nickname:Name")
        self.text_variables = self._text_variables()
        entry = self._declared(self.project_dir / "fp-lib-table", nick, required=False)
        if entry is None:
            entry = self._declared(self.config / "fp-lib-table", nick, required=True)
        if entry is None:
            raise Unproven(f"no library table declares the nickname {nick!r} of footprint {footprint!r}")
        kind, uri, disabled = entry
        if kind != "KiCad" or disabled:
            raise Unproven(f"library {nick!r} is disabled or of type {kind!r}, not an enabled KiCad library")
        directory = self._path(uri, f"the uri of library {nick!r}")
        file = directory / f"{name}.kicad_mod"
        if not file.is_file():
            raise Unproven(f"library {nick!r} ({directory}) has no {name}.kicad_mod")
        return file

    def declared_names(self) -> tuple[list[str], list[str]]:
        """Every nickname of the project's table and of the global one, nested tables included; an absent table has none."""
        self.text_variables = self._text_variables()
        project, everyone = (
            [name for name, _entry in self._read(table, ())] if os.path.lexists(table) else []
            for table in (folder / f"{self.kind}-lib-table" for folder in (self.project_dir, self.config)))
        return project, everyone

    def _declared(self, table: Path, nick: str, *, required: bool) -> tuple[str, str, bool] | None:
        """``(type, uri, disabled)`` of the one entry for ``nick`` in ``table`` and the tables it nests, or None."""
        if not os.path.lexists(table):
            if required:
                raise Unproven(f"there is no global library table at {table}; start KiCad once to create it (or set "
                               "KICAD_CONFIG_HOME to the folder whose version subfolder holds it)")
            return None
        found = [entry for name, entry in self._read(table, ()) if name == nick]
        if len(found) > 1:
            raise Unproven(f"the nickname {nick!r} is declared {len(found)} times in {table} and the tables it nests")
        return found[0] if found else None

    def _read(self, table: Path, seen: tuple[Path, ...]) -> list[tuple[str, tuple[str, str, bool]]]:
        """Every library of ``table``, nested tables included. A table that is not wholly understood is refused."""
        def fail(why: str) -> Unproven:
            return Unproven(f"library table {table} {why}")

        if table.resolve() in seen or len(seen) > 4:
            raise fail("is nested in a cycle or too deeply")
        if not table.is_file():
            raise fail("cannot be read: it is not a file")
        try:
            read = library._read_table(table, self.kind).read
        except Exception as exc:  # noqa: BLE001 - a table KiCad skips or we cannot read may declare any nickname
            raise fail(f"cannot be read as KiCad reads it: {exc}") from exc
        out: list[tuple[str, tuple[str, str, bool]]] = []
        for row in read.rows:
            keys = [key for key, _value in row.members]
            if len(set(keys)) != len(keys) or not all(row.field(key) for key in ("name", "type", "uri")):
                raise fail("has a lib row with a repeated item or without a name, type or uri")
            nick, kind, uri, disabled = row.field("name"), row.field("type"), row.field("uri"), "disabled" in keys
            if kind == "Table":
                if disabled:
                    raise fail("has a disabled nested table")
                out += self._read(self._path(uri, f"the uri of the table nested in {table}"), (*seen, table.resolve()))
            else:
                out.append((nick, (kind, uri, disabled)))
        return out

    def _path(self, uri: str, what: str) -> Path:
        """``uri`` with its variables expanded, as KiCad opens it; it must end up absolute."""
        if uri != uri.strip() or (os.sep != "\\" and "\\" in uri):
            raise Unproven(f"{what}, the uri {uri!r}, has outer white space or a backslash, which KiCad reads otherwise")
        def value(match: re.Match) -> str:
            return self._variable(match[1] if match[1] is not None else match[2])

        expanded = _VARIABLE.sub(value, uri)
        if "$" in expanded or not Path(expanded).is_absolute():
            raise Unproven(f"{what}, {uri!r}, is not an absolute path")
        return _collapsed(expanded, what)

    def _variable(self, name: str) -> str:
        if name in self.text_variables:
            raise Unproven(f"the path variable {name} is also a project text variable, which KiCad may take instead")
        environment, configured = os.environ.get(name), self._configured().get(name)
        if environment == "" or configured == "":
            raise Unproven(f"the path variable {name} is set to an empty value")
        if name == "KIPRJMOD":
            if {environment, configured} - {None, str(self.project_dir)}:
                raise Unproven("KIPRJMOD is set outside the project to another folder")
            return str(self.project_dir)
        if environment and configured and environment != configured:
            raise Unproven(f"the path variable {name} differs between the environment and KiCad's settings")
        if environment or configured:
            return str(environment or configured)
        stock = {f"KICAD{self.major}_FOOTPRINT_DIR": "footprints", f"KICAD{self.major}_TEMPLATE_DIR": "template",
                 f"KICAD{self.major}_3DMODEL_DIR": "3dmodels"}.get(name)
        if stock is None:
            raise Unproven(f"the path variable {name} is not set")
        if why := kicad_cli.stock_left_out():
            raise Unproven(f"the path variable {name} is not set, and {why}")
        cli = kicad_cli.locate_kicad_cli().absolute()
        share = cli.parent.parent / "share" / "kicad" / stock
        if os.path.realpath(share) != os.path.realpath(Path(os.path.realpath(cli)).parent.parent / "share" / "kicad" / stock):
            raise Unproven(f"kicad-cli ({cli}) is a link into another folder, so KiCad's stock folder for {name} cannot be told")
        return str(share)

    def _text_variables(self) -> set[str]:
        """The names of the text variables of the project file(s) in the project folder."""
        names: set[str] = set()
        for project in sorted(self.project_dir.glob("*.kicad_pro")):
            try:
                variables = json.loads(project.read_text(encoding="utf-8")).get("text_variables")
                if variables is not None and not isinstance(variables, dict):
                    raise ValueError("text_variables is not an object")
            except Exception as exc:  # noqa: BLE001 - a variable may be redefined there
                raise Unproven(f"the project file {project.name} cannot be read: {type(exc).__name__}: {exc}") from exc
            names.update(variables or {})
        return names

    def _configured(self) -> dict:
        """The path variables set in KiCad's preferences (``kicad_common.json``)."""
        common = self.config / "kicad_common.json"
        if not os.path.lexists(common):
            return {}
        try:
            variables = (json.loads(common.read_text(encoding="utf-8")).get("environment") or {}).get("vars") or {}
            if not all(isinstance(value, str) for value in variables.values()):
                raise ValueError("a path variable is not text")
            return dict(variables)
        except Exception as exc:  # noqa: BLE001 - a variable may be redefined there
            raise Unproven(f"KiCad's settings {common} cannot be read: {type(exc).__name__}: {exc}") from exc
