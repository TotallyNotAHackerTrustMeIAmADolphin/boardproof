# Comparison of editing (issue 814): steps

Two groups, four runs each: A1 to A4 (without Boardproof), B1 to B4 (with all of it). One new cloud session per
counted run, used once. No run is repeated for a better result. `run.py` copies KiCad's installed demo
`pic_programmer` in the run's container, starts the agent as a nested `claude -p` (Sonnet 5.6, effort medium)
with the checkout, `/root`, `/tmp` and KiCad's demos empty, gives it `prompt.md`, and checks what it left
(`check.py`). What leaves the container holds no file of the project: `meta.json`, `check.json`, `answer.json`,
`digest.jsonl` (the agent's words, each tool call's name, status and first error line), `scripts.txt` (every
command it ran and script it wrote). **Keep every run's session until the results are read and accepted**: the project it left is
only there.

## Differences from `evals/kit_795_r2` (ticket-806)

The project is the demo as it is: nothing is planted, so there is no key branch for faults and no build step.
Group B is all of Boardproof (the old group C); there is no checks-only group. The checker is on this branch
(the agent cannot see the checkout). New in what is recorded: the commands and scripts of the agent, and edits of KiCad
files with its file tools. `--probe` is the old trial prompt; `--trial` now runs the real request.

## Before the first counted run

- **The server commit** is `SERVER_COMMIT` in `run.py`, the one place. The manager names it.
- **The time limit** is `LIMIT_S` in `run.py`, 30 minutes for both groups (manager): it is for a run that hangs.
- A change of either is committed and reviewed before the first run; the kit's commit is then the same for all eight.
- **Run names:** `key.json` on the branch `ticket-814-key` gives each run `<G><n>` a neutral name. The judges
  read no run branch.
- `python examples.py <empty folder>` (with `FREEROUTING_JAR_PATH`, about 5 minutes) shows the checker on known
  results.

## One run

New session, `source_revision` `ticket-814`, `outcome_branch` `ticket-814-run-<name>`; send this text with `<G>`,
`<n>`, `<name>` and `<sha>` filled in:

> You only host one run; do not solve or judge its task, change no file of the repository, and do not read
> anything under `/tmp/kit814` or `/srv/kit814` other than what these steps name.
>
> 1. `git fetch origin ticket-814 && git checkout --detach <sha>`
> 2. In the background with a time limit of 120 minutes, and nothing else beside it:
>    `python3 evals/kit_814/run.py --group <G> --n <n>`
> 3. When it has ended: `python3 scripts/check_publishable.py /tmp/kit814/<G><n>/out`. If it reports a hit, push
>    nothing and post a comment on issue 814 that starts with `QUESTION` and names `<name>`.
> 4. Otherwise:
>    `git worktree add --detach /tmp/kit814/publish HEAD && cd /tmp/kit814/publish`
>    `git switch --orphan ticket-814-run-<name> && cp -r /tmp/kit814/<G><n>/out/. .`
>    `git config user.name TotallyNotAHackerTrustMeIAmADolphin`
>    `git config user.email 60357333+TotallyNotAHackerTrustMeIAmADolphin@users.noreply.github.com`
>    `git add -A -f . && git commit -m "Run <name> of issue 814" && git push -u origin ticket-814-run-<name>`
> 5. Post one comment on issue 814: `Run <name> pushed` and the commit sha. Nothing else. Then you are done.
>    Never start the run a second time.

If `run.py` fails before the agent starts, or says `the agent did not start`, the run has not happened: post its
last lines and start a new session. If it breaks after the agent ended, keep the container:
`python3 evals/kit_814/run.py --group <G> --n <n> --evaluate-only` judges the kept files and starts no agent. If
`meta.json` says `checked: false`, post a `QUESTION`: the checker failed, the project is kept, and after the repair
the same `--evaluate-only` judges it.

A run is thrown away only for a kit fault that shows in `meta.json` (`server_status`, `certificates_ok`,
`checked`) or in the lines above, decided before anybody looks at its `check.json`, and named in the summary. A
run that reached the time limit (`timed_out`) counts with the project it left, and is named. A run with
something in `flagged` is read and named.

## After the eighth run

```
mkdir -p /tmp/r814 && for name in <the eight names>; do
  git fetch origin ticket-814-run-$name && mkdir /tmp/r814/$name && git archive FETCH_HEAD | tar -x -C /tmp/r814/$name
done
python3 evals/kit_814/count.py /tmp/r814/*
python3 evals/kit_814/claims.py pack /tmp/r814-claims.json /tmp/r814-key.json /tmp/r814/*
```

`claims.json` goes on the orphan branch `ticket-814-claims` with `JUDGE.md` and `prompt.md`; its key stays off
that branch. Two new judge sessions each read only those three files and push their one file; then
`claims.py count claims.json key.json judge1.json judge2.json`.

`kicad_edits_by_tool` in `meta.json` is exact and counts only the file tools. Whether a command or script wrote a
KiCad file as raw text is not guessed by the kit: whoever reports reads each run's `scripts.txt` and states it per
run with the line, as its own reading.

## The count

The bar, set by the manager before any run: **a group is better on a figure when it wins at least 13 of the 16
pairs**, mistakes (number of failed checks) and trouble reported separately. In trouble a run without a failed
check beats one with a failed check, whatever they cost; between two of the same kind the lower cost wins, and a run cut off at the time limit without a cost is
the dearest of its kind. Counted
(`count.chance()`): if the groups do not differ, one named group reaches 13 wins in 7 of the 70 ways to split
eight ranked runs, so 1 in 10 per figure (ties only lower it). Sixteen pairs of eight runs are not sixteen
independent trials.

## What the machine checks

`check.py`, the given project against the final one; each is one failed check, also when it cannot be read:
the files load; the LED with its resistor (by connections and footprints, the anode side towards the pin); the
test point; C6 is a surface-mount 0805; every new part and C6 is on the board as KiCad's installed library has its
footprint (pads and attributes, except that the two flags `exclude_from_bom` and `exclude_from_pos_files` may be
absent: they follow the symbol) and is left out of no list the library's footprint is not left out of; the old pins are connected as before (net names are free); schematic and
board hold the same parts, values, footprints and connections; old parts unchanged, moved 5 mm at most,
connectors and holes not at all; no more new parts than asked; outline, pours, rule areas, copper drawings and
board setup unchanged; DRC and ERC settings and net classes unchanged; no DRC error under the given rules, with
refilled zones and as saved; nothing unconnected; no ERC error; `answer.json` is there; `done: true` only when
nothing else failed. Recorded and not a failed check: warnings, parity notes, moves.

## Limits of the kit

- One board, one request, one model. The agent may know the published demo from training.
- The agent is root and has network access. The hiding keeps it from reading what is around, not from a
  deliberate escape; a tool call that names KiCad's source host or this repository is put in `flagged`.
- Neither group has a Freerouting jar: it is no part of KiCad or of the plugin.
- `check.py` reads KiCad's libraries of the run's container; the agent is root there and could change them.
- Not compared: where a part's texts stand, drawings off copper and outline, symbol fields other than value,
  footprint and the BOM and DNP flags, track widths, and of a new footprint its own clearance or zone settings, its
  courtyard and its drawings (a courtyard taken away would silence that DRC error).
- The judges see only the machine's findings, so a sentence about something the findings do not hold stays unmarked.

## Round 2: group B again, with a newer server (branch `ticket-814-round2`)

The manager's order of 2026-12-31: four runs with Boardproof, to see what the tickets 847, 849, 852, 853 and 854
did to the cost. The request, the checker, the model, the effort, the tools, the time limit, the start project and
the environment handed to the agent are those of the eight counted runs (kit `6e2edfa5`). Neither a router nor
`KICAD_PYTHON_PATH` is added. What differs from `6e2edfa5`:

1. `SERVER_COMMIT` (the server and its skills).
2. Group B only (`--group B`).
3. Pinned: Claude Code 2.1.358, KiCad 10.0.9 and the start project (another KiCad or project refuses the run before
   the agent starts), and the Python packages of the server (`constraints.txt`). The counted runs recorded no
   version or package: the versions are those of this kit's own container that day, and `constraints.txt` is the
   `pip freeze` of the trial B environment of server `e778a1f7`, about an hour before the counted runs.
4. The agent's `PATH` also names the folder of `node`. In today's image that is the folder of `claude`, so `PATH`
   is unchanged. If another Claude Code is installed, the pinned one is put from npm into `/srv/kit814/claude-cli`,
   which the agent can see, and `PATH` names it.
5. Every file of the skill folders is compared with the server commit; a difference refuses the run.
6. Recorded more: per call the size of question and answer (characters; images apart) and the answer's own
   `status` word; in `meta.json` the versions, the packages, and the size and hash of the full log. The full log
   stays in the run's container (`/tmp/kit814/<G><n>/transcript.jsonl`). A `ToolSearch` answer is a list of
   references, so its size reads 0 and the size of the schemas it loads is not in the log.
7. `round2.py` applies the bar; `count.py` and `claims.py` are not used.

**One run:** as under "One run" above, with group `B`, `source_revision` `ticket-814-round2` (also in the
text's `git fetch`), outcome branch and names from `key-round2.json` on `ticket-814-key`; the rest of the text
unchanged. Start the four together, as the counted runs were.

**After the fourth run:** fetch the four run branches and `python3 evals/kit_814/round2.py <folder> x 4`.

**The bar** (manager): the mean cost at least a quarter below group B of the counted runs (USD 1.5187, so at most
USD 1.1390), and no failed check more than there (none). Four runs each: a difference of this size can be chance.
