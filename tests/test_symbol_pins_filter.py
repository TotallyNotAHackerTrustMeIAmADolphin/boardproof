"""get_symbol_pins: the with_connection filter, the compact mode and the short default (GitHub issue 268).

A pin is "attached" when a wire end, a wire span, a junction or a label (local, global, hierarchical)
sits on its point; the geometry is the raw ``(at ...)`` maths of ``sheet_editing.pin_positions``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset


def _tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture(scope="module")
def tools() -> dict:
    return _tools()


def _wire(p1, p2):
    return {"p1": list(p1), "p2": list(p2), "route": "direct", "snap": False}


@pytest.fixture
def sch(tmp_path, tools) -> Path:
    """R1 (50.8,50.8): pin 1 a wire END, pin 2 a label. R2 (76.2,50.8): pin 1 a junction, pin 2 nothing.
    R3 (101.6,50.8): a wire runs OVER pin 1 (span, no end there), pin 2 nothing. R4 turned 90 and mirrored
    about y (127,50.8): pin 1 a wire end. GND power symbol (152.4,76.2): its hidden pin a wire end.
    U1 LM324 units 1 and 2: unit 2 pin 7 (output) a global label, nothing on unit 1."""
    made = project_toolset._project_create(str(tmp_path / "p"), "p")
    path = Path(made["schematic_path"])
    assert tools["add_symbols"](str(path), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"},
        {"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2", "value": "1k"},
        {"lib_id": "Device:R", "x": 101.6, "y": 50.8, "ref": "R3", "value": "1k"},
        {"lib_id": "Device:R", "x": 127.0, "y": 50.8, "ref": "R4", "value": "1k", "rotation": 90},
        {"lib_id": "power:GND", "x": 152.4, "y": 76.2, "ref": "#PWR01", "value": "GND"},
        {"lib_id": "Amplifier_Operational:LM324", "x": 50.8, "y": 101.6, "ref": "U1", "value": "LM324", "unit": 1},
        {"lib_id": "Amplifier_Operational:LM324", "x": 101.6, "y": 101.6, "ref": "U1", "value": "LM324", "unit": 2},
    ])["status"] == "ok"
    root = write_layer.load(path)
    r4 = next(c for c in root.children if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == "R4")
    at = r4.find_children("at")[0]
    r4.children.insert(r4.children.index(at) + 1, write_layer.SExp.list("mirror", write_layer.symbol("y")))
    write_layer.save(root, path)
    pins = {(e["reference"], e["unit"], p["number"]): (p["x"], p["y"])
            for e in tools["get_symbol_pins"](str(path), ["*"])["symbols"] for p in e["pins"]}
    assert tools["add_wires"](str(path), [
        _wire((pins["R1", 1, "1"][0], pins["R1", 1, "1"][1]), (50.8, 40.64)),  # end on R1.1
        _wire((101.6, 40.64), (101.6, 53.0)),  # runs over R3.1 (46.99), ends short of R3.2 (54.61)
        _wire(pins["R4", 1, "1"], (pins["R4", 1, "1"][0], pins["R4", 1, "1"][1] - 5.08)),
        _wire(pins["#PWR01", 1, "1"], (152.4, 66.04)),
    ])["status"] == "ok"
    assert tools["add_labels"](str(path), [
        {"kind": "label", "x": pins["R1", 1, "2"][0], "y": pins["R1", 1, "2"][1], "text": "NETX", "snap": False, "stub": False},
        {"kind": "global", "x": pins["U1", 2, "7"][0], "y": pins["U1", 2, "7"][1], "text": "OUT", "snap": False, "stub": False},
    ])["status"] == "ok"
    assert tools["add_junctions"](str(path), [list(pins["R2", 1, "1"])])["status"] == "ok"
    return path


@pytest.fixture
def big(tmp_path, tools) -> Path:
    made = project_toolset._project_create(str(tmp_path / "big"), "big")
    path = Path(made["schematic_path"])
    specs = [{"lib_id": "Device:R", "x": 12.7 + 12.7 * (i % 10), "y": 25.4 + 15.24 * (i // 10), "ref": f"R{i + 1}", "value": "1k"}
             for i in range(30)]
    assert tools["add_symbols"](str(path), specs)["status"] == "ok"
    return path


def test_the_filter_applies_before_the_cut(big, tools):
    got = tools["get_symbol_pins"](str(big), ["R*"], with_connection=True)
    assert got["symbols"] == [] and got["count"] == 0 and "symbols_truncated" not in got


def test_an_unreadable_wire_makes_unattached_pins_not_measured(sch, tools):
    root = write_layer.load(sch)
    wire = next(c for c in root.children if not c.is_atom and c.name == "wire")
    wire.children[:] = [c for c in wire.children if c.is_atom or c.name != "pts"]
    write_layer.save(root, sch)
    got = tools["get_symbol_pins"](str(sch), ["R2"], with_connection=True)
    assert got["not_measured"]["unreadable_items"] == 1
    assert {p["number"]: p["attached"] for p in got["symbols"][0]["pins"]} == {"1": ["junction"], "2": "not_measured"}


def test_the_description_and_the_skill_name_the_new_parameters_without_claim_words():
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    tool = next(t for t in mcp._tool_manager.list_tools() if t.name == "get_symbol_pins")  # type: ignore[attr-defined]
    text = tool.description
    for phrase in ("with_connection", "compact", "detail=true", "first 20", "wire, junction or label"):
        assert phrase in text, phrase
    skill = Path(__file__).resolve().parents[1].joinpath(".claude/skills/kicad-schematic/SKILL.md").read_text(encoding="utf-8")
    assert "with_connection" in skill and "compact" in skill
    schema = json.dumps(tool.parameters)
    assert "with_connection" in schema and "compact" in schema and "detail" in schema
