"""GitHub issue 700: the schematic import sets the sheet name and sheet file of the footprints already on the board, as KiCad
10.0.9's ``BOARD_NETLIST_UPDATER::updateFootprintParameters`` does (board_netlist_updater.cpp:659-711), with the sheet's path as
the name. Boards are built through the write layer on tmp copies, or as nodes in memory."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string

from boardproof import schematic_import as si
from boardproof import write_layer
from boardproof.sheet_tree import property_parts
from tests._fixture_copy import copy_fixture
from tests._self_check_helpers import corrupt_pcb_saves, in_revision_tmp
from tests.test_import_fields import NAME, REPO, RUNG1, _edit, _fp, _import, needs_cli
from tests.test_import_footprint_swap import R0805, _set_footprint
from tests.test_schematic_import import _edit_sch, _first_revision

FILE = f"{NAME}.kicad_sch"
LINKS = {"U1": {"sheetname": "/power/", "sheetfile": "power.kicad_sch"}}
ZONE = (
    '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "aaaaaaaa-0000-4000-8000-000000000700") (name "area") (hatch edge 0.5) '
    '(connect_pads (clearance 0)) (min_thickness 0.25) (keepout (tracks allowed) (vias allowed) (pads allowed) '
    '(copperpour allowed) (footprints allowed)) (placement (enabled yes) (sheetname "/area/")) '
    '(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy 0 0) (xy 1 0) (xy 1 1))))'
)
AREA = '(zone (net 0) (placement (enabled yes) (sheetname "/area/")))'


def _board(*children: str, version: int = 20260206, ref: str = "U1") -> SExp:
    return parse_string(f'(kicad_pcb (version {version}) (footprint "L:F" (property "Reference" "{ref}") {" ".join(children)}))')


def _values(root: SExp, ref: str) -> dict[str, str]:
    return si._sheet_values(_fp(root, ref), False)


def _stale(root: SExp) -> None:
    write_layer.set_string(next(c for c in _fp(root, "C1").children if c.name == "sheetname"), 0, "Old")
    c2 = _fp(root, "C2")
    c2.children[:] = [c for c in c2.children if c.name not in ("sheetname", "sheetfile")]


@needs_cli
def test_a_board_that_differs_only_in_the_sheet_fields_is_named_and_updated(tmp_path: Path, monkeypatch) -> None:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = _first_revision(tmp_path / "proj" / f"{NAME}.kicad_pcb", tmp_path, "first") / f"{NAME}.kicad_pcb"
    _edit(pcb, _stale)
    short = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    assert short["status"] == "proposed" and short["sheet_changes_count"] == 3, short
    assert short["sheet_changes"] == [
        {"field": "sheetname", "board": "Old", "schematic": "/", "count": 1},
        {"field": "sheetname", "board": None, "schematic": "/", "count": 1},
        {"field": "sheetfile", "board": None, "schematic": FILE, "count": 1},
    ]
    assert "sheet_values_cleared" not in short
    full = si.propose_schematic_import(pcb, output_dir=tmp_path / "out", detail=True)
    assert [g["references"] for g in full["sheet_changes"]] == [["C1"], ["C2"], ["C2"]]
    with monkeypatch.context() as patch:
        corrupt_pcb_saves(patch, _stale, when=in_revision_tmp(tmp_path / "out"))
        failed = si.confirm_schematic_import(pcb, full["revision_token"])
    assert failed.get("code") == "write_not_verified" and "(sheetname ...)" in str(failed), failed
    result = si.confirm_schematic_import(pcb, full["revision_token"])
    assert result["status"] == "imported" and result["sheet_changes_count"] == 3, result
    root = write_layer.load(tmp_path / "out" / pcb.name)
    assert all(_values(root, r) == {"sheetname": "/", "sheetfile": FILE} for r in si._board_refs(root))
    again = si.propose_schematic_import(tmp_path / "out" / pcb.name, output_dir=tmp_path / "out2")
    assert again["sheet_changes_count"] == 0


@needs_cli
def test_a_renamed_sheet_and_a_renamed_sheet_file_reach_the_footprints_that_stay(tmp_path: Path) -> None:
    """The report: after a rename the footprints kept the old sheet name, and nothing named them. U1 has a rule area."""
    board = copy_fixture(REPO / "tests" / "fixtures" / "multi_sheet_unit", tmp_path / "p") / "verify_pass_base.kicad_pcb"
    root = write_layer.load(board)
    si._sync_sheets(root, {**dict.fromkeys(("U1", "U2"), {"sheetname": "/AMP_A/", "sheetfile": "amp_a.kicad_sch"}),
                           **dict.fromkeys(("R1", "J1", "D1"), {"sheetname": "/LED/", "sheetfile": "led.kicad_sch"})})
    _fp(root, "U1").append(parse_string(ZONE))
    write_layer.save(root, board)
    assert si.propose_schematic_import(board, output_dir=tmp_path / "out")["sheet_changes_count"] == 0  # nothing to do
    (board.parent / "led.kicad_sch").rename(board.parent / "lamp.kicad_sch")
    top = write_layer.load(board.with_suffix(".kicad_sch"))
    for sheet in top.find_children("sheet"):
        for prop in sheet.find_children("property"):
            new = {("Sheetname", "AMP_A"): "INPUT", ("Sheetfile", "led.kicad_sch"): "lamp.kicad_sch"}.get(property_parts(prop)[:2])
            if new:
                write_layer.set_string(prop, 1, new)
    write_layer.save(top, board.with_suffix(".kicad_sch"))
    proposal = si.propose_schematic_import(board, output_dir=tmp_path / "out")
    assert proposal["sheet_changes"] == [
        {"field": "sheetfile", "board": "led.kicad_sch", "schematic": "lamp.kicad_sch", "count": 3},
        {"field": "sheetname", "board": "/AMP_A/", "schematic": "/INPUT/", "count": 2},
    ], proposal
    result = si.confirm_schematic_import(board, proposal["revision_token"])
    assert result["status"] == "imported", result
    after = write_layer.load(tmp_path / "out" / board.name)
    assert _values(after, "U1")["sheetname"] == "/INPUT/" and _values(after, "D1")["sheetfile"] == "lamp.kicad_sch"
    assert [a for r, _v, a in si._sheet_snapshot(after) if r == "U1"] == [['(placement (enabled yes) (sheetname "/area/"))']]


@needs_cli
def test_a_swapped_footprint_gets_the_sheet_path_too(tmp_path: Path) -> None:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = _first_revision(tmp_path / "proj" / f"{NAME}.kicad_pcb", tmp_path, "first") / f"{NAME}.kicad_pcb"
    _edit(pcb, lambda r: write_layer.set_string(next(c for c in _fp(r, "R1").children if c.name == "sheetname"), 0, "Old"))
    _edit_sch(pcb.parent, _set_footprint("R1", R0805))
    result = _import(pcb, tmp_path / "out", replace_footprints=True)
    assert result["status"] == "imported" and result["sheet_changes_count"] == 1, result
    r1 = _fp(write_layer.load(tmp_path / "out" / pcb.name), "R1")
    assert str(r1.values[0]) == R0805 and si._sheet_values(r1, False) == {"sheetname": "/", "sheetfile": FILE}


@needs_cli
@pytest.mark.no_netlist_memo
def test_the_sheet_file_of_the_root_does_not_depend_on_the_current_directory(tmp_path: Path, monkeypatch) -> None:
    """Without a .kicad_pro kicad-cli 10.0.9 wrote the path from the current directory."""
    (tmp_path / "p").mkdir()
    shutil.copy(RUNG1 / "project" / FILE, tmp_path / "p" / FILE)
    monkeypatch.chdir(tmp_path)
    si._kicad_cli_export(Path("p") / FILE, Path("o.net"))
    records = si._netlist_components(write_layer.parse_string((tmp_path / "o.net").read_text(encoding="utf-8")))
    assert {si._sheet_link(r)["sheetfile"] for r in records} == {FILE}


@needs_cli
@pytest.mark.no_netlist_memo
@pytest.mark.skipif(sys.platform == "win32", reason="a symbolic link needs a privilege on Windows")
def test_a_project_and_an_output_folder_behind_a_link_import_without_a_project_file(tmp_path: Path) -> None:
    """kicad-cli sees the real current directory: with the path through the link the Sheetfile was ``../link/<name>``."""
    copy_fixture(RUNG1 / "project", tmp_path / "real" / "proj")
    (tmp_path / "real" / "proj" / f"{NAME}.kicad_pro").unlink()
    (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)
    (tmp_path / "plink").symlink_to(tmp_path / "real" / "proj", target_is_directory=True)
    result = _import(tmp_path / "plink" / f"{NAME}.kicad_pcb", tmp_path / "link" / "out")
    assert result["status"] == "imported", result
    root = write_layer.load(tmp_path / "real" / "out" / f"{NAME}.kicad_pcb")
    assert {si._sheet_values(fp, False)["sheetfile"] for fp in root.children if fp.name == "footprint"} == {FILE}


def _old_board(tmp_path: Path, name: str, file: str) -> dict:
    """The plan for the multi-sheet board as a version 20221018 file that holds U1's values as properties."""
    board = copy_fixture(REPO / "tests" / "fixtures" / "multi_sheet_unit", tmp_path / "p") / "verify_pass_base.kicad_pcb"
    root = write_layer.load(board)
    write_layer.set_number(next(c for c in root.children if c.name == "version"), 0, 20221018)
    u1 = _fp(root, "U1")
    u1.children[:] = [c for c in u1.children if c.name not in si._SHEET_KEYS]
    for key, value in (("Sheetname", name), ("Sheetfile", file)):
        u1.append(SExp.list("property", write_layer.string(key), write_layer.string(value)))
    write_layer.save(root, board)
    return si._plan(board, board.with_suffix(".kicad_sch"), None, 5, 15.0, None, None)


@needs_cli
def test_the_plan_reads_the_properties_of_an_old_board(tmp_path: Path) -> None:
    plan = _old_board(tmp_path, "/AMP_A/", "old.kicad_sch")
    assert [c for c in plan["sheet_changes"] if c["reference"] == "U1"] == [
        {"reference": "U1", "field": "sheetfile", "board": "old.kicad_sch", "schematic": "amp_a.kicad_sch"}]


def test_the_name_is_the_sheet_path_and_the_property_only_without_one() -> None:
    record = {"sheet_names": "/power/", "sheetname": "power", "sheetfile": "power.kicad_sch"}
    assert si._sheet_link(record) == LINKS["U1"]
    assert si._sheet_link({**record, "sheet_names": ""})["sheetname"] == "power"


def test_the_rule_area_keeps_its_own_sheet_name() -> None:
    root = _board(AREA, '(sheetname "/old/")', '(sheetfile "old.kicad_sch")')
    before = si._sheet_snapshot(root)
    si._sync_sheets(root, LINKS)
    assert _values(root, "U1") == LINKS["U1"] and before[0][2] == si._sheet_snapshot(root)[0][2]
    plan = {"sheet_links": LINKS}
    assert si._sheets_problem(root, plan, before) is None
    write_layer.set_string(root.find("zone").find("sheetname"), 0, "/power/")
    assert "rule area" in si._sheets_problem(root, plan, before)[0]


def test_a_value_the_netlist_lacks_is_named_without_detail_and_then_cleared() -> None:
    root = _board('(sheetname "/power/")', '(sheetfile "old.kicad_sch")')
    links = {"U1": {"sheetname": "/power/", "sheetfile": ""}}
    row = {"reference": "U1", "field": "sheetfile", "board": "old.kicad_sch", "schematic": None}
    plan = {"sheet_changes": si._sheet_changes(root, links)}
    listed = si._change_listing(plan, False)
    assert listed["sheet_changes_count"] == 1 and listed["sheet_values_cleared"] == [row]
    si._sync_sheets(root, links)
    assert [c.name for c in _fp(root, "U1").children if c.name in si._SHEET_KEYS] == ["sheetname"]


def test_a_footprint_without_a_symbol_keeps_its_values_and_a_change_of_them_is_found() -> None:
    root = _board('(sheetname "/mine/")', ref="H1")
    before = si._sheet_snapshot(root)
    assert si._sheet_changes(root, LINKS) == []
    si._sync_sheets(root, LINKS)
    assert _values(root, "H1")["sheetname"] == "/mine/"
    write_layer.set_string(_fp(root, "H1").find("sheetname"), 0, "/power/")
    assert si._sheets_problem(root, {"sheet_links": LINKS}, before)[2:] == ("/mine/", "/power/")


def test_an_old_board_holds_the_values_as_properties_and_a_newer_one_does_not() -> None:
    held = ('(property "Sheetname" "/power/")', '(property "Sheetfile" "old.kicad_sch")')
    old = _board(*held, version=20221018)
    assert [(c["field"], c["board"]) for c in si._sheet_changes(old, LINKS)] == [("sheetfile", "old.kicad_sch")]
    si._sync_sheets(old, LINKS)
    assert si._sheet_changes(old, LINKS) == []
    assert [c["board"] for c in si._sheet_changes(_board(*held), LINKS)] == [None, None]


def test_footprints_without_a_symbol_that_changed_places_are_found() -> None:
    def board(*refs: str) -> SExp:
        fps = [f'(footprint "L:F" (property "Reference" "{r}") (sheetname "{s}"))' for r, s in zip(refs, ("/a/", "/b/"), strict=True)]
        return parse_string(f'(kicad_pcb (version 20260206) {" ".join(fps)})')

    problem = si._sheets_problem(board("H2", "H1"), {"sheet_links": {}}, si._sheet_snapshot(board("H1", "H2")))
    assert problem is not None and "'H2'" in problem[0] and "'H1'" in problem[0]


@pytest.mark.parametrize("children, sheetfile", [
    (('(property "Sheetname" "/power/")', '(property "Sheetfile" "old.kicad_sch")'), ""),  # cleared
    (('(sheetname "/power/")', '(sheetfile "a.kicad_sch")', '(property "Sheetfile" "b.kicad_sch")'), "power.kicad_sch"),  # overridden
])
def test_the_written_value_wins_over_the_property_of_an_old_board(children: tuple[str, ...], sheetfile: str) -> None:
    links = {"U1": {"sheetname": "/power/", "sheetfile": sheetfile}}
    old = _board(*children, version=20221018)
    assert si._sheet_changes(old, links)
    si._sync_sheets(old, links)
    assert si._sheet_changes(old, links) == []


def test_the_propose_tool_text_names_the_sheet_fields() -> None:
    server = (Path(si.__file__).parent / "server.py").read_text(encoding="utf-8")
    assert server.count("schematic_import.SHEETS_SENTENCE") == 1 and "sheet_changes_count" in si.SHEETS_SENTENCE
