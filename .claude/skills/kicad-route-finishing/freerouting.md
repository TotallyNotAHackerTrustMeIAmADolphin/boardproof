# Staged headless Freerouting (field-project notes)

Part of the `kicad-route-finishing` skill (SKILL.md beside this file). 

Experience from one 2-layer KiCad 10.0.7 board (~1150 track segments), not vendor documentation. The field project ran `pcbnew` scripts; no script may change a board or its project files, so every step below is what a **tool** (or write-layer helper; none does this yet, issue 766) must do.

- **Per stage:** lock every existing track so Freerouting treats hand routing as fixed; export the Specctra DSN; edit the DSN text (keep only the stage's nets in `network`, drop other net names from `class` blocks, give power nets their own class with a wide track and via, set large isolation clearances to the normal value for routing only); run Freerouting 2.5.0 headless (DSN in, SES out, pass limit); import the SES into the locked copy; refill zones (`propose_zone_refill` / `confirm_zone_refill`); run DRC (`pcb_run_drc`: one run, no zone refill and no schematic parity; `verify_board` checks both).
- **What the net filter loses:** a net dropped from `network` loses its netclass and pair clearance, and a net that already has copper (so it stays) is routed anyway (measured, issue 758). The DRC is the check.
- **Zones do not go through Freerouting:** refill after every import.
- **Stage size and passes:** stages of 3 to 9 nets with everything else locked solved what one big run did not (on that board, one big run left 15 to 46 open connections with wide spread on the same placement). Raising the pass limit from 6 to 40 solved the last nets.
- **Placement plateaus:** when routing plateaus, placement is the problem, not the router. For an LQFP on 2 layers: pre-route the fanout first, place decoupling capacitors at the corners, keep buses in pin order, and rotate the IC so its pins face their partner.
- **Custom rules ignored:** Freerouting ignores KiCad custom rules and zone clearances (in one run it connected nets and broke isolation rules). A KiCad DRC after every import is mandatory.
- **Via count:** do not use Freerouting to cut via count (no gain on that board). For a tidy result, plan the routing.
- **Environment / Windows:** Java may not be on `PATH` (call it by full path); in Git Bash, net names containing `/` need `MSYS_NO_PATHCONV=1`; Python wants drive-letter paths with forward slashes. Run one router or DRC process at a time, and stop processes only by your own PID or path.
