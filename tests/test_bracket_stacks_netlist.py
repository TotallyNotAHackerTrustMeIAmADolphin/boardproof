"""Pins numbered as a stack in brackets (issue 655), with real kicad-cli: the netlist lists ``[2,3,6,7]`` as 2, 3, 6 and 7.

``Reference_Voltage:TL431D`` (A = ``[2,3,6,7]``) and ``Regulator_Switching:MIC2207`` (``[1,12]``, ``[2,11]``, ``[3,10]``) are KiCad's own.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from boardproof import no_connects, pin_wiring, schematic_import, sheet_editing as se, symbol_version, write_layer
from boardproof.sheet_authoring import SheetAuthoringError
from boardproof.toolsets import schematic as schematic_toolset
from tests import _label_stub_fixture as fx
from tests.test_add_labels_stub import _broken

tools = fx.tools
_need_kicad_cli = fx._need_kicad_cli
U1 = {"lib_id": "Reference_Voltage:TL431D", "x": 101.6, "y": 50.8, "ref": "U1", "value": "TL431"}
STACK, A = "[2,3,6,7]", (99.06, 50.8)
A_NODES = {("U1", n) for n in "2367"}


def _new_sheet(tmp_path):
    """A sheet of a version that knows stacked pin numbers; an older one refuses the symbols (issue 673)."""
    sch = fx.new_sheet(tmp_path)
    root = write_layer.load(sch)
    write_layer.set_number(root.find_children("version")[0], 0, symbol_version.STACKED_PINS)
    write_layer.save(root, sch)
    return sch


def _sheet(tmp_path, tools, *more):
    sch = _new_sheet(tmp_path)
    fx.add(tools, sch, U1, *more)
    return sch


def _label(text="SIG", at=A):
    return {"kind": "label", "text": text, "x": at[0], "y": at[1]}


def test_a_label_on_a_stack_gets_its_stub(tmp_path, tools):
    sch = _sheet(tmp_path, tools)
    out = tools["add_labels"](str(sch), [_label()])
    assert out["status"] == "ok" and out["stubs"][0]["pin"] == f"U1.{STACK}" and len(fx.wires(sch)) == 1, out
    assert set(fx.netlist(sch)["/SIG"]) == A_NODES


def test_a_stack_the_netlist_lists_only_in_part_is_refused(tmp_path, tools, monkeypatch):
    sch = _sheet(tmp_path, tools)
    real = schematic_toolset._netlist_census

    def without_one(*args, **kwargs):
        census = real(*args, **kwargs)
        census["exact_nets"] = {n: {k: c for k, c in nodes.items() if k != ("U1", "6")} for n, nodes in census["exact_nets"].items()}
        return census

    monkeypatch.setattr(schematic_toolset, "_netlist_census", without_one)
    before = sch.read_bytes()
    out = tools["add_labels"](str(sch), [_label()])
    assert out["status"] != "ok" and f"does not list U1.{STACK}" in out["reason"] and sch.read_bytes() == before, out


def test_a_label_whose_stub_changes_the_net_of_a_stack_is_refused(tmp_path, tools, monkeypatch):
    """The stub is drawn right but also joins R1: the netlist with the label on the pin differs (as for a plain pin, issue 523)."""
    sch = _sheet(tmp_path, tools, {**fx.RES, "x": 76.2})
    before = sch.read_bytes()
    remove = se._remove
    _broken(monkeypatch, lambda root: root.children.append(pin_wiring.wire_node((96.52, 50.8), (76.2, 46.99))))
    monkeypatch.setattr(se, "_remove", lambda root, nodes: remove(root, root.find_children("wire")))  # the control loses the stray wire too
    out = tools["add_labels"](str(sch), [_label()])
    assert out["status"] != "ok" and "with the labels on the pins" in out["reason"] and sch.read_bytes() == before, out


def test_connect_pins_joins_every_number_of_a_stack(tmp_path, tools):
    sch = _sheet(tmp_path, tools, {**fx.RES, "x": 76.2, "rotation": 90})
    out = tools["connect_pins"](str(sch), [{"from": f"U1.{STACK}", "to": "R1.2"}])
    assert out["ok"] is True and out["count"] == 1, out
    assert A_NODES | {("R1", "2")} in [set(n) for n in fx.netlist(sch).values()]


def test_connect_pins_checks_every_number_of_a_stack():
    """The self-check: one number of the stack is not on the net of the other pin."""
    pin, other = SimpleNamespace(), SimpleNamespace()
    sheet = SimpleNamespace(told=SimpleNamespace(refs=lambda node: ["U1"] if node is pin else ["R1"]))
    before = {"Net-(a)": frozenset({("U1", "1"), ("U1", "2")}), "Net-(b)": frozenset({("R1", "1")})}
    compare = pin_wiring._compare(sheet, [((pin, "[1,2]"), (other, "1"))])
    assert compare(before, {"Net-(a)": frozenset({("U1", "1"), ("U1", "2"), ("R1", "1")})}, set()) == []
    with pytest.raises(SheetAuthoringError, match="U1.2 and R1.1"):
        compare(before, {"Net-(a)": frozenset({("U1", "1"), ("R1", "1")}), "Net-(b)": frozenset({("U1", "2")})}, set())
    reverse = pin_wiring._compare(sheet, [((other, "1"), (pin, "[1,2]"))])
    with pytest.raises(SheetAuthoringError, match="R1.1 and U1.2"):
        reverse(before, {"Net-(a)": frozenset({("U1", "1"), ("R1", "1")}), "Net-(b)": frozenset({("U1", "2")})}, set())


def test_no_connects_mark_an_open_stack_and_leave_a_wired_one(tmp_path, tools):
    sch = _sheet(tmp_path, tools, {"lib_id": "Regulator_Switching:MIC2207", "x": 152.4, "y": 101.6, "ref": "U2", "value": "x"})
    assert tools["add_labels"](str(sch), [_label()])["status"] == "ok"
    refused = tools["add_no_connects"](str(sch), [{"references": ["U1"], "pins": [STACK]}])
    assert refused["code"] == "pin_connected", refused
    out = tools["add_no_connects"](str(sch), [{"references": ["U1", "U2"], "pins": "unconnected"}])
    assert out["status"] == "ok" and out["connected_pins_left_alone"] == 1, out
    assert {"[1,12]", "[2,11]", "[3,10]", "1", "8"} <= {e["pin"] for e in out["added"]} and STACK not in {e["pin"] for e in out["added"]}


def test_a_net_moves_from_one_stack_to_another(tmp_path, tools):
    sch = _new_sheet(tmp_path)
    fx.add(tools, sch, {**U1, "lib_id": "Regulator_Switching:MIC2207"})
    at = {p["number"]: (p["x"], p["y"]) for p in tools["get_symbol_pins"](str(sch), ["U1"])["symbols"][0]["pins"]}
    assert tools["add_labels"](str(sch), [_label("VIN", at["[1,12]"])])["status"] == "ok"
    out = tools["move_nets_to_pins"](str(sch), [{"reference": "U1", "nets": {"VIN": "[2,11]"}}])
    assert out["status"] == "ok", out
    nets = [set(n) for n in fx.netlist(sch).values()]
    assert set(fx.netlist(sch)["/VIN"]) == {("U1", "2"), ("U1", "11")} and {("U1", "1"), ("U1", "12")} in nets


def test_a_pin_net_needs_every_number_on_one_net():
    where = {("U1", "1"): "a", ("U1", "2"): "a", ("U1", "3"): "b"}
    assert se.pin_net(where, "U1", "[1-2]") == "a" and se.pin_net(where, "U1", "3") == "b"
    assert se.pin_net(where, "U1", "[2-3]") is None and se.pin_net(where, "U1", "[3-4]") is None and se.pin_net(where, "U1", "9") is None
    assert not no_connects._is_open("unconnected-(U1-A-Pad1)", frozenset({("U1", "1"), ("U1", "3")}), se.pin_nodes("U1", "[1-2]"))


def test_the_import_finds_the_nodes_of_a_stack_on_another_sheet():
    rec = {"reference": "U1", "on_board": True, "path": "/r/s", "uuid": "u2", "unit": "2", "sheet": "s.kicad_sch", "pins": ["[1-2]", "4"]}
    raw = [{"reference": "U1", "sheet_tstamps": "/", "uuids": ["u1"]}]
    tree = SimpleNamespace(uses=[(None, "/r")])
    nodes = {("U1", n) for n in "124"}
    assert schematic_import._netlist_mismatches(tree, [rec], raw, nodes) == []
    (problem,) = schematic_import._netlist_mismatches(tree, [rec], raw, nodes - {("U1", "2")})
    assert "no node U1 pin [1-2]" in problem
