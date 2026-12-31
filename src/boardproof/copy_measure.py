"""What a ``shutil.copytree`` of a project folder will really read (issue 906). ``copytree`` follows every link, also a
folder link, so the size of the folder's own files says nothing about the size of the copy."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterable
from pathlib import Path

_MAX_ENTRIES = 200_000  # files and folders of one copy; also ends links that multiply each other
_NAMED = 10

Ignore = Callable[[str, list[str]], Iterable[str]]


class CopyRefused(OSError, ValueError):
    """The folder is not copied. An ``OSError`` as ``copytree``'s own failures are and a ``ValueError`` as the size limit
    always was, so that the callers that handle either report it."""


def _within(path: str, root: str) -> bool:
    path, root = os.path.normcase(path), os.path.normcase(root)
    return path == root or path.startswith(os.path.join(root, ""))


def without_outside_folders(source: str | os.PathLike[str], ignore: Ignore) -> Ignore:
    """``ignore``, also leaving out every folder link that leads out of ``source``, so that nothing behind it is read.
    For a copy whose tool says by name that it does not look into linked folders; a copy of anything else refuses."""
    root = os.path.realpath(os.fspath(Path(source)))

    def leave(directory: str, names: list[str]) -> list[str]:
        skipped = set(ignore(directory, names))
        paths = {name: os.path.join(directory, name) for name in names}
        return sorted(skipped | {n for n, p in paths.items() if os.path.isdir(p) and not _within(os.path.realpath(p), root)})

    return leave


def measure(source: str | os.PathLike[str], ignore: Ignore | None = None, max_bytes: int | None = None, *, confined: bool = True,
            purpose: str = "", named: str | None = None) -> int:
    """The bytes ``copytree(source, ..., ignore=ignore)`` reads. Raises ``CopyRefused``, naming the entries, for a special
    file (device, FIFO, socket), a link that leads nowhere or to a folder above itself, and, when ``confined``, a link
    that leaves ``source``; also when the copy would exceed ``max_bytes`` or ``_MAX_ENTRIES`` files and folders. ``purpose``
    ends the reason of a copy that is too large. ``named`` is the one file of ``source`` the caller asked for by name (the
    board): it may itself be a link to a ``.kicad_pcb`` file elsewhere, as a linked board is judged; it is counted like any other."""
    top = os.fspath(Path(source))
    root = os.path.realpath(top)
    total = entries = 0
    refused: list[str] = []
    stack = [(top, frozenset({os.path.normcase(root)}))]
    while stack:
        folder, above = stack.pop()
        names = sorted(os.listdir(folder))
        skipped = set(ignore(folder, names)) if ignore else set()
        for name in names:
            if name in skipped:
                continue
            entries += 1
            if entries > _MAX_ENTRIES:
                raise CopyRefused(f"project directory {top} is too large to copy (more than {_MAX_ENTRIES} files and folders)")
            path = os.path.join(folder, name)
            real = os.path.realpath(path)
            shown = Path(path).relative_to(top).as_posix()
            # A linked board is judged where it leads. Only to a board: a file such as one of /proc reports 0 bytes and
            # is read without end, so a size cannot be taken for any target.
            linked_board = folder == top and name == named and real.lower().endswith(".kicad_pcb")
            if confined and not _within(real, root) and not linked_board:
                refused.append(f"{shown} is a link that leaves the project folder")
                continue
            try:
                info = os.stat(path)
            except OSError:
                refused.append(f"{shown} is a link that leads to no file, or cannot be read")
                continue
            if stat.S_ISDIR(info.st_mode):
                if os.path.normcase(real) in above:
                    refused.append(f"{shown} is a link to a folder that holds it")
                    continue
                stack.append((path, above | {os.path.normcase(real)}))
            elif stat.S_ISREG(info.st_mode):
                total += info.st_size
                if max_bytes is not None and total > max_bytes:
                    raise CopyRefused(f"project directory {top} is too large to copy{purpose}")
            else:
                refused.append(f"{shown} is a device, a pipe or a socket, not a file")
    if refused:
        more = f"; and {len(refused) - _NAMED} more" if len(refused) > _NAMED else ""
        raise CopyRefused(f"project directory {top} is not copied: {'; '.join(refused[:_NAMED])}{more}")
    return total
