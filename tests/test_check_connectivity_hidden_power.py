"""check_connectivity and hidden power_in pins of ordinary symbols (GitHub issue 118).

KiCad joins an invisible ``power_in`` pin of an ordinary symbol to the net of the same name, without
a wire (``SCH_PIN::IsGlobalPower`` is a ``power_in`` pin that is not visible;
``CONNECTION_GRAPH::generateGlobalPowerPinSubGraphs`` gives it the net name of its shown pin name,
"legacy invisible + power-in pins on non-power symbols", and skips a pin that is wired up: "ERC will
warn about this: user has wired up an invisible pin"; eeschema/connection_graph.cpp and
eeschema/sch_pin.cpp of the KiCad source, read 2026-11-05).

Reproduction (before the fix): a sheet with two 74LS00 power units (unit 5, pins GND and VCC, hidden
through the low-level S-expression API because no standard library symbol of KiCad 10.0 has a hidden
``power_in`` pin outside the power library) and a ground symbol wired to a resistor. kicad-cli 10.0.7
ERC reports no ``pin_not_connected`` for the hidden pins and the netlist joins U1.7, U2.7 and R1.2 in
GND; ``check_connectivity`` listed all four hidden pins as unconnected.

Measured with kicad-cli (the cases of ``test_the_reader_agrees_with_erc``): a hidden pin counts as
connected only when its name-net holds something that proves it: a visible part pin that is not
``no_connect``, another hidden power pin, a label, a sheet pin, or a no-connect marker. Another power
symbol or a ``PWR_FLAG`` is not proof, and a lone hidden pin joins nothing and ERC flags the pin.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import connectivity_check, kicad_cli, sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._fixture_copy import copy_fixture

# --------------------------------------------------------------------------- raw reader, no kicad-cli


def _sheet(extra: str = "", *, hide: str = "(hide yes)", second: bool = False, name: str = "VCC", ptype: str = "power_in",
          power_value: str | None = None, power_local: bool = False, wired_power: bool = True):
    """A sheet with U1 (one pin at the symbol origin) and optionally U2 with the same pin, a power
    symbol of ``power_value`` and ``extra`` raw items."""
    lib = (
        f'(symbol "L:U" (pin {ptype} line (at 0 0 0) (length 2.54) {hide} (name "{name}") (number "1")))'
        ' (symbol "power:P" (power' + (" local" if power_local else "") + ') (pin power_in line (at 0 0 0) (length 0)'
        ' (name "P") (number "1")))'
    )
    parts = [f'(lib_symbols {lib})', '(symbol (lib_id "L:U") (at 10 10 0) (property "Reference" "U1") (property "Value" "x"))']
    if second:
        parts.append('(symbol (lib_id "L:U") (at 10 30 0) (property "Reference" "U2") (property "Value" "x"))')
    if power_value is not None:
        parts.append(f'(symbol (lib_id "power:P") (at 50 50 0) (property "Reference" "#PWR1") (property "Value" "{power_value}"))')
        if wired_power:
            # the wire must reach something (a dangling stub or another power symbol is not enough): a label
            parts.append('(wire (pts (xy 50 50) (xy 50 60))) (label "X" (at 50 60 0))')
    parts.append(extra)
    return parse_string("(kicad_sch (version 20250114) " + " ".join(parts) + ")")


def _open(root, **kw) -> set[tuple[str, str]]:
    found, marked = connectivity_check.unconnected_pins(root, "", [], **kw)
    assert marked == []
    return {(p["reference"], p["pin_number"]) for p in found}


def test_a_lone_hidden_power_pin_is_unconnected():
    assert _open(_sheet()) == {("U1", "1")}


def test_two_hidden_power_pins_of_one_name_join_each_other():
    assert _open(_sheet(second=True)) == set()


def test_hidden_power_pins_of_different_names_do_not_join():
    other = parse_string(
        '(kicad_sch (lib_symbols (symbol "L:U" (pin power_in line (at 0 0 0) (length 2.54) (hide yes) (name "A") (number "1")))'
        ' (symbol "L:V" (pin power_in line (at 0 0 0) (length 2.54) (hide yes) (name "B") (number "1"))))'
        ' (symbol (lib_id "L:U") (at 10 10 0) (property "Reference" "U1") (property "Value" "x"))'
        ' (symbol (lib_id "L:V") (at 10 30 0) (property "Reference" "U2") (property "Value" "x")))'
    )
    assert _open(other) == {("U1", "1"), ("U2", "1")}


def test_an_attached_power_symbol_of_that_value_joins_the_pin():
    assert _open(_sheet(power_value="VCC")) == set()


def test_a_power_symbol_with_nothing_on_its_pin_joins_nothing():
    assert _open(_sheet(power_value="VCC", wired_power=False)) == {("U1", "1")}


@pytest.mark.parametrize("other", ["VCC", "X"])
def test_another_power_symbol_is_no_partner_of_a_power_symbol(other):
    """Measured with kicad-cli 10.0.9 (cases power_pair, power_flag, power_other_value, power_stacked, issue 553)."""
    second = f'(symbol (lib_id "power:P") (at 50 60 0) (property "Reference" "#PWR2") (property "Value" "{other}"))'
    wired = _sheet("(wire (pts (xy 50 50) (xy 50 60))) " + second, power_value="VCC", wired_power=False)
    assert _open(wired) == {("U1", "1")}
    stacked = _sheet(second.replace("(at 50 60 0)", "(at 50 50 0)"), power_value="VCC", wired_power=False)
    assert _open(stacked) == {("U1", "1")}


def test_a_power_symbol_with_a_no_connect_marker_is_a_member():
    """Measured with kicad-cli 10.0.9 (case marked_power, issue 553)."""
    assert _open(_sheet("(no_connect (at 50 50))", power_value="VCC", wired_power=False)) == set()


def test_a_power_symbol_reaching_a_part_pin_behind_another_power_symbol_is_a_member():
    chain = ('(wire (pts (xy 50 50) (xy 50 60))) (symbol (lib_id "power:P") (at 50 60 0) (property "Reference" "#PWR2") '
             '(property "Value" "X")) (wire (pts (xy 50 60) (xy 50 70))) '
             '(symbol (lib_id "L:R") (at 50 70 0) (property "Reference" "R1") (property "Value" "x"))')
    root = _sheet(chain, power_value="VCC", wired_power=False)
    root.find_children("lib_symbols")[0].children.append(
        parse_string('(symbol "L:R" (pin passive line (at 0 0 0) (length 2.54) (name "~") (number "1")))'))
    assert _open(root) == set()


def test_a_power_symbol_of_another_value_joins_nothing():
    assert _open(_sheet(power_value="GND")) == {("U1", "1")}


def test_a_local_power_symbol_joins_a_global_power_pin_on_its_sheet():
    """Measured with kicad-cli 10.0.7 (case local_power_member below, issue 183)."""
    assert _open(_sheet(power_value="VCC", power_local=True)) == set()


def test_a_label_of_that_text_on_the_same_sheet_joins_the_pin():
    assert _open(_sheet('(label "VCC" (at 90 90 0))')) == set()
    assert _open(_sheet('(label "OTHER" (at 90 90 0))')) == {("U1", "1")}


def test_a_label_joins_the_pin_on_a_child_sheet_too():
    root = _sheet('(label "VCC" (at 90 90 0))')
    found, _ = connectivity_check.unconnected_pins(root, "child.kicad_sch", [])
    assert found == []


def test_a_visible_power_pin_does_not_join_by_name():
    assert _open(_sheet(hide="", second=True)) == {("U1", "1"), ("U2", "1")}


def test_a_hidden_pin_that_is_not_power_in_does_not_join_by_name():
    assert _open(_sheet(ptype="passive", second=True)) == {("U1", "1"), ("U2", "1")}


def test_a_pin_with_a_no_connect_marker_is_a_member_of_the_net():
    """Measured with kicad-cli 10.0.7 (case marked_member below, issue 183): ERC flags neither pin."""
    found, marked = connectivity_check.unconnected_pins(_sheet("(no_connect (at 10 30))", second=True), "", [])
    assert found == []
    assert [(p["reference"], p["via"]) for p in marked] == [("U2", "no_connect_marker")]


def test_a_nameless_hidden_pin_joins_nothing():
    for name in ("~", ""):
        assert _open(_sheet(second=True, name=name)) == {("U1", "1"), ("U2", "1")}


def test_hide_no_and_the_bare_hide_atom():
    assert _open(_sheet(hide="(hide no)", second=True)) == {("U1", "1"), ("U2", "1")}
    assert _open(_sheet(hide="hide", second=True)) == set()


def test_a_wired_hidden_pin_still_joins_its_name_net():
    """Measured with kicad-cli 10.0.7: ERC accepts the unwired U2 pin when U1's pin of that name carries
    a wire (see test_the_reader_agrees_with_erc_across_sheets), although KiCad's source comment says a
    wired invisible pin is skipped. A lone pin with a dangling stub is flagged (case lone_stub)."""
    assert _open(_sheet("(wire (pts (xy 10 10) (xy 20 10)))")) == {("U1", "1")}
    assert _open(_sheet("(wire (pts (xy 10 10) (xy 20 10)))", second=True)) == set()


def test_a_hidden_pin_with_a_no_connect_marker_is_listed_as_marked():
    found, marked = connectivity_check.unconnected_pins(_sheet("(no_connect (at 10 10))"), "", [])
    assert found == [] and [m["via"] for m in marked] == ["no_connect_marker"]


def test_a_dangling_stub_is_no_attachment_but_a_wire_to_a_pin_or_label_is():
    lib = '(lib_symbols (symbol "L:R" (pin passive line (at 0 0 0) (length 2.54) (name "~") (number "1"))))'
    r1 = '(symbol (lib_id "L:R") (at 10 10 0) (property "Reference" "R1") (property "Value" "x"))'
    r2 = '(symbol (lib_id "L:R") (at 30 20 0) (property "Reference" "R2") (property "Value" "x"))'

    def sheet(*items):
        return parse_string("(kicad_sch " + " ".join((lib, r1, r2) + items) + ")")

    stub = "(wire (pts (xy 10 10) (xy 20 10)))"
    assert _open(sheet(stub)) == {("R1", "1"), ("R2", "1")}
    assert _open(sheet(stub, '(label "N" (at 20 10 0))')) == {("R2", "1")}
    # two hops to R2, the second over a junction on a wire body; without the junction R2 is not reached
    hop = "(wire (pts (xy 20 0) (xy 20 20)))"
    leg = "(wire (pts (xy 20 20) (xy 30 20)))"
    assert _open(sheet("(wire (pts (xy 10 10) (xy 20 10)))", "(wire (pts (xy 20 10) (xy 20 20)))", leg)) == set()
    assert _open(sheet(stub, hop, leg)) == {("R1", "1"), ("R2", "1")}
    assert _open(sheet(stub, hop, leg, "(junction (at 20 10))")) == set()


def test_a_power_symbol_as_the_only_direct_partner_proves_nothing():
    """Measured with kicad-cli 10.0.9 (cases gnd_wired, gnd_touching, flag_only, issue 553)."""
    wired = _sheet("(wire (pts (xy 50 50) (xy 10 10)))", power_value="VCC", wired_power=False)
    assert _open(wired) == {("U1", "1")}
    touching = _sheet('(symbol (lib_id "power:P") (at 10 10 0) (property "Reference" "#PWR9") (property "Value" "VCC"))')
    assert _open(touching) == {("U1", "1")}


def test_stacked_hidden_pins_prove_nothing_for_each_other():
    """Measured with kicad-cli 10.0.9 (case hidden_stack, issue 553)."""
    pin = '(pin power_in line (at 0 0 0) (length 2.54) (hide yes) (name "VCC") (number "{}"))'
    root = parse_string(f'(kicad_sch (lib_symbols (symbol "L:U" {pin.format(1)} {pin.format(2)}))'
                        ' (symbol (lib_id "L:U") (at 10 10 0) (property "Reference" "U1") (property "Value" "x")))')
    assert _open(root) == {("U1", "1")}


def test_a_pwr_flag_names_no_net():
    """A power symbol whose pin is not power_in gives no name: two PWR_FLAGs do not join the pins they are wired to
    (measured with kicad-cli 10.0.9, case a_flag_on_each, issue 553)."""
    hidden = '(pin power_in line (at 0 0 0) (length 2.54) (hide yes) (name "{}") (number "1"))'
    flag = '(symbol (lib_id "power:F") (at {} 20 0) (property "Reference" "#FLG{}") (property "Value" "PWR_FLAG"))'
    root = parse_string(
        f'(kicad_sch (lib_symbols (symbol "L:A" {hidden.format("A")}) (symbol "L:B" {hidden.format("B")})'
        ' (symbol "power:F" (power) (pin power_out line (at 0 0 0) (length 0) (name "F") (number "1"))))'
        ' (symbol (lib_id "L:A") (at 10 10 0) (property "Reference" "U1") (property "Value" "x"))'
        ' (symbol (lib_id "L:B") (at 30 10 0) (property "Reference" "U2") (property "Value" "x"))'
        f' {flag.format(10, 1)} {flag.format(30, 2)}'
        ' (wire (pts (xy 10 10) (xy 10 20))) (wire (pts (xy 30 10) (xy 30 20))))')
    assert _open(root) == {("U1", "1"), ("U2", "1")}


def _with_part(extra: str, pin: str, *, instance: str = "") -> SExp:
    """A lone hidden VCC pin and a VCC power symbol wired to the pin of a part L:R."""
    root = _sheet(f'(wire (pts (xy 50 50) (xy 50 70))) (symbol (lib_id "L:R") (at 50 70 0) (property "Reference" "R1") '
                  f'(property "Value" "x") {instance}) ' + extra, power_value="VCC", wired_power=False)
    root.find_children("lib_symbols")[0].children.append(parse_string(f'(symbol "L:R" {pin})'))
    return root


@pytest.mark.parametrize("pin, instance", [
    ('(pin no_connect line (at 0 0 0) (length 2.54) (name "~") (number "1"))', ""),
    ('(pin passive line (at 0 0 0) (length 2.54) (hide yes) (name "~") (number "1"))', ""),
    ('(pin passive line (at 0 0 0) (length 2.54) (name "~") (number "1"))', '(pin "1" (alternate "X"))'),
])
def test_a_part_pin_that_is_no_proof(pin, instance):
    """no_connect type: ERC flags the hidden pin. Hidden or with an alternate function selected: not proven, listed."""
    assert ("U1", "1") in _open(_with_part("", pin, instance=instance))


def test_a_visible_part_pin_behind_a_power_symbol_is_proof():
    assert _open(_with_part("", '(pin passive line (at 0 0 0) (length 2.54) (name "~") (number "1"))')) == set()


# --------------------------------------------------------------------------- against kicad-cli


@pytest.fixture
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture(scope="module")
def tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _wire(p1, p2):
    return {"p1": list(p1), "p2": list(p2), "route": "direct", "snap": False}


def _hide_power_pins(sch: Path, lib_id: str) -> None:
    """Make the power_in pins of the embedded library symbol hidden (low-level S-expression API)."""
    root = write_layer.load(sch)
    for table in root.find_children("lib_symbols"):
        for lib in table.find_children("symbol"):
            if lib.get_string(0) != lib_id:
                continue
            for unit in lib.find_children("symbol"):
                for pin in unit.find_children("pin"):
                    if pin.children[0].value == "power_in":
                        pin.children.append(SExp.list("hide", write_layer.symbol("yes")))
    write_layer.save(root, sch)


def _gate(unit: int, ref: str, x: float) -> dict:
    return {"lib_id": "74xx:74LS00", "x": x, "y": 60, "ref": ref, "value": "74LS00", "unit": unit}


def _build(tmp_path: Path, tools: dict, specs: list[dict], after=None) -> Path:
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    _hide_power_pins(sch, "74xx:74LS00")
    if after is not None:
        after(sch)
    return sch


def _pin(tools, sch: Path, ref: str, number: str) -> list[float]:
    for pin in tools["get_symbol_pins"](str(sch), [ref])["symbols"][0]["pins"]:
        if pin["number"] == number:
            return [pin["x"], pin["y"]]
    raise AssertionError(f"{ref}.{number}")


def _kicad_version() -> tuple[int, ...]:
    out = subprocess.run([str(kicad_cli.find_kicad_cli()), "version"], check=True, capture_output=True, text=True).stdout
    return tuple(int(n) for n in re.findall(r"\d+", out)[:3])


def _pins_by_uuid(sch: Path) -> tuple[dict[str, tuple[str, str]], set[str]]:
    """``{pin uuid: (reference, number)}`` of every placed symbol and the uuids of every sheet pin, read from the raw
    nodes of all sheets in the project folder."""
    pins: dict[str, tuple[str, str]] = {}
    sheet_pins: set[str] = set()
    for path in sch.parent.glob("*.kicad_sch"):
        root = write_layer.load(path)
        for symbol in root.find_children("symbol"):
            ref = next(p.get_string(1) for p in symbol.find_children("property") if p.get_string(0) == "Reference")
            for pin in symbol.find_children("pin"):
                pins[pin.find_children("uuid")[0].get_string(0)] = (ref, pin.get_string(0))
        for sheet in root.find_children("sheet"):
            sheet_pins |= {p.find_children("uuid")[0].get_string(0) for p in sheet.find_children("pin")}
    return pins, sheet_pins


def _erc_open(sch: Path, tmp_path: Path) -> set[tuple[str, str]]:
    """The pins ERC flags, by item uuid: the item text is localised and differs for a hidden pin (issue 553)."""
    out = tmp_path / "erc.json"
    subprocess.run([str(kicad_cli.find_kicad_cli()), "sch", "erc", "--format", "json", "-o", str(out), str(sch)],
                   check=True, capture_output=True)
    pins, sheet_pins = _pins_by_uuid(sch)
    flagged: set[tuple[str, str]] = set()
    for sh in json.loads(out.read_text(encoding="utf-8"))["sheets"]:
        for violation in sh["violations"]:
            if violation["type"] == "pin_not_connected":
                for item in violation["items"]:
                    if item["uuid"] in sheet_pins:
                        continue  # the unused sheet pin of the child sheet symbol
                    assert item["uuid"] in pins, item
                    flagged.add(pins[item["uuid"]])
    # the power symbols' own pins are flagged by ERC and skipped by check_connectivity (issue 109)
    return {pin for pin in flagged if not pin[0].startswith("#")}


def _tool_open(tools: dict, sch: Path, tmp_path: Path) -> set[tuple[str, str]]:
    copy = tmp_path / "copy"
    copy_fixture(sch.parent, copy)  # the netlist cross-check writes beside its input
    got = tools["check_connectivity"](str(copy / sch.name))
    assert got["status"] == "ok", got
    return {(p["reference"], p["pin_number"]) for p in got["unconnected_pins"]}


@pytest.mark.parametrize("case", ["pair_with_ground_symbol", "lone", "label"])
def test_the_reader_agrees_with_erc(case, tools, tmp_path, _need_kicad_cli):
    specs = {
        "pair_with_ground_symbol": [_gate(5, "U1", 60), _gate(5, "U2", 100), {"lib_id": "Device:R", "x": 140, "y": 100, "ref": "R1", "value": "1k"},
                                    {"lib_id": "power:GND", "x": 140, "y": 130, "ref": "#PWR01", "value": "GND"}],
        "lone": [_gate(5, "U1", 60)],
        "label": [_gate(5, "U1", 60)],
    }[case]

    def after(sch: Path) -> None:
        if case == "pair_with_ground_symbol":
            r2, gnd = _pin(tools, sch, "R1", "2"), _pin(tools, sch, "#PWR01", "1")
            assert tools["add_wires"](str(sch), [_wire(r2, gnd)])["status"] == "ok"
            assert tools["add_labels"](str(sch), [{"kind": "no_connect", "x": _pin(tools, sch, "R1", "1")[0],
                                                   "y": _pin(tools, sch, "R1", "1")[1], "snap": False}])["status"] == "ok"
        if case == "label":
            assert tools["add_labels"](str(sch), [{"kind": "label", "x": 120, "y": 120, "text": "GND", "snap": False}])["status"] == "ok"

    sch = _build(tmp_path, tools, specs, after)
    erc = _erc_open(sch, tmp_path)
    mine = _tool_open(tools, sch, tmp_path)
    assert mine == erc, (mine, erc)
    expected = {
        "pair_with_ground_symbol": set(),
        "lone": {("U1", "7"), ("U1", "14")},
        "label": {("U1", "14")},
    }[case]
    assert erc == expected  # the sheets say what the unit tests above rely on


def test_the_members_are_counted_per_sheet_as_erc_does(tools, tmp_path, _need_kicad_cli):
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    root = Path(made["schematic_path"])
    assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    child = root.parent / "child.kicad_sch"
    assert tools["add_symbols"](str(root), [_gate(5, "U1", 60)])["status"] == "ok"
    placed = tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 152.4, "y": 38.1,
                                                   "width": 25.4, "height": 25.4,
                                                   "pins": [{"name": "SIG", "direction": "input", "side": "left"}]}])
    assert placed["status"] == "ok", placed
    assert tools["add_symbols"](str(child), [_gate(5, "U2", 60)])["status"] == "ok"
    for path in (root, child):
        _hide_power_pins(path, "74xx:74LS00")
    erc = _erc_open(root, tmp_path)
    mine = _tool_open(tools, root, tmp_path)
    assert mine == erc, (mine, erc)
    # ERC counts the members of one sheet: each lone hidden pin is flagged, although the netlist
    # joins U1.7 and U2.7 in GND across the two sheets.
    assert erc == {("U1", "7"), ("U1", "14"), ("U2", "7"), ("U2", "14")}
    assert sheet_editing.nets_from(root)["GND"] >= {("U1", "7"), ("U2", "7")}


def _label_item(text: str) -> dict:
    kind, _, text = text.rpartition(":")  # "global:GND" is a global label, "GND" a plain one
    return {"kind": kind or "label", "x": 120, "y": 120, "text": text, "snap": False}


def _stub_from(tools: dict, sch: Path) -> None:
    pin = _pin(tools, sch, "U1", "7")
    assert tools["add_wires"](str(sch), [_wire(pin, [pin[0], pin[1] + 5.08])])["status"] == "ok"


def _r_stub(tools: dict, sch: Path) -> None:
    pin = _pin(tools, sch, "R1", "1")
    assert tools["add_wires"](str(sch), [_wire(pin, [pin[0], pin[1] - 5.08])])["status"] == "ok"


def _nc_on_u1_7(tools: dict, sch: Path) -> None:
    x, y = _pin(tools, sch, "U1", "7")
    assert tools["add_labels"](str(sch), [{"kind": "no_connect", "x": x, "y": y, "snap": False}])["status"] == "ok"


def _local_gnd(tools: dict, sch: Path) -> None:
    """Make the embedded power:GND a (power local) symbol (low-level API, as _hide_power_pins) and wire R1.2 to it."""
    root = write_layer.load(sch)
    for table in root.find_children("lib_symbols"):
        for lib in table.find_children("symbol"):
            if lib.get_string(0) == "power:GND":
                flag = lib.find_children("power")[0]
                flag.children[:] = [write_layer.symbol("local")]  # replaces a "global" atom if present
    write_layer.save(root, sch)
    assert tools["add_wires"](str(sch), [_wire(_pin(tools, sch, "R1", "2"), _pin(tools, sch, "#PWR01", "1"))])["status"] == "ok"


def _power_stub(tools: dict, sch: Path) -> None:
    pin = _pin(tools, sch, "#PWR01", "1")
    assert tools["add_wires"](str(sch), [_wire(pin, [pin[0], pin[1] + 5.08])])["status"] == "ok"


def _power_pair(tools: dict, sch: Path) -> None:
    assert tools["add_wires"](str(sch), [_wire(_pin(tools, sch, "#PWR01", "1"), _pin(tools, sch, "#PWR02", "1"))])["status"] == "ok"


def _power_flag(tools: dict, sch: Path) -> None:
    assert tools["add_wires"](str(sch), [_wire(_pin(tools, sch, "#PWR01", "1"), _pin(tools, sch, "#FLG01", "1"))])["status"] == "ok"


def _nc_on_power(tools: dict, sch: Path) -> None:
    x, y = _pin(tools, sch, "#PWR01", "1")
    assert tools["add_labels"](str(sch), [{"kind": "no_connect", "x": x, "y": y, "snap": False}])["status"] == "ok"


def _power_label(tools: dict, sch: Path) -> None:
    x, y = _pin(tools, sch, "#PWR01", "1")
    assert tools["add_labels"](str(sch), [{"kind": "label", "x": x, "y": y, "text": "OTHER", "snap": False}])["status"] == "ok"


def _stack_r_pins(tools: dict, sch: Path) -> None:
    """Move pin 2 of the embedded Device:R onto pin 1 (low-level API), so R1's two pins are stacked."""
    root = write_layer.load(sch)
    for table in root.find_children("lib_symbols"):
        for lib in table.find_children("symbol"):
            if lib.get_string(0) != "Device:R":
                continue
            pins = {p.find_children("number")[0].get_string(0): p for u in lib.find_children("symbol") for p in u.find_children("pin")}
            pins["2"].find_children("at")[0].children[:] = list(pins["1"].find_children("at")[0].children)
    write_layer.save(root, sch)


def _to_resistor(tools: dict, sch: Path) -> None:
    pin, target = _pin(tools, sch, "U1", "7"), _pin(tools, sch, "R1", "1")
    assert tools["add_wires"](str(sch), [_wire(pin, [pin[0], target[1]]), _wire([pin[0], target[1]], target)])["status"] == "ok"


_GND1 = {"lib_id": "power:GND", "x": 140, "y": 130, "ref": "#PWR01", "value": "GND"}
_GND2 = {**_GND1, "ref": "#PWR02", "x": 180}
_RESISTOR = {"lib_id": "Device:R", "x": 140, "y": 100, "ref": "R1", "value": "1k"}
# name: (root symbols, child symbols or None, extra on the root, extra on the child, what ERC flags, measured with kicad-cli 10.0.7)
_ACROSS = {
    "wired_stub": ([_gate(5, "U1", 60), _gate(5, "U2", 100)], None, "stub", None, set()),
    "wired_to_resistor": ([_gate(5, "U1", 60), _gate(5, "U2", 100), _RESISTOR], None, "to_r", None, {("R1", "2")}),
    "child_label_child_pins": ([_gate(5, "U1", 60)], [_gate(5, "U2", 60)], None, "GND", {("U1", "7"), ("U1", "14"), ("U2", "14")}),
    "child_label_lone_child_pin": ([], [_gate(5, "U2", 60)], None, "GND", {("U2", "14")}),
    "root_label_lone_child_pin": ([], [_gate(5, "U2", 60)], "GND", None, {("U2", "7"), ("U2", "14")}),
    "global_label_same_sheet": ([_gate(5, "U1", 60)], None, "global:GND", None, {("U1", "14")}),
    "global_label_child_vs_root_pin": ([_gate(5, "U1", 60)], [], None, "global:GND", {("U1", "7"), ("U1", "14")}),
    # issue 183 (former 143) item 3: a dangling stub is no attachment
    "lone_stub": ([_gate(5, "U1", 60)], None, "stub", None, {("U1", "7"), ("U1", "14")}),
    "resistor_stub": ([_RESISTOR], None, "r_stub", None, {("R1", "1"), ("R1", "2")}),
    # items 1 and 2: a no-connect-marked hidden pin and a (power local) symbol are members
    "marked_member": ([_gate(5, "U1", 60), _gate(5, "U2", 100)], None, "nc_u1_7", None, set()),
    "local_power_member": ([_gate(5, "U1", 60), _RESISTOR, {"lib_id": "power:GND", "x": 140, "y": 130, "ref": "#PWR01", "value": "GND"}],
                           None, "local_gnd", None, {("R1", "1"), ("U1", "14")}),
    # review of bec740e: a power symbol joins its net only when its pin reaches something; stacked pins
    "power_stub": ([_gate(5, "U1", 60), _GND1], None, "power_stub", None, {("U1", "7"), ("U1", "14")}),
    # issue 553: another power symbol is no partner (measured with kicad-cli 10.0.9); see _OLDER_ERC
    "power_pair": ([_gate(5, "U1", 60), _GND1, _GND2], None, "power_pair", None, {("U1", "7"), ("U1", "14")}),
    "power_flag": ([_gate(5, "U1", 60), _GND1, {"lib_id": "power:PWR_FLAG", "x": 180, "y": 130, "ref": "#FLG01", "value": "PWR_FLAG"}],
                   None, "power_flag", None, {("U1", "7"), ("U1", "14")}),
    "power_other_value": ([_gate(5, "U1", 60), _GND1, {"lib_id": "power:+5V", "x": 180, "y": 130, "ref": "#PWR02", "value": "+5V"}],
                          None, "power_pair", None, {("U1", "7"), ("U1", "14")}),
    "power_stacked": ([_gate(5, "U1", 60), _GND1, {**_GND1, "ref": "#PWR02"}], None, None, None, {("U1", "7"), ("U1", "14")}),
    "marked_power": ([_gate(5, "U1", 60), _GND1], None, "nc_power", None, {("U1", "14")}),
    "power_label": ([_gate(5, "U1", 60), _GND1], None, "power_label", None, {("U1", "14")}),
    "stacked": ([_RESISTOR], None, "stacked", None, {("R1", "1")}),
    "child_label_lone_root_pin": ([_gate(5, "U1", 60)], [], None, "GND", {("U1", "7"), ("U1", "14")}),
}


_FLAG = {"lib_id": "power:PWR_FLAG", "x": 180, "y": 130, "ref": "#FLG01", "value": "PWR_FLAG"}
_P5 = {"lib_id": "power:+5V", "x": 180, "y": 130, "ref": "#PWR02", "value": "+5V"}
_VCC = {"lib_id": "power:VCC", "x": 180, "y": 130, "ref": "#PWR02", "value": "VCC"}
_BOTH = {("U1", "7"), ("U1", "14")}
# a hidden pin and what it is wired to directly (review of 4add321): name: (symbols, wires, embedded library edit, flagged by ERC)
_DIRECT = {
    "gnd_wired": ([_GND1], [("#PWR01.1", "U1.7")], None, _BOTH),
    "gnd_touching": ([], [], "touch", _BOTH),
    "flag_only": ([_FLAG], [("#FLG01.1", "U1.7")], None, _BOTH),
    "other_value_only": ([_P5], [("#PWR02.1", "U1.7")], None, _BOTH),
    "gnd_and_flag": ([_GND1, _FLAG], [("#PWR01.1", "U1.7"), ("#FLG01.1", "U1.7")], None, _BOTH),
    "a_flag_on_each": ([_FLAG, {**_FLAG, "ref": "#FLG02", "x": 220}], [("#FLG01.1", "U1.7"), ("#FLG02.1", "U1.14")], None, _BOTH),
    "no_connect_type_partner": ([_GND1, _RESISTOR], [("#PWR01.1", "R1.1")], "nc_type", _BOTH),
    "gnd_to_the_other_hidden_pin": ([_GND1], [("#PWR01.1", "U1.14")], None, set()),
    "gnd_wired_second_pin": ([_gate(5, "U2", 100), _GND1], [("#PWR01.1", "U1.7")], None, set()),
    "two_hidden_names_wired": ([], [("U1.7", "U1.14")], None, set()),
    "power_merge": ([_GND1, _VCC], [("#PWR01.1", "#PWR02.1")], None, set()),
    "hidden_stack": ([], [], "stack_hidden", {("U1", "7")}),
    "dnp_partner": ([_RESISTOR], [("R1.1", "U1.7")], "dnp", {("U1", "14"), ("R1", "2")}),
}
# ERC accepts these; the reader cannot prove them and lists more (stricter)
_STRICTER = {
    "hidden_passive_partner": ([_GND1, _RESISTOR], [("#PWR01.1", "R1.1")], "hide_r", {("U1", "14"), ("R1", "2")}, _BOTH | {("R1", "2")}),
}


def _lib_pins(root: SExp, lib_id: str):
    for table in root.find_children("lib_symbols"):
        for lib in table.find_children("symbol"):
            if lib.get_string(0) == lib_id:
                for unit in lib.find_children("symbol"):
                    yield from unit.find_children("pin")


def _edit(tools: dict, sch: Path, how: str) -> None:
    if how == "touch":
        x, y = _pin(tools, sch, "U1", "7")
        assert tools["add_symbols"](str(sch), [{**_GND1, "x": x, "y": y}])["status"] == "ok"
        return
    root = write_layer.load(sch)
    if how == "nc_type":
        for pin in _lib_pins(root, "Device:R"):
            pin.children[0] = write_layer.symbol("no_connect")
    elif how == "hide_r":
        for pin in _lib_pins(root, "Device:R"):
            pin.children.append(SExp.list("hide", write_layer.symbol("yes")))
    elif how == "stack_hidden":
        pins = {p.find_children("number")[0].get_string(0): p for p in _lib_pins(root, "74xx:74LS00")
                if p.children[0].value == "power_in"}
        pins["14"].find_children("at")[0].children[:] = list(pins["7"].find_children("at")[0].children)
        pins["14"].find_children("name")[0].set_value(0, "GND")
    elif how == "dnp":
        for symbol in root.find_children("symbol"):
            if symbol.find_children("lib_id")[0].get_string(0) == "Device:R":
                symbol.find_children("dnp")[0].children[0] = write_layer.symbol("yes")
    write_layer.save(root, sch)


def _run_direct(tools: dict, tmp_path: Path, symbols, wires, how):
    def after(sch: Path) -> None:
        if how:
            _edit(tools, sch, how)
        for a, b in wires:
            assert tools["add_wires"](str(sch), [_wire(_pin(tools, sch, *a.split(".")), _pin(tools, sch, *b.split(".")))])["status"] == "ok"

    sch = _build(tmp_path, tools, [_gate(5, "U1", 60), *symbols], after)
    return _erc_open(sch, tmp_path), _tool_open(tools, sch, tmp_path)


@pytest.mark.parametrize("case", list(_DIRECT))
def test_the_reader_agrees_with_erc_on_wired_hidden_pins(case, tools, tmp_path, _need_kicad_cli):
    symbols, wires, how, expected = _DIRECT[case]
    erc, mine = _run_direct(tools, tmp_path, symbols, wires, how)
    assert erc == expected, erc
    assert mine == erc, (mine, erc)


@pytest.mark.parametrize("case", list(_STRICTER))
def test_the_reader_is_stricter_than_erc_where_it_has_no_proof(case, tools, tmp_path, _need_kicad_cli):
    symbols, wires, how, accepted, listed = _STRICTER[case]
    erc, mine = _run_direct(tools, tmp_path, symbols, wires, how)
    assert erc == accepted, erc
    assert mine == listed, mine


_ERC_VARIES = {"power_stub": {("U1", "14")}, "stacked": {("R1", "2")}}
# KiCad before 10.0.9: what was measured with 10.0.7, where a second power symbol was enough; the reader stays stricter
_OLDER_ERC = {"power_pair": {("U1", "14")}, "power_flag": {("U1", "14")}, "power_other_value": {("U1", "14")},
              "power_stacked": {("U1", "14")}}
_EXTRAS = {"power_flag": _power_flag, "nc_power": _nc_on_power, "power_label": _power_label, "power_stub": _power_stub, "power_pair": _power_pair, "stacked": _stack_r_pins, "r_stub": _r_stub, "nc_u1_7": _nc_on_u1_7, "local_gnd": _local_gnd}


@pytest.mark.parametrize("case", list(_ACROSS))
def test_the_reader_agrees_with_erc_across_sheets(case, tools, tmp_path, _need_kicad_cli):
    root_symbols, child_symbols, root_extra, child_extra, expected = _ACROSS[case]
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    root = Path(made["schematic_path"])
    child = root.parent / "child.kicad_sch"
    if child_symbols is not None:
        assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    if root_symbols:
        assert tools["add_symbols"](str(root), root_symbols)["status"] == "ok"
    if child_symbols is not None:
        placed = tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 152.4, "y": 38.1,
                                                       "width": 25.4, "height": 25.4,
                                                       "pins": [{"name": "SIG", "direction": "input", "side": "left"}]}])
        assert placed["status"] == "ok", placed
        if child_symbols:
            assert tools["add_symbols"](str(child), child_symbols)["status"] == "ok"
    for path in (root, child):
        if path.exists():
            _hide_power_pins(path, "74xx:74LS00")
    if root_extra == "stub":
        _stub_from(tools, root)
    elif root_extra == "to_r":
        _to_resistor(tools, root)
    elif root_extra in _EXTRAS:
        _EXTRAS[root_extra](tools, root)
    elif root_extra:
        assert tools["add_labels"](str(root), [_label_item(root_extra)])["status"] == "ok"
    if child_extra:
        assert tools["add_labels"](str(child), [_label_item(child_extra)])["status"] == "ok"
    erc = _erc_open(root, tmp_path)
    mine = _tool_open(tools, root, tmp_path)
    if case in _ERC_VARIES:
        # ERC's verdict varies between runs (measured): for a pin whose only partner is a power symbol
        # joined to nothing it sometimes accepts the pin (the reader flags it, fails closed); for a stack
        # it flags one pin of the stack, R1.1 or R1.2 (the reader lists the lowest number)
        assert erc in (expected, _ERC_VARIES[case]), erc
        assert mine == expected, (mine, erc)
        return
    if case in _OLDER_ERC and _kicad_version() < (10, 0, 9):
        assert erc in (expected, _OLDER_ERC[case]), erc
        assert mine == expected, (mine, erc)
        return
    assert erc == expected, erc
    assert mine == erc, (mine, erc)
