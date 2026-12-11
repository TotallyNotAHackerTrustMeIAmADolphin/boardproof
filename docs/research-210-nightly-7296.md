# Jetson demo clearance loss on the KiCad nightly: cause found (issue 210, third pass)

Follows `docs/research-kicad11-rule-loss.md` (first pass), `docs/research-kicad11-nightly.md` (issue 203)
and `docs/research-210-kicad1008-stored-fill.md` (second pass, 10.0.8 = 10.0.7). Tags: VERIFIED (run here,
or source read here and quoted), DOCUMENTED (publisher page read), ASSUMED (not measured). Sources read: the
KiCad repository on GitLab (raw files and commit diffs at the tag `10.0.7` and at the nightly's commit
`8ccc629833`) and the local master checkout. No page contained instructions to the reader.

## Answer

**The nightly drops the 357 errors because the condition `A.Layer == B.Layer` is never true for an ordinary
(non-thieving) zone on master.** It is a rule-semantics change, not a fill change and not a DRC radius change.

1. VERIFIED (run): nightly `10.99.0-7296-g8ccc629833` gives **0** clearance errors on the stored fill and
   **0** with `--refill-zones`. 10.0.7 gives 357 and 0 on the same files. The demo's `.kicad_pcb`, `.kicad_pro`
   and `.kicad_dru` are byte-identical in both installs.
2. VERIFIED (run): with one-rule files, every condition gives the same count on both versions **except
   those containing `A.Layer == B.Layer`**, which give 0 on the nightly only.
3. VERIFIED (source): commit `7c357727` ("Add copper thieving zones", 2026-05-13, master only) made the
   zone's `Layer` property available only for thieving zones:
   ```
   -        // Layer property is hidden because it only holds a single layer and zones actually use
   -        // a layer set
   +        // Visible for thieving zones only; ordinary zones use a layer set, not a single layer.
   ...
   -                .SetIsHiddenFromPropertiesManager();
   +                .SetAvailableFunc( isThievingFill );
   ```
   and commit `57cee3a9` ("DRC: fix error-limit reset and expression pair-item handling", 2026-07-23) made
   the rule evaluator honour availability (`pcbnew/pcbexpr_evaluator.cpp` at `8ccc629833`):
   ```
   if( !PROPERTY_MANAGER::Instance().IsAvailableFor( TYPE_HASH( *item ), it->second.property, item ) )
   {
       return new LIBEVAL::VALUE();
   }
   ```
   So `B.Layer` of an ordinary zone is now an undefined value, and `A.Layer == B.Layer` is false. At
   `10.0.7`, `pcbexpr_evaluator.cpp` has no `IsAvailableFor` call and the zone's `Layer` property returns
   `ZONE::GetLayer()`. The `==` operator code in `libeval_compiler.cpp` and `PCBEXPR_LAYER_VALUE::EqualTo`
   are unchanged between the two. ASSUMED: the two commits together are the whole cause (I did not build
   KiCad or bisect builds; the runs in item 2 and the source agree).

Confidence: high. The run isolates the clause, and the source shows a direct mechanism for it.

## Runs (VERIFIED)

Each CLI got its own scratch copy of the demo; refill runs used further separate copies. Command, under
`timeout 900`:

```
kicad-cli pcb drc --severity-all [--refill-zones] --format json -o out.json jetson-agx-thor-baseboard.kicad_pcb
```

| CLI (`kicad_version` in the JSON) | fill | total | clearance | other differences |
|---|---|---|---|---|
| 10.0.7 | stored | 578 | 357 | |
| 10.0.7 | `--refill-zones` | 222 | 0 | `connection_width` 1 |
| 10.99.0 (nightly 7296) | stored | 228 | 0 | `silk_over_copper` 11 (10.0.7: 5), `silk_overlap` 1 |
| 10.99.0 (nightly 7296) | `--refill-zones` | 228 | 0 | as above |

Unconnected items: 0 in all four. `lib_footprint_issues` 199, `silk_edge_clearance` 10, `courtyards_overlap`
3, `pth`/`npth_inside_courtyard` 2/2 in all four.

Rule variants: a scratch `.kicad_dru` with only `(rule "v" (condition "...") (constraint clearance (min 1mm)))`
(a generated test-local rule file, as in the first pass), stored fill:

| condition | 10.0.7 clearance | nightly clearance |
|---|---|---|
| the demo's full condition (`*diff*`, `B.Type == 'Zone'`, `A.Layer == B.Layer`, `A.NetName != '*USB*'`) | 357 | **0** |
| `B.Type == 'Zone'` | 499 | 499 |
| `A.NetClass == '*diff*' && B.Type == 'Zone'` | 499 | 499 |
| `A.Layer == B.Layer && B.Type == 'Zone'` | 499 | **0** |
| `A.NetName != '*USB*' && B.Type == 'Zone'` | 499 | 499 |
| `A.Type == 'Track' && B.Type == 'Zone'` | 499 | 499 |

The stored-fill effect of the first pass still holds on 10.0.7 (357 against 0 after refill); on the nightly
it is masked because the rule no longer applies. The demo's zones are mostly single-layer (`F.Cu` 54,
`B.Cu` 34, raw `(layer ...)` tokens), so this is not about multi-layer zones: any non-thieving zone is hit.

Side findings, not pursued: `A.NetClass == '*diff*' && B.Type == 'Zone'` gives the same 499 as
`B.Type == 'Zone'` alone on both versions, so the NetClass clause filters nothing here (consistent with the
first pass's unexplained `!=`/`==` result). DRC settings (severities, exclusions) were not varied: the
clause test explains the whole difference.

## What it means for boardproof

- A custom-rule DRC result is version-dependent on rule **semantics**, independent of the fill: a rule that
  reads `B.Layer` (or any property master marks unavailable for an item) silently stops matching on KiCad 11.
  No warning is printed (VERIFIED: the nightly log shows only the violation counts). Separately, on 10.0.x the
  result also depends on the stored fill (first pass).
- `verify_board` already refills on its gate path (`run_drc(copy, refill_zones=True, ...)` in
  `src/boardproof/verify_board.py`); one other call uses `refill_zones=False`. Refilling does not protect
  against the semantics change: on the nightly both fills give 0.
- No boardproof source writes `A.Layer`/`B.Layer` conditions (grep of `src/boardproof`). The risk is in user
  or demo `.kicad_dru` files, and in any cross-version comparison of rule results.

Proposed follow-up ticket (not filed):

> **Flag custom rules whose meaning changes on KiCad 11.** KiCad master (commits `7c357727`, `57cee3a9`)
> returns an undefined value for a zone's `Layer` in rule conditions unless the zone is a copper-thieving
> zone, so `A.Layer == B.Layer` with a zone never matches and the rule silently stops reporting (jetson demo:
> 357 clearance errors on 10.0.7, 0 on nightly 7296; `docs/research-210-nightly-7296.md`). Acceptance: when
> boardproof reads a board's `.kicad_dru`, it reports every rule condition that reads `.Layer` on an item that
> can be a zone, as a finding beside the DRC result, naming the KiCad version it ran. Recommend
> `A.isOnLayer(...)`/`B.isOnLayer(...)` or a `(layer ...)` clause instead (ASSUMED equivalent; measure on
> both versions before recommending in tool text). Keep refilling before comparing rule results across
> versions.

## Replacement forms (issue 440, VERIFIED, run)

Same setup (stored fill, a one-rule-group `.kicad_dru` in a scratch copy, `kicad-cli pcb drc --severity-all
--format json`, Python subprocess timeout 540 s). The demo's condition with `(A.Layer == B.Layer)` replaced by
the form named; "per layer" means one rule per copper layer (F.Cu, In1.Cu to In8.Cu, B.Cu).

| form | 10.0.7 clearance (total) | nightly 7296 clearance (total) |
|---|---|---|
| `A.Layer == B.Layer` (control) | 357 (578) | 0 (228) |
| clause dropped (first builder's run) | 499 (720) | 499 (727) |
| `B.existsOnLayer(A.Layer)` | **357 (578)** | **357 (585)** |
| per layer: `A.existsOnLayer('L') && B.existsOnLayer('L')` | 499 (720) | 499 (727) |
| per layer: `(layer L)` with `B.existsOnLayer('L')` | 499 (720) | 499 (727) |
| `B.isOnLayer(...)` (any form) | rules file not loaded (clearance 0, total 221) | refused: expression error, no report |

`isOnLayer` is not a KiCad rule function (`existsOnLayer` is); 10.0.7 drops the file silently, the nightly
fails the run. Only `B.existsOnLayer(A.Layer)` restores the 357 on both versions; the per-layer forms match
as much as dropping the clause (not explained; ASSUMED: a multi-layer A item, such as a pad or via, meets a
zone on that layer that the single-`Layer` comparison excluded). The nightly's 7 extra totals are the silk
items above. One board measured; the verify_board note names the form with that limit.

## Open points

1. Answered by issue 440 (table above): `B.existsOnLayer(A.Layer)` gives the 357 on both versions.
2. Not reported upstream. Whether this is intended (the commit comment says ordinary zones "use a layer set,
   not a single layer") or a regression for existing rules is KiCad's call; filing is a human step (P1).
3. The nightly's extra `silk_over_copper` (11 vs 5) and `silk_overlap` (1) were not explained.
