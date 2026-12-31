"""KiCad 10 and KiCad 11 read one drawing as two circuits: ``version_reading`` and its finding (issue 879).

Each case is a small drawing built through the write layer. ``JOINED_IN_11`` holds what was measured with
kicad-cli 11.0.0-rc1 (issue 879), which is not installed here; the KiCad 10 side of every case is read again
with the installed kicad-cli, so a case whose drawing changes cannot keep a stale expectation.
"""

from __future__ import annotations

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
    _write(root, sch)
    return sch


def _write(root, sch: Path) -> None:
    """A user's drawing with such a place: ``write_layer.save`` refuses to draw one, so the bytes are given as they are."""
    write_layer.save_bytes((write_layer.serialise(root) + "\n").encode("utf-8"), sch, verify=lambda temp: None)


def _nets(sch: Path) -> set[frozenset[str]]:
    """The pin groups of two or more of KiCad 10's netlist."""
    nets: dict[str, set[str]] = {}
    for part in sheet_tree.netlist_components(sch):
        for pin, net in part.get("pins", {}).items():
            nets.setdefault(net, set()).add(f"{part['ref']}.{pin}")
    return {frozenset(pins) for pins in nets.values() if len(pins) > 1}


# name: (symbols, nodes, the places expected as (kind, point, groups))
JOINED_IN_11 = {
    "pin_under_wire": (THREE, [_wire(LEFT, RIGHT)], [("wire_over_pin_end", MID, [["R1.1", "R2.1"], ["R3.1"]])]),
    "pin_with_marker": (THREE, [_wire(LEFT, RIGHT), _marker(MID)], [("wire_over_pin_end", MID, [["R1.1", "R2.1"], ["R3.1"]])]),
    "two_pins_under_wire": ([*THREE, _r("R4", 76.2, 43.18)], [_wire(LEFT, RIGHT)],
                            [("wire_over_pin_end", MID, [["R1.1", "R2.1"], ["R3.1", "R4.2"]])]),
    "diagonal": ([_r("R1", 50.8), _r("R2", 101.6, 101.6), _r("R3", 76.2, 76.2)], [_wire(LEFT, [101.6, 97.79])],
                 [("wire_over_pin_end", [76.2, 72.39], [["R1.1", "R2.1"], ["R3.1"]])]),
    "wire_end_on_wire": ([*ENDS, _r("R3", 76.2, 40.64)], [_wire(LEFT, RIGHT), _wire(MID, [76.2, 44.45])],
                         [("wire_end_on_wire", MID, [["R1.1", "R2.1"], ["R3.2"]])]),
    "stub_with_label": (ENDS, [_wire(LEFT, RIGHT), _wire(MID, [76.2, 30.48]), _label("Q", [76.2, 30.48])],
                        [("wire_end_on_wire", MID, [["R1.1", "R2.1"], ["label Q"]])]),
    "label_on_pin_under_wire": (THREE, [_wire(LEFT, RIGHT), _label("L", MID)],
                                [("wire_over_pin_end", MID, [["R1.1", "R2.1"], ["R3.1", "label L"]])]),
    "wires_along_each_other": (ENDS, [_wire(LEFT, [81.28, Y]), _wire([71.12, Y], RIGHT)],
                               [("wires_along_each_other", [71.12, Y], [["R1.1"], ["R2.1"]])]),
    "wires_along_with_two_widths": (ENDS, [_wire(LEFT, [81.28, Y]), _wire([71.12, Y], RIGHT, width=0.5)],
                                    [("wires_along_each_other", [71.12, Y], [["R1.1"], ["R2.1"]])]),
}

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
}


def _groups(place: dict) -> list:
    return [[m for m in group if not m.startswith("#")] for group in place["nets"]]


@pytest.mark.parametrize("name", sorted(JOINED_IN_11))
def test_a_place_kicad_11_joins_is_named(tools, tmp_path, name):
    symbols, nodes, expected = JOINED_IN_11[name]
    sch = _sheet(tools, tmp_path, symbols, nodes)
    found = version_reading.places(write_layer.load(sch))
    assert [(p["kind"], p["position"], _groups(p)) for p in found] == expected
    # KiCad 10 keeps the named groups apart (measured here, on the installed kicad-cli)
    nets = _nets(sch)
    pins = [{m for m in group if "." in m} for group in expected[0][2]]
    assert not any(net & pins[0] and net & pins[1] for net in nets)


@pytest.mark.parametrize("name", sorted(SAME_IN_11))
def test_a_drawing_both_read_alike_is_not_blamed(tools, tmp_path, name):
    symbols, nodes = SAME_IN_11[name]
    assert version_reading.places(write_layer.load(_sheet(tools, tmp_path, symbols, nodes))) == []


def test_a_no_connect_pin_under_a_wire_is_not_named(tools, tmp_path):
    """A pin of type no_connect joins nothing in 11 either (conn_islands.cpp, PROPAGATES; measured). The same wire
    runs over U1.3, which is named: U1.4 is left out for its type, not because the wire misses it."""
    part = {"lib_id": "Regulator_Linear:AP2112K-3.3", "x": 76.2, "y": 76.2, "ref": "U1", "value": "x"}
    sch = _sheet(tools, tmp_path, [*ENDS, part], [])
    root = write_layer.load(sch)
    symbol = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == "U1")
    pins = {p["number"]: [p["x"], p["y"]] for p in sheet_editing.pin_positions(root, symbol)}
    assert pins["4"][1] == pins["3"][1]
    root.append(_wire([50.8, pins["4"][1]], [101.6, pins["4"][1]]))
    root.append(_label("W", [50.8, pins["4"][1]]))
    named = [m for p in version_reading.places(root) for group in p["nets"] for m in group]
    assert "U1.3" in named and "U1.4" not in named


def test_a_junction_from_add_junctions_ends_the_finding(tools, tmp_path):
    sch = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT)])
    assert tools["add_junctions"](str(sch), [MID])["status"] == "ok"
    assert version_reading.places(write_layer.load(sch)) == []


def test_check_connectivity_names_the_place_as_a_warning(tools, tmp_path):
    sch = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT)])
    out = tools["check_connectivity"](str(sch))
    assert out["status"] == "ok"
    (entry,) = [i for i in out["connection_issues"] if i["type"] == "read_differently_by_kicad_11"]
    assert (entry["severity"], entry["sheet"], entry["position"]) == ("warning", "", MID)
    assert "R3.1" in entry["description"] and "add_junctions" in entry["description"]


def test_check_project_counts_it_and_has_findings(tools, tmp_path):
    sch = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT)])
    out = tools["check_project"](str(sch), None, ["connectivity"])
    (sheet,) = out["sheets"]
    assert any(i["type"] == "read_differently_by_kicad_11" for i in sheet["connectivity"]["connection_issues"])
    assert out["no_findings"] is False


def test_a_child_sheet_is_read_too(tools, tmp_path):
    sch = _sheet(tools, tmp_path, [_r("R9", 25.4)], [])
    assert tools["create_sheets"](str(sch), [{"file": "child.kicad_sch"}])["status"] == "ok"
    pins = [{"name": "S", "direction": "passive"}]
    assert tools["add_sheet_symbols"](str(sch), [{"file": "child.kicad_sch", "x": 127, "y": 63.5, "pins": pins}])["status"] == "ok"
    child = sch.parent / "child.kicad_sch"
    assert tools["add_symbols"](str(child), THREE)["status"] == "ok"
    root = write_layer.load(child)
    root.append(_wire(LEFT, RIGHT))
    _write(root, child)
    out = tools["check_connectivity"](str(sch))
    assert [i["sheet"] for i in out["connection_issues"] if i["type"] == "read_differently_by_kicad_11"] == ["child.kicad_sch"]


def test_a_sheet_that_cannot_be_read_is_named_not_clean(tools, tmp_path):
    """A library symbol that is not embedded hides its pins: the sheet is named as not checked."""
    sch = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT)])
    root = write_layer.load(sch)
    table = root.find_children("lib_symbols")[0]
    table.children.clear()
    (entry,) = version_reading.issues(root, "")
    assert entry["type"] == "kicad_11_reading_not_checked"
    assert "not embedded" in entry["description"]


# --------------------------------------------------------------------------- our tools do not draw such places


def _direct(a: list, b: list) -> list[dict]:
    return [{"p1": a, "p2": b, "route": "direct"}]


def test_add_wires_refuses_a_wire_over_a_pin_and_names_the_place(tools, tmp_path):
    sch = _sheet(tools, tmp_path, THREE, [])
    before = sch.read_bytes()
    for dry_run in (False, True):
        out = tools["add_wires"](str(sch), _direct(LEFT, RIGHT), dry_run=dry_run)
        assert out["status"] == "incomplete", out
        assert "read_differently_by_kicad_11" in out["reason"] and "(76.2, 46.99)" in out["reason"]
    assert sch.read_bytes() == before


def test_add_symbols_refuses_a_pin_on_the_middle_of_a_wire(tools, tmp_path):
    sch = _sheet(tools, tmp_path, ENDS, [_wire(LEFT, RIGHT)])
    before = sch.read_bytes()
    out = tools["add_symbols"](str(sch), [_r("R3", 76.2)])
    assert out["status"] == "incomplete" and "read_differently_by_kicad_11" in out["reason"], out
    assert sch.read_bytes() == before


def test_write_layer_save_refuses_a_new_place(tools, tmp_path):
    sch = _sheet(tools, tmp_path, THREE, [])
    root = write_layer.load(sch)
    root.append(_wire(LEFT, RIGHT))
    before = sch.read_bytes()
    with pytest.raises(write_layer.WriteLayerError) as refused:
        sa._save(root, sch)
    assert refused.value.code == "read_differently_by_kicad_11"
    assert refused.value.details["places"][0]["position"] == MID
    assert sch.read_bytes() == before


def test_a_sheet_with_such_a_place_stays_editable(tools, tmp_path):
    sch = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT)])
    assert tools["add_wires"](str(sch), _direct(LEFT, [50.8, 25.4]))["status"] == "ok"
    assert tools["add_symbols"](str(sch), [_r("R7", 127.0)])["status"] == "ok"
    root = write_layer.load(sch)
    sa._save(root, sch)  # the write layer's own save too
    assert len(version_reading.places(write_layer.load(sch))) == 1


def test_a_place_that_moved_or_was_renamed_is_not_new(tools, tmp_path):
    drawing = _sheet(tools, tmp_path, THREE, [_wire(LEFT, RIGHT), _label("A", LEFT)])
    old = write_layer.load(drawing)
    renamed = write_layer.load(drawing)
    write_layer.set_string(renamed.find_children("label")[0], 0, "B")
    assert version_reading.added(old, renamed) == []
    moved = write_layer.load(drawing)
    for node in [n for n in moved.children if not n.is_atom and n.name in ("wire", "symbol", "label")]:
        for at in [*node.find_children("at"), *[xy for pts in node.find_children("pts") for xy in pts.find_children("xy")]]:
            write_layer.set_number(at, 1, round(at.get_float(1) + 25.4, 4))
    assert version_reading.added(old, moved) == []
    assert [p["position"] for p in version_reading.added(None, moved)] == [[76.2, 72.39]]


def test_the_golden_drawing_holds_no_such_place():
    golden = Path(__file__).parent / "fixtures" / "golden_attiny1616_board" / "golden_attiny1616_board.kicad_sch"
    assert version_reading.places(write_layer.load(golden)) == []
