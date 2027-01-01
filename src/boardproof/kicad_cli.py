"""Subprocess wrapper around KiCad's ``kicad-cli`` executable.

Per docs/ARCHITECTURE.md, ``kicad-cli`` is the headless verification/export
mechanism for the autopilot (file-based) path — used here mainly for SVG
export (the secondary, human-facing rendering aid) and as an optional
cross-check against ``kicad_tools``' own pure-Python DRC engine.

It also doubles as a fix for a real gap in ``kicad_tools`` itself:
``Schematic.run_erc()`` shells out to ``kicad-cli`` internally, but its
bundled candidate-path search (``kicad_tools.cli.runner.find_kicad_cli``)
only lists KiCad 7.0/8.0 Windows install directories, so it silently
fails to find a KiCad 9/10 install (confirmed on this dev machine, which
has KiCad 10.0). ``ensure_kicad_cli_on_path()`` works around that by
adding our own more version-tolerant resolution to PATH, so
``kicad_tools``' internal calls succeed too. Worth an upstream PR per
docs/ARCHITECTURE.md's kicad-tools contribution policy — tracked, not filed
yet.
"""

from __future__ import annotations

import contextlib
import contextvars
import glob
import json
import os
import re
import shutil
import subprocess
import threading
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

from kicad_tools.cli import runner as kicad_tools_runner
from kicad_tools.footprints import library_path as kicad_tools_library_path
from kicad_tools.pcb import footprints as kicad_tools_footprints
from kicad_tools.schematic import grid as kicad_tools_grid
from kicad_tools.schematic import library as kicad_tools_symbol_library
from kicad_tools.schematic import registry as kicad_tools_registry
from kicad_tools.schematic.models import symbol as kicad_tools_symbol_model

from boardproof import programs, rule_files

# Version-tolerant candidate globs, checked newest-first. kicad_tools'
# own bundled list hardcodes 7.0/8.0 only (see module docstring above).
_CANDIDATE_GLOBS: dict[str, list[str]] = {
    "win32": ["C:/Program Files/KiCad/*/bin/kicad-cli.exe"],
    "darwin": ["/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli"],
}


# Issue 664: in the text of every tool that hands kicad-cli the user's own sheet or board.
PRL_SENTENCE = (
    "kicad-cli runs on the project's own file, so it can write <name>.kicad_prl (KiCad's local view "
    "settings) beside it."
)


class KicadCliError(RuntimeError):
    """Raised when kicad-cli can't be found, or exits nonzero."""


class SheetsNotWholeError(KicadCliError):
    """A sheet of the project is missing or cannot be read, so kicad-cli was not run (issue 821). ``no_answer``: it is not
    known, because the check itself got none."""

    no_answer = False
    bad_list = False  # the project file's list of sheets is at fault, no sheet (issue 843)


_ASKED_BY_THE_CALLER = contextvars.ContextVar("boardproof_sheets_asked", default=False)


@contextlib.contextmanager
def sheets_asked_by_the_caller() -> Iterator[None]:
    """``whole_sheets_first`` does not ask ``require_whole_sheets`` inside this block: the caller has asked it (or proved the
    same) itself and says what it found. Its callers are frozen in tests/test_whole_sheets.py."""
    token = _ASKED_BY_THE_CALLER.set(True)
    try:
        yield
    finally:
        _ASKED_BY_THE_CALLER.reset(token)


@contextlib.contextmanager
def whole_sheets_first(sch_path: str | Path) -> Iterator[None]:
    """The one place a schematic is handed to kicad-cli (issue 821): ask ``require_whole_sheets``, then run. ``_run``
    refuses a ``sch erc`` or ``sch export`` outside this block."""
    if not _ASKED_BY_THE_CALLER.get():
        require_whole_sheets(sch_path)
    token = _ASKED_BY_THE_CALLER.set(True)
    try:
        yield
    finally:
        _ASKED_BY_THE_CALLER.reset(token)


def require_whole_sheets(sch_path: str | Path, parsed: dict | None = None) -> None:
    """Raise ``SheetsNotWholeError`` when kicad-cli would leave a sheet of the project of ``sch_path`` out of its
    answer: it does so with exit 0 (issue 821, ``whole_sheets``)."""
    from boardproof import whole_sheets  # it uses modules that import this one

    why = whole_sheets.problem(sch_path, parsed=parsed)
    if isinstance(why, whole_sheets.NoAnswer):  # not a finding about a sheet (issue 829)
        error = SheetsNotWholeError(f"sheets not checked: kicad-cli was not run, because the check of the sheets got no answer: {why}")
        error.no_answer = True
        raise error
    if isinstance(why, whole_sheets.BadList):
        error = SheetsNotWholeError(f"kicad-cli was not run: {why}")
        error.bad_list = True
        raise error
    if why:
        raise SheetsNotWholeError(
            f"sheets not whole: kicad-cli was not run, because it leaves out a sheet it cannot read without saying so: {why}"
        )


def _version_sort_key(path: str) -> tuple:
    """Natural-version sort key for install-dir globs.

    Plain lexical sort (found as a real bug 2026-09-11, evaluating
    KiCadRoutingTools' own discovery code) puts "9.0" ahead of "10.0" --
    '9' > '1' character-wise -- so a machine with both KiCad 9 and 10
    installed side by side would silently prefer the older one. Splits
    each numeric run into an int so "10" sorts after "9" for real.
    """
    return tuple(int(part) if part.isdigit() else part for part in re.split(r"(\d+)", path))


# Issue 875: Boardproof is measured with KiCad 10 and older. 10.99 is the development line of KiCad 11.
_FIRST_UNSUPPORTED = (10, 90)
_VERSION_TIMEOUT_SECONDS = 60
_versions: dict[tuple[str, int, int], str] = {}
_versions_lock = threading.Lock()  # verify_board asks from two threads (issue 939): the second one waits for the answer
_USE_KICAD_10 = "install KiCad 10 beside it, or set KICAD_CLI_PATH to a KiCad 10 kicad-cli"


class UnsupportedKicadError(KicadCliError):
    """The kicad-cli in use is one Boardproof does not support, or its version cannot be read (issue 875)."""


def _version_of(cli: Path) -> str:
    """What ``kicad-cli version`` answers, asked once per process and binary (path, size, time). An answer that cannot
    be read raises ``ValueError`` and is not remembered."""
    try:
        stat = cli.stat()
        key = (str(cli), stat.st_mtime_ns, stat.st_size)
        with _versions_lock:
            if key not in _versions:
                proc = subprocess.run([str(cli), "version"], capture_output=True, encoding="utf-8", errors="replace",
                                      check=False, timeout=_VERSION_TIMEOUT_SECONDS)
                lines = (proc.stdout or "").strip().splitlines()
                if proc.returncode != 0 or not lines or not re.match(r"\(?\d+\.\d+\.\d+", lines[0]):
                    raise ValueError(f"kicad-cli version exited {proc.returncode} and said {lines[:1]}")
                _versions[key] = lines[0].strip()
            return _versions[key]
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"{type(exc).__name__}: {exc}") from exc


def unsupported_reason(cli: Path) -> str | None:
    """Why the kicad-cli ``cli`` is not to be used, in the one sentence every tool says, or None when it is supported."""
    try:
        version = _version_of(cli)
    except ValueError as exc:
        return (f"the version of the kicad-cli in use ({cli}) could not be read ({exc}), so it counts as not supported "
                f"and was not used: {_USE_KICAD_10}")
    major, minor = (int(part) for part in re.findall(r"\d+", version)[:2])
    if (major, minor) < _FIRST_UNSUPPORTED:
        return None
    return f"the kicad-cli in use ({cli}) is KiCad {version}, which Boardproof does not support yet: {_USE_KICAD_10}"


def unsupported_in_use() -> str | None:
    """``unsupported_reason`` of the kicad-cli in use; None also when there is none (its callers say that themselves)."""
    try:
        cli = locate_kicad_cli()
    except KicadCliError:
        return None
    return unsupported_reason(cli)


def stock_dir(kind: str) -> Path | None:
    """``share/kicad/<kind>`` of the install of the kicad-cli in use; None without one, and for an install that is not
    supported, whose libraries are in KiCad 11's form (issue 875; ``stock_left_out`` says it)."""
    try:
        cli = locate_kicad_cli()
    except KicadCliError:
        return None
    return None if unsupported_reason(cli) else cli.parent.parent / "share" / "kicad" / kind


def stock_left_out() -> str:
    """The sentence to add where a library was not found because ``stock_dir`` left the install's out; else empty."""
    why = unsupported_in_use()
    return f"the libraries of that KiCad install are left out: {why}" if why else ""


def find_kicad_cli() -> Path:
    """The kicad-cli to run: ``locate_kicad_cli``, refused with ``UnsupportedKicadError`` when it is not supported. Every
    run takes its executable from here, so that no file a KiCad 11 produced can reach a project (issue 875)."""
    cli = locate_kicad_cli()
    if why := unsupported_reason(cli):
        raise UnsupportedKicadError(why)
    return cli


def locate_kicad_cli() -> Path:
    """Resolve the kicad-cli executable without asking whether it is supported: for its version and for the folders
    of its install. Never run what this returns (``find_kicad_cli``).

    Resolution order: ``KICAD_CLI_PATH`` env var override, then PATH
    (``programs.which``), then common per-platform install-dir globs, where the newest supported install wins.
    """
    env_override = os.environ.get("KICAD_CLI_PATH")
    if env_override:
        path = Path(env_override)
        if path.is_file():
            return path
        raise KicadCliError(f"KICAD_CLI_PATH={env_override!r} does not point to a file")

    which = programs.which("kicad-cli")
    if which:
        return Path(which)

    for pattern in _CANDIDATE_GLOBS.get(sys.platform, []):
        matches = sorted(glob.glob(pattern), key=_version_sort_key, reverse=True)
        if len(matches) > 1:  # KiCad 11 beside 10: the newest supported one (issue 875)
            return Path(next((m for m in matches if unsupported_reason(Path(m)) is None), matches[0]))
        if matches:
            return Path(matches[0])

    raise KicadCliError(
        "kicad-cli not found. Set KICAD_CLI_PATH, add kicad-cli to PATH, or install KiCad "
        "(https://www.kicad.org/download/)."
    )


def _lookup_for_kicad_tools() -> kicad_tools_runner.KiCadCLILookup:
    try:
        return kicad_tools_runner.KiCadCLILookup(find_kicad_cli(), kicad_tools_runner.KICAD_CLI_FOUND)
    except KicadCliError as exc:
        return kicad_tools_runner.KiCadCLILookup(None, kicad_tools_runner.KICAD_CLI_NOT_FOUND, str(exc))


# Issue 875: kicad_tools looks for a kicad-cli of its own (PATH, then fixed install locations) and could run a KiCad 11
# beside the supported one in use. Every lookup of it goes through this function, so it answers with ours.
kicad_tools_runner.locate_kicad_cli = _lookup_for_kicad_tools


def _install_libraries(kind: str) -> list[Path]:
    """The ``kind`` library folder of the install of the kicad-cli in use, as ``stock_dir`` judges it; else none."""
    if stock_dir(kind) is None:
        return []
    cli = locate_kicad_cli()
    real = Path(os.path.realpath(cli))
    homes = [cli.parent.parent / "share" / "kicad", real.parent.parent / "share" / "kicad"]
    if real.parent.name == "MacOS":  # KiCad.app, also reached through a link
        homes.append(real.parent.parent / "SharedSupport")
    return [home / kind for home in homes if (home / kind).is_dir()][:1]


# The footprint folders of the user's own that kicad_tools searches, under the home folder.
_USER_FOOTPRINTS = (
    ".local/share/kicad/footprints", ".local/share/kicad/8.0/footprints", ".var/app/org.kicad.KiCad/data/kicad/footprints",
    "Library/Application Support/kicad/footprints", "Library/Application Support/kicad/8.0/footprints",
    "Documents/KiCad/8.0/footprints",
)


def _user_folder() -> Path:
    return Path.home()


def _footprint_paths_for_kicad_tools() -> list[Path]:
    return [*_install_libraries("footprints"), *(_user_folder() / rel for rel in _USER_FOOTPRINTS)]


class _FootprintDefaults:
    """In place of kicad_tools' table of install folders per system, which it reads with ``get``."""

    def get(self, _system: str, _default: object = None) -> list[Path]:
        return _footprint_paths_for_kicad_tools()


def _symbol_paths_for_kicad_tools() -> list[Path]:
    named = os.environ.get("KICAD_SYMBOL_DIR")
    paths = [*([Path(named)] if named else []), *_install_libraries("symbols"), _user_folder() / ".local/share/kicad/symbols"]
    return [p for p in paths if p.exists()]


# The same for its libraries: kicad_tools also searches fixed install folders, on Windows the newest first, so a KiCad 11
# beside the supported one would give the footprints and symbols. It gets the folders of the install in use instead.
# The variables KICAD_FOOTPRINT_DIR and KICAD_SYMBOL_DIR and the folders under the user's home still count.
kicad_tools_library_path._KICAD_LIBRARY_PATHS = _FootprintDefaults()
kicad_tools_library_path.windows_kicad_install_roots = kicad_tools_library_path.windows_kicad_base_dirs = list
kicad_tools_footprints.FootprintLibrary.KICAD_PATHS = property(lambda _self: [p for p in _footprint_paths_for_kicad_tools() if p.is_dir()])
for _module in (kicad_tools_grid, kicad_tools_symbol_library, kicad_tools_symbol_model, kicad_tools_registry):
    _module.get_symbol_search_paths = _symbol_paths_for_kicad_tools


def ensure_kicad_cli_on_path() -> Path:
    """Resolve kicad-cli and make sure its directory is on PATH.

    Needed for programs that look for ``kicad-cli`` on PATH (``kicad_tools``
    itself is given this module's choice, see above).
    Idempotent — safe to call repeatedly.
    """
    cli_path = find_kicad_cli()
    cli_dir = str(cli_path.parent)
    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    if cli_dir not in path_entries:
        os.environ["PATH"] = cli_dir + os.pathsep + os.environ.get("PATH", "")
    return cli_path


_TIMEOUT_SECONDS = 900
MAX_TIMEOUT_SECONDS = 3600  # the largest per-run limit a verify_board caller may set (issue 362)


def _run(args: list[str], timeout: float | None = None, *, config_home: Path | None = None) -> subprocess.CompletedProcess[str]:
    cli = find_kicad_cli()
    if (args[:2] == ["sch", "erc"] or args[:2] == ["sch", "export"]) and not _ASKED_BY_THE_CALLER.get():
        raise KicadCliError(f"not run: kicad-cli {' '.join(args[:3])} is called inside whole_sheets_first (issue 821)")
    limit = _TIMEOUT_SECONDS if timeout is None else timeout
    locks_before = _project_locks_present(args)
    try:
        return subprocess.run(
            [str(cli), *args],
            capture_output=True,
            # kicad-cli 10.0.9 on Linux writes UTF-8 (measured); a cp1252 locale codec garbles it (issue 460 item 17).
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=limit,
            env=None if config_home is None else {**os.environ, "KICAD_CONFIG_HOME": str(config_home)},
        )
    except subprocess.TimeoutExpired as exc:
        removed = _remove_new_project_locks(args, locks_before)
        note = f"; removed the project lock(s) it left: {removed}" if removed else ""
        raise KicadCliError(
            f"kicad-cli timed out after {limit}s: {exc.cmd}{note}"
        ) from exc


def _project_locks_present(args: list[str]) -> set[Path]:
    """Project locks (``~<name>.kicad_pro.lck``) beside any file argument, as they exist now."""
    from boardproof.kicad_lock import _project_locks_in

    dirs = {Path(os.path.abspath(a)).parent for a in args if os.path.isfile(a)}
    return {lock for d in dirs for lock in _project_locks_in(d) if os.path.lexists(lock)}


def _remove_new_project_locks(args: list[str], before: set[Path]) -> list[str]:
    """Issue 401: the killed kicad-cli cannot remove its own project lock, so remove
    only locks that appeared during the run; a lock that existed before may be a GUI's.
    Known gap: a GUI that opened the same project during the run is not told apart."""
    removed = []
    for lock in sorted(_project_locks_present(args) - before):
        try:
            lock.unlink()
            removed.append(str(lock))
        except OSError:
            pass  # left in place; the lock guard still reports it
    return removed


def _run_report(
    subcommand: list[str],
    input_path: str | Path,
    *,
    severity_all: bool,
    report_name: str,
    extra_args: tuple[str, ...] = (),
    ok_exit_codes: tuple[int, ...] | None = None,
    timeout: float | None = None,
    before_repeat: Callable[[], object] | None = None,
) -> dict:
    """The one place a DRC or ERC of kicad-cli runs. It gets a throw-away configuration whose global library tables hold
    only the libraries the files name (issue 651, ``reduced_tables``: about 4 s less per run); on any doubt the user's
    own configuration, as before. ``report["library_tables"]`` says which and why: ``{"used": "reduced", "kept": ...}``
    or ``{"used": "configured", "reason": ...}``. ``before_repeat`` runs before a run is repeated with the user's
    configuration."""
    from boardproof import reduced_tables  # it reads tables with modules that import this one

    input_path = Path(input_path)
    with tempfile.TemporaryDirectory() as tmp_dir:
        out_path = Path(tmp_dir) / report_name
        args = [
            *subcommand,
            "--format",
            "json",
            *(["--severity-all"] if severity_all else []),
            *extra_args,
            "-o",
            str(out_path),
            str(input_path),
        ]

        def report_of(**config: Path) -> dict:
            out_path.unlink(missing_ok=True)
            proc = _run(args, **config) if timeout is None else _run(args, timeout, **config)
            if ok_exit_codes is not None and proc.returncode not in ok_exit_codes:
                raise KicadCliError(
                    f"kicad-cli {' '.join(subcommand)} exited {proc.returncode} "
                    f"(expected one of {ok_exit_codes}):\nstderr: {proc.stderr}"
                )
            if not out_path.exists():
                raise KicadCliError(
                    f"kicad-cli {' '.join(subcommand)} did not produce a report "
                    f"(exit {proc.returncode}):\nstdout: {proc.stdout}\nstderr: {proc.stderr}"
                )
            return json.loads(out_path.read_text(encoding="utf-8"))

        try:
            # Without --severity-all a finding that would show a missing library can be left out of the report.
            if not severity_all:
                raise ValueError("the run does not list every severity")
            reduced = reduced_tables.prepare(input_path, Path(tmp_dir) / "config", sheets="--schematic-parity" in extra_args)
        except Exception as exc:  # noqa: BLE001 - whatever is not proven: the user's configuration decides, as before
            return {**report_of(), "library_tables": {"used": "configured", "reason": str(exc) or type(exc).__name__}}
        report = report_of(config_home=reduced.home)
        doubt = reduced.doubt(report)
        if doubt is None:
            return {**report, "library_tables": {"used": "reduced", "kept": reduced.kept}}
        if before_repeat is not None:
            before_repeat()
        return {**report_of(), "library_tables": {"used": "configured", "reason": doubt}}


def run_drc(
    pcb_path: str | Path,
    *,
    severity_all: bool = True,
    refill_zones: bool = False,
    schematic_parity: bool = False,
    all_track_errors: bool = True,
    timeout: float | None = None,
) -> dict:
    """Run ``kicad-cli pcb drc --format json`` and return the parsed report.

    ``all_track_errors`` passes ``--all-track-errors``: without it KiCad reports only the first
    violation it finds per track, which need not be the closest (issue 360) and can hide a short;
    on by default (issue 330).

    ``refill_zones`` fills zones in memory before checking (the input file is
    never modified: ``--save-board`` is deliberately never passed).
    ``timeout``: the run's limit in seconds (default ``_TIMEOUT_SECONDS``).
    """
    extra = (
        *(("--refill-zones",) if refill_zones else ()),
        *(("--schematic-parity",) if schematic_parity else ()),
        *(("--all-track-errors",) if all_track_errors else ()),
    )
    return _run_report(
        ["pcb", "drc"],
        pcb_path,
        severity_all=severity_all,
        report_name="drc_report.json",
        extra_args=extra,
        # No --exit-code-violations is passed, so a healthy run always exits 0;
        # anything else (1-4) is a crash that must not read as a clean report.
        ok_exit_codes=(0,),
        timeout=timeout,
    )


_SAVES: contextvars.ContextVar[list[Path] | None] = contextvars.ContextVar("kicad_saves", default=None)


@contextlib.contextmanager
def recording_saves() -> Iterator[list[Path]]:
    """The boards KiCad is asked to save (``refill_and_save``, ``resave``, ``upgrade_board``) inside this block, for
    ``checkpoint.build_revision``'s net check (``kept_nets``, issue 919)."""
    saves: list[Path] = []
    token = _SAVES.set(saves)
    try:
        yield saves
    finally:
        _SAVES.reset(token)


def _saving(pcb_path: str | Path) -> None:
    if (saves := _SAVES.get()) is not None:
        saves.append(Path(pcb_path))


def refill_and_save(
    pcb_path: str | Path, timeout: float | None = None, *, schematic_parity: bool = False, compare_only: bool = False
) -> dict:
    """``kicad-cli pcb drc --refill-zones --save-board`` on ``pcb_path``: refills every zone and
    SAVES the board in place. Call it on a scratch copy only, never on the user's board (the
    gate compares the copy's fresh fill with the stored fill of the original). ``timeout``: as
    ``run_drc``'s (issue 362: the refill follows the DRC runs' limit). Returns the DRC report,
    with ``--all-track-errors`` as ``run_drc``'s default, so the gate counts it as a run (issue 403).

    The one place KiCad is asked to save a board, so the project check lives here (issue 480): a board
    ``rule_files.problem`` names raises ``KicadCliError`` (``project_file_missing``) before KiCad starts.
    ``compare_only`` is for a scratch copy whose saved board is compared and thrown away, never stored;
    its callers are frozen in tests/test_rule_files.py."""
    if not compare_only and (why := rule_files.problem(pcb_path)):
        raise KicadCliError(f"{rule_files.CODE}: a zone fill is not saved: {why}")
    _saving(pcb_path)
    board = Path(pcb_path)
    with tempfile.TemporaryDirectory() as kept:
        original = Path(kept) / "original"
        if board.is_file():
            shutil.copyfile(board, original)
        return _run_report(
            ["pcb", "drc"],
            pcb_path,
            severity_all=True,
            report_name="refill_report.json",
            extra_args=(
                "--refill-zones", "--save-board", "--all-track-errors",
                *(("--schematic-parity",) if schematic_parity else ()),
            ),
            ok_exit_codes=(0,),
            timeout=_TIMEOUT_SECONDS if timeout is None else timeout,
            before_repeat=lambda: shutil.copyfile(original, board),  # the first run saved its refill into the scratch copy
        )


def resave(pcb_path: str | Path, timeout: float | None = None) -> None:
    """``kicad-cli pcb upgrade --force``: loads the board and SAVES it in place, without a refill or a DRC, as KiCad read it: its own tokens,
    and the net it gives each item. Call it on a scratch copy that is thrown away only (``net_groups``)."""
    _saving(pcb_path)
    proc = _run(["pcb", "upgrade", "--force", str(pcb_path)], timeout)
    if proc.returncode != 0:
        raise KicadCliError(f"kicad-cli pcb upgrade exited {proc.returncode}:\nstdout: {proc.stdout}\nstderr: {proc.stderr}")


def run_erc(sch_path: str | Path, *, severity_all: bool = True) -> dict:
    """Run ``kicad-cli sch erc --format json`` and return the parsed report."""
    with whole_sheets_first(sch_path):
        return _run_report(["sch", "erc"], sch_path, severity_all=severity_all, report_name="erc_report.json")


def export_netlist(sch_path: str | Path, out_path: str | Path, timeout: float | None = None) -> Path:
    """``kicad-cli sch export netlist --format kicadsexpr`` of the root sheet ``sch_path``
    into ``out_path``. kicad-cli walks the sheet tree from that root itself."""
    out_path = Path(out_path)
    out_path.unlink(missing_ok=True)
    with whole_sheets_first(sch_path):
        proc = _run(["sch", "export", "netlist", "--format", "kicadsexpr", "--output", str(out_path), str(sch_path)], timeout)
    if proc.returncode != 0 or not out_path.is_file():
        raise KicadCliError(
            f"kicad-cli sch export netlist exited {proc.returncode}:\nstdout: {proc.stdout}\nstderr: {proc.stderr}"
        )
    return out_path


def upgrade_schematic(sch_path: str | Path, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    """``kicad-cli sch upgrade --force`` of the one sheet file ``sch_path``: KiCad loads that
    file alone and rewrites it in place, so call it on a copy only, never on the user's file.

    A non-zero exit means KiCad could not load the file (3 for a raw line break in a quoted
    string). Upgrading a root says "saved" with exit 0 even when a sub-sheet does not load,
    so each sheet file must be passed on its own. Returns the process for its exit code and
    output; a timeout raises ``KicadCliError``."""
    return _run(["sch", "upgrade", "--force", str(sch_path)], timeout)


_DEFAULT_PCB_SVG_LAYERS = "F.Cu,B.Cu,F.Silkscreen,B.Silkscreen,Edge.Cuts"


def upgrade_board(pcb_path: str | Path, timeout: float | None = None) -> None:
    """``kicad-cli pcb upgrade --force`` of ``pcb_path``: KiCad loads the board and writes it back
    in place as it read it. Only ever on a scratch copy. Raises ``KicadCliError`` on failure."""
    _saving(pcb_path)
    proc = _run(["pcb", "upgrade", "--force", str(pcb_path)], timeout)
    if proc.returncode != 0:
        raise KicadCliError(f"kicad-cli pcb upgrade exited {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}")


def upgrade_footprint_library(pretty_dir: str | Path, timeout: float | None = None) -> None:
    """``kicad-cli fp upgrade --force`` of the ``.pretty`` folder ``pretty_dir``: KiCad rewrites
    every footprint in it in the current format, in place, so call it on a copy only. A non-zero
    exit or a timeout raises ``KicadCliError``."""
    proc = _run(["fp", "upgrade", "--force", str(pretty_dir)], timeout)
    if proc.returncode != 0:
        raise KicadCliError(f"kicad-cli fp upgrade exited {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}")


def export_svg(input_path: str | Path, output_dir: str | Path, **extra_args: str) -> Path:
    """Export ``input_path`` (a ``.kicad_pcb`` or ``.kicad_sch``) to SVG under ``output_dir``.

    Secondary/human-facing rendering aid per docs/ARCHITECTURE.md — never the
    primary correctness signal. Extra flags (e.g. ``layers="F.Cu,B.Cu"``
    for a PCB export) are passed through as ``--<key> <value>``. PCB
    export requires at least one layer as of KiCad 9+; defaults to a
    sensible top-level set (copper, silkscreen, board outline) when the
    caller doesn't specify one.
    """
    input_path = Path(input_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if input_path.suffix == ".kicad_pcb":
        subcommand = ["pcb", "export", "svg", "--mode-multi"]
        extra_args.setdefault("layers", _DEFAULT_PCB_SVG_LAYERS)
    elif input_path.suffix == ".kicad_sch":
        subcommand = ["sch", "export", "svg"]
    else:
        raise ValueError(f"unsupported file type for export_svg: {input_path.suffix}")

    args = [*subcommand, "-o", str(output_dir)]
    for key, value in extra_args.items():
        args.extend([f"--{key.replace('_', '-')}", str(value)])
    args.append(str(input_path))

    with whole_sheets_first(input_path) if input_path.suffix == ".kicad_sch" else contextlib.nullcontext():
        proc = _run(args)
    if proc.returncode != 0:
        raise KicadCliError(
            f"kicad-cli {' '.join(subcommand)} failed (exit {proc.returncode}):\n"
            f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
        )
    return output_dir


GERBER_FUNCTIONS = {  # the FileFunction of KiCad's Gerber job file per layer
    "F.Mask": "SolderMask,Top",
    "B.Mask": "SolderMask,Bot",
    "F.Paste": "SolderPaste,Top",
    "B.Paste": "SolderPaste,Bot",
    "F.SilkS": "Legend,Top",
    "B.SilkS": "Legend,Bot",
    "F.Cu": "Copper,Top",  # the job file also states the number of the layer, which is left out here
    "B.Cu": "Copper,Bot",
    "Edge.Cuts": "Profile",
}


def export_gerber_layers(
    pcb_path: str | Path, output_dir: str | Path, layers: tuple[str, ...], messages: list[str] | None = None
) -> dict[str, Path]:
    """Plot ``layers`` (canonical names) of the board to ``output_dir`` with KiCad's defaults, in the plainest form:
    no attributes and no aperture macros. Returns {layer: file}; a non-zero exit or a layer without a file raises
    ``KicadCliError``. The board and its folder are only read. What kicad-cli printed is appended to ``messages``."""
    output_dir = Path(output_dir)
    proc = _run([
        "pcb", "export", "gerbers", "--no-protel-ext", "--no-x2", "--no-netlist", "--disable-aperture-macros",
        "--layers", ",".join(layers), "-o", str(output_dir), str(pcb_path),
    ])  # fmt: skip
    if proc.returncode != 0:
        raise KicadCliError(
            f"kicad-cli pcb export gerbers failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
        )
    if messages is not None:
        messages += [*proc.stderr.splitlines(), *proc.stdout.splitlines()]
    # The file names carry the board's own layer names, so the job file says which file is which layer.
    [job] = list(output_dir.glob("*.gbrjob")) or [None]
    try:
        entries = json.loads(job.read_text(encoding="utf-8"))["FilesAttributes"] if job else []
        by_function = {re.sub(r"^Copper,L\d+,", "Copper,", entry["FileFunction"]): output_dir / entry["Path"] for entry in entries}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise KicadCliError(f"the Gerber job file cannot be read: {type(exc).__name__}: {exc}") from exc
    files = {layer: by_function[GERBER_FUNCTIONS[layer]] for layer in layers if GERBER_FUNCTIONS[layer] in by_function}
    missing = [layer for layer in layers if layer not in files or not files[layer].is_file()]
    if missing:
        raise KicadCliError(f"kicad-cli pcb export gerbers wrote no file for {', '.join(missing)}")
    return files


def export_sch_pdf(sch_path: str | Path, out_path: str | Path) -> Path:
    """Export a ``.kicad_sch`` (all sheets) to one PDF at ``out_path``.

    Used only to rasterise a readable PNG for the diagnostic render
    (kicad-cli has no PNG export for schematics).
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with whole_sheets_first(sch_path):
        proc = _run(["sch", "export", "pdf", "-o", str(out_path), str(sch_path)])
    if proc.returncode != 0 or not out_path.is_file():
        raise KicadCliError(
            f"kicad-cli sch export pdf failed (exit {proc.returncode}):\n"
            f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
        )
    return out_path
