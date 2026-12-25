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

import os
import shutil
import sys
import time
import subprocess
from pathlib import Path

import pytest

from boardproof import rung_backends
from boardproof.toolsets import routing as routing_toolset

FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"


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
    for sibling in FIXTURE.parent.glob(f"{FIXTURE.stem}.*"):
        shutil.copy(sibling, proj / sibling.name)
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

_BANNER = b"2026-10-19 19:28:46.079 INFO   Freerouting v2.5.0 (build-date: 2026-10-05)\n"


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
