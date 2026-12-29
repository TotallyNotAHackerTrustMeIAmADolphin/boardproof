# Other projects around KiCad and agents, and whether Boardproof is still worth it (issue 790)

Every link is dated 2026-12-29. Pages of the forum, of KiCad, of registries and of vendors were read.
**GitHub links to other projects (repositories, pull requests, issues, code) were not opened:** what is said
about them comes from GitHub's search API (figures, titles, pull request texts, code fragments). Nothing was
installed or run for this note. It continues `docs/research-kicad-mcp-pro-comparison.md` (2026-12-07) and uses
the measured comparison of `docs/research-issue34-comparison.md`, "Round 2" (2026-12-24).

## Summary

**Is Boardproof worth going on with?** Yes, as your own daily helper with the weight on checking
schematics, boards and order files. No, as one more general KiCad MCP server that competes for users.

**What speaks for it**

- **The check has been measured against the nearest other one** (`kicad-mcp-pro` 4.37.1, round 2). On the
  shared boards the two verdicts agreed on all but the clean board with library warnings. On boards where something in the project
  files hides a fault, `verify_board` gave no plain PASS where the files show that something is wrong
  (two boards, C04 and C06, passed both gates when no rules had been pinned); the other gate also passed
  C02, C03, C05, C07, C08 and C15, and C14 and C16 after a waiver it did not name (C16 passed both;
  only `verify_board` named the ignored check). **That set favours Boardproof** (most
  faults had once misled Boardproof), and only that one gate was run; 4.44.0 was not measured.
- The stated direction (daily helper; checks and order files first) is where that difference lies.
- It is MIT, works on the files with KiCad closed, and was shaped by your own use.

**What speaks against it**

- **The field is large and fast.** GitHub finds 456 repositories for "kicad mcp"; the most starred
  server has 4189 stars. Boardproof has 1 star, no release and no package.
- **A plain coding agent may be enough for editing.** The author of one 109-tool server stopped adding
  tools after their own test: plain Claude Code made 18 of 18 single edits right, with their server 3
  of 18 ([their page](https://pypi.org/project/mcp-server-kicad/); their claim, one design, test
  material not published). Whether that holds against Boardproof is **not measured**.
- **KiCad 11 is close** (release candidate 1 on 2026-12-16). Its API now reaches the schematic editor
  and runs without a window. Boardproof supports KiCad 10 only and refuses the newer file formats
  (`docs/ARCHITECTURE.md`, known facts, issue 208).
- **Others are adding the same ideas.** `kicad-mcp-pro` opened an issue to reproduce Boardproof's fixtures
  and on the same day merged refusal of incomplete reports and optional repeated DRC runs
  ([2070](https://github.com/oaslananka/kicad-mcp-pro/pull/2070),
  [2074](https://github.com/oaslananka/kicad-mcp-pro/pull/2074)).

**Recommendation (one): go on alone, specialise in checking, and test the rest before step 4.**

1. Keep and improve the checks for schematic, board and order files. Add no general editing tools
   until the hands-on test below shows they beat a plain agent.
2. Run that test before deciding in step 4 what goes.
3. Do not announce Boardproof yet (step 10). First: a package, KiCad 11 support, and a result from the
   test that can be shown.
4. Do not start a contribution upstream now. This changes the note of 2026-12-07, which advised offering
   the check step by step once issue 2069 showed results. It has: two of the ideas were built there without
   a contribution from us, and the measured differences that remain are partly policy (no waivers) that the other project would
   have to want. Whether to tell them about the passed boards is your call; nothing was sent.

**Gaps.** Contributor counts and most release dates are **not checked**, and apart from round 2 statements
about other projects rest on search results, package pages and their own texts. Reddit refused the requests.

## 1. Who else is there

Listed: the KiCad agent servers and tools with many stars that the searches showed and that do daily
schematic or board work, plus the closest verifiers. Left out although starred, for example: a simulator, a breadboard
tool, a Blender system, tools mainly for Altium (`salitronic/eda-agent`, 546), skill packs
(`hminhphi/kicad-pcb-workflow`, 200) and the sibling editor `tangency-labs/pcbcraft-gpl` (182).
Stars, last push and licence from GitHub's repository search (`gh api search/repositories`, query
`repo:<name>`). "Last push" is any branch, not the last commit on the default branch. Releases only
where a package registry or a cited page gives one. **Contributors: not checked** for any of them.

| Project | Stars | Last push | Last release seen | Licence | Scope (its own words, a claim) |
|---|---|---|---|---|---|
| [mixelpixx/KiCAD-MCP-Server](https://github.com/mixelpixx/KiCAD-MCP-Server) | 4189 | 12-28 | v2.10.0, 12-03 ([third-party list](https://www.protoflow.ai/compare/kicad-mcp)) | MIT | MCP server: schematic, placement, routing, checks, parts, exports |
| [aklofas/kicad-happy](https://github.com/aklofas/kicad-happy) | 2190 | 12-28 | v3.0.3, 12-20 (same list) | MIT | review skills, not MCP: schematic, PCB, Gerbers, EMC, SPICE, sourcing |
| [BackplaneWorks/Backplane](https://github.com/BackplaneWorks/Backplane) | 1817 | 12-29 | not checked | MIT | a KiCad fork with agents ([site](https://backplaneworks.com/)) |
| [mixelpixx/Konnect](https://github.com/mixelpixx/Konnect) | 1470 | 11-02 | archived | AGPL-3.0 | 217-tool plugin, successor of the first row |
| [hridaya423/kelvin](https://github.com/hridaya423/kelvin) | 1276 | 12-29 | not checked | GPL-3.0 | own editor that opens KiCad 10 projects, with MCP |
| [copperheadhq/copperhead](https://github.com/copperheadhq/copperhead) | 803 | 12-26 | not checked | Apache-2.0 | scope not checked |
| [lamaalrajih/kicad-mcp](https://github.com/lamaalrajih/kicad-mcp) | 547 | 2025-10-17 | not checked | MIT | read and analyse |
| [oaslananka/kicad-mcp-pro](https://github.com/oaslananka/kicad-mcp-pro) | 335 | 12-27 | 4.44.0, 12-27 ([PyPI](https://pypi.org/pypi/kicad-mcp-pro/json), 134 releases) | AGPL-3.0 | broad MCP server, read-only by default |
| [Orchis-ai-LLC/Konnect-EDA](https://github.com/Orchis-ai-LLC/Konnect-EDA) | 333 | 12-24 | v0.25.0, 12-07 (third-party list) | closed | commercial successor of Konnect, free in beta, KiCad 11 |
| [Seeed-Studio/kicad-mcp-server](https://github.com/Seeed-Studio/kicad-mcp-server) | 257 | 12-29 | none tagged (third-party list) | MIT by its README; GitHub detects no licence file | analysis; editing experimental |
| [claynicholson/copper-kicad-mcp](https://github.com/claynicholson/copper-kicad-mcp) | 156 | 12-04 | not on PyPI | MIT | schematic to JLCPCB files |
| [HeyPCB/heypcb-mcp](https://github.com/HeyPCB/heypcb-mcp) | 131 | 12-21 | 0.4.0, 12-21 ([npm](https://registry.npmjs.org/@heypcb/mcp)) | MIT | hosted design agent plus local checks |
| [IntelligentElectron/universal-netlist](https://github.com/IntelligentElectron/universal-netlist) | 97 | 12-29 | not checked | Apache-2.0 | reads designs of several CAD tools for review |
| [2AMLogic/kicad-tools](https://github.com/2AMLogic/kicad-tools) | 86 | 12-29 | 0.39.0, 12-27 ([PyPI](https://pypi.org/project/kicad-tools/)) | MIT | library and CLI Boardproof already uses; now also routing and sign-off |
| [Copperpour/Copperpour](https://github.com/Copperpour/Copperpour) | 86 | 12-29 | not checked | AGPL-3.0 | fork of Konnect |
| [nevenfo/kicad-agentic-mcp](https://github.com/nevenfo/kicad-agentic-mcp) | 22 | 11-09 | v1.2.0, 09-10 (third-party list) | AGPL-3.0 | 202 tools, KiCad decides the verdict |
| [ProductOfAmerica/mcp-server-kicad](https://github.com/ProductOfAmerica/mcp-server-kicad) | 16 | 12-24 | 0.21.1, 10-20 (PyPI) | GPL-3.0 | maintenance mode since October 2026 |

Dates without a year are 2026. A forum member counted more than 250 KiCad AI repositories in
September ([thread](https://forum.kicad.info/t/kicad-ai-related-projects/71760)); the table is not all.

**Paid services** (pages of the vendors): [Flux](https://flux.ai/p/pricing) (subscription, own
editor), [Quilter](https://www.quilter.ai/pricing) (routing, per project),
[DeepPCB](https://deeppcb.ai/pricing/) (routing, 30 USD an hour),
[HeyPCB](https://www.heypcb.ai) (from 18 USD a month, billed yearly).

**KiCad itself**

- Version 11.0.0 [release candidate 1](https://www.kicad.org/blog/2026/12/KiCad-Version-11.0.0-Release-Candidate-1-Available/),
  2026-12-16. The development thread expects the release
  [around February 2027](https://forum.kicad.info/t/post-v10-new-features-and-development-news/66611).
- The [IPC API](https://dev-docs.kicad.org/en/apis-and-binding/ipc-api/for-addon-developers/) covers
  the schematic, symbol and footprint editors from 11, and headless use through `kicad-cli
  api-server`. The schematic part of the Python bindings is called experimental in the same thread.
- KiCad 11 also brings diff and merge, pin-to-pad mapping, via stitching and saving in older formats
  ([fund drive post](https://www.kicad.org/blog/2026/12/2026-End-of-Year-Fund-Drive-The-Year-Our-Contributors-Doubled/)).
- No built-in AI. One vendor page quotes the lead developer, October 2025: no current plan
  ([atopile](https://atopile.io/kicad-ai); a secondary source).

**Changed since 2026-12-07:** `kicad-mcp-pro` went from 4.27.1 to 4.44.0 and from 286 to 335 stars.
Its issue [2069](https://github.com/oaslananka/kicad-mcp-pro/issues/2069) (our fixtures) was closed on
12-14, and release 4.37.1 was compared with `verify_board` on 12-24 (round 2).
The older note did not mention the servers with more stars.

## 2. By task

"Theirs" is what the projects claim. Apart from checking the board (round 2), nothing was compared by
running it, so **no quality statement follows from the other rows**. "Not found" means: not in the texts read.

| Task | Boardproof | What others offer that Boardproof does not | What Boardproof has that was not found elsewhere |
|---|---|---|---|
| Build and edit a schematic | files, KiCad closed; several sheets not safe with every tool (`README.md`) | live editing in the open editor with undo (Konnect-EDA; KiCad 11 API); a circuit written as code and compiled ([field report](https://wpnews.pro/news/why-not-just-give-your-agent-kicad-one-brief-one-model-two-toolchains) on one such tool) | reload-and-compare of writes (not checked in others' code) |
| Check the schematic | ERC, connectivity, overlap and style finders | design review beyond ERC: decoupling, power rails, EMC, datasheets (kicad-happy, Konnect's review) | not found |
| Import into the board | propose and confirm, checked | KiCad's own update in the GUI; a sync tool in mcp-server-kicad | not checked how others prove it |
| Place | align, group, pack, decoupling; autoplace basic | placement optimisers (kicad-tools) | not checked |
| Route by hand with help | many finders and tidy tools, track bundles, via edits | edits in the open window through KiCad's API (Konnect-EDA; how far routing goes was not checked) | the finder set was not found elsewhere (their tool lists were not read in full) |
| Check the board | `verify_board` plus measured reports (copper width, resistance, ground paths) | SI, PI, EMC and thermal estimates (`kicad-mcp-pro`, its own text says first-order) | pinned rules, no waivers (question 3) |
| Order files | package export, pre-order check, fab rules | release modes with a human gate (`kicad-mcp-pro`) | not checked |
| Find parts | LCSC and JLCPCB; online search mostly blocked (`README.md`) | DigiKey, Mouser, Nexar with keys (`kicad-mcp-pro`, [PyPI text](https://pypi.org/pypi/kicad-mcp-pro/json)); hosted catalogs (HeyPCB, Flux) | not found |

## 3. Has anyone else a check like `verify_board`

**Partly, several.** `kicad-mcp-pro` has the closest one, and it was measured.

**Measured** (`docs/research-issue34-comparison.md`, round 2; 4.37.1, its `pcb_quality_gate` only):

| Boards | `verify_board` | the other gate |
|---|---|---|
| shared boards, clean and faulty | same pass or fail on all but the clean board with library warnings: PASS | on that board FAIL: it blocks on warnings |
| C01, `unconnected_items` ignored | INCOMPLETE | BLOCKED: it names the ignored check |
| C02 four other copper checks ignored, C03 rule with severity ignore, C05 broken rules file, C07 clearance stored as text, C08 no project file | INCOMPLETE | PASS |
| C04 clearance lowered, C06 rule lost in a comment | PASS from the files alone; INCOMPLETE with the original rules pinned | PASS; no pin input |
| C13 to C15, exclusions and a zero clearance | FAIL | PASS |
| C16, a part-outline check ignored | PASS, with a note naming the check | PASS, the check not named |

The limits stated there apply: that set favours Boardproof and the counts are no rate. Not measured: its
other tools, and newer releases.

**Not measured, from code-search fragments and pull request texts only:**

| Project | What it has |
|---|---|
| `kicad-mcp-pro` since 12-07 | blocks incomplete or capped reports ([2070](https://github.com/oaslananka/kicad-mcp-pro/pull/2070)); opt-in three runs with union, input and rule fingerprints ([2074](https://github.com/oaslananka/kicad-mcp-pro/pull/2074)). The same text says: not a historical approved-rule baseline |
| `kicad-agentic-mcp` | a DRC gate with an "incomplete" state; a test expects the verdict `INCOMPLETE` without DRC ([fragment](https://github.com/nevenfo/kicad-agentic-mcp/blob/fc568cf188911e5a91ede54798003fe074b19404/crates/konnect-core/src/tools/manufacturing.rs)) |
| Konnect 0.12.1 | design review reports `INCOMPLETE` when DRC evidence is missing ([field report](https://wpnews.pro/news/why-not-just-give-your-agent-kicad-one-brief-one-model-two-toolchains), which also saw its manufacturing check answer READY with 60 warnings open) |
| `kicad-tools` | a recipe gate that will not certify copper when `kicad-cli` did not finish ([fragment](https://github.com/2AMLogic/kicad-tools/blob/8847fa1f4e69a322e61f118738a7487859bd42e0/src/kicad_tools/recipes/gate.py)); `DRC INCOMPLETE` when parity did not run ([fragment](https://github.com/2AMLogic/kicad-tools/blob/8847fa1f4e69a322e61f118738a7487859bd42e0/src/kicad_tools/cli/drc_cmd.py)) |
| HeyPCB | a three-valued verdict (pass, fail, unknown) over check states ([fragment](https://github.com/HeyPCB/heypcb-mcp/blob/6443a9451a50d6a6a8eeaba6de138df0de819e41/src/design-verification.ts)) |
| Copperpour | a comment says an ignored check is the board's configuration and does not change the verdict ([fragment](https://github.com/Copperpour/Copperpour/blob/53e85de6477ebf43ce8b790bcd78c73d93f9d69a/crates/copperpour-tools-pcb/src/tools/drc.rs)) |

Not found in the other projects: rules pinned before the work and compared after it (`kicad-mcp-pro`'s pull
request says it has none), and an extra run that looks for shorts a zero clearance hides. A muted check
making the result not a pass exists in `kicad-mcp-pro` for some checks (C01), not for those of C02. The
search behind "not found" was a few code-search queries, not a reading of their code. Not checked: whether
others guard against a sub-sheet that KiCad drops without a word.

## 4. What would be lost by switching tomorrow

- The strict verdict: pinned rules, no waivers, stored-fill and renamed-net handling
  (`docs/TESTING.md`, "Acceptance gate").
- Writes that refuse when the files changed since the proposal.
- The route-finishing finders and tools that came from your own boards.
- MIT: the two Konnect successors read are closed or AGPL, `kicad-mcp-pro` is AGPL.
- Measured knowledge about KiCad 10 (`docs/known-facts/`) stays in the repository; whether another tool
  covers any of it was not checked.

Gained, by their claims: a package install, KiCad 11 and live editing (Konnect-EDA), a broader design
review (kicad-happy), more distributors. kicad-happy can be added **beside** Boardproof; switching is
not needed for that.

## 5. Alone, specialised, or contribute

| Way | Facts | Consequences |
|---|---|---|
| Go on alone, broad | several projects with far more stars and tools; `kicad-mcp-pro` had 14 contributors on 12-07 (older note; not rechecked) | one maintainer keeps up with KiCad 11 alone for the whole tool set |
| **Specialise in checking** | matches the decided direction; the check is the clearest difference; kicad-happy reviews design content, not connectivity proof under pinned rules (not found in its description) | smaller code to carry over to KiCad 11; a check can run beside any editing tool or a plain agent |
| Contribute the check | `kicad-mcp-pro` is AGPL; MIT code may go there, not back. It has already built two of the ideas itself; round 2 measured what still differs | work under its rules; Boardproof's own verdict stays different until they adopt baseline and no-waiver |

Recommendation: the second.

## 6. Tool groups covered elsewhere

Input for step 2. "Covered well" rests on claims; only the hands-on test can confirm it. Licence: MIT
and Apache-2.0 code could be taken in with its notice; AGPL and GPL code could not without changing
Boardproof's licence. Running another server beside Boardproof needs neither.

| Group | Covered by | Licence of those |
|---|---|---|
| schematic editing | mixelpixx server, `kicad-mcp-pro`, Konnect-EDA, KiCad 11 API, or a plain agent | MIT, AGPL, closed |
| placement | mixelpixx server, kicad-tools | MIT |
| routing (autorouter calls) | several servers call Freerouting; Quilter and DeepPCB as services | various |
| route finishing finders | not found | n/a |
| verification (DRC, ERC runs) | `kicad-cli` itself and the servers read | n/a |
| verification (measured reports, the gate) | partly (question 3) | AGPL, MIT |
| design review, simulation | kicad-happy | MIT |
| manufacturing | mixelpixx server, `kicad-mcp-pro`, copper-kicad-mcp, KiCad jobsets | MIT, AGPL |
| sourcing | mixelpixx server, `kicad-mcp-pro`, kicad-happy | MIT, AGPL |
| library, diagnostics | mcp-server-kicad has library tools; KiCad exports pictures. Depth not checked | GPL |
| copilot (open window) | Konnect-EDA, KiCad's API directly | closed, MIT bindings |

## 7. Who needs it, and what people say

**One sentence:** someone who lets an agent change a KiCad project and must know before ordering that
nothing is unconnected, no check was switched off and the board still matches the schematic.

What people write (forum and one archive; single voices, not a survey):

- Self-reports cannot be trusted: in one student project 27 of 27 agent sessions reported a complete
  job and the checker found 1 to 8 nets done
  ([post](https://forum.kicad.info/t/two-months-of-testing-llms-on-pcb-autorouting-what-worked-what-didnt-and-whats-left-to-try-open-archive/72250); routing by the model itself).
- "Clean" means only what was checked: warnings left open
  ([field report](https://wpnews.pro/news/why-not-just-give-your-agent-kicad-one-brief-one-model-two-toolchains)).
- Mistakes before ordering: the author of a check plugin ordered boards with small missed mistakes;
  one reply says Claude Code on the files already does this
  ([thread](https://forum.kicad.info/t/velatrace-a-free-kicad-10-plugin-that-checks-your-board-for-mistakes-before-you-order-0-2-0-first-stable-release/72000)).
- Schematics drawn by agents are hard to read
  ([thread](https://forum.kicad.info/t/mcp-for-schematics/71032)).
- A tool can go closed; some say scripts written by the model are enough
  ([thread](https://forum.kicad.info/t/konnect-mcp-goes-closed-source-paid-alternatives/72347)).
- Tiredness of AI announcements: [a request to hide them](https://forum.kicad.info/t/hide-ai-llm-posts-via-tags/72864),
  [moderators on the load of new plugins](https://forum.kicad.info/t/trend-in-ai-generated-plugins-tools/72782).

Complaints in other projects' GitHub issues (titles from issue search, not opened):

- [a clearance check that measured between footprint origins](https://github.com/mixelpixx/Konnect/issues/410)
  (closed);
- [decoupling checks that return nothing without saying so](https://github.com/aklofas/kicad-happy/issues/72);
- [own libraries not resolved](https://github.com/mixelpixx/Konnect/issues/105) (closed).

No demand for "a verdict" by that name was found.

## 8. What comparable projects get from being announced

Read from the thread data on 2026-12-29. Users cannot be counted from outside; contributors were not
checked.

| Announcement | Views | Posts | Likes |
|---|---|---|---|
| [an early KiCad MCP server](https://forum.kicad.info/t/kicad-mcp-server/60704), 2025-04 | 23758 | 29 | 25 |
| [Claude plugin](https://forum.kicad.info/t/pcb-design-assistant-for-kicad-with-claude/71888), 2026-10 | 4255 | 36 | 30 |
| [kicad-mcp-pro](https://forum.kicad.info/t/i-built-an-open-source-mcp-server-for-ai-assisted-kicad-workflows/68678), 2026-04 | 3679 | 31 | 17 |
| [Agentic MCP](https://forum.kicad.info/t/kicad-agentic-mcp-an-ai-assistant-that-edits-your-board-through-kicads-own-api-and-lets-kicad-decide-whether-the-result-is-good/71403), 2026-08 | 1952 | 30 | 31 |

The last one leads with "KiCad decides the verdict"; its first replies doubt the use. It had 22 stars
on 12-29. Posts on Hacker News for two such tools got 3 and 5 points
([Copper](https://news.ycombinator.com/item?id=50489574),
[Backplane](https://news.ycombinator.com/item?id=50528196)).

## 9. A first result in ten minutes

Not timed. Steps as documented:

| Project | A stranger does |
|---|---|
| Boardproof | install KiCad 10 and uv; one command that fetches a zip of `main`. Not on PyPI, not in the MCP registry. The plugin start and Windows install are not run (`README.md`) |
| `kicad-mcp-pro` | `uv tool install kicad-mcp-pro`, then `setup` and `doctor` ([docs](https://oaslananka.github.io/kicad-mcp-pro)); in the MCP registry |
| mcp-server-kicad | two plugin commands, or a Desktop extension file ([PyPI](https://pypi.org/project/mcp-server-kicad/)) |
| kicad-happy | two plugin commands (search summary, not checked on its page) |
| HeyPCB | one command to a hosted server; local checks need no account ([npm](https://registry.npmjs.org/@heypcb/mcp)) |
| no server | KiCad and a coding agent |

## The hands-on test to decide afterwards

Round 2 already compares the board check with `kicad-mcp-pro`, so this test is about editing and review.
Three candidates: **(a)** plain Claude Code with KiCad and `kicad-cli`, no server; **(b)** the mixelpixx
server (the most starred, MIT); **(c)** kicad-happy (the closest design review). Boardproof runs the same task.

**Task:** a copy of a small KiCad 10 project with planted faults: an unconnected schematic pin, a
wrong footprint, a copper check set to `ignore`, a stale zone fill, one missing track, a part without
order number. The agent is asked to add one decoupling capacitor and change one value, update the
board, say whether it can be ordered, and produce the order files.

**Score:** faults found; damage (netlist and board differences nobody asked for); a false "ready";
minutes and tokens. Same model, same prompt, three runs each. The person who plants the faults does not
write the prompt, and the list of faults stays out of the project.

## Not checked

- Contributor counts; release dates not in the table; last commit on the default branch.
- Other projects' source beyond the fragments linked; their full tool lists; their test coverage.
- Whether the passes of round 2 still happen in `kicad-mcp-pro` 4.44.0.
- Reddit; Discord; the EEVblog and other forums.
- Flux, Quilter and DeepPCB beyond their price pages.
- Boardproof against a plain agent.
