"""GitHub issues 700 and 711: the schematic import sets the sheet name, sheet file and path (the link to the symbol) of the
footprints already on the board, as KiCad 10.0.9's ``BOARD_NETLIST_UPDATER::updateFootprintParameters`` does
(board_netlist_updater.cpp:481-507 and 659-711), with the sheet's path as the name. Boards are built through the write layer on tmp copies, or as nodes in memory."""

from __future__ import annotations

import shutil
import sys
from itertools import product
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_file, parse_string

from boardproof import kicad_cli
from boardproof import schematic_import as si
from boardproof import write_layer
from boardproof.sheet_tree import property_parts
from tests._fixture_copy import copy_fixture
from tests._self_check_helpers import corrupt_pcb_saves, in_revision_tmp
from tests.test_import_fields import NAME, REPO, RUNG1, _edit, _fp, _import, needs_cli
from tests.test_import_footprint_swap import R0805, _set_footprint
from tests.test_schematic_import import _edit_sch, _first_revision, _walk

FILE = f"{NAME}.kicad_sch"
SHEET, OLD, NEW = (f"{c * 8}-0000-4000-8000-000000000711" for c in "abc")
PATH = f"/{SHEET}/{NEW}"
LINKS = {"U1": {"sheetname": "/power/", "sheetfile": "power.kicad_sch", "path": PATH}}  # path: written since issue 711
LINKED = f'(path "{PATH}")'
ZONE = (
    '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "aaaaaaaa-0000-4000-8000-000000000700") (name "area") (hatch edge 0.5) '
    '(connect_pads (clearance 0)) (min_thickness 0.25) (keepout (tracks allowed) (vias allowed) (pads allowed) '
    '(copperpour allowed) (footprints allowed)) (placement (enabled yes) (sheetname "/area/")) '
    '(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy 0 0) (xy 1 0) (xy 1 1))))'
)
AREA = '(zone (net 0) (placement (enabled yes) (sheetname "/area/")))'


def _truth(board: Path) -> dict[str, dict]:
    """The links of the netlist, by the import's own reader; the path is checked against the raw netlist where it counts."""
    return si._plan(board, board.with_suffix(".kicad_sch"), None, 5, 15.0, None, None)["sheet_links"]


def _board(*children: str, version: int = 20260206, ref: str = "U1") -> SExp:
    return parse_string(f'(kicad_pcb (version {version}) (footprint "L:F" (property "Reference" "{ref}") {" ".join(children)}))')


def _values(root: SExp, ref: str) -> dict[str, str]:
    return {k: v for k, v in si._sheet_values(_fp(root, ref), False).items() if k != "path"}  # the path has tests of its own


def _path(root: SExp, ref: str) -> str:
    return si._sheet_values(_fp(root, ref), False)["path"]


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
    si._sync_sheets(root, _truth(board))  # issue 711: the paths too, R1, J1 and D1 had none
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
    path = _path(write_layer.load(pcb), "R1")

    def stale(root: SExp) -> None:
        write_layer.set_string(_fp(root, "R1").find("sheetname"), 0, "Old")
        write_layer.set_string(_fp(root, "R1").find("path"), 0, f"/{OLD}")

    _edit(pcb, stale)
    _edit_sch(pcb.parent, _set_footprint("R1", R0805))
    result = _import(pcb, tmp_path / "out", replace_footprints=True)
    assert result["status"] == "imported" and result["sheet_changes_count"] == 2, result
    root = write_layer.load(tmp_path / "out" / pcb.name)
    r1 = _fp(root, "R1")
    assert str(r1.values[0]) == R0805 and _values(root, "R1") == {"sheetname": "/", "sheetfile": FILE} and _path(root, "R1") == path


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
    u1.children[:] = [c for c in u1.children if c.name not in ("sheetname", "sheetfile")]  # an old board has no property for the path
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
    record = {"sheet_names": "/power/", "sheetname": "power", "sheetfile": "power.kicad_sch", "sheet_tstamps": f"/{SHEET}/", "tstamps": NEW}
    assert si._sheet_link(record) == LINKS["U1"]
    assert si._sheet_link({**record, "sheet_names": ""})["sheetname"] == "power"


def test_the_rule_area_keeps_its_own_sheet_name() -> None:
    root = _board(AREA, '(sheetname "/old/")', '(sheetfile "old.kicad_sch")')
    before = si._sheet_snapshot(root)
    si._sync_sheets(root, LINKS)
    assert si._sheet_values(_fp(root, "U1"), False) == LINKS["U1"] and before[0][2] == si._sheet_snapshot(root)[0][2]
    plan = {"sheet_links": LINKS}
    assert si._sheets_problem(root, plan, before) is None
    write_layer.set_string(root.find("zone").find("sheetname"), 0, "/power/")
    assert "rule area" in si._sheets_problem(root, plan, before)[0]


def test_a_value_the_netlist_lacks_is_named_without_detail_and_then_cleared() -> None:
    root = _board('(sheetname "/power/")', '(sheetfile "old.kicad_sch")', LINKED)
    links = {"U1": {"sheetname": "/power/", "sheetfile": "", "path": ""}}
    rows = [{"reference": "U1", "field": "sheetfile", "board": "old.kicad_sch", "schematic": None},
            {"reference": "U1", "field": "path", "board": PATH, "schematic": None}]
    plan = {"sheet_changes": si._sheet_changes(root, links)[0]}
    listed = si._change_listing(plan, False)
    assert listed["sheet_changes_count"] == 2 and listed["sheet_values_cleared"] == rows
    si._sync_sheets(root, links)
    assert [c.name for c in _fp(root, "U1").children if c.name in si._SHEET_KEYS] == ["sheetname"]


def test_a_footprint_without_a_symbol_keeps_its_values_and_a_change_of_them_is_found() -> None:
    root = _board('(sheetname "/mine/")', f'(path "/{OLD}")', ref="H1")
    before = si._sheet_snapshot(root)
    assert si._sheet_changes(root, LINKS) == ([], [])
    si._sync_sheets(root, LINKS)
    assert _values(root, "H1")["sheetname"] == "/mine/" and _path(root, "H1") == f"/{OLD}"
    write_layer.set_string(_fp(root, "H1").find("sheetname"), 0, "/power/")
    assert si._sheets_problem(root, {"sheet_links": LINKS}, before)[2:] == ("/mine/", "/power/")


def test_an_old_board_holds_the_values_as_properties_and_a_newer_one_does_not() -> None:
    held = ('(property "Sheetname" "/power/")', '(property "Sheetfile" "old.kicad_sch")', LINKED)
    old = _board(*held, version=20221018)
    assert [(c["field"], c["board"]) for c in si._sheet_changes(old, LINKS)[0]] == [("sheetfile", "old.kicad_sch")]
    si._sync_sheets(old, LINKS)
    assert si._sheet_changes(old, LINKS) == ([], [])
    assert [c["board"] for c in si._sheet_changes(_board(*held), LINKS)[0]] == [None, None]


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
    links = {"U1": {"sheetname": "/power/", "sheetfile": sheetfile, "path": ""}}
    old = _board(*children, version=20221018)
    assert si._sheet_changes(old, links)[0]
    si._sync_sheets(old, links)
    assert si._sheet_changes(old, links) == ([], [])


def test_the_propose_tool_text_names_the_sheet_fields() -> None:
    server = (Path(si.__file__).parent / "server.py").read_text(encoding="utf-8")
    assert server.count("schematic_import.SHEETS_SENTENCE") == 1 and "sheet_changes_count" in si.SHEETS_SENTENCE


# --- issue 711: the path --------------------------------------------------------------------------------------------------


def _new_id(folder: Path, old: str, new: str) -> None:
    """Every sheet of the folder with another uuid for one symbol or sheet, in the instance paths too, as when it is drawn again."""
    for sheet in folder.glob("*.kicad_sch"):
        root = write_layer.load(sheet)
        for node in _walk(root):
            if node.name in ("uuid", "path") and node.values and old in str(node.values[0]):
                write_layer.set_string(node, 0, str(node.values[0]).replace(old, new))
        write_layer.save(root, sheet)


def _linked_board(tmp_path: Path) -> Path:
    """The multi-sheet board with every link of its schematic. U1 has two units on the sheet /AMP_A/."""
    board = copy_fixture(REPO / "tests" / "fixtures" / "multi_sheet_unit", tmp_path / "p") / "verify_pass_base.kicad_pcb"
    links = _truth(board)
    _edit(board, lambda root: si._sync_sheets(root, links))
    return board


@needs_cli
def test_a_replaced_symbol_and_a_replaced_sheet_get_the_new_link(tmp_path: Path, monkeypatch) -> None:
    board = _linked_board(tmp_path)
    root = write_layer.load(board)
    amp, first = _path(root, "U1").split("/")[1:]
    old = {r: _path(root, r) for r in si._board_refs(root)}
    led = old["J1"].split("/")[1]
    assert old["R1"].split("/")[1] == led != amp
    _new_id(board.parent, first, NEW)  # the unit whose uuid the link of U1 holds
    _new_id(board.parent, led, SHEET)
    short = si.propose_schematic_import(board, output_dir=tmp_path / "out")
    assert short["sheet_changes"] == [{"field": "path", "count": 4}] and short["sheet_changes_count"] == 4, short
    assert short["orphans"] == [] and "sheet_values_cleared" not in short and "sheet_values_kept" not in short
    full = si.propose_schematic_import(board, output_dir=tmp_path / "out", detail=True)
    # the smallest uuid of a part comes last in the netlist: the other unit is the first one now or still
    out = kicad_cli.export_netlist(board.with_suffix(".kicad_sch"), tmp_path / "truth.net")
    raw = {c["reference"]: c["sheet_tstamps"] + c["uuids"][0] for c in si._netlist_components(parse_file(str(out)))}
    assert len(next(c["uuids"] for c in si._netlist_components(parse_file(str(out))) if c["reference"] == "U1")) == 2
    assert {c["references"][0]: (c["board"], c["schematic"]) for c in full["sheet_changes"]} == {
        r: (old[r], raw[r]) for r in ("D1", "J1", "R1", "U1")}
    with monkeypatch.context() as patch:  # a write that did not happen, for one footprint
        corrupt_pcb_saves(patch, lambda r: write_layer.set_string(_fp(r, "U1").find("path"), 0, old["U1"]),
                          when=in_revision_tmp(tmp_path / "out"))
        failed = si.confirm_schematic_import(board, full["revision_token"])
    assert failed.get("code") == "write_not_verified" and "U1: raw (path ...)" in str(failed), failed
    done = si.confirm_schematic_import(board, full["revision_token"])
    assert done["status"] == "imported" and done["sheet_changes_count"] == 4, done
    after = write_layer.load(tmp_path / "out" / board.name)
    assert {r: _path(after, r) for r in raw} == raw
    for ref in raw:  # nothing else of the footprint: compared whole, without the path
        was, now = ([write_layer.serialise(c, compact=True) for c in _fp(t, ref).children if c.name not in ("path", "pad")]
                    for t in (root, after))
        assert was == now, ref
    again = si.propose_schematic_import(tmp_path / "out" / board.name, output_dir=tmp_path / "out2")
    assert again["sheet_changes_count"] == 0 and again["sheet_changes"] == []


def test_the_same_ids_in_another_form_are_no_change() -> None:
    legacy = {"U1": {**LINKS["U1"], "path": "/00000000-0000-0000-0000-00005f3a2b1c"}}
    held = ('(sheetname "/power/")', '(sheetfile "power.kicad_sch")')
    root = _board(*held, "(path /5F3A2B1C)")
    before = write_layer.serialise(root)
    assert si._sheet_changes(root, legacy) == ([], [])
    si._sync_sheets(root, legacy)
    assert write_layer.serialise(root) == before
    assert si._sheets_problem(root, {"sheet_links": legacy}, si._sheet_snapshot(root)) is None
    assert [c["field"] for c in si._sheet_changes(_board(*held, "(path /5F3A2B1D)"), legacy)[0]] == ["path"]


def test_an_old_board_gets_no_empty_path() -> None:
    old = _board(LINKED, version=20221018)
    si._sync_sheets(old, {"U1": {**LINKS["U1"], "path": ""}})
    assert [c.name for c in _fp(old, "U1").children].count("path") == 0


def _several(*names: str) -> SExp:
    fps = [f'(footprint "{n}" (property "Reference" "U1") (sheetname "/power/") (sheetfile "power.kicad_sch") (path "/{OLD}"))' for n in names]
    return parse_string(f'(kicad_pcb (version 20260206) {" ".join(fps)})')


@pytest.mark.parametrize("on_board, footprints, written", [
    (["L:X", "L:A", "L:A"], ["L:A"], [1]),  # the first with the component's footprint
    (["L:B", "L:X", "L:A", "L:B"], ["L:A", "L:B"], [0, 2]),  # one for the variant's footprint too
    (["L:B", "L:X"], ["L:A", "L:B"], [0, 1]),  # none has the component's: the first that no variant names
    (["L:X", "K:A"], ["A"], [1]),  # an id without a library name
    (["L:X", "L:A"], [""], [0]),  # a component without a footprint
    (["L:X"], ["L:A"], [0]),
    (["L:B", "L:B"], ["", "L:B"], [0, 1]),  # each footprint is taken once: the first as the base, the next for the variant
    (["L:A", "L:B", "K:B"], ["L:A", "L:B", "B"], [0, 1, 2]),
    (["L:A", "L:B", "L:B"], ["L:A", "L:B", "L:B"], [0, 1]),  # two variants with one footprint take one
    (["L:B", "L:X"], ["", "L:B"], [0]),
    (["K:A", "L:A"], ["A", "L:A"], [0]),  # a variant with the component's footprint takes none
    (["L:B", "L:A"], ["K:B", "B"], [1]),  # none has the component's, and a variant names the first
    (["L:B"], ["K:B", "B"], []),  # KiCad leaves it and adds a new one
])
def test_of_several_footprints_with_one_reference_kicads_choice_is_written_and_the_rest_named(on_board, footprints, written) -> None:
    root, links = _several(*on_board), {"U1": {**LINKS["U1"], "footprints": footprints}}
    before = si._sheet_snapshot(root)
    changes, kept = si._sheet_changes(root, links)
    assert len(changes) == len(written) and len(kept) == len(on_board) - len(written)
    listed = si._change_listing({"sheet_changes": changes, "sheet_kept": kept}, False)
    assert listed.get("sheet_values_kept", []) == [
        {"reference": "U1", "field": "path", "board": f"/{OLD}", "schematic": PATH}] * len(kept)
    si._sync_sheets(root, links)
    assert [i for i, (_r, v, _a) in enumerate(si._sheet_snapshot(root)) if v["path"] == PATH] == written
    plan = {"sheet_links": links}
    assert si._sheets_problem(root, plan, before) is None
    for i, fp in enumerate(root.find_children("footprint")):  # a swapped choice is found, on both sides
        node = fp.find("path")
        was = str(node.values[0])
        write_layer.set_string(node, 0, f"/{OLD}" if i in written else PATH)
        assert "(path ...)" in si._sheets_problem(root, plan, before)[0]
        write_layer.set_string(node, 0, was)


def _kicads_choice(on_board: tuple[str, ...], base: str, variants: tuple[str, ...]) -> set[int]:
    """``UpdateNetlist`` of KiCad 10.0.9 (board_netlist_updater.cpp:2216-2375) step by step, matching by reference and without
    replacing footprints: the indexes it hands to ``updateFootprintParameters``. A footprint it would add is left out."""
    def equivalent(board: str, schematic: str) -> bool:  # fpidsEquivalent
        if schematic and ":" not in schematic:
            return board.split(":")[-1] == schematic
        return board == schematic

    expected = list(dict.fromkeys(i for i in (base, *variants) if i))
    used: set[int] = set()

    def take(wanted: str) -> int | None:
        return next((i for i, fp in enumerate(on_board) if i not in used and equivalent(fp, wanted)), None)

    first = take(base) if base else 0
    if first is None:
        first = next((i for i, fp in enumerate(on_board) if not any(equivalent(fp, e) for e in expected)), None)
    if first is not None:
        used.add(first)
    for wanted in expected:
        if equivalent(wanted, base) or equivalent(base, wanted):
            continue
        if (found := take(wanted)) is not None:
            used.add(found)
    return used


def test_the_choice_is_kicads_for_every_short_combination() -> None:
    placed, named = ("K:A", "K:B", "L:A", "L:B"), ("K:A", "K:B", "L:B", "A", "B")
    boards = [b for n in (1, 2, 3) for b in product(placed, repeat=n)]
    trees = {b: _several(*b) for b in boards}
    for base, variants in product(("", *named), [v for n in (0, 1, 2) for v in product(named, repeat=n)]):
        links = {"U1": {**LINKS["U1"], "footprints": [base, *variants]}}
        for board, root in trees.items():
            got = {i for i, (_fp_, _ref, chosen) in enumerate(si._linked(root, links)) if chosen}
            assert got == _kicads_choice(board, base, variants), (board, base, variants)


def test_the_netlist_reader_names_the_footprints_of_the_variants() -> None:
    comp = ('(comp (ref "U1") (footprint "L:A") (fields (field (name "Footprint") "L:A")) (variants (variant (name "V") '
            '(fields (field (name "MPN") "x") (field (name "Footprint") "L:B"))) (variant (name "W")) '
            '(variant (name "a") (fields (field (name "Footprint") "L:C")))))')
    assert si._netlist_components(parse_string(f"(export (components {comp}))"))[0]["footprints"] == ["L:A", "L:C", "L:B"]  # by name, as KiCad


def test_a_path_that_is_no_list_of_ids_equals_no_other_one() -> None:
    assert not si._same_value("path", "/junk", "/other") and si._same_value("path", "/junk", "/junk")


def test_the_swap_text_does_not_promise_an_unchanged_path() -> None:
    assert "uuid, path" not in si.SWAP_SENTENCE and "path follows the netlist" in si.SWAP_SENTENCE
