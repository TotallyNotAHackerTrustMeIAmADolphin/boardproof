# Project-file, saved-fill and DRC traps

Part of the `kicad-verification` skill (SKILL.md beside this file; the item numbers are its numbers). Read before you save, copy or refill a board, or change a `.kicad_dru`.

27. **Project-file, saved-fill, and DRC traps (one-board field lessons, not vendor documentation):**
    - Load and save a board only as `<project>.kicad_pcb` next to its `.kicad_pro` and `.kicad_dru`. Otherwise netclasses and custom rules are missing, zones fill without them, and a refill DRC still looks clean (one board: 103 findings showed only on the saved fill). Saving into a project folder from outside it overwrote `.kicad_pro` with defaults (6 netclasses became 1, clearance 0.15 mm became 0).
    - A save keeps the stale zone fill: fill before saving, then run DRC without refilling so the saved fill is what is checked (`verify_board` checks the stored fill).
    - A full `kicad-cli pcb drc` check (`verify_board` runs one; `pcb_run_drc` neither refills nor checks parity) needs refill (or stored fill verified separately), all severities, schematic parity, and JSON output; the DRC copy must sit next to the schematic, `fp-lib-table`, and local library folder, or parity is missing.
    - The unconnected count does not show shorts (one board: a rip-up that ignored pads of displaced nets as obstacles made 21 shorts).
    - Silkscreen: reference designators of foreign footprints can sit far from the part, and a 0.035 mm part offset can trigger `silk_over_copper`; only the full DRC shows it.
    - After every `.kicad_dru` change, read the diff line by line (one board: a clearance dropped from 8 to 2.5 mm unnoticed).
    - For maintainers working on the write layer (never run raw `pcbnew` scripts to mutate boards): the `pcbnew` via width getter without a layer hangs on an assert dialog (pass a copper layer); keep a removed track object in a list or the track iterator throws; `FromMM(0.9)` returns `0.899999` (triggers `lib_footprint_mismatch`); and a save rounds to 4 decimals.
