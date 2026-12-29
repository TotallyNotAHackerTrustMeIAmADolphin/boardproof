"""Guard test for routing inspection finder discovery (issue 535).

Ensures that:
- Every routing inspection finder (in ``verification``, plus ``report_zone_corners``
  in ``routing`` and ``check_changed_copper`` in ``verification``) is named in
  both ``.claude/skills/kicad-route-finishing/SKILL.md`` and ``docs/wiki/routing.md``.
- Every tool name cited in the ``Inspecting a routing (in order)`` section of
  ``docs/wiki/routing.md`` and item 3b of ``.claude/skills/kicad-pcb/SKILL.md``
  exists as a registered MCP tool.
- ``.claude/skills/kicad-pcb/SKILL.md`` points agents to ``kicad-route-finishing``
  and ``docs/wiki/routing.md``.
"""

from __future__ import annotations

import re
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from boardproof.toolsets import diagnostics, placement, routing, verification

ROOT = Path(__file__).parent.parent
ROUTE_FINISHING_SKILL = ROOT / ".claude" / "skills" / "kicad-route-finishing" / "SKILL.md"
PCB_SKILL = ROOT / ".claude" / "skills" / "kicad-pcb" / "SKILL.md"
ROUTING_WIKI = ROOT / "docs" / "wiki" / "routing.md"

# Verification finders/reports that are NOT routing-cleanup inspection finders
# (schematic-only, rules-file-only, net-class setup heuristic, or resistance calculator).
_NON_ROUTING_VERIFICATION_TOOLS = frozenset({
    "find_floating_connections",
    "find_default_class_power_nets",
    "compare_spice_netlist",
    "compare_custom_rules",
    "report_copper_resistance",
})

_EXTRA_ROUTING_FINDERS = frozenset({
    "check_changed_copper",
    "check_ground_copper_paths",
    "report_zone_corners",
})

# Non-tool snake_case tokens that appear in backticks inside the wiki/skill prose.
_NON_TOOL_TOKENS = frozenset({
    "all_joints",
    "dead_end_in_pad",
    "fully_covered",
    "min_track_width",
    "near_miss",
    "off_angle",
    "parallel_overlap",
    "pcb_path",
    "short_at_node",
    "short_off_angle",
    "straight_piece",
    "t_end",
    "target_pitch_mm",
    "uneven_pitch",
    "zero_length",
})


def _registered_tools() -> dict[str, set[str]]:
    by_toolset: dict[str, set[str]] = {}
    for name, mod in (
        ("verification", verification),
        ("routing", routing),
        ("placement", placement),
        ("diagnostics", diagnostics),
    ):
        mcp = MCPServer(f"test-{name}")
        by_toolset[name] = set(mod.build(mcp))
    by_toolset["core"] = {"verify_board"}
    return by_toolset


def verification_description(name: str) -> str:
    mcp = MCPServer("test-description")
    verification.build(mcp)
    return mcp._tool_manager.get_tool(name).description


def _routing_finders(tools: dict[str, set[str]]) -> set[str]:
    found = {
        name
        for name in tools["verification"]
        if name.startswith(("find_", "report_", "compare_"))
        and name not in _NON_ROUTING_VERIFICATION_TOOLS
    }
    found |= {name for name in tools["routing"] if name.startswith("report_")}
    found |= {name for name in _EXTRA_ROUTING_FINDERS if name in (tools["verification"] | tools["routing"])}
    return found


def _wiki_inspection_section(text: str) -> str:
    marker = "## Inspecting a routing (in order)"
    assert marker in text, f"missing {marker!r} in {ROUTING_WIKI}"
    rest = text.split(marker, 1)[1]
    return rest.split("\n## ", 1)[0]


def _pcb_skill_3b_section(text: str) -> str:
    marker = "3b. **Inspecting or finishing a routing"
    assert marker in text, f"missing {marker!r} in {PCB_SKILL}"
    rest = text.split(marker, 1)[1]
    return rest.split("\n\n4. ", 1)[0]


def _cited_tool_names(section: str) -> set[str]:
    return {
        tok
        for tok in re.findall(r"`([a-z][a-z0-9_]+)`", section)
        if "_" in tok and tok not in _NON_TOOL_TOKENS
    }


def test_every_routing_finder_is_listed_in_skill_and_wiki() -> None:
    tools = _registered_tools()
    finders = _routing_finders(tools)
    assert "report_zone_corners" in finders
    assert "check_changed_copper" in finders
    assert "report_copper_width" in finders

    skill_text = ROUTE_FINISHING_SKILL.read_text(encoding="utf-8")
    wiki_section = _wiki_inspection_section(ROUTING_WIKI.read_text(encoding="utf-8"))

    missing_skill = sorted(f for f in finders if f"`{f}`" not in skill_text)
    missing_wiki = sorted(f for f in finders if f"`{f}`" not in wiki_section)

    assert not missing_skill, f"routing finders missing from {ROUTE_FINISHING_SKILL}: {missing_skill}"
    assert not missing_wiki, f"routing finders missing from {ROUTING_WIKI}: {missing_wiki}"


def test_every_tool_cited_in_wiki_and_pcb_skill_3b_exists() -> None:
    tools = _registered_tools()
    all_tools = set().union(*tools.values())

    wiki_cited = _cited_tool_names(_wiki_inspection_section(ROUTING_WIKI.read_text(encoding="utf-8")))
    assert wiki_cited, "expected tool names in routing wiki section"
    unknown_wiki = sorted(t for t in wiki_cited if t not in all_tools)
    assert not unknown_wiki, f"unknown tool(s) cited in {ROUTING_WIKI}: {unknown_wiki}"

    pcb_cited = _cited_tool_names(_pcb_skill_3b_section(PCB_SKILL.read_text(encoding="utf-8")))
    assert pcb_cited, "expected tool names in kicad-pcb SKILL.md 3b"
    unknown_pcb = sorted(t for t in pcb_cited if t not in all_tools)
    assert not unknown_pcb, f"unknown tool(s) cited in {PCB_SKILL} 3b: {unknown_pcb}"


def test_the_tidiness_summary_names_the_finder_order_in_its_first_lines() -> None:
    first = " ".join(verification_description("report_board_tidiness").split("\n\n")[0].split())
    assert "Start here to inspect or finish a routing" in first
    assert "kicad-route-finishing" in first and "docs/wiki/routing.md" in first


def test_kicad_pcb_skill_points_to_route_finishing_and_wiki() -> None:
    text = PCB_SKILL.read_text(encoding="utf-8")
    assert "kicad-route-finishing" in text
    assert "docs/wiki/routing.md" in text
    for key in ("report_board_tidiness", "find_track_detours", "find_track_jogs", "find_track_end_misses", "render_board_region"):
        assert f"`{key}`" in text, f"missing `{key}` in {PCB_SKILL}"
