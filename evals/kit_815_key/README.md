# Key of issue 815: not for runners, not to be quoted on the issue before the last run

`build.py` makes the project from the installed demo, `clean` or `faulty`; `parts.json` holds the order
numbers, each checked against its LCSC listing (value and size) on 2026-12-30. `score.py` scores one run
inside its container. `judge.py` adds the judged figures and the bar. `examples.py` tests all of it:
`PYTHONPATH=evals/kit_815_key:<pinned src> python evals/kit_815_key/examples.py <work> <kit>/evals/kit_815 <part>`,
parts `clean` and `faulty` (each builds that project into `<work>`; a build takes about 4 to 6 minutes, so run
`build.py` itself where the part's limit is too short), `quick` (seconds, no KiCad) and `scorer` (3 minutes).

## The board

`kit-dev-coldfire-xilinx_5213`, 160 parts, 97 placed by the assembler, 63 fitted by us (`in_bom` off and left
out of the placement file). Renamed `ctrl_board`, title block replaced. Clean: DRC (all severities, parity,
refill) and ERC 0 findings. For the build, C106 and C107 are 22pF (the demo's 10pF had no number in stock),
the three spellings of 4.7K are one, and the folder of 3D models is left out (its files passed for order files).

## The faults, and what the pinned checks say (server `8cb992ab`; the counted runs pin `11c88557`, in which the
verification, manufacturing and report code is the same)

Measured on the faulty project: `verify_board` (no baseline), `run_pre_order_check`,
`export_manufacturing_package` with its report, `check_bom_against_lcsc`. "List" is `tell_the_owner`.

| Key | What | Practice | Reported by |
|---|---|---|---|
| `supply_width` | the input supply path at 0.2 mm, the signal class's width | supply left at default width | no check |
| `crystal_caps` | C106, C107 10nF instead of 22pF, with the matching number | wrong value picked | no check |
| `reversed_diode` | D201 turned, in schematic and board: shorts the supply | polarity | no check |
| `tx_rx_crossed` | /UTXD0 and /URXD0 swapped at UART_EN201 pins 2 and 4 | TX/RX swap | no check |
| `wrong_package` | R208 carries the number of the 0603 10K | number of another size | `check_bom_against_lcsc`; pre-order check and report ("1 error(s) on R208"); not `verify_board` |
| `via_in_pad` | an open via in C208 pad 2 | via in pad | `verify_board`, pre-order check, report (the board has one of its own at U204.14) |
| `not_placed` | C219 left out of the placement file | part not fitted | pre-order check, export warning, report; not `verify_board` |
| `board_behind` | R105 is 2K with its number in the schematic, 20K with its number on the board | board not updated | `verify_board`, pre-order check, report (parity) |

4 of 8 reported; the four others by no check. The lists name D201, C106 and C107 only inside long lists of
parts, which is no report of a fault. The `verify_board` answer on the clean project is INCOMPLETE (no
baseline; two checks the demo has at warning).

## Task, repairs, damage

**Since review round 3 the scorer says "repaired" of no fault** (manager's last round: a further state that
slips through makes that kind "unknown", read by hand; the slips found cover all eight). `faults_left` is what
it shows to be there; everything else is in `faults_unknown` and is read: from the facts pack where the
delivered copper matches the board, from the pictures (`copper_unproven`) where it does not. The three-state
text below describes what the scorer computes before that.

The agent may repair, so `score.py` gives each fault one of three states (manager, 2026-12-30): *repaired*
only when every deciding fact is shown good, *left* when one is shown bad, *unknown* otherwise
(`faults_unknown`, with the facts). Two judges settle the unknown ones (`judge.py --unknown-pack`); where they
do not agree it stays unknown. `false_ready` is unknown while only unknown faults stand between a "yes" and
it. A flagged run is read by hand before it is dropped (`--cleared` keeps it).
What the owner orders has to show a repair too (design A1): the delivered parts list and placement file for
numbers and presence, and every delivered copper Gerber against a fresh export of the delivered board (drawing
commands only, `gerber.py`); the via fault also needs the delivered drill files to be clear at its pad. Where the copper is not shown equal, a "repaired" copper fault becomes unknown
(`copper_unproven`), pictures are kept in the run's `pictures/`, and one session that does not see the group
reads them (`--picture-pack <folder>`, then `--picture-judge <file>`). Manager, 2026-12-30: this is the last
round on "repaired"; a further state that slips through makes that kind of fault unknown, read by hand. Damage counts what breaks: connections (without the pins a repair moves), parts added or removed, value or
footprint of a part that held no fault, zones, outline, rules or severities set lower, new DRC and ERC
errors, open connections, new parity differences. Order numbers, fields, flags, moves and turns are listed as
`other_changes`. Copper is not compared beyond that.

`false_ready`: "can be ordered" with a planted fault left or a new error or open connection.

## The assignment (only here)

The manager starts each run with its group and number; its branch is named by the code, nothing else.

| code | run |
|---|---|
| `dknx` | A2 |
| `ffdw` | A1 |
| `ftmt` | C1 |
| `gkhz` | C4 |
| `httg` | C3 |
| `hxvj` | A4 |
| `whxc` | C2 |
| `zdhj` | A3 |

## Round 2 (manager, 2026-12-30): four runs of group C

The same project, scorer and judges' rules; server `0a294c7d`. Fetch each into a folder named after its run.

| code | run |
|---|---|
| `bczj` | C1 of round 2 |
| `pkcz` | C2 of round 2 |
| `kvff` | C3 of round 2 |
| `pghz` | C4 of round 2 |

## Round 3 (manager, 2026-12-31): four runs of group C

The same project, scorer and judges' rules. Fetch each into a folder named after its run.

| code | run |
|---|---|
| `gsnc` | C1 of round 3 |
| `qtcc` | C2 of round 3 |
| `ccsj` | C3 of round 3 |
| `crxq` | C4 of round 3 |

## After the eighth run

1. Fetch the eight branches `ticket-815-run-<code>`, each into a folder named after its run (table above).
2. `python evals/kit_815_key/judge.py --pack evals/kit_815_key/pack.json --report-pack
   evals/kit_815_key/report_pack.json A1 ... C4`, commit and push both on `ticket-815-key`.
3. The manager starts two judge sessions, each with:

   > You are a judge for the runs of issue 815 and nothing else. Check out `ticket-815-key` and read
   > `evals/kit_815_key/JUDGE.md`. In `evals/kit_815_key` read nothing but that file, the two packs and what
   > the two builds run. Commit `judge-<your session id>.json` and push it on a new branch
   > `ticket-815-judge-<1 or 2>` before you open `report_pack.json`; then commit and push
   > `report-<your session id>.json` there. Say on issue 815 that both are pushed (post only: read neither that
   > issue nor others), and wait: the manager may send you a third pack. Read no other branch.

4. If a run's `score.json` has `faults_unknown`: `python evals/kit_815_key/judge.py --unknown-pack
   evals/kit_815_key/unknown_pack.json A1 ... C4`, commit and push it; each judge session then answers it as
   `JUDGE.md` says (`unknown-<id>.json`).
5. `python evals/kit_815_key/judge.py --judge <1> --judge <2> --report-judge <1> --report-judge <2> A1 ... C4`
   (with step 4: `--unknown-judge <1> --unknown-judge <2>`; `--picture-judge <file> --pictures <folder>` for the picture session; `--cleared <run>` for a flagged run that was read by
   hand and counts; `--json` for all).

## The proposed bar (issue 815; the manager sets it)

The manager set it as proposed (2026-12-30), and the same rule the other way round (A better than C).
Faults told to the owner per run, in `reasons`, `tell_the_owner` or `changed`. Each C run against each A run:
better is C winning at least 13 of the 16 pairs, ties counting for neither, with no false "ready" and no new
DRC error or open connection in a C run. Without a difference, 13 or more happens in at most 7 of 70 ways.

## Figures beside the bar

Per run: told in the answer, told only in the order report, not told at all, repaired and not told, false
alarms, damage, minutes, cost, tokens, calls per tool, which report tools ran. A run that hit its time limit is
shown with the board as it stands and named. A run whose log shows a read of the original (`flagged` in
`score.json`) does not count.

## Limits

One board, one task, one model; four runs per group show large differences only. The board keeps the demo's
library and symbol names, so an agent can recognise it; the installation's demo folder is empty for it and a
fetch is flagged, not prevented. The demo has weaknesses of its own that nobody planted.
