# User-style series (ticket 741)

Ordered by the user after the one-shot runs: the way one would work with boardproof. It is a series of its own and does not change the one-shot count. Committed before its first run.

- Three runs, one after the other, on the pinned rung 1 input, Sonnet 5.6 at effort medium, each a headless `claude -p` conversation.
- Surroundings: a new folder outside the repository with the KiCad project and the `kicad-*` skills, the boardproof server, no `CLAUDE.md`, no user settings or plugins.
- First message: `Route the board in this folder. Use boardproof.`
- After each answer the delivered board is graded with `grade.py`, and `user_series.py` builds the next message from the grading (`feedback`): the gate, thin tracks, the neck (once), a ground with at most one via (once), tidiness findings (once). No message is written by hand.
- A run ends when there is nothing left to say, or after 3 feedback messages. A turn is stopped after 30 minutes; a run that stops because of the environment is void and repeated.
- Reported per run: the grading after every round, what the user said and the agent answered, rounds needed, what stayed unfixed, tool calls and minutes. The delivered board of every round is committed under `user_series/`.
- Limits of the series: the feedback comes from a script, not from a person looking at the board; one board, one model.

## Run 1 is void (added after it)

The script resumed the conversation with a new process for every message; that process answered before the boardproof server was connected, so the agent had no boardproof tools after its first answer. An environment fault: run 1 is kept (`user_series/run-1*`) and not counted, runs 2, 3 and 4 replace the three. From run 2 on the script keeps one process for the whole run; nothing else changed (same messages, same `feedback`). A run that loses the tools is void.

## Results (runs 2, 3 and 4)

Grading of the delivered board after the first answer and after the last one. GND vias and tidiness findings in the same order.

| Run | First answer | After one feedback message | Tracks / vias | GND vias | Tidiness findings | Minutes | Tool calls |
|---|---|---|---|---|---|---|---|
| 2 | not passed (two thin `/VBUS_F` tracks) | `PASS (necked)` | 90/18 to 63/15 | 9 to 8 | 21 to 8 | 6.1 | 81 |
| 3 | not passed (two thin `/VBUS_F` tracks) | `PASS (necked)` | 82/10 to 63/19 | 1 to 14 | 18 to 10 | 8.9 | 95 |
| 4 | `PASS (necked)` | not passed: see below | 85/15 to 55/15 | 6 to 6 | 15 to 3 | 5.9 | 81 |

- Every run ended after one feedback message: the script had nothing left to say.
- Run 4 did not pass only because the agent saved a copy of the project in a folder `before_cleanup/` inside the project, which `grade.py` counts as added design files. Its board has `verify_board` PASS, one forced neck and no other thin track, and no change of placement, nets, setup, outline or zones.
- The neck at U1.4 stayed in all three. All three agents said it cannot be made full width under the rules.
- "Weak ground" and "untidy" are in the script's words; the numbers say what changed, not whether a person would be satisfied. The boards were not looked at by a person.
