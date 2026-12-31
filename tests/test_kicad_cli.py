"""Tests for src/boardproof/kicad_cli.py, run against a real kicad-cli install."""

from __future__ import annotations

import json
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
def test_run_drc_reports_warnings_and_refills_only_when_asked(tmp_path) -> None:
    """The GND pads are joined by a zone the file holds without a fill. Two tracks end in the air, which KiCad
    calls a warning; the project excludes the second one. Both are in every report: without --severity-all
    kicad-cli leaves out what is excluded. The board file is read only, refill or not (issue 596)."""
    from boardproof import write_layer
    from tests.test_pour_step import FULL, add_nodes, build_board

    board = build_board(tmp_path / "proj")
    add_nodes(board, [
        '(zone (net 3) (net_name "GND") (layer "F.Cu") (uuid "00000000-0000-4000-8000-000000005921") '
        "(hatch edge 0.5) (connect_pads yes (clearance 0.2)) (min_thickness 0.1) "
        "(fill yes (thermal_gap 0.2) (thermal_bridge_width 0.2)) "
        f"(polygon (pts {' '.join(f'(xy {x} {y})' for x, y in FULL)})))",
        '(segment (start 141 86.23) (end 141 82) (width 0.25) (layer "B.Cu") (net 1) '
        '(uuid "00000000-0000-4000-8000-000000005922"))',
        '(segment (start 141 86.23) (end 138 86.23) (width 0.25) (layer "B.Cu") (net 1) '
        '(uuid "00000000-0000-4000-8000-000000005923"))',
    ])
    project = board.with_suffix(".kicad_pro")
    settings = json.loads(project.read_text(encoding="utf-8"))
    settings["board"]["design_settings"]["drc_exclusions"] = [
        "track_dangling|138000000|86230000|00000000-0000-4000-8000-000000005923|00000000-0000-0000-0000-000000000000"
    ]
    write_layer.save_project(settings, project)
    before = board.read_bytes()
    as_stored, refilled = kicad_cli.run_drc(board), kicad_cli.run_drc(board, refill_zones=True)

    def gnd_items(report: dict) -> list[dict]:
        return [u for u in report["unconnected_items"] if "[GND]" in str(u)]

    assert gnd_items(as_stored) and not gnd_items(refilled)
    for report in (as_stored, refilled):
        dangling = [(v["severity"], v.get("excluded", False)) for v in report["violations"] if v["type"] == "track_dangling"]
        assert sorted(dangling) == [("warning", False), ("warning", True)]
    assert board.read_bytes() == before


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
    assert kicad_cli.locate_kicad_cli() == fake_cli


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
    resolved = kicad_cli.locate_kicad_cli()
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


@pytest.mark.parametrize(("exit_code", "writes"), [(3, True), (0, False)], ids=["non-zero-exit", "no-new-file"])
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
