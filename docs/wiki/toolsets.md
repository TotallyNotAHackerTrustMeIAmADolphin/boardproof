# Toolsets

Loaded at start: the always-loaded core tools and the `project` toolset.

The environment variable `BOARDPROOF_TOOLSETS` names further toolsets to load at the start. Their tool descriptions then fill the context of every session; see [Toolsets loaded at the start](../../README.md#toolsets-loaded-at-the-start).

`list_toolsets` lists the toolsets, `load_toolset` loads one and `unload_toolset` unloads it. Each tool's own description is the reference for
its arguments; an argument a tool does not have is refused by name before the tool runs.

| Toolset | Step | Skill |
|---|---|---|
| core (always loaded) | project start, schematic import, board setup, pour, gate | [kicad-verification](../../.claude/skills/kicad-verification/SKILL.md) for `verify_board` |
| `project` (loaded at start) | create or open a project | none |
| `sourcing` | parts, datasheets, assets, BOM check | [kicad-sourcing](../../.claude/skills/kicad-sourcing/SKILL.md) |
| `library` | adopt symbols and footprints, library fixes | [kicad-sourcing](../../.claude/skills/kicad-sourcing/SKILL.md), [kicad-pcb](../../.claude/skills/kicad-pcb/SKILL.md) |
| `schematic` | schematic | [kicad-schematic](../../.claude/skills/kicad-schematic/SKILL.md) |
| `simulation` | SPICE, a side step before layout | [kicad-simulation](../../.claude/skills/kicad-simulation/SKILL.md) |
| `placement` | placement | [kicad-pcb](../../.claude/skills/kicad-pcb/SKILL.md) |
| `routing` | routing and finishing | [kicad-pcb](../../.claude/skills/kicad-pcb/SKILL.md), [kicad-route-finishing](../../.claude/skills/kicad-route-finishing/SKILL.md) |
| `verification` | DRC, ERC and geometry checks (not the gate) | [kicad-verification](../../.claude/skills/kicad-verification/SKILL.md) |
| `diagnostics` | renders for a visual check (not the gate) | [kicad-verification](../../.claude/skills/kicad-verification/SKILL.md) |
| `manufacturing` | fab rules, export, panelizing | [kicad-manufacture](../../.claude/skills/kicad-manufacture/SKILL.md) |
| `copilot` | live KiCad over IPC | none |

## Core tools for board setup

Always loaded, each a propose and confirm pair unless noted:
`propose_schematic_import`, `propose_input_preparation`, `propose_board_rules`,
`pin_rule_baseline` (a single call), `propose_board_outline`, `propose_keepouts_and_slots`,
`propose_silkscreen_minimums`, `propose_orphan_footprint_removal`. The pour runs later through
`propose_pour_step` ([Finishing and pour](finishing-and-pour.md)). No page documents their order yet; each tool's description and `src/boardproof/server.py` are
the reference.
The terms are in [docs/CONTEXT.md](../CONTEXT.md).
