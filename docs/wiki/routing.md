# Routing

Toolset: `routing`. Skill: [kicad-pcb](../../.claude/skills/kicad-pcb/SKILL.md). Routing backends and their
facts are in [docs/known-facts/routing.md](../known-facts/routing.md); the measured ladder results are in
[docs/TESTING.md](../TESTING.md). A routing run is not done until [Done means PASS](done-means-pass.md).

## The order: router for the bulk, then by hand

The goal for the whole routing: an aesthetic board, with tracks of one direction run together as bundles (checkable terms:
[kicad-route-finishing](../../.claude/skills/kicad-route-finishing/SKILL.md), "The two goals"). Placement that allows it comes first.
Asked to route by hand, route by hand. Else a router does the bulk; nets that must lie in a certain way are laid by hand before
it and locked (`add_traces` `locked`, or `lock_copper`), where that is needed. Finishing
by hand, area by area with a `render_board_routing` picture of each, is part of every routing: a router result with 0 open nets and
0 DRC errors is where it starts. The loop is in the [kicad-pcb](../../.claude/skills/kicad-pcb/SKILL.md) skill, item 3.

## Inspecting a routing (in order)

Before writing any script to inspect or finish a routing, use the existing read-only finders and views
(full guide: [kicad-route-finishing](../../.claude/skills/kicad-route-finishing/SKILL.md); `report_board_tidiness`
already serves as the single-call summary over the main tidiness finders):

1. **Overview:**
   - `report_board_tidiness` with `overview=true`: the tiles to look at and one row per net; look at every tile first.
   - `report_board_tidiness`: counts and first examples across bundles, stubs, free ends, jogs, detours, width changes, via lines, mini-diagonals, and part rows/pairs.
   - `report_mirror_pairs`: symmetry check of paired parts across an axis.
2. **Router leftovers and geometry:**
   - `find_track_end_misses`: "near_miss" ends just off a same-net target and "short_off_angle" micro-pieces.
   - `find_track_jogs`: `jog`, `hook`, "off_angle", and "zero_length" segments with whether the straight replacement is free, blocked, or unknown.
   - `find_track_width_changes`: straight two-segment joints where track width changes (`all_joints=true` adds bends, branches, vias, pads, and arcs).
   - `find_redundant_copper`: DRC-clean candidates such as "dead_end_in_pad", "fully_covered", "parallel_overlap", "t_end", and "short_at_node".
   - `find_alignment_offsets`: vias and test-point pads just off a neighbour line or segment axis.
3. **Bundles and detours:**
   - `report_track_bundles`: parallel different-net track groups with pitch median/min/max, outliers, "uneven_pitch", and "target_pitch_mm".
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
   - `report_mask_opening_distances`: tracks, vias and zone fills of other nets close to or inside a solder mask opening, with both distances.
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

## Staged Freerouting (field-project notes, issue 525)

Practice lessons from one 2-layer KiCad 10.0.7 board (~1150 track segments), not vendor documentation. Under hard rule 1 of [CLAUDE.md](../../CLAUDE.md), do not run raw `pcbnew` scripts to mutate boards; these describe what a staged routing tool must do (no tool does this yet: issue 766):

- **Per stage:** lock every existing track (protects hand routing in Freerouting); export Specctra DSN; edit the DSN text (keep only the stage's nets in `network`, drop other net names from `class` blocks, give power nets their own class with a wide track and via, set large isolation clearances to the normal value for routing only); run Freerouting 2.5.0 headless (DSN in, SES out, pass limit); import SES into the locked copy; refill zones (`propose_zone_refill` / `confirm_zone_refill`); run DRC (`pcb_run_drc`: one run, no zone refill and no schematic parity; `verify_board` checks both).
- **What the net filter loses:** a net dropped from `network` loses its netclass and pair clearance, and a net that already has copper (so it stays) is routed anyway (measured, issue 758). The DRC is the check.
- **Zones and pours:** do not go through Freerouting; refill after every import.
- **Stage size and pass limit:** stages of 3 to 9 nets with everything else locked solved what one big run did not (on that board, one big run left 15 to 46 open connections with wide spread on the same placement). Raising the pass limit from 6 to 40 solved the last nets.
- **Placement plateaus:** when routing plateaus, placement is the problem, not the router. For an LQFP on 2 layers: pre-route fanout first, place decoupling caps at the corners, keep buses in pin order, and rotate the IC so pins face their partner.
- **Custom rules:** Freerouting ignores KiCad custom rules and zone clearances (one run connected nets and broke isolation rules). A KiCad DRC after every import is mandatory.
- **Via count:** do not use Freerouting to cut via count (no gain on that board). Plan the routing for a tidy result.
- **Environment / Windows:** Java may not be on `PATH` (call by full path); in Git Bash, net names with `/` need `MSYS_NO_PATHCONV=1`; Python wants drive-letter paths with forward slashes. Run one router or DRC process at a time, and stop processes only by own PID or path.
