"""Library registration, dedup, portability, and KLC-subset validation.

archived backlog P1-07. Registers assets produced by P1-05 (`asset_fetch.py`,
easyeda2kicad) or P1-06 (`footprint_gen.py`, kicad_tools generators) into a
project's local `sym-lib-table`/`fp-lib-table`.

kicad_tools has read support for fp-lib-table (`kicad_tools.footprints.
fp_lib_table`) but no write support, and no sym-lib-table module at all. Its
S-expression reader also reads these tables differently from KiCad: it
unescapes backslashes, and it reads '#' and ';' as comments (build ticket 76).
So this module reads both tables with its own `_Reader`, which follows the
grammar KiCad 10.0.7 reads them with (`library_table_grammar.h`, every rule
measured with kicad-cli), and uses kicad_tools only for URI expansion
(`expand_kicad_vars`) and for building the new row.

A registration never rewrites the table (build ticket 76; until then every
registration re-serialised the whole file, dropping `(disabled)`/`(hidden)`,
and a table it could not parse was replaced by one holding only the new
row). It inserts the one new row before the root's closing parenthesis and
keeps every other byte, saved through `write_layer.save_bytes` with a
self-check on the temporary file (`_verify_insertion`), which also refuses
when the table changed on disk after it was read. It writes only the
project's own table in `project_dir`, the one KiCad reads for that project.
A table this module will not edit is refused with `lib_table_unparseable`
and left byte-identical: everything KiCad 10.0.7 skips (a UTF-8 BOM,
anything its grammar rejects, the wrong root), bytes that are not UTF-8 and
an empty file. A table that is a symbolic or hard link is refused with
`lib_table_is_a_link`, since replacing it would cut the link; a table the
OS refuses to replace (usually because another program holds it open; a permission problem on
the folder gives the same code) gives `lib_table_in_use`; a table the process cannot write (a read-only
mode, checked by `write_layer.save_bytes` before it writes, because POSIX `os.replace` looks only at the
folder) gives `lib_table_read_only`. A nickname or library path
holding '"' or '\\' is refused too.

kicad_tools has zero KLC (KiCad Library Convention) support anywhere in
its module tree (checked directly, no hits). No other reasonable
in-process option exists (KiCad's own KLC checker lives in a separate
GitLab repo of lint scripts, not a library). `validate_klc` here is
therefore an explicit MINIMAL SUBSET of KLC -- a handful of objective,
well-documented, cheaply-checkable rules -- not full KLC compliance, and
says so in its own docstring/return so a caller can't mistake a pass here
for "this would pass klc.kicad.org's real checker."

Portability (added after this ticket started, per updated docs/ARCHITECTURE.md
"Library portability" / archived backlog P1-07 acceptance): every registered
entry MUST use a ${KIPRJMOD}-relative URI, never an absolute filesystem
path -- a project's libraries must survive being cloned/moved to another
machine. `register_library_asset` refuses (evidence-gated error, not a
silent absolute-path write) when the asset lives outside the project
directory tree, since there is no honest way to make an external path
project-relative without copying it -- that copy is a deliberate decision
for the caller to make explicitly, not something to do silently as a side
effect of registration. `check_project_portability` audits an existing
project's tables for the absolute-path violation this exists to prevent.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NoReturn

from mcp.server.mcpserver import MCPServer

from kicad_tools.footprints.fp_lib_table import expand_kicad_vars
from kicad_tools.schema import Footprint
from kicad_tools.sexp.parser import SExp

from boardproof import footprint_courtyard, footprint_library_diff, footprint_silk, kicad_lock, symbol_flag_parity, write_layer
from boardproof.courtyard_rewrite import BOARD_REWRITE_SENTENCE, REWRITE_SENTENCE
from boardproof.footprint_library_update import UPDATE_SENTENCE
from boardproof.silk_trim import TRIM_SENTENCE
from boardproof.thermal_via_pad import PAD_SENTENCE

# here and not in their modules, which import this one (library_pad_sizes, library_removal; issue 696)
SIZES_SENTENCE = (
    "Only the numbers of the pad's size and drill change, in the library footprint: the form of the drill (round or oval) and its offset, the "
    "shape, layers and every other property stay, and so do all other pads, graphics and the copies placed on a board. Take the change to the "
    "board with propose_library_footprint_update on the new revision."
)
MODELS_SENTENCE = (
    "Only the path of the named (model) entry changes, or a whole entry is added or removed; offset, scale, rotation, visibility, every other "
    "model and every other node stay, and no board is changed."
)
REMOVAL_SENTENCE = (
    "An entry is removed only when every sheet, board and library entry of the project was read and none names it; letter case, other nicknames "
    "of the library, variants, embedded symbols and further boards in the folder count. A file that cannot be read keeps every entry. A 3D "
    "model goes with its footprint unless anything else names a model of that file name. A footprint filter with a wildcard selects and does "
    "not name: tell the user about filters_that_select."
)

_TableKind = Literal["sym", "fp"]

_TABLE_FILENAME = {"sym": "sym-lib-table", "fp": "fp-lib-table"}
_TABLE_TAG = {"sym": "sym_lib_table", "fp": "fp_lib_table"}


_UTF8_BOM = b"\xef\xbb\xbf"
_KICAD_INDENT = "  "  # what KiCad 10.0.7 writes before each row of a lib table

# Refusal and self-check codes of register_library_asset (build ticket 76).
LIB_TABLE_UNPARSEABLE = "lib_table_unparseable"
LIB_TABLE_IS_A_LINK = "lib_table_is_a_link"
LIB_TABLE_IN_USE = "lib_table_in_use"
LIB_TABLE_READ_ONLY = "lib_table_read_only"
LIB_TABLE_NOT_WRITTEN = "lib_table_not_written"
WRITE_NOT_VERIFIED = "write_not_verified"
_CHANGED_ON_DISK = "changed on disk after"


class _TableUnreadable(Exception):
    """A lib table this module will not rewrite: ``problem`` says what is wrong with the file,
    ``fix`` what the user has to change; ``may_list_libraries`` is False only for a file that
    holds nothing but whitespace."""

    def __init__(self, path: Path, problem: str, fix: str, *, may_list_libraries: bool = True) -> None:
        super().__init__(f"{path}: {problem}")
        self.path = path
        self.problem = problem
        self.fix = fix
        self.may_list_libraries = may_list_libraries


@dataclass(frozen=True)
class _Row:
    """One ``(lib ...)`` row as KiCad 10.0.7 reads it: its members in file order, each
    ``(key, value)``; a field's value is the text of its token, or of its quoted string between
    the quotes, as written (10.0.7 does not unescape it); a flag's value is None."""

    members: tuple[tuple[str, str | None], ...]

    def field(self, key: str) -> str | None:
        """The value KiCad keeps for ``key``: its parser overwrites, so the last one given."""
        values = [value for name, value in self.members if name == key]
        return values[-1] if values else None


@dataclass(frozen=True)
class _TableText:
    """A lib table's content as KiCad 10.0.7 reads it (``_Reader``)."""

    tag: str
    version: str | None
    rows: tuple[_Row, ...]


@dataclass(frozen=True)
class _Table:
    """A lib table as read: its exact bytes (for a missing table, ``existed`` False, the empty
    table this module would create) and what KiCad reads in them."""

    path: Path
    raw: bytes
    text: str
    read: _TableText
    existed: bool


def _make_lib_entry(name: str, uri: str, *, lib_type: str = "KiCad", options: str = "", descr: str = "") -> SExp:
    lib = SExp.list("lib")
    for field_name, value in (("name", name), ("type", lib_type), ("uri", uri), ("options", options), ("descr", descr)):
        field = SExp.list(field_name)
        field.append(write_layer.string(value))
        lib.append(field)
    return lib


def _find_table_path(project_dir: Path, kind: _TableKind) -> Path:
    """The project's own table: KiCad reads a project's lib tables only from the project's
    directory, the one ``${KIPRJMOD}`` names. Not kicad_tools' ``find_project_fp_lib_table``:
    it walks up the directory tree and returned a parent project's table (delta review 1 of
    build ticket 76), whose ``${KIPRJMOD}`` is the parent."""
    return project_dir / _TABLE_FILENAME[kind]


def _line_col(text: str, position: int) -> str:
    """``line L, column C`` (both from 1) of ``position`` in ``text``; CRLF, LF and CR-only
    line endings each count as one line break."""
    before = text[:position].replace("\r\n", "\n").replace("\r", "\n")
    return f"line {before.count(chr(10)) + 1}, column {len(before) - (before.rfind(chr(10)) + 1) + 1}"


_SKIPS = "KiCad 10.0.7 skips such a table, so none of its libraries load"
# KiCad 10.0.7 reads a lib table with the PEGTL grammar of its library_table_grammar.h, without the
# escape rule that file has on KiCad's master branch (build ticket 76 fix round 2: every rule below
# measured with kicad-cli; a table the grammar rejects is skipped whole).
_TABLE_TYPES = ("sym_lib_table", "fp_lib_table", "design_block_lib_table")
_ROW_FIELDS = ("name", "type", "uri", "options", "descr")  # each with exactly one value
_ROW_FLAGS = ("disabled", "hidden")  # each without a value
_SPACE = " \t\n\r\v\f"  # PEGTL's space: what may stand between tokens; nothing else, no U+00A0
_TOKEN_STOP = "() \t\n\r"  # a token runs until one of these: '"', \v, \f and U+00A0 belong to it
_GRAMMAR = (
    "KiCad reads a lib table only in this form: the table's name right after its '(', at most one "
    "(version N) before the first row, then (lib ...) rows; a row holds (name X), (type X), (uri X), "
    "(options X) and (descr X) with one value each, and (disabled) and (hidden) without one, with no "
    "whitespace after their '(' or before their ')'"
)


class _Reader:
    """Reads a lib table's text as KiCad 10.0.7 does: its grammar rule by rule, a quoted string
    ending at the next '"' (10.0.7 has no escapes). ``table`` returns what KiCad reads, or raises
    ``_TableUnreadable`` at the first text the grammar rejects, naming what and where."""

    def __init__(self, path: Path, text: str) -> None:
        self.path = path
        self.text = text
        self.n = len(text)

    def where(self, pos: int) -> str:
        return _line_col(self.text, pos)

    def refuse(self, problem: str, fix: str) -> NoReturn:
        raise _TableUnreadable(self.path, f"{problem}: {_SKIPS}", fix)

    def refuse_token(self, pos: int, what: str, why: str, hint: str = "") -> NoReturn:
        where = self.where(pos)
        self.refuse(f"{what} at {where} {why}", f"correct or remove {what} at {where}{hint} ({_GRAMMAR})")

    def ends_inside(self, pos: int) -> NoReturn:
        where = self.where(pos)
        self.refuse(f"the file ends before the '(' at {where} is closed", f"add the missing ')' for the '(' at {where}")

    def skip_space(self, i: int) -> int:
        while i < self.n and self.text[i] in _SPACE:
            i += 1
        return i

    def token_end(self, i: int) -> int:
        while i < self.n and self.text[i] not in _TOKEN_STOP:
            i += 1
        return i

    def keyword(self, i: int, words: tuple[str, ...]) -> str | None:
        """The one of ``words`` at ``i``, if space, a parenthesis or the end follows it. KiCad
        matches a keyword as a prefix and then needs one of these, so "(name\\vX)" is a name
        although \\v belongs to a token."""
        for word in words:
            after = i + len(word)
            if self.text.startswith(word, i) and (after >= self.n or self.text[after] in _SPACE + "()"):
                return word
        return None

    def value(self, i: int) -> tuple[int, str, bool]:
        """The value at ``i`` (``i`` holds neither space nor a parenthesis): its end, its text,
        whether it was quoted. A string without its closing quote is refused."""
        if self.text[i] == '"':
            close = self.text.find('"', i + 1)
            if close < 0:
                where = self.where(i)
                self.refuse(
                    f"the string that starts at {where} has no closing quote",
                    f'add the missing closing quote (") to the string at {where}',
                )
            return close + 1, self.text[i + 1 : close], True
        end = self.token_end(i)
        return end, self.text[i:end], False

    def table(self, tag: str) -> _TableText:
        """The whole file, which must be one ``(<tag> ...)`` table and nothing else."""
        text, n = self.text, self.n
        if not text.startswith("("):
            first = self.skip_space(0)
            if first < n and text[first] == "(":
                self.refuse(
                    f"whitespace before the table's opening '(' at {self.where(first)}; KiCad reads a lib table only "
                    "if '(' is its first character",
                    "remove the whitespace before the table's opening '(' (the file must start with it)",
                )
            if text[0] == ")":
                self.refuse(f"a ')' at {self.where(0)} comes before the table's opening '('", "remove that ')'")
            self.refuse(f"text at {self.where(0)} comes before the table's opening '('", "remove the text before the table")
        name = text[1 : self.token_end(1)]
        if 1 < n and text[1] in _SPACE:
            self.refuse(
                f"whitespace after the '(' at {self.where(0)} that opens the table; KiCad accepts none there",
                f"remove the whitespace after the table's opening '(' at {self.where(0)}",
            )
        if name.startswith('"'):
            self.refuse_quoted(1, name)
        if self.keyword(1, _TABLE_TYPES) != tag:
            self.wrong_root(name, tag)
        i = self.skip_space(1 + len(tag))
        version: str | None = None
        rows: list[_Row] = []
        while i < n and text[i] == "(":
            j = self.skip_space(i + 1)
            if j == i + 1 and self.keyword(j, ("version",)):
                if rows:
                    where = self.where(i)
                    self.refuse(
                        f"(version ...) at {where} comes after a (lib ...) row; KiCad accepts it only before the first row",
                        f"move (version ...) at {where} before the first (lib ...) row ({_GRAMMAR})",
                    )
                if version is not None:
                    where = self.where(i)
                    self.refuse(
                        f"a second (version ...) at {where}; KiCad accepts only one",
                        f"remove the second (version ...) at {where}",
                    )
                i, version = self.field(i, "version")
            elif text.startswith("lib", j):
                i, row = self.row(i, j)
                rows.append(row)
            else:
                self.not_a_member(i, "a lib table")
            i = self.skip_space(i)
        if i >= n:
            self.ends_inside(0)
        if text[i] != ")":
            self.refuse_token(i, repr(self.bare(i)), "stands bare in the table")
        close = i
        i = self.skip_space(i + 1)
        if i < n:
            where, end = self.where(i), self.where(close)
            if text[i] == "(":
                self.refuse(
                    f"the ')' at {end} closes the table, and more rows follow it at {where}",
                    f"remove the extra ')' that closes the table early (at {end} or before it), so the rows "
                    "after it are inside the table again",
                )
            self.refuse(
                f"text at {where} follows the table's closing ')' at {end}",
                f"remove the text after the table's last ')' (from {where})",
            )
        return _TableText(tag, version, tuple(rows))

    def bare(self, i: int) -> str:
        """The token or quoted string at ``i``, for a message."""
        if self.text[i] == '"':
            close = self.text.find('"', i + 1)
            return self.text[i : close + 1] if close >= 0 else self.text[i : self.token_end(i)]
        return self.text[i : self.token_end(i)]

    def wrong_root(self, name: str, tag: str) -> NoReturn:
        found = f"({name} ...)" if name else "a table without a name"
        raise _TableUnreadable(
            self.path,
            f"its root is {found}, not ({tag} ...)",
            f"check that the right file is in this place: {self.path.name} must hold a ({tag} ...) table",
        )

    def refuse_quoted(self, pos: int, name: str) -> NoReturn:
        what, where = f"({name} ...)", self.where(pos)
        self.refuse(
            f"a quoted name at {where}, in {what}; KiCad reads the name of a list only unquoted",
            f"correct or remove {what} at {where} ({_GRAMMAR})",
        )

    def field(self, i: int, key: str) -> tuple[int, str]:
        """The ``(key value)`` at ``i``, ``key`` right after the '(': its end and its value."""
        text, n, what = self.text, self.n, f"({key} ...)"
        k = i + 1 + len(key)
        s = self.skip_space(k)
        if s >= n:
            self.ends_inside(i)
        if text[s] == ")":
            self.refuse_token(i, what, "does not hold a value")
        if text[s] == "(":
            self.refuse_token(i, what, "holds a list, not a value")
        end, value, quoted = self.value(s)
        if end >= n:
            self.ends_inside(i)
        if text[end] == ")":
            return end + 1, value
        if text[end] in _SPACE:
            after = self.skip_space(end)
            if after < n and text[after] == ")":
                self.refuse_token(i, what, "has whitespace before its ')'; KiCad accepts none there")
            self.refuse_token(i, what, "holds more than one value")
        hint = ""
        if quoted and value.endswith("\\"):
            hint = "; KiCad's string ends at the first '\"' after its opening one: a backslash does not escape a quote"
        self.refuse_token(i, what, f"has text after its value, at {self.where(end)}", hint)

    def row(self, i: int, j: int) -> tuple[int, _Row]:
        """The ``(lib ...)`` row whose '(' is at ``i`` and whose ``lib`` is at ``j``."""
        text, n, where = self.text, self.n, self.where(i)
        k = j + 3
        if k >= n:
            self.ends_inside(i)
        if text[k] not in _SPACE:
            if text[k] == ")":
                self.refuse_token(i, "(lib ...)", "is an empty row")
            if text[k] == "(":
                self.refuse(
                    f"no whitespace after 'lib' at {where}; KiCad needs at least one before the row's first field",
                    f"correct or remove (lib ...) at {where} ({_GRAMMAR})",
                )
            self.not_a_member(i, "a lib table")
        m = self.skip_space(k)
        members: list[tuple[str, str | None]] = []
        while True:
            if m >= n:
                self.refuse(
                    f"the (lib ...) row at {where} has no closing ')'",
                    f"add the missing ')' at the end of the row at {where}",
                )
            if text[m] == ")":
                if not members:
                    self.refuse_token(i, "(lib ...)", "is an empty row")
                return m + 1, _Row(tuple(members))
            if text[m] != "(":
                self.refuse_token(m, repr(self.bare(m)), "stands bare in a (lib ...) row")
            head = self.keyword(m + 1, _ROW_FIELDS + _ROW_FLAGS)
            if head in _ROW_FIELDS:
                end, value = self.field(m, head)
                members.append((head, value))
            elif head in _ROW_FLAGS and text.startswith(f"({head})", m):
                end = m + len(head) + 2
                members.append((head, None))
            elif head in _ROW_FLAGS:
                self.refuse_token(m, f"({head} ...)", f"holds a value or whitespace; KiCad accepts it only as ({head})")
            elif self.keyword(self.skip_space(m + 1), ("lib",)):
                self.refuse(
                    f"the (lib ...) row at {where} is not closed before the (lib ...) at {self.where(m)}: either "
                    "the first row lacks its ')' or the second is nested inside it; a row holds only fields and "
                    "flags, never another row",
                    f"check the row at {where}: add its missing ')', or remove the nested (lib ...) at "
                    f"{self.where(m)}",
                )
            else:
                self.not_a_member(m, "a (lib ...) row")
            m = self.skip_space(end)

    def not_a_member(self, i: int, place: str) -> NoReturn:
        """Refuse the list at ``i``, which is none of the lists KiCad accepts in ``place``."""
        j = self.skip_space(i + 1)
        head = self.text[j : self.token_end(j)]
        if j >= self.n:
            self.ends_inside(i)
        if head.startswith('"'):
            self.refuse_quoted(j, head)
        if j > i + 1:
            what, where = f"({head} ...)", self.where(i)
            self.refuse(
                f"whitespace after the '(' at {where}, in {what}; KiCad accepts none there",
                f"correct or remove {what} at {where} ({_GRAMMAR})",
            )
        for key in (*_ROW_FIELDS, "version"):
            if head.startswith(key + '"'):
                where = self.where(i)
                self.refuse(
                    f"no whitespace between '{key}' and its value at {where}",
                    f"correct or remove ({key} ...) at {where} ({_GRAMMAR})",
                )
        what = f"({head} ...)" if head else "a list without a name"
        self.refuse_token(i, what, f"is not a token KiCad knows in {place}")


def _read_table(path: Path, kind: _TableKind) -> _Table:
    """The table at ``path`` as bytes and as KiCad reads them, or ``_TableUnreadable`` if this
    module will not edit it. A missing table reads as the empty table (``(version 7)``, no
    rows), in the line ending KiCad writes on this platform.

    Refused, never repaired: a UTF-8 byte-order mark, bytes that are not UTF-8, an empty file,
    and everything KiCad 10.0.7's grammar rejects (``_Reader``), a root other than
    ``(<kind>_lib_table ...)`` included. KiCad 10.0.7 skips every one of these tables except
    the non-UTF-8 one (measured with kicad-cli, build ticket 76)."""
    tag = _TABLE_TAG[kind]
    if not path.is_file():
        root = SExp.list(tag)
        version = SExp.list("version")
        version.append(write_layer.number(7))
        root.append(version)
        text = (write_layer.serialise(root) + "\n").replace("\n", os.linesep)
        return _Table(path, text.encode("utf-8"), text, _Reader(path, text).table(tag), existed=False)
    raw = path.read_bytes()
    if raw.startswith(_UTF8_BOM):
        raise _TableUnreadable(
            path,
            f"a UTF-8 byte-order mark at line 1, column 1 (bytes EF BB BF), before the table's opening '(': {_SKIPS}",
            "re-save it as UTF-8 without a byte-order mark",
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        offset = exc.args[2]  # UnicodeDecodeError(encoding, object, start, end, reason)
        before = raw[:offset].decode("utf-8")
        raise _TableUnreadable(
            path,
            f"byte 0x{raw[offset]:02X} at {_line_col(before, len(before))} is not UTF-8; KiCad 10.0.7 still loads "
            "this table, but register_library_asset edits only UTF-8 tables",
            "re-save it as UTF-8 (KiCad writes its tables as UTF-8)",
        ) from exc
    if not text.strip(_SPACE):
        raise _TableUnreadable(
            path,
            f"the file is empty (it holds no ({tag} ...) table)",
            "delete this empty file, which lists no libraries (register_library_asset then creates a new table)",
            may_list_libraries=False,
        )
    return _Table(path, raw, text, _Reader(path, text).table(tag), existed=True)


def _entries(table: _Table) -> list[dict]:
    """Return [{"name", "type", "uri", "options", "descr", "disabled", "hidden",
    "resolved_path"}] for every row with a name and a uri, each value as KiCad 10.0.7 reads it
    (``_Reader``; kicad_tools' reader unescapes backslashes and reads '#' as a comment, which
    KiCad does not). Only for reading: a registration never rewrites a row (``_insert_row``)."""
    kiprjmod = table.path.parent.resolve()
    entries = []
    for row in table.read.rows:
        fields = {key: row.field(key) or "" for key in _ROW_FIELDS}
        flags = {flag: (flag, None) in row.members for flag in _ROW_FLAGS}
        if not fields["name"] or not fields["uri"]:
            continue
        resolved = expand_kicad_vars(fields["uri"], kiprjmod) if fields["type"] == "KiCad" else None
        entries.append({**fields, **flags, "resolved_path": resolved})
    return entries


def _parse_table(path: Path, kind: _TableKind) -> list[dict]:
    """The rows of the table at ``path`` (``_entries``); [] if it does not exist. Raises
    ``_TableUnreadable`` for a table that exists but cannot be parsed, never returns [] for it
    (build ticket 76: that [] made the registration replace the user's table)."""
    if not path.is_file():
        return []
    return _entries(_read_table(path, kind))


def _insert_row(table: _Table, row: SExp) -> tuple[int, bytes]:
    """Where the new row goes and its bytes: on its own line before the root's closing
    parenthesis, in the table's own line ending and row indent. Every other byte of the file
    stays as it was, so a row this tool does not add keeps every token, (disabled) and
    (hidden) included, byte for byte. A CR-only table gets CR (KiCad 10.0.7 loads one)."""
    text = table.text
    eol = next((e for e in ("\r\n", "\n", "\r") if e in text), os.linesep)
    indent = _KICAD_INDENT
    for line in text.splitlines():
        stripped = line.lstrip(" \t")
        if stripped.startswith(("(lib", "(version")):
            indent = line[: len(line) - len(stripped)] or _KICAD_INDENT
    close = len(text.rstrip(_SPACE)) - 1
    line_start = max(text.rfind("\n", 0, close), text.rfind("\r", 0, close)) + 1
    row_text = indent + write_layer.serialise(row, compact=True) + eol
    if text[line_start:close].strip(" \t"):
        at, segment = close, eol + row_text  # the closing parenthesis shares its line with a row
    else:
        at, segment = line_start, row_text
    return len(text[:at].encode("utf-8")), segment.encode("utf-8")


class _NotVerified(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def _verify_insertion(temp: Path, table: _Table, at: int, segment: bytes, row: SExp) -> list[str]:
    """The self-check (decision 4) on the temporary file, just before it replaces the table:
    the table on disk is still the one read (nothing saved it meanwhile), the temporary file's
    bytes are the source's bytes with exactly ``segment`` inserted at ``at``, and KiCad 10.0.7
    reads it (``_Reader``) as the same table with ``row`` as its last row, member for member in
    order. Returns the mismatches; empty means verified.

    It runs once, before ``write_layer``'s move and the retries of a Windows sharing denial
    that build ticket 78 added to it: a save by another program while the move is retried
    (up to about 3 s, only while that program holds the table open) is not seen here."""
    problems = []
    try:
        on_disk: bytes | None = table.path.read_bytes()
    except FileNotFoundError:
        on_disk = None
    if on_disk != (table.raw if table.existed else None):
        problems.append(
            f"{table.path.name} {_CHANGED_ON_DISK} register_library_asset read it (KiCad or another program "
            "saved it meanwhile)"
        )
    written = temp.read_bytes()
    end = at + len(segment)
    if written[:at] != table.raw[:at]:
        problems.append(f"the bytes before the new row differ from {table.path.name}'s")
    if written[at:end] != segment:
        problems.append("the new row was not written as built")
    if written[end:] != table.raw[at:]:
        problems.append(f"the bytes after the new row differ from {table.path.name}'s")
    try:
        reread = _Reader(table.path, written.decode("utf-8")).table(table.read.tag)
    except (UnicodeDecodeError, _TableUnreadable) as exc:
        reason = exc.problem if isinstance(exc, _TableUnreadable) else f"it is not UTF-8 ({exc})"
        return problems + [f"the written table does not parse as KiCad 10.0.7 reads it: {reason}"]
    new = tuple((field.name, field.get_string(0)) for field in row.children)
    want = [table.read.version] + [r.members for r in table.read.rows] + [new]
    have = [reread.version] + [r.members for r in reread.rows]
    if have != want:
        missing = [m for m in want if m not in have]
        unexpected = [m for m in have if m not in want]
        problems.append(
            f"the reloaded table is not the source plus the new row (missing: {missing[:5]}, "
            f"unexpected: {unexpected[:5]})"
        )
    return problems


def _write_table(table: _Table, row: SExp) -> list[str]:
    """Insert ``row`` into ``table`` through ``write_layer.save_bytes``: a temporary sibling,
    verified by ``_verify_insertion``, moved onto the table only on a match. Returns the
    mismatches; on any the table is untouched and the temporary file removed. An ``OSError``
    (the table held open past the retries, a full disk) propagates, the table untouched.

    Not ``write_layer.save``: it has no lib-table kind (kicad-cli has no parse check for a lib
    table) and re-serialises the whole tree, which would re-lay every row. The new row itself
    is built from the layer's typed atoms and serialised by it."""
    at, segment = _insert_row(table, row)

    def verify(temp: Path) -> None:
        problems = _verify_insertion(temp, table, at, segment, row)
        if problems:
            raise _NotVerified(problems)

    try:
        write_layer.save_bytes(table.raw[:at] + segment + table.raw[at:], table.path, verify=verify)
    except _NotVerified as exc:
        return exc.problems
    return []


def _link(path: Path) -> _TableUnreadable | None:
    """Why the table at ``path`` must not be replaced although it may parse: it is a symbolic
    or hard link, and ``os.replace`` would put a plain file in its place, cutting the project
    off from the table it shares (review round 1 of build ticket 76). None if it is neither."""
    if path.is_symlink():
        try:
            target = f" to {os.readlink(path)}"
        except OSError:
            target = ""
        what = f"it is a symbolic link{target}"
    elif path.is_file() and path.stat().st_nlink > 1:
        what = f"it is a hard link (the same file has {path.stat().st_nlink} names)"
    else:
        return None
    return _TableUnreadable(
        path,
        f"{what}, and replacing it would put a plain file in its place and cut this project off from the "
        "table it shares",
        "add the library through KiCad's library manager, or replace the link with a plain copy of the table "
        "if this project should keep its own",
    )


def _refusal(code: str, table_path: Path, exc: _TableUnreadable) -> str:
    """The reason of a table this module refuses to edit: what is wrong, that nothing was
    written, what the user has to do, and that the agent must not touch the file."""
    return (
        f"{code}: {table_path} cannot be edited: {exc.problem}. Nothing was written; the file is unchanged. "
        f"Ask the user to {exc.fix}, then call register_library_asset again. Do not edit this file yourself"
        + (
            "; do not delete, recreate or rewrite it either: it lists the user's other libraries."
            if exc.may_list_libraries
            else "."
        )
    )


def _not_replaced(table_path: Path, exc: OSError) -> dict:
    """The result when the verified table could not be moved into place (or its temporary
    file not written): ``write_layer`` left the table untouched. A ``PermissionError`` is
    either ``save_bytes``' own refusal of a table the process cannot write (before anything is
    written) or the OS refusing the replace (usually another program holding the table open, or a
    permission problem on the folder), after build
    ticket 78's retries (delta review 1 of build ticket 76: it escaped as a raw exception)."""
    notes = "".join(f"; {note}" for note in getattr(exc, "__notes__", []))
    if isinstance(exc, PermissionError) and table_path.exists() and not os.access(table_path, os.W_OK):
        code, cause, ask = (
            LIB_TABLE_READ_ONLY,
            "the file is read-only",
            "make it writable (clear its read-only attribute or fix its permissions)",
        )
    elif isinstance(exc, PermissionError):
        code, cause, ask = (
            LIB_TABLE_IN_USE,
            "another program (KiCad's library manager, an editor, a sync or backup tool) probably holds it open",
            "close the program that holds it open",
        )
    else:
        code, cause, ask = (
            LIB_TABLE_NOT_WRITTEN,
            "the file system refused the write",
            "check the disk and the file's permissions",
        )
    return {
        "status": "error",
        "code": code,
        "table": str(table_path),
        "reason": (
            f"{code}: {table_path} could not be replaced ({exc}{notes}): {cause}. Nothing was written; the file "
            f"is unchanged. Ask the user to {ask}, then call register_library_asset again. "
            "Do not edit this file yourself."
        ),
    }


def _register_one(project_dir: Path, asset_path: Path, kind: _TableKind, nickname: str | None) -> dict:
    project_dir = project_dir.resolve()
    asset_path = asset_path.resolve()

    try:
        relative = asset_path.relative_to(project_dir)
    except ValueError:
        return {
            "status": "error",
            "reason": (
                f"'{asset_path}' is outside the project directory '{project_dir}' -- refusing to register it "
                "with an absolute path (this project's libraries must stay portable across machines, see "
                "docs/ARCHITECTURE.md). Copy the asset under the project directory first, then register the copy."
            ),
        }

    uri = f"${{KIPRJMOD}}/{relative.as_posix()}"
    # A nickname is one token of a lib id: refuse any line break instead of writing it
    # (build ticket 25). A '"' cannot be written so that KiCad 10.0.7 reads it: it ends a string
    # at the next quote and does not unescape, so (name "a\"b") makes it skip the whole table. It
    # reads a '\' as written, but the grammar on KiCad's development (master) branch reads it as the
    # start of an escape, so a '\' would likely not survive the next KiCad release (build ticket 76).
    for field, text in (("nickname", nickname or ""), ("library path", uri)):
        if "\n" in text or "\r" in text:
            return {"status": "error", "reason": f"line break in {field} {text!r}: it must be one line; nothing was written"}
        if '"' in text or "\\" in text:
            return {
                "status": "error",
                "reason": (
                    f"{field} {text!r} holds a '\"' or '\\': KiCad 10.0.7 cannot read a '\"' in a lib table "
                    "string, and KiCad's development branch reads '\\' as the start of an escape; nothing was "
                    "written"
                ),
            }
    table_path = _find_table_path(project_dir, kind)
    link = _link(table_path)
    if link is not None:
        return {
            "status": "error",
            "code": LIB_TABLE_IS_A_LINK,
            "table": str(table_path),
            "reason": _refusal(LIB_TABLE_IS_A_LINK, table_path, link),
        }
    try:
        table = _read_table(table_path, kind)
    except _TableUnreadable as exc:
        return {
            "status": "error",
            "code": LIB_TABLE_UNPARSEABLE,
            "table": str(table_path),
            "parse_error": exc.problem,
            "reason": _refusal(LIB_TABLE_UNPARSEABLE, table_path, exc),
        }
    entries = _entries(table)

    for e in entries:
        if e["resolved_path"] is not None and e["resolved_path"] == asset_path:
            result = {"status": "already_present", "nickname": e["name"], "uri": e["uri"], "table": str(table_path)}
            if e["disabled"]:
                result["disabled"] = True
                result["note"] = (
                    f"this library's row in {table_path} is disabled, so KiCad does not load it; the row was "
                    "left as it is. The user can enable it in KiCad's library manager."
                )
            return result

    requested_nickname = nickname or asset_path.stem
    # Every row's name, also of a row _entries skips (no uri): KiCad keys libraries by nickname.
    existing_names = {value for row in table.read.rows for key, value in row.members if key == "name"}
    final_nickname = requested_nickname
    suffix = 2
    while final_nickname in existing_names:
        final_nickname = f"{requested_nickname}_{suffix}"
        suffix += 1

    try:
        row = _make_lib_entry(final_nickname, uri)
    except write_layer.InvalidStringError as exc:
        return {"status": "error", "reason": f"{exc}; nothing was written"}
    try:
        problems = _write_table(table, row)
    except (write_layer.ReadOnlyFileError, write_layer.LinkedFileError) as exc:
        return _not_replaced(table_path, exc)
    except write_layer.WriteLayerError as exc:
        if exc.code != write_layer.kicad_lock.CODE:
            raise
        return write_layer.lock_refusal_result(exc)
    except OSError as exc:
        return _not_replaced(table_path, exc)
    if problems:
        return {
            "status": "error",
            "code": WRITE_NOT_VERIFIED,
            "table": str(table_path),
            "mismatches": problems,
            "reason": (
                f"{WRITE_NOT_VERIFIED}: the new {table_path.name} did not verify ({'; '.join(problems)}); "
                f"{table_path} was left unchanged. "
                + (
                    "Call register_library_asset again: it reads the table anew."
                    if any(_CHANGED_ON_DISK in m for m in problems)
                    else "Report this to the user; do not edit the table yourself."
                )
            ),
        }

    result = {"status": "ok", "nickname": final_nickname, "uri": uri, "table": str(table_path)}
    if final_nickname != requested_nickname:
        result["note"] = f"requested nickname '{requested_nickname}' was already taken by a different path; used '{final_nickname}'"
    return result


def build(mcp: MCPServer) -> list[str]:
    def register_library_asset(
        project_dir: str,
        symbol_lib_path: str | None = None,
        footprint_lib_path: str | None = None,
        nickname: str | None = None,
    ) -> dict:
        """Register a symbol library (.kicad_sym) and/or footprint library
        (.pretty directory) into the project's local sym-lib-table/
        fp-lib-table, deduped by resolved path. Both paths must live under
        project_dir -- entries are always written as ${KIPRJMOD}-relative
        URIs, never absolute, so the project stays portable across
        machines. Pass whichever of symbol_lib_path/footprint_lib_path is
        relevant; at least one is required.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        if symbol_lib_path is None and footprint_lib_path is None:
            return {"status": "error", "reason": "at least one of symbol_lib_path/footprint_lib_path is required"}

        project_path = Path(project_dir)
        out: dict = {}
        if symbol_lib_path is not None:
            out["symbol"] = _register_one(project_path, Path(symbol_lib_path), "sym", nickname)
        if footprint_lib_path is not None:
            out["footprint"] = _register_one(project_path, Path(footprint_lib_path), "fp", nickname)

        for refused in out.values():
            if refused.get("code") == kicad_lock.CODE:  # one answer in the one refusal shape; the parts stay listed
                return {**refused, **out}
        statuses = {v["status"] for v in out.values()}
        out["status"] = "error" if "error" in statuses else ("ok" if "ok" in statuses else "already_present")
        return out

    def check_project_portability(project_dir: str) -> dict:
        """Audit a project's sym-lib-table/fp-lib-table for entries that
        would break if the project were moved to another machine: any URI
        that is a raw absolute filesystem path rather than a ${KIPRJMOD}-
        or KiCad-env-var-relative reference. Evidence-gated: reports which
        tables could/couldn't be read, never silently skips a missing or
        unparseable table.
        """
        project_path = Path(project_dir)
        if not project_path.is_dir():
            return {"status": "incomplete", "reason": f"'{project_dir}' is not a directory"}

        violations = []
        tables_checked = []
        unreadable_tables = []
        for kind in ("sym", "fp"):
            table_path = _find_table_path(project_path, kind)
            if not table_path.is_file():
                continue
            try:
                entries = _parse_table(table_path, kind)
            except _TableUnreadable as exc:
                unreadable_tables.append(
                    {"table": str(table_path), "kind": kind, "code": LIB_TABLE_UNPARSEABLE, "parse_error": exc.problem}
                )
                continue
            tables_checked.append(str(table_path))
            for e in entries:
                uri = e["uri"]
                is_relative_ref = uri.startswith("${") or uri.startswith("file://${")
                if not is_relative_ref:
                    violations.append(
                        {
                            "table": kind,
                            "table_path": str(table_path),
                            "nickname": e["name"],
                            "uri": uri,
                            "reason": "absolute path, not ${KIPRJMOD}- or env-var-relative",
                        }
                    )

        result = {
            "status": "incomplete" if unreadable_tables else ("ok" if not violations else "violations_found"),
            "tables_checked": tables_checked,
            "violation_count": len(violations),
            "violations": violations,
            "not_checked": "the global library tables of the user's KiCad settings",
        }
        if not tables_checked and not unreadable_tables:
            result["status"] = "incomplete"
            result["reason"] = (
                "no sym-lib-table or fp-lib-table in this folder, so nothing was audited; a project that uses library "
                "parts then takes them from the global tables"
            )
        if unreadable_tables:
            result["unreadable_tables"] = unreadable_tables
            result["reason"] = (
                f"{len(unreadable_tables)} lib table(s) cannot be parsed and were not audited; see unreadable_tables"
            )
        return result

    def validate_klc(footprint_path: str) -> dict:
        """Check a .kicad_mod footprint against a MINIMAL SUBSET of the
        KiCad Library Convention -- NOT full KLC compliance (kicad_tools
        has no KLC support at all, and no other in-process checker was
        available; this covers only a few objective, cheaply-checkable
        rules). Checked: reference designator is the literal placeholder
        "REF**" (KLC G1.1), a Value field is present, a component
        attribute (smd/through_hole) is declared, and a courtyard outline
        (F.CrtYd/B.CrtYd) and fab-layer outline (F.Fab/B.Fab) both exist, and the courtyard
        encloses every pad (courtyard_encloses_pads, an error: measured from the raw pad
        (at)/(size), drill offset and trapezoid delta and the courtyard items, a custom pad also
        by its primitives; a pad that cannot be measured (a padstack, an unknown token) fails the
        check, never passes it; "courtyard" in the result holds the
        boxes and the uncovered pad numbers, or "unmeasurable" with the reason).
        NOT checked: pad sizing/spacing against IPC-7351 tables, silkscreen
        clearance (see check_footprint_silk), 3D model association, naming-convention rules, and
        everything else in the real KLC document.
        """
        path = Path(footprint_path)
        if not path.is_file():
            return {"status": "incomplete", "reason": f"file not found: {footprint_path}"}

        try:
            node = write_layer.load(path)
            fp = Footprint.from_sexp(node)
        except Exception as exc:  # noqa: BLE001 -- evidence-gated
            return {"status": "incomplete", "reason": f"failed to parse footprint: {exc}"}

        checks = {}
        reference_text = getattr(fp.reference, "text", fp.reference) if fp.reference is not None else None
        checks["reference_is_REF_placeholder"] = reference_text == "REF**"

        value_text = getattr(fp.value, "text", fp.value) if fp.value is not None else None
        checks["has_value_field"] = bool(value_text)

        checks["has_component_attribute"] = fp.attr in ("smd", "through_hole")

        layers = {getattr(g, "layer", None) for g in (fp.graphics or [])}
        checks["has_courtyard_outline"] = bool(layers & {"F.CrtYd", "B.CrtYd"})
        checks["has_fab_layer_outline"] = bool(layers & {"F.Fab", "B.Fab"})

        fit: dict | None = None
        try:
            fit = footprint_courtyard.check(node)
            checks["courtyard_encloses_pads"] = fit["encloses"]
        except Exception as exc:  # noqa: BLE001 -- unmeasurable is a failed check, never a pass
            checks["courtyard_encloses_pads"] = False
            fit = {"unmeasurable": str(exc)}

        failed = [name for name, passed in checks.items() if not passed]
        return {
            "status": "ok" if not failed else "violations_found",
            "checks": checks,
            "failed_checks": failed,
            "courtyard": fit,
            "scope": "minimal subset only -- see validate_klc's docstring for exactly what is and isn't checked",
        }

    def check_footprint_silk(
        path: str,
        manufacturer: str = "jlcpcb",
        layer_count: int = 2,
        silk_to_pad_mm: float | None = None,
        min_line_width_mm: float | None = None,
        min_text_height_mm: float | None = None,
        config_id: str | None = None,
    ) -> dict:
        """Read-only measurement of library silkscreen, not a pass claim. path is one .kicad_mod, a folder of
        them (a .pretty) or a .kicad_pcb (each distinct footprint it uses). Per footprint it lists every silk
        item closer to its own pad than the limit (edge to edge, mm, negative = overlap), every silk stroke
        thinner than the minimum line width, every visible silk text below the minimum height or stroke and
        every solid dot or filled shape narrower than the minimum line width. Limits come from the manufacturer
        profile; a given override replaces the profile's figure; a limit that is not known is listed in
        not_checked and makes the status incomplete. Findings flag approximate figures. Anything unmeasurable
        is in unmeasured (status incomplete); none_found only says no listed limit was broken for what was
        measured. `config_id` picks the fab's rule set by name as in get_manufacturer_design_rules (required for
        eurocircuits). Writes nothing."""
        return footprint_silk.check_path(
            path, manufacturer, layer_count, silk_to_pad_mm, min_line_width_mm, min_text_height_mm, config_id
        )

    def compare_footprints_to_library(pcb_path: str, references: str = "*") -> dict:
        """Read-only: name how each placed footprint differs from its library .kicad_mod (KiCad's lib_footprint_mismatch
        says only that it does). references: comma-separated patterns (* and ?) over reference designators, default all.
        Per differing footprint: pads missing on the board (thermal-via pads included, with number, place and drill), pads
        only the board has, pads whose size, shape, layers, drill or place changed, graphic items missing or extra,
        footprint attributes and library-level settings. Compared in the footprint frame (a pad angle on the board is
        board-absolute). Not compared: position, orientation, nets, fields, uuids, component classes, locked state. A footprint whose library
        or file cannot be found or read, that is on the back of the board or holds a token not compared is listed as
        unresolved or incomplete, never as no difference. A library from another KiCad version can show version skew
        (model path variables, description text) as differences. Writes nothing."""
        return footprint_library_diff.compare_board(pcb_path, references)

    def check_symbol_flag_parity(root_sch: str, pcb_path: str | None = None) -> dict:
        """Read-only: list every placed symbol whose in_bom, dnp or on_board flag disagrees with its footprint's attributes
        (exclude_from_bom, dnp) or whose on_board no still has a footprint on the board, the case behind KiCad's parity message
        "exclude from BOM differs". The attributes are read from the board's footprints (pcb_path, default the .kicad_pcb next to
        root_sch; the empty board project_create writes makes every row no_footprint, status incomplete) and, with no board, from
        each symbol's library footprint; the result names the source. Symbols are matched to footprints by reference, KiCad's
        parity check by footprint path, so a stale path can differ. A symbol with no
        footprint to compare with, an unresolved library, an unreadable file or flag and a reference that is not unique are
        listed as incomplete, unresolved or no_footprint and never count as no difference. Fix the symbol side with
        set_symbol_flags. Writes nothing."""
        return symbol_flag_parity.check(root_sch, pcb_path)

    def list_adopted_courtyard_errors(pcb_path: str, library_name: str = "project_parts", library_dir: str = "lib") -> dict:
        """Read-only: list the footprints of the project's adopted library (library_dir/library_name.pretty,
        beside the board) whose courtyard does not enclose every pad, each with the pad numbers, the
        courtyard box, the pads' box and the box a new adoption would set. Writes nothing."""
        return footprint_courtyard.list_adopted(pcb_path, library_name, library_dir)

    def list_board_courtyard_errors(pcb_path: str, library_name: str = "project_parts", library_dir: str = "lib") -> dict:
        """Read-only: list every footprint placed on the board whose courtyard does not enclose every pad, from any library,
        each with its reference, the uncovered pad numbers, the courtyard box, the pads' box and proposed_box
        (the box that encloses this placed copy's pads plus 0.25 mm, joined with its own courtyard, footprint-local), and whether propose_courtyard_rewrite takes it (rewritable, with the reason when not), measured from the raw tokens in the footprint's own frame. Writes nothing."""
        return footprint_courtyard.list_board(pcb_path, library_name, library_dir)

    def propose_courtyard_rewrite(
        pcb_path: str,
        footprints: list[str],
        library_name: str = "project_parts",
        library_dir: str = "lib",
        output_dir: str | None = None,
    ) -> dict:
        from boardproof import courtyard_rewrite

        return courtyard_rewrite.propose_courtyard_rewrite(pcb_path, footprints, library_name, library_dir, output_dir)

    def confirm_courtyard_rewrite(pcb_path: str, revision_token: str) -> dict:
        from boardproof import courtyard_rewrite

        result = courtyard_rewrite.confirm_courtyard_rewrite(pcb_path, revision_token)
        output = result.get("output_pcb")
        if isinstance(output, str):  # the gate field marks the source and the revision
            return {**result, "pcb_path": output, "source_pcb": pcb_path}
        return result

    def propose_board_courtyard_rewrite(pcb_path: str, references: list[str], output_dir: str | None = None) -> dict:
        from boardproof import courtyard_rewrite

        return courtyard_rewrite.propose_board_courtyard_rewrite(pcb_path, references, output_dir)

    def confirm_board_courtyard_rewrite(pcb_path: str, revision_token: str) -> dict:
        from boardproof import courtyard_rewrite

        result = courtyard_rewrite.confirm_board_courtyard_rewrite(pcb_path, revision_token)
        output = result.get("output_pcb")
        if isinstance(output, str):  # the gate field marks the source and the revision
            return {**result, "pcb_path": output, "source_pcb": pcb_path}
        return result

    def propose_silk_trim(
        pcb_path: str,
        footprints: list[str],
        gap_mm: float = 0.2,
        library_name: str = "project_parts",
        library_dir: str = "lib",
        output_dir: str | None = None,
    ) -> dict:
        from boardproof import silk_trim

        return silk_trim.propose_silk_trim(pcb_path, footprints, gap_mm, library_name, library_dir, output_dir)

    def confirm_silk_trim(pcb_path: str, revision_token: str) -> dict:
        from boardproof import silk_trim

        result = silk_trim.confirm_silk_trim(pcb_path, revision_token)
        output = result.get("output_pcb")
        if isinstance(output, str):  # the gate field marks the source and the revision
            return {**result, "pcb_path": output, "source_pcb": pcb_path}
        return result

    def propose_library_footprint_update(
        pcb_path: str, references: str = "*", apply: list[str] | None = None, output_dir: str | None = None
    ) -> dict:
        from boardproof import footprint_library_update

        return footprint_library_update.propose_library_footprint_update(pcb_path, references, apply, output_dir)

    def confirm_library_footprint_update(pcb_path: str, revision_token: str) -> dict:
        from boardproof import footprint_library_update

        result = footprint_library_update.confirm_library_footprint_update(pcb_path, revision_token)
        output = result.get("output_pcb")
        if isinstance(output, str):  # the gate field marks the source and the revision
            return {**result, "pcb_path": output, "source_pcb": pcb_path}
        return result

    def propose_adopt_parts(
        pcb_path: str,
        parts: list[dict],
        library_name: str = "project_parts",
        library_dir: str = "lib",
        license: str | None = None,
        source: str | None = None,
        source_version: str | None = None,
        output_dir: str | None = None,
    ) -> dict:
        from boardproof import part_adoption

        return part_adoption.propose_adopt_parts(
            pcb_path, parts, library_name, library_dir, license, source, source_version, output_dir
        )

    def propose_thermal_via_pads(
        pcb_path: str, pads: list[dict], library_name: str = "project_parts", library_dir: str = "lib", output_dir: str | None = None
    ) -> dict:
        from boardproof import thermal_via_pad

        return thermal_via_pad.propose_thermal_via_pads(pcb_path, pads, library_name, library_dir, output_dir)

    def confirm_thermal_via_pads(pcb_path: str, revision_token: str) -> dict:
        from boardproof import thermal_via_pad

        result = thermal_via_pad.confirm_thermal_via_pads(pcb_path, revision_token)
        output = result.get("output_pcb")
        return {**result, "pcb_path": output, "source_pcb": pcb_path} if isinstance(output, str) else result

    def propose_library_pad_sizes(
        pcb_path: str, pads: list[dict], library_name: str = "project_parts", library_dir: str = "lib", output_dir: str | None = None
    ) -> dict:
        from boardproof import library_pad_sizes

        return library_pad_sizes.propose_library_pad_sizes(pcb_path, pads, library_name, library_dir, output_dir)

    def confirm_library_pad_sizes(pcb_path: str, revision_token: str) -> dict:
        from boardproof import library_pad_sizes

        result = library_pad_sizes.confirm_library_pad_sizes(pcb_path, revision_token)
        output = result.get("output_pcb")
        return {**result, "pcb_path": output, "source_pcb": pcb_path} if isinstance(output, str) else result

    def propose_library_model_paths(
        pcb_path: str, models: list[dict], library_name: str = "project_parts", library_dir: str = "lib", output_dir: str | None = None
    ) -> dict:
        from boardproof import library_model_paths

        return library_model_paths.propose_library_model_paths(pcb_path, models, library_name, library_dir, output_dir)

    def confirm_library_model_paths(pcb_path: str, revision_token: str) -> dict:
        from boardproof import library_model_paths

        result = library_model_paths.confirm_library_model_paths(pcb_path, revision_token)
        output = result.get("output_pcb")
        return {**result, "pcb_path": output, "source_pcb": pcb_path} if isinstance(output, str) else result

    def propose_library_removal(
        pcb_path: str, symbols: list[str] | None = None, footprints: list[str] | None = None, library_name: str = "project_parts",
        library_dir: str = "lib", output_dir: str | None = None, detail: bool = False,
    ) -> dict:
        from boardproof import library_removal

        return library_removal.propose_library_removal(pcb_path, symbols, footprints, library_name, library_dir, output_dir, detail)

    def confirm_library_removal(pcb_path: str, revision_token: str) -> dict:
        from boardproof import library_removal

        result = library_removal.confirm_library_removal(pcb_path, revision_token)
        output = result.get("output_pcb")
        return {**result, "pcb_path": output, "source_pcb": pcb_path} if isinstance(output, str) else result

    def confirm_adopt_parts(
        pcb_path: str, revision_token: str, acknowledge_pin_pad: list[str] | None = None
    ) -> dict:
        from boardproof import part_adoption

        result = part_adoption.confirm_adopt_parts(pcb_path, revision_token, acknowledge_pin_pad=acknowledge_pin_pad)
        output = result.get("output_pcb")
        if isinstance(output, str):  # the gate field marks the source and the revision
            return {**result, "pcb_path": output, "source_pcb": pcb_path}
        return result

    def derive_symbols(
        project_dir: str,
        symbols: list[dict],
        library_name: str = "derived_symbols",
        library_dir: str = "lib",
        dry_run: bool = False,
    ) -> dict:
        from boardproof import symbol_derive

        return symbol_derive.derive_symbols(project_dir, symbols, library_name, library_dir, dry_run)

    mcp.add_tool(
        derive_symbols,
        name="derive_symbols",
        description=(
            "Derive library symbols that have extra hidden stacked pins, for a symbol with fewer pins than its footprint has pads "
            "(for example a MOSFET drawn with drain pin 5 on a footprint with drain pads 5 to 8). project_dir: the folder of the "
            ".kicad_pro. symbols: a list of {lib_id, name, stacked_pins, footprint?}: lib_id is the source Library:Symbol, name the "
            "new symbol's name, stacked_pins maps a visible pin number to the pin numbers to stack on it ({\"5\": [\"6\", \"7\", \"8\"]}), "
            "footprint (Library:Footprint) replaces the Footprint field; every other field, Value included, stays the source's. "
            "Take which pads belong together from the datasheet, never from the pad numbers alone. The symbols go into "
            "library_dir/library_name.kicad_sym inside the project (made and registered in the project's sym-lib-table when new) as "
            "library_name:name; KiCad's installed libraries are only read. An added pin has the position and name of the pin it is "
            "stacked on and is hidden, so KiCad joins the two. It is passive, or of its target's type where a passive pin would hide an ERC "
            "error (input, unspecified, open_collector, open_emitter); such a pin repeats the pin_to_pin findings its target has with other parts. A symbol that extends "
            "another becomes a stand-alone symbol; in a multi-unit symbol the pin goes into the unit of its target pin. All symbols "
            "of a call are derived or none. Before anything is written kicad-cli compares each symbol with its source on scratch files (drawing, "
            "netlist, ERC); a difference beyond the added pins gives ok false with code write_not_verified. Refused: a power symbol, an alternate body style, a symbol with [1-3] pin notation or two pins of one number, a target pin that "
            "is hidden, missing or of type no_connect or free, a pin number the symbol already has, a name that the "
            "library holds for a different symbol (an identical one is reported already_present), and a library_name that "
            "another library KiCad knows has, unless the project already has this library registered under it (code library_name_unproven: a library table could not be read in full to tell). Code library_not_registered means the "
            "library file holds the symbols (written says whether this call wrote it) but the project's table does not resolve to it: solve the reason and repeat the call. Each symbol's pad_check compares its "
            "pin numbers with the copper pads of its footprint: status ok, mismatch (pads_without_pin, pins_without_pad) or unknown "
            "with a reason; anything but ok is repeated in warnings, tell the user. dry_run true checks everything and writes nothing. "
            "To use the result on a sheet call replace_symbols or add_symbols with the new lib_id. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        register_library_asset,
        name="register_library_asset",
        description=(
            ("Register a symbol/footprint library into the project's local sym-lib-table/fp-lib-table, "
            "deduped by real path, always as a ${KIPRJMOD}-relative URI (never absolute) so the project "
            "stays portable across machines. Both symbol_lib_path/footprint_lib_path must live under project_dir. "
            "Adds one row and leaves every existing row byte-for-byte as it was, (disabled) and (hidden) "
            "included; it writes only project_dir's own table, the one KiCad reads for that project. A table "
            "KiCad 10.0.7 would skip, or one this tool cannot edit exactly, is never written: that table's "
            "result is status error with code lib_table_unparseable (lib_table_is_a_link for a linked table), "
            "naming the file, the problem (with its line and column where it has one) and what to ask the "
            "user; pass that on to the user and do not edit, delete or recreate the table yourself. Code "
            "lib_table_in_use means the OS refused to replace the table, usually because another program "
            "(KiCad) holds it open; a permission problem on the folder gives the same code. Nothing was "
            "written: ask the user to close the program and check the folder's permissions, then call "
            "again. Code lib_table_read_only means the table is read-only and "
            "nothing was written: ask the user to make it writable, then call again." + " " + write_layer.LOCK_SENTENCE)
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        list_adopted_courtyard_errors,
        name="list_adopted_courtyard_errors",
        description=(
            "Read-only list of the adopted footprints (the project's library, default lib/project_parts.pretty beside the "
            "board) whose courtyard does not enclose every pad: each entry names the footprint, the uncovered pad "
            "numbers, the courtyard box, the pads' box and the box a new adoption would set (pads plus 0.25 mm). "
            "Such a footprint is placed too closely to others and gives shorting items or solder-mask bridges in DRC "
            "with no courtyard overlap. Refuses a library_dir that is absolute or holds '..'. An unreadable footprint, or one with a pad "
            "whose copper cannot be measured (a padstack, an unknown token), makes the status incomplete (listed under "
            "unreadable, never as enclosed). Writes nothing; propose_courtyard_rewrite fixes the ones it lists."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        list_board_courtyard_errors,
        name="list_board_courtyard_errors",
        description=(
            "Read-only list of the footprints placed on the board (any library, not only the adopted one) whose courtyard "
            "does not enclose every pad: each entry names the reference, the footprint, the side, the uncovered pad numbers, "
            "the courtyard box (null when the footprint has no courtyard), the pads' box and proposed_box. proposed_box is the "
            "box that encloses this placed copy's pads plus 0.25 mm (the KLC margin), joined with the copy's own courtyard, "
            "footprint-local, not a body outline. propose_courtyard_rewrite sets a copy's courtyard from the library "
            "footprint instead, which differs from proposed_box when the copy is out of date with its library file. "
            "KiCad's own courtyard check misses a pad that sticks out; this one reads the raw pad and "
            "courtyard tokens in the footprint's own frame (the footprint's turn is taken off the pad angles, front or back). "
            "rewritable and rewrite_blocker are taken from the plan propose_courtyard_rewrite itself makes, reading the library "
            "at library_dir beside the board: rewritable is true when that tool would take the footprint, otherwise "
            "rewrite_blocker is its reason (not in the library, library footprint already encloses its pads, a copy on the "
            "back side, in a group or with a courtyard that cannot be measured, a copy under another library prefix); a footprint of another library must be adopted "
            "first with propose_adopt_parts before that tool takes it. propose_board_courtyard_rewrite needs no adoption: it "
            "corrects courtyards of placed footprints from any library, on the board only. A footprint that cannot be "
            "measured (a pad without size, a padstack or an unknown token, for example) is listed under unmeasured and makes the status incomplete. "
            "duplicate_references lists a reference used twice. Writes nothing."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_courtyard_rewrite,
        name="propose_courtyard_rewrite",
        description=(
            "Dry run: for a list of adopted footprint names (library_dir/library_name.pretty beside the board, the ones "
            "list_adopted_courtyard_errors reports) show the courtyard before and after and the placed copies on the board "
            "that follow. Writes nothing; returns a revision_token for confirm_courtyard_rewrite. A footprint that is not "
            "in the library, already encloses its pads, cannot be measured or has a copy on the back side is listed under "
            "refused with the reason. " + REWRITE_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_courtyard_rewrite,
        name="confirm_courtyard_rewrite",
        description=(
            "Apply a propose_courtyard_rewrite proposal onto a new project revision (output_pcb; the source stays untouched), "
            "reload it, verify it and only then move it into place. " + REWRITE_SENTENCE + " A failed write check returns ok false, "
            "writes nothing and leaves the source as it was. Status rewritten means every "
            "placed copy of the rewritten footprints encloses its own pads. Status rewritten_copies_still_short (ok false) "
            "means the new revision WAS written but its copies are not proven fixed: short_copies lists the copies with pads still outside "
            "their courtyard and unmeasured_copies those that could not be measured; do not report these as fixed. After it, "
            "list_adopted_courtyard_errors on the new revision's board lists none of the rewritten footprints (it checks the "
            "library only; list_board_courtyard_errors checks the placed copies, but from the file text, not as KiCad re-saves it). The revision_token is single use and is refused if the "
            "project changed since the proposal. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_board_courtyard_rewrite,
        name="propose_board_courtyard_rewrite",
        description=(
            "Dry run for a list of reference designators of placed footprints (for example the rows of list_board_courtyard_errors): "
            "show per footprint the side, the courtyard before and after and the pads outside it. Writes nothing; returns a "
            "revision_token for confirm_board_courtyard_rewrite. " + BOARD_REWRITE_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_board_courtyard_rewrite,
        name="confirm_board_courtyard_rewrite",
        description=(
            "Apply a propose_board_courtyard_rewrite proposal onto a new project revision (output_pcb; the source stays untouched), "
            "reload it, have KiCad re-read it, run DRC before and after and only then move it into place. " + BOARD_REWRITE_SENTENCE
            + " new_drc_errors lists the error-level DRC findings the source did not have (a larger courtyard can give "
            "courtyards_overlap); they do not stop the write, so report them. A failed write check returns ok false and writes "
            "nothing. The revision_token is single use and is refused if the project changed since the proposal. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_silk_trim,
        name="propose_silk_trim",
        description=(
            "Dry run: for a list of footprint names in the project's own library (library_dir/library_name.pretty beside "
            "the board; check_footprint_silk finds silk too close to pads) show, per footprint, each silk line that comes "
            "closer than gap_mm (default 0.2) to a pad and the pieces that stay. Writes nothing; returns a revision_token "
            "for confirm_silk_trim. Refuses a library_dir that is absolute or holds '..'. " + TRIM_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_silk_trim,
        name="confirm_silk_trim",
        description=(
            "Apply a propose_silk_trim proposal onto a new project revision (output_pcb; the source stays untouched), "
            "reload it, verify it and only then move it into place. " + TRIM_SENTENCE + " A failed check returns ok false "
            "and leaves the source as it was. The revision_token is single use and is refused if the project changed "
            "since the proposal. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_library_footprint_update,
        name="propose_library_footprint_update",
        description=(
            "Dry run: make placed footprints match their library .kicad_mod in the chosen classes (apply: pads, graphics, attributes; "
            "default all three) for the footprints whose reference matches references (comma-separated patterns, default every "
            "footprint), the differences compare_footprints_to_library reports. Per footprint it lists the pads and graphic items "
            "that would be added, replaced and removed; refused lists what is not applied, with the reason. Writes nothing; returns "
            "a revision_token for confirm_library_footprint_update. model_path_warnings names placed footprints whose 3D model path resolves while "
            "the library footprint's other path does not or was not checked: tell the user. " + UPDATE_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_library_footprint_update,
        name="confirm_library_footprint_update",
        description=(
            "Apply a propose_library_footprint_update proposal onto a new project revision (output_pcb; the source stays "
            "untouched), reload it, verify it and run kicad-cli DRC on it, and only then move it into place. " + UPDATE_SENTENCE
            + " A failed check returns ok false and leaves the source as it was. New pads or vias can "
            "add DRC violations (drc_violations_after): only a verify_board PASS says anything about the board. The revision_token "
            "is single use and is refused if the project or a library changed since the proposal. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_thermal_via_pads,
        name="propose_thermal_via_pads",
        description=(
            "Dry run: put a grid of thermal vias into the exposed pad of footprints in the project's own library "
            "(library_dir/library_name.pretty beside the board; adopt a stock footprint first with propose_adopt_parts). pads: one entry "
            "per footprint: {footprint, pad, drill_mm, diameter_mm, and exactly one of pitch_mm or count (a number, or [x, y])}; optional "
            "edge_clearance_mm (via copper to pad edge, default 0.1), layout, strip_mm (default drill + 0.3), paste_coverage_pct (paste as "
            "percent of the solder area; default: the windows in full), back_mask (covered, or open for a heatsink on the bare vias), "
            "replace_existing_vias (default false: a pad that has holes is refused). layout covered (default, for a fab order without via "
            "filling): the mask is split into windows and the vias sit in covered strips, no hole is open under solder. The solder area is the pad's mask opening as kicad-cli "
            "plots it now, margins included (solder_area_mm, can be smaller than the copper), clipped to the copper and to the rectangle inside rounded corners, and is never enlarged. layout open: the "
            "solder area stays one opening and only the paste avoids the holes; solder can still run in, so use it only when the user wants it or the vias "
            "are filled. Returns per pad the via count, pitch, mask and paste share of the solder area, what is replaced and the placed copies; tell "
            "the user the paste share. refused lists a pad that is not a plain rect or roundrect, has a mask opening that is not one rectangle (a pad this tool already divided: start from the original footprint), has no room, or holds mask graphics. Writes "
            "nothing; returns a revision_token for confirm_thermal_via_pads. " + PAD_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_thermal_via_pads,
        name="confirm_thermal_via_pads",
        description=(
            "Apply a propose_thermal_via_pads proposal onto a new project revision (output_pcb; the source stays untouched). " + PAD_SENTENCE
            + " Before the revision is moved into place each footprint is reloaded and plotted by kicad-cli with this board's setup: the "
            "number of holes, their mask state per side, no paste over a hole and no mask opened outside the old opening must be as planned (measured_in_kicads_plot), else the "
            "result is ok false and nothing is written. The vias pass through every layer and can hit tracks on "
            "the other side once the placed copies are updated: only a verify_board PASS says anything about the board. The revision_token is "
            "single use and is refused if the project or a footprint changed since the proposal. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_library_pad_sizes,
        name="propose_library_pad_sizes",
        description=(
            "Dry run: set the size and drill of named pads of footprints in the project's own library (library_dir/library_name.pretty below "
            "the board's folder, library_dir . for that folder itself). pads: a list of {footprint, pad, size_mm and/or drill_mm, at_mm?}: pad is the pad number as text; size_mm a number or "
            "[x, y]; drill_mm a number for a round drill, [x, y] for an oval one. Several pads with one number are changed together when they "
            "are alike, else at_mm [x, y] (the pad's place in the footprint) picks one. " + SIZES_SENTENCE + " Returns per pad, before and after: "
            "size, drill, annular_ring_mm and nearest_pad (smallest copper distance to a pad with another number). The ring is computed only for a "
            "round plated hole in the middle of a circle, oval, rect or roundrect pad, the distance only between such pads; every other form is "
            "named under not_computed: tell the user. placed_copies lists for each board in the folder the parts that use the footprint: "
            "differ_now (equal to the library before, not after), differed_before_too, equal_after, not_compared. Refused and listed with the "
            "reason: a size for a custom, trapezoid or padstack pad, a drill for a pad without a hole, a hole that leaves no copper, a library or "
            "footprint outside the project folder, also through a link. Writes nothing; returns a revision_token for confirm_library_pad_sizes."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_library_pad_sizes,
        name="confirm_library_pad_sizes",
        description=(
            "Apply a propose_library_pad_sizes proposal onto a new project revision (output_pcb; the source stays untouched). " + SIZES_SENTENCE
            + " Before the revision is moved into place each footprint is reloaded: only the planned numbers may differ and KiCad must read the "
            "pads as planned, else the result is ok false and nothing is written. The revision_token is single use and is refused if the project "
            "or a footprint changed since the proposal. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_library_model_paths,
        name="propose_library_model_paths",
        description=(
            "Dry run: set, correct or remove the 3D model path of named footprints in the project's own library "
            "(library_dir/library_name.pretty below the board's folder, library_dir . for that folder itself). models: a list of "
            "{footprint, path or remove: true, model?, index?}. path is a model file that is already in the project folder (relative to it, "
            "with ${KIPRJMOD}/ or absolute) and is written ${KIPRJMOD}/...; a footprint without a model gets one with no offset or rotation "
            "and scale 1. A footprint with several models needs model (the path it has now) or index (1 for the first). " + MODELS_SENTENCE
            + " Returns per model the old and new path, each with resolves (true, false, or null when it could not be checked, with the "
            "reason), and placed_copies per board in the folder, comparing only the (model) entries: differ_now (equal to the library before, "
            "not after), differed_before_too, equal_after, not_compared. Refused and listed with the reason: a path that does not resolve, "
            "leaves the project folder or goes through a link, a model that is not named clearly. Only the path is checked, not the content "
            "of the file. It does not add a model file to the project. Writes nothing; returns a revision_token for confirm_library_model_paths."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_library_model_paths,
        name="confirm_library_model_paths",
        description=(
            "Apply a propose_library_model_paths proposal onto a new project revision (output_pcb; the source stays untouched). " + MODELS_SENTENCE
            + " Before the revision is moved into place each footprint is reloaded: only the planned models may differ, KiCad must read them "
            "as planned and a new path must resolve in the revision, else the result is ok false and nothing is written. The revision_token is "
            "single use and is refused if the project, a footprint or a model file that a new path names changed since the proposal. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_library_removal,
        name="propose_library_removal",
        description=(
            "Dry run: which of the named entries of a project library nothing uses, so that they can be removed. symbols: names in "
            "library_dir/library_name.kicad_sym; footprints: names in library_dir/library_name.pretty; at least one entry; library_dir . is the board's own folder. " + REMOVAL_SENTENCE
            + " Entries that only name each other (a symbol and its footprint) go together when both are listed. Returns remove (symbols, "
            "footprints with their models), kept (each entry or model that stays, with the reason and named_by: file and use), searched (what was "
            "read), not_read (files that keep everything until they are repaired) and folders_not_searched. detail true lists every file. Not "
            "seen: another project that uses this library by its path. A library outside the project folder, also through a link, is refused. "
            "Writes nothing; returns a revision_token for confirm_library_removal."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_library_removal,
        name="confirm_library_removal",
        description=(
            "Apply a propose_library_removal proposal: a new project revision (output_pcb) without the entries listed in remove; the source stays "
            "untouched. " + REMOVAL_SENTENCE + " The project is searched again and every file read must be the one the proposal read, else the "
            "call is refused. Before the revision is moved into place it is checked that exactly the listed entries and model files are gone and every "
            "other file and library symbol is unchanged. The revision_token is single use. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        check_project_portability,
        name="check_project_portability",
        description="Audit a project's library tables for absolute (non-portable) paths that would break if the project were moved to another machine.",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        validate_klc,
        name="validate_klc",
        description="Check a footprint against a minimal, explicitly-partial subset of the KiCad Library Convention (see docstring for exact scope -- not full KLC compliance).",
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        check_footprint_silk,
        name="check_footprint_silk",
        description=(
            "Read-only batch measurement of library silkscreen against a manufacturer profile (or explicit limits): "
            "silk closer to its own footprint's pads than the rule, silk strokes thinner than the minimum line width, "
            "silk text below the minimum height or stroke, and solid pin-1 dots too small to print. path: a .kicad_mod, "
            "a .pretty folder or a .kicad_pcb (every front-side copy is measured; identical findings are grouped with a copies count). "
            "Every measured item that breaks a limit is listed, per footprint; approximate figures are flagged. A non-plated hole counts as a pad where its pad is larger than its drill (KiCad gives it copper there). NOT measured: "
            "silk text against pads, back-side board footprints, a pad with a padstack; the last two are listed in unmeasured. Unknown "
            "limits and unmeasurable items make the status incomplete, never none_found. `config_id` picks the fab's rule set by name "
            "(required for eurocircuits). A measurement, not a pass claim; writes nothing."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        check_symbol_flag_parity,
        name="check_symbol_flag_parity",
        description=(
            "Read-only batch check of the whole sheet tree: lists every placed symbol whose in_bom, dnp or on_board flag disagrees with its "
            "footprint's attributes (exclude_from_bom, dnp) or whose on_board no still has a footprint on the board, the case behind KiCad's parity message \"exclude from BOM differs\". "
            "root_sch: the root .kicad_sch; pcb_path: the board whose footprints carry the attributes (default the .kicad_pcb next to the "
            "root sheet; with none, the library footprint of each symbol's Footprint field is read; the empty board project_create writes makes every "
            "row no_footprint and the status incomplete). The result says which source was used. "
            "Symbols are matched to footprints by reference, KiCad's parity check by footprint path, so a stale path can differ. A symbol with no footprint to compare with, an unresolved library, an unreadable "
            "file or flag, a reference carried twice and flags that differ between the units of one part are listed as incomplete, unresolved "
            "or no_footprint and never count as no difference; the status is incomplete while any exists. A comparison, not a verdict on the "
            "board. Fix the symbol side with set_symbol_flags; writes nothing."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        compare_footprints_to_library,
        name="compare_footprints_to_library",
        description=(
            "Read-only batch comparison of the placed footprints of a .kicad_pcb with their library .kicad_mod files: names, per footprint, "
            "the pads missing on the board (thermal vias too, with place and drill), pads only the board has, changed pads, graphic items, "
            "attributes and settings that differ, where DRC's lib_footprint_mismatch says only that something does. references: comma-separated "
            "patterns (* and ?), default every footprint. Every differing footprint is listed, the matching ones by reference. "
            "Compared in the footprint frame; position, orientation, nets, fields, uuids, component classes and locked state are not compared. A library or "
            "footprint that cannot be resolved or read, a back-side copy and an unknown token are listed as unresolved or incomplete and never "
            "count as no difference; the status is incomplete while any exists. A library from another KiCad version can show version skew (3D model path variables, description text) as differences. A comparison of files, not a verdict on the board; writes nothing."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_adopt_parts,
        name="propose_adopt_parts",
        description=(
            "Dry run of adopting a LIST of parts (symbol, footprint, 3D model) into a project-local library "
            "(default lib/project_parts.kicad_sym, .pretty and .3dshapes next to the project): reads every "
            "file, lists per part what it would add and every problem, writes nothing and returns a "
            "revision_token. One rejected part rejects the whole call (status blocked, no token). pcb_path is "
            "the project's board. Each part: {lcsc_id, symbol_path, footprint_path or footprint_dir, "
            "model_path or model_3d_dir, datasheet?, source?, source_version?, license?, expected?, check_model?}: pass what "
            "fetch_part_assets returned (symbol_path, footprint_dir, model_3d_dir): one symbol per file, "
            "easyeda2kicad as source. Not resolve_jlcpcb_assets output: its symbol_path is a many-symbol "
            "library (symbol_name picks one) and is rejected. "
            "A part with no 3D model is not adopted. model_path accepts a local manufacturer file or a KiCad standard-library path "
            "(${KICAD*_3DMODEL_DIR}/..., ${KISYS3DMOD}/...), copied into the project's .3dshapes folder; an externally supplied "
            "footprint's (model ...) path is rewritten to ${KIPRJMOD}/... inside that folder, and a saved model path that leaves "
            "the project folder (traversal, nested variable, or symlink) is refused. license is required (per part or for the call; an empty text counts as not given): state "
            "the licence the USER gives you, never guess one. source and source_version default to "
            "easyeda2kicad and its installed version. The mandatory symbol properties are Footprint, "
            "Datasheet, LCSC, Source (name and version) and License; a part missing one is rejected. "
            "Nothing is overwritten: a symbol or footprint name already in the library for another part, or "
            "a model file with other content, rejects the part, and so does a footprint with no pads; a part whose LCSC id is already in the "
            "library is reported already_adopted and skipped. Each part's pin_pad_check compares the symbol's "
            "pin NUMBERS with the footprint's pad NUMBERS (read from the raw pin and pad nodes; stacked pads and "
            "pins that share a number are one number): a symbol pin without a copper pad rejects the part; a "
            "numbered pad without a symbol pin is listed in pads_without_pin and makes pin_pad_verdict "
            "'mismatch' (the proposal still gets a token: show that list to the user, such a pad can never be "
            "connected); non-plated holes, unnumbered pads and shield or mounting pads (SH, SHIELD, MH ...) are "
            "listed as mechanical_pads, not as errors; alternate pin names are shown. What easyeda2kicad delivers is accepted: a "
            "footprint named '<library>:<name>' in the old (module ...) format is saved under the bare name, "
            "and the symbol's Footprint becomes '<adopting library>:<name>'; each part's 'normalised' list "
            "states every such change. A courtyard that does not enclose every pad is an error of the source: "
            "courtyard_check (severity error) names the uncovered pads, and the footprint is written with its courtyard set "
            "to the pads plus 0.25 mm (never smaller than the old one); a courtyard that already encloses the pads is left as it is. A custom pad is measured "
            "by its primitives; a pad that cannot be measured rejects the part. Two checks run only when a part asks. "
            "expected: {pitch_mm, row_spacing_mm, drill_mm, pad_size_mm, tolerance_mm (default 0.05)}, from the datasheet or "
            "the user, never guessed (no PDF is read): dimension_check compares each figure with the raw pad tokens of "
            "the numbered copper pads (shield, mounting and non-plated holes left out); pitch_mm is between neighbours "
            "in a row, row_spacing_mm between two rows, pad_size_mm and a slot [x, y] in the footprint's axes. "
            "check_model: true reads the STEP or WRL model with kicad-cli (offset, scale, rotation applied): "
            "model_check says whether its lowest point is on the board surface (0.1 mm) and whether its outline box "
            "holds every such pad centre (not_checked if it only reaches an SMD pad's copper); it does not see a turned "
            "or slightly shifted model. A mismatch or a fail "
            "rejects the part. not_checked does not reject (asked_but_not_checked lists the parts): it is not a match, "
            "so tell the user. Then call confirm_adopt_parts with the token."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_adopt_parts,
        name="confirm_adopt_parts",
        description=(
            ("Apply a propose_adopt_parts proposal: writes a NEW project revision (output_pcb; the source is "
            "never touched) holding the library, both lib-table rows (${KIPRJMOD}-relative), model paths "
            "rewritten to ${KIPRJMOD}/..., and the mandatory properties set. Re-read from a fresh reload, then "
            "checked per part: model_path_project_relative, model_file_present, mandatory_properties, "
            "courtyard_encloses_pads (read back from the saved footprint: a courtyard that misses a pad fails), "
            "pin_pad_numbers (symbol pin numbers against footprint pad numbers: a pin without a pad fails, a pad "
            "without a pin is status warn and pin_pad_verdict 'mismatch': tell the user; a plated pad without a pin "
            "that counts as mechanical by its shield or mounting name only is status warn and named in the note's "
            "PIN/PAD WARNING, verdict unchanged: tell the user to check the datasheet) and "
            "side_view_render (kicad-cli pcb render --side front, with and without the model: the model must "
            "rise above the board's top face and not sink below its bottom face: at most 0.1 mm for an SMD "
            "footprint; for a footprint with thru_hole pads the pin tails may be any depth but must be narrow, "
            "so what shows below the bottom face may be no wider than the thru_hole pads side by side, else "
            "the model is a wide body offset in Z; a body shifted down by up to the board's thickness "
            "plus the part's stand-off, or by more behind wide plated tabs, is not seen; evidence.model_paths says whether "
            "KiCad finds the model file: with a path that does not resolve or cannot be checked nothing is rendered and the "
            "check is incomplete, because kicad-cli may draw another file in its place). Status adopted means every "
            "check passed or is a warn (pin_pad_numbers only); failed means a check failed; incomplete means a check could not run (for example "
            "the render): neither moves a revision into place, and incomplete is never to be reported as a "
            "pass. A body height the render cut off at the image edge is reported as clipped (an at-least figure, "
            "never a measurement); a cut-off sink, or a cut-off rise below the needed height, is incomplete. The render check sees the height profile only: a model shifted sideways or rotated about the "
            "vertical axis is not caught by it, so tell the user to look at the front and top images in the "
            "revision's adoption_evidence folder before relying on the 3D model. It does not judge whether the "
            "model is the right part. A part with a PIN/PAD warning (a pad without a pin, or a plated pad "
            "mechanical by its shield or mounting name only; the proposal lists them in "
            "pin_pad_acknowledgement_required) is adopted only when acknowledge_pin_pad (a list of LCSC ids) "
            "names it: otherwise status needs_acknowledgement, nothing is written and the token stays valid. "
            "Pass it only after the user has seen those parts' pin_pad_check; the warning stays in the note "
            "and pin_pad_acknowledged lists the parts. The revision_token is single use and is refused with an error if the "
            "project or a part file changed since the proposal." + " " + write_layer.LOCK_SENTENCE)
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    return ["derive_symbols", "register_library_asset", "check_project_portability", "validate_klc", "check_footprint_silk", "compare_footprints_to_library", "check_symbol_flag_parity", "list_adopted_courtyard_errors", "list_board_courtyard_errors", "propose_courtyard_rewrite", "confirm_courtyard_rewrite", "propose_board_courtyard_rewrite", "confirm_board_courtyard_rewrite", "propose_silk_trim", "confirm_silk_trim", "propose_library_footprint_update", "confirm_library_footprint_update", "propose_thermal_via_pads", "confirm_thermal_via_pads", "propose_library_pad_sizes", "confirm_library_pad_sizes", "propose_library_model_paths", "confirm_library_model_paths", "propose_library_removal", "confirm_library_removal", "propose_adopt_parts", "confirm_adopt_parts"]
