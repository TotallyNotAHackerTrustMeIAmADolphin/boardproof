"""propose/confirm_library_removal (src/boardproof/library_removal.py; GitHub issue 696)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import library_removal as lr
from boardproof import sheet_tree, write_layer
from boardproof.toolsets.library import _register_one
from tests._fixture_copy import copy_fixture
from tests.test_copper_width import FIXTURES, board, uid
from tests.test_thermal_via_pad import files

SYMBOL = ('(symbol "{name}" {extends} (property "Reference" "U" (at 0 0 0)) (property "Value" "{name}" (at 0 0 0)) '
          '(property "Footprint" "{footprint}" (at 0 0 0)) (property "ki_fp_filters" "{filters}" (at 0 0 0)) {body})')
BODY = ('(symbol "{name}_1_1" (pin passive line (at 0 0 0) (length 2.54) (name "A" (effects (font (size 1.27 1.27)))) '
        '(number "1" (effects (font (size 1.27 1.27))))))')


def symbol(name: str, footprint: str = "", extends: str = "", filters: str = "") -> str:
    return SYMBOL.format(name=name, footprint=footprint, filters=filters, extends=f'(extends "{extends}")' if extends else "",
                         body="" if extends else BODY.format(name=name.split(":")[-1]))


def footprint(name: str, model: str = "") -> str:
    path = f'(model "{model}" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))' if model else ""
    return (f'(footprint "{name}" (version 20260206) (generator "pcbnew") (generator_version "10.0") (layer "F.Cu") '
            f'(property "Reference" "REF**" (at 0 0 0) (layer "F.SilkS") {uid()}) (property "Value" "{name}" (at 0 0 0) (layer "F.Fab") {uid()}) '
            f'(attr smd) (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") {uid()}) {path})')


def project(tmp_path: Path) -> Path:
    """Library project_parts: symbol OLD with footprint OLD and OLD.step; symbol and footprint KEEP. Nothing uses any of them."""
    pcb = board(tmp_path)
    shutil.copy(FIXTURES / "simple_led.kicad_sch", pcb.parent)
    lib = pcb.parent / "lib"
    pretty = lib / "project_parts.pretty"
    pretty.mkdir(parents=True)
    (lib / "OLD.step").write_text("ISO-10303-21;", encoding="ascii")
    library(pcb, symbol("OLD", "project_parts:OLD"), symbol("KEEP", "project_parts:KEEP"))
    write_layer.save(parse_string(footprint("OLD", "${KIPRJMOD}/lib/OLD.step")), pretty / "OLD.kicad_mod")
    write_layer.save(parse_string(footprint("KEEP")), pretty / "KEEP.kicad_mod")
    for path, kind in ((pretty, "fp"), (lib / "project_parts.kicad_sym", "sym")):
        assert _register_one(pcb.parent, path, kind, "project_parts")["status"] != "error"
    return pcb


def library(pcb: Path, *symbols: str, name: str = "project_parts") -> None:
    text = f'(kicad_symbol_lib (version 20251024) (generator "kicad_symbol_editor") (generator_version "10.0") {" ".join(symbols)})'
    write_layer.save(parse_string(text), pcb.parent / "lib" / f"{name}.kicad_sym")


def edit(path: Path, change) -> None:
    root = write_layer.load(path)
    change(root)
    write_layer.save(root, path)


def save_text(path: Path, text: str) -> None:
    write_layer.save_bytes(text.encode(), path, verify=lambda _temp: None)


def table(folder: Path, name: str, uri: str) -> None:
    save_text(folder / "fp-lib-table", f'(fp_lib_table\n  (version 7)\n  (lib (name "{name}")(type "KiCad")(uri "{uri}")(options "")(descr ""))\n)\n')


def propose(pcb: Path, tmp_path: Path, symbols=("OLD",), footprints=("OLD",), **kw) -> dict:
    return lr.propose_library_removal(pcb, list(symbols), list(footprints), output_dir=tmp_path / "out", **kw)


def names(found: dict) -> tuple[list, list, list]:
    remove = found["remove"]
    return remove["symbols"], [r["footprint"] for r in remove["footprints"]], remove["models"]


def reasons(found: dict) -> str:
    return json.dumps([found["kept"], found["not_read"]])


def test_a_symbol_its_footprint_and_its_model_go_and_nothing_else(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    before = files(pcb.parent)
    found = propose(pcb, tmp_path)
    assert found["status"] == "proposed", found
    assert names(found) == (["OLD"], ["OLD"], ["lib/OLD.step"]) and found["kept"] == [] and found["not_read"] == []
    assert found["searched"]["boards"] == ["simple_led.kicad_pcb"] and found["searched"]["sheets"] == ["simple_led.kicad_sch"]
    result = lr.confirm_library_removal(pcb, found["revision_token"])
    assert result["status"] == "written", result
    new = Path(result["output_pcb"]).parent
    after = files(new)
    assert set(before) - set(after) == {"lib/project_parts.pretty/OLD.kicad_mod", "lib/OLD.step"} and not set(after) - set(before)
    assert {n for n in after if after[n] != before[n]} == {"lib/project_parts.kicad_sym"} and files(pcb.parent) == before
    old, left = (write_layer.load(d / "lib/project_parts.kicad_sym").children for d in (pcb.parent, new))
    assert [write_layer.serialise(n) for n in left] == [write_layer.serialise(n) for n in old if n.name != "symbol" or n.get_string(0) != "OLD"]
    assert lr.confirm_library_removal(pcb, found["revision_token"])["status"] == "error"


def test_the_last_symbol_of_a_library_can_go(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    found = propose(pcb, tmp_path, ("OLD", "KEEP"), ("OLD", "KEEP"))
    result = lr.confirm_library_removal(pcb, found["revision_token"])
    assert result["status"] == "written", result
    assert (Path(result["output_pcb"]).parent / "lib/project_parts.pretty").is_dir()


def _place(root, **change) -> None:
    """A copy of the first placed symbol, with another lib_id, Footprint field or instance content."""
    node = parse_string(write_layer.serialise(next(c for c in root.children if c.name == "symbol"), compact=True))
    if "lib_id" in change:
        write_layer.set_string(node.find("lib_id"), 0, change["lib_id"])
    if "footprint" in change:
        write_layer.set_string(next(p for p in node.find_children("property") if p.get_string(0) == "Footprint"), 1, change["footprint"])
    if "instance" in change:
        node.find("path").append(parse_string(change["instance"]))
    if "field" in change:
        node.append(parse_string(f'(property "Alternative" "{change["field"]}" (at 0 0 0))'))
    root.append(node)


SHEET_USES = {
    "lib_id": {"lib_id": "project_parts:OLD"},
    "lib_id in another case": {"lib_id": "Project_Parts:old"},
    "Footprint field": {"footprint": "project_parts:OLD"},
    "Footprint field without a library": {"footprint": "old"},
    "Footprint field with a variable": {"footprint": "project_parts:${SIZE}"},
    "a nickname no table knows": {"footprint": "somewhere:OLD"},
    "variant": {"instance": '(variant (name "B") (field (name "Footprint") (value "project_parts:OLD")))'},
    "another field": {"field": "or project_parts:OLD if short"},
}


@pytest.mark.parametrize("where", SHEET_USES)
def test_a_name_in_a_sheet_keeps_the_entry(tmp_path: Path, where: str) -> None:
    pcb = project(tmp_path)
    edit(pcb.with_suffix(".kicad_sch"), lambda root: _place(root, **SHEET_USES[where]))
    found = propose(pcb, tmp_path)
    kind = 0 if "lib_id" in where else 1
    assert names(found)[kind] == [], found
    if kind == 0:
        assert names(found) == ([], [], [])  # the symbol stays, and with it the footprint it names, and the model
    assert "simple_led.kicad_sch" in reasons(found)


@pytest.mark.parametrize("sheet", ["orphan.kicad_sch", "old/orphan.kicad_sch"])
def test_a_use_in_a_sheet_outside_the_tree_keeps_the_entry(tmp_path: Path, sheet: str) -> None:
    """Issue 731: no sheet refers to this one, and it alone names the entry."""
    pcb = project(tmp_path)
    orphan = pcb.parent / sheet
    orphan.parent.mkdir(exist_ok=True)
    shutil.copy(pcb.with_suffix(".kicad_sch"), orphan)
    assert names(propose(pcb, tmp_path)) == (["OLD"], ["OLD"], ["lib/OLD.step"])  # the copy alone keeps nothing
    edit(orphan, lambda root: _place(root, lib_id="project_parts:OLD"))
    assert sheet_tree.walk(pcb.with_suffix(".kicad_sch")).unreferenced == (sheet,)
    found = propose(pcb, tmp_path)
    assert names(found) == ([], [], []) and sheet in reasons(found), found


def test_an_embedded_symbol_and_its_exact_filter_count_and_a_wildcard_is_listed(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    sheet = pcb.with_suffix(".kicad_sch")
    edit(sheet, lambda root: root.find("lib_symbols").append(parse_string(symbol("Other:X", filters="O?D* KEEP"))))
    found = propose(pcb, tmp_path, ("OLD",), ("OLD", "KEEP"))
    assert names(found) == (["OLD"], ["OLD"], ["lib/OLD.step"]) and "O?D*" in found["filters_that_select"]["OLD"]
    assert "a footprint filter is 'KEEP'" in reasons(found)
    edit(sheet, lambda root: root.find("lib_symbols").append(parse_string(symbol("project_parts:OLD"))))
    assert names(propose(pcb, tmp_path)) == ([], [], [])  # embedded and not placed: the symbol stays, and with it what it names


def test_another_library_entry_keeps_it(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    library(pcb, symbol("OLD", "project_parts:OLD"), symbol("KEEP", extends="OLD"))
    found = propose(pcb, tmp_path)
    assert names(found) == ([], [], []) and "extends" in reasons(found)
    assert names(propose(pcb, tmp_path, ("OLD", "KEEP")))[0] == ["KEEP", "OLD"]
    library(pcb, symbol("OLD"))
    library(pcb, symbol("X", "project_parts:OLD"), name="more")  # in no table
    found = propose(pcb, tmp_path)
    assert names(found) == (["OLD"], [], []) and "lib/more.kicad_sym" in reasons(found)


def test_another_board_and_another_nickname(tmp_path: Path) -> None:
    """A second project in a subfolder: its own table gives the library another nickname."""
    pcb = project(tmp_path)
    sub = pcb.parent / "sub"
    sub.mkdir()
    table(sub, "Mine", "${KIPRJMOD}/../lib/project_parts.pretty")
    root = write_layer.load(pcb)
    root.append(parse_string(f'(footprint "mine:OLD" (layer "F.Cu") {uid()} (at 100 80) (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS") {uid()}))'))
    write_layer.save(root, sub / "second.kicad_pcb")
    found = propose(pcb, tmp_path)
    assert names(found) == (["OLD"], [], []) and "sub/second.kicad_pcb" in reasons(found)


def test_a_symbol_library_beside_the_board_without_a_footprint_library(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    (pcb.parent / "lib/project_parts.kicad_sym").rename(pcb.parent / "own.kicad_sym")
    shutil.rmtree(pcb.parent / "lib")
    for table_name in ("sym-lib-table", "fp-lib-table"):
        (pcb.parent / table_name).unlink()
    found = propose(pcb, tmp_path, ("OLD",), (), library_name="own", library_dir=".")
    assert names(found) == (["OLD"], [], []), found
    assert lr.confirm_library_removal(pcb, found["revision_token"])["status"] == "written"


def test_a_proven_other_library_is_no_use(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    other = pcb.parent / "lib" / "other.pretty"
    other.mkdir()
    write_layer.save(parse_string(footprint("OLD")), other / "OLD.kicad_mod")
    assert _register_one(pcb.parent, other, "fp", "other")["status"] != "error"
    edit(pcb.with_suffix(".kicad_sch"), lambda root: _place(root, footprint="other:OLD"))
    assert names(propose(pcb, tmp_path))[1] == ["OLD"]
    table(pcb.parent, "Old_Stock", "${KICAD6_FOOTPRINT_DIR}/Old_Stock.pretty")  # KiCad's own library, by the variable of an older version
    edit(pcb.with_suffix(".kicad_sch"), lambda root: _place(root, footprint="Old_Stock:OLD"))
    found = propose(pcb, tmp_path)
    assert names(found)[1] == [] and "other:OLD" in reasons(found) and "Old_Stock" not in reasons(found) and found["not_read"] == []


@pytest.mark.parametrize("path", ["${KIPRJMOD}/lib/OLD.step", "lib/old.STEP", "${MODELS}/OLD.wrl", "${KIPRJMOD}/lib/${NAME}.step"])
def test_a_model_that_something_else_names_stays(tmp_path: Path, path: str) -> None:
    pcb = project(tmp_path)
    write_layer.save(parse_string(footprint("KEEP", path)), pcb.parent / "lib/project_parts.pretty/KEEP.kicad_mod")
    found = propose(pcb, tmp_path)
    assert names(found) == (["OLD"], ["OLD"], []) and "KEEP.kicad_mod" in reasons(found)
    result = lr.confirm_library_removal(pcb, found["revision_token"])
    assert (Path(result["output_pcb"]).parent / "lib/OLD.step").is_file()


@pytest.mark.parametrize("path", ["${KIPRJMOD}/../shared.step", "${KIPRJMOD}/lib/link.step", "${KIPRJMOD}/simple_led.kicad_sch", "${KIPRJMOD}/lib/gone.step"])
def test_a_model_that_is_no_model_file_of_the_project_stays(tmp_path: Path, path: str) -> None:
    pcb = project(tmp_path)
    (pcb.parent.parent / "shared.step").write_text("x")
    (pcb.parent / "lib/link.step").symlink_to(pcb.parent.parent / "shared.step")
    write_layer.save(parse_string(footprint("OLD", path)), pcb.parent / "lib/project_parts.pretty/OLD.kicad_mod")
    found = propose(pcb, tmp_path)
    assert names(found) == (["OLD"], ["OLD"], []) and [k["kind"] for k in found["kept"]] == ["model"]


def _missing_sub_sheet(pcb: Path) -> None:
    edit(pcb.with_suffix(".kicad_sch"), lambda root: root.append(parse_string(
        f'(sheet (at 10 10) (size 10 10) {uid()} (property "Sheetname" "s" (at 0 0 0)) (property "Sheetfile" "gone.kicad_sch" (at 0 0 0)))')))


UNREADABLE = {
    "a missing sub-sheet": _missing_sub_sheet,
    "a broken board": lambda pcb: shutil.copy(pcb.parent / "lib/OLD.step", pcb.parent / "b.kicad_pcb"),
    "a table row without its library": lambda pcb: table(pcb.parent, "x", "${NOWHERE}/x.pretty"),
    "no sheet": lambda pcb: pcb.with_suffix(".kicad_sch").unlink(),
}


@pytest.mark.parametrize("what", UNREADABLE)
def test_what_cannot_be_read_keeps_everything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str) -> None:
    pcb = project(tmp_path)
    monkeypatch.setattr(write_layer, "parse_check", lambda *_a, **_k: [])
    UNREADABLE[what](pcb)
    found = propose(pcb, tmp_path)
    assert found["status"] == "incomplete" and names(found) == ([], [], []) and found["not_read"], found


def test_a_sheet_outside_the_folder_and_a_text_file_are_read(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    outside = tmp_path / "outside.kicad_sch"
    root = write_layer.load(pcb.with_suffix(".kicad_sch"))
    _place(root, footprint="project_parts:OLD")
    write_layer.save(root, outside)
    edit(pcb.with_suffix(".kicad_sch"), lambda root: root.append(parse_string(
        f'(sheet (at 10 10) (size 10 10) {uid()} (property "Sheetname" "s" (at 0 0 0)) (property "Sheetfile" "../outside.kicad_sch" (at 0 0 0)))')))
    found = propose(pcb, tmp_path)
    assert names(found) == (["OLD"], [], []) and "outside.kicad_sch" in reasons(found)
    (tmp_path / "b").mkdir()
    pcb = project(tmp_path / "b")
    save_text(pcb.with_suffix(".kicad_dru"), "(version 1)\n(rule a (condition \"A.Library_Link == 'project_parts:old'\") (constraint clearance (min 1mm)))\n")
    assert names(propose(pcb, tmp_path)) == ([], [], [])


def test_every_change_since_the_proposal_refuses(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    (pcb.parent / "sub").mkdir()
    for change in (lambda: (pcb.parent / "lib/OLD.step").write_text("other"),
                   lambda: shutil.copy(pcb, pcb.parent / "second.kicad_pcb"),
                   lambda: shutil.copy(pcb.with_suffix(".kicad_sch"), pcb.parent / "sub/new.kicad_sch")):
        found = propose(pcb, tmp_path)
        assert found["status"] == "proposed"
        change()
        result = lr.confirm_library_removal(pcb, found["revision_token"])
        assert "changed since" in result["reason"] and not (tmp_path / "out").exists()


def test_a_changed_file_outside_the_folder_and_a_copy_that_differs_refuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = project(tmp_path)
    outside = tmp_path / "outside.kicad_sch"
    shutil.copy(pcb.with_suffix(".kicad_sch"), outside)
    _sheet(pcb, "../outside.kicad_sch")
    found = propose(pcb, tmp_path)
    assert found["status"] == "proposed", found
    edit(outside, lambda root: _place(root, lib_id="Other:X"))
    assert "changed since" in lr.confirm_library_removal(pcb, found["revision_token"])["reason"]
    found, copy_project = propose(pcb, tmp_path), lr.checkpoint.copy_project

    def other(src: Path, dest: Path, **kw) -> Path:
        out = copy_project(src, dest, **kw)
        (dest / "lib/OLD.step").write_text("written while the copy was made")
        return out

    monkeypatch.setattr(lr.checkpoint, "copy_project", other)
    assert "changed since" in lr.confirm_library_removal(pcb, found["revision_token"])["reason"] and not (tmp_path / "out").exists()


# --- review 1 ---------------------------------------------------------------------------------------


def _sheet(pcb: Path, file: str) -> None:
    edit(pcb.with_suffix(".kicad_sch"), lambda root: root.append(parse_string(
        f'(sheet (at 10 10) (size 10 10) {uid()} (property "Sheetname" "s" (at 0 0 0)) (property "Sheetfile" "{file}" (at 0 0 0)))')))


def symbol_table(folder: Path, name: str, uri: str) -> None:
    save_text(folder / "sym-lib-table", f'(sym_lib_table\n  (version 7)\n  (lib (name "{name}")(type "KiCad")(uri "{uri}")(options "")(descr ""))\n)\n')


def test_a_symbol_library_that_is_a_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B1: KiCad reads a folder of .kicad_sym files as one library; its symbols extend each other across files."""
    pcb = project(tmp_path)
    symbol_table(pcb.parent, "parts", "${KIPRJMOD}/lib")
    assert names(propose(pcb, tmp_path))[0] == ["OLD"]
    child = pcb.parent / "lib/child.kicad_sym"
    with monkeypatch.context() as patch:  # kicad-cli loads the file alone, without the folder that holds the parent
        patch.setattr(write_layer, "parse_check", lambda *_a, **_k: [])
        library(pcb, symbol("CHILD", extends="OLD"), name="child")
    assert names(propose(pcb, tmp_path)) == ([], [], [])
    child.unlink()
    edit(pcb.with_suffix(".kicad_sch"), lambda root: _place(root, lib_id="parts:OLD"))
    assert names(propose(pcb, tmp_path)) == ([], [], [])


def test_the_table_of_a_second_project_does_not_speak_for_the_first(tmp_path: Path) -> None:
    """B2: the first project has no table; the one in sub declares the same nickname for its own library."""
    pcb = project(tmp_path)
    for name in ("sym-lib-table", "fp-lib-table"):
        (pcb.parent / name).unlink()
    edit(pcb.with_suffix(".kicad_sch"), lambda root: _place(root, lib_id="project_parts:OLD", footprint="project_parts:OLD"))
    copy_fixture(pcb.parent / "lib", pcb.parent / "sub/lib")
    table(pcb.parent / "sub", "project_parts", "${KIPRJMOD}/lib/project_parts.pretty")
    symbol_table(pcb.parent / "sub", "project_parts", "${KIPRJMOD}/lib/project_parts.kicad_sym")
    assert names(propose(pcb, tmp_path)) == ([], [], [])


def test_a_board_in_the_footprint_folder_is_not_the_footprint(tmp_path: Path) -> None:
    """B3."""
    pcb = project(tmp_path)
    root = write_layer.load(pcb)
    root.append(parse_string(f'(footprint "project_parts:OLD" (layer "F.Cu") {uid()} (at 100 80) (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS") {uid()}))'))
    write_layer.save(root, pcb.parent / "lib/project_parts.pretty/OLD.kicad_pcb")
    assert names(propose(pcb, tmp_path)) == (["OLD"], [], [])


@pytest.mark.parametrize(("own", "used"), [("OLD ", "project_parts:OLD "), ("U\u0308", "project_parts:\u00dc")])
def test_a_name_with_a_trailing_space_or_another_form_of_an_accent(tmp_path: Path, own: str, used: str) -> None:
    """B4."""
    pcb = project(tmp_path)
    library(pcb, symbol(own))
    edit(pcb.with_suffix(".kicad_sch"), lambda root: _place(root, lib_id=used))
    assert names(propose(pcb, tmp_path, (own,), ())) == ([], [], [])


def test_a_library_outside_the_folder_that_a_table_names_is_read(tmp_path: Path) -> None:
    """B7."""
    pcb = project(tmp_path)
    library(pcb, symbol("X", "project_parts:OLD"), name="shared")
    (pcb.parent / "lib/shared.kicad_sym").rename(tmp_path / "shared.kicad_sym")
    symbol_table(pcb.parent, "shared", "${KIPRJMOD}/../shared.kicad_sym")
    found = propose(pcb, tmp_path)
    assert names(found) == (["OLD"], [], []) and "shared.kicad_sym" in reasons(found)


def test_a_name_the_reader_does_not_see_keeps_everything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B7: the file's text names the footprint, the tree the reader returns does not."""
    pcb = project(tmp_path)
    edit(pcb.with_suffix(".kicad_sch"), lambda root: _place(root, footprint="project_parts:OLD"))
    load = write_layer.load

    def blind(path):
        root = load(path)
        if Path(path).suffix == ".kicad_sch":
            root.children[:] = [c for c in root.children if c.name != "symbol"]
        return root

    monkeypatch.setattr(lr.write_layer, "load", blind)
    found = propose(pcb, tmp_path)
    assert names(found) == ([], [], []) and "does not see" in reasons(found)


def test_an_unreadable_global_table_proves_no_other_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B7."""
    pcb = project(tmp_path)
    (pcb.parent / "lib/other.pretty").mkdir()
    table(pcb.parent, "other", "${KIPRJMOD}/lib/other.pretty")
    edit(pcb.with_suffix(".kicad_sch"), lambda root: _place(root, footprint="other:OLD"))
    assert names(propose(pcb, tmp_path))[1] == ["OLD"]
    (tmp_path / "config/10.0").mkdir(parents=True)
    save_text(tmp_path / "config/10.0/fp-lib-table", "(fp_lib_table (lib")
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "config"))
    assert names(propose(pcb, tmp_path))[1] == []


def test_a_filter_for_any_library_that_names_one_footprint(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    edit(pcb.with_suffix(".kicad_sch"), lambda root: root.find("lib_symbols").append(parse_string(symbol("Other:X", filters="*:OLD unknown:KE*"))))
    found = propose(pcb, tmp_path, ("OLD", "KEEP"), ("OLD", "KEEP"))
    assert names(found)[1] == ["KEEP"] and found["filters_that_select"]["KEEP"] == ["unknown:KE*"]


@pytest.mark.parametrize("key", ["top_level_sheets", "equivalence_files"])
def test_a_file_the_project_file_lists_outside_the_folder(tmp_path: Path, key: str) -> None:
    pcb = project(tmp_path)
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    if key == "top_level_sheets":
        shutil.copy(pcb.with_suffix(".kicad_sch"), tmp_path / "top.kicad_sch")
        edit(tmp_path / "top.kicad_sch", lambda root: _place(root, footprint="project_parts:OLD"))
        data.setdefault("schematic", {})[key] = [{"filename": "../top.kicad_sch", "name": "top", "uuid": "x"}]
    else:
        (tmp_path / "own.equ").write_text("'10k' 'project_parts:OLD'\n", encoding="utf-8")
        data.setdefault("cvpcb", {})[key] = ["../own.equ"]
    write_layer.save_project(data, pro)
    found = propose(pcb, tmp_path)
    assert names(found)[1:] == ([], []) and found["not_read"] == [] and ("top.kicad_sch" in reasons(found) or "own.equ" in reasons(found))


@pytest.mark.parametrize(("listed", "why"), [("${KIPRJMOD}/own.equ", ""), ("${ELSEWHERE}/own.equ", "holds a path variable that is not resolved")])
def test_an_equivalence_file_named_with_a_path_variable(tmp_path: Path, listed: str, why: str) -> None:
    """Review 2, N1."""
    pcb = project(tmp_path)
    (pcb.parent / "own.equ").write_text("'10k' 'Other:R'\n", encoding="utf-8")
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data.setdefault("cvpcb", {})["equivalence_files"] = [listed]
    write_layer.save_project(data, pro)
    found = propose(pcb, tmp_path)
    assert found["status"] == ("incomplete" if why else "proposed") and why in reasons(found), found


def test_a_second_project_without_a_table_does_not_take_the_table_of_the_first(tmp_path: Path) -> None:
    """Review 2, N2: the first project declares other as another library; in sub nothing says what it is."""
    pcb = project(tmp_path)
    (pcb.parent / "lib/other.pretty").mkdir()
    table(pcb.parent, "other", "${KIPRJMOD}/lib/other.pretty")
    (pcb.parent / "sub").mkdir()
    sheet = pcb.parent / "sub/second.kicad_sch"
    shutil.copy(pcb.with_suffix(".kicad_sch"), sheet)
    edit(sheet, lambda root: _place(root, footprint="other:OLD"))
    assert names(propose(pcb, tmp_path))[1] == ["OLD"]  # a sheet of the first project
    shutil.copy(pcb.with_suffix(".kicad_pro"), sheet.with_suffix(".kicad_pro"))
    found = propose(pcb, tmp_path)
    assert names(found)[1] == [] and "whether 'other' is this library is not known" in reasons(found)


def test_a_library_behind_a_link_and_an_unknown_name_are_refused(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    assert "is not in" in reasons(propose(pcb, tmp_path, (), ("old",)))
    lib = pcb.parent / "lib"
    lib.rename(tmp_path / "shared")
    lib.symlink_to(tmp_path / "shared", target_is_directory=True)
    before = files(tmp_path / "shared")
    assert "link" in propose(pcb, tmp_path)["reason"] and "link" in reasons(propose(pcb, tmp_path, ()))
    assert files(tmp_path / "shared") == before


@pytest.mark.parametrize("fault", ["another symbol", "another file", "a file left"])
def test_a_removal_that_is_not_the_plan_is_caught(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    pcb = project(tmp_path)
    found = propose(pcb, tmp_path)
    save, unlink = write_layer.save, Path.unlink

    def bad(root, path, **kw):
        if Path(path).name == "project_parts.kicad_sym":
            if fault == "another symbol":
                root.children[:] = [c for c in root.children if c.name != "symbol"]
            if fault == "another file":
                (Path(path).parent.parent / "extra.txt").write_text("x")
        return save(root, path, **kw)

    monkeypatch.setattr(lr.write_layer, "save", bad)
    if fault == "a file left":
        monkeypatch.setattr(Path, "unlink", lambda self, *a, **k: None if self.name == "OLD.step" else unlink(self, *a, **k))
    result = lr.confirm_library_removal(pcb, found["revision_token"])
    assert result["ok"] is False and result["code"] == "write_not_verified" and not (tmp_path / "out").exists()
