"""With KiCad 11 installed (issue 875): Boardproof says so, prefers KiCad 10 and writes no file of KiCad 11.

KiCad 11 is played by ``tests/_kicad11.py``: it answers ``version`` with 11 and saves in KiCad 11's versions.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from kicad_tools.cli import runner as kicad_tools_runner
from kicad_tools.export.gerber import GerberExporter
from kicad_tools.footprints.library_path import detect_kicad_library_path
from kicad_tools.pcb.footprints import FootprintLibrary
from kicad_tools.schema import PCB
from kicad_tools.schematic import library as kicad_tools_symbol_library
from kicad_tools.schematic.registry import _default_symbol_paths
from kicad_tools.sexp import parse_string

from boardproof import board_outline, kicad_cli, pre_order_check, schematic_import, symbol_libs, verify_board, write_layer
from boardproof.manufacturing_profiles import fab_measure
from boardproof.manufacturing_profiles.registry import get_profile
from boardproof.toolsets import manufacturing, placement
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
    b'(kicad_symbol_lib (version 20251024) (version 20261130))\n', b'\xef\xbb\xbf(kicad_symbol_lib (version 20261130))\n',
], ids=["a second token", "byte order mark"])
def test_a_newer_version_that_is_not_the_first_thing_read_is_still_refused(tmp_path, data):
    path = tmp_path / "f.kicad_sym"
    _refused(path, lambda: write_layer.put_in_place(path, lambda temp: temp.write_bytes(data), expect=None))


@pytest.mark.parametrize("data", [
    b'(kicad_symbol_lib (version "x"))\n', b"not a file of KiCad", b"(kicad_symbol_lib (version 20251024)",
], ids=["no number", "no tree", "cut off"])
def test_a_file_that_proves_nothing_is_left_to_the_other_checks(tmp_path, data):
    path = tmp_path / "f.kicad_sym"
    write_layer.put_in_place(path, lambda temp: temp.write_bytes(data), expect=None)
    assert path.read_bytes() == data


@pytest.mark.parametrize("project", [
    {"meta": {"version": 3}, "board": None}, {"meta": {"version": 3}, "board": {"design_settings": []}},
    {"meta": [], "board": {"design_settings": {"meta": "x"}}}, {"meta": {"version": "4"}}, [],
])
def test_a_project_with_an_odd_section_can_still_be_written(tmp_path, project):
    """KiCad 10 opens a project with an odd section; a tool that could write there before the check still can."""
    path = tmp_path / "p.kicad_pro"
    write_layer.save_project(project, path)
    assert json.loads(path.read_text(encoding="utf-8")) == project


@pytest.mark.parametrize("project", [
    {"meta": {"version": 4}}, {"board": {"design_settings": {"meta": {"version": 4}}}}, {"meta": {"version": 4.0}},
    {"meta": {"version": 4}, "board": None},
])
def test_no_newer_project_file_is_written(tmp_path, project):
    path = tmp_path / "p.kicad_pro"
    _refused(path, lambda: write_layer.save_project(project, path))


def test_a_newer_project_file_behind_a_byte_order_mark_is_not_written(tmp_path):
    path = tmp_path / "p.kicad_pro"
    data = b'\xef\xbb\xbf{"meta": {"version": 4}}'
    _refused(path, lambda: write_layer.put_in_place(path, lambda temp: temp.write_bytes(data), expect=None))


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


def test_kicad_tools_runs_the_kicad_cli_boardproof_uses(tmp_path, monkeypatch):
    """A KiCad 11 earlier on PATH than the KiCad 10 of KICAD_CLI_PATH: kicad_tools must not find it."""
    eleven, ten = _kicad11.make(tmp_path / "11"), _kicad11.make(tmp_path / "10", "10.0.9")
    monkeypatch.setenv("PATH", os.pathsep.join([str(eleven.parent), str(ten.parent), os.environ["PATH"]]))
    monkeypatch.setenv("KICAD_CLI_PATH", str(ten))
    kicad_cli.ensure_kicad_cli_on_path()
    kicad_tools_runner.find_kicad_cli.cache_clear()
    assert kicad_tools_runner.find_kicad_cli() == ten
    assert GerberExporter(_board(tmp_path / "p")).kicad_cli == ten
    assert _kicad11.calls(eleven) == []


def test_kicad_tools_finds_no_kicad_cli_when_ours_is_not_supported(cli11):
    assert kicad_tools_runner.find_kicad_cli() is None
    assert SENTENCE in kicad_tools_runner.kicad_cli_unavailable_message(kicad_tools_runner.locate_kicad_cli())


def test_placement_names_no_footprint_folder_of_kicad_11(tmp_path, monkeypatch):
    _install(tmp_path, monkeypatch, "11.0.0")
    monkeypatch.setattr(placement, "_footprint_dir_checked", False)
    placement._ensure_kicad_footprint_dir_set()
    assert "KICAD_FOOTPRINT_DIR" not in os.environ
    assert schematic_import._installed_footprint_dirs() == []


def test_placement_and_the_import_name_the_footprint_folder_of_kicad_10(tmp_path, monkeypatch):
    share = _install(tmp_path, monkeypatch, "10.0.9")
    monkeypatch.setattr(placement, "_footprint_dir_checked", False)
    assert schematic_import._installed_footprint_dirs() == [share / "footprints"]
    placement._ensure_kicad_footprint_dir_set()
    assert os.environ.pop("KICAD_FOOTPRINT_DIR") == str(share / "footprints")


def test_a_hole_that_is_not_found_says_that_the_libraries_are_left_out(tmp_path, monkeypatch):
    pcb = tmp_path / "b.kicad_pcb"
    write_layer.save_pcb(PCB.create(width=40, height=30, center=False), pcb)  # before KiCad 11 is the one in use
    _install(tmp_path, monkeypatch, "11.0.0")
    result = board_outline.propose_board_outline(
        pcb, {"x": 0, "y": 0, "width": 40, "height": 30}, [{"reference": "H1", "x": 5, "y": 5, "keepout_radius_mm": 3}])
    assert "libraries of that KiCad install are left out" in str(result) and SENTENCE in str(result)


@pytest.mark.parametrize("head", [b"", b" " * 70], ids=["no padding", "padded"])
def test_a_newer_file_behind_blank_bytes_does_not_pass_replace_file(tmp_path, head):
    temp = tmp_path / "t"
    temp.write_bytes(head + b'(kicad_symbol_lib (version 20261130))\n')
    with pytest.raises(write_layer.UnsupportedFileVersionError):
        write_layer.replace_file(temp, tmp_path / "a.kicad_sym")


@pytest.mark.parametrize("says", ["10.0.9", "11.0.0"])
def test_kicad_tools_searches_the_libraries_of_the_supported_install_only(tmp_path, monkeypatch, says):
    share = _install(tmp_path, monkeypatch, says)
    monkeypatch.setattr(kicad_cli, "_user_folder", lambda: tmp_path / "profile")
    supported = says == "10.0.9"
    assert detect_kicad_library_path().footprints_path == (share / "footprints" if supported else None)
    assert FootprintLibrary().library_paths == ([share / "footprints"] if supported else [])
    for found in (_default_symbol_paths(), kicad_tools_symbol_library.get_symbol_search_paths()):
        assert found == ([share / "symbols"] if supported else [])


@pytest.mark.parametrize("says", ["10.0.9", "11.0.0"])
def test_kicad_tools_still_searches_the_users_own_footprint_folders(tmp_path, monkeypatch, says):
    share = _install(tmp_path, monkeypatch, says)
    own = tmp_path / "profile" / ".local" / "share" / "kicad" / "footprints"
    own.mkdir(parents=True)
    monkeypatch.setattr(kicad_cli, "_user_folder", lambda: tmp_path / "profile")
    install = [share / "footprints"] if says == "10.0.9" else []
    assert FootprintLibrary().library_paths == [*install, own]
    assert detect_kicad_library_path().footprints_path == [*install, own][0]


@pytest.mark.skipif(sys.platform == "win32", reason="a symbolic link to a program")
def test_a_linked_mac_app_keeps_its_libraries(tmp_path, monkeypatch):
    app = tmp_path / "KiCad.app" / "Contents"
    exe = _kicad11.make(app / "MacOS", "10.0.9")
    (app / "SharedSupport" / "symbols").mkdir(parents=True)
    link = tmp_path / "bin" / "kicad-cli"
    link.parent.mkdir()
    link.symlink_to(exe)
    monkeypatch.setenv("KICAD_CLI_PATH", str(link))
    monkeypatch.delenv("KICAD_SYMBOL_DIR", raising=False)
    monkeypatch.setattr(kicad_cli, "_user_folder", lambda: tmp_path / "profile")
    assert _default_symbol_paths() == [(app / "SharedSupport" / "symbols").resolve()]


@pytest.mark.parametrize("original", [b"", b"  \n"], ids=["empty", "blank"])
def test_an_empty_original_can_be_put_back_with_replace_file(tmp_path, original):
    temp, path = tmp_path / "t", tmp_path / "a.kicad_sym"
    temp.write_bytes(original)
    write_layer.replace_file(temp, path)
    assert path.read_bytes() == original


def test_the_measured_fab_limits_say_it_in_the_same_words(tmp_path, monkeypatch):
    """The two limits that are measured on KiCad's own plot (issue 864)."""
    pcb = tmp_path / "b.kicad_pcb"
    write_layer.save_pcb(PCB.create(width=40, height=30, center=False), pcb)  # before KiCad 11 is the one in use
    monkeypatch.setenv("KICAD_CLI_PATH", str(_kicad11.make(tmp_path / "cli11")))
    measured = fab_measure.measure(pcb, write_layer.load(pcb), get_profile("jlcpcb").get_rules(2, 1.0, None))
    for check in ("board_size", "mask_dam"):
        verdict, detail = measured[check]
        assert verdict == fab_measure.NOT_PROVEN and detail == kicad_cli.unsupported_in_use()
