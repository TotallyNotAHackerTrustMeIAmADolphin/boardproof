---
name: kicad-route-finishing
description: Use when an autorouted KiCad board has to be finished by hand -- e.g. "clean up the routing", "make the board tidy", "after autorouting", "the autorouter left a mess", "tidy the tracks", "make it look professional", "bundle the tracks", "remove stubs and jogs", "finish the routing". Gives the two goals (same-direction tracks close together, an aesthetic board) in checkable terms, the ordered finishing steps with a done condition each, the safe loop for every step and the costliest mistakes. Built from the experience of one 2-layer board (44 hand steps), so it is experience, not a general rule. Uses `verification` tools (find_track_jogs, find_track_width_changes, find_alignment_offsets, report_track_bundles, find_track_detours, find_track_end_misses, find_redundant_copper, report_sense_pairs, find_zone_fill_pieces, report_critical_nets, find_cut_off_zone_areas, check_ground_copper_paths, pcb_check_manufacturability, pcb_run_drc, compare_drc_results, verify_board) and the `routing` and `placement` toolsets.
---

# Finishing an autorouted board by hand

An autorouter and a clean DRC leave a board that is **rule-conform, not tidy**. DRC proves the rules are kept; it is silent about duplicates, collinear joints, hooks, jogs, stubs, micro skew, cut-off copper and a sense line that runs beside a switching node. Finish the board against two goals, then use the steps to get there.

Every claim below is experience from one board. Treat the order as a good default and the numbers as examples.

## The two goals

These were the owner's two goals. In the owner's view they had the largest effect of all steps; this was not measured. In the owner's impression, also not measured, bundling visibly improved the ground pour.

1. **Lay tracks that run in the same direction close together (bundles).** Checkable: parallel tracks of one direction on one layer share one fixed pitch and run side by side; a track that leaves its bundle without a reason (a pad, a via, a crossing) is an outlier and is listed with its reason or fixed.
2. **Make the board aesthetic.** Checkable, all of these at once: straight runs; bends at 45 degrees; constant width along a run; vias, test points and repeated cells on a line or grid; parts aligned; no stubs; no hooks (U-turns); no small steps before a pad or via unless forced.

Judge each step against **an image as well as the counters**. Counters alone missed what the eye saw. Before step 1, agree with the owner, on a cut-out of the real board, what counts as untidy; "done" without an image and without the owner's view of tidy is not done.

## Hard rules that apply to every step

- Never hand-edit a `.kicad_*` file (not with Read/Write/Edit/sed, not for "one small fix"). Every change goes through an MCP tool, or through the project's write layer where no tool exists yet. If a step needs an edit no tool does yet, say so and stop at the report; do not write raw text.
- Take every position, size and angle from raw tokens (`(at ...)`, `(size ...)`, `(segment ...)`), never from a `kicad_tools` convenience property alone.
- No "routed" or "done" without a `verify_board` PASS, with a fresh `gate` (`stale: false`). `pcb_run_drc` is not the gate. A tidy board with a stale or missing PASS is not done.
- **Via in pad is an owner decision per board, never a default.** It removes many short stubs and steps before pads, but the fab must fill and cap (or tent) the via, it costs extra, and it affects solder on SMD pads. Ask for it and record the decision (board, date, owner's words) in the ticket before using it once. Without a recorded decision, keep vias out of pads. `pcb_check_manufacturability` has no via-in-pad field yet (a fab profile field is a follow-up), so it does not tell you the fab can do it.

## Tools that exist, and what each sees that DRC does not

| Tool (toolset) | Finds | DRC silent because |
|---|---|---|
| `find_track_jogs` (verification) | `jog` (three segments, sideways step under `jog_max_mm`), `hook`, `off_angle` and `zero_length` segments, and nothing else; `lines` is sorted and uuid-free, so two stages diff | all of it is rule-conform |
| `find_track_width_changes` (verification) | per net and layer, every joint on a straight run where the width changes: exactly two segments of one net and layer meet end to end with nothing else there (no third segment end or segment passing through it, no via of the net, no pad, no arc end), the joint lies between the two outer ends and at most `straight_tol_mm` (default 0.001) off the line through them; a bend over `straight_tol_mm` is not listed; arcs are not analysed; whether a width is allowed is not judged | a width change is rule-conform |
| `find_alignment_offsets` (verification) | vias and test-point pads just off a line: more than `floor_mm` and at most `tol_mm` (default 0.15) off a neighbour of the same kind within `neighbour_max_mm`, or off the axis of a horizontal or vertical segment of their own net ending on them; other pads are not read, a via is not compared with a test point, diagonal segments and arcs are not axes | position offsets are rule-conform |
| `report_track_bundles` (verification) | per layer, groups of parallel tracks of different nets at most `max_pitch_mm` (default 1.0) apart: pitch median, min and max, overlap, outliers (candidates to join), `uneven_pitch` for three or more tracks whose pitch spread exceeds `pitch_spread_tol_mm` (default 0.05), and `target_pitch_mm` (the members' common width plus the net-class clearance of their nets, the clearance never below the board minimum; null when the widths differ, when a width, the project or a net's clearance is unreadable, or when a .kicad_dru exists; never guessed, and null is not a read error of the report); the pitch is centreline spacing, not a copper gap; arcs are not analysed; a bundle that bends is one bundle per straight direction; pads, vias and zones are not read | spacing above the clearance is rule-conform |
| `find_track_detours` (verification) | per net, every track-joined pad-to-pad connection whose shortest track path through no third pad is over `max_ratio` (default 1.5) times the straight pad-centre distance and more than `min_excess_mm` (default 2.0) longer, with path, straight distance, pieces and ratio; vias link all layers (spans not read); a net with a zone, a T junction or a pad whose outline at a track end is not proven is not measured and makes the result incomplete | a detour is rule-conform |
| `find_redundant_copper` (verification) | per net and layer, track pieces KiCad's dangling checks pass that add nothing: `dead_end_in_pad` (free end off the centre, both ends in one own-net pad), `fully_covered` (other segments leave at most `max_exposed_mm2`, default 0.003, exposed; `ends_joined` 2 is a link such as a chamfer piece) and `parallel_overlap` (same-net parallel copper overlapping along more than `min_overlap_mm`, default 1.0); candidates, not proven removals; zones, pads and vias do not cover; an arc, an unreadable item or an unproven pad makes the result incomplete | the piece is connected copper of its own net, so it dangles nowhere |
| `find_track_end_misses` (verification) | `near_miss`: a segment end more than 0 and at most `max_miss_mm` (default 0.01) from a same-net target (another segment end on the layer, a via centre, or a pad centre whose copper on that layer covers the end), with target and distance; `short_off_angle`: a segment off the 45 degree grid (beyond `angle_tol_deg`, default 0.5) and shorter than `short_piece_mm` (default 0.2); read-only, no snap is written; an arc or a pad not proven near an end makes the result incomplete | the end still touches the target's copper, and a tiny piece breaks no rule |
| `report_sense_pairs` (verification) | for named `[net, net]` pairs: length per net, length difference, vias, per layer the parallel stretch (measured along the shorter net's segments, within `parallel_tol_deg` and at most `max_spacing_mm`, default 1.0, centreline) with spacing min and max, and other nets' tracks between them; findings `apart` and `foreign_between`; an arc anywhere, an unknown net, a pair net with no track or an unreadable item gives incomplete; pads, vias and zones of other nets are not read | DRC does not see how a pair runs |
| `find_zone_fill_pieces` (verification) | per zone net and copper layer, each piece of the stored fill (as of the last fill) with area, vias, pads and an island flag (`no_via_no_pad`, `pads_no_via`; a through-hole pad counts as a link to another layer); tracks are not counted as links; a zone with no stored fill on a layer, an unreadable item, a named net with no zone or a zone inside a footprint gives incomplete | DRC does not count fill pieces per layer |
| `report_critical_nets` (verification) | per named net: length, via count, same-layer neighbour nets (parallel length, smallest gap), copper of other nets on the opposite layer under the run | DRC checks the clearance, not that a sense line follows a noisy one |
| `find_cut_off_zone_areas` (verification) | pour areas dropped because tracks enclose them, with a proposed stitching via | missing copper is not a violation |
| `check_ground_copper_paths` (verification) | the copper path (stored fill, tracks, vias, pads, on a grid) between the ground pads of each IC, and from a decoupling capacitor's ground pad to its IC, against the pad-edge gap: rows `long_path` and `no_copper_path`; no power path is checked | DRC counts a ground pad as joined when any copper reaches it, however long the way round |
| `check_decoupling_placement` (verification) | the gap from each capacitor's supply pad edge to the IC supply pad edge, `too_far` or `different_side` | placement distance is not a DRC rule |
| `pcb_check_manufacturability` (verification) | board rules, the smallest placed track and via, and the PTH pad drill and ring below the fab's published floor | DRC proves only the board's own rules |
| `pcb_run_drc` (verification) | the board's own rules; read `unconnected_count` as well as `violation_count` | not the gate |
| `compare_drc_results` (verification) | each finding of a `pcb_run_drc` result marked new or existing against a baseline result, matched by section, type, severity, description and item positions; `incomplete` when a list is missing, a run names no project file, its rules were read only partly, or the two runs differ in `design_rules.rules_digest` (the project file's rule severities, exclusions, constraints, netclasses and assignments, the `.kicad_dru` text and the ignored checks) or in `severity_all` | a moved or reworded finding reads as new plus resolved; not the gate |
| `get_unrouted_nets` (routing) | what is left to connect (convenience; DRC wins on a disagreement) | n/a |
| `propose_dangling_copper_removal` / `confirm_dangling_copper_removal` (routing) | a dry run, then removal, of the dangling vias and track stubs that KiCad's DRC reports | DRC reports them but removes nothing |
| `render_board_diagnostic` (diagnostics) | an SVG of the board for the human check; not a correctness check | n/a |
| `verify_board` | the only verdict | n/a |

Read the status of every report before its rows. `none_found` counts only with `summary.coverage_complete`; `incomplete` and `nothing_checked` are never "clean". `report_critical_nets` status `listed` carries `neighbour_scope: tracks_only`: pads, vias and zones of other nets are not measured, so a smaller gap to them can exist. `find_track_jogs` does not analyse arcs.

Planned, not built (use them only after they land; until then, do the step by image and by `find_track_jogs`): collinear joints and duplicates (issue 304), writing a snap of missed ends onto their target (issue 306 delivered only the report `find_track_end_misses`), a project file check after a save and the new or existing marking of DRC findings inside the proposal tools (issue 317). A copy of a board saved by KiCad can overwrite or lose the project file next to it; the project's own tools copy the whole project directory, so make copies through them, and let `compare_drc_results` show when a DRC ran with other rules.

## The steps, in order, each with its done condition

1. **Freeze the start.** Copy the board together with its project file. Run `pcb_run_drc` as the baseline (it does not refill zones and does not check schematic parity; `verify_board` does both), and name the accepted remaining errors. Done: a baseline list exists, so every later deviation is new.
2. **Sense and Kelvin lines.** Run each pair closely, tap right at the measuring point, no crossing with power or clock, ground on the opposite layer. Check with `report_critical_nets` (lengths, via count, neighbours, opposite copper) before and after. Done: the figures are not worse and the image looks right.
3. **Power path.** Straight, wide, short loop. Move parts rather than bend tracks. Done: one straight or one bend per section, constant width.
4. **Ground.** Count fill pieces per layer; connect or remove islands (`find_cut_off_zone_areas` lists pour areas dropped because tracks enclose them; `check_ground_copper_paths` measures the copper path between ground pads, it does not count islands; both read the stored fill, so refill first; `find_zone_fill_pieces` counts the fill pieces per net and layer with their vias, pads and an island flag). Done: no island without a via, and the total area is not smaller.
5. **Router leftovers.** Duplicate tracks, zero-length pieces, ends missing by micrometres, stubs. `find_track_jogs` covers zero-length segments (`zero_length`); `find_track_end_misses` covers ends missing by micrometres (`near_miss`) and tiny off-angle pieces (`short_off_angle`); `propose_dangling_copper_removal` / `confirm_dangling_copper_removal` cover dangling vias and track stubs that DRC reports; `find_redundant_copper` lists pieces DRC passes (dead ends inside a pad, fully covered pieces, same-net parallel overlaps, duplicates included). Merging duplicates has no tool yet: check them by image until issue 304 lands. Done: `zero_length`, `near_miss`, `short_off_angle` and the dangling-copper dry run list nothing, `find_redundant_copper` lists only pieces kept on purpose, and the image shows no duplicate or open end.
6. **Merge collinear joints** (same width, no branch, via or pad). Done: the report says 0 and the piece count drops. No report exists yet (issue 304).
7. **Geometry.** Off-angle pieces to 45 degrees, zigzags, small steps before a pad or via, acute angles. Done: the `off_angle`, `hook` and `jog` counts in `find_track_jogs` are 0 or each remaining one is justified as forced; acute angles are checked by image until a report exists.
8. **Follow each net pad to pad.** Rank by pieces per connection and detour against the spanning tree; re-lay hooks and detours as a plan; put bundles on a fixed grid (goal 1). Uniform comes before locally tight. Where fanout vias fix the straight parts at a wider pitch than the diagonals, tightening the diagonals brings them too close at the bends: align the via row first, or keep the pitch uniformly looser there. Done: what remains is on a not-improvable list, each with a reason; every bundle has one pitch everywhere: `report_track_bundles` shows no `uneven_pitch`, and each bundle's pitch matches `target_pitch_mm` where that is readable (not null); the ground report (`find_cut_off_zone_areas`, `check_ground_copper_paths`) after the step is not worse than before it.
9. **Unify widths on straight runs, align vias, test points and repeated cells.** Done: only the intended widths per net (`find_track_width_changes` lists only intended changes); `find_alignment_offsets` lists only a justified rest. Both have limits: a bend over `straight_tol_mm` and a joint cut by a via or pad are not width-checked, and only vias and test-point pads are aligned (no other pads, no diagonals), so check the rest by image.
10. **Silkscreen last**, because parts still move before this step. A part offset of 0.035 mm once triggered `silk_over_copper` on a neighbouring reference text; only the full DRC showed it, not a clearance check of the touched pieces.

## The loop inside every step

One step, one topic, one commit. Never two DRC runs at once.

1. Write the plan with asserted preconditions (pad coordinates read from raw tokens). If a precondition fails, stop.
2. Apply it through a tool, on a copy or a new revision.
3. Quick check: unconnected items, clearance of the touched pieces, project file unchanged, the sense and ground report as a diff against the last stage (`lines` of `find_track_jogs` and `report_critical_nets` are made for that).
4. Look at an image (`render_board_diagnostic`).
5. Freeze; run the full DRC and pass the baseline result and the new one to `compare_drc_results`; only then take the result over. Its `new` list is what the step broke; `incomplete` (other rules, no project file) means the comparison proves nothing.
6. At the end, `verify_board`. Report its verdict word for word, with the image.

## The costliest mistakes

1. **Patching router leftovers piece by piece** instead of re-laying the whole section as a plan; the same spot got touched three times.
2. **Treating parts as fixed.** Many skews vanished once a part could move 0.02 to 0.6 mm to bring pads into line (`place_footprints`, `align_footprints`).
3. **Trusting DRC as a quality measure.** Clean meant only rule-conform; duplicates, collinear joints, micro skew and hooks stayed invisible until own counters and images existed.
4. **A board without its project file as script input**: DRC then runs with other rules (`compare_drc_results` reports it as incomplete).
5. **Reporting done without an image and without the owner's view of tidy.**

Smaller: optimising via count and length before the sense lines.

Related: `kicad-pcb` (placement, routing, the checkpoint), `kicad-verification` (what each check proves), `kicad-manufacture` (fab limits).
