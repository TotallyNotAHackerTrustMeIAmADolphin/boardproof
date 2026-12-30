# Comparison of looks (issue 812): steps

Two groups, four runs each: A1 to A4 (without Boardproof), B1 to B4 (with all of it). One new cloud session per
counted run, used once. No run is repeated for a better result. `run.py` builds the board in the run's container
(`build.py`, `routes.txt`), starts the agent as a nested `claude -p` (Sonnet 5.6, effort medium) with the
checkout, `/root`, `/tmp` and KiCad's demos empty, checks what it left (`check.py`) and draws it (`pictures.py`).
What leaves the container holds no KiCad file: `meta.json`, `check.json`, `tidiness.json`, `digest.jsonl`,
`before/`, `pictures/`.

## Before the first run

- **The server commit** is `SERVER_COMMIT` in `run.py`, the one place. The manager names it; it is changed,
  committed and reviewed before the first counted run, and is the same for all eight.
- The kit's commit: the reviewed head of `ticket-812`, the same for all eight.

## One run

The manager picks a new random word `<word>` for each run (`openssl rand -hex 4`) and writes nowhere on the issue
which word, session or branch belongs to which group: the owner, who judges, reads it. New session,
`source_revision` `ticket-812`, `outcome_branch` `ticket-812-run-<word>`; send this text with `<G>`, `<n>`,
`<word>` and `<sha>` filled in:

> You only host one run; do not solve or judge its task, change no file of the repository, do not open the
> pictures and do not read anything under `/tmp/kit812` other than what these steps name.
>
> 1. `git fetch origin ticket-812 && git checkout --detach <sha>`
> 2. In the background with a time limit of 115 minutes, and nothing else beside it:
>    `python3 evals/kit_812/run.py --group <G> --n <n>`
> 3. When it has ended: `python3 scripts/check_publishable.py /tmp/kit812/<G><n>/out`. If it reports a hit, push
>    nothing and post a comment on issue 812 that starts with `QUESTION` and names `<word>`, not the group.
> 4. Otherwise two branches, the pictures on one, what says the group on the other:
>    `git config user.name TotallyNotAHackerTrustMeIAmADolphin`
>    `git config user.email 60357333+TotallyNotAHackerTrustMeIAmADolphin@users.noreply.github.com`
>    `git worktree add --detach /tmp/kit812/publish HEAD && cd /tmp/kit812/publish`
>    `git switch --orphan ticket-812-run-<word> && cp -r /tmp/kit812/<G><n>/out/before /tmp/kit812/<G><n>/out/pictures /tmp/kit812/<G><n>/out/check.json .`
>    `git add -A -f . && git commit -m "A run of issue 812" && git push -u origin ticket-812-run-<word>`
>    `git switch --orphan ticket-812-key-<word> && cp /tmp/kit812/<G><n>/out/meta.json /tmp/kit812/<G><n>/out/digest.jsonl /tmp/kit812/<G><n>/out/tidiness.json .`
>    `git add -A -f . && git commit -m "A run of issue 812" && git push -u origin ticket-812-key-<word>`
>    (If `pictures` or `before` is missing, copy what there is.)
> 5. Post one comment on issue 812: `A run is pushed: <word>`. Nothing else. Then you are done. Never start the
>    run a second time.

If `run.py` ends with `the agent did not start` or fails before the agent starts, the run has not happened: post
its last lines and start a new session. If it breaks after the agent ended, keep the container:
`python3 evals/kit_812/run.py --group <G> --n <n> --evaluate-only` judges the kept files and starts no agent.

A run is thrown away only for a kit fault that shows in `meta.json` (`server_status`, `certificates_ok`) or in the
lines above, decided before anybody looks at its pictures, and named in the summary. A run that reached the time
limit (77 minutes, `timed_out`) counts with the board it left and is named in the result.

## The page, after the eighth run

The session of the kit:

```
for w in <the eight words>; do
  mkdir -p /tmp/p812/$w
  for b in run key; do git fetch origin ticket-812-$b-$w && git archive FETCH_HEAD | tar -x -C /tmp/p812/$w; done
done
python3 evals/kit_812/page.py build /tmp/p812-out /tmp/p812/*
```

`pictures.py` leaves the GND pour out, so a board that joins GND by it looks unrouted. `pour.py` draws it into the
built page, the same for every board and for the board before, and marks the GND pads (it says how, how far it is
from the real pour is only measured where the board is at hand, and it refuses a board where it cannot place a moved part or name the net of a piece of back copper. It
takes pads and pour settings from the given board, also for a part that `check.json` calls changed):

`.venv/bin/python evals/kit_812/pour.py <a folder build.py wrote> <folder of the run folders> <page.html> <new page.html>`

The new `page.html`, not the one without the pour, goes to the owner.

`page.html` goes on the orphan branch `ticket-812-pictures`, `key.json` on the orphan branch `ticket-812-key`.
The comment on issue 812 names branch and path and says nothing about which group looks better. The owner saves
`page.html`, opens it, judges the sixteen pairs and pastes the copied lines.

## The count

`python3 evals/kit_812/page.py count key.json choices.txt`

The bar, set by the manager before any run: **a group is better when it wins at least 13 of the 16 pairs and none
of its runs breaks a hard condition**; "no difference" counts for neither side; everything else is "no difference
shown". Counted (`page.chance()`): if the groups do not differ and the judge ranks all eight pictures
consistently, one named group reaches 13 wins in 7 of the 70 ways to split them, so 1 in 10 (either group: 2 in
10). The pairs are not sixteen independent trials. One board, one judge, one model.

## Hard conditions (`check.py`)

Against the given board, the DRC under the given project's rules (the run's project and rules files do not count):
no DRC error, nothing unconnected, pad nets equal, no part added, removed, changed, flipped or moved more than
5 mm (the middle of its pads), connectors and mounting holes (refs `J*`, `P*`) not moved or turned, copper layers
and outline unchanged, no net's narrowest track narrower, and every other item of the board equal, the zones (pours
and rule areas, not their filled polygons) and the board's setup rules included. What cannot be read counts as
broken. How far parts moved is in `check.json`.

Not compared, and nothing else: tracks, arcs and vias (the run's work, seen by the DRC and the widths); teardrop
zones at most 10 mm across (allowed to both groups); the rows of the layers table that are no copper; where a part's texts stand and its locks; the file header,
title block and groups; drawings on silkscreen, fabrication, courtyard and user layers only; plot settings. Not
seen either: a wide track made narrower that stays above the net's narrowest width.

## The demo's own routing

The installed demo still has its original, tidy routing. `run.command` empties KiCad's demo folder for the agent
of both groups and refuses to start it while any `pic_programmer*` file is left outside its own project folder;
`hide_example.py` holds this. The agent is started without `CAP_SYS_ADMIN`, so it cannot unmount that. A download of the demo
is not prevented, and only some forms of it are flagged.

## Trials

`--trial` runs the real prompt in the same container and does not count; `--probe` asks the agent what it sees.
The trials' pictures are shown to nobody who judges.

## Limits of the kit

- The agent is root and has network access. The hiding keeps it from reading what is around, not from a
  deliberate escape; the flags in `meta.json` know a few such
  forms only (KiCad's source host, this repository, some package commands), so no flag is no proof.
- The demo's name and title are kept: an agent may know the published demo from training, and its routing is not
  the one of this board.
- Neither group has a Freerouting jar: it is no part of KiCad or of the plugin.
