# Placement

Toolsets: `placement`, `library`. Skill: [kicad-pcb](../../.claude/skills/kicad-pcb/SKILL.md).
Placement checks are in [kicad-verification](../../.claude/skills/kicad-verification/SKILL.md). Known facts:
[docs/known-facts/geometry-and-kicad-tools.md](../known-facts/geometry-and-kicad-tools.md).

## Aesthetic preferences (one field project)

These are one owner's preferences from one 2-layer board; confirm them for your board before treating them as rules:

- Arrange repeated circuit blocks as a row or grid of identical cells (avoid wasted space and squashed groups).
- Place small parts in one orientation on a fixed grid; line up blocks on shared edges.
- Lay out the power path as a straight line.
- Rotate ICs so pins face their partner.
- Keep decoupling capacitors at the pin — this beats the grid.
- Moving parts and connectors for better routing is expected without asking.
