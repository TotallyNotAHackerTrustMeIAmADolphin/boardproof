# Tool inventory: every tool, what else does its job, and a suggestion (issue 785)

Made at commit `870e129f559aa5272733d8e48d51492b63b952bb`, 2026-12-29. Step 2 of the audit (issue 786).
Nothing was removed or changed. The suggestions are input for step 4, not decisions.

- Table 1, one row per tool: [research-785-tools.csv](research-785-tools.csv)
- Table 2, what is not a tool: below
- Table 3, one row per module: [research-785-modules.csv](research-785-modules.csv)
- How the figures were counted: [research-785-counting.md](research-785-counting.md)

## Summary

**275 tools** are registered: the server is built, every toolset is loaded through its registry and the
server's tool list is read (`reg.py` in the counting file). Of them 23 are registered outside the toolsets (`core`) and 252 are in
toolsets; the server starts with 25, the two of `project` included. The usage data on issue 785 lists 266; the other 9 are newer than its
tool list or are always-loaded tools never seen called (column `few_calls` says which).

| Suggestion | Tools | Lines of `src/boardproof` it would free |
|---|---|---|
| keep | 242 | n/a |
| merge into another tool | 15 | at most about 840 (326 in one module, the rest tool functions; a merge keeps part of it) |
| wait for KiCad 11 | 12 | about 3,600 if dropped then (`toolsets/copilot.py`, three `ipc` modules, `board_diff.py`) |
| remove | 6 | about 920 (`toolsets/simulation.py` 468, about 450 lines of tool functions elsewhere) |

"Lines" are a static count (`usage.py`): whole modules that only the tools of that group reach by import,
plus their tool functions in other files. Tests are not counted. It is an estimate: a tool function that a kept
tool calls directly (`propose_component_match`, called by `select_component`) is counted as freed, and a module
loaded by name is not followed.

**Decisions that need a real judgement, most important first**

1. **795: do the editing tools help an agent at all?** 88 rows are marked (`795` column), by one rule: every
   tool of the `schematic` and `placement` toolsets that writes (propose and confirm together), and
   `add_traces`. If editing helps: keep or merge, as in the `suggestion` column. If not: remove. That would
   free about 17,700 lines (about 10,600 in modules only these tools reach, about 7,100 in tool functions).
   Many are among the most used tools (`set_properties` 242 calls in the log), so "remove" would need a
   clear result from 795. Not marked, a judgement: route finishing and library upkeep, which 795's one small
   board uses little or not at all, and the `core` setup steps, `propose_schematic_import` and
   `confirm_schematic_import` among them: 795's task likely uses that pair, but there is no `kicad-cli`
   command for the job, so its suggestion does not turn on whether editing tools help.
2. **The 11 `copilot_*` tools** (live editing in an open KiCad): never seen called in the data, and the
   nightly note found that KiCad 11 needs another client. Suggestion: change nothing now, rebuild or
   drop when KiCad 11 is out.
3. **Simulation** (`export_spice_netlist`, `run_spice_simulation`): never seen called, outside the
   decided direction, and 13 parked tickets build on it (table 2). Removing it is giving up issue 32.
4. **KiCad 11 is not a per-tool question.** Boardproof refuses KiCad 11 files today
   (`docs/ARCHITECTURE.md`, known facts, issue 208) and the nightly note found the raw reader wrong on the
   new footprint form. Every tool that reads a board or a sheet depends on fixing that; the `kicad11`
   column only says whether KiCad itself takes over the job.
5. **The other removals:** `panelize_board` (it wraps KiKit), `get_unrouted_nets` (a ratsnest that proves
   nothing), `propose_component_match` with `confirm_component_match` (the choice is kept in memory only).
6. **The 15 merges** change tool names, which the usage log, skills and tests know, and each needs work
   first: the `reason` cell names what the target tool must take over. Cheapest to do with the cleanup (step 5).

## What the columns mean and what each rests on

| Column of table 1 | Content | Basis |
|---|---|---|
| `tool`, `toolset` | registry; `core` is always loaded | measured (registry) |
| `on_main_since`, `added_in` | first commit whose diff holds the tool's definition; `<=` marks the first commit of the history. A renamed tool has the date of the new name | measured (`git log`) |
| `calls_log`, `calls_transcripts` | usage data comment on issue 785; empty: no row there. Log window 2026-11-19 to 2026-12-25; the two overlap | measured by the manager, copied |
| `few_calls` | for tools with no call: new, second half of a pair, once per board, or unknown | derived from date and name |
| `what` | start of the tool's own description | read in code |
| `overlap` | another tool that does the same or part of it. `none seen`: none noticed from names and descriptions, which were not all read to the end | read in code; a judgement |
| `kicad10` | whether `kicad-cli` 10.0.9 has a command that does the job (`yes`) or part of it (`partly`) | commands measured (`--help`); which part it covers is a judgement |
| `kicad11` | `replaced`, `thinner`, `breaks`, `still needed`, `unknown` | read: [research-kicad11-nightly.md](research-kicad11-nightly.md) (one nightly build, partly from source, not run); stitching and board diff from [KiCad's post](https://www.kicad.org/blog/2026/12/2026-End-of-Year-Fund-Drive-The-Year-Our-Contributors-Doubled/) as cited there and in [research-790](research-790-other-projects.md). `still needed` means no native command or API call is named there, not that none will exist |
| `other_projects` | codes below | read: [research-790-other-projects.md](research-790-other-projects.md), section 6. Those are the projects' own claims; nothing was run. `none found` is not proof that none does it |
| `suggestion`, `795`, `reason` | | judgement from the columns before it |
| `safety` | the module the tool runs is also imported by `verify_board`, or by the modules behind confirm tools | measured (imports). It means: removing the tool does not free that module |

A `merge` is a proposal that the target takes over what the `reason` cell names; that list comes from the
signatures and descriptions and is not proven complete. No suggestion rests on "never called" alone.

Codes in `other_projects`: MIX [mixelpixx/KiCAD-MCP-Server](https://github.com/mixelpixx/KiCAD-MCP-Server),
PRO [oaslananka/kicad-mcp-pro](https://github.com/oaslananka/kicad-mcp-pro),
KON [Konnect-EDA](https://github.com/Orchis-ai-LLC/Konnect-EDA),
HAP [aklofas/kicad-happy](https://github.com/aklofas/kicad-happy),
SJ [mcp-server-kicad](https://github.com/ProductOfAmerica/mcp-server-kicad),
CU [copper-kicad-mcp](https://github.com/claynicholson/copper-kicad-mcp),
KT [kicad-tools](https://github.com/2AMLogic/kicad-tools),
KRT [KiCadRoutingTools](https://github.com/drandyhaas/KiCadRoutingTools),
FR [Freerouting](https://github.com/freerouting/freerouting),
KiKit [KiKit](https://github.com/yaqwsx/KiKit),
KiBot [KiBot](https://github.com/INTI-CMNB/KiBot) (named by the issue; research-790 does not cover it, so it
is listed only where its purpose, order files and panels, is the tool's job; not checked).

## Table 2: what is not a tool

| Item | What it is | Suggestion | Reason and basis |
|---|---|---|---|
| `toolsets/simulation.py` (468 lines), `tests/test_simulation_toolset.py` | only the two simulation tools | remove with them | measured (imports) |
| what else uses the simulation code: `tests/conftest.py` imports `tests/_ngspice.py`; `tests/test_spice_compare.py` (kept code) and `tests/test_golden_path_board.py` call `export_spice_netlist`; `evals/rung1/build_rung1.py` calls both tools; `server.py`, `scripts/` lists and further tests name them | users of what would go | edit before removing; `_ngspice.py` and `test_ngspice_required.py` only together with `conftest.py` | searched (`others.py`), single calls read |
| `spice_compare.py` | behind `compare_spice_netlist` and `net_voltage_limits` | keep | imported by both; measured |
| skill `kicad-simulation` | how to use the two tools | remove with them | read |
| issues 11 to 22 and 32 (parked) | the simulation map and its tickets | close if simulation is removed | read (titles) |
| `toolsets/copilot.py` (781), `ipc/adapter.py`, `ipc/connection.py`, `ipc/sch_wire.py`; `tests/test_copilot_toolset.py`, `test_ipc_kicad11.py` | only the copilot tools reach the three modules | wait for KiCad 11 | measured (imports) |
| `ipc/discovery.py`, `ipc/__init__.py`, `tests/test_ipc.py` | discovery is used by `footprint_proof`; `__init__` imports adapter and connection; the test covers all three | keep, and edit if the copilot code goes | read; `server.py` and further tests also name the copilot code (`others.py`) |
| issue 168 (parked) | KiCad 11 backend for schematic edits | keep | it is the same question, for files |
| `board_diff.py` (732), `tests/test_board_diff.py`, `tests/tool_cases/compare_board_revisions.py` | behind `compare_board_revisions`; other tests name it too (`others.py`) | wait for KiCad 11 | measured (imports) |
| `track_widening.py` (326), `tests/test_track_widening.py` | behind the widening pair | keep the code, merge the tool | the check it does (copper clearance per step) is what the merged tool still needs; read |
| `routers/pcbnew_specctra.py` (340) | DSN export and SES import for Freerouting, run by path in KiCad's Python | keep; breaks on KiCad 11 | read (`toolsets/routing.py`); nightly note |
| router backends `routers/kicad_routing_tools.py`, `routers/kicad_placer_tools.py`, Freerouting | routing and placement engines | keep | routing is kept, not extended (issue 786) |
| `_png_worker.py`, `_png_crop_worker.py`, `_width_worker.py`, `_width_compare_worker.py`, `_resistance_worker.py` | subprocess workers | keep | no tool reaches any of the five by import; they are started by name (`png_render.py`, `copper_width*.py`); read |
| `autonomy_run.py` (421), `rung_runner.py`, `rung_backends.py`, `neck_proof.py` | the acceptance ladder's measurement run | keep | `verify_board` imports `rung_backends`; `autonomy_run` has no importer and is run by hand; measured |
| dead code: `sheet_rename._wildcard`, `input_prep.silk_layer_for`, `input_prep.unhandled_copper_items`, `pour_step._net_spec`, `sourcing/jlcpcb_basic.iter_tiers` | top-level names that occur once in `src`, `scripts`, `tests` and `evals` | remove | measured (`dead.py`), 17 lines |
| `write_layer.clear_load_check_memo`, `_load_check_memo_size`, `placement_anchor.raw_at`, `schematic_import._kicad_cli_netlist`, `_placed_symbols`, `rung_runner.rung_results`, `pour_step.read_zone_polygons`, `kicad_routing_tools.krt_run_progress`, `jlcpcb_basic.tier_rank` | used in `src` only where defined; other files use them (mostly tests) | unknown; look at each in step 8 | measured (`dead.py`) |
| tests and lists that name `panelize_board`, `get_unrouted_nets` or the component pair (`server.py`'s neighbours `read_from.py` and `gate_state.py` among them) | users of what would go | edit with the removal | searched (`others.py`) |
| `select_component` (kept) | calls `propose_component_match` and returns a token for `confirm_component_match` | change it with the removal: return the candidates without a token | read |
| skills `kicad-pcb`, `kicad-route-finishing`, `kicad-sourcing`, `kicad-manufacture`, `kicad-schematic` | name tools with a suggestion here (`get_unrouted_nets`, the component pair, `panelize_board`) | keep; edit with the change | read |
| `docs/research-kicad-mcp-pro-comparison.md` | 2026-12-07 comparison | superseded in part | research-790 says it continues it and changes its advice; read |
| other `docs/research-*.md` | measured facts and past research | keep | no later note was found to replace one; not read in full. `research-70-suite-speed.md`, `research-392-verify-board-runtime.md`, `research-kicad-edits-by-kicad.md` are linked from no file (measured: `git grep` of the file name), which does not make them wrong |
| tickets on routing (316, 318, 138) | parked | keep parked | routing is kept, not extended |

No open ticket other than the simulation ones was found to become pointless by a suggestion (titles of the
open issues read, not their comments).

## Table 3

One row per `.py` file under `src/boardproof` (245, the `__init__` files among them): `lines`,
`longest_function` and `longest_lines` (nested functions count, so a toolset's `build` is the longest),
`imported_by` (modules of the package that import it), `commits` that changed it (the package's old path
`src/kicad_mcp` included; other renames are not followed), `fix_tickets`, `tools_reaching` and
`only_remove_or_wait` (`yes`: every tool that reaches it is `remove` or `wait for KiCad 11`; `no tool reaches
it`: infrastructure, or started by name).

`fix_tickets` is a text rule, not a judgement: the commits on the file whose subject holds a word such as
fix, repair, bug, wrong or crash, counted by ticket number (by commit where none is named). It misses fixes
worded otherwise and counts some commits that are not fixes.

## Not done

- No other project's source or tool list was opened; the cover is that of research-790.
- No tool was run to compare its answer with an overlapping one.
- The KiCad 11 column is not measured on the release candidate.
