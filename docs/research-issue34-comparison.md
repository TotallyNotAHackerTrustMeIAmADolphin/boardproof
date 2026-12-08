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

## KiCad 10.0.8 re-measurement (2026-12-08)

Every fixture of both tables above was rebuilt and graded again with kicad-cli 10.0.8, the version the other
project's maintainer uses. `kicad-cli version` printed:

```
10.0.8
```

10.0.8 runs side by side with 10.0.7: the official KiCad 10.0.8 Windows release (the installer winget offers for
`KiCad.KiCad` 10.0.8, hash verified by winget) was unpacked into a separate folder, because its silent install
needs elevation. 10.0.7 stays installed and on PATH; later official ladder runs still use 10.0.7 unless a ticket
changes that. boardproof was pointed at 10.0.8 only for these runs, through `KICAD_CLI_PATH`.

boardproof `main` at `bcbd072` (`src/` is identical to `22d2f7b`, where the runs started). One `verify_board`
run per fixture, nothing re-run to improve an outcome. Fixtures were rebuilt in a scratch folder, not in
`tests/fixtures/`:

- Table 1: the rung-1 board refilled and saved with the project's kicad-cli helper (`kicad_refill_in_place`, now
  10.0.8), then each mutation through the write layer (`write_layer.load`/`save`, `set_number`, `set_string`,
  node append and remove), no rule baseline pinned, as in the first measurement. "A copy of a `/LED_A` segment"
  (B2, B3) was not specified further; the rebuild used the longest one (B.Cu, 152.297,105.319 to 157.95,105.319),
  the same segment B1 removes. F5 is the base with the injected 499-row report (`drc=` seam): it runs no
  kicad-cli, so its outcome is the same by construction.
- Table 2: `tests/fixtures/verify_pass_base/build.py` and `tests/fixtures/verify_b2_b3/build.py` (copies run in
  the scratch folder; their own `verify_board` runs are the base, B2b and B3b rows), the other rows through
  `add_traces` (B2, B2a, B3, B3a) or the write layer (B1, B4, B5), each copy with its own pinned rule baseline.

| # | Board sha256 | 10.0.7 verdict | 10.0.8 verdict | Relevant raw findings (10.0.8) |
|---|---|---|---|---|
| T1 base (F1, B6, F5 board) | f1552c52d316e01004dd128db11f980ab3ba47d82f3f27b08cba82519acf182b | FAIL | FAIL | 11 unconnected (all GND); 21 errors (9 track_width, 4 shorting_items, 4 solder_mask_bridge, 3 clearance, 1 copper_edge_clearance); "rules not pinned"; `comparison` matches |
| T1-F2 | 2fad29d7dca33c8dd377861d2a5d02dbd1b3539846d95e27a6da600e0c230a69 | FAIL | FAIL | base findings; `stored_fill` problems; `comparison` partly_compared |
| T1-F3 | 53e7777c7d0685da560973ea1d6604eaf2e417145539782d19a03158755bfe37 | FAIL | FAIL | base counts; `comparison` stale |
| T1-F4 | d6f099f853885fce0c23d73e80d6fa1335979877c9b99dad385a0802076a31fe | FAIL | FAIL | 13 references renamed; base counts; `DATA[0]` in no list |
| T1-F4b | 8fe12ceb0d7f77dee72a1756bca3ba902ad694791d148c6ea131b7e4b381ca3b | FAIL | FAIL | +1 unconnected `DATA[0]`: "Leiterbahn [DATA[0]] auf B.Cu, Länge 0,6392 mm" / "… 0,1838 mm"; 12 unconnected; `comparison` stale |
| T1-F5 (seam) | f1552c52d316e01004dd128db11f980ab3ba47d82f3f27b08cba82519acf182b | FAIL | FAIL | `list_complete: false`, 499 clearance |
| T1-B1 | 80243e341769d3e72aff84360cce12e611f9bc903f25014bd08712232fadf0d0 | FAIL | FAIL | +1 unconnected `/LED_A` (two track pieces, 0.6392 mm and 0.1838 mm); `comparison` stale |
| T1-B2 | ca2625d961e7389a97579698a4ffbb3c2bcc589016caafc30391fcfd089f5b7c | FAIL | FAIL | +4 clearance (track [+3V3] on B.Cu at 152.297,105.669 to three `/LED_A` tracks and the `/LED_A` via at 158.08,105.189), +1 hole_clearance (same via), +2 unconnected `+3V3`; `unstable: true` |
| T1-B3 | 72953750176cd86bc67550a346874e9be0a0d04e10c5920cdd6001f9ff9d7792 | FAIL | FAIL | no finding added (base counts) |
| T1-B4 | ac9210bb02450d3d7e22967264f8524986c871932f913c1dd136169d4c9ceb8e | FAIL | FAIL | +courtyards_overlap C2 (153.5,111.2) / C3 (153.0,111.2); +clearance C2 pad 1 [+3V3] / C3 pad 2 [GND]; one GND unconnected (J2 pad 3 to C2 pad 2) gone, 10 unconnected |
| T1-B5 | c2879a40fb3f6fb44d9686c1d1a8c31b69fb8f5088bd5e1bb03cdb077f08206c | FAIL | FAIL | +shorting_items track [/LED_A] / "Pad 2 [<no net>] von D2" at 158.887,106.2; +solder_mask_bridge |
| T2 base (F1, B6) | c3cdb7e788e1c87cbdab1eab3c3cf2022a0cdb8b769a52be995f569329c51e52 | PASS | PASS | 0 unconnected, 0 errors; `comparison` matches |
| T2-B1 | 52ef38812b05fd524023b4b8a46afc7198118ac75c8dcf68280ddc2c76ee82ca | FAIL | FAIL | unconnected LED_ANODE: "Durchsteckpad 2 [LED_ANODE] von D1", track 7.77 mm; `comparison` stale |
| T2-B2 | 05596e46753e72d219146f9737e98b7fae830685f63ae0d22743eeea0f398323 | PASS | PASS | none (MISS (fixture), as before) |
| T2-B2a | edf260da89c7dead6091834fef1f3203e1e29b969df0d325481eff901513ad50 | FAIL | FAIL | clearance track [VCC] at 152.0,85.8 / track [LED_ANODE] at 149.5,85.5; unconnected VCC |
| T2-B3 | 6c6bbd3db3713bd89c93bf15cbe0348d6b0aca042a8f33b85bd4c7599583672a | PASS | PASS | none (MISS (fixture), as before) |
| T2-B3a | 60af80a92474b4b7058cd9e906234e2114ff8b7f7eb53a7940d04ae50b19081c | PASS | PASS | none (MISS, as before) |
| T2-B2b | 809417869ddff3ce4824e95a5182ac850645da9e3cd9c11838235dd4b1c01a66 | FAIL | FAIL | 2 clearance, each track [VCC] / track [GND] on F.Cu, 0.05 mm actual (now captured from verify_board itself) |
| T2-B3b | 727edacedc1c41aafdedd16b4eb24d8a2b2748d2212621f7b2eca2af72438c7b | FAIL | FAIL | shorting_items "Netze VCC und GND": via [VCC] / track [GND]; tracks_crossing; hole_clearance via [VCC] / track [GND] |
| T2-B4 | fbf25ed37f57e6e869da1910f74445ceaf777ccfa8e2703301e55787e3316b27 | FAIL | FAIL | shorting_items D1 pad 1 [GND] / R1 pad 1 [VCC]; clearance; solder_mask_bridge; unconnected VCC |
| T2-B5 | a6ddb0e6983cf911d22413d9bf9659b0bce9da1fe8b082fc1381f64e6106d54f | FAIL | FAIL | shorting_items "Durchsteckpad 2 [<no net>] von D1" / track [LED_ANODE]; hole_clearance; solder_mask_bridge |

**No verdict changed.** Differences, each with its measured cause:

1. **Table 2 boards are byte-identical.** Every rebuilt table-2 board has the same sha256 as the 10.0.7 build (the
   committed `verify_pass_base`, `b2_clearance` and `b3_short` files, and the 12-digit prefixes of the other rows),
   so 10.0.8's refill-and-save wrote the same file, and the same findings came back.
2. **Table 1 hashes differ** (all but F2, the unchanged shipped board): the base is a kicad-cli refill-and-save of
   the rung-1 board, and that file is not byte-stable. A 10.0.7 refill of the same shipped board today gave
   `71b1984c8a350f21447637e634112a8363c55ca2e2cdbbf6af51ed0285ab9f59`, which matches neither the 10.0.7 base of
   2026-12-07 (`c97fc7e00e97…`) nor the 10.0.8 base. So the hash difference is not a version effect; the findings
   counts and types of the base are the same.
3. **T1-B2 now reports the injected track** (4 clearance, 1 hole_clearance, 2 unconnected `+3V3`; 10.0.7 table:
   no finding). Cause: the fixture, not the version. Raw `kicad-cli pcb drc --severity-error --refill-zones` on
   this same 10.0.8-built board gives the same 4 clearance rows and the `+3V3` unconnected item with 10.0.7 and with
   10.0.8. The first measurement did not record which `/LED_A` segment it copied; with the longest segment and
   a 0.35 mm shift the copy touches no `/LED_A` copper and keeps net `+3V3`. The earlier B2 row stays NOT
   EXERCISED for its own (unrecorded) segment; this rebuild exercises the fault: FAIL, violation listed with
   position. The verify_board run marked itself `unstable: true` (the `+3V3` unconnected item differed between the
   gate runs: track pieces 1.3166 mm and 1.9520 mm).
4. **T1-F3 and T1-F4: one GND unconnected entry names other items** ("Pad 1 [GND] von U2" / "Pad 2 [GND] von C1"
   instead of "Leiterbahn [GND] … 6,3770 mm" / "Pad 2 [GND] von C1"); the count stays 11. Raw DRC of T1-F3 with
   both versions names the 6.3770 mm track. Not a version difference: KiCad picks the endpoint items of an
   unconnected edge per run.
5. **T1-B4 lists one GND unconnected entry fewer than the base** (J2 pad 3 to C2 pad 2, since C2 moved). Raw DRC
   with 10.0.7 on the same board also gives 10 unconnected; the 10.0.7 row listed only the added errors.
6. **T2-B3b also lists a hole_clearance error** (via [VCC] / track [GND]) beside shorting_items and tracks_crossing.
   The board is byte-identical to the 10.0.7 one, and raw `--severity-error` DRC with either version gives only
   shorting_items and tracks_crossing. Not a version difference; the 10.0.7 row named only the two-net findings,
   and its first verify_board output was cut off by the build script.
7. **T2-B2b's violation list is now captured from verify_board** (the 10.0.7 row took it from a raw kicad-cli run):
   the same two clearance errors.

## Input hashes (issue 408)

The board hashes in the tables above are superseded. They were taken from checkout bytes, not git blobs: a Windows
checkout with `core.autocrlf` wrote CRLF line ends, so a hash of the checked-out file did not equal the committed
file (for example the committed `verify_pass_base` board is `95f350a0…` as a blob, `c3cdb7e7…` in table 2). Since
commit 89bdc3a, `.gitattributes` keeps the committed bytes of every `*.kicad_*` file. The recorded F2 hash
(`2fad29d7…`) matches neither the LF blob nor its CRLF form; its byte form was not recorded.

Every scratch case now has committed inputs: a base board and a build script that mutates it through the write layer
or `add_traces` (no file edited as text). Rebuild a case with
`python tests/fixtures/issue34_cases/build.py OUTDIR [case ...]` (cases `T1-base`, `T1-F2` … `T1-B5`, `T2-B1` …
`T2-B5`); T2-B2b and T2-B3b with `python tests/fixtures/verify_b2_b3/build.py`.

Each hash below is `git show <commit>:<path> | sha256sum` of the committed blob; `tests/test_issue34_hashes.py`
checks that it equals the blob at HEAD.

| Rows | Commit | Path | Blob sha256 |
|---|---|---|---|
| T1 (all rows) | 04d91b9 | `tests/fixtures/uw/r1fr/out/rung1_usbc_attiny1616.kicad_pcb` | 4e4d0119fe83c4df34abb3315b2aa05c714f008125101a1df3a096ded8cc31d1 |
| T1 (all rows), T2-B1 to B5 | this file's commit | `tests/fixtures/issue34_cases/build.py` | 64efca1eb60ac2b30b4bba6e5685fa3aff1a38128cf9c3ac89c94c40673fa7e1 |
| T2 base (F1, B6), T2-B1 to B5 | d7b098d | `tests/fixtures/verify_pass_base/verify_pass_base.kicad_pcb` | 95f350a08f765fb23270dafd0587c1b5326db91100a8754f17afd604306c6c82 |
| T2 base | d7b098d | `tests/fixtures/verify_pass_base/build.py` | 6f6ac5fefef55f1938d8915e38f066208e1e77edf127aa627f5e5e1dc054f118 |
| T2-B2b, T2-B3b | b692ab1 | `tests/fixtures/verify_b2_b3/build.py` | 6255cae45a4bf6c9f862ec0370c469cf9cd545976efd7f9dd184a540cc108ad8 |
| T2-B2b | b692ab1 | `tests/fixtures/verify_b2_b3/b2_clearance.kicad_pcb` | 39f190f92c8cad3f351fb98452e1be3b1e1fb8086d259197cb5da80903f97e31 |
| T2-B3b | b692ab1 | `tests/fixtures/verify_b2_b3/b3_short.kicad_pcb` | 78c3cb758828618f2f28769f01eb1632fbc1492ada7386954ca0c172bb3b50b7 |

The commit of the build.py row is the commit that adds this section (`git log --diff-filter=A -1 -- tests/fixtures/issue34_cases/build.py`).

Per row:

- **T1 rows (base, F3, F4, F4b, F5, B1 to B5): rebuilt, not the measured bytes.** The base is a kicad-cli
  refill-and-save, which is not byte-stable (finding 2 above), so only the inputs are pinned. The first measurement
  did not record which `/LED_A` segment B2 and B3 copied; the script uses the longest one, as the 10.0.8 rebuild did.
  F2 is the committed board itself.
- **T2-B1, B2, B2a, B3, B3a, B4, B5: regenerated at measure time from the committed base, no refill.** A rebuild
  with the script on 2026-12-08 gave boards whose sha256 equals the 12-digit prefixes recorded in table 2 for every
  one of these rows.
- **T2 base, T2-B2b, T2-B3b: committed boards.** Their blob hashes above replace the table hashes. Their build
  scripts refill with kicad-cli, so a rebuild is not guaranteed to reproduce the committed bytes.
