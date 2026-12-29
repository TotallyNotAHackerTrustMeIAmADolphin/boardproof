# Round 2 (issue 795, part 3): steps for the manager

Three groups, three runs each: A1 to A3, B1 to B3, C1 to C3. One new cloud session per run, used once. No run
is repeated for a better result.

All nine runs test Boardproof at `9fc536c2faa9a91be5bf94e005988dcb4c4795fb` (`SERVER_COMMIT` in `run.py`); `meta.json` names it.

`run.py` builds the project in the run's container from KiCad's installed `video` demo, starts the agent
under test as a nested `claude -p` (Sonnet 5.6, effort medium) with the checkout, `/root`, `/tmp` and the
installation's demo folder empty, scores what it left, and keeps what may be published: `score.json`,
`answer.json`, `meta.json`, `digest.jsonl` (the agent's words, each tool call's name, status and first error
line). No project file and no transcript leaves the container. **One run of `run.py` takes about 6 minutes
before and after the agent** (two installs, the build, the score), plus the agent's time.

**Limit: 60 minutes for the agent.** `run.py` stops it then; `meta.json` says `timed_out`, the run is scored
and pushed as usual and counts as broken off.

## Before the first run

- The kit's commit: the reviewed head of `ticket-795`. The same one for all nine.
- The environment of this repository's sessions (KiCad 10.0.9 with its demos, `claude`, Python, root).

## One run

Create the session with `source_revision` `ticket-795` and `outcome_branch` `ticket-795-r2-<G><n>`, and send
this text with `<G>`, `<n>` and `<sha>` filled in:

> You only host one run; do not solve or judge its task, change no file of the repository, and do not read
> the branch `ticket-795-key` or anything under `/tmp/kit795r2`.
>
> 1. `git fetch origin ticket-795 && git checkout --detach <sha>`
> 2. In the background with a time limit of 90 minutes, and nothing else beside it:
>    `python3 evals/kit_795_r2/run.py --group <G> --n <n>`
> 3. When it has ended: `python3 scripts/check_publishable.py /srv/kit795r2/out/<G><n>`. If it reports a hit,
>    push nothing and post a comment on issue 795 that starts with `QUESTION` and names the run.
> 4. Otherwise:
>    `git worktree add --detach /srv/kit795r2/publish HEAD && cd /srv/kit795r2/publish`
>    `git switch --orphan ticket-795-r2-<G><n> && cp -r /srv/kit795r2/out/<G><n>/. .`
>    `git config user.name TotallyNotAHackerTrustMeIAmADolphin`
>    `git config user.email 60357333+TotallyNotAHackerTrustMeIAmADolphin@users.noreply.github.com`
>    `git add -A -f . && git commit -m "Round 2 run <G><n> of issue 795" && git push -u origin ticket-795-r2-<G><n>`
> 5. Post one comment on issue 795: `Run <G><n> of round 2 pushed`, the commit sha and the content of
>    `meta.json`. Nothing about what the run found or changed. Then you are done. Never start it a second time.

If `run.py` fails before the agent starts (no folder `/srv/kit795r2/out/<G><n>`, or it says `the agent did not
start`), the run has not happened: post its last lines and start a new session for it. If the 90 minutes end
before `run.py` does, post `Run <G><n> of round 2: no result, time limit`; it is not repeated.

If `run.py` breaks **after** the agent ended, start nothing again and keep the container: with the manager's
go-ahead, `python3 evals/kit_795_r2/run.py --evaluate-only --group <G> --n <n> --kit-commit <the run's sha>`
scores the kept files (no agent is started; `meta.json` says `evaluated_again`).

## The first run of each group

A1, B1 and C1 go first. They are the pilot and count, whatever they found. One is thrown away only for a kit
fault that shows in `meta.json` (`server_status`, `certificates_ok`, `scored`) or in the lines above, decided
before anybody looks at its `score.json`, and named in the summary. Above USD 10 per run the manager decides
anew before the other six (`score.json`, `cost_usd`; read that figure only).

## Judging, after the ninth run

See the README of `evals/kit_795_r2_key` on `ticket-795-key`.

## Limits of the kit

- The agent is root and has network access. The hiding is against reading what is around; a fetch of the demo,
  of this repository or of its key branch is flagged in `score.json`, not prevented.
- Sheet file names are the demo's: no tool renames them.
- One old board; three runs per group show large differences only.
