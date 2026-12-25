"""Issue 354: default limits of the placement checks come from the Default net class and the
board setup, never from a conditioned custom rule; findings are grouped and the list is capped."""

from __future__ import annotations

import json

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import write_layer
from boardproof.manufacturing_profiles.board_rules import read_board_design_rules
from boardproof.toolsets import verification

BIG_CONDITIONED = (
    "(version 1)\n"
    '(rule "Mains"\n\t(condition "A.NetClass == \'Mains\'")\n\t(constraint clearance (min 3mm)))\n'
    '(rule "SELV"\n\t(condition "A.NetClass == \'Mains\'")\n\t(constraint courtyard_clearance (min 8mm)))\n'
    '(rule "Edge"\n\t(condition "A.NetClass == \'Mains\'")\n\t(constraint edge_clearance (min 5mm)))\n'
)


@pytest.fixture
def mcp() -> MCPServer:
    server = MCPServer("test")
    verification.build(server)
    return server


async def _call(mcp: MCPServer, name: str, **kwargs) -> dict:
    result = await mcp.call_tool(name, kwargs)
    return json.loads(result.content[0].text)


def _demo_with_big_rules(kicad_demo):
    pcb = kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"
    # the test-local .kicad_dru under tmp_path, the tolerated exception of P2
    write_layer.save_bytes(BIG_CONDITIONED.encode("utf-8"), pcb.with_suffix(".kicad_dru"), verify=lambda _p: None)
    return pcb


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["pcb_check_collisions", "pcb_check_placement"])
async def test_conditioned_custom_rule_never_becomes_the_default(mcp, kicad_demo, tool) -> None:
    pcb = _demo_with_big_rules(kicad_demo)
    board = read_board_design_rules(pcb)
    default = next(nc for nc in board["netclasses"] if nc["name"] == "Default")["clearance_mm"]
    out = await _call(mcp, tool, pcb_path=str(pcb))
    applied = out["rules_applied"]
    assert applied["clearance_mm"]["value_mm"] < 3.0
    assert applied["clearance_mm"]["value_mm"] >= default
    assert not applied["clearance_mm"]["source"].startswith("board_custom_rule")
    assert applied["courtyard_margin_mm"]["value_mm"] < 8.0
    assert applied["edge_clearance_mm"]["value_mm"] < 5.0
    assert {"clearance_mm", "courtyard_margin_mm", "edge_clearance_mm", "hole_to_hole_mm"} <= applied.keys()
    assert all(entry["source"] for entry in applied.values())


def test_layer_limited_rule_is_named_and_not_board_wide() -> None:
    rule = {"name": "Outer", "constraint_type": "clearance", "min_mm": 2.0, "condition": None,
            "layer": "outer", "canonical_rule": ["clearance_mm"]}
    board = {"project_rules_raw": {"min_clearance": 0.2}, "netclasses": [], "custom_rules": [rule]}
    out = verification._check_board_rules(board)
    assert out["effective_rules"]["clearance_mm"]["value_mm"] == 0.2
    assert [e["name"] for e in out["not_applied"]] == ["Outer"]


def test_default_class_wins_over_a_tighter_class_and_wider_classes_are_named() -> None:
    board = {
        "project_rules_raw": {"min_clearance": 0.0},
        "netclasses": [
            {"name": "Tight", "clearance_mm": 0.1},
            {"name": "Default", "clearance_mm": 0.2},
            {"name": "HV", "clearance_mm": 1.0},
        ],
        "custom_rules": [],
    }
    out = verification._check_board_rules(board)
    assert out["effective_rules"]["clearance_mm"]["value_mm"] == 0.2
    assert out["effective_rules"]["clearance_mm"]["source"] == "board_netclass:Default"
    assert [e["name"] for e in out["not_applied"]] == ["HV"]
