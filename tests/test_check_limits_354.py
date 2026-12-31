"""Issue 354: default limits of the placement checks come from the Default net class and the
board setup, never from a conditioned custom rule; findings are grouped and the list is capped."""

from __future__ import annotations

import json
from pathlib import Path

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


def _whole(out: dict) -> dict:
    """The complete answer: ``out`` itself, or the file a short one names (issue 868)."""
    return json.loads(Path(out["full_lists"]["path"]).read_text("utf-8")) if "full_lists" in out else out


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


@pytest.mark.asyncio
async def test_collisions_take_edge_clearance_and_default_to_the_board_setup(mcp, kicad_demo) -> None:
    pcb = kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"
    out = await _call(mcp, "pcb_check_collisions", pcb_path=str(pcb), edge_clearance_mm=0.123)
    assert out["rules_applied"]["edge_clearance_mm"] == {"value_mm": 0.123, "source": "explicit_argument"}
    board = read_board_design_rules(pcb)
    own = board["project_rules_raw"].get("min_copper_edge_clearance")
    out = await _call(mcp, "pcb_check_collisions", pcb_path=str(pcb))
    edge = out["rules_applied"]["edge_clearance_mm"]
    if own and own > 0:
        assert edge == {"value_mm": pytest.approx(own), "source": "board_project_rules"}
    else:
        assert edge["source"] == "builtin_default"


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "items"), [("pcb_check_collisions", "collisions"), ("pcb_check_placement", "violations")])
async def test_many_findings_stay_bounded_and_detail_lists_all(mcp, kicad_demo, tool, items) -> None:
    pcb = kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"
    big = {"clearance_mm": 5.0, "courtyard_margin_mm": 5.0}
    out = await _call(mcp, tool, pcb_path=str(pcb), **big)
    total = out["collision_count" if items == "collisions" else "violation_count"]
    assert total > verification.FINDINGS_CAP
    assert sum(row["count"] for row in out["finding_kinds"] if row["list"] == items) == total  # issue 868
    assert sum(out["counts_by_kind"].values()) == total
    assert len(json.dumps(out)) < 10_000
    full = _whole(await _call(mcp, tool, pcb_path=str(pcb), detail=True, **big))
    assert len(full[items]) == total and full["truncated"] is False


def test_layer_limited_rule_is_named_and_not_board_wide() -> None:
    rule = {"name": "Outer", "constraint_type": "clearance", "min_mm": 2.0, "condition": None,
            "layer": "outer", "canonical_rule": ["clearance_mm"]}
    board = {"project_rules_raw": {"min_clearance": 0.2}, "netclasses": [], "custom_rules": [rule]}
    out = verification._check_board_rules(board)
    assert out["effective_rules"]["clearance_mm"]["value_mm"] == 0.2
    assert [e["name"] for e in out["not_applied"]] == ["Outer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["pcb_check_collisions", "pcb_check_placement", "pcb_validate_proposed_placements"])
async def test_every_resolved_limit_reaches_the_checker(mcp, kicad_demo, monkeypatch, tool) -> None:
    from kicad_tools.placement import PlacementAnalyzer

    seen: list = []
    real = PlacementAnalyzer._find_conflicts_internal

    def spy(self, rules):
        seen.append(rules)
        return real(self, rules)

    monkeypatch.setattr(PlacementAnalyzer, "_find_conflicts_internal", spy)
    pcb = kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"
    validate = tool == "pcb_validate_proposed_placements"
    extra = {"placements": {}} if validate else {"edge_clearance_mm": 0.123}
    out = await _call(mcp, tool, pcb_path=str(pcb), **extra)
    rules = {k: v["value_mm"] for k, v in out["rules_applied"].items()}
    assert validate or rules["edge_clearance_mm"] == 0.123
    [used] = seen
    assert (used.min_pad_clearance, used.courtyard_margin, used.min_edge_clearance, used.min_hole_to_hole) == (
        rules["clearance_mm"], rules["courtyard_margin_mm"], rules["edge_clearance_mm"], rules["hole_to_hole_mm"])


@pytest.mark.asyncio
async def test_left_out_rules_are_named(mcp, kicad_demo) -> None:
    pcb = _demo_with_big_rules(kicad_demo)
    out = _whole(await _call(mcp, "pcb_check_collisions", pcb_path=str(pcb)))
    names = {(e["source"], e["name"], e["kind"], e["value_mm"]) for e in out["not_applied"]}
    assert ("board_custom_rule", "Mains", "clearance", 3.0) in names
    assert ("board_custom_rule", "SELV", "courtyard_clearance", 8.0) in names
    assert out["not_applied_count"] == len(out["not_applied"])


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


@pytest.mark.asyncio
async def test_collisions_read_one_tree_for_the_three_raw_checks(mcp, kicad_demo, monkeypatch) -> None:
    pcb = kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"  # issue 877
    reads = []
    real = write_layer.load
    monkeypatch.setattr(write_layer, "load", lambda p: reads.append(real(p)) or reads[-1])
    out = await _call(mcp, "pcb_check_collisions", pcb_path=str(pcb))
    assert len(reads) == 1 and reads[0].to_string() == real(pcb).to_string()
    assert {out[k]["status"] for k in ("silk_overlaps", "silk_edge", "copper_edge")} <= {"complete", "partial"}
