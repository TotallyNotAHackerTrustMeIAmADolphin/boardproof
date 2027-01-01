"""Routing toolset: track/via placement and a
Freerouting-backed autorouting proposal/confirm checkpoint.

See archived backlog "Phase 4 -- Routing" (P4-01, P4-02) and docs/ARCHITECTURE.md's
"Human-in-the-loop" section -- Freerouting output is a **proposal**,
never committed directly, per the dry-run+revision-token pattern (the
first tool in this codebase to actually implement that pattern for a
real "require a human checkpoint" case, rather than just describing it
-- see docs/ARCHITECTURE.md's 2026-09-02 status-honesty note).

Freerouting is GPLv3 -- invoked only as a local subprocess
(java -jar freerouting.jar), never imported as a library, same
arm's-length pattern already used for kicad-cli and easyeda2kicad.
Every run passes `-da` to disable its usage analytics
(`api.freerouting.app`); the version check Freerouting 2.5.0 also makes against
`api.github.com/repos/freerouting/freerouting/releases/latest` is refused by a
closed proxy port (`offline_jvm`, issue 766).

**Since build ticket 46 (2026-10-20) the DSN and the SES go through KiCad itself:**
`pcbnew.ExportSpecctraDSN` and `pcbnew.ImportSpecctraSES`, run in KiCad's bundled
Python (`routers/pcbnew_specctra.py`) on scratch copies, and the routed copy's new
copper reaches the board as a delta (`route_delta`) through the write layer's verified
save (`_apply_specs`). Our `kicad_tools` DSN export, its text patches, our SES parser,
the `board_origin` mapping and the y convention are gone. Bugs #1-#6 below describe
that removed path and stay as history: on rung 2 its DSN put 36 of 247 pin entries in the
wrong place (rotated and back-side footprints mirrored), KiCad's places all of them
(`tests/test_pcbnew_specctra.py`).

Two real bugs were found and worked around while building this against
a real Freerouting 2.3.0 run (verified end-to-end: DSN export -> real
Freerouting subprocess -> SES import -> add_trace/add_via -> real
kicad-cli DRC, going from 9 violations down to the 3 pre-existing,
unrelated ones on the simple_led fixture):

1. kicad_tools.export.ses.SESToKiCadImporter's wire/via parser
   (_parse_wire/_parse_via) requires each (wire ...)/(via ...) element
   to contain its own inline `(net NAME)` child, per its docstring
   example. Real Freerouting 2.3.0 output instead nests wires/vias
   *structurally* inside `(net NAME (wire ...) (wire ...))` blocks with
   no inline net tag at all -- so every wire/via was silently dropped
   (0 parsed despite real routed nets in the file). Worked around here
   with `_annotate_ses_wires_with_nets`, which rewrites the SES text to
   inject the inline `(net NAME)` tag the upstream parser expects,
   before handing it to `SESToKiCadImporter`. Candidate for an upstream
   PR per docs/ARCHITECTURE.md's kicad-tools contribution policy -- not
   filed yet.
2. `SESToKiCadImporter.merge_into`'s own coordinate/width conversion is
   off by exactly 10x (doesn't fully account for the SES
   `(resolution um 10)` sub-grid factor -- divides by 1000 where the
   correct factor is `resolution * 1000`). Rather than patch that
   S-expression-merge internals further, this module bypasses
   `merge_into` entirely: once wires/vias parse correctly (fix #1
   above), their points are converted to mm ourselves
   (`raw / (resolution * 1000)`) and applied via `kicad_tools.schema.
   PCB.add_trace`/`add_via` directly -- APIs already well-tested
   elsewhere in this codebase.
3. (Not a kicad_tools bug, a calling-convention gotcha worth recording
   loudly since it cost real debugging time): `PCB.add_trace`/`add_via`
   expect **board-local** coordinates -- the same frame as
   `Footprint.position` (which subtracts `board.board_origin` from the
   raw absolute page position stored in the file) -- not the absolute
   page coordinates that both the DSN export and the SES route data use.
   Every coordinate from the Freerouting pipeline must have
   `board.board_origin` subtracted before being passed to `add_trace`/
   `add_via`, or every track lands `board_origin` mm away from the pads
   it's meant to connect to (which KiCad's real DRC correctly flags as
   "track has unconnected end" -- this is exactly what happened before
   the fix was found, going from 9 violations down to 3 once corrected).

A fourth, minor discrepancy (not fixed, reported honestly in
tests/test_routing_toolset.py rather than papered over): after a
confirmed route where the real `kicad-cli` DRC reports 0 unconnected
items, `kicad_tools.schema.PCB.get_ratsnest()` sometimes still reports the same nets as unrouted -- an apparent
floating-point-tolerance mismatch internal to kicad_tools' own
connectivity computation, distinct from bugs #1/#2 above. Since this
project treats `kicad-cli`'s real DRC as the authoritative signal
(docs/ARCHITECTURE.md), not kicad_tools' internal ratsnest, `confirm_route`
already reports the real DRC result directly -- callers should trust
that over a later ratsnest of the same board. Not
investigated further or filed upstream -- P4-02 was already flagged in
archived backlog as the hardest part of this phase; two confirmed, worked-
around bugs was enough for one session's budget.

----------------------------------------------------------------------
P4-03/P4-04 session (2026-09-04): the real reason autorouting quality
was bad, found by inspecting the actual exported bytes
----------------------------------------------------------------------

The standing conclusion going into this ticket was "Freerouting's
routing QUALITY on the golden-path board is inherently poor" -- two
clean runs had produced real shorts, 35-36 DRC violations, and **zero
vias** in Freerouting's own SES output. Zero vias on a two-layer board
with crossing nets was the smell that turned out to be a real bug, not
an autorouting-quality limit:

5. **`kicad_tools.export.dsn.KiCadToDSNExporter` reads the reference
   designator only from `(fp_text reference ...)`**, the KiCad 7-era
   spelling. Every KiCad 8/9/10 board -- including every board this
   project generates via `PCB.from_schematic()` -- stores it as
   `(property "Reference" "U1" ...)` instead, so `_extract_footprints`
   falls through to its `ref = "?"` default for **every** footprint.
   That poisons the whole DSN: `_generate_placement` emits
   `(place ? ...)` for all of them, and `_generate_network` emits pin
   references as `f"{fp.reference}-{pad.number}"`, i.e. `?-1`, `?-2`,
   ... So on the golden-path board the exported netlist read:

       (net GND  (pins ?-2 ?-2 ?-2 ?-21 ?-3 ?-3))
       (net VCC  (pins ?-1 ?-1 ?-1 ?-4))
       (net "Net-(D1-K)" (pins ?-1 ?-2))

   -- the same token `?-1` belongs to VCC *and* `Net-(D1-K)` *and*
   `unconnected-(U1-PA2-Pad1)`, and GND lists `?-2` three times. Given a
   netlist where one pin is a member of three different nets,
   Freerouting produced exactly what you would expect: tracks crossing
   between nets, i.e. the "real shorts" the previous session correctly
   observed but attributed to autorouter quality.

   Why this was missed until now: `tests/fixtures/simple_led.kicad_pcb`
   is a hand-written KiCad-7-style fixture that *does* use
   `(fp_text reference ...)`, so it exported correctly and P4-02's
   end-to-end verification genuinely passed. The bug only bites real,
   modern boards -- which is to say every board a user would actually
   bring to this tool.

   Worked around by `_repair_dsn_footprint_references`, which fills in
   `FootprintInfo.reference` from `(property "Reference" ...)` -- keyed
   by footprint uuid, using kicad_tools' own already-parsed S-expression
   tree, not a text edit of the `.kicad_pcb` -- between `_load()` and
   `export()`. Upstream-PR candidate (the real fix is for
   `_extract_footprints` to read both spellings), not filed yet.

   Measured effect on the golden-path board, three real Freerouting
   2.3.0 runs, all else identical:
     - as-exported:            1 via,  33 unrouted / 12 violations (72s)
     - reference designators repaired: 5 vias, 3 unrouted / 12 violations (7s)
   and after applying, real `kicad-cli` DRC went from 35-36 violations
   **with real shorts** to **5 violations, 0 shorts, 3 unconnected**.

6. **Every layer is emitted with `(index 0)`** -- `_generate_structure`
   hardcodes the string rather than enumerating, so F.Cu and B.Cu both
   claim stack index 0. This *is* a real defect and is fixed here by
   `_fix_dsn_layer_indices`, but it must be reported honestly: it was
   the first hypothesis for the zero-vias symptom and it turned out
   **not to be load-bearing**. Isolated by running Freerouting against a
   DSN with the reference designators repaired but the indices left
   wrong: byte-identical outcome (3 unrouted / 12 violations, 5 vias) to
   the fully-fixed DSN. Freerouting derives layer order from the order
   of the `(layer ...)` declarations, not from the `index` property. The
   index is corrected anyway because an incorrect DSN is worth fixing on
   its own terms and other Specctra consumers may not be as forgiving --
   not because it changed this board's result.

Two further real findings from the same session, both load-bearing for
the P4-03 retry loop's design rather than bugs:

7. **Freerouting's own violation score anti-correlates with real KiCad
   DRC.** Its self-reported best configuration on this board
   (`width 0.20mm`: "1 unrouted and 12 violations") produced **27** real
   DRC violations including **2 real shorts**, while its self-reported
   worse configuration (`width 0.25mm`: "3 unrouted and 12 violations")
   produced 5 violations and no shorts. So the retry loop scores every
   attempt on a real `kicad-cli` DRC run against a throwaway copy of the
   board -- never on Freerouting's own log -- and keeps the best attempt
   by that measure, not the last one. Its log is still parsed, but only
   for signals it is authoritative about (its own plateau, layers it
   ignored).

8. **Freerouting 2.3.0 has no partial/selective routing mode.**
   Confirmed by running `-help` rather than assuming: the entire CLI is
   `-de -di -dr -do -mp -l -mt -us -hr -is -h`. There is no "route only
   these nets" option and no via-count limit option. So P4-03's retry
   step is necessarily a full re-route with adjusted global parameters,
   which is the fallback its acceptance criteria explicitly allow.

----------------------------------------------------------------------
P4-05 (2026-09-11): KiCadRoutingTools as a second backend
----------------------------------------------------------------------

`propose_route_with_retry(backend="kicad_routing_tools")` routes through
`drandyhaas/KiCadRoutingTools` (MIT, ~50x faster than Freerouting, reads
and writes `.kicad_pcb` directly -- no DSN/SES, so none of bugs #1-#6
above apply to it). The backend lives in
`boardproof.routers.kicad_routing_tools`; this module owns what is shared
between the two backends and must stay uniform: the dry-run +
revision-token checkpoint, the real-`kicad-cli`-DRC scorer
(`_route_score`, never a router's own log), the diagnosis categories, the
trial-copy discipline, and `confirm_route`'s apply path through
`kicad_tools.PCB.add_trace`/`add_via` (KRT's written file is never copied
over the caller's board; its added copper is diffed out via
`route_delta` and re-applied as specs).

Findings while landing it, all measured with real `kicad-cli` DRC against
the board's ORIGINAL project rules (full numbers in the backend module's
docstring):

9. `--clearance` does NOT close the evaluation's clearance gap -- KRT's
   per-net rescue pass descends below it exactly as it descended below the
   netclass (8 clearance violations either way). A generated
   `--fab-overrides` file pinning the board's own effective rules as the
   fab floor does: 0 violations. So `escalation="board"` always pins that
   floor. The honest cost on the golden board is 3 open nets (2 with a
   finer grid) instead of rule-breaking copper -- the same wall
   Freerouting hits, see docs/ARCHITECTURE.md's meta-finding.
10. `--no-fix-drc-settings` does not stop KRT rewriting the output's
   sibling `.kicad_pro` (its "In-run DRC floors (#650)" pass lowers
   `rules.min_hole_clearance` regardless). Every attempt therefore copies
   the ORIGINAL `.kicad_pro` back beside the routed trial before anything
   reads it -- and the real DRC that scores the attempt runs on a
   separate trial copy that received the delta through `kicad_tools`, so
   what is graded is exactly what `confirm_route` will apply.
11. `--escalation off` leaves a dangling via from an abandoned rescue
   (`via_dangling`, 1 violation on the golden board). No special
   handling: real DRC reports it and the scorer counts it.
12. **`kicad-cli pcb drc`'s `clearance` count is not deterministic on an
   identical file** (KiCad 10.0 on this machine): three consecutive runs
   on the same confirmed board gave 61 / 59 / 64 violations, every other
   category byte-identical (annular_width 5, drill_out_of_range 5,
   hole_clearance 3, track_width 24, via_diameter 5) and only `clearance`
   moving (19 / 17 / 22). That is what the evaluation's "65" vs this
   session's "55"/"59" on the same KRT output are, and why a trial-copy
   DRC and the post-confirm DRC of the same specs can differ by a few
   clearance items. A board with zero clearance violations (the `board`
   policy's result here) is stable. Consequences: the scorer still ranks
   shorts and unconnected first, where the signal is stable; no test pins
   an exact non-zero clearance count; and P4-03's historical "5
   violations" for Freerouting should be read as "about 5".

----------------------------------------------------------------------
P4-06 (2026-09-12): pre-existing filled copper zones are invisible to
KiCadRoutingTools -- confirmed the hard way, on a real board
----------------------------------------------------------------------

Routing a real board (7 real filled zones from P3-07's pour work,
already on the board) through `kicad_routing_tools` produced a proposal
with 12 real shorts, including one power rail shorted directly to
another -- correctly declined at the checkpoint, never applied. Root-
caused by reading the real obstacle and export code, then
reproducing it directly (not assumed):

13. **KiCadRoutingTools' router never sees filled zone copper as terrain
   to avoid for a foreign net.** Its
   `obstacle_map.build_base_obstacle_map` -- the function that decides
   which grid cells its A* router may not enter -- stamps BGA exclusion
   boxes, other nets' existing segments/vias/pads, board-edge clearance,
   KiCad native `(zone (keepout ...))` rule areas, and drill-hole
   clearance; a copper-POUR `Zone`'s fill polygon is never one of them.
   KRT's own `docs/routing-architecture.md` independently confirms this
   -- it lists the identical 7 obstacle types the code builds and
   likewise omits copper pours. Every other place KRT touches
   `pcb_data.zones` is connectivity bookkeeping for the zone's OWN net
   (`routing_common.filter_already_routed`, `check_connected`) or a soft
   steering cost near a zone's edge (`plane_fragility`), never a hard
   block for a different net. For the Freerouting path KiCad's own
   exporter sends a zone's outline as a `(plane ...)`, not its stored
   fill; whether Freerouting keeps clear of a stored fill is not measured.
14. **Reproduced directly** (not just read): a 3-pad fixture
   (`tests/fixtures/zone_obstacle/`, built from `simple_led.kicad_pcb`
   plus a real `kicad_tools.zones.ZoneGenerator` GND pour straddling the
   direct path between two LED_ANODE pads, filled for real via
   `kicad-cli pcb drc --refill-zones --save-board` -- never a hand-
   edited file) routed through KRT (`--escalation board`) produced a
   LED_ANODE track AND via landing with **0.0mm actual clearance**
   against the GND zone, confirmed by real `kicad-cli pcb drc` against
   the board's own 0.3mm zone-clearance rule. Same failure shape as
   a real board's 12 shorts, on a fixture two orders of magnitude smaller.
15. **The guard**: `propose_route_with_retry` now refuses up front
   (`status: incomplete`, naming every filled zone) whenever the board
   has any pre-existing filled copper-pour zone, for EITHER backend --
   see `_pre_existing_filled_zone_report`. `acknowledge_unmodeled_zone_
   risk=True` is the explicit, loud opt-in (never silent -- the returned
   result always carries `zone_obstacle_warning` once acknowledged).
   This is an upstream-PR candidate against KiCadRoutingTools (its
   signal obstacle map should treat other nets' zone fill the way it
   already treats keepout rule areas), not filed yet, per this project's
   policy of reporting a finding before forking anything.

----------------------------------------------------------------------
P4-09 (2026-09-13): a bare `.kicad_pcb` trial copy silently drops
per-netclass clearance -- confirmed, and now fixed (the hang/thrashing
half of P4-09 stays open, see archived backlog)
----------------------------------------------------------------------

Chasing a real full-board routing hang on a real board, `_trial_copy`
(used for both the KRT input and every post-route DRC-scoring copy) was
found to copy only `.kicad_pcb`/`.kicad_pro`/`.kicad_prl`, not
`.kicad_dru`/`fp-lib-table`/`sym-lib-table`. KRT's own CLI prints a real
warning for a project file it can't fully resolve ("NO .kicad_pro NEXT
TO ... resolves clearances from the STOCK netclass") that had been read
as advisory noise, not acted on.

16. **Confirmed as a real correctness gap, not cosmetic.** Routing the
   same real board twice from identical input: once against the old
   partial trial copy (KRT finished fast, "clean-looking" DRC), once
   with the board's real `.kicad_pro`/`.kicad_dru` genuinely alongside
   it. Real `kicad-cli pcb drc` -- which always grades against the true
   project rules regardless of what KRT itself saw while routing --
   found **18 real `clearance` violations** in the first case, all on
   the board's wider-clearance `Power_20A` netclass (0.5mm declared,
   as little as 0.2mm delivered), invisible to the "clean-looking"
   partial-sibling run.
17. **The fix**: `_trial_copy` now copies `.kicad_dru` alongside the
   existing `.kicad_pro`/`.kicad_prl` (all four share the board's own
   basename, so a `with_suffix` loop covers them), plus `fp-lib-table`/
   `sym-lib-table` (fixed filenames in the project directory, not
   suffix-derived -- copied separately). One shared helper, so the fix
   applies uniformly to every KRT invocation and every DRC-scoring trial
   copy this module makes.
18. **What this fix does NOT claim to solve**: a *separate*, still-open
   half of P4-09 -- a full-board routing attempt against a board WITH
   its real `.kicad_pro`/`.kicad_dru` present hung/thrashed for 70+
   minutes without converging (a `--nets`-scoped repair pass on the
   same real rules genuinely thrashed: nets dropping out of the
   violation list then reappearing in later rounds, net count worsening
   before being stopped). Whether more-complete rule visibility is the
   router working *harder* to satisfy a real, wider constraint
   (plausible) or a distinct KRT behavior was never root-caused. This
   fix removes the "silently wrong" failure mode; it does not by itself
   claim to remove the "doesn't converge" one -- that is exactly what a
   real re-attempt with this fix in place needs to establish.
"""

from __future__ import annotations

import copy
import functools
import glob
import hashlib
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context, MCPServer

from boardproof import programs, board_frame, board_routing_view, board_window as _board_window, bundle_pitch as _bundle_pitch, checkpoint, decoupling_copper, copper_width_compare, dangling_copper as _dangling_copper, drc_limits, guided_route as _guided_route, jog_straightening as _jog_straightening, kept_nets, kicad_cli, net_groups as _net_groups, net_propagation, pad_stitching_vias as _pad_stitching, part_move as _part_move, pin_tracks, placement_anchor, placement_quality, raw_geometry, report_nets, route_selection, rule_files, ses_copper, spec_check, track_edit as _track_edit, track_lock, track_end_snaps as _track_end_snaps, track_merge as _track_merge, track_width_edit as _track_width_edit, track_widening as _track_widening, via_edit as _via_edit, via_fill_move as _via_fill_move, via_grid as _via_grid, via_reduction as _via_reduction, write_layer, zone_add_merge as _zone_add_merge, zone_corners as _zone_corners, zone_outline_edit as _zone_outline_edit
from boardproof.routers import kicad_routing_tools as krt_backend
from boardproof.toolsets import verification

ROUTING_BACKENDS = ("freerouting", "kicad_routing_tools")

# ---------------------------------------------------------------------------
# Freerouting subprocess resolution (mirrors kicad_cli.py's house pattern:
# env var override, then PATH, then common per-platform install globs).
# ---------------------------------------------------------------------------


class FreeroutingError(RuntimeError):
    """Raised when Freerouting or a compatible JVM can't be found, or the
    autorouting subprocess fails/times out."""


class FreeroutingTimeout(FreeroutingError):
    """The Freerouting subprocess exceeded its timeout. Raised only for a real timeout;
    carries the configured `timeout` and the measured `elapsed_s`."""

    timeout: float | None = None
    elapsed_s: float | None = None


_JAVA_CANDIDATE_GLOBS: dict[str, list[str]] = {
    "win32": [
        "C:/Program Files/Eclipse Adoptium/jre-25*/bin/java.exe",
        "C:/Program Files/Eclipse Adoptium/jdk-25*/bin/java.exe",
        "C:/Program Files/Eclipse Adoptium/jre-*/bin/java.exe",
        "C:/Program Files/Eclipse Adoptium/jdk-*/bin/java.exe",
        "C:/Program Files/Java/jdk-*/bin/java.exe",
    ],
    "darwin": ["/Library/Java/JavaVirtualMachines/*/Contents/Home/bin/java"],
}


# Freerouting 2.5.0 is compiled for Java 25 (class file version 69); JRE 21 is known NOT enough.
MIN_JAVA_MAJOR = 25
_JAVA_VERSION_RE = re.compile(r'version "(\d+)(?:\.(\d+))?')
_JAVA_NAME = "java.exe" if sys.platform == "win32" else "java"  # tests point it at a fake script
_JAVA_FOUND: dict[str, tuple[str, int | None]] = {}  # str(java path) -> (source, major) of the last find_java


def _java_tools_roots() -> list[Path]:
    """The tools folder (`<root>/.tools`) of this checkout. Never one of the folder the server starts in: what is
    found there is run, and that folder may be someone else's project (issue 906)."""
    return [krt_backend.REPO_ROOT]


def java_major_version(java: Path) -> int | None:
    """Major version from `java -version` (printed on stderr: `openjdk version "25.0.5"`,
    old style `"1.8.0_312"` is 8), or None if it cannot be run or read."""
    try:
        # Same confinement as every Freerouting JVM call: no hsperfdata_<user> in the OS temp folder.
        with freerouting_sandbox() as sandbox:
            proc = subprocess.run([str(java), "-XX:-UsePerfData", f"-Djava.io.tmpdir={sandbox}", "-version"],
                                  capture_output=True, check=False, timeout=30, cwd=sandbox)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    match = _JAVA_VERSION_RE.search(decode_jvm_output(proc.stderr) + decode_jvm_output(proc.stdout))
    if match is None:
        return None
    major = int(match.group(1))
    return int(match.group(2) or 0) if major == 1 else major


def locate_java(java_path: str | Path | None = None) -> tuple[Path, str]:
    """``(java, source)``. Order: the ``java_path`` argument (must exist, and its version is
    probed: older than MIN_JAVA_MAJOR is refused), ``JAVA_PATH``, ``JAVA_HOME``, PATH, a
    ``.tools`` folder of this checkout (``.tools/**/bin/java``), the per-platform install globs."""
    exe = _JAVA_NAME
    if java_path:
        path = Path(java_path)
        if not path.is_file():
            raise FreeroutingError(f"java_path={str(java_path)!r} is not an existing file")
        major = java_major_version(path)
        if major is None:
            raise FreeroutingError(f"java_path={str(path)!r} is not a java executable: `-version` printed no version")
        if major < MIN_JAVA_MAJOR:
            raise FreeroutingError(
                f"java_path={str(path)!r} is Java {major}; Freerouting 2.5.0 needs Java {MIN_JAVA_MAJOR} or newer "
                "(JRE 21 is known NOT enough: UnsupportedClassVersionError).")
        return path, "java_path argument"
    searched: list[str] = []
    too_old: list[str] = []

    def usable(path: Path, *, explicit: bool = False) -> bool:
        major = java_major_version(path)
        if major is None and explicit:  # JAVA_PATH is the user's own choice: an unreadable version is theirs to own
            return True
        if major is None:
            too_old.append(f"{path} is found but unusable: `-version` printed no version")
            return False
        if major < MIN_JAVA_MAJOR:
            too_old.append(f"{path} is Java {major}")
            return False
        return True

    env_override = os.environ.get("JAVA_PATH")
    if env_override:
        path = Path(env_override)
        if not path.is_file():
            raise FreeroutingError(f"JAVA_PATH={env_override!r} does not point to a file")
        if usable(path, explicit=True):
            return path, "JAVA_PATH"
    else:
        searched.append("JAVA_PATH (not set)")
    home = os.environ.get("JAVA_HOME")
    if home and (Path(home) / "bin" / exe).is_file():
        if usable(Path(home) / "bin" / exe):
            return Path(home) / "bin" / exe, "JAVA_HOME"
    else:
        searched.append(f"JAVA_HOME ({home!r}: no bin/{exe})" if home else "JAVA_HOME (not set)")
    which = programs.which("java")
    if which and usable(Path(which)):
        return Path(which), "PATH"
    if not which:
        searched.append("PATH")
    for root in _java_tools_roots():
        found = False
        for pattern in (f"*/bin/{exe}", f"*/*/bin/{exe}"):
            for match in sorted((root / ".tools").glob(pattern), reverse=True):
                found = True
                if usable(match):
                    return match, f"project tools folder {root / '.tools'}"
        if not found:
            searched.append(str(root / ".tools"))
    for pattern in _JAVA_CANDIDATE_GLOBS.get(sys.platform, []):
        matches = sorted(glob.glob(pattern), reverse=True)
        for match in matches:
            if usable(Path(match)):
                return Path(match), "install folder"
        if not matches:
            searched.append(pattern)
    old = f" Found but not usable: {'; '.join(too_old)}." if too_old else ""
    raise FreeroutingError(
        "java not found." + old + " Searched: " + "; ".join(searched or ["(all places had a candidate)"])
        + ". Pass java_path, set JAVA_PATH or JAVA_HOME, "
        "add java to PATH, put a JRE under .tools of the boardproof checkout, or install one "
        "(e.g. `winget install EclipseAdoptium.Temurin.25.JRE`). Freerouting "
        f"2.5.0 needs Java {MIN_JAVA_MAJOR} or newer (JRE 21 is confirmed NOT sufficient)."
    )


def find_java(java_path: str | Path | None = None) -> Path:
    """Resolve a `java` executable (see ``locate_java`` for the order). The pinned Freerouting
    2.5.0 requires a JVM built with a sufficiently recent class-file version (confirmed: JRE 21
    is NOT enough -- UnsupportedClassVersionError, class file version 69 needed; JRE 25 works;
    Freerouting 2.4 and later is compiled for Java 25, docs/ARCHITECTURE.md) -- an older JVM
    being present on PATH doesn't mean it's usable for this specific Freerouting version, so a
    caller that hits FreeroutingError should check the JVM version, not just its presence.
    """
    path, source = locate_java(java_path)
    _JAVA_FOUND[str(path)] = (source, java_major_version(path))
    return path


def java_report(java: Path) -> dict:
    """Where java was found and its major version (None if unknown), as recorded by find_java."""
    source, major = _JAVA_FOUND.get(str(java), (None, None))
    return {"path": str(java), "source": source, "major_version": major}


def find_freerouting_jar() -> Path:
    """Resolve the Freerouting jar. No auto-download -- set FREEROUTING_JAR_PATH
    to an existing download (https://github.com/freerouting/freerouting/releases).
    """
    env_override = os.environ.get("FREEROUTING_JAR_PATH")
    if env_override:
        path = Path(env_override)
        if path.is_file():
            return path
        raise FreeroutingError(f"FREEROUTING_JAR_PATH={env_override!r} does not point to a file")

    raise FreeroutingError(
        "FREEROUTING_JAR_PATH is not set. Download a Freerouting release jar "
        "(https://github.com/freerouting/freerouting/releases) and set "
        "FREEROUTING_JAR_PATH to it. Freerouting is GPLv3 -- deliberately not "
        "bundled with or auto-downloaded by this project, see docs/ARCHITECTURE.md."
    )


# The route proposals say this themselves: an agent that starts with them has read nothing on the baseline.
HAND_WORK_NOTE = f"The route is the start of the hand work. {placement_quality.MOVE_A_PART}"
BASELINE_NOTE = (" verify_board gives a PASS only against a rules baseline pinned before the change; none is pinned "
                 "by this call (pin_rule_baseline pins one, before confirm_route).")


# ---------------------------------------------------------------------------
# Which router can run here (issue 820). "found" means the checks below passed, not that a
# route will succeed; whatever a check could not show is "not_usable" with its reason.
# ---------------------------------------------------------------------------


def _freerouting_problem(java_path: str | None = None) -> str | None:
    """Why Freerouting cannot run here (its jar, then Java), or None. Cheap: no export."""
    try:
        find_freerouting_jar()
        find_java(java_path) if java_path else find_java()
    except Exception as exc:  # noqa: BLE001 - a check that breaks shows nothing
        return str(exc)
    return None


def _freerouting_state() -> dict:
    """"found" only when the jar ran and named its version and KiCad's Python imported pcbnew:
    the probe of the rung runner, which starts them."""
    from boardproof import rung_backends  # it imports this module

    found = rung_backends.freerouting_availability()
    if found.get("available") is True:
        return {"state": "found", "use": 'propose_route_with_retry, backend="freerouting" (the default)'}
    return {"state": "not_usable", "reason": str(found.get("reason"))}


def _krt_state() -> dict:
    found = krt_backend.check_availability()
    if found.get("status") == "complete":
        return {"state": "found", "use": 'propose_route_with_retry, backend="kicad_routing_tools"'}
    reason = str(found.get("reason"))
    steps = [step for step in found.get("install_hints") or [] if step not in reason]
    if "router_version" in found and krt_backend.min_version_problem(found["router_version"]):  # no hint of its own
        steps.append(krt_backend.INSTALL_CHECKOUT_HINT)
    return {"state": "not_usable", "reason": reason + ("".join(f" To install: {step}" for step in steps))}


ROUTER_PROBE_TIMEOUT_S = 20  # for the report on the routers; a route run has its own limits


def _probed(states: dict[str, Callable[[], dict]]) -> dict[str, dict]:
    """The answer of each probe, run side by side within ``ROUTER_PROBE_TIMEOUT_S``. A probe that
    breaks or does not answer in time is not_usable with that as its reason. A late one is left to
    end by its subprocess' own limit."""
    answers: dict[str, dict] = {}

    def run(name: str, state: Callable[[], dict]) -> None:
        try:
            answers[name] = state()
        except Exception as exc:  # noqa: BLE001 - a check that breaks shows nothing
            answers[name] = {"state": "not_usable", "reason": f"the check failed: {type(exc).__name__}: {exc}"}

    threads = [threading.Thread(target=run, args=item, daemon=True) for item in states.items()]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + ROUTER_PROBE_TIMEOUT_S
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    late = {"state": "not_usable", "reason": f"did not answer within {ROUTER_PROBE_TIMEOUT_S} s"}
    return {name: answers.get(name, late) for name in states}


def router_state() -> dict:
    """``{"freerouting": {...}, "kicad_routing_tools": {...}}``, each with ``state`` and, when it
    cannot run, the ``reason``."""
    return _probed({"freerouting": _freerouting_state, "kicad_routing_tools": _krt_state})


def _other_router(missing: str) -> str:
    """One sentence on the router other than ``missing``: how to use it, or why it cannot run either."""
    name, key, probe = (("KiCadRoutingTools", "kicad_routing_tools", _krt_state) if missing == "freerouting"
                        else ("Freerouting", "freerouting", _freerouting_state))
    state = _probed({key: probe})[key]
    if state["state"] == "found":
        return f" {name} can run here: call {state['use']}."
    return f" {name} cannot run here either: {state['reason']}"


# ---------------------------------------------------------------------------
# KiCad's own Specctra exporter and importer, run in KiCad's bundled Python
# (build ticket 46; docs/ARCHITECTURE.md decision 3). `pcbnew` only ever touches a
# scratch copy; the routed copper reaches the real board as a delta through the
# write layer (`_apply_specs`).
# ---------------------------------------------------------------------------

KICAD_PYTHON_ENV = "KICAD_PYTHON_PATH"
KICAD_SPECCTRA_TIMEOUT_S = 180
_SPECCTRA_RUNNER = Path(__file__).resolve().parents[1] / "routers" / "pcbnew_specctra.py"
_SPECCTRA_RESULT_MARKER = "BOARDPROOF_RESULT "


class KicadSpecctraError(RuntimeError):
    """KiCad's Specctra export or SES import did not deliver a usable result."""


class KicadPythonUnavailable(KicadSpecctraError):
    """No KiCad bundled Python that can import ``pcbnew``: the Freerouting path is
    unavailable (``incomplete``), never replaced by another DSN writer."""


def _kicad_python_beside(cli: Path) -> list[Path]:
    """Where KiCad's own interpreter sits relative to ``kicad-cli`` on each platform."""
    if sys.platform == "win32":
        return [cli.parent / "python.exe"]
    if sys.platform == "darwin":  # KiCad.app/Contents/MacOS/kicad-cli
        return [cli.parents[1] / "Frameworks" / "Python.framework" / "Versions" / "Current" / "bin" / "python3"]
    return [cli.parent / "python3"]  # Linux packages put pcbnew into the system Python


def find_kicad_python() -> Path:
    """KiCad's bundled Python: ``KICAD_PYTHON_PATH``, else the interpreter next to the
    ``kicad-cli`` that ``kicad_cli.find_kicad_cli`` resolves (env, PATH, install glob), so
    the exporter is the same KiCad that grades the board. Whether it can import ``pcbnew``
    is checked by ``kicad_specctra_availability``."""
    from boardproof import kicad_cli

    override = os.environ.get(KICAD_PYTHON_ENV)
    if override:
        path = Path(override)
        if path.is_file():
            return path
        raise KicadPythonUnavailable(f"{KICAD_PYTHON_ENV}={override!r} does not point to a file")
    try:
        cli = kicad_cli.find_kicad_cli()
    except kicad_cli.KicadCliError as exc:
        raise KicadPythonUnavailable(f"KiCad's bundled Python is looked up next to kicad-cli: {exc}") from exc
    for candidate in _kicad_python_beside(cli):
        if candidate.is_file():
            return candidate
    raise KicadPythonUnavailable(
        f"KiCad's bundled Python was not found next to {cli}; set {KICAD_PYTHON_ENV} to the "
        "interpreter that can `import pcbnew` (Windows: <KiCad>/bin/python.exe)."
    )


def run_kicad_specctra(command: str, *args: str | Path, timeout: float = KICAD_SPECCTRA_TIMEOUT_S) -> dict:
    """Run one command of ``routers/pcbnew_specctra.py`` in KiCad's bundled Python and
    return its result dict (``ok`` may be False: the caller decides). Isolated (``-I``),
    UTF-8, in a throwaway working directory and ``KICAD_CONFIG_HOME`` (the script sets its
    own as well, and routes wx logging to stderr, so no KiCad dialog can open)."""
    python = find_kicad_python()
    # The runner's cwd is its throwaway directory: every path argument goes in absolute.
    argv = [str(python), "-I", "-X", "utf8", str(_SPECCTRA_RUNNER), command, *(str(Path(a).resolve()) for a in args)]
    with tempfile.TemporaryDirectory(prefix="boardproof_pcbnew_", ignore_cleanup_errors=True) as tmp:
        env = dict(os.environ, KICAD_CONFIG_HOME=tmp)
        try:
            proc = subprocess.run(argv, capture_output=True, timeout=timeout, cwd=tmp, env=env, check=False)
        except subprocess.TimeoutExpired as exc:
            raise KicadSpecctraError(f"KiCad's {command} step timed out after {timeout}s") from exc
        except OSError as exc:
            raise KicadPythonUnavailable(f"could not start {python}: {exc}") from exc
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    for line in reversed(stdout.splitlines()):
        if line.startswith(_SPECCTRA_RESULT_MARKER):
            import json

            result = json.loads(line[len(_SPECCTRA_RESULT_MARKER):])
            result["exit_code"] = proc.returncode
            return result
    tail = " ".join(f"{stdout}\n{stderr}".split())[-600:]
    if command == "probe":
        raise KicadPythonUnavailable(f"{python} cannot run KiCad's pcbnew module (exit {proc.returncode}): {tail}")
    raise KicadSpecctraError(f"KiCad's {command} step gave no result (exit {proc.returncode}): {tail}")


def kicad_specctra_availability() -> dict:
    """``{"available", "reason", "python", "pcbnew_version"}``: can KiCad's bundled Python
    import ``pcbnew`` here. Never raises."""
    try:
        python = find_kicad_python()
        probe = run_kicad_specctra("probe", timeout=60)
    except KicadSpecctraError as exc:
        return {"available": False, "reason": str(exc), "python": None, "pcbnew_version": None}
    if not probe.get("ok"):
        return {"available": False, "reason": f"pcbnew probe failed: {probe.get('error')}",
                "python": str(python), "pcbnew_version": None}
    return {"available": True, "reason": None, "python": str(python), "pcbnew_version": probe.get("pcbnew_version")}


_COPPER_KINDS = ("tracks", "arcs", "vias")


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_copper_count(value: Any) -> bool:
    return isinstance(value, dict) and all(_is_count(value.get(k)) for k in _COPPER_KINDS)


def _import_report_problems(report: dict) -> list[str]:
    """Every count the runner's import result must carry and does not (or not as a count):
    a missing count is never read as zero (review round 1, finding 9)."""
    problems = []
    if report.get("returned") is not True:
        problems.append("returned")
    session = report.get("session")
    if not isinstance(session, dict) or not _is_copper_count(session.get("expected")):
        problems.append("session.expected")
    if not isinstance(session, dict) or not _is_count(session.get("ignored_wire_shapes")):
        problems.append("session.ignored_wire_shapes")
    problems += [key for key in ("imported", "missing", "unexpected") if not _is_copper_count(report.get(key))]
    if not _is_count(report.get("new_items_on_no_net")):
        problems.append("new_items_on_no_net")
    return problems


BOARD_CHANGED_DURING_ROUTING = "board_changed_during_routing"


class RoutedCopperDisagrees(KicadSpecctraError):
    """An item of the routed copy's new copper that only one of the two readers has."""

    def __init__(self, message: str, one_reader: list[dict], left_out: list[dict]) -> None:
        super().__init__(message)
        self.one_reader, self.left_out = one_reader, left_out


def _import_failure_fields(exc: Exception) -> dict:
    """What an answer adds for a refused import: the kept session file and the named items."""
    fields: dict = {}
    if path := getattr(exc, "session_file", None):
        fields["session_file"] = path
    if isinstance(exc, RoutedCopperDisagrees):
        fields["copper_only_one_reader_has"] = exc.one_reader
        fields["copper_left_out"] = ses_copper.left_out_report(exc.left_out)
    return fields


def _keep_session(ses: Path) -> str | None:
    """A copy of the router's session file outside the run's scratch folder; None without one."""
    if not ses.is_file():
        return None
    try:
        return str(shutil.copyfile(ses, Path(tempfile.mkdtemp(prefix="boardproof-session-")) / ses.name))
    except OSError:
        return None


class BoardChangedDuringRouting(KicadSpecctraError):
    """The board's files changed between the export snapshot and the import: the routed
    copper was made for a board that no longer exists. Refused by name; never re-based."""

    code = BOARD_CHANGED_DURING_ROUTING


def _board_digest(pcb_path: Path) -> str:
    """sha256 over the board, its ``.kicad_pro`` and ``.kicad_dru`` and its library tables
    (name and bytes), so a change to the board, its project rules or its library tables
    changes it. ``.kicad_prl`` is left out: it holds local view state KiCad writes when it
    closes, not design content, and must not refuse a run."""
    digest = hashlib.sha256()
    files = [pcb_path, *(pcb_path.with_suffix(s) for s in (".kicad_pro", ".kicad_dru")),
             *(pcb_path.parent / name for name in ("fp-lib-table", "sym-lib-table"))]
    for path in files:
        if path.is_file():
            digest.update(path.name.encode("utf-8") + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def snapshot_board(pcb_path: str | Path, work_dir: str | Path) -> dict:
    """Copy the board and its project files into ``work_dir`` once, at the start of a
    routing run: ``{"source_pcb", "snapshot_pcb", "source_sha256"}``. The DSN is exported
    from it and the session imported into a copy of it, so both sides of the diff are the
    same board; ``source_sha256`` (of the copies) is what ``import_ses_with_kicad`` checks
    the live board against."""
    pcb_path = Path(pcb_path).resolve()
    snapshot = _trial_copy(pcb_path, Path(work_dir))
    return {"source_pcb": str(pcb_path), "snapshot_pcb": str(snapshot), "source_sha256": _board_digest(snapshot)}


# --- pair clearances as DSN class_class rules (issue 212, measured in issue 207) ---------------------

# Millimetres to the DSN's own ``(unit ...)``. A rule value is in the same unit as the DSN's other lengths
# as KiCad writes them (measured: KiCad writes ``(unit um)`` and ``(clearance 200)`` for 0.2 mm, and
# ``(clearance 600)`` held 0.6 mm); Freerouting scales it with the resolution like its coordinates and widths.
_DSN_UNIT_PER_MM = {"um": 1000.0, "mm": 1.0, "cm": 0.1, "mil": 1.0 / 0.0254, "inch": 1.0 / 25.4}
_PLAIN_CLASS_NAME = re.compile(r"[^\s()\"']+")
_DSN_UNIT = re.compile(r"\(unit\s+([A-Za-z]+)\s*\)")
_DSN_CLASS = re.compile(r"\(class\s+(\"[^\"]*\"|[^\s()\"]+)")
_DSN_CLASS_CLASS = re.compile(r"\(class_class\s+\(classes\s+(\"[^\"]*\"|[^\s()\"]+)\s+(\"[^\"]*\"|[^\s()\"]+)\s*\)")
_DEFAULT_DSN_CLASS = "kicad_default"


def _mask_strings(text: str) -> str:
    """``text`` with the inside of every double-quoted string replaced by ``x`` (same length, so offsets
    carry over): parentheses and ``(class`` inside a net name are not structure."""
    # ``(string_quote ")`` names the quote character: its lone quote opens no string
    return re.sub(r'\(string_quote\s*\S\)|"[^"]*"',
                  lambda m: m.group(0) if m.group(0).startswith("(") else '"' + "x" * (len(m.group(0)) - 2) + '"', text)


def _dsn_number(value: float) -> str:
    return f"{round(value, 6):.6f}".rstrip("0").rstrip(".")


def _network_span(masked: str) -> tuple[int, int] | None:
    """``(start, end)`` of the ``(network ...)`` section, ``end`` the offset of its closing parenthesis."""
    found = re.search(r"\(network\b", masked)
    if not found:
        return None
    depth = 0
    for i in range(found.start(), len(masked)):
        if masked[i] == "(":
            depth += 1
        elif masked[i] == ")":
            depth -= 1
            if depth == 0:
                return found.start(), i
    return None


def add_class_class_rules(dsn_text: str, pairs: dict[tuple[str, str], float]) -> tuple[str, dict]:
    """``dsn_text`` with one ``(class_class (classes A B) (rule (clearance N)))`` per pair of ``pairs``
    (``{(class a, class b): mm}``, the managed ``.kicad_dru`` block's plain two-class form) inside
    ``(network`` after its last item, before ``(wiring``. Returns ``(text, report)``; report is
    ``{"applied_pair_rules": [...], "pairs_not_applied": [...]}``.

    ``Default`` is KiCad's name for the default class and ``kicad_default`` the exporter's. A pair is
    applied only when both classes are ``(class NAME`` of the export (an unknown name changes nothing in
    Freerouting, measured, so it is reported instead) and are plain words (quoted names, and a class
    paired with itself, were not measured); N is the clearance in the DSN's ``(unit ...)``. Freerouting
    2.5.0 reads only the first class against each later one of a ``(classes ...)`` list, hence one rule
    per pair. A pair the DSN already has a rule for is left alone. A pair not applied is
    ``{"a", "b", "clearance_mm", "code": "pair_not_applied", "reason"}``. A router's own report of the
    result stays no evidence; DRC is the measure."""
    report: dict = {"applied_pair_rules": [], "pairs_not_applied": []}
    if not pairs:
        return dsn_text, report
    masked = _mask_strings(dsn_text)
    span = _network_span(masked)

    def refuse(a: str, b: str, mm: float, reason: str) -> None:
        report["pairs_not_applied"].append(
            {"a": a, "b": b, "clearance_mm": mm, "code": "pair_not_applied", "reason": reason})

    unit_match = _DSN_UNIT.search(masked[: span[0]] if span else masked)
    unit = unit_match.group(1).lower() if unit_match else None
    problem = None
    if span is None:
        problem = "the DSN has no (network section"
    elif unit not in _DSN_UNIT_PER_MM:
        problem = (f"the DSN's (unit ...) is {unit!r}, not one of {sorted(_DSN_UNIT_PER_MM)}" if unit
                   else "the DSN has no (unit ...) line")
    if problem:
        for (a, b), mm in pairs.items():
            refuse(a, b, mm, problem)
        return dsn_text, report
    assert span is not None and unit is not None
    network = masked[span[0]: span[1]]

    def raw(m: re.Match, group: int) -> str:
        return dsn_text[span[0] + m.start(group): span[0] + m.end(group)]

    classes = {raw(m, 1) for m in _DSN_CLASS.finditer(network)}
    existing = {frozenset((raw(m, 1), raw(m, 2))) for m in _DSN_CLASS_CLASS.finditer(network)}

    nl = "\r\n" if "\r\n" in dsn_text else "\n"
    lines: list[str] = []
    for (a, b), mm in pairs.items():
        names = [_DEFAULT_DSN_CLASS if n == "Default" else n for n in (a, b)]
        odd = [n for n in (a, b) if not _PLAIN_CLASS_NAME.fullmatch(n)]
        missing = [n for n, d in zip((a, b), names, strict=True) if d not in classes]
        if odd:
            refuse(a, b, mm, f"class name {odd[0]!r} is not a plain word; quoted class names were not measured")
        elif names[0] == names[1]:
            refuse(a, b, mm, "a pair of a class with itself was not measured")
        elif missing:
            refuse(a, b, mm, f"class {missing[0]!r} is not a (class ...) of the exported DSN")
        elif frozenset(names) in existing:
            refuse(a, b, mm, "the DSN already holds a class_class rule for this pair")
        else:
            value = mm * _DSN_UNIT_PER_MM[unit]
            existing.add(frozenset(names))
            lines += [
                "    (class_class", f"      (classes {names[0]} {names[1]})", "      (rule",
                f"        (clearance {_dsn_number(value)})", "      )", "    )",
            ]
            report["applied_pair_rules"].append(
                {"a": a, "b": b, "clearance_mm": mm, "dsn_classes": names,
                 "dsn_clearance": float(_dsn_number(value)), "dsn_unit": unit})
    if not lines:
        return dsn_text, report
    close = span[1]
    line_start = dsn_text.rfind("\n", 0, close) + 1
    block = nl.join(lines) + nl
    if dsn_text[line_start:close].strip():  # the closing parenthesis shares its line with something
        return dsn_text[:close] + nl + block + dsn_text[close:], report
    return dsn_text[:line_start] + block + dsn_text[line_start:], report


def managed_pair_clearances(pcb_path: str | Path) -> tuple[dict[tuple[str, str], float], list[str]]:
    """``(pairs, problems)`` of the managed block in the board's ``.kicad_dru``, read and never written;
    no file or no block is ``({}, [])``, a hand-edited block or a file that is not UTF-8 is no pairs
    and the problems (the router then gets nothing from it)."""
    from boardproof import dru

    path = Path(pcb_path).with_suffix(dru.DRU_SUFFIX)
    if not path.is_file():
        return {}, []
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        return {}, [f"{path.name} is not UTF-8 text ({exc})"]
    if dru.BLOCK_BEGIN not in text and dru.BLOCK_END not in text:
        return {}, []
    block = dru.split_block(text)
    if block is None:
        return {}, []
    return ({}, list(block[3])) if block[3] else (dict(block[2]), [])


def custom_rules_not_seen(pcb_path: str | Path) -> list[dict]:
    """Every rule of the board's ``.kicad_dru`` outside the managed block: the DSN carries only the managed
    two-class clearances, so the router sees none of these and DRC may flag copper they forbid (issue 236).
    ``[{"name", "condition", "constraints", "layer", "reason"}]``; an unreadable file is one entry named ``?``.
    The ``?`` entries cover only the defects ``dru.parse`` can see; words it does not know (a constraint
    or layer name) are left to ``dru.load_probe``.
    shortcut: a hand-written rule of the managed shape is listed, not converted; convert when a board needs it."""
    from boardproof import dru

    path = Path(pcb_path).with_suffix(dru.DRU_SUFFIX)
    if not path.is_file():
        return []
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        return [{"name": "?", "condition": None, "constraints": [], "layer": None,
                 "reason": f"{path.name} is not UTF-8 text ({exc}); no rule in it reached the router"}]
    block = dru.split_block(text) if dru.BLOCK_BEGIN in text or dru.BLOCK_END in text else None
    # "managed" is the block's position, never a rule's name; a damaged block makes every rule unseen
    rules = dru.parse(dru.outside_block(text) if block is None or not block[3] else text)[0]
    # the whole file: a managed rule before (version N) drops the file too. A rule with a part that is only not read is listed itself
    problems = [p for p in dru.parse(text)[2] if type(p) is not dru.Unread]
    listed = [{"name": r.name, "condition": r.condition, "constraints": r.as_dict()["constraints"], "layer": r.layer,
               "reason": "not carried into the DSN (only the managed two-class clearances are)"} for r in rules]
    for problem in problems:
        if problem.startswith("no (version N)"):
            if not listed:
                continue  # nothing hand-written to say anything about
            why = f"{path.name} has no (version N) line before its first rule, so KiCad ignores the whole file and DRC applies none of these rules either"
        else:
            why = f"{path.name} has a defect, so rules after it may be missing from this list: {problem}"
        listed.append({"name": "?", "condition": None, "constraints": [], "layer": None, "reason": why})
    return listed


def pair_rules_note(pair_rules: dict | None) -> str | None:
    """The sentence a route result carries about ``export_dsn_with_kicad``'s ``pair_rules`` (None when
    there were none)."""
    if not pair_rules:
        return None
    applied, refused, problems = (pair_rules.get(k) or [] for k in ("applied_pair_rules", "pairs_not_applied", "problems"))
    parts = []
    if applied:
        parts.append(f"{len(applied)} pair clearance(s) of the board's .kicad_dru were handed to Freerouting as class_class "
                     "rules (applied_pair_rules); the router may keep them by leaving nets unrouted, so unrouted nets "
                     "can follow from them")
    if refused or problems:
        parts.append(f"{len(refused)} pair(s) not applied and {len(problems)} rules-file problem(s) (pairs_not_applied, "
                     "problems): the router does not see those, and DRC flags copper closer than the rule")
    unseen = pair_rules.get("custom_rules_not_seen") or []
    if unseen:
        names = ", ".join(str(r.get("name")) for r in unseen[:5]) + (", ..." if len(unseen) > 5 else "")
        parts.append(f"{len(unseen)} custom rule(s) of the board's .kicad_dru (custom_rules_not_seen: {names}): the router "
                     "does not see them and DRC may flag copper they forbid")
    if not parts:
        return None
    return "; ".join(parts) + ". Freerouting's own report is no evidence either way: kicad-cli DRC and verify_board are the measure."


def _patch_dsn_with_pair_rules(dsn: Path, pcb_path: Path) -> dict:
    """Add the managed pair clearances of ``pcb_path``'s ``.kicad_dru`` to the exported ``dsn`` (see
    ``add_class_class_rules``). The DSN is rewritten only when a rule was added; the rules file is
    only read. ``{"applied_pair_rules", "pairs_not_applied", "problems", "custom_rules_not_seen"}``."""
    pairs, problems = managed_pair_clearances(pcb_path)
    report: dict = {"applied_pair_rules": [], "pairs_not_applied": [], "problems": problems,
                    "custom_rules_not_seen": custom_rules_not_seen(pcb_path)}
    if not pairs:
        return report
    try:
        text = dsn.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        report["problems"] = [*problems, f"the exported DSN is not UTF-8 text ({exc})"]
        return report
    patched, added = add_class_class_rules(text, pairs)
    report.update(added)
    if report["applied_pair_rules"]:
        dsn.write_bytes(patched.encode("utf-8"))
    return report


def export_dsn_with_kicad(pcb_path: str | Path, work_dir: str | Path) -> dict:
    """Specctra DSN of ``pcb_path`` by KiCad's own exporter: the board is snapshot into
    ``work_dir/snapshot`` (``snapshot_board``; the result carries its keys for
    ``import_ses_with_kicad``) and exported from a copy of that in ``work_dir/export`` (the
    board itself is only read). Copper already on the board goes out as ``fix`` wiring.
    Raises ``KicadSpecctraError`` (``KicadPythonUnavailable`` without a usable KiCad
    Python); there is no other DSN path."""
    if refused := rule_files.refusal(pcb_path, "the DSN export"):
        raise KicadSpecctraError(refused["reason"])
    work_dir = Path(work_dir)
    snapshot = snapshot_board(pcb_path, work_dir / "snapshot")
    scratch = _trial_copy(Path(snapshot["snapshot_pcb"]), work_dir / "export")
    dsn = work_dir / "board.dsn"
    report = run_kicad_specctra("export", scratch, dsn)
    if not report.get("ok") or not dsn.is_file():
        raise KicadSpecctraError(f"KiCad's Specctra export failed: {report.get('error') or report}")
    # Issue 212: the managed pair clearances reach Freerouting as class_class rules (issue 207).
    pair_rules = _patch_dsn_with_pair_rules(dsn, Path(snapshot["snapshot_pcb"]))
    return {
        **snapshot,
        "pair_rules": pair_rules,
        "dsn_path": str(dsn),
        "exporter": f"pcbnew {report.get('pcbnew_version')} ExportSpecctraDSN",
        "existing_copper_kept_fixed": report.get("existing_copper"),
    }


def import_ses_with_kicad(snapshot: dict, ses_path: str | Path, work_dir: str | Path) -> dict:
    """Import Freerouting's SES with KiCad's own importer into a copy of the export's
    snapshot (``snapshot_board`` or ``export_dsn_with_kicad``'s result) in ``work_dir`` and
    diff it against the snapshot: the router's new copper as specs (KRT's ``route_delta``,
    with via size and drill) plus ``expected_copper``, the same copper from the raw
    S-expressions, which ``_apply_specs`` checks the written board against. The two are
    compared item by item (``ses_copper``): copper proven to change nothing is left out and
    named in ``import.copper_left_out``.
    ``ImportSpecctraSES``' return value is recorded, never trusted: ``import`` holds what
    the session asked for, what KiCad added, what it skipped (``skipped_items``) and new
    copper on no net. Raises ``KicadSpecctraError`` when KiCad could not import or save,
    ``RoutedCopperDisagrees`` when an item is in one diff only, and ``BoardChangedDuringRouting`` when the live board's
    files are no longer the snapshot's."""
    source = Path(snapshot["source_pcb"])
    base = Path(snapshot["snapshot_pcb"])
    routed = _trial_copy(base, Path(work_dir))
    report = run_kicad_specctra("import", routed, ses_path)
    summary = {
        "importer_returned": report.get("returned"),
        "session_expected": (report.get("session") or {}).get("expected"),
        "imported": report.get("imported"),
        "missing": report.get("missing"),
        "unexpected": report.get("unexpected"),
        "new_items_on_no_net": report.get("new_items_on_no_net"),
        "ignored_wire_shapes": (report.get("session") or {}).get("ignored_wire_shapes"),
        "placement_entries_ignored": (report.get("session") or {}).get("placement_entries"),
        "importer_warnings": report.get("importer_warnings", []),
    }
    if not report.get("ok"):
        raise KicadSpecctraError(f"KiCad's SES import failed: {report.get('error')}; {summary}")
    summary["report_problems"] = _import_report_problems(report)
    missing = report.get("missing")
    summary["skipped_items"] = (sum(missing[k] for k in _COPPER_KINDS)
                                if _is_copper_count(missing) else None)
    live = _board_digest(source)
    if live != snapshot["source_sha256"]:
        raise BoardChangedDuringRouting(
            f"{source} changed while it was being routed (sha256 {snapshot['source_sha256'][:12]} at the "
            f"export, {live[:12]} now): the routed copper was made for the board as it was; route it again"
        )

    try:
        imported_into = write_layer.load(routed)
        renetted = kept_nets.changes(write_layer.load(base), imported_into, kinds=kept_nets.ROUTER_KINDS, gone_is_change=False)
        if renetted:
            kept_nets.add_pads(imported_into, renetted)
    except Exception as exc:  # noqa: BLE001 - what cannot be compared is not imported
        raise KicadSpecctraError(f"whether KiCad's save of the routed copy kept every net could not be compared: {exc}") from exc
    if renetted:
        raise KicadSpecctraError(
            f"KiCad changed the net of {len(renetted)} existing copper item(s) when it saved the imported session, so nothing "
            f"of it is taken: {kept_nets.said(renetted)}. KiCad gives copper the net of the pads it touches"
        )
    try:
        delta = krt_backend.route_delta(base, routed, digits=6)  # 1 nm: close to copper already there is still new
        raw = raw_copper_delta(write_layer.load(base), write_layer.load(routed))
        before = list(raw_copper(write_layer.load(base)).elements())
    except raw_geometry.RawGeometryError as exc:
        raise KicadSpecctraError(f"a net of the board or of the routed copy is unreadable: {exc}") from exc
    added_kinds = Counter(key[0] for key in raw["added"].elements())
    # The frame route_delta made the specs in; a wrong one matches no raw item and refuses.
    origin = tuple(delta.get("original_board_origin") or (0.0, 0.0))
    compared = ses_copper.compare(
        [key for key in raw["added"].elements() if key[0] != "arc"], [key for key in before if key[0] != "arc"],
        delta["trace_specs"], delta["via_specs"], origin,
    )
    if compared["one_reader"]:
        raise RoutedCopperDisagrees(
            f"the routed copy's new copper does not diff the same two ways, so nothing of it is taken: "
            f"{len(compared['one_reader'])} item(s) only one reader has: {ses_copper.said(compared['one_reader'])}",
            compared["one_reader"], compared["left_out"],
        )
    # The apply writes segments and vias only: the routed copy's arcs are not applied, so they
    # are left out of the expected copper and flagged (``arcs_not_applied``); those
    # connections stay unrouted on the board (review round 1, finding 6).
    summary["arcs_not_applied"] = added_kinds["arc"]
    summary["copper_left_out"] = ses_copper.left_out_report(compared["left_out"])
    return {
        "trace_specs": compared["trace_specs"],
        "via_specs": compared["via_specs"],
        "expected_copper": compared["expected_copper"],
        "removed_copper": sum(raw["removed"].values()),
        "lost_copper": lost_copper(base, routed),
        "routed_pcb": str(routed),
        "source_sha256": snapshot["source_sha256"],
        "import": summary,
    }


# --- copper from the raw S-expressions (CLAUDE.md hard rule 2) -------------------------------

_COPPER_TAGS = ("segment", "arc", "via")


def _number(node: Any, tag: str, index: int = 0) -> float | None:
    child = node.find(tag)
    if child is None or len(child.values) <= index:
        return None
    return round(float(str(child.values[index])), 6)  # 1 nm: KiCad's internal unit


def _copper_key(node: Any, nets: dict[int, str]) -> tuple:
    name = raw_geometry.net_name(node, nets)  # an unknown net form raises RawGeometryError
    if node.name == "via":
        layers = raw_geometry.child(node, "layers")
        kind = node.find("type")
        return ("via", _number(node, "at"), _number(node, "at", 1), _number(node, "size"), _number(node, "drill"),
                tuple(str(v) for v in layers.values) if layers is not None else (),
                str(kind.values[0]) if kind is not None and kind.values else "", name)
    layer = node.find("layer")
    points = tuple(_number(node, tag, i) for tag in ("start", "mid", "end") for i in (0, 1) if node.find(tag) is not None)
    return (str(node.name), points, _number(node, "width"),
            str(layer.values[0]) if layer is not None and layer.values else "", name)


def raw_copper(root: Any) -> Counter:
    """Every top-level segment, arc and via of a board root as a key of its raw tokens
    (positions, width, size, drill, layers, net name), uuid and lock state left out."""
    nets = raw_geometry.net_table(root)
    return Counter(_copper_key(c, nets) for c in root.children if not c.is_atom and c.name in _COPPER_TAGS)


def raw_copper_delta(original: Any, routed: Any) -> dict:
    """``{"added", "removed"}``: copper in ``routed`` that ``original`` lacks, and back."""
    before, after = raw_copper(original), raw_copper(routed)
    return {"added": after - before, "removed": before - after}


def lost_copper(original_pcb: str | Path, routed_pcb: str | Path) -> list[dict]:
    """The tracks, arcs and vias of ``original_pcb`` that ``routed_pcb`` no longer holds as they were (removed or
    changed; lock token and uuid apart), each as ``track_lock.describe`` names it, board-local, with ``locked``."""
    original, routed = write_layer.load(original_pcb), write_layer.load(routed_pcb)
    nets, left = raw_geometry.net_table(original), raw_copper(routed)
    locked = {id(node) for node in track_lock.locked_items(original)}
    origin = _track_edit.frame(Path(original_pcb)).get("origin_mm") or (0.0, 0.0)  # page frame where unknown
    lost = []
    for node in sorted(track_lock.items(original), key=lambda n: id(n) not in locked):  # locked ones match first
        key = _copper_key(node, nets)
        if left[key] > 0:
            left[key] -= 1
        else:
            lost.append({**track_lock.describe(node, nets, origin), "locked": id(node) in locked})
    return lost


_FREEROUTING_SCORE_RE = re.compile(r"score(?:\s+of|:)\s+([\d.]+)\s*\((\d+)\s+unrouted and (\d+)\s+violations?\)")
_FREEROUTING_MISSING_LAYER_RE = re.compile(r"layer with name '([^']+)' not found in layer structure")


def _parse_freerouting_log(log_text: str) -> dict:
    """Extract the signals Freerouting's own log is actually authoritative
    about. Deliberately narrow -- see module docstring finding #7: its
    self-reported violation count anti-correlates with real KiCad DRC, so it
    is recorded for the audit trail but never used to pick a winner.

    `optimizer_plateaued` is the genuinely useful one: when Freerouting says
    it stopped because the improvement fell below its threshold, spending a
    retry attempt on "more passes" is provably wasted.
    """
    scores = _FREEROUTING_SCORE_RE.findall(log_text or "")
    final = scores[-1] if scores else None
    return {
        "self_reported_score": float(final[0]) if final else None,
        "self_reported_unrouted": int(final[1]) if final else None,
        "self_reported_violations": int(final[2]) if final else None,
        "optimizer_plateaued": "improvement in this pass" in (log_text or ""),
        "ignored_layers": sorted(set(_FREEROUTING_MISSING_LAYER_RE.findall(log_text or ""))),
    }


@contextmanager
def freerouting_sandbox():
    """A throwaway directory for one Freerouting process: its working directory and its
    ``--user_data_path``, removed afterwards.

    Freerouting 2.5.0 reads ``-l <x>`` as a log location too: run from the caller's
    directory, it created ``<cwd>/en/freerouting.log`` and saved that path into
    ``%APPDATA%/freerouting/freerouting.json``, together with the last ``-mp`` value and
    usage counters (paradigm-review-2 ticket 01). With this directory as the working
    directory and the user-data path, ``freerouting.json`` and every log stay in here, and
    each run starts from Freerouting's defaults instead of the user's saved settings
    (build ticket 33).
    """
    with tempfile.TemporaryDirectory(prefix="boardproof_freerouting_", ignore_cleanup_errors=True) as tmp:
        yield Path(tmp)


def freerouting_command(java: Path, jar: Path, sandbox: Path, *args: str) -> list[str]:
    """The ``java`` command line for one Freerouting process confined to ``sandbox``.

    The JVM writes its console in the OS code page (Cp1252 on a German Windows), which a
    Python in UTF-8 mode cannot decode; ``stdout.encoding``/``stderr.encoding`` (JDK 19+)
    make it UTF-8, and ``decode_jvm_output`` replaces whatever still is not.
    ``-XX:-UsePerfData`` stops HotSpot creating ``hsperfdata_<user>`` in the OS temp
    directory, and ``java.io.tmpdir`` keeps the JVM's and Freerouting's own temp files
    (including its legacy-settings migration source) inside the sandbox.

    ``--gui.enabled=false`` (build ticket 117) is part of every command: Freerouting 2.5.0's
    configuration has ``gui.enabled: true``, so without it every run opened the main window
    and an "Autorouter" confirmation dialog (measured per process id with the window title);
    with it the process has no window and writes the same session file and score. ``-da``
    (issue 747) sets ``usageAndDiagnosticData.disableAnalytics = true``, disabling analytics
    requests to ``api.freerouting.app`` (verified by JVM TLS handshake logging; SES output is
    unchanged). Freerouting 2.5.0 still runs an unconditional ``VersionChecker`` thread against
    ``https://api.github.com/repos/freerouting/freerouting/releases/latest``; ``offline_jvm`` is what stops
    that request, and ``run_freerouting`` and the availability probe use it. Both flags are
    fixed here, not levers of ``freerouting_router_options``, and set command-line values
    only: ``freerouting.json`` is never written."""
    return [
        str(java), "-XX:-UsePerfData", f"-Djava.io.tmpdir={sandbox}",
        "-Dstdout.encoding=UTF-8", "-Dstderr.encoding=UTF-8", "-jar", str(jar),
        f"--user_data_path={sandbox}", "--gui.enabled=false", "-da", *args,
    ]


@contextmanager
def offline_jvm():
    """``(java_flags, env, dropped)`` under which a Freerouting process reaches no server (issue 766).

    Freerouting 2.5.0 asks ``api.github.com`` for a newer release on every start and has no switch for that. An
    HTTP proxy on a port that is bound here and never listens refuses the request. Freerouting copies
    ``NO_PROXY`` over ``http.nonProxyHosts`` whatever the command line says, and ``_JAVA_OPTIONS`` overrides the
    command line, so the child gets no ``*_PROXY`` variable, no ``_JAVA_OPTIONS`` and no ``FREEROUTING__*``
    setting. ``dropped`` names the last two kinds where the caller had set them; a run's result carries the names,
    and so does the message of a ``FreeroutingError`` or of a ``KicadSpecctraError`` from the session import."""
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        flags = [f"-D{scheme}.proxy{key}={value}" for scheme in ("http", "https")
                 for key, value in (("Host", "127.0.0.1"), ("Port", port))]
        dropped = sorted(k for k, v in os.environ.items()
                         if v and (k.upper() == "_JAVA_OPTIONS" or k.upper().startswith("FREEROUTING__")))
        env = {k: v for k, v in os.environ.items() if not (k.upper().endswith("_PROXY") or k in dropped)}
        yield [*flags, "-Dhttp.nonProxyHosts="], env, dropped


def _dropped_prefix(dropped: list[str] | None) -> str:
    """In front of a failure message, so that a caller that cuts the message keeps it."""
    return f"(not passed to Freerouting: {', '.join(dropped)}) " if dropped else ""


def decode_jvm_output(data: bytes | None) -> str:
    """JVM console bytes as text, never raising: undecodable bytes become U+FFFD."""
    return (data or b"").decode("utf-8", errors="replace")


# Build ticket 109 (ticket 107's measurements, Freerouting 2.5.0): the only `--router.*` options the
# wrapper will ever pass. The fanout stage necks tracks to 3/4 of the class width at pad entries
# (`insertFanoutMicroNeckdown`), where it is mostly not needed; `neck_width_um` is the legal width the
# router may use where the class width physically cannot enter a pad.
_NECK_WIDTH_UM_MAX = 1000


def freerouting_router_options(*, fanout_enabled: Any = None, neck_width_um: Any = None) -> list[str]:
    """The `--router.*` command-line options for the two protocol-6 levers, from a fixed allow-list.
    Anything else raises `FreeroutingError` before a process starts."""
    options: list[str] = []
    if fanout_enabled is not None:
        if fanout_enabled is not False:
            raise FreeroutingError(f"fanout_enabled must be None or False (the router's default is on), "
                                   f"not {fanout_enabled!r}")
        options.append("--router.fanout.enabled=false")
    if neck_width_um is not None:
        if (not isinstance(neck_width_um, int) or isinstance(neck_width_um, bool)
                or not 0 < neck_width_um <= _NECK_WIDTH_UM_MAX):
            raise FreeroutingError(f"neck_width_um must be a whole number of um in 1..{_NECK_WIDTH_UM_MAX}, "
                                   f"not {neck_width_um!r}")
        options.append(f"--router.neck_width_um={neck_width_um}")
    return options


def freerouting_max_passes_option(jar: Path, max_passes: int) -> list[str]:
    """``--router.autorouter.max_passes=N`` where the jar names it, else the old ``-mp N``.

    Freerouting 2.5.0 marks ``-mp / --router.max_passes`` deprecated (build ticket 243). The jar's
    ``GlobalSettings`` class lists the new name, so a jar is probed by reading that class from the
    zip, with no JVM run; an unreadable jar keeps ``-mp``. ``max_passes`` must be a whole number
    in 1..9999 for both forms: Freerouting reads 0 as its default and a huge value as no cap
    (a coordinator-proposed range, 2026-11-25, pending owner confirmation)."""
    if type(max_passes) is not int or not 1 <= max_passes <= 9999:
        raise FreeroutingError(f"max_passes must be a whole number in 1..9999, not {max_passes!r}")
    try:
        with zipfile.ZipFile(jar) as z:
            if b"--router.autorouter.max_passes" in z.read("app/freerouting/settings/GlobalSettings.class"):
                return [f"--router.autorouter.max_passes={max_passes}"]
    except (OSError, KeyError, zipfile.BadZipFile):
        pass
    return ["-mp", str(max_passes)]


def run_freerouting(
    dsn_path: str | Path,
    ses_output_path: str | Path,
    *,
    max_passes: int = 10,
    timeout: int = 300,
    optimization_strategy: str | None = None,
    selection_strategy: str | None = None,
    fanout_enabled: bool | None = None,
    neck_width_um: int | None = None,
    java_path: str | None = None,
) -> dict:
    """Run Freerouting without a window (``--gui.enabled=false``) and with usage analytics
    disabled (``-da``, see ``freerouting_command``) as a local subprocess. The version check Freerouting 2.5.0
    makes against ``api.github.com`` is refused by a closed proxy port (``offline_jvm``).

    `-mt 1` is deliberate, not a default: Freerouting 2.3.0 itself warns
    "Multi-threaded route optimization is broken and it is known to
    generate clearance violations" and recommends single-threaded
    optimization -- confirmed by running it, not assumed from docs.

    `optimization_strategy` (`-us`: greedy/global/hybrid) and
    `selection_strategy` (`-is`: sequential/random/prioritized) are the only
    other routing-behaviour knobs the 2.3.0 CLI has -- verified by running
    `-help`, see module docstring finding #8. Returns the parsed log summary.

    The process runs inside `freerouting_sandbox()` (its own working directory and
    user-data path), so it leaves no `en/` folder in the caller's directory and never
    rewrites the user's `freerouting.json`. Relative paths are resolved against the
    caller's directory first.

    `fanout_enabled` (only `False` is a value: it adds `--router.fanout.enabled=false`) and
    `neck_width_um` (a positive whole number of micrometres: `--router.neck_width_um=<n>`) are
    the protocol-6 levers of build ticket 109. They are built from `freerouting_router_options`,
    a fixed allow-list, into the command line; nothing writes `freerouting.json`.
    """
    router_options = freerouting_router_options(fanout_enabled=fanout_enabled, neck_width_um=neck_width_um)
    java = find_java(java_path) if java_path else find_java()
    jar = find_freerouting_jar()
    dsn_path = Path(dsn_path).resolve()
    ses_output_path = Path(ses_output_path).resolve()
    ses_output_path.parent.mkdir(parents=True, exist_ok=True)

    options = [
        "-de", str(dsn_path),
        "-do", str(ses_output_path),
        *freerouting_max_passes_option(jar, max_passes),
        "-mt", "1",  # see docstring -- multi-threaded optimization is known-broken
        # No "-l": Freerouting 2.5.0 reads it as a log location too and created `<cwd>/en/`
        # (build tickets 33 and 46); its log language is not needed, the score regex is English.
    ]
    if optimization_strategy:
        options += ["-us", optimization_strategy]
    if selection_strategy:
        options += ["-is", selection_strategy]
    options += router_options
    started = time.monotonic()
    with freerouting_sandbox() as sandbox, offline_jvm() as (offline_flags, env, dropped):
        args = freerouting_command(java, jar, sandbox, *options)
        args[1:1] = offline_flags
        try:
            proc = subprocess.run(args, capture_output=True, check=False, timeout=timeout, cwd=sandbox, env=env)
        except subprocess.TimeoutExpired as exc:
            timeout_error = FreeroutingTimeout(f"{_dropped_prefix(dropped)}Freerouting timed out after {timeout}s: {exc}")
            timeout_error.timeout = timeout
            timeout_error.elapsed_s = time.monotonic() - started
            raise timeout_error from exc
    stdout, stderr = decode_jvm_output(proc.stdout), decode_jvm_output(proc.stderr)
    if not ses_output_path.exists():
        raise FreeroutingError(
            f"{_dropped_prefix(dropped)}Freerouting did not produce {ses_output_path} (exit {proc.returncode}):\n"
            f"stdout: {stdout}\nstderr: {stderr}"
        )
    note = {"environment_dropped": dropped,
            "environment_note": "these variables were not passed to Freerouting, so that the run reaches no server "
                                "and starts from the router's defaults"} if dropped else {}
    return {**_parse_freerouting_log(f"{stdout}\n{stderr}"), "java": java_report(java), **note}


# ---------------------------------------------------------------------------
# P4-03 diagnosis: categorize *why* a route is bad, from signal the tools
# actually emit.
#
# Every category below is backed by a real `kicad-cli` DRC `type` string or a
# real `kicad_tools` routing_status field observed on the golden-path board
# during this ticket -- deliberately NOT the richer taxonomy P4-03's
# acceptance criteria speculated about. Categories that were hoped for but
# have no real diagnostic signal behind them, and are therefore absent:
#
#   * "a keepout/zone blocks the only viable path" -- neither `kicad-cli`'s
#     DRC JSON nor Freerouting's log names an obstructing object; a net
#     blocked by a zone is indistinguishable from a net that simply failed
#     to route.
#   * "this net needs more layers than were made available" -- Freerouting
#     reports an unroutable net identically whether or not more layers would
#     have helped. There is no signal to key on, and inventing one would mean
#     guessing.
#   * "via limit exceeded" -- Freerouting 2.3.0's CLI has no via-budget
#     option at all (`-help`, finding #8), so nothing can produce this.
#
# Reporting those three as "couldn't map to real signal" is the honest
# outcome, per P4-03's own instruction not to invent categories.
# ---------------------------------------------------------------------------

_SHORT_VIOLATION_TYPES = {"shorting_items", "shorting_zones"}

# type -> (category, is_addressable_by_routing_parameters, adjustment)
_VIOLATION_CATEGORIES: dict[str, tuple[str, bool, str]] = {
    "shorting_items": (
        "short_circuit",
        True,
        "Routed copper of two different nets touches. Back off any clearance/width "
        "relaxation -- on fine-pitch boards relaxing constraints reliably produces these.",
    ),
    "shorting_zones": ("short_circuit", True, "Same as short_circuit, between filled zones."),
    "clearance": (
        "clearance_violation",
        True,
        "Retry with a narrower trace width, which buys clearance room. Note: RAISING the "
        "DSN clearance is usually counterproductive on a fine-pitch board -- measured on "
        "the golden-path board, 0.25mm/0.30mm clearance went from 12 to 44/60 violations.",
    ),
    "hole_clearance": (
        "hole_clearance_violation",
        True,
        "A via hole sits too close to other copper. Retry with a narrower trace width so "
        "vias are placed with more room.",
    ),
    "solder_mask_bridge": (
        "solder_mask_bridge",
        True,
        "Mask slivers between adjacent copper; co-occurs with over-tight routing. Same "
        "adjustment as clearance_violation.",
    ),
    "track_dangling": (
        "dangling_track",
        True,
        "The router left a stub with a free end. Retry with different pass/strategy settings.",
    ),
    "track_width": (
        "trace_narrower_than_board_minimum",
        False,
        "NOT fixable by re-routing: the autorouter must neck down to enter a pad that is "
        "itself narrower than the board's own min_track_width constraint, so no legal "
        "trace can reach that pad. This is a board design-rule/footprint conflict -- "
        "either lower min_track_width or use a footprint with larger pads. Escalated.",
    ),
    "lib_footprint_mismatch": (
        "library_footprint_mismatch",
        False,
        "Pre-existing and unrelated to routing: the board's embedded footprint differs "
        "from the library's. Escalated, never retried against.",
    ),
    # Observed for real on KRT's `fab` policy output (P4-05): the router
    # delivered vias/drills/annular rings below the board's own minimums.
    # Same shape as track_width above -- a rule-vs-delivered conflict, not
    # something a re-route at the same policy can fix.
    "via_diameter": (
        "via_smaller_than_board_minimum",
        False,
        "A via was placed smaller than the board's min_via_diameter. With KiCadRoutingTools this is "
        "escalation='fab' doing what it was asked (relaxing the board's floors); re-run with "
        "escalation='board' for rule-respecting copper, or lower the board's minimum deliberately.",
    ),
    "drill_out_of_range": (
        "via_smaller_than_board_minimum",
        False,
        "A via drill is below the board's min_through_hole_diameter -- same cause and remedy as via_diameter.",
    ),
    "annular_width": (
        "via_smaller_than_board_minimum",
        False,
        "A via's annular ring is below the board's min_via_annular_width -- same cause and remedy as via_diameter.",
    ),
}


def _read_board_constraints(pcb_path: str | Path) -> dict:
    """Read the design constraints DRC will actually enforce, from the
    sibling `.kicad_pro`. Read-only -- this never writes a KiCad file. When the file is
    missing, unreadable, holds a value of a wrong type or one KiCad does not apply as written, only ``not_read`` with the reason: that
    must not break routing, and must not read as a board without constraints.
    """
    project = Path(pcb_path).with_suffix(".kicad_pro")
    if not project.is_file():
        return {"not_read": f"there is no {project.name}"}
    data, why = rule_files.load_typed(project)
    if data is not None and (unapplied := rule_files.unapplied_values(data)):
        data, why = None, f"{project.name} states values KiCad is not shown to apply as written ({unapplied})"
    if data is None:
        return {"not_read": why}
    return data.get("board", {}).get("design_settings", {}).get("rules", {})


def _raw_reference(node: Any) -> str:
    """A raw footprint's reference: ``(property "Reference" "R1")`` or ``(fp_text reference "R1")``; "" if none."""
    for child in node.children:
        if child.is_atom or len(child.values) < 2:
            continue
        if (child.name, child.values[0]) in (("property", "Reference"), ("fp_text", "reference")):
            return str(child.values[1])
    return ""


def _raw_layer(node: Any) -> str:
    for child in node.children:
        if not child.is_atom and child.name == "layer" and child.values:
            return str(child.values[0])
    return ""


def _same_footprint(model: Any, raw: Any) -> bool:
    ref, raw_ref = getattr(model, "reference", "") or "", _raw_reference(raw)
    return not (ref and raw_ref and ref != raw_ref)


def _same_zone(model: Any, raw: Any) -> bool:
    layer, raw_layer = getattr(model, "layer", "") or "", _raw_layer(raw)
    return not (layer and raw_layer and layer != raw_layer)


_direct_uuid = raw_geometry.direct_uuid
_align_raw = raw_geometry.align_raw


def _pre_existing_filled_zone_report(board: Any, root: Any) -> dict | None:
    """archived backlog P4-06: a pre-existing FILLED COPPER ZONE (a pour/plane;
    a KiCad keepout rule area is a different `Zone.keepout is not None` case)
    is no routing obstacle for a net other than the zone's own in
    KiCadRoutingTools, and is not shown to be one for Freerouting.

    Read in KRT's obstacle code and KiCad's exporter, and reproduced with KRT:

    * KiCadRoutingTools' `obstacle_map.build_base_obstacle_map` -- the
      function that turns board state into the grid cells its A* router
      will not cross -- stamps BGA exclusion boxes, existing segments/
      vias/pads belonging to nets NOT currently being routed, board-edge
      clearance, KiCad native `(zone (keepout ...))` rule areas, and
      drill-hole clearance. A copper-pour `Zone`'s fill polygon never
      appears in that function, and KRT's own
      `docs/routing-architecture.md` independently confirms the omission
      -- it enumerates the identical 7 obstacle types the code builds and
      likewise never lists copper pours. Every other place KRT reads
      `pcb_data.zones` (`routing_common.filter_already_routed`,
      `check_connected`, `single_ended_routing`'s fill-model credit) is
      bookkeeping for "is THIS zone's OWN net already connected" or
      "steer softly near this zone's edge" (`plane_fragility`'s cost
      field) -- never a hard block fed to the grid for a DIFFERENT net.
    * The Freerouting path uses KiCad's ``pcbnew.ExportSpecctraDSN`` (since
      build ticket 46), which exports a zone's outline as a plane rather than
      its stored fill; whether Freerouting keeps clear of a pre-existing
      stored fill is not measured. (The older
      ``kicad_tools.export.dsn.KiCadToDSNExporter`` -- no longer used here --
      likewise exports top-level non-keepout zone outlines with a net and >=3
      points as ``(plane ...)`` even without stored fill.)
    * Reproduced directly (2026-09-12): a 3-pad fixture with a real,
      `kicad-cli`-filled GND zone straddling the direct path between two
      LED_ANODE pads, routed through KRT with `--escalation board`,
      produced a track AND a via landing with **0.0mm actual clearance**
      against the GND zone -- confirmed by real `kicad-cli pcb drc`
      against the board's own 0.3mm zone-clearance rule. Same failure
      shape as a real board's 12 real shorts, including a power rail
      shorted directly to another.
    * An outline-only zone (no stored ``filled_polygon`` / ``fill_segments``)
      has no stored fill copper in the file to be routed through before KiCad
      refills. For KRT this is measured in ``rung_backends._pour_problem``
      (ticket 23, KRT 0.22.0 + the real gate: no short and no clearance
      error under refill) and Protocol 10 on rung 1 (``docs/TESTING.md``).

    ``root`` is the raw board (``write_layer.load``): a zone's stored fill and net are read
    from its own S-expression through the shared reader (hard rule 2), never ``Zone.is_filled``
    (which is ``True`` for any ``(fill yes ...)``, even an outline-only zone with no stored
    fill; issue 744) or ``Zone.filled_polygons``. A net of an unknown form, or a zone the raw
    board lacks, raises ``raw_geometry.RawGeometryError`` (the caller refuses).

    Returns None if the board has no zone with stored fill (a non-empty ``filled_polygon`` or
    legacy KiCad 5 ``fill_segments``). A board with only keepout rule areas without stored fill,
    unfilled zone definitions, or outline-only zones (no stored fill to be routed through) is
    allowed; a ``keepout`` child cannot hide stored fill. Otherwise returns a dict naming every
    zone with stored fill, for an evidence-gated refusal -- never a silent skip.
    """
    zones = list(getattr(board, "zones", []) or [])
    raw_zones = [c for c in root.children if not c.is_atom and c.name == "zone"]
    if not zones and not raw_zones:
        return None
    # Top-level zones only: the model's ``zones`` does not list footprint-nested ones (they stay unread, as before).
    raw_of = dict(zip(map(id, zones), _align_raw(zones, raw_zones, "zone", _same_zone), strict=True))

    pours = [zone for zone in zones if route_selection.has_stored_fill(raw_of[id(zone)])]
    if not pours:
        return None
    nets = raw_geometry.net_table(root)
    def _entry(zone: Any) -> dict:
        entry = {"net": raw_geometry.net_name(raw_of[id(zone)], nets), "layer": zone.layer,
                 "priority": getattr(zone, "priority", 0)}
        many = raw_geometry.child(raw_of[id(zone)], "layers")
        if many is not None:  # "layer" is only the first of a zone on several layers
            entry["layers"] = [str(v) for v in many.values]
        return entry

    return {"filled_zone_count": len(pours), "filled_zones": [_entry(zone) for zone in pours]}


def _unrouted_nets_from_status(status: dict) -> list[dict]:
    """Group `routing_status()['unrouted_pads']` into real per-net routing
    failures.

    Filters out single-pad nets: KiCad auto-names every unconnected IC pin
    into its own `unconnected-(U1-PA2-Pad1)` net, which has exactly one pad
    and by definition needs no routing. Counting those as routing failures
    is what made the raw ratsnest read as 18 "unrouted pads" on a board with
    exactly one genuinely unrouted connection.
    """
    by_net: dict[str, list[str]] = {}
    for entry in status.get("unrouted_pads", []) or []:
        if len(entry) < 3:
            continue
        reference, pad, net = entry[0], entry[1], entry[2]
        by_net.setdefault(str(net), []).append(f"{reference}-{pad}")
    return [
        {"net": net, "pads": sorted(pads), "pad_count": len(pads)}
        for net, pads in sorted(by_net.items())
        if len(pads) >= 2
    ]


def _diagnose_routing(drc_summary: dict, status: dict, constraints: dict, freerouting: dict | None) -> dict:
    """Turn a real DRC report + ratsnest into categorized, actionable causes."""
    counts: dict[str, int] = {}
    examples: dict[str, str] = {}
    for violation in drc_summary.get("violations", []):
        vtype = violation.get("type") or "unknown"
        counts[vtype] = counts.get(vtype, 0) + 1
        examples.setdefault(vtype, violation.get("description") or "")

    categories: list[dict] = []
    for vtype, count in sorted(counts.items(), key=lambda kv: -kv[1]):
        category, adjustable, adjustment = _VIOLATION_CATEGORIES.get(
            vtype, ("uncategorized_violation", False, "No known routing-parameter adjustment for this DRC type.")
        )
        categories.append(
            {
                "category": category,
                "drc_type": vtype,
                "count": count,
                "example": examples.get(vtype, "")[:300],
                "routing_adjustable": adjustable,
                "suggested_adjustment": adjustment,
            }
        )

    unrouted = _unrouted_nets_from_status(status)
    if unrouted:
        plateaued = bool(freerouting and freerouting.get("optimizer_plateaued"))
        categories.append(
            {
                "category": "unrouted_net",
                "drc_type": "unconnected_items",
                "count": len(unrouted),
                "example": ", ".join(f"{u['net']} ({'/'.join(u['pads'])})" for u in unrouted[:5]),
                "routing_adjustable": True,
                "suggested_adjustment": (
                    "Freerouting reported its optimizer plateaued, so more passes provably will "
                    "not help -- try a different optimization/selection strategy instead."
                    if plateaued
                    else "Retry with more passes, then with a different optimization strategy."
                ),
            }
        )

    if freerouting and freerouting.get("ignored_layers"):
        categories.append(
            {
                "category": "padstack_on_non_copper_layer_ignored",
                "drc_type": None,
                "count": len(freerouting["ignored_layers"]),
                "example": (
                    "Freerouting could not place padstacks declared on "
                    f"{', '.join(freerouting['ignored_layers'])}: the DSN names a layer that is "
                    "not in its layer structure. Reported rather than hidden."
                ),
                "routing_adjustable": False,
                "suggested_adjustment": "Export-side issue; no routing parameter affects it.",
            }
        )

    return {
        "categories": categories,
        "unrouted_nets": unrouted,
        "board_constraints": {
            key: constraints.get(key)
            for key in ("min_track_width", "min_clearance", "min_hole_clearance", "min_via_diameter", "not_read")
            if key in constraints
        },
        "freerouting_self_report": freerouting or {},
        # the counts above come from lists KiCad cut off
        **({"at_least": drc_summary["at_least"]} if "at_least" in drc_summary else {}),
    }


# ---------------------------------------------------------------------------
# P4-03 retry loop.
# ---------------------------------------------------------------------------


ZONE_FILL_NOTE = (
    "The DRC counts come from a run that refilled every zone fill on a scratch copy. No refill is "
    "written to the board: its zones keep the fills they had, which may not fit the new copper; "
    "propose_zone_refill refills them."
)


def _refilled_report(pcb_path: str | Path) -> dict:
    """One kicad-cli DRC of ``pcb_path`` with the zones refilled in memory, never saved (issue 917: against the
    stored fills new copper counts as errors that a refill removes). Call it on a scratch copy. Raises when KiCad
    did not run or the report lacks a list, so that an unread board never counts as clean. ``net_comparison``
    (``net_propagation.board_check``) comes from the same run (issue 927)."""
    kicad_cli.ensure_kicad_cli_on_path()
    report, comparison = net_propagation.drc_with_comparison(pcb_path)
    report["net_comparison"] = comparison
    for key in ("violations", "unconnected_items"):
        if not isinstance(report.get(key), list):
            raise kicad_cli.KicadCliError(f"the DRC report holds no list of {key}")
    return report


def _drc_counts(report: dict) -> dict:
    """The counts of one report. An error is what the acceptance gate calls one (``verify_board``). ``at_least``
    names the lists KiCad cut off at its limit (``drc_limits``)."""
    from boardproof import verify_board

    violations = report["violations"]
    cut = sorted(drc_limits.truncated_codes(report))
    return {
        **net_propagation.warning_fields(report["net_comparison"], "0 errors"),
        "violation_count": len(violations),
        "error_count": sum(1 for v in violations if verify_board._severity_class(v) == "error"),
        "unconnected_count": len(report["unconnected_items"]),
        **_short_fields(violations, report["net_comparison"]),
        **({"at_least": f"KiCad stops listing {', '.join(cut)} at its limit: a count that holds them means at least "
                        "that many"} if cut else {}),
    }


def _short_fields(violations: list, comparison: dict) -> dict:
    """``short_count``: KiCad's shorting findings plus the copper whose file net differs from KiCad's (issue 931:
    KiCad's DRC judges its own nets and lists none of these). ``None``, never 0, without that comparison."""
    if comparison["status"] != "complete":
        return {"short_count": None}
    listed = sum(1 for v in violations if v.get("type") in _SHORT_VIOLATION_TYPES)
    differing = comparison["net_differences"]
    if not differing:
        return {"short_count": listed}
    return {"short_count": listed + differing,
            "short_count_includes": f"{listed} shorting finding(s) of KiCad's DRC and {differing} copper item(s) whose "
                                    "file net differs from KiCad's (net_comparison); each is a short or a wrong "
                                    "connection until looked at"}


def _drc_summary(pcb_path: str | Path) -> dict:
    """The counts of a trial board (a scratch copy), with its violations."""
    report = _refilled_report(pcb_path)
    return {"violations": report["violations"], **_drc_counts(report), **_open_nets(pcb_path, report)}


def _open_nets(pcb_path: str | Path, report: dict) -> dict:
    """The nets of the report's unconnected entries (``report_nets.BoardNets``). ``open_nets_complete`` is true only
    when ``open_nets`` is proven to name them all: KiCad did not cut its list and every entry's net can be told."""
    entries = report["unconnected_items"]
    try:
        board = report_nets.BoardNets.of_board(write_layer.load(pcb_path))
        nets = [board.of_entry(entry) for entry in entries]
    except Exception:  # noqa: BLE001 - no net is guessed: every entry counts as unknown
        nets = [None] * len(entries)
    unknown = nets.count(None)
    complete = len(entries) < drc_limits.list_limit("unconnected_items") and not unknown
    return {"open_nets": sorted({n for n in nets if n}), "open_links_net_unknown": unknown, "open_nets_complete": complete,
            **({"open_links_by_net": dict(counts)} if (counts := Counter(n for n in nets if n)) else {})}


def _open_note(path: Path, summary: dict | None) -> str:
    """The sentence about connections the best attempt leaves open; "" when it leaves none."""
    count = (summary or {}).get("unconnected_count")
    if not count:
        return ""
    names = list(summary.get("open_nets") or [])
    if unknown := summary.get("open_links_net_unknown"):
        names.append(f"{unknown} link(s) whose net cannot be told")
    names = " and ".join((", ".join(names[:-1]), names[-1])) if len(names) > 1 else "".join(names)
    cut = count >= drc_limits.list_limit("unconnected_items")
    note = f"{'at least ' if cut else ''}{count} connection(s) stay open with this route: "
    if not summary.get("open_nets_complete"):
        note += "at least these (KiCad's list is cut off, or not every link's net is named): "
    note += f"{names}. "
    if track_lock.items(write_layer.load(path)):
        note += ("Tracks and vias already on the board are not moved (KiCadRoutingTools gets them locked, Freerouting "
                 "fixed), so existing copper may be what blocks them. ")
    return note


def _before_route(board: Path, scratch: Path) -> tuple[dict, dict]:
    """``(counts, report)`` of the board before the route, measured as the trial boards are: on a ``_trial_copy``."""
    report = _refilled_report(_trial_copy(board, scratch))
    return _drc_counts(report), report


def _drc_of_board(pcb_path: str | Path) -> dict:
    """The counts of the user's board as it is, measured on a copy of its project as the gate makes it; a run
    that cannot happen says so."""
    from boardproof import verify_board

    try:
        with verify_board._graded_copy(Path(pcb_path)) as copy:
            return _drc_counts(_refilled_report(copy))
    except Exception as exc:  # noqa: BLE001 - a missing measurement is reported, never replaced by zero
        return {"status": "incomplete", "reason": f"DRC with refilled zones could not run: {exc}"}


def _comparison_note(attempts: list[dict]) -> dict:
    """A warning for a proposal that ranked attempts by counts KiCad cut off."""
    graded = [a["drc_summary"] for a in attempts if "drc_summary" in a]
    if len(graded) < 2 or not any("at_least" in summary for summary in graded):
        return {}
    return {"comparison_note": "KiCad cut a list off at its limit in at least one attempt, so the counts there mean "
                               "at least that many and the chosen attempt is not proven to have the fewest findings."}


_SHORTS_NOT_KNOWN = 10 ** 9  # ranks behind every known count


def _score_report(score: tuple[int, int, int]) -> dict:
    return {"shorts": None if score[0] == _SHORTS_NOT_KNOWN else score[0], "unconnected": score[1], "violations": score[2]}


def _route_score(summary: dict) -> tuple[int, int, int]:
    """Lower is better. Shorts dominate (a short is a hard failure), then
    missing connections, then remaining violations.

    This exists because Freerouting's own score cannot be trusted to rank
    attempts -- module docstring finding #7.
    """
    shorts = summary.get("short_count", 0)
    return (_SHORTS_NOT_KNOWN if shorts is None else shorts, summary.get("unconnected_count", 0),
            summary.get("violation_count", 0))


_PIN_TRACKS_RULE = (
    "A spec is a track from pad to pad, {from: \"U4.12\", to: \"R5.1\"}, or one straight segment {start, end}. "
    "from and to are each a pad name (reference.number), a point [x, y] or a place on a track {net: \"GND\", near: [x, y]}: "
    "the nearest point of a straight track of that net on the layer, as the board was before the call, within 0.5 mm; "
    "none, two places equally near or an arc there refuse; via (optional) lists waypoints, each a point "
    "or a step from the point before ({dx: 1.2}), no copper via is placed. Each leg bends once at 45 degrees, the straight "
    "part first, except a leg into a named pad that does not start at one, which takes the diagonal first; bend (straight_first, diagonal_first, direct) sets all legs. "
    "For these specs net is the net of the pads and track ends, width_mm is the net class width and layer is F.Cu where both pads are on "
    "it, else the one layer they share; pin_tracks names what was taken. Pads of different nets, a pad name that is not "
    "one pad and anything else not proven refuse the whole call. duplicates_partly_skipped names such a spec of which "
    "only some segments were new. A segment spec takes width_mm 0.25, layer F.Cu and no "
    "net when they are left out. "
)


_TRACE_FRAME_RULE = (
    "Coordinates (start, end, from, to, via) are BOARD-LOCAL millimetres, the frame of the placement tools: "
    "local (0,0) is the top-left corner of the bounding box of the top-level Edge.Cuts gr_* "
    "items (Edge.Cuts items inside footprints are not counted), so the file gets page = local "
    "+ origin_mm, rounded to 1 nm; the aux axis origin and the grid origin play no part. "
    "Refused, nothing written, when the raw outline and the origin kicad_tools applies "
    "disagree; without any outline, or with an Edge.Cuts item kicad_tools cannot read, "
    "coordinates are page coordinates. "
    "Results carry origin_mm, origin_rule and frame (frame says when the corner is not exact)."
)


def _round_new_copper_to_nm(board: Any, before: set[int]) -> None:
    """kicad_tools' add_trace/add_via write ``local + board_origin`` as a raw float sum
    (``116.4 + 53.5`` -> ``169.89999999999878``, build ticket 329); round the start/end/at
    atoms of the nodes appended since ``before`` (child ids) to 1 nm, KiCad's internal unit."""
    for node in board._sexp.children:
        if id(node) in before or node.is_atom or node.name not in ("segment", "via"):
            continue
        for tag in ("start", "end", "at"):
            child = node.find(tag)
            if child is None:
                continue
            for i, atom in enumerate(child.children[:2]):
                if atom.is_atom:
                    write_layer.set_number(child, i, round(float(str(atom.value)), 6))


def _apply_specs_to_board(board: Any, trace_specs: list[dict], via_specs: list[dict], *, keep_every: bool = False,
                          locked: bool = False) -> dict:
    """The one apply path both backends and confirm_route share. Via specs
    carry `size_mm`/`drill_mm`/`layers` from the routed copy (`route_delta`, for KRT and,
    since build ticket 46, for Freerouting), so the via the router sized is what lands; a
    spec without them falls back to kicad_tools' 0.6/0.3 mm defaults. kicad_tools skips a
    spec that agrees to 1 um with copper already on the board or written before it, unless
    ``keep_every`` (a routed copy's items are all written, issue 895); returns how many specs
    it skipped and the via specs it wrote, in order."""
    skipped = {"segments": 0, "vias": 0}
    written_vias: list[dict] = []
    before = {id(c) for c in board._sexp.children}
    for spec in trace_specs:
        added = board.add_trace(
            tuple(spec["start"]), tuple(spec["end"]), width=spec["width_mm"], layer=spec["layer"], net=spec["net"],
            dedupe=not keep_every,
        )
        if not added:
            skipped["segments"] += 1
    for spec in via_specs:
        kwargs: dict[str, Any] = {"net": spec["net"], "dedupe": not keep_every}
        if spec.get("size_mm") is not None:
            kwargs["size"] = spec["size_mm"]
        if spec.get("drill_mm") is not None:
            kwargs["drill"] = spec["drill_mm"]
        if spec.get("layers"):
            kwargs["layers"] = tuple(spec["layers"])
        if board.add_via(spec["x"], spec["y"], **kwargs) is None:
            skipped["vias"] += 1
        else:
            written_vias.append(spec)
    _round_new_copper_to_nm(board, before)
    if locked:
        for node in track_lock.items(board._sexp):
            if id(node) not in before:
                track_lock.set_lock(node, True)
    return {"duplicates_skipped": skipped, "written_via_specs": written_vias}


WRITE_NOT_VERIFIED = "write_not_verified"

# The `note` of every success output whose counts can all be 0 (confirm_route, and
# placement's confirm_placement_optimization): a 0 there reads like a verdict and is not one (build
# ticket 60). tests/test_output_gate_wording.py checks these outputs and scans src for
# the two keys written without a note, in the forms it lists there (not every form).
GATE_NOTE = (
    "A count of 0 here (drc_after) comes from a single check, not the "
    "acceptance gate, and is not a verdict on this board. Only a verify_board PASS is a "
    "verdict; run verify_board."
)


def _apply_specs(
    board_path: str | Path,
    trace_specs: list[dict],
    via_specs: list[dict],
    *,
    expected_copper: list | None = None,
    locked: bool = False,
) -> dict:
    """Add the specs to the board through the write layer, verified before it replaces
    (docs/ARCHITECTURE.md decision 4). The check runs on the temporary sibling, from a fresh
    parse of it:

    * the write landed: the reload is the saved tree, and is the source plus exactly the
      nodes added (``_self_check.reload_differences``);
    * the intended change: one ``(segment ...)`` per trace spec and one ``(via ...)`` per via
      spec (without ``expected_copper``: less the duplicates to 1 um that kicad_tools skipped,
      reported), each via with the size and drill its spec names;
    * with ``expected_copper`` (the routed copy's new copper from its raw S-expressions,
      ``import_ses_with_kicad``): the board's new copper is exactly that, item by item at
      1 nm, two alike counted twice (that nothing was removed is the first check's).

    On a mismatch the board is untouched and ``WriteLayerError(WRITE_NOT_VERIFIED, ...)``
    names the differences. Returns the bounded check and the skipped duplicates."""

    from boardproof import _self_check

    board_path = Path(board_path)
    source = write_layer.load(board_path)
    board = write_layer.load_pcb(board_path)
    before = {id(c) for c in board._sexp.children}
    applied = _apply_specs_to_board(board, trace_specs, via_specs, keep_every=expected_copper is not None,
                                    locked=locked)
    written = [c for c in board._sexp.children if id(c) not in before]
    skipped = applied["duplicates_skipped"]
    check: dict = {"duplicates_skipped": skipped}

    def verify(temp: Path) -> None:
        reloaded = write_layer.load(temp)
        differences = _self_check.reload_differences(
            source=source, removed=[], written=written, memory=board._sexp, reloaded=reloaded
        )
        problems = []
        if differences["missing"] or differences["unexpected"]:
            problems.append(_self_check.describe(differences))
        new_segments = [n for n in written if n.name == "segment"]
        new_vias = [n for n in written if n.name == "via"]
        want_segments = len(trace_specs) - skipped["segments"]
        want_vias = len(via_specs) - skipped["vias"]
        if (len(new_segments), len(new_vias)) != (want_segments, want_vias):
            problems.append(f"{len(new_segments)} segments and {len(new_vias)} vias written, "
                            f"{want_segments} and {want_vias} intended")
        reread = [n for n in track_lock.items(reloaded) if raw_geometry.direct_uuid(n)
                  in {raw_geometry.direct_uuid(w) for w in new_segments + new_vias}]
        if locked and not all(placement_anchor.is_locked(n) for n in reread):
            problems.append("new copper was not written locked")
        for spec, node in zip(applied["written_via_specs"], new_vias, strict=False):
            for tag, key in (("size", "size_mm"), ("drill", "drill_mm")):
                if spec.get(key) is not None and _number(node, tag) != round(float(spec[key]), 6):
                    problems.append(f"via at ({spec['x']}, {spec['y']}): {tag} {_number(node, tag)} written, "
                                    f"{spec[key]} asked")
        if expected_copper is not None:
            # Copper removed from the board needs no check here: reload_differences above
            # already reports every source node missing from the reload.
            try:
                have = raw_copper_delta(source, reloaded)["added"]
            except raw_geometry.RawGeometryError as exc:  # unreadable net: the write is not verified
                raise write_layer.WriteLayerError(
                    WRITE_NOT_VERIFIED, f"a net of the written board is unreadable: {exc}", file=str(board_path),
                ) from exc
            want = Counter(tuple(tuple(v) if isinstance(v, list) else v for v in key) for key in expected_copper)
            if have != want:
                missing, extra = want - have, have - want
                problems.append(
                    f"the board's new copper is not the routed copy's: {sum(missing.values())} routed items "
                    f"missing (e.g. {list(missing)[:2]}), {sum(extra.values())} not routed "
                    f"(e.g. {list(extra)[:2]})"
                )
        check.update(_self_check.bounded(differences))
        if problems:
            raise write_layer.WriteLayerError(
                WRITE_NOT_VERIFIED, "the written board is not the intended change: " + "; ".join(problems),
                mismatches=problems, file=str(board_path),
            )

    write_layer.save_pcb(board, board_path, verify=verify)
    return check


def _trial_copy(pcb_path: Path, dest_dir: Path) -> Path:
    """Copy a board plus its sibling project/rules/library files into a
    scratch directory.

    The `.kicad_pro` matters: it carries `min_track_width`/`min_clearance`,
    so a DRC run (or a KRT invocation -- KRT reads the sibling `.kicad_pro`
    for netclass defaults) against a bare copied `.kicad_pcb` would silently
    score against KiCad's/the STOCK netclass's defaults instead of the
    board's real per-netclass constraints (archived backlog P4-09: this produced
    18 real, hidden `Power_20A`-netclass clearance violations on a real
    board). `.kicad_dru` (custom design rules) and `fp-lib-table`/
    `sym-lib-table` (library resolution) matter for the same reason --
    without them, KRT/kicad-cli only ever see the board's built-in-default
    view of itself, never its real, fully-configured one.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    trial = dest_dir / pcb_path.name
    shutil.copyfile(pcb_path, trial)  # not copy: a trial board is saved into, whatever the source's mode (issue 534)
    for suffix in (".kicad_pro", ".kicad_prl", ".kicad_dru"):
        sibling = pcb_path.with_suffix(suffix)
        if sibling.is_file():
            shutil.copyfile(sibling, trial.with_suffix(suffix))
    for table_name in ("fp-lib-table", "sym-lib-table"):
        sibling = pcb_path.parent / table_name
        if sibling.is_file():
            shutil.copyfile(sibling, dest_dir / table_name)
    return trial


_PRIORITIZED_SELECTION = {
    "label": "prioritized_selection",
    "reason": (
        "A different net order: Freerouting's prioritized selection strategy. The board's "
        "net-class widths and clearances stay as KiCad exported them (build ticket 46)."
    ),
    "optimization_strategy": None,
    "selection_strategy": "prioritized",
}


def _plan_next_attempt(categories: list[dict], freerouting: dict, already_tried: list[dict]) -> dict | None:
    """Pick the next parameter adjustment from the diagnosis -- the part that
    makes this a diagnose-and-retry loop rather than "re-run and hope".

    The levers are Freerouting's own: passes, optimization strategy, selection
    strategy (the protocol's Freerouting levers). Widths and clearances are never a
    lever: KiCad's DSN carries every net class's own rules, and the earlier
    "narrower_traces" retry rewrote every `(width)` and `(clearance)` of the DSN to
    one value, flattening the classes (build ticket 46 removed it).

    Returns None when nothing left is worth trying, so the loop stops early
    instead of burning its remaining budget (e.g. a board whose only
    remaining problems are design-rule conflicts routing cannot fix).
    """
    present = {c["category"] for c in categories if c.get("routing_adjustable")}
    tried_labels = {a["label"] for a in already_tried}
    candidates: list[dict] = []

    tight = {"clearance_violation", "short_circuit", "hole_clearance_violation", "solder_mask_bridge"}
    if present & tight:
        candidates.append({
            "label": "global_optimization_strategy",
            "reason": (
                "Clearance/short/hole-clearance violations present: retry with Freerouting's "
                "global optimization strategy; the net-class rules stay as the board defines them."
            ),
            "optimization_strategy": "global",
            "selection_strategy": None,
        })
        candidates.append(_PRIORITIZED_SELECTION)

    if "unrouted_net" in present or "dangling_track" in present:
        if freerouting.get("optimizer_plateaued"):
            candidates.append({
                "label": "global_optimization_strategy",
                "reason": (
                    "Nets remain unrouted and Freerouting reported its optimizer plateaued, so "
                    "more passes provably will not help -- switching optimization strategy instead."
                ),
                "optimization_strategy": "global",
                "selection_strategy": None,
            })
        else:
            candidates.append({
                "label": "more_passes",
                "reason": "Nets remain unrouted and the optimizer had not plateaued -- retry with more passes.",
                "optimization_strategy": None,
                "selection_strategy": None,
                "pass_multiplier": 4,
            })
        candidates.append(_PRIORITIZED_SELECTION)

    for candidate in candidates:
        if candidate["label"] not in tried_labels:
            return dict(candidate)
    return None


# ---------------------------------------------------------------------------
# P4-05: KiCadRoutingTools backend -- shares the scorer, the diagnosis
# categories, the trial-copy discipline and the checkpoint above; only the
# router-specific levers differ.
# ---------------------------------------------------------------------------

_KRT_FINER_GRID_MM = 0.05
_KRT_MORE_ITERATIONS = 800_000  # 4x KRT's default --max-iterations (200000)


def _plan_next_krt_attempt(categories: list[dict], router_log: dict, already_tried: list[dict]) -> dict | None:
    """KRT's retry levers, each backed by a signal the tool actually emits.

    * `finer_grid` -- KRT's own hint for fine-pitch pads ("boxed in by static
      obstacles ... try a finer grid", plus a `boxed_in` verdict per net in
      its JSON summary). Measured on the golden board under the pinned
      board floor: 3 open nets -> 2, still 0 violations.
    * `more_iterations` -- only when a net failed WITHOUT a boxed-in
      verdict; KRT states that when the search is exhausted against static
      obstacles a bigger budget provably does not help, so it is not spent
      there.

    Clearance/short violations are deliberately not retried against:
    under `board` policy the floor is already pinned (a violation there is
    a KRT defect worth reporting, not a knob), `fab` is the caller's
    explicit opt-in to descents, and `off` routes at exact sizes.
    """
    present = {c["category"] for c in categories if c.get("routing_adjustable")}
    tried_labels = {a["label"] for a in already_tried}
    last_plan = already_tried[-1].get("plan", {}) if already_tried else {}
    if "unrouted_net" not in present and "dangling_track" not in present:
        return None
    failed = set(router_log.get("failed_nets") or [])
    boxed = set(router_log.get("boxed_in_nets") or [])
    if "finer_grid" not in tried_labels and (boxed or failed or "unrouted_net" in present):
        return {
            "label": "finer_grid",
            "reason": (
                "Nets remain open and KiCadRoutingTools reports them boxed in by static obstacles "
                f"({', '.join(sorted(boxed)) or 'per its failed-net list'}); its own hint for fine-pitch pads is a "
                f"finer routing grid -- retrying with --grid-step {_KRT_FINER_GRID_MM}."
            ),
            "grid_step_mm": _KRT_FINER_GRID_MM,
            "max_iterations": last_plan.get("max_iterations"),
        }
    if "more_iterations" not in tried_labels and (failed - boxed):
        return {
            "label": "more_iterations",
            "reason": (
                f"Net(s) {', '.join(sorted(failed - boxed))} failed without a boxed-in verdict, so the search "
                f"budget, not static geometry, is the limit -- retrying with --max-iterations {_KRT_MORE_ITERATIONS}."
            ),
            "grid_step_mm": last_plan.get("grid_step_mm"),
            "max_iterations": _KRT_MORE_ITERATIONS,
        }
    return None


def _diagnose_krt_routing(
    drc_summary: dict, status: dict, constraints: dict, router_log: dict, floors: dict, escalation: str
) -> dict:
    """The shared P4-03 diagnosis, with KRT's real signals in place of
    Freerouting's: `boxed_in` verdicts steer the unrouted-net suggestion,
    and a `router_relaxed_board_rules` category is added whenever KRT's own
    self-report shows copper delivered below the board's floor."""
    diagnosis = _diagnose_routing(drc_summary, status, constraints, None)
    boxed = set(router_log.get("boxed_in_nets") or [])
    for category in diagnosis["categories"]:
        if category["category"] == "unrouted_net":
            category["suggested_adjustment"] = (
                "KiCadRoutingTools reports these pads boxed in by static obstacles (neighbouring pads + "
                "clearance) -- retry with a finer grid; if that fails too, the board's own rules do not fit "
                "the footprint pitch (see docs/ARCHITECTURE.md's meta-finding) and only a rule/footprint change helps."
                if boxed
                else "Retry with a finer grid, then a larger search budget."
            )
        elif category["category"] in ("clearance_violation", "short_circuit", "hole_clearance_violation"):
            if escalation == "board":
                category["suggested_adjustment"] = (
                    "Unexpected under escalation='board': the board's own rules were pinned as a hard "
                    "--fab-overrides floor, so KiCadRoutingTools should not have produced this. Report upstream "
                    "with the attempt's router self-report; not retried against."
                )
                category["routing_adjustable"] = False
            elif escalation == "fab":
                category["suggested_adjustment"] = (
                    "Expected consequence of escalation='fab' (explicit opt-in): the router relaxed the "
                    "board's floors to reach connectivity. Re-run with escalation='board' for rule-respecting copper."
                )
                category["routing_adjustable"] = False
    descents = krt_backend.descents_below_floor(router_log, floors)
    if descents:
        diagnosis["categories"].append(
            {
                "category": "router_relaxed_board_rules",
                "drc_type": None,
                "count": len(descents),
                "example": "; ".join(
                    f"{d['rule']}: board floor {d['board_floor_mm']} mm, delivered {d['delivered_mm']} mm" for d in descents
                ),
                "routing_adjustable": escalation != "fab",
                "suggested_adjustment": (
                    "KiCadRoutingTools' own self-report shows copper below the board's floor. Under 'fab' this is "
                    "the opted-in behaviour; under 'board' it means the generated --fab-overrides floor was not "
                    "honoured -- a KRT defect to report upstream."
                ),
            }
        )
    diagnosis["kicad_routing_tools_self_report"] = {
        key: router_log.get(key)
        for key in (
            "failed_nets", "boxed_in_nets", "min_clearance_used_mm", "min_delivered_mm",
            "narrowed_count", "fab_tier_escalations", "rescue", "pad_pairs_open", "project_rule_writes",
            "fab_floor_relaxed",
        )
    }
    return diagnosis


def _krt_manufacturability(
    trial_pcb: Path, router_log: dict, manufacturer: str, layer_count: int, config_id: str | None = None
) -> dict:
    """The mandatory check for `escalation='fab'`: grade what KRT DELIVERED
    (its self-reported minimum clearance/track/via, overlaid onto the
    board's own rules) against the fab's published floor. Evidence-gated."""
    try:
        from boardproof.manufacturing_profiles import compare_to_profile
        from boardproof.manufacturing_profiles.board_rules import read_board_design_rules
        from boardproof.manufacturing_profiles.compare import copper_weight

        copper, basis = copper_weight(write_layer.load(trial_pcb), manufacturer, layer_count, None, config_id)
        board_rules = read_board_design_rules(trial_pcb)
        overlay = krt_backend.delivered_rules_overlay(board_rules, router_log)
        result = compare_to_profile(
            trial_pcb, manufacturer, layer_count, copper, board_result=overlay, config_id=config_id
        )
        result["copper_weight_basis"] = basis
        result["graded"] = (
            "the router's DELIVERED minimums (self-reported) overlaid on the board's own rules -- "
            "not the untouched project file, which would hide every descent"
        )
        result["delivered_overlay_mm"] = overlay.get("delivered_overlay", {})
        return result
    except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
        return _incomplete(f"manufacturability check failed: {exc}")


_KRT_ROUTING_NET_RE = re.compile(r"^\[\d+/\d+(?:\s*\(\d+\s*failed\))?\]\s*Routing\s+(?P<net>.+?)\s*\(id=\d+\)\s*$")
_KRT_BLOCKING_LINE_RE = re.compile(r"Blocking obstacles:\s*(?P<items>.+?)\s*(?:\[x(?P<repeat>\d+)\])?\s*$")
# The router's forms: NAME(2 track), NAME(1 pad), NAME(2 track, 1 pad), NAME(0). Items are split after a ")" only, so the
# comma inside a count stays; a name holding ", " is two items run together, one of them in a form not read here.
_KRT_BLOCKER_ITEM_RE = re.compile(r"^(?P<name>(?:(?!, ).)+)\((?:0|\d+ track(?:, \d+ pad)?|\d+ pad)\)$")


def parse_krt_blocking_lines(log_text: str, unread: list[str] | None = None) -> dict[str, "Counter[str]"]:
    """Parse KRT's real, verbose per-attempt routing log for "Blocking
    obstacles: NetA(N pad), NetB(M track) [xK]" lines, attributing each to
    the net being routed when they appeared (the preceding "[i/n] Routing
    <net> (id=X)" line).

    This is the same textual evidence a human would grep/read by hand to
    diagnose a stuck route (tickets 05/12 both did exactly this) -- doing it
    here means it doesn't have to be redone by hand on every future attempt.
    Distinct from, and does not replace, KRT's own structured `--json-out`
    `blockers` field (already parsed by `kicad_routing_tools.parse_route_log`
    into `router_log["blockers"]`, but never consumed downstream today):
    that one is net-name-only and reflects only nets STILL failed at the end
    of the whole run; this one is per-attempt and captures every stuck
    frontier along the way, weighted by KRT's own `[xN]` repeat-count for
    identical consecutive log lines (a stronger, repeated signal than a
    single occurrence).

    Returns: {failing_net_name: Counter({blocking_net_name: weighted_count})}

    ``unread``, when given, collects the text of every item not attributed: a form not read, or a line before any net.
    """
    from collections import Counter

    current_net: str | None = None
    result: dict[str, Counter] = {}
    for raw_line in log_text.splitlines():
        line = raw_line.strip()
        net_match = _KRT_ROUTING_NET_RE.match(line)
        if net_match:
            current_net = net_match.group("net").strip()
            continue
        block_match = _KRT_BLOCKING_LINE_RE.search(line)
        if not block_match:
            continue
        repeat = int(block_match.group("repeat")) if block_match.group("repeat") else 1
        if current_net is not None:  # the net stays in the answer even when none of its items is read
            result.setdefault(current_net, Counter())
        for item in re.split(r"(?<=\)), ", block_match.group("items")):
            item_match = _KRT_BLOCKER_ITEM_RE.match(item.strip())
            if item_match and current_net is not None:
                result[current_net][item_match.group("name")] += repeat
            elif unread is not None:
                unread.append(item.strip())
    return result


def _absolute_footprint_positions_by_net(board: Any, root: Any) -> dict[str, list[tuple[str, float, float]]]:
    """Real (ref, x_mm, y_mm) footprint anchors per net name, keyed by every
    net each footprint has at least one pad on.

    The anchor is the raw ``(at)`` of the footprint, in page coordinates: ``footprint.position`` of the model is
    relative to the outline's origin (ticket 876).

    Pad nets come from the raw board ``root`` through the shared reader (hard rule 2); an
    unknown net form, or a footprint the raw board lacks, raises ``raw_geometry.RawGeometryError``.
    """
    by_net: dict[str, list[tuple[str, float, float]]] = {}
    nets = raw_geometry.net_table(root)
    footprints = list(board.footprints)
    raw_fps = _align_raw(footprints, [c for c in root.children if not c.is_atom and c.name == "footprint"],
        "footprint", _same_footprint,
    )
    for fp, raw_fp in zip(footprints, raw_fps, strict=True):
        nets_here = {n for n in (raw_geometry.net_name(p, nets) for p in raw_fp.children
                                 if not p.is_atom and p.name == "pad") if n}
        if not nets_here:
            continue
        if raw_geometry.child(raw_fp, "at") is not None:
            x, y = raw_geometry.at_of(raw_fp, "footprint")[:2]
        else:  # the model's position is relative to the outline's origin, read here from the raw outline
            framed = board_frame.fields(root, board_frame.PAGE)
            if framed["origin_mm"] is None:
                raise raw_geometry.RawGeometryError(
                    f"a footprint without (at) and an origin that is not known exactly: {framed['origin_problem']}")
            (x, y), (ox, oy) = fp.position, framed["origin_mm"]
            x, y = x + ox, y + oy
        ref = getattr(fp, "reference", None) or getattr(fp, "ref", None) or "?"
        for net in nets_here:
            by_net.setdefault(net, []).append((ref, x, y))
    return by_net


def suggest_placement_fixes_for_congestion(
    pcb_path: str | Path,
    krt_log_text: str,
    *,
    proximity_mm: float = 15.0,
    max_suggestions: int = 10,
) -> dict:
    """Turn KRT's real per-attempt blocking evidence into specific,
    evidence-backed footprint-move suggestions -- automates the diagnosis
    step tickets 05/12 both did by hand (grep the log, eyeball which
    footprints are near the stuck cell, relocate them).

    Every suggestion cites real evidence: the failing net, the blocking net
    name, how many times KRT's search reported it as a frontier obstacle
    (`evidence_weight`), and the real board distance between the nearest
    footprint on each net -- never an unexplained recommendation. Diagnostic
    only: never moves anything itself, so it carries no dry-run/
    revision-token state (nothing to confirm).
    """

    unread: list[str] = []
    blocking_by_net = parse_krt_blocking_lines(krt_log_text, unread)
    told = {"unread_blockers": {"count": len(unread), "first": unread[0]}} if unread else {}
    if not blocking_by_net:
        return {
            "status": "complete",
            "suggestion_count": 0,
            "suggestions": [],
            **told,
            "note": "no 'Routing <net>' + 'Blocking obstacles:' pairs found in the given log text",
        }

    path = Path(pcb_path)
    if not path.is_file():
        return _incomplete(f"file not found: {pcb_path}")
    try:
        board = write_layer.load_pcb(path)
    except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
        return _incomplete(f"could not load board: {exc}")

    try:
        root = write_layer.load(path)
        positions_by_net = _absolute_footprint_positions_by_net(board, root)
    except Exception as exc:  # noqa: BLE001 - evidence-gated verdict; an unreadable net is no answer
        return _incomplete(f"could not read the board's pad nets: {exc}")

    framed = board_frame.fields(root, board_frame.PAGE)
    suggestions: list[dict] = []
    for failing_net, blockers in blocking_by_net.items():
        failing_positions = positions_by_net.get(failing_net, [])
        if not failing_positions:
            continue  # net name not resolvable on the CURRENT board (renamed/removed since the log was captured)
        for blocking_net, weight in blockers.most_common():
            if blocking_net == failing_net:
                continue
            blocker_positions = positions_by_net.get(blocking_net)
            if not blocker_positions:
                continue
            # Nearest (failing-net footprint, blocking-net footprint) pair -- the real,
            # board-accurate localization step. KRT's log prints grid cell coordinates,
            # not board-absolute mm with a known origin, so they aren't used here;
            # this real-footprint-distance approach sidesteps that ambiguity entirely.
            best: tuple[float, str, float, float, str, float, float] | None = None
            for f_ref, fx, fy in failing_positions:
                for b_ref, bx, by in blocker_positions:
                    if f_ref == b_ref:
                        continue
                    d = ((fx - bx) ** 2 + (fy - by) ** 2) ** 0.5
                    if best is None or d < best[0]:
                        best = (d, f_ref, fx, fy, b_ref, bx, by)
            if best is None or best[0] > proximity_mm:
                continue
            dist, f_ref, fx, fy, b_ref, bx, by = best
            suggestions.append(
                {
                    "failing_net": failing_net,
                    "blocking_net": blocking_net,
                    "evidence_weight": weight,
                    "near_footprint_on_failing_net": {"ref": f_ref, **board_frame.row_positions((fx, fy), framed["origin_mm"])},
                    "candidate_to_move": {"ref": b_ref, **board_frame.row_positions((bx, by), framed["origin_mm"])},
                    "distance_mm": round(dist, 3),
                    "reason": (
                        f"KiCadRoutingTools' real search reported net '{blocking_net}' as a frontier "
                        f"obstacle {weight}x while routing '{failing_net}'; the nearest real footprint "
                        f"on '{blocking_net}' ({b_ref}) is {dist:.2f}mm from a footprint on '{failing_net}' "
                        f"({f_ref}) -- consider relocating {b_ref} further away to relieve this."
                    ),
                }
            )

    suggestions.sort(key=lambda s: (-s["evidence_weight"], s["distance_mm"]))
    suggestions = suggestions[:max_suggestions]
    # What is left is every parsed pair without a listed suggestion, whatever the reason: none can be missed (issue 836).
    listed = {(s["failing_net"], s["blocking_net"]) for s in suggestions}
    pairs = [(net, other) for net, blockers in blocking_by_net.items() for other, _n in blockers.most_common() if other != net]
    left = [list(pair) for pair in pairs if pair not in listed]
    nets = {*blocking_by_net, *(other for _net, other in pairs)}
    unplaced = sorted(net for net in nets if not positions_by_net.get(net))
    return {
        "status": "complete",
        "suggestion_count": len(suggestions),
        "suggestions": suggestions,
        **framed,
        **({"not_suggested": {"pairs": len(left), "named": left[:10], "nets_without_footprint": {"count": len(unplaced), "named": unplaced[:10]}}} if left or unplaced else {}),
        **told,
        "note": (
            "Diagnostic only -- does not move anything itself. Apply via place_footprints "
            "(pass the target's real current rotation explicitly, see archived backlog P3-08) and "
            "re-verify with pcb_check_collisions afterward (watch for archived backlog P3-11 too)."
        ),
    }


def _router_exit_status(exit_code: int | None) -> str:
    """Interpret KRT's exit code: 0 clean; 3 is `--strict-sizes` ("something
    was delivered below its requested size"), a disclosure rather than a
    crash; anything else is a router failure and never reads as success."""
    if exit_code == 0:
        return "ok"
    if exit_code == krt_backend.STRICT_SIZES_EXIT_CODE:
        return "delivered_below_requested_size"
    return f"router_exit_nonzero:{exit_code}"


def _router_flags(record: dict) -> list[str]:
    """Reasons an attempt must not be confirmed silently: delivered below the
    requested size (exit 3 or a narrowed feature), an abnormal router exit,
    or a router version that differs from the pinned CLI snapshot."""
    flags: list[str] = []
    if record.get("strict_sizes_violated"):
        flags.append("strict_sizes_violated")
    status = str(record.get("router_exit_status") or "")
    if status.startswith("router_exit_nonzero"):
        flags.append(status)
    if not (record.get("version_check") or {}).get("matches", True):
        flags.append("router_version_mismatch")
    if record.get("existing_copper_lost"):
        flags.append("existing_copper_removed")
    return flags


def _attempt_rank(score: tuple, flags: list[str]) -> tuple:
    """Best-attempt ordering (lower wins). The real-DRC score decides first:
    a flagged attempt that is strictly better on shorts/unconnected/violations
    still wins (and then needs acknowledgement). Only on an EQUAL score does
    an unflagged attempt beat a flagged one."""
    return (tuple(score), 1 if flags else 0)


def _propose_with_kicad_routing_tools(
    path: Path,
    *,
    constraints: dict,
    unrouted_before: int,
    layer_count: int,
    max_attempts: int,
    timeout_seconds: int,
    escalation: str,
    manufacturer: str,
    config_id: str | None = None,
    bound: dict[str, str],
    select: Callable[[dict], route_selection.Selection],
) -> dict:
    """The KRT attempt loop. Same contract as the Freerouting loop in
    `propose_route_with_retry`: never writes `path`; every attempt routes a
    throwaway copy, its added copper is diffed out through `kicad_tools`,
    re-applied to a second throwaway copy and scored by real DRC there --
    so the scored board is byte-for-byte what `confirm_route` will build."""

    availability = krt_backend.check_availability()
    if availability.get("status") != "complete":
        return _incomplete(
            f"KiCadRoutingTools is not usable: {availability.get('reason')}" + _other_router("kicad_routing_tools"),
            router_availability=availability,
            install_hints=availability.get("install_hints", []),
        )

    try:
        floor_report = krt_backend.board_floor_overrides(path)
    except krt_backend.KicadRoutingToolsError as exc:
        return _incomplete(str(exc))
    floors = floor_report["floors"]
    clearance_mm = floors.get("clearance")
    attempts: list[dict] = []
    best: dict | None = None

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir)
        try:
            drc_before, report_before = _before_route(path, tmp_root / "before")
        except Exception as exc:  # noqa: BLE001 - without it no count can be told from the board's own
            return _incomplete(f"DRC with refilled zones of the board before the route could not run, nothing routed: {exc}")
        try:
            selection = select(report_before)
        except Exception as exc:  # noqa: BLE001 - a selection that cannot be made routes nothing
            return _incomplete(f"nothing routed: {exc}")
        overrides_path: Path | None = None
        if escalation == "board" and floors:
            overrides_path = krt_backend.write_fab_overrides(floors, tmp_root / "board_floor_overrides.txt")
        try:
            # 'fab' may go below the board's rules; a clearance per net would hold the Default class where it is
            class_flags = {} if escalation == "fab" else krt_backend.net_clearance_flags(path, tmp_root / "net_clearances.json")
            # KRT prices every obstacle of a call at the widest of these values among the nets it routes
            mixed = bool(class_flags) and len(set(krt_backend.net_clearances(path).values())) > 1
        except krt_backend.KicadRoutingToolsError as exc:
            return _incomplete(str(exc))
        clearance_policy = {
            "escalation": escalation,
            "clearance_mm_passed": clearance_mm,
            "clearance_source": floor_report["sources"].get("clearance"),
            "hard_floor_pinned": overrides_path is not None,
            "hard_floor_mm": floors if overrides_path is not None else {},
            "hard_floor_sources": floor_report["sources"] if overrides_path is not None else {},
            "floors_left_to_router_tier": floor_report["omitted"],
            "floor_notes": floor_report["notes"] if overrides_path is not None else [],
            "why": (
                "Measured (P4-05): --clearance alone does not bound KRT's rescue descents (8 clearance violations "
                "either way on the golden board); a --fab-overrides file pinning the board's own rules does "
                "(0 violations). Under 'board' both are passed."
                if escalation == "board"
                else "escalation='fab' is an explicit opt-in to descend below the board's floors; 'off' routes at exact sizes."
            ),
        }

        planned = 0  # attempts of the retry plan; a rerun without the net clearances is not one
        steering: dict = {}  # the attempt the next plan is made from: the last planned one, or its rerun when that won
        rerun: dict | None = None
        while rerun is not None or planned < max_attempts:
            attempt_index, is_rerun = len(attempts) + 1, rerun is not None
            if rerun is not None:
                plan, rerun = rerun, None
            elif not planned:
                plan = {
                    "label": "baseline",
                    "reason": f"First attempt -- escalation={escalation}, grid 0.1 mm, KRT default search budget.",
                    "grid_step_mm": None,
                    "max_iterations": None,
                }
            else:
                plan = _plan_next_krt_attempt(steering["diagnosis"]["categories"], steering["router_log"], attempts)
                if plan is None:
                    break

            flags = {} if is_rerun else class_flags
            attempt_dir = tmp_root / f"attempt_{attempt_index}"
            router_input = _trial_copy(path, attempt_dir / "input")  # KRT reads the sibling .kicad_pro for netclass defaults
            routed_pcb = attempt_dir / "routed" / path.name
            base_record = {
                "attempt": attempt_index,
                "label": plan["label"],
                "reason": plan["reason"],
                "plan": {k: plan.get(k) for k in ("grid_step_mm", "max_iterations")},
                "parameters": {"escalation": escalation, "clearance_mm": clearance_mm,
                               "fab_overrides": str(overrides_path) if overrides_path else None,
                               "net_clearances_passed": bool(flags),
                               **{k: plan.get(k) for k in ("grid_step_mm", "max_iterations")}},
            }

            try:
                run = krt_backend.run_kicad_routing_tools(
                    router_input,
                    routed_pcb,
                    escalation=escalation,
                    clearance_mm=clearance_mm,
                    fab_overrides=overrides_path,
                    grid_step_mm=plan.get("grid_step_mm"),
                    max_iterations=plan.get("max_iterations"),
                    timeout=timeout_seconds,
                    advanced_flags=flags,
                    nets=selection.router_nets(),
                )
            except krt_backend.KicadRoutingToolsError as exc:
                attempts.append({**base_record, "error": f"KiCadRoutingTools failed: {exc}"})
                if is_rerun:
                    continue
                break

            # The router wrapper restored the ORIGINAL .kicad_pro beside the
            # routed copy before returning (module docstring finding #10);
            # `run["router_overwrote_project"]` discloses what KRT did to it.

            try:
                delta = krt_backend.route_delta(path, routed_pcb)
                trace_specs, via_specs = selection.keep(delta["trace_specs"]), selection.keep(delta["via_specs"])
                not_applied = len(delta["trace_specs"]) + len(delta["via_specs"]) - len(trace_specs) - len(via_specs)
                trial_pcb = _trial_copy(path, attempt_dir / "trial")
                _apply_specs(trial_pcb, trace_specs, via_specs)
                drc_summary = _drc_summary(trial_pcb)
                trial_status = write_layer.load_pcb(trial_pcb).routing_status()
                narrower = krt_backend.narrower_than_required(path, trial_pcb)
                lost = lost_copper(path, routed_pcb)
            except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
                attempts.append({**base_record, "error": f"could not diff/apply/verify trial route: {exc}",
                                 "router_log": run["log"]})
                if is_rerun:
                    continue
                break

            diagnosis = _diagnose_krt_routing(drc_summary, selection.keep_status(trial_status), constraints, run["log"],
                                              floors, escalation)
            score = _route_score(selection.counted_open(drc_summary))
            record = {
                **base_record,
                "router_elapsed_s": run["elapsed_s"],
                "router_exit_code": run["exit_code"],
                "router_exit_status": _router_exit_status(run["exit_code"]),
                "strict_sizes_violated": bool(run.get("strict_sizes_violated")),
                "delivered_below_requested": list(run.get("delivered_below_requested") or []),
                "version_check": run.get("version_check"),
                "router_version": run.get("router_version"),
                "logged_parameters": run.get("logged_parameters"),
                "router_log": run["log"],
                "router_rewrote_project_file": bool(run["log"].get("project_rule_writes"))
                or bool(run.get("router_overwrote_project"))
                or bool(run.get("project_file_written_by_router")),
                "delta": {k: delta[k] for k in ("removed_segment_count", "removed_via_count")},
                "narrower_than_required": narrower,
                "existing_copper_lost": lost,
                **({"copper_of_left_out_nets_not_applied": not_applied} if not_applied else {}),
                "drc_summary": {k: v for k, v in drc_summary.items() if k != "violations"},
                "diagnosis": diagnosis,
                "score": _score_report(score),
                "clearance_errors": sum(1 for v in drc_summary["violations"] if v.get("type") == "clearance"),
                "trace_count": len(trace_specs),
                "via_count": len(via_specs),
            }
            if escalation == "fab":
                record["manufacturability"] = _krt_manufacturability(
                    trial_pcb, run["log"], manufacturer, layer_count, config_id
                )
            attempts.append(record)

            record["router_flags"] = _router_flags(record)
            if not is_rerun:
                planned, steering = planned + 1, record
                if mixed and score[1]:
                    rerun = {**plan, "label": f"{plan['label']}_without_net_clearances", "reason": (
                        "Nets remain open, and KiCadRoutingTools prices every obstacle of a run at the widest net "
                        "clearance it is given -- the same plan without them, on top of max_attempts; taken only with no more "
                        "clearance errors than any earlier attempt.")}
            elif record["clearance_errors"] > min(a["clearance_errors"] for a in attempts if "error" not in a):
                record["not_eligible"] = "more clearance errors than an earlier attempt"
                continue
            elif record["clearance_errors"] >= drc_limits.list_limit("clearance"):
                record["not_eligible"] = ("KiCad cut its list of clearance errors off, so it is not proven that there "
                                          "are no more than in an earlier attempt")
                continue
            rank = _attempt_rank(score, record["router_flags"])
            if best is None or rank < best["_rank"]:
                best = {"_score": score, "_rank": rank, "trace_specs": trace_specs, "via_specs": via_specs,
                        "lost_copper": lost, "attempt": attempt_index}
                steering = record

            if score[0] == 0 and score[1] == 0 and score[2] == 0 and not record["router_flags"]:
                break  # nothing left to retry for

    if best is None:
        return _incomplete("no attempt produced a usable route", attempts=attempts, backend="kicad_routing_tools",
                           router_availability=availability)

    best_flags = attempts[best["attempt"] - 1].get("router_flags") or []
    token = _register_proposal(path, best["trace_specs"], best["via_specs"], router_flags=best_flags, bound=bound,
                               lost=best["lost_copper"])
    best_record = attempts[best["attempt"] - 1]
    clearance_policy["net_clearances_passed"] = best_record["parameters"]["net_clearances_passed"]
    result = {
        "status": "pending_confirmation",
        "backend": "kicad_routing_tools",
        "revision_token": token,
        "best_attempt": best["attempt"],
        "attempts_tried": len(attempts),
        "trace_count": len(best["trace_specs"]),
        "via_count": len(best["via_specs"]),
        "unrouted_nets_before": unrouted_before,
        "requires_acknowledgement": bool(best_flags),
        "router_flags": best_flags,
        # What the router wrapper knows about the BEST attempt's run:
        "strict_sizes_violated": bool(best_record.get("strict_sizes_violated")),
        "delivered_below_requested": best_record.get("delivered_below_requested") or [],
        "router_exit_status": best_record.get("router_exit_status"),
        "version_check": best_record.get("version_check"),
        "logged_parameters": best_record.get("logged_parameters"),
        "drc_before": drc_before,
        "best_attempt_drc_summary": best_record.get("drc_summary"),
        "zone_fill_note": ZONE_FILL_NOTE,
        **_comparison_note(attempts),
        "best_attempt_diagnosis": best_record.get("diagnosis"),
        "clearance_policy": clearance_policy,
        "narrower_than_required": best_record["narrower_than_required"],
        "net_selection": selection.report,
        "project_file_policy": (
            "KiCadRoutingTools' rewritten .kicad_pro was discarded on every attempt; all DRC numbers above are "
            "against the board's ORIGINAL rules, and confirm_route applies only traces/vias through kicad_tools."
        ),
        "router_availability": {k: availability.get(k) for k in ("checkout", "python", "grid_router_version", "router_version")},
        "attempts": attempts,
        "warning": (
            "Autorouted output -- review before trusting, even the best-scoring attempt. "
            "Call confirm_route with this revision_token to actually apply it, then run "
            "verify_board on the board: only its PASS is a verdict (pcb_run_drc and the DRC "
            "counts here are single runs, not the gate). " + HAND_WORK_NOTE + BASELINE_NOTE
        ),
    }
    summary = best_record.get("drc_summary")
    result["warning"] = (_open_note(path, selection.counted_open(summary or {})) + selection.note(summary)
                         + result["warning"])
    if best_flags:
        result["warning"] = (
            f"This proposal carries router flags {best_flags}: confirm_route will REFUSE unless called with "
            "acknowledge_router_flags=True. " + result["warning"]
        )
    if result["strict_sizes_violated"]:
        result["warning"] = (
            "The router delivered below the requested size on "
            f"{len(result['delivered_below_requested'])} feature(s) (exit status "
            f"{result['router_exit_status']}); see delivered_below_requested. " + result["warning"]
        )
    if str(result["router_exit_status"]).startswith("router_exit_nonzero"):
        result["warning"] = (
            f"The router exited abnormally ({result['router_exit_status']}); the board it wrote is "
            "not a clean result. " + result["warning"]
        )
    if result["narrower_than_required"]:
        names = sorted({item["net"] for item in result["narrower_than_required"]})
        result["warning"] = (
            f"Copper of {len(names)} net(s) is narrower than its net class or the board minimum asks: "
            f"{', '.join(names)}; see narrower_than_required. " + result["warning"]
        )
    version_check = result["version_check"] or {}
    if version_check and not version_check.get("matches", True):
        result["warning"] = (
            f"Router version check FAILED: {version_check.get('message')}. " + result["warning"]
        )
    if escalation == "fab":
        result["manufacturability"] = best_record.get("manufacturability")
        result["warning"] = (
            "escalation='fab' let the router descend BELOW the board's own design rules to reach connectivity; "
            "the DRC numbers are against the ORIGINAL rules, so expect violations, and read `manufacturability` "
            "before accepting. " + result["warning"]
        )
    elif escalation == "off":
        result["warning"] = (
            "escalation='off' is known to leave a dangling via from an abandoned rescue attempt (real DRC reports "
            "it as via_dangling and it is counted in the score). " + result["warning"]
        )
    return result


# ---------------------------------------------------------------------------
# Pending route proposals -- bounded and TTL'd (not literally shared code across
# toolsets, but the same design, per docs/ARCHITECTURE.md's dry-run+revision-token
# mechanism: each pending proposal is (data, expires_at)).
# ---------------------------------------------------------------------------

_PENDING_ROUTES: dict[str, tuple[dict, float]] = {}


def _revision_checked(result: dict, pcb_path: str) -> dict:
    """A confirm that wrote a new revision: name it as pcb_path, then KiCad's net check (issue 429)."""
    output = result.get("output_pcb")
    if not isinstance(output, str):
        return result
    return net_propagation.with_net_check({**result, "pcb_path": output, "source_pcb": pcb_path}, pcb_path, output)
_PENDING_ROUTE_TTL_SECONDS = 60 * 60
_PENDING_ROUTE_MAX_ENTRIES = 1000


def _evict_stale_pending_routes() -> None:
    now = time.time()
    expired = [token for token, (_, expires_at) in _PENDING_ROUTES.items() if expires_at <= now]
    for token in expired:
        del _PENDING_ROUTES[token]
    if len(_PENDING_ROUTES) > _PENDING_ROUTE_MAX_ENTRIES:
        oldest_first = sorted(_PENDING_ROUTES.items(), key=lambda kv: kv[1][1])
        overflow = len(_PENDING_ROUTES) - _PENDING_ROUTE_MAX_ENTRIES
        for token, _ in oldest_first[:overflow]:
            del _PENDING_ROUTES[token]


def _incomplete(reason: str, **extra: Any) -> dict:
    return {"status": "incomplete", "reason": reason, **extra}


def _board_changed(exc: BoardChangedDuringRouting, **extra: Any) -> dict:
    """A board edited while it was being routed: refused by name, no proposal parked."""
    return {"status": "refused", "ok": False, "code": exc.code, "reason": str(exc), **extra}


def _register_proposal(
    path: Path,
    trace_specs: list[dict],
    via_specs: list[dict],
    router_flags: list[str] | None = None,
    *,
    expected_copper: list | None = None,
    bound: dict[str, str],
    lost: list[dict] | None = None,
) -> str:
    """Park a proposal behind a fresh revision token (shared by every backend).
    `router_flags` makes confirm_route refuse without an explicit acknowledgement;
    `expected_copper` (Freerouting, build ticket 46) is what confirm_route's self-check
    compares the written board with. `bound` is the project state from before the propose read
    anything (`checkpoint.bind_project`), which confirm_route compares."""
    _evict_stale_pending_routes()
    token = checkpoint.register_token(uuid.uuid4().hex, "route", time.time, _PENDING_ROUTE_TTL_SECONDS)
    proposal = {"pcb_path": str(path), "trace_specs": trace_specs, "via_specs": via_specs,
                "router_flags": list(router_flags or []), "expected_copper": expected_copper, "bound": bound,
                "lost_locked": [row for row in lost or [] if row["locked"]]}
    _PENDING_ROUTES[token] = (proposal, time.time() + _PENDING_ROUTE_TTL_SECONDS)
    return token


def _freerouting_attempt(
    export: dict,
    attempt_dir: Path,
    *,
    max_passes: int,
    timeout: int,
    optimization_strategy: str | None = None,
    selection_strategy: str | None = None,
    java_path: str | None = None,
) -> dict:
    """One Freerouting run on KiCad's DSN (``export_dsn_with_kicad``'s result), its SES
    imported by KiCad into a copy of the export's snapshot and diffed against it
    (``import_ses_with_kicad``). Raises ``FreeroutingError`` or ``KicadSpecctraError``
    (``BoardChangedDuringRouting`` when the board changed meanwhile)."""
    ses = attempt_dir / "board.ses"
    log = run_freerouting(export["dsn_path"], ses, max_passes=max_passes, timeout=timeout,
                          optimization_strategy=optimization_strategy, selection_strategy=selection_strategy,
                          **({"java_path": java_path} if java_path else {}))
    try:
        imported = import_ses_with_kicad(export, ses, attempt_dir / "routed")
    except Exception as exc:
        failed = exc if isinstance(exc, KicadSpecctraError) else KicadSpecctraError(f"{type(exc).__name__}: {exc}")
        failed.session_file = _keep_session(ses)  # a run of minutes is not lost with the scratch folder
        kept = (f" The router's session file is kept: {failed.session_file}" if failed.session_file
                else " The router's session file could not be kept.")
        failed.args = (f"{_dropped_prefix(log.get('environment_dropped'))}{failed}.{kept}",)
        if failed is exc:
            raise  # keeps its own cause
        raise failed from exc
    return {"freerouting_log": log, **imported}


_FREEROUTING_FLAG_MEANINGS = {
    "ses_import_incomplete": "KiCad's SES import is not the session: it skipped items, put copper on no net, "
                             "ignored polygon wires, added more copper than the session holds, or a count "
                             "was unreadable",
    "arcs_not_applied": "the routed copy holds arcs; confirm_route applies its segments and vias only, so "
                        "those connections stay unrouted",
    "existing_copper_removed": "copper already on the board is missing from the routed copy",
}


def _freerouting_flags(attempt: dict) -> list[str]:
    """Router flags for a Freerouting proposal (confirm_route refuses without an
    acknowledgement): KiCad's import did not deliver the whole session
    (``ses_import_incomplete``), the routed copy holds arcs that are not applied
    (``arcs_not_applied``), or copper already on the board is gone from the routed copy
    (``existing_copper_removed``). Fails closed: a count that is missing or not a count is
    ``ses_import_incomplete``, never clean."""
    imported = attempt.get("import")
    imported = imported if isinstance(imported, dict) else {}
    counts = {key: imported.get(key) for key in
              ("skipped_items", "new_items_on_no_net", "ignored_wire_shapes", "arcs_not_applied")}
    counts["removed_copper"] = attempt.get("removed_copper")
    unexpected = imported.get("unexpected")
    unreadable = (bool(imported.get("report_problems")) or not all(_is_count(v) for v in counts.values())
                  or not _is_copper_count(unexpected))
    flags = []
    if (unreadable or counts["skipped_items"] or counts["new_items_on_no_net"] or counts["ignored_wire_shapes"]
            or any(unexpected[k] for k in _COPPER_KINDS)):
        flags.append("ses_import_incomplete")
    if _is_count(counts["arcs_not_applied"]) and counts["arcs_not_applied"]:
        flags.append("arcs_not_applied")
    if _is_count(counts["removed_copper"]) and counts["removed_copper"]:
        flags.append("existing_copper_removed")
    return flags


# What add_traces takes for a key the spec leaves out. They stay optional (issue 638): a track without a net is
# legal, and the answer's defaults_used names every default that was taken, so an omission is seen.
_TRACE_DEFAULTS = {"width_mm": 0.25, "layer": "F.Cu"}


_TRACE_SHAPE = {
    "start": spec_check.need(spec_check.point),
    "end": spec_check.need(spec_check.point),
    "width_mm": spec_check.may(spec_check.positive),
    "layer": spec_check.may(spec_check.text),
    "net": spec_check.may(spec_check.text, null=True),
}


def _invalid_traces(reason: str, **extra: Any) -> dict:
    return {"status": "error", "ok": False, "code": "invalid_spec", "reason": f"{reason}; nothing was written", "added": 0, **extra}


def _trace_specs_problem(specs: Any, path: Path, board: Any, drawn: list[tuple[int, dict]] | None = None) -> str | None:
    """Why the whole ``add_traces`` call is refused before the first track, or None (issue 638). Without ``drawn`` the specs
    of one segment are checked; ``drawn``: (spec index, segment) of the pad-to-pad specs, each checked as such a spec."""
    from boardproof import pour_step

    try:
        layers = [name for name, _kind in raw_geometry.board_copper_layers(board._sexp) or ()]
        nets = pour_step.board_net_names(path)
    except Exception as exc:  # noqa: BLE001 - what cannot be read cannot be compared
        return f"the board's copper layers or nets cannot be read: {exc}"

    def on_this_board(spec: Mapping) -> list[str]:
        found = []
        layer, net, width = spec.get("layer", _TRACE_DEFAULTS["layer"]), spec.get("net"), spec.get("width_mm")
        if isinstance(layer, str) and layer and layer not in layers:
            found.append(f".layer {layer!r} is no copper layer of this board{spec_check.did_you_mean(layer, layers)}; it has {layers}")
        if isinstance(net, str) and net and net not in nets:
            found.append(f".net {net!r} is not on this board{spec_check.did_you_mean(net, nets)}")
        if spec_check.positive(width) is None and round(width, 6) == 0:
            found.append(f".width_mm {width!r} is below KiCad's resolution of 1 nm")
        ends = [spec.get(k) for k in ("start", "end")]
        if not any(map(spec_check.point, ends)) and [round(v, 6) for v in ends[0]] == [round(v, 6) for v in ends[1]]:
            found.append(f" has no length: start and end are both {list(ends[0])}")
        return found

    if drawn is None:
        if not isinstance(specs, (list, tuple)) or not any(map(pin_tracks.is_pin_spec, specs)):
            return spec_check.problems(specs, _TRACE_SHAPE, "specs", empty=True, extra=on_this_board)
        drawn = [(i, v) for i, v in enumerate(specs) if not pin_tracks.is_pin_spec(v)]
    found = [p for i, v in drawn if (p := spec_check.problem(v, _TRACE_SHAPE, f"specs[{i}]", on_this_board)) is not None]
    return "; ".join(list(dict.fromkeys(found))[:10]) or None


def _trace_report(board: Any, before: set[int], specs: list[dict], skipped: list[int]) -> dict:
    """What was written, from the new nodes themselves, and which defaults the specs left to the tool."""
    new = [c for c in board._sexp.children if id(c) not in before and not c.is_atom and c.name == "segment"]
    groups = Counter((float(n.find("width").values[0]), str(n.find("layer").values[0])) for n in new)
    table = raw_geometry.net_table(board._sexp)
    defaults = {}
    for key, value in _TRACE_DEFAULTS.items():
        if at := [i for i, spec in enumerate(specs) if key not in spec and not pin_tracks.is_pin_spec(spec)]:
            defaults[key] = {"value": value, "count": len(at), "specs": at[:20], "truncated": len(at) > 20}
    return {
        "tracks": [{"width_mm": w, "layer": layer, "count": n} for (w, layer), n in sorted(groups.items())],
        "defaults_used": defaults,
        "without_net": sum(raw_geometry.net_name(n, table) == "" for n in new),
        "duplicates_skipped": skipped,
    }


@functools.cache
def _own_picture_dir() -> str:
    """One folder of this process in the temporary folder, readable by this user only (``mkdtemp``)."""
    return tempfile.mkdtemp(prefix="boardproof-pictures-")


def _picture_dir(output_dir: str | None) -> str:
    return output_dir or _own_picture_dir()


def _picture_call(pcb_path: str, nodes: list, output_dir: str | None) -> dict:
    """The ``render_board_routing`` call that draws the area of the new tracks, its arguments filled in."""
    return {"tool": "render_board_routing", "toolset": "diagnostics",
            "arguments": {"pcb_path": pcb_path, "output_dir": _picture_dir(output_dir),
                          "regions": [board_routing_view.changed_area(nodes)], "plan": True}}


def _unlocked(locked: bool, skipped: list[int], report: dict) -> dict:
    """The fields that say that ``locked=true`` left copper as it was: specs that are on the board, wholly or in part."""
    specs = [*skipped, *report.get("duplicates_partly_skipped", [])]
    if not (locked and specs):
        return {}
    return {"status": decoupling_copper.INCOMPLETE,
            "reason": f"copper of {len(specs)} spec(s) is already on the board, was not written and so is not locked: "
                      "lock it with lock_copper"}


def _planned_answer(path: Path, root: Any, nodes: list, origin: Any, output_dir: str | None, report: dict, copper: dict,
                    frame: dict, detail: bool) -> dict:
    """``add_traces(dry_run=True)``: what the write would measure, and a picture with the tracks drawn in."""
    status = decoupling_copper.INCOMPLETE if copper and decoupling_copper.damaged(copper) else "complete"
    answer = {**copper, "status": status, "dry_run": True, "added": 0, "would_add": len(nodes), "errors": [], **report, **frame}
    if not nodes:
        return answer
    try:
        answer["picture"] = board_routing_view.planned_picture(path, root, nodes, origin, _picture_dir(output_dir), detail)
        problem = "items of the board could not be read and are missing in it" if answer["picture"]["not_read"] else None
    except Exception as exc:  # noqa: BLE001 - no picture is never a complete look
        problem = f"it could not be drawn: {type(exc).__name__}: {exc}"
    if problem:
        answer |= {"status": decoupling_copper.INCOMPLETE, "picture_problem": problem}
    return answer


def _placement_tool(name: str) -> Callable:
    """A tool of the placement toolset as that toolset registers it, whether it is loaded or not."""
    from boardproof.toolsets import placement

    class _Taken:
        tools: dict[str, Callable] = {}

        def add_tool(self, fn: Callable, name: str | None = None, **_kwargs: Any) -> None:
            self.tools[name or fn.__name__] = fn

    placement.build(_Taken())
    return _Taken.tools[name]


def build(mcp: MCPServer) -> list[str]:
    """Register the routing toolset. See toolsets/registry.py for the contract."""

    def add_traces(pcb_path: str, specs: list[dict], check_copper: bool = True, detail: bool = False,
                   locked: bool = False, dry_run: bool = False, output_dir: str | None = None) -> dict:
        """Add multiple traces to a PCB in one call -- batch tool, never
        loop this one segment at a time.

        A spec is a track from pad to pad, {"from": "U4.12", "to": "R5.1"}, or one straight segment,
        {"start": [x_mm, y_mm], "end": [x_mm, y_mm], "width_mm": 0.4, "layer": "B.Cu", "net": "GND"}.

        from and to (both required) are each a pad name (reference.number), a point [x, y] or a place
        on a track, {"net": "GND", "near": [x, y]}: the nearest point of a straight track of that net on
        the layer, as the board was before the call, within 0.5 mm (refused: none, two places equally
        near, an arc there). via
        (optional) lists waypoints between them, each a point or a step from the point before, {"dx": 1.2}
        or {"dx": 1, "dy": -1}; no copper via is placed. Each leg bends once at 45 degrees: the straight
        part comes first, except on a leg into a named pad that does not start at one, where the diagonal
        comes first; bend
        ("straight_first", "diagonal_first" or "direct", any angle) sets all legs. The track starts and
        ends at the pad's (at) point. net is the net of the pads and track ends (a net given must be that one), width_mm the
        track width of the net's class, layer "F.Cu" where both pads are on it, else the one layer they
        share; pin_tracks names what was taken and the points written. Refused: a pad name that names no
        pad or several, pads of different nets or on no net, a pad without proven copper at its point on
        the layer, a net class width that cannot be read. Which layer and way is free is not searched:
        read copper_shorts, copper_counts and copper_summary.

        start and end are required in a segment spec.
        Defaults there: width_mm 0.25, layer "F.Cu", net none; the net class width is not read, so
        give width_mm, layer and net. Coordinates are
        board-local mm (same frame as footprint positions this project's
        other tools already use, e.g. pcb_validate_proposed_placements).
        One bad spec refuses the whole call with nothing written (invalid_spec, naming each fault):
        an unknown key (width: did you mean width_mm?), a missing start or end, a value of the
        wrong type such as "0.4" for a number, a layer that is no copper layer of the board, a net
        the board does not have, a track without length. With more than 10 bad specs the first 10
        are named and the rest counted.
        The answer lists tracks (count per width_mm and layer), duplicates_partly_skipped (pad-to-pad
        specs of which some segments were already on the board and only the others written), defaults_used (which default was
        taken, by how many specs and which), without_net (tracks written without a net) and
        duplicates_skipped (specs that are already on the board, not written again); picture_call is
        the render_board_routing call (toolset diagnostics) that draws the area of the new tracks with
        1 mm round it, its arguments filled in.

        dry_run=true writes nothing: the same answer with would_add, the copper fields of the planned
        tracks and picture (a PNG in output_dir, else in the temporary folder) of their area with the
        tracks outlined, pad names and the board-local grid. The KiCad net check of a write does not run.

        locked=true writes the new tracks locked (the routers never move a locked track; lock_copper
        changes it later). A spec skipped as a duplicate is not locked: the result is then incomplete.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.

        After writing, one kicad-cli DRC on a scratch copy checks the net KiCad gives each new
        track: a track that touches only another net's copper is put on that net by KiCad, so the
        result is incomplete, listing net_differences (uuid, written net, KiCad's net). Nothing is
        corrected; the board file is never saved by KiCad. The check costs one kicad-cli DRC with
        zone refill per call that writes; if it fails or times out, the result is incomplete.

        The new tracks are also measured against other nets' copper, and the answer leads with copper_shorts (new_item
        is the new track's uuid), copper_summary and counts, with copper_check. detail=true adds copper_hits and
        zone_refill; without it they are in the file copper_full_lists.path names. The result is incomplete when
        something is found or the copper was not fully checked. Not checked: board edge clearance, keepouts,
        hole-to-hole, net ties, copper graphics. check_copper=false skips this check, and the result is then incomplete: nothing was checked.
        """
        path = Path(pcb_path)
        if not path.is_file():
            return _incomplete(f"file not found: {pcb_path}")
        try:

            board = write_layer.load_pcb(path)
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            return _incomplete(f"could not load board: {exc}")
        from boardproof.toolsets import placement  # the placement tools' frame rule and its gate

        refusal = placement._frame_gate(path, board, strict=False)
        if refusal is not None:
            return {**refusal, "reason": refusal["reason"].replace("nothing was moved", "nothing was written")}
        frame = placement._frame_fields(path)

        if (reason := _trace_specs_problem(specs, path, board)) is not None:
            return _invalid_traces(reason)
        if not isinstance(check_copper, bool):
            return _invalid_traces(f"check_copper must be true or false, got {check_copper!r}")
        if not isinstance(locked, bool):
            return _invalid_traces(f"locked must be true or false, got {locked!r}")
        if not isinstance(dry_run, bool):
            return _invalid_traces(f"dry_run must be true or false, got {dry_run!r}")
        if output_dir is not None and not (isinstance(output_dir, str) and output_dir):
            return _invalid_traces(f"output_dir must be a non-empty text, got {output_dir!r}")
        segments, pin_rows, faults = list(enumerate(specs)), [], []
        if any(map(pin_tracks.is_pin_spec, specs)):
            try:
                origin = placement._outline_frame(board._sexp)[0]["origin_mm"]  # the one board.add_trace applies
                segments, pin_rows, faults = pin_tracks.expand(specs, path, board._sexp, tuple(origin))
            except Exception as exc:  # noqa: BLE001 - what cannot be read is refused
                return _invalid_traces(f"the pads of the board cannot be read: {exc}")
        if faults:
            more = f"; and {len(faults) - 10} more" if len(faults) > 10 else ""
            return _invalid_traces("; ".join(faults[:10]) + more)
        of_pins = [(i, segment) for i, segment in segments if pin_tracks.is_pin_spec(specs[i])]
        if of_pins and (reason := _trace_specs_problem(specs, path, board, of_pins)) is not None:
            return _invalid_traces(reason)
        unchanged = copy.copy(board._sexp)  # the board before the new tracks: they are appended, the rest is shared
        unchanged.children = list(board._sexp.children)
        added = 0
        written_specs: set[int] = set()
        there: list[int] = []  # a spec index per segment that is already on the board
        errors: list[dict] = []
        before = {id(c) for c in board._sexp.children}
        for i, spec in segments:
            try:
                drawn = board.add_trace(
                    tuple(spec["start"]),
                    tuple(spec["end"]),
                    width=spec.get("width_mm", _TRACE_DEFAULTS["width_mm"]),
                    layer=spec.get("layer", _TRACE_DEFAULTS["layer"]),
                    net=spec.get("net"),
                )
            except Exception as exc:  # noqa: BLE001 - evidence-gated per-spec
                errors.append({"index": i, "spec": spec, "error": str(exc)})
                continue
            added += bool(drawn)
            if drawn:
                written_specs.add(i)
            else:  # kicad_tools skips an exact duplicate of copper already on the board
                there.append(i)
        if errors:
            return _invalid_traces("; ".join(f"specs[{e['index']}]: {e['error']}" for e in errors[:10]), errors=errors)

        skipped = [i for i in dict.fromkeys(there) if i not in written_specs]
        report = _trace_report(board, before, specs, skipped)
        if partly := [i for i in dict.fromkeys(there) if i in written_specs]:
            report["duplicates_partly_skipped"] = partly
        if pin_rows:
            report["pin_tracks"] = pin_rows
        copper: dict = {}
        if added:
            _round_new_copper_to_nm(board, before)
        new = [c for c in board._sexp.children if id(c) not in before and not c.is_atom and c.name == "segment"]
        if dry_run:
            if added:
                copper = decoupling_copper.of_change(path, unchanged, board._sexp, set(), check=check_copper, detail=detail)
            origin = tuple(placement._outline_frame(board._sexp)[0]["origin_mm"])
            answer = _planned_answer(path, board._sexp, new, origin, output_dir, report, copper, frame, detail)
            return {**answer, **_unlocked(locked, skipped, answer)}
        if added:
            if locked:
                for node in track_lock.items(board._sexp):
                    if id(node) not in before:
                        track_lock.set_lock(node, True)
            def verify_locked(temp: Path) -> None:
                wanted = {raw_geometry.direct_uuid(n) for n in track_lock.items(board._sexp) if id(n) not in before}
                back = [n for n in track_lock.items(write_layer.load(temp)) if raw_geometry.direct_uuid(n) in wanted]
                if len(back) != len(wanted) or not all(placement_anchor.is_locked(n) for n in back):
                    raise write_layer.WriteLayerError(
                        WRITE_NOT_VERIFIED, "the new tracks were not written locked", file=str(path))

            try:
                write_layer.save_pcb(board, path, verify=verify_locked if locked else None)
            except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
                if (refusal := write_layer.as_lock_refusal(exc)) is not None:
                    return refusal
                if isinstance(exc, write_layer.WriteLayerError) and exc.code == WRITE_NOT_VERIFIED:
                    return {"status": "error", "ok": False, "code": exc.code, "reason": str(exc)}
                return _incomplete(f"traces added in memory but save failed: {exc}", added=added)
            try:
                after = write_layer.load(path)
            except Exception:  # noqa: BLE001 - the copper report then says so
                after = None
            copper = decoupling_copper.of_change(path, unchanged, after, set(), check=check_copper, detail=detail)
            written = {str(u.values[0]) for c in board._sexp.children if id(c) not in before
                       and c.name == "segment" and (u := c.find("uuid")) is not None and u.values}
            check = net_propagation.check_written(path, written)
            if not check["ok"]:
                reason = "; ".join(filter(None, (check["reason"], _unlocked(locked, skipped, report).get("reason"))))
                return {**copper, **_incomplete(reason, added=added, errors=errors,
                                                net_differences=check["net_differences"], **report, **frame,
                                                look=_track_edit.LOOK_NOTE, picture_call=_picture_call(pcb_path, new, output_dir))}

        status = decoupling_copper.INCOMPLETE if copper and decoupling_copper.damaged(copper) else "complete"
        answer = {**copper, "status": status, "added": added, "errors": errors, **report, **frame,
                  **({"look": _track_edit.LOOK_NOTE, "picture_call": _picture_call(pcb_path, new, output_dir)} if added else {})}
        return {**answer, **_unlocked(locked, skipped, answer)}

    def propose_part_move(pcb_path: str, moves: list[dict], traces: list[dict] | None = None, vias: list[dict] | None = None,
                          also_remove: list[str] | None = None, remove_connected: bool = True,
                          output_dir: str | None = None) -> dict:
        """Dry run: the parts moved, their old tracks gone and new ones drawn, as one change."""
        return _part_move.propose_part_move(
            pcb_path, moves, traces, vias, also_remove, remove_connected, output_dir, place=_placement_tool("place_footprints"),
            draw=add_traces, picture=board_routing_view.planned_picture, picture_dir=_own_picture_dir())  # never the revision folder

    def confirm_part_move(pcb_path: str, revision_token: str) -> dict:
        """Apply a propose_part_move proposal onto a new board revision."""
        return _revision_checked(_part_move.confirm_part_move(pcb_path, revision_token), pcb_path)

    mcp.add_tool(
        propose_part_move,
        description=(
            "Dry run of moving parts AND redrawing their tracks as one change (hand routing includes the placement); writes "
            "nothing to the board and returns a revision_token for confirm_part_move. All coordinates are board-local mm. "
            "moves: place_footprints specs of parts that are on the board. traces: add_traces specs, pin names read at the NEW "
            "places. vias: {at, net, size_mm, drill_mm, layers?}. By default (remove_connected) the tracks and vias that end on "
            "a pad that moves go, back to the next junction, used pad or used via (a via with two other connections, counting a "
            "stored zone fill per layer; a pour is no stop for a track, see drc.opened); a track that only runs past stays, a track with kept copper on its way is cut back to "
            "there or, where there is no exact point for that, stays and is named in kept. also_remove: uuids of further tracks, arcs and "
            "vias. Locked or grouped copper that would go, and a locked part, are refused by name. One refused spec refuses the "
            "whole call (stage and errors). The answer: removed per net, kept, moved, drawn, vias, copper_shorts, "
            "copper_counts and lost_connections_count of the quick copper check (the full lists in copper_full_lists.path), drc (KiCad's DRC on scratch copies: new_errors (new errors, findings of a copper check at any severity and dangling "
            "copper), new_warnings, opened, open_links per net before and after), nets (length_mm, vias, crossings before and after) and picture with the old "
            "places marked. status proposed, or incomplete with the reason (the token still applies exactly what is listed); "
            "refused; and incomplete without a token where the move cannot be planned or proven. Nothing searches a position "
            "or re-routes. Silk and text findings that new copper cannot change are not judged; where the project sets one to error "
            "the status is incomplete."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_part_move,
        description=(
            "Apply a propose_part_move proposal: writes a NEW board revision with the parts, tracks and vias as proposed and the "
            "zones refilled by KiCad, reloaded and compared with the proposal; the original is untouched. Nothing is written if "
            "the reload differs, KiCad gives copper another net than written (unless the source board already did) or that "
            "cannot be checked. Then KiCad's DRC judges it against the board before: status applied, or incomplete with the "
            "reason (drc.new_errors, drc.opened). The revision_token is single use. This is not a routing or done claim: only a "
            "verify_board PASS on the new revision may be reported as routed or done. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )

    def lock_copper(pcb_path: str, locked: bool = True, nets: list[str] | None = None,
                    uuids: list[str] | None = None, areas: list[dict] | None = None, detail: bool = False) -> dict:
        """Lock (locked=true, the default) or unlock (locked=false) tracks, arcs and vias that are on the
        board, many in one call. An item is taken when its net is in `nets`, or its uuid is in `uuids`,
        or it lies in one of `areas` ({"x_min", "y_min", "x_max", "y_max"}, board-local mm as add_traces
        takes them; all layers; a track needs both ends inside, an arc also its middle, a via its centre).
        A locked item carries (locked yes), as KiCad's editor writes it; the routers never move it and
        confirm_route refuses a result that changes it. Nothing else on the board changes.

        The answer names the changed items (uuid, kind, net, points; at most 50 without detail=true),
        counts the unchanged ones and lists in not_found every net without copper, unknown uuid and empty
        area (by index). With anything in not_found the status is incomplete; what was found is still
        written. Unlocking an item of a locked group leaves it locked by the group: it is listed in
        still_locked_by_group and the status is incomplete. Footprints: lock_footprints.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        def origin_of(path: Path) -> tuple[Any, str | None]:
            found = _track_edit.frame(path)
            return found.get("origin_mm"), found.get("origin_problem")

        return track_lock.lock_copper(pcb_path, locked, nets, uuids, areas, detail, origin_of)

    def propose_route_with_freerouting(pcb_path: str, max_passes: int = 10, timeout_seconds: int = 300,
                                       java_path: str | None = None) -> dict:
        """Run Freerouting (a real local subprocess, GPLv3, never imported
        as a library) against a board and PROPOSE the result -- does not
        modify the board file. Returns a revision_token; call
        confirm_route with it to actually apply the routing.

        Mandatory human checkpoint per docs/ARCHITECTURE.md: autorouting quality
        is inconsistent industry-wide (see archived research notes) -- never trust this
        output as final without review. Requires FREEROUTING_JAR_PATH to be
        set to a downloaded Freerouting release jar and a JVM capable of
        running it (confirmed: Freerouting 2.3.0 needs JRE >= ~25, JRE 21
        is NOT enough -- see find_java()'s docstring). The DSN is written and
        the result read back by KiCad's own Specctra exporter and importer in
        KiCad's bundled Python (KICAD_PYTHON_PATH, else the one next to
        kicad-cli); without it this returns `status: incomplete`.
        Refuses with project_file_missing, writing nothing, unless a .kicad_pro of the board's own name beside
        it is readable and states the clearance of its Default net class (KiCad may otherwise use its default
        net classes and rules).

        `java_path` (optional): an existing java executable to run Freerouting with. Without it java
        is looked up in JAVA_PATH, JAVA_HOME, PATH, `.tools` of the boardproof checkout and the install folders;
        a `java_path` older than Java 25 is refused (JRE 21 is known not enough). The answer's
        `freerouting_log.java` names the path, where it was found and its version; when nothing is
        found the reason lists the places searched.

        The DSN is exported by pcbnew with the net classes of the project: pcbnew applies ONE class
        width to every net of a class, so give supply nets their own net class to get their own
        width. The SES is imported into a copy that keeps locked tracks. Only the two-class clearances of
        the managed `.kicad_dru` block may reach the router (as class_class rules; refused pairs are in
        `pair_rules.pairs_not_applied`); any other rule of the file
        is listed in `pair_rules.custom_rules_not_seen`, and DRC may flag copper it forbids.

        A board (or its .kicad_pro, .kicad_dru or library tables) saved while
        Freerouting runs is refused: `status: refused`, `ok: false`,
        `code: board_changed_during_routing`, no proposal. Run it again on the
        saved board.

        A track or via of the session that equals one on the board or another new
        one, and a length-0 track at the end of an at least as wide one of its net
        and layer, are not written; `ses_import.copper_left_out` names each. An item that only one of
        two readers of the imported board has refuses the import
        (`copper_only_one_reader_has`). A refused import names the kept session
        file in `session_file`.
        """
        path = Path(pcb_path)
        if not path.is_file():
            return _incomplete(f"file not found: {pcb_path}")
        bound, refusal = checkpoint.bind_project(path)  # before anything is read
        if refusal is not None:
            return refusal
        try:

            board = write_layer.load_pcb(path)
            raw_geometry.board_copper_layers(board._sexp)  # raises where a copper layer cannot be told by its name
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            return _incomplete(f"could not load board: {exc}")

        if refused := rule_files.refusal(path, "autorouting"):
            return refused
        if problem := _freerouting_problem(java_path):  # before the export: name the real obstacle
            return _incomplete(f"Freerouting cannot run here: {problem}" + _other_router("freerouting"))
        with tempfile.TemporaryDirectory() as tmp_dir:
            work = Path(tmp_dir)
            try:
                export = export_dsn_with_kicad(path, work / "dsn")
                attempt = _freerouting_attempt(export, work, max_passes=max_passes, timeout=timeout_seconds,
                                               java_path=java_path)
            except BoardChangedDuringRouting as exc:
                return _board_changed(exc, **_import_failure_fields(exc))
            except KicadSpecctraError as exc:
                other = _other_router("freerouting") if isinstance(exc, KicadPythonUnavailable) else ""
                return _incomplete(f"KiCad's Specctra export or SES import failed: {exc}" + other,
                                   **_import_failure_fields(exc))
            except FreeroutingError as exc:
                return _incomplete(f"Freerouting failed: {exc}")

        unrouted_before = len(board.get_ratsnest())
        flags = _freerouting_flags(attempt)
        token = _register_proposal(path, attempt["trace_specs"], attempt["via_specs"], flags,
                                   expected_copper=attempt["expected_copper"], bound=bound, lost=attempt["lost_copper"])

        return {
            "status": "pending_confirmation",
            "revision_token": token,
            "trace_count": len(attempt["trace_specs"]),
            "via_count": len(attempt["via_specs"]),
            "unrouted_nets_before": unrouted_before,
            "dsn_exporter": export["exporter"],
            "pair_rules": export.get("pair_rules"),
            "pair_rules_note": pair_rules_note(export.get("pair_rules")),
            "ses_import": attempt["import"],
            "router_flags": flags,
            "existing_copper_lost": attempt["lost_copper"],
            "requires_acknowledgement": bool(flags),
            "freerouting_log": attempt["freerouting_log"],
            "warning": (
                "Autorouted output -- review before trusting. Freerouting's routing "
                "quality is inconsistent, especially on dense/high-speed/differential-pair "
                "boards (see archived research notes). Call confirm_route with this revision_token to "
                "actually apply it, then run verify_board on the board: only its PASS is a "
                "verdict (a pcb_run_drc run is not the gate). " + HAND_WORK_NOTE + BASELINE_NOTE
            ),
        }

    def propose_route_with_retry(
        pcb_path: str,
        max_attempts: int = 3,
        max_passes: int = 10,
        timeout_seconds: int = 300,
        backend: str = "freerouting",
        escalation: str = "board",
        manufacturer: str = "jlcpcb",
        acknowledge_unmodeled_zone_risk: bool = False,
        java_path: str | None = None,
        config_id: str | None = None,
        nets: list[str] | None = None,
        skip_nets: list[str] | None = None,
        route_poured_nets: bool = False,
    ) -> dict:
        """Diagnose-and-retry autorouting (archived backlog P4-03/P4-05): run the
        chosen autorouter, score the result against real `kicad-cli` DRC
        (never the router's own self-reported score -- see module docstring
        finding #7; KRT's default policy has the same shape of problem),
        categorize WHY specific violations/unrouted nets exist, and if a
        category maps to a known parameter adjustment, retry with that
        adjustment. Bounded to `max_attempts` (default 3); on KRT an attempt that
        leaves nets open on a board whose nets have different clearances is (not with escalation="fab")
        run once more without the per-net clearances, on top of that number, and that
        run is taken only if it has no more clearance errors than any earlier attempt. Every attempt and
        adjustment tried is returned in `attempts`, so the reasoning is
        auditable, not a black box.

        `backend`: "freerouting" (default, unchanged behaviour; GPLv3 local
        subprocess, DSN/SES round trip, `max_passes` applies) or
        "kicad_routing_tools" (drandyhaas/KiCadRoutingTools, MIT, ~50x
        faster, routes .kicad_pcb directly; `max_passes` is not a KRT
        concept and is ignored). KRT is discovered via KICAD_ROUTING_TOOLS_PATH
        (a checkout containing py_router/route.py), else .tools/KiCadRoutingTools of the main checkout
        (restored by `python scripts/setup_krt.py`), else KiCad PCM plugin dir,
        and run with KICAD_ROUTING_TOOLS_PYTHON (default: this interpreter),
        which needs numpy/scipy/shapely/Pillow and KRT's prebuilt grid_router
        binary (`python build_router.py`); anything missing comes back as
        `status: incomplete` naming it.

        `escalation` (KRT only): how far below a requested size a failing net
        may be narrowed. "board" (default) = the board's own design rules,
        pinned as a hard floor via a generated --fab-overrides file (measured:
        --clearance alone does NOT hold, see module docstring finding #9).
        "fab" = explicit opt-in to descend to the fab tier below the board's
        rules -- reaches connectivity by relaxing rules, so the result is
        additionally graded by `pcb_check_manufacturability` against
        `manufacturer` (default jlcpcb, whose tiers KRT's ladder mirrors) and
        surfaced under `manufacturability`; `config_id` picks the fab's rule
        set as in `get_manufacturer_design_rules` (required for eurocircuits;
        the board's copper layer count must fit it); config_id applies only
        with escalation='fab' on kicad_routing_tools and is ignored otherwise. There, a config_id the profile
        requires but is missing, an unknown config_id, or an unknown manufacturer, is refused as incomplete before any routing attempt. "off" = exact sizes, no rescue
        (leaves a dangling via on the golden board; real DRC reports it).
        KRT's rewritten `.kicad_pro` is never adopted under any policy; every
        DRC number is against the board's ORIGINAL rules.

        Same checkpoint contract as propose_route_with_freerouting -- this
        NEVER writes to `pcb_path`. Refuses with project_file_missing, with either backend, unless a .kicad_pro of
        the board's own name beside it is readable and states the clearance of its Default net class. Every attempt routes and DRCs a throwaway
        copy in a temp directory, with the zones refilled for the DRC (the
        answer's `drc_before` counts the board before the route the same way);
        only the best-scoring attempt's traces/vias
        become the pending proposal, applied only by a subsequent
        confirm_route call with the returned revision_token.

        Freerouting 2.3.0 has no partial/selective-routing mode (confirmed via
        `-help`, module docstring finding #8) -- every retry is necessarily a
        full re-route with another pass count, optimization strategy or
        selection strategy, not a re-route of just the failing nets. The DSN
        comes from KiCad's own exporter (KiCad's bundled Python, KICAD_PYTHON_PATH
        or next to kicad-cli; missing = `status: incomplete`) and keeps every
        net class's width and clearance as the board defines them; a retry
        never rewrites them. As with propose_route_with_freerouting, a board
        saved while Freerouting runs is refused with
        `code: board_changed_during_routing` and no proposal. Copper left out of the
        session and a refused import answer as there, per attempt (`attempts`);
        with `board_changed_during_routing` the `session_file` is at the top level.

        `java_path` (optional): an existing java executable to run Freerouting with. Without it java
        is looked up in JAVA_PATH, JAVA_HOME, PATH, `.tools` of the boardproof checkout and the install folders;
        a `java_path` older than Java 25 is refused (JRE 21 is known not enough). The answer's
        `freerouting_log.java` names the path, where it was found and its version; when nothing is
        found the reason lists the places searched.

        A proposal carries `placement_quality`, a warning about the board before the route that
        changes no verdict: supply pins without a capacitor within 3 mm and passives far from the
        pin they serve. With findings it says `before_routing`: repair the placement first.

        The DSN is exported by pcbnew with the net classes of the project: pcbnew applies ONE class
        width to every net of a class, so give supply nets their own net class to get their own
        width. The SES is imported into a copy that keeps locked tracks. Only the two-class clearances of
        the managed `.kicad_dru` block may reach the router (as class_class rules; refused pairs are in
        `pair_rules.pairs_not_applied`); any other rule of the file
        is listed in `pair_rules.custom_rules_not_seen`, and DRC may flag copper it forbids.

        `acknowledge_unmodeled_zone_risk` (archived backlog P4-06):
        KiCadRoutingTools does not treat a pre-existing FILLED COPPER ZONE (a
        pour/plane, not a KiCad keepout rule area) as an obstacle for a net
        other than the zone's own -- confirmed by reading its
        `obstacle_map.build_base_obstacle_map`, then reproducing it directly: a
        LED_ANODE trace routed straight onto a pre-existing GND pour with
        0.0mm actual clearance, a real DRC-confirmed short. For Freerouting
        KiCad's exporter sends a zone's outline as a plane, not its fill, and
        whether Freerouting then keeps clear is not measured. This is exactly
        what produced 12 real shorts routing a real board (a real board)
        through KiCadRoutingTools. Default False: if the board carries any
        pre-existing filled copper zone, this call refuses up front (status
        `incomplete`, naming every such zone) rather than risk silently
        proposing a shorted board again. Pass True only after verifying out
        of band that it's actually safe here (e.g. the nets left to route
        can't reach any zone, or you will re-run `pcb_run_drc` on the
        confirmed result and treat every zone-adjacent violation as
        load-bearing, not noise) -- the returned result still carries a loud
        `zone_obstacle_warning` either way.
        """
        path = Path(pcb_path)
        if not path.is_file():
            return _incomplete(f"file not found: {pcb_path}")
        bound, refusal = checkpoint.bind_project(path)  # before anything is read
        if refusal is not None:
            return refusal
        if refused := rule_files.refusal(path, "autorouting"):
            return refused
        if backend not in ROUTING_BACKENDS:
            return _incomplete(f"unknown backend {backend!r}; choose one of {list(ROUTING_BACKENDS)}")
        if escalation not in krt_backend.VALID_ESCALATIONS:
            return _incomplete(f"unknown escalation {escalation!r}; choose one of {list(krt_backend.VALID_ESCALATIONS)}")
        if backend == "freerouting" and (problem := _freerouting_problem(java_path)):
            return _incomplete(f"Freerouting cannot run here: {problem}" + _other_router("freerouting"))
        try:

            board = write_layer.load_pcb(path)
            raw_geometry.board_copper_layers(board._sexp)  # raises where a copper layer cannot be told by its name
            unrouted_before = len(board.get_ratsnest())
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            return _incomplete(f"could not load board: {exc}")

        try:
            zone_report = _pre_existing_filled_zone_report(board, write_layer.load(path))
        except Exception as exc:  # noqa: BLE001 - an unreadable zone net must refuse, never pass
            return _incomplete(f"could not read the board's zone nets: {exc}")
        if zone_report and not acknowledge_unmodeled_zone_risk:
            return _incomplete(
                f"board has {zone_report['filled_zone_count']} pre-existing filled copper "
                f"zone(s) -- refusing to route (archived backlog P4-06). The "
                f"kicad_routing_tools backend does not treat filled zone copper as a routing "
                f"obstacle for a different net (confirmed by reading KRT's code and reproducing "
                f"a real 0.0mm-clearance short). For the freerouting backend KiCad's DSN "
                f"exporter sends a zone's outline as a plane, not its stored fill, and whether "
                f"Freerouting keeps clear of it is not measured; routing "
                f"this board as-is risks the same failure that produced 12 real shorts on "
                f"a real board, including a power rail shorted directly to another. Pass "
                f"acknowledge_unmodeled_zone_risk=True only once you've verified out of band "
                f"that this is safe, and run verify_board on the confirmed result: only its "
                f"PASS is a verdict (a pcb_run_drc run is not the gate).",
                **zone_report,
            )

        try:
            route_selection.check_request(write_layer.load(path), nets, skip_nets)  # before any router runs
        except Exception as exc:  # noqa: BLE001 - an unread net or a wrong request routes nothing
            return _incomplete(f"nothing routed: {exc}")

        def select(report: dict) -> route_selection.Selection:
            return route_selection.select(write_layer.load(path), report, nets, skip_nets, route_poured_nets)

        constraints = _read_board_constraints(path)

        # Reached only when there's nothing to warn about (zone_report is
        # None) or the caller explicitly accepted the risk above -- either
        # way, attach a loud, non-silent marker to whatever this call
        # returns rather than letting the acknowledgement be forgotten by
        # the time the result is read.
        zone_obstacle_warning = None
        if zone_report:
            zone_names = ", ".join(f"{z['net']}/{'+'.join(z.get('layers') or [z['layer']])}"
                                   for z in zone_report["filled_zones"])
            zone_obstacle_warning = (
                f"acknowledge_unmodeled_zone_risk=True was passed with {zone_report['filled_zone_count']} "
                f"pre-existing filled copper zone(s) on the board ({zone_names}). Neither backend can be "
                "trusted to route around them (archived backlog P4-06) -- run verify_board on the confirmed "
                "result and check every clearance/short violation near these zones in its complete "
                "violation list: only its PASS is a verdict (a pcb_run_drc run is not the gate)."
            )

        if backend == "kicad_routing_tools":
            layer_count = len(raw_geometry.copper_stack(board._sexp))  # an unreadable table was refused above
            if not layer_count:
                return _incomplete("the board has no layer table, so its number of copper layers is not known: nothing was routed")
            if escalation == "fab":
                # Same validation as the post-route grade (_krt_manufacturability), before any attempt.
                from boardproof.manufacturing_profiles.registry import get_design_rules  # noqa: PLC0415

                from boardproof.manufacturing_profiles.compare import copper_weight  # noqa: PLC0415

                try:
                    copper, _ = copper_weight(write_layer.load(path), manufacturer, layer_count, None, config_id)
                    get_design_rules(manufacturer, layer_count, copper, config_id)
                except Exception as exc:  # noqa: BLE001 - unknown fab or config refuses before routing
                    return _incomplete(f"manufacturer rules not usable, nothing routed: {exc}")
            result = _propose_with_kicad_routing_tools(
                path,
                constraints=constraints,
                unrouted_before=unrouted_before,
                layer_count=layer_count,
                max_attempts=max_attempts,
                timeout_seconds=timeout_seconds,
                escalation=escalation,
                manufacturer=manufacturer,
                config_id=config_id,
                bound=bound,
                select=select,
            )
            if zone_obstacle_warning:
                result.setdefault("zone_obstacle_warning", zone_obstacle_warning)
            if "revision_token" in result:
                result["placement_quality"] = placement_quality.block(path, route=True)
            return result

        attempts: list[dict] = []
        best: dict | None = None

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            # One DSN for every attempt: KiCad's exporter with the board's own net classes.
            # The retry levers are Freerouting's (passes, optimization and selection
            # strategy); no attempt rewrites a width or clearance (build ticket 46).
            try:
                export = export_dsn_with_kicad(path, tmp_root / "dsn")
            except KicadSpecctraError as exc:
                other = _other_router("freerouting") if isinstance(exc, KicadPythonUnavailable) else ""
                return _incomplete(f"KiCad's Specctra export failed: {exc}" + other, attempts=attempts)
            try:
                drc_before, report_before = _before_route(path, tmp_root / "before")
            except Exception as exc:  # noqa: BLE001 - without it no count can be told from the board's own
                return _incomplete(f"DRC with refilled zones of the board before the route could not run, nothing routed: {exc}")
            try:
                selection = select(report_before)
            except Exception as exc:  # noqa: BLE001 - a selection that cannot be made routes nothing
                return _incomplete(f"nothing routed: {exc}")

            for attempt_index in range(1, max_attempts + 1):
                if attempt_index == 1:
                    plan = {"label": "baseline", "reason": "First attempt -- Freerouting's defaults on KiCad's DSN.",
                            "optimization_strategy": None, "selection_strategy": None, "pass_multiplier": 1}
                else:
                    last = attempts[-1]
                    plan = _plan_next_attempt(last["diagnosis"]["categories"], last["freerouting_log"], attempts)
                    if plan is None:
                        break

                attempt_dir = tmp_root / f"attempt_{attempt_index}"
                attempt_dir.mkdir(parents=True, exist_ok=True)
                parameters = {
                    "max_passes": max_passes * plan.get("pass_multiplier", 1),
                    "optimization_strategy": plan.get("optimization_strategy"),
                    "selection_strategy": plan.get("selection_strategy"),
                }
                head = {"attempt": attempt_index, "label": plan["label"], "reason": plan["reason"],
                        "parameters": parameters}

                try:
                    attempt = _freerouting_attempt(export, attempt_dir, timeout=timeout_seconds, java_path=java_path, **parameters)
                except BoardChangedDuringRouting as exc:
                    return _board_changed(exc, attempts=attempts, **_import_failure_fields(exc))
                except FreeroutingError as exc:
                    attempts.append({**head, "error": f"Freerouting failed: {exc}"})
                    break
                except KicadSpecctraError as exc:
                    attempts.append({**head, "error": f"KiCad's SES import failed: {exc}", **_import_failure_fields(exc)})
                    break

                if dropped := attempt["freerouting_log"].get("environment_dropped"):
                    head = {**head, "environment_dropped": dropped}  # also on the record of a later failure
                trial_pcb = _trial_copy(Path(export["snapshot_pcb"]), attempt_dir / "trial")
                # Freerouting routes every net; what it lays on a left-out one is not applied.
                trace_specs = selection.keep(attempt["trace_specs"])
                via_specs = selection.keep(attempt["via_specs"])
                expected = selection.keep_keys(attempt["expected_copper"])
                not_applied = (len(attempt["trace_specs"]) + len(attempt["via_specs"])
                               - len(trace_specs) - len(via_specs))
                try:
                    _apply_specs(trial_pcb, trace_specs, via_specs, expected_copper=expected)
                    drc_summary = _drc_summary(trial_pcb)
                    trial_status = write_layer.load_pcb(trial_pcb).routing_status()
                except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
                    attempts.append({**head, "error": f"could not apply/verify trial route: {exc}",
                                     "code": getattr(exc, "code", None)})
                    break

                diagnosis = _diagnose_routing(drc_summary, selection.keep_status(trial_status), constraints,
                                              attempt["freerouting_log"])
                score = _route_score(selection.counted_open(drc_summary))
                flags = _freerouting_flags(attempt)
                record = {
                    **head,
                    "dsn_exporter": export["exporter"],
                    "ses_import": attempt["import"],
                    "router_flags": flags,
                    "existing_copper_lost": attempt["lost_copper"],
                    "drc_summary": {k: v for k, v in drc_summary.items() if k != "violations"},
                    "diagnosis": diagnosis,
                    "freerouting_log": attempt["freerouting_log"],
                    "score": _score_report(score),
                    "trace_count": len(trace_specs),
                    "via_count": len(via_specs),
                    **({"copper_of_left_out_nets_not_applied": not_applied} if not_applied else {}),
                }
                attempts.append(record)

                if best is None or score < best["_score"]:
                    best = {"_score": score, "trace_specs": trace_specs, "via_specs": via_specs,
                            "expected_copper": expected, "router_flags": flags,
                            "lost_copper": attempt["lost_copper"],
                            "attempt": attempt_index}

                if score[0] == 0 and score[1] == 0:
                    break  # no shorts, everything connected -- nothing left worth retrying for

        if best is None:
            return _incomplete("no attempt produced a usable route", attempts=attempts)

        token = _register_proposal(path, best["trace_specs"], best["via_specs"], best["router_flags"],
                                   expected_copper=best["expected_copper"], bound=bound, lost=best["lost_copper"])

        best_record = attempts[best["attempt"] - 1]
        result = {
            "status": "pending_confirmation",
            "placement_quality": placement_quality.block(path, route=True),
            "backend": "freerouting",
            "revision_token": token,
            "best_attempt": best["attempt"],
            "attempts_tried": len(attempts),
            "trace_count": len(best["trace_specs"]),
            "via_count": len(best["via_specs"]),
            "unrouted_nets_before": unrouted_before,
            "drc_before": drc_before,
            "best_attempt_drc_summary": best_record.get("drc_summary"),
            "net_selection": selection.report,
            "zone_fill_note": ZONE_FILL_NOTE,
            **_comparison_note(attempts),
            "best_attempt_diagnosis": best_record.get("diagnosis"),
            "router_flags": best["router_flags"],
            "requires_acknowledgement": bool(best["router_flags"]),
            "attempts": attempts,
            "pair_rules": export.get("pair_rules"),
            "pair_rules_note": pair_rules_note(export.get("pair_rules")),
            "warning": (
                "Autorouted output -- review before trusting, even the best-scoring attempt. "
                "Call confirm_route with this revision_token to actually apply it, then run "
                "verify_board on the board: only its PASS is a verdict (pcb_run_drc and the DRC "
                "counts here are single runs, not the gate). " + HAND_WORK_NOTE + BASELINE_NOTE
            ),
        }
        summary = best_record.get("drc_summary")
        result["warning"] = (_open_note(path, selection.counted_open(summary or {})) + selection.note(summary)
                             + result["warning"])
        if zone_obstacle_warning:
            result["zone_obstacle_warning"] = zone_obstacle_warning
        return result

    def confirm_route(pcb_path: str, revision_token: str, acknowledge_router_flags: bool = False,
                      locked: bool = False) -> dict:
        """Apply a previously-proposed autoroute result. Consumes the
        token -- a second confirm with the same token fails rather than
        re-applying.
        Before and after the write it runs one kicad-cli DRC on a scratch copy
        of the project with the zones refilled (drc_before: the board's own
        findings; drc_after). The refill is not written to the board. With
        either run failing the answer is `incomplete`, the route applied.

        acknowledge_router_flags: leave False (the default). A proposal whose
        propose result said `requires_acknowledgement: true` is REFUSED unless
        this is True, and the revision_token stays valid after the refusal.
        The flags: KRT `strict_sizes_violated` (a feature below its requested
        size), `router_exit_nonzero:<code>`, `router_version_mismatch`;
        Freerouting `ses_import_incomplete` (KiCad's SES import skipped items,
        put copper on no net, ignored polygon wires, added more copper than the
        session holds, or a count was unreadable), `arcs_not_applied` (the
        routed arcs are not applied, so those connections stay unrouted),
        `existing_copper_removed` (copper already on the board is missing from
        the routed copy). Set True only after the human has read the
        proposal's `router_flags` and their evidence and accepted them; never
        set it to get past a refusal on your own.

        locked=true writes the new tracks and vias locked.

        A proposal whose routed copy removed or changed a locked track, arc or via is refused with
        `code: locked_copper_changed`, naming each; no acknowledgement lifts it.

        A write that is not the routed copy's copper is refused with
        `code: write_not_verified`; the board is unchanged and the token stays
        valid.

        Refuses, nothing written, when the board or another project file changed
        since the propose read it, .kicad_prl apart (`proposal_stale`: propose
        again), and for a board that is a symbolic link (`linked_board`); the
        propose tools refuse such a link too.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry.
        """
        _evict_stale_pending_routes()
        entry = _PENDING_ROUTES.pop(revision_token, None)
        if entry is None:
            return {"status": "error", "reason": checkpoint.no_proposal_reason(revision_token, "route")}
        proposal, _expires_at = entry

        if proposal["pcb_path"] != str(Path(pcb_path)):
            _PENDING_ROUTES[revision_token] = entry  # put back -- caller mismatch, not a decision to discard
            return {"status": "error", "reason": "pcb_path does not match the path this proposal was made for"}

        if (stale := checkpoint.binding_refusal(pcb_path, proposal["bound"])) is not None:
            _PENDING_ROUTES[revision_token] = entry  # usable again only when the files are what the propose read
            return stale

        if not isinstance(locked, bool):
            _PENDING_ROUTES[revision_token] = entry
            return {"status": "error", "code": "invalid_argument", "reason": f"locked must be true or false, got {locked!r}"}
        if lost_locked := proposal.get("lost_locked"):
            names = ", ".join(f"{row['kind']} {row['uuid']} of net {row['net'] or '(none)'}" for row in lost_locked[:10])
            return {"status": "refused", "ok": False, "code": "locked_copper_changed",
                    "reason": f"the router's result removes or changes {len(lost_locked)} locked item(s): {names}; "
                              "nothing was written: route again",
                    "locked_copper": lost_locked}
        router_flags = list(proposal.get("router_flags") or [])
        if router_flags and not acknowledge_router_flags:
            _PENDING_ROUTES[revision_token] = entry  # refusal is not a decision: the token stays valid
            meanings = "; ".join(f"{flag}: {_FREEROUTING_FLAG_MEANINGS[flag]}" for flag in router_flags
                                 if flag in _FREEROUTING_FLAG_MEANINGS)
            return {
                "status": "refused",
                "reason": (
                    f"this proposal carries router flags {router_flags}"
                    + (f" ({meanings})" if meanings else "")
                    + "; review the propose result's evidence (KRT: delivered_below_requested, version_check; "
                    "Freerouting: ses_import, or attempts[best_attempt - 1].ses_import from "
                    "propose_route_with_retry) and call confirm_route again with "
                    "acknowledge_router_flags=True to apply it anyway. "
                    "The revision_token is still valid."
                ),
                "router_flags": router_flags,
            }

        drc_before = _drc_of_board(pcb_path)
        if (stale := checkpoint.binding_refusal(pcb_path, proposal["bound"])) is not None:  # as late as it can be
            _PENDING_ROUTES[revision_token] = entry
            return stale

        try:
            before: Any = write_layer.load(pcb_path)
        except Exception as exc:  # noqa: BLE001 - kept for the net check, which then reports it unchecked
            before = exc
        try:
            write_check = _apply_specs(pcb_path, proposal["trace_specs"], proposal["via_specs"],
                                       expected_copper=proposal.get("expected_copper"),
                                       **({"locked": True} if locked else {}))
        except write_layer.WriteLayerError as exc:
            _PENDING_ROUTES[revision_token] = entry  # nothing was written: the token stays valid
            if (locked := write_layer.as_lock_refusal(exc)) is not None:
                return {**locked, "original_unchanged": True}
            return {"status": "error", "ok": False, "code": exc.code, "reason": f"failed to apply proposed route: {exc}",
                    "mismatches": exc.details.get("mismatches", []), "original_unchanged": True}
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            return {"status": "error", "reason": f"failed to apply proposed route: {exc}"}

        drc_after = _drc_of_board(pcb_path)

        confirmed = {
            "status": "confirmed",
            "traces_applied": len(proposal["trace_specs"]),
            "vias_applied": len(proposal["via_specs"]),
            "write_check": write_check,
            "drc_before": drc_before,
            "drc_after": drc_after,
            "zone_fill_note": ZONE_FILL_NOTE,
            "note": GATE_NOTE,
            "hand_work": HAND_WORK_NOTE,
        }
        unmeasured = [f"{key}: {counts['reason']}" for key, counts in (("drc_before", drc_before), ("drc_after", drc_after))
                      if counts.get("status") == "incomplete"]
        if unmeasured:
            confirmed.update(status="incomplete", reason="the route was applied, but not measured: " + "; ".join(unmeasured))
        elif "net_warning" in drc_after:
            confirmed.update(status="incomplete", reason=f"the route was applied, but drc_after: {drc_after['net_warning']}")
        if locked and any(write_check["duplicates_skipped"].values()):
            reason = "some of the route is already on the board, was not written and so is not locked: lock it with lock_copper"
            confirmed.update(status="incomplete", reason="; ".join(filter(None, (confirmed.get("reason"), reason))))
        if router_flags:
            confirmed["router_flags_acknowledged"] = router_flags
        return net_propagation.with_net_check(confirmed, before, pcb_path)

    def diagnose_placement_congestion(
        pcb_path: str, krt_log_path: str, proximity_mm: float = 15.0, max_suggestions: int = 10
    ) -> dict:
        """Turn a real KiCadRoutingTools route log into specific,
        evidence-backed footprint-move suggestions, instead of leaving a
        human to grep/read the log by hand (as tickets 05/12 both did on
        this project's own rung-3 board -- the manual process this tool
        automates).

        `krt_log_path` is the real streamed log file `run_kicad_routing_tools`
        already writes (the `stdout_log` path in its return dict, or
        `propose_route_with_retry`'s per-attempt `router_log`) -- pass that
        path, not a copy of its text. Every suggestion cites its real
        evidence: which net KRT's search reported as blocking, how many
        times, and the real board distance to the nearest footprint on each
        of the two nets involved. Diagnostic only -- never moves anything
        itself; apply a suggestion via place_footprints and re-verify with
        pcb_check_collisions. Each footprint has at_page_mm and at_local_mm, the [x, y] that
        place_footprints takes; at_local_mm is null where the origin is not exactly known (origin_problem).
        """
        log_file = Path(krt_log_path)
        if not log_file.is_file():
            return _incomplete(f"log file not found: {krt_log_path}")
        try:
            log_text = log_file.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            return _incomplete(f"could not read log file: {exc}")
        return suggest_placement_fixes_for_congestion(
            pcb_path, log_text, proximity_mm=proximity_mm, max_suggestions=max_suggestions
        )

    _READ_ONLY_LOCAL = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
    mcp.add_tool(
        diagnose_placement_congestion,
        description=(
            "Diagnose PLACEMENT congestion from a real KiCadRoutingTools route log: parses its "
            "'Blocking obstacles' evidence and correlates blocking nets with real footprint "
            "positions on the board, producing specific, evidence-cited footprint-move "
            "suggestions (which ref, how far, why) -- does NOT modify the board. Each footprint has at_page_mm "
            "and at_local_mm (what place_footprints takes as x, y; null when the origin is not exactly known)."
        ),
        annotations=dict(_READ_ONLY_LOCAL),
    )
    mcp.add_tool(
        add_traces,
        description=(
            "Add multiple traces to a PCB in one batch call -- never loop this one segment at a time. "
            + _PIN_TRACKS_RULE +
            "The new tracks are measured against other nets' copper, and the answer leads with copper_shorts (new_item, net, item, item_net, "
            "and item_id where the item has a uuid; the first 50 without detail=true), then copper_summary, copper_counts, zone_refill_count and copper_check; detail=true "
            "adds copper_hits (per new track, one record per pair of items: short, clearance_fault or not_judged), zone_refill and every "
            "reason, which without it are in the file copper_full_lists.path names. "
            "dry_run=true writes nothing and looks first: the same answer with would_add, and picture (a PNG in output_dir, else in the "
            "temporary folder) of the area with the planned tracks outlined, pad names and the board-local grid; the KiCad net check of a "
            "write does not run then. After a write, picture_call is the render_board_routing call (load_toolset diagnostics) that draws "
            "the area of the new tracks with 1 mm round it, its arguments filled in. "
            "Not checked: board edge clearance, keepouts, hole-to-hole, net ties, copper graphics, connectivity of the board. "
            "Keep check_copper on: KiCad gives a track that touches only another net's copper that net, so its DRC can show no short there. "
            "check_copper=false skips this measurement (status incomplete: nothing was checked). "
            "Only a verify_board PASS may be reported as routed or done. "
            "locked=true writes them locked. "
            + _TRACE_FRAME_RULE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        lock_copper,
        description=(
            "Lock or unlock tracks, arcs and vias that are on the board, many in one call, chosen by nets, uuids "
            "or areas (board-local mm, as add_traces takes them). The routers do not move a locked item, and "
            "confirm_route refuses a result that changes one: lay critical nets, lock them, then route. The answer "
            "names what changed and what was not found (status incomplete then). Footprints: lock_footprints. "
            + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_route_with_freerouting,
        description=(
            "Run Freerouting (real local subprocess) against a board and propose the result -- "
            "does NOT modify the board. Mandatory human checkpoint: call confirm_route with the "
            "returned revision_token to actually apply it. Autorouting quality is inconsistent, "
            "always review before trusting. A board saved while Freerouting runs is refused "
            "(code board_changed_during_routing, no proposal). Neither the proposal nor confirm_route's "
            "DRC counts are evidence: only a verify_board PASS on the confirmed board may be reported as "
            "routed or done. " + rule_files.SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    )
    mcp.add_tool(
        confirm_route,
        description=(
            "Apply a previously-proposed autoroute (either backend) by its revision_token through "
            "kicad_tools. One kicad-cli DRC before and one after the write, each on a scratch copy with the "
            "zones refilled, give drc_before (the board's own findings) and drc_after: violation_count, "
            "error_count, unconnected_count, short_count (with the copper whose file net differs from KiCad's; null "
            "when not compared); at_least names lists KiCad cut off. No refill is "
            "written (zone_fill_note: run propose_zone_refill). If a run fails the status is incomplete and "
            "the route stays applied. " + net_propagation.FIGURES_SENTENCE + " With a net_warning in drc_after the "
            "status is incomplete. "
            "These runs are not the acceptance gate: run verify_board on the board, and only its "
            "PASS may be reported as routed or done. A proposal flagged requires_acknowledgement is "
            "refused (token stays valid) unless acknowledge_router_flags=True. Flags: KRT "
            "strict_sizes_violated, router_exit_nonzero:<code>, router_version_mismatch; Freerouting "
            "ses_import_incomplete (KiCad's import skipped items, put copper on no net, ignored polygon "
            "wires, added more copper than the session holds, or a count was unreadable), "
            "arcs_not_applied (the router's arcs are not applied; those connections stay open), "
            "existing_copper_removed. Either backend flags existing_copper_removed when the router's result removed or "
            "changed copper that was on the board; a locked item so changed is refused (locked_copper_changed). "
            "locked=true writes the new copper locked. "
            + checkpoint.BINDING_SENTENCE + " " + net_propagation.SENTENCE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_route_with_retry,
        description=(
            rule_files.SENTENCE + " "
            "A proposal carries placement_quality, a warning on capacitors and passives placed far from their pins; "
            "with findings its before_routing says to repair the placement before routing. "
            "Diagnose-and-retry autorouting: run the chosen backend (freerouting, default, or "
            "kicad_routing_tools -- ~50x faster, routes .kicad_pcb directly), score against real "
            "kicad-cli DRC against the board's ORIGINAL rules (never the router's own score), "
            "categorize failures, retry with a targeted parameter adjustment (bounded, default 3 "
            "attempts), and propose the best-scoring attempt -- does NOT modify the board. Every count is from "
            "a DRC with the zones refilled on a scratch copy; drc_before holds the board's own findings before "
            "the route, and at_least marks counts at KiCad's list limit. If drc_before cannot be measured, the call is incomplete with no token. "
            + net_propagation.FIGURES_SENTENCE + " "
            "escalation='board' (default) pins the board's own rules as a hard floor; 'fab' is an "
            "explicit opt-in to relax them and is graded for manufacturability against `manufacturer`; "
            "`config_id` picks the fab's rule set by name (required for eurocircuits); config_id applies "
            "only with escalation='fab' on kicad_routing_tools; there a config_id the profile requires but is missing, "
            "an unknown config_id, or an unknown manufacturer, is refused as incomplete before any routing attempt. Call confirm_route "
            "with the returned revision_token to apply it. "
            "RUN TIME: one router run takes up to timeout_seconds (default 300), plus KiCad's DRC; there are up to "
            "max_attempts runs, on kicad_routing_tools up to twice that. A client that stops waiting earlier (often "
            "after 60 s) loses the answer and the revision_token, and nothing can ask for them later: before the call "
            "raise the client's tool time limit above the whole run (Claude Code: MCP_TOOL_TIMEOUT, milliseconds), or "
            "make the run small (max_attempts=1, nets). "
            "NETS: nets routes only those, skip_nets all but those (not both; exact names, an unknown one is refused). "
            "Left-out nets get no copper and do not count as the router's failures (verify_board still counts them). "
            "By default a net with a filled pour and no open connection in KiCad's DRC is left to its pour, and one "
            "with open connections goes to the router, their ends named (net_selection); route_poured_nets=True or nets "
            "hand the router a poured net all the same; if that cannot be told the call is refused. "
            "short_count is KiCad's shorting findings plus the copper whose file net differs from KiCad's, null when "
            "that was not compared. "
            "With freerouting, a board saved during the "
            "run is refused (code board_changed_during_routing, no proposal). The score only ranks "
            "attempts; it is not a verdict. Only a verify_board PASS on the confirmed board may be "
            "reported as routed or done."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    )

    def propose_dangling_copper_removal(pcb_path: str, output_dir: str | None = None, ctx: Context | None = None) -> dict:
        """Dry run: the dangling vias and track stubs KiCad's DRC reports, each with net, position, layer and reason."""
        plan = (
            f"plan: one kicad-cli DRC run per round (zone refill when the board has zones), at most "
            f"{_dangling_copper.MAX_ROUNDS + 1} rounds, on {verification.board_size(pcb_path)}; "
            "expected duration: no estimate, the number of rounds is not known before the run, and a run with "
            "zone refill takes longer than one without and was not measured for this tool; for a run without refill, "
            f"{verification.DRC_RUN_MEASURED}"
        )
        return verification.announced_and_timed(
            ctx, plan, lambda: _dangling_copper.propose_dangling_copper_removal(pcb_path, output_dir)
        )

    def confirm_dangling_copper_removal(pcb_path: str, revision_token: str) -> dict:
        """Apply a propose_dangling_copper_removal proposal onto a new board revision."""
        result = _dangling_copper.confirm_dangling_copper_removal(pcb_path, revision_token)
        return _revision_checked(result, pcb_path)

    mcp.add_tool(
        propose_dangling_copper_removal,
        description=(
            "Dry run of removing dangling vias and track stubs (typically left by a router import) from a board; "
            "writes no design file and returns a revision_token. "
            + kicad_cli.PRL_SENTENCE + " "
            + _dangling_copper.DANGLING_SENTENCE
            + " dangling_removed lists each item the confirm would remove (net, position, layer, reason), kept the rest with the reason."
            " wall_time_s is the measured seconds of this call; before the first DRC run one progress notification "
            "states the board size and what the expected duration is based on (also in progress.plan)."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_dangling_copper_removal,
        description=(
            "Apply a propose_dangling_copper_removal proposal: writes a NEW board revision without the listed items, "
            "reloaded from disk and compared (exactly the listed items are gone, every other node is unchanged), then "
            "checked with a second kicad-cli DRC run (no unconnected pair may be new); a mismatch returns ok false "
            "and writes nothing. The revision_token is single use. This is not a routing or done claim: only a "
            "verify_board PASS on the new revision may be reported as routed or done. "
            + net_propagation.SENTENCE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )

    def propose_via_fill_moves(pcb_path: str, output_dir: str | None = None) -> dict:
        """Dry run: each via outside its net's stored zone fill with the point it would move to."""
        return _via_fill_move.propose_via_fill_moves(pcb_path, output_dir)

    def confirm_via_fill_moves(pcb_path: str, revision_token: str, move_locked: list[str] | None = None) -> dict:
        """Apply a propose_via_fill_moves proposal onto a new board revision."""
        result = _via_fill_move.confirm_via_fill_moves(pcb_path, revision_token, move_locked)
        return _revision_checked(result, pcb_path)

    mcp.add_tool(
        propose_via_fill_moves,
        description=(
            "Dry run of moving every via that lies outside its net's zone fill into the fill (the sibling of "
            "propose_dangling_copper_removal, which only removes copper); writes nothing and returns a revision_token. "
            + _via_fill_move.MOVE_SENTENCE
            + " moves lists each via (uuid, net, at, to, distance_mm, locked); incomplete lists vias that could not be judged."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_via_fill_moves,
        description=(
            "Apply a propose_via_fill_moves proposal: writes a NEW board revision with each unlocked listed via, and each "
            "locked one named in move_locked, at its proposed point, refilled with kicad-cli; reloaded from disk it refuses "
            "(ok false, nothing written) unless every moved via reads back at its point and inside its net's stored fill "
            "on every zone layer it spans, kicad-cli DRC reports no via_dangling for any moved via (a moved via that "
            "touches copper on only one layer is refused too), there is no new error-level DRC finding and no "
            "unconnected item opened (" + _net_groups.OPENED_CLAUSE + "). "
            "The revision_token is single use. This is not a routing or done claim: only a verify_board PASS on the new "
            "revision may be reported as routed or done. " + net_propagation.SENTENCE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    def propose_pad_stitching_vias(
        pcb_path: str, nets: list[str] | None = None, pads: list[str] | None = None, exclude_pads: list[str] | None = None,
        max_path_mm: float = _pad_stitching.DEFAULT_MAX_PATH_MM, output_dir: str | None = None, locked: bool = False,
    ) -> dict:
        """Dry run: a stitching via for each ground SMD pad with no layer change near it."""
        return _pad_stitching.propose_pad_stitching_vias(pcb_path, nets, pads, exclude_pads, max_path_mm, output_dir,
                                                         locked=locked)

    def propose_via_grid(pcb_path: str, grids: list[dict], detail: bool = False, output_dir: str | None = None,
                         locked: bool = False) -> dict:
        """Dry run: a grid of stitching vias inside each zone or outline."""
        return _via_grid.propose_via_grid(pcb_path, grids, detail, output_dir, locked=locked)

    def confirm_pad_stitching_vias(pcb_path: str, revision_token: str) -> dict:
        """Apply a propose_pad_stitching_vias or propose_via_grid proposal onto a new board revision."""
        result = _pad_stitching.confirm_pad_stitching_vias(pcb_path, revision_token)
        return _revision_checked(result, pcb_path)

    mcp.add_tool(
        propose_pad_stitching_vias,
        description=(
            "Dry run of one stitching via beside each ground SMD pad that has no layer change near it (propose_stitching_vias takes "
            "cut-off pour areas, not pads); the board is not written and a revision_token is returned. locked=true has the confirm write the vias locked. One call covers the board: every SMD "
            "pad on nets (default: every net whose name reads as ground), narrowed by pads and exclude_pads (\"U1\" or \"U1.7\"). On a "
            "scratch copy refilled by kicad-cli it measures, on a 0.1 mm grid, the shortest way from the pad's edge through the copper of "
            "its net on its own layer to a via or plated pad of the net that meets a track or fill of the net on another layer. Within "
            "max_path_mm (default 5, 0.5 to 20) the pad is in near_a_layer_change. Otherwise vias gets one through via, size and drill of "
            "the net class, at the point nearest by that way where the whole via lies in fill of its net on the pad's layer and on another "
            "one, clear by the board's own rules of all other copper but zone fill, of holes, the board edge and rule areas, and of pads and vias of its own net, so "
            "never in a pad. It can pierce fill of another net on a layer between; the refill makes room there. Pads a planned via "
            "serves too are in served_by_a_planned_via; every other pad is in without_via with its reason (for example no fill of its net "
            "on its own layer: this tool lays no track). Not seen here, only by the confirm: a custom rule that disallows vias, and copper "
            "graphics (named in not_measured). not_found lists names that match no such pad; not_measured what the search did "
            "not read. Status: proposed; nothing_to_do (every checked pad is near a layer change); incomplete (no via can be planned but a pad or "
            "name is open, or the board could not be read); nothing_checked. " + rule_files.SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_via_grid,
        description=(
            "Dry run of grids of stitching vias, each inside a copper zone or an outline (one via per pad: propose_pad_stitching_vias; one per "
            "cut-off pour area: propose_stitching_vias); the board is not written and a revision_token for confirm_pad_stitching_vias is returned. locked=true has it write them locked. "
            + _via_grid.GRID_SENTENCE + " Each via keeps the board's own rules (clearance, hole, hole-to-hole, board edge, rule areas) to every other item, vias "
            "of its own net included. A custom rule for the distance of holes or to the board edge counts there whatever its condition. It can pierce fill of another net; the refill makes room there, and the confirm refuses if that opens a net. "
            "Refused by name, because the confirm would refuse every via: a size or drill the board's minimums or a custom rule do not allow (a rule with a condition this tool does not read is named in not_measured instead, unless the via breaks every limit that could count), a pitch that brings "
            "the holes too close, more than 6 decimals, and a project that ignores a DRC check a new via can break. grids gives per grid the number of "
            "points and vias, joins (vias per set of layers), fill_came_with_via (with outside_fill: vias at places that have no fill on two layers now) and left_out (points per reason; reasons explains them); detail: true adds "
            "via_points and left_out_points with each single point. not_measured names what only the confirm sees: copper graphics, and custom "
            "rules with a condition this tool does not read. Status: proposed; refused; error (the call itself is wrong); incomplete (no point can have a "
            "via, or the board could not be read). " + rule_files.SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_pad_stitching_vias,
        description=(
            "Apply a propose_pad_stitching_vias or propose_via_grid proposal: writes a NEW board revision with every proposed via, the original is untouched. "
            + _pad_stitching.CHECK_SENTENCE + " fill_area_change lists each zone layer whose fill changed (net, layer, zone, change_mm2), a plane "
            "of another net that a via pierces included (zones alike in uuid, net, name, priority, layers and outline are one row, with loss_possible true when one may have lost fill to the gain of another); without_via repeats the pads that got none. For a grid the answer has vias_added_count, via_uuids and left_out (points per reason) in place of vias_added, pads_covered and without_via. The revision_token is single use. This is not a routing or "
            "done claim: only a verify_board PASS on the new revision may be reported as routed or done. "
            + net_propagation.SENTENCE + " " + rule_files.SENTENCE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )

    def propose_track_window_clear(pcb_path: str, windows: list[dict], output_dir: str | None = None) -> dict:
        """Dry run: the segments each window would remove."""
        return _track_edit.propose_track_window_clear(pcb_path, windows, output_dir)

    def propose_track_end_moves(pcb_path: str, moves: list[dict], output_dir: str | None = None) -> dict:
        """Dry run: the track ends and vias each move would shift."""
        return _track_edit.propose_track_end_moves(pcb_path, moves, output_dir)

    def propose_bundle_pitch(pcb_path: str, bundles: list[dict], output_dir: str | None = None) -> dict:
        """Dry run: the member and joined track ends each bundle would shift onto its pitch."""
        return _bundle_pitch.propose_bundle_pitch(pcb_path, bundles, output_dir)

    def propose_via_edits(pcb_path: str, edits: list[dict], output_dir: str | None = None, locked: bool = False) -> dict:
        """Dry run: the vias the edits would add, remove and move, and what that cuts off."""
        return _via_edit.propose_via_edits(pcb_path, edits, output_dir, locked=locked)

    def propose_track_width_edits(pcb_path: str, edits: list[dict], output_dir: str | None = None) -> dict:
        """Dry run: the widths the edits would set, proven by KiCad's DRC after a refill on scratch copies."""
        return _track_width_edit.propose_track_width_edits(pcb_path, edits, output_dir)

    def confirm_track_edit(pcb_path: str, revision_token: str) -> dict:
        """Apply a propose_track_window_clear, propose_track_end_moves, propose_bundle_pitch, propose_via_edits or propose_track_width_edits proposal onto a new board revision."""
        result = _track_edit.confirm_track_edit(pcb_path, revision_token)
        return _revision_checked(result, pcb_path)

    mcp.add_tool(
        propose_track_window_clear,
        description=(
            "Dry run of removing track segments by window; writes nothing and returns a revision_token. Each window "
            "{net, layer, x_min, y_min, x_max, y_max, expected} selects the top-level segments of that net on that layer "
            "whose two ends both lie inside the rectangle (bounds inclusive; arcs and vias are never selected). The whole "
            "call is refused when any window does not match exactly `expected` segments, a segment is locked, a group "
            "member, or in two windows. left_dangling lists the remaining track ends and vias at a removed segment's end "
            "that afterwards share no end point with another track of the net and sit on no via of the net (an end on the "
            "middle of another segment is listed too; pads and zones are not read), so use "
            "propose_dangling_copper_removal for KiCad's own verdict. " + _track_edit.CONTACTS_CLAUSE + _track_edit.JOINTS_CLAUSE + _track_edit.FRAME_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_track_end_moves,
        description=(
            "Dry run of moving track ends in place; writes nothing and returns a revision_token. Each move "
            "{net, layer, from, to, follow=false, expected=1} sets the coordinate tokens of the existing nodes, so uuids "
            "and the rest of each track stay. Without follow it moves the segment ends of that net on that layer at "
            "`from`; with follow, also the net's vias at `from` and, only when such a via exists, the net's segment ends "
            "at `from` on the other layers (any via of the net there counts; its layer span is not read). Pads never "
            "move and arcs are never moved. The whole call is refused when a move does not match exactly `expected` "
            "ends, an arc of the net ends at `from` on the given layer (or, with follow and a via there, on any layer), "
            "an item is locked, an end is moved twice, or a segment would get zero length; a call that moves "
            "nothing returns nothing_to_do. expected counts every item moved: with follow, the via or vias at `from` and the "
            "segment ends there on the other layers too. Clearance and connectivity are not checked, here or by "
            "confirm_track_edit: run check_changed_copper and pcb_run_drc on the new revision; only a verify_board PASS there "
            "may be reported as routed or done. " + _track_edit.CONTACTS_CLAUSE + _track_edit.JOINTS_CLAUSE + _track_edit.FRAME_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_bundle_pitch,
        description=(
            "Dry run of setting a bundle pitch: pulls the parallel tracks of one bundle onto one even centre-to-centre "
            "pitch; writes nothing to the board and returns a revision_token for confirm_track_edit. Each bundle "
            "{layer, nets, member, pitch_mm} names a bundle that report_track_bundles (default parameters) finds on that "
            "layer with exactly those nets and the member segment [[x, y], [x, y]] (its from and to as that report "
            "lists them); use its "
            "target_pitch_mm as pitch_mm. Each net must have one member segment there. The member with the smallest "
            "offset stays; each other member moves sideways, both ends by one vector, so uuids stay. At each moved end, "
            "every other segment end of the net on that layer is moved with it, so bends stay joined. The whole call is "
            "refused when the bundle is not found exactly once, a via or arc of the net sits at a moved end, an item is "
            "locked, an end would move twice or a segment would get zero length. Before a token is issued the edit is "
            "written to a scratch copy and refused unless check_changed_copper on the moved tracks returns neither status error nor status incomplete, no "
            "violation and no rule_dependent row (it reads the stored zone fill) and a kicad-cli DRC before and after "
            "shows no unconnected pair that opened (" + _net_groups.OPENED_CLAUSE + "). A contact at a moved end other than a segment end, via or arc (an end "
            "on a pad, a T-junction on a member's middle) is protected only by that DRC proof. moved lists every end "
            "with from and to. "
            + _track_edit.CONTACTS_CLAUSE + _track_edit.JOINTS_CLAUSE + _track_edit.FRAME_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_via_edits,
        description=(
            "Dry run of adding, removing and moving single named vias in one call; writes nothing to the board and returns "
            "a revision_token for confirm_track_edit. locked=true has the added vias written locked. Each edit is one of {action: \"add\", at, net, size_mm, drill_mm, "
            "layers?}, {action: \"remove\", uuid} and {action: \"move\", uuid, to}; remove and move also take at with net "
            "(the via's exact point) instead of uuid. at and to are [x, y]. layers is [first, last] copper layer, default "
            "a through via; a pair that ends on one outer layer makes a blind via, on none a buried one. The whole call "
            "is refused on one bad edit: an unknown, missing or misplaced key, a net or layer the board does not have, a "
            "drill not below the size, a coordinate, size or drill beyond 2147 mm (more than KiCad can hold), a name that fits no via or several, a via named twice, a locked via, removing a "
            "group member, or two vias that would share a point. A move takes the via alone: propose_track_end_moves "
            "with follow=true moves it with its tracks. added lists the new uuids; removed and moved list each via with "
            "touches, the copper of its net on it before the edit. cut_off lists, per net, the open links that "
            "kicad-cli DRC finds on a scratch copy with the edit and that are new or not proven old (" + _net_groups.OPENED_CLAUSE.replace("refuses", "is listed") + "); "
            "it does not refuse, since new tracks usually follow. If that DRC cannot run the result is incomplete, without "
            "a token. Clearances and the board's minimum via size and drill are not checked: after the confirm of an "
            "added or moved via, give the result to check_changed_copper as confirm_result (a call that only removed vias leaves nothing to check there), "
            "and run pcb_run_drc for the rest; only a verify_board PASS "
            "says that a board is routed or done. "
            + _track_edit.JOINTS_CLAUSE + _track_edit.FRAME_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_track_width_edits,
        description=(
            "Dry run of setting the width of named tracks, wider or narrower; writes nothing to the board and returns a "
            "revision_token for confirm_track_edit. Each edit is {width_mm, uuids} or {width_mm, net, layer, x_min, y_min, "
            "x_max, y_max, expected}, each with an optional below_class_width; the window takes the tracks and track arcs of the net on that layer with both ends "
            "inside (bounds inclusive) and must match exactly `expected`. It sets the width it is given or refuses; "
            "propose_track_widening instead looks for the widest width that fits per net. The whole call is refused on one "
            "bad edit: an unknown or missing key, a uuid of no track, a wrong count, a track that is locked, a group member "
            "or named twice, a width below the board's min_track_width, one that a custom track_width rule that holds does not "
            "allow (changed gives the larger minimum as minimum_mm and minimum_from), or one below the net class track_width. KiCad's DRC does "
            "not report the last, since the class width is only the preferred one: below_class_width true in an edit allows it on "
            "purpose for the tracks of that edit, and never lifts the board minimum or a rule. A "
            "rule that only may hold for the track and that the width would break, rules or classes that cannot be read, no class "
            "track_width at all, an ignored copper check, or any custom rule of severity ignore or exclusion that could hide a finding on a track or a zone fill, "
            "make the result incomplete, without a token. Then KiCad refills the zones of two scratch copies, without and "
            "with the edit, and runs its DRC on both: a pour of another net gives way to a wider track, and any new error, "
            "or any new clearance, short, crossing, hole, board edge or track width finding, refuses the call. Listed and "
            "not refused: cut_fills, each filled area that the edit cuts into pieces or that KiCad then drops, with area and "
            "place of each piece and kept false where KiCad drops it; cut_off, the open links that are new or not proven "
            "old; necks, the paths between two pads of a narrowed net whose narrowest place got narrower by more than its tolerance_mm (status nothing_checked when no track gets narrower, incomplete "
            "with the reason where a path cannot be measured, for example over 100 pad pairs; other nets are not measured: "
            "compare_copper_width). The new revision keeps the zone fill stored before the edit: with refill_needed true run "
            "propose_zone_refill on it next. Only a verify_board PASS says that a board is routed or done. "
            + _track_edit.FRAME_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_track_edit,
        description=(
            "Apply a propose_track_window_clear, propose_track_end_moves, propose_bundle_pitch, propose_via_edits or propose_track_width_edits proposal: writes a NEW board revision, "
            "reloaded from disk and compared with the source (exactly the listed segments and vias are gone, exactly the listed "
            "coordinates hold their targets, the listed new vias are there, the listed widths are set, everything else is unchanged); a mismatch returns ok false and writes "
            "nothing. The revision_token is single use. This is not a routing or done claim: only a "
            "verify_board PASS on the new revision may be reported as routed or done. " + net_propagation.SENTENCE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )

    def propose_track_end_snaps(
        pcb_path: str, nets: list[str] | None = None, max_miss_mm: float = _track_end_snaps.DEFAULT_MAX_MISS_MM,
        min_piece_mm: float = _track_end_snaps.DEFAULT_MIN_PIECE_MM, output_dir: str | None = None,
    ) -> dict:
        """Dry run: every near-miss cluster of track ends and the point it would snap onto."""
        return _track_end_snaps.propose_track_end_snaps(pcb_path, nets, max_miss_mm, min_piece_mm, output_dir)

    def confirm_track_end_snaps(pcb_path: str, revision_token: str) -> dict:
        """Apply a propose_track_end_snaps proposal onto a new board revision."""
        result = _track_end_snaps.confirm_track_end_snaps(pcb_path, revision_token)
        return _revision_checked(result, pcb_path)

    mcp.add_tool(
        propose_track_end_snaps,
        description=(
            "Dry run of snapping track ends that just miss their target; writes nothing and returns a revision_token "
            "for confirm_track_end_snaps. It takes the near_miss rows of find_track_end_misses (max_miss_mm, default "
            "0.012, at most 0.1; nets optional), joins them per net and layer into clusters and snaps each cluster onto "
            "one point: a via centre of the net within max_miss_mm, else the centre of the pad whose copper covers a "
            "cluster end, else the end of the longest piece. Ends closer than 0.001 mm (find_track_end_misses' rounding_misses) are left as they are. "
            "Each moved point is addressed by its exact coordinates and the exact count of segment ends there. A cluster "
            "is left out and listed in not_snapped with its reason when two vias or two pads compete, a point lies farther "
            "than max_miss_mm from the target, an arc ends at a moved point, an item there is locked, a segment would get "
            "zero length, a segment on the 45 degree grid would leave it, or a moved segment has a rule_dependent clearance "
            "row (a custom rule that may apply, a pad measured by a box); the other snaps are then still proposed. short_pieces lists moved segments shorter "
            "than min_piece_mm (default 0.06) afterwards; snapped lists each cluster with its target; incomplete_reasons "
            "lists find_track_end_misses' coverage gaps. Before a token is issued the snap is written to "
            "a scratch copy and refused unless check_changed_copper on the moved segments returns neither status error nor "
            "status incomplete, no violation and no rule_dependent row, and a kicad-cli DRC on the stored zone fill (no refill) shows no unconnected "
            "pair that opened (" + _net_groups.OPENED_CLAUSE + ") and no error-level finding that the board before does not have (compared one by one). "
            + "A moved track that a copper drawing, text or zone of a footprint touches or may touch is not snapped (not_snapped). " + _track_edit.JOINTS_CLAUSE + _track_edit.FRAME_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_track_end_snaps,
        description=(
            "Apply a propose_track_end_snaps proposal: writes a NEW board revision; reloaded from disk it is refused (ok "
            "false, nothing written) unless exactly the listed coordinates hold their targets and everything else is "
            "unchanged, check_changed_copper on the moved segments returns neither status error nor status incomplete, no violation and no rule_dependent row, and a kicad-cli DRC of the "
            "stored file (stored zone fill) shows no unconnected pair that opened since the proposal (" + _net_groups.OPENED_CLAUSE + ") and no "
            "error-level finding that the board did not have then. A board changed since the proposal is refused. The "
            "revision_token is single use. This is not a routing or done claim: only a verify_board PASS on the new "
            "revision may be reported as routed or done. " + net_propagation.SENTENCE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )

    def propose_jog_straightening(
        pcb_path: str, nets: list[str] | None = None, jog_max_mm: float = _jog_straightening.DEFAULT_JOG_MAX_MM,
        protect_nets: list[str] | None = None, output_dir: str | None = None,
    ) -> dict:
        """Dry run: every small jog that can be straightened, and every one left alone with its reason."""
        return _jog_straightening.propose_jog_straightening(pcb_path, nets, jog_max_mm, protect_nets, output_dir)

    def confirm_jog_straightening(pcb_path: str, revision_token: str) -> dict:
        """Apply a propose_jog_straightening proposal onto a new board revision."""
        result = _jog_straightening.confirm_jog_straightening(pcb_path, revision_token)
        return _revision_checked(result, pcb_path)

    mcp.add_tool(
        propose_jog_straightening,
        description=(
            "Dry run of straightening small track jogs, all in one call; writes nothing and returns a revision_token for "
            "confirm_jog_straightening. A jog is a jog row of find_track_jogs (jog_max_mm, default 1.0, at most 10; nets "
            "optional): first track, step, third track. One of the two parallel tracks stays; the step and the other one go, and "
            "the corner at that one's outer end moves along the line of the track that ends there until it meets the line of "
            "the track that stays. The line named by straight_piece.on_line_of is tried first, the other one when that is not possible. straightened lists each jog with its new corner, removed and moved "
            "uuids. not_straightened lists every jog left alone with its reason: a track is locked, a group member or in a "
            "bundle before or after the change (report_track_bundles; a foreign arc within 1 mm of the jog or its new line makes that unknown, which counts as a bundle); the net is one half of a differential pair by its "
            "name, a length or skew rule of the .kicad_dru holds or may hold for it, its net class names a tuning "
            "profile, or it is in protect_nets (name there sense pairs and other length-relevant nets, such as CAN_H and "
            "CAN_L, that no name suffix P, N, + or - and no rule shows; an unknown name is an error); not exactly two track ends "
            "meet at a joint; a via or arc lies there; widths differ; the straight piece is blocked (nearest copper, "
            "distance and required distance, or the custom rules it may depend on); only stored fills of other nets stand against the "
            "straight piece, so it would need a refill, and this tool does not refill (straight_piece.refill_nets); other copper of the net touches the piece that would go, its own zone fill "
            "included; or a check below names it. Two jogs that share a track: run again on the new revision. Hooks are not changed. "
            "Before a token is issued the change is written to a scratch copy and must pass check_changed_copper on "
            "the changed tracks (neither status error nor status incomplete, no violation, no rule_dependent row) and a kicad-cli DRC on the stored zone "
            "fill (no refill): no finding of any severity that the board before does not list in the same form, and the "
            "same number of unconnected pairs on every net, none of them new (" + _net_groups.OPENED_CLAUSE + "). Best before zones are drawn: the fill is not redone, so a jog whose new line needs "
            "another net's stored fill to draw back is left alone, and a zone with no stored fill gives incomplete. "
            "Status incomplete means a check could not run, a track could not be read, the project ignores a DRC check this change could affect, or KiCad "
            "cut a list of findings at its limit. "
            + "A jog with a track that a copper drawing, text or zone of a footprint touches or may touch is left alone. " + _track_edit.JOINTS_CLAUSE + _track_edit.FRAME_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_jog_straightening,
        description=(
            "Apply a propose_jog_straightening proposal: writes a NEW board revision and leaves the source as it is. The "
            "written file is reloaded and refused (ok false, nothing kept) unless exactly the listed tracks are gone, exactly "
            "the listed coordinates hold their targets and everything else is unchanged, check_changed_copper on the "
            "changed tracks returns neither status error nor status incomplete, no violation and no rule_dependent row, and a kicad-cli DRC of the stored file "
            "(stored zone fill) shows no finding of any severity that the board at the proposal did not list in the same "
            "form and the same number of unconnected pairs on every net, none of them new (" + _net_groups.OPENED_CLAUSE + "). A check that could not run keeps nothing. A board "
            "changed since the proposal is refused. The revision_token is single use. This is not a routing or done claim: "
            "only a verify_board PASS on the new revision may be reported as routed or done. "
            + net_propagation.SENTENCE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )

    def propose_track_cleanup(pcb_path: str, output_dir: str | None = None) -> dict:
        """Dry run: duplicate tracks that would go and collinear track chains that would become one track."""
        return _track_merge.propose_track_cleanup(pcb_path, output_dir)

    def confirm_track_cleanup(pcb_path: str, revision_token: str) -> dict:
        """Apply a propose_track_cleanup proposal onto a new board revision."""
        result = _track_merge.confirm_track_cleanup(pcb_path, revision_token)
        return _revision_checked(result, pcb_path)

    mcp.add_tool(
        propose_track_cleanup,
        description=(
            "Dry run of a track cleanup on a board: removing duplicate tracks and merging collinear joints into one "
            "track; writes nothing and returns a revision_token. "
            + _track_merge.CLEANUP_SENTENCE
            + " duplicates lists each track the confirm would remove with the one it keeps; merges lists each chain "
            "(kept uuid, removed uuids, new start and end, pieces); summary gives the counts."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_track_cleanup,
        description=(
            "Apply a propose_track_cleanup proposal: writes a NEW board revision, reloaded from disk and compared with "
            "the planned tree (exactly the listed tracks gone, the kept tracks with their new ends, every other node "
            "unchanged, no track end that was not one before), then checked with a kicad-cli DRC run before and after "
            "(no unconnected pair that opened: " + _net_groups.OPENED_CLAUSE + "; no more dangling tracks); a mismatch returns ok false and writes nothing. A board "
            "changed since the proposal is refused. The revision_token is single use. This is not a routing or done "
            "claim: only a verify_board PASS on the new revision may be reported as routed or done. "
            + net_propagation.SENTENCE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )

    def propose_track_widening(pcb_path: str, nets: list[str], target_width_mm: float, step_mm: float = 0.05,
                               output_dir: str | None = None) -> dict:
        """Dry run: the width each track segment of the chosen nets would get."""
        return _track_widening.propose_track_widening(pcb_path, nets, target_width_mm, step_mm, output_dir)

    def confirm_track_widening(pcb_path: str, revision_token: str) -> dict:
        """Apply a propose_track_widening proposal onto a new board revision."""
        result = _track_widening.confirm_track_widening(pcb_path, revision_token)
        return _revision_checked(result, pcb_path)

    mcp.add_tool(
        propose_track_widening,
        description=(
            "Dry run of widening every track segment of the nets named in `nets` (names or fnmatch patterns such as "
            "\"+*V*\"); writes no design file and returns a revision_token. " + kicad_cli.PRL_SENTENCE + " Per segment the width runs from target_width_mm "
            "down in step_mm steps (default 0.05) to the current width, and the widest step at which the segment "
            "clears every foreign track, arc, via, pad, stored zone fill and hole is kept; a segment is never "
            "narrowed. The clearance per pair is resolved as KiCad does (a pad's own clearance, then .kicad_dru "
            "clearance rules in file order, then the larger net-class clearance, never below the board minimum); a "
            "neighbour of the same net class gets the net-class clearance, stricter than KiCad. Fail closed: a pair "
            "a custom rule may change, a track_width rule that may match the net, any physical_clearance, "
            "physical_hole_clearance (or their other names mechanical_clearance, mechanical_hole_clearance), edge_clearance, diff_pair_gap, creepage or silk_clearance rule, or a segment "
            "that already violates a clearance leaves the segment at its width, listed in kept with reason "
            "not_checked (and the rule names) or the violation; a segment named in an error-level violation of the "
            "board's kicad-cli DRC is kept with reason existing_drc_violation; locked segments, group members and "
            "segments that share their uuid with another item of the board are kept too. After the copper check settles, kicad-cli DRC runs on a scratch copy: a widened segment named "
            "in an error-level violation the board did not have steps down one step until none is left (this also "
            "covers board-edge clearance). The result carries gate: not_a_gate. This is not a routing or done "
            "claim: only a verify_board PASS may be reported as routed or done."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_track_widening,
        description=(
            "Apply a propose_track_widening proposal: writes a NEW board revision, reloaded from disk and compared "
            "with the source (only the planned width tokens changed, each to its planned value), the widened "
            "segments checked again against all foreign copper and holes, and a kicad-cli DRC run on the revision "
            "compared with the source's (no error-level violation, keyed by type and item uuids, that the source lacks, and no widened segment named in a source error); a mismatch returns ok "
            "false and writes no revision. A board changed since the proposal is refused. The "
            "revision_token is single use. The result carries gate: not_a_gate. This is not a routing or done "
            "claim: only a verify_board PASS on the new revision may be reported as routed or done. "
            + net_propagation.SENTENCE + " " + kicad_cli.PRL_SENTENCE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )

    def query_board_window(pcb_path: str, windows: list[dict], detail: bool = False) -> dict:
        """Read-only: the nets, tracks, arcs, vias and pads inside each window."""
        return _board_window.query_board_window(pcb_path, windows, detail)

    mcp.add_tool(
        query_board_window,
        description=(
            "Read-only window query; writes nothing. Each window {layers, x_min, y_min, x_max, y_max} (layers: copper, by KiCad "
            "or board name; left out: all) lists its nets with item counts and every top-level track segment (both ends), arc "
            "(start, mid, end), via (at, size) and footprint pad (reference, number, board position, angle) on those "
            "layers, read from the raw tokens. " + _board_window.INSIDE_SENTENCE + " Per window, counts_by_kind and "
            "items_count come first; items is cut to the first 50 unless detail=true (items_truncated says so). Zones "
            "are not read. An unreadable board or window returns status error, never an empty list. Coordinates are the "
            "file's own page coordinates in mm as the raw tokens store them; subtract the origin_mm the result carries "
            "(frame: page) to get add_traces' board-local frame (add_traces writes page = local + origin_mm); where it is null, "
            "origin_problem says why and there is nothing to subtract."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    def propose_zone_refill(pcb_path: str, output_dir: str | None = None) -> dict:
        """Dry run: the copper zones whose fill the confirm would recompute and store."""
        from boardproof import zone_refill

        return zone_refill.propose_zone_refill(pcb_path, output_dir)

    def confirm_zone_refill(pcb_path: str, revision_token: str) -> dict:
        """Apply a propose_zone_refill proposal onto a new board revision."""
        from boardproof import zone_refill

        result = zone_refill.confirm_zone_refill(pcb_path, revision_token)
        output = result.get("output_pcb")
        return {**result, "pcb_path": output, "source_pcb": pcb_path} if isinstance(output, str) else result

    mcp.add_tool(
        propose_zone_refill,
        description=(
            "Dry run of storing a fresh zone fill: lists every copper zone (uuid, name, net, intended_layers, "
            "stored_layers) whose fill the confirm would recompute with kicad-cli and store in a new board revision; "
            "writes nothing and returns a revision_token. A board without copper zones returns nothing_to_do, copper zones "
            "sharing a uuid, without one or in a legacy form (fill_segments, module) return blocked, and so does a board with "
            "teardrops (KiCad 10 saves them without a uuid): the reason names the repair in KiCad 10. " + rule_files.SENTENCE + " Use it "
            "before reading the stored fill (zone fill pieces, cut-off zone areas, ground copper paths) or exporting "
            "for fabrication when verify_board's stored_fill.comparison is not matches. In a file older than version "
            "20250210 KiCad reads the fill of a zone without (filled_areas_thickness no) larger than stored; that is "
            "stale too, and this pair repairs it."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    def propose_via_reduction(
        pcb_path: str,
        nets: list[str],
        parity: str,
        parity_reason: str | None = None,
        baseline: dict | None = None,
        via_cost: int = _via_reduction.DEFAULT_VIA_COST,
        output_dir: str | None = None,
        timeout_s: int = _via_reduction.DEFAULT_TIMEOUT_S,
    ) -> dict:
        """Dry run: reroute each named net with KRT and a raised via cost; keep only checked improvements."""
        return _via_reduction.propose_via_reduction(
            pcb_path, nets, parity=parity, parity_reason=parity_reason, baseline=baseline, via_cost=via_cost,
            output_dir=output_dir, timeout_s=timeout_s,
        )

    def confirm_via_reduction(pcb_path: str, revision_token: str) -> dict:
        """Apply a propose_via_reduction proposal onto a new board revision."""
        result = _via_reduction.confirm_via_reduction(pcb_path, revision_token)
        return _revision_checked(result, pcb_path)

    mcp.add_tool(
        propose_via_reduction,
        description=(
            "Dry run of reducing the vias of a list of nets (exact names, at most "
            f"{_via_reduction.MAX_NETS}) with KiCadRoutingTools; writes nothing and returns a revision_token. "
            + rule_files.SENTENCE + " "
            + _via_reduction.VIA_REDUCTION_SENTENCE
            + f" via_cost is KRT's --via-cost in 0.1 mm of track per via (default {_via_reduction.DEFAULT_VIA_COST}, "
            "KRT's own default is 75); timeout_s bounds each router run. parity, parity_reason and baseline are passed "
            "to verify_board as in verify_board. nets lists each net with vias_before, vias_after and status kept, "
            "rejected or skipped with the reason. This is not a routing or done claim: only a verify_board PASS on the "
            "confirmed board may be reported as routed or done."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_via_reduction,
        description=(
            "Apply a propose_via_reduction proposal: writes a NEW board revision in which only the kept nets' tracks "
            "and vias are replaced by the proposed ones, reloaded from disk and compared (every other node unchanged); "
            "a mismatch returns ok false and writes nothing. A board changed since the proposal is refused. The "
            "revision_token is single use. This is not a routing or done claim: only a verify_board PASS on the new "
            "revision may be reported as routed or done. The revision keeps the old zone fill: run the pour step or "
            "zone refill next. "
            + net_propagation.SENTENCE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_zone_refill,
        description=(
            "Apply a propose_zone_refill proposal: kicad-cli refills every zone of a scratch copy, and only each "
            "copper zone's filled_polygon nodes and its fill node (with KiCad's filled flag) are carried by zone uuid "
            "into a NEW board revision; in a file older than version 20250210 each copper zone also gets "
            "(filled_areas_thickness no), without which KiCad reads the fill min_thickness / 2 too large. The revision "
            "is reloaded from disk and checked: with the filled_polygon nodes, filled_areas_thickness "
            "and the zones' filled flag removed it equals the original, KiCad reads every stored fill with the stored "
            "outline (loaded and saved in a scratch copy), and its stored fill matches a second refill by "
            "the same kicad-cli on every intended layer of every copper zone (verify_board's tolerance). That second "
            "check catches copy errors (a wrong uuid, a wrong layer, a missing zone); it is not an independent check "
            "of KiCad's fill. A failed or timed-out refill, a zone left without fill (named by uuid, net and layers), "
            "copper zones sharing a uuid, or any mismatch returns a failure and writes nothing. A board changed since "
            "the proposal is refused. The revision_token is single use. This is not a "
            "routing or done claim: only a verify_board PASS on the new revision may be reported as routed or done. "
            + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    def propose_zone_outline_edits(pcb_path: str, edits: list[dict], output_dir: str | None = None) -> dict:
        """Dry run: check outline edits of existing copper zones and list the planned outlines."""
        return _zone_outline_edit.propose_zone_outline_edits(pcb_path, edits, output_dir)

    def propose_add_or_merge_zones(pcb_path: str, add: list[dict] | None = None, merge: list[dict] | None = None, output_dir: str | None = None) -> dict:
        """Dry run: plan new copper zones for a part of the board, and merges of zones of one net."""
        return _zone_add_merge.propose_add_or_merge_zones(pcb_path, add, merge, output_dir)

    def confirm_zone_outline_edits(pcb_path: str, revision_token: str, width_paths: dict | None = None) -> dict:
        """Apply a propose_zone_outline_edits or propose_add_or_merge_zones proposal onto a new board revision."""
        return _revision_checked(_zone_outline_edit.confirm_zone_outline_edits(pcb_path, revision_token, width_paths), pcb_path)

    def report_zone_corners(
        pcb_path: str, within_mm: float = 6.0, tolerance_mm: float = 0.1, moved: list[dict] | None = None, before_pcb_path: str | None = None,
        pad_distance_mm: float = 2.0, detail: bool = False,
    ) -> dict:
        """Read-only: zone outlines that lie unevenly round a hole, and zone corners round the old pads of moved footprints."""
        return _zone_corners.report_zone_corners(pcb_path, within_mm, tolerance_mm, moved, before_pcb_path, pad_distance_mm, detail)

    mcp.add_tool(
        report_zone_corners,
        description=_zone_corners.DESCRIPTION,
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_zone_outline_edits,
        description=(
            "Dry run of editing the outline of existing copper zones, for example a small tab so that a pad lands in its "
            "net's copper (a new zone, or two zones made one: propose_add_or_merge_zones); writes nothing and returns a revision_token. "
            + _zone_outline_edit.EDIT_SENTENCE + " " + _zone_outline_edit.REFUSAL_SENTENCE + " " + rule_files.SENTENCE
            + " One refused edit refuses the call. The reason names every edit that fails on its own; the board outline and "
            "other zones are checked only when none does. zones lists each edited zone with outline_before, "
            "outline_after, outline_area_mm2 and cut_circles (nearest_mm: how near the planned outline comes to the middle); the fill is computed by the confirm."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        propose_add_or_merge_zones,
        description=(
            "Dry run of adding copper zones for a part of the board, and of merging zones of one net into one (a plane over the "
            "whole board graded by the gate: propose_pour_step); writes nothing and returns a revision_token for "
            "confirm_zone_outline_edits. " + _zone_add_merge.ADD_SENTENCE + " " + _zone_add_merge.MERGE_SENTENCE + " "
            + _zone_add_merge.REFUSAL_SENTENCE + " " + rule_files.SENTENCE + " One refused entry refuses the call. zones lists each "
            "planned zone with its settings and outline; overlaps_other_nets names every zone of another net the outline overlaps on a "
            "shared layer, with both priorities and which of the two gives way, and overlaps_same_net those of its own net. The "
            "fill is computed by the confirm."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_zone_outline_edits,
        description=(
            "Apply a propose_zone_outline_edits or propose_add_or_merge_zones proposal: writes a NEW board revision with the planned zones and a fresh "
            "kicad-cli fill of every zone. " + _zone_outline_edit.CHECK_SENTENCE + " Reported with before (the source, "
            "freshly refilled) and after: fill_area_mm2 per edited zone and layer (before of a merged zone: all its parts), "
            "other_zones_changed (each other zone whose fill changed, with fill_lost_mm2), islands (fill pieces "
            "of the edited nets with no via and no through-hole pad; count null when they could not be counted) and "
            "new_zones_to_check (added zones that got no fill on a layer, or whose fill touches no pad and no via of their net; no error), "
            "unconnected_changed (nets whose number of unconnected items changed). More unconnected items do not refuse the "
            "edit, they add a warning. unconnected_opened names the nets where an item opened although the number did not rise, or where that "
            "cannot be compared. " + copper_width_compare.WIDTH_PATHS_SENTENCE + " A board changed since the proposal is refused. The revision_token is single use. "
            "This is not a routing or done claim: only a verify_board PASS on the new revision may be reported as routed "
            "or done. " + net_propagation.SENTENCE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    def propose_guided_route(
        pcb_path: str,
        routes: list[dict],
        grid_mm: float = _guided_route.DEFAULT_GRID_MM,
        via_size_mm: float | None = None,
        via_drill_mm: float | None = None,
        bend_cost: float = _guided_route.DEFAULT_BEND_COST,
        via_cost: float = _guided_route.DEFAULT_VIA_COST,
        max_nodes: int = _guided_route.DEFAULT_MAX_NODES,
        output_dir: str | None = None,
        locked: bool = False,
    ) -> dict:
        """Dry run: plan guided A* routes on a 45-degree grid anchored at each start pad centre."""
        return _guided_route.propose_guided_route(
            pcb_path,
            routes,
            grid_mm=grid_mm,
            via_size_mm=via_size_mm,
            via_drill_mm=via_drill_mm,
            bend_cost=bend_cost,
            via_cost=via_cost,
            max_nodes=max_nodes,
            output_dir=output_dir,
            locked=locked,
        )

    def confirm_guided_route(pcb_path: str, revision_token: str) -> dict:
        """Apply a propose_guided_route proposal onto a new board revision."""
        result = _guided_route.confirm_guided_route(pcb_path, revision_token)
        return _revision_checked(result, pcb_path)

    mcp.add_tool(
        propose_guided_route,
        description=(
            "Dry run of a steerable A* single-net router; writes nothing and returns a revision_token for "
            "confirm_guided_route. locked=true has it write the new tracks and vias locked. Each entry of routes specifies net, start (REF.PAD), end (REF.PAD), and optionally "
            "waypoints (list of [x_mm, y_mm]), layers (allowed copper layers), width_mm (default: net class track_width) "
            "and start_direction (compass name in KiCad screen axes where +x is E, +y is S, -y is N, or [dx, dy], snapped to the nearest 45 degrees). Searches sequentially on a 45-degree grid (grid_mm, default "
            "0.1, at most 2.0) anchored at each net's start pad centre, with bend_cost and via_cost. Obstacles are read "
            "from raw tokens with the board's own .kicad_pro and .kicad_dru clearances (no hard-coded per-class values), "
            "including foreign copper, stored foreign zones, keepout zones (tracks/vias not_allowed) and the Edge.Cuts "
            "outline with cutouts; a via also keeps min_hole_to_hole from every drilled hole, those of its own net and the other vias of its path too (so a path that needs two vias close together may be reported no_path). A missing or unapplied .kicad_pro or unreadable .kicad_dru refuses the call. An "
            "unreachable net is listed in no_path with its blocking_window and is never partly written. Before issuing a "
            "token, the proposed copper is written to a scratch copy through the add_traces write path and refused unless "
            "reloaded raw segments and vias match, check_changed_copper returns neither status error nor status incomplete, "
            "no violation and no rule_dependent row, and a kicad-cli DRC on the stored zone fill and again on refilled zones shows no opened unconnected "
            "pair (" + _net_groups.OPENED_CLAUSE + ") and no new finding of any severity (footprint-library findings and the silk and text findings that no track or via takes part in aside; a check the project sets to ignore is judged "
            "as a warning on a scratch copy, and one that cannot be, or a custom rule with severity ignore, refuses). A clean proposal is not routed or "
            "done: only a verify_board PASS counts. " + _track_edit.FRAME_SENTENCE
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_guided_route,
        description=(
            "Apply a propose_guided_route proposal: writes a NEW board revision through the add_traces write path "
            "(never a pcbnew save), reloaded from disk and refused (ok false, nothing written) unless every listed "
            "segment and via landed, check_changed_copper on the new copper returns neither status error nor status incomplete, "
            "no violation and no rule_dependent row, and a kicad-cli DRC on the stored zone fill and again on refilled zones shows no opened "
            "unconnected pair (" + _net_groups.OPENED_CLAUSE + ") and no new finding of any severity since the proposal (footprint-library findings and the silk and text findings that no track or via takes part in aside; a check the project sets to ignore is judged "
            "as a warning on a scratch copy, and one that cannot be, or a custom rule with severity ignore, refuses). "
            "A board changed since the proposal is refused. The revision_token is single use. This is not a routing or "
            "done claim: only a verify_board PASS on the new revision may be reported as routed or done. "
            + net_propagation.SENTENCE + " " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    return [
        "report_zone_corners",
        "propose_zone_outline_edits",
        "propose_add_or_merge_zones",
        "confirm_zone_outline_edits",
        "propose_zone_refill",
        "confirm_zone_refill",
        "query_board_window",
        "propose_track_widening",
        "confirm_track_widening",
        "propose_track_window_clear",
        "propose_track_end_moves",
        "propose_bundle_pitch",
        "propose_via_edits",
        "propose_track_width_edits",
        "confirm_track_edit",
        "propose_track_end_snaps",
        "confirm_track_end_snaps",
        "propose_jog_straightening",
        "confirm_jog_straightening",
        "propose_guided_route",
        "confirm_guided_route",
        "add_traces",
        "propose_part_move",
        "confirm_part_move",
        "lock_copper",
        "propose_route_with_freerouting",
        "confirm_route",
        "propose_route_with_retry",
        "diagnose_placement_congestion",
        "propose_dangling_copper_removal",
        "confirm_dangling_copper_removal",
        "propose_via_reduction",
        "confirm_via_reduction",
        "propose_via_fill_moves",
        "confirm_via_fill_moves",
        "propose_pad_stitching_vias",
        "propose_via_grid",
        "confirm_pad_stitching_vias",
        "propose_track_cleanup",
        "confirm_track_cleanup",
    ]
