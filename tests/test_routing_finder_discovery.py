"""Guard test for routing inspection finder discovery (issue 535).

Ensures that:
- Every routing inspection finder in the ``verification`` toolset is named in
  both ``.claude/skills/kicad-route-finishing/SKILL.md`` and ``docs/wiki/routing.md``.
- Every tool name cited in the ``Inspecting a routing (in order)`` section of
  ``docs/wiki/routing.md`` exists as a registered MCP tool.
- ``.claude/skills/kicad-pcb/SKILL.md`` points agents to ``kicad-route-finishing``
  and ``docs/wiki/routing.md``.
"""

from __future__ import annotations

import re
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from boardproof import server as boardproof_server
from boardproof.toolsets import diagnostics, placement, routing, verification

ROOT = Path(__file__).parent.parent
ROUTE_FINISHING_SKILL = ROOT / ".claude" / "skills" / "kicad-route-finishing" / "SKILL.md"
PCB_SKILL = ROOT / ".claude" / "skills" / "kicad-pcb" / "SKILL.md"
ROUTING_WIKI = ROOT / "docs" / "wiki" / "routing.md"

# Verification finders/reports that are NOT routing-cleanup inspection finders
# (schematic-only, rules-file-only, placement/part checks, or physics calculators).
_NON_ROUTING_VERIFICATION_TOOLS = frozenset({
    "find_floating_connections",
    "find_default_class_power_nets",
    "compare_spice_netlist",
    "compare_custom_rules",
    "report_copper_width",
    "report_copper_resistance",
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
    # Core always-loaded toolset includes verify_board.
    by_toolset["core"] = {"verify_board"}
    assert boardproof_server is not None
    return by_toolset


def _routing_finders(verification_tools: set[str]) -> set[str]:
    return {
        name
        for name in verification_tools
        if name.startswith(("find_", "report_", "compare_"))
        and name not in _NON_ROUTING_VERIFICATION_TOOLS
    }


def _wiki_inspection_section(text: str) -> str:
    marker = "## Inspecting a routing (in order)"
    assert marker in text, f"missing {marker!r} in {ROUTING_WIKI}"
    rest = text.split(marker, 1)[1]
    return rest.split("\n## ", 1)[0]


def test_every_routing_finder_is_listed_in_skill_and_wiki() -> None:
    tools = _registered_tools()
    finders = _routing_finders(tools["verification"])
    assert finders, "expected at least one routing finder"

    skill_text = ROUTE_FINISHING_SKILL.read_text(encoding="utf-8")
    wiki_section = _wiki_inspection_section(ROUTING_WIKI.read_text(encoding="utf-8"))

    missing_skill = sorted(f for f in finders if f"`{f}`" not in skill_text)
    missing_wiki = sorted(f for f in finders if f"`{f}`" not in wiki_section)

    assert not missing_skill, f"routing finders missing from {ROUTE_FINISHING_SKILL}: {missing_skill}"
    assert not missing_wiki, f"routing finders missing from {ROUTING_WIKI}: {missing_wiki}"


def test_every_tool_cited_in_routing_wiki_exists() -> None:
    tools = _registered_tools()
    all_tools = set().union(*tools.values())

    wiki_section = _wiki_inspection_section(ROUTING_WIKI.read_text(encoding="utf-8"))
    # Tool names are snake_case identifiers in backticks (skip plain words like PASS/stale).
    cited = {
        tok
        for tok in re.findall(r"`([a-z][a-z0-9_]+)`", wiki_section)
        if "_" in tok
    }
    assert cited, "expected tool names in routing wiki section"
    unknown = sorted(t for t in cited if t not in all_tools)
    assert not unknown, f"unknown tool(s) cited in {ROUTING_WIKI}: {unknown}"


def test_kicad_pcb_skill_points_to_route_finishing_and_wiki() -> None:
    text = PCB_SKILL.read_text(encoding="utf-8")
    assert "kicad-route-finishing" in text
    assert "docs/wiki/routing.md" in text
    for key in ("report_board_tidiness", "find_track_detours", "find_track_jogs", "find_track_end_misses", "render_board_region"):
        assert f"`{key}`" in text, f"missing `{key}` in {PCB_SKILL}"
