# Done means PASS

The one rule: a board is called routed or done only after a `verify_board` PASS.

Only PASS counts. What FAIL and INCOMPLETE mean and what to report without a PASS: hard rule 3
of [CLAUDE.md](../../CLAUDE.md). `PASS (necked)` is a rung-runner label, not a `verify_board` verdict.

The gate and its figures: [docs/TESTING.md](../TESTING.md). The terms PASS, FAIL, INCOMPLETE and
gate: [docs/CONTEXT.md](../CONTEXT.md). How to run it: the
[kicad-verification skill](../../.claude/skills/kicad-verification/SKILL.md).
