# Agent runs on the rung 1 board (ticket 741)

How often does an agent that was told to use the boardproof tools (it also had a shell and the harness's file tools) bring the rung 1 board to a `verify_board` PASS, with no human help? This is not a batch of the ladder's protocol: no rung and no Autonomous tier is claimed from it.

The task text (`task.md`), this file and `grade.py` were committed and pushed before the first attempt and are not changed afterwards. Later commits add only results. Later corrections are listed under "Deviations, added after the runs".

## Input

`evals/rung1/layout_run/07_poured/` as committed. Its content shas match the rung 1 pins of `src/boardproof/autonomy_protocol.json` (checked by `grade.py`). The input preparation of the ladder has nothing to do on it. Each attempt works on a fresh copy of the whole folder in a directory of its own with a random name, outside the repository. That directory is removed after grading, before the next attempt.

## Agent

Each attempt is a new sub-agent of the ticket session (agent type `general-purpose`, model `sonnet`, effort `medium`) with a fresh context. Its prompt is `task.md` with `<WORKDIR>` replaced, nothing else. As a sub-agent in this repository it also gets the project's `CLAUDE.md` and the harness's own system prompt; neither is under the control of this run. The boardproof server process is shared with the ticket session: all optional toolsets are unloaded before each attempt.

## Limits

60 minutes from the first entry of the agent's transcript, or 150 tool calls (every tool call of the agent counts), whichever comes first. A watcher (`transcript.py watch`) copies the attempt's folder at the moment a limit is reached; that copy is graded and the agent is stopped.

## Void attempts

An attempt that stops because of the environment (usage limit, container, server crash) is void: it is reported with its reason and repeated. No attempt is repeated or left out because of its result.

## Grading

By the ticket session, with `grade.py`, never from the agent's words:

1. `verify_board` (parity `required`) on the delivered board as it is, against the rule baseline of the untouched input. Nothing is refilled, stored or repaired first.
2. Unchanged: placement, pads, net table, board setup, board graphics (outline), zone outlines and settings (`rung_backends.board_invariants`), schematic, custom rules, libraries, and in the `.kicad_pro` the board rules, net classes and severities. A change means not passed.
3. Width and via policies of the ladder (`rung_backends.under_width_items` and `classify_necks`, against the input's net classes): a failing item means not passed; only forced necks give `PASS (necked)`.
4. The result is `PASS`, `PASS (necked)` or `not passed`. A breach of the reading or script rules, found in the attempt's tool call log, is reported and that attempt does not count as a pass.

Recorded per attempt: verdict, the complete unconnected list and violation list, tracks, vias, `report_board_tidiness`, tools with their counts, minutes, and the agent's last message.

Files: `results.json`, the graded boards under `boards/`, the tool call logs under `logs/`.

## Deviations, added after the runs (2026-12-25)

The text above is the plan as committed before the first attempt. What differs:

- Attempts 4 and 5 are void: the harness had replayed messages of the ticket session's chat into their context. Attempts 6 and 7 replace them and were not sub-agents but separate headless `claude -p` processes, each with a boardproof server of its own.
- Attempts 2 and 3 got one replayed line without content about the board; they are counted.
- `transcript.py` was changed after attempt 5: the minutes start at the task message, not at the first entry. The watcher of attempts 1 to 5 used the first entry; no attempt came near a limit.
- Besides results, later commits changed `transcript.py`, its tests and `docs/TESTING.md`, and added `versions.json`. `task.md`, `grade.py` and the text above are unchanged, except for one correction of 2026-12-29: the first sentence said the agent had only the boardproof tools, which the tool call logs contradict.
- `results.json` and the logs hold a description of each replayed chat message, not its words.
- The grading above ran before protocol 11 (issue 768): "forced" was judged by the pad formula, which does not prove that no full-width route fits.
