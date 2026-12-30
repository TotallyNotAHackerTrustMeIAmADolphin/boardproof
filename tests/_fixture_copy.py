"""The one way a test copies a fixture folder (issue 238).

A parallel worker, or kicad-cli run in place by another tool, can leave a KiCad lock (``~*.lck``)
in a shared fixture; a copy that carries it fails with ``file_open_in_kicad``. Every test copies
through ``copy_fixture``; ``tests/test_ratchets.py`` fails on a direct ``shutil.copytree``.

The files of one folder are copied with ``copy_files``, never with a loop of your own over the folder: such a loop in
``_write_board_dir`` took the lock along and turned full run 18 red (issue 817). No test finds a new loop of that kind.
"""

from __future__ import annotations

import shutil
import time
from fnmatch import fnmatch
from pathlib import Path

from tests import _test_times

LOCKS = shutil.ignore_patterns("~*.lck")


def copy_fixture(src, dest, **kwargs):
    """``shutil.copytree`` that leaves KiCad lock files behind."""
    kwargs.setdefault("ignore", LOCKS)
    return shutil.copytree(src, dest, **kwargs)


def copy_files(src, dest, pattern: str = "*", copy_function=shutil.copy2):
    """The way to copy the files of one folder: ``copy_fixture`` of the files of ``src`` that match ``pattern``, without
    sub-folders and locks, into ``dest``, which may exist. Like ``copytree``, it also gives ``dest`` the mode and times of
    ``src``."""

    def left(folder, names):
        return LOCKS(folder, names) | {n for n in names if not fnmatch(n, pattern) or (Path(folder) / n).is_dir()}

    return copy_fixture(src, dest, ignore=left, copy_function=copy_function, dirs_exist_ok=True)


_BUILT: dict[str, tuple[Path, dict[str, bytes]]] = {}  # key -> the root sheet of the kept project and its files as built


def _file_bytes(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def _check_kept(key: str) -> None:
    """An error when the kept project changed since its build; it is dropped, so that the next request builds it again."""
    if key in _BUILT and _file_bytes(_BUILT[key][0].parent) != _BUILT[key][1]:
        del _BUILT[key]
        raise AssertionError(f"the kept project {key!r} changed after it was built")


def built_once(key: str, build, request, dest: Path) -> Path:
    """A copy in the new folder ``dest`` of the project ``build(folder)`` makes (it returns the root sheet's path); returns
    the copy's root sheet. Built at the first request in this process, because each tool call of a build runs kicad-cli
    several times (issue 675: 13 s of a case of 14 s). Every copy has the same uuids. ``key`` names one build: two builds
    under one key would hand out the wrong project. Tests get copies only; the kept project is compared with its build
    before each copy and when ``request`` (the fixture's) is torn down, so a test that took a copy and changed the kept
    project fails itself."""
    start = time.perf_counter() if key not in _BUILT else None
    if key not in _BUILT:
        made = Path(build(request.getfixturevalue("tmp_path_factory").mktemp("built-once")))
        _BUILT[key] = made, _file_bytes(made.parent)
    _test_times.book(f"built_once:{key}", None if start is None else time.perf_counter() - start)
    _check_kept(key)
    request.addfinalizer(lambda: _check_kept(key))
    kept = _BUILT[key][0]
    copy_fixture(kept.parent, dest)
    return Path(dest) / kept.name
