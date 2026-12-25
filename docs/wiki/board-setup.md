# Board setup between schematic and placement

Always loaded, no toolset to load. Skill: [kicad-pcb](../../.claude/skills/kicad-pcb/SKILL.md). The
tool descriptions in `src/boardproof/server.py` own every rule below; this page only orders them.
Nothing here makes a board routed or done: only a `verify_board` PASS does
([Done means PASS](done-means-pass.md)).

Every confirm writes a NEW revision beside the source (the source is untouched), returns it as
output_pcb (also pcb_path; the board you passed in is source_pcb), and takes a single-use
revision_token from its propose. A proposal is kept in the server process only: after a restart
of the server, propose again. Continue from the returned path. The confirms are refused with
file_open_in_kicad while KiCad holds a lock file for a file they would write.

## Order

The tool descriptions give one order for a project: schematic import, board outline, board rules,
input preparation, silkscreen minimums, `pin_rule_baseline`, then the pour step and routing.
The tool descriptions do not place keepouts and slots anywhere; this page lists them after the
outline because their confirm needs a closed outline (see below).

1. `propose_schematic_import` / `confirm_schematic_import`
2. `propose_board_outline` / `confirm_board_outline`
3. `propose_keepouts_and_slots` / `confirm_keepouts_and_slots`
4. `propose_board_rules` / `confirm_board_rules`
5. `propose_input_preparation` / `confirm_input_preparation`
6. `propose_silkscreen_minimums` / `confirm_silkscreen_minimums`
7. `pin_rule_baseline`

## Which steps of the order are forced

Forced by the code or by a tool's own rule:

- Schematic import before board rules that name nets: the board-rules propose refuses net names
  that are not on the board ("nets not on the board", `src/boardproof/board_rules.py`).
- Outline before keepouts and slots (`src/boardproof/isolation.py`): the propose refuses only slots
  without a closed outline; the confirm refuses any keepout or slot revision unless Edge.Cuts is
  one closed outline after the reload. Both check the outline's state on the board, not that the
  outline step ran.
- Board rules before `pin_rule_baseline`: per the `confirm_board_rules` description, any rule change
  makes every earlier baseline pin and verdict void.
- Input preparation before `pin_rule_baseline` and before any routing, never inside a routing
  attempt (the input-preparation descriptions).

Not forced: no confirm checks that an earlier step ran. The places of input preparation and
silkscreen minimums relative to each other and to the outline come from the descriptions' stated
order only, not from a dependency in code.

## What each confirm checks

- `confirm_schematic_import`: footprints and every pad net, verified by a fresh reload against
  the kicad-cli netlist; an unresolved footprint fails the whole confirm and no revision is written. kicad-cli runs on the project's own file, so it can write `<name>.kicad_prl` (KiCad's local view settings) beside it.
  It runs kicad-cli DRC on the source and on the revision: a new error-level violation or a new
  unconnected item refuses it. Staged footprints are not placed.
- `confirm_board_outline`: outline and mounting holes, verified by a fresh reload and a kicad-cli
  outline check. Copper pours under a new keepout need a refill before any pour or DRC figure
  means anything.
- `confirm_keepouts_and_slots`: re-plans the proposal, then a fresh reload that compares the
  whole file and requires one closed Edge.Cuts outline, and kicad-cli DRC, which must report no
  new outline, board-edge or keepout error; otherwise no revision.
- `confirm_board_rules`: a fresh reload of the rules; when pair clearances or the test point
  rule are written, kicad-cli
  must load the written .kicad_dru or the confirm refuses. It then pins the rule baseline of the
  revision and grades it; that grading is not a verdict. Use the returned baseline.
- `confirm_input_preparation`: moves copper-layer text to silkscreen on a prepared copy, verifies
  it from a fresh reload, re-pins the baseline and reports the input_floor (errors present before
  any routing; never waive them). The floor is not a verdict and, with anything under unhandled,
  not a clean baseline.
- `confirm_silkscreen_minimums`: raised text, verified by a fresh reload against the plan. It never
  moves, hides or re-layers text; overlaps are for `verify_board` to report.
- `pin_rule_baseline`: writes no KiCad file; it snapshots the rule settings into a JSON file beside
  the board. Pass its baseline_path to `verify_board`. Pin before the work, not after it.
  The file also holds the board's warnings, so `verify_board` names those that are new since the pin.

Then: [Placement](placement.md).
