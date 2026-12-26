# Routing

Toolset: `routing`. Skill: [kicad-pcb](../../.claude/skills/kicad-pcb/SKILL.md). Routing backends and their
facts are in [docs/ARCHITECTURE.md](../ARCHITECTURE.md); the measured ladder results are in
[docs/TESTING.md](../TESTING.md). A routing run is not done until [Done means PASS](done-means-pass.md).

## Inspecting a routing (in order)

Before writing any script to inspect or finish a routing, use the existing read-only finders and views
(full guide: [kicad-route-finishing](../../.claude/skills/kicad-route-finishing/SKILL.md)):

1. **Overview:** `report_board_tidiness` (counts and first examples across bundles, stubs, jogs, detours, width changes, via lines, mini-diagonals, part rows/pairs), `report_mirror_pairs` (symmetry check).
2. **Router leftovers and geometry:** `find_track_end_misses`, `find_track_jogs`, `find_track_width_changes`, `find_redundant_copper`, `find_alignment_offsets`.
3. **Bundles and detours:** `report_track_bundles`, `find_track_detours`.
4. **Ground and zones:** `find_zone_fill_pieces`, `find_cut_off_zone_areas`, `check_ground_copper_paths`.
5. **Clearances, critical nets, and width:** `find_copper_shorts`, `report_critical_nets`, `report_sense_pairs`, `report_clearance_coverage`, `report_measured_clearances`, `compare_copper_width`.
6. **Before/after diff:** `compare_board_revisions` (tracks, arcs, vias, and zone outlines; ignores stored fill), `compare_drc_results` (DRC findings).
7. **Visual aids (never evidence of done):** `render_board_region` (with pours), `render_board_routing` (without pours, with net names).
8. **Verdict:** `verify_board` (only its `PASS` with `stale: false` counts as routed or done).

Post-routing field scripts and the tools that replace them: [From a field script to a tool](finishing-and-pour.md#from-a-field-script-to-a-tool).
