r"""The write layer: every KiCad file this project writes is saved here (build ticket 42).

docs/ARCHITECTURE.md decision 1: ``kicad_tools`` parses, and its low-level ``SExp`` tree is the
model, but serialising and saving are ours, because ``kicad_tools``' own writers lose data
silently or fail:

- a string set through ``SExp.set_value`` that looks numeric is written bare (``100``), and
  KiCad refuses the file;
- ``\r`` inside a string is written raw, and ``kicad_tools`` reads it back as ``\n`` (true up to
  0.24.0; 0.25.0 escapes it and reads it exactly, and the layer still escapes it itself);
- a new float is written with 6 significant digits (``%.6g``: 1234.56789 becomes 1234.57),
  and ``-0.0`` becomes ``0``;
- 0.23.0's ``PCB.save`` cannot save on Windows (``OSError [Errno 9]``, upstream #7478).

What this module gives callers:

- **Serialising:** ``serialise(node)`` writes the tree the way KiCad reads it. Strings are
  quoted unless they were read bare (an enum keyword such as ``smd``), or are a keyword
  ``kicad_tools`` itself writes bare; a string that looks like a number is always quoted.
  Quoted strings escape ``\\``, ``"``, ``\n`` and ``\r`` exactly as KiCad's
  ``OUTPUTFORMATTER::Quotes`` does (a tab is written raw, as KiCad writes it). Numbers keep
  the text they were read with, and a number created in memory keeps full precision
  (``format_number``). Layout (tabs, line breaks) is cosmetic: KiCad reads tokens, not
  layout (``paradigm-review-2`` ticket 03).
- **Typed atoms:** ``string``, ``symbol`` and ``number`` build atoms, ``set_string``,
  ``set_symbol`` and ``set_number`` replace one in a node. Use them instead of
  ``SExp.set_value``, which guesses the type from the text. A new string (``string``,
  ``set_string``, ``symbol``) holding a lone surrogate or a control character other than
  TAB, LF and CR is refused (``InvalidStringError``) where it is made; at serialisation
  only a lone surrogate is refused, because KiCad itself writes other control characters
  raw and a file it wrote must save.
- **Loading:** ``load(path)`` parses a file without newline translation, so a raw carriage
  return inside a string (which KiCad tolerates) is kept, not turned into ``\n``.
- **Saving:** ``save(root, path)`` (any ``.kicad_pcb``/``.kicad_sch``/``.kicad_mod``/
  ``.kicad_sym`` tree) and ``save_pcb(board, path)`` (a ``kicad_tools`` ``PCB``) serialise,
  write a temporary sibling with explicit UTF-8 and the line ending KiCad writes on the
  platform (CRLF on Windows, measured), run ``kicad-cli <pcb|sch|fp|sym> upgrade
  --force`` on a copy of it as a parse check (any non-zero exit, including a crash code such
  as 0xC0000005, is a failure; for a schematic every sub-sheet it references is checked on
  its own, because ``sch upgrade`` on a root reports success over a broken sub-sheet), run
  the caller's ``verify`` on the temporary file if one is given, and only then ``os.replace``
  the target (a transient Windows sharing denial of that move is retried on the schedule
  ``commit_directory`` uses, build ticket 78). On any failure the target is untouched and
  the temporary file is removed (its delete is retried the same way; if it still cannot go,
  a note on the error names it). What propagates: the layer's own checks raise
  ``WriteLayerError``; the caller's ``verify`` raises what it raises; a failed move raises
  the ``OSError`` from ``os.replace`` unchanged, after the retry for a sharing denial.

Inside a writing tool call a KiCad file that the call read is not replaced when it was changed, other than by the call,
since that read or since the call newly took the file's write lock (``check_unchanged``, ``read_guard``;
``file_changed_meanwhile``). The temporary files of this layer and of the schematic tools are flushed to the disk before
the move (``to_disk``, issue 857). The moment between the check and the move stays open: only a lock
that KiCad and every other writer knew could close it.

Every move onto a target goes through ``outside_changes.moving``, which records the hash of what was written (issue
702). It never raises and never decides anything here.

A passed parse check means only that KiCad can load the file. It does not see semantic loss
(lost nets, stale pad angles); that is each tool's self-check (decision 4).

Every public entry point is a plain module-level function, bound once: the save ratchet
(``tests/test_ratchets.py``, build ticket 29) exempts exactly those. The layer's own
temporary-file write, copies and ``os.replace`` are reviewed entries in
``tests/ratchets.toml``.
"""

from __future__ import annotations

import contextvars
import errno
import functools
import hashlib
import json
import math
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from decimal import Decimal
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp, parse_string

from boardproof import kicad_lock, outside_changes, read_guard

# Root tag -> the kicad-cli subcommand that loads that file type.
FILE_KINDS = {
    "kicad_pcb": "pcb",
    "kicad_sch": "sch",
    "footprint": "fp",
    "module": "fp",
    "kicad_symbol_lib": "sym",
}

# How long one parse check may take before it counts as a failure (P10: never wait silently).
# A 5.9 MB board takes about 0.8 s.
PARSE_CHECK_TIMEOUT_S = 120

# Characters that force a string to be quoted: KiCad's lexer ends a bare token at whitespace
# or a parenthesis, and kicad_tools' parser reads "#" and ";" as the start of a comment.
_STRUCTURAL = frozenset(' \t\n\r"()\\')
_COMMENT_START = frozenset("#;")
_SUB_SHEET_PROPERTIES = ("Sheetfile", "Sheet file")
_INLINE_LIMIT = 100


class InvalidStringError(ValueError):
    """A string the layer will not write: it holds a lone surrogate (never writable: not
    encodable as UTF-8), or it is a NEW value a caller supplies that holds a control
    character other than TAB, LF and CR."""


_ALLOWED_CONTROLS = frozenset("\t\n\r")


def check_text(value: str, *, new: bool = True) -> str:
    """``value`` unchanged if the layer can write it, else ``InvalidStringError`` naming the
    first offending character and its position.

    Every string is refused if it holds a lone surrogate: no strict UTF-8 read produces one,
    and it cannot be written. ``new=True`` (a value a caller supplies: ``string``,
    ``set_string``, ``symbol``) also refuses C0 control characters other than TAB, LF and CR:
    KiCad escapes only LF and CR, so they would go into the file raw, and a tool has no
    business inventing them. ``new=False`` (any atom being written, including atoms read
    from disk) lets them through: KiCad itself writes and reads them raw (measured: ESC in a
    footprint Value, build ticket 42 fix round 2), so refusing them would refuse to save a
    file KiCad wrote."""
    for i, ch in enumerate(value):
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            kind = "a lone surrogate"
        elif new and code < 0x20 and ch not in _ALLOWED_CONTROLS:
            kind = "a control character"
        else:
            continue
        raise InvalidStringError(
            f"{value!r} holds {kind} (U+{code:04X} at index {i}); a new KiCad string may hold "
            "TAB, LF and CR but no other control character, and no string a lone surrogate"
        )
    return value


class NonFiniteNumberError(ValueError):
    """A NaN or infinity offered as a KiCad number (a ValueError, so existing callers keep working)."""


class WriteLayerError(RuntimeError):
    """A save that did not happen. ``code`` is machine-readable (``parse_check_failed``,
    ``kicad_cli_unavailable``, ``sub_sheet_missing``, ``unsupported_file``,
    ``verify_failed``, ``line_break_in_sheet_pin``, ``file_open_in_kicad``); ``details``
    carries the evidence (exit code, output tail, file, pins, lock files)."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.details = details


READ_ONLY_CODE = "file_read_only"


class ReadOnlyFileError(WriteLayerError, PermissionError):
    """The target exists and this process cannot write it (issue 534). Also a ``PermissionError``
    (``errno`` EACCES, ``filename`` the target), as the OS itself would report it."""

    def __init__(self, path: str | Path) -> None:
        hint = "Make it writable (clear its read-only attribute or fix its permissions), then retry."
        super().__init__(
            READ_ONLY_CODE,
            f"{Path(path).name} is read-only for this process, so it was not replaced. {hint}",
            file=str(path),
            hint=hint,
        )
        self.errno = errno.EACCES
        self.filename = str(path)

    def __str__(self) -> str:
        return str(self.args[0])


class LinkedFileError(WriteLayerError):
    """The target is a symbolic link (issue 811): nothing was written. ``code`` is ``linked_board``
    for a board (the name issue 776 gave it) and ``linked_file`` for any other file; ``details``
    carries ``file`` and ``hint``."""

    def __init__(self, path: str | Path) -> None:
        hint = "Give the path of the file it links to, in that file's own project, or replace the link with a regular file."
        cause = (f"{path} is a symbolic link, which a write would turn into a file and which may belong to another project: "
                 f"{hint[0].lower()}{hint[1:-1]}")
        super().__init__(
            "linked_board" if os.fspath(path).lower().endswith(".kicad_pcb") else "linked_file",
            f"{cause}; nothing was written",
            file=str(path),
            hint=hint,
        )
        self.cause = cause  # for an answer of a call that wrote elsewhere (``sheet_authoring.why_of``, issue 834)


CHANGED_CODE = "file_changed_meanwhile"


class FileChangedError(WriteLayerError):
    """The target no longer holds what this tool call read of it (issue 857): it was not written, and
    what the other writer put there is kept."""

    def __init__(self, path: str | Path) -> None:
        hint = "Call the tool again: it then reads the file as it is now."
        super().__init__(
            CHANGED_CODE,
            f"{Path(path).name} was changed by another program or session while this call was working on it, so it was "
            f"not written and that change is kept. {hint}",
            file=str(path),
            hint=hint,
        )


UNOWNED_CODE = "replace_not_allowed"
_UNOWNED = {
    "read_only_call": "this tool call says it is read-only and did not create the file",
    "never_read": "this call never read the file, so it cannot know what it would write over",
}


SAVE_ENTRY_POINTS: list[str] = []  # filled by ``_save_entry``; tests/test_write_rules.py runs every one


def _save_entry(function: Callable[..., Any]) -> Callable[..., Any]:
    """Mark a function that puts a file in place: what it opens on the way (the load check of the sub-sheets, a
    ``verify``, the copy to put back) is no read of the tool's and adds nothing to ``read_guard``'s record (issue 880)."""
    SAVE_ENTRY_POINTS.append(function.__name__)

    @functools.wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with read_guard.unrecorded():
            return function(*args, **kwargs)

    return wrapper


class UnownedFileError(WriteLayerError):
    """The running call must not replace this KiCad file, changed or not (issue 880, ``read_guard.unowned``): nothing was
    written over it. Its own code: nothing was seen to change, and a second call would be refused again."""

    def __init__(self, path: str | Path, why: str) -> None:
        hint = "This is a fault of the tool or script, not of the file: report it. A script loads the file inside write_layer.guarded."
        super().__init__(
            UNOWNED_CODE,
            f"{Path(path).name} was not replaced: {_UNOWNED[why]}. {hint}",
            file=str(path),
            hint=hint,
        )


def check_unchanged(*paths: str | Path) -> None:
    """Raise ``FileChangedError`` for the first of ``paths`` that the running tool call read and that was changed
    since, other than by this call (``read_guard``). It is asked right before each move onto a target; what is left is
    the moment between the check and the move, which only a lock that KiCad and every other writer knew could close."""
    for path in paths:
        if read_guard.changed(path):
            raise FileChangedError(path)


class UnsupportedFileVersionError(WriteLayerError):
    """A ``.kicad_pcb`` or ``.kicad_sch`` whose ``(version N)`` is newer than
    ``NEWEST_MEASURED_VERSION``, or has none. ``details`` carries ``file``, ``kind``,
    ``version_found`` (``None`` when unreadable) and ``newest_accepted``."""


# The newest ``(version N)`` of each file type this project has measured: what KiCad 10.0.7 writes
# (``kicad-cli pcb|sch upgrade --force`` of a copy of the rung-1 board and schematic; a test repeats
# it). A newer file may store things differently (a KiCad 11 nightly's ``.kicad_pcb`` 20261031 has
# no footprint ``(at)``, and the raw readers returned wrong positions without an error), so the layer
# and the raw readers refuse it (GitHub issue 208, docs/research-kicad11-nightly.md). Raise a value
# here only after measuring the new format; the research note's 20260101 for the schematic is the
# demos' version, not the newest KiCad 10.0.7 writes.
NEWEST_MEASURED_VERSION = {"kicad_pcb": 20260206, "kicad_sch": 20260306}


def check_file_version(root: SExp, path: str | Path | None = None) -> None:
    """Raise ``UnsupportedFileVersionError`` for a board or schematic root whose version is newer
    than ``NEWEST_MEASURED_VERSION`` or not a readable integer. Other roots pass."""
    kind = root.name or ""
    newest = NEWEST_MEASURED_VERSION.get(kind)
    if newest is None:
        return
    # direct children only: ``find`` descends, and every KiCad 10 footprint carries its own (version)
    nodes = [c for c in root.children if not c.is_atom and c.name == "version"]
    raw = nodes[0].values[0] if nodes and nodes[0].values else None
    found = raw if isinstance(raw, int) and not isinstance(raw, bool) else None
    if isinstance(raw, float) and raw.is_integer():
        found = int(raw)
    if len(nodes) > 1:  # KiCad writes exactly one; a second token could hide a newer version
        found, raw = None, f"{len(nodes)} version tokens"
    where = f" in {Path(path).name}" if path is not None else ""
    if found is None:
        raise UnsupportedFileVersionError(
            "unsupported_file_version",
            f"no readable (version N){where} (found {raw!r}); the newest {kind} version accepted is {newest}",
            file=str(path) if path is not None else None, kind=kind, version_found=None, newest_accepted=newest,
        )
    if found > newest:
        raise UnsupportedFileVersionError(
            "unsupported_file_version",
            f"{kind} version {found}{where} is newer than {newest}, the newest this project has measured "
            "(KiCad 10.0.7); it may store geometry differently, so it is refused",
            file=str(path) if path is not None else None, kind=kind, version_found=found, newest_accepted=newest,
        )


# The newest version KiCad 10 writes into each kind of file, by the ending of the target (issue 875; libraries: measured
# with 10.0.9).
_NEWEST_WRITTEN = {
    ".kicad_pcb": NEWEST_MEASURED_VERSION["kicad_pcb"],
    ".kicad_sch": NEWEST_MEASURED_VERSION["kicad_sch"],
    ".kicad_sym": 20251024,
    ".kicad_mod": 20260206,
}
_ONLY_KICAD_11_ROOTS = {"kicad_footprint_lib"}
_NEWEST_PROJECT_META = {(): 3, ("board", "design_settings"): 2}  # ``meta.version`` in a .kicad_pro


def _is_newer(version: Any, newest: int) -> bool:
    return isinstance(version, int | float) and not isinstance(version, bool) and version > newest


def _newer_than_kicad_10(file: Path, suffix: str) -> str | None:
    """Why ``file``, about to get a name ending in ``suffix``, is proven to be in a newer form than KiCad 10 writes: a
    version that is a number above KiCad 10's, or a root only KiCad 11 writes. Else None, also for a file that cannot be
    read: the other checks of the layer decide on that. ``.kicad_dru`` and library tables carry no version that differs."""
    if suffix == ".kicad_pro":
        try:
            data = json.loads(file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, RecursionError):
            return None
        for where, newest in _NEWEST_PROJECT_META.items():
            node = data
            for key in (*where, "meta", "version"):
                node = node.get(key) if isinstance(node, dict) else None
            if _is_newer(node, newest):
                return f"{'.'.join((*where, 'meta.version'))} is {node!r}, and KiCad 10 writes {newest}"
        return None
    if suffix not in _NEWEST_WRITTEN:
        return None
    from boardproof import board_view

    try:
        text = file.read_text(encoding="utf-8-sig")
        split = board_view.split_top_level(text)
        if split is None:
            root = parse_string(text)
        else:
            root = parse_string(f"({split[0]} " + chr(10).join(text[s:e] for n, s, e, _ in split[1] if n == "version") + ")")
    except Exception:  # noqa: BLE001 - nothing is proven of a file that cannot be read
        return None
    if root.name in _ONLY_KICAD_11_ROOTS:
        return f"its root is ({root.name} ...), which only KiCad 11 writes"
    newest = _NEWEST_WRITTEN[suffix]
    for node in root.children:
        if not node.is_atom and node.name == "version" and node.values and _is_newer(node.values[0], newest):
            return f"its file version is {node.values[0]!r}, and KiCad 10 writes {newest}"
    return None


def check_kicad_10_file(temp: str | Path, path: str | Path) -> None:
    """Raise ``UnsupportedFileVersionError`` when the temporary file ``temp``, about to become ``path``, is proven to be in
    a newer form than KiCad 10's (``_newer_than_kicad_10``; issue 875), whoever made it."""
    if why := _newer_than_kicad_10(Path(temp), Path(path).suffix.lower()):
        raise UnsupportedFileVersionError(
            "unsupported_file_version",
            f"{Path(path).name} was not written: {why}. Boardproof writes no file in a newer form than KiCad 10's",
            file=str(path),
        )


# --------------------------------------------------------------------------- KiCad's lock files

# The one sentence every writing tool's description carries (GitHub issue 68; pinned by
# tests/test_write_guard.py, which also lists the writing tools).
LOCK_SENTENCE = (
    "Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file it "
    "would write; close the file in KiCad, then retry."
)


def check_writable(*paths: str | Path) -> None:
    """Raise ``WriteLayerError("file_open_in_kicad")`` if a KiCad lock file guards any of
    ``paths`` (``kicad_lock.guarding_lock_files`` says which lock guards which file; a directory
    is guarded by every lock inside it). Reads are never checked. Nothing is written, changed or
    deleted: a stale lock is explained in the message and left for the human to remove. Every
    writer of a KiCad file or project folder calls this before its first write; the layer's own
    entry points call it themselves, and ``_commit`` again right before the move."""
    refusal = kicad_lock.check_writable(list(paths))
    if refusal is None:
        return
    raise WriteLayerError(
        kicad_lock.CODE,
        f"{refusal['message']} {refusal['hint']}",
        file=refusal["file"],
        lock_file=refusal["lock_file"],
        locks=refusal["locks"],
        hint=refusal["hint"],
    )


def check_not_linked(*paths: str | Path) -> None:
    """Raise ``LinkedFileError`` for the first of ``paths`` that is a symbolic link (dangling ones
    too). Only the file itself counts, not a linked folder above it, so a caller passes each file
    under the name it was reached by, never resolved (``sheet_tree.SheetTree.named``). On Windows
    a junction is a folder, never a target; a symbolic link to a file is seen as here."""
    for path in paths:
        if os.path.islink(path):
            raise LinkedFileError(path)


def check_not_read_only(*paths: str | Path) -> None:
    """Refuse the targets this layer must not replace, before anything is written: first a linked
    one (``check_not_linked``), then raise ``ReadOnlyFileError`` for the first of ``paths`` that is an existing file this process
    cannot write. POSIX ``os.replace`` looks only at the folder, so without this a read-only file
    is silently replaced (issues 530, 534). A path that does not exist passes. The layer's writers
    call it themselves; a tool that writes several files calls it on all of them before the first
    write; that call also refuses a file changed since the tool read it (``check_unchanged``). Kept apart from
    ``check_writable``, which is also asked about files that are only read."""
    _check_replaceable(*paths)
    check_unchanged(*paths)  # on all of them before the first write, and again right before each move


def _check_replaceable(*paths: str | Path) -> None:
    """The linked and read-only part of ``check_not_read_only``: what the layer's writers ask before they write their
    temporary file. A change from outside is judged only right before the move, after the caller's ``verify``, so that
    a tool with its own, closer answer for it gives that one."""
    check_not_linked(*paths)
    for path in paths:
        if os.path.isfile(path) and not os.access(path, os.W_OK):
            raise ReadOnlyFileError(path)


def reserve_temp(temp: str | Path, path: str | Path) -> None:
    """Create the empty temporary file ``temp`` that will replace ``path``, before any content goes
    into it. If ``path`` exists, ``temp`` is created owner read and write only and then takes the
    mode of ``path`` plus owner read and write: a private file's content is never open to more users
    than the file is, and the checks can read it. A new file takes the umask default."""
    exists = os.path.exists(path)
    os.close(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if exists else 0o666))
    if exists:
        os.chmod(temp, stat.S_IMODE(os.stat(path).st_mode) | stat.S_IRUSR | stat.S_IWUSR)


def _ready_to_replace(temp: str | Path, path: str | Path) -> None:
    """Right before the move: refuse a read-only or meanwhile changed ``path``, one this call may not replace at all
    (``read_guard.unowned``), and give ``temp`` its mode, which the replace would otherwise reset to the umask default."""
    check_not_read_only(path)
    if why := read_guard.unowned(path):
        raise UnownedFileError(path, why)
    if os.path.exists(path):
        shutil.copymode(path, temp)


def check_project_writable(pcb: str | Path) -> None:
    """Raise ``WriteLayerError("file_open_in_kicad")`` if KiCad holds the lock of THIS project's
    board (``~<name>.kicad_pcb.lck``) or of its project file (``~<name>.kicad_pro.lck``), by exact
    name. This is the check for a checkpoint revision: it copies the project into a new directory
    and writes only there, so only the source's own board and project locks mean the human has the
    board open. Another project's lock in the same folder, a lock-like name that only starts the
    same way, a root-schematic lock and a lock inside a backup folder do not (the copy skips every
    lock file, and no copied file is written in the source). Nothing is deleted or changed."""
    pcb = Path(pcb)
    check_writable(pcb, pcb.with_suffix(".kicad_pro"))


def as_lock_refusal(exc: BaseException) -> dict[str, Any] | None:
    """``lock_refusal_result(exc)`` when ``exc`` is the ``file_open_in_kicad``, the
    ``file_read_only``, the ``file_changed_meanwhile``, the ``replace_not_allowed`` or a linked-file refusal, else ``None`` (``file_busy`` has its own result).
    A tool that wraps a write in ``except Exception`` calls this first, so every tool answers a lock
    with the same fields (``status``, ``ok``, ``code``, ``reason``, ``file``, ``lock_file``,
    ``locks``, ``hint``) instead of the text inside ``reason``."""
    if isinstance(exc, LinkedFileError) or isinstance(exc, WriteLayerError) and exc.code in (kicad_lock.CODE, READ_ONLY_CODE, CHANGED_CODE, UNOWNED_CODE):
        return lock_refusal_result(exc)
    if isinstance(exc, WriteLayerError) and exc.code == "file_busy":
        return busy_refusal_result(exc)
    return None


def lock_refusal_result(exc: WriteLayerError) -> dict[str, Any]:
    """The ``ok: false`` tool result for a ``file_open_in_kicad`` refusal (also used for
    ``file_read_only``, which has no lock file)."""
    return {
        "status": "incomplete",
        "ok": False,
        "code": exc.code,
        "reason": str(exc),
        "file": exc.details.get("file"),
        "lock_file": exc.details.get("lock_file"),
        "locks": exc.details.get("locks"),
        "hint": exc.details.get("hint"),
    }


# --------------------------------------------------------------------------- one writer per file

# Two tool calls writing one file at once (add_symbols and add_wires in one response) both read
# the old sheet, and the second replace dropped the first one's change (GitHub issue 87); a
# writer with a fixed temporary name also failed with WinError 5. The server serialises its own
# writers per file: one re-entrant lock per normalised absolute path, held across a whole tool
# call (read, change, save), so the second call reads what the first wrote.
_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _lock_key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


LOCK_TIMEOUT_S = 60.0  # how long a call waits for another call of this server that is writing the same file


@contextmanager
def path_lock(paths: Iterable[str | Path]) -> Iterator[None]:
    """Hold the in-process write lock of every path in ``paths`` (taken in sorted order, so two
    calls naming the same files cannot deadlock; re-entrant, so a tool that calls another tool
    function does not block itself). It guards against another call of this server only: KiCad
    and other programs are the lock-file guard's business (``check_writable``). A lock that stays
    held for ``LOCK_TIMEOUT_S`` (a long call such as a Freerouting run holds it) makes this call
    give up before it starts: ``WriteLayerError("file_busy")`` with ``never_started`` set, the
    locks already taken released, nothing read or written. The ``never_started`` claim holds only
    for the outermost ``path_lock`` of a call: ``gate_state`` trusts it on a ``file_busy``
    ``WriteLayerError`` whose details carry ``never_started``, so a nested ``path_lock`` inside a tool that has already written must
    never time out on a lock of another call (no nested caller of that kind exists; add one only
    with its own guard)."""
    originals = {_lock_key(p): os.fspath(p) for p in paths}
    with ExitStack() as stack:
        for key in sorted(originals):
            with _PATH_LOCKS_GUARD:
                lock = _PATH_LOCKS.setdefault(key, threading.RLock())
            held = getattr(lock, "_is_owned", lambda: False)()  # an outer lock of this call: what was read under it still counts
            if not lock.acquire(timeout=LOCK_TIMEOUT_S):
                name = Path(originals[key]).name
                raise WriteLayerError(
                    "file_busy",
                    f"another call of this server has been writing {name} for more than {LOCK_TIMEOUT_S:g} s; "
                    "this call never started and changed nothing. Retry when the other call has finished.",
                    file=originals[key],
                    never_started=True,
                )
            stack.callback(lock.release)
            if not held:
                read_guard.locked(originals[key])
        yield


@contextmanager
def guarded(*paths: str | Path) -> Iterator[None]:
    """For a script that uses the write layer: the write lock (``path_lock``) of each of ``paths`` together with the
    guard of a tool call. Load and save inside it: a save then refuses a file changed since the load
    (``file_changed_meanwhile``) and a file the script never opened inside it (``replace_not_allowed``; what a save itself
    opens does not count). The lock holds other
    threads of this process only; other programs are caught by the guard and by KiCad's lock files."""
    with read_guard.guarding(), path_lock(paths):
        yield


def is_sharing_denial(exc: BaseException) -> bool:
    """True for the Windows sharing denial (WinError 5 or 32) that outlasted the retry budget."""
    return isinstance(exc, PermissionError) and getattr(exc, "winerror", None) in _SHARING_DENIED


@_save_entry
def replace_file(temp: str | Path, path: str | Path) -> None:
    """``check_kicad_10_file``, then ``os.replace(temp, path)`` with the layer's retry of a transient sharing denial. One that
    outlasts the budget raises ``WriteLayerError("file_busy")``: ``path`` is untouched. A read-only
    ``path`` raises ``ReadOnlyFileError``; otherwise ``temp`` takes its mode first."""
    check_kicad_10_file(temp, path)
    _ready_to_replace(temp, path)
    try:
        with outside_changes.moving(temp, path):
            _retry_sharing_denial(lambda: os.replace(temp, path))
    except PermissionError as exc:
        if not is_sharing_denial(exc):
            raise
        raise WriteLayerError("file_busy", f"{Path(path).name} stayed busy ({exc}); nothing changed", file=str(path)) from exc


def busy_refusal_result(exc: BaseException) -> dict[str, Any]:
    """The ``ok: false`` result for ``file_busy``. A ``WriteLayerError`` (``replace_file``: the
    one file provably untouched; the lock timeout: the call never started) keeps its own text. A
    bare sharing-denial ``PermissionError`` that escaped a tool says only what is known: a
    multi-file tool may have written other files before it."""
    if isinstance(exc, WriteLayerError):
        result = {"status": "incomplete", "ok": False, "code": "file_busy", "reason": str(exc),
                  "file": exc.details.get("file")}
        if exc.details.get("never_started"):  # the lock timeout: the machine-readable form of "never started"
            result["never_started"] = True
        return result
    return {
        "status": "incomplete",
        "ok": False,
        "code": "file_busy",
        "reason": (
            f"file_busy: a replace was refused with a sharing denial, usually because another program holds a file "
            f"open ({exc}); this tool did not retry it for a set time; other files this tool had already written may have changed, so check the files "
            "before retrying."
        ),
    }


# --------------------------------------------------------------------------- numbers, strings


def format_number(value: int | float) -> str:
    """A number as the layer writes it: integers as they are, floats with full precision in
    plain decimal notation (no exponent, no 6-digit rounding), an integral float without a
    fraction (``5.0`` as ``5``), and a negative zero as ``-0``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"not a number: {value!r}")
    if isinstance(value, int):
        return str(value)
    if not math.isfinite(value):
        raise NonFiniteNumberError(f"KiCad files hold finite numbers only, not {value!r}")
    if value == 0:
        return "-0" if math.copysign(1.0, value) < 0 else "0"
    if value.is_integer():
        return str(int(value))
    text = repr(float(value))  # a float subclass (numpy.float64) reprs as np.float64(...)
    if "e" in text or "E" in text:
        text = format(Decimal(text), "f")
    return text


def quote(value: str) -> str:
    """``value`` as a quoted KiCad string: backslash, double quote, line feed and carriage
    return escaped as KiCad's ``OUTPUTFORMATTER::Quotes`` writes them; a tab stays raw.
    Refuses (``InvalidStringError``) a lone surrogate. Other control characters are written
    raw, as KiCad writes them (``quote`` also writes atoms read from disk)."""
    escaped = check_text(value, new=False).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    return f'"{escaped}"'


def looks_numeric(value: str) -> bool:
    """True when ``value`` written bare would be read as a number (by KiCad's lexer and by
    kicad_tools' parser): it starts like a number and parses as one."""
    if not value or value[0] not in "0123456789-+.":
        return False
    try:
        float(value)
    except ValueError:
        return False
    return True


def _breaks_token(value: str) -> bool:
    """True when ``value`` written bare would not be read back as one token."""
    return not value or value[0] in _COMMENT_START or any(c in _STRUCTURAL for c in value)


def must_quote(value: str) -> bool:
    """True when a string ``value`` cannot be written bare: it would not be read back as one
    token, or it would be read back as a number."""
    return _breaks_token(value) or looks_numeric(value)


def string(value: str) -> SExp:
    """A string atom that is always written quoted (a reference, a value, a net or layer
    name, a pad number), whatever its text looks like. Refuses (``InvalidStringError``) a
    lone surrogate or a control character other than TAB, LF and CR."""
    if not isinstance(value, str):
        raise TypeError(f"string() takes a str, not {type(value).__name__}: {value!r}")
    check_text(value)
    return SExp(value=value, _originally_quoted=True)


def symbol(value: str) -> SExp:
    """A bare keyword atom (``smd``, ``yes``, ``thru_hole``; a layer or net name is a
    ``string``). Refuses a value that would not be read back as the same bare token, and
    (``InvalidStringError``) a lone surrogate or a control character other than TAB, LF, CR."""
    if not isinstance(value, str):
        raise TypeError(f"symbol() takes a str, not {type(value).__name__}: {value!r}")
    check_text(value)
    if must_quote(value):
        raise ValueError(f"{value!r} cannot be written as a bare KiCad keyword; use string()")
    return SExp(value=value, _originally_bare=True)


def number(value: int | float) -> SExp:
    """A number atom written with full precision (``format_number``)."""
    return SExp(value=value, _original_str=format_number(value))


def _replace(node: SExp, index: int, atom: SExp) -> None:
    if node.is_atom:
        raise TypeError("set_* takes a list node, not an atom")
    if not 0 <= index <= len(node.children):
        raise IndexError(f"index {index} is outside ({node.name} ...) with {len(node.children)} children")
    if index == len(node.children):
        node.children.append(atom)
    else:
        node.children[index] = atom


def set_string(node: SExp, index: int, value: str) -> None:
    """Set child ``index`` of ``node`` to a quoted string (``index == len`` appends)."""
    _replace(node, index, string(value))


def set_symbol(node: SExp, index: int, value: str) -> None:
    """Set child ``index`` of ``node`` to a bare keyword (``index == len`` appends)."""
    _replace(node, index, symbol(value))


def set_number(node: SExp, index: int, value: int | float) -> None:
    """Set child ``index`` of ``node`` to a full-precision number (``index == len`` appends)."""
    _replace(node, index, number(value))


# --------------------------------------------------------------------------- serialising


def _same_number(text: str, value: int | float) -> bool:
    """Whether ``text`` (an atom's remembered source text) still denotes ``value``: a caller
    that changed ``atom.value`` in place leaves the old text behind."""
    try:
        parsed = float(text)
    except ValueError:
        return False
    if parsed != value:
        return False
    # An int has no negative zero: "-0" read as int 0 keeps its text. A float that was set to
    # -0.0 (or from -0.0 to 0.0) in place must not keep the other sign's text.
    return not isinstance(value, float) or math.copysign(1.0, parsed) == math.copysign(1.0, value)


def _quoted(atom: SExp, value: str) -> bool:
    if getattr(atom, "_originally_quoted", False):
        return True
    if getattr(atom, "_originally_bare", False):
        return _breaks_token(value)  # read bare: stays bare (an enum such as not_allowed)
    # Created in memory without a type (SExp.atom, SExp.list, set_value, kicad_tools' own
    # model code): quote it unless kicad_tools itself would write it as a bare keyword, and
    # always when it looks like a number (set_value(1, "100") must not write a bare 100).
    if must_quote(value):
        return True
    needs_quoting = getattr(atom, "_needs_quoting", None)
    return True if needs_quoting is None else bool(needs_quoting(value))


def atom_text(atom: SExp) -> str:
    """One atom as the layer writes it."""
    value = atom.value
    if isinstance(value, bool):
        raise TypeError(f"a KiCad atom is not a bool: {value!r}")
    if isinstance(value, (int, float)):
        original = getattr(atom, "_original_str", None)
        if original is not None and _same_number(original, value):
            return original
        return format_number(value)
    if isinstance(value, str):
        # Lone surrogates only (new=False): the atom may come from a file KiCad wrote, with a
        # raw control character KiCad itself reads back. Checked here too because an atom made
        # without string() may be written bare, where quote() never sees it.
        return quote(value) if _quoted(atom, check_text(value, new=False)) else value
    raise TypeError(f"cannot serialise an atom holding {value!r}")


def _compact(node: SExp) -> str:
    if node.is_atom:
        return atom_text(node)
    parts = [node.name] if node.name else []
    parts.extend(_compact(child) for child in node.children)
    return "(" + " ".join(parts) + ")"


def _flat(node: SExp) -> bool:
    """A list whose children are atoms or lists of atoms: written on one line when short."""
    return all(c.is_atom or all(g.is_atom for g in c.children) for c in node.children)


def _lines(node: SExp, depth: int, out: list[str]) -> None:
    tabs = "\t" * depth
    if depth > 0 and _flat(node):
        text = _compact(node)
        if len(text) <= _INLINE_LIMIT:
            out.append(tabs + text)
            return
    head = [node.name] if node.name else []
    children = node.children
    i = 0
    while i < len(children) and children[i].is_atom:
        head.append(atom_text(children[i]))
        i += 1
    out.append(tabs + "(" + " ".join(head))
    for child in children[i:]:
        if child.is_atom:
            out.append(tabs + "\t" + atom_text(child))
        else:
            _lines(child, depth + 1, out)
    out.append(tabs + ")")


# A sheet's layout is KiCad's own (GitHub issue 194, measured with kicad-cli 10.0.7 on 40 demo
# sheets; ``tests/test_sheet_layout.py``). A list holding no list is one line, however long; any
# other list is a head line (its leading atoms), one line per child, then ``)``. Consecutive
# ``(xy ..)`` children of ``(pts ..)`` share a line until it holds ``_PTS_LINE_BREAK`` characters
# or more, each tab of the indent counting one character (the threshold is a total of 99: at
# indent depth 3 a line breaks at 96 characters of text, at depth 6 at 93; measured with kicad-cli
# 10.0.7 at those two depths, both sides of the threshold). The strings of an image's ``(data ..)`` take a line each.
# A board (``kicad_pcb``, GitHub issue 226) has the same layout, measured on the 18 KiCad 10 demo
# boards (``pic_programmer`` round-trips byte for byte), plus one rule: the atoms of a ``(pins ..)``
# list wrap to the next line, one indent deeper, once the line holds ``_PINS_LINE_BREAK`` characters
# (a tab counts one) before the next atom; the ``)`` then has a line of its own (measured with
# kicad-cli 10.0.7 by ``upgrade --force`` of synthetic lists: 71 characters stay, 72 break).
# ``(group .. (members ..))`` wraps the same way (2 uuids per line; measured with kicad-cli on groups of 1, 2, 3, 5 members).
# shortcut: only ``pins`` and ``members`` were measured to wrap; another long atom list stays on one line,
# measure it when a demo shows one (a zone's ``(layers ..)`` could not be measured: kicad-cli drops the edit).
_SHEET_ROOT = ("kicad_sch", "kicad_pcb")
_PTS_LINE_BREAK = 99
_PINS_LINE_BREAK = 72
_WRAPPED_LISTS = ("pins", "members")


def _sheet_lines(node: SExp, depth: int, out: list[str]) -> None:
    tabs = "\t" * depth
    children = node.children
    data = node.name == "data" and len(children) > 1
    if node.name in _WRAPPED_LISTS and len(children) > 1 and all(c.is_atom for c in children):
        line, wrapped = tabs + "(" + node.name, False
        for c in children:
            if len(line) >= _PINS_LINE_BREAK:
                out.append(line)
                line, wrapped = tabs + "	" + atom_text(c), True
            else:
                line += " " + atom_text(c)
        out.append(line)
        if wrapped:
            out.append(tabs + ")")
            return
        out[-1] += ")"
        return
    if not data and all(c.is_atom for c in children):
        out.append(tabs + _compact(node))
        return
    head = [node.name] if node.name else []
    i = 0
    while i < len(children) and children[i].is_atom and not (data and i >= 1):
        head.append(atom_text(children[i]))
        i += 1
    out.append(tabs + "(" + " ".join(head))
    while i < len(children):
        child = children[i]
        if child.is_atom:
            out.append(tabs + "\t" + atom_text(child))
            i += 1
        elif node.name == "pts" and child.name == "xy":
            run: list[str] = []
            width = 0
            while i < len(children) and not children[i].is_atom and children[i].name == "xy" and width < _PTS_LINE_BREAK:
                run.append(_compact(children[i]))
                width = depth + 1 + len(" ".join(run))
                i += 1
            out.append(tabs + "\t" + " ".join(run))
        else:
            _sheet_lines(child, depth + 1, out)
            i += 1
    out.append(tabs + ")")


def serialise(node: SExp, *, compact: bool = False, legacy_board_layout: bool = False) -> str:
    """``node`` as KiCad S-expression text. ``compact`` gives one line with single spaces
    (what the self-checks compare); otherwise one tab per level. A whole sheet (root
    ``kicad_sch``) is laid out as KiCad lays it out; every other node, a board, a library or a
    sub-tree, keeps one tab per level with short lists on one line. ``legacy_board_layout`` gives a board
    that old layout too (the one before issue 226): for a file whose bytes are pinned, so that a layout
    change never moves a protocol pin (``evals/rung2/stage_input.py`` is the only caller)."""
    if compact or node.is_atom:
        return _compact(node)
    out: list[str] = []
    if node.name in _SHEET_ROOT and not (legacy_board_layout and node.name == "kicad_pcb"):
        _sheet_lines(node, 0, out)
    else:
        _lines(node, 0, out)
    return "\n".join(out)


# --------------------------------------------------------------------------- loading


# Set while a proposal is being made (``checkpoint.reads_before_issue``): told each file before it is read.
READ_RECORDER: contextvars.ContextVar[Callable[[str | Path], None] | None] = contextvars.ContextVar("read_recorder", default=None)


def _record_read(path: str | Path) -> None:
    if (record := READ_RECORDER.get()) is not None:
        record(path)


# where ``load_file`` puts the sha256 of the bytes it parsed, for a caller inside ``read_digests``
_DIGESTS: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("boardproof_read_digests", default=None)


@contextmanager
def read_digests() -> Iterator[list[str]]:
    """The sha256 of the bytes each ``load_file`` inside the block parsed, in order: the file is read once, so a digest
    always names exactly what its parse was made from (issue 821)."""
    seen: list[str] = []
    token = _DIGESTS.set(seen)
    try:
        yield seen
    finally:
        _DIGESTS.reset(token)


def load(path: str | Path) -> SExp:
    """Parse a KiCad S-expression file as UTF-8 without newline translation (a raw carriage
    return inside a string survives; ``kicad_tools.sexp.parse_file`` turns it into ``\n``)."""
    return load_file(path)


def load_file(path: str | Path) -> SExp:
    """What ``load`` does (read, parse, version check); the readers that are not the lock-state read
    call it by this name, so that a test that makes ``load`` fail to simulate an unreadable lock state
    does not also break the outline read (``toolsets/placement.py``)."""
    _record_read(path)
    with open(path, "rb") as fh:
        data = fh.read()
    root = parse_string(data.decode("utf-8"))  # no newline translation
    check_file_version(root, path)
    if (seen := _DIGESTS.get()) is not None:
        seen.append(hashlib.sha256(data).hexdigest())
    return root


def check_text_version(text: str, path: str | Path | None = None) -> None:
    """``check_file_version`` on the text of a file without parsing all of it: only the top-level
    ``(version ...)`` blocks are parsed (``board_view.split_top_level`` finds them in one
    regex pass), under a root of the same name, so the rules are the ones of
    ``check_file_version`` (newer, missing, not a number, given twice). A text the split does not
    understand is parsed whole."""
    from boardproof import board_view

    split = board_view.split_top_level(text)
    if split is None:
        root = parse_string(text)
    else:
        name, blocks = split
        root = parse_string(f"({name} " + chr(10).join(text[s:e] for n, s, e, _ in blocks if n == "version") + ")")
    check_file_version(root, path)


def load_model(model: Any, path: str | Path) -> Any:
    """``model.load(path)`` (a ``kicad_tools`` high-level class such as ``PCB`` or ``Schematic``)
    after the version check of ``load``: a ``.kicad_pcb`` or ``.kicad_sch`` newer than
    ``NEWEST_MEASURED_VERSION`` raises ``UnsupportedFileVersionError`` before the model reads a
    position (GitHub issue 213). The one place that opens a board or schematic through the model;
    ``tests/test_direct_readers_version_guard.py`` fails on any other call. The file is parsed once, by the
    model: the version comes from the top-level blocks of the text (``check_text_version``)."""
    _record_read(path)
    with open(path, encoding="utf-8", newline="") as fh:
        text = fh.read()
    check_text_version(text, path)
    return model.load(path)


def load_pcb(path: str | Path) -> Any:
    """``kicad_tools``' ``PCB.load(path)`` behind the version check (see ``load_model``)."""
    from kicad_tools.schema import PCB

    return load_model(PCB, path)


# --------------------------------------------------------------------------- the parse check


def file_kind(root: SExp) -> str:
    """The ``kicad-cli`` file type (``pcb``, ``sch``, ``fp``, ``sym``) of a root node."""
    kind = FILE_KINDS.get(root.name or "")
    if kind is None:
        raise WriteLayerError(
            "unsupported_file", f"the write layer saves {sorted(FILE_KINDS)} roots, not ({root.name} ...)"
        )
    return kind


def _kicad_cli() -> Path:
    from boardproof import kicad_cli

    try:
        return kicad_cli.find_kicad_cli()
    except kicad_cli.UnsupportedKicadError as exc:
        raise WriteLayerError("kicad_cli_unsupported", f"nothing was written: {exc}") from exc
    except kicad_cli.KicadCliError as exc:
        raise WriteLayerError(
            "kicad_cli_unavailable", f"cannot run the parse check without kicad-cli: {exc}"
        ) from exc


def _exit_text(code: int) -> str:
    return f"{code} (0x{code & 0xFFFFFFFF:08X})" if code < 0 or code > 255 else str(code)


# Issue 172: a schematic that KiCad loaded once loads again. The parse check of every save re-ran
# ``sch upgrade`` on every unchanged sub-sheet of the tree (35 runs, about 20 s on vme-wren). The memo keeps
# ONLY successes, keyed by what decides the answer: the sha256 of the bytes that are checked, the kind, the
# file's extension (kicad-cli takes a symbol library by it; the rest of the name changes nothing, measured),
# the kicad-cli executable (path, size, mtime) and the KICAD* environment. It is a set in this process, bounded.
# Symbol libraries are in it since issue 681; boards and footprints never are (the board writers keep the real
# check every time).
_REMEMBERED_KINDS = ("sch", "sym")
_LOAD_CHECK_MEMO_MAX = 4096
_load_check_memo: set[tuple] = set()
_load_check_lock = threading.Lock()


def clear_load_check_memo() -> None:
    """Forget every remembered load (tests call it between tests)."""
    with _load_check_lock:
        _load_check_memo.clear()


def _load_check_memo_size() -> int:
    with _load_check_lock:
        return len(_load_check_memo)


def _remember_load_ok(key: tuple) -> None:
    with _load_check_lock:
        if len(_load_check_memo) >= _LOAD_CHECK_MEMO_MAX:
            _load_check_memo.clear()
        _load_check_memo.add(key)


def _load_check_key(kind: str, target: Path, cli: Path) -> tuple | None:
    """The memo key of the file ``target`` (a scratch copy nobody else writes), or None when it is not
    memoised (anything but a schematic or symbol library file, an unreadable file or executable)."""
    if kind not in _REMEMBERED_KINDS or not target.is_file():
        return None
    try:
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        stat = cli.stat()
    except OSError:
        return None
    env = tuple(sorted((k, v) for k, v in os.environ.items() if k.upper().startswith(("KICAD", "KIPRJMOD"))))
    return (kind, digest, target.suffix, str(cli), stat.st_size, stat.st_mtime_ns, env)


def _upgrade(kind: str, target: Path, shown: Path, *, rewrite: bool = False) -> None:
    """Run ``kicad-cli <kind> upgrade --force`` on ``target`` (a scratch copy of ``shown``), unless these bytes
    are known to load. With ``rewrite`` it always runs: the caller needs the file KiCad writes, not only the check,
    and a run that wrote none is an error."""
    cli = _kicad_cli()
    memo_key = _load_check_key(kind, target, cli)
    if memo_key is not None and not rewrite:
        with _load_check_lock:
            if memo_key in _load_check_memo:
                return
    if rewrite:
        os.utime(target, (10**9, 10**9))  # long ago, so that a file KiCad wrote shows, also with the same bytes
        stamp = target.stat().st_mtime_ns  # as this file system keeps it
    try:
        proc = subprocess.run(
            [str(cli), kind, "upgrade", "--force", str(target)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PARSE_CHECK_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise WriteLayerError(
            "parse_check_failed",
            f"kicad-cli {kind} upgrade did not finish within {PARSE_CHECK_TIMEOUT_S} s on {shown.name}",
            file=str(shown),
        ) from exc
    if proc.returncode != 0:
        output = ((proc.stdout or "") + (proc.stderr or "")).strip()
        raise WriteLayerError(
            "parse_check_failed",
            f"KiCad cannot load {shown.name}: kicad-cli {kind} upgrade exited {_exit_text(proc.returncode)}",
            file=str(shown),
            exit_code=proc.returncode,
            output=output[-2000:],
        )
    if rewrite and (not target.is_file() or target.stat().st_mtime_ns == stamp or target.stat().st_size == 0):
        raise WriteLayerError("parse_check_failed", f"kicad-cli {kind} upgrade exited 0 but wrote no file for {shown.name}", file=str(shown))
    if memo_key is not None:
        _remember_load_ok(memo_key)


@_save_entry
def rewritten(root: SExp, name: str) -> SExp:
    """The symbol library ``root`` as this kicad-cli writes it, from a scratch file called ``name``. The one ``sym
    upgrade`` is also the parse check ``save`` would make of the same bytes, and fails with the same errors."""
    kind = file_kind(root)
    if kind != "sym":
        raise WriteLayerError("unsupported_file", f"only a symbol library is rewritten, not a file of kind {kind!r}")
    with tempfile.TemporaryDirectory(prefix="boardproof-rewritten-") as tmp:
        file = Path(tmp) / name
        _commit(_write_temp(_board_text(root) + "\n", file), file, lambda: None, None)
        _upgrade(kind, file, file, rewrite=True)
        return load(file)


def _sub_sheets(root: SExp) -> list[str]:
    """The file names a schematic's ``(sheet ...)`` blocks load, in order."""
    names = []
    for sheet in root.children:
        if sheet.is_atom or sheet.name != "sheet":
            continue
        for prop in sheet.children:
            if (
                not prop.is_atom
                and prop.name == "property"
                and len(prop.children) >= 2
                and str(prop.children[0].value) in _SUB_SHEET_PROPERTIES
            ):
                names.append(str(prop.children[1].value))
    return names


def parse_check(written: str | Path, kind: str, *, target: str | Path | None = None, sub_sheets: bool = True) -> list[str]:
    """Check that KiCad loads ``written`` as a ``kind`` file, on a scratch copy (``kicad-cli
    upgrade`` rewrites in place). ``target`` is where the file will live (default: where it
    is); it names the copy and, for a schematic, the directory its sub-sheets are read from.
    A schematic's sub-sheets are each checked on their own, recursively, unless ``sub_sheets``
    is false (the caller checks them itself). Returns the names
    of the files checked; raises ``WriteLayerError`` on the first that fails."""
    written = Path(written)
    target = Path(target) if target is not None else written
    if kind not in set(FILE_KINDS.values()):
        raise WriteLayerError("unsupported_file", f"no parse check for file kind {kind!r}")
    scratch = Path(tempfile.mkdtemp(prefix="boardproof_parse_check_"))
    try:
        if kind == "fp":
            library = scratch / "check.pretty"
            library.mkdir()
            shutil.copyfile(written, library / target.name)
            _upgrade("fp", library, target)
            return [target.name]
        copy = scratch / target.name
        shutil.copyfile(written, copy)
        _upgrade(kind, copy, target)
        checked = [target.name]
        if kind == "sch" and sub_sheets:
            checked += _check_sub_sheets(written, target.parent, scratch, {target.resolve()})
        return checked
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _check_sub_sheets(sheet_file: Path, project_dir: Path, scratch: Path, seen: set[Path]) -> list[str]:
    checked = []
    for name in _sub_sheets(load(sheet_file)):
        source = (project_dir / name).resolve()
        if source in seen:
            continue  # a sheet used twice is checked once
        seen.add(source)
        if not source.is_file():
            raise WriteLayerError(
                "sub_sheet_missing",
                f"{sheet_file.name} loads sub-sheet {name!r}, which does not exist in {project_dir}",
                file=str(project_dir / name),
            )
        copy = scratch / f"sub-{len(seen)}" / source.name
        copy.parent.mkdir()
        shutil.copyfile(source, copy)
        _upgrade("sch", copy, source)
        checked.append(name)
        checked += _check_sub_sheets(source, source.parent, scratch, seen)
    return checked


# --------------------------------------------------------------------------- saving


# The line ending KiCad itself writes: its file writers use text mode, so KiCad 10.0.7's
# kicad-cli writes CRLF on Windows (measured for pcb, sch, fp and sym upgrades, from an LF
# input too; build ticket 42 fix round 1) and LF elsewhere. The layer matches it, so a board
# saved by KiCad and then by the layer differs only where its content does.
_KICAD_NEWLINE = os.linesep


def to_disk(fh: Any) -> None:
    """Flush the open temporary file ``fh`` to the disk before it replaces anything: after a crash or a power cut there is
    then the old file or the whole new one, on every file system (issue 857; about 2 ms for 6 MB)."""
    fh.flush()
    os.fsync(fh.fileno())


def _write_temp(text: str, path: Path) -> Path:
    """Write ``text`` to a new temporary sibling of ``path`` as UTF-8, with the line ending
    KiCad writes on this platform (``_KICAD_NEWLINE``). The file is no more open than ``path``
    (``reserve_temp``). If the write fails (a full disk, an unencodable character) it is removed."""
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:12]}.tmp")
    try:
        reserve_temp(temp, path)
        with open(temp, "w", encoding="utf-8", newline=_KICAD_NEWLINE) as fh:
            fh.write(text)
            to_disk(fh)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return temp


@_save_entry
def save(
    root: SExp, path: str | Path, *, verify: Callable[[Path], None] | None = None, legacy_board_layout: bool = False,
    sub_sheets: bool = True,
) -> Path:
    """Save the tree ``root`` to ``path``: serialise, write a temporary sibling (UTF-8), parse-
    check it with ``kicad-cli`` (each sub-sheet of a schematic on its own, unless ``sub_sheets`` is false), call
    ``verify(temporary_path)`` if given (it raises to refuse), then ``os.replace`` it onto
    ``path``. A file that exists keeps its mode, and one the process cannot write raises
    ``ReadOnlyFileError`` before any write. On any failure ``path`` is untouched, the temporary
    file is removed and the error propagates (``WriteLayerError`` for the layer's own checks)."""
    path = Path(path)
    check_writable(path)
    _check_replaceable(path)
    kind = file_kind(root)
    if kind == "sch" and (pins := _sheet_pins_with_line_breaks(root)):
        raise WriteLayerError(
            "line_break_in_sheet_pin",
            f"sheet pin name(s) {pins!r} in {path.name} hold a line break: KiCad 10.0.7 writes a "
            "sheet-pin name unescaped, so its next save of this file would break it (a LF makes "
            "the schematic unloadable); nothing was written",
            file=str(path),
            pins=pins,
        )
    text = serialise(root, legacy_board_layout=True) if legacy_board_layout else _board_text(root)
    temp = _write_temp(text + "\n", path)
    return _commit(temp, path, lambda: parse_check(temp, kind, target=path, **({} if sub_sheets else {"sub_sheets": False})), verify)


def drops_net_declarations(root: SExp) -> bool:
    """True for a board of version 20260206 or newer (KiCad 10): ``save`` writes no top-level
    ``(net N "name")`` declarations for it (GitHub issue 226)."""
    if root.name != "kicad_pcb":
        return False
    version = next((c.values[0] for c in root.children if not c.is_atom and c.name == "version" and c.values), 0)
    return isinstance(version, (int, float)) and version >= 20260206


def is_net_declaration(node: SExp) -> bool:
    """A top-level ``(net N "name")``: the form kicad_tools' loader synthesises for a KiCad 10 board."""
    return not node.is_atom and node.name == "net" and len(node.children) == 2


def saved_tag_counts(root: SExp) -> Counter:
    """How many top-level children of each name ``root`` has as ``save`` writes them: the loader's
    synthesised net declarations of a KiCad 10 board are not counted (issue 226)."""
    skip = drops_net_declarations(root)
    return Counter(c.name for c in root.children if c.name and not (skip and is_net_declaration(c)))


def _board_text(root: SExp) -> str:
    """``serialise(root)`` without the top-level ``(net N "name")`` declarations that kicad_tools' loader
    synthesises into a KiCad 10 board and KiCad 10 never writes (``drops_net_declarations``). The tree
    itself is left as it was."""
    if not drops_net_declarations(root):
        return serialise(root)
    kept = [c for c in root.children if not is_net_declaration(c)]
    if len(kept) == len(root.children):
        return serialise(root)
    saved, root.children[:] = list(root.children), kept
    try:
        return serialise(root)
    finally:
        root.children[:] = saved


def layout_normalisation(path: str | Path) -> int:
    """How many lines the first write of the schematic sheet at ``path`` re-lays out (GitHub issue 216).

    The sheet is read as it is on disk, parsed and serialised the way ``save`` writes it; the number is
    the lines of the two texts that have no counterpart in the other (lines added plus lines removed,
    a multiset comparison, linear in the size of the sheet), 0 for a sheet already in KiCad's layout.
    A file that cannot be read or parsed gives 0: this is a notice, not a check, and the write that
    follows reports its own error.
    """
    nl = chr(10)
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            text = fh.read().replace(chr(13) + nl, nl)
        expected = serialise(parse_string(text)) + nl
    except Exception:  # noqa: BLE001 - a notice, not a check: the write reports its own error
        return 0
    if text == expected:
        return 0
    have, want = Counter(text.split(nl)), Counter(expected.split(nl))
    return sum(((have - want) + (want - have)).values())


def _sheet_pins_with_line_breaks(root: SExp) -> list[str]:
    """Names of the ``(sheet ... (pin "NAME" ...))`` pins that hold a LF or CR (build ticket
    25: escaping them is not enough, because KiCad's own writer does not)."""
    found = []
    for sheet in root.children:
        if sheet.is_atom or sheet.name != "sheet":
            continue
        for pin in sheet.children:
            if pin.is_atom or pin.name != "pin" or not pin.children:
                continue
            name = pin.children[0].value
            if isinstance(name, str) and ("\n" in name or "\r" in name):
                found.append(name)
    return found


def _commit(
    temp: Path, path: Path, check: Callable[[], Any], verify: Callable[[Path], None] | None, *, put_back: bool = False,
) -> Path:
    """Run ``check()``, refuse a file in a newer form than KiCad 10's (``check_kicad_10_file``; not for ``put_back``, the
    bytes the call itself found there), then run ``verify(temp)`` once each, then move ``temp`` onto ``path``,
    retrying a transient Windows sharing denial (``_retry_sharing_denial``; only the move is
    retried, never the checks). On any failure, a denial that outlasts the budget included,
    remove ``temp`` and re-raise the error unchanged, leaving ``path`` untouched. The delete
    is retried on the same schedule, since whatever held the file may hold it still; if it
    still fails, a note on the original error names the leftover ``temp`` (review round 1 of
    build ticket 78: the delete's own error used to replace the move's)."""
    try:
        check()
        if not put_back:
            check_kicad_10_file(temp, path)
        if verify is not None:
            verify(temp)
        check_writable(path)  # KiCad may have opened the file while the checks ran
        _ready_to_replace(temp, path)
        with outside_changes.moving(temp, path):
            _retry_sharing_denial(lambda: os.replace(temp, path))
    except BaseException as exc:
        try:
            _retry_sharing_denial(lambda: temp.unlink(missing_ok=True))
        except OSError as cleanup:
            exc.add_note(f"the temporary file {temp} was left behind: deleting it failed ({cleanup})")
        raise
    return path


@_save_entry
def save_project(data: dict, path: str | Path, *, verify: Callable[[Path], None] | None = None) -> Path:
    """Save a ``.kicad_pro`` (JSON) the way ``kicad_tools.core.project_file.save_project``
    formats it (``json.dumps(data, indent=2)``), then ``verify`` and ``os.replace``. Replaces
    ``save_project``, which 0.22.0+ writes through the Windows-broken ``atomic_write_text``
    (upstream #7478).

    What is checked, and what is not: ``data`` must be JSON-serialisable with finite numbers
    only (NaN and Infinity are not JSON and KiCad cannot read them: ``ValueError`` before any
    file exists). The temporary file is then read back and must parse to the same JSON; this
    guards the write itself (a short or mis-encoded write), not the data. There is no KiCad
    parse check for a project file (kicad-cli has none), so a well-formed JSON document KiCad
    does not understand is not caught here. The mode and a read-only file are handled as by
    ``save``."""
    path = Path(path)
    check_writable(path)
    _check_replaceable(path)
    try:
        text = json.dumps(data, indent=2, allow_nan=False)
    except ValueError as exc:
        raise ValueError(f"{path.name}: a KiCad project holds finite numbers only ({exc})") from exc
    expected = json.loads(text)
    temp = _write_temp(text, path)

    def check() -> None:
        try:
            with open(temp, encoding="utf-8") as fh:
                reread = json.load(fh)
        except ValueError as exc:  # JSONDecodeError, UnicodeDecodeError
            raise WriteLayerError(
                "parse_check_failed", f"{path.name} as written is not valid JSON: {exc}", file=str(path)
            ) from exc
        if reread != expected:
            raise WriteLayerError("parse_check_failed", f"{path.name} does not read back as the data written", file=str(path))

    return _commit(temp, path, check, verify)


_BYTE_EXACT_FILES = ("fp-lib-table", "sym-lib-table")
_RULES_SUFFIX = ".kicad_dru"  # a custom-rules text file: no kicad-cli parse check exists (issue 131)
_RESTORE_SUFFIX = ".kicad_sch"  # the put-back of issue 183 until ``restore`` took it (issue 866); tests still use it


def same_bytes(temp: Path, data: bytes) -> None:
    """The ``save_bytes`` verify of a restore (issue 183): ``temp`` must hold exactly ``data``."""
    if temp.read_bytes() != data:
        raise WriteLayerError("write_not_verified", f"check restore_bytes: {temp.name} does not hold the original bytes")


@_save_entry
def save_bytes(data: bytes, path: str | Path, *, verify: Callable[[Path], None]) -> Path:
    """Save ``data`` to ``path`` exactly as given (no newline or encoding translation): write a
    temporary sibling, call ``verify(temporary_path)`` (it raises to refuse), then
    ``os.replace``. Only for a ``fp-lib-table`` or ``sym-lib-table`` whose bytes the caller
    keeps as they were (build ticket 76): kicad-cli cannot parse-check a lib table, so
    ``verify`` is required and is the only check. The same holds for a ``.kicad_dru`` rules file (issue
    131): kicad-cli has no loader to run on it and silently drops a file with any defect, so the caller's
    ``verify`` reads it back and ``dru.load_probe`` runs the real DRC on a copy. A ``.kicad_sch`` sheet is accepted
    too, for a test that gives a sheet other bytes; no caller in ``src/`` writes one (a put-back is ``restore``). Any other file name raises
    ``WriteLayerError("unsupported_file")`` and a missing ``verify`` ``TypeError``, both before
    any file exists; its callers are frozen in tests/test_ratchets.py (``SAVE_BYTES_CALLERS``).
    A file that exists keeps its mode, and one the process cannot write raises ``ReadOnlyFileError``
    (a ``PermissionError``) before any write (issue 530). On any failure ``path`` is untouched and the temporary file is removed."""
    path = Path(path)
    check_writable(path)
    if path.name not in _BYTE_EXACT_FILES and path.suffix not in (_RULES_SUFFIX, _RESTORE_SUFFIX):
        raise WriteLayerError(
            "unsupported_file",
            f"save_bytes writes only {' and '.join(_BYTE_EXACT_FILES)}, a {_RULES_SUFFIX} rules file and the restore of a "
            f"{_RESTORE_SUFFIX} sheet's original bytes, not "
            f"{path.name}; a KiCad design file goes through save",
            file=str(path),
        )
    if not callable(verify):
        raise TypeError(f"save_bytes needs a verify function (its only check), got {verify!r}")
    _check_replaceable(path)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:12]}.tmp")
    try:
        reserve_temp(temp, path)
        with open(temp, "wb") as fh:
            fh.write(data)
            to_disk(fh)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return _commit(temp, path, lambda: None, verify)


# --------------------------------------------------------------------------- what a call writes over (issue 866)

# Beside the files, and left out of revision copies and gate digests like every ``*-backups`` folder. A copy is named
# ``<name>.kept``: under its own ending every scan of a project for sheets or libraries would take it for one.
COPIES_DIR = "boardproof-backups"
COPY_SUFFIX = ".kept"


def keep_copies(paths: Iterable[str | Path]) -> tuple[dict[Path, bytes | None], dict[Path, Path]]:
    """Before the first write of a call: read every file of ``paths`` it is about to write over (so ``read_guard`` judges
    it from here) and copy it into a new folder of ``COPIES_DIR`` beside it. Returns the bytes read (None: there is no
    file) and, for each file that was there, its copy. When a copy cannot be made the copies made so far are removed and
    ``WriteLayerError("backup_failed")`` is raised: the caller has written nothing yet."""
    originals: dict[Path, bytes | None] = {}
    copies: dict[Path, Path] = {}
    token = uuid.uuid4().hex[:12]
    path = Path()
    try:
        for path in map(Path, paths):
            if not os.path.isfile(path):
                originals[path] = None
                continue
            data = originals[path] = path.read_bytes()
            folder = path.parent / COPIES_DIR / token
            folder.mkdir(parents=True, exist_ok=True)
            copy = copies[path] = folder / (path.name + COPY_SUFFIX)
            reserve_temp(copy, path)  # no more open than the file itself
            with open(copy, "wb") as fh:
                fh.write(data)
                to_disk(fh)
            same_bytes(copy, data)
    except (OSError, WriteLayerError) as exc:
        drop_copies(copies)
        raise WriteLayerError("backup_failed", f"the copy of {path.name} that is kept before it is written over could not be "
                              f"made ({exc}), so nothing was written", file=str(path)) from exc
    return originals, copies


def drop_copies(copies: dict[Path, Path]) -> None:
    """Remove copies of ``keep_copies`` that nothing needs: the files hold what was there. A folder that is not empty stays."""
    for copy in copies.values():
        with suppress(OSError):
            copy.unlink(missing_ok=True)
        for folder in (copy.parent, copy.parent.parent):
            with suppress(OSError):
                folder.rmdir()


def replaced_note(copies: dict[Path, Path]) -> dict[str, Any]:
    """The answer key for files that a call wrote over: their names and where each old content is."""
    return {"files": [p.name for p in copies], "old_content": {p.name: str(c) for p, c in copies.items()},
            "note": "these files existed and were written over; old_content holds each as it was (drop the ending .kept "
                    "to use one). The copies stay until you delete them"}


@_save_entry
def put_in_place(path: str | Path, write: Callable[[Path], Any], *, expect: bytes | None) -> None:
    """For a file that a generator or another program makes: ``write(temporary sibling of path)``, then move it onto
    ``path``, only if ``path`` still holds ``expect`` (None: still is not there). Else ``FileChangedError``."""
    path = Path(path)
    check_writable(path)
    _check_replaceable(path)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:12]}.tmp")
    try:
        reserve_temp(temp, path)
        write(temp)
        with open(temp, "ab") as fh:
            to_disk(fh)

        def unchanged(_temp: Path) -> None:
            if (path.read_bytes() if os.path.lexists(path) else None) != expect:
                raise FileChangedError(path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    _commit(temp, path, lambda: None, unchanged)


@_save_entry
def restore(data: bytes | None, path: str | Path) -> None:
    """Give ``path`` back what the running call found there: ``data``, byte for byte, or nothing (None: the call made the
    file, so it is removed). Refused as any write when the file is linked, locked, read-only or was changed by another
    writer since the call wrote it. Only ``sheet_authoring.put_back`` calls this (tests/test_lost_work.py): ``data`` is
    what the same call read, never new or hand-made text (hard rule 1)."""
    path = Path(path)
    check_writable(path)
    _check_replaceable(path)
    if data is None:
        check_unchanged(path)
        path.unlink(missing_ok=True)
        return
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:12]}.tmp")
    try:
        reserve_temp(temp, path)
        with open(temp, "wb") as fh:
            fh.write(data)
            to_disk(fh)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    _commit(temp, path, lambda: None, lambda t: same_bytes(t, data), put_back=True)


@_save_entry
def save_pcb(board: Any, path: str | Path, *, verify: Callable[[Path], None] | None = None) -> Path:
    """Save a ``kicad_tools`` ``PCB`` (its ``_sexp`` tree, the one ``PCB.save`` writes) or a
    ``kicad_pcb`` root through ``save``. Replaces ``board.save(path)``."""
    root = board if isinstance(board, SExp) else getattr(board, "_sexp", None)
    if not isinstance(root, SExp) or root.name != "kicad_pcb":
        raise WriteLayerError("unsupported_file", f"save_pcb takes a kicad_tools PCB or a kicad_pcb root, not {board!r}")
    return save(root, path, verify=verify)


# Windows refuses to rename a directory while any process holds a file inside it open. A
# scanner or indexer briefly opening a file the tool has just written makes the rename of a
# freshly verified revision fail with WinError 5 or 32 for a fraction of a second (measured
# 0.26-0.39 s in build ticket 42; frequent under kicad_tools 0.23.0's faster load path).
COMMIT_RETRY_BUDGET_S = 3.0
_SHARING_DENIED = (5, 32)  # ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION


@_save_entry
def commit_directory(temp_dir: str | Path, target: str | Path) -> Path:
    """Move a verified temporary revision directory onto ``target`` (which must not exist).
    On Windows a transient sharing denial is retried with backoff for up to
    ``COMMIT_RETRY_BUDGET_S``; any other error, or a denial that outlasts the budget, is
    raised and ``temp_dir`` stays where it was for the caller to remove."""
    temp_dir, target = Path(temp_dir), Path(target)
    check_writable(target)
    with outside_changes.moving(temp_dir, target):
        _retry_sharing_denial(lambda: os.rename(temp_dir, target))
    return target


def _retry_sharing_denial(move: Callable[[], Any]) -> None:
    """Call ``move()`` (one ``os.replace`` or ``os.rename``) until it succeeds. On Windows a
    ``PermissionError`` with WinError 5 or 32 (``_SHARING_DENIED``) is retried after 0.02 s,
    doubling to at most 0.5 s, while the next attempt still starts within
    ``COMMIT_RETRY_BUDGET_S`` of the first; the denial that outlasts it is raised unchanged.
    Any other error, and any error off Windows, is raised at once. The one retry schedule of
    the layer: ``_commit`` (every file save) and ``commit_directory`` both use it (build
    tickets 42, 78)."""
    deadline = time.monotonic() + COMMIT_RETRY_BUDGET_S
    delay = 0.02
    while True:
        try:
            move()
            return
        except PermissionError as exc:
            if os.name != "nt" or getattr(exc, "winerror", None) not in _SHARING_DENIED:
                raise
            if time.monotonic() + delay > deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.5)
