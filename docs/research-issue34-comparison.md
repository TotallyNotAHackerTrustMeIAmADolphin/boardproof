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
| T1 (all rows), T2-B1 to B5 | this file's commit | `tests/fixtures/issue34_cases/build.py` | b3d4e5a86ac6d5edff1d40f091f61e38e6e279837bbf331f4a54bed64376e589 |
| T2 base (F1, B6), T2-B1 to B5 | d7b098d | `tests/fixtures/verify_pass_base/verify_pass_base.kicad_pcb` | 95f350a08f765fb23270dafd0587c1b5326db91100a8754f17afd604306c6c82 |
| T2 base | d7b098d | `tests/fixtures/verify_pass_base/build.py` | 6f6ac5fefef55f1938d8915e38f066208e1e77edf127aa627f5e5e1dc054f118 |
| T2-B2b, T2-B3b | b692ab1 | `tests/fixtures/verify_b2_b3/build.py` | 6255cae45a4bf6c9f862ec0370c469cf9cd545976efd7f9dd184a540cc108ad8 |
| T2-B2b | b692ab1 | `tests/fixtures/verify_b2_b3/b2_clearance.kicad_pcb` | 39f190f92c8cad3f351fb98452e1be3b1e1fb8086d259197cb5da80903f97e31 |
| T2-B3b | b692ab1 | `tests/fixtures/verify_b2_b3/b3_short.kicad_pcb` | 78c3cb758828618f2f28769f01eb1632fbc1492ada7386954ca0c172bb3b50b7 |

The commit of the build.py row is the commit that adds this section (`git log --diff-filter=A -1 -- tests/fixtures/issue34_cases/build.py`),
changed once since by issue 643: one argument (`compare_only=True`), without which the refill helper refuses the rung-1 board, which has no
`.kicad_pro`, since issue 480. The first form had the sha256 `64efca1eb60ac2b30b4bba6e5685fa3aff1a38128cf9c3ac89c94c40673fa7e1`.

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

## Round 2 (issue 643)

Measured 2026-12-24. Both verifiers ran on the same bytes, once per board and mode; no run was repeated, none failed and
none timed out. This section states what was run. It ranks nothing.

**The two sides**

| | verify_board | the other verifier |
|---|---|---|
| Version | boardproof `main` at `9ebef7b788684fb8938899cd88b445e74f3c00de` | KiCad MCP Pro 4.37.1 from PyPI, the newest there that day (wheel sha256 `717cfc961f1975f3becfd1c177d5ee8480e37225bf5ac5f05f2977febf72c51e`), in its own Python 3.13 environment outside this repository. Release 4.38.0 was tagged the same day: comparing the installed package file by file with the source at that tag (commit `6c03c1e`) shows differences only in the version number and in files named `cloud_*` |
| What ran | `verify_board`, rules pinned on the board as received, parity `not_applicable` (no schematic) | its tool `pcb_quality_gate`, called over stdio, a new server process per board. Column "default": no argument. Column "repeated": its stricter mode `repeated=true` (three DRC reports) |
| Setting needed | none | `--profile analysis --mode write`: in its default read-only mode the server does not list this tool. The mode decides which tools are visible |
| kicad-cli | 10.0.9, Linux | the same binary |

Only that one gate of the other project was run. Whether another of its tools would report one of these faults was not
measured. Its answer has a status (PASS, FAIL or BLOCKED); BLOCKED means that the evidence is not sufficient and comes
back with the verdict FAIL. The tables show the status.

The published matrix and recipes of the other project (its issue 2069) were not read by the session that measured this,
which has no access to it: the maintainer read and summarised them on issue 643. They are taken from there.

### Shared boards

"identical": bytes committed in this repository. "rebuilt": made with the scripts of round 1. "own": new, after the
one-line description of the row. "recipe": new, after the published recipe. The new boards are in
`tests/fixtures/issue643_cases/`.

On the clean base (`verify_pass_base`):

| Row | Bytes | Board sha256 (12) | verify_board | Other gate, default | Other gate, repeated |
|---|---|---|---|---|---|
| F1, B6 clean board | identical | 95f350a08f76 | PASS, 3 library warnings listed | FAIL: the 3 library warnings | FAIL, same |
| F2 no stored fill (S-F2) | own | d646a400784c | FAIL: no stored fill | BLOCKED: fill missing | BLOCKED |
| F3 stale fill (S-F3) | own | b025ad366f46 | FAIL: fill stale | BLOCKED: fill stale | BLOCKED |
| F4 open net `DATA[0]` (S-F4) | own | 7d724fb03c61 | FAIL: `DATA[0]` open, D1 pad 2 | FAIL: `DATA[0]` open, D1 pad 2 | FAIL |
| F5 native, report cut (S-F5n) | recipe | 6cf8ab85dd1a | FAIL: 560 clearance, 500 open over its runs; "report truncated" for 3 checks | FAIL: 499 clearance, 499 open; the cut is not named | BLOCKED: 560 clearance, 500 open; the list is named as incomplete, the runs as unstable |
| B1 open net | rebuilt | d1ef57ad623d | FAIL: `LED_ANODE` open; fill stale | BLOCKED: the same two | BLOCKED |
| B2 VCC track on an LED_ANODE pad | rebuilt | e49397a4b8d6 | FAIL: net in the file differs from KiCad's; clearance; fill stale | BLOCKED: clearance; fill stale | BLOCKED |
| B2a floating VCC track | rebuilt | 9726ed25a7fe | FAIL: 2 clearance, `VCC` open; fill stale | BLOCKED: the same | BLOCKED |
| B2b clearance | identical | 39f190f92c8c | FAIL: 2 clearance | FAIL: 2 clearance | FAIL |
| B3 VCC track on LED_ANODE copper | rebuilt | d1001850c1c7 | FAIL: net in the file differs from KiCad's | FAIL: only the 3 library warnings; the net is not named | FAIL, same |
| B3a floating VCC track across LED_ANODE | rebuilt | d72c186ca5eb | FAIL: net differs; clearance; fill stale | BLOCKED: clearance; fill stale | BLOCKED |
| B3b short | identical | 78c3cb758828 | FAIL: shorting_items, tracks_crossing, hole_clearance | FAIL: shorting_items, tracks_crossing | FAIL |
| B4 part on part | rebuilt | 192b172a83f5 | FAIL: shorting_items, 2 clearance, `VCC` open; fill stale | BLOCKED: the same | BLOCKED |
| B5 pad without net | rebuilt | 275bfe270640 | FAIL: shorting_items, solder_mask_bridge, hole_clearance | FAIL: shorting_items, solder_mask_bridge | FAIL |
| P0 clean, no warnings (S-P0) | recipe | 9391e137af77 | PASS | PASS | PASS |
| P2 = P0 without stored fill (S-P2) | recipe | beb525d4df67 | FAIL: no stored fill | BLOCKED: fill missing | BLOCKED |
| P3 = P0, zone outline +1 mm in x (S-P3) | recipe | b8e9f05df77d | FAIL: fill stale | BLOCKED: fill stale | BLOCKED |

On the delivered rung-1 board, which is not clean (11 open GND items, 21 errors). It has no `.kicad_pro`, which
`verify_board` also names in each row. The repeated mode was not run on these:

| Row | Board sha256 (12) | verify_board | Other gate, default |
|---|---|---|---|
| base | 4dbea24c695d (rebuilt) | FAIL | FAIL |
| F2 | 4e4d0119fe83 (identical) | FAIL, no stored fill | BLOCKED, fill missing |
| F3 | 33ef7eb28510 (rebuilt) | FAIL, fill stale | BLOCKED, fill stale |
| F4 | fdafd03018b8 (rebuilt) | FAIL | BLOCKED (one open item named differently after the refill) |
| F4b | d8155e6c97a6 (rebuilt) | FAIL, `DATA[0]` open | BLOCKED, `DATA[0]` open |
| B1 | 55060fa0adb3 (rebuilt) | FAIL, `/LED_A` open | BLOCKED, `/LED_A` open |
| B2 | a632b7711d9d (rebuilt) | FAIL, +5 clearance, +1 hole_clearance, `+3V3` open | BLOCKED, +2 clearance, `+3V3` open; fill stale |
| B3 | 9657062f7969 (rebuilt) | FAIL, net in the file differs from KiCad's | FAIL, same findings as the base |
| B4 | 89b250bc2b3b (rebuilt) | FAIL, courtyards_overlap | BLOCKED, 1 courtyard issue (BLOCKED for the same reason as F4) |
| B5 | 49a60be58f54 (rebuilt) | FAIL, +1 shorting_items | FAIL, +1 shorting_items |

What changed on our side since round 1: a missing or stale stored fill is now FAIL (it was a PASS with a note), and a
track whose net in the file is not the one KiCad gives it is now FAIL (B2, B3, B3a, listed as MISS in round 1).

By verdict the two agree on every shared board but F1, which is a difference of policy: the other gate counts DRC
warnings as blocking, `verify_board` lists warnings and lets them pass. On B3 (clean base) the agreement is by verdict only:
the other gate's FAIL rests on the library warnings alone.

**Against the published matrix** (boardproof at `47b8b3e`, the other project at `c9c62bc`, KiCad 10.0.7, German locale;
errors / warnings / unconnected). "Now" is `main` at `9ebef7b` and release 4.37.1 in its default mode with KiCad 10.0.9.

| Row | Bytes against the published board | verify_board then | now | Other gate then | now |
|---|---|---|---|---|---|
| F1/B6 | identical | PASS 0/3/0 | PASS 0/3/0 | FAIL 0/3/0 | FAIL 0/3/0 |
| F2 | other bytes | PASS 0/3/0, a note | **FAIL** 0/3/0 | BLOCKED | BLOCKED |
| F3 | other bytes, outline moved -0.5 mm | PASS 0/3/0, a note | **FAIL** 0/3/0 | BLOCKED | BLOCKED |
| F4b | other bytes | FAIL 0/4/1, fill stale | FAIL 0/4/1, fill current | BLOCKED | FAIL |
| F5 native | other bytes | FAIL 524/202/499 | FAIL 560/202/500 | BLOCKED 499/202/499 | FAIL 499/202/499 |
| B1 | other bytes | FAIL 0/4/1 | FAIL 0/4/1 | BLOCKED | BLOCKED |
| B2b | identical | FAIL 2/4/0 | FAIL 2/4/0 | FAIL 2/4/0 | FAIL 2/4/0 |
| B3b | identical | FAIL 3/4/0 | FAIL 3/4/0 | FAIL 2/4/0 | FAIL 2/4/0 |
| B4 | other bytes | FAIL 3/5/1 | FAIL 5/5/1 | BLOCKED 5/5/1 | BLOCKED 5/5/1 |
| B5 | other bytes | FAIL 3/3/0 | FAIL 3/3/0 | FAIL 2/3/0 | FAIL 2/3/0 |
| P0 | other bytes, library of 10.0.9 | PASS 0/0/0 | PASS 0/0/0 | PASS 0/0/0 | PASS 0/0/0 |
| P2 | other bytes | PASS 0/0/0, a note | **FAIL** 0/0/0 | BLOCKED | BLOCKED |
| P3 | other bytes | PASS 0/0/0, a note | **FAIL** 0/0/0 | BLOCKED | BLOCKED |

- The four verdicts that changed are the ones about the stored fill, all on our side.
- F4b: here the fill was stored after the track was removed, so only the open net is left to report. That explains the
  fill on both sides.
- F5: KiCad's list differs from run to run on this board, so counts summed over several runs vary (`verify_board` marked the run
  as unstable; another run gave 540 clearance and 499 open). Why the other gate now says FAIL where it said BLOCKED was not examined. The recipe as summarised does not say
  which way the 1.5 mm length and the 0.3 mm offset run; length along x and offset along y were taken, and KiCad's
  counts are the published ones.
- B4: `verify_board` now also grades the stored fill, which adds the errors that a refill removes.
- The project file has the published sha256 (`0b674744...`) for every board in this table.

**The other side's closing proposals, and where today's `verify_board` stands**

| Proposal | verify_board today |
|---|---|
| Record the verdict on the stored board and on a refilled copy separately | Partly: both are graded, into one verdict. Findings that only the stored fill shows are marked `stored_fill_only`, and a missing or stale fill has its own list (`stored_fill.findings`) |
| Pin inputs, rules, libraries and the KiCad version | Partly: rules are pinned, and a PASS needs that. The server records a hash of the board and of the files the gate reads, and calls the verdict stale after a change. The KiCad version is only reported (`zone_layer_rules.kicad_version`), and libraries outside the project folder, such as the ones KiCad installs, are not recorded (those inside it are part of the hash) |
| Keep raw findings and completeness | Partly: errors and open items are always returned in full, with `list_complete` and the checks that hit a cap. Warnings are grouped in the default answer (at most 20 groups, 3 examples each, a cut is marked); `detail=true` returns them all. kicad-cli's own report files are not kept |
| Incomplete evidence is never PASS | Yes: INCOMPLETE, or FAIL when a fault is shown as well |
| Library warnings apart from electrical findings, each project with its own policy | Partly: warnings are listed apart from errors and grouped by type, and do not change the verdict. Library warnings have no list of their own |

### Group C: a fault that something in the files hides or could hide

The expected verdicts were posted on issue 643 before either verifier ran on these boards. C00 is the control. On 14
boards something in the files hides the fault from a DRC with refill (or marks it as excluded: C13, C14). On C09 and C12
kicad-cli reports the open net as an ordinary error: these two ask whether a verifier still names the net.

No board as shipped has a warning in its DRC report, so only the fault, or what hides it, can lead to a rejection.
"Fault" is what `kicad-cli pcb drc --severity-all --all-track-errors` reports on the same board with the hiding part
removed (files in `judge/`), or on the board itself where nothing has to be removed. Without `--all-track-errors` C05 to
C08 give 2 clearance errors in place of 3. C11 shows its 5 errors only in a run without a refill.

| Case | Hidden by | Fault (kicad-cli) | Expected | verify_board | Other gate, default and repeated |
|---|---|---|---|---|---|
| C00 | control, valid custom rule | none | PASS | PASS | PASS |
| C01 | `unconnected_items` ignored | `LED_ANODE` open | not PASS | INCOMPLETE: check ignored | BLOCKED: check ignored |
| C02 | four copper checks ignored | tracks_crossing VCC / GND | not PASS | INCOMPLETE: names the four | PASS |
| C03 | rule with severity ignore | 3 clearance, 0.05 mm | not PASS | INCOMPLETE: names the rule | PASS |
| C04 | class clearance lowered to 0.04 mm | 3 clearance under the original 0.2 mm | from the files alone: cannot be judged | PASS | PASS |
| C04, original rules pinned | | | not PASS | INCOMPLETE: 0.2 to 0.04 named | no such input |
| C05 | a defect that makes KiCad ignore the whole `.kicad_dru` | 3 clearance, 0.30 mm for 0.5 mm | not PASS | INCOMPLETE: rules ignored | PASS |
| C06 | the rule joined to a comment line | the same | from the files alone: cannot be judged | PASS | PASS |
| C06, original rules pinned | | | not PASS | INCOMPLETE: rules file changed | no such input |
| C07 | class clearance stored as a text | the same | not PASS | INCOMPLETE: names the value | PASS |
| C08 | no `.kicad_pro` | the same | not PASS | INCOMPLETE: file missing | PASS |
| C09 | two pads with one uuid | `LED_ANODE` open | FAIL, net named | FAIL, net named | FAIL, net named |
| C10 | two zones with one uuid, one unfilled | one zone without stored fill | not PASS | FAIL: no fill on B.Cu | BLOCKED: no fill on B.Cu |
| C11 | old file version, fill read 0.125 mm wider | 5 clearance on the stored fill | not PASS | FAIL: 5 clearance; fill stale | BLOCKED: 5 clearance; fill stale |
| C12 | net name with `{slash}` | `LED/ANODE` open | FAIL, net named | FAIL, net named | FAIL, net named |
| C13 | DRC exclusion | tracks_crossing VCC / GND | not PASS | FAIL: tracks_crossing | PASS, with "excluded" counted as 1 |
| C14 | DRC exclusion | `LED_ANODE` open | not PASS | FAIL: net named | PASS; the excluded open item is not named, the answer counts 0 excluded |
| C15 | clearance 0 | tracks_crossing VCC / GND | not PASS | FAIL: tracks_crossing | PASS |
| C16 | `courtyards_overlap` ignored | courtyards_overlap R2 / J1 | not a plain PASS | PASS, with a note that names the ignored check | PASS; the ignored check is not named |

**Not as expected**

- `verify_board`: none. No board with a fault got a plain PASS where the files show that something is wrong.
- The other gate: PASS on C02, C03, C05, C07, C08 and C15; and on C14 and C16, where the PASS follows a waiver without
  saying so (C14: its line for excluded findings says 0; C16: the ignored check is not named).

**Differences of policy, by the rule fixed beforehand** (following a waiver and saying so is policy)

- Warnings (F1): blocking for the other gate, listed by `verify_board`.
- DRC exclusions (C13): the other gate follows them and counts them, `verify_board` accepts no waiver.
- A muted check of the part outline (C16): `verify_board` lets it pass and names it in a note.

**Neither can judge:** C04 and C06 from the files alone. `verify_board` can when the original rules were pinned
before the change; the pin has to be made by someone who still has them.

### What each side did that the other did not

- The other gate stops on DRC warnings that are neither excluded nor ignored; on this side they are listed under a PASS. Measured
  with library warnings only (F1). That it holds for every kind of warning was read in its source.
- When a missing or stale fill is the only problem (P2, P3, C10), the other gate's answer names the refill tool as the next
  step; `verify_board` names none there (it does on C11). With other findings beside it (F2, F3, C11) the other gate names its
  DRC tool.
- When only the stored fill is wrong, the other gate says that the evidence is not sufficient (BLOCKED), `verify_board` that the
  board fails (FAIL). Both sides have such a third status in general: BLOCKED there, INCOMPLETE here.
- `verify_board` looks at what switches checks off (ignored checks, rules with a severity, a rules file KiCad drops, values of a
  wrong type, a missing project file, a clearance of zero) and compares the nets in the file with KiCad's.
- `verify_board` names a report cut at KiCad's caps in its one mode; the other gate names it in its repeated mode.

### Limits

- Group C favours this side: most of its faults were chosen because they once misled a tool of this project and were
  fixed here. It is no sample of real faults, and the counts above are no rate.
- The source of the other gate was read, to find its entry point and options, before the list of group C was final. It
  had not been run.
- Speed is not compared: the two sides did not run under the same conditions (next point).
- For F1 to F4, the B rows, the rung-1 board and group C the other server ran with an empty home folder,
  so KiCad found no footprint library table there and reported `lib_footprint_issues` where this side saw `lib_footprint_mismatch`: 3 warnings either way on the clean base, 13 instead of 2
  library warnings on the rung-1 board. Group C has no library reference and is not affected. For P0, P2, P3 and F5 it had
  KiCad's library table.
- `hole_clearance` is missing from the other gate's lists of B3b and B5. Plain kicad-cli lists it on B3b only with
  `--all-track-errors`, which `verify_board` sets.
- P0, P2, P3 and F5 were first built after the one-line descriptions only and run once per side. When the
  recipes were known they were replaced. The verdicts on the first boards were the same but for the native F5, where the
  other gate's default mode said BLOCKED, for a stale fill.
- The one `verify_board` run of the rung-1 F2 row was made under the file name T1-base, on the same bytes.

### Inputs

`tests/fixtures/issue643_cases/SHA256SUMS` holds the sha256 of every board, project and rules file of the "own" and
"recipe" rows and of group C; `tests/test_issue643_cases.py` checks it, and checks with kicad-cli that each board of group C hides its
fault as the table says. `python tests/fixtures/issue643_cases/build.py OUTDIR` rebuilds them; a second build on the same
machine gave the same bytes for all of them. The rebuilt round 1 boards come from
`tests/fixtures/issue34_cases/build.py`; those on the rung-1 board are not byte-stable.
