# Dispatching: sessions, agents, models, risk classes

For whoever starts a session or an agent: the manager, and a ticket session when it starts its
reviewer. The answers P5, P7, P10, P16 and P17 of `CLAUDE.md` in full, and where the project departs from the
playbook. The life of a session, its comments and the landing: `docs/WORKFLOW.md`, "Sessions" and "Landing".

## Sessions, agents and models (P5)

- Every build ticket runs in its own cloud session, from the first edit to the landing, and at most 16 cloud sessions work at a time, while the 5-hour window is below 90% (owner, 2026-12-25); the sessions that only run one shard of a full run, at most 16, do not count (owner, 2026-12-25).
- Work a map's frontier in parallel: dispatch each unblocked, unclaimed ticket as its own session. Brief it with the acceptance criteria, the contracts it must follow (`ToolsetBuilder`, `SourcingProvider`, the checkpoint helper with its self-check and drift guard) and its file ownership.
- The manager only manages: it starts and instructs the sessions, checks their verdicts and gives the go; it writes no code, runs no tests, reviews nothing, merges nothing and pushes nothing (owner, 2026-12-22: "You're now just the coordinator alright"; extended to merges and pushes on 2026-12-23, issue 580).
- The session builds the ticket itself and starts no sub-agent except its independent reviewer (with `docs/dispatch/briefs/reviewer.md`), after the build and for each delta review. Before it dispatches the reviewer it fills the brief's required scratch directory (`docs/dispatch/briefs/reviewer.md`, "Scratch directory").
- Builders that share one container: at most 4 at once, on disjoint `Files:` lists. Each works in a worktree the plugin makes from a fresh `origin/main` (its `WorktreeCreate` hook, under `$PLAYBOOK_SCRATCH/work/`). Planning and research tickets need no worktree: they live in issues and their comments.
- Agents are `playbook:builder`, `playbook:reviewer` and `playbook:researcher`, resumed with `SendMessage` for fixes; `general-purpose` only for ops work, or when the plugin is missing ("Without the plugins"). The project's rules that add to them are `builder.md`, `reviewer.md` and `researcher.md` in this folder; a ticket session reads `builder.md` itself, whoever dispatches an agent (a ticket session for its reviewer) pastes `docs/dispatch/briefs/builder.md` or `reviewer.md` into the dispatch, and each agent reads its file first.
- Models: every worker (session, builder, reviewer, researcher) runs on Sonnet 5.6, effort medium (owner, 2026-12-25: "sonnet 5.6 medium always"), so the reviewer is at least as strong as the builder. Every dispatch names `sonnet`; whoever dispatches verifies the model of the first plugin dispatch.
- "Autonomous" (P15) means two debating agents, then the main session decides and records it in the ticket.
- Metrics: review rounds and the CLEAN verdict per ticket only; no token or wall-clock tracking.

## Limits (P10)

Dispatch freely under 90% of the 5-hour window and of the week; from 90% of either on nothing new starts and running work finishes, but at 90% of the 5-hour window sessions hand over and stop: `docs/WORKFLOW.md`, "Sessions" (`python docs/playbook/plugin/scripts/usage.py`, or the global CLAUDE.md).

## Skills (P16, P17)

- P16: mattpocock-skills at the installed version. Extra skills: `kicad-verification`, `kicad-pcb`, `kicad-schematic`, `kicad-sourcing`, `kicad-manufacture`, `kicad-route-finishing` (project skills over the MCP toolsets) and `mcp-builder` for tool schemas.
- P17 (a human-only skill needed while the owner is away): by hand from the templates, flagged as hand-written, never blocking.

## Without the plugins

A session has a plugin when it lists its agent types or skills. An Anthropic-hosted cloud session may lack both: it does not add the marketplaces of `extraKnownMarketplaces`, and its environment's setup may have left them out (`scripts/cloud_setup.sh` only warns when an install fails; issues 707, 709). Then:
- `playbook:builder`, `playbook:reviewer`, `playbook:researcher`: dispatch `general-purpose` with model sonnet and effort medium, and have it read `docs/playbook/plugin/agents/<role>.md` (the text below its frontmatter), then `docs/dispatch/<role>.md`. `<scratch>` there is an absolute directory outside the repository that the dispatch names; its stop without `PLAYBOOK_SCRATCH` does not apply. Empty directory: `git submodule update --init docs/playbook`.
- `mattpocock-skills:tdd`, `mattpocock-skills:code-review`, `mattpocock-skills:research`: go on without them; `builder.md`, `reviewer.md` and `researcher.md` hold the rules.
- The plugin's hooks do not run: a builder in a shared container makes its own worktree (`git worktree add -b ticket-<n> <dir> origin/main`) and, with everything committed and pushed, runs `bash scripts/builder_check.sh` before the hand-back.

## Risk classes (P7)

- **critical:** `verify_board.py`, `gate_state.py`, `kicad_cli.py`, `rung_runner.py`, `rung_backends.py`, `autonomy_run.py`, `autonomy_protocol.json`, `input_prep.py`, `schematic_import.py`, `board_rules.py`, `board_outline.py`, `silk_minimums.py`, `pour_step.py`, `routers/kicad_routing_tools.py`, the tool registrations in `server.py`, anything that mutates a `.kicad_*` file, and text an LLM reads at runtime (tool descriptions, `.claude/skills/**`, `CLAUDE.md`, `docs/CONTEXT.md`, `docs/dispatch/**`).
- **core:** other `src/boardproof/` code and tests. **config/ops:** `pyproject.toml`, `evals/`, fixtures. **docs:** the other `docs/**`, `README.md`.

## Overrides of the playbook

`CLAUDE.md` and the files it names win over the playbook and over the plugin's agent definitions. The differences:

- The `opus` of the plugin's reviewer definition and of the playbook is overridden: every worker runs on Sonnet 5.6 (P5).
- P11 overrides A1, the resources table's background-jobs row, the sub-agent template, the plugin builder's "foreground under `timeout`, never a background command" and the generic playbook's bullet "Tests in the foreground under `timeout`" with its nudge to rerun in the foreground for the batch gate, which runs in the background (build ticket 66). Targeted tests stay in the foreground (P6).
- A2 and every generic rule that has the reviewer work in a `git archive` export are overridden: a reviewer works in its own detached git worktree of the reviewed sha (`docs/dispatch/reviewer.md`), because an export has no `.git` and fails `test_docs_layout` and `test_skills_tracked` falsely.
- The plugin's reviewer stops without `PLAYBOOK_SCRATCH`; with the brief's filled scratch directory it does not (`docs/dispatch/briefs/reviewer.md`, "Scratch directory").
- No PRs: `gh pr create` and the "report: PR number" of the plugin's builder text are replaced by P12 (push your own `ticket-<n>`, hand back the head sha). The plugin's "quiet" test runs and "`git merge origin/main` to catch up" follow the project's rules (P6, `docs/dispatch/builder.md`, Git) where they differ. The plugin's "copy the owner quote into the PR body" means the issue comment or the hand-back report here.
- The plugin's `batch-ci.sh` is not used: `scripts/batch_gate.py` is the batch gate (P11). Switching is a separate ticket.
- The plugin's `git-guardrails-claude-code`, which blocks every push, is not used: `scripts/git_guardrails.py` is (P8).
