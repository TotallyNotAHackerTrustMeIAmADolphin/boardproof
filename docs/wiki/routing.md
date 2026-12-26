# Routing

Toolset: `routing`. Skill: [kicad-pcb](../../.claude/skills/kicad-pcb/SKILL.md). Routing backends and their
facts are in [docs/ARCHITECTURE.md](../ARCHITECTURE.md); the measured ladder results are in
[docs/TESTING.md](../TESTING.md). A routing run is not done until [Done means PASS](done-means-pass.md).

## Inspecting a routing (in order)

Before writing any script to inspect or finish a routing, use the existing read-only finders and views
(full guide: [kicad-route-finishing](../../.claude/skills/kicad-route-finishing/SKILL.md); `report_board_tidiness`
already serves as the single-call summary over the main tidiness finders):

1. **Overview:**
   - `report_board_tidiness`: counts and first examples across bundles, stubs, free ends, jogs, detours, width changes, via lines, mini-diagonals, and part rows/pairs.
   - `report_mirror_pairs`: symmetry check of paired parts across an axis.
2. **Router leftovers and geometry:**
   - `find_track_end_misses`: `near_miss` ends just off a same-net target and `short_off_angle` micro-pieces.
   - `find_track_jogs`: `jog`, `hook`, `off_angle`, and `zero_length` segments with whether the straight replacement is free, blocked, or unknown.
   - `find_track_width_changes`: straight two-segment joints where track width changes (`all_joints=true` adds bends, branches, vias, pads, and arcs).
   - `find_redundant_copper`: DRC-clean candidates such as `dead_end_in_pad`, `fully_covered`, `parallel_overlap`, `t_end`, and `short_at_node`.
   - `find_alignment_offsets`: vias and test-point pads just off a neighbour line or segment axis.
3. **Bundles and detours:**
   - `report_track_bundles`: parallel different-net track groups with pitch median/min/max, outliers, `uneven_pitch`, and `target_pitch_mm`.
   - `find_track_detours`: pad-to-pad track paths longer than the straight distance beyond the ratio and excess thresholds.
4. **Ground and zones:**
   - `find_zone_fill_pieces`: stored fill pieces per zone net and layer with vias, pads, and island flags.
   - `find_cut_off_zone_areas`: pour areas dropped because tracks enclose them, with a proposed stitching via.
   - `check_ground_copper_paths`: copper path length between ground pads of an IC and its decoupling capacitors.
   - `report_zone_corners`: uneven cut-outs round holes and zone corners left round old pads of moved parts.
5. **Clearances, critical nets, and copper width:**
   - `check_changed_copper`: quick clearance check of changed items against foreign copper, stored fill, and holes.
   - `find_copper_shorts`: tracks, arcs, or vias touching or closer than required clearance to another net (tracks/pads/vias; not zones).
   - `report_critical_nets`: length, via count, same-layer neighbour nets, and opposite-layer copper under named nets.
   - `report_sense_pairs`: side-by-side/broadside pairing, length difference, and foreign tracks between named pairs.
   - `report_clearance_coverage`: custom rules loading check and net pairs no rule covers.
   - `report_measured_clearances`: smallest copper distance KiCad DRC measures per net-class pair.
   - `report_copper_width`: narrowest copper width between pads over tracks, vias, pads, and stored zone fill.
   - `compare_copper_width`: change in narrowest copper width per pad path between two board states.
6. **Before/after diff:**
   - `compare_board_revisions`: tracks, arcs, vias, and zone outlines changed between two revisions (ignores stored fill).
   - `compare_drc_results`: marks each `pcb_run_drc` finding as new or existing against a baseline run.
7. **Visual aids (never evidence of done):**
   - `render_board_region`: PNGs of board rectangles including pours.
   - `render_board_routing`: PNGs of routing without pours, with net names and track-end dots.
8. **Verdict:**
   - `verify_board`: only its `PASS`, with a fresh `gate` showing `stale: false`, counts as routed or done.

Post-routing field scripts and the tools that replace them: [From a field script to a tool](finishing-and-pour.md#from-a-field-script-to-a-tool).
