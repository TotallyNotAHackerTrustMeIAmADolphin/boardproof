"""Which library a nickname means, over every library table a project folder holds (GitHub issue 696).

Shared by ``library_removal`` and ``library_pad_sizes``. Both ask one question: does ``nick:name``, written somewhere in the
project, mean an entry of this one library file? The answer is ``THIS``, ``OTHER`` or ``UNKNOWN``. ``OTHER`` is given only when
every declaration of the nickname, in every table of the folder (a second project in a subfolder has its own), the tables they
nest and KiCad's global table, is proven to be another library, and when no project the file can belong to leaves it undeclared:
those are the projects in the folders above the file, and all of them for a file outside the project folder. A symbol library
can be a folder of ``.kicad_sym`` files; it is ``THIS`` when the file lies in it. Letter case does not count.
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from boardproof import footprint_courtyard, gate_state
from boardproof.footprint_proof import ProvenResolver

THIS, OTHER, UNKNOWN = "this", "other", "unknown"
_ESCAPES = {
    "slash": "/", "backslash": "\\", "colon": ":", "dblquote": '"', "quote": "'", "lt": "<", "gt": ">", "bar": "|",
    "comma": ",", "space": " ", "tab": "\t", "return": "\n", "brace": "{",
}  # fmt: skip
_STOCK = re.compile(r"\$\{(KICAD\d+_(?:SYMBOL|FOOTPRINT)_DIR)\}/(?!.*\.\.)")
_ESCAPED = re.compile("{(" + "|".join(_ESCAPES) + ")}")


def plain(text: str) -> str:
    """``text`` as names are compared here: KiCad's ``{slash}`` forms resolved, no letter case, no outer white space
    and one form of an accented letter."""
    return unicodedata.normalize("NFC", _ESCAPED.sub(lambda m: _ESCAPES[m[1]], text)).casefold().strip()


@dataclass
class Folder:
    """Every file below a project folder, links followed, without the folders a new revision leaves out."""

    files: list[Path] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)
    unread: list[dict] = field(default_factory=list)


def walk(project: Path) -> Folder:
    out = Folder()
    chains = {str(project): frozenset({os.path.realpath(project)})}

    def failed(exc: OSError) -> None:
        out.unread.append({"file": shown(Path(exc.filename or project), project), "reason": f"the folder cannot be read: {exc.strerror}"})

    for directory, dirs, files in os.walk(project, followlinks=True, onerror=failed):
        out.left_out += [shown(Path(directory) / d, project) for d in dirs if gate_state._skipped_dir(d)]
        dirs[:] = sorted(d for d in dirs if not gate_state._skipped_dir(d))
        gate_state._prune_cycles(directory, dirs, chains)
        out.files += [Path(directory) / f for f in sorted(files)]
    return out


def shown(path: Path, project: Path) -> str:
    """The path below the project folder; the whole path of a file outside it."""
    try:
        return path.relative_to(project).as_posix()
    except ValueError:
        return str(path)


def own_file_problem(project: Path, path: Path) -> str | None:
    """Why ``path``, spelled below ``project``, is not a file or folder of the project itself, or None. A link on the way is
    refused also when it leads back into the folder: what is written there would be another file than the one named."""
    try:
        relative = path.relative_to(project)
    except ValueError:
        return "it is outside the project folder"
    if ".." in relative.parts:
        return "its path goes up with '..'"
    if os.path.realpath(path) != os.path.join(os.path.realpath(project), *relative.parts):
        return "it is reached through a link, so it may be a file outside the project folder"
    return None


def library_problem(library_name: str, library_dir: str) -> str | None:
    """Why these do not name a library of the project, or None. ``.`` is the project folder itself."""
    return footprint_courtyard._library_problem(library_name, "lib" if library_dir == "." else library_dir)


def exact_case(path: Path) -> bool:
    """Whether the folder holds a file spelled exactly like this: a Windows or macOS disk also opens another case."""
    try:
        return path.name in os.listdir(path.parent)
    except OSError:
        return False


class Nicknames:
    """``state(nick)`` of the library ``target`` (a ``.pretty`` folder for ``fp``, a ``.kicad_sym`` file for ``sym``)."""

    def __init__(self, project: Path, folder: Folder, kind: str, target: Path) -> None:
        self.kind = kind
        self.unread: list[dict] = []  # tables of the project folder that cannot be read, and rows whose library cannot be found
        self.libraries: list[Path] = []  # what the tables of the project folder point to
        self._target = os.path.realpath(target)
        self.shared_folder = False  # a table names a folder that holds the target: its files are one library
        self._rows: dict[str, set[str]] = {}
        self._declared: dict[Path, set[str]] = {project: set()}  # project folder -> the nicknames of its own table
        self._everywhere: set[str] = set()  # those of the global table
        self._blind = False  # a table is not readable: it may declare any nickname
        first = self._resolver(project)
        for table in folder.files:
            if table.suffix.casefold() == ".kicad_pro":
                self._declared.setdefault(table.parent, set())
            if table.name.casefold() == f"{kind}-lib-table":
                self._table(table, self._resolver(table.parent), project, own=True)
        shared = first.config / f"{kind}-lib-table"
        if os.path.lexists(shared):
            self._table(shared, first, project, own=False)

    def _resolver(self, folder: Path) -> ProvenResolver:
        out = ProvenResolver(folder)
        out.kind = self.kind
        return out

    def _table(self, table: Path, resolver: ProvenResolver, project: Path, *, own: bool) -> None:
        try:
            resolver.text_variables = resolver._text_variables()
            rows = resolver._read(table, ())
        except Exception as exc:  # noqa: BLE001 - it may declare any nickname, and name any library
            self._blind = True
            if own:
                self.unread.append({"file": shown(table, project), "reason": str(exc)})
            return
        names = self._declared.setdefault(table.parent, set()) if own else self._everywhere
        for nick, (kind, uri, _disabled) in rows:
            names.add(plain(nick))
            stock = _STOCK.match(uri)
            if stock and kind == "KiCad" and not any(stock[1] in names for names in (os.environ, resolver._configured(), resolver.text_variables)):
                self._rows.setdefault(plain(nick), set()).add(OTHER)  # not set by the user: KiCad's own folder, or nothing
                continue
            try:
                if kind != "KiCad":
                    raise ValueError(f"library {nick!r} has the type {kind!r}")
                path = resolver._path(uri, f"the uri of library {nick!r}")
                if own and not path.exists():
                    raise ValueError(f"library {nick!r} is not there: {path}")
            except Exception as exc:  # noqa: BLE001
                self._rows.setdefault(plain(nick), set()).add(UNKNOWN)
                if own:
                    self.unread.append({"file": shown(table, project), "reason": str(exc)})
                continue
            same = os.path.realpath(path).casefold() == self._target.casefold() or (path.exists() and os.path.exists(self._target) and os.path.samefile(path, self._target))
            if self.kind == "sym" and path.is_dir() and Path(self._target).is_relative_to(os.path.realpath(path)):
                same = self.shared_folder = True
            self._rows.setdefault(plain(nick), set()).add(THIS if same else OTHER)
            if own:
                self.libraries.append(path)

    def state(self, nick: str, file: Path) -> str:
        """What ``nick`` means in ``file``."""
        nick = plain(nick)
        found = self._rows.get(nick, set())
        if THIS in found:
            return THIS
        above = [names for folder, names in self._declared.items() if file.is_relative_to(folder)] or list(self._declared.values())
        if self._blind or not all(nick in names or nick in self._everywhere for names in above):
            # no table of a project it can belong to declares it: the library's own file name is taken as meant
            return THIS if not self._blind and nick == plain(Path(self._target).stem) else UNKNOWN
        return OTHER if found == {OTHER} else UNKNOWN
