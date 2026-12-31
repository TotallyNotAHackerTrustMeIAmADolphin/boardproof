"""What a writing tool call read of each KiCad file, so that it never replaces a change it has not seen (issue 857).

Another server process, KiCad or git may write a file while a call works on it. The write layer
(``write_layer.check_unchanged``) therefore refuses to replace a KiCad file that this call opened for reading and
that no longer holds what it held when the call first read it, or when the call newly took its write lock (``locked``),
unless the call itself put the new bytes there.

Two rules hold for every move onto an existing KiCad file, changed or not (issue 880, ``unowned``): a call of a
read-only tool replaces only a file it created, and no call replaces a file it never read. "Never read" means: **the
tool's code never opened it**. Central code adds nothing to the record before or while the tool writes (``unrecorded``):
what the server's wrappers read before the tool runs or for the record of its writes, and every save entry point of the
write layer. The gate field hashes the project after the tool has returned, when nothing can be written any more. What a
tool's own code opens counts, also when it only copies or hashes the project, or asks the write layer to
(``keep_copies``, ``layout_normalisation``).

The reads are taken from Python's ``open`` audit event and not from the readers, so that every one counts: the
write layer's, ``kicad_tools``' own, a raw ``read_bytes``, a digest. Not judged by what changed is a file the call itself created (a scratch copy, which kicad-cli or a
router may change between two saves of the tool): there is nobody's work in it. ``guarding`` is entered around every tool call of the server (``install``), again by
``outside_changes.tool_call`` and by ``write_layer.guarded`` for a script; outside one nothing is recorded and nothing
refused. The record follows the context, so a write in a worker thread that was started without it, or by a child
process, is not judged.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import inspect
import os
import sys
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from typing import Any

_SUFFIXES = (".kicad_sch", ".kicad_pcb", ".kicad_sym", ".kicad_mod", ".kicad_pro", ".kicad_dru")
_NAMES = ("fp-lib-table", "sym-lib-table")

_OWN = "created by this call"
# real path -> sha256 of what this call read or wrote there (None: it could not be read), or _OWN
_record: ContextVar[dict[str, str | None] | None] = ContextVar("boardproof_read_guard", default=None)
_read_only: ContextVar[bool] = ContextVar("boardproof_read_guard_read_only", default=False)
_central: ContextVar[bool] = ContextVar("boardproof_read_guard_central", default=False)  # set: a read adds nothing


def _key(path: str | os.PathLike) -> str:
    return os.path.normcase(os.path.realpath(path))


@contextlib.contextmanager
def unrecorded() -> Iterator[None]:
    """Central code, not the tool's: a file opened here for reading adds nothing to the record; the two rules and the
    changed-meanwhile check go on. For the guard's own digests, what the server reads before a tool runs or for the record
    of its writes, and the save entry points of the write layer. Counted, these reads would let a tool replace a file it never read."""
    token = _central.set(True)
    try:
        yield
    finally:
        _central.reset(token)


def _digest(path: str) -> str | None:
    digest = hashlib.sha256()
    try:
        with unrecorded(), open(path, "rb") as fh:
            while chunk := fh.read(1 << 20):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _judged(path: str | os.PathLike) -> bool:
    return str(path).lower().endswith(_SUFFIXES) or os.path.basename(path).lower() in _NAMES


def _on_audit(event: str, args: tuple) -> None:
    if event != "open" or (record := _record.get()) is None:
        return
    path, mode, flags = args
    if not isinstance(path, (str, os.PathLike)):
        return
    if not _judged(path):
        return
    reading = "r" in mode and "+" not in mode if isinstance(mode, str) else flags & (os.O_WRONLY | os.O_RDWR) == 0
    if not os.path.lexists(path):
        if not reading:
            record[_key(path)] = _OWN
    elif reading and not _central.get() and os.path.isfile(path) and (key := _key(path)) not in record:
        record[key] = _digest(key)


sys.addaudithook(_on_audit)  # cannot be removed; it does nothing outside a guarded call


@contextlib.contextmanager
def guarding(read_only: bool = False) -> Iterator[None]:
    """One tool call. Inside another the outer one is kept: its reads are older, and so is what it says of itself."""
    if _record.get() is not None:
        yield
        return
    token = _record.set({})
    flag = _read_only.set(read_only)
    try:
        yield
    finally:
        _read_only.reset(flag)
        _record.reset(token)


def unowned(path: str | os.PathLike) -> str | None:
    """Why the running call must not replace what is at ``path``, whether or not it changed: ``None`` (it may),
    ``"read_only_call"`` or ``"never_read"``."""
    record = _record.get()
    if record is None or not _judged(path) or not os.path.lexists(path):
        return None
    key = _key(path)
    if record.get(key) == _OWN:
        return None
    if _read_only.get():
        return "read_only_call"
    return None if key in record else "never_read"


def install(mcp: Any) -> None:
    """Run every tool call of ``mcp`` inside ``guarding``. Call before any tool is registered and before the other
    wrappers, so that this one is the outermost and no tool gets round it."""
    original = mcp.add_tool

    def add_tool(fn: Callable, *args: Any, **kwargs: Any) -> Any:
        annotations = kwargs.get("annotations")
        hint = annotations.get("readOnlyHint") if isinstance(annotations, dict) else getattr(annotations, "readOnlyHint", None)
        return original(_in_guard(fn, bool(hint)), *args, **kwargs)

    mcp.add_tool = add_tool


def _in_guard(fn: Callable, read_only: bool) -> Callable:
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            with guarding(read_only):
                return await fn(*args, **kwargs)

    else:

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with guarding(read_only):
                return fn(*args, **kwargs)

    return wrapper


def changed(path: str | os.PathLike) -> bool:
    """Whether ``path`` is there and does not hold what this call read (or itself wrote) there. A file that cannot be
    read now counts as changed; one that is gone does not (nothing of it can be lost)."""
    record = _record.get()
    if record is None or not os.path.isfile(path) or (key := _key(path)) not in record:
        return False
    if record[key] == _OWN:
        return False
    now = _digest(key)
    return now is None or now != record[key]


def locked(path: str | os.PathLike) -> None:
    """This call has just taken the write lock of ``path``. Another call of this server may have written it since this
    one first looked (to learn what to lock): from here on the file is judged by what it holds now. That is safe because
    every tool that takes a lock reads under it what it writes from (all ``path_lock`` callers checked, issue 857); a
    new one must do the same."""
    if (record := _record.get()) is not None and record.get(key := _key(path), _OWN) != _OWN:
        record[key] = _digest(key)


def creating(path: str | os.PathLike) -> None:
    """Right before a move onto ``path``: when nothing is there, the file is the call's own."""
    if (record := _record.get()) is not None and not os.path.lexists(path):
        record[_key(path)] = _OWN


def wrote(path: str | os.PathLike, digest: str | None) -> None:
    """This call put the content with ``digest`` at ``path``."""
    if (record := _record.get()) is not None and digest is not None and record.get(key := _key(path)) != _OWN:
        record[key] = digest
