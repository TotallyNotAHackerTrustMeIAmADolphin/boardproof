# DRC false alarms from net-tie bridges and net-less pads (issue 300)

Question: in KiCad 10 DRC (`kicad-cli pcb drc`), which of two clearance findings that look like false alarms does KiCad already exempt, and under which conditions? (1) a track against the net-less copper bridge inside its own net-tie footprint; (2) a track of a netclass against net-less pads. And how should boardproof's DRC-summarising tools label such findings without dropping them?

Measured on KiCad 10.0.7 (`kicad-cli version` prints `10.0.7`), on scratch copies of the installed demo boards; source read on the `10.0` branch of the KiCad repository (gitlab.com/kicad/code/kicad). Tags: VERIFIED = fetched and quoted, or run and quoted; DOCUMENTED = publisher page read; ASSUMED = inferred, not checked.

## Answer

1. **Net-tie bridge: already exempt, under three conditions, and only for the tied nets.** A track of a net that a net-tie group ties, touching the net-less bridge copper of that footprint, gets clearance 0 and no finding, even with `--all-track-errors` (VERIFIED, cases A1 and A2 below). The conditions, from the source (VERIFIED): the footprint has `net_tie_pad_groups`; the bridge is a footprint graphic on a copper layer that geometrically touches a pad listed in a group; the track's net is the net of one of the pads in that group. A track of any other net on the bridge is reported as `shorting_items` (VERIFIED, case A3), which is a real short, not a false alarm. A footprint whose copper bridge is not declared a net tie (no `net_tie_pad_groups`) gets its own pads reported against the bridge (VERIFIED, openair-max F2 below). So a peer's bridge finding means one of the three conditions does not hold: missing or wrong `net_tie_pad_groups`, a bridge that does not touch the grouped pads, or a track whose net is not one of the group's pad nets (ASSUMED as the cause on the peer board; its file was not read).
2. **Net-less pads: not exempt.** A net-less pad is an ordinary copper item to DRC; nothing in the clearance provider waives it (VERIFIED, source). The only waivers are same net, same net-tie group, and "free" pads, whose net name starts with `unconnected-(` and pin type is `free` (VERIFIED, source), so a pad with no net at all is never a free pad. In-footprint net-less pads overlapping netted pads are reported (VERIFIED, openair-max Q1/Q2 pad 9, 8 findings). Which clearance value applies (the track's netclass or Default) was not isolated by a measurement (open point 1).
3. **Recommendation: label, never filter** (section "Recommendation"). Classify each finding by joining its item uuids against the raw board, not by parsing the localised description text.

Confidence: high for (1) (source plus three measured cases plus a control); medium for (2) (source plus an in-footprint measurement; the netclass value for a track against a net-less pad is not measured).

## Sources

- KiCad source, branch `10.0`: `pcbnew/drc/drc_test_provider_copper_clearance.cpp`, `pcbnew/drc/drc_engine.cpp`, `pcbnew/drc/drc_cache_generator.cpp`, `pcbnew/footprint.cpp`, `pcbnew/pad.cpp`, `pcbnew/pcb_shape.cpp`, fetched from `https://gitlab.com/kicad/code/kicad/-/raw/10.0/<path>`. Licence (VERIFIED, `LICENSE.README` on the same branch): "The majority of KiCad's source code is developed and distributed under the terms of the GPLv3 or later." and "You are free to use the *sources* under the terms of their respective licenses." It was read only; no code was copied. Per ARCHITECTURE decision 6, KiCad stays at arm's length as a subprocess. No clause restricting automated reading was found.
- KiCad 10.0.7 `kicad-cli` and the demo boards of the local install (`openair-max`, `royalblue54L_feather`, `tiny_tapeout`, `jetson-agx-thor-baseboard`). The demos were copied to a scratch directory and never vendored.

## Source findings (all VERIFIED, quoted from branch 10.0)

**S1. Net-tie cache: the bridge inherits the group's nets.** `FOOTPRINT::BuildNetTieCache` (footprint.cpp) records, for each pad in a group, its own net and the net of every other pad in the same group. Then, for every copper `PCB_SHAPE` of the footprint:

```
if( pad_shape->Collide( shape.get() ) )
{
    std::set<int>& nettie = m_netTieCache[pad];
    m_netTieCache[other_shape].insert( nettie.begin(), nettie.end() );
}
```

A bridge that does not touch a grouped pad gets no nets.

**S2. Clearance 0 for those nets.** `DRC_ENGINE::EvalRules` (drc_engine.cpp), for `CLEARANCE_CONSTRAINT` between a connected and a non-connected copper item, or between two items of one footprint:

```
const std::set<int>& netcodes = footprints[ii]->GetNetTieCache( child_items[ii] );
auto it = netcodes.find( alt_items[ii]->GetNetCode() );
if( it != netcodes.end() )
{ ... constraint.SetName( _( "net tie" ) ); constraint.m_Value.SetMin( 0 ); return constraint; }
```

The item test runs only `if( constraint.GetSeverity() != RPT_SEVERITY_IGNORE && clearance > 0 )` (copper_clearance.cpp), so a clearance of 0 skips both the clearance check and the short check for that pair.

**S3. Footprint graphics have no net.** `PCB_SHAPE::IsConnected()` returns `IsOnCopperLayer() && !GetParentFootprint()` ("Only board-level copper shapes are connectable"). That is why the bridge shows as `<no net>`.

**S4. Collisions inside a pad are also waived.** `DRC_ENGINE::IsNetTieExclusion` waives a collision whose point lies inside a grouped pad of the track's own net (`padToNetTieGroupMap[ pad->GetNumber() ] >= 0 && aTrackNetCode == pad->GetNetCode()` and `pad->GetEffectiveShape( aTrackLayer )->Collide( aCollisionPos, epsilon )`).

**S5. Pad tests inside one footprint.** Two pads of one net-tie group get no clearance or short test; nor does a grouped pad against the footprint's own shapes: `if( other->Type() == PCB_SHAPE_T && padGroupIdx >= 0 ) testClearance = testShorting = false;`. A pad outside any group (index -1) is still tested.

**S6. Zones.** `testItemAgainstZone` skips a net-tie footprint graphic against a zone whose net (non-zero) is the net of a grouped pad, or of a pad tied to one, where that pad collides with the graphic ("Ignore graphic items which implement a net-tie to the zone's net").

**S7. Net-less pads.** The track filter waives only items of the same net (`GetNetCode() == track->GetNetCode()`). The only other pad waiver is `PAD::IsFreePad()`: `GetShortNetname().StartsWith( wxT( "unconnected-(" ) ) && m_pinType == wxT( "free" )`. A pad without a net is not a free pad.

**S8. One error per track by default.** After a reported clearance or short: `if( !m_drcEngine->GetReportAllTrackErrors() ) return false;`. Without `--all-track-errors` the remaining collisions of that track are not reported. This hid the real short in case A3 (below).

## Measurements (VERIFIED)

The JSON item texts are quoted as `kicad-cli` printed them; this install writes them in German. Translation: "Freiraum" is clearance, "tatsächlich" actual, "Leiterbahn" track, "Netzklasse" netclass, "von" of, "auf" on, "kein Netz" no net.

**M1. Stock demos, no edits.** Command for each board: `timeout 600 kicad-cli pcb drc --format json --severity-all -o <board>.drc.json <board>.kicad_pcb`, rc 0 for all four. A read-only scan listed the net-tie footprints (raw `net_tie_pad_groups`) and every finding that names them or a `<no net>` item:

- openair-max: net ties JP2 and JP3 (`"1,2"`); 0 findings against their bridges. Control F2 (`attr smd`, a copper `fp_line` between pads 1 and 2, no `net_tie_pad_groups`): `clearance error :: Freiraum-Verstoß ( Freiraum 0,1000 mm; tatsächlich 0,0000 mm) :: Pad 1 [/Solar_module/VBAT] von F2 auf B.Cu | Abschnitt [<no net>] von F2 auf B.Cu`, and the same for pad 2. Net-less pads: `Pad 9 [<no net>] von Q1 auf B.Cu | Pad 5 [Net-(Q1-D)] von Q1 auf B.Cu` (clearance 0.1, actual 0); 8 such clearance findings on Q1 and Q2, plus `solder_mask_bridge` findings on the same pads.
- royalblue54L_feather (JP1), tiny_tapeout (NT1 and JP1 to JP8), jetson (U8, U11 to U13, U65 with groups `"1,2,26" "3,4,27" "5,6,7,8,9"`): 0 clearance findings against any net-tie footprint.

**M2. Constructed cases on tiny_tapeout NT1.** NT1 is `NetTie:NetTie-2_SMD_Pad0.5mm` at `(at 67.5 116.4 -90)`, `(net_tie_pad_groups "1, 2")`, a filled F.Cu `fp_poly` bridge from -0.5 to 0.5 by -0.25 to 0.25, pad 1 HK_CSB and pad 2 MUX_SEL (circles of 0.5 mm). Existing segments end at (67.5, 115.9) (net 26 HK_CSB) and (67.5, 116.9) (net 87 MUX_SEL), so the pad centres are at y 115.9 and 116.9 and the bridge spans x 67.25 to 67.75. One F.Cu track, width 0.16, from (66.9, 116.4) to (67.5, 116.4), was added through boardproof's write layer (`write_layer.load_pcb`, `add_trace`, `save_pcb`, the code path of `add_traces`). It ends on the bridge centre, 0.25 mm from both pad centres, outside both pads. The raw `(segment (start ...) (end ...) (net ...))` was read back. DRC: `kicad-cli pcb drc --format json --severity-all --all-track-errors`. Every finding that names the added track:

| Case | Track net | Finding against the bridge | Other findings (true geometry) |
|---|---|---|---|
| A1 | HK_CSB (tied, pad 1) | none | clearance to pad 2 MUX_SEL, "config" 0.2 actual 0.17; GND zone 0.25 actual 0.0628; dangling |
| A2 | MUX_SEL (tied, pad 2) | none | clearance to pad 1 HK_CSB 0.17; to via HK_CSB 0.0654; GND zone; dangling |
| A3 | VBUS (not tied) | `shorting_items error ... (Netze <kein Netz> und VBUS) \| Polygon [<no net>] von NT1 auf F.Cu @(67.75,115.9)` | pwrhi 0.25 to both pads (0.17), to the via, the zone; dangling |

Without `--all-track-errors`, A3 showed only the first finding (pad 2) and not the short (S8).

## Side observations (measured, outside the question)

- **O1. A track's net changed between file and report.** In two first attempts, segments written with `(net 14)` (VBUS) or `(net 26)` (HK_CSB) touched existing copper of another net (a MUX_SEL track; an HK_CSB via, radius 0.325 at (66.6525, 116.0)). `kicad-cli` then reported the track under the touched item's net (`Leiterbahn [MUX_SEL]`, `Leiterbahn [HK_CSB]`) and gave no `shorting_items`. Cause not traced (ASSUMED: KiCad's connectivity reassigns the net of a track that touches other copper on load). This bears on P9: a short made by a writing tool can disappear from DRC. It deserves its own issue.
- **O2. Write-layer frame.** `add_trace((68.5, 116.4), ...)` on this board wrote `(start 125 169.89999999999878)`, an offset of (56.5, 53.5). The board's `aux_axis_origin` is (56.5, 134.5), so only x matches that origin. The y coordinate also carries a float artefact. The cases above passed coordinates minus that measured offset, and the raw tokens were read back. This is hard-rule-2 territory and deserves its own issue.
- **O3.** boardproof's `kicad_cli.py` passes `--severity-all` but not `--all-track-errors` (`grep` in `src/boardproof`). A verify_board FAIL stays a FAIL, but its violation list can omit further errors on the same track (S8), including a short.

## Recommendation (labels only; P9)

- Keep every finding and its count. A label is an extra key on a finding, never a filter, and it never changes `verify_board`'s verdict, its error count or `compare_drc_results`' matching key.
- Classify by item uuid against the raw board (the JSON items carry `uuid`), not by the localised description text (O1 and M1 show German texts):
  - `net_tie_bridge`: one item is a copper graphic of a footprint with `net_tie_pad_groups`. Sub-label from the raw board: `tied_net` when the other item's net is a net of a grouped pad that the graphic touches (KiCad itself exempts this case per S1 and S2, so its appearance means stale data or a condition that is not met; say which), `foreign_net` otherwise (a likely real short: never soften it).
  - `undeclared_bridge`: a copper graphic inside a footprint without `net_tie_pad_groups` against that footprint's own pads (the F2 pattern). Hint: declare the net tie.
  - `netless_pad`: one item is a pad with no net. Hint: real copper. Check the footprint (an unconnected tab) or assign the net. KiCad does not exempt it (S7).
- Unreadable or unmatched uuid: label `unknown`, never a guess. The label text says "candidate", never "false alarm".
- Separately, decide whether `pcb_run_drc` and `verify_board` should pass `--all-track-errors` (O3). It changes the counts, so the decision belongs in a decision ticket.

## Side note from the issue (recorded as asked)

Block functions must never be derived from net or pin names: a net named `CB_OUT` misled a block name. Tools that name a block use the sheet name and the part value, or list only the references.

## Open points

1. The clearance value for a netclass track against a net-less pad (netclass versus Default) was not isolated. The only free-standing net-less pads on tiny_tapeout are fiducials with a local `(clearance 0.5)`, and openair-max has only the Default class.
2. The peer board's NT601 and NT301 were not read. Which condition fails there is ASSUMED.
3. The cause of O1.

## Follow-up build ticket text

Title: DRC findings: label net-tie bridge and net-less pad findings (never filter)

`pcb_run_drc` adds `labels` to each violation, and `compare_drc_results` and `verify_board`'s report pass them through. A label is computed by joining the violation's item uuids against the raw `.kicad_pcb` S-expression (raw-token reader, hard rule 2): `net_tie_bridge` with `tied_net` or `foreign_net` (the footprint has `net_tie_pad_groups`; the item is a copper footprint graphic; tied means the other item's net equals a net of a grouped pad the graphic touches), `undeclared_bridge` (copper footprint graphic against its own footprint's pad, with no `net_tie_pad_groups`), `netless_pad` (a pad item with no net), and `unknown` when an item cannot be resolved. Acceptance: (a) on a scratch copy of the tiny_tapeout demo with a VBUS track on the NT1 bridge, the `shorting_items` finding carries `net_tie_bridge`/`foreign_net`, and the count and verdict equal those of the unlabelled run; (b) openair-max: the F2 findings carry `undeclared_bridge` and the Q1/Q2 pad 9 findings carry `netless_pad`; (c) a test proves that no finding is removed and that `verify_board`'s verdict and counts are identical with and without labels; (d) the label never comes from description text. Out of scope: O1 and O2 (own issues) and the `--all-track-errors` decision (own decision ticket).
