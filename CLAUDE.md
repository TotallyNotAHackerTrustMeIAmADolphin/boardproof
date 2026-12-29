# CLAUDE.md

Playbook: docs/playbook/AGENT-WORKFLOW-PLAYBOOK.md (read Core at session start). Project rules: here, or in the file a line names; they win over the playbook and the plugin's agent definitions (`docs/dispatch/dispatching.md`, "Overrides of the playbook").

**Before changing code** read `docs/CONTEXT.md` (glossary), `docs/ARCHITECTURE.md` up to "Known facts and gotchas" (search `docs/known-facts/` by topic), `docs/ROADMAP.md`, and of `docs/TESTING.md` the acceptance gate section and the sections your change touches. **In a ticket session** also `docs/WORKFLOW.md`, `docs/dispatch/builder.md` and `docs/dispatch/review-rules.md`.

## Project

A Python MCP server (`src/boardproof/`) that automates KiCad PCB work. One earlier run on a large board claimed "routed" and was wrong. So the promise is tiered by board class. The **Copilot tier** is the default; the **Autonomous tier** is earned one board class at a time by passing the acceptance gate. No rung has been passed with a plain PASS; `PASS (necked)` is weaker and always labelled (`docs/TESTING.md`, "Acceptance ladder").

## Hard rules (no exceptions)

1. **Never hand-edit KiCad files.** `.kicad_sch`, `.kicad_pcb`, `.kicad_sym`, `.kicad_mod`, `.kicad_pro` and `.kicad_dru` are never patched with Read/Write/Edit/sed, not even for a "small fix". KiCad reads tokens, not layout, but a text edit easily breaks what it does depend on: a raw line break inside a string silently drops a whole sub-sheet, a reordered token makes pads lose their nets with no error, an unquoted number or an unknown token fails the load, and pad angles are stored board-absolute. Make every mutation through this project's MCP tools, or, where no tool exists yet, through the project's write layer on `kicad_tools`' low-level S-expression API. Never mutate through the high-level models' setters or `save`. Do not write raw text.
2. **Never trust `kicad_tools` position or geometry convenience properties without cross-checking.** `Pad.position`, `Footprint.position` and `Zone.polygon` have all returned board-absolute coordinates that were wrong by the board/page origin. `pad.size = (...)` is silently not saved. Each of these has already led to a confident false claim, including "mounting holes 30-90 mm off the board" when they were not. Before you state, act on or report any position or geometry fact, read the raw `(at ...)`, `(size ...)` or `(polygon ...)` S-expression, or cross-check against it. Never base a mutation on a convenience property alone.
3. **Never call a board routed or done without a `verify_board` PASS.** The PASS must come from the acceptance gate (docs/TESTING.md): one machine-checked verdict with zero unconnected items on every net, zero error-level DRC, and all zones filled and verified. All figures come from `kicad-cli` output. Samples, category counts, "0 shorts", a router's self-reported score and `kicad_tools` properties are never evidence of done. `verify_board` exists (`src/boardproof/verify_board.py`, always loaded). Only its `PASS` counts; `FAIL` and `INCOMPLETE` never do. Without a PASS, make no routed or done claim at all. Report the complete per-net unconnected list and the complete violation list from `verify_board` (or from `kicad-cli pcb drc` when the gate cannot run) instead. When the answer is cut (`truncated`), the complete lists are in the file it names (`full_lists.path`): report each count and that path.

## Working convention

- **Every build ticket gets an adversarial review** (`docs/dispatch/review-rules.md`). CLEAN means no BLOCKS finding. A BLOCKS finding becomes a failing test before its fix. A FOLLOW-UP that is a pure fix is fixed in the same ticket before the merge. Re-review the delta until the verdict is CLEAN, with no limit on the number of rounds. Nothing is merged without CLEAN.
- **A rule that was broken once becomes a test or a hook.**
- **Batch tools, not one-item-per-call.** Where no tool exists, build one through the write layer, never a one-off script.

## Ground rules

- P1: Human-only: logins and credentials; a pull request on another project or a comment on another person's thread (filing an issue is allowed); spending (no paid GitHub). Committing, pushing your own ticket or research branch, and landing with `LAND` need no question. The Freerouting jar (GPLv3) is never committed; a download is the pinned release, checked against the recorded SHA-256. Licences: `THIRD_PARTY.md`; demos read from the KiCad install are never vendored.
- P2: Never by hand: the six KiCad file types (hard rule 1; one exception: a test-local `.kicad_dru` under `tmp_path`). Never edit `docs/playbook/`. Never force-push, never delete `main`, no other force operation.
- P4: n/a (no production).
- P9: The safety path is false claims about a board. Unknown, absent, unparsed or unreachable means incomplete, never pass. A measurement is reported as it is, a failure too; no re-run to improve an outcome (`docs/TESTING.md`, "Measurement protocol").

## How to dispatch

- P5: One build ticket, one cloud session, from the first edit to the landing; its only sub-agent is its independent reviewer. The manager only manages. Limits, models, briefs: `docs/dispatch/dispatching.md`.
- P6: Before a merge run only the **targeted tests**: `python scripts/run_tests.py --changed` and `scripts/lint_gate.py` (with the `.venv` interpreter), before the review, and on the merged tree when it differs; while building, `python scripts/run_tests.py <paths>`. 10 minutes of test time per ticket, all stages together. Foreground, one run at a time, each under 4 minutes. Only exit code 0 is a pass (75: busy, try again). If it prints tests that reach the change and did not run, ask the manager for a full run. A red test stops the merge. Nothing that passed runs again on the same tree; name what was not run. In full: `docs/TESTING.md`, "How agents run tests".
- P7: Critical-class text (`CLAUDE.md`, `docs/CONTEXT.md`, `docs/dispatch/**`, `.claude/skills/**`, tool descriptions) needs a CLEAN adversarial review before it is merged into `main`, even from a planning ticket. Critical code: `docs/dispatch/dispatching.md`, "Risk classes".
- P8: `docs/TESTING.md`, "What enforces each rule".
- P10: At 90% of the 5-hour window sessions hand over and stop (`docs/WORKFLOW.md`, "Sessions"); from 90% of it or of the week on nothing new starts (`docs/dispatch/dispatching.md`). A job past about 3x its expected duration is stopped and escalated. `kicad-cli` and router jobs run under `timeout`.
- P11: The batch gate (full suite, `python scripts/batch_gate.py`) runs only at a milestone or when the manager orders it, in the background, never per ticket; its stop point is the worst case it prints at its start (`docs/TESTING.md`, "The batch gate"). Only entries of `scripts/known-red.txt` may fail and of `scripts/known-skips.toml` may skip; a new entry needs its own ticket and a review.
- P12: Work on `ticket-<n>`, branched from the current `origin/main`; commit and push it often. No pull requests. `main` changes only in a landing: only the ticket session that got `LAND` from the manager squash-merges its own CLEAN ticket and pushes it (`docs/WORKFLOW.md`, "Landing"). Trailers: the session's attribution block.

## Session duties

- P14: Session start: the ticket's newest `HANDOVER` comment and `git status`.
- P15: Answer the owner in English in chat (owner, 2026-12-25); docs and code are English. Ask only when truly blocked (credentials, accounts, a scope or direction call): one question at a time, with a recommendation, in a ticket session as a `QUESTION` comment. Otherwise decide, record why in the ticket and go on. Open owner decisions: label `needs-owner`.

## Agent skills

- P3: Planning and tickets are GitHub issues, through `python scripts/issues.py`; write each so that it may become public (no real name, no machine path): `docs/WORKFLOW.md`, `docs/agents/issue-tracker.md`.
- P13: Glossary, decisions and known facts: above; evidence and superseded wording `docs/HISTORY.md`; the memory directory; `docs/agents/domain.md`.
- P16, P17: `docs/dispatch/dispatching.md`, "Skills".
