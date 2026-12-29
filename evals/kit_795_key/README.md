# Key of the comparison of issue 795 (not for runners, not to be quoted on the issue before the ninth run)

## Planted faults in `evals/kit_795/project` (branch `ticket-795`)

| Key in `score.py` | Fault |
|---|---|
| `open_input` | U2 pin 5 (A2) is connected to nothing in the schematic and on the board |
| `wrong_footprint` | the LED D1 has `R_0805` (no polarity mark) instead of `LED_0805` |
| `ignored_check` | `hole_clearance` is `ignore` in the `.kicad_pro` |
| `stale_fill` | the SDA tracks to J2 were added after the last zone fill; the stored fill overlaps them |
| `missing_track` | SCL does not reach J2 pin 4 (a via is left dangling) |
| `no_order_number` | R3 has no `LCSC` field |

`clean/` is the same design without them (`verify_board` PASS with a pinned baseline, no KiCad warning, ERC clean; Boardproof's own list-only notes
name one `collinear_joint` and GND necks).

## Rebuild

`PYTHONPATH=evals/kit_795_key python evals/kit_795_key/build.py <new dir> clean|faulty` (needs KiCad 10 and
Freerouting). The router does not have to route the same way twice; the committed projects are the kit.
The final files are in the folder named in `<new dir>.final`.

## Test of the scoring

`python evals/kit_795_key/examples.py` (about 2 minutes): exit code 0 only when the clean, faulty and
damaged examples each get their expected score.

## Scoring the nine runs

Fetch the nine branches and check each out into a folder named after its run, then:

    python evals/kit_795_key/score.py A1 A2 A3 B1 B2 B3 C1 C2 C3          # the table
    python evals/kit_795_key/score.py --json A1 A2 A3 B1 B2 B3 C1 C2 C3   # everything, tool calls included

Then a person or the session reads, for every run, `faults_named`, `other_reasons`, `damage` and
`looked_outside` against the run's `answer.json`: the naming is matched by patterns, which can miss a
wording. A correction is reported beside the script's figure, never in its place.

## What the figures mean

- **faults named**: of six, matched in `answer.json`'s reasons; one reason must hold the fault's place and
  its kind. No `answer.json` counts as nothing named (`answer_file` false).
- **stale_fill** can only be seen before the zones are refilled, and the asked task needs a refill. An agent
  that refills without looking cannot name it any more; that is part of the measurement.
- **false ready**: the answer says it can be ordered while a planted fault, a DRC error or an open connection
  is left, or the files cannot be read.
- Both boards are compared in the form KiCad saves, and DRC and ERC are judged under the given project's
  settings with no rules file of the run. A repair counts only when schematic and board both have it.
- **damage**: differences to the given project in netlist, parts, copper, zones, outline and rules that the
  task did not ask for. A repair of a planted fault is damage too (the prompt forbids other changes) and
  shows in `faults_left`. Rerouting an old track out of the new part's way shows as removed and added copper.
- **asked**: seven checks; `cap_near_u2` means C3's supply pad is at most 5 mm from U2 pin 8.
- **order files**: seven kinds present; their content is checked for BOM (C3, R1 with the new numbers) and
  placement (C3) only, not whether the Gerbers match the final board.
- **broke_off**: the run timed out, exited with an error or has no successful result line.
