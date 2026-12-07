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

## Issue 396: the clean base and the missing rows

Measured 2026-12-07 on `main` at `edd9772`, kicad-cli 10.0.7. The base is the new fixture
`tests/fixtures/verify_pass_base/` (zone_obstacle plus six F.Cu tracks from `add_traces`, GND zone on F.Cu, fill
stored by kicad-cli refill-and-save). Each fixture is a scratch copy with its own pinned rule baseline
(`pin_baseline_file`), so these runs carry no "rules not pinned" reason. One `verify_board` run each, `parity="not_applicable"`,
nothing re-run. Mutations went through the write layer (`load_pcb`, `add_trace`, `set_number`, node remove).

| # | Mutation of the base | Board sha256 (12) | Verdict | Relevant raw findings | Expected | Result |
|---|---|---|---|---|---|---|
| F1 | none | c3cdb7e788e1 | PASS | 0 unconnected, 0 errors; `stored_fill` present, `comparison` matches | clean board: PASS | PASS |
| B6 | none (control) | c3cdb7e788e1 | PASS | as F1 | PASS | PASS |
| B1 | LED_ANODE segment (157.27,85.5)-(157.27,87.5) removed | 52ef38812b05 | FAIL | unconnected LED_ANODE: "Durchsteckpad 2 [LED_ANODE] von D1", track 7.77 mm; `comparison` stale | FAIL, net and pad named | PASS (pad named this time) |
| B2 | VCC copy of the LED_ANODE segment y=85.5, shifted 0.3 mm (starts on R1 pad 2) | 05596e46753e | PASS | none | FAIL, violation listed | MISS (fixture): kicad-cli loads the injected track as `[LED_ANODE]` |
| B2a | floating VCC track (152,85.8)-(155,85.8), 0.05 mm edge gap to LED_ANODE, touching no pad | edf260da89c7 | FAIL | clearance: track [VCC] at 152.0,85.8 / track [LED_ANODE] at 149.5,85.5; unconnected VCC (the floating piece) | FAIL, violation listed with position | PASS |
| B3 | the same VCC copy in place (on R1 pad 2) | 6c6bbd3db371 | PASS | none | FAIL, both nets named | MISS (fixture), same cause as B2 |
| B3a | floating VCC track (153,84.8)-(153,86.2) crossing the LED_ANODE track, touching no pad | 60af80a92474 | PASS | none | FAIL, both nets named | MISS |
| B2b (issue 398) | VCC stub from the VCC track at (143,85.5) to (143,88.47), then to (150,88.47): parallel to the GND track at y 88.77, 0.05 mm edge gap, touching no GND copper | 809417869ddf | FAIL | raw kicad-cli: 2 clearance errors, each track [VCC] / track [GND] on F.Cu; verify_board violation list not captured (output cut off by the build script, not re-run) | FAIL, both nets named | PASS (verdict); violation list taken from the raw kicad-cli run |
| B3b (issue 398) | VCC stub from the VCC track at (143,85.5) to (143,88.77), plus a VCC via there on the GND track | 727edacedc1c | FAIL | shorting_items "Netze VCC und GND": via [VCC] / track [GND]; tracks_crossing track [GND] / track [VCC] | FAIL, both nets named | PASS |
| B4 | R1 moved to D1 + 0.5 mm in x | fbf25ed37f57 | FAIL | shorting_items D1 pad 1 [GND] / R1 pad 1 [VCC]; clearance; solder_mask_bridge; unconnected VCC | FAIL or listed | PASS |
| B5 | `(net ...)` removed from D1 pad 2 | a6ddb0e6983c | FAIL | shorting_items "Durchsteckpad 2 [<no net>] von D1" / track [LED_ANODE]; hole_clearance | FAIL or INCOMPLETE | PASS |

Why B2 and B3 miss: a raw `kicad-cli pcb drc` on the B2 copy (no refill) names the injected track
"Leiterbahn [LED_ANODE]", although the file stores `(net "VCC")`. KiCad gives a track the net of the pad it touches
when it loads the board, so the injected fault is gone before DRC runs; verify_board agrees with kicad-cli. B2a, which
touches no pad, is reported. ASSUMED, not verified: B3a misses for the same reason (a floating track whose only
connection is LED_ANODE copper takes that net). A real two-net short on this base exists only between anchored
copper, as in B4 (pad on pad).

Summary for issue 396: F1, B6, B1, B2a, B4 and B5 match the expectation. The B3 class (two-net track short) is
still not exercised: B2, B3 and B3a give kicad-cli no fault to report. `confirm_zone_refill` raised
`KeyError: 'zones'` at edd9772 (zone_refill reads `comparison["zones"]`, which issue 391 removed); recorded under
issue 395.

Issue 398 (B2b, B3b): both faults are anchored on VCC copper, so KiCad keeps the net. A track crossing another
net's track on the same layer gives only `tracks_crossing`; `shorting_items` needs a via (or pad) on the other net's
copper. Rebuild with `python tests/fixtures/verify_b2_b3/build.py` (the via goes through the routing write layer,
since add_traces takes no vias). verify_board ran twice on B3b: the build script cut off the first run's output,
which was also FAIL.

B3a checked with raw kicad-cli (2026-12-07, kicad-cli 10.0.7, the B3a track rebuilt through add_traces on a scratch
copy of verify_pass_base). Before any KiCad save the file stores `(net "VCC")`; kicad-cli `pcb drc` on that copy
already names the track "Leiterbahn [LED_ANODE]" and reports no short and no tracks_crossing (only a clearance error
to the unfilled GND zone). After kicad-cli's refill and save the file itself stores `(net "LED_ANODE")`, and DRC
reports only a `track_dangling` warning. So the B3a MISS is not a verifier fault: KiCad's connectivity gives a
floating track the net of the copper it touches, kicad-cli has no fault to report, and verify_board agrees with it.
The earlier "ASSUMED" for B3a is now measured.
