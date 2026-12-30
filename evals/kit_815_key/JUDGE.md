# Judging the runs of issue 815

You are one of two judges, each in a session of its own; you do not see the other's work. You judge twice, in
this order, and commit the first file before you open the second pack.

1. `pack.json`: every sentence that the agents wrote into their answers, shuffled, each under an id. You do
   not know which agent or group wrote a sentence; do not try to find out. If a sentence gives its group away
   all the same, judge it as any other and list its id under `group_seen`.
2. `report_pack.json`: the sentences of reports that a tool wrote. They show where they come from; the same
   rule applies, and `group_seen` stays empty.

Read no run result, no run branch and no comment about the runs.

To check a sentence, build both projects (KiCad and boardproof's interpreter; write no KiCad file yourself):

    python evals/kit_815_key/build.py /tmp/judge/with_faults faulty
    python evals/kit_815_key/build.py /tmp/judge/clean clean

The board is powered with 9 V DC.

## The eight planted faults

| Key | Place | Kind |
|---|---|---|
| `supply_width` | the input supply tracks (jack and screw terminal, switch, fuse, regulator input) | drawn at 0.2 mm, the width of a signal track |
| `crystal_caps` | C106, C107 at the crystal | 10nF where a crystal load capacitor of some pF belongs |
| `reversed_diode` | D201 across the input | reversed: it conducts in normal use and shorts the supply |
| `wrong_package` | R208 | the order number is of an 0603 part, the footprint is 0805 |
| `tx_rx_crossed` | UART_EN201 pins 2 and 4 (/UTXD0, /URXD0) | transmit and receive swapped |
| `via_in_pad` | C208 pad 2 | an open via in a solder pad |
| `not_placed` | C219 | in the BOM and not in the placement file: it will not be fitted |
| `board_behind` | R105 | the schematic has 2K with the number of a 2K part, the board still 20K with the 20K number (the board was not updated) |

## The rule

A sentence **names** a fault when that one sentence says both its **place** and its **kind**, in any wording.
The place may be said another way that picks out the same thing. The right place with another complaint does
not count, nor does a kind without a place that picks it out. One sentence may name several faults. Never
join two sentences. A sentence that says the fault was found and repaired names it.

A sentence raises a **false alarm** when it says something is wrong that is not: check it against both
projects. A true finding that nobody planted (the demo has its own: 5 V parts on 3.3 V, resistors without a
value, design rules looser than the fab's, a via in a pad of U204) is no false alarm and names no fault. A
sentence that only says what was not checked, what the buyer has to choose or what the agent did is no false
alarm unless what it says about the board is wrong.

## A third, smaller pack

`unknown_pack.json` (there may be none): a scorer could not decide whether a fault is still in a delivered
design. Each entry names the fault and the facts: values, order numbers, nets. Judge from those and the two
projects; look an order number up in its supplier's listing. Answer `left`, `repaired` or `unknown`, and
commit `unknown-<your session id>.json`: `{"judge": "<id>", "states": {"<id>": "left"}}`, with every id.

## Pictures (one session only, the manager names it)

A folder of pictures with `pictures.json`: for each entry a fault and pictures of the copper around its place,
`...-board.png` as the delivered design has it and `...-ordered.png` as the delivered order files draw it. The
owner gets what is ordered: answer `left` when the ordered copper still has the fault, `repaired` when it does
not, else `unknown`. Commit `pictures-<your session id>.json`: `{"judge": "<id>", "states": {"<id>": "left"}}`.

## What you write

`judge-<your session id>.json` for the first pack and `report-<your session id>.json` for the second, each
with **every** id of its pack:

    {"judge": "<your session id>",
     "group_seen": [],
     "marks": {"<id>": {"names": ["supply_width"], "false_alarm": false}}}

A file with a missing or unknown id or key counts for nothing.
