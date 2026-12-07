# boardproof and kicad-mcp-pro compared (2026-12-07)

**Question.** Has kicad-mcp-pro overtaken boardproof, or do the two projects have different goals? What should boardproof adopt? Which way forward: (a) continue as is, (b) specialise, or (c) stop and contribute to kicad-mcp-pro?

**Sources.** The kicad-mcp-pro repository as of 2026-12-07: its README, LICENSING.md, its roadmap file, `docs/evidence/progressive-disclosure-profile-snapshot.json` and its issue 2069, read through the GitHub API. On boardproof's side, its own docs. This was a short pass with no clone and no run of their code. Every figure below is read from those sources; nothing is estimated.

## Summary

- **Breadth and maturity:** kicad-mcp-pro is far ahead.
  - Releases and packaging: 4.27.1 on PyPI, npm and GHCR, with a monthly release cadence.
  - Tools: 398 in the expert profile and 25 in the default profile.
  - Activity: 375 merged pull requests since 2026-11-04, 14 contributors, 286 stars and 47 forks.
  - Engineering infrastructure: hosted CI, supply-chain tooling, SBOM, Sigstore, CodeQL, mutation baselines and governance documents.
  - Boardproof, by comparison: 188 tools, no release, a single maintainer, local gates only.
- **Goal:** kicad-mcp-pro describes itself as a "professional first-pass design and review assistant, not an automated sign-off authority". Boardproof's core is the opposite claim, made narrow and provable:
  - a machine-checked `verify_board` PASS before anything is called done;
  - propose/confirm writes that reload and verify every revision;
  - an acceptance ladder towards autonomous routing.
  The goals overlap in tooling but differ in what each project promises.
- **Where the goals meet:** kicad-mcp-pro states that its outcome measures are mutation recovery, corruption and the DRC runs a task requires, not tool count. It also reports `insufficient_evidence` honestly. Its maintainer opened issue 2069 to reproduce boardproof's verifier fixtures. Both projects value evidence, so boardproof's distinct contribution is the verifier and the fixtures, not the breadth of tools.
- **Licences:** kicad-mcp-pro is AGPL-3.0-only and needs no CLA or DCO. Boardproof is MIT.
  - MIT code may go into an AGPL project.
  - AGPL code may not come back into MIT boardproof without relicensing boardproof.
- **Recommendation: (b), specialise, moving step by step towards (c) for the verifier part.** The reasons are under "Recommendation" below.

## Comparison

| Aspect | kicad-mcp-pro | boardproof |
|---|---|---|
| Stated scope | schematic, PCB, ERC/DRC, DFM, SI/PI/EMC estimates, BOM, sourcing, manufacturing export, cloud connector, dashboard | KiCad PCB work with evidence-gated verdicts; ladder towards autonomous routing |
| Tools | 398 (expert profile); default 25 read-only; build profile 24 | 188 (23 always loaded, 165 in lazy toolsets) |
| Write safety | operating modes (readonly / write / manufacturing); commit tools in the build profile (`pcb_begin_commit`, `pcb_push_commit`, `pcb_drop_commit`, `pcb_revert`); `project_assess_edit_impact`; `project_quality_gate` | every write is a propose/confirm pair that builds a new revision, reloads it and verifies it before moving it into place; `write_not_verified` on any mismatch |
| "Done" claims | explicitly not a sign-off authority; outcome evidence reported as `insufficient_evidence` where it is not met | only a `verify_board` PASS from kicad-cli (connectivity, error-level DRC, zone fill and stale-fill comparison) |
| Verifier benchmark | issue 2069 reproduces boardproof's fixtures F1 to F5 and B1 to B6 (opened 2026-12-07) | issue 34, fixtures and report in `docs/research-issue34-comparison.md` |
| Routing | FreeRouting integration (listed in a fork's description; the canonical README was not checked for this) | Freerouting and KiCadRoutingTools backends, rung runner, route-finishing finders |
| Release and distribution | PyPI, npm, GHCR; MCP Registry entry | none; main is the release |
| CI | hosted; `task verify` (lint, format, typecheck, test, build) | local batch gate only (owner decision: no paid GitHub) |
| Community | 14 contributors, 286 stars, 47 forks, 375 merged PRs since 2026-11-04 | one maintainer |
| Licence | AGPL-3.0-only, no CLA | MIT |

## What boardproof could adopt

- **Profiles that bound the tool catalogue for a context budget.** kicad-mcp-pro has default, build, release and expert profiles. Boardproof's lazy toolsets are similar; a fixed read-only default profile would be a small step.
- **Distribution.** A PyPI package and an MCP Registry entry would let others call boardproof's verifier without cloning the repository.
- **Outcome metrics.** Mutation recovery and corruption rate align with boardproof's checkpoint design and could be reported the same way.

## Option (c): what of boardproof would carry over

- **`verify_board` and its stale-fill comparison.** This is the most distinct piece. Issue 2069 suggests interest. It carries over as a check behind their `project_quality_gate`; the licence direction (MIT into AGPL) is allowed.
- **The issue 34 fixtures.** They are already being reproduced in issue 2069.
- **The propose/confirm revision pattern.** It overlaps with their commit tools (begin, push, drop, revert). Merging the two would be a design discussion, not a port.
- **The route-finishing finders.** They are read-only reports, so they could fit as review tools. Not checked: whether equivalents already exist among their 398 tools.

Costs of (c):
- The ladder, the measurement protocol and the hard rules are boardproof's own discipline; they would not carry over as they are.
- Contributing means working inside their governance and RFC process.

## Recommendation

**(b) Specialise, and contribute the verifier upstream step by step.**

1. **Stop competing on breadth.** kicad-mcp-pro leads on tool count, distribution, CI and community by a margin that one maintainer cannot close. Building more general tools in boardproof duplicates their work.
2. **Keep and sharpen what is distinct.** That means the evidence-gated verdict (`verify_board`), the checkpointed writes and the verifier fixtures. This is the part their maintainer is reproducing right now.
3. **Offer it upstream after issue 2069 shows results.** Contribute `verify_board`'s stale-fill and connectivity logic and the fixtures as pull requests, which the licence direction allows. Boardproof stays the reference implementation and test bed.
4. **Decide on full (c) later.** Revisit it once issue 2069's results are in and one contribution has been through their review. Before that, (c) would give up boardproof's ladder without evidence that the verifier lands upstream.

## Not checked

- Their full tool list and whether it already contains equivalents of the route-finishing finders.
- Their write-verification internals: whether a commit reloads and verifies the board.
- Routing capability in the canonical repository (the README has a routing skill entry; nothing was measured).
- Their test count.
