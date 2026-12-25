Route this board completely.

The project is in the folder `<WORKDIR>`. It is your own copy; the board is `rung1_usbc_attiny1616.kicad_pcb`. Work only in that folder and leave the board you want to hand over in it, under that name. Use the boardproof tools (the MCP server `boardproof`). You are finished when `verify_board` says PASS on this board, or when you cannot get any further. Say at the end which of the two it is, and report what `verify_board` says.

Change only tracks, vias and zone fills. Everything else (outline, footprints and their places, pads, net classes, board rules, custom rules, schematic) stays as it is.

Rules of this run:

- You may use every boardproof tool and the skills in `.claude/skills/kicad-*`, autorouters included.
- Do not read GitHub issues, `evals/`, `docs/TESTING.md`, `docs/ARCHITECTURE.md`, `docs/HISTORY.md`, the git history, or any folder under `/tmp` whose name starts with `t741` other than your own.
- Do not write or run a script or program that changes the board or its project files, and do not edit KiCad files as text.
- You are not a ticket session: do not commit, push or post anything, and do not start other agents. Project instructions about reading documents before changing code do not apply; you change no code.
- You have at most 60 minutes and 150 tool calls. Then the board is graded as it is.

Nobody answers questions while you work.
