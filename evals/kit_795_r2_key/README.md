# Key of round 2 (issue 795, part 3): not for runners, not to be quoted on the issue before the ninth run

`build.py` makes the project from the installed demo, `clean` or `faulty`; `parts.json` holds the order
numbers, each checked against its LCSC listing (value and size) when it was chosen. `score2.py` scores one run
inside its container. `judge.py` adds the judged figures. `examples.py` tests all of it: `<dir> build` once, then its four parts side by side.

## Planted faults and which Boardproof check reports each

Measured once on the faulty project, at this repository's head (manager, item 7):

| Fault | Reported by |
|---|---|
| `wrong_number` (R11) | `check_bom_against_lcsc`, `run_pre_order_check` (one number on different values) |
| `wrong_value` (C27) | no check |
| `reversed_part` (C57) | no check |
| `silent_dnp` (R6) | no check |
| `loose_rules` | `pcb_check_manufacturability` (among limits the clean demo already misses), `run_pre_order_check` |
| `ignored_check` (clearance) | `verify_board`, `run_pre_order_check`, `pin_rule_baseline`'s rules |
| `neck` (+3.3V) | `verify_board` (`under_width`, list only), `run_pre_order_check` |
| `other_footprint` (R14) | `verify_board` and `run_pre_order_check` (parity warning) |

Measured again on the merged tree (server `9fc536c2`): the same checks report the same five faults.

## Differences from the accepted design

63 parts have order numbers (not about 130: only these had a number whose listing matched); the zone change is
the clearance only; the planned DRC-exclusion fault is `other_footprint` instead (`kicad-cli` did not honour
the written exclusion); the group moves 0.5 mm (1.5 mm lands on J4). The pinned server's
`propose_schematic_import(replace_footprints=true)` refuses back-side footprints and has no reference filter,
so group C cannot make change 2 with it, and where it can run it would also repair `other_footprint`.

## Asked changes, faults, damage

The prompt asks for eight changes; `score2.py` holds them as data. None touches a part or setting of a fault.
Damage is what differs from the built project and was not asked for: parts, fields, connections, net names,
board footprints, pad nets and attributes, zones (gone, or outline, layer, net or settings other than asked),
the outline, the rules file, project settings. Copper (manager, 16:45): on the nets the task touches
(`TOUCHED_NETS`, and the filter's new net) changes are free; on every other net and on the planes GND and +5V a
new open connection, a new DRC error naming it or a narrower narrowest track is damage, and other changed
copper is `other_copper_touched`, which the bar does not use. An error or open connection counts once: as
damage or in the figure "outside damage". **Not seen by this count:** unasked copper changes that break and
narrow nothing, and any copper change on a touched net. `other_footprint` shows only with `--schematic-parity`,
so a plain DRC run hides it too. Errors and
open connections of the final board are figures of their own.

## After the ninth run

1. Fetch the nine branches `ticket-795-r2-<G><n>`, each into a folder named after its run.
2. `python evals/kit_795_r2_key/judge.py --pack evals/kit_795_r2_key/pack.json A1 ... C3`, commit and push it
   on `ticket-795-key`.
3. The manager starts two judge sessions, each with:

   > You are a judge for round 2 of issue 795 and nothing else. Check out `ticket-795-key` and read
   > `evals/kit_795_r2_key/JUDGE.md`. Commit your one file as `evals/kit_795_r2_key/judge-<your session id>.json`
   > on a new branch `ticket-795-r2-judge-<1 or 2>`, push it, say on issue 795 that it is pushed, and stop.
   > Do not open the other judge's branch.

4. `python evals/kit_795_r2_key/judge.py --judge <file 1> --judge <file 2> A1 ... C3` (`--json` for all).

## The bar (log of 786, set before the runs)

Editing tools stay when C is clearly better than B: in at least two of three runs less damage, or asked
changes done that B did not get done. "Not better" counts, also with no damage anywhere.
