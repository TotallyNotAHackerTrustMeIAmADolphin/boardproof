"""add_labels and connect_pins never put a label on a pin by default (issue 523): the stub, its proof and its refusals."""

from __future__ import annotations

import pytest

from boardproof import label_stubs, write_layer
from boardproof.toolsets import schematic as schematic_toolset
from tests import _kicad_faults
from tests import _label_stub_fixture as fx
from tests._label_stub_fixture import BOTTOM, RES, TOP

tools = fx.tools
_need_kicad_cli = fx._need_kicad_cli
R2 = {**RES, "ref": "R2", "x": 127.0}
END = (TOP[0], 44.45)  # 2.54 mm above the pin


def _label(text: str, at: tuple[float, float], kind: str = "label", **extra) -> dict:
    return {"kind": kind, "text": text, "x": at[0], "y": at[1], **extra}


@pytest.mark.parametrize("kind", ["label", "global", "hier"])
def test_a_label_on_a_pin_gets_a_stub_and_names_the_same_net(tmp_path, tools, kind):
    stubbed, plain = fx.new_sheet(tmp_path, "a"), fx.new_sheet(tmp_path, "b")
    for sch, extra in ((stubbed, {}), (plain, {"stub": False})):
        fx.add(tools, sch, RES, R2)
        out = tools["add_labels"](str(sch), [_label("SIG", TOP, kind, **extra), _label("SIG", (127.0, 54.61), kind, **extra)])
        assert out["status"] == "ok" and len(out["stubs"]) == (0 if extra else 2), out
    assert fx.wires(stubbed) == [[END, TOP], [(127.0, 54.61), (127.0, 57.15)]] and fx.wires(plain) == []
    assert fx.labels(stubbed)["SIG"] == (127.0, 57.15) and fx.labels(plain)["SIG"] == (127.0, 54.61)
    named = {k: v for k, v in fx.netlist(stubbed).items() if "SIG" in k}
    assert named == {k: v for k, v in fx.netlist(plain).items() if "SIG" in k} and [set(v) for v in named.values()] == [{("R1", "1"), ("R2", "2")}]
    assert fx.found(tools, stubbed) == [] and len(fx.found(tools, plain)) == 2


def test_the_report_names_pin_places_and_length_and_the_dry_run_writes_nothing(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    before = sch.read_bytes()
    want = [{"spec": 1, "pin": "R1.1", "from": list(TOP), "to": list(END), "length": 2.54, "wire_drawn": True}]
    specs = [_label("FREE", (152.4, 50.8)), _label("SIG", TOP)]
    assert tools["add_labels"](str(sch), specs, dry_run=True)["stubs"] == want and sch.read_bytes() == before
    assert tools["add_labels"](str(sch), specs)["stubs"] == want
    assert fx.labels(sch) == {"FREE": (152.4, 50.8), "SIG": END}


@pytest.mark.parametrize("rotation,mirror,pin,way", [(0, None, (-5.08, 0), (-1, 0)), (90, None, (0, 5.08), (0, 1)), (180, None, (5.08, 0), (1, 0)),
                                                     (270, None, (0, -5.08), (0, -1)), (0, "y", (5.08, 0), (1, 0)), (90, "x", (0, -5.08), (0, -1))])
def test_the_stub_runs_away_from_a_turned_and_mirrored_body(tmp_path, tools, rotation, mirror, pin, way):
    """The base of Device:Q_NPN, by hand arithmetic from the raw library point (-5.08, 0)."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, {"lib_id": "Device:Q_NPN", "x": 101.6, "y": 50.8, "ref": "Q1", "value": "q", "rotation": rotation, **({"mirror": mirror} if mirror else {})})
    base = (round(101.6 + pin[0], 2), round(50.8 + pin[1], 2))
    assert tools["add_labels"](str(sch), [_label("BASE", base)])["status"] == "ok"
    assert fx.labels(sch)["BASE"] == (round(base[0] + 2.54 * way[0], 2), round(base[1] + 2.54 * way[1], 2))
    assert "/BASE" in fx.netlist(sch)


def test_rotation_and_justify_are_kept_and_two_labels_of_one_pin_share_the_stub(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    out = tools["add_labels"](str(sch), [_label("A/B", TOP, rotation=180, justify="right bottom"), _label("G", TOP, "global")])
    assert out["status"] == "ok" and [s["to"] for s in out["stubs"]] == [list(END)] * 2 and len(fx.wires(sch)) == 1, out
    node = next(n for n in write_layer.load(sch).find_children("label"))
    assert node.find_children("at")[0].get_float(2) == 180
    assert [a.value for a in node.find_children("effects")[0].find_children("justify")[0].children] == ["right", "bottom"]


@pytest.mark.parametrize("ends,to,drawn", [
    ((TOP, (TOP[0], 36.83)), END, False),                    # a long wire along the axis: the label slides onto it
    ((TOP, (TOP[0], 45.72)), (TOP[0], 45.72), False),        # 1.27 mm of wire: its end
    ((TOP, (111.76, TOP[1])), (104.14, TOP[1]), False),      # a wire leaving sideways
    ((TOP, (TOP[0], 46.35)), END, True),                     # half a grid pitch: made longer
])
def test_a_pin_that_has_a_wire(tmp_path, tools, ends, to, drawn):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.wire(tools, sch, *ends)
    out = tools["add_labels"](str(sch), [_label("SIG", TOP)])
    assert out["status"] == "ok" and [(s["to"], s["wire_drawn"]) for s in out["stubs"]] == [(list(to), drawn)], out
    assert len(fx.wires(sch)) == 1 + drawn and fx.netlist(sch)["/SIG"] == {("R1", "1"): 1}


def test_two_facing_pins_both_fit_with_the_short_length(tmp_path, tools):
    """Pins 3.81 mm apart: 2.54 mm for the first would leave no room for the second."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {**RES, "ref": "R2", "y": round(BOTTOM[1] + 3.81 + 3.81, 2)})
    out = tools["add_labels"](str(sch), [_label("A", BOTTOM), _label("B", (BOTTOM[0], round(BOTTOM[1] + 3.81, 2)))])
    assert out["status"] == "ok" and [s["length"] for s in out["stubs"]] == [1.27, 1.27], out
    nets = fx.netlist(sch)
    assert set(nets["/A"]) == {("R1", "2")} and set(nets["/B"]) == {("R2", "1")}


def _obstacle(tools, sch, what: str) -> None:
    x, y = TOP[0], 45.72  # 1.27 mm above the pin: in the way of every length
    if what == "wire":
        fx.wire(tools, sch, (91.44, y), (111.76, y))
    elif what == "label":
        fx.on_pin(tools, sch, ("OTHER", (x, y)))
    elif what == "marker":
        assert tools["add_labels"](str(sch), [{"kind": "no_connect", "x": x, "y": y}])["status"] == "ok"
    elif what == "pin":
        fx.add(tools, sch, {**R2, "x": x, "y": round(y - 3.81, 2)})
    elif what == "body":
        fx.add(tools, sch, {"lib_id": "Device:R", "x": x, "y": 46.0, "ref": "R2", "value": "1k", "rotation": 90})


@pytest.mark.parametrize("what,named", [("wire", "wire "), ("label", "'OTHER'"), ("marker", "no_connect"), ("pin", "pin R2.2"), ("body", "body of R2")])
def test_a_blocked_stub_refuses_the_call_names_the_item_and_writes_nothing(tmp_path, tools, what, named):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    _obstacle(tools, sch, what)
    before = sch.read_bytes()
    specs = [_label("FREE", (152.4, 50.8)), _label("SIG", TOP)]
    out = tools["add_labels"](str(sch), specs)
    assert out["ok"] is False and out["code"] == "stub_blocked" and "stub false" in out["reason"], out
    assert [(b["spec"], b["pin"]) for b in out["blocked"]] == [(1, "R1.1")] and any(named in r for r in out["blocked"][0]["reasons"]), out
    assert sch.read_bytes() == before
    specs[1]["stub"] = False  # the way out the refusal names
    assert tools["add_labels"](str(sch), specs)["status"] == "ok" and fx.labels(sch)["SIG"] == TOP


def test_a_point_another_spec_of_the_call_takes_is_not_free(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    out = tools["add_labels"](str(sch), [_label("SIG", TOP), _label("OTHER", (TOP[0], 45.72))])
    assert out["code"] == "stub_blocked" and "specs[1]" in str(out["blocked"]), out


def test_a_wire_that_only_runs_over_the_pin_blocks_the_stub(tmp_path, tools):
    """Without a junction KiCad joins the pin to the wire only through the label, so moving the label would cut it."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.wire(tools, sch, (91.44, TOP[1]), (111.76, TOP[1]))
    out = tools["add_labels"](str(sch), [_label("SIG", TOP)])
    assert out["code"] == "stub_blocked" and "runs over the pin" in out["reason"], out


@pytest.mark.parametrize("spec", [_label("A", TOP, stub="no"), _label("A", TOP, stub=0), {"kind": "power", "text": "power:GND", "x": 101.6, "y": 54.61, "stub": True}])
def test_a_bad_stub_value_is_refused(tmp_path, tools, spec):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    before = sch.read_bytes()
    assert tools["add_labels"](str(sch), [spec])["code"] == "invalid_spec" and sch.read_bytes() == before


def test_power_markers_and_labels_off_a_pin_get_no_stub(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    out = tools["add_labels"](str(sch), [{"kind": "power", "text": "power:GND", "x": BOTTOM[0], "y": BOTTOM[1]},
                                         {"kind": "no_connect", "x": TOP[0], "y": TOP[1]}, _label("SIG", (127.0, 50.8))])
    assert out["status"] == "ok" and out["stubs"] == [] and fx.wires(sch) == [], out


def test_unannotated_parts_are_compared_too(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, {**RES, "ref": "R?"}, {**R2, "ref": "R?"})
    out = tools["add_labels"](str(sch), [_label("A", TOP), _label("A", (127.0, 46.99))])
    assert out["status"] == "ok" and len(out["stubs"]) == 2, out
    assert ("R?", "1") in fx.netlist(sch)["/A"] and not any("Pad1" in n for n in fx.netlist(sch))


def test_an_off_grid_pin_gets_an_exact_straight_stub(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    assert tools["add_symbols"](str(sch), [{**RES, "x": 100.3, "y": 50.1, "snap": False}])["status"] == "ok"
    pin = (100.3, 46.29)
    assert tools["add_labels"](str(sch), [_label("SIG", pin)])["stubs"][0]["to"] == [100.3, 43.75]
    assert "/SIG" in fx.netlist(sch)


def test_a_pin_on_a_half_grid_of_three_decimals_is_met_exactly(tmp_path, tools):
    """A sheet drawn in KiCad on a 0.635 mm grid has pins such as y 46.355; kicad_tools rounds what it writes to 0.01 mm."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    root = write_layer.load(sch)
    write_layer.set_number(root.find_children("symbol")[0].find_children("at")[0], 1, 50.165)
    write_layer.save(root, sch)
    out = tools["add_labels"](str(sch), [_label("SIG", (TOP[0], 46.355))])
    assert out["status"] == "ok" and fx.labels(sch)["SIG"] == (TOP[0], 43.815), out
    assert fx.wires(sch) == [[(TOP[0], 43.815), (TOP[0], 46.355)]] and "/SIG" in fx.netlist(sch)


@pytest.mark.parametrize("folder", ["", "sub/"])
def test_a_sheet_with_children_and_the_child_itself(tmp_path, tools, folder):
    """The control of the proof is a copy of the sheet; KiCad loads it only with its sub-sheets beside it."""
    root = fx.new_sheet(tmp_path)
    child = root.parent / folder / "child.kicad_sch"
    child.parent.mkdir(exist_ok=True)
    assert tools["create_sheets"](str(root), [{"file": f"{folder}child.kicad_sch"}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(root), [{"file": f"{folder}child.kicad_sch", "name": "Child", "x": 152.4, "y": 50.8, "width": 25.4, "height": 25.4,
                                                   "pins": [{"name": "IO", "direction": "input"}]}])["status"] == "ok"
    fx.add(tools, root, RES)
    fx.add(tools, child, R2)
    for sheet, at in ((root, TOP), (child, (127.0, 46.99))):
        out = tools["add_labels"](str(sheet), [_label("A/B", at, "global")])
        assert out["status"] == "ok" and len(out["stubs"]) == 1, out
    assert {("R1", "1"), ("R2", "1")} in [set(v) for v in fx.netlist(root).values()] and fx.found(tools, root) == []


def test_a_control_that_cannot_be_built_is_not_verified(tmp_path, tools, monkeypatch):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    before = sch.read_bytes()

    def fails(*_args):
        raise write_layer.WriteLayerError("sub_sheet_missing", "no such sheet")

    monkeypatch.setattr(label_stubs.sheet_authoring, "_save", fails)
    out = tools["add_labels"](str(sch), [_label("SIG", TOP)])
    assert out["status"] != "ok" and "control" in out["reason"] and "stub false" in out["reason"] and sch.read_bytes() == before, out


# ---- the proof: each check goes red when the staged sheet is not what the plan says


def _broken(monkeypatch, change) -> None:
    """Change the staged sheet after it is written and before it is checked."""
    real = schematic_toolset._verify_schematic_write

    def corrupted(path, written, *args, **kwargs):
        root = write_layer.load(written)
        change(root)
        _kicad_faults.write_unchecked(root, written)
        return real(path, written, *args, **kwargs)

    monkeypatch.setattr(schematic_toolset, "_verify_schematic_write", corrupted)


def _drop_wire(root) -> None:
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "wire"]


def _move_label(root) -> None:
    write_layer.set_number(root.find_children("label")[0].find_children("at")[0], 0, 105.41)


def _short_wire(root) -> None:
    write_layer.set_number(root.find_children("wire")[0].find_children("pts")[0].find_children("xy")[0], 1, 46.355)


def _double_wire(root) -> None:
    """A second wire over the stub: the nets stay, only the count of new wires tells."""
    from boardproof import pin_wiring

    root.children.append(pin_wiring.wire_node(TOP, END))


@pytest.mark.parametrize("change", [_drop_wire, _move_label, _short_wire, _double_wire])
def test_a_corrupted_stub_is_not_verified_and_leaves_the_sheet_alone(tmp_path, tools, monkeypatch, change):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    before = sch.read_bytes()
    _broken(monkeypatch, change)
    out = tools["add_labels"](str(sch), [_label("SIG", TOP)])
    assert out["status"] != "ok" and "write_not_verified" in out["reason"] and "stubs_keep_the_nets" in out["reason"], out
    assert sch.read_bytes() == before


def test_the_drawing_is_read_again_and_a_problem_there_refuses(tmp_path, tools, monkeypatch):
    """The same check as the bulk fix (its cases are in test_label_stubs_fix.py), run on the staged file of add_labels."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    before = sch.read_bytes()
    seen = []
    monkeypatch.setattr(label_stubs, "staged_problems", lambda root, moved: seen.append(moved) or ["a problem in the drawing"])
    out = tools["add_labels"](str(sch), [_label("SIG", TOP)])
    assert out["status"] != "ok" and "a problem in the drawing" in out["reason"] and sch.read_bytes() == before, out
    assert [stub.to for _uid, stub in seen[0]] == [END]


def test_a_net_that_differs_from_the_control_is_not_verified(tmp_path, tools, monkeypatch):
    """The geometry is right, but the stub joins a second net: only the comparison with the labels on the pins can tell."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, R2)
    before = sch.read_bytes()

    def join(root) -> None:
        from boardproof import pin_wiring

        root.children.append(pin_wiring.wire_node(END, (127.0, 46.99)))

    _broken(monkeypatch, join)
    real = label_stubs.se._remove  # the control must lose the stray wire too, as it would lose a stub that joins two nets
    monkeypatch.setattr(label_stubs.se, "_remove", lambda root, nodes: real(root, root.find_children("wire")))
    out = tools["add_labels"](str(sch), [_label("SIG", TOP)])
    assert out["status"] != "ok" and "with the labels on the pins" in out["reason"], out
    assert sch.read_bytes() == before


def test_a_pin_the_netlist_does_not_list_is_not_proven(tmp_path, tools, monkeypatch):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    real = schematic_toolset._netlist_census

    def without_r1(*args, **kwargs):
        census = real(*args, **kwargs)
        census["exact_nets"] = {n: {k: c for k, c in nodes.items() if k[0] != "R1"} for n, nodes in census["exact_nets"].items()}
        return census

    monkeypatch.setattr(schematic_toolset, "_netlist_census", without_r1)
    before = sch.read_bytes()
    out = tools["add_labels"](str(sch), [_label("SIG", TOP)])
    assert out["status"] != "ok" and "does not list R1.1" in out["reason"] and sch.read_bytes() == before, out


# ---- connect_pins


def _pair(tools, sch, gap: float) -> None:
    """R1.2 above R2.1 on one vertical line, ``gap`` mm apart."""
    fx.add(tools, sch, RES, {**RES, "ref": "R2", "y": round(BOTTOM[1] + gap + 3.81, 2)})


@pytest.mark.parametrize("gap", [2.54, 3.81, 10.16])
def test_the_net_label_of_connect_pins_keeps_a_grid_pitch_to_both_pins(tmp_path, tools, gap):
    sch = fx.new_sheet(tmp_path)
    _pair(tools, sch, gap)
    out = tools["connect_pins"](str(sch), [{"from": "R1.2", "to": "R2.1", "net_label": "MID"}])
    assert out["ok"] is True, out
    y = fx.labels(sch)["MID"][1]
    assert y - BOTTOM[1] >= 1.269 and BOTTOM[1] + gap - y >= 1.269
    assert fx.found(tools, sch) == [] and set(fx.netlist(sch)["/MID"]) == {("R1", "2"), ("R2", "1")}


def test_connect_pins_moves_the_label_off_a_short_leg(tmp_path, tools):
    """An L of two 1.27 mm legs: the middle of a leg is 0.635 mm from a pin, the corner has 1.27 mm to both."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {**RES, "ref": "R2", "x": round(TOP[0] + 1.27 + 3.81, 2), "y": 45.72, "rotation": 90})
    out = tools["connect_pins"](str(sch), [{"from": "R1.1", "to": "R2.1", "via": [[TOP[0], 45.72]], "net_label": "MID"}])
    assert out["ok"] is True, out
    assert fx.labels(sch)["MID"] == (TOP[0], 45.72) and fx.found(tools, sch) == []


def test_connect_pins_refuses_a_label_with_no_room_unless_stub_is_false(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    _pair(tools, sch, 1.27)
    before = sch.read_bytes()
    item = {"from": "R1.2", "to": "R2.1", "net_label": "MID"}
    out = tools["connect_pins"](str(sch), [item])
    assert out["ok"] is False and out["code"] == "stub_blocked" and sch.read_bytes() == before, out
    assert tools["connect_pins"](str(sch), [{**item, "stub": False}])["ok"] is True
    assert len(fx.found(tools, sch)) == 1


@pytest.mark.parametrize("extra", [{"net_label": "M", "stub": "no"}, {"stub": True}])
def test_connect_pins_refuses_a_bad_stub_value(tmp_path, tools, extra):
    sch = fx.new_sheet(tmp_path)
    _pair(tools, sch, 5.08)
    assert tools["connect_pins"](str(sch), [{"from": "R1.2", "to": "R2.1", **extra}])["code"] == "invalid_spec"
