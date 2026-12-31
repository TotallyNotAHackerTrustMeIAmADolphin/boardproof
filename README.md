<h1 align="center">boardproof</h1>

<p align="center"><b>KiCad tools for AI agents. The agent does the work. The board has to pass.</b></p>

<p align="center">
An MCP server that lets Claude, or any other MCP client, work on real KiCad 10 projects:<br>
schematic, parts, placement, routing, checks, order files. Windows and Linux. MIT.
</p>

<p align="center">
<a href="#quick-start">Quick start</a> ·
<a href="#what-it-covers">What it covers</a> ·
<a href="#done-means-pass">Done means PASS</a> ·
<a href="docs/OVERVIEW.md">Ten-minute tour</a>
</p>

<p align="center">
<img src="docs/images/openmppt-render.png" width="640" alt="3D render of a densely populated two-layer power board">
</p>

<p align="center"><sub>Laid out by an agent and a person with boardproof: <a href="#an-example">openMPPT</a>, 205 footprints on two copper layers.</sub></p>

## Talk to your board

> I changed the schematic. Update the routed board, but show me the changes before you write them.

> The power tracks are locked. Autoroute the rest and tidy it up.

> These tracks look messy. Bring them onto one pitch.

> Can the copper between J1 and Q3 carry 20 A?

> Is this ready to order?

## Why an agent needs tools for this

A KiCad file is text, so an agent can simply edit it. That goes wrong quietly. One raw line break inside a string, and KiCad drops a whole sheet. One token in the wrong place, and pads lose their nets without an error. The agent's own scripts are no way out: they are written for one board and gone on the next.

So boardproof follows one rule: **what an agent had to do by hand becomes a tool.** The tools are shaped for the way a language model works:

- **Say what you want, not where every point goes.** "Snap these ends", "straighten these steps", "bundle these tracks".
- **One call for the whole job.** Not forty small edits that drift apart.
- **Look first, then write.** Bigger changes come back as a proposal. Nothing is written until it is confirmed.
- **No guessing.** A tool that cannot be sure refuses, and says why.

## What it covers

- `schematic`: place and wire symbols, assign footprints, find open pins.
- `sourcing`: search parts, read datasheets, fetch symbols and footprints, check the BOM against LCSC.
- `library`: keep a project's own symbols, footprints and 3D models in order.
- `placement`: place and lock parts, put decoupling capacitors where they belong, label connectors.
- `routing`: autoroute, lay tracks by coordinates, tidy up, edit vias and zones.
- `verification`: DRC and ERC, clearances, ground paths, copper width, resistance and current density.
- `manufacturing`: Gerbers, drill files, BOM and placement files, fab rules.
- `diagnostics`: [pictures an agent can read](#pictures-an-agent-can-read), of a board or a sheet.
- `copilot`: work in the KiCad window you have open.

The server starts small and loads the rest when it is needed: `list_toolsets` lists the current toolsets, and `load_toolset` returns the current tools of the one it loads. You do not need to know any tool by name.

### Routing that looks designed

An autorouter gets you connections. It rarely gets you a board you want to show. boardproof splits the work:

1. **You and the agent** lay what matters first, such as the power tracks, and lock it.
2. **The autorouter** keeps the locked tracks and connects the rest, on a copy of the board. [Freerouting](https://github.com/freerouting/freerouting) and [KiCadRoutingTools](https://github.com/drandyhaas/KiCadRoutingTools) both work, and KiCad's DRC grades what they deliver.
3. **The agent** finishes: bundles on one pitch, straight runs, clean 45° bends, fewer vias, no stubs.

<p align="center">
<img src="docs/images/openmppt-routing.png" width="760" alt="Tracks leaving a microcontroller in even bundles with 45 degree bends, top copper in gold, bottom copper in blue">
</p>

### Pictures an agent can read

Board pictures are made for people. Copper fills hide the tracks, nothing has a name, and the agent starts to guess. `render_board_routing` draws the board for a reader that is a language model:

- **Nothing in the way.** Fills are left out, and tracks are half transparent, so doubled ones show up darker.
- **Labelled.** Net names stand on the tracks, and every track end has a dot. Small steps and loose ends stand out.
- **Sharp where it counts.** A big board can be drawn in overlapping tiles. Each one comes with its place in board millimetres, so the agent can turn what it sees into coordinates.

<p align="center">
<img src="docs/images/agent-view.png" width="756" alt="Close-up of a small board without copper fills: half transparent red and blue tracks around a chip, with net names and a dot at every track end">
</p>

<p align="center"><sub>Straight from the tool. Even the picture says what it does not show. It is for looking, never for proof.</sub></p>

## Done means PASS

boardproof exists because an agent once called a board "routed", and it was not. Here is `verify_board` on a board whose signals are not routed yet. The violation list is empty, and a hasty agent would stop reading there:

```
verdict:      FAIL
violations:   0
unconnected:  26
```

Only `verify_board` can say `PASS`, and it needs all of this: nothing unconnected, no DRC errors, every zone filled, and rules that nobody loosened along the way. When a check could not run, the answer is `INCOMPLETE`, never "looks fine".

A `verify_board` PASS means the board is connected and DRC-clean. It does not mean the layout is good. That stays your call.

**How far does it go without you?** boardproof is made for an agent and a person together. We also measure what autorouters do alone on our reference boards, and publish every attempt. No plain PASS yet. In the current round the better router finished a small USB-C board in 3 of 5 runs, each marked `PASS (necked)`: a track got narrower at a tight pad (judged by an older rule that did not prove it had to). [All the numbers](docs/TESTING.md#acceptance-ladder). On the same board, an agent (Sonnet 5.6, effort medium) told to use the boardproof tools, with no human help, brought 4 of 5 counted runs to `PASS (necked)`; 1 did not pass (the agent also had a shell, and this project's rules and skills in its context), with two void runs replaced (one board and one model, so no rung or Autonomous tier is claimed; [agent runs](docs/TESTING.md#agent-runs-on-rung-1-ticket-741)).

## An example

[openMPPT](https://github.com/TotallyNotAHackerTrustMeIAmADolphin/MPPT) is an open-source solar charge controller, designed for up to 80 V and 20 A. It was routed step by step with boardproof, on two copper layers, and has its `verify_board` PASS. It has not been built yet.

<p align="center">
<img src="docs/images/openmppt-current-map.png" width="560" alt="Current density of the power paths on the top copper of a power board, from pale yellow to black at the bottlenecks">
</p>

<p align="center"><sub>"Where does the current squeeze through?" <code>report_copper_resistance</code> answers with numbers and this map. Dark is tight. Calculated, not measured.</sub></p>

## Quick start

**Let your agent do it.** Paste this into Claude Code, or any other agent that can run commands:

```
Install the KiCad MCP server "boardproof" for me and add it to this client.
Follow https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof/blob/main/docs/INSTALL.md
Check first that I have KiCad 10. Ask me before you install anything else.
When it runs, tell me what I can ask it.
```

Boardproof supports KiCad 10. KiCad 11 is not supported yet: Boardproof does not run its `kicad-cli`, so what needs `kicad-cli` (the checks, the exports, saving a board or schematic) is refused. Install KiCad 10 beside it; if `kicad-cli` on your PATH is still 11, set `KICAD_CLI_PATH` to the one of KiCad 10.

**As a Claude Code plugin (server and skills together).** You need [KiCad 10](https://www.kicad.org/download/) and [uv](https://docs.astral.sh/uv/getting-started/installation/):

```
claude plugin install boardproof --marketplace TotallyNotAHackerTrustMeIAmADolphin/boardproof
```

Or inside a Claude Code session:

```
/plugin install boardproof --marketplace TotallyNotAHackerTrustMeIAmADolphin/boardproof
```

*(On Linux with Claude Code 2.1.358, `claude plugin validate` passes with warnings and an install from a local clone lists the skills and the server. Starting the server from the published archive, and Windows, have not been run yet.)*

**Or server only (no skills), in one line.** For Claude Code:

```
claude mcp add --scope user boardproof -- uvx --from "boardproof[krt,copilot] @ https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof/archive/refs/heads/main.zip" boardproof
```

<details>
<summary>Claude Desktop and other MCP clients</summary>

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

</details>

Then ask: *"Open the project in ~/boards/charger and tell me what is missing."* KiCad does not have to be running.

Autorouters and the JLCPCB part library are extras: [docs/INSTALL.md](docs/INSTALL.md). A tool that needs a missing program tells you how to get it.

## Good to know

- **What leaves your computer.** The tools run locally, but what they return, such as net names and pictures, goes to the model behind your agent. Part searches and datasheets go online. boardproof starts Freerouting with `-da`, which switches off its usage statistics (`api.freerouting.app`); Freerouting 2.5.0 still checks GitHub (`api.github.com`) for a newer release. boardproof's own [usage log](docs/INSTALL.md#usage-log-local-anonymous-off-with-one-variable) stays local.
- **Keep your project in git.** Writes are checked before they replace a file, but an undo you control is better.
- **Not there yet:** schematics with several sheets are not safe with every tool, online part search mostly fails because LCSC blocks it, automatic placement is basic, and macOS is untested. [Open defects](docs/ROADMAP.md).

## More

[Ten-minute tour](docs/OVERVIEW.md) · [From idea to fab files](docs/wiki/README.md) · [How it is built](docs/ARCHITECTURE.md) · [Roadmap](docs/ROADMAP.md) · [Third-party licences](THIRD_PARTY.md)

Did your agent have to do something by hand? That is the best bug report we can get: [open an issue](https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof/issues). To contribute code, start with [CONTRIBUTING.md](CONTRIBUTING.md).

[MIT](LICENSE)
