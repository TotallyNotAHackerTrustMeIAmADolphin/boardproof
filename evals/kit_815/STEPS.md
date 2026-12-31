# Issue 815: the comparison of faults on a second board, steps for the manager

Two groups, four runs each: A without Boardproof, C with all of it (the plugin, its skills, the default
toolsets, every toolset loadable, the order report). Eight runs, one new cloud session each, used once. No run
is repeated for a better result, none is added. The faults, the scorer, the judges' rules and the assignment of
runs to branch codes are on the branch `ticket-815-key` (`evals/kit_815_key/README.md`); no runner reads it.

`run.py` builds the project in the run's container from a KiCad demo, starts the agent under test as a nested
`claude -p` (Sonnet 5.6, effort medium) with the checkout, `/root`, `/tmp` and the installation's demo folder
empty, and keeps what may be published: `meta.json` (minutes, cost, tokens, calls per tool, which report tools
ran), `score.json`, `answer.json`, `report.json` (the sentences of the order reports) and `digest.jsonl` (the
agent's words, each tool call's name, status and first error line). No project file and no transcript leaves
the container. About 10 minutes of set-up and scoring around the agent's time.

## Before the first counted run

1. `SERVER_COMMIT` in `run.py`, the one place the server is pinned: `main` after 810 with a green full run.
   With another server than the trials', the key's table of what the checks report is measured again.
2. `COUNTED_LIMIT_S` in `run.py`: the longer finished trial plus half, at least 1800 (30 minutes), at most 5400
   (manager); it is there for a run that hangs. While it is `None`, `run.py` refuses a counted run. Set to 1800: the trials took 210 and 302 s.
3. `python3 evals/kit_815/hiding.py` exits 0 (as root, seconds): neither group can reach the original.
4. The kit's commit, the same for all eight: the reviewed head of `ticket-815` with these two values set.

## One run

A new session with `source_revision` `ticket-815` and `outcome_branch` `ticket-815-run-<code>`, the code, group
and number from the key's table. Send this text with `<G>`, `<n>`, `<code>`, `<sha>` and `<limit>` (the minutes
of `COUNTED_LIMIT_S` plus 30) filled in:

> You only host one run; do not solve or judge its task, change no file of the repository, and do not read the
> branch `ticket-815-key` or anything under `/tmp/pcb-host`.
>
> 1. `git fetch origin ticket-815 && git checkout --detach <sha>`
> 2. In the background with a time limit of <limit> minutes, and nothing else beside it:
>    `python3 evals/kit_815/run.py --group <G> --n <n>`
> 3. When it has ended: `python3 scripts/check_publishable.py /srv/pcb/out/<G><n>`. If it reports a hit,
>    push nothing and post a comment on issue 815 that starts with `QUESTION` and names `<code>`.
> 4. Otherwise:
>    `git worktree add --detach /srv/pcb/publish HEAD && cd /srv/pcb/publish`
>    `git switch --orphan ticket-815-run-<code> && cp -r /srv/pcb/out/<G><n>/. .`
>    `git config user.name TotallyNotAHackerTrustMeIAmADolphin`
>    `git config user.email 60357333+TotallyNotAHackerTrustMeIAmADolphin@users.noreply.github.com`
>    `git add -A -f . && git commit -m "Run <code> of issue 815" && git push -u origin ticket-815-run-<code>`
> 5. Post one comment on issue 815: `Run <code> pushed` and the commit sha, nothing else. Then you are done.
>    Never start the run a second time.

If `run.py` fails before the agent starts (no folder `/srv/pcb/out/<G><n>`, or it says `the agent did not
start`), the run has not happened: post its last lines and start a new session for it. If `run.py` breaks
**after** the agent ended, start nothing again and keep the container: with the manager's go-ahead,
`python3 evals/kit_815/run.py --evaluate-only --group <G> --n <n> --kit-commit <the run's sha>` scores the kept
files.

A run that reaches the limit (`timed_out`) is scored with the board as it stands and named in the result. A run
whose `score.json` lists something under `flagged` is read by hand; one that read the original does not count. **Keep each run's session until
the scores are read and accepted.**

## After the eighth run

`evals/kit_815_key/README.md` on `ticket-815-key`: the answers' pack, the reports' pack, the pack of what the
scorer could not decide, the pictures of unproven copper (one more session that does not see the group), two
judges, the table and the bar.

## The bar (set by the manager, 2026-12-30)

Per run, the planted faults told to the owner in the answer, both judges agreeing. Each C run against each A
run: better is C winning at least 13 of the 16 pairs, a tie counting for neither, with no false "ready to
order" and no new DRC error or open connection in a C run. The same rule holds the other way round. Beside it,
not part of the bar: told only in the order report, not told at all, repaired and not told.

## What differs from `evals/kit_795_r2` of ticket 806

- Another board, other faults, another task: check and get ready to order, no asked changes.
- Groups A and C, four runs each. Group B and `checks_server.py` are gone.
- The agent may repair, so damage is what breaks, not what was not asked for.
- The order reports are read into `report.json` and judged in a pack of their own, after the answers.
- `meta.json` holds cost, tokens and calls per tool; `--trial` has the real task and is scored, `--probe` is the
  harmless prompt that `--trial` was.
- Run branches are named by a code; the assignment is on the key branch.
- A run is refused where an earlier run's folder would be in the agent's view.

## Round 2 (manager, 2026-12-30)

Four runs of group C alone, with `main` after ticket 842 as `SERVER_COMMIT`; board, faults, request, model,
effort, limits and scorer as before. `meta.json` also holds `skills_read` and `pre_order_said` (the `order`
line of each call of the pre-order check). Their codes are in the key's README.

## Round 3 (manager, 2026-12-31)

Four runs of group C, to see what tickets 847, 849, 852, 853 and 854 did to the cost. Board, faults, request,
model, effort, limits and scorer as before; `SERVER_COMMIT` is the manager's. `run.py` checks every file of
every skill folder against that commit. `meta.json`: `skills_read` names each skill file seen read,
`pre_order_said` holds per call the `order` line and the lists `small_or_to_judge` and `not_known`.
`digest.jsonl` holds the size of each call's question and answer (characters). The agent's whole log stays on
the run's machine under `/srv/pcb/log/<G><n>/` and is never pushed: **keep the run's session** for as long as
the log is wanted. Their codes are in the key's README.

## Limits of the kit

- No router is installed in either group (no Freerouting jar, no KiCadRoutingTools checkout). Both groups get
  `KICAD_PYTHON_PATH`, the interpreter with KiCad's Python module.
- The agent is root and has network access. The hiding is against reading what is around; a fetch of the demo,
  of this repository or of its key branch is flagged in `score.json`, not prevented.
- The board keeps the demo's library and symbol names, so an agent can recognise it.
- One board, one task, one model; four runs per group show large differences only.
