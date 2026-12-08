# Research 406: Freerouting 0 of 5 on rung 1 under protocol 8

Question (issue 406): under protocol 8 every Freerouting attempt on rung 1 FAILs with `+3V3` unconnected at U1 pad 4 and two 0.0952 mm GND `track_width` errors, although protocol 6 gave 5 of 5 `PASS (necked)` with the same levers (`fanout_enabled: false`, `neck_width_um: 200`). Why?

Sources: only local records and local measurements. No external source was used, so there are no VERIFIED or DOCUMENTED web claims. Tags: MEASURED (read from the official run records or from the unofficial diagnostic run below), ASSUMED (inference not proved).

## Evidence

Official batch `runs/1/freerouting/20261208T074722Z/` (protocol 8, not re-run).

- All 5 attempts fail the same way: `+3V3` unconnected (U1 pad 4 at (151.55, 107.9) against a `+3V3` track that starts at C3 pad 1, (150.068, 108.239)), plus 2 GND `track_width` errors. MEASURED (`attempts/0*/gate.json`).
- Freerouting itself reports the miss: `self_reported_unrouted: 1`, `self_reported_violations: 2`. MEASURED (`report.json`, `router_facts.freerouting_self_report`). The SES import lost nothing (`missing` 0, `skipped_items` 0). So the open pad and the thin copper come from the router, not from the DSN/SES round trip or the write layer.
- The 0.0952 mm copper is in Freerouting's own session file: `(path F.Cu 952 1503942 -1073909 1514409 -1073909 1515500 -1075000)` (`attempts/00/router_scratch/board.ses`). Raw board segments: (150.3942, 107.3909) to (151.4409, 107.3909) to (151.55, 107.5), net GND, width 0.0952. It leaves U1 pad 3 (GND) and runs to a GND via at (150.3942, 107.3192) on the way to C3 pad 2. MEASURED.
- 0.0952 = 0.75 x 0.127 (Default class). The same attempt also has two `+3V3` segments at 0.3 mm = 0.75 x 0.4 (Power class) near (155.25, 108.24), and the protocol 6 PASS board had its U1 pad 4 exit at 0.15 mm = 0.75 x 0.2 (the neck width) (docs/ARCHITECTURE.md, "Forced necks"). MEASURED values; the shared 3/4 factor is an observation.
- The SES has no wire ending at U1 pad 4 (no point (1515500, -1079000)). MEASURED.

## Unofficial diagnostic run (labelled UNOFFICIAL, scratch copy, not a measurement for any slot)

The official attempt-00 `board.dsn` was copied to a scratch folder and routed three times through the project's own `routing.run_freerouting` (Freerouting 2.5.0, Java 25, `max_passes=10`):

| Run | Levers | self unrouted | self violations | Wire at U1 pad 4 | Widths in the SES (0.1 um units) |
|---|---|---|---|---|---|
| p8_same | fanout off, neck 200 | 1 | 2 | no | 952, 1270, 3000, 4000 |
| neck150 | fanout off, neck 150 | 0 | 2 | yes | 952, 1124, 1270, 1500, 4000 |
| no_levers | router defaults | 1 | 2 | no | 952, 1270, 3000, 4000 |

The official result reproduces. In neck150 the `+3V3` connection is the 0.632 mm hop from U1 pad 4 straight left to C3 pad 1: 0.15 mm, then a 0.1124 mm jog (0.75 x 0.15, below the 0.127 mm board minimum), then 0.15 mm into C3. MEASURED. That run would still fail the gate (the 0.1124 mm segment and the GND copper), so neck 150 is no fix; it only shows the geometry is enterable.

## Answers

1. **Why is the 0.0952 mm GND copper back?** Because U1 pad 3 now has a new, short GND target: C3 pad 2, which protocol 8 put just left of U1. Freerouting routes pad 3 to it and necks the first 1.2 mm to 3/4 of the Default width. MEASURED: the copper is in the router's SES, and it appears with fanout off, with neck 200 and with the router defaults alike. So in this geometry `--router.fanout.enabled=false` does not suppress it. Protocol 6's fix of this copper held only because pad 3's GND route then went elsewhere (C3 sat at (153.0, 111.2)). Which Freerouting code path adds the 3/4 neck when fanout is off is ASSUMED to be a pad-exit neckdown outside the fanout stage. The source was not read, and the shipped tree has only the jar.
2. **Why does U1 pad 4 stay unconnected?** Freerouting gives up on the 0.632 mm hop at neck 200 and reports it as unrouted. At U1 pad 4 a Power track may be at most 0.2 mm (`s + 2(g - c) = 0.2`, docs/TESTING.md), so a 0.2 mm track has zero slack to pads 3 and 5. The router's own 3/4 step (0.15 mm) then has to turn toward C3, whose pad centre is 0.339 mm lower, inside a corridor that the new GND wire and via from pad 3 also use. In protocol 6 the exit ran 1.758 mm away from crowded copper. That this corridor is what defeats the search is ASSUMED. MEASURED: at neck 150 the same hop routes, so geometry alone does not forbid a connection.
3. **Is the neck step reaching pad 4, or is C3 blocking its escape?** boardproof has no neck step of its own. `rung_backends._freerouting_round_trip` only passes `--router.neck_width_um=200` and `--router.fanout.enabled=false` (`routing.freerouting_router_options`), and `classify_necks` only grades the result afterwards. The option reaches the router: changing it to 150 changes the outcome. At 200 it is not enough for this placement. C3 does not block the pad physically (the neck150 run connects it). Its GND pad pulls pad 3's route into the same corridor, and the router's search fails there at width 200. Neither lever cures the GND copper.

## Confidence

High on what the records and the diagnostic run show (both reproduce exactly). Medium on the mechanism (the 3/4 neckdown origin, and why the 200 um search fails); both are ASSUMED until Freerouting 2.5.0's source is read.

## Open points

- Read Freerouting 2.5.0's source (GPLv3, reading only, subprocess use unchanged under docs/ARCHITECTURE.md decision 6) for the neckdown path that stays active with fanout off, and for any option that controls it.
- Any lever change (for example another neck width) is a protocol bump and must be judged before measuring, not tuned on this board. C3's position stays as pinned (docs/TESTING.md).
- The two 0.3 mm `+3V3` segments (unforced undercut, `not_forced_by_pad_geometry`) also fail the under-width policy. They are not DRC errors, but they would fail the attempt even with the other two causes gone.
