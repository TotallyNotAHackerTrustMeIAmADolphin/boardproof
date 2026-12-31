---
name: kicad-pcb
description: Use when placing footprints or routing tracks on a KiCad PCB -- e.g. "lay out the board", "place these components", "move/align/distribute/pack the footprints", "route the board", "autoroute this", "run Freerouting", "what's left to route", "did that placement overlap anything", "check the board geometry", "replace a part on a routed board". Wraps this project's own `placement` and `routing` MCP toolsets (place_footprints, lock_footprints, move_reference_designators_to_layer, propose_autoplacement/confirm_autoplacement, propose_decoupling_placement/confirm_decoupling_placement, add_traces, propose_route_with_retry/confirm_route with a freerouting/kicad_routing_tools backend choice) plus the collision/DRC side of `verification`.
---

# PCB placement and routing workflow

**Geometry over vision, and never trust an autorouter's output.** Structured collision/DRC queries are the authoritative signal; a rendered image is a human aid only. Both rules exist because this project got burned ignoring them.

## Files beside this one

- `placement.md`: read before you place, move or check parts, cut-outs or keepouts.
- `part-swap.md`: read before you replace a part on a board that has copper.
- `routing.md`: read before you choose a router backend, read a proposal with router flags, or report a necked result.
- `after-routing.md`: read before you add test points or silkscreen texts, or set the title block.

## The order

1. **Place in batches, then check the geometry.** `place_footprints` adds and moves a whole batch in one call (a spec with a `library_id` adds, an existing reference moves); never loop single calls. Coordinates are BOARD-LOCAL millimetres: (0,0) is the top-left of the bounding box of the Edge.Cuts outline (without an outline, page coordinates); it refuses an outline it cannot read exactly. A move reports the collisions it causes, for the moved parts only: `collisions_count` 0 or `not_measured` is never no collision, so run `pcb_check_collisions` for the whole board. Test a whole plan with `pcb_validate_proposed_placements` before committing it. Zone outlines do not follow a moved part (`report_zone_corners`). Locked footprints are not moved.
1b. **Part swap on a routed board: no `pcbnew` script** (`part-swap.md`).
2. **Know which check you just ran.** `pcb_check_collisions`: component against component only (0 collisions can still fail placement). `pcb_check_placement`: the broader pure-Python check, **still not a DRC**. `pcb_run_drc`: one real DRC run, NOT the acceptance gate; read `unconnected_count` as well as `violation_count`: a completely unrouted board can show `violation_count: 0`.
3. **Autorouting is a checkpoint, not a step.** `propose_route_with_retry` writes nothing and returns a `revision_token`; `confirm_route` applies it and re-runs DRC. Read `drc_after` after every confirm. Never trust a router's own score, and `traces_applied > 0` is not success. A clean `drc_after` is still not done (step 7). Both are there from the start; `load_toolset routing` says in `routers` which router can run here.
3a. **Two backends, `freerouting` (default) and `kicad_routing_tools`.** Never silently choose `escalation="fab"`: it goes below the board's own rules and must be disclosed. When a proposal says `requires_acknowledgement` (strict-size flag), `confirm_route` refuses until you pass `acknowledge_router_flags=True` knowingly. KRT results never count as routed without a `verify_board` PASS; route signals with power and GND excluded, then pour the zones (`routing.md`).
3b. **Inspecting or finishing a routing: use the existing finders, never throwaway scripts.** Load the `kicad-route-finishing` skill (and [docs/wiki/routing.md](https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof/blob/main/docs/wiki/routing.md), "Inspecting a routing (in order)"). Start with `report_board_tidiness`, then `find_track_end_misses`, `find_track_jogs`, `find_track_width_changes`, `find_redundant_copper`, `find_alignment_offsets`, `report_track_bundles`, `find_track_detours`, `find_zone_fill_pieces`, `find_cut_off_zone_areas`, `check_ground_copper_paths`, `find_copper_shorts`, `report_critical_nets`, `report_sense_pairs`, `compare_board_revisions`, `compare_drc_results`, and for visual inspection `render_board_region` / `render_board_routing`.

4. **What is left to route comes from `kicad-cli`**: `pcb_run_drc` (`unconnected_count`); only `verify_board` judges the board; `gate` on an output is its last verdict for that file.
5. **Autoplacement is a proposal from a naive heuristic** (`propose_autoplacement` / `confirm_autoplacement`): surface it for review, re-check the result, and never confirm your own proposal and call the layout done (`placement.md`).
5a. **Edges and locks**: `lock_footprints` sets or clears a lock (`placement.md`).
5b. **Test points come after routing** (autoplacement leaves them out). **Keepouts and isolation slots:** `propose_keepouts_and_slots` / `confirm_keepouts_and_slots`, on a new revision (`placement.md`).
5c-5f. **Checks of placement quality, before routing:** `check_decoupling_placement`, `propose_decoupling_placement`, `check_passive_distance`, `score_part_rotations` (`placement.md`).
5g-5j. **After routing:** test points (`propose_testpoint_placement`), connector pin labels, board texts and the title block (`after-routing.md`).
6. **Rendering is secondary**: `render_board_diagnostic` is `authoritative: false`, for a human to look, never a correctness claim. **Never hand-edit the `.kicad_pcb`** (or any `.kicad_*` file); every change goes through the tools.
7. **"Routed" and "done" require a `verify_board` PASS** ([docs/TESTING.md](https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof/blob/main/docs/TESTING.md)): zero unconnected items on every net, zero error-level DRC, all zones filled, read from `kicad-cli` as *complete* lists. `gate: {verdict, stale, line}` is for exactly that file: anything but `PASS` with `stale: false` means no claim, and you report the full per-net unconnected list and the full violation list. "0 shorts", a category count, a sample or a `kicad_tools` position or ratsnest value has already produced one false "done". The Copilot tier is the default: above the autonomous ceiling the human owns power routing and zone topology.
8. **"PASS (necked)" is weaker than PASS**: quote it with the neck count and length (`necked_count`, `necked_length_mm`), never shorten it to "PASS" or "routed"; no rung is claimed from it (`routing.md`).
