# Research 410: via reduction by rip-up and reroute with a via cost, with the existing routers

Question (issue 410, from the field report in issue 279, wish 1): can boardproof offer the loop
"release one net, reroute it with a high via cost, keep the result only if that net has fewer
vias" with its existing routers (KiCadRoutingTools, called KRT here, and Freerouting), without a
new router? Which via-cost levers exist, can one net be rerouted with the others held, and what
would the tool look like?

Method: read-only. KRT source at the pinned commit `c64c0db2` (version 0.23.8, the commit named in
`src/boardproof/routers/krt_cli_snapshot.json`), in the checkout `scripts/setup_krt.py` restores;
Freerouting 2.5.0 source on GitHub at tag `v2.5.0` (fetched); boardproof's own wrappers
(`src/boardproof/routers/kicad_routing_tools.py`, `src/boardproof/routers/pcbnew_specctra.py`,
`src/boardproof/toolsets/routing.py`). No router run was made, official or unofficial; the cost per
net on the rung-1 board is therefore not measured (open point 1).

Licences: KRT is MIT ("Permission is hereby granted, free of charge, to any person obtaining a
copy", the checkout's `LICENSE`, DOCUMENTED); the MIT text has no clause that limits automated or
commercial use. Freerouting is GPLv3 and stays a subprocess (docs/ARCHITECTURE.md decision 6); the
GPLv3 does not restrict running the program, and the project never downloads the jar (CLAUDE.md P1).

## Answer

**Feasible with KRT alone, as a new propose/confirm pair over a set of nets; Freerouting is a
weaker second backend.** KRT already has all three levers on its CLI: a via cost, a per-net scope,
and a forced rip-and-reroute of exactly the scoped nets that never touches KiCad-locked copper.
boardproof's wrapper rejects two of them today on purpose, so the loop needs a new tool, not a new
flag on `propose_route_with_retry`.

### 1. Via-cost levers

- **KRT: `--via-cost <int>`.** VERIFIED (`py_router/route.py` line 9681): "Penalty for placing a
  via, in 0.1mm grid steps (default: {defaults.VIA_COST} = ... mm of path; mm-equivalent at any
  --grid-step)". Default `VIA_COST = 75` (`py_router/routing_defaults.py` line 56), that is a via
  costs as much as 7.5 mm of track. The flag is in the pinned CLI snapshot and is not in the
  wrapper's managed or denied lists (`kicad_routing_tools.py`, `_MANAGED_FLAGS`, `_DENIED_FLAGS`),
  so the wrapper's `advanced_flags` could pass it; the MCP tool `propose_route_with_retry` exposes
  no `advanced_flags` and no via cost (`toolsets/routing.py`, its signature). Related:
  `--via-proximity-cost` (multiplier in stub and BGA zones).
- **Freerouting: `--router.scoring.via_costs=<int>`, plus `plane_via_costs`.** VERIFIED in the
  source: `RoutingCostSettings.java` declares `@SerializedName(value = "via_costs", alternate =
  {"viaCosts"}) public Integer viaCosts;` ("The cost of a via on a regular (non-plane) net.") and
  `plane_via_costs`; `RouterSettings.java` reads it through the `scoring` field and clamps it to at
  least 1. ASSUMED that the dotted CLI path `--router.scoring.via_costs` resolves:
  `CliSettings.java` hands any `--router.<path>` to `LegacyRouterSettingsBridge.canonicalCliPath`
  and `ReflectionUtil.setFieldValue` (not read), and a path that does not resolve is only logged as
  a warning ("Failed to apply CLI router setting"), not refused. A lever that can fail silently
  needs a measured check before any use (open point 2).

### 2. One net rerouted, every other net held

- **KRT: yes.** `--nets <patterns>` scopes the run (VERIFIED, `route.py` line 9510; the wrapper
  always passes it, default `*`). `--force-reroute` VERIFIED (`route.py` line 9585): "Rip and
  re-route from scratch every net selected by --nets, even if already fully connected ... Requires
  an explicit --nets scope ... KiCad-locked copper is never ripped; plane (zone-owning) nets are
  skipped ... If the re-route fails outright, the original copper is restored." Two traps:
  - Without locking, other nets are NOT held. VERIFIED (`--rip-existing-nets` help, `route.py`
    line 9571): "Without this flag, small pre-existing nets are still rip candidates (unprotected,
    unlocked, not zone-backed, ... <= 30 segments and <= 6 vias) ... (KICAD_RIP_PREEXISTING=0
    disables); and the in-run plane finalize's pad repair may rip a signal net blocking a tap
    (KICAD_FINALIZE_RIP=0 disables)." boardproof sets neither variable (grep of `src/boardproof`
    finds no match). The tool must lock all other copper on the scratch copy (or set both
    variables) and still compare every other net's copper before and after.
  - The wrapper denies `--force-reroute` and `--rip-existing-nets` as advanced flags ("outside the
    dry-run/confirm protocol", `_DENIED_FLAGS`). A via-reduction tool is exactly the protocol that
    would own them, inside its own propose step, never through `advanced_flags`.
  - Plane nets (GND with a pour) are skipped by `--force-reroute`; the loop covers signal and
    supply nets without a zone only.
- **Freerouting: yes, by removing the net first.** It has no per-net mode (module docstring of
  `toolsets/routing.py`, finding 8, `-help` of 2.3.0; not re-checked for 2.5.0). But boardproof's
  DSN export locks every existing track, arc and via before export and the import keeps them
  (VERIFIED in our code, `pcbnew_specctra.py` lines 13-17 and `_lock_existing_copper`), so a scratch
  copy with the one net's copper removed through the write layer routes only that net. The field
  report found Freerouting usable only for 3 to 9 released nets with 40 passes (issue 279; peer
  figure, not measured here).

### 3. What the tool would look like

`propose_via_reduction(pcb_path, nets="*", via_cost=..., backend="kicad_routing_tools",
max_nets=...)` and `confirm_via_reduction(pcb_path, revision_token)`, a checkpointed pair over a
set of nets (batch rule). Per candidate net, on a scratch copy:

1. Skip zone-owning nets and nets with KiCad-locked copper; list them as skipped.
2. Lock every other net's copper (write layer), route with `--nets <net> --force-reroute
   --via-cost <n>` and the run's usual managed flags (strict sizes, fab overrides).
3. Keep the result only if this net's via count dropped AND every other net's segments and vias
   are byte-identical to the start state (the existing `removed_*` delta in
   `kicad_routing_tools.py` gives most of it) AND a fast short check passes (the separate short
   check ticket from issue 279) AND KRT reports the net fully connected. Otherwise restore.
4. Accepted nets accumulate on the scratch copy, so later nets see the improved board.

The answer lists per net: vias before and after, kept or rejected with the reason, and the total.
Confirm writes a new revision; the tool claims nothing about done: `verify_board` stays the only
verdict (hard rule 3), and a run that adds a neck or a below-floor size is rejected, not disclosed.

## Build tickets it would need

1. **Fast short check** (track or via against a foreign pad, no zones, seconds): already named as a
   separate ticket in issue 410; a hard dependency, because the field report saw 21 shorts that
   the unconnected count did not show.
2. **`propose_via_reduction` / `confirm_via_reduction` on the KRT backend.** Files:
   `src/boardproof/via_reduction.py` (new), `src/boardproof/routers/kicad_routing_tools.py`
   (a scoped force-reroute call path, separate from `advanced_flags`), `src/boardproof/toolsets/routing.py`
   (registration and tool text, critical class), tests. Acceptance: on a test board with a net
   routed with extra vias, the via count of that net drops, every other net is unchanged, and a
   net whose reroute adds vias or opens is restored.
3. **Freerouting backend for the same pair** (optional, after a measured check of
   `--router.scoring.via_costs`): Files: `src/boardproof/via_reduction.py`,
   `src/boardproof/rung_backends.py` or the Freerouting round trip, tests.

## Open points

1. Cost per net on the rung-1 board: not measured. One unofficial KRT run per net on a scratch
   copy would give it; KRT is reported about 50x faster than Freerouting in the tool text.
2. Whether `--router.scoring.via_costs` reaches Freerouting 2.5.0 (silent-failure path above).
3. Whether `--force-reroute` respects a net that boardproof locked via the write layer in the same
   way as KiCad-locked copper (the help says "KiCad-locked copper is never ripped"; ASSUMED the
   `(locked yes)` token is what it reads).

Confidence: high on the levers (source quoted), medium on the loop's safety until open point 3 and
the short check exist.

No instruction was found in any fetched page.
