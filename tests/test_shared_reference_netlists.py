"""Netlist guards where parts share a reference (GitHub issue 567), with real kicad-cli.

kicad-cli's netlist is keyed by (reference, pin): with two parts named R1, or two unannotated R?, a pin that moved to
another net can be invisible in it. Every tool that guards or reports a net change is run here on one small project in three
forms: the two parallel resistors have references of their own, share R1, or are both R?. The first form shows what the edit
does; the other two must say the same.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_editing, sheet_tree, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._fixture_copy import copy_fixture

FORMS = {"own": ("R1", "R9"), "shared": ("R1", "R1"), "unannotated": ("R?", "R?")}


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture(scope="session")
def tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _done(result: dict) -> dict:
    assert result["status"] == "ok", result
    return result


def _rename(sheet: Path, uid: str, new: str) -> None:
    root = write_layer.load(sheet)
    node = next(s for s in root.find_children("symbol") if sheet_editing._uuid(s) == uid)
    write_layer.set_string(sheet_editing._property(node, "Reference"), 1, new)
    for entry in node.find_children("instances")[0].find_children("project")[0].find_children("path"):
        write_layer.set_string(entry.find_children("reference")[0], 0, new)
    write_layer.save(root, sheet)


@pytest.fixture(scope="session")
def bases(tmp_path_factory, tools) -> dict:
    """The project in its three forms. A at x 50.8 and B at 76.2 lie between the global nets zV (pin 1, top) and zG (pin 2),
    R5 at 127 between AAA and zG, each pin on its own wire with its own label. A free wire of AAA ends at (63.5, 46.99).
    The names matter: compare_nets keeps the last net of a (reference, pin), and zV sorts after AAA and unconnected-(..)."""
    home = tmp_path_factory.mktemp("base")
    sch = Path(project_toolset._project_create(str(home / "own"), "p")["schematic_path"])
    placed = _done(tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": x, "y": 50.8, "ref": ref, "value": "1k"}
                                                   for x, ref in ((50.8, "R1"), (76.2, "R9"), (127.0, "R5"))]))
    wires, labels = [{"p1": [63.5, 46.99], "p2": [63.5, 40.64], "route": "direct"}], [(63.5, 40.64, "AAA")]
    for x, top in ((50.8, "zV"), (76.2, "zV"), (127.0, "AAA")):
        wires += [{"p1": [x, 46.99], "p2": [x, 40.64], "route": "direct"}, {"p1": [x, 54.61], "p2": [x, 60.96], "route": "direct"}]
        labels += [(x, 40.64, top), (x, 60.96, "zG")]
    _done(tools["add_wires"](str(sch), wires))
    _done(tools["add_labels"](str(sch), [{"kind": "global", "x": x, "y": y, "text": t, "stub": False} for x, y, t in labels]))
    ids = [row["uuid"] for row in placed["symbols"]]
    out = {"own": sch.parent, "ids": ids}
    for form in ("shared", "unannotated"):
        out[form] = copy_fixture(sch.parent, home / form)
        for uid, ref in zip(ids, FORMS[form], strict=False):
            _rename(out[form] / sch.name, uid, ref)
    return out


class Case:
    """One copy of a form; ``a``, ``b`` and ``r5`` are the uuids of the resistors."""

    def __init__(self, tools: dict, sheet: Path, form: str, ids: list[str]) -> None:
        self.tools, self.sheet, self.form = tools, sheet, form
        self.a, self.b, self.r5 = ids

    def __call__(self, tool: str, *args, sheet: Path | None = None, **kwargs) -> dict:
        result = self.tools[tool](str(sheet or self.sheet), *args, **kwargs)
        assert "BPU" not in json.dumps(result), result  # a reference of a renamed copy never reaches the caller
        return result

    def allowed(self, tool: str, *args) -> None:
        result = self(tool, *args, allow_connectivity_change=True)
        assert result["ok"] is True and result["written"] is True, result

    def nodes(self, tag: str) -> list:
        return write_layer.load(self.sheet).find_children(tag)

    def label(self, x: float, y: float = 40.64) -> str:
        return next(sheet_editing._uuid(n) for n in self.nodes("global_label") if sheet_editing._same(sheet_editing._at(n)[:2], (x, y)))

    def wire(self, x: float, y: float = 46.99) -> str:
        return next(sheet_editing._uuid(n) for n in self.nodes("wire") if any(sheet_editing._same(e, (x, y)) for e in sheet_editing._wire_ends(n)))

    def bytes(self) -> dict:
        return {str(p): p.read_bytes() for p in sorted(self.sheet.parent.rglob("*.kicad_sch"))}

    def edit(self, change, sheet: Path | None = None) -> None:
        root = write_layer.load(sheet or self.sheet)
        change(root, {sheet_editing._uuid(s): s for s in root.find_children("symbol")})
        write_layer.save(root, sheet or self.sheet)


@pytest.fixture(params=list(FORMS))
def case(request, tmp_path, bases, tools) -> Case:
    return Case(tools, copy_fixture(bases[request.param], tmp_path / "p") / "p.kicad_sch", request.param, bases["ids"])


@pytest.fixture
def shared(tmp_path, bases, tools) -> Case:
    return Case(tools, copy_fixture(bases["shared"], tmp_path / "p") / "p.kicad_sch", "shared", bases["ids"])


def _types(result: dict) -> list[str]:
    return sorted({c["type"] for c in result["connectivity"]["changes"]["items"]})


ONE_PIN_LEAVES = ["orphaned", "split"]


def _refused(case: Case, types: list[str], tool: str, *args, **kwargs) -> dict:
    before = case.bytes()
    result = case(tool, *args, **kwargs)
    assert result["ok"] is False and result["code"] == "connectivity_changed", result
    assert _types(result) == types and case.bytes() == before, result
    return result


# --------------------------------------------------------------------------- the pipeline of sheet_editing.run


@pytest.mark.parametrize("tool, args, types", [
    ("delete_wires", lambda c: ([{"uuids": [c.wire(50.8)]}],), ONE_PIN_LEAVES),
    ("delete_labels", lambda c: ([{"uuids": [c.label(50.8)]}],), ONE_PIN_LEAVES),
    ("move_labels", lambda c: ([{"uuids": [c.label(50.8)], "offset": [-12.7, 0]}],), ONE_PIN_LEAVES),
    ("move_symbols", lambda c: ([{"uuids": [c.a], "offset": [12.7, 0]}],), ["merged", *ONE_PIN_LEAVES]),
    ("align_items", lambda c: ([{"kind": "symbol", "uuids": [c.r5, c.a], "edge": "hcenter", "reference": 101.6}],), ["merged", "orphaned", "renamed", "split"]),
    ("rotate_items", lambda c: ([{"uuids": [c.a], "by": 90}],), ONE_PIN_LEAVES),
    ("mirror_items", lambda c: ([{"uuids": [c.a], "axis": "x"}],), ["merged", "split"]),
])
def test_one_of_two_namesakes_leaving_its_net_is_refused(case, tool, args, types):
    kwargs = {} if tool.startswith("delete") else {"move_wires": False}
    _refused(case, types, tool, *args(case), **kwargs)


def test_a_deleted_power_symbol_takes_one_namesake_off_the_net(case):
    case.allowed("delete_labels", [{"uuids": [case.label(50.8)]}])
    power = _done(case("add_symbols", [{"lib_id": "power:VCC", "x": 50.8, "y": 40.64, "ref": "#PWR02", "value": "zV"}]))
    _refused(case, ONE_PIN_LEAVES, "delete_symbols", [{"uuids": [power["symbols"][0]["uuid"]]}])


def test_the_pins_of_a_deleted_namesake_are_not_counted(case):
    result = case("delete_symbols", [{"uuids": [case.a]}], allow_connectivity_change=True)
    assert result["ok"] is True, result
    assert _types(result) == ["orphaned"] and [c["pins"] for c in result["connectivity"]["changes"]["items"]] == [[f"{FORMS[case.form][1]}.1"]], result


def test_a_deleted_junction_takes_one_namesake_off_the_net(case):
    _done(case("add_wires", [{"p1": [45.72, 38.1], "p2": [55.88, 38.1], "route": "direct"}]))
    _done(case("add_labels", [{"kind": "global", "x": 45.72, "y": 38.1, "text": "zV", "stub": False}]))
    case.allowed("delete_labels", [{"uuids": [case.label(50.8)]}])
    _done(case("add_wires", [{"p1": [50.8, 40.64], "p2": [50.8, 38.1], "route": "direct"}]))
    _done(case("add_junctions", [[50.8, 38.1]]))
    _refused(case, ONE_PIN_LEAVES, "delete_junctions", [{"points": [[50.8, 38.1]]}])


def test_a_snap_that_tears_one_namesake_off_is_refused(case):
    moved = case("move_symbols", [{"uuids": [case.a], "offset": [0.3, 0]}], snap=False)
    assert moved["ok"] is True, moved  # the wires follow
    _refused(case, ONE_PIN_LEAVES, "snap_to_grid", ["symbol"])


def test_one_namesake_off_the_board_is_refused(case):
    _refused(case, ["orphaned", "pin_lost"], "set_symbol_flags", [{"uuid": case.a, "on_board": False}])


def test_a_flag_that_changes_no_net_is_written(case):
    result = case("set_symbol_flags", [{"uuid": case.a, "dnp": True}])
    assert result["ok"] is True and result["written"] is True and result["connectivity"]["changed"] is False, result


def test_the_net_changes_of_a_label_text_are_listed(case):
    result = case("set_text", [{"uuid": case.label(50.8), "text": "AAA"}], allow_connectivity_change=True)
    assert result["ok"] is True and _types(result) == ["label_renamed", "merged", "orphaned", "split"], result


def test_the_net_changes_of_a_replaced_namesake_are_listed(case):
    result = _refused(case, ["orphaned", "pin_moved", "split"], "replace_symbols", [{"uuid": case.a, "lib_id": "Device:R_Small"}])
    assert result["connectivity"]["changes"]["items"][0]["type"] == "pin_moved"


def test_the_net_changes_of_a_refreshed_library_symbol_are_listed(case):
    """The sheet's copy of Device:R has pin 1 one grid step too high, off the wire ends; the refresh moves it back."""
    def raise_pin_1(root, _symbols) -> None:
        entry = next(e for e in root.find_children("lib_symbols")[0].find_children("symbol") if e.get_string(0) == "Device:R")
        pin = next(p for unit in entry.find_children("symbol") for p in unit.find_children("pin") if p.find_children("number")[0].get_string(0) == "1")
        write_layer.set_number(pin.find_children("at")[0], 1, 5.08)

    case.edit(raise_pin_1)
    result = case("refresh_lib_symbols", ["Device:R"], allow_connectivity_change=True)
    # the pins were open and come onto the wire ends: both parallel resistors join zV, R5 joins AAA
    assert result["ok"] is True and _types(result) == ["merged", "renamed"], result


def test_connect_pins_does_not_take_one_namesake_for_the_other(case):
    """The pin 1 of A is cut free while that of B stays on zV with R6: A.1 to R6.1 is not "already on one net"."""
    if case.form == "unannotated":
        refused = case("connect_pins", [{"from": {"uuid": case.a, "pin": "1"}, "to": "R5.1"}])
        assert refused["code"] == "unannotated_symbol", refused
        return
    _done(case("add_symbols", [{"lib_id": "Device:R", "x": 101.6, "y": 25.4, "ref": "R6", "value": "1k"}]))
    _done(case("add_labels", [{"kind": "global", "x": 101.6, "y": 21.59, "text": "zV", "stub": False}]))
    case.allowed("delete_labels", [{"uuids": [case.label(50.8)]}])
    result = case("connect_pins", [{"from": {"uuid": case.a, "pin": "1"}, "to": "R6.1"}])
    assert result["ok"] is True and result["written"] is True and result["count"] == 1 and result["already_connected"] == [], result
    assert result["nets"]["changed"] is True and result["connectivity"]["changed"] is False, result
    again = case("connect_pins", [{"from": {"uuid": case.a, "pin": "1"}, "to": "R6.1"}])
    assert again["written"] is False and [e["net"] for e in again["already_connected"]] == ["zV"], again


def test_two_namesakes_can_be_connected_by_uuid(shared):
    shared.allowed("delete_wires", [{"uuids": [shared.wire(50.8), shared.wire(76.2)]}])
    result = shared("connect_pins", [{"from": {"uuid": shared.a, "pin": "1"}, "to": {"uuid": shared.b, "pin": "1"}}])
    assert result["ok"] is True and result["count"] == 1 and len(result["nets"]["merged"]) == 1, result


def test_connect_pins_reports_a_merge_nobody_asked_for(shared):
    """A.1 (zV, with B.1) to R5.1 (AAA) joins two named nets."""
    result = shared("connect_pins", [{"from": {"uuid": shared.a, "pin": "1"}, "to": "R5.1", "via": [[50.8, 33.02], [127.0, 33.02]]}])
    assert result["ok"] is False, result


# --------------------------------------------------------------------------- the builder tools: the reported net change


@pytest.mark.parametrize("tool, spec", [
    ("add_wires", {"p1": [50.8, 46.99], "p2": [63.5, 46.99], "route": "direct"}),
    ("add_labels", {"kind": "global", "x": 50.8, "y": 43.18, "text": "zz", "stub": False}),
    ("add_symbols", {"lib_id": "power:VCC", "x": 50.8, "y": 40.64, "ref": "#PWR01", "value": "zz"}),
])
def test_the_builder_tools_report_an_open_pin_that_joins_a_net(case, tool, spec):
    """The free wire and B are on zz, the pin 1 of A is open; the edit puts it on zz."""
    case.allowed("set_text", [{"uuid": case.label(63.5), "text": "zz"}, {"uuid": case.label(76.2), "text": "zz"}])
    case.allowed("delete_labels", [{"uuids": [case.label(50.8)]}])
    result = _done(case(tool, [spec], dry_run=True))
    assert result["nets"]["changed"] is True and len(result["nets"]["merged"]) == 1, result
    assert result["nets"]["merged"][0]["now"] == "zz" and result["nets"]["split"] == [], result


def test_the_first_unannotated_part_of_a_sheet_is_in_the_reported_nets(tmp_path, bases, tools):
    """Only the edited sheet holds a R?, on the free wire end of AAA."""
    own = Case(tools, copy_fixture(bases["own"], tmp_path / "p") / "p.kicad_sch", "own", bases["ids"])
    result = _done(own("add_symbols", [{"lib_id": "Device:R", "x": 63.5, "y": 50.8, "ref": "R?", "value": "1k"}], dry_run=True))
    assert [(n["net"], n["added_pins"]) for n in result["nets"]["extended"]] == [("AAA", ["R?.1"])], result


def test_replicate_group_compares_the_told_apart_pins(shared, monkeypatch):
    """Its own check reads the project's netlists, so a pin of a namesake that moves is seen only here."""
    args = ({"x1": 120.65, "y1": 38.1, "x2": 133.35, "y2": 63.5}, 1, {"dx": 0, "dy": 50.8})
    copied = shared("replicate_group", *args, dry_run=True)
    assert copied["ok"] is True and copied["connectivity"]["changed"] is False, copied
    real = sheet_editing.tell_apart

    def torn(tree, sides):
        told = real(tree, sides)
        pin = min(told.nets[1]["zV"])
        told.nets[1]["zV"], told.nets[1]["torn"] = told.nets[1]["zV"] - {pin}, frozenset({pin})
        return told

    monkeypatch.setattr(sheet_editing, "tell_apart", torn)
    _refused(shared, ONE_PIN_LEAVES, "replicate_group", *args)


@pytest.mark.parametrize("numbers", [("14", "14"), ("[14,40]", "[14,40]")])
def test_a_split_of_a_pin_drawn_twice_is_named_by_its_number(shared, monkeypatch, numbers):
    """The two pins of every resistor get one number (the second form is KiCad's stacked pin); the mark of the copy stays inside."""
    def number(root, _symbols) -> None:
        entry = next(e for e in root.find_children("lib_symbols")[0].find_children("symbol") if e.get_string(0) == "Device:R")
        pins = [p for block in entry.find_children("symbol") for p in block.find_children("pin")]
        for pin, new in zip(pins, numbers, strict=True):
            write_layer.set_string(pin.find_children("number")[0], 0, new)

    shared.edit(number)
    kept = shared("set_symbol_flags", [{"uuid": shared.r5, "dnp": True}], dry_run=True)
    assert kept["ok"] is True and kept["connectivity"]["changed"] is False, kept
    real = sheet_editing.tell_apart

    def torn(tree, sides):
        told = real(tree, sides)
        for name, nodes in list(told.nets[1].items()):
            if marked := [n for n in nodes if sheet_editing._PIN_MARK in n[1]]:
                told.nets[1][name], told.nets[1]["torn"] = nodes - {marked[0]}, frozenset({marked[0]})
                break
        return told

    monkeypatch.setattr(sheet_editing, "tell_apart", torn)
    result = shared("add_wires", [{"p1": [152.4, 50.8], "p2": [165.1, 50.8], "route": "direct"}])
    assert result["ok"] is False and result["error"] == "write_not_verified" and ".14" in result["mismatches"]["items"][0]["expected"], result


def test_a_builder_tool_works_on_a_sheet_whose_namesakes_sit_on_different_nets(shared):
    """The two nets of R1.1 are no split: the sheet used to be refused with write_not_verified."""
    shared.allowed("set_text", [{"uuid": shared.label(76.2), "text": "AAA"}])
    result = _done(shared("add_wires", [{"p1": [152.4, 50.8], "p2": [165.1, 50.8], "route": "direct"}]))
    assert result["written"] is True and result["nets"]["changed"] is False, result


def test_a_split_between_told_apart_pins_refuses_the_builder_write(shared, monkeypatch):
    real = sheet_editing.tell_apart

    def torn(tree, sides):
        told = real(tree, sides)
        after = told.nets[1]
        pin = min(after["zV"])
        after["zV"], after["torn"] = after["zV"] - {pin}, frozenset({pin})
        return told

    monkeypatch.setattr(sheet_editing, "tell_apart", torn)
    before = shared.bytes()
    result = shared("add_wires", [{"p1": [152.4, 50.8], "p2": [165.1, 50.8], "route": "direct"}])
    assert result["ok"] is False and result["error"] == "write_not_verified" and shared.bytes() == before, result
    assert [m["expected"] for m in result["mismatches"]["items"]] == ["one net holding R1.1"], result


# --------------------------------------------------------------------------- one part with a pin number on two nets


@pytest.mark.parametrize("lib_id, units", [("4xxx_IEEE:4081", (1, 2)), ("Video:TDA1950", (1,))])
def test_a_part_that_draws_a_pin_number_twice_can_be_placed_and_wired(tmp_path, tools, lib_id, units):
    """4081 draws 7 and 14 with every unit, TDA1950 has two pins 14: kicad-cli lists the number on two nets."""
    sch = Path(project_toolset._project_create(str(tmp_path / "p"), "p")["schematic_path"])
    case = Case(tools, sch, "own", ["", "", ""])
    _done(case("add_symbols", [{"lib_id": lib_id, "x": 76.2 * i, "y": 101.6, "ref": "U1", "value": "x", "unit": i} for i in units]
               + [{"lib_id": "Device:R", "x": x, "y": 25.4, "ref": ref, "value": "1k"} for x, ref in ((50.8, "R1"), (76.2, "R2"))]))
    wired = _done(case("add_wires", [{"p1": [50.8, 21.59], "p2": [76.2, 21.59], "route": "direct"}]))
    assert len(wired["nets"]["merged"]) == 1 and wired["nets"]["split"] == [], wired
    joined = case("connect_pins", [{"from": "R1.2", "to": "R2.2"}])
    assert joined["ok"] is True and joined["count"] == 1, joined
    kept = case("set_properties", [{"reference": "R1", "set": {"LCSC": "C1"}}])
    assert kept["ok"] is True and kept["connectivity"]["changed"] is False, kept
    # a wire end on one of the two pins 14 is seen, and named by its number
    pins = [p for s in case.nodes("symbol") if sheet_editing._ref(s) == "U1" for p in sheet_editing.pin_positions(write_layer.load(sch), s, with_hidden=True) if p["number"] == "14"]
    assert len(pins) == 2
    _done(case("add_labels", [{"kind": "global", "x": p["x"], "y": p["y"], "text": t, "stub": False} for p, t in zip(pins, ("VA", "VB"), strict=True)]))
    result = case("set_text", [{"uuid": case.label(pins[1]["x"], pins[1]["y"]), "text": "VA"}], allow_connectivity_change=True)
    assert result["ok"] is True and "merged" in _types(result) and "U1.14" in json.dumps(result), result


# --------------------------------------------------------------------------- connect_pins and the instance data


def test_connect_pins_reads_the_instance_reference(tmp_path, bases, tools):
    """A is R1 in its instance data and says R5 in its Reference property; the real R5 is on AAA."""
    own = Case(tools, copy_fixture(bases["own"], tmp_path / "p") / "p.kicad_sch", "own", bases["ids"])
    _done(own("add_symbols", [{"lib_id": "Device:R", "x": 101.6, "y": 25.4, "ref": "R6", "value": "1k"}]))
    _done(own("add_labels", [{"kind": "global", "x": 101.6, "y": 21.59, "text": "AAA", "stub": False}]))
    own.allowed("delete_labels", [{"uuids": [own.label(50.8)]}])
    own.edit(lambda _root, symbols: write_layer.set_string(sheet_editing._property(symbols[own.a], "Reference"), 1, "R5"))
    result = own("connect_pins", [{"from": {"uuid": own.a, "pin": "1"}, "to": "R6.1"}])
    assert result["already_connected"] == [] and result.get("written") is True, result


@pytest.mark.parametrize("second, use", [("R40", "00000000-0000-4000-8000-000000000000"), ("R40", "ffffffff-ffff-4fff-bfff-ffffffffffff"),
                                         ("R20", "00000000-0000-4000-8000-000000000000"), ("R20", "ffffffff-ffff-4fff-bfff-ffffffffffff")])
def test_connect_pins_looks_at_every_use_of_the_sheet(tmp_path, bases, tools, with_child, second, use):
    """R20.1 and R21.1 of the child are on S and T. The root joins the two only at the first use, which sorts last and first."""
    own = Case(tools, copy_fixture(bases["own"], tmp_path / "p") / "p.kicad_sch", "own", bases["ids"])
    _with_child(own, with_child)
    child = own.sheet.parent / "child.kicad_sch"
    _done(own("add_symbols", [{"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R21", "value": "1k"}], sheet=child))
    pin = own("add_sheet_pins", [{"sheet": "Child", "pins": [{"name": "T", "direction": "input", "side": "right"}]}])
    assert pin["ok"] is True, pin
    label = next(n for n in write_layer.load(child).find_children("hierarchical_label") if n.get_string(0) == "T")
    own.edit(lambda root, _s: sheet_editing._set_at(next(n for n in root.find_children("hierarchical_label") if sheet_editing._uuid(n) == sheet_editing._uuid(label)), 76.2, 46.99), child)
    _second_use(own, use)

    def second_entries(_root, symbols) -> None:
        for node in symbols.values():
            project = node.find_children("instances")[0].find_children("project")[0]
            spare = next(s for s in write_layer.load(child).find_children("symbol") if sheet_editing._uuid(s) == sheet_editing._uuid(node))
            entry = spare.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
            write_layer.set_string(entry, 0, entry.get_string(0).rsplit("/", 1)[0] + "/" + use)
            ref = entry.find_children("reference")[0]
            write_layer.set_string(ref, 0, {"R20": second, "R21": "R41" if second == "R40" else "R21"}.get(ref.get_string(0), "#PWR09"))
            project.children.append(entry)

    own.edit(second_entries, child)
    for x, y in (sheet_editing._at(p)[:2] for p in own.nodes("sheet")[0].find_children("pin")):
        _done(own("add_labels", [{"kind": "global", "x": x, "y": y, "text": "J", "stub": False}]))
    result = own("connect_pins", [{"from": "R20.1", "to": "R21.1"}], sheet=child, root_sch=str(own.sheet))
    assert result["ok"] is False and result["code"] == "connectivity_changed" and _types(result) == ["named_nets_joined"], result


def test_connect_pins_in_one_of_two_copies_of_a_sheet_file(tmp_path, tools):
    """The copy holds the same uuids and references; only the pins of the edited file are asked for."""
    sch = Path(project_toolset._project_create(str(tmp_path / "p"), "p")["schematic_path"])
    case = Case(tools, sch, "shared", ["", "", ""])
    a, b = sch.parent / "a.kicad_sch", sch.parent / "b.kicad_sch"
    _done(case("create_sheets", [{"file": "a.kicad_sch"}]))
    _done(case("add_symbols", [{"lib_id": "Device:R", "x": x, "y": 50.8, "ref": ref, "value": "1k"} for x, ref in ((50.8, "R1"), (76.2, "R2"))], sheet=a))
    _done(case("add_sheet_symbols", [{"file": "a.kicad_sch", "name": "Child", "x": 177.8, "y": 50.8, "pins": [{"name": "P", "direction": "input"}]}]))
    copy = write_layer.load(a)
    for node in copy.find_children("symbol"):
        entry = node.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
        write_layer.set_string(entry, 0, entry.get_string(0).rsplit("/", 1)[0] + "/11111111-1111-4111-8111-111111111111")
    write_layer.save(copy, b)
    _second_use(case)
    case.edit(lambda root, _s: write_layer.set_string(
        next(p for p in root.find_children("sheet")[1].find_children("property") if p.get_string(0) == "Sheetfile"), 1, "b.kicad_sch"))
    result = case("connect_pins", [{"from": "R1.1", "to": "R2.1"}], sheet=a, root_sch=str(sch))
    assert result["ok"] is True and result["written"] is True and len(result["nets"]["merged"]) == 1, result


def test_a_connection_that_cannot_be_checked_is_refused_also_when_a_change_is_allowed(shared):
    """Only the edited sheet is unverifiable, through the new label; the self-check of the pair needs its nets."""
    spec = [{"from": "R5.1", "to": {"uuid": shared.a, "pin": "1"}, "via": [[127.0, 33.02], [50.8, 33.02]], "net_label": "${FOO}"}]
    shared.allowed("delete_wires", [{"uuids": [shared.wire(50.8), shared.wire(127.0)]}])
    shared.allowed("delete_labels", [{"uuids": [shared.label(50.8), shared.label(127.0)]}])
    before = shared.bytes()
    for allow in (False, True):
        refused = shared("connect_pins", spec, allow_connectivity_change=allow)
        assert refused["ok"] is False and refused["code"] == "connectivity_unverifiable" and shared.bytes() == before, refused


# --------------------------------------------------------------------------- sheet pins and the title block


@pytest.fixture(scope="session")
def with_child(tmp_path_factory, bases, tools) -> tuple[Path, str]:
    """The project with own references and a child sheet with one more resistor: pin 1 on the sheet pin S, pin 2 on zG."""
    sch = copy_fixture(bases["own"], tmp_path_factory.mktemp("child") / "p") / "p.kicad_sch"
    _done(tools["create_sheets"](str(sch), [{"file": "child.kicad_sch"}]))
    child = str(sch.parent / "child.kicad_sch")
    placed = _done(tools["add_symbols"](child, [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R20", "value": "1k"},
                                                {"lib_id": "power:VCC", "x": 50.8, "y": 54.61, "ref": "#PWR05", "value": "zG"}]))
    _done(tools["add_labels"](child, [{"kind": "hier", "x": 50.8, "y": 46.99, "text": "S", "shape": "input", "stub": False}]))
    _done(tools["add_sheet_symbols"](str(sch), [{"file": "child.kicad_sch", "name": "Child", "x": 177.8, "y": 50.8, "pins": [{"name": "S", "direction": "input"}]}]))
    return sch.parent, placed["symbols"][0]["uuid"]


def _with_child(case: Case, with_child: tuple[Path, str]) -> None:
    """Put the child sheet into the case; its resistor carries B's reference."""
    home, uid = with_child
    copy_fixture(home, case.sheet.parent, dirs_exist_ok=True)
    if case.form != "own":
        _rename(case.sheet, case.a, FORMS[case.form][0])
        _rename(case.sheet, case.b, FORMS[case.form][1])
        _rename(case.sheet.parent / "child.kicad_sch", uid, FORMS[case.form][1])


def _sheet_pin(case: Case) -> tuple[float, float]:
    return sheet_editing._at(case.nodes("sheet")[0].find_children("pin")[0])[:2]


def test_the_net_changes_of_a_removed_sheet_pin_are_listed(case, with_child):
    _with_child(case, with_child)
    x, y = _sheet_pin(case)
    _done(case("add_wires", [{"p1": [x, y], "p2": [x - 7.62, y], "route": "direct"}]))
    _done(case("add_labels", [{"kind": "global", "x": x - 7.62, "y": y, "text": "zV", "stub": False}]))
    _refused(case, ["orphaned", "sheet_pin_detached", "split"], "remove_sheet_pins", [{"sheet": "Child", "pins": ["S"]}])
    _refused(case, ["orphaned", "split", "wiring_split"], "move_sheet_symbols", [{"sheet": "Child", "offset": [0, 25.4]}], wire_mode="leave")


def test_a_sheet_pin_moved_onto_the_middle_of_a_wire_is_refused(case, with_child):
    """kicad-cli joins them, and nothing sits exactly on the pin before or after, so only the netlist shows it."""
    _with_child(case, with_child)
    x, y = _sheet_pin(case)
    _done(case("add_wires", [{"p1": [x, y + 0.635], "p2": [x, y + 20.32], "route": "direct", "snap": False}]))
    _done(case("add_labels", [{"kind": "global", "x": x, "y": y + 20.32, "text": "zV", "stub": False}]))
    result = case("move_sheet_pins", [{"sheet": "Child", "pins": [{"name": "S", "offset": 3.81}]}])
    assert result["ok"] is False and result["code"] == "connectivity_changed" and "merged" in _types(result), result


def test_a_title_that_names_a_net_is_refused(case):
    """A's label is ${TITLE}. With R5 a third namesake, both nets hold the pin before and after."""
    if case.form != "own":
        _rename(case.sheet, case.r5, FORMS[case.form][1])
    _done(case("set_title_block", [{"title": "zV"}]))
    case.allowed("set_text", [{"uuid": case.label(50.8), "text": "${TITLE}"}])
    before = case.bytes()
    result = case("set_title_block", [{"title": "AAA"}])
    assert result["ok"] is False and "check netlist_unchanged" in result["reason"] and case.bytes() == before, result
    same = case("set_title_block", [{"company": "x"}])
    assert same["ok"] is True and same["written"] is True, same


def test_a_title_in_a_power_symbol_that_names_a_net_is_refused(shared):
    """As above, with a power symbol of the value ${TITLE} in the place of the label."""
    _rename(shared.sheet, shared.r5, "R1")
    _done(shared("set_title_block", [{"title": "zV"}]))
    shared.allowed("delete_labels", [{"uuids": [shared.label(50.8)]}])
    power = _done(shared("add_symbols", [{"lib_id": "power:VCC", "x": 50.8, "y": 40.64, "ref": "#PWR01", "value": "zV"}]))
    shared.edit(lambda _root, symbols: write_layer.set_string(sheet_editing._property(symbols[power["symbols"][0]["uuid"]], "Value"), 1, "${TITLE}"))
    result = shared("set_title_block", [{"title": "AAA"}])
    assert result["ok"] is False and "check netlist_unchanged" in result["reason"], result


def _second_use(case: Case, uid: str = "11111111-1111-4111-8111-111111111111") -> None:
    """A second sheet symbol of the child file, for which the resistor in it has no instance entry."""
    def twin(root, _symbols) -> None:
        source = root.find_children("sheet")[0]
        other = next(iter(write_layer.load(case.sheet).find_children("sheet")))
        write_layer.set_string(other.find_children("uuid")[0], 0, uid)
        write_layer.set_string(next(p for p in other.find_children("property") if p.get_string(0) == "Sheetname"), 1, "Child2")
        sheet_editing._set_at(other, 177.8, 101.6)
        for pin in other.find_children("pin"):
            sheet_editing._set_at(pin, sheet_editing._at(pin)[0], sheet_editing._at(pin)[1] + 50.8)
        root.children.insert(root.children.index(source) + 1, other)

    case.edit(twin)


def test_a_use_without_instance_data_of_its_own_is_told_apart(tmp_path, bases, tools, with_child):
    """The second use of the child reads the reference of the first, so its resistor is a namesake."""
    own = Case(tools, copy_fixture(bases["own"], tmp_path / "p") / "p.kicad_sch", "own", bases["ids"])
    _with_child(own, with_child)
    _second_use(own)
    x, y = _sheet_pin(own)
    _done(own("add_wires", [{"p1": [x, y + d], "p2": [x - 7.62, y + d], "route": "direct"} for d in (0, 50.8)]))
    _done(own("add_labels", [{"kind": "global", "x": x - 7.62, "y": y + d, "text": "zV", "stub": False} for d in (0, 50.8)]))
    kept = own("set_symbol_flags", [{"uuid": own.r5, "dnp": True}])
    assert kept["ok"] is True and kept["connectivity"]["changed"] is False, kept
    _refused(own, ONE_PIN_LEAVES, "delete_labels", [{"uuids": [own.label(x - 7.62, y + 50.8)]}])


def test_a_use_without_instance_data_is_refused_where_the_unit_is_unclear(tmp_path, bases, tools, with_child):
    own = Case(tools, copy_fixture(bases["own"], tmp_path / "p") / "p.kicad_sch", "own", bases["ids"])
    _with_child(own, with_child)
    _second_use(own)

    def other_unit(root, symbols) -> None:
        entry = symbols[with_child[1]].find_children("instances")[0].find_children("project")[0].find_children("path")[0]
        write_layer.set_number(entry.find_children("unit")[0], 0, 2)

    own.edit(other_unit, own.sheet.parent / "child.kicad_sch")
    result = own("delete_labels", [{"uuids": [own.label(50.8)]}])
    assert result["code"] == "connectivity_unverifiable" and "no single instance reference" in result["reason"], result


# --------------------------------------------------------------------------- what cannot be proven


def _unprovable(case: Case) -> None:
    """A text variable that names a net (of the free wire): it may depend on a reference, so no renamed copy proves anything."""
    _name_free_wire(case, "${X}")


def _name_free_wire(case: Case, text: str) -> None:
    uid = case.label(63.5)
    case.edit(lambda root, _s: write_layer.set_string(next(n for n in root.find_children("global_label") if sheet_editing._uuid(n) == uid), 0, text))


CALLS = {
    "delete_wires": lambda c: ([{"uuids": [c.wire(127.0)]}],),
    "set_symbol_flags": lambda c: ([{"uuid": c.a, "dnp": True}],),
    "connect_pins": lambda c: ([{"from": {"uuid": c.a, "pin": "1"}, "to": "R5.1"}],),
    "add_wires": lambda c: ([{"p1": [152.4, 50.8], "p2": [165.1, 50.8], "route": "direct"}],),
    "add_labels": lambda c: ([{"kind": "global", "x": 50.8, "y": 43.18, "text": "zz", "stub": False}],),
    "add_symbols": lambda c: ([{"lib_id": "Device:R", "x": 165.1, "y": 50.8, "ref": "R77", "value": "1k"}],),
}


@pytest.mark.parametrize("tool", list(CALLS))
def test_what_cannot_be_proven_is_refused(shared, tool):
    _unprovable(shared)
    before = shared.bytes()
    result = shared(tool, *CALLS[tool](shared))
    assert result["ok"] is False and result["status"] == "incomplete" and result["code"] == "connectivity_unverifiable", result
    assert "R1" in result["reason"] and "text variable" in result["reason"] and "nothing was written" in result["reason"], result
    assert shared.bytes() == before


def test_sheet_pins_are_refused_when_nothing_can_be_proven(shared, with_child):
    _with_child(shared, with_child)
    _unprovable(shared)
    before = shared.bytes()
    new_pin = [{"sheet": "Child", "pins": [{"name": "T", "direction": "input", "side": "right"}]}]
    result = shared("add_sheet_pins", new_pin)
    assert result["code"] == "connectivity_unverifiable" and shared.bytes() == before, result
    forced = shared("add_sheet_pins", new_pin, allow_connectivity_change=True)
    assert forced["ok"] is True and _types(forced) == ["not_checked"], forced


def test_an_allowed_edit_says_that_it_was_not_checked(shared):
    _unprovable(shared)
    result = shared("set_text", [{"uuid": shared.label(50.8), "text": "AAA"}], allow_connectivity_change=True)
    assert result["ok"] is True and _types(result) == ["label_renamed", "not_checked"], result


def test_the_same_project_with_own_references_is_not_refused(tmp_path, bases, tools):
    own = Case(tools, copy_fixture(bases["own"], tmp_path / "p") / "p.kicad_sch", "own", bases["ids"])
    _unprovable(own)
    assert own("set_symbol_flags", [{"uuid": own.a, "dnp": True}])["ok"] is True
    _done(own("add_wires", CALLS["add_wires"](own)[0]))


def test_a_text_that_joins_nothing_is_still_written(shared):
    _unprovable(shared)
    result = shared("add_text", [{"text": "note", "x": 25.4, "y": 101.6}])
    assert result["ok"] is True and result["written"] is True, result


@pytest.mark.parametrize("text, provable", [("${INTERSHEET_REFS} ${TITLE} ${COMMENT1}", True), ("${TITLE} ${R1:VALUE}", False), ("${${TITLE}}", False)])
def test_only_variables_that_no_reference_can_change_are_accepted(shared, text, provable):
    _name_free_wire(shared, text)
    result = shared("delete_wires", [{"uuids": [shared.wire(50.8)]}])
    assert result["code"] == ("connectivity_changed" if provable else "connectivity_unverifiable"), result


def test_a_variable_in_a_field_blocks_nothing(shared):
    shared.edit(lambda _root, symbols: [write_layer.set_string(sheet_editing._property(symbols[shared.r5], name), 1, "see ${R1:VALUE}") for name in ("Value", "Datasheet")])
    _refused(shared, ONE_PIN_LEAVES, "delete_wires", [{"uuids": [shared.wire(50.8)]}])


@pytest.mark.parametrize("where", ["title block", "label field", "power symbol field", "parent sheet symbol field", "project file"])
def test_a_net_name_that_takes_a_reference_over_a_second_variable_is_refused(tmp_path, bases, tools, with_child, where):
    """${COMMENT1} names the net and holds ${R5:VALUE}: a new value of R5 moves the pin of a R?, which no renamed copy shows."""
    case = Case(tools, copy_fixture(bases["own"], tmp_path / "p") / "p.kicad_sch", "own", bases["ids"])
    sheet, uid, at = case.sheet, case.a, (50.8, 40.64)
    if where.startswith("parent"):
        _with_child(case, with_child)
        sheet, uid = case.sheet.parent / "child.kicad_sch", with_child[1]
    _rename(sheet, uid, "R?")
    if where == "power symbol field":
        case.allowed("delete_labels", [{"uuids": [case.label(*at)]}])
        _done(case("add_symbols", [{"lib_id": "power:VCC", "x": at[0], "y": at[1], "ref": "#PWR01", "value": "zV"}]))
    elif where.startswith("parent"):
        _done(case("add_labels", [{"kind": "global", "x": 50.8, "y": 46.99, "text": "zV", "stub": False}], sheet=sheet))

    def field(node) -> None:
        node.children.append(write_layer.parse_string(
            '(property "COMMENT1" "${R5:VALUE}" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))'))

    def names_the_net(root, symbols) -> None:
        if where == "power symbol field":
            power = next(s for s in symbols.values() if sheet_editing._ref(s) == "#PWR01")
            write_layer.set_string(sheet_editing._property(power, "Value"), 1, "${COMMENT1}")
            sheet_editing._new_property(power, "COMMENT1", "${R5:VALUE}", True)
            return
        spot = (50.8, 46.99) if where.startswith("parent") else at
        label = next(n for n in root.find_children("global_label") if sheet_editing._same(sheet_editing._at(n)[:2], spot))
        write_layer.set_string(label, 0, "${KICAD_VERSION}" if where == "project file" else "${COMMENT1}")
        if where == "label field":
            field(label)

    case.edit(names_the_net, sheet)
    if where == "title block":
        case.edit(lambda root, _s: root.children.insert(4, write_layer.parse_string('(title_block (comment 1 "${R5:VALUE}"))')))
    elif where.startswith("parent"):
        case.edit(lambda root, _s: field(root.find_children("sheet")[0]))
    elif where == "project file":  # the only name of KiCad's own that a project can define (see _VARIABLES_WITHOUT_REFERENCE)
        pro = sheet.with_suffix(".kicad_pro")
        write_layer.save_project({**json.loads(pro.read_text(encoding="utf-8")), "text_variables": {"KICAD_VERSION": "${R5:VALUE}"}}, pro)
    before = case.bytes()
    result = case("set_properties", [{"uuid": case.r5, "set": {"Value": "AAA"}}])
    assert result["ok"] is False and result["code"] == "connectivity_unverifiable" and case.bytes() == before, result


def test_every_text_that_can_name_a_net_is_read():
    root = write_layer.parse_string("""(kicad_sch (bus_alias "B" (members "m1"))
      (lib_symbols (symbol "p:V" (power) (symbol "V_1_1" (pin power_in line (at 0 0 0) (length 0) (name "pinname") (number "1"))))
                   (symbol "d:R" (symbol "R_1_1" (pin passive line (at 0 0 0) (length 0) (name "A") (number "1")))))
      (label "l") (global_label "g") (hierarchical_label "h")
      (sheet (property "Sheetname" "sn") (property "Sheetfile" "x.kicad_sch") (pin "sp" input))
      (symbol (lib_id "p:V") (property "Reference" "X1") (property "Value" "pv"))
      (symbol (lib_id "d:R") (property "Reference" "R1") (property "Value" "rv"))
      (symbol (lib_id "gone:G") (property "Reference" "G1") (property "Value" "gv")))""")
    texts = sheet_editing._net_naming_texts(root)
    assert "m1" in texts[0] and sorted(texts[1:]) == ["A", "g", "gv", "h", "l", "pinname", "pv", "sn", "sp"]


# --------------------------------------------------------------------------- the shared comparison itself


def test_a_reference_shared_only_after_the_edit_is_told_apart(tmp_path, bases):
    """The names are given over both netlists, so a symbol keeps its own although it was unique before."""
    sch = copy_fixture(bases["own"], tmp_path / "p") / "p.kicad_sch"
    tree = sheet_tree.walk(sch)
    after = write_layer.load(sch)
    extra = next(s for s in write_layer.load(sch).find_children("symbol") if sheet_editing._uuid(s) == bases["ids"][0])
    write_layer.set_string(extra.find_children("uuid")[0], 0, "11111111-2222-4333-8444-555555555555")
    sheet_editing._set_at(extra, 165.1, 50.8)
    after.children.append(extra)
    sides = []
    for changed in ({}, {sch.resolve(): after}):
        capture: dict = {}
        sides.append((changed, sheet_editing.read_nets(tree, sch, changed.get(sch.resolve()), capture), capture["components"]))
    told = sheet_editing.tell_apart(tree, sides)
    assert told.renamed
    told.sheet = sch.name
    node = next(s for s in after.find_children("symbol") if sheet_editing._uuid(s) == bases["ids"][0])
    assert told.refs(node, 0) == told.refs(node, 1) != told.refs(extra, 1)
    assert sheet_editing.compare_nets(*told.nets) == []


@pytest.mark.parametrize("side", [0, 1])
def test_each_netlist_is_checked_for_doubt(tmp_path, bases, side):
    """A pin on two nets in either netlist alone is enough to distrust both."""
    sch = copy_fixture(bases["own"], tmp_path / "p") / "p.kicad_sch"
    tree = sheet_tree.walk(sch)
    capture: dict = {}
    nets = sheet_editing.read_nets(tree, sch, None, capture)
    sides = [({}, dict(nets), capture["components"]) for _ in range(2)]
    assert sheet_editing.tell_apart(tree, sides).renamed is False
    sides[side][1]["extra"] = frozenset({("R1", "1")})
    with pytest.raises(sheet_editing.Unverifiable, match="does not reproduce") as caught:
        sheet_editing.tell_apart(tree, sides)
    assert caught.value.advice == ""  # every part has a reference of its own already


def test_the_pins_one_placed_unit_draws_twice_get_a_number_each():
    """Style: a unit draws its own blocks and those of unit 0, in one body style; a number in another unit or style is free."""
    def block(name: str, *numbers: str) -> str:
        return f'(symbol "{name}" ' + " ".join(f'(pin passive line (at 0 0 0) (length 1) (name "x") (number "{n}"))' for n in numbers) + ")"

    entry = write_layer.parse_string('(symbol "L:A" ' + block("A_0_0", "9") + block("A_1_1", "1", "1", "9") + block("A_1_2", "1") + block("A_2_1", "1", "9", "9") + ")")
    sheet_editing._number_pins_apart(entry)
    got = {b.get_string(0): [p.find_children("number")[0].get_string(0).replace(sheet_editing._PIN_MARK, "~") for p in b.find_children("pin")]
           for b in entry.find_children("symbol")}
    assert got == {"A_0_0": ["9"], "A_1_1": ["1", "1~2", "9~2"], "A_1_2": ["1"], "A_2_1": ["1", "9~2", "9~3"]}
