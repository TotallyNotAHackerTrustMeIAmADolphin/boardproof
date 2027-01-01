# Finishing and pour

Toolset: `routing`. Skill: [kicad-route-finishing](../../.claude/skills/kicad-route-finishing/SKILL.md). The
`routing` toolset also holds `propose_via_reduction`, and `propose_zone_refill`, which the
[kicad-manufacture skill](../../.claude/skills/kicad-manufacture/SKILL.md) names for the refill before export. The pour runs through the core
`propose_pour_step` and `confirm_pour_step`; the term pour step is in
[docs/CONTEXT.md](../CONTEXT.md). Then [Done means PASS](done-means-pass.md).

## From a field script to a tool

A field set of post-routing scripts (research issue 484) finished a real board in stages. Each row names
a script by its role, the boardproof tool that does the same job today, and the difference that matters.
"Planned, issue N" means no tool exists yet: do the part by hand as the
[skill](../../.claude/skills/kicad-route-finishing/SKILL.md) says, never with a ported script. The
verdicts compare code and docstrings; no tool has been measured on the source board.

| Script | What it does | Tool today | Difference that matters |
|---|---|---|---|
| snap | joins segment ends of one net that miss each other by up to 0.012 mm onto a via, pad or segment end | report: `find_track_end_misses` (near_miss); write: `propose_track_end_snaps` / `confirm_track_end_snaps`, one end by hand: `propose_track_end_moves` / `confirm_track_edit` | the script checks no hit count; the tool addresses each end by its exact point and count, and lists every cluster it leaves alone with the reason |
| ends | moves segment ends within 10 µm of a pad or via centre onto that centre | as snap | the script saves over its input; a tool writes a new revision |
| knot | merges two collinear pieces of one net, layer and width into one | `propose_track_cleanup` / `confirm_track_cleanup`; width changes: `find_track_width_changes` | the merge is exact, no 0.001 mm tolerance (owner decision, 2026-12-04), so snap runs first |
| branch | reports T-ends, short pieces at nodes of three or more ends, straight width changes | `find_track_width_changes`; `find_redundant_copper` (T-ends and short pieces at nodes, issue 491) | report only |
| mini-chamfer | reports pieces under 0.1 mm with their neighbours and angles | `find_track_jogs` (zero_length, off_angle), `find_track_end_misses` (short_off_angle), `report_board_tidiness` (mini_diagonals, also on the 45 degree grid), detail in `query_board_window` | none |
| jog | removes a small sideways step if clearance holds, else rolls back | report: `find_track_jogs` (straight_piece free, blocked or unknown, with refill_nets where only a stored fill is in the way; in_bundle); write: `propose_jog_straightening` / `confirm_jog_straightening` | the script's clearance floor is min(old, 0.3 mm); a tool checks the real rules with `check_changed_copper` |
| bundle | reports parallel tracks of different nets 0.17 to 0.60 mm apart | `report_track_bundles`; to pull a bundle onto one pitch: `propose_bundle_pitch` | the script skips named net classes by hard-coded names |
| grid | histogram of centre distances to parallel tracks of named nets | `report_track_bundles` (pitch median, min, max) | none |
| detour | ranks two-pin nets by track length against the straight line | `find_track_detours` | the tool works per connection, through the spanning path |
| mains clearance | smallest clearances of the mains nets per layer, including to the fill | `report_measured_clearances` (per class pair, by kicad-cli DRC), `report_clearance_coverage` | by net class, not per named net or against the fill alone |
| stitch | places a ground via at each SMD ground pad with no layer change within 5 mm | report: `check_ground_copper_paths` (pad to pad, not pad to layer change); `propose_stitching_vias` covers cut-off pour areas; write: `propose_pad_stitching_vias` / `confirm_pad_stitching_vias` (a via in fill of the net on both sides, no track) | the script's helper modules are missing, so its own checks are unknown |
| island | finds empty gaps far from copper and puts a ground via in each | `find_cut_off_zone_areas` + `propose_stitching_vias` / `confirm_stitching_vias`, `find_zone_fill_pieces`; the gap report is open, issue 492 | the tools find pour dropped by enclosing tracks, not empty space |
| widths | widens named nets in steps until clearance passes | `propose_track_widening` / `confirm_track_widening`; a given width, also in a pour: `propose_track_width_edits` / `confirm_track_edit` | the first is stricter: real rule order, stored fill as copper, refuses on unread `.kicad_dru` rules; so it finds no room for a track in a pour of another net, where the script widens and refills: the second does that, with KiCad's DRC after the refill (issue 494) |
| sync | matches the board to the netlist: fields, DNP, footprint swap, net rename | `propose_schematic_import` (fields and flags with update_fields=true, the swap with replace_footprints=true; a one-to-one net rename needs no option), `propose_library_footprint_update` | `verify_board` checks schematic parity |
| image | SVG of a board window, copper and net labels | `render_board_region` (PNG, with the pours); `render_board_routing` (PNG, without them, with net names); whole board `render_board_diagnostic` | an image is never a correctness check |
| current map | solves the power paths of a board as a copper mesh and draws the current density of the whole board | `report_copper_resistance` with a board map; the narrowest copper between two pads: `report_copper_width` | the current of each path is an input, and the result is a calculation at one copper temperature, not a measurement |
| summary | counts DRC findings by severity and type | `pcb_run_drc`, `compare_drc_results` | a clean DRC is not done; only a `verify_board` PASS is |

The scripts' route library (rip-up, add track, add via, guided single-net route) maps to
`propose_track_window_clear`, `add_traces`, `propose_via_edits`, `propose_track_width_edits` and `check_changed_copper`; the guided route is
`propose_guided_route` / `confirm_guided_route` (issue 489). A part moved together with its tracks is one
`propose_part_move` / `confirm_part_move` (issue 933).

Never port a script as is: each saves through pcbnew over the write layer (hard rule 1), some save over
their input, all read convenience geometry (hard rule 2) and carry board-specific net names and
clearances in code.

## The staged method as boardproof steps

The method is the [skill's stage loop](../../.claude/skills/kicad-route-finishing/SKILL.md#the-stage-loop-inside-every-step);
in short:

1. One stage, one goal, one new revision, started from the last kept revision.
2. Every change carries its `expected` hit count; a count mismatch stops the stage, never a changed count.
3. Quick check with `check_changed_copper`, then a full DRC, compared with `compare_drc_results`.
4. A rejected stage is discarded, not patched; a blocked item goes on the blocked list with its blocker.
5. Store the fill with `propose_zone_refill` / `confirm_zone_refill`, then check the stored fill: a
   DRC that refills can look clean while the stored fill fails.
6. Only a `verify_board` PASS is routed or done ([Done means PASS](done-means-pass.md)).

## Aesthetic preferences (one field project)

One owner's preferences from one 2-layer board (the automated aesthetic check is issue 519); confirm them for your board:

- **Routing:** planned, straight tracks with few bends and straight pad exits; no stubs, tiny steps, zigzags, mini 45° jogs, detours, sudden width changes, or duplicate copper. Keep same-direction tracks as close as the rules allow (e.g. 0.35 mm pitch at 0.2 / 0.15 mm rules) with equal spacing inside a bundle for better ground pours. On that board, vias in SMD pads were allowed where the pad was big enough — this is **not** a default and requires a recorded owner decision per board ([kicad-route-finishing](../../.claude/skills/kicad-route-finishing/SKILL.md)).
- **Silkscreen:** pin names at every header, titles at connectors, logo and title block (name, author, revision, date) on the back, zero silk overlap.
- **Review:** done on 2D copper images per region (top red, bottom blue, vias yellow), never on the 3D render.
- **Not stated — ask the owner:** hidden vs visible reference designators, rounded corners, solder mask colour.
