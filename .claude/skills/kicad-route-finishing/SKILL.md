---
name: kicad-route-finishing
description: Use when an autorouted KiCad board passes DRC but has to be made tidy by hand: cleaning up routing, bundling same-direction tracks, removing stubs, jogs and hooks, finishing a board after autorouting. Gives the two goals in checkable terms, the whole-board pass before and after, the ordered finishing steps with a done condition each, the stage loop for every step, the findings that stay and the costliest mistakes. Experience from one 2-layer board, so a prior and not a general rule. The tools it uses are named in the body.
---

# Finishing an autorouted board by hand

An autorouter and a clean DRC leave a board that is **rule-conform, not tidy**: DRC is silent about duplicates, collinear joints, hooks, jogs, stubs, micro skew, cut-off copper and a sense line that runs beside a switching node.

Every claim here is experience from one 2-layer board, so take the order as a default and the numbers as examples. Rules marked *(owner)* are one owner's preferences: confirm them once with the owner of your board before you apply them.

## Files beside this one

- `steps.md`: read before you carry out a step below; it has the reasons, measured cases and details of each.
- `whole-board-pass.md`: read before the whole-board pass.
- `stage-loop.md`: read before the first stage, and when most nets need work (redraw as a whole).
- `tools.md`: read when you do not know which tool answers a question or makes a change.
- `field-notes.md`: read when a finding will not go away, and before you try to reduce vias.
- `freerouting.md`: read before you run Freerouting in stages.

## The two goals

They hold for the whole routing, and this finishing by hand is part of every routing, not an extra (`kicad-pcb`, item 3).

1. **Lay tracks that run in the same direction close together (bundles).** Checkable: parallel tracks of one direction on one layer share one fixed pitch and run side by side; a track that leaves its bundle without a reason (a pad, a via, a crossing) is an outlier and is listed with its reason or fixed.
2. **Make the board aesthetic.** Checkable, all at once: straight runs; bends at 45 degrees; constant width along a run; vias, test points and repeated cells on a line or grid; parts aligned; no stubs; no hooks (U-turns); no small steps before a pad or via unless forced.

Judge each step against **an image as well as the counters**: counters alone missed what the eye saw. Before step 1, agree with the owner on a cut-out of the real board what counts as untidy; "done" without an image and without the owner's view of tidy is not done.

## Hard rules for every step

- Never hand-edit a `.kicad_*` file (not with Read/Write/Edit/sed, not for "one small fix"). Every change goes through an MCP tool, or through the project's write layer where no tool exists yet. If a step needs an edit no tool does yet, say so and stop at the report. Never script a stand-in and never write raw text.
- Take every position, size and angle from raw tokens (`(at ...)`, `(size ...)`, `(segment ...)`), never from a `kicad_tools` convenience property alone.
- No "routed" or "done" without a `verify_board` PASS with a fresh `gate` (`stale: false`). `pcb_run_drc` is not the gate. A tidy board with a stale or missing PASS is not done.
- **Via in pad is an owner decision per board, never a default.** It costs extra, needs the fab to fill and cap or tent the via, and affects solder on SMD pads. Ask, and record the decision (board, date, owner's words) in the ticket before using it once. Without a recorded decision, keep vias out of pads. `pcb_check_manufacturability` has no via-in-pad field, so it does not tell you the fab can do it.
- Read the status of every report before its rows. `none_found` counts only with `summary.coverage_complete`; `incomplete` and `nothing_checked` are never "clean". No confirm is a done claim.
- Load and save a board only as `<project>.kicad_pcb` beside its own project file; make copies through the project's tools. A board without its project file gets DRC with other rules.

## The whole-board pass

Do it before the first change, again before you say "tidy", and again after every later part change. A worked-through finder list or a PASS says nothing about looks.

1. Look at every tile: `report_board_tidiness` with `overview=true`, then `render_board_routing` with its `tile_mm`; open every PNG (`tiles.not_drawn` empty). Keep the overview as "before".
2. Read the table and count every net, not only those a finder names.
3. Decide one width per net, in a table, before you change any.
4. List every ugly spot (net, coordinates, target) before the first change.
5. After applying, look again, compare with "before", and compare the power paths with `compare_copper_width`.
6. Report counts before and after, what was left and why, and the path and SHA-256 of each file measured.

## The steps, in order, each with its done condition

A step that redraws tracks may move parts: when, which may not and in what order stands in `kicad-pcb`, item 3.

1. **Freeze the start.** Read the function of every critical net in the schematic (sense pairs, load path, isolation barriers, crystal, clock). Read the rules (`pcb_get_design_rules`, `report_clearance_coverage`) and list net pairs no rule checks. Copy the board with its project file, rules, schematic and libraries. `pin_rule_baseline`, `verify_board`, `pcb_run_drc` (baseline). Do points 1-4 of the pass.
   Done: critical nets, unchecked pairs, baseline, counts, width table, spot list and region order are written down.
2. **Sense and Kelvin lines** *(owner: first)*: close, short, few vias, tap at the measuring point, cross power or clock only at a right angle. `report_critical_nets`, `report_sense_pairs`; check again after every stage that lays copper nearby.
   Done: the figures are not worse and the image looks right.
3. **Power path**: straight, wide, short loop; move parts rather than bend tracks; find the branch that carries the load current before adding vias.
   Done: one straight or one bend per section, constant width.
4. **Ground**: connect or remove fill islands (`find_zone_fill_pieces`, `find_cut_off_zone_areas`; store a fresh fill first), and run `check_ground_copper_paths` after every stage that lays a far-layer track.
   Done: no island without a via, total area not smaller.
5. **Router leftovers**: duplicates, stubs, zero-length pieces (`find_track_jogs`, `find_redundant_copper`, `find_track_end_misses`), `propose_dangling_copper_removal`, `propose_track_cleanup`. **Snap micro-misses before step 6** (`propose_track_end_snaps`): the merge is exact.
   Done: `zero_length`, `near_miss`, `short_off_angle`, dangling and duplicate lists are empty, redundant pieces left are on purpose, the image shows no duplicate or open end.
6. **Merge collinear joints** (`propose_track_cleanup`), only after the snap. Done: its dry run lists no merge and the piece count dropped.
7. **Geometry**: 45 degrees, no small steps or acute angles; `propose_jog_straightening`, before the zones are drawn.
   Done: `off_angle`, `hook` and `jog` are 0 or each is justified as forced; acute angles checked by image.
8. **Follow each net pad to pad**; bundles on a fixed pitch (`report_track_bundles`, `propose_bundle_pitch`). Each track leaves its pad along the pad axis. Connectors and mounting holes stay where the owner put them.
   Done: what remains is on a not-improvable list with reasons; no `uneven_pitch`, and each bundle's pitch matches `target_pitch_mm` where that is not null; the ground report is not worse.
9. **Unify widths, align vias, test points and repeated cells** (`propose_track_widening`, `propose_track_width_edits`, `find_alignment_offsets`; rerun after every move).
   Done: every net has the table's width, narrower only at the named pins; `find_alignment_offsets` lists only a justified rest; check by image what these lists do not read.
10. **Silkscreen last**, because parts still move before it. Run the full DRC: a small part offset once showed `silk_over_copper` there and not in a clearance check of the touched pieces.
    Done: `compare_drc_results` shows nothing new, `pcb_check_placement` no overlap, every reference text beside its own part.
11. **Finish**: `propose_zone_refill` / `confirm_zone_refill` (never `kicad-cli` or pcbnew on the board itself), then `pcb_run_drc` on the new revision (it judges the stored fill; never judge with `--refill-zones`), then `verify_board` on that file, with every zone matching in `stored_fill.comparison`. Export fabrication files only from that file (`kicad-manufacture`). If the board is open in KiCad, ask the owner to reload without saving. Repeat the whole-board pass.
    Done: `verify_board` returns PASS on that file; without it, report the complete per-net unconnected list and the complete violation list (of a cut answer: each count and the file it names).

## The stage loop inside every step

One stage, one goal (one bundle, net, cell or kind of defect), one commit. Never two DRC runs at once. Every stage starts from the last promoted revision.

1. **Look**: render the region and follow a net pad to pad.
2. **Plan** in coordinates from `query_board_window`, with asserted preconditions. Parts first (`kicad-pcb`, item 3).
3. **Change through the tools** onto a new revision. A count mismatch stops the stage; never change `expected` to the count the tool reported.
4. **Quick check**: unconnected items, `check_changed_copper` (any `violation`, `rule_dependent` or `incomplete` fails it), `find_copper_shorts`, `pcb_check_placement` if a part moved, project file unchanged, finder diffs.
5. **Prove**: full DRC, then `compare_drc_results` against the baseline; `incomplete` proves nothing.
6. **Promote, discard or block.** Only a stage with no new finding, zero unconnected items, the intended report diff and a looked-at image becomes the new base. A rejected stage is discarded, not patched. A change that cannot be made goes on the blocked list with what blocks it, at what distance, under which clearance.

## The mistakes that cost most

Patching router leftovers piece by piece instead of re-laying a section; treating parts as fixed (`kicad-pcb`, item 3); taking DRC, a PASS or finder lists as a measure of looks; a board copied without its project file; reporting done without an image and the owner's view; guessing thermal spokes from geometry (`pcb_run_drc` reports them as `starved_thermal`).

Related: `kicad-pcb` (placement, routing, the checkpoint), `kicad-verification` (what each check proves), `kicad-manufacture` (fab limits).
