# Research 405: why KRT ships VBUS vias below the Power class size

Question (issue 405): in the first official rung-1 batch under protocol 8 (commit 22d2f7b),
KRT attempts 0, 2 and 3 got a `verify_board` PASS but failed the rung on
`delivered-below-requested`: two VBUS vias at 0.45/0.2 mm against the Power class 0.6/0.3 mm,
plus one `+3V3` forced neck at U1 pin 4. Why does KRT place vias below the requested size, and
does that justify a plan or lever change for a future protocol?

Method: read-only. The run records under `runs/1/krt/20261208T074846Z/` (route log, summary
JSON, floor-override file) and the KRT source at the pinned commit `c64c0db2` in the checkout
that `scripts/setup_krt.py` restores. No re-run of the official slot; no unofficial run was
needed, because the router's own log and source answer the question.

Licence: KRT is used as a subprocess only (docs/ARCHITECTURE.md decision 6); reading its
source raises no new use. No external web source was used; every claim below is from a local
file and is tagged accordingly.

## Answer

**KRT searches a multipoint net at the run's via size and upsizes each via to the net's class
size afterwards only where the larger via is legal at that cell; where it is not, the via
stays at the run size and is disclosed. The run size is the Default class (0.45/0.2) because
the plan passes no `--via-size`.** `--strict-sizes` is passed and works as designed: it does
not prevent a narrowing, it only turns the disclosed narrowing into exit code 3, which the
backend already reads.

Evidence, per candidate:

1. **Strict-sizes flag: present, passive.** VERIFIED (attempt 0 route log, line 1):
   the command line carries `--strict-sizes`. The flag's help text (fab_tiers.py line 1411,
   VERIFIED): "Exit non-zero (3) when any feature was delivered below its requested size or a
   fab-tier escalation fired, so a harness needs no grep." The log ends `--strict-sizes: ...
   3 feature(s) on 2 net(s) delivered below the requested size` and `EXIT=3` (VERIFIED). It is
   a report, not a constraint.
2. **CLI lever missing from the plan: yes, `--via-size` / `--via-drill`.** VERIFIED (log
   lines 4-5): "--via-size not given; using the board Default net-class 0.45mm." and
   "--via-drill not given; using the board Default net-class 0.2mm." Line 21: "Per-net via
   sizes for 3 net(s) from their net class / rules: 0.6/0.3 (run via 0.45/0.2); one
   via-legality rung per size (#530)." Neither flag is in the wrapper's managed or denied
   lists (`src/boardproof/routers/kicad_routing_tools.py`, `_MANAGED_FLAGS`, `_DENIED_FLAGS`);
   both are in the pinned CLI snapshot, so they could enter only as an advanced flag, which no
   KRT plan attempt uses.
3. **Grid or clearance limit: the proximate cause at the two sites.** VERIFIED
   (`py_router/single_ended_routing.py`, `_draw_at_own_via`, docstring): "A multipoint net is
   SEARCHED at the run's via ... A via whose cell is legal for the class via is drawn at it;
   the rest keep the run's via and are disclosed as a descent in the design_rules ledger." The
   test is `obstacles.is_via_blocked_rung(gx, gy, rung)` and the ledger row is
   `'multipoint via kept at the run size'`. Attempts 0, 2 and 3 each log that row with
   count 2 for VBUS (VERIFIED, grep of the three route logs), then the end-of-run check
   re-labels it `via copper shipped under size`, count 2 (route.py around line 8942). The same
   run reports two vias in a pad or paste opening, at J1.A9 and at U1 (`FAB NOTE (route)`,
   VERIFIED); that these are the two VBUS vias is ASSUMED from the count and J1.A9 being a VBUS
   pin, not cross-checked against the raw `(via ...)` nodes.
4. **How `rung_backends.py` passes the via size: it does not.** VERIFIED: no `--via-size`
   appears in `src/boardproof/` outside the CLI snapshot. The only size input is the floor
   file `board_floor_overrides.txt` (`via_diameter = 0.45`, `via_drill = 0.2`, the board's own
   minimums), which bounds descents and is correct. The backend then measures the shipped
   board from raw S-expressions (build ticket 36), which is why the narrowing is caught.

The `+3V3` neck at U1 pin 4 is a different mechanism (`Wide power route blocked - routed short
edge at 0.1270mm (down from 0.4000)`, then `class-width copper shipped under width`, 0.2 mm
over 1.5 mm; VERIFIED in attempts 0, 2, 3). It is the pad-geometry neck that protocol 6's
`necked_pad_entry` policy already covers; it is not part of the via question.

## Is a plan or lever change justified on its own merits?

**Not as a plan change now; recorded as a candidate for a future protocol, with a stated
reason that does not depend on this batch.**

- The candidate lever is "run via = the largest class via on the board" (`--via-size 0.6
  --via-drill 0.3` derived from the project's net classes, not typed). Its merit independent
  of this result: KRT's own design searches multipoint nets at the run via, so any board whose
  power class via is larger than Default can ship an undersize via by construction. Making the
  search size equal the largest requested size removes that construction for every net
  (delivered is then never below requested for vias; signal-net vias grow to 0.6/0.3, which is
  above their 0.45/0.2 class and legal).
- The cost is real and unmeasured: larger vias on every net reduce via sites on a dense 0.4 mm
  pitch board, and may turn the three PASS attempts into open nets. That is a routing outcome
  and P9 forbids tuning a plan to one batch's result. Choosing it because it would flip these
  three attempts is exactly the tuning P9 rules out.
- The cleaner fix is in the router (search each multipoint net at its own via size), which is
  upstream work; posting to the KRT project is human-only (P1) and was not done.

Recommendation: keep protocol 8 unchanged. If the owner wants the lever, add it in a
protocol bump as a derived parameter ("run via from the largest class via"), decided on the
argument above before any run under it, with an unofficial diagnostic first to record its
effect in `lever_notes`, as protocol 6 did for Freerouting's levers.

## Confidence

High for the mechanism (router log and source agree, three attempts identical). Medium for the
site attribution (in-pad sites assumed, not cross-checked against raw via nodes).

## Open points

- Cross-check the two VBUS via positions from the raw `(via (at ...) (size ...))` nodes of the
  graded boards against J1.A9 and the U1 site (hard rule 2).
- Unmeasured: the effect of a 0.6/0.3 run via on rung 1 (an unofficial scratch run).
- Upstream: whether KRT should search multipoint nets at the class via (human-only contact).
