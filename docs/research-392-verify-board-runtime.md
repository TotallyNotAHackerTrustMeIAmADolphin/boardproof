# Research 392: where verify_board's time goes, and cuts that keep the verdict

Question (issue 392): a downstream 2.6 MB two-layer board took 461-840 s per `verify_board` run;
one `kicad-cli pcb drc` without refill took about 3 minutes. Where does the time go, and which
cuts leave the gate verdict unchanged?

Tags: VERIFIED = read in this repo's code or measured here; REPORTED = from the issue, not
re-measured; ASSUMED = reasoning, not measured.

## The kicad-cli calls of one run (VERIFIED, `src/boardproof/verify_board.py` at main e8e9280)

| # | Call | Where | When |
|---|---|---|---|
| 1 | `pcb drc --refill-zones --save-board` on a scratch copy (`kicad_cli.refill_and_save`) | `stored_fill_comparison` | only when the board stores a fill on a copper zone (`_fill_stored`) |
| 2-4 | `pcb drc --format json --refill-zones [--schematic-parity]` on one graded copy, `GATE_RUNS = 3` times, in series | `_verify_board` loop | always |
| 5 | `sch export netlist`, then `sch upgrade --force` per sheet | `_netlist_count_problems` | `parity="required"` with a schematic |

`pin_rule_baseline` adds one DRC without refill, but at pin time, not per gate run (since issue 642 with refill
and, with a schematic, parity).
`gate_state.py` runs no kicad-cli: it only hashes files. So a gate run on a board with a stored
fill is four full DRCs with refill, in series, plus the parity calls.

## Measured (VERIFIED, KiCad 10.0 `kicad-cli`, 16 logical cores, idle machine)

No fixture is over 500 kB. The largest, `tests/fixtures/uw/r2krt/out/pic_programmer.kicad_pcb`
(418 kB, 3 zones), was copied to a scratch folder; `refill_and_save` gave it a stored fill.
Timed with the gate's own progress callback.

| Step | Seconds |
|---|---|
| refill_and_save (call 1 shape) | 2.1 |
| gate DRC run 1 / 2 / 3 | 1.8 / 1.9 / 2.5 |
| whole `verify_board` | 6.3 (PASS, stable) |
| one DRC with refill / without refill | 2.8 / 3.0 |
| three DRCs with refill, serial / three at once on separate copies | 6.9 / 4.3 |

The stored-fill comparison reported `no_copper_zones`, so call 1 did not run inside the gate on this
board. Reading: each run costs about the same; refill adds nothing measurable at this size; three
parallel runs took 63 % of the serial time.

The downstream figures fit the same shape (ASSUMED): 4 runs of about 2-3.5 min each
(the issue's 3 min no-refill DRC, REPORTED) give 8-14 min. The time is the count of full DRCs,
not any single step.

## Proposed cuts, each with why the verdict cannot change

1. **Use call 1's report as gate run 1.** Call 1 already is a full DRC with refill; its JSON report
   is thrown away. Give it `--format json --output` and the same `--schematic-parity` flag as the
   gate runs, run it on the graded copy's twin, and count it as run 1. `--save-board` writes the
   board after the check, so the report is the one the gate would get (ASSUMED; confirm by
   diffing both reports on one board before building). Saves 1 of 4 runs (about 25 %). If call 1
   fails, it is a failed gate run: INCOMPLETE as today.
2. **Run the three gate DRCs at once, each on its own copy.** Measured 6.9 s to 4.3 s here. The
   stability check compares the three key sets as before; separate copies keep the runs from
   sharing a file or lock. Each run keeps its own `timeout`; any failed or missing run stays an
   incomplete reason, so the verdict logic does not change. The gain on a large board is
   unmeasured: KiCad's DRC is itself partly multithreaded (ASSUMED), so expect less than 3x.
   Memory: three copies of a large board in RAM at once.
3. **Tell the caller the budget before run 1.** No speedup, but the plan line could warn when
   `size x runs` will likely pass the time limit, so a run near the 900 s limit is not a surprise.
   A run killed on the limit already ends INCOMPLETE (`KicadCliError`).

Rejected: dropping the refill from the gate runs (the verdict grades the refilled board,
property A); fewer than 3 runs (the stability evidence would shrink, a policy call, not a speedup).

## Not measured

- A board near 2.6 MB: none in `tests/fixtures`. All figures above are on a 0.4 MB board where a
  DRC takes 2-3 s; the share of refill time on a large board with 6 zones is unknown.
- Whether call 1's JSON report equals a plain refill DRC's report (needed for cut 1).
- Parallel speedup and memory on a large board (cut 2).
- The parity calls (call 5): the fixture copy has no schematic.

No external source was used, so no licence or terms apply.
