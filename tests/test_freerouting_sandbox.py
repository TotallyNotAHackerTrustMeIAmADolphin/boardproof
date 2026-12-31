"""Freerouting leaves nothing behind outside its own temp directory (build ticket 33).

Freerouting 2.5.0 reads ``-l <x>`` as a log location too: a run from the caller's
directory created ``<cwd>/en/freerouting.log`` and saved that path into
``%APPDATA%/freerouting/freerouting.json`` (paradigm-review-2 ticket 01). The availability
probe decoded the JVM's output with the locale codec, so under ``PYTHONUTF8=1`` the German
cp1252 ``-help`` text raised in the reader thread, the output was lost and the probe still
reported "available".

The real-Freerouting tests point ``APPDATA``, ``LOCALAPPDATA``, ``TMP``/``TEMP`` and the
working directory at empty temp directories, so a regression shows up as a file there and
never touches the user's own Freerouting settings. The availability tests run a child
Python under ``PYTHONUTF8=1`` against a fake ``java`` that prints cp1252 bytes.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from boardproof import rung_backends
from boardproof.toolsets import routing as routing_toolset
from tests._fixture_copy import copy_files
from tests.test_pcbnew_specctra import _GOOD, _fake_freerouting, _session, _tools, needs_kicad_python

FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"
SRC = Path(rung_backends.__file__).resolve().parents[1]


def _freerouting_available() -> bool:
    try:
        routing_toolset.find_java()
        routing_toolset.find_freerouting_jar()
    except routing_toolset.FreeroutingError:
        return False
    return True


needs_freerouting = pytest.mark.skipif(
    not _freerouting_available(), reason="FREEROUTING_JAR_PATH/java not available in this environment")


def _files_with_bytes(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.fixture(scope="module")
def board_dir(tmp_path_factory) -> Path:
    """A copy of ``FIXTURE``'s project: the export never runs on ``tests/fixtures/`` itself
    (kicad-tools 0.24.0's exporter wrote a sidecar beside the board; build ticket 71)."""
    proj = tmp_path_factory.mktemp("proj")
    copy_files(FIXTURE.parent, proj, f"{FIXTURE.stem}.*", shutil.copy)
    return proj


@pytest.fixture(scope="module")
def board_dir_before(board_dir) -> dict[str, bytes]:
    return _files_with_bytes(board_dir)


@pytest.fixture(scope="module")
def fixture_dsn(tmp_path_factory, board_dir, board_dir_before) -> Path:
    """KiCad's DSN of the copied ``FIXTURE`` (build ticket 46), exported once before any test
    redirects TEMP: KiCad's runner writes only inside the real temp directory."""
    export = routing_toolset.export_dsn_with_kicad(board_dir / FIXTURE.name, tmp_path_factory.mktemp("kicad_dsn"))
    return Path(export["dsn_path"])


def _kicad_dsn(fixture_dsn: Path, dsn: Path) -> None:
    shutil.copy(fixture_dsn, dsn)


def _files_under(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


@pytest.fixture
def watched(tmp_path, monkeypatch):
    """Empty stand-ins for every place a Freerouting run could write to by default."""
    dirs = {name: tmp_path / name for name in ("cwd", "appdata", "localappdata", "temp")}
    for d in dirs.values():
        d.mkdir()
    monkeypatch.setenv("APPDATA", str(dirs["appdata"]))
    monkeypatch.setenv("LOCALAPPDATA", str(dirs["localappdata"]))
    monkeypatch.setenv("TMP", str(dirs["temp"]))
    monkeypatch.setenv("TEMP", str(dirs["temp"]))
    monkeypatch.setenv("TMPDIR", str(dirs["temp"]))
    monkeypatch.setattr(tempfile, "tempdir", str(dirs["temp"]))
    monkeypatch.chdir(dirs["cwd"])
    return dirs


# --- the real tool -------------------------------------------------------------------------------


@needs_freerouting
def test_a_real_freerouting_run_leaves_no_file_outside_its_temp_dir(
        tmp_path, fixture_dsn, watched, board_dir, board_dir_before):
    work = tmp_path / "work"
    work.mkdir()
    dsn, ses = work / "board.dsn", work / "board.ses"
    _kicad_dsn(fixture_dsn, dsn)

    log = routing_toolset.run_freerouting(dsn, ses, max_passes=2, timeout=240)

    assert ses.is_file()
    assert log["self_reported_score"] is not None, log  # the console log was still read and parsed
    for name, d in watched.items():
        assert _files_under(d) == [], f"Freerouting wrote into {name}: {_files_under(d)}"
    assert _files_under(work) == ["board.dsn", "board.ses"]
    # The board's own directory: the export and the run left it as it was (build ticket 71).
    assert _files_with_bytes(board_dir) == board_dir_before


@needs_freerouting
def test_relative_dsn_and_ses_paths_still_resolve_against_the_callers_directory(fixture_dsn, watched):
    _kicad_dsn(fixture_dsn, watched["cwd"] / "board.dsn")

    routing_toolset.run_freerouting("board.dsn", "out/board.ses", max_passes=1, timeout=240)

    assert (watched["cwd"] / "out" / "board.ses").is_file()
    assert _files_under(watched["cwd"]) == ["board.dsn", "out", str(Path("out") / "board.ses")]


@needs_freerouting
def test_the_real_availability_probe_reads_the_version_and_leaves_nothing_behind(watched):
    result = rung_backends.freerouting_availability()

    assert result["available"] is True, result
    assert result["versions"]["freerouting"], result
    for name, d in watched.items():
        assert _files_under(d) == [], f"the probe wrote into {name}: {_files_under(d)}"


# --- the subprocess boundary ---------------------------------------------------------------------


def test_run_freerouting_runs_in_a_throwaway_dir_that_is_also_its_user_data_path(tmp_path, monkeypatch):
    jar = tmp_path / "f.jar"
    jar.write_bytes(b"x")
    monkeypatch.setattr(routing_toolset, "find_java", lambda: Path("java"))
    monkeypatch.setattr(routing_toolset, "find_freerouting_jar", lambda: jar)
    monkeypatch.chdir(tmp_path)
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"], seen["kwargs"] = list(args), kwargs
        seen["cwd_existed"] = Path(kwargs["cwd"]).is_dir()
        Path(args[args.index("-do") + 1]).write_text("(session)")
        return subprocess.CompletedProcess(args, 0, b"final score: 1.0 (0 unrouted and 0 violations)", b"")

    monkeypatch.setattr(routing_toolset.subprocess, "run", fake_run)
    log = routing_toolset.run_freerouting("a.dsn", "a.ses", timeout=4)

    sandbox = Path(seen["kwargs"]["cwd"])
    assert seen["cwd_existed"] and sandbox.resolve() != tmp_path.resolve()
    assert f"--user_data_path={sandbox}" in seen["args"]
    assert "-l" not in seen["args"]  # build ticket 46: -l made Freerouting create <cwd>/en/
    assert not sandbox.exists()  # removed after the run
    assert seen["args"][seen["args"].index("-de") + 1] == str(tmp_path.resolve() / "a.dsn")
    assert seen["args"][seen["args"].index("-do") + 1] == str(tmp_path.resolve() / "a.ses")
    assert log["self_reported_score"] == 1.0


def test_run_freerouting_reads_non_utf8_output_without_losing_it(tmp_path, monkeypatch):
    jar = tmp_path / "f.jar"
    jar.write_bytes(b"x")
    monkeypatch.setattr(routing_toolset, "find_java", lambda: Path("java"))
    monkeypatch.setattr(routing_toolset, "find_freerouting_jar", lambda: jar)

    def fake_run(args, **kwargs):
        Path(args[args.index("-do") + 1]).write_text("(session)")
        out = "Durchläufe\nfinal score: 2.5 (1 unrouted and 3 violations)\n".encode("cp1252")
        return subprocess.CompletedProcess(args, 0, out, b"")

    monkeypatch.setattr(routing_toolset.subprocess, "run", fake_run)
    log = routing_toolset.run_freerouting(tmp_path / "a.dsn", tmp_path / "a.ses", timeout=4)
    assert (log["self_reported_score"], log["self_reported_unrouted"]) == (2.5, 1)


# --- availability under PYTHONUTF8=1, against a fake java printing cp1252 bytes -------------------

_FAKE_JAVA = '''\
import sys
out = {stdout!r}
err = {stderr!r}
sys.stdout.buffer.write(out)
sys.stderr.buffer.write(err)
sys.exit({code})
'''

_PROBE = '''\
import json
from boardproof import rung_backends
print("RESULT " + json.dumps(rung_backends.freerouting_availability()))
'''

_GERMAN_HELP = "VERWENDUNG\n\n-mp <Anzahl_der_Durchläufe>\n  Maximale Anzahl der auszuführenden Durchläufe\n"


def _fake_java(tmp_path: Path, stdout: bytes, stderr: bytes = b"", code: int = 0) -> Path:
    script = tmp_path / "fake_java.py"
    script.write_text(_FAKE_JAVA.format(stdout=stdout, stderr=stderr, code=code), encoding="utf-8")
    if os.name == "nt":
        launcher = tmp_path / "java.bat"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="ascii")
    else:
        launcher = tmp_path / "java"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="ascii")
        launcher.chmod(0o755)
    return launcher


def _availability_under_utf8_mode(tmp_path: Path, java: Path) -> dict:
    jar = tmp_path / "freerouting.jar"
    jar.write_bytes(b"jar bytes")
    env = {**os.environ, "PYTHONUTF8": "1", "JAVA_PATH": str(java), "FREEROUTING_JAR_PATH": str(jar),
           "PYTHONPATH": os.pathsep.join([str(SRC), os.environ.get("PYTHONPATH", "")])}
    proc = subprocess.run([sys.executable, "-c", _PROBE], capture_output=True, env=env, timeout=120,
                          cwd=tmp_path, check=False)
    text = proc.stdout.decode("utf-8", "replace")
    lines = [line for line in text.splitlines() if line.startswith("RESULT ")]
    assert lines, (proc.returncode, text, proc.stderr.decode("utf-8", "replace"))
    return json.loads(lines[-1][len("RESULT "):])


def test_availability_under_utf8_mode_reads_the_version_through_cp1252_help_text(tmp_path):
    out = ("2026-10-19 19:28:46.079 INFO   Freerouting v2.5.0 (build-date: 2026-10-05)\n"
           + _GERMAN_HELP).encode("cp1252")
    result = _availability_under_utf8_mode(tmp_path, _fake_java(tmp_path, out))
    assert result["available"] is True, result
    assert result["versions"]["freerouting"] == "2.5.0"


def test_availability_under_utf8_mode_still_sees_a_jvm_failure_beside_cp1252_bytes(tmp_path):
    err = ("Fehler: Hauptklasse konnte nicht geladen werden (Größe)\n"
           "java.lang.UnsupportedClassVersionError: class file version 69\n").encode("cp1252")
    result = _availability_under_utf8_mode(tmp_path, _fake_java(tmp_path, _GERMAN_HELP.encode("cp1252"), err, 1))
    assert result["available"] is False, result
    assert "UnsupportedClassVersionError" in result["reason"]


def test_availability_is_unavailable_when_the_version_cannot_be_read(tmp_path):
    result = _availability_under_utf8_mode(tmp_path, _fake_java(tmp_path, _GERMAN_HELP.encode("cp1252")))
    assert result["available"] is False, result
    assert "version" in result["reason"]


_BANNER = b"2026-10-19 19:28:46.079 INFO   Freerouting v2.5.0 (build-date: 2026-10-05)\n"


@pytest.mark.parametrize("err, code", [
    (b"Exception in thread \"main\" java.lang.NoClassDefFoundError: app/freerouting/gui/Foo\n", 1),
    (b"Exception in thread \"main\" java.lang.OutOfMemoryError: Java heap space\n", 3),
])
def test_availability_is_unavailable_when_help_prints_the_banner_but_exits_nonzero(tmp_path, err, code):
    # The banner comes first, before -help is handled; a JVM that dies after it is not usable.
    result = _availability_under_utf8_mode(tmp_path, _fake_java(tmp_path, _BANNER + _GERMAN_HELP.encode("cp1252"),
                                                                 err, code))
    assert result["available"] is False, result
    assert f"exit {code}" in result["reason"]
    assert err.decode().split(":")[0].rsplit(".", 1)[-1] in result["reason"]  # the excerpt names the error


# --- the probe at its subprocess boundary, in process ---------------------------------------------


def _probe_with(monkeypatch, tmp_path, stdout: bytes, stderr: bytes = b"", code: int = 0) -> tuple[dict, dict]:
    jar = tmp_path / "f.jar"
    jar.write_bytes(b"x")
    monkeypatch.setattr(routing_toolset, "find_java", lambda: Path("java"))
    monkeypatch.setattr(routing_toolset, "find_freerouting_jar", lambda: jar)
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"], seen["kwargs"] = list(args), kwargs
        seen["cwd_existed"] = Path(kwargs["cwd"]).is_dir()
        return subprocess.CompletedProcess(args, code, stdout, stderr)

    monkeypatch.setattr(rung_backends.subprocess, "run", fake_run)
    # KiCad's bundled Python (build ticket 46) is probed on its own; only the JVM probe is faked here.
    monkeypatch.setattr(rung_backends, "_kicad_specctra_problem",
                        lambda: (None, {"available": True, "python": "kicad", "pcbnew_version": "10"}))
    return rung_backends.freerouting_availability(), seen


def test_the_probe_runs_confined_to_a_sandbox_it_removes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result, seen = _probe_with(monkeypatch, tmp_path, _BANNER)
    assert result["available"] is True and result["versions"]["freerouting"] == "2.5.0"
    sandbox = Path(seen["kwargs"]["cwd"])
    assert seen["cwd_existed"] and sandbox.resolve() != tmp_path.resolve()
    args = seen["args"]
    for flag in (f"--user_data_path={sandbox}", f"-Djava.io.tmpdir={sandbox}", "-XX:-UsePerfData",
                 "-Dstdout.encoding=UTF-8", "-Dstderr.encoding=UTF-8"):
        assert flag in args, (flag, args)
    assert args.index("-Dstdout.encoding=UTF-8") < args.index("-jar") < args.index(f"--user_data_path={sandbox}")
    assert args[-1] == "-help"
    assert seen["kwargs"].get("text") is None and seen["kwargs"].get("encoding") is None  # bytes, decoded by us
    assert not sandbox.exists()


def test_run_freerouting_passes_the_same_jvm_confinement_flags(tmp_path, monkeypatch):
    jar = tmp_path / "f.jar"
    jar.write_bytes(b"x")
    monkeypatch.setattr(routing_toolset, "find_java", lambda: Path("java"))
    monkeypatch.setattr(routing_toolset, "find_freerouting_jar", lambda: jar)
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"], seen["kwargs"] = list(args), kwargs
        Path(args[args.index("-do") + 1]).write_text("(session)")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(routing_toolset.subprocess, "run", fake_run)
    routing_toolset.run_freerouting(tmp_path / "a.dsn", tmp_path / "a.ses", timeout=4)
    sandbox = Path(seen["kwargs"]["cwd"])
    for flag in (f"-Djava.io.tmpdir={sandbox}", "-XX:-UsePerfData", "-Dstdout.encoding=UTF-8",
                 "-Dstderr.encoding=UTF-8"):
        assert flag in seen["args"], (flag, seen["args"])
    assert seen["kwargs"].get("text") is None and seen["kwargs"].get("encoding") is None


@pytest.mark.parametrize("marker", [
    "UnsupportedClassVersionError", "Unable to access jarfile", "Error: Invalid or corrupt jarfile",
])
def test_every_jvm_failure_marker_is_unavailable_even_beside_a_banner(tmp_path, monkeypatch, marker):
    result, _ = _probe_with(monkeypatch, tmp_path, _BANNER, f"{marker} x\n".encode(), 0)
    assert result["available"] is False, result
    assert marker in result["reason"]


# --- build ticket 117: no Freerouting window -----------------------------------------------------
# Freerouting 2.5.0 opens its main window (and an "Autorouter" confirmation dialog) for every run
# unless `gui.enabled` is false; `--gui.enabled=false` is the command-line override that works
# (measured per process id: a window title with it absent, none with it present).

NO_GUI = "--gui.enabled=false"


def test_the_command_builder_always_passes_the_no_gui_override(tmp_path):
    args = routing_toolset.freerouting_command(Path("java"), Path("f.jar"), tmp_path, "-help")
    assert args.count(NO_GUI) == 1
    assert args.index("-jar") < args.index(NO_GUI) < args.index("-help")


def test_the_no_gui_override_is_not_a_lever(tmp_path):
    for kwargs in ({}, {"fanout_enabled": False}, {"neck_width_um": 100}, {"fanout_enabled": False, "neck_width_um": 5}):
        assert NO_GUI not in routing_toolset.freerouting_router_options(**kwargs)
    with pytest.raises(routing_toolset.FreeroutingError):
        routing_toolset.freerouting_router_options(fanout_enabled=NO_GUI)


def test_run_freerouting_and_the_probe_both_pass_the_no_gui_override(tmp_path, monkeypatch):
    jar = tmp_path / "f.jar"
    jar.write_bytes(b"x")
    monkeypatch.setattr(routing_toolset, "find_java", lambda: Path("java"))
    monkeypatch.setattr(routing_toolset, "find_freerouting_jar", lambda: jar)
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = list(args)
        Path(args[args.index("-do") + 1]).write_text("(session)")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(routing_toolset.subprocess, "run", fake_run)
    routing_toolset.run_freerouting(tmp_path / "a.dsn", tmp_path / "a.ses", timeout=4)
    assert seen["args"].count(NO_GUI) == 1
    _result, probe_seen = _probe_with(monkeypatch, tmp_path, _BANNER)
    assert probe_seen["args"].count(NO_GUI) == 1


def _main_window_titles(pid: int) -> str:
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         f"$p = Get-Process -Id {pid} -ErrorAction SilentlyContinue; "
         "if ($p) { '{0}|{1}' -f $p.MainWindowHandle, $p.MainWindowTitle }"],
        capture_output=True, check=False, timeout=30)
    return decode_jvm_text(out.stdout)


def decode_jvm_text(data: bytes) -> str:
    return routing_toolset.decode_jvm_output(data).strip()


@needs_freerouting
@pytest.mark.skipif(sys.platform != "win32", reason="the window is measured per process id with PowerShell")
def test_a_real_freerouting_run_opens_no_window(tmp_path, fixture_dsn):
    """Started from here, so the only process id measured and stopped is this one."""
    dsn, ses = tmp_path / "board.dsn", tmp_path / "board.ses"
    _kicad_dsn(fixture_dsn, dsn)
    with routing_toolset.freerouting_sandbox() as sandbox:
        cmd = routing_toolset.freerouting_command(
            routing_toolset.find_java(), routing_toolset.find_freerouting_jar(), sandbox,
            "-de", str(dsn), "-do", str(ses), "-mp", "2", "-mt", "1")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=sandbox)
        seen: set[str] = set()
        try:
            deadline = time.monotonic() + 120
            while proc.poll() is None and time.monotonic() < deadline:
                row = _main_window_titles(proc.pid)
                if row:
                    seen.add(row)
                time.sleep(0.5)
        finally:
            if proc.poll() is None:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, check=False)
            proc.communicate()
    assert ses.exists()
    windows = {row for row in seen if row.split("|", 1)[0] not in ("", "0")}
    assert not windows, windows


# --- build ticket 243: -mp is deprecated in Freerouting 2.5.0 ------------------------------------
# 2.5.0's GlobalSettings names `--router.autorouter.max_passes` as the replacement of
# `-mp / --router.max_passes`. The jar is probed for that option name (no JVM run), so an older
# jar keeps `-mp`.

def _fake_jar(path: Path, settings_text: bytes) -> Path:
    import zipfile
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("app/freerouting/settings/GlobalSettings.class", settings_text)
    return path


def test_max_passes_option_uses_the_new_name_when_the_jar_knows_it(tmp_path):
    jar = _fake_jar(tmp_path / "new.jar", b"x--router.autorouter.max_passesx-mp / --router.max_passes")
    assert routing_toolset.freerouting_max_passes_option(jar, 7) == ["--router.autorouter.max_passes=7"]


def test_max_passes_option_keeps_mp_for_an_older_or_unreadable_jar(tmp_path):
    old = _fake_jar(tmp_path / "old.jar", b"-mp / --router.max_passes")
    assert routing_toolset.freerouting_max_passes_option(old, 7) == ["-mp", "7"]
    (tmp_path / "bad.jar").write_bytes(b"not a zip")
    assert routing_toolset.freerouting_max_passes_option(tmp_path / "bad.jar", 3) == ["-mp", "3"]


def test_the_real_2_5_0_jar_knows_the_new_option():
    jar = os.environ.get("FREEROUTING_JAR_PATH")
    if not jar or not Path(jar).is_file():
        pytest.skip("no Freerouting jar")
    if "2.5" not in Path(jar).name:
        pytest.skip("not a 2.5.x jar")
    assert routing_toolset.freerouting_max_passes_option(Path(jar), 4) == ["--router.autorouter.max_passes=4"]


def _run_command(tmp_path, monkeypatch, jar_text: bytes, **kwargs) -> list[str]:
    jar = _fake_jar(tmp_path / "r.jar", jar_text)
    monkeypatch.setattr(routing_toolset, "find_java", lambda *a, **k: Path("java"))
    monkeypatch.setattr(routing_toolset, "find_freerouting_jar", lambda: jar)
    seen = {}

    def fake_run(args, **kw):
        seen["args"] = list(args)
        Path(args[args.index("-do") + 1]).write_text("(session)")
        return subprocess.CompletedProcess(args, 0, b"final score: 1.0 (0 unrouted and 0 violations)", b"")

    monkeypatch.setattr(routing_toolset.subprocess, "run", fake_run)
    routing_toolset.run_freerouting(tmp_path / "a.dsn", tmp_path / "a.ses", timeout=4, **kwargs)
    return seen["args"]


def test_run_freerouting_builds_the_new_max_passes_option_for_a_new_jar(tmp_path, monkeypatch):
    args = _run_command(tmp_path, monkeypatch, b"--router.autorouter.max_passes", max_passes=6)
    assert "--router.autorouter.max_passes=6" in args
    assert "-mp" not in args


def test_run_freerouting_builds_mp_for_an_older_jar(tmp_path, monkeypatch):
    args = _run_command(tmp_path, monkeypatch, b"-mp / --router.max_passes", max_passes=6)
    assert args[args.index("-mp") + 1] == "6"
    assert not any(a.startswith("--router.autorouter.max_passes") for a in args)


@pytest.mark.parametrize("bad", [0, -1, 10000, 2.5, "7", True, None])
def test_max_passes_outside_1_to_9999_or_not_an_int_is_refused(tmp_path, bad):
    # Freerouting treats 0 as "default" and a huge value as no cap (build ticket 243).
    jar = _fake_jar(tmp_path / "x.jar", b"--router.autorouter.max_passes")
    with pytest.raises(routing_toolset.FreeroutingError, match="max_passes"):
        routing_toolset.freerouting_max_passes_option(jar, bad)
    with pytest.raises(routing_toolset.FreeroutingError, match="max_passes"):
        routing_toolset.freerouting_max_passes_option(tmp_path / "none.jar", bad)


# --- issue 747: disable Freerouting usage statistics (-da) ---------------------------------------
# Measured on Freerouting 2.5.0 with JVM TLS handshake logging (api.freerouting.app vs api.github.com):
# without -da, a run contacts both api.freerouting.app (analytics) and api.github.com (VersionChecker);
# with -da, api.freerouting.app is not contacted, while VersionChecker still runs unconditionally.

NO_ANALYTICS = "-da"


def test_the_command_builder_always_passes_disable_analytics(tmp_path):
    args = routing_toolset.freerouting_command(Path("java"), Path("f.jar"), tmp_path, "-help")
    assert args.count(NO_ANALYTICS) == 1
    assert args.index("-jar") < args.index(NO_ANALYTICS) < args.index("-help")


def test_disable_analytics_is_not_a_lever():
    for kwargs in ({}, {"fanout_enabled": False}, {"neck_width_um": 100}):
        assert NO_ANALYTICS not in routing_toolset.freerouting_router_options(**kwargs)


def test_run_freerouting_and_the_probe_both_pass_disable_analytics(tmp_path, monkeypatch):
    jar = tmp_path / "f.jar"
    jar.write_bytes(b"x")
    monkeypatch.setattr(routing_toolset, "find_java", lambda: Path("java"))
    monkeypatch.setattr(routing_toolset, "find_freerouting_jar", lambda: jar)
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = list(args)
        Path(args[args.index("-do") + 1]).write_text("(session)")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(routing_toolset.subprocess, "run", fake_run)
    routing_toolset.run_freerouting(tmp_path / "a.dsn", tmp_path / "a.ses", timeout=4)
    assert seen["args"].count(NO_ANALYTICS) == 1
    _result, probe_seen = _probe_with(monkeypatch, tmp_path, _BANNER)
    assert probe_seen["args"].count(NO_ANALYTICS) == 1


@needs_freerouting
def test_a_real_freerouting_run_does_not_contact_analytics(tmp_path, fixture_dsn):
    dsn, ses = tmp_path / "board.dsn", tmp_path / "board.ses"
    _kicad_dsn(fixture_dsn, dsn)
    with routing_toolset.freerouting_sandbox() as sandbox:
        cmd = routing_toolset.freerouting_command(
            routing_toolset.find_java(), routing_toolset.find_freerouting_jar(), sandbox,
            "-de", str(dsn), "-do", str(ses), "-mp", "2", "-mt", "1")
        cmd[1:1] = ["-Djavax.net.debug=ssl:handshake:verbose"]
        proc = subprocess.run(cmd, capture_output=True, check=False, timeout=120, cwd=sandbox)
    out = (routing_toolset.decode_jvm_output(proc.stdout) + routing_toolset.decode_jvm_output(proc.stderr)).lower()
    assert ses.exists()
    assert "javax.net.ssl" in out and "clienthello" in out, "expected TLS handshake debug output from -Djavax.net.debug"
    assert "api.freerouting.app" not in out



# --- issue 766: the version check is refused by a closed proxy port -------------------------------
# Measured with strace on Freerouting 2.5.0: with these flags the only connects of a run go to the closed
# port. Freerouting copies NO_PROXY over http.nonProxyHosts, so a child that inherits it reaches github.com.


@needs_freerouting
def test_a_run_reaches_no_server_even_with_no_proxy_naming_github(tmp_path, fixture_dsn, monkeypatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "api.github.com,.github.com")
    run, output = subprocess.run, []

    def logged(args, **kwargs):
        args = [args[0], "-Djavax.net.debug=ssl:handshake", *args[1:]]
        done = run(args, **kwargs)
        output.append((done.stdout + done.stderr).decode("utf-8", "replace").lower())
        return done

    monkeypatch.setattr(routing_toolset.subprocess, "run", logged)
    routing_toolset.run_freerouting(fixture_dsn, tmp_path / "b.ses", max_passes=2, timeout=120)
    assert "clienthello" not in output[-1]


def test_the_availability_probe_runs_behind_the_closed_proxy(monkeypatch, tmp_path):
    jar = tmp_path / "f.jar"
    jar.write_bytes(b"x")
    monkeypatch.setattr(routing_toolset, "find_java", lambda: Path("java"))
    monkeypatch.setattr(routing_toolset, "find_freerouting_jar", lambda: jar)
    monkeypatch.setattr(rung_backends, "_kicad_specctra_problem",
                        lambda: (None, {"available": True, "python": "kicad", "pcbnew_version": "10"}))
    monkeypatch.setenv("NO_PROXY", "api.github.com")
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"], seen["env"] = list(args), kwargs["env"]
        return subprocess.CompletedProcess(args, 0, b"Freerouting v2.5.0", b"")

    monkeypatch.setattr(rung_backends.subprocess, "run", fake_run)
    rung_backends.freerouting_availability()
    assert "-Dhttps.proxyHost=127.0.0.1" in seen["args"][: seen["args"].index("-jar")]
    assert "-Dhttp.nonProxyHosts=" in seen["args"] and "NO_PROXY" not in seen["env"]


def test_the_offline_environment_drops_what_would_get_round_the_closed_proxy_and_names_it(monkeypatch):
    _user_sets_java_options(monkeypatch)
    for name, value in (("NO_PROXY", "x"), ("https_proxy", "http://p:1"), ("_JAVA_OPTIONS", "-Xss2m"),
                        ("FREEROUTING__ROUTER__X", "1"), ("JAVA_TOOL_OPTIONS", "-Xmx1g")):
        monkeypatch.setenv(name, value)
    with routing_toolset.offline_jvm() as (flags, env, dropped):
        assert "-Dhttp.nonProxyHosts=" in flags and "-Dhttps.proxyHost=127.0.0.1" in flags
        assert not {"NO_PROXY", "https_proxy", "_JAVA_OPTIONS", "FREEROUTING__ROUTER__X"} & set(env)
        assert env["JAVA_TOOL_OPTIONS"] == "-Xmx1g" and env["PATH"] == os.environ["PATH"]
    assert dropped == ["FREEROUTING__ROUTER__X", "_JAVA_OPTIONS"]


@needs_freerouting
def test_a_run_result_names_the_variables_it_dropped(tmp_path, fixture_dsn, monkeypatch):
    _user_sets_java_options(monkeypatch)
    monkeypatch.setenv("_JAVA_OPTIONS", "-Xss2m")
    log = routing_toolset.run_freerouting(fixture_dsn, tmp_path / "b.ses", max_passes=1, timeout=120)
    assert log["environment_dropped"] == ["_JAVA_OPTIONS"] and log["environment_note"]


def _user_sets_java_options(monkeypatch) -> None:
    for name in [n for n in os.environ if n.upper().startswith("FREEROUTING__")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("_JAVA_OPTIONS", "-Xmx1g")


def _fake_tools(monkeypatch, tmp_path, fake_run) -> None:
    jar = tmp_path / "f.jar"
    jar.write_bytes(b"x")
    monkeypatch.setattr(routing_toolset, "find_java", lambda: Path("java"))
    monkeypatch.setattr(routing_toolset, "find_freerouting_jar", lambda: jar)
    monkeypatch.setattr(routing_toolset.subprocess, "run", fake_run)


def test_run_freerouting_passes_the_closed_proxy_and_the_cleaned_environment(tmp_path, monkeypatch):
    _user_sets_java_options(monkeypatch)
    monkeypatch.setenv("NO_PROXY", "api.github.com")
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"], seen["env"] = list(args), kwargs["env"]
        Path(args[args.index("-do") + 1]).write_text("(session)")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    _fake_tools(monkeypatch, tmp_path, fake_run)
    routing_toolset.run_freerouting(tmp_path / "a.dsn", tmp_path / "a.ses", timeout=4)
    assert "-Dhttps.proxyHost=127.0.0.1" in seen["args"][: seen["args"].index("-jar")]
    assert not {"NO_PROXY", "_JAVA_OPTIONS"} & set(seen["env"])


@pytest.mark.parametrize("failure", ["timeout", "no-session"])
def test_a_failed_run_names_the_dropped_variables(tmp_path, monkeypatch, failure):
    _user_sets_java_options(monkeypatch)

    def fake_run(args, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, 4)
        return subprocess.CompletedProcess(args, 1, b"x" * 2000, b"")

    _fake_tools(monkeypatch, tmp_path, fake_run)
    with pytest.raises(routing_toolset.FreeroutingError) as caught:
        routing_toolset.run_freerouting(tmp_path / "a.dsn", tmp_path / "a.ses", timeout=4)
    assert "_JAVA_OPTIONS" in str(caught.value)[:200]  # callers cut the message


def test_a_failed_session_import_names_the_dropped_variables(tmp_path, monkeypatch):
    monkeypatch.setattr(routing_toolset, "run_freerouting", lambda *a, **k: {"environment_dropped": ["_JAVA_OPTIONS"]})

    def refuse(*_a):
        raise routing_toolset.KicadSpecctraError("no import")

    monkeypatch.setattr(routing_toolset, "import_ses_with_kicad", refuse)
    with pytest.raises(routing_toolset.KicadSpecctraError, match="_JAVA_OPTIONS.*no import"):
        routing_toolset._freerouting_attempt({"dsn_path": "a.dsn"}, tmp_path, max_passes=1, timeout=4)


@needs_kicad_python
@pytest.mark.usefixtures("freerouting_present")
def test_a_retry_attempt_that_fails_after_the_run_names_the_dropped_variables(tmp_path, monkeypatch):
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURE.parent / f"krt_stress_congestion{suffix}", tmp_path)
    stress_board = tmp_path / "krt_stress_congestion.kicad_pcb"
    _fake_freerouting(monkeypatch, _session(_GOOD))
    fake = routing_toolset.run_freerouting
    monkeypatch.setattr(routing_toolset, "run_freerouting",
                        lambda *a, **k: {**fake(*a, **k), "environment_dropped": ["_JAVA_OPTIONS"]})

    def refuse(*_a, **_k):
        raise RuntimeError("trial not written")

    monkeypatch.setattr(routing_toolset, "_apply_specs", refuse)
    result = _tools()["propose_route_with_retry"](str(stress_board), max_attempts=1)
    (attempt,) = result["attempts"]
    assert "trial not written" in attempt["error"] and attempt["environment_dropped"] == ["_JAVA_OPTIONS"], attempt
