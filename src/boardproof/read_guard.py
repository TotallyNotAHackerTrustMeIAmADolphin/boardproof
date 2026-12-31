"""What a writing tool call read of each KiCad file, so that it never replaces a change it has not seen (issue 857).

Another server process, KiCad or git may write a file while a call works on it. The write layer
(``write_layer.check_unchanged``) therefore refuses to replace a KiCad file that this call opened for reading and
that no longer holds what it held when the call first read it, or when the call newly took its write lock (``locked``),
unless the call itself put the new bytes there.

The reads are taken from Python's ``open`` audit event and not from the readers, so that every one counts: the
write layer's, ``kicad_tools``' own, a raw ``read_bytes``, a digest. A file the call replaces without ever having
opened is not derived from it and is not judged. Nor is a file the call itself created (a scratch copy, which kicad-cli or a
router may change between two saves of the tool): there is nobody's work in it. ``guarding`` is entered by ``outside_changes.tool_call``, around
every call of a writing tool; outside one nothing is recorded and nothing refused.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sys
from collections.abc import Iterator
from contextvars import ContextVar

_SUFFIXES = (".kicad_sch", ".kicad_pcb", ".kicad_sym", ".kicad_mod", ".kicad_pro", ".kicad_dru")
_NAMES = ("fp-lib-table", "sym-lib-table")

_OWN = "created by this call"
# real path -> sha256 of what this call read or wrote there (None: it could not be read), or _OWN
_record: ContextVar[dict[str, str | None] | None] = ContextVar("boardproof_read_guard", default=None)


def _key(path: str | os.PathLike) -> str:
    return os.path.normcase(os.path.realpath(path))


def _digest(path: str) -> str | None:
    digest = hashlib.sha256()
    token = _record.set(None)  # this read of ours is not one of the call's
    try:
        with open(path, "rb") as fh:
            while chunk := fh.read(1 << 20):
                digest.update(chunk)
    except OSError:
        return None
    finally:
        _record.reset(token)
    return digest.hexdigest()


def _on_audit(event: str, args: tuple) -> None:
    if event != "open" or (record := _record.get()) is None:
        return
    path, mode, flags = args
    if not isinstance(path, (str, os.PathLike)):
        return
    if not (str(path).lower().endswith(_SUFFIXES) or os.path.basename(path) in _NAMES):
        return
    reading = "r" in mode and "+" not in mode if isinstance(mode, str) else flags & (os.O_WRONLY | os.O_RDWR) == 0
    if not os.path.lexists(path):
        if not reading:
            record[_key(path)] = _OWN
    elif reading and os.path.isfile(path) and (key := _key(path)) not in record:
        record[key] = _digest(key)


sys.addaudithook(_on_audit)  # cannot be removed; it does nothing outside a guarded call


@contextlib.contextmanager
def guarding() -> Iterator[None]:
    """One tool call. Inside another the outer one is kept: its reads are older."""
    if _record.get() is not None:
        yield
        return
    token = _record.set({})
    try:
        yield
    finally:
        _record.reset(token)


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
