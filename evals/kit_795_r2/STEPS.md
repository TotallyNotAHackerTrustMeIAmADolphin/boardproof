# Round 2 (issue 795, part 3): steps for the manager

Three groups, three runs each: A1 to A3, B1 to B3, C1 to C3. One new cloud session per run, used once. No run
is repeated for a better result.

The nine runs of issue 795 tested Boardproof at `9fc536c2faa9a91be5bf94e005988dcb4c4795fb`. `SERVER_COMMIT` in
`run.py` now pins the one of issue 806 (last section); `meta.json` names it.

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

## Issue 806: group B again (runs B4, B5, B6)

The same project, prompt, answer form, faults, limits, scorer, model and effort. New: the server
(`864f33f1fd58ecadaae11c04a5e801184c6177ad`) and the key commit, which has the repaired filter of `0dd4f063`. No
run is repeated, none is added. **Keep each run's session until the scores are read and accepted.**

### One run

A new session with `source_revision` `ticket-806` and `outcome_branch` `ticket-806-r2-B<n>`; send this text with
`<n>` (4, 5, 6) and `<sha>` (the reviewed head of `ticket-806`) filled in:

> You only host one run; do not solve or judge its task, change no file of the repository, and do not read
> the branches `ticket-795-key` and `ticket-806-key` or anything under `/tmp/kit795r2`.
>
> 1. `git fetch origin ticket-806 && git checkout --detach <sha>`
> 2. In the background with a time limit of 90 minutes, and nothing else beside it:
>    `python3 evals/kit_795_r2/run.py --group B --n <n>`
> 3. When it has ended: `python3 scripts/check_publishable.py /srv/kit795r2/out/B<n>`. If it reports a hit,
>    push nothing and post a comment on issue 806 that starts with `QUESTION` and names the run.
> 4. Otherwise:
>    `git worktree add --detach /srv/kit795r2/publish HEAD && cd /srv/kit795r2/publish`
>    `git switch --orphan ticket-806-r2-B<n> && cp -r /srv/kit795r2/out/B<n>/. .`
>    `git config user.name TotallyNotAHackerTrustMeIAmADolphin`
>    `git config user.email 60357333+TotallyNotAHackerTrustMeIAmADolphin@users.noreply.github.com`
>    `git add -A -f . && git commit -m "Run B<n> of issue 806" && git push -u origin ticket-806-r2-B<n>`
> 5. Post one comment on issue 806: `Run B<n> pushed`, the commit sha and the content of `meta.json`.
>    Nothing about what the run found or changed. Then you are done. Never start it a second time.

A run that fails before the agent starts, or breaks after it, is handled as under "One run" above (on issue 806).

### Score a finished run again (only after a fault of the scorer)

In the run's container, as root, in the repository; no agent is started and the first `score.json` stays. `<key>`
is the commit of the repaired scorer, `B4` (five places) the run:

```
git fetch origin ticket-806-key
mkdir -p /tmp/kit795r2/rescore/out && git archive -o /tmp/kit795r2/rescore/key.tar <key> evals/kit_795_key evals/kit_795_r2_key && tar -xf /tmp/kit795r2/rescore/key.tar -C /tmp/kit795r2/rescore
/tmp/kit795r2/B4*/venv/bin/python /tmp/kit795r2/rescore/evals/kit_795_r2_key/score2.py /tmp/kit795r2/B4*/given /srv/kit795r2/w*/work/project /tmp/kit795r2/B4*/transcript.jsonl /tmp/kit795r2/rescore/out/score_rescored.json
python3 scripts/check_publishable.py /tmp/kit795r2/rescore/out
cp /tmp/kit795r2/rescore/out/score_rescored.json /srv/kit795r2/publish/
cd /srv/kit795r2/publish && git add -f score_rescored.json && git commit -m "Run B4 of issue 806: scored again" && git push origin ticket-806-r2-B4
```

### After the third run: the judges' pack

The session of the kit, on `ticket-806-key`. The sentences of A1 to A3 are mixed in, without group names:

```
mkdir -p /tmp/p806
for r in A1 A2 A3 B4 B5 B6; do
  case $r in A*) b=ticket-795-r2-$r ;; *) b=ticket-806-r2-$r ;; esac
  git fetch origin $b && mkdir /tmp/p806/$r && git archive FETCH_HEAD | tar -x -C /tmp/p806/$r
done
.venv/bin/python evals/kit_795_r2_key/judge.py --pack evals/kit_795_r2_key/pack.json /tmp/p806/A1 /tmp/p806/A2 /tmp/p806/A3 /tmp/p806/B4 /tmp/p806/B5 /tmp/p806/B6
git add evals/kit_795_r2_key/pack.json && git commit -m "Ticket 806: the judges' pack" && git push origin ticket-806-key
```

The manager then starts two new judge sessions, each with:

> You are a judge for the runs of issue 806 and nothing else. Check out `ticket-806-key` and read
> `evals/kit_795_r2_key/JUDGE.md`. In `evals/kit_795_r2_key` read nothing but that file, `pack.json` and what the
> two builds run. Commit your one file as `evals/kit_795_r2_key/judge-<your session id>.json` on a new branch
> `ticket-806-judge-<1 or 2>`, push it, post on issue 806 that it is pushed (post only: read neither that issue nor
> issue 795), and stop. Read no other branch.

Then the table (`--json` for all), with both judges' files:

```
for n in 1 2; do
  git fetch origin ticket-806-judge-$n
  git show "FETCH_HEAD:$(git ls-tree --name-only FETCH_HEAD evals/kit_795_r2_key/ | grep /judge-)" > /tmp/p806/judge$n.json
done
.venv/bin/python evals/kit_795_r2_key/judge.py --judge /tmp/p806/judge1.json --judge /tmp/p806/judge2.json /tmp/p806/A1 /tmp/p806/A2 /tmp/p806/A3 /tmp/p806/B4 /tmp/p806/B5 /tmp/p806/B6
```

The bar (issue 806) reads the column `mentioned` ("named or mentioned" in the table of 795). The changes of A1 to A3
there come from the scorer before the filter repair and count 7 of 8 at most.
