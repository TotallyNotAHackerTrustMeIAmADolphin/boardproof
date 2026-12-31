"""Issue 376: a conditioned or layer-limited custom rule that the placement and collision checks do
not apply names the findings it may change (``may_be_overridden_by``); those findings are counted
as ``rule_dependent_count``, never as plain collisions, and never dropped."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import write_layer
from boardproof.toolsets import verification

BIG = {"clearance_mm": 5.0, "courtyard_margin_mm": 5.0}
# finding kinds a clearance or hole_clearance rule cannot change (issue 387)
COPPER_PROOF = {"courtyard_overlap", "edge_clearance", "hole_to_hole", "silkscreen_pad"}
TOOLS = [("pcb_check_collisions", "collision_count"), ("pcb_check_placement", "violation_count")]

NPTH_LOOSENS = (
    "(version 1)\n"
    '(rule "pegs"\n\t(condition "A.Type == \'NPTH pad\' && B.Type == \'NPTH pad\'")\n'
    "\t(constraint hole_clearance (min 0mm)))\n"
)
NEVER_MATCHES = (
    "(version 1)\n"
    '(rule "nobody"\n\t(condition "A.NetName == \'NO_SUCH_NET_376\'")\n\t(constraint clearance (min 0.01mm)))\n'
)
LAYER_RULE = (
    "(version 1)\n"
    # its condition never matches a net, so only the layer makes it touch the findings
    '(rule "outer"\n\t(layer outer)\n\t(condition "A.NetName == \'NO_SUCH_NET_376\'")\n\t(constraint clearance (min 0.01mm)))\n'
)


@pytest.fixture
def mcp() -> MCPServer:
    server = MCPServer("test")
    verification.build(server)
    return server


async def _call(mcp: MCPServer, name: str, **kwargs) -> dict:
    result = await mcp.call_tool(name, kwargs)
    out = json.loads(result.content[0].text)
    if "full_lists" in out:  # issue 868: a long answer names the file with the complete one
        return json.loads(Path(out["full_lists"]["path"]).read_text("utf-8"))
    return out


def _demo(kicad_demo, rules: str | None):
    pcb = kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"
    if rules is not None:  # the test-local .kicad_dru under tmp_path, the tolerated exception of P2
        write_layer.save_bytes(rules.encode("utf-8"), pcb.with_suffix(".kicad_dru"), verify=lambda _p: None)
    return pcb


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "count"), TOOLS)
async def test_an_item_type_rule_makes_findings_rule_dependent(mcp, kicad_demo, tool, count) -> None:
    out = await _call(mcp, tool, pcb_path=str(_demo(kicad_demo, NPTH_LOOSENS)), detail=True, **BIG)
    assert out["rule_dependent_count"] > 0
    # the condition names an item type: every finding a hole_clearance rule can change may change (issue 387)
    assert set(out["counts_by_kind"]) <= COPPER_PROOF
    assert len(out["rule_dependent"]) == out["rule_dependent_count"]
    assert all(f["may_be_overridden_by"] == ["pegs"] for f in out["rule_dependent"])


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "count"), TOOLS)
async def test_without_rules_file_nothing_is_rule_dependent(mcp, kicad_demo, tool, count) -> None:
    out = await _call(mcp, tool, pcb_path=str(_demo(kicad_demo, None)), **BIG)
    assert out[count] > 0
    assert out["rule_dependent_count"] == 0
    assert out["rule_dependent"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "count"), TOOLS)
async def test_a_rule_that_never_matches_changes_nothing(mcp, kicad_demo, tool, count) -> None:
    plain = await _call(mcp, tool, pcb_path=str(_demo(kicad_demo, None)), **BIG)
    out = await _call(mcp, tool, pcb_path=str(_demo(kicad_demo, NEVER_MATCHES)), detail=True, **BIG)
    assert out["rule_dependent_count"] == 0, [(f["type"], f["components"]) for f in out["rule_dependent"]]
    assert out[count] == plain[count]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "count"), TOOLS)
async def test_a_layer_rule_touches_every_finding(mcp, kicad_demo, tool, count) -> None:
    out = await _call(mcp, tool, pcb_path=str(_demo(kicad_demo, LAYER_RULE)), **BIG)
    assert set(out["counts_by_kind"]) <= COPPER_PROOF  # only kinds a clearance rule cannot change stay
    assert out["rule_dependent_count"] > 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "count"), TOOLS)
async def test_nets_unknown_every_finding_gets_the_list(mcp, kicad_demo, tool, count) -> None:
    pcb = _demo(kicad_demo, NEVER_MATCHES)
    pcb.with_suffix(".kicad_pro").unlink()  # net classes unreadable: the nets a condition sees are unknown
    out = await _call(mcp, tool, pcb_path=str(pcb), detail=True, **BIG)
    assert set(out["counts_by_kind"]) <= COPPER_PROOF  # only kinds a clearance rule cannot change stay
    assert out["rule_dependent_count"] > 0
    assert all(f["may_be_overridden_by"] == ["nobody"] for f in out["rule_dependent"])


@pytest.mark.asyncio
async def test_proposed_placements_name_rule_dependent_collisions(mcp, kicad_demo) -> None:
    pcb = _demo(kicad_demo, NPTH_LOOSENS)
    stacked = {"R1": [100.0, 100.0, 0.0], "R2": [100.0, 100.0, 0.0]}
    out = await _call(mcp, "pcb_validate_proposed_placements", pcb_path=str(pcb), placements=stacked)
    assert out["rule_dependent_count"] > 0
    assert out["collision_count"] == 0
    assert all(c["may_be_overridden_by"] == ["pegs"] for c in out["rule_dependent"])


@pytest.mark.asyncio
async def test_proposed_placements_without_rules_are_unchanged(mcp, kicad_demo) -> None:
    pcb = _demo(kicad_demo, None)
    stacked = {"R1": [100.0, 100.0, 0.0], "R2": [100.0, 100.0, 0.0]}
    out = await _call(mcp, "pcb_validate_proposed_placements", pcb_path=str(pcb), placements=stacked)
    assert out["collision_count"] > 0
    assert out["rule_dependent_count"] == 0


TWO_RULES = (
    "(version 1)\n"
    '(rule "zeta"\n\t(condition "A.Type == \'NPTH pad\'")\n'
    "\t(constraint hole_clearance (min 0mm))\n\t(constraint clearance (min 0mm)))\n"
    '(rule "alpha"\n\t(condition "A.Type == \'NPTH pad\'")\n\t(constraint clearance (min 0mm)))\n'
)
GND_ONLY = (
    "(version 1)\n"
    '(rule "gnd"\n\t(condition "A.NetName == \'GND\' && B.NetName == \'GND\'")\n\t(constraint clearance (min 0.01mm)))\n'
)


@pytest.mark.asyncio
async def test_two_rules_keep_file_order_without_duplicates(mcp, kicad_demo) -> None:
    out = await _call(mcp, "pcb_check_collisions", pcb_path=str(_demo(kicad_demo, TWO_RULES)), detail=True, **BIG)
    assert out["rule_dependent_count"] > 0
    assert all(f["may_be_overridden_by"] == ["zeta", "alpha"] for f in out["rule_dependent"])


@pytest.mark.asyncio
async def test_a_matching_net_condition_splits_the_findings(mcp, kicad_demo) -> None:
    plain = await _call(mcp, "pcb_check_collisions", pcb_path=str(_demo(kicad_demo, None)), **BIG)
    out = await _call(mcp, "pcb_check_collisions", pcb_path=str(_demo(kicad_demo, GND_ONLY)), detail=True, **BIG)
    assert 0 < out["rule_dependent_count"] < plain["collision_count"]
    assert out["collision_count"] + out["rule_dependent_count"] == plain["collision_count"]
    assert all(f["may_be_overridden_by"] == ["gnd"] for f in out["rule_dependent"])


def test_a_footprint_without_pads_has_unknown_nets(kicad_demo) -> None:
    from types import SimpleNamespace

    pcb = _demo(kicad_demo, None)
    board = SimpleNamespace(footprints=[SimpleNamespace(reference="H1", pads=[]),
                                        SimpleNamespace(reference="H2", pads=[])])
    rule = {"name": "nobody", "condition": "A.NetName == 'NO_SUCH_NET_376'", "layer": None}
    finding = {"type": "courtyard_overlap", "components": ["H1", "H2"]}
    plain, dependent = verification._split_rule_dependent(
        [finding], lambda f: f["components"], [rule], board, pcb)
    assert plain == []
    assert dependent == [{**finding, "may_be_overridden_by": ["nobody"]}]


def _pair(kicad_demo, rule: dict, kind: str, net: str = "GND"):
    """One finding of ``kind`` between two footprints whose only pad net is ``net``."""
    from types import SimpleNamespace

    pad = SimpleNamespace(net_name=net)
    board = SimpleNamespace(footprints=[SimpleNamespace(reference="U1", pads=[pad]),
                                        SimpleNamespace(reference="U2", pads=[pad])])
    finding = {"type": kind, "components": ["U1", "U2"]}
    return verification._split_rule_dependent(
        [finding], lambda f: f["components"], [rule], board, _demo(kicad_demo, None))


def test_a_negated_net_condition_on_a_courtyard_rule_is_rule_dependent(kicad_demo) -> None:
    # KiCad: a footprint's NetName is undefined, so == is false and !(...) holds (issue 387)
    rule = {"name": "notgnd", "condition": "!(A.NetName == 'GND')", "constraint_type": "courtyard_clearance",
            "layer": None}
    plain, dependent = _pair(kicad_demo, rule, "courtyard_overlap")
    assert plain == [] and dependent[0]["may_be_overridden_by"] == ["notgnd"]


def test_a_positive_net_condition_on_a_courtyard_rule_fails_closed(kicad_demo) -> None:
    rule = {"name": "vcc", "condition": "B.NetName == 'VCC'", "constraint_type": "courtyard_clearance", "layer": None}
    plain, dependent = _pair(kicad_demo, rule, "courtyard_overlap")
    assert plain == [] and dependent[0]["may_be_overridden_by"] == ["vcc"]


@pytest.mark.parametrize("condition", ["A.hasNetclass('HV')", "b.HASNETCLASS('HV')"])
def test_a_has_netclass_call_on_a_courtyard_rule_fails_closed(kicad_demo, condition) -> None:
    # KiCad's hasNetclass gives 0 for a footprint, which is not a connected item (issue 387 review)
    rule = {"name": "hv", "condition": condition, "constraint_type": "courtyard_clearance", "layer": None}
    plain, dependent = _pair(kicad_demo, rule, "courtyard_overlap")
    assert plain == [] and dependent[0]["may_be_overridden_by"] == ["hv"]


def test_a_silk_rule_does_not_move_copper_clearance_findings(kicad_demo) -> None:
    rule = {"name": "silk", "condition": "A.NetName == 'GND'", "constraint_type": "silk_clearance", "layer": "F.SilkS"}
    plain, dependent = _pair(kicad_demo, rule, "pad_clearance")
    assert dependent == [] and len(plain) == 1


def test_a_clearance_rule_still_moves_copper_clearance_findings(kicad_demo) -> None:
    rule = {"name": "gnd", "condition": "A.NetName == 'GND'", "constraint_type": "clearance", "layer": None}
    plain, dependent = _pair(kicad_demo, rule, "pad_clearance")
    assert plain == [] and dependent[0]["may_be_overridden_by"] == ["gnd"]


def test_an_unknown_finding_kind_is_touched_by_any_rule_type(kicad_demo) -> None:
    rule = {"name": "silk", "condition": None, "constraint_type": "silk_clearance", "layer": "F.SilkS"}
    plain, dependent = _pair(kicad_demo, rule, "off_board")
    assert plain == [] and dependent[0]["may_be_overridden_by"] == ["silk"]
