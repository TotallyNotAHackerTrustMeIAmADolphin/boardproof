"""KiCad 10 and KiCad 11 read one drawing as two circuits: ``version_reading`` and its finding (issue 879).

Each case is a small drawing built through the write layer. The nets expected of KiCad 11 were measured with
kicad-cli 11.0.0-rc1 (issue 879), which is not installed here; the KiCad 10 side is read on every run by the
installed kicad-cli, which the module asks too.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring as sa, sheet_editing, sheet_tree, version_reading, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

Y = 46.99  # pin 1 of a Device:R placed at y 50.8
LEFT, MID, RIGHT = [50.8, Y], [76.2, Y], [101.6, Y]


@pytest.fixture(autouse=True)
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


def _r(ref: str, x: float, y: float = 50.8) -> dict:
    return {"lib_id": "Device:R", "x": x, "y": y, "ref": ref, "value": "1k"}


ENDS = [_r("R1", 50.8), _r("R2", 101.6)]  # R1.1 at LEFT, R2.1 at RIGHT
THREE = [*ENDS, _r("R3", 76.2)]  # R3.1 at MID


def _wire(a: list, b: list, tag: str = "wire", width: float = 0):
    return sa._n(tag, sa._n("pts", sa._n("xy", sa._num(a[0]), sa._num(a[1])), sa._n("xy", sa._num(b[0]), sa._num(b[1]))),
                 sa._n("stroke", sa._n("width", sa._num(width)), sa._n("type", sa._y("default"))), sa._uuid())


def _junction(p: list):
    return sa._n("junction", sa._n("at", sa._num(p[0]), sa._num(p[1])), sa._n("diameter", sa._num(0)),
                 sa._n("color", sa._num(0), sa._num(0), sa._num(0), sa._num(0)), sa._uuid())


def _label(name: str, p: list):
    return sa._n("label", sa._s(name), sa._n("at", sa._num(p[0]), sa._num(p[1]), sa._num(0)), sa._effects("left"), sa._uuid())


def _marker(p: list):
    return sa._n("no_connect", sa._n("at", sa._num(p[0]), sa._num(p[1])), sa._uuid())


def _sheet(tools: dict, tmp_path: Path, symbols: list, nodes: list) -> Path:
    sch = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    assert tools["add_symbols"](str(sch), symbols)["status"] == "ok"
    root = write_layer.load(sch)
    for node in nodes:
        root.append(node)
    sa._save(root, sch)
    return sch


def _write(root, sch: Path) -> None:
    write_layer.save(root, sch)


def _found(sch: Path) -> list[dict]:
    return version_reading.issues(sheet_tree.walk(sch))


def _pins(entry: dict, reading: str) -> list[list[str]]:
    return sorted([p for p in net["pins"] if not p.startswith("#")] for net in entry["nets"][reading])


def _entry_of(a: list):
    return sa._n("bus_entry", sa._n("at", sa._num(a[0]), sa._num(a[1])), sa._n("size", sa._num(2.54), sa._num(-2.54)),
                 sa._n("stroke", sa._n("width", sa._num(0)), sa._n("type", sa._y("default"))), sa._uuid())


R123 = [["R1.1", "R2.1", "R3.1"]]
R12 = [["R1.1", "R2.1"]]
APART = [["R1.1", "R2.1"], ["R3.1"]]  # what 10 reads: R3.1 is open, and named as such
POWER = {"lib_id": "power:VCC", "x": 50.8, "y": Y, "ref": "#PWR01", "value": "VCC"}

# name: (symbols, nodes, kind, point, the nets only 10 reads, the nets only 11 reads)
JOINED_IN_11 = {
    "pin_under_wire": (THREE, [_wire(LEFT, RIGHT)], "wire_over_pin_end", MID, APART, R123),
    "pin_with_marker": (THREE, [_wire(LEFT, RIGHT), _marker(MID)], "wire_over_pin_end", MID, APART, R123),
    "two_pins_under_wire": ([*THREE, _r("R4", 76.2, 43.18)], [_wire(LEFT, RIGHT)], "wire_over_pin_end", MID,
                            [["R1.1", "R2.1"], ["R3.1", "R4.2"]], [["R1.1", "R2.1", "R3.1", "R4.2"]]),
    "diagonal": ([_r("R1", 50.8), _r("R2", 101.6, 101.6), _r("R3", 76.2, 76.2)], [_wire(LEFT, [101.6, 97.79])],
                 "wire_over_pin_end", [76.2, 72.39], APART, R123),
    "wire_end_on_wire": ([*ENDS, _r("R3", 76.2, 40.64)], [_wire(LEFT, RIGHT), _wire(MID, [76.2, 44.45])],
                         "wire_end_on_wire", MID, [["R1.1", "R2.1"], ["R3.2"]], [["R1.1", "R2.1", "R3.2"]]),
    "stub_with_label": (ENDS, [_wire(LEFT, RIGHT), _wire(MID, [76.2, 30.48]), _label("Q", [76.2, 30.48])],
                        "wire_end_on_wire", MID, R12, R12),  # the pins stay, the net is renamed
    "label_on_pin_under_wire": (THREE, [_wire(LEFT, RIGHT), _label("L", MID)], "wire_over_pin_end", MID,
                                [["R1.1", "R2.1"], ["R3.1"]], R123),
    # review finding 1: a bus entry on a pin
    "entry_on_pin_under_wire": (THREE, [_wire(LEFT, RIGHT), _entry_of(MID)], "wire_over_pin_end", MID, APART, R123),
}


@pytest.mark.parametrize("name", sorted(JOINED_IN_11))
def test_a_drawing_kicad_11_reads_differently_is_named_with_both_readings(tools, tmp_path, name):
    symbols, nodes, kind, point, old, new = JOINED_IN_11[name]
    sch = _sheet(tools, tmp_path, symbols, nodes)
    before = sch.read_bytes()
    (entry,) = _found(sch)
    assert (entry["type"], entry["position"], entry["places"][0]["kind"]) == (version_reading.KIND, point, kind)
    assert (_pins(entry, "kicad_10"), _pins(entry, "kicad_11")) == (old, new)
    assert sch.read_bytes() == before


@pytest.mark.parametrize("width", [0, 0.5])
def test_wires_along_each_other_are_one_wire_in_11(tools, tmp_path, width):
    sch = _sheet(tools, tmp_path, ENDS, [_wire(LEFT, [81.28, Y]), _wire([71.12, Y], RIGHT, width=width)])
    found = _found(sch)  # two places, one at each inner end; each alone joins the two wires
    assert [e["places"][0]["kind"] for e in found] == ["wires_along_each_other"] * 2
    assert [(_pins(e, "kicad_10"), _pins(e, "kicad_11")) for e in found] == [([["R1.1"], ["R2.1"]], R12)] * 2


def test_an_entry_on_a_wires_end_on_a_wire_is_named(tools, tmp_path):
    """Review finding 1, without a pin under the wire."""
    sch = _sheet(tools, tmp_path, [*ENDS, _r("R3", 76.2, 40.64)],
                 [_wire(LEFT, RIGHT), _wire(MID, [76.2, 44.45]), _entry_of(MID)])
    (entry,) = _found(sch)
    assert _pins(entry, "kicad_11") == [["R1.1", "R2.1", "R3.2"]]


def _retype_no_connect(sch: Path) -> None:
    """Pin 1 of the embedded Device:C becomes a no_connect pin."""
    root = write_layer.load(sch)
    lib = next(n for n in root.find_children("lib_symbols")[0].children if not n.is_atom and n.get_string(0) == "Device:C")
    for unit in (n for n in lib.children if not n.is_atom and n.name == "symbol"):
        for pin in (n for n in unit.children if not n.is_atom and n.name == "pin"):
            if pin.find_children("number")[0].get_string(0) == "1":
                write_layer.set_symbol(pin, 0, "no_connect")
    _write(root, sch)


def test_a_label_beside_a_no_connect_pin_is_named(tools, tmp_path):
    """Review finding 2: 10 gives the label to the no_connect pin, 11 gives it to the wire."""
    cap = {"lib_id": "Device:C", "x": 76.2, "y": 50.8, "ref": "C1", "value": "c"}
    sch = _sheet(tools, tmp_path, [*ENDS, cap, _r("R3", 127.0, 40.64)], [])
    _retype_no_connect(sch)
    root = write_layer.load(sch)
    for node in (_wire(LEFT, RIGHT), _label("X", MID), _wire([127.0, 44.45], [127.0, 50.8]), _label("X", [127.0, 50.8])):
        root.append(node)
    _write(root, sch)
    (entry,) = _found(sch)
    assert _pins(entry, "kicad_11") == [["R1.1", "R2.1", "R3.2"]]
    assert "C1.1" not in str(entry["nets"])


def test_a_no_connect_pin_alone_under_a_wire_is_no_candidate(tools, tmp_path):
    cap = {"lib_id": "Device:C", "x": 76.2, "y": 50.8, "ref": "C1", "value": "c"}
    sch = _sheet(tools, tmp_path, [*ENDS, cap], [])
    _retype_no_connect(sch)
    root = write_layer.load(sch)
    root.append(_wire(LEFT, RIGHT))
    assert version_reading.candidates(root) == []


def _global(name: str, p: list):
    return sa._n("global_label", sa._s(name), sa._n("shape", sa._y("input")), sa._n("at", sa._num(p[0]), sa._num(p[1]), sa._num(0)),
                 sa._effects("left"), sa._uuid())


def _two_pieces(*extra) -> tuple[list, list]:
    """Two pieces of one line that meet on the rail at MID; R3.2 is the far end of the upper one."""
    return ([*ENDS, _r("R3", 76.2, 27.94)], [_wire(LEFT, RIGHT), _wire(MID, [76.2, 31.75]), _wire(MID, [76.2, 60.96]), *extra])


# the second review's finding: something beside the two ends stops KiCad 11 merging them (measured)
STOPS_THE_MERGE = {
    "marker": [_marker(MID)],
    "marker_and_label": [_marker(MID), _label("Q", [76.2, 60.96])],
    "bus_end": [_wire(MID, [86.36, 57.15], "bus")],
}


@pytest.mark.parametrize("name", sorted(STOPS_THE_MERGE))
def test_two_pieces_of_one_line_with_something_else_on_the_point_are_named(tools, tmp_path, name):
    (entry,) = _found(_sheet(tools, tmp_path, *_two_pieces(*STOPS_THE_MERGE[name])))
    assert ["R1.1", "R2.1", "R3.2"] in _pins(entry, "kicad_11")


def test_drawn_things_on_the_point_do_not_stop_the_merge(tools, tmp_path):
    note = sa._n("text", sa._s("n"), sa._n("at", sa._num(MID[0]), sa._num(MID[1]), sa._num(0)), sa._effects("left"), sa._uuid())
    symbols, nodes = _two_pieces(note)
    assert version_reading.candidates(write_layer.load(_sheet(tools, tmp_path, symbols, nodes))) == []


def test_a_rule_area_with_a_corner_on_the_point_does_not_stop_the_merge(tools, tmp_path):
    """Third review: 10 and 11 read this alike (measured), so nothing may be said."""
    corners = [MID, [86.36, MID[1]], [86.36, 57.15], MID]
    area = sa._n("rule_area", sa._n("polyline", sa._n("pts", *[sa._n("xy", sa._num(x), sa._num(y)) for x, y in corners]),
                                    sa._n("stroke", sa._n("width", sa._num(0)), sa._n("type", sa._y("dash"))),
                                    sa._n("fill", sa._n("type", sa._y("none"))), sa._uuid()))
    assert _found(_sheet(tools, tmp_path, *_two_pieces(area))) == []


def test_places_that_only_together_change_a_net_are_listed_together(tools, tmp_path):
    """One pin under the rail shows by itself; the two ends of an open wire between two rails join them only together."""
    symbols = [*THREE, _r("R4", 50.8, 100.33), _r("R5", 101.6, 100.33)]
    sch = _sheet(tools, tmp_path, symbols,
                 [_wire(LEFT, RIGHT), _wire([50.8, 96.52], [101.6, 96.52]), _wire([63.5, Y], [63.5, 96.52])])
    (entry,) = _found(sch)
    assert entry["place_count"] == 3
    assert ["R1.1", "R2.1", "R3.1", "R4.1", "R5.1"] in _pins(entry, "kicad_11")


SAME_IN_11 = {
    "junction_at_the_pin": (THREE, [_wire(LEFT, RIGHT), _junction(MID)]),
    "crossing": ([*ENDS, _r("R3", 76.2, 35.56), _r("R4", 76.2, 63.5)], [_wire(LEFT, RIGHT), _wire([76.2, 39.37], [76.2, 59.69])]),
    "label_alone_on_wire": (ENDS, [_wire(LEFT, RIGHT), _label("N1", MID)]),
    "bare_stub_on_wire": (ENDS, [_wire(LEFT, RIGHT), _wire(MID, [76.2, 30.48])]),
    "two_line_ends_on_wire": (ENDS, [_wire(LEFT, RIGHT), _wire(MID, [76.2, 30.48]), _wire(MID, [76.2, 60.96]),
                                     _label("Q", [76.2, 30.48])]),
    "end_to_end": (ENDS, [_wire(LEFT, MID), _wire(MID, RIGHT)]),
    "wire_inside_a_wire": (ENDS, [_wire(LEFT, RIGHT), _wire([66.04, Y], [86.36, Y])]),
    "bus_ends_on_wire": (ENDS, [_wire(LEFT, RIGHT), _wire(MID, [76.2, 60.96], "bus"), _label("D[0..3]", [76.2, 60.96])]),
    "wire_ends_on_bus": (ENDS, [_wire([50.8, 25.4], RIGHT[:1] + [25.4], "bus"), _label("D[0..1]", [50.8, 25.4]),
                                _wire(LEFT, [50.8, 35.56]), _label("D0", [50.8, 35.56]), _wire(RIGHT, [101.6, 25.4]),
                                _wire([101.6, 25.4], [127.0, 25.4], "bus")]),
    # review finding 3: names that are one net on a sheet already
    "power_and_local_label": ([*THREE, POWER], [_wire(LEFT, RIGHT), _label("VCC", MID)]),
    "global_and_local_label": (ENDS, [_wire(LEFT, RIGHT), _wire(MID, [76.2, 30.48]), _global("Q", [76.2, 30.48]), _label("Q", LEFT)]),
}


@pytest.mark.parametrize("name", sorted(SAME_IN_11))
def test_a_drawing_both_read_alike_is_not_blamed(tools, tmp_path, name):
    symbols, nodes = SAME_IN_11[name]
    assert _found(_sheet(tools, tmp_path, symbols, nodes)) == []


def test_without_a_candidate_kicad_cli_is_not_run(tools, tmp_path, monkeypatch):
    sch = _sheet(tools, tmp_path, THREE, [])
    monkeypatch.setattr(kicad_cli, "export_netlist", lambda *a, **k: pytest.fail("kicad-cli ran"))
    assert _found(sch) == []


# --------------------------------------------------------------------------- hierarchy and buses (against 11)


def _child(tools: dict, sch: Path, pin: str, **extra) -> Path:
    assert tools["create_sheets"](str(sch), [{"file": "child.kicad_sch"}])["status"] == "ok"
    pins = [{"name": pin, "direction": "passive", **extra}]
    assert tools["add_sheet_symbols"](str(sch), [{"file": "child.kicad_sch", "x": 127, "y": 63.5, "pins": pins}])["status"] == "ok"
    return sch.parent / "child.kicad_sch"


def test_a_sheet_used_twice_gets_one_place_and_the_nets_of_both_uses(tools, tmp_path):
    sch = _sheet(tools, tmp_path, [_r("R9", 25.4, 25.4)], [])
    child = _child(tools, sch, "S")
    assert tools["add_symbols"](str(child), THREE)["status"] == "ok"
    root = write_layer.load(sch)
    second = copy.deepcopy(sheet_editing._kids(root, "sheet")[0])
    new_uuid = "11111111-2222-3333-4444-555555555555"
    write_layer.set_string(second.find_children("uuid")[0], 0, new_uuid)
    write_layer.set_number(second.find_children("at")[0], 1, 101.6)
    write_layer.set_string(sheet_editing._kids(second, "pin")[0].find_children("uuid")[0], 0, new_uuid[:-1] + "6")
    write_layer.set_string(sheet_editing._property(second, "Sheetname"), 1, "child2")
    root.append(second)
    _write(root, sch)
    sheet = write_layer.load(child)
    for symbol in [n for n in sheet_editing._kids(sheet, "symbol") if n.find_children("lib_id")]:
        project = symbol.find_children("instances")[0].find_children("project")[0]
        other = copy.deepcopy(project.find_children("path")[0])
        write_layer.set_string(other, 0, other.get_string(0).rsplit("/", 1)[0] + "/" + new_uuid)
        ref = other.find_children("reference")[0]
        write_layer.set_string(ref, 0, ref.get_string(0) + "0")
        project.append(other)
    sheet.append(_wire(LEFT, RIGHT))
    _write(sheet, child)
    (entry,) = _found(sch)
    assert (entry["sheet"], entry["place_count"]) == ("child.kicad_sch", 1)
    assert _pins(entry, "kicad_11") == [["R1.1", "R2.1", "R3.1"], ["R10.1", "R20.1", "R30.1"]]


def test_a_bus_that_ends_on_a_bus_is_compared_across_the_hierarchy(tools, tmp_path):
    """The member D0 of a child sheet reaches the root's D0 only through a bus end on the middle of the main bus."""
    sch = _sheet(tools, tmp_path, [_r("R1", 63.5, 45.72)], [])
    child = _child(tools, sch, "D[0..1]", side="left")
    assert tools["add_symbols"](str(child), [_r("R9", 63.5, 45.72)])["status"] == "ok"
    root = write_layer.load(sch)
    px, py = sheet_editing._at(sheet_editing._kids(sheet_editing._kids(root, "sheet")[0], "pin")[0])[:2]

    def entry_at(p: list):
        return sa._n("bus_entry", sa._n("at", sa._num(p[0]), sa._num(p[1])), sa._n("size", sa._num(2.54), sa._num(2.54)),
                     sa._n("stroke", sa._n("width", sa._num(0)), sa._n("type", sa._y("default"))), sa._uuid())

    for node in (_wire([50.8, 25.4], [101.6, 25.4], "bus"), _label("D[0..1]", [50.8, 25.4]), _wire([91.44, 25.4], [91.44, py], "bus"),
                 _wire([91.44, py], [px, py], "bus"), entry_at([60.96, 25.4]), _wire([63.5, 27.94], [63.5, 41.91]),
                 _label("D0", [63.5, 27.94])):
        root.append(node)
    _write(root, sch)
    sheet = write_layer.load(child)
    lx, ly = sheet_editing._at(sheet_editing._kids(sheet, "hierarchical_label")[0])[:2]
    for node in (_wire([lx, ly], [60.96, ly], "bus"), entry_at([60.96, ly]), _wire([63.5, ly + 2.54], [63.5, 41.91]),
                 _label("D0", [63.5, ly + 2.54])):
        sheet.append(node)
    _write(sheet, child)
    (entry,) = _found(sch)
    assert entry["places"][0]["kind"] == "bus_end_on_bus"
    assert [n["net"] for n in entry["nets"]["kicad_10"]] == ["/child/D0"]
    assert [n["net"] for n in entry["nets"]["kicad_11"]] == ["/D0"]


# --------------------------------------------------------------------------- runs, limits and what cannot be checked


def _many(tools: dict, tmp_path: Path, count: int) -> Path:
    """``count`` pins under one rail, 5.08 mm apart."""
    symbols = [_r("R1", 25.4), *[_r(f"R{i + 3}", round(30.48 + 5.08 * i, 2)) for i in range(count)], _r("R2", 101.6)]
    return _sheet(tools, tmp_path, symbols, [_wire([25.4, Y], RIGHT)])


def test_each_of_a_few_places_gets_its_own_entry(tools, tmp_path):
    found = _found(_many(tools, tmp_path, 2))
    assert [e["place_count"] for e in found] == [1, 1]
    assert [_pins(e, "kicad_11") for e in found] == [[["R1.1", "R2.1", "R3.1"]], [["R1.1", "R2.1", "R4.1"]]]


def test_above_eight_places_are_listed_together(tools, tmp_path, monkeypatch):
    sch = _many(tools, tmp_path, 9)
    runs = []
    real = kicad_cli.export_netlist
    monkeypatch.setattr(kicad_cli, "export_netlist", lambda *a, **k: runs.append(a) or real(*a, **k))
    (entry,) = _found(sch)
    assert (entry["place_count"], len(entry["places"]), len(runs)) == (9, 9, 2)


def test_a_netlist_that_cannot_be_made_is_not_checked_never_clean(tools, tmp_path, monkeypatch):
    sch = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT)])

    def gone(*_a, **_k):
        raise kicad_cli.KicadCliError("kicad-cli not found")

    monkeypatch.setattr(kicad_cli, "export_netlist", gone)
    (entry,) = _found(sch)
    assert entry["type"] == version_reading.UNCHECKED and "kicad-cli not found" in entry["description"]


def test_a_netlist_of_another_kicad_is_not_compared(tools, tmp_path, monkeypatch):
    sch = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT)])
    real = write_layer.load

    def of_11(path):
        root = real(path)
        if root.name == "export":  # the netlist: say in memory that a KiCad 11 wrote it
            write_layer.set_string(root.find_children("design")[0].find_children("tool")[0], 0, "Eeschema 11.0.0")
        return root

    monkeypatch.setattr(write_layer, "load", of_11)
    (entry,) = _found(sch)
    assert entry["type"] == version_reading.UNCHECKED and "Eeschema 11.0.0" in entry["description"]


def test_check_connectivity_names_the_place_as_a_warning(tools, tmp_path):
    sch = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT)])
    out = tools["check_connectivity"](str(sch))
    assert out["status"] == "ok"
    (entry,) = [i for i in out["connection_issues"] if i["type"] == version_reading.KIND]
    assert (entry["severity"], entry["sheet"], entry["position"]) == ("warning", "", MID)
    # what was measured and no more (manager, issue 879), with both readings
    for said in ("R3.1", "add_junctions", "11.0.0-rc1", "final release may differ", "KiCad 10 reads"):
        assert said in entry["description"]


def test_check_project_counts_it_and_has_findings(tools, tmp_path):
    sch = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT)])
    out = tools["check_project"](str(sch), None, ["connectivity"])
    (sheet,) = out["sheets"]
    assert any(i["type"] == version_reading.KIND for i in sheet["connectivity"]["connection_issues"])
    assert out["no_findings"] is False


def test_a_junction_from_add_junctions_ends_the_finding(tools, tmp_path):
    sch = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT)])
    assert tools["add_junctions"](str(sch), [MID])["status"] == "ok"
    assert _found(sch) == []


def test_a_sheet_that_cannot_be_read_is_named_not_clean(tools, tmp_path):
    """A library symbol that is not embedded hides its pins: the sheet is named as not checked."""
    sch = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT)])
    root = write_layer.load(sch)
    root.find_children("lib_symbols")[0].children.clear()
    with pytest.raises(version_reading.NotReadable, match="not embedded"):
        version_reading.candidates(root)


def test_the_golden_drawing_holds_no_such_place():
    golden = Path(__file__).parent / "fixtures" / "golden_attiny1616_board" / "golden_attiny1616_board.kicad_sch"
    assert _found(golden) == []
