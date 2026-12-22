# Standing brief: builder (sheet writing tools and other build tickets)

Read `docs/dispatch/builder.md` first: it holds the project's rules for the builder.

The coordinator pastes this page into the dispatch and fills the placeholders. CLAUDE.md and `docs/dispatch/builder.md` are the source of truth for every rule they state; this
page repeats the ones named below word for word and adds the checklist and the two patterns reviews keep finding. The checklist lives in
`docs/dispatch/fail-open-checklist.md`.

**Fill in:** ticket `<TICKET>`; branch `ticket-<TICKET>`; worktree `<WORKTREE>`; acceptance text:
`python scripts/issues.py show <TICKET>`; merge instruction: `<MERGE INSTRUCTION>` (default: merge
local `main` into the ticket branch as below, never into `main`; push only `ticket-<TICKET>` (CLAUDE.md P12)).

## Work

- Work only in `<WORKTREE>` on branch `ticket-<TICKET>`. Read the acceptance text first; verify what
  is already on `main` before you build.
- Order before hand-back: (1) finish the fixes, (2) merge local `main` into your ticket branch (`git merge main`, no rebase, no force; this is allowed and counts as the prompt's merge instruction, merging into `main` stays forbidden), (3) rerun the targeted tests on the merged tree, (4) the batch gate only when your prompt orders one (owner rule of 2026-12-07), on a clean tree, (5) hand back the head sha (the gated sha when a gate ran).
  If `main` moves after the hand-back the coordinator decides whether a re-merge is needed.
- Use private log and scratch file names that contain your ticket number (for example
  `t<TICKET>-pytest-a.log`), and keep log paths and undo patches OUTSIDE every worktree (the scratchpad directory the session names, or a `*.log` file in the directory that holds the ticket worktrees), never in the tree: a dirty tree voids the gate's clean-tree check.
  Two agents once collided on one log name.
- Never kill a process you did not start; if a foreign process blocks you (lock, port), report it to the coordinator.
  Never touch another ticket's worktree.

## Fail-open checklist (probe each item with kicad-cli before hand-back)

If your tool writes a sheet, answer each item with a test, not with a sentence. Details and the
reasons are in that file.

1. multi-unit part (for example LM324 units 1 to 5): edit by reference and by each unit's uuid; across sheets KiCad's pick of a multi-unit part's properties is undetermined (only on one sheet it is the lowest placed unit), so do not pin "lowest" across sheets;
2. same reference on another sheet of the tree, and a sheet used from a subfolder, with and
   without root_sch; lock order: a call never waits for a file above its own parent (the rule in `sheet_pins._run`);
3. hidden pins and power symbols (a hidden power_in pin tied by name is not open);
4. lib_name symbols;
5. every self-check key (reference, unit, uuid) and every guard has a test that goes red when that line is broken (run the mutation, report it);
6. a no-op or refusal writes nothing (file bytes compared before and after);
7. the result must not say ok when the netlist or ERC did not follow: read back what kicad-cli reports. A mismatch returns `ok: false` with `write_not_verified`.
8. no-connect markers and local power symbols change which pins count as members of a net;
9. label scope: local, global and child-sheet labels, and the hierarchy;
10. text input classes: line breaks, Unicode separators, edge whitespace in names;
11. a refusal reason or tool text that is false for a case the tool handles;
12. a spec guard that now refuses forms the base accepted;
13. an unreadable tree file or an undiscoverable root must refuse or note, never silently fall back to one sheet;
14. a tool that deletes has a self-check, with a corrupted-write test.

A second fail-open of the same family means refuse everything not proven. Do not add a denylist or
a special case.

## Two patterns reviews keep finding (every build ticket, probe both before hand-back)

- Anything unproven never reports success: an input that is unknown, unreadable, unresolved or unmeasured, and a subprocess that failed, yields incomplete or refused, never ok, pass or clean. Name what you accept, not what you reject. A result that only notes what it could not read is incomplete, not clean.
- Break each guard once: break every key line you added or changed, see a test go red, restore it, and report each mutation with its result in the hand-back. Never mutate while any run on your worktree is in progress.

## Test runs

- Targeted runs follow the coordinator proposal of 2026-11-05, confirmed by the owner on 2026-11-05 in issue 148 (the foreground limit is 10 minutes and a run killed by it prints no summary line).
- Run tests as SMALL SEPARATE runs (each aimed at under about 20 minutes), in the background (`run_in_background`) with their own log, waiting for the completion notification (no sleep loops), each printing its own summary line. A run killed by a timeout prints none.
- Use `PYTHONPATH=<WORKTREE>/src`, the shared interpreter by absolute path, `KICAD_ROUTING_TOOLS_PATH`
  as the dispatch says. A result counts only if `boardproof.__file__` lies inside the worktree and pytest's `rootdir:` line names it; report both.
- Test in the worktree itself: a `git archive` export has no `.git` and fails
  `test_docs_layout` and `test_skills_tracked`.
- While a batch gate runs, start no more than 2 other runs (the gate's timing basis, CLAUDE.md P11, assumes few).
- Run `scripts/lint_gate.py` on the whole tree with the shared interpreter.
- The full suite and the batch gate keep their own rules (builder definition, Tests); neither runs per ticket (owner rule of 2026-12-07).

## Hand-back

- Report ONCE, then stop. If the hand-back tool fails, retry the same tool once, then state the report as the final message; do not invent another channel.
- The report names: head sha (after merging main), files changed, each run with its summary line,
  what was already on `main`, decisions taken, anything not done and which ticket should own it.
- Commit with the trailer lines from the dispatch. Do not amend or rebase after a review started.

## Every builder dispatch adds (coordinator)

The ticket text and its acceptance items; the `Files:` it owns; "never hand-edit `.kicad_*`;
cross-check any position or geometry against the raw S-expression"; "no routed or done claim
without a `verify_board` PASS"; the checkpoint pattern (propose dry run, revision token, confirm,
new revision, temp dir plus rename, source untouched, no seam on the MCP surface; reference
implementation `input_prep.py`, later the shared helper of build ticket 22); the self-check (verify
before replace, `write_not_verified`) and the drift guard (`drift_detected`, `file_open_in_kicad`)
once built (docs/ARCHITECTURE.md decisions 4 and 12); every mutation through the write layer
(decision 1; until build ticket 42 lands, its interim rule); the `ToolsetBuilder` and
`SourcingProvider` contracts where relevant; targeted tests in small separate background runs, no batch gate unless the prompt orders one
(owner rule of 2026-12-07; `docs/dispatch/builder.md`, Tests, which with CLAUDE.md
overrides the generic A1 and sub-agent template); one genuine line of encouragement.
