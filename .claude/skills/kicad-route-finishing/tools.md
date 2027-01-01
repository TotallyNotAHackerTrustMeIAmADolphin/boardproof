# Which tool for which question, with notes on use

Part of the `kicad-route-finishing` skill (SKILL.md beside this file). Each tool's own text gives its parameters, defaults, answer fields, statuses and limits; read it there. This page adds only what helps to choose and combine them.

## Finders and checks (read-only)

| Question | Tool (toolset) |
|---|---|
| Where to start; uneven bundles, stubs, jogs, part rows and pairs | `report_board_tidiness` (verification) |
| Is a symmetric board symmetric? Name the `parts`, else equal parts pair by chance | `report_mirror_pairs` (verification) |
| Jogs, hooks, off-angle and zero-length pieces | `find_track_jogs` |
| Width changes on a run (`all_joints=true`: at bends, branches, vias, pads too) | `find_track_width_changes` |
| Vias and test points just off a line | `find_alignment_offsets` |
| Bundles, their pitch and target pitch | `report_track_bundles` |
| Detours pad to pad | `find_track_detours` |
| Same-net copper that DRC passes | `find_redundant_copper` |
| Ends that miss by micrometres | `find_track_end_misses` |
| Sense and Kelvin pairs; critical nets and their neighbours | `report_sense_pairs`, `report_critical_nets` |
| Fill pieces and islands; areas tracks enclose; copper path between ground pads | `find_zone_fill_pieces`, `find_cut_off_zone_areas`, `check_ground_copper_paths` |
| Copper and mask openings | `report_mask_opening_distances` |
| Narrowest copper of a path; before against after | `report_copper_width`, `compare_copper_width` |
| Decoupling capacitor gap; fab floor | `check_decoupling_placement`, `pcb_check_manufacturability` |
| What one stage changed against foreign copper (seconds, not the gate) | `check_changed_copper` |
| Shorts on the stage's nets (seconds, tracks and vias only) | `find_copper_shorts` |
| Rules that judge the board; net pairs no rule checks; room left between two classes | `pcb_get_design_rules`, `report_clearance_coverage`, `report_measured_clearances` |
| DRC against a baseline; board revisions; zone corners left behind | `compare_drc_results`, `compare_board_revisions`, `report_zone_corners` |
| Coordinates of everything in a window (for a stage plan) | `query_board_window` (routing) |
| Pictures (never evidence) | `render_board_region`, `render_board_routing`, `render_board_diagnostic` (diagnostics) |

`find_track_jogs`, `find_track_width_changes` and `report_track_bundles` do not analyse arcs, and in most finders an arc, an unreadable item or an unproven pad outline makes the result incomplete. `report_critical_nets` status `listed` carries `neighbour_scope: tracks_only`: pads, vias and zones of other nets are not measured, so a smaller gap to them can exist.

## Changes (routing toolset unless named)

| Change | Tool | Note |
|---|---|---|
| Dangling vias and stubs DRC reports; duplicates and collinear joints | `propose_dangling_copper_removal`, `propose_track_cleanup` | |
| Snap near misses | `propose_track_end_snaps` | before merging joints |
| Move track ends; a section re-laid | `propose_track_end_moves`; `propose_track_window_clear` then `add_traces` | |
| Move parts and redraw their tracks at once | `propose_part_move` | board-local mm; takes the tracks and vias that end on a moved pad; read `kept` and `drc` |
| Add, remove, move vias | `propose_via_edits` | clearances are not checked: run `check_changed_copper` on added and moved vias |
| Straighten jogs; even a bundle | `propose_jog_straightening`, `propose_bundle_pitch` | name sense pairs in `protect_nets` |
| Widths | `propose_track_widening` (widest that fits), `propose_track_width_edits` (a given width, narrower, in a pour) | run `propose_zone_refill` when `refill_needed` |
| Stitching and ground vias | `propose_stitching_vias` (verification), `propose_pad_stitching_vias`, `propose_via_grid`, `propose_via_fill_moves` | |
| Fewer vias | `propose_via_reduction` | automatic rerouting did not pay off on the source board |
| Zones | `propose_zone_refill`, `propose_zone_outline_edits`, `propose_add_or_merge_zones` | |
| Parts | `place_footprints` (placement) | tracks, vias and zone outlines do not follow: run `pcb_check_placement` after every move |

Confirms: `confirm_track_edit` takes the proposals of `propose_track_end_moves`, `propose_via_edits`, `propose_track_window_clear`, `propose_bundle_pitch` and `propose_track_width_edits`; `confirm_pad_stitching_vias` those of `propose_pad_stitching_vias` and `propose_via_grid`; `confirm_zone_outline_edits` those of `propose_zone_outline_edits` and `propose_add_or_merge_zones`. Every other `propose_...` has the `confirm_...` of its own name. No confirm is a done claim.

Planned, not built: a project file check after a save, and new or existing marking of DRC findings inside the proposal tools (issue 317, parked; meanwhile `compare_drc_results`). Use neither until it lands, and never script a stand-in; do the part by hand through `propose_track_end_moves` or `propose_track_window_clear` with `add_traces`, by image, or put the change on the blocked list.
