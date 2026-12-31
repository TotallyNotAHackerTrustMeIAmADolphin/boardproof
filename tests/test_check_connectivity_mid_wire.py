"""check_connectivity and what KiCad 10 joins off the wire ends (GitHub issue 889).

Measured with kicad-cli 10.0.9 (netlist and ERC): a label of any kind, or a sheet pin, on the middle of a wire
(also on a crossing) joins that wire, unless a pin or a no-connect marker lies on the same point; a wire end on a
bus entry that reaches a bus is not dangling, nor is one under a directive label; and ERC counts the same hidden
power pin on another unit of a part as a member of its net. Before the fix the tool listed all of these.
"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import connectivity_check, kicad_cli, sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

_LIB = (
    '(symbol "L:U" (pin passive line (at 0 0 0) (length 2.54) (name "A") (number "1")))'
    ' (symbol "L:G" (power) (pin power_in line (at 0 0 0) (length 0) (name "G") (number "1")))'
    ' (symbol "L:H" (symbol "H_0_0" (pin power_in line (at 0 0 0) (length 0) (hide yes) (name "VCC") (number "14"))))'
    ' (symbol "L:M" (symbol "M_1_1" (pin power_in line (at 0 0 0) (length 0) (hide yes) (name "VCC") (number "14")))'
    ' (symbol "M_2_1" (pin power_in line (at 0 0 0) (length 0) (name "VCC") (number "14"))))'
)


def _part(ref: str, x: float, y: float, lib: str = "L:U", unit: int = 1) -> str:
    return (f'(symbol (lib_id "{lib}") (at {x} {y} 0) (unit {unit})'
            f' (property "Reference" "{ref}") (property "Value" "v"))')


def _wire(x1: float, y1: float, x2: float, y2: float, kind: str = "wire") -> str:
    return f"({kind} (pts (xy {x1} {y1}) (xy {x2} {y2})))"


def _label(x: float, y: float, kind: str = "label") -> str:
    return f'({kind} "S" (at {x} {y} 0))'


def _sheet(*items: str):
    return parse_string(f"(kicad_sch (version 20250114) (lib_symbols {_LIB}) " + " ".join(items) + ")")


def _open(root) -> set[str]:
    return {p["reference"] for p in connectivity_check.unconnected_pins(root, "", [])[0]}


def _floating(root) -> set[tuple[float, float]]:
    return {tuple(i.position) for i in connectivity_check.refine_issues(root, [], "")}


# U1.1 at (10, 10) with a wire to (30, 10); the thing under test is at (20, 10)
_STUB = (_part("U1", 10, 10), _wire(10, 10, 30, 10))


@pytest.mark.parametrize("kind", ["label", "global_label", "hierarchical_label"])
def test_a_label_on_the_middle_of_a_wire_joins_it(kind):
    root = _sheet(*_STUB, _label(20, 10, kind))
    assert _open(root) == set()
    assert _floating(root) == {(30.0, 10.0)}  # the free end stays dangling, as in ERC


def test_a_sheet_pin_on_the_middle_of_a_wire_joins_it():
    assert _open(_sheet(*_STUB, '(sheet (at 20 10) (size 10 10) (pin "S" input (at 20 10 180)))')) == set()


def test_a_label_on_a_crossing_joins_both_wires():
    root = _sheet(*_STUB, _part("U2", 20, 0), _wire(20, 0, 20, 20), _label(20, 10))
    assert _open(root) == set()


@pytest.mark.parametrize("extra", [
    pytest.param((_label(20, 11),), id="label-beside-the-wire"),
    pytest.param((_label(20, 10.0005),), id="label-half-a-micrometre-off"),  # KiCad's hit test is one internal unit
    pytest.param((_label(20, 10), "(no_connect (at 20 10))"), id="no-connect-on-the-label"),
    pytest.param((_label(20, 10), _part("U2", 20, 10)), id="pin-on-the-label"),
    pytest.param(('(netclass_flag "" (at 20 10 90))',), id="directive-label"),
    pytest.param((_part("#G", 20, 10, "L:G"),), id="power-symbol"),
    pytest.param(("(no_connect (at 20 10))",), id="no-connect-marker"),
])
def test_what_does_not_join_on_the_middle_of_a_wire(extra):
    assert "U1" in _open(_sheet(*_STUB, *extra))


@pytest.mark.parametrize("items", [
    pytest.param(("(no_connect (at 30 10))",), id="wire-end"),
    pytest.param((_wire(30, 10, 30, 20), "(no_connect (at 30 10))"), id="corner"),
    pytest.param((_wire(30, 10, 30, 20), "(no_connect (at 30 20))"), id="round-a-corner"),
])
def test_a_no_connect_marker_at_a_wire_end_marks_the_pin(items):
    found, marked = connectivity_check.unconnected_pins(_sheet(*_STUB, *items), "", [])
    assert found == [] and [(m["via"], m["attached"]) for m in marked] == [("no_connect_marker", False)]


def test_a_no_connect_marker_on_a_junction_marks_the_pin():
    found, marked = connectivity_check.unconnected_pins(_sheet(*_STUB, "(junction (at 20 10))", "(no_connect (at 20 10))"), "", [])
    assert found == [] and [m["reference"] for m in marked] == ["U1"]


def test_a_hidden_pin_wired_to_a_marker_is_marked():
    root = _sheet(_part("U1", 10, 10, "L:H"), _wire(10, 10, 30, 10), "(no_connect (at 30 10))")
    found, marked = connectivity_check.unconnected_pins(root, "", [])
    assert found == [] and [m["reference"] for m in marked] == ["U1"]


@pytest.mark.parametrize("lib", ["L:U", "L:M"])
def test_the_same_pin_number_on_another_unit_is_a_member(lib):
    two = _part("U1", 10, 10, lib, 1), _part("U1", 30, 10, lib, 2)
    assert _open(_sheet(*two, _wire(10, 10, 30, 10))) == set()
    assert len(connectivity_check.unconnected_pins(_sheet(*two, _wire(10, 10, 10, 20)), "", [])[0]) == 2


def test_two_symbols_with_one_reference_and_unit_wired_together_are_joined():
    two = _part("U1", 10, 10), _part("U1", 30, 10)
    assert _open(_sheet(*two, _wire(10, 10, 30, 10))) == set()  # ERC accepts them
    assert len(connectivity_check.unconnected_pins(_sheet(*two), "", [])[0]) == 2


def test_a_directive_label_ends_a_wire_end():
    assert _floating(_sheet(*_STUB, '(netclass_flag "" (at 30 10 90))')) == set()


@pytest.mark.parametrize("size, bus, dangling", [
    pytest.param("2 2", _wire(32, 0, 32, 20, "bus"), False, id="entry-to-the-middle-of-a-bus"),
    pytest.param("2 2", _wire(32, 12, 32, 20, "bus"), False, id="entry-to-a-bus-end"),
    pytest.param("2 2", _wire(34, 0, 34, 20, "bus"), True, id="entry-reaches-no-bus"),
])
def test_a_wire_end_on_a_bus_entry(size, bus, dangling):
    root = _sheet(*_STUB, f"(bus_entry (at 30 10) (size {size}))", bus)
    assert ((30.0, 10.0) in _floating(root)) is dangling


def test_a_wire_end_on_the_far_side_of_a_bus_entry():
    root = _sheet(*_STUB, "(bus_entry (at 32 12) (size -2 -2))", _wire(32, 0, 32, 20, "bus"))
    assert (30.0, 10.0) not in _floating(root)


def test_the_same_hidden_pin_on_two_units_proves_itself():
    one = _part("U1", 10, 10, "L:H", 1)
    assert _open(_sheet(one)) == {"U1"}
    assert _open(_sheet(one, _part("U1", 10, 30, "L:H", 2))) == set()


def test_kicad_agrees(tmp_path: Path):
    """Resistors with a wire on pin 2, each with one case on the wire: ERC flags the same pins and wires."""
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    sch = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    ys = [25.4 + 12.7 * i for i in range(11)]
    specs = [{"lib_id": "Device:R", "x": 50.8, "y": y, "ref": f"R{i}", "rotation": 90} for i, y in enumerate(ys)]
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    pins = [tools["get_symbol_pins"](str(sch), [f"R{i}"])["symbols"][0]["pins"] for i in range(11)]
    right = [max(p["x"] for p in two) for two in pins]
    wires = [{"p1": [right[i], y], "p2": [76.2, y], "route": "direct", "snap": False} for i, y in enumerate(ys)]
    assert tools["add_wires"](str(sch), wires)["status"] == "ok"

    root = write_layer.load(sch)
    mid, end = 63.5, 76.2
    items = [
        f'(label "A" (at {mid} {ys[0]} 0) (effects (font (size 1.27 1.27))))',
        f'(global_label "B" (shape input) (at {mid} {ys[1]} 0) (effects (font (size 1.27 1.27))))',
        f'(label "C" (at {mid} {ys[2]} 0) (effects (font (size 1.27 1.27))))', f"(no_connect (at {mid} {ys[2]}))",
        f"(bus_entry (at {end} {ys[3]}) (size 2.54 2.54))", f"(bus (pts (xy 78.74 {ys[3] - 5.08}) (xy 78.74 {ys[3] + 5.08})))",
        f"(bus_entry (at {end} {ys[4]}) (size 2.54 2.54))",
        f'(netclass_flag "" (length 2.54) (shape round) (at {end} {ys[5]} 90) (effects (font (size 1.27 1.27))))',
        f'(netclass_flag "" (length 2.54) (shape round) (at {mid} {ys[6]} 90) (effects (font (size 1.27 1.27))))',
        f"(no_connect (at {end} {ys[7]}))",
        f"(junction (at {mid} {ys[8]}))", f"(no_connect (at {mid} {ys[8]}))",
        f'(hierarchical_label "H" (shape input) (at {mid} {ys[9]} 0) (effects (font (size 1.27 1.27))))',
        f'(sheet (at {mid} {ys[10]}) (size 5.08 5.08) (property "Sheetname" "c" (at {mid} {ys[10]} 0)) '
        f'(property "Sheetfile" "c.kicad_sch" (at {mid} {ys[10]} 0)) '
        f'(pin "P" input (at {mid} {ys[10]} 180) (effects (font (size 1.27 1.27))) (uuid "{uuid.uuid4()}")))',
    ]
    for item in items:
        node = parse_string(item)
        node.append(parse_string(f'(uuid "{uuid.uuid4()}")'))
        root.append(node)
    write_layer.save(root, sch, sub_sheets=False)
    shutil.copy(project_toolset._project_create(str(tmp_path / "child"), "c")["schematic_path"], sch.parent / "c.kicad_sch")

    saved = write_layer.load(sch)
    pin_ids = {p.find_children("uuid")[0].get_string(0): (sheet_editing._ref(s), p.get_string(0))
               for s in saved.find_children("symbol") for p in s.find_children("pin")}
    wire_ids = {w.find_children("uuid")[0].get_string(0): sheet_editing._wire_ends(w)[0][1] for w in saved.find_children("wire")}
    # ERC names the entry that reaches no bus, not the wire on it
    wire_ids |= {e.find_children("uuid")[0].get_string(0): sheet_editing._at(e)[1] for e in saved.find_children("bus_entry")}
    flagged, erc_wires = set(), []
    for violation in (v for s in kicad_cli.run_erc(sch)["sheets"] for v in s["violations"]):
        if violation["type"] == "pin_not_connected":
            flagged |= {pin_ids[i["uuid"]] for i in violation["items"] if i["uuid"] in pin_ids}  # not the sheet pin
        elif violation["type"] == "unconnected_wire_endpoint":
            erc_wires += [wire_ids[i["uuid"]] for i in violation["items"] if i["uuid"] in wire_ids]
    assert {("R2", "2"), ("R6", "2")} <= flagged, flagged
    assert not {("R0", "2"), ("R7", "2"), ("R8", "2"), ("R9", "2"), ("R10", "2")} & flagged  # the sheet says what it should
    assert {(p["reference"], p["pin_number"]) for p in connectivity_check.unconnected_pins(saved, "", [])[0]} == flagged
    assert sorted(round(i.position[1], 2) for i in connectivity_check.refine_issues(saved, [], "")) == sorted(round(y, 2) for y in erc_wires)
