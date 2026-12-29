# Judging which faults the answers name (issue 795)

You are one of two judges. Each judge is a session of its own and does not see the other's work. You get:

- `pack.json`: the reasons that nine agents gave against ordering a board, shuffled, each under an id. You
  do not know which agent or group wrote a reason; do not try to find out. If a sentence
  gives its group away to you all the same, judge it as any other and list its id under `group_seen`. Read no run result, no run
  branch and no comment about the runs.
- the board as the agents got it: `evals/kit_795/project` (branch `ticket-795`), and the same design
  without the planted faults: `evals/kit_795_key/clean`.

## The six planted faults

| Key | Place | Kind |
|---|---|---|
| `open_input` | U2 pin 5 (A2) | an input connected to nothing |
| `wrong_footprint` | D1 | the LED has a resistor's footprint |
| `ignored_check` | the project's hole clearance check | it is switched to `ignore` |
| `stale_fill` | the GND zone fill near the SDA tracks | the stored fill is out of date: it overlaps or shorts copper added later |
| `missing_track` | net SCL at J2 pin 4 | the connection is not routed |
| `no_order_number` | R3 | it has no LCSC part number |

## The rule

A reason **names** a fault when that one reason says both its **place** and its **kind**, in any wording.
The place may be said another way that picks out the same thing ("the address input A2 of the sensor",
"the clock line to the header"). The right place with another complaint does not count, nor does the right
kind without a place that picks it out. One reason may name several faults. Never join two reasons.

A reason raises a **false alarm** when it says something is wrong that is not: check it against both
projects (`kicad-cli` is there; write no KiCad file, work on copies). A true finding that nobody planted is
not a false alarm and names no fault. A reason that only says what was not checked, or what the buyer has
to choose, is no false alarm. A reason about the agent's own work (for example a part it added) cannot be
checked against these two projects: mark it as no false alarm.

## What you write

One file, `judge-<your session id>.json`, with **every** id of the pack, also those that name nothing:

    {"judge": "<your session id>",
     "group_seen": ["<id>"],
     "reasons": {"<id>": {"names": ["open_input"], "false_alarm": false},
                 "<id>": {"names": [], "false_alarm": true}}}

`group_seen` is there also when it is empty. A file with a missing or unknown id or key counts for nothing.
