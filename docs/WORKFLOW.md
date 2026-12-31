# Workflow: planning and tickets are GitHub issues

Everything planned, decided or reviewed in this project is a GitHub issue of this repository. There
is no private planning folder. Every issue and every comment is public, so write
facts only, no real name, no machine path, no candid judgement of a person or of another project.
The helper `scripts/issues.py` refuses a text that `scripts/check_publishable.py` flags (see
"The helper" below).

## Maps and tickets

- **Map**: one issue labelled `map`. Its body states the destination (what "done" means for the
  effort), the decisions so far (one line each, newest last) and a task list of its tickets
  (`- [ ] #12 short title`). A map is closed when its destination is reached. Chart one (the Wayfinder
  skill is one way) for any effort too big for one session, and do not presuppose the answer.
- **Ticket**: one issue. Its body holds the question or the change, the acceptance list (the
  contract of whoever works it), the files it may touch for a build ticket, and
  `Blocked by #n` lines, one per blocking issue. A ticket is ready when every issue it is blocked
  by is closed.
- **Type labels** (exactly one): `build` (code or docs change, built test-first), `research` (a
  question answered from primary sources), `decision` (something to decide and record), `task`.
- **Flag labels**: `critical` (the change touches critical-class text or a gate: it needs an
  adversarial review before it is merged), `parked` (not scheduled; kept so the work is not lost),
  `needs-owner` (waits for the owner: every open owner decision gets it).
- **Status** is open or closed, nothing else. A ticket is closed when its Answer is posted and, for
  a build ticket, the branch is merged.
- **Old ids.** Code comments and older docs cite tickets as "build ticket 112" or "research ticket
  3". An issue migrated from the old planning records starts with "formerly build ticket 112" so
  that such a reference still resolves. The oldest ids (P1-xx to P5-xx, M-0x) resolve through the maintainers'
  archive only, so a public doc states the fact in words and cites the ticket as a plain reference.

## Comments are the record

- **Answer**: when the work is done, the ticket session posts one comment: the reproduction, the changes
  per acceptance item, the test counts with the evidence line (`boardproof.__file__` inside the
  worktree and pytest's `rootdir:`) and the "not run" line, the decisions with the default taken, the
  batch-gate verdict when a gate ran.
  A gate that went RED and was fixed gets a new comment, not an edit of the old one.
- **Review verdict**: after each adversarial review, the session that owns the ticket posts its
  reviewer's verdict on the issue: the reviewed (full) sha,
  the verdict (CLEAN or NOT CLEAN), the BLOCKS findings and the FOLLOW-UP findings, and the number
  of the delta round. The manager checks that comment before it sends `LAND`, and only
  the sha named in a CLEAN verdict is landed (one exception: the merge commit of a small conflict
  resolution, "Landing", step 1).
- **Findings** are recorded at once: in the known facts (`docs/known-facts/`), in the Answer, and as one line in
  the map's decisions so far.
- **Follow-ups** that are pure fixes are fixed in the same ticket before the merge; a new issue is opened only for new knowledge (a bug in code the ticket did not touch, a measured fact, a design or scope question, a feature request).

## Sessions

One session manages, the cloud sessions work. The **manager** ("coordinator" in older text) decides
what comes next, starts the cloud sessions, instructs them, answers their questions, checks their
verdicts and gives the go for a landing. It does not write code, run tests, review, resolve
conflicts, merge or push; whatever has to be done, a cloud session does. Issue 580 holds its job
description and its list. Limits and models: `docs/dispatch/dispatching.md`.

- **One ticket, one cloud session**, from the start to the landing. All instructions for the ticket
  go to that session, and an ended session never gets a new ticket. The tickets closest to the
  merge get a slot first.
- **`SESSION <id>` and `ENDED <id>`**: the manager comments the first on the ticket when it starts
  the session, the second when the issue is closed or the session is replaced. A ticket whose
  session is not marked `ENDED` gets no second one.
- **Reports are comments on the ticket**, because a cloud session cannot send the manager a message:
  the Answer, each review verdict, and
  - `QUESTION` as the first word when the session is blocked; it then stops. The manager answers
    with an instruction and records the decision on the ticket.
  - `HANDOVER` when the session has to stop early: the pushed head sha, what is done and the next step.
- **Push** the ticket branch at least every 10 minutes.
- **One long command at a time**: a session runs at most one command over 2 minutes at a time, queues
  nothing behind it, and reads the newest manager comments on its ticket after each one.
- **Usage limit**: at 90 % of the 5-hour window (the manager says so on the ticket; a usage-limit
  warning counts too) every session finishes the running step, pushes, posts a `HANDOVER` comment and
  stops, without starting a review. After a pause of more than an hour a fresh session goes on from the
  branch and that comment; it follows the next step and does not repeat what is reported as done.

## A full run shared between sessions

The manager orders a full run (`CLAUDE.md` P11) and says the sha, the number of shards n and the issue that takes the results.
Use an issue with no results of an earlier run on it: a second result of a shard, or one of another sha, makes the run INCOMPLETE.

1. Each of the n sessions checks out exactly that sha, starts `python scripts/batch_gate.py --shard k/n` in the background with
   its own k, touches nothing until it ends, and posts the file named in the line `shard result: ...` unchanged:
   `python scripts/issues.py comment <issue> --body-file <file>`. A shard without a result posts its last line instead.
2. When all n comments are there, one session, on a clean checkout of the same sha, runs
   `python scripts/issues.py show <issue> | python scripts/batch_gate.py --combine -` and posts the last line.
3. The manager reads that one line. Only `BATCH GATE <sha7>: GREEN` is a pass; a line with `SHARD k/n` is one part, and
   `INCOMPLETE` is no result. After a RED or INCOMPLETE run nothing is patched
   with a second result: the next run is a whole new one, on another issue.

What the lines mean: `docs/TESTING.md`, "The suite shared between containers".

**The text for a session that only runs a shard.** The manager fills in `<sha>`, `<branch>` (that holds the sha), `<k>`, `<n>` and
`<issue>`; the session needs to read nothing else. At most 16 such sessions run at a time, beside the ticket sessions (`docs/dispatch/dispatching.md`), so n is at most 16.
The 90 minutes fit n of 8 or more: the gate ends after 81 minutes at worst, 71 at n = 16; for a smaller n take the worst case the gate prints at its start.

> Run one shard of the full test suite and post its result. Change no file, commit nothing, push nothing, start no agent.
>
> 1. In the repository folder: `git fetch origin <branch>`, then `git checkout --detach <sha>`. If `git rev-parse --is-shallow-repository`
>    prints `true`: `git fetch --unshallow origin` (one test reads an old commit). `git status --short` must print nothing.
> 2. In the background, with a time limit of 90 minutes, and nothing else beside it until it ends:
>    `python scripts/batch_gate.py --shard <k>/<n> > /tmp/shard.txt 2>&1`
> 3. Then post the result, also when the shard is RED:
>    `python scripts/issues.py comment <issue> --body-file "$(sed -n 's/^shard result: \([^ ]*\) .*/\1/p' /tmp/shard.txt)"`
>
> If step 3 finds no file or is refused, post a comment that says `Shard <k>/<n>: no result` and holds the last line of `/tmp/shard.txt`;
> if that is refused too, only the first part.
> Never run the shard a second time, and never edit the result. After the comment you are done.

**A full run that also records what each test reaches** (issue 676): step 2 has `--record` behind `--shard <k>/<n>`, and this step comes after step 3:

> 4. Post what the tests reach, one comment for each file, in this order, all on issue <issue>:
>    `sed -n 's/^shard reach: \([^ ]*\) .*/\1/p' /tmp/shard.txt | while read -r f; do python scripts/issues.py comment <issue> --body-file "$f" || break; done`
>    If there is no such file, post the line of `/tmp/shard.txt` that begins with `what the tests reach:`.

The verdict of the run does not depend on step 4. The session of the ticket that asked for the recording puts the comments together
(`docs/TESTING.md`, "The suite shared between containers").

## Landing

The ticket session lands its own ticket, and only after the manager sent it `LAND`. The manager sends
it when the newest verdict is CLEAN and names the full sha of the branch head. Only one ticket has
`LAND` at a time, so nobody else changes `main` meanwhile.

1. Fetch. If `origin/main` conflicts with the branch, merge `origin/main` into the branch, keep both
   texts and push. If the resolution is more than 30 changed lines or holds new logic, the same
   reviewer reviews it first and the verdict is posted; otherwise post the size of the diff and go on.
2. In a clean checkout of `main` equal to `origin/main`: `git merge --squash` of the exact reviewed
   head (after a conflict: of the merge commit from step 1).
3. If that tree is the same as the tested head's, run nothing. Otherwise run
   `python scripts/run_tests.py --changed` on it and lint, in the time left (`docs/TESTING.md`, "How agents run tests"). A run that hits a time limit is no pass: split it, and
   never push on it. On a failure
   outside `scripts/known-red.txt`: do not push, post it as a comment.
4. One commit with the ticket number, the test counts and the known reds that failed. End it with the trailer lines of the session's attribution block. Push `main`, never with force. Close the
   issue with a comment: merge sha, reviewed sha, test counts and the tree each comes from. Delete the branch. No pull request.

## What does not change

The rules of the playbook (`docs/playbook/AGENT-WORKFLOW-PLAYBOOK.md`, a submodule, with this
project's answers P1-P17 in `CLAUDE.md` and the agent and review rules in `docs/dispatch/`) stay as
they are: every build ticket gets an
adversarial review; every finding is classed BLOCKS or FOLLOW-UP; a BLOCKS finding becomes a failing
test before its fix; the delta is re-reviewed until CLEAN,
with no limit on the number of rounds; nothing is merged without CLEAN; the batch gate
runs on the committed head. Only the place of the record moved, from files to issues. Worktrees need
no special handling for planning records: there is nothing to link or copy.

## The helper

`python scripts/issues.py [--repo OWNER/NAME] [--no-identity-check] <command>` wraps the GitHub REST API
through `gh api` (never the `gh issue` or `gh label` commands, which use GraphQL; Claude cloud
sessions refuse GraphQL), so it works on a desktop and in the cloud alike.
The repository must be named by `--repo` or the environment variable `BOARDPROOF_REPO` (it becomes
the path `repos/OWNER/NAME`); without one every command refuses (exit 2) instead of guessing the
repository of the current directory, which may be an archive.

| Command | Does |
|---|---|
| `create --title T --body-file F [--label L]... [--blocked-by N]...` | creates an issue; appends `Blocked by #N` lines |
| `comment N --body-file F` | adds a comment (Answer, verdict) |
| `close N [--comment-file F]` | closes, optionally with a closing comment |
| `list [--label L] [--state open\|closed\|all]` | one line per issue |
| `show N` | the issue with all its comments (what an agent reads before it starts) |
| `label-sync` | creates or updates the labels above |
| `create-batch DIR [--dry-run]` | creates the issues of a folder of markdown files in dependency order, replacing old ids by the new numbers; checks every text and that every label exists (run `label-sync` first) before it creates the first issue |

Before anything is sent, every title, body, comment and label is scanned with the built-in patterns
of `scripts/check_publishable.py` (home paths, e-mail addresses, token shapes) and, when the
environment variable `BOARDPROOF_FORBIDDEN_FILE` names a pattern file, with those patterns too (the
file is private and never committed). A missing variable means the identity check was not done,
which is not a pass: `create`, `comment`, `close` and `create-batch` then refuse with exit code 2,
unless `--no-identity-check` (or `BOARDPROOF_ALLOW_UNCHECKED=1`) is given, which prints a loud
warning on stderr and stdout and still applies the built-in patterns. A hit refuses the whole command with exit code 2, names the
pattern and the line but not the matched text, and sends nothing. Reword the text; never bypass the
check. Exit code 3 means `gh` or the repository is not reachable (for example not created yet or not
logged in); nothing was sent.

`--blocked-by` takes only an issue number (`3` or `#3`). Write a body to a file first (outside the repository, or in an ignored folder), then pass it with
`--body-file`; this keeps shell quoting out of the text.
