# CLAUDE.md

Playbook: docs/playbook/AGENT-WORKFLOW-PLAYBOOK.md (read Core at session start). Project rules (here or in the file a line names) win over the playbook and the plugin's agent definitions (`docs/dispatch/dispatching.md`, "Overrides of the playbook").

**Before changing code** read `docs/CONTEXT.md` (glossary), `docs/ARCHITECTURE.md` up to "Known facts and gotchas" (search `docs/known-facts/` by topic), `docs/ROADMAP.md`, and of `docs/TESTING.md` the acceptance gate section and the sections your change touches. **In a ticket session** also `docs/WORKFLOW.md`, `docs/dispatch/builder.md` and `docs/dispatch/review-rules.md`.

## Project

`src/boardproof/`: a Python MCP server for KiCad. The **Copilot tier** is the default; the **Autonomous tier** is earned one board class at a time by passing the acceptance gate. No rung has been passed with a plain PASS; `PASS (necked)` is weaker and always labelled (`docs/TESTING.md`, "Acceptance ladder").

## Hard rules (no exceptions)

1. **Never hand-edit KiCad files.** `.kicad_sch`, `.kicad_pcb`, `.kicad_sym`, `.kicad_mod`, `.kicad_pro` and `.kicad_dru` are never patched with Read/Write/Edit/sed, not even for a "small fix" (pad angles are stored board-absolute). Make every mutation through this project's MCP tools, or, where none exists, through the write layer (scripts: inside `write_layer.guarded`) on `kicad_tools`' low-level S-expression API. Never mutate through the high-level models' setters or `save`. Do not write raw text.
2. **Never trust `kicad_tools` position or geometry convenience properties without cross-checking.** `Pad.position`, `Footprint.position` and `Zone.polygon` have been wrong by the board/page origin, and `pad.size = (...)` is silently not saved. Before you state, act on or report a position or geometry fact, read the raw `(at ...)`, `(size ...)` or `(polygon ...)` S-expression, or cross-check against it. Never base a mutation on a convenience property alone.
3. **Never call a board routed or done without a `verify_board` PASS.** The PASS must come from the acceptance gate (docs/TESTING.md): one machine-checked verdict, zero unconnected items on every net, zero error-level DRC, all zones filled and verified, all figures from `kicad-cli` output. Samples, category counts, "0 shorts", a router's own score and `kicad_tools` properties are never evidence of done. `FAIL` and `INCOMPLETE` never count. Without a PASS, make no routed or done claim at all; report the complete per-net unconnected list and the complete violation list from `verify_board` (or from `kicad-cli pcb drc` when the gate cannot run).

## Working convention

- **Every build ticket gets an adversarial review** (`docs/dispatch/review-rules.md`). CLEAN means no BLOCKS finding. Nothing is merged without CLEAN.
- **A rule that was broken once becomes a test or a hook.**
- **Batch tools, not one-item-per-call.** Where no tool exists, build one through the write layer, never a one-off script.

## Ground rules

- P1: Human-only: logins and credentials; a pull request on another project or a comment on another person's thread (filing an issue is allowed); spending (no paid GitHub). Committing, pushing your own ticket or research branch, and landing with `LAND` need no question. The Freerouting jar (GPLv3) is never committed; Licences, downloads: `THIRD_PARTY.md`; never vendor KiCad's demos.
- P2: Hard rule 1 has one exception: a test-local `.kicad_dru` under `tmp_path`. Never edit `docs/playbook/`. Never force-push, never delete `main`, no other force operation.
- P4: n/a.
- P9: The safety path is false claims about a board. Unknown, absent, unparsed or unreachable means incomplete, never pass. Measuring: `docs/TESTING.md`, "Measurement protocol".
- P5: One build ticket, one cloud session, from the first edit to the landing; its only sub-agent is its independent reviewer. The manager only manages. Limits, models, briefs: `docs/dispatch/dispatching.md`.
- P6: Before a merge run only the **targeted tests**: `python scripts/run_tests.py --changed`, `scripts/lint_gate.py`. Only exit code 0 is a pass; a red test stops the merge. Read `docs/TESTING.md`, "How agents run tests", before you run any test.
- P7: Critical-class text (`CLAUDE.md`, `docs/CONTEXT.md`, `docs/dispatch/**`, `.claude/skills/**`, tool descriptions) needs a CLEAN adversarial review before it is merged into `main`, even from a planning ticket. Critical code: `docs/dispatch/dispatching.md`, "Risk classes".
- P8: `docs/TESTING.md`, "What enforces each rule".
- P10: At 90% of the 5-hour window sessions hand over and stop (`docs/WORKFLOW.md`, "Sessions"); from 90% of it or of the week on nothing new starts (`docs/dispatch/dispatching.md`). A job past about 3x its expected duration is stopped and escalated. `kicad-cli` and router jobs run under `timeout`.
- P11: The batch gate (`scripts/batch_gate.py`) runs only at a milestone or when the manager orders it, in the background, never per ticket; its stop point is the worst case it prints at its start (`docs/TESTING.md`, "The batch gate").
- P12: Work on `ticket-<n>` from the current `origin/main`; push often. No pull requests. `main` changes only in a landing: only the ticket session that got `LAND` from the manager squash-merges its own CLEAN ticket and pushes it (`docs/WORKFLOW.md`, "Landing").
- P14: Session start: the ticket's newest `HANDOVER` comment and `git status`.
- P15: Answer the owner in English in chat (owner, 2026-12-25); docs and code are English. Ask only when truly blocked (credentials, accounts, a scope or direction call), one question at a time, with a recommendation; else decide, record why in the ticket, go on.

## Agent skills

- P3: Tickets are public GitHub issues (no real name or machine path), `scripts/issues.py`: `docs/WORKFLOW.md`, `docs/agents/issue-tracker.md`.
- P13: Glossary, decisions, known facts: above; `docs/HISTORY.md`, the memory directory, `docs/agents/domain.md`.
- P16, P17: `docs/dispatch/dispatching.md`, "Skills".
