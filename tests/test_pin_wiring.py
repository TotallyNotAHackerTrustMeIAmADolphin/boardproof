"""connect_pins, pins win over the grid, and the add_symbols read-back (GitHub issue 86), with real kicad-cli.

The downstream project laid out a sheet of 36 symbols and about 107 wires by raw coordinates and
saw the result only after rendering. These tests wire by pin and read the answer back from
kicad-cli's netlist: each requested pair must be on one net and nothing else merged, for rotated,
mirrored and multi-unit parts and for pins that sit off the 1.27 mm grid. Each guard has a mutation
check: with the guard replaced by a no-op the same input is written (or refused by the next guard),
which shows the test sees the guard.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli, pin_wiring, sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset
from tests.test_sheet_editing import _bytes, _nets, _nodes, _tools


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture
def tools() -> dict:
    return _tools()


def _project(tmp_path, tools, specs, name="pw") -> Path:
    made = project_toolset._project_create(str(tmp_path / name), name)
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    return sch


def _r(ref, x, y, rot=0, value="1k"):
    return {"lib_id": "Device:R", "x": x, "y": y, "ref": ref, "value": value, "rotation": rot}


def _groups(sch: Path, groups: list[list[str]]) -> None:
    """Every pin of a group ("R1.2") is on one net, and the groups sit on different nets."""
    nets = _nets(sch)
    where = {node: name for name, nodes in nets.items() for node in nodes}
    seen = {}
    for group in groups:
        names = {where[tuple(p.split(".", 1))] for p in group}
        assert len(names) == 1, (group, names)
        (name,) = names
        assert name not in seen, f"{group} shares net {name} with {seen[name]}"
        seen[name] = group


def _wire_ends(sch: Path) -> list[list[tuple[float, float]]]:
    return [sheet_editing._wire_ends(w) for w in _nodes(sch, "wire")]


# --------------------------------------------------------------------------- refusals


def _two_named_nets(tmp_path, tools):
    """R1.2 on net NETA and R2.2 on net NETB (labels on short stubs); R3 free."""
    sch = _project(tmp_path, tools, [_r("R1", 50.8, 50.8), _r("R2", 76.2, 50.8), _r("R3", 101.6, 50.8)])
    assert tools["add_wires"](str(sch), [
        {"p1": [50.8, 54.61], "p2": [50.8, 59.69], "route": "direct", "snap": False},
        {"p1": [76.2, 54.61], "p2": [76.2, 59.69], "route": "direct", "snap": False}])["status"] == "ok"
    assert tools["add_labels"](str(sch), [
        {"kind": "label", "x": 50.8, "y": 59.69, "text": "NETA", "snap": False, "stub": False},
        {"kind": "label", "x": 76.2, "y": 59.69, "text": "NETB", "snap": False, "stub": False}])["status"] == "ok"
    assert {"/NETA", "/NETB"} <= set(_nets(sch))
    return sch


def test_mutation_without_the_connectivity_guard_the_join_is_written(tmp_path, tools, monkeypatch):
    sch = _two_named_nets(tmp_path, tools)
    monkeypatch.setattr(pin_wiring, "_compare", lambda made, net_of: (lambda before, after, removed: []))
    result = tools["connect_pins"](str(sch), [{"from": "R1.2", "to": "R2.2"}])
    assert result["ok"] is True and result["written"] is True, result            # the guard is what refused it above
    where = {n: name for name, nodes in _nets(sch).items() for n in nodes}
    assert where[("R1", "2")] == where[("R2", "2")]


def test_a_pin_in_the_way_is_named_and_the_call_is_refused(tmp_path, tools):
    sch = _project(tmp_path, tools, [_r("R1", 50.8, 50.8), _r("R2", 50.8, 87.63), _r("R3", 50.8, 69.85)])
    # R1.2 at (50.8, 54.61) to R2.1 at (50.8, 83.82): R3 stands between with pins at 66.04 and 73.66 on the same line
    before = _bytes(sch)
    result = tools["connect_pins"](str(sch), [{"from": "R1.2", "to": "R2.1"}])
    assert result["ok"] is False and result["code"] == "no_clear_route", result
    assert "R3.1" in result["reason"] or "R3.2" in result["reason"]
    assert {b["what"] for b in result["blockers"]} >= {"pin R3.1", "pin R3.2"}
    assert _bytes(sch) == before


def test_pins_facing_the_wrong_way_for_a_short_path_give_no_route_and_via_is_the_way_out(tmp_path, tools):
    sch = _project(tmp_path, tools, [_r("R1", 50.8, 50.8), _r("R3", 101.6, 50.8, 90)])
    result = tools["connect_pins"](str(sch), [{"from": "R3.1", "to": "R1.1"}])
    assert result["ok"] is False and result["code"] == "no_route", result
    via = tools["connect_pins"](str(sch), [{"from": "R3.1", "to": "R1.1", "via": [[97.79, 41.91], [50.8, 41.91]]}])
    assert via["ok"] is True, via
    _groups(sch, [["R3.1", "R1.1"], ["R1.2"], ["R3.2"]])
    bad = tools["connect_pins"](str(sch), [{"from": "R3.2", "to": "R1.2", "via": [[110.49, 60.96]]}])
    assert bad["ok"] is False and bad["code"] == "via_not_orthogonal", bad


def test_pin_resolution_refusals(tmp_path, tools):
    specs = [_r("R1", 50.8, 50.8), _r("R2", 76.2, 50.8),
             {"lib_id": "Amplifier_Operational:LM324", "x": 127, "y": 101.6, "ref": "U1", "value": "LM324", "unit": 1},
             {"lib_id": "Amplifier_Operational:LM324", "x": 167.64, "y": 101.6, "ref": "U1", "value": "LM324", "unit": 2},
             _r("R?", 25.4, 25.4)]
    sch = _project(tmp_path, tools, specs)
    before = _bytes(sch)

    def call(a, b, **kw):
        return tools["connect_pins"](str(sch), [{"from": a, "to": b, **kw}])

    assert call("R1.1", "R9.1")["code"] == "not_found"
    missing = call("R1.1", "R2.7")
    assert missing["code"] == "pin_not_found" and "1 (" in missing["reason"], missing
    ambiguous = call({"ref": "U1", "pin": "+"}, "R1.1")
    assert ambiguous["code"] == "pin_ambiguous" and {c["unit"] for c in ambiguous["candidates"]} == {1, 2}, ambiguous
    assert call({"ref": "U1", "pin": "+", "unit": 1}, "R1.1", via=[[0, 0]])["code"] != "pin_ambiguous"
    assert call({"ref": "U1", "pin": "+", "unit": 3}, "R1.1")["code"] == "pin_not_found"
    assert call("R1.1", "R1.1")["code"] == "invalid_spec"
    assert call("R1", "R2.1")["code"] == "invalid_spec"
    assert call({"ref": "R1", "uuid": "x", "pin": "1"}, "R2.1")["code"] == "invalid_spec"
    assert call("R1.1", "R2.1", color="red")["code"] == "invalid_spec"
    assert call("R?.1", "R2.1")["code"] == "unannotated_symbol"
    assert tools["connect_pins"](str(sch), [])["code"] == "invalid_spec"
    assert tools["connect_pins"](str(sch), [{"from": "R1.1", "to": "R2.1"}], grid=0)["code"] == "invalid_spec"
    assert tools["connect_pins"]("/no/such.kicad_sch", [{"from": "R1.1", "to": "R2.1"}])["code"] == "file_not_found"
    assert _bytes(sch) == before


# --------------------------------------------------------------------------- the rest of the contract


def test_junction_candidates_name_a_point_where_three_things_meet(tmp_path, tools):
    sch = _project(tmp_path, tools, [_r("R1", 50.8, 50.8), _r("R2", 76.2, 50.8), _r("R3", 101.6, 50.8)])
    result = tools["connect_pins"](str(sch), [{"from": "R1.2", "to": "R2.2"}, {"from": "R1.2", "to": "R3.2"}])
    assert result["ok"] is True, result
    assert result["junction_candidates"] == [[76.2, 55.88]], result["junction_candidates"]


def test_the_netlist_self_check_fires_on_a_wire_that_misses_its_pin(tmp_path, tools, monkeypatch):
    sch = _project(tmp_path, tools, [_r("R1", 50.8, 50.8), _r("R2", 76.2, 50.8)])
    real = pin_wiring.wire_node

    def off(a, b):
        return real(a, (b[0] + 0.254, b[1]))

    monkeypatch.setattr(pin_wiring, "wire_node", off)
    before = _bytes(sch)
    result = tools["connect_pins"](str(sch), [{"from": "R1.1", "to": "R2.1"}], allow_connectivity_change=True)
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["pairs"], result
    monkeypatch.undo()
    assert _bytes(sch) == before


def test_connect_pins_corrupted_write_is_refused(tmp_path, tools, monkeypatch):
    sch = _project(tmp_path, tools, [_r("R1", 50.8, 50.8), _r("R2", 76.2, 50.8)])
    real = write_layer.load
    before = _bytes(sch)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = tools["connect_pins"](str(sch), [{"from": "R1.1", "to": "R2.1"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert _bytes(sch) == before


def test_the_staged_check_fires_when_the_tool_adds_a_node_it_did_not_report(tmp_path, tools, monkeypatch):
    sch = _project(tmp_path, tools, [_r("R1", 50.8, 50.8), _r("R2", 76.2, 50.8)])
    real = sheet_editing.Outcome

    class Sink(set):
        def add(self, item):  # the tool reports nothing it added
            return None

    class Quiet(real):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.added = Sink()

    monkeypatch.setattr(sheet_editing, "Outcome", Quiet)
    before = _bytes(sch)
    result = tools["connect_pins"](str(sch), [{"from": "R1.1", "to": "R2.1"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and "is new" in result["reason"], result
    monkeypatch.undo()
    assert _bytes(sch) == before


def test_connect_pins_is_registered_as_a_writing_tool():
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import schematic as schematic_toolset

    mcp = MCPServer("test")
    names = schematic_toolset.build(mcp)
    tool = next(t for t in mcp._tool_manager.list_tools() if t.name == "connect_pins")  # type: ignore[attr-defined]
    assert "connect_pins" in names and tool.annotations.read_only_hint is False
    assert "file_open_in_kicad" in tool.description and "pin_ambiguous" in tool.description


def test_the_description_names_the_side_by_side_case_where_via_is_the_way(tmp_path, tools):
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import schematic as schematic_toolset

    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    tool = next(t for t in mcp._tool_manager.list_tools() if t.name == "connect_pins")  # type: ignore[attr-defined]
    assert "side by side" in tool.description and "no_route" in tool.description and "via" in tool.description


# --------------------------------------------------------------------------- review round: asked per spec, snap false, connectors, wire guards


def test_blockers_report_a_wire_lying_along_a_segment_with_both_ends_beyond_it():
    """Only the overlap check sees this: the wire's ends lie off the segment and the segment's corners are the exempt
    pin points. Planning trims a covering wire attached at a pin before it asks, so this is the direct check."""
    world = pin_wiring.World.__new__(pin_wiring.World)
    world.connectors = []
    world.wires = [("w1", (50.8, 40.64), (50.8, 86.36))]
    found = world.blockers([(50.8, 54.61), (50.8, 72.39)], (50.8, 54.61), (50.8, 72.39))
    assert [item["type"] for item in found] == ["wire_overlap"], found


# --------------------------------------------------------------------------- issue 102 follow-ups: land and snap


def test_land_takes_the_nearest_connector_not_the_first():
    got, how = pin_wiring.land((10.0, 10.0), [(10.009, 10.0), (10.002, 10.0)], 1.27, True)
    assert (got, how) == ((10.002, 10.0), "pin")


def test_the_alignment_warning_with_the_default_route_matches_a_small_jog(tmp_path, tools):
    sch = _project(tmp_path, tools, [_r("R9", 60.0, 120.0)])
    assert tools["add_labels"](str(sch), [{"kind": "label", "x": 100.5, "y": 50.2, "text": "A", "snap": False},
                                          {"kind": "label", "x": 100.51, "y": 80.0, "text": "B", "snap": False}])["status"] == "ok"
    result = tools["add_wires"](str(sch), [{"p1": [100.504, 50.2], "p2": [100.504, 80.0]}])
    assert result["status"] == "ok", result
    assert result["warnings"] and "not axis-aligned" in result["warnings"][0] and "jog" in result["warnings"][0], result
    xs = {round(pt[0], 3) for ws in _wire_ends(sch) for pt in ws}
    assert xs == {100.5, 100.51} and len([w for w in _wire_ends(sch) for _ in w[1:]]) > 1, _wire_ends(sch)
