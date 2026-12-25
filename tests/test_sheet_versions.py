"""The file version of new sheets and new projects, and what a tool writes into a sheet of an older version (GitHub issue 679).

KiCad 9.0.9 exports the netlist of a root at 20250114 with a child at 20260306 without an error and without the parts of the child
(measured once with its own kicad-cli, docs/ARCHITECTURE.md). It is not installed here, so these tests check the version tokens.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string

from boardproof import sheet_authoring, sheet_editing, sheet_tree, symbol_version, write_layer
from boardproof.toolsets import library as library_toolset
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests.test_refresh_lib_symbols import _tools
from tests.test_schematic_import import _kicad_cli_available

real = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")
KICAD6, KICAD8, KICAD9, KICAD10 = 20211123, 20231120, 20250114, 20260306
FLAGS = ["exclude_from_sim", "in_bom", "on_board", "dnp"]
PIN = [{"name": "X", "direction": "input"}]


def _project(folder: Path, version: int | None = None) -> Path:
    root = Path(project_toolset._project_create(str(folder), "demo")["schematic_path"])
    if version is not None:
        _set_version(root, version)
    return root


def _set_version(sch: Path, version: int) -> None:
    root = write_layer.load(sch)
    write_layer.set_number(root.find_children("version")[0], 0, version)
    write_layer.save(root, sch)


def _version(sch: Path) -> int:
    return write_layer.load(sch).find_children("version")[0].get_int(0)


def _with_child(root: Path) -> tuple[Path, dict, dict]:
    made = _tools()["create_sheets"](str(root), [{"file": "sub.kicad_sch"}])
    assert made["status"] == "ok", made
    added = _tools()["add_sheet_symbols"](str(root), [{"file": "sub.kicad_sch", "x": 50.8, "y": 50.8, "pins": PIN}])
    assert added["status"] == "ok", added
    return root.parent / "sub.kicad_sch", made, added


def _names(node: SExp) -> list[str]:
    return [c.name for c in node.children if not c.is_atom]


@real
def test_the_parts_of_a_new_sheet_are_in_the_netlist_of_an_older_project(tmp_path: Path) -> None:
    root = _project(tmp_path / "p", KICAD9)
    child, made, added = _with_child(root)
    assert made["file_version"] == KICAD9 and "needs_kicad" not in added
    assert _tools()["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1"}])["status"] == "ok"
    assert (_version(root), _version(child)) == (KICAD9, KICAD9)  # KiCad 9 reads both files, so its netlist has R1 as this one has
    assert [c["ref"] for c in sheet_tree.netlist_components(root)] == ["R1"]
    opened = project_toolset._project_open(str(root.parent))
    assert opened["sheets"] == ["demo.kicad_sch", "sub.kicad_sch"]
    assert "sheets_of_other_version" not in opened and "sheets_with_newer_symbols" not in opened

    _set_version(child, KICAD10)
    found = project_toolset._project_open(str(root.parent))["sheets_of_other_version"]
    assert found["root_file_version"] == KICAD9 and found["sheets"] == [{"sheet": "sub.kicad_sch", "file_version": KICAD10}]


@real
def test_a_sheet_symbol_in_a_root_of_kicad_6_leaves_out_what_came_later(tmp_path: Path) -> None:
    root = _project(tmp_path / "p", KICAD6)
    child, _made, added = _with_child(root)
    assert added["needs_kicad"].startswith("KiCad 7") and "KiCad 6 no longer opens demo.kicad_sch" in added["needs_kicad"]
    assert "generator_version" not in _names(write_layer.load(child)) and _version(child) == KICAD6
    sheet = write_layer.load(root).find_children("sheet")[0]
    assert not {*FLAGS} & {*_names(sheet)} and sheet.find_children("fields_autoplaced")[0].children == []


@pytest.mark.parametrize(("version", "flags", "autoplaced"), [
    (20231119, [], []), (KICAD8, [], ["yes"]), (20240601, [], ["yes"]), (20240602, FLAGS, ["yes"]), (KICAD10, FLAGS, ["yes"])])
def test_the_tokens_of_a_sheet_symbol_follow_the_parents_version(version: int, flags: list[str], autoplaced: list[str]) -> None:
    plan = {"name": "Sub", "x": 0, "y": 0, "width": 25.4, "height": 25.4, "pins": []}
    node = sheet_authoring.sheet_node(plan, "sub.kicad_sch", "demo", [("/a", "2")], version)
    assert [n for n in _names(node) if n in FLAGS] == flags
    assert [c.value for c in node.find_children("fields_autoplaced")[0].children] == autoplaced
    assert ("generator_version" in _names(sheet_authoring.empty_sheet("t", version))) is (version >= KICAD8)


def _library(folder: Path, name: str, version: int, extra: str = "") -> Path:
    """A library whose symbol A has ``~`` as Datasheet and as pin name."""
    font = "(effects (font (size 1.27 1.27)))"
    file = folder / f"{name}.kicad_sym"
    write_layer.save(parse_string(
        f'(kicad_symbol_lib (version {version}) (generator "test") (symbol "A" (property "Reference" "U" (at 0 0 0)) (property "Value" "A" (at 0 0 0)) '
        f'(property "Footprint" "" (at 0 0 0)) (property "Datasheet" "~" (at 0 0 0)) (property "Description" "" (at 0 0 0)) '
        f'(symbol "A_1_1" (pin passive line (at 0 2.54 270) (length 1.27) (name "~" {font}) (number "1" {font}))) {extra}))'), file)
    assert library_toolset._register_one(folder, file, "sym", name)["status"] == "ok"
    return file


def _texts(sch: Path, name: str, ref: str) -> tuple[str, str, str]:
    """Datasheet and pin name of the copy of ``name:A``, and the Datasheet of the placed ``ref``."""
    root = write_layer.load(sch)
    copy = next(e for e in root.find_children("lib_symbols")[0].find_children("symbol") if e.get_string(0) == f"{name}:A")
    placed = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == ref)
    pin = copy.find_children("symbol")[0].find_children("pin")[0]
    return (sheet_editing._property(copy, "Datasheet").get_string(1), pin.find_children("name")[0].get_string(0), sheet_editing._property(placed, "Datasheet").get_string(1))


@real
def test_a_new_project_is_of_kicad_10_and_takes_symbols_of_older_libraries(tmp_path: Path) -> None:
    made = project_toolset._project_create(str(tmp_path / "p"), "demo")
    sch = Path(made["schematic_path"])
    assert _version(sch) == KICAD10 and made["needs_kicad"].startswith("KiCad 10") and str(KICAD10) in made["needs_kicad"]
    _library(sch.parent, "old", 20231120), _library(sch.parent, "new", 20251024)
    out = _tools()["add_symbols"](str(sch), [{"lib_id": f"{n}:A", "x": x, "y": 50.8, "ref": r} for n, x, r in (("old", 50.8, "U1"), ("new", 101.6, "U2"))])
    assert out["status"] == "ok", out
    assert _texts(sch, "old", "U1") == ("", "", "")  # KiCad reads ~ as nothing in a library below 20250318
    assert _texts(sch, "new", "U2") == ("~", "~", "~")  # and as text from it on
    out = _tools()["replace_symbols"](str(sch), [{"reference": "U1", "lib_id": "new:A", "library_fields": True}])
    assert out["ok"] is True and _texts(sch, "new", "U1")[2] == "~", out  # the netlist has the text the library asks for
    _library(sch.parent, "older", 20211014)
    out = _tools()["replace_symbols"](str(sch), [{"reference": "U2", "lib_id": "older:A", "library_fields": True}])
    assert out["ok"] is True, out
    assert _texts(sch, "older", "U2")[:2] == ("", "")
    assert _tools()["add_labels"](str(sch), [{"kind": "power", "text": "power:GND", "x": 152.4, "y": 50.8}])["status"] == "ok"
    power = next(n for n in write_layer.load(sch).children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n).startswith("#PWR"))
    assert "~" not in [p.get_string(1) for p in power.find_children("property")]

    assert "sheets_with_newer_symbols" not in project_toolset._project_open(str(sch.parent))
    _set_version(sch, KICAD8)  # what add_symbols wrote into such a sheet before issue 673; the test libraries hold no token KiCad 8 lacks
    found = project_toolset._project_open(str(sch.parent))["sheets_with_newer_symbols"]
    assert found["sheets"] == [{"sheet": "demo.kicad_sch", "file_version": KICAD8, "symbols": ["power:GND"]}] and "refresh_lib_symbols" in found["note"]


@pytest.mark.parametrize(("symbol", "below"), [
    ('(symbol "A_1_1" (pin passive line (name "~") (number "1")))', 20250318), ('(symbol "A_1_1" (text "~X~"))', 20210606),
    ('(symbol "A_1_2" (pin passive line (name "X") (number "1")))', 20250827), ('(symbol "A_1_1" (arc (start 0 0) (mid 1 1) (end 2 0)))', 20230122)])
def test_a_symbol_that_an_older_file_reads_otherwise_is_one_to_prove(symbol: str, below: int) -> None:
    node = parse_string(f'(symbol "p:A" {symbol})')
    for library, sheet, asked in ((below - 1, below, True), (below, KICAD10, "~X~" in symbol), (below - 2, below - 1, False), (None, KICAD10, True), (KICAD10, KICAD9, False)):
        assert symbol_version.reads_otherwise(node, library, sheet) is asked, (library, sheet)
    assert not symbol_version.reads_otherwise(parse_string('(symbol "p:A" (symbol "A_1_1" (pin passive line (name "X") (number "1"))))'), None, KICAD10)


@real
def test_a_tilde_the_caller_asks_for_is_written_and_checked(tmp_path: Path, monkeypatch) -> None:
    sch = _project(tmp_path / "p")
    out = _tools()["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "~", "footprint": "~"}])
    assert out["status"] == "ok", out
    placed = next(n for n in write_layer.load(sch).children if not n.is_atom and n.name == "symbol")
    assert [sheet_editing._property(placed, name).get_string(1) for name in ("Value", "Footprint", "Datasheet")] == ["~", "~", ""]

    fields = schematic_toolset._apply_library_fields

    def lose_it(root, overrides, old_uuids):
        expected = fields(root, overrides, old_uuids)
        for node in schematic_toolset._new_symbol_nodes(root, old_uuids):
            write_layer.set_string(sheet_editing._property(node, "Footprint"), 1, "")
        return expected

    monkeypatch.setattr(schematic_toolset, "_apply_library_fields", lose_it)
    before = sch.read_bytes()
    out = _tools()["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2", "footprint": "~"}])
    assert out["ok"] is False and out["error"] == "write_not_verified" and "Footprint" in out["reason"], out
    assert sch.read_bytes() == before


@real
def test_an_older_symbol_with_a_second_style_and_hidden_texts_is_taken_as_its_library_draws_it(tmp_path: Path) -> None:
    """KiCad rewrites a hidden text as a field, and two of them get other names when it reads them again (TL072CD of a KiCad demo)."""
    sch = _project(tmp_path / "p")
    hidden = "(effects (font (size 1.27 1.27)) (hide yes))"
    second = f'(symbol "A_1_2" (text "one" (at 0 0 0) {hidden}) (text "two" (at 0 5 0) {hidden}) (circle (center 0 0) (radius 1) (stroke (width 0) (type default)) (fill (type none))))'
    _library(sch.parent, "old", 20231120, second)
    out = _tools()["add_symbols"](str(sch), [{"lib_id": "old:A", "x": 50.8, "y": 50.8, "ref": "U1"}])
    assert out["status"] == "ok", out
    assert _texts(sch, "old", "U1") == ("", "", "")
    copy = write_layer.load(sch).find_children("lib_symbols")[0].find_children("symbol")[0]
    assert [c.value for c in copy.find_children("body_styles")[0].children] == ["demorgan"]
    assert _names(copy.find_children("symbol")[1]) == ["text", "text", "circle"]


def test_project_open_cuts_a_long_list_of_symbols() -> None:
    names = [f"p:S{i}" for i in range(project_toolset.MAX_SYMBOLS_NAMED + 2)]
    root = parse_string(f'(kicad_sch (version {KICAD8}) (lib_symbols {" ".join(f"""(symbol "{n}" (in_pos_files yes))""" for n in names)}))')
    file = Path("/p/demo.kicad_sch")
    tree = sheet_tree.SheetTree(file, (file,), (), (), (), parsed={file: root})
    found = project_toolset._version_findings(tree)["sheets_with_newer_symbols"]["sheets"][0]["symbols"]
    assert found == [*names[:-2], "... and 2 more"]
