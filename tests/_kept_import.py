"""The first import of the rung-1 project, which many cases start from, is run once per process and copied for each case (issue 678).

``copy_of(key, dest, build)``: ``build(folder)`` writes the folder; the first call for ``key`` runs it, every call copies the
result to ``dest``. The cases of ``test_dangling_copper``, ``test_track_edit``, ``test_import_stale_nets`` and others start from
the imported rung-1 board, and each of them ran the whole import again (four ``pcb drc``, three to five ``pcb upgrade``).

A test that has replaced something the build runs through gets a real build of its own: when a global of one of the modules in
``_WATCHED`` or ``subprocess.run`` is not the object it was when this file was imported, nothing is taken from the store and
nothing is put into it. Not seen: a change inside an object (a dict entry), and a module that is not in the list. The key also
holds the ``kicad-cli`` path and version and the KICAD* environment; the arguments of a build are the caller's to put into ``key``.
A case only gets a copy; ``check_handed_out`` (a fixture of ``conftest.py``) fails the case that changed the kept folder anyway.
The tests of the import itself start from a kept first import too; the import they test runs for real.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from boardproof import checkpoint, kicad_cli, schematic_import, write_layer
from tests import _erc_memo, _netlist_memo, _test_times
from tests._fixture_copy import copy_fixture

_WATCHED = (schematic_import, kicad_cli, write_layer, checkpoint)
# conftest.py wraps these three for the session: the real function and that wrapper are both unpatched, anything else is not
_MEMOISED = {
    (kicad_cli.__name__, "export_netlist"): (_netlist_memo._REAL_EXPORT, _netlist_memo.export_netlist),
    (kicad_cli.__name__, "run_erc"): (_erc_memo._REAL_RUN_ERC, _erc_memo.run_erc),
    (schematic_import.__name__, "_kicad_cli_export"): (_netlist_memo._REAL_SI_EXPORT, _netlist_memo.si_export),
}


def _globals() -> dict[tuple[str, str], object]:
    found = {(m.__name__, k): v for m in _WATCHED for k, v in vars(m).items()}
    for name, unpatched in _MEMOISED.items():
        if any(found[name] is f for f in unpatched):
            found[name] = unpatched[0]
    return found | {("subprocess", "run"): subprocess.run}


_ORIGINAL = _globals()
_store: dict[tuple, tuple[Path, str]] = {}  # the folder and its digest
_handed_out: set[tuple] = set()  # keys copied since the last check
_versions: dict[str, str] = {}
_root: tempfile.TemporaryDirectory | None = None  # removed when the process ends


def _patched() -> bool:
    now = _globals()
    return now.keys() != _ORIGINAL.keys() or any(now[k] is not v for k, v in _ORIGINAL.items())


def digest(folder: Path) -> str:
    """Name and bytes of every file of ``folder``, for a key that follows what a test changed in it."""
    total = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        total.update(f"{path.relative_to(folder).as_posix()}\0{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode())
    return total.hexdigest()


def _kicad_cli() -> tuple[str, str]:
    exe = str(kicad_cli.find_kicad_cli())
    if exe not in _versions:
        _versions[exe] = subprocess.run([exe, "version"], capture_output=True, text=True, timeout=60, check=True).stdout.strip()
    return exe, _versions[exe]


def check_handed_out() -> None:
    """Fail when a folder this case got a copy of is no longer what was built; it is built again for the next case."""
    changed = [key for key in _handed_out if key in _store and digest(_store[key][0]) != _store[key][1]]
    _handed_out.clear()
    for key in changed:
        del _store[key]
    assert not changed, f"the case changed a folder kept for other cases, not its copy: {[key[0] for key in changed]}"


def copy_of(key: str, dest: Path, build: Callable[[Path], object]) -> None:
    global _root
    if _patched():
        build(dest)
        return
    full = (key, *_kicad_cli(), *sorted((k, v) for k, v in os.environ.items() if k.startswith("KICAD")))
    start = time.perf_counter() if full not in _store else None
    if full not in _store:
        _root = _root or tempfile.TemporaryDirectory(prefix="boardproof-kept-import-")
        folder = Path(tempfile.mkdtemp(dir=_root.name)) / "built"
        build(folder)  # a build that fails stores nothing
        _store[full] = folder, digest(folder)
    _test_times.book(f"copy_of:{key}", None if start is None else time.perf_counter() - start)
    _handed_out.add(full)
    copy_fixture(_store[full][0], dest)
