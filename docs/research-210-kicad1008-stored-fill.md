# Jetson demo clearance loss: KiCad 10.0.8 and the master source (issue 210, second pass)

Follow-up of `docs/research-kicad11-rule-loss.md` (first pass) and `docs/research-kicad11-nightly.md`
(issue 203, where the nightly reported 0 instead of 357). Tags: VERIFIED (run here, or source read here and
quoted), DOCUMENTED (publisher page read), ASSUMED (not measured). No external page was fetched for this note.

## Answer

**The cause of the nightly's 0 is still not found. No nightly is installed, so it could not be measured.**
What this pass adds:

1. VERIFIED: KiCad **10.0.8** gives the same result as 10.0.7 on the unmodified demo with its stored fill:
   357 `clearance` errors out of 578 violations, and the same counts for every other type. So the change is
   not in the 10.0.x branch. It is in master only, between the 10.0 branch point and the nightly's commit.
2. VERIFIED (source, master): the 1 mm conditional rule *is* counted in the clearance query radius on master.
   `drc_cache_generator.cpp` sets `largestClearance = max(largestClearance, m_board->GetMaxClearanceValue())`.
   `GetMaxClearanceValue` takes `GetBiggestClearanceValue()`, which calls
   `m_DRCEngine->QueryWorstConstraint( CLEARANCE_CONSTRAINT, constraint )` with the default
   `aUnconditionalOnly = false`, so conditional rules count. The new zone index (`collectZonesNear`) queries
   zone outline boxes inflated by that radius. The first pass named this radius as the first thing to check.
   On master's code it is not the cause (ASSUMED that master's code matches the nightly's commit here;
   the local master checkout is shallow, one commit dated 2026-12-06, so the diff to the nightly's commit
   `3f3d8fbe5e` could not be read).
3. VERIFIED (source, master): `kicad-cli pcb drc` refills zones only when `m_refillZones` is set
   (`pcbnew_jobs_handler.cpp`, line 3145). The board parser still calls `zone->SetNeedRefill( false )` after
   load (parser line 10504). So master does not silently refill a stored fill either.

Confidence: high for 10.0.8 = 10.0.7 (measured on both, same session, same files). Medium that the query
radius is not the cause (master source read, not the nightly's exact commit). The mechanism of the nightly's
0 remains open.

What still holds from the first pass (VERIFIED there): the 357 come from the stored fill. The same rule gives
0 after `--refill-zones`. So any version that refills, or that tests a different fill, reports 0. Refill
before comparing rule results across versions.

## Runs (VERIFIED)

The demo `jetson-agx-thor-baseboard` (`.kicad_pcb`, `.kicad_pro`, `.kicad_dru`) was copied unmodified from
the 10.0.7 install into a scratch folder. No file was edited. The same command was run with both CLIs:

```
kicad-cli pcb drc --severity-all --format json -o <out>.json jetson-agx-thor-baseboard.kicad_pcb
```

| `kicad-cli version` | total | clearance | lib_footprint_issues | silk_edge_clearance | silk_over_copper | courtyards_overlap | pth / npth_inside_courtyard |
|---|---|---|---|---|---|---|---|
| 10.0.7 | 578 | 357 | (as in first pass) | | | | |
| 10.0.8 | 578 | 357 | 199 | 10 | 5 | 3 | 2 / 2 |

The 10.0.8 output, verbatim: `578 Verstöße gefunden`, `Unverbundene Elemente (0) gefunden` (578 violations,
0 unconnected). The JSON's `kicad_version` field read `10.0.8` and `10.0.7`. The 10.0.7 breakdown matches
the first pass.

Nightly: none on this machine. Only the 10.0.7 install and the 10.0.8 scratch copy have a `kicad-cli.exe`.
Nothing was downloaded.

## Source read (master checkout, shallow, VERIFIED by reading the files)

- `pcbnew/drc/drc_cache_generator.cpp`, around line 47: the max clearance comes from the board value
  described above. The *physical* clearance branch uses `QueryWorstConstraint(..., true)`, which counts
  unconditional rules only, and then falls back to conditional ones when the result is 0. The comment there
  says conditional constraints "should not inflate the R-tree query radius for all items". This applies to
  `PHYSICAL_CLEARANCE` only, not to the `CLEARANCE` constraint used by `(hs_zone_clearance`.
- `pcbnew/drc/drc_engine.cpp` `QueryWorstConstraint` (line 2651): it skips `c->condition` only when
  `aUnconditionalOnly` is set.
- `pcbnew/board.cpp`: `m_maxClearanceValue` is a cached `std::optional<int>`. It is reset in the cache-clear
  block (line 509) and in `SetDesignSettings` (line 1335). A stale value computed before the rules load would
  shrink the radius. ASSUMED not to happen, because the clear block runs from `IncrementTimeStamp()`, which the
  cache generator calls first. I did not trace every path.
- `pcbnew/drc/drc_zone_index.h`: one R-tree per layer over zone *outline* bounding boxes. A track inside a
  zone's outline always intersects that box, so the index cannot drop the demo's track-to-zone pairs on its
  own.
- I found no memo or per-item predicate cache in `pcbnew/pcbexpr_evaluator.cpp` on master. The first pass
  names commit `1f48cad694` (per-item memo). That code may have moved or been reverted. Open.

## Open points

1. Run a nightly (any build after `3f3d8fbe5e`) on a scratch copy, with the stored fill and with
   `--refill-zones`. If it gives 357 on the stored fill, issue 203's 0 came from that one build or its setup.
   If it gives 0, bisect between the 10.0 branch point and that build, in
   `drc_test_provider_copper_clearance.cpp`, `drc_engine.cpp` and the net class lookup.
2. Get a full-history clone (or `git fetch --unshallow`) to read the diff from 10.0.8 to `3f3d8fbe5e` on the
   files above. The local checkout cannot show it.
3. From the first pass and still unexplained: on 10.0.x, `NetClass !=` and `hasExactNetclass` conditions
   produced 0 errors. Not re-tested on 10.0.8.
