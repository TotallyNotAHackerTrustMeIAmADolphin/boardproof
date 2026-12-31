"""With KiCad 11 installed (issue 875): Boardproof says so, prefers KiCad 10 and writes no file of KiCad 11.

KiCad 11 is played by ``tests/_kicad11.py``: it answers ``version`` with 11 and saves in KiCad 11's versions.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import board_outline, kicad_cli, pre_order_check, symbol_libs, verify_board, write_layer
from boardproof.toolsets import manufacturing
from tests import _kicad11

SENTENCE = "is KiCad 11.0.0, which Boardproof does not support yet: install KiCad 10 beside it, or set KICAD_CLI_PATH"


@pytest.fixture
def cli11(tmp_path, monkeypatch) -> Path:
    exe = _kicad11.make(tmp_path / "cli11")
    monkeypatch.setenv("KICAD_CLI_PATH", str(exe))
    return exe


def _board(folder: Path, version: int = 20260206) -> Path:
    """A board file that no test loads with KiCad: only its existence and bytes matter."""
    folder.mkdir(parents=True, exist_ok=True)
    pcb = folder / "b.kicad_pcb"
    pcb.write_bytes(f'(kicad_pcb (version {version}) (generator "x"))\n'.encode())
    return pcb


def _tree(root: str, version: int):
    return parse_string(f'({root} (version {version}) (generator "x"))')


# --------------------------------------------------------------------------- the version of the kicad-cli in use


@pytest.mark.parametrize("says", ["9.0.7", "10.0.9", "10.0.9-1~ubuntu24.04"])
def test_a_supported_version_is_used(tmp_path, says):
    assert kicad_cli.unsupported_reason(_kicad11.make(tmp_path, says)) is None


@pytest.mark.parametrize("says", ["11.0.0", "11.0.0-rc1", "10.99.0-1-gabc", "12.0.0"])
def test_kicad_11_and_its_development_line_are_not_supported(tmp_path, says):
    why = kicad_cli.unsupported_reason(_kicad11.make(tmp_path, says))
    assert why and f"is KiCad {says}, which Boardproof does not support yet" in why


@pytest.mark.parametrize("says", ["", "KiCad", "version 10.0.9", "10"])
def test_an_answer_that_cannot_be_read_counts_as_not_supported(tmp_path, says):
    why = kicad_cli.unsupported_reason(_kicad11.make(tmp_path, says))
    assert why and "could not be read" in why and "set KICAD_CLI_PATH" in why


def test_a_binary_that_does_not_run_counts_as_not_supported(tmp_path):
    exe = tmp_path / "kicad-cli"
    exe.write_bytes(b"\x00 not a program")
    assert "could not be read" in (kicad_cli.unsupported_reason(exe) or "")


def test_the_version_is_asked_once_per_binary(tmp_path):
    exe = _kicad11.make(tmp_path)
    kicad_cli.unsupported_reason(exe)
    kicad_cli.unsupported_reason(exe)
    assert _kicad11.calls(exe) == ["version"]
    _kicad11.make(tmp_path, "10.0.9 again")  # the binary changes: asked again
    assert kicad_cli.unsupported_reason(exe) is None


def test_nothing_but_the_version_is_run_with_kicad_11(cli11):
    with pytest.raises(kicad_cli.UnsupportedKicadError, match="does not support yet"):
        kicad_cli.find_kicad_cli()
    with pytest.raises(kicad_cli.KicadCliError, match="does not support yet"):
        kicad_cli.upgrade_footprint_library(cli11.parent)
    assert kicad_cli.locate_kicad_cli() == cli11
    assert _kicad11.calls(cli11) == ["version"]


# --------------------------------------------------------------------------- which install is taken


def _installs(tmp_path, monkeypatch, *versions: str) -> dict[str, Path]:
    found = {v: _kicad11.make(tmp_path / "KiCad" / v / "bin", f"{v}.0") for v in versions}
    monkeypatch.delenv("KICAD_CLI_PATH", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setitem(kicad_cli._CANDIDATE_GLOBS, sys.platform, [str(tmp_path / "KiCad" / "*" / "bin" / "kicad-cli*")])
    return found


@pytest.mark.parametrize(("installed", "taken"), [
    (("9.0", "10.0", "11.0"), "10.0"), (("9.0", "11.0"), "9.0"), (("11.0", "12.0"), "12.0"), (("11.0",), "11.0"),
])
def test_the_install_folders_give_the_newest_supported_kicad(tmp_path, monkeypatch, installed, taken):
    found = _installs(tmp_path, monkeypatch, *installed)
    assert kicad_cli.locate_kicad_cli() == found[taken]


def test_path_and_the_variable_still_win_over_the_install_folders(tmp_path, monkeypatch):
    found = _installs(tmp_path, monkeypatch, "10.0", "11.0")
    monkeypatch.setattr(shutil, "which", lambda _name: str(found["11.0"]))
    assert kicad_cli.locate_kicad_cli() == found["11.0"]
    monkeypatch.setenv("KICAD_CLI_PATH", str(found["10.0"]))
    assert kicad_cli.locate_kicad_cli() == found["10.0"]


# --------------------------------------------------------------------------- the gate, the order check, the export


def test_verify_board_says_it_first_and_stays_incomplete(tmp_path, cli11):
    pcb = _board(tmp_path / "p")
    result = verify_board.verify_board(pcb, parity="not_applicable", parity_reason="no schematic")
    assert result["verdict"] == "INCOMPLETE"
    assert len(result["incomplete_reasons"]) == 1 and SENTENCE in result["incomplete_reasons"][0]
    assert result["runs"] == 0 and _kicad11.calls(cli11) == ["version"]
    shown = verify_board.tool_answer(result, {}, detail=False, project=pcb.parent)
    assert shown["verdict"] == "INCOMPLETE" and SENTENCE in shown["incomplete_reasons"][0]


def test_the_pre_order_check_says_it_first_and_writes_nothing(tmp_path, cli11):
    pcb = _board(tmp_path / "p")
    result = pre_order_check.run_pre_order_check(pcb, tmp_path / "out", parity="not_applicable", parity_reason="no schematic")
    assert result["status"] == "incomplete" and result["written"] is False
    assert result["order"].startswith("not yet: ") and SENTENCE in result["order"] and SENTENCE in result["reason"]
    assert not (tmp_path / "out").exists() and _kicad11.calls(cli11) == ["version"]


def test_the_export_says_it_and_not_a_zone_refill(tmp_path, cli11):
    result = manufacturing.export_manufacturing_package(_board(tmp_path / "p"), tmp_path / "out")
    assert result["status"] == "incomplete" and SENTENCE in result["reason"] and "zone" not in result["reason"]
    assert not (tmp_path / "out").exists()


def test_a_save_says_it_and_leaves_the_file(tmp_path, cli11):
    pcb = _board(tmp_path / "p")
    before = pcb.read_bytes()
    with pytest.raises(write_layer.WriteLayerError) as refused:
        write_layer.save(_tree("kicad_pcb", 20260206), pcb)
    assert refused.value.code == "kicad_cli_unsupported" and SENTENCE in str(refused.value)
    assert pcb.read_bytes() == before and sorted(p.name for p in pcb.parent.iterdir()) == ["b.kicad_pcb"]


# --------------------------------------------------------------------------- no file of KiCad 11 is written


NEWER = [
    ("kicad_pcb", "kicad_pcb", 20261031), ("kicad_sch", "kicad_sch", 20261130), ("kicad_sym", "kicad_symbol_lib", 20261130),
    ("kicad_mod", "footprint", 20261031), ("kicad_mod", "kicad_footprint_lib", 20260206), ("kicad_sym", "kicad_symbol_lib", 20251025),
]


def _refused(path: Path, write) -> None:
    before = path.read_bytes() if path.exists() else None
    with pytest.raises(write_layer.UnsupportedFileVersionError, match="was not written"):
        write()
    assert (path.read_bytes() if path.exists() else None) == before
    assert not [p for p in path.parent.iterdir() if p.name.endswith(".tmp")]


@pytest.mark.parametrize(("ending", "root", "version"), NEWER)
def test_no_route_of_the_write_layer_writes_a_newer_file(tmp_path, ending, root, version):
    """Whoever made the bytes: a generator, a copy, a tool that runs a kicad-cli of its own."""
    path = tmp_path / f"f.{ending}"
    data = f'({root} (version {version}) (generator "x"))\n'.encode()
    _refused(path, lambda: write_layer.put_in_place(path, lambda temp: temp.write_bytes(data), expect=None))
    temp = tmp_path / "t"
    temp.write_bytes(data)
    with pytest.raises(write_layer.UnsupportedFileVersionError):
        write_layer.replace_file(temp, path)
    assert not path.exists()


@pytest.mark.parametrize("data", [
    b'(kicad_symbol_lib (version 20251024) (version 20261130))\n', b'(kicad_symbol_lib (version "x"))\n', b"not a file of KiCad",
])
def test_a_version_that_cannot_be_read_is_not_written(tmp_path, data):
    path = tmp_path / "f.kicad_sym"
    _refused(path, lambda: write_layer.put_in_place(path, lambda temp: temp.write_bytes(data), expect=None))


@pytest.mark.parametrize("project", [
    {"meta": {"version": 4}}, {"board": {"design_settings": {"meta": {"version": 4}}}}, {"meta": {"version": "3"}},
])
def test_no_newer_project_file_is_written(tmp_path, project):
    path = tmp_path / "p.kicad_pro"
    _refused(path, lambda: write_layer.save_project(project, path))


def test_the_files_of_kicad_10_are_written(tmp_path):
    write_layer.save_project({"meta": {"version": 3}, "board": {"design_settings": {"meta": {"version": 2}}}}, tmp_path / "p.kicad_pro")
    for name, root, version in [("a.kicad_sym", "kicad_symbol_lib", 20251024), ("b.kicad_mod", "footprint", 20260206)]:
        data = f'({root} (version {version}) (generator "x"))\n'.encode()
        write_layer.put_in_place(tmp_path / name, lambda temp, data=data: temp.write_bytes(data), expect=None)
        assert (tmp_path / name).read_bytes() == data


def test_a_put_back_gives_the_bytes_the_call_found(tmp_path):
    path = tmp_path / "a.kicad_sym"
    write_layer.restore(b'(kicad_symbol_lib (version 20261130))\n', path)
    assert path.read_bytes() == b'(kicad_symbol_lib (version 20261130))\n'


@pytest.mark.parametrize("kind", ["fp", "sym"])
def test_what_kicad_11_upgraded_does_not_reach_a_project(tmp_path, cli11, monkeypatch, kind):
    """The stand-in saves in KiCad 11's version. A tool that got round the refusal to run it still cannot store that."""
    monkeypatch.setattr(kicad_cli, "find_kicad_cli", kicad_cli.locate_kicad_cli)
    project = tmp_path / "project"
    project.mkdir()
    if kind == "sym":
        scratch = tmp_path / "s.kicad_sym"
        scratch.write_bytes(b'(kicad_symbol_lib (version 20251024) (generator "x"))\n')
        assert kicad_cli._run(["sym", "upgrade", "--force", str(scratch)]).returncode == 0
        target = project / "lib.kicad_sym"
    else:
        pretty = tmp_path / "s.pretty"
        pretty.mkdir()
        scratch = pretty / "R.kicad_mod"
        scratch.write_bytes(b'(footprint "R" (version 20240108) (generator "x") (layer "F.Cu"))\n')
        kicad_cli.upgrade_footprint_library(pretty)
        target = project / "R.kicad_mod"
    assert any(str(v).encode() in scratch.read_bytes() for v in _kicad11.VERSIONS.values()), "the stand-in saved as 11"
    _refused(target, lambda: write_layer.put_in_place(target, lambda temp: shutil.copyfile(scratch, temp), expect=None))


# --------------------------------------------------------------------------- the libraries of an install of KiCad 11


def _install(tmp_path, monkeypatch, says: str) -> Path:
    exe = _kicad11.make(tmp_path / "install" / "bin", says)
    for kind in ("symbols", "footprints"):
        (tmp_path / "install" / "share" / "kicad" / kind).mkdir(parents=True)
    monkeypatch.setenv("KICAD_CLI_PATH", str(exe))
    for name in [n for n in os.environ if n.endswith(("_SYMBOL_DIR", "_FOOTPRINT_DIR"))]:
        monkeypatch.delenv(name)
    return tmp_path / "install" / "share" / "kicad"


def test_the_stock_folders_of_kicad_10_are_searched(tmp_path, monkeypatch):
    share = _install(tmp_path, monkeypatch, "10.0.9")
    assert symbol_libs.kicad_symbol_dirs() == [share / "symbols"]
    assert board_outline._footprint_dirs() == [share / "footprints"]
    assert kicad_cli.stock_left_out() == ""


def test_the_stock_folders_of_kicad_11_are_left_out_and_it_is_said(tmp_path, monkeypatch):
    _install(tmp_path, monkeypatch, "11.0.0")
    assert symbol_libs.kicad_symbol_dirs() == [] and board_outline._footprint_dirs() == []
    found = symbol_libs.resolve_symbol_libraries(tmp_path / "x.kicad_sch", ["Device:R"])
    assert "libraries of that KiCad install are left out" in found.reason and SENTENCE in found.reason
