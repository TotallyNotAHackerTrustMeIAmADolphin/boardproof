"""The record of what Boardproof wrote, and the notice for a KiCad file changed outside it since (issue 702).

For each KiCad file (``SUFFIXES``) that Boardproof puts in place, one small JSON file holds the file's path, the sha256
of the content written (``gate_state._hash_file``) and the time. ``verify_board`` and the writing tools compare a file
with its entry and name one that differs (``NOTE``). It is a notice only: no verdict, refusal or write depends on it.
No entry, or one that cannot be read, is "no record" and never "unchanged".

**Where:** the folder ``written`` in the user's data directory (``usage_log.data_dir``), one file per KiCad file, named
by the sha256 of its absolute path. Not in the project: its git status stays as it is, and no checkpoint copies the
record along. ``BOARDPROOF_WRITE_RECORD`` names another folder, or ``off`` turns the record off.

**Every write goes through here:** ``moving`` around the moves of ``write_layer`` (all saves, all restores, and
``commit_directory`` for a finished revision, with whatever kicad-cli or a router wrote into it), and ``running`` around
a writer that is not the write layer (``OUTSIDE_WRITERS`` in ``tests/test_write_guard.py`` lists them).

**Only a writing tool leaves entries.** The writes of a call are noted in ``_Call`` and stored by ``tool_call`` when the
call ends, for the files still in place. A read-only tool runs without ``tool_call`` (``gate_state.attach_gate_field``),
so the scratch copies it saves through the write layer leave nothing in the user's data directory; neither does a write
outside any tool call (a script). The old entry is removed all the same.

**The order protects against a false notice.** The old entry is removed BEFORE the file changes and the new one written
after it, so a crash or a full disk in between leaves "no record". A reader reads the entry again after hashing. An entry
is written only for the file found in place, and removed again if another one has taken its place meanwhile. Nothing here
raises: a failure of the record never reaches the write.

**Where a write of Boardproof can still read as a change from outside:** an old entry that could be neither removed nor
emptied, once a later process finds the folder writable again; a return to a folder of ``BOARDPROOF_WRITE_RECORD`` after
writes with another folder or ``off`` (every write drops the entry of the current and of the default folder, no other);
two calls that write one file at the same time, until the later one ends; a file reached under a second name that is no symbolic link
(a hard link, other upper and lower case on macOS, another mount), written under one name and compared under the other;
another machine or an older Boardproof.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from boardproof import read_guard, usage_log

ENV_VAR = "BOARDPROOF_WRITE_RECORD"
SUFFIXES = frozenset({".kicad_sch", ".kicad_pcb", ".kicad_sym", ".kicad_mod", ".kicad_pro", ".kicad_dru"})
KEY = "changed_outside"
NOTE = (
    "changed outside Boardproof since its last write. A notice only: it changes no verdict and refuses nothing. A normal "
    "save in KiCad looks the same, and so do a git checkout and a write by Boardproof on another machine."
)
MAX_LISTED = 20
_SWEEP_EVERY = 500  # entries written between two sweeps of entries whose file is gone

CHANGED, SAME, NO_RECORD = "changed", "same", "no_record"

_undelivered: dict[str, dict[str, str]] = {}  # found by a call that raised after overwriting the file: told by the next
_distrusted: set[str] = set()  # entries that could not be removed before a write: never compared again
_entries_written = 0


_Identity = tuple[int, int, int] | None  # inode, size, time: which file is in place


@dataclass
class _Call:
    """What one call of a writing tool saw: files found changed outside, files the call itself wrote, and the entry each
    of these gets when the call ends, with the file it is for."""

    changed: dict[str, dict[str, str]] = field(default_factory=dict)
    own: set[str] = field(default_factory=set)
    entries: dict[str, tuple[dict[str, str], _Identity]] = field(default_factory=dict)


_call: ContextVar[_Call | None] = ContextVar("boardproof_outside_changes", default=None)


# --------------------------------------------------------------------------- the entries


def default_dir() -> Path:
    return usage_log.data_dir() / "written"


def record_dir() -> Path | None:
    """The folder of the entries (not created here), or ``None`` when the record is off."""
    value = os.environ.get(ENV_VAR, "").strip()
    if value.lower() in usage_log.OFF_VALUES:
        return None
    return Path(value) if value else default_dir()


def is_kicad_file(path: str | Path) -> bool:
    return Path(path).suffix.lower() in SUFFIXES


def _key(path: str | Path) -> str:
    """The file itself: every link resolved, so that a link and the file behind it share one entry."""
    return os.path.normcase(os.path.realpath(path))


def _place(path: str | Path) -> str:
    """The key a file has once it is moved onto ``path``: a move replaces a link, not the file behind it."""
    path = Path(os.path.abspath(path))
    return os.path.normcase(os.path.join(os.path.realpath(path.parent), path.name))


def _entry_file(key: str, folder: Path | None = None) -> Path | None:
    folder = folder or record_dir()
    return None if folder is None else folder / f"{hashlib.sha256(key.encode('utf-8', 'surrogatepass')).hexdigest()}.json"


def _digest(path: str | Path) -> str | None:
    from boardproof import gate_state  # late: gate_state imports the gate, which imports the write layer

    with read_guard.unrecorded():  # a digest for the record is no read of the tool's (issue 880)
        return gate_state._hash_file(Path(path))


def _read(key: str) -> dict[str, str] | None:
    """The entry of ``key``, or ``None`` for none, a damaged one and one that is not trusted."""
    file = _entry_file(key)
    if file is None or key in _distrusted:
        return None
    try:
        entry = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(entry, dict) or entry.get("path") != key:
        return None
    if not all(isinstance(entry.get(name), str) and entry[name] for name in ("sha256", "at")):
        return None
    return entry if os.access(file.parent, os.W_OK) else None  # a folder that takes no update may hold an old entry


def _remove(key: str) -> None:
    """Remove the entry before the file changes, from the default folder too, also when the record is off: a switch back
    must not find an old one. An entry that cannot go is emptied, else never trusted again."""
    for folder in {record_dir(), default_dir()} - {None}:
        file = _entry_file(key, folder)
        try:
            file.unlink(missing_ok=True)
        except OSError:
            try:
                os.truncate(file, 0)
            except OSError:
                _distrusted.add(key)


def _write(key: str, entry: dict[str, str]) -> None:
    global _entries_written
    file = _entry_file(key)
    if file is None:
        return
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(entry), encoding="utf-8")  # a torn entry does not parse: "no record"
    _distrusted.discard(key)
    _entries_written += 1
    if _entries_written % _SWEEP_EVERY == 1:
        _sweep(file.parent)


def _sweep(folder: Path) -> None:
    """Drop the entries whose file is gone (deleted, moved or renamed since)."""
    for file in folder.glob("*.json"):
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            if not os.path.lexists(json.loads(file.read_text(encoding="utf-8"))["path"]):
                file.unlink()


# --------------------------------------------------------------------------- comparing


def compare(path: str | Path) -> tuple[str, str | None]:
    """``(CHANGED, time of the last write)``, ``(SAME, time)`` or ``(NO_RECORD, None)``. Never raises."""
    try:
        key = _key(path)
        entry = _read(key)
        if entry is None:
            return NO_RECORD, None
        digest = _digest(key)  # the file the entry belongs to: a save may replace a link meanwhile
        if digest is None or _read(key) != entry:  # unreadable, or written by another call while it was hashed
            return NO_RECORD, None
        return (SAME if digest == entry["sha256"] else CHANGED), entry["at"]
    except Exception:  # noqa: BLE001 - a notice, never a failure of the caller
        return NO_RECORD, None


def _look(path: str | Path) -> None:
    """Note ``path`` for the running tool call when it was changed outside. A file the call itself wrote is not looked
    at again: kicad-cli and the routers change a tool's scratch copy between two saves of it."""
    call = _call.get()
    if call is None or not is_kicad_file(path):
        return
    key = _key(path)
    if key in call.own or key in call.changed:
        return
    state, at = compare(path)
    if state == CHANGED:
        call.changed[key] = {"file": str(path), "last_write": str(at)}


def _notice(rows: list[dict[str, str]]) -> dict[str, Any]:
    return {"count": len(rows), "files": rows[:MAX_LISTED], "note": NOTE}


@contextlib.contextmanager
def tool_call(named: Callable[[], Iterable[str | Path]]) -> Iterator[Callable[[], dict[str, Any] | None]]:
    """Around one call of a writing tool: compares the files ``named()`` gives before the call, and every file the call
    overwrites, and stores the entries of the files it wrote when it ends. Yields a function that gives the notice, or ``None`` when no file was found changed (which does not say
    that the files are unchanged). When that function was not called (the tool raised, or its result takes no notice),
    what was found in a file the call overwrote goes to the next call, because the new entry hides it from then on."""
    call = _Call()
    inherited: set[str] = set()
    told = False

    def notice() -> dict[str, Any] | None:
        nonlocal told
        told = True
        return _notice(list(call.changed.values())) if call.changed else None

    while _undelivered:
        with contextlib.suppress(KeyError):
            key, row = _undelivered.popitem()
            call.changed[key] = row
            inherited.add(key)
    token = _call.set(call)
    try:
        with read_guard.guarding():  # apart from the notice: what the call read, which the write layer refuses by (issue 857)
            with contextlib.suppress(Exception):
                for path in named():
                    _look(path)
            yield notice
    finally:
        if not told:
            _undelivered.update({key: row for key, row in call.changed.items() if key in call.own | inherited})
        _store(call)
        _call.reset(token)


def with_rules(paths: Iterable[str]) -> list[Path]:
    """The KiCad files among ``paths``, a board or sheet with the project and rules file of its name."""
    found: list[Path] = []
    for path in map(Path, paths):
        if is_kicad_file(path):
            found.append(path)
            if path.suffix.lower() in (".kicad_pcb", ".kicad_sch"):
                found += [path.with_suffix(".kicad_pro"), path.with_suffix(".kicad_dru")]
    return list(dict.fromkeys(found))


def project_report(pcb_path: str | Path) -> dict[str, Any]:
    """For ``verify_board``: the notice over the board and every KiCad file the gate field hashes for it, with the number
    of files equal to their last write and the files without a record."""
    try:
        from boardproof import gate_state

        pcb = Path(pcb_path)
        scan = gate_state._scan(pcb.parent)
        rows: list[dict[str, str]] = []
        none: list[str] = []
        same = 0
        for name, path in [(pcb.name, pcb), *((name, path) for name, path, _ in scan.inputs if is_kicad_file(path))]:
            state, at = compare(path)
            if state == CHANGED:
                rows.append({"file": name, "last_write": str(at)})
            elif state == SAME:
                same += 1
            else:
                none.append(name)
        report = {**_notice(rows), "same_as_last_write": same, "no_record": {"count": len(none), "files": none[:MAX_LISTED]}}
        if not rows:
            report["note"] = "A file under no_record was never compared: Boardproof has no readable record of writing it."
        if scan.error is not None:
            report["not_compared"] = f"not every file of the project was looked at: {scan.error}"
        return report
    except Exception as exc:  # noqa: BLE001 - a notice, never a failure of the gate
        return {"count": None, "files": [], "note": f"no record could be read ({type(exc).__name__}); nothing was compared"}


# --------------------------------------------------------------------------- recording


def _kicad_files(path: Path) -> list[Path]:
    """``path`` itself, or every KiCad file below it when it is a folder."""
    if path.is_dir():
        return [p for p in sorted(path.rglob("*")) if is_kicad_file(p) and p.is_file()]
    return [path] if is_kicad_file(path) else []


def _begin(path: Path, key: str) -> None:
    """Right before ``path`` changes: look at it, then remove the entry ``key``. The call keeps it for the case that the
    file stays as it is."""
    _look(path)
    entry, identity = _read(key), _identity(path)
    if (call := _call.get()) is not None:
        call.own.add(key)
        if entry is not None:
            call.entries[key] = (entry, identity)
    _remove(key)


def _note(key: str, digest: str | None, identity: _Identity) -> None:
    """The running call wrote the file that has ``identity``."""
    if digest is not None and (call := _call.get()) is not None:
        call.entries[key] = ({"path": key, "sha256": digest, "at": _now()}, identity)


def _store(call: _Call) -> None:
    """Write the entries of a call that ends. A file that is gone (a scratch copy), or in whose place there is another by
    now, gets none, and an entry another process wrote meanwhile stays."""
    for key, (entry, identity) in list(call.entries.items()):  # a copy: a thread of the call may still add one
        with contextlib.suppress(Exception):
            if identity is not None and _identity(key) == identity:
                _write(key, entry)
                if _identity(key) != identity:
                    _remove(key)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _identity(path: str | Path) -> _Identity:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns


@contextlib.contextmanager
def moving(source: str | Path, target: str | Path) -> Iterator[None]:
    """Around the one move of ``source`` (a finished file or folder) onto ``target``: notes what is moved. An error passes
    through; whether the move was made is read from the file in place, because an interrupt can follow a move that
    succeeded."""
    pending: list[tuple[Path, str, str | None, _Identity]] = []
    with contextlib.suppress(Exception):
        source, target = Path(source), Path(target)
        pairs = [(p, target / p.relative_to(source)) for p in _kicad_files(source)] if source.is_dir() else [(source, target)]
        for new, path in pairs:
            if is_kicad_file(path):
                key = _place(path)
                read_guard.creating(path)
                _begin(path, key)
                pending.append((path, key, _digest(new), _identity(new)))
    try:
        yield
    finally:
        for path, key, digest, identity in pending:
            with contextlib.suppress(Exception):
                if identity is not None and _identity(path) == identity:
                    read_guard.wrote(path, digest)
                    _note(key, digest, identity)


@contextlib.contextmanager
def running(*paths: str | Path) -> Iterator[None]:
    """Around a writer that changes ``paths`` (files, or folders with everything in them) itself: another program, or a
    library that writes in place. Every file it wrote or made is noted, also when it failed half way and when it wrote
    the bytes that were there (its time or inode tells); a file it left alone keeps its entry."""
    before: dict[str, tuple[str | None, _Identity]] = {}
    roots = [Path(p) for p in paths]
    with contextlib.suppress(Exception):
        for path in (file for root in roots for file in _kicad_files(root)):
            if (key := _key(path)) not in before:
                before[key] = (_digest(path), _identity(path))
                _begin(path, key)
    try:
        yield
    finally:
        with contextlib.suppress(Exception):
            now_there = {_key(file) for root in roots for file in _kicad_files(root)}
            for key in before.keys() | now_there:  # a file behind a link that the writer replaced is in ``before`` only
                with contextlib.suppress(Exception):
                    identity, digest = _identity(key), _digest(key)
                    if (digest, identity) != before.get(key, (None, None)):
                        read_guard.wrote(key, digest)
                        _note(key, digest, identity)
