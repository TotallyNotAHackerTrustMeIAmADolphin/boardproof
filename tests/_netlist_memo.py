"""Test-side, in-process memo of the kicad-cli netlist export (issue 451, item 3).

Most netlist exports in the schematic tests repeat an input: the same pristine fixture is copied
into a fresh tmp_path and exported as the write guard's before-netlist
(docs/research-451-netlist-memo.md). This memo wraps the two export entry points,
``kicad_cli.export_netlist`` and ``schematic_import._kicad_cli_export``, and on a repeat writes
the cached output with the root's path rewritten to the new one: the header's ``(source ...)`` and the
cwd-relative ``Sheetfile`` of the root's components. The ``(date ...)`` line keeps the first export's
time; no reader in src/ or tests/ uses it (grep for "(date" and "date" in both, 2026-12-16: the only
netlist date reads are the sheets' own title_block dates, which come from the hashed sheet bytes).
Every KICAD* environment variable is part of the key (library tables, config home).

Key: kicad-cli path and version, the argv with the output dropped and the root made relative,
the bytes of every file under the root's directory, and the bytes of every file of KiCad's versioned config
folder (without the value system.working_dir of kicad_common.json, where kicad-cli writes its current
directory on a run). Outside the root's directory the netlist follows the global library table (its (libraries) section), so
the config folder is in the key (issue 774). The two probes of issue 756 are tests in tests/test_netlist_memo.py:
a changed global table gave a stale netlist; a library that the project table names outside the folder does not
reach the netlist, which names the table's URI and does not read the library (kicad-cli 10.0.9). Fail-safe: anything unusual falls through
to the real call (a sheet reference that leaves the root's directory, a rebound global of
kicad_cli, schematic_import or kicad_lock or a patched subprocess.run (see _seams_untouched for what
is not detected), an explicit export timeout, a config folder that cannot be located or has no
kicad_common.json yet, a project or global sym-lib-table, or a table nested in one, with a row of a type other than
"KiCad" and "Table" or a "Table" row whose table cannot be found (the tables that are found are in the key), a huge directory, an unexpected source line). Off with BOARDPROOF_NO_NETLIST_MEMO=1
or the ``no_netlist_memo`` marker. Nothing is written to disk but the requested output,
apart from a temporary folder for the version run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from boardproof import kicad_cli, kicad_lock, reduced_tables
from boardproof.ipc import discovery
from boardproof.toolsets import library
from boardproof import schematic_import as si

ENV_OFF = "BOARDPROOF_NO_NETLIST_MEMO"
MARKER = "no_netlist_memo"
_MAX_FILES = 2000  # shortcut: a bigger root directory is not memoised; raise it if a demo needs it
_SHEETFILE = re.compile(rb'\(property\s+"Sheet ?[Ff]ile"\s+"([^"]*)"')
_SOURCE = re.compile(r'\(source "((?:[^"\\]|\\.)*)"\)')

_REAL_EXPORT = kicad_cli.export_netlist
_REAL_SI_EXPORT = si._kicad_cli_export
_REAL_SUBPROCESS_RUN = subprocess.run
# Every global of the modules the export runs through, as the memo found them (the two wrapped entry
# points excluded): a test that rebinds any of them (a spy, a fake, a shorter timeout) gets the real call.
_WATCHED = (kicad_cli, si, kicad_lock)
_SNAPSHOT = {
    (m.__name__, k): v
    for m in _WATCHED
    for k, v in vars(m).items()
    if (m, k) not in ((kicad_cli, "export_netlist"), (si, "_kicad_cli_export"))
}

_cache: dict[str, str] = {}  # key -> output text with the root's path forms as markers
_versions: dict[str, str] = {}
stats = {"hits": 0, "misses": 0, "bypassed": 0}
disabled_for_test = False  # set by the conftest fixture for tests with the marker


def _escape(path: Path) -> str:
    return str(path).replace("\\", "\\\\").replace('"', '\\"')


def _version(cli: str) -> str:
    if cli not in _versions:
        # a config folder of its own: this run sets up an empty one, and _config_files must see it as it was
        with tempfile.TemporaryDirectory() as home:
            proc = _REAL_SUBPROCESS_RUN([cli, "--version"], capture_output=True, text=True, timeout=120, check=False,
                                        env={**os.environ, "KICAD_CONFIG_HOME": home})
        _versions[cli] = f"{proc.returncode}:{proc.stdout.strip()}"
    return _versions[cli]


def _seams_untouched() -> bool:
    """Detected: a rebinding of any global of kicad_cli, schematic_import or kicad_lock that existed
    at import (functions, constants such as the time limits), and of subprocess.run. Not detected: a
    patch of another module's global (for example shutil.which or os.path, other than through
    subprocess.run) or a change inside a mutable global; such a test should use the marker."""
    if subprocess.run is not _REAL_SUBPROCESS_RUN:
        return False
    current = {m.__name__: vars(m) for m in _WATCHED}
    return all(current[mod].get(name, _SNAPSHOT) is value for (mod, name), value in _SNAPSHOT.items())


def _nested_tables(config: Path, project_dir: Path) -> list[Path] | None:
    """Every table that a row of type Table in the global or the project sym-lib-table leads to, or None when one
    cannot be followed or a row is of another type than "KiCad" or "Table". Paths are expanded as the product's
    proven resolver does."""
    resolver = reduced_tables._Tables(project_dir)
    resolver.text_variables = resolver._text_variables()
    todo = [t for t in (config / "sym-lib-table", project_dir / "sym-lib-table") if t.is_file()]
    nested: list[Path] = []
    while todo:
        for row in library._read_table(todo.pop(), "sym").read.rows:
            if row.field("type") == "Table":
                target = resolver._path(row.field("uri"), "a nested table")
                if not target.is_file():
                    return None
                if target not in nested:
                    nested.append(target)
                    todo.append(target)
            elif row.field("type") != "KiCad":
                return None
    return nested


def _config_files(version: str, project_dir: Path) -> list[tuple[str, Path]] | None:
    """(name, path) of every file of KiCad's versioned config folder and of every nested library table, or None
    when what kicad-cli would read outside the project folder cannot be told."""
    number = re.search(r":(\d+\.\d+)\.", version)
    home = os.environ.get("KICAD_CONFIG_HOME")
    root = Path(home) if home else discovery._config_root()
    if not number or root is None or not root.is_absolute():
        return None
    config = root / number.group(1)
    if not (config / "kicad_common.json").is_file():
        return None  # kicad-cli would set the folder up
    nested = _nested_tables(config, project_dir)
    files = sorted(p for p in config.rglob("*") if p.is_file())
    if nested is None or len(files) > _MAX_FILES:
        return None
    return [(p.relative_to(config).as_posix(), p) for p in files] + [("nested table", p) for p in nested]


def _settings(name: str, path: Path) -> bytes:
    if name != "kicad_common.json":
        return path.read_bytes()
    settings = json.loads(path.read_bytes())
    settings.get("system", {}).pop("working_dir", None)
    return json.dumps(settings, sort_keys=True).encode()


def key_for(sch_path: Path, out_path: Path, flavour: str) -> str | None:
    """The memo key, or None when the input cannot be proven to lie under the root's directory."""
    try:
        return _key(sch_path, out_path, flavour)
    except Exception:  # noqa: BLE001 - anything odd: the real call decides
        return None


def _key(sch_path: Path, out_path: Path, flavour: str) -> str | None:
    if os.environ.get(ENV_OFF) == "1" or disabled_for_test or not _seams_untouched():
        return None
    sch = Path(os.path.abspath(sch_path))
    root_dir = sch.parent
    out = Path(os.path.abspath(out_path))
    if not sch.is_file():
        return None
    files = sorted(p for p in root_dir.rglob("*") if p.is_file() and p != out)
    if len(files) > _MAX_FILES:
        return None
    h = hashlib.sha256()
    # the binary each entry point itself would run (the import path puts kicad-cli on PATH first)
    find = kicad_cli.ensure_kicad_cli_on_path if flavour == "schematic_import" else kicad_cli.find_kicad_cli
    cli = os.path.normcase(os.path.realpath(find()))  # glob and PATH spell one binary differently
    kicad_env = sorted((k, v) for k, v in os.environ.items() if k.upper().startswith("KICAD"))
    version = _version(cli)
    config = _config_files(version, root_dir)
    if config is None:
        return None
    for part in (flavour, cli, version, sch.name, repr(kicad_env)):
        h.update(part.encode() + b"\0")
    for name, p in config:
        h.update(b"config/" + name.encode() + b"\0" + hashlib.sha256(_settings(name, p)).digest())
    for p in files:
        data = p.read_bytes()
        if p.suffix == ".kicad_sch":
            for ref in _SHEETFILE.findall(data):
                name = ref.decode("utf-8", "replace")
                # KiCad may read the path from the sheet's folder or the project's: both must stay inside
                for base in (p.parent, root_dir):
                    if not (base / name).resolve().is_relative_to(root_dir.resolve()):
                        return None
        h.update(str(p.relative_to(root_dir)).encode() + b"\0" + hashlib.sha256(data).digest())
    return h.hexdigest()


def _path_forms(sch_path: Path, flavour: str) -> dict[str, str]:
    """The two ways the root's path appears in a kicad-cli netlist: the escaped absolute path in the
    header's (source ..), and the root components' Sheetfile value, relative to the cwd (measured:
    schematic_import copies Sheetfile into the board's (sheetfile ..), so it must be right). The import's own export
    runs in the schematic's folder (issue 700)."""
    sch = Path(os.path.abspath(sch_path))
    if flavour == "schematic_import":
        sch = Path(os.path.realpath(sch.parent)) / sch.name
    return {
        "\0ABS\0": f'"{_escape(sch)}"',
        "\0REL\0": f'"{os.path.relpath(sch, sch.parent if flavour == "schematic_import" else os.getcwd()).replace(os.sep, "/")}"',
    }


def _lookup(key: str | None, sch_path: Path, out_path: Path, flavour: str) -> bool:
    if key is None:
        stats["bypassed"] += 1
        return False
    if key not in _cache:
        stats["misses"] += 1
        return False
    text = _cache[key]
    for marker, form in _path_forms(sch_path, flavour).items():
        text = text.replace(marker, form)
    # not Path.write_text: a test's spy on it must see the code's own writes only, as with the real
    # call, where kicad-cli writes the file (issue 583)
    with open(out_path, "w", encoding="utf-8") as out:
        out.write(text)
    stats["hits"] += 1
    return True


def _store(key: str | None, sch_path: Path, out_path: Path, flavour: str) -> None:
    if key is None:
        return
    text = Path(out_path).read_text(encoding="utf-8")
    try:
        forms = _path_forms(sch_path, flavour)
    except ValueError:  # relpath across drives
        return
    m = _SOURCE.search(text)
    if not m or f'"{m.group(1)}"' != forms["\0ABS\0"]:
        return
    for marker, form in forms.items():
        text = text.replace(form, marker)
    # fail-safe: any other trace of the root's folder name is a form we cannot rewrite
    name = re.escape(Path(os.path.abspath(sch_path)).parent.name)
    if not re.search(rf"(?:/|\\\\){name}(?:/|\\\\)", text):
        _cache[key] = text


def export_netlist(sch_path, out_path, timeout=None):
    # an explicit timeout may be a test's probe of the time limit: only the real call can answer it
    key = None if timeout is not None else key_for(Path(sch_path), Path(out_path), "kicad_cli")
    out = Path(out_path)
    if key in _cache:  # issue 821: a replay asks what the real export asks, or an answer would depend on the calls before it
        out.unlink(missing_ok=True)  # as the real export: a refused call leaves no earlier netlist behind
        with kicad_cli.whole_sheets_first(sch_path):
            _lookup(key, Path(sch_path), out, "kicad_cli")
        return out
    _lookup(key, Path(sch_path), out, "kicad_cli")  # counts the miss or the bypass
    result = _REAL_EXPORT(sch_path, out_path, timeout)
    _store(key, Path(sch_path), out, "kicad_cli")
    return result


def si_export(sch_path, out_path):
    key = key_for(Path(sch_path), Path(out_path), "schematic_import")
    if key in _cache:  # issue 821: as above, with the sheets the running import has read
        kicad_cli.require_whole_sheets(sch_path, si._CALL_SHEETS.get())
    if _lookup(key, Path(sch_path), Path(out_path), "schematic_import"):
        return None
    _REAL_SI_EXPORT(sch_path, out_path)
    _store(key, Path(sch_path), Path(out_path), "schematic_import")
    return None
