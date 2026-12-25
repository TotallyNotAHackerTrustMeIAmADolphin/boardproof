"""propose_label_stubs / confirm_label_stubs (issue 523): move every label off its pin in one call, the nets unchanged."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from boardproof import kicad_cli, label_stubs, write_layer
from tests import _label_stub_fixture as fx
from tests._fixture_copy import copy_fixture
from tests._label_stub_fixture import BOTTOM, RES, TOP
from tests._refusal_table import RefusalTable

tools = fx.tools
_need_kicad_cli = fx._need_kicad_cli
END = (TOP[0], 44.45)


def _both(tools, sch: Path, *args, **kwargs) -> tuple[dict, dict]:
    before = sch.read_bytes()
    plan = tools["propose_label_stubs"](str(sch), *args, **kwargs)
    assert sch.read_bytes() == before and plan["written"] is False, plan
    assert plan["revision_token"], plan
    done = tools["confirm_label_stubs"](str(sch), plan["revision_token"], **({"root_sch": kwargs["root_sch"]} if "root_sch" in kwargs else {}))
    assert done["written"] is True, done
    return plan, done


def test_eighty_labels_in_one_call_with_the_same_netlist(tmp_path, tools):
    """The case of the report: 40 parts with a label of one of the three kinds on every pin."""
    sch = fx.new_sheet(tmp_path)
    assert tools["set_paper"](str(sch), [{"size": "A2"}])["ok"] is True
    parts = [{**RES, "ref": f"R{i + 1}", "x": round(50.8 + 12.7 * (i % 20), 2), "y": 50.8 + 38.1 * (i // 20)} for i in range(40)]
    fx.add(tools, sch, *parts)
    kinds = ("label", "global", "hier")
    fx.on_pin(tools, sch, *[(f"N{(i + side) % 40}", (p["x"], round(p["y"] + (3.81 if side else -3.81), 2)), kinds[((i + side) % 40) % 3])
                            for i, p in enumerate(parts) for side in (0, 1)])
    nets = fx.netlist(sch)
    assert len(fx.found(tools, sch)) == 80 and sum(len(v) for v in nets.values()) == 80
    plan, done = _both(tools, sch)
    assert plan["status"] == done["status"] == "ok" and plan["all_moved"] is done["all_moved"] is True
    assert plan["count"] == done["count"] == done["wires_added"] == 80 and done["blocked"] == []
    assert fx.netlist(sch) == nets and fx.found(tools, sch) == []
    assert {round(b[1] - a[1], 2) for a, b in fx.wires(sch)} == {2.54}


def test_the_moved_label_keeps_uuid_angle_and_justify_and_a_global_label_takes_its_texts_along(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    assert tools["add_labels"](str(sch), [{"kind": "global", "text": "G", "x": TOP[0], "y": TOP[1], "rotation": 90, "justify": "left", "stub": False}])["status"] == "ok"

    from kicad_tools.sexp import SExp

    tree = write_layer.load(sch)  # KiCad gives a global label its sheet references as a property with a place of its own
    tree.find_children("global_label")[0].children.append(SExp.list(
        "property", write_layer.string("Intersheetrefs"), write_layer.string("${INTERSHEET_REFS}"),
        SExp.list("at", write_layer.number(TOP[0] + 5.08), write_layer.number(TOP[1]), write_layer.number(0))))
    write_layer.save(tree, sch)

    def raw():
        node = write_layer.load(sch).find_children("global_label")[0]
        places = [[at.get_float(0), at.get_float(1)] for at in [node.find_children("at")[0], *(p.find_children("at")[0] for p in node.find_children("property"))]]
        for at in [node.find_children("at")[0], *(p.find_children("at")[0] for p in node.find_children("property"))]:
            write_layer.set_number(at, 0, 0)
            write_layer.set_number(at, 1, 0)
        return places, write_layer.serialise(node, compact=True)

    places, rest = raw()
    assert len(places) == 2
    _both(tools, sch)
    moved, same = raw()
    assert same == rest and [[round(b[0] - a[0], 3), round(b[1] - a[1], 3)] for a, b in zip(places, moved, strict=True)] == [[0, -2.54]] * len(places)


@pytest.mark.parametrize("asked,length", [(1.27, 1.27), (5.08, 5.08), (3.0, 3.0)])
def test_the_length_asked_for(tmp_path, tools, asked, length):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.on_pin(tools, sch, ("SIG", TOP))
    _plan, done = _both(tools, sch, stub_mm=asked)
    assert done["moved"][0]["length"] == length and fx.labels(sch)["SIG"] == (TOP[0], round(TOP[1] - length, 2))


def test_a_bad_length_is_refused(tmp_path, tools):
    """One project for the whole table: no case writes anything (issue 618)."""
    sch = fx.new_sheet(tmp_path)
    with RefusalTable(sch.parent) as table:
        for bad in [1.0, 0, -2.54, 30, "2.54", True, float("nan"), None]:
            with table.case(bad):
                assert tools["propose_label_stubs"](str(sch), stub_mm=bad)["code"] == "invalid_spec", bad


def test_selectors_pick_the_labels_and_the_rest_stays(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.on_pin(tools, sch, ("A", TOP), ("B", BOTTOM), ("FREE", (152.4, 50.8)))
    plan, _done = _both(tools, sch, [{"texts": ["A", "FREE"]}])
    assert plan["count"] == 1 and plan["labels_read"] == 2 and plan["not_on_a_pin"] == 1
    assert fx.labels(sch) == {"A": END, "B": BOTTOM, "FREE": (152.4, 50.8)}
    assert tools["propose_label_stubs"](str(sch), [{"texts": ["NOPE"]}])["code"] == "not_found"


def test_nothing_on_a_pin_gives_no_token(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    out = tools["propose_label_stubs"](str(sch))
    assert out["status"] == "ok" and out["count"] == 0 and out["revision_token"] is None and out["all_moved"] is True


def test_a_blocked_label_makes_the_result_partial_and_the_others_move(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.wire(tools, sch, (91.44, 45.72), (111.76, 45.72))
    fx.on_pin(tools, sch, ("UP", TOP), ("DOWN", BOTTOM))
    nets = fx.netlist(sch)
    plan, done = _both(tools, sch)
    for out in (plan, done):
        assert out["status"] == "partial" and out["ok"] is False and out["all_moved"] is False and out["blocked_count"] == 1, out
        assert out["blocked"][0]["text"] == "UP" and out["blocked"][0]["pin"] == "R1.1" and "wire" in out["blocked"][0]["reasons"][0]
    assert fx.labels(sch) == {"UP": TOP, "DOWN": (BOTTOM[0], 57.15)} and fx.netlist(sch) == nets
    assert [h["items"][0]["text"] for h in fx.found(tools, sch)] == ["UP"]


def test_only_blocked_labels_give_no_token(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.wire(tools, sch, (91.44, 45.72), (111.76, 45.72))
    fx.on_pin(tools, sch, ("UP", TOP))
    out = tools["propose_label_stubs"](str(sch))
    assert out["status"] == "partial" and out["ok"] is False and out["revision_token"] is None


def test_a_label_on_a_short_wire_is_moved_out_along_it(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.wire(tools, sch, TOP, (TOP[0], 46.35))
    fx.on_pin(tools, sch, ("SIG", (TOP[0], 46.35)))
    _both(tools, sch)
    assert fx.labels(sch)["SIG"] == END and fx.wires(sch) == [[END, (TOP[0], 46.35)], [(TOP[0], 46.35), TOP]]
    assert "/SIG" in fx.netlist(sch) and fx.found(tools, sch) == []


# ---- the fail-open checklist


def test_every_unit_of_a_multi_unit_part(tmp_path, tools):
    """Checklist 1: LM324, units 1 and 2 and the power unit 5, each label at its own unit's pin."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, *[{"lib_id": "Amplifier_Operational:LM324", "x": 63.5 + 38.1 * i, "y": 76.2, "ref": "U1", "value": "LM324", "unit": u} for i, u in enumerate((1, 2, 5))])
    pins = [(u["unit"], p["number"], (p["x"], p["y"])) for u in tools["get_symbol_pins"](str(sch), ["U1"])["symbols"] for p in u["pins"]]
    assert len(pins) == 8
    fx.on_pin(tools, sch, *[(f"P{number}", at) for _u, number, at in pins])
    nets = fx.netlist(sch)
    assert {f"/P{number}": {("U1", number)} for _u, number, _at in pins}.items() <= {k: set(v) for k, v in nets.items()}.items()
    _plan, done = _both(tools, sch)
    assert done["count"] == 8 and fx.netlist(sch) == nets and fx.found(tools, sch) == []


@pytest.fixture
def tree(tmp_path, tools) -> tuple[Path, Path]:
    """A root and a child in a subfolder; the child has R1 with a hierarchical label on pin 1 and a local label on pin 2, the root a
    label on the sheet pin and R1's twin R2."""
    root = fx.new_sheet(tmp_path)
    (root.parent / "sub").mkdir()
    assert tools["create_sheets"](str(root), [{"file": "sub/child.kicad_sch"}])["status"] == "ok"
    child = root.parent / "sub" / "child.kicad_sch"
    placed = tools["add_sheet_symbols"](str(root), [{"file": "sub/child.kicad_sch", "name": "Child", "x": 152.4, "y": 50.8, "width": 25.4, "height": 25.4,
                                                     "pins": [{"name": "IO", "direction": "input"}]}])
    assert placed["status"] == "ok", placed
    fx.add(tools, child, RES)
    fx.on_pin(tools, child, ("IO", TOP, "hier"), ("LOCAL", BOTTOM))
    fx.add(tools, root, {**RES, "ref": "R2"})
    pin = write_layer.load(root).find_children("sheet")[0].find_children("pin")[0].find_children("at")[0]
    fx.on_pin(tools, root, ("BUS", TOP), ("BUS", (pin.get_float(0), pin.get_float(1))))
    return root, child


@pytest.mark.parametrize("named", [True, False])
def test_a_child_sheet_in_a_subfolder_and_the_sheet_pin_of_its_parent(tree, tools, named):
    """Checklist 2 and 9: the project's netlist decides, with and without root_sch."""
    root, child = tree
    nets = fx.netlist(root)
    assert any(set(v) == {("R1", "1"), ("R2", "1")} for v in nets.values()), nets  # joined through the sheet pin
    _both(tools, root)
    assert fx.netlist(root) == nets
    extra = {"root_sch": str(root)} if named else {}
    plan = tools["propose_label_stubs"](str(child), **extra)
    if not plan["ok"]:  # a child whose folder has no project file: the root cannot be found without its name
        assert not named and plan["written"] is False
        return
    done = tools["confirm_label_stubs"](str(child), plan["revision_token"], **extra)
    assert done["ok"] is True and done["count"] == 2, done
    assert fx.netlist(root) == nets and fx.found(tools, root) == []


@pytest.mark.parametrize("side,way", [("left", (-1, 0)), ("right", (1, 0)), ("top", (0, -1)), ("bottom", (0, 1))])
def test_a_label_on_a_sheet_pin_leaves_the_sheet_symbol_on_its_own_side(tmp_path, tools, side, way):
    root = fx.new_sheet(tmp_path)
    assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 101.6, "y": 50.8, "width": 25.4, "height": 25.4,
                                                   "pins": [{"name": "IO", "direction": "input", "side": side}]}])["status"] == "ok"
    at = write_layer.load(root).find_children("sheet")[0].find_children("pin")[0].find_children("at")[0]
    pin = (at.get_float(0), at.get_float(1))
    edge = {"left": pin[0] == 101.6, "right": pin[0] == 127.0, "top": pin[1] == 50.8, "bottom": pin[1] == 76.2}
    assert edge[side], "the pin is not on the edge this test names"
    fx.on_pin(tools, root, ("SIG", pin))
    _plan, done = _both(tools, root)
    assert done["ok"] is True and fx.labels(root)["SIG"] == (round(pin[0] + 2.54 * way[0], 2), round(pin[1] + 2.54 * way[1], 2))


def test_a_sheet_used_twice_is_compared_in_both_uses(tmp_path, tools):
    """The netlist knows the part of each use by its per-use reference, not by the sheet's own Reference property."""
    root = fx.new_sheet(tmp_path)
    assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    child = root.parent / "child.kicad_sch"
    spec = {"file": "child.kicad_sch", "y": 50.8, "width": 25.4, "height": 25.4, "pins": [{"name": "IO", "direction": "input"}]}
    assert tools["add_sheet_symbols"](str(root), [{**spec, "name": "One", "x": 101.6}])["status"] == "ok"
    from boardproof import sheet_authoring

    tree = write_layer.load(root)
    twin = copy.deepcopy(tree.find_children("sheet")[0])
    for node in [twin, *twin.find_children("pin")]:  # a second use, as KiCad's copy and paste makes one
        node.find_children("uuid")[0].children[:] = sheet_authoring._uuid().children
        at = node.find_children("at")[0]
        write_layer.set_number(at, 0, at.get_float(0) + 50.8)
    write_layer.set_string(next(p for p in twin.find_children("property") if p.get_string(0) == "Sheetname"), 1, "Two")
    tree.children.insert(tree.children.index(tree.find_children("sheet")[0]) + 1, twin)
    write_layer.save(tree, root)
    fx.add(tools, child, RES)
    tree = write_layer.load(child)
    uses = [u for p in tree.find_children("symbol")[0].find_children("instances")[0].find_children("project") for u in p.find_children("path")]
    assert len(uses) == 2
    for use, ref in zip(uses, ("R11", "R12"), strict=True):  # as KiCad annotates the two uses; the Reference property stays R1
        write_layer.set_string(use.find_children("reference")[0], 0, ref)
    write_layer.save(tree, child)
    fx.on_pin(tools, child, ("IO", TOP, "hier"), ("LOCAL", BOTTOM))
    nets = fx.netlist(root)
    assert {("R11", "2"), ("R12", "2")} <= {n for v in nets.values() for n in v} and not any(n[0] == "R1" for v in nets.values() for n in v)
    assert sum("LOCAL" in n for n in nets) == 2, nets
    _plan, done = _both(tools, child, root_sch=str(root))
    assert done["count"] == 2 and fx.netlist(root) == nets


@pytest.mark.parametrize("points", [((91.44, 45.72), (111.76, 45.72)), ((101.6, 44.45), (101.6, 30.48)), ((101.6, 45.72), (111.76, 45.72))])
def test_a_bus_is_in_the_way_like_a_wire(tmp_path, tools, points):
    from boardproof import pin_wiring

    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    root = write_layer.load(sch)
    bus = pin_wiring.wire_node(*points)
    bus.name = "bus"
    root.children.append(bus)
    write_layer.save(root, sch)
    fx.on_pin(tools, sch, ("SIG", TOP))
    out = tools["propose_label_stubs"](str(sch))
    short = points[0][1] == 44.45  # this one ends 2.54 mm above the pin: 1.27 mm is still free
    assert (out["count"], out["blocked_count"]) == ((1, 0) if short else (0, 1)), out
    assert out["would_move"][0]["length"] == 1.27 if short else "a bus" in out["blocked"][0]["reasons"][0]


def test_hidden_pins_and_power_symbols_are_left_alone(tmp_path, tools):
    """Checklist 3 and 8: a label on a power symbol names that net and stays; a marker on the next pin stays too."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {"lib_id": "power:GND", "x": 127.0, "y": 50.8, "ref": "#PWR01", "value": "GND"},
           {"lib_id": "power:GND", "x": BOTTOM[0], "y": BOTTOM[1], "ref": "#PWR02", "value": "GND"})
    fx.on_pin(tools, sch, ("SIG", TOP), ("AT_POWER", (127.0, 50.8)))
    nets = fx.netlist(sch)
    _plan, done = _both(tools, sch)
    assert [m["text"] for m in done["moved"]] == ["SIG"] and fx.labels(sch)["AT_POWER"] == (127.0, 50.8) and fx.netlist(sch) == nets


def _library_pins(sch: Path, lib_id: str, change) -> None:
    root = write_layer.load(sch)
    entry = next(e for e in root.find_children("lib_symbols")[0].find_children("symbol") if e.get_string(0) == lib_id)
    for unit in entry.find_children("symbol"):
        for pin in unit.find_children("pin"):
            change(pin)
    write_layer.save(root, sch)


def test_a_power_symbol_with_a_visible_pin_is_left_alone(tmp_path, tools):
    """The stock library hides power pins; an own power symbol may show one."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, {"lib_id": "power:GND", "x": 127.0, "y": 50.8, "ref": "#PWR01", "value": "GND"})

    def show(pin) -> None:
        pin.children[:] = [c for c in pin.children if (c.value if c.is_atom else c.name) != "hide"]

    _library_pins(sch, "power:GND", show)
    fx.on_pin(tools, sch, ("AT_POWER", (127.0, 50.8)))
    out = tools["propose_label_stubs"](str(sch))
    assert out["count"] == 0 and out["not_on_a_pin"] == 1 and out["ok"] is True, out


def test_a_label_on_a_hidden_pin_is_left_alone(tmp_path, tools):
    from kicad_tools.sexp import SExp

    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    _library_pins(sch, "Device:R", lambda pin: pin.children.append(SExp.list("hide", write_layer.symbol("yes"))))
    fx.on_pin(tools, sch, ("SIG", TOP))
    out = tools["propose_label_stubs"](str(sch))
    assert out["count"] == 0 and out["not_on_a_pin"] == 1 and fx.found(tools, sch) == [], out


# ---- a pin that has a wire: where the label may go on it


@pytest.mark.parametrize("what", ["label", "crossing"])
def test_the_label_does_not_slide_onto_another_item_or_a_crossing_wire(tmp_path, tools, what):
    """2.54 mm out sits another label, or a wire crosses there with no junction (a label on the crossing would join the two)."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.wire(tools, sch, TOP, (TOP[0], 36.83))
    if what == "label":
        fx.on_pin(tools, sch, ("OTHER", END))
    else:
        fx.wire(tools, sch, (91.44, END[1]), (111.76, END[1]))
    fx.on_pin(tools, sch, ("SIG", TOP))
    nets = fx.netlist(sch)
    _plan, done = _both(tools, sch, [{"texts": ["SIG"]}])
    assert done["moved"][0]["to"] == [TOP[0], 45.72] and fx.netlist(sch) == nets


def _reasons(tools, sch) -> str:
    out = tools["propose_label_stubs"](str(sch))
    assert out["count"] == 0 and out["ok"] is False and out["blocked"], out
    return str([b["reasons"] for b in out["blocked"]])


def test_a_short_wire_to_another_pin_has_no_room(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {**RES, "ref": "R2", "y": round(BOTTOM[1] + 2.0 + 3.81, 2)})
    fx.wire(tools, sch, BOTTOM, (BOTTOM[0], round(BOTTOM[1] + 2.0, 2)))
    fx.on_pin(tools, sch, ("SIG", BOTTOM))
    assert "pin R2.1 is only 0.73 mm" in _reasons(tools, sch)


def test_a_label_on_a_short_side_wire_is_not_torn_off_it(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.wire(tools, sch, TOP, (TOP[0], 36.83))
    fx.wire(tools, sch, TOP, (102.1, TOP[1]))
    fx.on_pin(tools, sch, ("SIDE", (102.1, TOP[1])))
    assert "does not run along the pin axis" in _reasons(tools, sch)


def test_a_short_wire_that_turns_a_corner_is_not_made_longer(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.wire(tools, sch, TOP, (TOP[0], 46.36), (111.76, 46.36))
    fx.on_pin(tools, sch, ("SIG", TOP))
    assert "ends on another wire" in _reasons(tools, sch)


def test_a_symbol_found_through_its_lib_name(tmp_path, tools):
    """Checklist 4: the placed symbol names a local copy in lib_symbols."""
    from kicad_tools.sexp import SExp

    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    root = write_layer.load(sch)
    entry = root.find_children("lib_symbols")[0].find_children("symbol")[0]
    write_layer.set_string(entry, 0, "R_1")
    for unit in entry.find_children("symbol"):
        write_layer.set_string(unit, 0, "R_1" + unit.get_string(0).removeprefix("R"))
    symbol = root.find_children("symbol")[0]
    symbol.children.insert(0, SExp.list("lib_name", write_layer.string("R_1")))
    write_layer.save(root, sch)
    fx.on_pin(tools, sch, ("SIG", TOP))
    nets = fx.netlist(sch)
    assert "/SIG" in nets
    _both(tools, sch)
    assert fx.labels(sch)["SIG"] == END and fx.netlist(sch) == nets


def test_a_symbol_whose_pins_are_unknown_makes_the_result_partial(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {**RES, "ref": "C1", "lib_id": "Device:C", "x": 127.0})
    fx.on_pin(tools, sch, ("SIG", TOP))
    root = write_layer.load(sch)
    table = root.find_children("lib_symbols")[0]
    table.children[:] = [c for c in table.children if c.is_atom or c.get_string(0) != "Device:C"]
    write_layer.save(root, sch)
    out = tools["propose_label_stubs"](str(sch))
    assert out["status"] == "partial" and out["ok"] is False and out["unread_symbols"] == ["C1"] and "C1" in out["reason"], out


def test_an_unannotated_part_is_blocked_because_the_netlist_cannot_show_it(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, {**RES, "ref": "R?"})
    fx.on_pin(tools, sch, ("SIG", TOP))
    before = sch.read_bytes()
    out = tools["propose_label_stubs"](str(sch))
    assert out["ok"] is False and out["blocked_count"] == 1 and "does not list" in out["blocked"][0]["reasons"][0] and sch.read_bytes() == before


def test_an_unreadable_child_sheet_refuses(tree, tools):
    """Checklist 13."""
    root, child = tree
    child.write_bytes(child.read_bytes()[:200])
    before = root.read_bytes()
    out = tools["propose_label_stubs"](str(root))
    assert out["ok"] is False and out["code"] == "sheet_tree_incomplete" and root.read_bytes() == before, out


# ---- the token and the checks (checklist 5, 6, 7)


def _ready(tmp_path, tools) -> tuple[Path, str]:
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.on_pin(tools, sch, ("SIG", TOP))
    return sch, tools["propose_label_stubs"](str(sch))["revision_token"]


def test_a_changed_sheet_is_drift_and_a_token_works_once(tmp_path, tools):
    sch, token = _ready(tmp_path, tools)
    fx.add(tools, sch, {**RES, "ref": "R2", "x": 152.4})
    before = sch.read_bytes()
    out = tools["confirm_label_stubs"](str(sch), token)
    assert out["ok"] is False and out["code"] == "drift_detected" and sch.read_bytes() == before, out
    token = tools["propose_label_stubs"](str(sch))["revision_token"]
    assert tools["confirm_label_stubs"](str(sch), token)["ok"] is True
    before = sch.read_bytes()
    again = tools["confirm_label_stubs"](str(sch), token)
    assert again["ok"] is False and "no longer holds the proposal" in again["reason"] and sch.read_bytes() == before, again


def test_a_changed_other_sheet_of_the_project_is_drift(tree, tools):
    root, child = tree
    token = tools["propose_label_stubs"](str(child), root_sch=str(root))["revision_token"]
    fx.add(tools, root, {**RES, "ref": "R9", "x": 50.8})
    assert tools["confirm_label_stubs"](str(child), token, str(root))["code"] == "drift_detected"


def test_an_unknown_token_and_a_missing_file_are_refused(tmp_path, tools):
    sch, _token = _ready(tmp_path, tools)
    assert tools["confirm_label_stubs"](str(sch), "nope")["ok"] is False
    assert tools["confirm_label_stubs"](str(tmp_path / "no.kicad_sch"), "nope")["code"] == "file_not_found"


@pytest.mark.parametrize("what", ["no_wire", "wrong_place", "half_way", "still_on_pin"])
def test_the_geometry_check_fires_on_a_wrong_staged_sheet(tmp_path, tools, monkeypatch, what):
    sch, token = _ready(tmp_path, tools)
    before = sch.read_bytes()
    if what == "no_wire":
        monkeypatch.setattr(label_stubs.pin_wiring, "wire_node", lambda a, b, real=label_stubs.pin_wiring.wire_node: real((a[0] + 20, a[1]), (b[0] + 20, b[1])))
    else:
        real = label_stubs._shift
        places = {"wrong_place": (END[0] + 1.27, END[1]), "half_way": (END[0], END[1] + 1.27), "still_on_pin": TOP}
        monkeypatch.setattr(label_stubs, "_shift", lambda label, _to: real(label, places[what]))
    for out in (tools["propose_label_stubs"](str(sch)), tools["confirm_label_stubs"](str(sch), token)):
        assert out["ok"] is False and out["code"] == "write_not_verified" and out["check"] == "stub_reaches_label", out
    assert sch.read_bytes() == before


def test_the_geometry_check_fires_when_the_planned_place_is_itself_too_near_a_pin(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    near = (TOP[0], 45.99)
    fx.wire(tools, sch, TOP, near)
    fx.on_pin(tools, sch, ("SIG", near))
    root = write_layer.load(sch)
    uid = root.find_children("label")[0].find_children("uuid")[0].get_string(0)
    stub = label_stubs.Stub(TOP, label_stubs.Planner(root).pins_at(TOP), near, 1.0, (TOP, near))
    assert "still on a pin" in str(label_stubs.staged_problems(root, [(uid, stub)]))


def test_the_net_comparison_refuses_a_stub_that_changes_a_net(tmp_path, tools, monkeypatch):
    """A second wire of the call joins R1.1 to R2.1: right for the geometry check, seen by the netlist only."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {**RES, "ref": "R2", "x": 127.0})
    fx.on_pin(tools, sch, ("SIG", TOP))
    before = sch.read_bytes()
    monkeypatch.setattr(label_stubs.pin_wiring, "wire_node", lambda a, b, real=label_stubs.pin_wiring.wire_node: real(a, b))
    real = label_stubs.staged_problems

    def also_join(root, moved):
        from boardproof import pin_wiring

        found = real(root, moved)
        node = pin_wiring.wire_node(END, (127.0, 46.99))
        root.find_children("wire")[0].children[:] = node.children  # the stub now runs from its end to the other part
        return found

    monkeypatch.setattr(label_stubs, "staged_problems", also_join)
    monkeypatch.setattr(label_stubs.se, "_staged_check", lambda *a: None)
    out = tools["propose_label_stubs"](str(sch))
    assert out["ok"] is False and out["code"] == "connectivity_changed" and sch.read_bytes() == before, out


def test_the_plan_of_the_confirm_must_be_the_proposed_one(tmp_path, tools, monkeypatch):
    sch, token = _ready(tmp_path, tools)
    before = sch.read_bytes()
    monkeypatch.setattr(label_stubs, "lengths", lambda longest: [1.27])
    out = tools["confirm_label_stubs"](str(sch), token)
    assert out["ok"] is False and out["check"] == "same_plan" and sch.read_bytes() == before, out


def test_a_corrupted_write_is_refused_and_leaves_the_sheet_alone(tmp_path, tools, monkeypatch):
    sch, token = _ready(tmp_path, tools)
    before = sch.read_bytes()
    real = write_layer.load

    def corrupted(path, *args, **kwargs):
        node = real(path, *args, **kwargs)
        if Path(path).parent == sch.parent and Path(path).name != sch.name:  # the temporary sibling of the save
            write_layer.set_number(node.find_children("label")[0].find_children("at")[0], 0, 1.0)
        return node

    monkeypatch.setattr(write_layer, "load", corrupted)
    out = tools["confirm_label_stubs"](str(sch), token)
    assert out["ok"] is False and out["code"] == "write_not_verified" and sch.read_bytes() == before, out


def test_erc_reports_nothing_new_on_the_fixed_sheet(tmp_path, tools):
    sch, token = _ready(tmp_path, tools)

    def census():
        import shutil

        shutil.rmtree(tmp_path / "erc", ignore_errors=True)
        copy_fixture(sch.parent, tmp_path / "erc")
        report = kicad_cli.run_erc(tmp_path / "erc" / sch.name)
        return sorted(v["type"] for s in report["sheets"] for v in s["violations"])

    before = census()
    assert tools["confirm_label_stubs"](str(sch), token)["ok"] is True
    assert census() == before
