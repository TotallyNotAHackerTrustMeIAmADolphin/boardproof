# Findings that stay, what did not pay off, the costliest mistakes

Part of the `kicad-route-finishing` skill (SKILL.md beside this file). The figures are examples from one 2-layer board and one owner's taste, not limits.

## Where this comes from

44 hand steps, then about 80 routing stages downstream, on one 2-layer board; the whole-board pass comes from the tidy-up of a finished downstream board. In the owner's view, not measured, the two goals had the largest effect of all steps, and bundling improved the ground pour. Via in pad removes many short stubs and steps before pads; on the source board the owner decided for it where the pad is large enough (0603 yes, fine-pitch IC pads no) *(owner)*.

## Findings that stay

- **Link pieces.** A short piece inside a pad or a 45 degree chamfer reads as redundant (`find_redundant_copper`) but carries the joint, because KiCad joins tracks at end points. Remove one only with a DRC and a `verify_board` PASS afterwards.
- **Grid mismatch.** An end 0.003 to 0.06 mm beside a pad centre comes from the part sitting off the track grid. Snapping it pulls the track off the 45 degree grid; move the part or leave it.
- **A jog forced by clearance** (`straight_piece: blocked`). Compute the room on both sides before straightening; if neither side has it, move a part or put the jog on the blocked list.
- **Doubles on purpose.** Parallel vias, forks and bars on power nets.
- **Known false alarms of a shape-collision check:** net-less pads (mounting and locating holes) against nets of a barrier rule that exempts them, and a sense track against the net-less copper of its own net tie. Let the full DRC decide those.

## What did not pay off

On the source board only, so a prior:

- Automatic rip-up and reroute to reduce vias: no gain, and a rip-up that did not treat the pads of displaced nets as obstacles produced shorts the unconnected count did not show.
- Router cascades for single long nets: more vias than length saved.
- 0 ohm jumpers as via replacement: 2 of 37 layer changes were in reach of a 1206. A jumper helps where two nets block each other.
- Thin ground stub tracks against pour islands: they collided with width and fanout rules.

The finders were matched to the downstream stage scripts by their descriptions only; none is shown to replace one until it has run on that board.

## The costliest mistakes

1. **Patching router leftovers piece by piece** instead of re-laying the whole section as a plan; the same spot got touched three times.
2. **Treating parts as fixed.** Many skews vanished once a part could move 0.02 to 0.6 mm to bring pads into line.
3. **Trusting DRC, a PASS or the finder lists as a measure of looks** (whole-board pass).
4. **A board without its project file as script input**: DRC then runs with other rules.
5. **Reporting done without an image and without the owner's view of tidy.**
6. **Guessing thermal spokes from geometry.** A valid routing was discarded because round through-hole pads were assumed to have spokes at 0/90 degrees; the angle (`thermal_bridge_angle`, or KiCad's default) does not show in the pad's shape. Do not count spokes yourself: `pcb_run_drc` reports too few as `starved_thermal`, with the zone, the pad and the counts, unless the project's rule severities ignore that check. It reads the stored fill, so refill first.

Smaller: optimising via count and length before the sense lines.
