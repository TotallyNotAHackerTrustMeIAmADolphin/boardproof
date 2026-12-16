"""Tests for src/boardproof/kicad_cli.py, run against a real kicad-cli install."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli

FIXTURES = Path(__file__).parent / "fixtures"
PCB_FIXTURE = FIXTURES / "simple_led.kicad_pcb"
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


@requires_kicad_cli
def test_run_drc_returns_parsed_json_report() -> None:
    report = kicad_cli.run_drc(PCB_FIXTURE)
    assert "violations" in report
    assert isinstance(report["violations"], list)


@requires_kicad_cli
def test_run_erc_returns_parsed_json_report() -> None:
    report = kicad_cli.run_erc(SCH_FIXTURE)
    assert "sheets" in report


@requires_kicad_cli
def test_export_svg_pcb_produces_layer_files(tmp_path) -> None:
    out_dir = kicad_cli.export_svg(PCB_FIXTURE, tmp_path / "pcb_svg")
    files = list(out_dir.glob("*.svg"))
    assert files, "expected at least one layer SVG to be produced"


@requires_kicad_cli
def test_export_svg_schematic_produces_a_file(tmp_path) -> None:
    out_dir = kicad_cli.export_svg(SCH_FIXTURE, tmp_path / "sch_svg")
    files = list(out_dir.glob("*.svg"))
    assert files, "expected at least one schematic SVG to be produced"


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


_SPAWNERS = ("run", "Popen", "check_output", "check_call", "call")


def _subprocess_callables(tree) -> set[str]:
    """Issue 502: every spelling of a subprocess spawner in a module, aliases and from-imports included."""
    import ast

    names = {f"subprocess.{f}" for f in _SPAWNERS}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {f"{a.asname}.{f}" for a in node.names if a.name == "subprocess" and a.asname for f in _SPAWNERS}
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            names |= {a.asname or a.name for a in node.names if a.name in _SPAWNERS}
    return names


def test_the_guard_sees_every_spelling_of_a_subprocess_call() -> None:
    import ast

    tree = ast.parse("import subprocess as sp\nfrom subprocess import Popen as P, check_output\n")
    got = _subprocess_callables(tree)
    assert {"subprocess.run", "subprocess.Popen", "sp.run", "sp.check_output", "P", "check_output"} <= got


@pytest.mark.parametrize(("module", "function"), [
    ("schematic_import.py", "_kicad_cli_export"),
    ("part_adoption.py", "kicad_cli_render"),
    ("toolsets/simulation.py", "export_spice_netlist"),
    ("toolsets/simulation.py", "run_spice_simulation"),  # ngspice (review B1)
    ("board_rules.py", "_cli_version"),
    ("rung_backends.py", "tool_versions"),
    ("toolsets/manufacturing.py", "kikit_version"),  # KiKit (issue 497)
    ("toolsets/manufacturing.py", "panelize_board"),
])
def test_kicad_cli_calls_outside_run_decode_utf8_too(module, function) -> None:
    """Review F2: these call kicad-cli without _run, so each names UTF-8 with errors=replace itself (issue 460 item 17)."""
    import ast

    import boardproof

    tree = ast.parse((Path(boardproof.__file__).parent / module).read_text(encoding="utf-8"))
    func = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == function)
    calls = [n for n in ast.walk(func) if isinstance(n, ast.Call) and ast.unparse(n.func) in _subprocess_callables(tree)]
    assert calls, f"no subprocess call in {function}"
    for call in calls:
        kw = {k.arg: ast.unparse(k.value) for k in call.keywords}
        assert (kw.get("encoding"), kw.get("errors")) == ("'utf-8'", "'replace'"), (function, kw)
