"""Test-side, in-process memo of ``kicad_cli.run_erc`` (part of issue 650).

Many schematic tests copy the same pristine fixture into a fresh ``tmp_path`` and run the write
guard's before-ERC on byte-identical inputs (mirroring ``tests/_netlist_memo.py``).

Key: ``kicad-cli`` path and version, ``severity_all``, every ``KICAD*`` environment variable,
the root schematic filename, and the sha256 of every file under the root schematic's directory
(rejecting any ``Sheetfile`` reference that escapes ``root_dir``). Returns a deep copy on a hit
so callers can never mutate cached reports.

Fail-safe: anything unusual falls through to the real ``kicad_cli.run_erc`` (missing file,
escaping sheet reference, huge directory, rebound global of ``kicad_cli`` or ``kicad_lock``,
patched ``subprocess.run``, ``BOARDPROOF_NO_ERC_MEMO=1``, or the ``no_erc_memo`` marker).
Exceptions are never cached.
"""

from __future__ import annotations

import copy
import hashlib
import os
import re
import subprocess
from pathlib import Path

from boardproof import kicad_cli, kicad_lock, reduced_tables

ENV_OFF = "BOARDPROOF_NO_ERC_MEMO"
MARKER = "no_erc_memo"
_MAX_FILES = 2000
_SHEETFILE = re.compile(rb'\(property\s+"Sheet ?[Ff]ile"\s+"([^"]*)"')
_CONFIG_ENV_KEYS = frozenset({"XDG_CONFIG_HOME", "HOME", "APPDATA"})

_REAL_RUN_ERC = kicad_cli.run_erc
_REAL_SUBPROCESS_RUN = subprocess.run
_WATCHED = (kicad_cli, kicad_lock, reduced_tables)
_SNAPSHOT = {
    (m.__name__, k): v
    for m in _WATCHED
    for k, v in vars(m).items()
    if (m, k) not in ((kicad_cli, "run_erc"), (kicad_cli, "export_netlist"))
}

_cache: dict[str, dict] = {}
_versions: dict[str, str] = {}
stats = {"hits": 0, "misses": 0, "bypassed": 0}
disabled_for_test = False


def clear() -> None:
    _cache.clear()
    _versions.clear()
    for k in stats:
        stats[k] = 0


def _version(cli: str) -> str:
    if cli not in _versions:
        proc = _REAL_SUBPROCESS_RUN([cli, "--version"], capture_output=True, text=True, timeout=120, check=False)
        _versions[cli] = f"{proc.returncode}:{proc.stdout.strip()}"
    return _versions[cli]


def _seams_untouched() -> bool:
    if subprocess.run is not _REAL_SUBPROCESS_RUN:
        return False
    current = {m.__name__: vars(m) for m in _WATCHED}
    return all(current[mod].get(name, _SNAPSHOT) is value for (mod, name), value in _SNAPSHOT.items())


def key_for(sch_path: str | Path, *, severity_all: bool = True) -> str | None:
    """Return the memo key, or ``None`` when the input cannot be proven self-contained."""
    try:
        return _key(sch_path, severity_all=severity_all)
    except Exception:  # noqa: BLE001 - anything odd: the real call decides
        return None


def _key(sch_path: str | Path, *, severity_all: bool = True) -> str | None:
    if os.environ.get(ENV_OFF) == "1" or disabled_for_test or not _seams_untouched():
        return None
    sch = Path(os.path.abspath(sch_path))
    root_dir = sch.parent
    if not sch.is_file():
        return None
    entries = sorted(root_dir.rglob("*"))
    if any(p.is_symlink() and p.is_dir() for p in entries):
        return None
    files = [p for p in entries if p.is_file()]
    if len(files) > _MAX_FILES:
        return None
    h = hashlib.sha256()
    cli = os.path.normcase(os.path.realpath(kicad_cli.find_kicad_cli()))
    kicad_env = sorted(
        (k, v)
        for k, v in os.environ.items()
        if k.upper().startswith("KICAD") or k.upper() in _CONFIG_ENV_KEYS
    )
    for part in ("run_erc", str(bool(severity_all)), cli, _version(cli), sch.name, repr(kicad_env)):
        h.update(part.encode() + b"\0")
    for p in files:
        data = p.read_bytes()
        if p.suffix == ".kicad_sch":
            for ref in _SHEETFILE.findall(data):
                name = ref.decode("utf-8", "replace")
                if any(c in name for c in "\\$@"):
                    return None
                for base in (p.parent, root_dir):
                    if not (base / name).resolve().is_relative_to(root_dir.resolve()):
                        return None
        h.update(str(p.relative_to(root_dir)).encode() + b"\0" + hashlib.sha256(data).digest())
    return h.hexdigest()


def run_erc(sch_path: str | Path, *, severity_all: bool = True) -> dict:
    """Drop-in memoised wrapper around ``kicad_cli.run_erc``."""
    key = key_for(sch_path, severity_all=severity_all)
    if key is None:
        stats["bypassed"] += 1
        return _REAL_RUN_ERC(sch_path, severity_all=severity_all)
    cached = _cache.get(key)
    if cached is not None:
        stats["hits"] += 1
        return copy.deepcopy(cached)
    stats["misses"] += 1
    result = _REAL_RUN_ERC(sch_path, severity_all=severity_all)
    _cache[key] = copy.deepcopy(result)
    return result
