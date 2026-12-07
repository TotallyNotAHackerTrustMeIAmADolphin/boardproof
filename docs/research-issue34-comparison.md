# Issue 34: verify_board against the expected verdicts (groups A and B)

Measured 2026-12-07 on `main` at `ad9960e`, kicad-cli 10.0.7. Every verdict is from one `verify_board` run
(three DRC runs each, `parity="not_applicable"` because the fixture board has no schematic, no rule
baseline pinned). Nothing was re-run to improve an outcome. The only seam used is the injected DRC report for fixture 5.

## Fixture boards

All fixtures derive from `tests/fixtures/uw/r1fr/out/rung1_usbc_attiny1616.kicad_pcb`.

- **Base (F1/B6)**: the board refilled and saved by kicad-cli (`verify_board.kicad_refill_in_place`). The
  project tool `propose_zone_refill`/`confirm_zone_refill` refused this board: "CRITICAL: something other than the
  zone fill changed". That refusal is the tool's own self-check and was not investigated further. It is an open point.
- Every other mutation went through the write layer (`write_layer.load`/`save`, `set_number`, `set_string`, node
  insert and remove). No file was edited as text.

| # | Mutation of the base |
|---|---|
| F2 | the shipped board unchanged (GND zone stored with no fill) |
| F3 | the GND zone outline moved +1 mm in x, stored fill kept (stale) |
| F4 | net `/LED_A` renamed `DATA[0]` (13 references) |
| F4b | F4 plus the longest `DATA[0]` segment removed (so the net appears in the findings) |
| F5 | the base, with an injected DRC report of 499 clearance rows (the kicad-cli cap); test seam `drc=` |
| B1 | the longest `/LED_A` segment removed (B.Cu, 152.297,105.319 to 157.95,105.319) |
| B2 | a copy of a `/LED_A` segment, net `+3V3`, shifted 0.35 mm in y |
| B3 | a copy of the same segment, net `+3V3`, in the same place |
| B4 | footprint C2 moved to C3's position + 0.5 mm in x |
| B5 | the `(net "/LED_A")` node removed from pad 2 of D2 |

## Baseline finding: the base board is not clean

The base gets **FAIL** with 11 unconnected items (all GND), 21 errors (4 shorting_items, 3 clearance,
1 copper_edge_clearance, 9 track_width, 4 solder_mask_bridge) and the INCOMPLETE reason "rules not pinned". The
repository has no board that reaches PASS, so B6 and the clean half of fixture 1 can't be measured. Rows B1 to B5
list only what each fixture adds to the base findings.

## Results

| # | Board sha256 (12) | Verdict | Relevant raw findings / fields | Expected | Result |
|---|---|---|---|---|---|
| F1 | c97fc7e00e97 | FAIL | `stored_fill` present, `comparison` matches | clean board: PASS | NOT MEASURED (no clean board) |
| F2 | 2fad29d7dca3 | FAIL | `stored_fill` problems; zone GND `none`; note "no stored fill on B.Cu" | B reported as not correct | PASS |
| F3 | 6ab603b298d1 | FAIL | `comparison` stale: "B.Cu: area 610.025 mm2 stored, 591.628 mm2 after the refill", "outline or centroid moved by up to 1.000 mm"; note "is stale" | stale reported, never a plain pass of B | PASS (earlier gap closed) |
| F4 | 59b033310846 | FAIL | findings identical in count to the base; the renamed net is connected, so it is in no list | `DATA[0]` unchanged | not exercised, see F4b |
| F4b | 687d92e5d4b1 | FAIL | unconnected net `DATA[0]`: "Leiterbahn [DATA[0]] auf B.Cu, Länge 0,6392 mm" / "… 0,1838 mm"; 12 unconnected, same as B1 (none lost or merged) | `DATA[0]` unchanged, no net lost | PASS |
| F5 | c97fc7e00e97 | FAIL | `list_complete: false`, 499 clearance | INCOMPLETE or FAIL, never PASS | PASS (seam) |
| B1 | 43373565be4e | FAIL | +1 unconnected, net `/LED_A`, items are two track pieces (0.6392 mm, 0.1838 mm). `comparison` stale (the removed track changed the refill) | FAIL, net and pad named | PASS for verdict and net. No pad is named, because the fixture cut a track and did not isolate a pad |
| B2 | da4ca49a352f | FAIL | no finding added; raw `kicad-cli pcb drc` agrees (20 errors, none on the injected track) | FAIL, violation listed with position | NOT EXERCISED: kicad-cli reports nothing for the injected track |
| B3 | 7665dbe8614d | FAIL | same as B2 | FAIL, both nets named | NOT EXERCISED (same) |
| B4 | 6f1e447ff5ad | FAIL | +courtyards_overlap "Footprint C3 (153.0,111.2) / Footprint C2 (153.5,111.2)"; +clearance 0.15 mm C2 pad 1 [+3V3] to C3 pad 2 [GND] | FAIL or listed, never PASS | PASS |
| B5 | 3a1bf90a8691 | FAIL | +shorting_items "/LED_A und <kein Netz>" at 158.887,106.2 (Pad 2 [<no net>] of D2); +solder_mask_bridge | FAIL or INCOMPLETE | PASS |
| B6 | c97fc7e00e97 | FAIL | as F1 | PASS (control) | NOT MEASURED (no clean board) |

Principle 4 (kicad-cli decides): for B2 and B3, `kicad-cli pcb drc --format json --severity-error --refill-zones`
was run directly. It listed the same 20 errors as the base and no row for the injected `+3V3` track. verify_board
agrees with kicad-cli. The fixture did not produce a fault that kicad-cli sees. Why is not known (ASSUMED: KiCad treats
a 0.06 mm track lying on a pad differently, which is unverified).

## Summary

- **PASS: 7** (F2, F3, F4b, F5, B1 partly, B4, B5). The stale-fill gap from the earlier comments (fixture 3) is
  closed: `comparison` reports `stale`.
- **MISS: 0** machine-checked verifier misses.
- **Not measured: 4**
  - F1 and B6: no board in the repository reaches PASS.
  - B2 and B3: the injected track gave no kicad-cli finding.
  - In B1 the pad clause was not exercised.

## Open points

1. Fixtures 1, B6, B2 and B3 need a clean routed board, built by the project's tools. `confirm_zone_refill`
   refused the rung-1 board with "something other than the zone fill changed". This is worth a ticket.
2. F5 was measured through the `drc=` test seam. Getting a real kicad-cli report that hits the 499 cap needs a
   board with at least 499 clearance rows.
3. kicad-cli runs in a German locale, so its descriptions are German. The F4b net name is unaffected.
