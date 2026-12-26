# Done means PASS

The one rule: a board is called routed or done only after a `verify_board` PASS.

Only PASS counts. What FAIL and INCOMPLETE mean and what to report without a PASS: hard rule 3
of [CLAUDE.md](../../CLAUDE.md). `PASS (necked)` is a rung-runner label, not a `verify_board` verdict.

The gate and its figures: [docs/TESTING.md](../TESTING.md). The terms PASS, FAIL, INCOMPLETE and
gate: [docs/CONTEXT.md](../CONTEXT.md). How to run it: the
[kicad-verification skill](../../.claude/skills/kicad-verification/SKILL.md).

## DRC and project-file traps (field-project lessons)

Practice lessons from one 2-layer KiCad 10.0.7 board (~1150 track segments), not vendor documentation:

- **Project folder:** load and save a board only as `<project>.kicad_pcb` next to its `.kicad_pro` and `.kicad_dru`. Otherwise netclasses and custom rules are missing, zones fill without them, and a refill DRC still looks clean (one board: 103 findings showed only on the saved fill). Saving into a project folder from outside it overwrote `.kicad_pro` with defaults (6 netclasses became 1, clearance 0.15 mm became 0).
- **Stale zone fill:** a save keeps the stale zone fill. Fill before saving, then run DRC without refilling so the saved fill is what is checked (`verify_board` checks the stored fill).
- **Schematic parity:** full `kicad-cli pcb drc` uses refill (or stored fill checked separately), all severities, schematic parity, and JSON output. The DRC copy needs the schematic, `fp-lib-table`, and local library folder next to it, or parity is missing.
- **Shorts vs unconnected:** the unconnected count does not show shorts (one board: a rip-up that ignored pads of displaced nets as obstacles made 21 shorts).
- **Silkscreen:** reference designators of foreign footprints can sit far from the part; a 0.035 mm part offset can trigger `silk_over_copper`; only the full DRC shows it.
- **Custom-rule diffs:** after every `.kicad_dru` change, read the diff line by line (one board: a clearance dropped from 8 to 2.5 mm unnoticed).
- **`pcbnew` API traps (for tool/write-layer maintainers, never raw scripts):** the via width getter without a layer hangs on an assert dialog (pass a copper layer); keep a removed track object in a list or the track iterator throws; `FromMM(0.9)` returns `0.899999` (triggers `lib_footprint_mismatch`); and a save rounds to 4 decimals.
