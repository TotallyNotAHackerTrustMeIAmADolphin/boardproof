# Standing brief: reviewer (adversarial review of one branch head)

Read `docs/dispatch/reviewer.md` first: it holds the project's rules for the reviewer.

Whoever dispatches the reviewer (in a ticket session, that session) pastes this page into the dispatch and fills the placeholders. CLAUDE.md and `docs/dispatch/reviewer.md` are the source of truth for every rule they state;
this page repeats the ones named below word for word and adds the checklist. The checklist lives in
`docs/dispatch/fail-open-checklist.md`.

**Fill in:** ticket `<TICKET>`; branch `ticket-<TICKET>`; builder worktree `<WORKTREE>` (read-only
for you); head sha to review `<SHA>`; acceptance text: `python scripts/issues.py show <TICKET>`;
test runs (CLAUDE.md P6): `python <review worktree>/scripts/run_tests.py <paths>`;
merge instruction: `<MERGE INSTRUCTION>` (default: you merge nothing and change nothing in the
builder's worktree or the main checkout); scratch directory `<SCRATCH>` (required: never dispatched unfilled).

## Scratch directory

For whoever dispatches, before the first dispatch:

- If `PLAYBOOK_SCRATCH` already names an existing directory, never overwrite it: the builders' worktrees live under it. Outside every checkout it is `<SCRATCH>`; inside one, make `<SCRATCH>` as below and set nothing.
- Otherwise make one and use the printed path (the default in a cloud session):
  `mktemp -d /tmp/boardproof-rev-<TICKET>.XXXXXX`
- Then set the variable: `{"env": {"PLAYBOOK_SCRATCH": "<SCRATCH>"}}` in the uncommitted `.claude/settings.local.json` of the checkout, keeping what the file already holds. A running session takes it over. The plugin's `playbook:reviewer` definition stops without it, and its `WorktreeCreate` hook refuses anything but an absolute path. If the write is refused, do not work around it: dispatch with the filled field.

For the reviewer: `<SCRATCH>` is the `<scratch>` of the agent definition. Use it literally, also when `PLAYBOOK_SCRATCH` is empty. If it is unfilled, not absolute, not an existing directory or inside a checkout, stop and report that. In a cloud session `<worktrees dir>` is `<SCRATCH>/work`, and the logs go under `<SCRATCH>`.

## Setup

- Review the full sha your prompt names in your OWN detached git worktree of that sha, never in the builder's worktree and never in a `git archive` export (an export has no `.git` and fails `test_docs_layout` and `test_skills_tracked` falsely):
  `git worktree add --detach <worktrees dir>/rev-<ticket>-<sha7> <sha>`; remove it at the end. `<worktrees dir>` is the directory that holds the ticket worktrees.
  If `git worktree add` fails, report it to whoever dispatched you, or use a `git init` copy with `git add -A` and a committed baseline, labelled as such in your report; never silently an export without `.git`.
  `git worktree add` and `git worktree remove` write only metadata under `.git`.
- Mutations happen in that private worktree only: restore with `git checkout -- .` after each. Never mutate a worktree while a batch gate runs on it.
  Never mutate while ANY run on that worktree is in progress; restore only after it has ended.
- Judge the sha you were given. If `main` moved since, that is not a finding unless it conflicts.
- A delta review: the builder merged `main` before hand-back, so limit the delta to the ticket's own paths (`git diff <reviewed> <head> -- <ticket paths>`, or the commits since the reviewed sha authored for the ticket). Report a merge conflict; never resolve it.
- Use private log and scratch file names that contain your ticket number and `rev` (for example
  `rev-<TICKET>-a.log`), and keep log paths and undo patches OUTSIDE every worktree (the scratchpad directory the session names, or a `*.log` file in the directory that holds the ticket worktrees), never in the tree: a dirty tree voids the gate's clean-tree check.
  Two reviewers once collided on one log name.
- Never kill a process you did not start; if a foreign process blocks you (lock, port), report it to whoever dispatched you.

## Fail-open checklist (probe each item with kicad-cli; a missing probe is a finding)

The reasons are in that file.

1. multi-unit part (for example LM324 units 1 to 5): edit by reference and by each unit's uuid; across sheets KiCad's pick of a multi-unit part's properties is undetermined (only on one sheet it is the lowest placed unit), so a test must not pin "lowest" across sheets;
2. same reference on another sheet of the tree, and a sheet used from a subfolder, with and
   without root_sch; lock order: a call never waits for a file above its own parent (the rule in `sheet_pins._run`);
3. hidden pins and power symbols (a hidden power_in pin tied by name is not open);
4. lib_name symbols;
5. every self-check key (reference, unit, uuid) and every guard has a test that goes red when that line is broken (run the mutation yourself);
6. a no-op or refusal writes nothing (file bytes compared before and after);
7. the result must not say ok when the netlist or ERC did not follow: read back what kicad-cli reports. A mismatch returns `ok: false` with `write_not_verified`.
8. no-connect markers and local power symbols change which pins count as members of a net;
9. label scope: local, global and child-sheet labels, and the hierarchy;
10. text input classes: line breaks, Unicode separators, edge whitespace in names;
11. a refusal reason or tool text that is false for a case the tool handles;
12. a spec guard that now refuses forms the base accepted;
13. an unreadable tree file or an undiscoverable root must refuse or note, never silently fall back to one sheet;
14. a tool that deletes has a self-check, with a corrupted-write test.

Also check that no test pins a guess that kicad-cli contradicts. A second fail-open of the same
family means refuse everything not proven. The design is then the finding.

## Hand-back

- Class every finding BLOCKS or FOLLOW-UP (`docs/dispatch/review-rules.md`, "What a finding blocks"). The verdict is
  CLEAN only with no BLOCKS finding.
- Report ONCE, then stop. If the hand-back tool fails, retry the same tool once, then state the report as the final message; do not invent another channel.
- The report names: the reviewed sha, the verdict, each finding with its class and evidence, each
  mutation you ran and its result, each run with its summary line, and what you took over from the builder's runs.
- Remove your review worktree (`git worktree remove --force <path>`), then report: the hand-back ends your run.

## Every reviewer dispatch adds (whoever dispatches)

Mutation testing in the reviewer's own review worktree (a detached git worktree of the reviewed
sha, never the builder's worktree and never a `git archive` export; `PYTHONPATH=<review
worktree>/src`, verify `boardproof.__file__` points into the review worktree before trusting a
result; restore with `git checkout -- .` after each mutation, only after the run has
ended), real `kicad-cli` where the claim is about KiCad behaviour, and the findings the
reference module needed. The verdict, the reviewed commit and the review text go into the ticket.
Each BLOCKS finding becomes a failing test before its fix; a FOLLOW-UP's test is written in the
same fix round.
