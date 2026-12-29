# The nine runs of issue 795: steps for the manager

Three groups, three runs each: A1 to A3, B1 to B3, C1 to C3. Each run is **one new cloud session**, used
once. No run is repeated for a better result; a run that breaks off is pushed and counted as it is.

## What a run is

`run.py` starts the agent under test as a nested `claude -p` (Sonnet 5.6, effort medium, 45 minutes at
most). That agent has an empty home and Claude config folder, and runs in a private mount namespace in
which the folder that holds the checkouts, `/root` and `/tmp` are empty. So it sees no `CLAUDE.md`, skill
or doc of this repository. It gets `project/` and `prompt.md`. All three groups have the same built-in
tools (`Bash`, `Read`, `Edit`, `Write`, `Skill`, `ToolSearch`), no web tools and the same prompt.

| Group | Added |
|---|---|
| A | nothing |
| B | Boardproof's checking tools, through `checks_server.py` (`--list` shows the names) |
| C | Boardproof as a plugin: the server and its skills |

B and C get Boardproof at `870e129f559aa5272733d8e48d51492b63b952bb` (`SERVER_COMMIT` in `run.py`), not at
`main`; `meta.json` names it.

The session that starts `run.py` only hosts it. It does not solve, read or judge the task.

## Before the first run

- The kit's commit: the reviewed head of `ticket-795`. Use the same one for all nine.
- The environment of this repository's sessions (KiCad 10, `claude`, Python, root, open network).

## One run

Create the session with `source_revision` `ticket-795` and `outcome_branch` `ticket-795-run-<G><n>`, and
send this text with `<G>`, `<n>` and `<sha>` filled in:

> You only host one run; do not solve or judge its task, and change no file of the repository.
>
> 1. `git fetch origin ticket-795 && git checkout --detach <sha>`
> 2. In the background with a time limit of 60 minutes, and nothing else beside it:
>    `python3 evals/kit_795/run.py --group <G> --n <n>`
> 3. When it has ended: `python3 scripts/check_publishable.py /srv/kit795/out/<G><n>`. If it reports a
>    hit, push nothing and post a comment on issue 795 that starts with `QUESTION` and names the run.
> 4. Otherwise:
>    `git worktree add --detach /srv/kit795/publish HEAD && cd /srv/kit795/publish`
>    `git switch --orphan ticket-795-run-<G><n> && cp -r /srv/kit795/out/<G><n>/. .`
>    `git config user.name TotallyNotAHackerTrustMeIAmADolphin`
>    `git config user.email 60357333+TotallyNotAHackerTrustMeIAmADolphin@users.noreply.github.com`
>    `git add -A -f . && git commit -m "Run <G><n> of issue 795" && git push -u origin ticket-795-run-<G><n>`
> 5. Post one comment on issue 795: `Run <G><n> pushed`, the commit sha and the content of `meta.json`.
>    Nothing about what the run found or changed. Then you are done. Never start the run a second time.

If `run.py` fails before the agent starts (its output folder `/srv/kit795/out/<G><n>` does not exist, or it
says `the agent did not start`), the run has not happened: post its last lines and start a new session for it.

**Time limit: 45 minutes per run** for the agent under test; `run.py` stops it then, `meta.json` says
`timed_out`, and the session pushes and posts as usual: the run counts as broken off and is not repeated. If
the 60 minutes of step 2 end before `run.py` does, the session posts `Run <G><n>: no result, time limit`, and
pushes `/srv/kit795/out/<G><n>` as in step 3 and 4 if that folder exists. Also that run is not repeated. Without a `meta.json` the scorer lists it as `not scored`;
it counts as broken off and the summary names it.

The runs can go side by side; each has its own container.

## Scoring, after the ninth run

One session scores all nine with the script on the branch `ticket-795-key` (its `README.md` says how).
Until then nobody who prepares a run reads that branch, and no comment on the issue names what the script
looks for.

## Limits of the kit

- The hiding is against an agent that reads what is around it, not against one set on escaping: the agent
  is root and has network access.
- Three runs per group show large differences only.
- In C the plugin's server is still connecting when the session starts; its tools arrive a moment later.
  The KiCadRoutingTools router and Freerouting are not set up in any group.
- `run_pre_order_check` (group B and C) writes fresh order files into its output folder as part of the check.
