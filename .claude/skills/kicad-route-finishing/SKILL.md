---
name: kicad-route-finishing
description: Use when an autorouted KiCad board has to be finished by hand -- e.g. "clean up the routing", "make the board tidy", "after autorouting", "the autorouter left a mess", "tidy the tracks", "make it look professional", "bundle the tracks", "remove stubs and jogs", "finish the routing". Gives the two goals (same-direction tracks close together, an aesthetic board) in checkable terms, the ordered finishing steps with a done condition each, the safe loop for every step and the costliest mistakes. Built from the experience of one 2-layer board (44 hand steps), so it is experience, not a general rule. Uses `verification` tools (find_track_jogs, report_critical_nets, find_cut_off_zone_areas, check_ground_copper_paths, pcb_check_manufacturability, pcb_run_drc, verify_board) and the `routing` and `placement` toolsets.
---

# Finishing an autorouted board by hand

An autorouter and a clean DRC leave a board that is **rule-conform, not tidy**. DRC proves the rules are kept; it is silent about duplicates, collinear joints, hooks, jogs, stubs, micro skew, cut-off copper and a sense line that runs beside a switching node. Finish the board against two goals, then use the steps to get there.

Every claim below is experience from one board. Treat the order as a good default and the numbers as examples.

## The two goals (they had the largest effect of all steps)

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
| `report_critical_nets` (verification) | per named net: length, via count, same-layer neighbour nets (parallel length, smallest gap), copper of other nets on the opposite layer under the run | DRC checks the clearance, not that a sense line follows a noisy one |
| `find_cut_off_zone_areas` (verification) | pour areas dropped because tracks enclose them, with a proposed stitching via | missing copper is not a violation |
| `check_ground_copper_paths` (verification) | the copper path (stored fill, tracks, vias, pads, on a grid) between the ground pads of each IC, and from a decoupling capacitor's ground pad to its IC, against the pad-edge gap: rows `long_path` and `no_copper_path`; no power path is checked | DRC counts a ground pad as joined when any copper reaches it, however long the way round |
| `check_decoupling_placement` (verification) | the gap from each capacitor's supply pad edge to the IC supply pad edge, `too_far` or `different_side` | placement distance is not a DRC rule |
| `pcb_check_manufacturability` (verification) | board rules, the smallest placed track and via, and the PTH pad drill and ring below the fab's published floor | DRC proves only the board's own rules |
| `pcb_run_drc` (verification) | the board's own rules; read `unconnected_count` as well as `violation_count` | not the gate |
| `get_unrouted_nets` (routing) | what is left to connect (convenience; DRC wins on a disagreement) | n/a |
| `propose_dangling_copper_removal` / `confirm_dangling_copper_removal` (routing) | a dry run, then removal, of the dangling vias and track stubs that KiCad's DRC reports | DRC reports them but removes nothing |
| `render_board_diagnostic` (diagnostics) | an SVG of the board for the human check; not a correctness check | n/a |
| `verify_board` | the only verdict | n/a |

Read the status of every report before its rows. `none_found` counts only with `summary.coverage_complete`; `incomplete` and `nothing_checked` are never "clean". `report_critical_nets` status `listed` carries `neighbour_scope: tracks_only`: pads, vias and zones of other nets are not measured, so a smaller gap to them can exist. `find_track_jogs` does not analyse arcs.

Planned, not built (use them only after they land; until then, do the step by image and by `find_track_jogs`): collinear joints and duplicates (issue 304), width changes along a run (issue 305), off-grid snap and a length threshold for off-angle pieces (issue 306), alignment of vias and test points (issue 307), detour per connection against the shortest spanning tree (issue 308), sense and Kelvin pair report (issue 309), ground fill islands per layer with connecting via count (issue 310), track bundle report with pitch and outliers (issue 313). Issue 311: a copy of a board saved by KiCad can overwrite the project file next to it; keep the project file with every copy and check it is unchanged.

## The steps, in order, each with its done condition

1. **Freeze the start.** Copy the board together with its project file. Run full DRC with zone fill and schematic parity as the baseline, and name the accepted remaining errors. Done: a baseline list exists, so every later deviation is new.
2. **Sense and Kelvin lines.** Run each pair closely, tap right at the measuring point, no crossing with power or clock, ground on the opposite layer. Check with `report_critical_nets` (lengths, via count, neighbours, opposite copper) before and after. Done: the figures are not worse and the image looks right.
3. **Power path.** Straight, wide, short loop. Move parts rather than bend tracks. Done: one straight or one bend per section, constant width.
4. **Ground.** Count fill pieces per layer; connect or remove islands (`find_cut_off_zone_areas` lists pour areas dropped because tracks enclose them; `check_ground_copper_paths` measures the copper path between ground pads, it does not count islands; both read the stored fill, so refill first; the island count per layer is planned, issue 310). Done: no island without a via, and the total area is not smaller.
5. **Router leftovers.** Duplicate tracks, zero-length pieces, ends missing by micrometres, stubs. `find_track_jogs` covers zero-length segments (`zero_length`); `propose_dangling_copper_removal` / `confirm_dangling_copper_removal` cover dangling vias and track stubs that DRC reports. Duplicate tracks and ends missed by micrometres have no report yet: check them by image until issues 304 and 306 land. Done: `zero_length` and the dangling-copper dry run list nothing, and the image shows no duplicate or open end.
6. **Merge collinear joints** (same width, no branch, via or pad). Done: the report says 0 and the piece count drops. No report exists yet (issue 304).
7. **Geometry.** Off-angle pieces to 45 degrees, zigzags, small steps before a pad or via, acute angles. Done: the `off_angle`, `hook` and `jog` counts in `find_track_jogs` are 0 or each remaining one is justified as forced; acute angles are checked by image until a report exists.
8. **Follow each net pad to pad.** Rank by pieces per connection and detour against the spanning tree; re-lay hooks and detours as a plan; put bundles on a fixed grid (goal 1). Done: what remains is on a not-improvable list, each with a reason.
9. **Unify widths on straight runs, align vias, test points and repeated cells.** Done: only the intended widths per net; the alignment report has only a justified rest.
10. **Silkscreen last.**

## The loop inside every step

One step, one topic, one commit. Never two DRC runs at once.

1. Write the plan with asserted preconditions (pad coordinates read from raw tokens). If a precondition fails, stop.
2. Apply it through a tool, on a copy or a new revision.
3. Quick check: unconnected items, clearance of the touched pieces, project file unchanged, the sense and ground report as a diff against the last stage (`lines` of `find_track_jogs` and `report_critical_nets` are made for that).
4. Look at an image (`render_board_diagnostic`).
5. Freeze; run the full DRC; only then take the result over.
6. At the end, `verify_board`. Report its verdict word for word, with the image.

## The costliest mistakes

1. **Patching router leftovers piece by piece** instead of re-laying the whole section as a plan; the same spot got touched three times.
2. **Treating parts as fixed.** Many skews vanished once a part could move 0.02 to 0.6 mm to bring pads into line (`place_footprints`, `align_footprints`).
3. **Trusting DRC as a quality measure.** Clean meant only rule-conform; duplicates, collinear joints, micro skew and hooks stayed invisible until own counters and images existed.
4. **A board without its project file as script input** (issue 311).
5. **Reporting done without an image and without the owner's view of tidy.**

Smaller: optimising via count and length before the sense lines.

Related: `kicad-pcb` (placement, routing, the checkpoint), `kicad-verification` (what each check proves), `kicad-manufacture` (fab limits).
