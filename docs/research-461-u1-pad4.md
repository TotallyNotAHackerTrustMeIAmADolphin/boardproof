# Research 461: why +3V3 stays open at U1 pad 4 (rung 1, protocol 10)

Question (issue 461): in the official protocol-10 rung-1 batches, why do KRT attempts 1 and 4 and all
five Freerouting attempts leave +3V3 unconnected at U1 pad 4?

Evidence: the run directories `runs/1/krt/20261216T131539Z` and `runs/1/freerouting/20261216T131725Z`
(attempt boards under `attempts/NN/project`, router output under `attempts/NN/router_scratch`, gate
reports `attempts/NN/gate.json`). All geometry below is read from the raw S-expressions (`(at ..)`,
`(size ..)`, `(start ..)`, `(end ..)`, `(width ..)`) with a throwaway tokenizer, not from `kicad_tools`
properties (hard rule 2). No router or batch was run; nothing in `runs/` or `evals/` was changed.
Tags: VERIFIED = read from the run files and quoted; ASSUMED = inference not measured.

## Answer in short

It is not a grid miss and not a near miss. In no failing attempt does a +3V3 track end near U1 pad 4.

- **KRT 1 and 4 (grid 0.05 mm):** `/LED_CTL` is routed as a vertical track at x = 150.85 through the
  0.632 mm gap between C3 pad 1 and U1 pad 4, which walls pad 4 off from C3 on F.Cu. KRT's own
  diagnosis names it: blocked by pre-existing copper `/LED_CTL`, `boxed_in_static` at grid 0.05. The
  0.021 mm stub is the trunk's snap onto the off-grid centre of **C3** pad 1, 1.5 mm from U1 pad 4.
- **Freerouting 0 to 4:** the session file has no +3V3 wire at U1 pad 4 at all; Freerouting left that
  connection unrouted. The 3.03 mm track is C3 pad 1's link to the rest of +3V3, leading away to the
  south-east. Freerouting still writes one 0.0952 mm GND wire into U1 pad 3 although every attempt
  sets `fanout_enabled: false`. This is the protocol-8 behaviour that issue 406 measured: at neck
  200 the router gives up on the 0.632 mm hop.

## Geometry (VERIFIED, identical in all ten attempt boards)

| Item | Raw value | Board-absolute |
|---|---|---|
| U1 footprint | `(at 153 107.5)`, no rotation | |
| U1 pad 4 (+3V3) | `smd roundrect (at -1.45 0.4) (size 0.8 0.2)`, rratio 0.25, no rotation | centre (151.55, 107.9); copper x 151.15..151.95, y 107.8..108.0 |
| U1 pad 3 (GND) | `(at -1.45 0) (size 0.8 0.2)` | centre (151.55, 107.5); y 107.4..107.6 |
| U1 pad 5 (unconnected) | `custom (at -1.45 0.8)` | centre (151.55, 108.3) |
| C3 footprint | `(at 149.293 108.239 180)` | |
| C3 pad 1 (+3V3) | `roundrect (at -0.775 0 180) (size 0.9 0.95)` | centre (150.068, 108.239); x 149.618..150.518 |

Pad 4's left edge sits 0.632 mm from C3 pad 1's right edge, and pad 4's centre line (y 107.9) runs
through C3 pad 1, which is the protocol-8 placement rule. Rules from the `.kicad_pro`: Default 0.127 mm
track and clearance; Power (+3V3, VBUS, /VBUS_F) 0.4 mm track, 0.2 mm clearance. On this 0.4 mm pitch
a Power track can be at most 0.2 mm wide at the pad (protocol 6 note in `autonomy_protocol.json`).

## Track ends near the pad (VERIFIED)

| Attempt | Grid | +3V3 copper near U1 pad 4 | Outcome |
|---|---|---|---|
| KRT 0 baseline | 0.1 (router default `grid_step: float = 0.1`) | `(150.1 107.9)-(151.6 107.9)` width 0.2, ends inside pad 4 | PASS (necked) |
| KRT 2 more-iterations | 0.1 | same segment | PASS (necked) |
| KRT 3 inside-out | 0.1 | same segment | PASS (necked) |
| KRT 1 finer-grid | 0.05 (`--grid-step 0.05` in the logged CMD) | trunk `(150.05 105.8)-(150.05 108.25)` w 0.4, stub `(150.05 108.25)-(150.068 108.239)` w 0.4, length 0.0211, ends at C3 pad 1 centre. No copper toward pad 4. | FAIL |
| KRT 4 finer-grid + iterations + inside-out | 0.05 | identical to KRT 1 | FAIL |
| Freerouting 0 to 4 | Freerouting has no grid lever | `(150.068 108.239)-(152.2088 110.3798)` w 0.4, length 3.0275, from C3 pad 1 away from U1 | FAIL |

The blocker in KRT 1 and 4 (VERIFIED, the same in both): `/LED_CTL` segments
`(152.0 109.6)-(150.85 108.45)` and `(150.85 108.45)-(150.85 105.15)`, width 0.127. These lie between
C3 pad 1 (gap 0.2685 mm) and U1 pad 4 (gap 0.2365 mm), so no Power copper can pass on F.Cu. In KRT 0, 2
and 3 no `/LED_CTL` copper lies in that window. The KRT summary of attempt 1 records:
`"blockers": [{"net": "+3V3", "stage": "preexisting", "blocked_by": [{"net": "/LED_CTL", "preexisting": true}]}]`
and `"boxed_in": [{"verdict": "boxed_in_static", ... "grid_step": 0.05 ...}]`. The route log says
`NOT CONNECTED (so far): +3V3 - U1 pad 4 at (151.55, 107.90)` and suggests
`Retry with --rip-existing-nets '/LED_CTL'`. The rescue pass tried a via-in-pad clamp and fine-pitch
taps (`"narrowed"` entries) and ended `"terminal_escalations": {"+3V3": "unrecovered"}`.

So the answer to "misses the pad by a grid step, or a clearance or neck rule stops the join":
KRT is stopped by clearance to another net's track that the finer grid let into the gap. Freerouting
never tries a join.

Freerouting details (VERIFIED in `board.ses` of attempt 0): the `(net +3V3` wires cover C3, J2, U2 and
the 0.3 mm wire, but no path vertex is at U1 pad 4 (1515500, -1079000 in DSN units of 0.1 um). GND has
`(path F.Cu 952 1503942 -1073909 1514409 -1073909 1515500 -1075000)`, a 0.0952 mm wire into pad 3. That
width is 3/4 of 0.127 mm. All five attempts record `"fanout_enabled": false, "neck_width_um": 200` in
`manifest.json`. Issue 406 traced this neck to `automatic_neckdown`, which runs whether fanout is on or
off.

## Why the 0.05 grid and not 0.1 (ASSUMED)

At 0.1 mm the gap x = 150.8 would also clear both pads (0.2185 and 0.2865 mm), so the gap is not
closed to `/LED_CTL` on the coarse grid by geometry alone. The likely difference is search cost: on
the finer grid `/LED_CTL`'s shortest path runs through the gap. Not measured.

## Levers and their cost

1. **Drop the finer-grid entries (attempts 1 and 4) from the KRT plan, or keep 0.05 only for nets
   with no fine-pitch Power pad.** Evidence: every 0.1 grid attempt passes (necked), both 0.05 attempts
   fail the same way. Cost: a protocol bump and a new, empty official slot. The plan loses the grid
   lever that may help on denser boards. This repeats the measured outcome, so the change must be made
   on reasoning, not to improve a score (P9).
2. **KRT `--rip-existing-nets`** (the router's own hint, pinned snapshot c64c0db2). `/LED_CTL` would be
   ripped and re-routed after +3V3. Cost: a new lever in the allow-list and a protocol bump. The
   re-routed `/LED_CTL` may then fail instead. Not measured.
3. **Route the decoupling link first (C3 pad 1 to U1 pad 4, a 0.632 mm hop) as its own step** before
   the signal nets. Cost: new tool code; it is placement-aware routing, not a router flag.
4. **Not useful here:** a post-route snap step or a neck-bound change. No track end lies near the pad,
   and the KRT neck (0.2 mm, 1.5 mm long) already fits in the passing attempts.
5. **Freerouting:** protocol 10 changed only KRT's via flags, and the Freerouting geometry is the
   protocol-8 picture again. `docs/research-406-freerouting-rung1-p8.md` (issue 406) measured it on a
   DSN copy. Freerouting gives up on the 0.632 mm hop at neck 200. At neck 150 it routes the hop, but
   with a 0.1124 mm jog below the board minimum. The 0.0952 mm GND neck is
   `insertFanoutMicroNeckdown`, active whenever `automatic_neckdown` is on, with fanout on or off.
   This run adds nothing new. No legal Freerouting lever is known in the 2.5.0 CLI.

## Open points

- Freerouting: no lever (see lever 5 and issue 406).
- Why KRT's 0.1 grid keeps `/LED_CTL` out of the gap is assumed, not measured.
- No lever was run. Each needs a scratch measurement before any plan change.

No external sources were used. Everything above comes from the run files in this repository.
