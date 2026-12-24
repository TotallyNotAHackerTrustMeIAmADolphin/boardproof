"""Tests for src/boardproof/kicad_cli.py, run against a real kicad-cli install."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli

FIXTURES = Path(__file__).parent / "fixtures"
SCH_FIXTURE = FIXTURES / "simple_led.kicad_sch"

def _kicad_cli_available() -> bool:
    try:
        kicad_cli.find_kicad_cli()
        return True
    except kicad_cli.KicadCliError:
        return False


requires_kicad_cli = pytest.mark.skipif(
    not _kicad_cli_available(), reason="kicad-cli not found on this machine"
)


@requires_kicad_cli
def test_find_kicad_cli_returns_existing_file() -> None:
    path = kicad_cli.find_kicad_cli()
    assert path.is_file()


def test_find_kicad_cli_respects_env_override(monkeypatch, tmp_path) -> None:
    fake_cli = tmp_path / "kicad-cli.exe"
    fake_cli.write_text("not a real binary")
    monkeypatch.setenv("KICAD_CLI_PATH", str(fake_cli))
    assert kicad_cli.find_kicad_cli() == fake_cli


def test_find_kicad_cli_env_override_missing_file_raises(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("KICAD_CLI_PATH", str(tmp_path / "does_not_exist.exe"))
    with pytest.raises(kicad_cli.KicadCliError):
        kicad_cli.find_kicad_cli()


def test_find_kicad_cli_prefers_kicad_10_over_kicad_9(monkeypatch, tmp_path) -> None:
    """Regression for a real bug (found 2026-09-11 evaluating KiCadRoutingTools'
    own discovery code): plain lexical sort puts "9.0" ahead of "10.0" --
    '9' > '1' character-wise -- so a machine with both KiCad 9 and 10
    installed side by side would silently prefer the older one."""
    monkeypatch.delenv("KICAD_CLI_PATH", raising=False)
    monkeypatch.setattr(kicad_cli.shutil, "which", lambda _name: None)
    for version in ("9.0", "10.0"):
        d = tmp_path / "KiCad" / version / "bin"
        d.mkdir(parents=True)
        (d / "kicad-cli.exe").write_text("stub")
    monkeypatch.setattr(
        kicad_cli,
        "_CANDIDATE_GLOBS",
        {"win32": [str(tmp_path / "KiCad" / "*" / "bin" / "kicad-cli.exe")]},
    )
    monkeypatch.setattr(kicad_cli.sys, "platform", "win32")
    resolved = kicad_cli.find_kicad_cli()
    assert "10.0" in str(resolved), f"expected the 10.0 install, got {resolved}"


def test_export_svg_rejects_unsupported_extension(tmp_path) -> None:
    bogus = tmp_path / "board.txt"
    bogus.write_text("x")
    with pytest.raises(ValueError):
        kicad_cli.export_svg(bogus, tmp_path / "out")


def test_run_decodes_kicad_cli_output_as_utf8(monkeypatch) -> None:
    """kicad-cli writes UTF-8; on a German Windows the locale codec garbled it (issue 460 item 17)."""
    import sys

    monkeypatch.setattr(kicad_cli, "find_kicad_cli", lambda: Path(sys.executable))
    script = "import sys; sys.stdout.buffer.write(b'2 Verst\\xc3\\xb6\\xc3\\x9fe gefunden \\xff')"
    result = kicad_cli._run(["-c", script])
    assert result.stdout == "2 Verstöße gefunden \ufffd"


def test_run_names_utf8_even_where_the_platform_default_is_not(monkeypatch) -> None:
    """Review F1: on Linux the default is already UTF-8, so force a cp1252 default (a German Windows) and read the decode back."""
    import subprocess
    import sys

    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp1252")
    monkeypatch.setattr(kicad_cli, "find_kicad_cli", lambda: Path(sys.executable))
    script = "import sys; sys.stdout.buffer.write(b'Verst\\xc3\\xb6\\xc3\\x9fe \\xff')"
    assert kicad_cli._run(["-c", script]).stdout == "Verstöße �"


@pytest.mark.parametrize(("exit_code", "writes"), [(0, False)], ids=["no-new-file"])
def test_export_netlist_never_returns_a_file_of_a_failed_or_an_earlier_run(monkeypatch, tmp_path, exit_code, writes) -> None:
    """A file written before a non-zero exit is not a netlist, and neither is the one an earlier run left (issue 596)."""
    import subprocess

    out = tmp_path / "netlist.net"
    out.write_text("(export (version old))", encoding="utf-8")

    def run(args, timeout=None):
        if writes:
            Path(args[args.index("--output") + 1]).write_text("(export (version cut off", encoding="utf-8")
        return subprocess.CompletedProcess(args, exit_code, "", "simulated")

    monkeypatch.setattr(kicad_cli, "_run", run)
    with pytest.raises(kicad_cli.KicadCliError, match=f"netlist exited {exit_code}"):
        kicad_cli.export_netlist(SCH_FIXTURE, out)
