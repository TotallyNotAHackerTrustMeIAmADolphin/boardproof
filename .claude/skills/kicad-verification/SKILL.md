---
name: kicad-verification
description: Use when checking whether a KiCad design is correct or ready -- e.g. "check my design", "run DRC", "does my SPICE netlist match the schematic", "run ERC", "is this ready to fab", "are there any violations", "check for collisions/overlaps". Wraps this project's own `verification` MCP toolset (pcb_run_drc, pcb_check_placement, sch_run_erc, pcb_check_collisions, pcb_validate_proposed_placements, report_clearance_coverage, check_decoupling_placement).
---

# Verification workflow

This project's core design principle is **geometry over vision**: correctness comes from structured DRC/ERC/collision queries, never from rendering an image and looking at it. Follow this when asked to check a design:

## Files beside this one

- `finders.md`: read the entry of a checking tool before you use it or report its result.
- `reading-the-gate.md`: read when you report a `verify_board` or `run_pre_order_check` answer, or a run timed out.
- `clearance.md`: read before you rely on a clean DRC of custom rules.
- `traps.md`: read before you save, copy or refill a board, or change a `.kicad_dru`.

## Which check answers which question

| Question | Tool |
|---|---|
| Is this board ready? (the only verdict) | `verify_board` |
| What is wrong on the board; on the schematic | `pcb_run_drc`; `sch_run_erc` (`check_project` for a hierarchy) |
| Did parts overlap; is there room | `pcb_check_collisions`, `pcb_validate_proposed_placements`, `pcb_check_placement` |
| Do the custom rules load and fire | `report_clearance_coverage` (item 7) |
| Capacitor at its supply pin | `check_decoupling_placement` (item 8) |
| Ground pads far apart through copper | `check_ground_copper_paths` (10) |
| Footprint against library; symbol flags against footprint | `compare_footprints_to_library` (11), `check_symbol_flag_parity` (13) |
| Copper a fill dropped; fill islands | `find_cut_off_zone_areas` (12), `find_zone_fill_pieces` (19) |
| Routing looks: jogs, widths, alignment, bundles, detours | `find_track_jogs`, `find_track_width_changes`, `find_alignment_offsets`, `report_track_bundles`, `find_track_detours` (14-18, 20) |
| Sense pairs, critical nets | `report_sense_pairs`, `report_critical_nets` (16, 21) |
| Power nets left in Default; path got narrower | `find_default_class_power_nets` (22), `compare_copper_width` (24) |
| Open holes under paste | `check_vias_in_pads` (23) |
| Test points and mask openings | `check_testpoint_distances`, `report_mask_opening_distances` (25) |
| Pin voltage limits | `check_net_voltage_limits` (26, and "Voltage limits" below) |
| Schematic against a SPICE netlist (topology only) | `compare_spice_netlist` (28) |

## Rules

1. **`pcb_run_drc` is one DRC run, not the acceptance gate** (its output says `not_the_gate`); its answer is short, with complete counts and the file that holds every item. `sch_run_erc` is the authoritative ERC. A long answer of it, and of the other checks with long lists, is short: every kind of finding and every kind of not-checked reason with its count (texts that differ only in numbers, references or net names are one row), a few items under `listed`; report the rest from the file at `full_lists.path` (or `detail=true` when none could be written). "Is this board ready" is answered only by `verify_board`. Never report a design as DRC-clean from `pcb_check_placement` alone, and check placement questions with the tools, not a render.
2. **Evidence-gated verdicts, the habit that matters most.** Every tool returns a `status`. If it is anything other than a clean pass, say so: never report "looks good" or "passed" when the check was partial, errored or could not run. `incomplete` is not clean. `none_found`, `all_checked_within_bound` and `all_checked_paths_ok` are no pass words: report them only together with `coverage_complete` and what was skipped.
3. Fix a *class* of violation across the board in one pass, not one instance and re-check, repeatedly.
4. A violation with no clean fix after a reasonable number of attempts is surfaced, not forced: do not move a part to clear a rule without checking it still makes electrical and mechanical sense.
5. **Read complete lists, never samples or counts.** A board is routed or done only on a `verify_board` PASS ([docs/TESTING.md](https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof/blob/main/docs/TESTING.md)): zero unconnected items on every net, zero error-level DRC, all zones filled, all from `kicad-cli`. Report the full per-net unconnected list and the full violation list (when the answer has `truncated` or `full_lists`, read `full_lists.path` and report each count and the path). Pass every entry of `tell_the_owner` on to the owner. `pcb_run_drc` reports `violation_count: 0` on a completely unrouted board, and a sampled check once declared a board done with 13 signal-net connections missing. A PASS stands only with `verdict: PASS` and `stale: false` for that file; anything else is no PASS. A run that hits `time_limit_s` makes the verdict INCOMPLETE, never PASS. Name every new warning (`warnings_since_pin`); `not_compared` means nothing is known about new ones (`reading-the-gate.md`).
6. Renders and SVG/PDF exports are never the basis for a correctness claim (how a routing looks is judged by looking: `kicad-pcb`). A 3D render of a copied board (`kicad-cli pcb render`) needs its model folder beside it, else parts are missing or drawn from another file without a message (`check_project` names unresolved `model_paths`).
7. **Never hand-edit a KiCad file** (`.kicad_sch`, `.kicad_pcb`, `.kicad_sym`, `.kicad_mod`, `.kicad_pro`, `.kicad_dru`), and never take positions from `kicad_tools` convenience properties without checking the raw S-expression.
8. **A clearance rule that never fires proves nothing** (`report_clearance_coverage`): KiCad drops every rule of a `.kicad_dru` with one defect, silently. Report `partial` and `may_be_overridden_by`, never a guess.
9. Load and save a board only as `<project>.kicad_pcb` beside its `.kicad_pro` and `.kicad_dru`, or netclasses and custom rules go missing and a DRC still looks clean. A save keeps the stale zone fill: refill before saving, and read every `.kicad_dru` diff line by line (`traps.md`).
**Two more rules** (not item numbers of the files):

- **Voltage limits** (`check_net_voltage_limits`): take a limit only from a datasheet you read, never from memory, and never raise one to get rid of a finding; leave a pin `unknown` and report it open when you did not find its limit. `ok` means within the limits you gave, not that the circuit is safe.
- **Vias in pads** (`check_vias_in_pads`): a via marked filled or capped must be stated in the ORDER, so tell the user. Record a finding as accepted only when the user decided it, with their reason.
