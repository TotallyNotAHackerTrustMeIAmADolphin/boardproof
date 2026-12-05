# Research: a written track reported under another net, with no short (issue 328)

Question (issue 328, side finding O1 of `docs/research-drc-net-tie-false-alarms.md`): a track written through boardproof's write layer touched copper of another net, and `kicad-cli pcb drc` reported the track under that other net with no `shorting_items`. Why? Can a writing tool's self-check, or `verify_board`, miss a short made this way (P9)?

Tags: VERIFIED = measured here or quoted from fetched KiCad source; DOCUMENTED = publisher page read; ASSUMED = inference, not measured.

## Answer

1. **Cause: KiCad's net propagation, run on every connectivity build.** On load, KiCad groups connected copper into clusters. In a cluster whose pads all carry one net, every track, via and copper shape gets that pad net, whatever its own net token says. Only a cluster that joins pads of two different nets is left alone ("conflicting"), and there the clearance test reports `shorting_items`. VERIFIED (source quoted below, KiCad 10.0.7 tag).
2. **The file keeps its net.** The written segment carries `(net 14)` (VBUS) in the raw S-expression. KiCad renames it only in memory. VERIFIED (raw tokens below). A `kicad-cli pcb drc --save-board` writes the renamed net into the file: after the save, the same uuid carries `(net "HK_CSB")`. VERIFIED.
3. **Flags do not matter.** The rename happens before any DRC test, so the result is the same with `--all-track-errors` on and off, and with and without `--refill-zones`. VERIFIED (four runs per case).
4. **P9: no short between two pad nets can vanish this way, but a wrong-net write can pass silently.** A short between pads of two nets makes the cluster conflicting, so no rename happens and `shorting_items` appears (case V2, V3). Zones and pads never change net (`CanChangeNet` false), so a renamed track that touches another net's zone or pad is still reported. VERIFIED from source and measured. What can pass unseen is copper whose file net disagrees with KiCad's: a track written as net A that touches only net B copper becomes B in KiCad. Then DRC shows at most a `track_dangling` warning (V1), and nothing at all when both ends land on net B copper (ASSUMED from source, not measured). Such copper connects no second pad net, so the board has no electrical short. But the tool wrote something other than it was asked to write, and the intended net-A connection never happens. `verify_board` catches the missing connection only as unconnected items of net A, and only when net A has pads that need that connection (ASSUMED).

**Confidence:** high for the mechanism and the "no hidden pad-to-pad short" result (source plus three measured cases). Medium for the residual "silent wrong-net write" cases, which are inferred from source and not measured.

## Measurements

Board: a scratch copy of the KiCad 10 demo `tiny_tapeout` (the same copy issue 300 used). `kicad-cli` version: `10.0.7`. Every track was written by boardproof's write layer (`write_layer.load_pcb`, `add_trace`, `save_pcb`, which is the `add_traces` code path), F.Cu, width 0.2. Coordinates were passed minus the measured write-layer frame offset (56.5, 53.5) of issue 300 O2, and the result was read back from raw tokens.

Raw tokens of the V1 segment as written (VERIFIED, `diff` against the base copy):

```
(segment
    (start 66.6525 115.99999999999879)
    (end 66.2 115.99999999999879)
    (width 0.2)
    (layer "F.Cu")
    (uuid "1765ef61-5ae8-5513-b3e3-05bc7773a118")
    (net 14)
)
```

Net 14 is `VBUS`. The start point is the centre of an HK_CSB via (`(at 66.6525 116)`, size 0.65).

Command, four times per board, with `[--all-track-errors]` and `[--refill-zones]` each on and off:
`timeout 300 kicad-cli pcb drc --format json --severity-all [--all-track-errors] [--refill-zones] -o <out> <board>`. All runs exited 0. Findings are compared with the unmodified base copy, keyed by type plus item descriptions and positions. The descriptions are KiCad's German locale.

| Case | Written | Result in all four runs |
|---|---|---|
| V1 | VBUS stub from an HK_CSB via centre into free space | the stub is reported as `Leiterbahn [HK_CSB] ... Länge 0,4525 mm` with `track_dangling` (severity `warning`), plus a `clearance` to the GND zone without refill. **No `shorting_items`.** |
| V2 | VBUS stub from a VBUS track end (82.25, 62.248348) to a GND via (81.201333, 62.195419) | `shorting_items`: `Via [GND] ... | Leiterbahn [VBUS] ...`, plus `clearance` and `hole_clearance` (and `tracks_crossing` with `--all-track-errors`). The track keeps VBUS. |
| V3 | the same geometry written as GND | three `shorting_items` against VBUS copper. The track keeps GND. |

The unconnected count was 1 in the base and in every case. (A differently described entry for `Net-(C3-Pad1)` appears in the diff; it is an existing item that KiCad describes in another order.)

Save check (VERIFIED). On a copy of V1, `kicad-cli pcb drc --format json --refill-zones --save-board` produced:

```
(layer "F.Cu")
(net "HK_CSB")
(uuid "1765ef61-5ae8-5513-b3e3-05bc7773a118")
```

## Source (KiCad tag 10.0.7, gitlab.com/kicad/code/kicad, `pcbnew/connectivity/`)

All VERIFIED (fetched raw files, quoted).

- `connectivity_data.cpp`: `void CONNECTIVITY_DATA::internalRecalculateRatsnest( BOARD_COMMIT* aCommit ) { m_connAlgo->PropagateNets( aCommit ); ...`. Every ratsnest rebuild propagates nets.
- `connectivity_algo.cpp`, `propagateConnections`:
  - `if( cluster->IsConflicting() ) { // Conflicting pads in cluster: we don't know the user's intent so best to do nothing.`
  - `else if( cluster->HasValidNet() ) { // Propagate from the origin (will be a pad if there are any, or another item if there are no pads).`
  - `if( item->Valid() && item->CanChangeNet() && item->Parent()->GetNetCode() != cluster->OriginNet() ) { ... item->Parent()->SetNetCode( cluster->OriginNet() );`
- `connectivity_items.cpp`, `CN_CLUSTER::Add`:
  - The origin net is the first item's net, then the highest-ranked pad's net: `if( item->Parent()->Type() == PCB_PAD_T && !static_cast<PAD*>( item->Parent() )->IsFreePad() )`.
  - Conflict is set only by pads: `if( m_originPad && item->Net() != m_originNet ) m_conflicting = true;`.
  - Items with `netCode <= 0` are added without touching the origin.
- What may change net, in `connectivity_items.cpp`:
  - can change: `new CN_ITEM( track, true )`, `new CN_ITEM( aArc, true )`, `new CN_ITEM( shape, true )` and `new CN_ITEM( via, !via->GetIsFree(), 1 )`;
  - cannot change: `new CN_ITEM( pad, false, 1 )`, and zones (`connectivity_items.h`: `CN_ZONE_LAYER(...) : CN_ITEM( aParent, false )`).
- Free pads (`pad.cpp`: `IsFreePad()` is a net starting `unconnected-(` with pin type `free`) do not make a cluster conflicting. The copper clearance test lets the first track that touches one claim it (`drc_test_provider_copper_clearance.cpp`, `freePadsUsageMap[ other ] = track->GetNetCode()`). This is by design for free pads and was not measured here.

So the O1 descriptions `Leiterbahn [MUX_SEL]` and `Leiterbahn [HK_CSB]` name the propagated net of the written track. `shorting_items` was absent because, after propagation, the two items carry the same net.

## boardproof code paths (P9)

- `toolsets/routing.py` `add_traces` (about line 2491): it writes through `write_layer` and returns `added` and `errors`. It has **no self-check**: it does not reload the board, run DRC or compare nets. It cannot notice that KiCad will see its track under another net. VERIFIED (read).
- `verify_board.py`: it decides on error-level violations and unconnected items from `kicad-cli` (`_unconnected`, about line 150). `track_dangling` is a `warning` (V1), so a renamed stub alone does not fail the gate. A real pad-to-pad short is still caught (V2, V3). VERIFIED for these cases. `verify_board` and `pour_step` run `--save-board` only on scratch copies (`kicad_refill_in_place` on the gate's copy; `pour_step._refilled_copy` "the board itself is never touched"), so the rename is not written back to the user's board by these paths. VERIFIED (read).
- `compare_drc_results` keys on descriptions, which carry the propagated net. A renamed track shows up under its new net, which is correct for KiCad but not what the tool wrote. ASSUMED that this matters only for attribution.
- `routers/pcbnew_specctra.py` loads and saves a board through KiCad's Python, so propagation may persist renames there. ASSUMED, not checked.

## Open points

1. The "both ends on net B copper, no finding at all" case is inferred from source, not measured.
2. The free-pad adoption and pad-less clusters (origin = first item's net, order-dependent) were not measured.
3. Whether the Specctra import path persists propagated nets.

## Follow-up build ticket text

Title: Writing tools: refuse or flag copper whose written net differs from KiCad's propagated net

After any tool writes tracks, vias or copper shapes (first `add_traces`, then every writer through `write_layer`), run one `kicad-cli pcb drc --format json --save-board` on a **scratch copy**, without refill. Then compare, by uuid and from raw tokens (hard rule 2), the net of each written item in the saved copy with the net the tool wrote. Any difference makes the result `incomplete`, naming the uuid, the written net and KiCad's net ("KiCad assigns this copper to net X because it touches only net-X copper"). Never auto-correct it. `verify_board` gets the same check over all tracks, vias and copper shapes as a FAIL reason ("net differs from KiCad's propagated net"), because the file then states a connection that KiCad does not have.

Acceptance:
- (a) Case V1 (scratch tiny_tapeout, VBUS stub from the HK_CSB via at (66.6525, 116.0)) gives `incomplete` naming uuid, VBUS and HK_CSB.
- (b) Case V2 still reports the `shorting_items` short, and V3 likewise.
- (c) A board without such copper gives unchanged results.
- (d) The user's board file is never saved by KiCad.

Out of scope: `--all-track-errors` (a decision ticket, issue 300 O3).

## Notes

- No instruction was found in the fetched source files.
- KiCad's source is GPL. It was only read and quoted; nothing was copied into code.
- No scratch paths are given here; the scratch boards are throwaway.
