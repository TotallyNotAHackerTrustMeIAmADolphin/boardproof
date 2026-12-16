# Finishing and pour

Toolset: `routing`. Skill: [kicad-route-finishing](../../.claude/skills/kicad-route-finishing/SKILL.md). The
`routing` toolset also holds `propose_via_reduction`, and `propose_zone_refill`, which the
[kicad-manufacture skill](../../.claude/skills/kicad-manufacture/SKILL.md) names for the refill before export. The pour runs through the core
`propose_pour_step` and `confirm_pour_step`; the term pour step is in
[docs/CONTEXT.md](../CONTEXT.md). Then [Done means PASS](done-means-pass.md).
