"""replace_symbols (GitHub issue 112), with real kicad-cli.

No tool replaced a placed symbol by another lib_id (placeholder to final part): the symbol had to be
deleted and placed again, which loses its uuid, its wires and its instance data. These tests build a
small sheet through the tools, make a project library through kicad_tools' S-expression model
(``parse_string`` and ``write_layer.save`` on ``tmp_path``; no KiCad file is edited as text), replace
symbols in place and read the result back from the file and from kicad-cli's netlist.

The library pins are written here, so the expected sheet points are worked out by hand from the raw
library ``(at ...)`` (rotation 0, no mirror: sheet x = origin x + pin x, sheet y = origin y - pin y).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, sheet_editing, write_layer
from boardproof.toolsets import library as library_toolset
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._refusal_table import RefusalTable


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools(module=schematic_toolset) -> dict:
    mcp = MCPServer("test")
    module.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _pin(number: str, name: str, x: float, y: float, angle: int) -> str:
    return (f'(pin passive line (at {x} {y} {angle}) (length 1.27) (name "{name}" (effects (font (size 1.27 1.27)))) '
            f'(number "{number}" (effects (font (size 1.27 1.27)))))')


def _symbol(name: str, units: list[list[str]]) -> str:
    body = "".join(f'(symbol "{name}_{i}_1" {" ".join(pins)})' for i, pins in enumerate(units, start=1))
    return (f'(symbol "{name}" (pin_numbers hide) (pin_names (offset 0)) (in_bom yes) (on_board yes) '
            '(property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27)))) '
            f'(property "Value" "{name}" (at 0 0 0) (effects (font (size 1.27 1.27)))) '
            '(property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide)) '
            '(property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) hide)) '
            f'(symbol "{name}_0_1" (rectangle (start -1.016 -2.54) (end 1.016 2.54) (stroke (width 0.254) (type default)) (fill (type none)))) '
            f"{body})")


# Pins 1 and 2 sit where Device:R's pins sit: (0, 3.81) and (0, -3.81).
_P1, _P2 = _pin("1", "A", 0, 3.81, 270), _pin("2", "B", 0, -3.81, 90)
_LIB = "(kicad_symbol_lib (version 20231120) (generator \"test\") (generator_version \"8.0\") " + " ".join([
    _symbol("Quad", [[_P1, _P2, _pin("3", "C", 5.08, 0, 180), _pin("4", "D", -5.08, 0, 0)]]),
    _symbol("J8", [[_P1, _P2, _pin("3", "C", 5.08, 2.54, 180), _pin("4", "D", 5.08, -2.54, 180), _pin("5", "E", -5.08, 2.54, 0),
                    _pin("6", "F", -5.08, -2.54, 0), _pin("7", "G", 5.08, 5.08, 180), _pin("8", "H", 5.08, -5.08, 180)]]),
    _symbol("OnlyOne", [[_P1]]),
    _symbol("Shifted", [[_pin("1", "A", 0, 5.08, 270), _pin("2", "B", 0, -5.08, 90)]]),
    _symbol("Dual", [[_P1, _P2], [_pin("3", "C", 0, 3.81, 270), _pin("4", "D", 0, -3.81, 90)]]),
    # Renumbered: pin 3 where Device:R's pin 1 sits, pin 1 where its pin 2 sits, pin 2 away from both (issue 337).
    _symbol("Renum", [[_pin("3", "A", 0, 3.81, 270), _pin("1", "B", 0, -3.81, 90), _pin("2", "C", 5.08, 0, 180)]]),
    _symbol("Bare", [[_pin("~", "X", 0, 3.81, 270), _pin("~", "Y", 0, -3.81, 90)]]),
]) + ")"


def _wire(p1, p2):
    return {"p1": list(p1), "p2": list(p2), "route": "direct", "snap": False}


@pytest.fixture
def sheet(tmp_path) -> Path:
    """R1 (50.8, 50.8), R2 (76.2, 50.8) (both Device:R) and C1 (101.6, 50.8). Pins: R1.1 (50.8, 46.99), R1.2 (50.8, 54.61),
    R2.1 (76.2, 46.99), R2.2 (76.2, 54.61). Net NETA joins R1.1 and R2.1 (three wire segments, label on the top one);
    GNDX (two labels) joins R1.2 and R2.2 through two stubs. A project library ``parts`` is registered."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    lib = tmp_path / "proj" / "lib" / "parts.kicad_sym"
    lib.parent.mkdir(parents=True, exist_ok=True)
    write_layer.save(parse_string(_LIB), lib)
    registered = _tools(library_toolset)["register_library_asset"](str(tmp_path / "proj"), symbol_lib_path=str(lib))
    assert registered["symbol"]["status"] == "ok", registered
    tools = _tools()
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"},
        {"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2", "value": "1k"},
        {"lib_id": "Device:C", "x": 101.6, "y": 50.8, "ref": "C1", "value": "1u"},
    ])["status"] == "ok"
    assert tools["add_wires"](str(sch), [
        _wire((50.8, 46.99), (50.8, 40.64)), _wire((50.8, 40.64), (76.2, 40.64)), _wire((76.2, 40.64), (76.2, 46.99)),
        _wire((50.8, 54.61), (50.8, 59.69)), _wire((76.2, 54.61), (76.2, 59.69)),
    ])["status"] == "ok"
    assert tools["add_labels"](str(sch), [
        {"kind": "label", "x": 63.5, "y": 40.64, "text": "NETA", "snap": False},
        {"kind": "label", "x": 50.8, "y": 59.69, "text": "GNDX", "snap": False},
        {"kind": "label", "x": 76.2, "y": 59.69, "text": "GNDX", "snap": False},
    ])["status"] == "ok"
    return sch


def _root(sch: Path):
    return write_layer.load(sch)


def _nodes(sch: Path, tag: str):
    return [c for c in _root(sch).children if not c.is_atom and c.name == tag]


def _symbol_node(sch: Path, ref: str):
    return next(s for s in _nodes(sch, "symbol") if sheet_editing._ref(s) == ref)


def _nets(sch: Path) -> dict:
    tree = sheet_authoring._require_tree(sheet_authoring.find_root(sch, None))
    return sheet_editing.read_nets(tree, sch, None)


def _bytes(sch: Path) -> dict:
    return {p.name: p.read_bytes() for p in sch.parent.iterdir() if p.is_file()}


def _text(node) -> str:
    return write_layer.serialise(node, compact=True)


def _replace(sch: Path, replacements: list[dict], **kwargs) -> dict:
    return _tools()["replace_symbols"](str(sch), replacements, **{"detail": True, **kwargs})


# --------------------------------------------------------------------------- the acceptance cases


# --------------------------------------------------------------------------- connectivity


def test_a_wired_pin_whose_counterpart_lies_elsewhere_is_connectivity_changed_with_both_positions(sheet):
    before = _bytes(sheet)
    refused = _replace(sheet, [{"reference": "R1", "lib_id": "parts:Shifted"}])
    assert refused["ok"] is False and refused["code"] == "connectivity_changed", refused
    moved = [c for c in refused["connectivity"]["changes"]["items"] if c["type"] == "pin_moved"]
    assert {(c["old_pin"], tuple(c["was"]), tuple(c["now"])) for c in moved} == {
        ("1", (50.8, 46.99), (50.8, 45.72)), ("2", (50.8, 54.61), (50.8, 55.88))}, moved
    assert _bytes(sheet) == before


def test_the_pin_map_renames_only_the_replaced_reference():
    """R2 shares pin numbers with R1 but is not replaced: its nodes are never renamed."""
    before = {"/NETA": frozenset({("R1", "1"), ("R2", "1")}), "/GNDX": frozenset({("R1", "2"), ("R2", "2")})}
    after = {"/NETA": frozenset({("R1", "3"), ("R2", "1")}), "/GNDX": frozenset({("R1", "1"), ("R2", "2")})}
    renamed = sheet_editing._renumber(before, {("R1", "1"): ("R1", "3"), ("R1", "2"): ("R1", "1")})
    assert renamed == after and sheet_editing.compare_nets(renamed, after) == []
    wrong_ref = sheet_editing._renumber(before, {("R2", "1"): ("R2", "3"), ("R2", "2"): ("R2", "1")})
    assert sheet_editing.compare_nets(wrong_ref, after) != []


def test_the_pin_map_renames_are_applied_all_at_once():
    """A swap 1 <-> 2: renamed one after the other, both nodes would end on pin 1 (review F1, issue 337)."""
    before = {"/NETA": frozenset({("R1", "1"), ("R2", "1")}), "/GNDX": frozenset({("R1", "2"), ("R2", "2")})}
    after = {"/NETA": frozenset({("R1", "2"), ("R2", "1")}), "/GNDX": frozenset({("R1", "1"), ("R2", "2")})}
    renamed = sheet_editing._renumber(before, {("R1", "1"): ("R1", "2"), ("R1", "2"): ("R1", "1")})
    assert renamed == after and sheet_editing.compare_nets(renamed, after) == []


def test_pins_without_numbers_are_paired_by_name():
    old = [{"number": "~", "name": "X", "x": 0, "y": 0}, {"number": "~", "name": "Y", "x": 0, "y": 1}]
    new = [{"number": "~", "name": "Y", "x": 0, "y": 1}, {"number": "~", "name": "X", "x": 0, "y": 0}, {"number": "~", "name": "Z", "x": 0, "y": 2}]
    pairs, unmapped = sheet_editing._pair_pins(old, new, {}, "T")
    assert [(o["name"], n["name"]) for o, n in pairs] == [("X", "X"), ("Y", "Y")] and unmapped == []


# --------------------------------------------------------------------------- refusals write nothing


_REFUSED = [
    ({"reference": "R9", "lib_id": "parts:Quad"}, "not_found"),
    ({"reference": "R1", "lib_id": "nolib:Quad"}, "lib_unresolved"),
    ({"reference": "R1", "lib_id": "parts:Missing"}, "lib_unresolved"),
    ({"reference": "R1", "lib_id": "Device:R"}, "same_lib_id"),
    ({"reference": "R1", "lib_id": "parts:Quad", "pin_map": {"7": "1"}}, "invalid_pin_map"),
    ({"reference": "R1", "lib_id": "parts:Quad", "pin_map": {"1": "9"}}, "invalid_pin_map"),
    ({"reference": "R1", "lib_id": "parts:Quad", "pin_map": {"1": "3", "2": "3"}}, "invalid_pin_map"),
    ({"reference": "R1", "uuid": "x", "lib_id": "parts:Quad"}, "invalid_spec"),
    ({"reference": "R1", "lib_id": "Quad"}, "invalid_spec"),
    ({"reference": "R1", "lib_id": "parts:Quad", "colour": "red"}, "invalid_spec"),
]


def test_a_refused_spec_writes_nothing(sheet):
    """One project for the whole table: no case writes anything (issue 618)."""
    with RefusalTable(sheet.parent) as table:
        for spec, code in _REFUSED:
            with table.case(spec):
                result = _replace(sheet, [spec])
                assert result["ok"] is False and result["code"] == code, (spec, result)


def test_one_bad_entry_refuses_the_whole_batch(sheet):
    before = _bytes(sheet)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:Quad"}, {"reference": "R9", "lib_id": "parts:Quad"}])
    assert result["ok"] is False and result["code"] == "not_found"
    assert _bytes(sheet) == before
    assert _replace(sheet, [])["code"] == "invalid_spec"
    twice = _replace(sheet, [{"reference": "R1", "lib_id": "parts:Quad"}, {"reference": "R1", "lib_id": "parts:J8"}])
    assert twice["code"] == "invalid_spec" and _bytes(sheet) == before


def test_a_part_with_several_units_placed_and_a_missing_unit_are_refused(sheet):
    tools = _tools()
    assert tools["add_symbols"](str(sheet), [
        {"lib_id": "parts:Dual", "x": 130, "y": 80, "ref": "U1", "unit": 1},
        {"lib_id": "parts:Dual", "x": 150, "y": 80, "ref": "U1", "unit": 2},
        {"lib_id": "parts:Dual", "x": 170, "y": 80, "ref": "U2", "unit": 2},
    ])["status"] == "ok"
    before = _bytes(sheet)
    several = _replace(sheet, [{"reference": "U1", "lib_id": "parts:Quad"}])
    assert several["code"] in ("multi_unit_symbol", "ambiguous_reference"), several
    uuid = next(sheet_editing._uuid(s) for s in _nodes(sheet, "symbol") if sheet_editing._ref(s) == "U1" and sheet_editing._unit_of(s) == 2)
    assert _replace(sheet, [{"uuid": uuid, "lib_id": "parts:Quad"}])["code"] == "multi_unit_symbol"
    assert _replace(sheet, [{"reference": "U2", "lib_id": "parts:Quad"}])["code"] == "unit_missing"
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- the self-checks fire


def test_the_reload_check_fires_on_a_corrupted_write(sheet, monkeypatch):
    real = write_layer.load
    before = _bytes(sheet)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:Quad"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert _bytes(sheet) == before


def test_the_symbol_check_fires_when_the_swap_changes_more_than_the_library_and_pins(sheet, monkeypatch):
    real = sheet_editing._swap_symbol_library
    before = _bytes(sheet)

    def greedy(node, lib_id, numbers, uuids):
        real(node, lib_id, numbers, uuids)
        sheet_editing._set_at(node, 1.27, 1.27)

    monkeypatch.setattr(sheet_editing, "_swap_symbol_library", greedy)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:Quad"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "symbol_children_unchanged", result
    assert _bytes(sheet) == before


def test_the_staged_check_fires_when_another_library_symbol_changes(sheet, monkeypatch):
    real = sheet_editing._uses
    before = _bytes(sheet)

    def greedy(sh, name):
        table = [c for c in sh.root.children if not c.is_atom and c.name == "lib_symbols"][0]
        entry = next(e for e in table.children if not e.is_atom and e.name == "symbol" and e.get_string(0) == "Device:C")
        entry.children.pop()
        return real(sh, name)

    monkeypatch.setattr(sheet_editing, "_uses", greedy)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:Quad"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and "Device:C changed" in result["reason"], result
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- review round 1


def _tree(*names: str):
    body = " ".join(f'(symbol "{n}" (x 1))' for n in names)
    return parse_string(f"(kicad_sch (lib_symbols {body}))")


def _staged(old, new, **kw):
    try:
        sheet_editing._staged_check(old, new, sheet_editing.Outcome(**kw))
    except sheet_authoring.SheetAuthoringError as exc:
        return exc
    return None


def test_the_library_table_checks_of_the_staged_check_each_fire():
    gone = _staged(_tree("A", "B"), _tree("A"), lib_added={"C"})
    assert gone is not None and gone.code == "write_not_verified" and "B is gone" in str(gone)
    new = _staged(_tree("A"), _tree("A", "C"), lib_removed={"Z"})
    assert new is not None and "C is new" in str(new)
    kept = _staged(_tree("A", "B"), _tree("A", "B"), lib_removed={"B"})
    assert kept is not None and "B should be dropped but is still there" in str(kept)
    missing = _staged(_tree("A"), _tree("A"), lib_added={"C"})
    assert missing is not None and "C should have been added but is missing" in str(missing)
    changed = _staged(_tree("A", "B"), parse_string('(kicad_sch (lib_symbols (symbol "A" (x 1)) (symbol "B" (x 2))))'), lib_added={"C"})
    assert changed is not None and "B changed" in str(changed)
    dup = _staged(_tree("A"), _tree("A", "A"), lib_added={"C"})
    assert dup is not None and "A changed" in str(dup)
    assert _staged(_tree("A", "B"), _tree("A", "C"), lib_added={"C"}, lib_removed={"B"}) is None


def test_without_library_expectations_the_library_table_is_compared_as_one_plain_node():
    assert _staged(_tree("A"), _tree("A")) is None
    for new in (_tree("A", "C"), _tree()):
        err = _staged(_tree("A"), new)
        assert err is not None and "a node without a uuid" in str(err)


# ---- _attached: one case per kind of thing that can sit on a pin point
