"""Ticket 508: a lib_id that does not resolve, although a sheet of the project holds the symbol.

The refusal names the sheet and the way out (register_library_asset, or KiCad's File > Export >
Symbols). Nothing is placed from the sheet's copy. Fixtures are built through the project's tools.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import symbol_libs, write_layer
from boardproof.toolsets import library as library_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests.test_symbol_libs import FIXTURE, _spec, _tools, _write_lib

MARK = "already hold"


def _project(tmp_path: Path, *, nick: str = "vendor", symbol: str = "Rv") -> Path:
    """A project whose sheet has one part of ``nick:symbol`` while no table knows ``nick`` any more."""
    sheet = tmp_path / "proj.kicad_sch"
    shutil.copy(FIXTURE, sheet)
    write_layer.save_project({}, tmp_path / "proj.kicad_pro")
    lib = _write_lib(tmp_path / "orig" / f"{nick}.kicad_sym", symbol)
    assert _tools(library_toolset)["register_library_asset"](str(tmp_path), symbol_lib_path=str(lib))["status"] == "ok"
    placed = _tools(schematic_toolset)["add_symbols"](str(sheet), [_spec(f"{nick}:{symbol}")])
    assert placed["status"] == "ok", placed
    (tmp_path / "sym-lib-table").unlink()
    return sheet


def test_add_symbols_names_the_sheet_and_a_way_out_that_works(tmp_path):
    sheet = _project(tmp_path)
    before = sheet.read_bytes()
    add = _tools(schematic_toolset)["add_symbols"]

    refused = add(str(sheet), [_spec("vendor:Rv", "R91")])

    assert refused["status"] == "incomplete" and sheet.read_bytes() == before, refused
    reason = refused["reason"]
    assert reason.startswith("unknown library nickname 'vendor'")
    for part in (MARK, "proj.kicad_sch", "File > Export > Symbols", "New Library",
                 f"register_library_asset(project_dir='{tmp_path}', symbol_lib_path='{tmp_path / 'vendor.kicad_sym'}', nickname='vendor')"):
        assert part in reason, reason

    # the step the hint names: a library file that holds the symbol, at the path it gives
    shutil.copy(tmp_path / "orig" / "vendor.kicad_sym", tmp_path / "vendor.kicad_sym")
    assert _tools(library_toolset)["register_library_asset"](str(tmp_path), symbol_lib_path=str(tmp_path / "vendor.kicad_sym"), nickname="vendor")["status"] == "ok"
    assert add(str(sheet), [_spec("vendor:Rv", "R91")])["status"] == "ok"


def test_no_hint_without_an_embedded_copy_or_for_one_no_part_uses(tmp_path):
    sheet = _project(tmp_path)
    add = _tools(schematic_toolset)["add_symbols"]
    assert MARK not in add(str(sheet), [_spec("vendor:Other", "R91")])["reason"]
    assert MARK not in add(str(sheet), [_spec("absent:Rv", "R91")])["reason"]
    assert _tools(schematic_toolset)["delete_symbols"](str(sheet), [{"references": ["R90"]}])["status"] == "ok"
    assert MARK not in add(str(sheet), [_spec("vendor:Rv", "R91")])["reason"]


def test_another_sheet_of_the_project_and_the_tools_that_share_the_lookup(tmp_path):
    sheet = _project(tmp_path)
    tools = _tools(schematic_toolset)
    child = tmp_path / "child.kicad_sch"
    assert tools["create_sheets"](str(sheet), [{"file": "child.kicad_sch"}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(sheet), [{"name": "child", "file": "child.kicad_sch", "x": 203.2, "y": 50.8,
                                                    "width": 30.48, "height": 20.32, "pins": [{"name": "X", "direction": "passive"}]}])["status"] == "ok"

    added = tools["add_symbols"](str(child), [_spec("vendor:Rv", "R91")])
    labels = tools["add_labels"](str(child), [{"kind": "power", "text": "vendor:Rv", "x": 101.6, "y": 101.6}])
    replaced = tools["replace_symbols"](str(child), [{"reference": "R1", "lib_id": "vendor:Rv"}])

    for refused in (added, labels):
        assert MARK in refused["reason"] and "proj.kicad_sch" in refused["reason"], refused
    assert replaced["status"] != "ok"  # the child has no R1; the root does
    on_root = tools["replace_symbols"](str(sheet), [{"reference": "R1", "lib_id": "vendor:Rv"}])
    assert on_root["status"] == "ok", on_root  # this sheet's own copy is reused, as before
    derived = _tools(library_toolset)["derive_symbols"](str(tmp_path), [{"lib_id": "vendor:Rv", "name": "Rx", "stacked_pins": {"1": ["3"]}}])
    assert derived["code"] == "lib_unresolved" and MARK in derived["reason"], derived


def test_a_taken_nickname_and_a_symbol_the_library_lacks_get_a_new_library_name(tmp_path):
    sheet = _project(tmp_path)
    lib = _write_lib(tmp_path / "vendor.kicad_sym", "Unrelated")
    assert _tools(library_toolset)["register_library_asset"](str(tmp_path), symbol_lib_path=str(lib))["status"] == "ok"
    root = write_layer.load(sheet)

    hint = symbol_libs.embedded_hint(sheet, ["vendor:Rv"])
    assert "nickname='vendor_vendored'" in hint and "vendor_vendored:Rv" in hint, hint

    child = tmp_path / "child.kicad_sch"
    tools = _tools(schematic_toolset)
    assert tools["create_sheets"](str(sheet), [{"file": "child.kicad_sch"}])["status"] == "ok"
    refused = tools["add_symbols"](str(child), [_spec("vendor:Rv", "R91")])
    assert refused["status"] != "ok" and MARK in refused["reason"], refused
    assert write_layer.load(sheet).to_string() == root.to_string()


def test_no_export_is_offered_when_two_libraries_share_the_symbol_name(tmp_path):
    sheet = _project(tmp_path, symbol="R")  # the fixture also places Device:R

    hint = symbol_libs.embedded_hint(sheet, ["vendor:R"])

    assert "register_library_asset" in hint and "Device:R" in hint, hint
    assert "New Library" not in hint, hint


def _edit(sheet: Path, change) -> None:
    root = write_layer.load(sheet)
    change(root)
    write_layer.save(root, sheet)


def test_no_hint_for_a_copy_that_is_missing_extends_or_is_used_under_another_name(tmp_path):
    sheet = _project(tmp_path)
    original = sheet.read_bytes()
    assert MARK in symbol_libs.embedded_hint(sheet, ["vendor:Rv"])

    def entry_of(root):
        table = root.find_children("lib_symbols")[0]
        return table, next(e for e in table.find_children("symbol") if e.get_string(0) == "vendor:Rv")

    def drop(root):
        table, entry = entry_of(root)
        table.children.remove(entry)

    def extend(root):
        entry_of(root)[1].children.append(parse_string('(extends "Base")'))

    def rename(root):
        part = next(n for n in root.find_children("symbol") if n.find_children("lib_id")[0].get_string(0) == "vendor:Rv")
        part.children.insert(0, parse_string('(lib_name "vendor:Rv_1")'))

    for change in (drop, extend, rename):
        write_layer.save_bytes(original, sheet, verify=lambda tmp: None)
        _edit(sheet, change)
        assert symbol_libs.embedded_hint(sheet, ["vendor:Rv"]) == "", change.__name__


def test_a_registered_library_that_lacks_the_symbol(tmp_path):
    sheet = _project(tmp_path)
    tools = _tools(schematic_toolset)
    child = tmp_path / "child.kicad_sch"
    assert tools["create_sheets"](str(sheet), [{"file": "child.kicad_sch"}])["status"] == "ok"
    assert tools["add_symbols"](str(child), [_spec("Device:R", "R91")])["status"] == "ok"
    lib = _write_lib(tmp_path / "lib" / "vendor.kicad_sym", "Unrelated")
    assert _tools(library_toolset)["register_library_asset"](str(tmp_path), symbol_lib_path=str(lib))["status"] == "ok"

    replaced = tools["replace_symbols"](str(child), [{"reference": "R91", "lib_id": "vendor:Rv"}])
    derived = _tools(library_toolset)["derive_symbols"](str(tmp_path), [{"lib_id": "vendor:Rv", "name": "Rx", "stacked_pins": {"1": ["3"]}}])

    assert replaced["code"] == "lib_unresolved" and MARK in replaced["reason"], replaced
    assert derived["code"] == "symbol_not_found" and MARK in derived["reason"], derived
    assert ".;" not in replaced["reason"] + derived["reason"]


def test_a_symbol_missing_from_kicads_folder_keeps_the_refusal_code(tmp_path, monkeypatch):
    monkeypatch.setattr(symbol_libs, "_global_tables", lambda: [])  # "power" is then left to KiCad's folder
    sheet = tmp_path / "proj.kicad_sch"
    shutil.copy(FIXTURE, sheet)
    write_layer.save_project({}, tmp_path / "proj.kicad_pro")
    lib = _write_lib(tmp_path / "power.kicad_sym", "MyRail")
    assert _tools(library_toolset)["register_library_asset"](str(tmp_path), symbol_lib_path=str(lib))["status"] == "ok"
    tools = _tools(schematic_toolset)
    spec = {"kind": "power", "text": "power:MyRail", "x": 101.6, "y": 101.6}
    assert tools["add_labels"](str(sheet), [spec])["status"] == "ok"
    (tmp_path / "sym-lib-table").unlink()
    child = tmp_path / "child.kicad_sch"
    assert tools["create_sheets"](str(sheet), [{"file": "child.kicad_sch"}])["status"] == "ok"
    before = child.read_bytes()

    labels = tools["add_labels"](str(child), [spec])
    added = tools["add_symbols"](str(child), [_spec("power:MyRail", "#PWR09")])

    assert labels["code"] == "reference_prefix_unknown" and MARK in labels["reason"], labels
    assert added["status"] == "incomplete" and MARK in added["reason"], added
    assert child.read_bytes() == before


@pytest.mark.parametrize(("held", "registered_as"), [("Rv", "other"), ("Unrelated", None)])
def test_a_file_already_in_the_project_is_neither_offered_nor_overwritten(tmp_path, held, registered_as):
    sheet = _project(tmp_path)
    lib = _write_lib(tmp_path / "vendor.kicad_sym", held)
    register = _tools(library_toolset)["register_library_asset"]
    if registered_as:
        assert register(str(tmp_path), symbol_lib_path=str(lib), nickname=registered_as)["status"] == "ok"

    hint = symbol_libs.embedded_hint(sheet, ["vendor:Rv"])

    new = tmp_path / "vendor_vendored.kicad_sym"
    assert f"symbol_lib_path='{new}', nickname='vendor_vendored'" in hint, hint
    shutil.copy(tmp_path / "orig" / "vendor.kicad_sym", new)
    assert register(str(tmp_path), symbol_lib_path=str(new), nickname="vendor_vendored")["status"] == "ok"
    assert _tools(schematic_toolset)["add_symbols"](str(sheet), [_spec("vendor_vendored:Rv", "R91")])["status"] == "ok"


def test_the_hints_of_two_missing_symbols_do_not_run_together(tmp_path, monkeypatch):
    monkeypatch.setattr(symbol_libs, "_global_tables", lambda: [])
    sheet = tmp_path / "proj.kicad_sch"
    shutil.copy(FIXTURE, sheet)
    write_layer.save_project({}, tmp_path / "proj.kicad_pro")
    tools = _tools(schematic_toolset)
    specs = []
    for n, (nick, name) in enumerate((("power", "MyRail"), ("Device", "MyRes"))):
        lib = _write_lib(tmp_path / f"{nick}.kicad_sym", name)
        assert _tools(library_toolset)["register_library_asset"](str(tmp_path), symbol_lib_path=str(lib))["status"] == "ok"
        specs.append(_spec(f"{nick}:{name}", f"R{90 + n}"))
    assert tools["add_symbols"](str(sheet), specs)["status"] == "ok"
    (tmp_path / "sym-lib-table").unlink()
    child = tmp_path / "child.kicad_sch"
    assert tools["create_sheets"](str(sheet), [{"file": "child.kicad_sch"}])["status"] == "ok"

    reason = tools["add_symbols"](str(child), specs)["reason"]

    assert reason.count(MARK) == 2 and ". The sheet(s)" in reason.split(MARK, 1)[1], reason


def test_a_nickname_a_table_holds_is_not_offered_again(tmp_path):
    sheet = _project(tmp_path)
    lib = _write_lib(tmp_path / "sub" / "vendor.kicad_sym", "Rv")
    assert _tools(library_toolset)["register_library_asset"](str(tmp_path), symbol_lib_path=str(lib))["status"] == "ok"
    lib.unlink()  # the row stays, and no file of that name lies in the project folder

    assert "nickname='vendor_vendored'" in symbol_libs.embedded_hint(sheet, ["vendor:Rv"])
