# Boardproof wiki for agents

This wiki is an index. Each page names the step, the toolset and the skill, and links to the
text that owns the rule. It copies no rule: the skills in `.claude/skills/`, the glossary
[docs/CONTEXT.md](../CONTEXT.md), the decisions and known facts in
[docs/ARCHITECTURE.md](../ARCHITECTURE.md) and the gate in [docs/TESTING.md](../TESTING.md) win
over anything here.

Read first: [Done means PASS](done-means-pass.md).

## From idea to fab files

1. Pick the toolsets: [Toolsets](toolsets.md).
2. Source the parts and fill the BOM fields: [Sourcing and BOM fields](sourcing-and-bom-fields.md).
3. Draw the schematic and run ERC: [Schematic](schematic.md).
4. Import the schematic into the board and set up the board: [Board setup](board-setup.md).
5. Place the footprints: [Placement](placement.md).
6. Route: [Routing](routing.md).
7. Finish the routing and pour the zones: [Finishing and pour](finishing-and-pour.md).
8. Verify with the acceptance gate: [Done means PASS](done-means-pass.md).
9. Export the manufacturing files: [Manufacturing](manufacturing.md).

## Pages

- [Toolsets](toolsets.md)
- [Done means PASS](done-means-pass.md)
- [Sourcing and BOM fields](sourcing-and-bom-fields.md)
- [Schematic](schematic.md)
- [Board setup](board-setup.md)
- [Placement](placement.md)
- [Routing](routing.md)
- [Finishing and pour](finishing-and-pour.md)
- [Manufacturing](manufacturing.md)
- [Running on Linux and in the cloud](setup-linux-cloud.md)
- [Keep an agent from editing KiCad files as text](protect-board-files.md)
