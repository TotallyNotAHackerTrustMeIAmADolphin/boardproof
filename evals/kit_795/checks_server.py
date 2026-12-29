"""Start Boardproof with its checking tools only (group B of the comparison, issue 795).

The server has no setting for this, so this script builds it, loads the toolsets and removes every tool
that is not named in TOOLS, `load_toolset` included. It changes nothing in the server's code.

The rule behind TOOLS: the tools of the `verification` toolset except its two that write, `verify_board`
and the `pin_rule_baseline` it needs, and of the other toolsets each tool that judges or compares the
design. `run_pre_order_check` is one of them; it also writes fresh order files into its output folder.

`--list` prints the tool names an MCP client is given and exits.
"""

from __future__ import annotations

import asyncio
import sys

from mcp import Client

from boardproof import server

LOAD = ["verification", "schematic", "sourcing", "library", "routing", "manufacturing"]

TOOLS = frozenset("""
verify_board pin_rule_baseline

pcb_run_drc pcb_check_placement sch_run_erc pcb_check_collisions pcb_validate_proposed_placements
get_manufacturer_design_rules list_manufacturer_profiles pcb_get_design_rules pcb_check_manufacturability
report_clearance_coverage report_measured_clearances check_changed_copper check_decoupling_placement
check_passive_distance check_vias_in_pads check_ground_copper_paths find_cut_off_zone_areas find_track_jogs
find_track_width_changes report_critical_nets find_alignment_offsets check_testpoint_distances
report_mask_opening_distances report_track_bundles find_zone_fill_pieces report_copper_width
compare_copper_width report_copper_resistance find_track_detours find_redundant_copper find_track_end_misses
report_board_tidiness report_mirror_pairs find_copper_shorts report_sense_pairs compare_drc_results
compare_custom_rules compare_board_revisions compare_spice_netlist check_symbol_pins_vs_pads
find_floating_connections check_net_voltage_limits find_default_class_power_nets

compare_sheet_pins check_symbol_fields find_overlaps check_project check_schematic_style diff_schematic
check_connectivity check_bom_against_lcsc check_project_portability validate_klc check_footprint_silk
compare_footprints_to_library check_symbol_flag_parity report_zone_corners get_unrouted_nets
check_fab_rules run_pre_order_check
""".split())


async def build():
    mcp = server.build_server()
    async with Client(mcp) as client:
        for name in LOAD:
            await client.call_tool("load_toolset", {"name": name})
        have = {tool.name for tool in (await client.list_tools()).tools}
    if TOOLS - have:
        sys.exit(f"checks_server: the server has no tool named {sorted(TOOLS - have)}")
    for name in have - TOOLS:
        mcp.remove_tool(name)
    return mcp


async def listed(mcp) -> list[str]:
    async with Client(mcp) as client:
        return sorted(tool.name for tool in (await client.list_tools()).tools)


if __name__ == "__main__":
    built = asyncio.run(build())
    if "--list" in sys.argv[1:]:
        names = asyncio.run(listed(built))
        print("\n".join(names))
        sys.exit(0 if set(names) == TOOLS else "checks_server: the list differs from TOOLS")
    built.run()
