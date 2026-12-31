# Install and set up

The short version is in the [README](../README.md#quick-start). This page holds the details: external tools, the part libraries, the client configuration and the two local records.

## Requirements

- Python 3.11 or newer.
- KiCad 10 with `kicad-cli` (required). Tested with 10.0.7.
- KiCad 11 is not supported yet. The version is read from `kicad-cli version`; with 11 or newer (10.99 included), or an answer that cannot be read, `kicad-cli` is not run and the tools that need it say so. Boardproof takes `KICAD_CLI_PATH`, else `kicad-cli` on the PATH, else the newest supported install under `C:/Program Files/KiCad` (the macOS application has one path). With both installed, set `KICAD_CLI_PATH` when the one on the PATH is 11. Boardproof refuses to write a board, schematic, library or project file with a version newer than KiCad 10 writes; only putting back what a call found is exempt.
- Windows or Linux. Tested on Windows 11 with KiCad 10.0.7, where every official measurement and gate run was made, and on Ubuntu 24.04 with KiCad 10.0.9: see [Running on Linux and in the cloud](wiki/setup-linux-cloud.md) and the Linux entry in the [known facts on the environment](known-facts/environment-and-server.md). macOS has not been run.

## Without a clone (uv)

Needs KiCad 10 and [uv](https://docs.astral.sh/uv/getting-started/installation/), which also brings a fitting Python. For Claude Code:

```
claude mcp add --scope user boardproof -- uvx --from "boardproof[krt,copilot] @ https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof/archive/refs/heads/main.zip" boardproof
```

For Claude Desktop and other MCP clients:

```json
{
  "mcpServers": {
    "boardproof": {
      "command": "uvx",
      "args": [
        "--from",
        "boardproof[krt,copilot] @ https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof/archive/refs/heads/main.zip",
        "boardproof"
      ]
    }
  }
}
```

The client shows the tools after a restart. The first start downloads the packages; when a client gives up too early, start it once by hand, and stop it with Ctrl+C when it waits:

```
uvx --from "boardproof[krt,copilot] @ https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof/archive/refs/heads/main.zip" boardproof
```

Good to know:

- Take the zip address as it is. With `git+https://...` uv also fetches the submodules, and on Windows that failed on file names that are too long.
- To update, run the line once with `uvx --refresh` in place of `uvx`.
- There is no checkout, so nothing is found in its `.tools` or `third_party` folder. For KiCadRoutingTools, clone this repository anywhere, run `python scripts/setup_krt.py` in it, and set `KICAD_ROUTING_TOOLS_PATH` to its `.tools/KiCadRoutingTools`. For the JLCPCB library set `BOARDPROOF_JLCPCB_LIBRARY`. In Claude Code a variable goes into the add command (when boardproof is already added, run `claude mcp remove boardproof --scope user` first): `claude mcp add boardproof --scope user --env KICAD_ROUTING_TOOLS_PATH=/path/to/KiCadRoutingTools -- uvx ...`.

## Clone and install

To work on boardproof itself, or when you do not want uv:

Clone with submodules, so the JLCPCB library comes along (about 103 MB; it is optional, see below):

```
git clone --recurse-submodules https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof.git
cd boardproof
```

Already cloned without them? `git submodule update --init --depth 1` fetches them afterwards.

```
python -m venv .venv
.venv/Scripts/pip install -e ".[dev,krt,copilot]"   # Windows
.venv/bin/pip install -e ".[dev,krt,copilot]"       # Linux
```

easyeda2kicad (AGPL-3.0) is a core dependency, installed with the package and used as a subprocess only, never imported. Extras: `dev` (pytest, ruff), `krt` (the runtime dependencies of KiCadRoutingTools: numpy, scipy, shapely, Pillow), `copilot` (kicad-python, for the live-IPC adapter).

## External tools

Each tool is found the same way: an environment variable first, then `PATH`, then the usual install locations. A missing tool makes the tools that need it return `status: incomplete` with install instructions, never a guess.

| Tool | Used for | Environment variable |
|---|---|---|
| KiCad 10 `kicad-cli` | **Required.** DRC, ERC, netlists, renders, exports, the gate | `KICAD_CLI_PATH` |
| KiCad's bundled Python | Freerouting's Specctra export and import | `KICAD_PYTHON_PATH` |
| KiCadRoutingTools v0.23.8, commit `c64c0db2` (MIT) | Routing and placement optimisation, run from a checkout. `python scripts/setup_krt.py` restores it into `.tools/KiCadRoutingTools` (the default; the variable wins) and fetches its prebuilt router, verified by SHA-256. A checkout older than 0.23.7, or one whose `VERSION` file cannot be read, is refused as unavailable | `KICAD_ROUTING_TOOLS_PATH`, `KICAD_ROUTING_TOOLS_PYTHON` |
| Freerouting 2.5.0 jar (GPLv3) and Java 25 | Routing, as a subprocess | `FREEROUTING_JAR_PATH`, `JAVA_PATH` |
| KiCad's demo projects | Inputs of the second rung and of the oracle tests | `KICAD_DEMOS_DIR` |
| KiCad's symbol libraries | Schematic building and tests | `KICAD_SYMBOL_DIR` |

All third-party tools, their licences and how they are used are listed in [THIRD_PARTY.md](../THIRD_PARTY.md).

## Optional: the JLCPCB symbol and footprint library

Whether a part is a JLCPCB Basic, Preferred or Extended part is answered from a small index that ships with the repository, with no download. The ready-made symbols, footprints and 3D models behind that index (CDFER/JLCPCB-Kicad-Library, MIT, about 103 MB) are a git submodule that a plain `git clone` does not fetch. Fetch it when you want them:

```
git submodule update --init --depth 1 third_party/JLCPCB-Kicad-Library
```

Without it, asset lookups fall back to `easyeda2kicad` (a core dependency) and say so. The server looks for the library in this order: the `BOARDPROOF_JLCPCB_LIBRARY` environment variable, the submodule above, KiCad's third-party directory (a Plugin and Content Manager install). `jlcpcb_library_status` reports what it found and, for an empty or missing submodule, the command above. A new git worktree starts with the submodule empty; set `BOARDPROOF_JLCPCB_LIBRARY` to another checkout's `third_party/JLCPCB-Kicad-Library` to share it. To rebuild the index after moving the pin: `python scripts/refresh_jlcpcb_index.py`.

Optional parts index for `list_part_filters` and `filter_parts` (parametric part search): nothing ships with this server and nothing is downloaded on its own. Ask for `refresh_parts_index`: its dry run names the size (about 0.5 GB to download and 4 GB unpacked in December 2026) and checks that a real run would work; the real run puts the jlcparts cache into your user data directory, where both tools read it without any setting. Or download the cache yourself (`cache.sqlite3`, published as `cache.zip` in split parts by the jlcparts project) and set `BOARDPROOF_PARTS_INDEX` to the extracted file, or pass `index_path`; a file you extracted yourself has no search index, so searches in it are slower. Both tools only read the file. Every answer names the file it read, states the index date and flags an index older than 7 days, and each part carries its own `data_date`.

### Refreshing the library to upstream's newest commit

The pin stays on one commit so the shipped index is reproducible. To move it, run in a checkout whose submodule is initialised (the command above), from a clean tree:

```
python scripts/refresh_jlcpcb_index.py --update --dry-run   # plan only: fetches into a scratch repository, changes nothing here
python scripts/refresh_jlcpcb_index.py --update             # moves the pin, rewrites the index, stages both
```

It prints upstream's commit, the part counts and every part that changes tier (Basic, Preferred, Extended), then stages the new submodule commit and the index; you review and commit. It refuses, and moves nothing, when a symbol library that holds parts today holds none upstream (`library_emptied`), when the part count falls below 80% of the old one (`index_would_shrink`) or when a symbol file fails to parse. There is no override flag: to follow a real loss, move the pin by hand. The apply is all-or-nothing: if the index replace, the submodule checkout or `git add` fails, the old submodule commit, the old index bytes and the old staging are put back (or the exact commands to do so are printed). `--ref` must be a plain ref name and `--upstream` an https URL (a local directory only when typed on the command line); every fetch runs with `--` and with all git transports except https (and a typed local path) switched off. Upstream's newest commit was still broken when this was written (18 of 20 symbol files hold only a header), so the command refuses it today. Without the submodule the dry run works and the real run says what to fetch first.

### Cross-checking the tiers against the daily parts CSV

While the library's own generator is broken (issue 41), the Basic and Preferred tiers in the index can age. `python scripts/check_jlcpcb_tiers.py --csv FILE` (or `--fetch` for the upstream `jlcpcb-components-basic-preferred.csv` of CDFER/jlcpcb-parts-database, https only, allow-listed host, 64 MB cap, a 60 s per-socket-operation timeout rather than a total deadline, kept in memory) reports tier changes, index parts absent from the CSV and CSV parts missing from the index, as counts plus capped lists (`--sample N`). It is read-only: it never rewrites the index or saves the CSV, prints no stock or price, exits 0 on a report and 2 on unreadable or malformed input. It compares tiers and LCSC numbers only, not footprints, symbols or manufacturers. The default URL was not fetched live, and the `library_type` values base/expand/extended are assumptions never seen live. Vendoring CSV content stays blocked until the terms of its data sources have been read.

## MCP client configuration

```json
{
  "mcpServers": {
    "boardproof": {
      "command": "path/to/.venv/Scripts/python",
      "args": ["-P", "-m", "boardproof.server"]
    }
  }
}
```

On Linux the folder is `.venv/bin` instead of `.venv/Scripts`. The installed script does the same: `"command": "path/to/.venv/Scripts/boardproof"` with no arguments. Keep `-P`: without it Python imports from the folder the server is started in first, so a file there named like a module runs; a configuration made before `-P` was added needs it too.

Renamed from kicad-mcp (package `kicad_mcp`, environment prefix `KICAD_MCP_`) in build ticket 74: the package, the start command and the MCP server name are `boardproof`, and the environment variables `KICAD_MCP_*` are now `BOARDPROOF_*` with no fallback. After pulling the rename run `pip install -e .` again in the virtual environment and change the MCP client configuration (`-m kicad_mcp.server` becomes `-m boardproof.server`). Schematic backups made before the rename stay in the old backup directory (`%LOCALAPPDATA%\kicad-mcp\schematic-backups`) and are not read by the new name.

## Toolsets loaded at the start

Every restart of the server unloads the toolsets. To have some loaded at the start, name them, separated by commas, in the environment variable `BOARDPROOF_TOOLSETS`, for example in the `env` block of the client configuration:

```json
"env": { "BOARDPROOF_TOOLSETS": "schematic,verification" }
```

**What it costs:** the descriptions of a loaded toolset's tools fill the context of every session, whether the session uses them or not. Name only what most sessions need; `load_toolset` still loads the rest, and `unload_toolset` unloads one of the named toolsets until the next restart of the server (the single tools that are there from the start stay).

Names are those `list_toolsets` shows, written exactly. A name that no toolset has does not stop the server: `list_toolsets` shows it with `"unknown": true` and the known names, and the server's log (stderr) says the same. Without the variable only `project` is loaded at the start, plus single tools of other toolsets for the everyday tasks.

## Usage log (local, anonymous, off with one variable)

The server keeps a small log of which of its own tools get called, so that unused tools can be found and slow ones fixed. It is **on by default and stays on your machine**: nothing is sent anywhere, and the logging code imports no networking module (a test checks it).

- **What is recorded**, one JSON line per tool call: the UTC start time, the tool's name, its toolset, the duration in milliseconds, the outcome (one of a fixed set of words: `ok`, `error`, `cancelled`, or the result's own status word such as `PASS`, `FAIL` or `INCOMPLETE` if it is on the reviewed list in `usage_log.RESULT_WORDS`; any other word is recorded as `other`, never copied) and a random id that is new for each server process.
- **What is never recorded:** arguments, results, file paths, part numbers, net names, user or machine names, environment values.
- **Where:** `usage.jsonl` in the `boardproof` folder of `%LOCALAPPDATA%` on Windows, `~/Library/Application Support/boardproof/usage.jsonl` on macOS, `$XDG_DATA_HOME/boardproof/usage.jsonl` (else `~/.local/share/boardproof/usage.jsonl`) elsewhere. The file is capped at 1 MB and rotates once to `usage.jsonl.1`. Set `BOARDPROOF_USAGE_LOG` to a file path to write there instead.
- **Turn it off:** set `BOARDPROOF_USAGE_LOG=off` in the server's environment (for example in the `env` block of the MCP client configuration). **Delete it:** delete `usage.jsonl` and `usage.jsonl.1`.
- **Read it:** `python scripts/usage_report.py` prints, per tool, the count, share, median and 95th-percentile duration, error rate and last use, then the tools that were never called (`--since DAYS`, `--json`, `--log FILE`).

## Record of written KiCad files (local, off with one variable)

Boardproof remembers the hash and the time of each KiCad file it writes, so that `verify_board` and the writing tools can say when a file was changed outside Boardproof since. That is a notice only; a normal save in KiCad looks the same. The record is the folder `written` beside `usage.jsonl`, never in your project; an entry holds the file's path. `BOARDPROOF_WRITE_RECORD=off` turns it off and a folder path moves it. If you go back to a folder you used before, delete what is in it first: its old entries can name files that Boardproof wrote meanwhile. Deleting the folder is safe. To keep an AI agent from editing KiCad files as text, see [docs/wiki/protect-board-files.md](wiki/protect-board-files.md).

When the answer of `verify_board`, `run_pre_order_check` or `pin_rule_baseline` would be too large for a client, it is cut and the complete answer is written to the folder `answers` beside `usage.jsonl` (the newest 20 are kept; deleting them is safe). `BOARDPROOF_ANSWER_DIR` names another folder.
