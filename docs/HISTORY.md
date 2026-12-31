# History: evidence, incidents and superseded wording

Why a rule exists, the incidents behind it, and the project's earlier playbook text. CLAUDE.md
holds the rules; this file holds what explains them. Until 2026-11-19 the project kept its answers
to the playbook's questions P1-P17 in a fork of the generic playbook
(`docs/playbook/PROJECT-KICAD-MCP-PLAYBOOK.md`, 467 lines, with a copy of the generic file beside
it). Issue 155 moved the generic file to the `docs/playbook` submodule, the answers into CLAUDE.md,
the long reasons and figures here, and the agent rules into `docs/dispatch/`. Issue 698 cut CLAUDE.md to one
line per answer; "CLAUDE.md P<n>" below means that line and the file it names.
Two decisions of the old text changed with it: worktrees were made by hand from local `main` and
`isolation: "worktree"` was banned because it bases on `origin/main` (checked 2026-10-19); now the
plugin's builder makes its worktree from a fresh `origin/main` and a builder pushes its own ticket branch because the plugin's hand-back gate demands an
upstream (CLAUDE.md P5, P12). Where a test pins
the wording of a figure, the text below is the pinned copy: the gate's printed line still says
"fork playbook P11", and that means the P11 section of this file.

## Precedence of the fork's header (superseded, now in `docs/dispatch/dispatching.md`, "Overrides of the playbook")

The old fork header said: P6 and P11 override A1, the resources table's background-jobs row and the
sub-agent template for the batch gate, which runs in the background (build ticket 66), and for
targeted test runs, which go in small separate background runs (coordinator decision of 2026-11-05,
pending owner confirmation in issue 148: the foreground limit is 10 minutes and a run killed by it
prints no summary line). It overrode A2 and every generic rule that has the reviewer work in a
`git archive` export, because an export has no `.git` and fails `test_docs_layout` and
`test_skills_tracked` falsely.

## Test runs and dispatch before 2026-12-22 (superseded by CLAUDE.md P5 and P6, issue 542)

Targeted runs went in separate background runs of under about 20 minutes (issue 148), with up to 2 beside
a batch gate and about 5 builders. Before a merge ran the link test, every test file naming a changed path
and every one replacing a changed function. Builders ran on `sonnet`.
Why it changed: a sub-agent's prompt cache lasts 5 minutes, and in one measured session 20 longer pauses,
mostly waiting on background test runs, caused about 71 % of all builder cache writes.

## Dispatch and merge before 2026-12-23 (superseded by CLAUDE.md P5, P10 and P12 and `docs/WORKFLOW.md`, issue 582)

Until 2026-12-23 a coordinator session made every squash merge into its local `main`, pushed `main` and checked before each
dispatch that `main` and `origin/main` were one sha. Since 2026-12-22 each build ticket had its own cloud session, with no
cap on their number ("ok do it, one session per ticket. We have tokens to burn.", "Spawn them so you can interact with
them", "We can start as many builders as we want now cause the hardware is not the limit"); it reported through
`send_message` or as `REPORT <n>:` in its transcript and handed back the CLEAN sha. Builders and reviewers ran on Opus
("I want opus 5.6 builders", "Also opus reviewers"), every other sub-agent on `sonnet`. New work stopped at 95 % of the
usage window. Why it changed: the managing session does no work of its own any more, a cloud session cannot send it a
message, and at most 6 sessions work at a time (issue 580).

## The test order by hand, 2026-12-24 to 2026-12-25 (superseded by CLAUDE.md P6, issue 676)

> Order, until the time is used up: (1) the ticket's own tests (the test files it adds or changes, plus those that cover its acceptance items); (2) the quick guard checks; (3) for a ticket that adds or changes a tool or its description, the cases of the changed tools in the files that go over every registered tool; (4) the files nearest to the change, best first.

Landings that left `main` red under it, because a test elsewhere read the changed code: #610, #612, #613, #650 and #651. The trial of building tickets on Sonnet (2026-12-24) ended as the narrower rule in P5; its figures are on issue 580.

## Test lists, models and sessions before 2026-12-24 (superseded by CLAUDE.md P5, P6 and P10 and `docs/WORKFLOW.md`, issue 646)

The builder, the reviewer and the landing each ran the whole targeted list, a tool ticket the whole of the files over every
registered tool, and a landing two files more; there was no time budget. In issue 617 a test command was running or waiting for the
lock in 47 of 47 minutes measured, in issue 615 in 65 of 67. At most 6 sessions worked at a time, every builder on Opus; at 90 % of
the 5-hour window running work finished.

## Sessions and models before issue 733 (superseded by `docs/dispatch/dispatching.md`, 2026-12-25)

At most 8 ticket sessions and 8 shard sessions; every worker on the newest Opus, effort medium, except that a ticket which neither wrote a KiCad file nor made a statement about a board was built on Sonnet 5.6 unless `critical`; the reviewer was always the newest Opus.

## Limit on delta reviews (superseded on 2026-12-23 by `docs/dispatch/review-rules.md`, "The delta loop has no limit")

Until 2026-12-23 a stop rule ended a review loop after the fifth delta review of one module (since 2026-12-08; before that
after the third): no reviewer was dispatched again without the owner, who could grant one more fix round or move the open
findings into a ticket. The owner removed it when ticket 505 reached it: "Grant one more fix round and one more delta
review. Don't ask me that again, always grant it. Remove the rule for a limit". Incidents 2 and 6 below name the old rule.
What stays: no merge without a CLEAN verdict.

## Fork rules P10 and P11 (batch gate figures, kept verbatim; tests pin them)

> **Project rule P10: Resource thresholds.** Dispatch freely under 95% of the window; stop at 95%
> weekly. A job past about 3x its expected duration is stopped and escalated (see incident 2).
> `kicad-cli` and router jobs run under `timeout`.

> **Project rule P11: Full-suite command, known reds.** The test gate is the batch script
> (general A9, build ticket 45): `python <checkout or worktree>/scripts/batch_gate.py` (default `--workers 4` since issue 159), run by the
> builder at the end of its ticket and by the coordinator before a merge, each on a committed,
> clean tree with no agent editing it (otherwise the number is not a
> verdict). There is no hosted CI: this local run is the test gate, permanently (owner,
> 2026-10-19). When the full suite is required at all is set by the owner rule of 2026-10-29 in CLAUDE.md and docs/TESTING.md ("Test suite"): not after a change that only moves files or edits docs or comments. It runs `<shared .venv>/python.exe -m pytest -m "not network" -rfEs -p
> no:cacheprovider` (no `-q`) from the tree's root with `PYTHONPATH=<tree>/src` and
> `KICAD_DEMOS_REQUIRED=1` and `KICAD_ROUTING_TOOLS_REQUIRED=1` under a 19200 s timeout at `--workers 4` (about 3x the quiet-machine run of 6399 s, P10; issue 159; the serial 7650 s timeout no longer fits the suite, so a serial full gate is not supported), checks `boardproof.__file__`, the
> `rootdir:` line and `configfile: pyproject.toml` (P6), prints the collected count and every new
> failure by id, re-runs each new failure once alone (a pass is a flaky candidate and still RED),
> runs the lint gate (P6), and ends with `BATCH GATE <sha7>: GREEN` or `RED (<reasons>)`; logs go
> to the system temp directory's `boardproof-batch-gate/`. It takes about 107 minutes at `--workers 4` (serial history: 460-870 s of
> pytest on 2026-10-20 with one gate at a time, up to 2545 s on 2026-10-21 with several gates in parallel and only other gates known to be running; the 5331 s run c1c8f1b of that day is excluded from the timeout's basis: a reviewer's targeted tests ran at the same time and the machine was in standby for 3770 s of it; it exited 0 and ended GREEN under the 4200 s timeout then in force, because Popen.wait(timeout) does not count standby time on Windows; the gate now enforces the timeout on the wall clock; the
> gate prints its expected duration and worst case, about 361 min, at its start), so it runs in the
> background (`docs/dispatch/builder.md`, Tests). For the batch gate, the suite's timeout is about 3x
> the slowest measured run with only other gates known to be running and every other step has a fixed bound, so the worst case the gate
> prints at its start is its stop point. It is RED when
> `KICAD_ROUTING_TOOLS_PATH` is unset or not a directory, when nothing passed, when the deselected
> count differs from the number of `network`-marked tests, when the tests that ran do not account
> for every selected test, and on any skip that **`scripts/known-skips.toml`** does not allow (test
> file, reason prefix, maximum count, why; this machine's 12 skips on 2026-10-20); a module-level
> skip is always RED. It is also RED when `[tool.pytest.ini_options]` differs from
> `EXPECTED_PYTEST_CONFIG` in the script, or when a tracked `tests/test_*.py` file is missing from
> a full `--collect-only` run. Adding a skip entry, raising a maximum or changing the pytest
> configuration needs a ticket and a review, like a known red.
> **Parallel option (build ticket 154).** `batch_gate.py --workers N` (N from 1 to 4, default 4 since issue 159;
> `--workers 1` is the serial gate, which no longer fits the suite) runs the suite with `-n N --dist worksteal` (pytest-xdist) on the command line, never in
> `addopts`. It reads xdist's `N workers [M items]` line in place of the `collected` line and checks M
> against the full collection less the network-marked tests (xdist prints no deselected count); every RED
> condition above holds. Its own basis and timeout are `SUITE_MEASURED_PARALLEL_S` (6399 s, `3712fed`
> at `--workers 4` on a quiet machine, 12183 items, issue 159) and `SUITE_TIMEOUT_PARALLEL_S` (19200 s, at
> least 3x the basis less 60 s); the gate prints the mode's expected duration and worst case and names the mode. Run no other 4-worker run at the same time (4-7 GB of RAM).
> **Known reds are only the entries of `scripts/known-red.txt`**, each naming its owning ticket (an
> entry without one turns the gate RED). Adding an entry needs its own ticket and an adversarial
> review; any failure not on the list blocks the merge or commit. Entries match by test id only: a
> known-red test that starts failing for a different reason still counts as known, so read its
> failure text in the log. Last result 2026-10-19 on `main`
> after build tickets 29, 31 and 33 (coordinator's run): see the ticket 33 merge commit. The file
> started with one entry, owned by build ticket 46:
> `test_routing_toolset.py::TestRealRetryLoopOnGoldenPathBoard::test_propose_route_with_retry_on_golden_path_board`
> (our `kicad_tools` DSN exported U1's custom pads as their 0.143 mm anchor, so Freerouting's track
> overlapped the real copper by about 0.024 mm; build ticket 33). Build ticket 33 fixed the other four;
> build ticket 46 (KiCad's own DSN export) made it pass and removed the entry, so the list is empty.

## Fork rule P8: hooks and threat model (verbatim)

> **Project rule P8: Enforcement table.** Tooling: the gate (`verify_board`) is the only source of a
> "routed/done" claim; every board-state output carries `gate` and a sweep test fails on any other
> "routed"/"done"; no test seam (`drc`, `router`, `fill`, `connectivity_check`, `footprint_dirs`,
> `netlist_exporter`, `_clock`, `**kwargs`) is reachable from the MCP surface (AST source-scan
> guard); an unofficial run (dirty tree, injected seam, unpinned rung, edited plan) can never fill
> the official slot. Instruction only: no hand-edits of `.kicad_*`, the kicad_tools geometry
> cross-check rule (moving into code: ratchets, build ticket 29; raw-token geometry readers, build
> ticket 43). Tooling decided 2026-10-19, not built yet: every writing tool's
> self-check (build tickets 22, 30-32), the drift guard (40), the KiCad lock-file guard (41).
> **`main` integrity: instruction only + hook** (section 8 item 0): no paid GitHub (owner,
> 2026-10-19), so there is no hosted CI and no server-side branch protection. Two local hooks
> (build ticket 45), and normal pushes stay allowed (P1):
> - **pre-push guard (every push; authoritative for pushes, coordinator decision 2026-10-20):**
>   `scripts/git-hooks/pre-push`, installed into the common git dir (`cp scripts/git-hooks/pre-push
>   "$(git rev-parse --git-common-dir)/hooks/"`), sees the real ref updates and refuses every
>   non-fast-forward update of any ref and deleting `main`, whatever started the push. Git does not
>   show a mirror push's deletions to the hook (measured, git 2.55), so it also refuses pushes to a
>   remote with `remote.<name>.mirror` and pushes from a repository without a local `main`.
>   Installing or refreshing it is a merge step (P12); the batch gate prints whether it is
>   installed and current.
> - **`git-guardrails` (agent sessions):** a Claude Code PreToolUse hook,
>   `scripts/git_guardrails.py`, registered in `.claude/settings.json` for every tool that runs a
>   shell command (`Bash|PowerShell|Monitor`). A command parser is never a complete shell parser:
>   for pushes it is best effort (it blocks the force and delete forms it can see and allows
>   arguments it cannot resolve, so `git push origin "$BRANCH"` works). For local deletion of
>   `main` (`git branch -d/-D/-m/-M`, `git update-ref -d` or `--stdin` on `main` or `HEAD`,
>   removing or writing `.git`, its refs or `refs/heads/main`; `main` compared case-insensitively)
>   it is the only guard, and there anything it cannot resolve is refused. It refuses switching
>   the pre-push guard off in plain sight (`push --no-verify`, `core.hooksPath` in any form,
>   touching `hooks/pre-push` or `.git/hooks`), and deleting or force-updating through `gh`.
>   Unreadable hook input is blocked. Its module docstring lists what it cannot see. It is not the
>   plugin's `git-guardrails-claude-code`, which blocks every push.
>
> **Threat model (coordinator decision, 2026-10-20, build ticket 45 fix round 3).** The guards
> defend against accidental or careless destructive commands by an agent, including a frustrated
> agent that tries to make a hook "shut up" in plain sight. They do not defend against deliberate
> obfuscation: an agent that hides a force flag inside `$(printf ...)` or deletes a ref from a
> Python one-liner breaks the hard rules on purpose, and no command parser can stop that. So every
> literal, plausible form is blocked, unknown local delete targets are refused, and obfuscated
> option injection through unresolved push words is not chased (the pre-push guard still refuses
> the resulting non-fast-forward update or deletion of `main`, unless it was switched off by such
> an obfuscated command).
>
> Merges are local squash merges by the coordinator after a CLEAN review and a green local
> suite (P12). A rule broken once becomes a test or a hook.

## Fork rules P1, P3, P5, P6 and P15 (long text before the move, verbatim)

The lists of decisions "settled 2026-10-19" and "waiting for the owner" below are history only. The one open question (whether the 6 silkscreen overlaps of rung 2 may be addressed by a placement/silkscreen step) is issue #7, labelled `needs-owner`.

> **Project rule P1: Human-only steps and owner approvals.** Logins and credentials; opening a
> pull request on another project or commenting on another person's thread (issues may be filed
> without a per-issue review: owner, 2026-10-19; build ticket 48)
> board; providing a Freerouting jar (GPLv3, never downloaded automatically); spending (the owner
> will not pay for GitHub, 2026-10-19). Licence attribution of the `pic_programmer` copies is
> recorded in `THIRD_PARTY.md` (CC BY-SA 4.0); demos read
> from the install at test time are never vendored. **Committing and pushing are pre-authorised**
> (owner, 2026-10-19, ticket 13 amendment Q8): commit after every closed ticket and push right
> away, without asking, with the full suite run first (P11). Every commit on `main` and every
> research branch is pushed. Local squash merges of build-ticket branches after a CLEAN review and a
> green local suite are pre-authorised too (P12).

> **Project rule P3: Issue tracker, CLI, labels.** GitHub issues of this repository, written so that
> they may become public (no real name, no machine path, no candid remark about a person or another
> project). The convention is `docs/WORKFLOW.md`: a map is one issue labelled `map` with a task
> list; a ticket is an issue labelled by type (`build`, `research`, `decision`, `task`) plus
> `critical` (needs an adversarial review), `parked`, `needs-owner`; `Blocked by #n` lines; status
> is open or closed; the Answer and every review verdict (reviewed sha, verdict, BLOCKS and
> FOLLOW-UP lists, delta rounds, gate verdict) are comments. Agents read a ticket with
> `python scripts/issues.py show <n>` and record with `python scripts/issues.py comment <n>
> --body-file <file>`; the script refuses a text that hits `scripts/check_publishable.py`. The
> review loop, what a finding blocks and the stop rule stay as they are. Old ticket ids (build
> ticket N, P1-xx..P5-xx, M-0x) appear in code comments and docs as plain references; an issue
> migrated from the old planning folders says "formerly build ticket N" in its first line; the
> The old backlog ids resolve through the maintainers' archive (commit `3380b34`).

> **Project rule P5: Parallelism, builder model, turn cap.** Up to about 5 builders on disjoint
> `Files:` lists; sub-agents are the `builder`, `reviewer` and `researcher` definitions in
> `.claude/agents/` (A1/A2/A11 adapted to this project's contracts, build ticket 45), resumed with
> `SendMessage` for fixes; `general-purpose` only for ops work. The definitions set no `model`, so
> every agent inherits the coordinator's model and the reviewer is at least as strong as the
> builder (same family: shared blind spots are the risk; the mutation tests are the check that does
> not depend on judgement). Build tickets: one
> local branch per ticket in its own hand-made worktree (section 4; section 8 items 1 and 8), but
> branched from the current **local** `main`, not `origin/main`: `git worktree add --lock --reason
> "<agent> #<n>" -b ticket-<n> <scratch>/work/wt-<n> main`. Never `isolation: "worktree"`: it bases
> on `origin/main` (checked 2026-10-19), not on the local `main` that the coordinator merges into
> (`paradigm-review-2` ticket 13, amendment Q7).
> Planning and research tickets (maps, research notes, decisions; no code) live only in issues and
> their comments; a research findings file that belongs in the repository is committed to `main`
> by the coordinator. **Worktrees need no special handling for planning records any more**: there
> is no `.scratch/` to link or copy, because the planning lives in the issues. Tickets that share
> files run in sequence, even when neither blocks the other. Every sub-agent runs its own tests before it reports.

> **Project rule P6: Test, lint, environment.** `.venv/Scripts/python.exe -m pytest <paths>`, in the background
> with its own log, then read the summary line at the end of the log (`tail -15`), never `pytest.exe` (collection fails on `from tests. ...` imports; build ticket 33);
> full suite adds `-m "not network"`, and the gate run sets `KICAD_DEMOS_REQUIRED=1` and `KICAD_ROUTING_TOOLS_REQUIRED=1` (P11).
> Targeted test runs in small separate background runs (each aimed at under about 20 minutes, own log, own summary line, wait for the notification); the batch gate (P11) runs in the background
> (`.claude/agents/builder.md`, Tests). **In a worktree, test the worktree's own code** (and drop `-q`, which hides
> the `rootdir:` line): run from the worktree
> root with the shared interpreter by absolute path, `<main checkout>/.venv/Scripts/python.exe`,
> and `PYTHONPATH=<worktree>/src`. The result counts
> only if `boardproof.__file__` lies inside the worktree **and** pytest's `rootdir:` line names the
> worktree; otherwise the shared `.venv`'s editable install tested the main checkout.
> `scripts/batch_gate.py` (P11) does both checks itself. **Lint:** `ruff`, pinned exactly in the
> dev extra (`ruff==0.17.1`), run by `scripts/lint_gate.py` with `--config pyproject.toml` (a
> nested `ruff.toml` cannot change the rules) and `--ignore-noqa` (a noqa comment cannot hide a
> finding), against the shrink-only baseline `scripts/ruff-baseline.json` (153 findings frozen on
> 2026-10-20 on the tree merged with `main`, counted per file and rule code). `[tool.ruff]` must
> equal `EXPECTED_RUFF_CONFIG` in `scripts/lint_gate.py`, so adding ignores, excludes or
> per-file-ignores needs a reviewed change there. A new finding is fixed, never baselined; a fixed
> one is removed with `--shrink`. The shared `.venv` needs the pinned ruff (`.venv/Scripts/python.exe -m pip
> install ruff==0.17.1`); without it the lint gate, and so the batch gate, is RED. Scratch is the
> session scratchpad. Bash tool: no long heredocs with apostrophes; write files with the Write tool.

> **Project rule P15: Owner zone, channel, decision list.** The owner writes German; docs and code
> are English. One question at a time, in German, with a recommendation. "Autonomous" means two
> debating agents, then the main session decides and records it in the ticket. Committing is
> pre-authorised (P1). Settled 2026-10-19: the git identity, committing the tree, the Freerouting jar
> on this machine (2.5.0, sha matches the release), and no paid GitHub (no hosted CI, everything
> local; P8, P11, P12). Decisions waiting for the owner: whether the 6 silkscreen overlaps of rung 2 may
> be addressed by a placement/silkscreen step. Decided by the coordinator at the owner's request
> (2026-10-19, `paradigm-review-2` ticket 15): rung 1 keeps its board and is pinned (build ticket
> 51); `pic_programmer` is attributed; its pad count is documented in docs/TESTING.md; the gate's
> netlist-count guard is build ticket 50. Upstream issues are authorised without per-issue review
> (P1).

## Reasons of hard rules 1 and 2 before issue 903 (verbatim; the rules stand in `CLAUDE.md`)

> 1. **Never hand-edit KiCad files.** `.kicad_sch`, `.kicad_pcb`, `.kicad_sym`, `.kicad_mod`, `.kicad_pro` and `.kicad_dru` are never patched with Read/Write/Edit/sed, not even for a "small fix". KiCad reads tokens, not layout, but a text edit easily breaks what it does depend on: a raw line break inside a string silently drops a whole sub-sheet, a reordered token makes pads lose their nets with no error, an unquoted number or an unknown token fails the load, and pad angles are stored board-absolute. Make every mutation through this project's MCP tools, or, where none exists, through the write layer (scripts: inside `write_layer.guarded`) on `kicad_tools`' low-level S-expression API. Never mutate through the high-level models' setters or `save`. Do not write raw text.
>
> 2. **Never trust `kicad_tools` position or geometry convenience properties without cross-checking.** `Pad.position`, `Footprint.position` and `Zone.polygon` have all returned board-absolute coordinates that were wrong by the board/page origin. `pad.size = (...)` is silently not saved. Each of these has already led to a confident false claim, including "mounting holes 30-90 mm off the board" when they were not. Before you state, act on or report any position or geometry fact, read the raw `(at ...)`, `(size ...)` or `(polygon ...)` S-expression, or cross-check against it. Never base a mutation on a convenience property alone.

## Evidence (incidents, 2026-10-11)

1. **Confident wrong claims from convenience properties** (history above, in the old text of hard rule 2); again
   during rung 1: `PCB.add_footprint` silently adds the old Edge.Cuts corner to positions; the pour
   step first read `Zone.polygon` page-relative.
2. **The pour step ran about 100 minutes and four review rounds** (expected: well under an hour):
   each round found a real false accept (list-based isolation, description-based subtraction, a
   through anchor bridging layers). Cause: `kicad-cli` lists nothing for a lone pad plus a zone.
   Escalated by the stop rule of that time (removed on 2026-12-23, see above).
3. **Reviews found fail-open holes in every module** (11 of 11 critical modules were not clean at
   first review; typical: missing information treated as "fine"). The checklist that works:
   unknown, absent, unparsed or unreachable means incomplete, never pass; read every fake.
4. **Test and tooling facts that bit more than once:** `kicad_tools` serialises floats at 6
   significant digits; `kicad-cli` descriptions are localised (German here) so parse structure,
   not words; `PCB.save` re-serialises whole files; scratch directories are shared between agents
   (one reviewer's `rm -rf` of `copy` hit another's files; each agent now uses its own prefix).
5. **A builder reported "not RUN" instead of faking a measurement** (ticket 10): the right outcome
   when tools were missing; it produced the gap list that became tickets 17-20.
6. **Three tickets reached the stop rule in one night** (2026-10-21; build tickets 36, 67 and 74).
   Nearly every delta review opened a new class of edge case rather than finding an earlier finding
   still open:
   - 36: pattern syntax, then ASCII escapes and anchoring;
   - 67: aliases, then star imports and dynamic access;
   - 74: variable paths, then wrappers in the helper, then aliases, then a re-export through an
     exempt file.

   The final blockers were real: a false refusal reason, ordinary lazy imports, and a wrapper that
   escapes an exemption. The rounds before them, though, mixed blockers with FOLLOW-UP work. That
   led to the rule "What a finding blocks" (`docs/dispatch/review-rules.md`).


## Open bootstrap items (section 12)

Built by build ticket 45 (`paradigm-review-2` ticket 13): the `.claude/agents/` definitions
(P5), the git guardrail and the pre-push guard (P8), `ruff` with a shrink-only baseline (P6), and
the batch gate with its known-red file (P11). There is no hosted CI (owner, 2026-10-19). Still
open: installing the pinned `ruff` into the shared `.venv` and the pre-push guard into the common
git dir (coordinator, once, after the merge); the `grilling` opt-out line. No `land.sh`: merges
are local (P12). The shared helper for the checkpoint boilerplate copied across
`input_prep.py`, `schematic_import.py`, `board_rules.py`, `board_outline.py` and `silk_minimums.py`
is build ticket 22, unblocked since 2026-10-19; it carries the self-check and the drift-guard token.

## Six tools removed (issue 800, 2026-12-29)

Removed: `export_spice_netlist` and `run_spice_simulation` (with the toolset `simulation` and the skill `kicad-simulation`), `panelize_board`, `get_unrouted_nets`, `propose_component_match` and `confirm_component_match`.

Why: audit step 4 (issue 786), from the inventory of issue 785. They were never seen called in the usage data, were outside the direction (a daily helper with the weight on checking) or were covered by something else: `pcb_run_drc` and `verify_board` give KiCad's own unconnected list, KiKit panelizes on its own, and the confirmed component match was kept in memory only. `select_component` still gives the candidates of an ambiguous match, now without a token. The ngspice and KiKit code, tests and skip entries went with them.

The last commit that has all of it (GREEN in full run 14): `73c3de383e8a7acda4b0a5a5a82b2e53231e76db`.

## Sixteen editing tools removed (issue 802, 2026-12-29)

Removed: `align_footprints`, `distribute_footprints`, `pack_footprints_densely`, `place_footprints_at_edge`, `snap_footprints_to_grid`, `propose_create_group` / `confirm_create_group`, `propose_group_lock` / `confirm_group_lock`, `propose_move_group` / `confirm_move_group`, `propose_remove_graphic_items` / `confirm_remove_graphic_items` (toolset `placement`), `align_items`, `distribute_items` and `snap_to_grid` (toolset `schematic`), with the code only they reached.

Why: audit step 4 (issue 786). After the second round of the comparison (issue 795) the runs with the editing tools were not better than the runs with the checks only, so the editing tools go in steps, the least used first. These were older than three weeks, had no call in the usage data (`docs/research-785-tools.csv`) and no other project of the owner named them. `place_footprints` and `move_symbols` take coordinates that the caller works out.

The last commit that has all of it (GREEN in full run 15): `9fc536c2faa9a91be5bf94e005988dcb4c4795fb`.
