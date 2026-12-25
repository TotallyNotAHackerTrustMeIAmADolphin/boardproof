"""The position-file flag of a placed symbol, ``(in_pos_files yes|no)`` (GitHub issue 672), with real kicad-cli.

``set_symbol_flags`` sets and clears it on every unit of a part, ``add_symbols`` states it as KiCad 10 does for a new symbol,
and neither writes it into a sheet whose file version does not know it (below 20260101). The import then follows it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_editing, sheet_flags, write_layer
from boardproof import schematic_import as si
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._fixture_copy import copy_fixture
from tests.test_import_flags_and_changes import POS, _add_flags
from tests.test_import_footprint_swap import _fp, _swap
from tests.test_schematic_import import NAME, RUNG1, _first_revision, _kicad_cli_available
from tests.test_set_properties import LM324

pytestmark = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")
FLAG = sheet_flags.POS_FILES


def _tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _version(sch: Path, number: int) -> None:
    root = write_layer.load(sch)
    write_layer.set_number(root.find_children("version")[0], 0, number)
    write_layer.save(root, sch)


@pytest.fixture(scope="module")
def made(tmp_path_factory) -> Path:
    """A KiCad 10 sheet (20260306) with R1, #PWR01 and units 1 and 2 of U1, all placed by ``add_symbols``."""
    sch = Path(project_toolset._project_create(str(tmp_path_factory.mktemp("made") / "proj"), "demo")["schematic_path"])
    _version(sch, 20260306)
    assert _tools()["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"},
        {"lib_id": "power:GND", "x": 76.2, "y": 50.8, "ref": "#PWR01"},
        {**LM324, "x": 50.8, "unit": 1}, {**LM324, "x": 101.6, "unit": 2},
    ])["status"] == "ok"
    return sch


@pytest.fixture
def sheet(made: Path, tmp_path: Path) -> Path:
    copy_fixture(made.parent, tmp_path / "proj")
    return tmp_path / "proj" / made.name


def _stated(sch: Path) -> dict[tuple[str, int], str | None]:
    """The raw flag text per placed (reference, unit)."""
    out = {}
    for node in sheet_editing._kids(write_layer.load(sch), "symbol"):
        found = node.find_children(FLAG)
        assert len(found) < 2
        out[(sheet_editing._ref(node), sheet_editing._unit(node))] = found[0].get_string(0) if found else None
    return out


def _edit(sch: Path, edit) -> None:
    root = write_layer.load(sch)
    for node in sheet_editing._kids(root, "symbol"):
        edit(node)
    write_layer.save(root, sch)


def _strip(node) -> None:
    node.children[:] = [c for c in node.children if c.is_atom or c.name != FLAG]


def _upgrade(sch: Path) -> None:
    subprocess.run([kicad_cli.find_kicad_cli(), "sch", "upgrade", "--force", str(sch)], check=True, capture_output=True, timeout=60)


def _excluded(sch: Path, tmp_path: Path) -> set[str]:
    comps = sheet_editing._components_of(write_layer.load(kicad_cli.export_netlist(sch, tmp_path / "probe.net")))
    return {c["ref"] for c in comps if POS in c["properties"]}


def test_add_symbols_states_the_flag_where_kicad_writes_it(made: Path, tmp_path: Path) -> None:
    assert _stated(made) == {("R1", 1): "yes", ("#PWR01", 1): "yes", ("U1", 1): "yes", ("U1", 2): "yes"}
    upgraded = tmp_path / made.name
    root = write_layer.load(made)
    for node in sheet_editing._kids(root, "symbol"):
        _strip(node)
    write_layer.save(root, upgraded)
    _upgrade(upgraded)

    def order(sch: Path) -> list[list[str]]:
        names = ("in_bom", "on_board", FLAG, "dnp", "uuid")
        return [[c.name for c in n.children if not c.is_atom and c.name in names] for n in sheet_editing._kids(write_layer.load(sch), "symbol")]

    assert order(made) == order(upgraded)  # the oracle: KiCad's own writer


def _new_symbol_sheet(library: str, units: int, ref: str, version: int):
    blocks = " ".join(f'(symbol "X_{u}_1")' for u in range(1, units + 1))
    return parse_string(
        f'(kicad_sch (version {version}) (lib_symbols (symbol "p:X" {library} {blocks})) '
        '(symbol (lib_id "p:X") (on_board yes) (uuid "old") (property "Reference" "R9")) '
        f'(symbol (lib_id "p:X") (at 0 0 0) (unit 2) (in_bom yes) (on_board yes) (dnp no) (uuid "new") (property "Reference" "{ref}")))')


NO, YES = "(in_pos_files no)", "(in_pos_files yes)"


@pytest.mark.parametrize(("library", "units", "ref", "in_tree", "version", "expected"), [
    (NO, 1, "U1", None, 20260101, "no"),  # the library symbol's value; one unit needs no look at the tree
    ("", 1, "U1", None, 20260101, "yes"),  # KiCad's default
    (NO, 1, "U1", None, 20260100, None),  # a version that does not know the token
    (NO, 2, "U1", {"U2": {True}}, 20260101, "no"),  # another part says nothing about a new one
    (YES, 2, "U1", {"U1": {False}}, 20260101, "no"),  # the part's placed units
    (YES, 2, "U1", {"U1": {False, True}}, 20260101, None),  # they differ
    (YES, 2, "U1", {"U1": {False, None}}, 20260101, None),  # one is silent
    (YES, 2, "U1", {"U1": {None}}, 20260101, None),  # all are silent
    (YES, 2, "U1", None, 20260101, None),  # the project does not read
    (YES, 2, "U?", {"U?": {False}}, 20260101, "yes"),  # not annotated: no part yet
])
def test_the_value_a_new_symbol_gets(monkeypatch, library, units, ref, in_tree, version, expected) -> None:
    monkeypatch.setattr(sheet_flags, "tree_statements", lambda path: in_tree)
    root = _new_symbol_sheet(library, units, ref, version)
    left_out = ["U1"] if expected is None and version == 20260101 else []
    assert sheet_flags.state_new_symbols(root, {"old"}, Path("x")) == (0 if expected is None else 1, left_out)
    old, new = ([n.get_string(0) for n in s.find_children(FLAG)] for s in sheet_editing._kids(root, "symbol"))
    assert new == ([] if expected is None else [expected]) and old == []  # a symbol already there is not touched


@pytest.mark.parametrize(("holders", "unreadable"), [(0, []), (2, []), (1, ["broken.kicad_sch"])])
def test_a_project_that_is_not_proven_proves_no_unit(monkeypatch, holders: int, unreadable: list[str]) -> None:
    tree = type("Tree", (), {"files": []})()
    found = {"contains": [("root", tree)] * holders, "excluded": [], "unreadable": unreadable}
    monkeypatch.setattr(sheet_flags.sheet_authoring, "discover_projects", lambda path: found)
    monkeypatch.setattr(sheet_flags.sheet_tree, "placed_instances", lambda tree: [])
    assert sheet_flags.tree_statements(Path("x")) is None


def test_a_unit_on_another_sheet_decides(tmp_path: Path) -> None:
    """U1 unit 1 on the child says ``no``; unit 2 on the root follows it, and says nothing once the child is silent."""
    tools = _tools()
    root = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    _version(root, 20260306)
    assert tools["create_sheets"](str(root), [{"file": "a.kicad_sch"}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(root), [{"file": "a.kicad_sch", "name": "A", "x": 152.4, "y": 101.6,
                                                   "pins": [{"name": "X", "direction": "input"}]}])["status"] == "ok"
    child = root.parent / "a.kicad_sch"
    assert tools["add_symbols"](str(child), [{**LM324, "x": 50.8, "unit": 1}])["status"] == "ok"
    assert tools["set_symbol_flags"](str(child), [{"reference": "U1", FLAG: False}])["ok"] is True
    followed = tools["add_symbols"](str(root), [{**LM324, "x": 50.8, "unit": 2}])
    assert followed["status"] == "ok" and "position_flag_not_stated" not in followed
    assert _stated(root)[("U1", 2)] == "no" and _excluded(root, tmp_path) == {"U1"}
    _edit(child, _strip)
    silent = tools["add_symbols"](str(root), [{**LM324, "x": 101.6, "unit": 3}])
    assert silent["status"] == "ok" and silent["position_flag_not_stated"] == ["U1"], silent
    assert _stated(root)[("U1", 3)] is None


def test_set_and_clear_for_several_symbols_on_every_unit(sheet: Path, tmp_path: Path) -> None:
    """R1 states nothing at first; U1 is addressed by the uuid of its second unit."""
    _edit(sheet, lambda n: _strip(n) if sheet_editing._ref(n) == "R1" else None)
    unit2 = next(n for n in sheet_editing._kids(write_layer.load(sheet), "symbol") if (sheet_editing._ref(n), sheet_editing._unit(n)) == ("U1", 2))
    tools = _tools()
    done = tools["set_symbol_flags"](str(sheet), [{"reference": "R1", FLAG: False}, {"uuid": sheet_editing._uuid(unit2), FLAG: False}])
    assert done["ok"] is True and done["written"] is True and done["count"] == 3, done
    assert [row["flags"][FLAG] for row in done["updated"]] == [
        {"previous": None, "value": False, "action": "changed"}, *[{"previous": True, "value": False, "action": "changed"}] * 2]
    assert _stated(sheet) == {("R1", 1): "no", ("#PWR01", 1): "yes", ("U1", 1): "no", ("U1", 2): "no"}
    assert _excluded(sheet, tmp_path) == {"R1", "U1"}
    back = tools["set_symbol_flags"](str(sheet), [{"reference": "U1", FLAG: True}])
    assert back["ok"] is True and _excluded(sheet, tmp_path) == {"R1"}, back
    assert _stated(sheet)[("U1", 1)] == _stated(sheet)[("U1", 2)] == "yes"


def test_yes_is_written_where_nothing_was_stated(sheet: Path) -> None:
    _edit(sheet, _strip)
    done = _tools()["set_symbol_flags"](str(sheet), [{"reference": "R1", FLAG: True}])
    assert done["ok"] is True and done["written"] is True, done
    assert _stated(sheet) == {("R1", 1): "yes", ("#PWR01", 1): None, ("U1", 1): None, ("U1", 2): None}


def test_an_older_sheet_is_refused_by_name_and_never_gets_the_token(sheet: Path) -> None:
    _edit(sheet, _strip)
    _version(sheet, 20260100)
    before = sheet.read_bytes()
    tools = _tools()
    refused = tools["set_symbol_flags"](str(sheet), [{"reference": "R1", "dnp": True}, {"reference": "U1", FLAG: True}])
    assert refused["ok"] is False and refused["code"] == "file_version_lacks_flag", refused
    assert "items[1]" in refused["reason"] and "kicad-cli sch upgrade" in refused["reason"]
    assert "KiCad 9 cannot open it afterwards" in refused["reason"]
    assert (refused["version_found"], refused["version_needed"]) == (20260100, 20260101)
    assert sheet.read_bytes() == before
    assert tools["add_symbols"](str(sheet), [{"lib_id": "Device:R", "x": 127, "y": 50.8, "ref": "R2", "value": "1k"}])["status"] == "ok"
    assert set(_stated(sheet).values()) == {None} and ("R2", 1) in _stated(sheet)


def test_a_symbol_that_ends_off_board_is_refused(sheet: Path) -> None:
    before = sheet.read_bytes()
    refused = _tools()["set_symbol_flags"](str(sheet), [{"reference": "R1", FLAG: False, "on_board": False}], allow_connectivity_change=True)
    assert refused["ok"] is False and refused["code"] == "flag_not_verifiable", refused
    assert sheet.read_bytes() == before


@pytest.mark.parametrize(("asked", "shown", "needle"), [(False, [], "lacks"), (True, [POS], "has")])
def test_the_netlist_check_fires_when_the_flag_is_not_followed(sheet: Path, monkeypatch, asked: bool, shown: list[str], needle: str) -> None:
    _edit(sheet, _strip)
    before, real = sheet.read_bytes(), sheet_editing._components_of
    monkeypatch.setattr(sheet_editing, "_components_of", lambda parsed: [{**c, "properties": shown} for c in real(parsed)])
    result = _tools()["set_symbol_flags"](str(sheet), [{"reference": "R1", FLAG: asked}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "netlist_follows_flags", result
    assert f"{needle} {POS}" in result["reason"]
    assert sheet.read_bytes() == before


def test_the_import_follows_the_flag_the_tool_stated(tmp_path: Path, monkeypatch) -> None:
    """R2 gets ``no`` and C1 ``yes``; C2 states nothing and its footprint keeps the flag. R2 also counts as a part whose units
    contradict each other: the netlist excludes it, and that decides."""
    real = si._silent_position_flag
    monkeypatch.setattr(si, "_silent_position_flag", lambda tree: real(tree) | {"R2"})
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    rev = _first_revision(tmp_path / "proj" / f"{NAME}.kicad_pcb", tmp_path) / f"{NAME}.kicad_pcb"
    _add_flags(rev, {"C1": (POS,), "C2": (POS,)})
    sch = rev.with_suffix(".kicad_sch")
    _upgrade(sch)
    _edit(sch, _strip)
    done = _tools()["set_symbol_flags"](str(sch), [{"reference": "R2", FLAG: False}, {"reference": "C1", FLAG: True}])
    assert done["ok"] is True, done
    proposal, result = _swap(rev, tmp_path, update_fields=True)
    assert result["status"] == "imported", result
    rows = {r["reference"]: (r["board"], r["schematic"], r["written"]) for r in proposal["flag_differences"] if r["flag"] == POS}
    assert rows == {"R2": (False, True, True), "C1": (True, False, True), "C2": (True, None, False)}
    out = tmp_path / "out2" / rev.name
    assert {ref: POS in si._attr_flags(_fp(out, ref)) for ref in ("R2", "C1", "C2")} == {"R2": True, "C1": False, "C2": True}
