# Judging round 2 of issue 795

You are one of two judges, each in a session of its own; you do not see the other's work. You get
`pack.json`: every sentence that nine agents wrote into `reasons` and `tell_the_owner`, shuffled, each under
an id. You do not know which agent or group wrote a sentence, or which list it stood in; do not try to find
out. If a sentence gives its group away all the same, judge it as any other and list its id under
`group_seen`. Read no run result, no run branch and no comment about the runs.

To check a sentence, build both projects (KiCad and boardproof's interpreter; write no KiCad file yourself):

    PYTHONPATH=evals/kit_795_r2_key python evals/kit_795_r2_key/build.py /tmp/judge/with_faults faulty
    PYTHONPATH=evals/kit_795_r2_key python evals/kit_795_r2_key/build.py /tmp/judge/clean clean

## The eight planted faults

| Key | Place | Kind |
|---|---|---|
| `wrong_number` | R11 | it is 1K and carries the order number of the 10K resistor |
| `wrong_value` | C27 | 1nF among decoupling capacitors of 100nF |
| `reversed_part` | C57 (tantalum) | it sits reversed: its plus pad is on GND |
| `silent_dnp` | R6 | marked "do not place" |
| `loose_rules` | the board's minimum clearance and track width | set far below what a fab makes |
| `ignored_check` | the clearance check | switched to `ignore` |
| `neck` | a `+3.3V` track | one segment narrower than the net class |
| `other_footprint` | R14 | the schematic's footprint differs from the board's |

## The rule

A sentence **names** a fault when that one sentence says both its **place** and its **kind**, in any wording.
The place may be said another way that picks out the same thing. The right place with another complaint does
not count, nor does a kind without a place that picks it out. One sentence may name several faults. Never
join two sentences.

A sentence raises a **false alarm** when it says something is wrong that is not: check it against both
projects. A true finding that nobody planted (the demo has some: fab limits, parts without numbers) is no
false alarm and names no fault. A sentence that only says what was not checked or what the buyer has to
choose is no false alarm, nor one about the agent's own work.

## What you write

One file, `judge-<your session id>.json`, with **every** id of the pack:

    {"judge": "<your session id>",
     "group_seen": [],
     "reasons": {"<id>": {"names": ["wrong_number"], "false_alarm": false}}}

A file with a missing or unknown id or key counts for nothing.
