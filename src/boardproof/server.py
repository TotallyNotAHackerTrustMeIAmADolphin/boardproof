"""boardproof server entrypoint.

Wires up the toolset registry (see toolsets/registry.py) and loads the
starter kit of always-available tools. Everything else registers itself
on demand via the `load_toolset` meta-tool, per docs/ARCHITECTURE.md's
"Toolset lazy-loading" convention.
"""

from __future__ import annotations

import codecs
import os
import sys
from pathlib import Path
from typing import Literal

import anyio
from mcp.server.mcpserver import Context, MCPServer

from boardproof import (
    argument_hints,
    kicad_cli,
    outside_changes,
    read_from,
    read_guard,
    server_commit,
    sheet_scope,
    tool_list_notice,
    unexpected_errors,
    usage_log,
    write_layer,
)
from boardproof.gate_state import GateState, attach_gate_field
from boardproof.supervisor import Supervisor
from boardproof.toolsets.registry import ToolsetRegistry, how_to_look, startup_names

# Toolsets always available at startup — kept deliberately small.
STARTER_TOOLSETS = ["project"]

# Single tools of other toolsets registered at the start: the ones the everyday tasks need
# (issue 849; with the always-loaded tools nothing has to be loaded for those tasks).
STARTER_TOOLS = {
    "manufacturing": ("run_pre_order_check",),
    "schematic": ("set_properties",),
    "routing": ("propose_route_with_retry", "confirm_route"),
}

# What the client reads at the start of a session: which tool does which task. Under 2,048
# characters, or a client may cut it.
INSTRUCTIONS = (
    "Boardproof changes and checks KiCad projects. Only a verify_board PASS means routed or done. "
    "For these tasks call the tool right away; nothing has to be loaded or opened first:\n"
    "- Check a board before ordering: run_pre_order_check (it runs verify_board and writes the order files).\n"
    "- Change a value and update the board: set_properties on the schematic, then propose_schematic_import "
    "with update_fields, confirm_schematic_import, and propose_apply_revision with confirm_apply_revision "
    "to put the new revision into the project.\n"
    "- Route a board (asked to route by hand, route by hand): place first; where needed lay and lock critical nets by hand; propose_route_with_retry "
    "and confirm_route for the bulk; finish by hand; "
    "verify_board. load_toolset routing says in `routers` which router can run here.\n"
    "The goal of every routing is an aesthetic board with tracks of one direction bundled. A router result with "
    "0 open nets and 0 DRC errors is the start of the hand work, not its end: load_toolset routing, diagnostics and "
    "verification, redraw area by area, moving parts too, and look at a picture of each. Running router after router, or writing one, "
    "instead is the known mistake.\n"
    "For anything else: list_toolsets, then load_toolset (it takes a list of names).\n"
    "A loaded set's tools are listed with your next step at the earliest; if a search by name after that finds "
    "nothing, say so to the owner. Write no client of your own and keep no saved tool list."
)


# In the answer of load_toolset routing, which an agent reads before its first track (issue 922).
HOW_TO_ROUTE = (
    "Aim for an aesthetic board with tracks of one direction bundled. Asked to route by hand, route by hand. Else the "
    "router does the bulk; nets that must lie in a certain way are laid by hand before it and locked (add_traces "
    "locked, or lock_copper). Then finish by hand: a result with 0 open nets and 0 DRC errors is the "
    "start of that, not the end, and more router runs or a router of your own are the known mistake. Hand routing includes "
    "the placement: per area first see with render_board_placement (load_toolset placement) whether moving, turning or "
    "swapping a part that is not fixed removes a crossing, via or detour; take out its old tracks, then place_footprints. Then "
    "query_board_window, add_traces (board-local: subtract origin_mm; read copper_shorts in its answer), pcb_run_drc (load_toolset verification), "
    "render_board_routing (load_toolset diagnostics), and open the picture before the next area. To redraw: "
    "propose_track_window_clear and propose_via_edits (page mm, not board-local; confirm_track_edit; unlock with "
    "lock_copper locked=false first). Pictures judge how "
    "it looks, the checks whether it is right: only a verify_board PASS says so."
)


def build_server() -> MCPServer:
    mcp = MCPServer("boardproof", instructions=INSTRUCTIONS)
    read_guard.install(mcp)  # first: outermost, around every tool (issue 880)
    tool_list_notice.install(mcp)
    argument_hints.install(mcp)
    unexpected_errors.install(mcp)
    read_from.install(mcp)
    registry = ToolsetRegistry(mcp)
    commit = server_commit.server_commit()  # now: a later checkout is not what this process runs
    gate_state = GateState()

    _register_all_toolsets(registry)

    @mcp.tool()
    def list_toolsets() -> list[dict]:
        """List available KiCad tool groups (schematic, pcb, sourcing, ...) and whether each is currently loaded."""
        return registry.list_toolsets()

    @mcp.tool()
    async def load_toolset(name: str | list[str], ctx: Context) -> dict:
        """Load a tool group's tools into this session, e.g. 'sourcing', 'schematic', 'placement', 'verification';
        a list of names loads several in one call (the answer then holds one entry per name in `toolsets`).
        server_commit: commit and date of the checkout the server started from, or "unknown"; it does not say
        whether that is up to date."""
        names = [name] if isinstance(name, str) else list(dict.fromkeys(name))
        if not names:
            return {"error": "no toolset named: give a name or a list of names"}
        answers = [registry.load_toolset(one) for one in names]
        statuses = [one.get("status") for one in answers]  # before further(), which adds keys of its own
        for one, answer in zip(names, answers, strict=True):
            answer.update(await anyio.to_thread.run_sync(registry.further, one))
        result = answers[0] if isinstance(name, str) else {"toolsets": answers}
        result.update(how_to_look([one for one, answer in zip(names, answers, strict=True) if "error" not in answer]))
        result.update(registry.next_step(list(zip(names, statuses, strict=True))))
        result["server_commit"] = commit
        if "loaded" in statuses:
            # add_tool/remove_tool don't auto-notify clients (MCP SDK v2.x has
            # no server-initiated push outside a handler) -- the caller must
            # explicitly publish the change or clients won't see new tools.
            await tool_list_notice.announce(ctx)
        return result

    @mcp.tool()
    async def unload_toolset(name: str, ctx: Context) -> dict:
        """Unload a tool group's tools to free up the session's tool-schema budget. The tools that are
        there from the start stay (`kept` in the answer)."""
        result = registry.unload_toolset(name)
        if result.get("status") == "unloaded":
            await tool_list_notice.announce(ctx)
        return result

    # The acceptance gate is deliberately not a lazy toolset: an agent that never
    # loads "verification" must still be able to reach it (docs/ARCHITECTURE.md
    # decision 14). It is the only tool allowed to say a board is routed or done.
    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    async def verify_board(
        pcb_path: str,
        parity: Literal["required", "not_applicable"],
        ctx: Context,
        parity_reason: str | None = None,
        baseline: dict | None = None,
        detail: bool = False,
        time_limit_s: int | None = None,
        baseline_path: str | None = None,
        tidiness: bool = True,
    ) -> dict:
        """The acceptance gate. Grades a board with real kicad-cli (a first kicad-cli run that refills a copy and saves it to compare the stored zone fill, then three
        refilled DRC runs, union of errors; a board with a stored fill also gets one DRC run WITHOUT refill, and an
        error or open item only that run shows carries stored_fill_only and makes the verdict FAIL) and returns PASS, FAIL or INCOMPLETE with the per-net unconnected list
        and the violation list. Only a PASS may be reported as routed or done.

        tell_the_owner, near the top, is what the owner has to be told before the board is ordered, one sentence per entry: pass
        on every entry. It changes no verdict, and an empty or short list is no go-ahead for an order. It compares with JLCPCB's
        limits, also measuring the copper stored in the file against the fab's copper to edge figure.

        Size: the answer stays under 40,000 characters of indented JSON. counts holds the number of items of each list (null
        where nothing was read, never "none"). When anything is left out, truncated names each cut list with its count and
        full_lists.path names a JSON file, outside the project, with the COMPLETE answer as detail=true gives it (the newest 20
        are kept): report the complete lists from that file. full_lists.error: the file could not be written; detail=true then
        returns everything uncut. The verdict and incomplete_reasons are never cut; if they alone are over the limit,
        full_lists.over_size_limit says so. detail=true that is over the limit also gives the short answer and the file.

        parity: "required" (a missing or unannotated schematic, or one with stale instance
        paths, is INCOMPLETE) or "not_applicable" (give parity_reason, e.g. an imported board
        with no schematic). "not_applicable" is rejected (INCOMPLETE) with a .kicad_sch of the board's name, and with
        any .kicad_sch in its folder when footprints of the board carry a sheet path or file. Accepted for such a board, parity.not_compared
        says how many footprints carry one and that the board was not compared with that schematic. With "required", a part missing, extra or doubled on the board and a wrong
        connection make the verdict FAIL and are in violations, although KiCad calls them warnings; one of these
        checks set to ignore is INCOMPLETE. parity.renamed_nets: nets with another name than in the schematic but
        the same pads; they stay warnings, but INCOMPLETE if a net class or rule can tell the two names apart, or if one
        more DRC of the same copper under the schematic's names finds more errors. Other parity findings (value,
        footprint name, flags, fields) stay warnings, named in a note. A parity finding the project sets to error is FAIL.
        detail (default false): the answer lists the verdict, incomplete_reasons and notes first, and
        groups the warnings by type and description (warnings_grouped: up to 20 groups, largest first,
        a count and up to 3 examples each). warnings_cut says whether anything was left out of that
        view (true only then; with few warnings it is false and every warning is shown); detail=true
        lists every warning in `warnings`. Errors (violations) and the unconnected list are cut only by the size limit above.
        warnings_since_pin: read it first among the warnings: a real fault can show only as a new silkscreen warning. statement says how
        many warnings are new since pin_rule_baseline (needs baseline_path); they stand apart in warnings_new (or
        warnings_new_grouped when more than 20; with detail=true first in `warnings`, marked new_since_pin), and warnings_grouped holds the known
        ones with their counts. new_because: it only counts as new, with the reason. matched_by_renamed_net: how many of the
        known ones name a net that was renamed since the pin (same items and places; the net has the same pads, its old name is gone, the new one is new); never an error. matched_by_moved_item: how many of the known ones are silk_overlap or silk_over_copper between items of one footprint
        that was moved, turned or flipped (same words and items, each where that puts it); same items that moved otherwise stay new and new_because says so (in warnings_new_grouped each group counts these words). status partly_compared: reasons name what is in doubt;
        not_compared (a baseline pinned before warnings were stored, no baseline_path): nothing is known about new warnings, so
        never report "no new warnings"; compare_drc_results compares two pcb_run_drc results instead. Never a verdict input.
        net of an unconnected entry: the name in the board file (A{slash}B where KiCad prints A/B), or null with net_uncertain when
        the report does not name exactly one net of the board; items keep KiCad's own text.
        net_uncertain with a net: an item shares a uuid with one of another net or of none (or that could not be checked), so
        the net and the position may be the other one's.
        unstable: the error or unconnected sets differed between the three runs (refuses a PASS downstream).
        warnings_unstable: the warning sets differed between the runs (e.g. 3 in one, 2 in another);
        it is reported apart, never changes the verdict and never sets unstable.
        baseline_path: the baseline_path from pin_rule_baseline (preferred), or baseline: a pinned
        rules dict. Pass exactly one; both at once are refused. Without either the verdict is INCOMPLETE,
        because rule weakening (.kicad_dru severity ignore, rule_severities) would go unseen. A missing,
        unreadable, malformed or edited baseline file is INCOMPLETE. baseline_snapshot holds only the
        current rules' digests (dru_sha256 of the .kicad_dru bytes, rules_digest); the pinned keys and text stay in the file.
        A changed .kicad_dru is INCOMPLETE unless only comment lines, blanks or line ends provably changed: then the
        normal verdict comes with the note "rules file text changed, no rule changed" (needs baseline_path). INCOMPLETE too:
        a text variable the .kicad_dru or a pinned project setting uses changed since pinning, the .kicad_dru uses one the
        project does not provably set (title block, date, expression), or a .kicad_dru pin too old to hold its raw text (pin again).
        INCOMPLETE as well: component class assignments, tuning profiles or the design settings version of the .kicad_pro changed
        since pinning, or a baseline too old to hold them where they can matter (the reason names the setting; pin again).
        INCOMPLETE too, also when it was so at the pin: a .kicad_pro value of a wrong JSON type, or one KiCad does not apply as
        written (a net class defined twice, a value out of range, an unusable class name); the reason names the value, also beside a FAIL.
        Not judged: keys KiCad no longer uses, such as allow_microvias, allow_blind_buried_vias and min_via_drill: a PASS does not show that they hold.
        A copper check (open nets, shorts, clearances, holes, widths, mask bridges and the like) below severity error in the
        project or in a .kicad_dru rule is INCOMPLETE and named, also when it was so at the pin; its findings count as errors
        whatever their severity. With custom rules, or a clearance near zero, one more run looks for shorts
        and copper of two nets closer than 0.009 mm: what only that run shows carries short_run_only and makes the verdict FAIL. INCOMPLETE when KiCad
        ignores the whole .kicad_dru (one rule has a defect) or that run could not show that KiCad read it.
        lowered_checks: every check below KiCad's default severity and every rule with a severity below error, also under a
        PASS; name them when you report one. null means they could not be read.
        rule_loosening (with a baseline): every clearance or creepage setting that loosened (loosened) or may have
        (unproven) since pinning, with before and after; status none_found holds only for what it compares, and
        its not_compared list says what it does not (e.g. clearance overrides stored in the board file). Not a verdict input,
        so read it beside a PASS too. In rule_changes, loosened true (note "(loosened)") means proven by the changed values, null (note
        "(direction unknown: it can loosen)") that a removed, added, moved or re-conditioned rule can loosen or tighten: never read null as harmless.
        under_width: every track, arc and via narrower than its net class (or board minimum, where larger; custom .kicad_dru
        rules are not read for that value, and a padstack via counts with its narrowest layer), read from the
        raw board against its .kicad_pro. Listed beside the verdict and never changes PASS (list-only). By default in groups
        by netclass, kind, dimension and required_mm (groups, each with count, narrowest_mm and up to 3 examples), count
        giving all; detail=true lists every item in items. Each item holds net, netclass, kind, layer, dimension, start/end (tracks and arcs) or
        at (vias), delivered_mm, required_mm and required_from. The list does not judge whether a narrow place could have
        been avoided (a neck at a pad is listed like any other). status is "checked" (checked counts copper items
        examined) or "not_checked" with reason and items null when the project, net classes or copper cannot be read
        (never read not_checked as none found).
        boardproof_warnings: warnings of Boardproof's own checks, not KiCad's (those are warnings); they never affect the
        verdict, in neither direction: a board with them and nothing else is PASS. count is the number of places read and
        proven; with status partly_read it leaves out the unproven ones and the kinds not read. kinds
        holds one row per kind with count, places (net, layer, at; the first 5, detail=true all) and tool, the one that
        repairs it: collinear_joint (a joint that splits a straight track) and duplicate_track; not_merged on a place says
        why propose_track_cleanup leaves it. status read, partly_read (a pad may cover a joint, listed in unproven) or
        not_read (with reason): a missing count never means none.
        footprint_zone_against_library (no tool repairs it): a footprint whose keepouts or zones are not where its library
        footprint puts them at its place, angle and side, or are more or fewer (outlines only, not layers or settings).
        Its places give reference, footprint and reason; unproven lists the footprints not checked, for one because the
        library footprint cannot be read. A footprint without a zone on the board whose library cannot be read is in neither.
        More kinds, made by this tool's call only, each with the number and the tool that shows the places:
        via_in_pad and decoupling_distance with the first places, and ground_copper_path, cut_off_zone_area (with_via_room and
        without_via_room: whether there is a point where a via keeps clearance and reaches the net's copper on another layer), default_class_power_net, testpoint_distance and passive_distance as one
        line each without places (most are no fault; detail=true lists them; unproven_count: items that could not be judged)
        (all at their tools' defaults), the five checks KiCad has at ignore by default
        (track_not_centered_on_via, missing_courtyard, footprint_type_mismatch, footprint_filters_mismatch,
        tuning_profile_track_geometries: run with severity warning on a scratch copy, they enter no KiCad list and no pin) and
        tidiness, one line with the counts of report_board_tidiness per check (tidiness=false leaves it out). Further status
        word: in_kicad_lists (the project has that KiCad check on). A check that judged nothing is partly_read with why, never
        an absence. Of these
        further kinds, kinds holds a row only for one with a finding or not fully read; the others are named in
        without_finding and in_kicad_lists. These checks run beside the gate and are stopped when they are not done half the gate's time (at least 10 s, at
        most 60 s) after the verdict; no call waits for tidiness alone, which is ended as soon as the rest is there. Of
        tidiness only mini_diagonals, part_rows, part_pairs, width_changes, via_lines and detours run here. not_run names what
        did not run: cut_off_by_time, failed, switched_off, not_started_here (the other tidiness checks: call
        report_board_tidiness) and
        not_part_of_this_tool (read-only board tools, the schematic check sch_run_erc and find_floating_connections among
        them): none of these was run here, so call them yourself. Every kind that has a row keeps it. In a long answer places
        give way before any other list: places_left_out says how many and places_in where they stand (full_lists.path, without
        a file the tool).
        FAIL takes precedence over INCOMPLETE. incomplete_reasons say why a verdict is
        INCOMPLETE. notes are informational hints (e.g. the units of one part disagree on DNP):
        they are never reasons and never change the verdict, so a note neither doubts a PASS
        nor excuses a FAIL or INCOMPLETE. A PASS carries looks: the verdict does not judge looks.
        changed_outside: KiCad files of the project whose content differs from what Boardproof last wrote there, with the time of
        that write. A normal save in KiCad does that too, so it is information, never a verdict input. no_record: files
        without a readable record; nothing is known about them, so never call them unchanged.
        net_differences: tracks, vias and copper shapes whose net in the file differs from the net
        KiCad gives them (it touches only another net's copper); any entry makes the verdict FAIL.
        nets_assigned_by_kicad: copper the file puts on no net and KiCad puts on one; informational.
        net_propagation_checked: whether that comparison ran; false means the verdict is never PASS.
        scope states what the verdict covers: the board after a refill in a scratch copy, and the
        fill stored in the file. stored_fill.comparison sums up, and each zone in stored_fill.zones
        carries, the comparison of the stored fill with a fresh refill (zone field comparison):
        a zone is matches, stale, none, partial or not_compared (within the tolerance it states,
        with what it did not check). A zone is stale too when KiCad reads its stored fill larger than
        stored (read_wider_mm; an older file form; its differences name the repair), and not_compared when it
        may hold copper the gate does not read (unread; stale if it is also read larger). The summary is matches, stale, partly_compared when no zone is
        stale but some zone has no or a partial stored fill or was not compared, no_copper_zones
        when the board has none, or not_compared when the refill failed or did not run or the fill
        was unreadable. A zone whose
        file holds no fill on an intended layer, or whose stored fill is stale, is a finding in
        stored_fill.findings (each starting "stored fill:") and makes the verdict FAIL. A stored
        fill that could not be compared is an incomplete reason starting "stored fill:": the
        verdict is then never PASS. A board is never PASS (incomplete reason
        project_file_missing) unless a .kicad_pro of its own name beside it is readable and states
        the clearance of its Default net class: KiCad may have graded it against its defaults.
        Never PASS either when a file of the project (the board, a sheet, the project, rules, library files or library
        tables) is written while the gate runs, also with the same content: save, leave the project alone and run it again.
        .kicad_prl, backup folders and lock files are not looked at.
        Duration: up to five full kicad-cli runs, one more with custom rules or a clearance near zero and one more with a renamed
        net (the first of these two, without refill, took 3 to 4 s of 15 to 33 s in all on two boards of up to 5.8 MB; plus
        short netlist and schematic-upgrade calls
        for the parity check, not counted): seconds on a small board, 1.5 to 2.6 minutes per run on
        the 88.7 MB jetson demo (about 9 minutes in all on one machine; a user reported 15 to 30 minutes on their board), plus one read of the
        board for the findings' labels after the last run (25 s on jetson, no notification). Before the first run it sends a progress notification with the plan (number of
        runs, board size), then one per run (run n of m, finished or failed, seconds; after run 1 an
        estimate of the rest); the same lines are in `progress`
        (progress.callback_error: why sending a notification raised, if it did). They never change the verdict.
        time_limit_s: the limit of each kicad-cli run, the refill included: default and minimum 900 s,
        maximum 3600 s; a value outside is clamped and a note says so. progress.time_limit_s echoes it and
        progress.runs gives each run's seconds. A run that hits the limit makes the verdict INCOMPLETE
        (re-run with a higher limit); a larger limit checks nothing less. Measured (issue 373): a 2-layer board of about 2.6 MB with
        parity took up to 834 s in one run (632, 834, 445 and 277 s) and passed three times at
        time_limit_s 2400; pass a limit above the slowest run you expect, up to 3600."""
        import anyio

        from boardproof import output_detail, own_checks, own_warnings, owner_report, progress, read_from
        from boardproof import verify_board as gate

        def grade(further: own_checks.Run) -> tuple[dict, object, dict]:
            snapshot = gate_state.begin_grading(pcb_path)  # before grading, never after
            outside = outside_changes.project_report(pcb_path)
            by_path = {"baseline_path": baseline_path} if baseline_path is not None else {}
            result = gate.verify_board(
                pcb_path, parity=parity, parity_reason=parity_reason, baseline=baseline, progress=progress.sender(ctx),
                time_limit_s=time_limit_s, **by_path,
            )
            result[own_warnings.KEY] = further.finish(result.get(own_warnings.KEY) or {"kinds": []})  # beside the finished verdict
            result[owner_report.KEY] = gate.owner_section(result, pcb_path)  # beside the finished verdict (issue 803)
            if result["verdict"] == "PASS":
                result["looks"] = gate.LOOKS_NOT_JUDGED  # issue 808
            gate_state.record_verdict(pcb_path, result["verdict"], snapshot)
            return result, snapshot, outside

        async def end_on_cancel(further: own_checks.Run) -> None:  # the gate's thread is not stopped, the worker is
            try:
                await anyio.sleep_forever()
            finally:
                further.cancel()

        failed: Exception | None = None
        with own_checks.Run(pcb_path, tidiness) as further:  # beside the gate (issue 781)
            async with anyio.create_task_group() as group:
                group.start_soon(end_on_cancel, further)
                try:
                    result, snapshot, outside = await anyio.to_thread.run_sync(grade, further)
                except Exception as exc:  # noqa: BLE001 - raised below, not wrapped in a group
                    failed = exc
                group.cancel_scope.cancel()
        if failed is not None:
            raise failed
        # issue 702: changed_outside is a notice beside the finished verdict
        beside = {"board_sha": snapshot.sha, "project_sha": snapshot.project_sha, outside_changes.KEY: outside}
        later = read_from.longest({"pcb_path": pcb_path, "baseline_path": baseline_path})  # attached after the size guard
        return gate.tool_answer(result, beside, detail=detail, project=Path(pcb_path).parent,
                                reserve=output_detail.size(later))

    @mcp.tool(
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    def pin_rule_baseline(pcb_path: str) -> dict:
        """Snapshot the rule settings verify_board grades against (rule severities, netclass
        limits, component class assignments, tuning profiles, design settings version, .kicad_dru severity clauses, ignored checks) and the .kicad_dru text into the file
        .boardproof/<board>.rule_baseline.json beside the board (it touches no KiCad file), so verify_board can
        list the rule changes behind a mismatch. It also stores the board's warnings, so verify_board can name those that are new since
        this pin; pinning again makes the present ones the known ones, so read them before. Returns baseline_path, dru_sha256 (of the file's bytes), rules_digest, the
        pinned keys and known_warnings (their count, or why they could not be read; the rules are pinned all the same), never the .kicad_dru text; pass baseline_path to verify_board. An answer over 40,000 characters is cut (truncated, full_lists, as verify_board's)
        and is then refused as baseline: pass baseline_path. Pin again overwrites
        the file. Pin before the work, not after it.
        Duration: one kicad-cli DRC run as verify_board makes it, with zone refill and, with a schematic beside the board, parity
        (a second one without them if that run fails), and short
        netlist and schematic-upgrade calls that check the sheets as verify_board does. Measured: 0.4 to 8 s on boards up to 2.7 MB, 12 s on a 5.8 MB
        board with 8 sheets, 232 s on a 70 MB board with 37 sheets (26 s of it the sheet checks). No progress notification."""
        from boardproof import output_detail
        from boardproof import verify_board as gate

        pinned = gate.pin_baseline_file(pcb_path)
        return output_detail.limited(pinned, project=Path(pcb_path).parent, keep=("baseline_path", "rules_digest", "dru_sha256"),
                                     retry="the file at baseline_path holds every pinned key")

    _gate_every_toolset_tool(mcp, gate_state)
    sheet_scope.install(mcp)  # after the gate wrapper: innermost, so its refusal carries ``gate`` too (issue 844)

    # Input preparation is always available (not a lazy toolset) and, unlike the gate
    # tools above, is registered AFTER the gate-field wrapper is installed so its
    # outputs carry ``gate``. The wrapper treats the non-read-only confirm as a
    # mutation of both ``pcb_path`` (source) and the returned ``pcb_path`` (the
    # prepared board), so verdicts for both are stale.
    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    def propose_input_preparation(pcb_path: str, output_dir: str | None = None) -> dict:
        """Dry run of input preparation: lists every copper-layer text (F.Cu/B.Cu gr_text) that
        would move to silkscreen, and returns a revision_token. Writes nothing.

        Run this step once per board, BEFORE pin_rule_baseline and before any routing; never
        inside a routing attempt. Copper text it cannot handle (inner-layer text, text boxes) is
        listed under `unhandled`, and the input floor is then NOT a clean baseline. With nothing
        to move there is no token (status nothing_to_do). This tool gives no verdict: only
        verify_board does.

        output_dir: new directory for the prepared project copy (default: sibling
        `<project>_prepared`, numbered `_2`, `_3`, ... when taken); it must not be inside the source project or non-empty."""
        from boardproof import input_prep

        return input_prep.propose_input_preparation(pcb_path, output_dir)

    @mcp.tool(
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        }
    )
    def confirm_input_preparation(
        pcb_path: str,
        revision_token: str,
        parity: Literal["required", "not_applicable"],
        parity_reason: str | None = None,
    ) -> dict:
        """Apply a proposal from propose_input_preparation: writes a NEW prepared board revision
        (the source is untouched), re-pins the rule baseline on it and reports the `input_floor`
        (errors present before any routing; never waive them).

        Runs once per board, BEFORE the pin_rule_baseline you use for routing, never inside an
        attempt: use the returned `output_pcb` and `baseline` from here on. Copper text it cannot
        handle is listed under `unhandled`; the floor is then NOT a clean baseline. The
        revision_token is single use. input_floor carries `grading_status` and `certified: false`,
        not a verdict (the prepared board's gate stays NOT_RUN/stale): only verify_board gives a
        verdict. pcb_path in the result is the prepared board (same as output_pcb); the board you
        passed in is `source_pcb`.

        parity: "required" or "not_applicable" (give parity_reason), passed to the gate unchanged.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry."""
        from boardproof import input_prep

        result = input_prep.confirm_input_preparation(
            pcb_path, revision_token, parity=parity, parity_reason=parity_reason
        )
        output = result.get("output_pcb")
        if isinstance(output, str):
            # Lets the gate-field wrapper mark the prepared board as mutated and show its gate.
            result = {**result, "pcb_path": output, "source_pcb": pcb_path}
        return result

    # The pour step (planes first). Same registration rules as input preparation: after
    # the gate-field wrapper, always available. The step's test seams (drc, router, fill,
    # connectivity_check) are deliberately not parameters and never forwarded; a
    # source-scan test in tests/test_pour_step.py guards this file.
    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    )
    def propose_pour_step(
        pcb_path: str, pours: dict[str, str], output_dir: str | None = None
    ) -> dict:
        """Dry run of the pour step: validates the requested power planes and returns a
        revision_token. Writes nothing and runs no router.

        pours: {net name: copper layer}, one net per layer, e.g. {"GND": "B.Cu"}. A net that
        already has a pour on that layer is skipped. Run propose_input_preparation /
        confirm_input_preparation first (copper-layer text is refused by confirm), then
        pin_rule_baseline, then this step once, before routing signals. output_dir: a new
        directory (default sibling `<project>_poured`, numbered `_2`, `_3`, ... when taken); not inside the source project.
        Refuses with project_file_missing, writing nothing, unless a .kicad_pro of the board's own
        name beside it is readable and states the clearance of its Default net class (KiCad may
        otherwise use its default net classes and rules).
        A board that is a symbolic link is refused (linked_board).
        This tool gives no verdict: only verify_board does."""
        from boardproof import pour_step

        return pour_step.propose_pour_step(pcb_path, pours=pours, output_dir=output_dir)

    @mcp.tool(
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        }
    )
    def confirm_pour_step(
        pcb_path: str,
        revision_token: str,
        parity: Literal["required", "not_applicable"],
        baseline: dict,
        parity_reason: str | None = None,
    ) -> dict:
        """Run the plane router on a scratch copy of the board, grade its candidate, and only if
        accepted write a NEW board revision with the zone (plus any vias/tracks the plane script
        added); the source is untouched. The revision_token is single use. Refused when the board or
        another project file changed since the propose read it (.kicad_prl apart: propose again), and
        for a board that is a symbolic link (linked_board).

        baseline: the dict from pin_rule_baseline, REQUIRED (this step never pins silently; an
        empty baseline is refused as incomplete). Input preparation (propose_input_preparation) must have run first: a board
        with copper-layer text is refused.

        What status `poured` proves: the candidate was graded by verify_board's gate, the zone is
        filled (measured in a kicad-cli refilled copy; the file on disk holds the outline only)
        and no pad was found isolated by the checks listed in the result. It does NOT prove the
        board is connected or complete: each pad in `pads` carries `connectivity: proven|unproven`
        (unproven pads, e.g. waiting for a via, and every open signal remain). Only verify_board
        certifies a board.

        Cost per confirm: about 12 gate runs (kicad-cli DRC) plus connectivity runs, capped at 40
        in total; expect minutes, not seconds. Over the cap a pad is never accepted unproven.

        In the result, pcb_path is the new revision (same as output_pcb) and source_pcb is the
        board you passed in; both gates are stale until verify_board runs on the revision.

        When the write added or changed copper, one kicad-cli DRC with zone refill on a scratch copy
        compares the net KiCad gives each added or changed track, arc, via and copper shape (every
        one of them when the write added, changed or removed a zone, as a pour does, or removed
        copper) with the net in the file; a difference, or a check
        that could not run, makes the result status incomplete with net_differences (uuid, written
        net, KiCad's net) and the reason; the revision stays as written and nothing is corrected.

        Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
        it would write; close the file in KiCad, then retry."""
        from boardproof import pour_step

        result = pour_step.confirm_pour_step(
            pcb_path,
            revision_token,
            parity=parity,
            parity_reason=parity_reason,
            baseline=baseline or None,
        )
        output = result.get("output_pcb")
        if isinstance(output, str):
            from boardproof import net_propagation

            result = net_propagation.with_net_check({**result, "pcb_path": output, "source_pcb": pcb_path},
                                                    pcb_path, output)
        return result

    # Layout checkpoint pairs (ticket 21): after the gate-field wrapper, always available.
    # The modules' test seams (drc, footprint_dirs, netlist_exporter, _clock) are never
    # parameters and never forwarded; tests/test_layout_tools.py scans this file for that.
    _register_layout_tools(mcp)

    for name in STARTER_TOOLSETS:
        registry.load_toolset(name)
    registry.add_at_start(STARTER_TOOLS)
    registry.load_at_start(startup_names())

    # Last, so it is the outermost wrapper of call_tool: every tool, sync or async, raising or not.
    # A local, anonymous call log (docs/ARCHITECTURE.md "Usage log"); off with BOARDPROOF_USAGE_LOG=off.
    usage_log.install(mcp, registry.toolset_of)

    return mcp


_LAYOUT_ORDER = (
    "Order for a project: import_from_schematic -> board_outline -> board_rules -> "
    "input_preparation -> silkscreen_minimums -> pin_rule_baseline -> pour step -> routing. "
    "Every confirm writes a NEW board revision beside the source (the source is untouched) and "
    "returns it as output_pcb (also pcb_path; the board you passed in is source_pcb): continue "
    "from that path. Both gates are stale until verify_board runs; only verify_board certifies."
)
_FLAG_RULE = (
    "set only after a human has read the listed items; never set it to get past a refusal on "
    "your own"
)
_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_DESTRUCTIVE = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": False,
}


def _as_revision(result: dict, source: str) -> dict:
    """Name the prepared board as ``pcb_path`` so the gate-field wrapper marks both the
    source and the revision mutated and returns ``gates`` for both."""
    output = result.get("output_pcb")
    if isinstance(output, str):
        return {**result, "pcb_path": output, "source_pcb": source}
    return result


def _register_layout_tools(mcp: MCPServer) -> None:
    from boardproof import orphan_footprints, schematic_import  # the tool text pins a sentence defined next to the code

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Dry run of importing footprints and nets from the project's schematic into the "
            "board (Update PCB from Schematic): lists the footprints and nets that would be "
            "added and where new footprints are staged; writes no design file and returns a "
            "revision_token. " + kicad_cli.PRL_SENTENCE + " "
            "Any footprint that cannot be resolved through the project "
            "fp-lib-table / installed libraries blocks the proposal (status blocked, no token) "
            "and is named. So does a new part whose library footprint holds a dimension, an image or another item whose "
            "form on a board is not proven. Staged footprints are not placed: placement is a separate step. "
            "schematic_path defaults to the board's own .kicad_sch; staging_origin is [x, y] "
            "in page mm (default: right of the Edge.Cuts box). The answer lists at most the first 20 footprints and nets "
            "(footprints_count, net_count, footprints_truncated, nets_truncated) and counts already_present; detail=true "
            "lists every one. unresolved, footprint_mismatches, orphans, renetted and stale_nets_removed are always full. "
            + schematic_import.STAGING_SENTENCE + " "
            + schematic_import.FIELDS_SENTENCE + " "
            + schematic_import.SHEETS_SENTENCE + " "
            + schematic_import.STALE_NETS_SENTENCE + " "
            + schematic_import.RENAME_SENTENCE + " "
            + schematic_import.SPLIT_SENTENCE + " "
            + schematic_import.SWAP_SENTENCE + " "
            + schematic_import.COPPER_SENTENCE + " "
            + schematic_import.ALIGN_SENTENCE + " "
            + schematic_import.DIFFERENCES_SENTENCE + " "
            + _LAYOUT_ORDER
        ),
    )
    def propose_schematic_import(
        pcb_path: str,
        schematic_path: str | None = None,
        output_dir: str | None = None,
        staging_origin: tuple[float, float] | None = None,
        columns: int = 5,
        spacing: float = 10.0,
        detail: bool = False,
        update_fields: bool = False,
        remove_extra_fields: bool = False,
        replace_footprints: bool = False,
        replace_locked: bool = False,
        remove_conflicting_copper: bool = False,
        align: str = "origin",
        accept_broken_by: list[str] | None = None,
        allow_orphaned_net_rules: bool = False,
    ) -> dict:
        from boardproof import schematic_import

        return schematic_import.propose_schematic_import(
            pcb_path,
            schematic_path,
            output_dir,
            staging_origin=staging_origin,
            columns=columns,
            spacing=spacing,
            detail=detail,
            update_fields=update_fields,
            remove_extra_fields=remove_extra_fields,
            replace_footprints=replace_footprints,
            replace_locked=replace_locked,
            remove_conflicting_copper=remove_conflicting_copper,
            align=align,
            accept_broken_by=accept_broken_by,
            allow_orphaned_net_rules=allow_orphaned_net_rules,
        )

    @mcp.tool(
        annotations=_DESTRUCTIVE,
        description=(
            "Apply a propose_schematic_import proposal: writes a NEW board revision with the "
            "schematic's footprints and every pad net, verified by a fresh reload against the "
            "kicad-cli netlist; an unresolved footprint fails the whole confirm and no revision is "
            "written. " + kicad_cli.PRL_SENTENCE + " The revision_token is single use. The answer lists the first 20 footprints_added and nets "
            "(footprints_added_count, net_count, nets_truncated) and counts already_present; footprint_mismatches, orphans, "
            "renetted and stale_nets_removed are always full; the optional detail=true lists everything. "
            + schematic_import.STALE_NETS_SENTENCE + " "
            + schematic_import.RENAME_SENTENCE + " "
            + schematic_import.SPLIT_SENTENCE + " "
            + schematic_import.DRC_SENTENCE + " "
            + schematic_import.COPPER_CONFIRM_SENTENCE + " "
            "time_limit_s limits each kicad-cli DRC run: default and minimum 900 s, maximum 3600 s; "
            "a value outside is clamped and a note says so. "
            + _LAYOUT_ORDER
            + " "
            + write_layer.LOCK_SENTENCE
        ),
    )
    def confirm_schematic_import(
        pcb_path: str, revision_token: str, detail: bool = False, time_limit_s: int | None = None
    ) -> dict:
        from boardproof import schematic_import

        result = schematic_import.confirm_schematic_import(
            pcb_path, revision_token, detail=detail, time_limit_s=time_limit_s
        )
        return _as_revision(result, pcb_path)

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Dry run of removing orphaned footprints (footprints whose reference has no symbol in the "
            "schematic) from the board; writes no design file and returns a revision_token. "
            + kicad_cli.PRL_SENTENCE + " "
            + orphan_footprints.ORPHAN_SENTENCE
            + " orphans_removed lists what the confirm would remove, orphans_kept the rest with the reason. "
            + _LAYOUT_ORDER
        ),
    )
    def propose_orphan_footprint_removal(
        pcb_path: str, schematic_path: str | None = None, output_dir: str | None = None
    ) -> dict:
        from boardproof import orphan_footprints

        return orphan_footprints.propose_orphan_footprint_removal(pcb_path, schematic_path, output_dir)

    @mcp.tool(
        annotations=_DESTRUCTIVE,
        description=(
            "Apply a propose_orphan_footprint_removal proposal: writes a NEW board revision without the "
            "listed orphans, reloaded from disk and compared (the planned footprints are gone, every other "
            "node is unchanged); a mismatch returns ok false and writes no revision. "
            + orphan_footprints.PROJECT_SENTENCE + " "
            "The revision_token is single use. "
            + _LAYOUT_ORDER
            + " "
            + write_layer.LOCK_SENTENCE
        ),
    )
    def confirm_orphan_footprint_removal(pcb_path: str, revision_token: str) -> dict:
        from boardproof import orphan_footprints

        result = orphan_footprints.confirm_orphan_footprint_removal(pcb_path, revision_token)
        return _as_revision(result, pcb_path)

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Dry run of making a confirmed board revision the project's board: hashes the source project "
            "and revision_pcb_path, parses revision_pcb_path (version check), writes nothing, and returns "
            "a revision_token for confirm_apply_revision. Use this instead of copying a revision file "
            "with cp. It takes only a revision that a revision tool of this server process built from "
            "pcb_path, while the project and the revision folder are unchanged since and nothing but the board "
            "file differs; anything else is refused with revision_not_applicable and the reason (after a "
            "server restart the record is gone, so build the revision again; a pour step revision is never taken). "
            "Returns nothing_to_do when the two files are byte-identical. "
            "This tool gives no verdict: only verify_board does."
        ),
    )
    def propose_apply_revision(pcb_path: str, revision_pcb_path: str) -> dict:
        from boardproof import apply_revision

        return apply_revision.propose_apply_revision(pcb_path, revision_pcb_path)

    @mcp.tool(
        annotations=_DESTRUCTIVE,
        description=(
            "Apply a propose_apply_revision proposal: replaces pcb_path (the board file only) with the revision "
            "board through the write layer (drift guard on both the source project and the revision board, KiCad lock "
            "guard, version check, kicad-cli parse check, reload self-check comparing tag counts and the "
            "serialised S-expression, and atomic os.replace recorded in outside_changes). "
            "Refuses with drift_detected (token spent) if either changed since the proposal; "
            "a self-check mismatch returns ok false and leaves the original untouched. "
            "The revision_token is single use. "
            "This tool gives no verdict: only verify_board does. "
            + write_layer.LOCK_SENTENCE
        ),
    )
    def confirm_apply_revision(pcb_path: str, revision_token: str) -> dict:
        from boardproof import apply_revision

        return apply_revision.confirm_apply_revision(pcb_path, revision_token)

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Dry run of setting the board's design rules (minimum clearance, track width, via "
            "diameter, via annular width (KiCad also applies it to PTH pad rings), "
            "through-hole diameter, and named net classes with "
            "their nets) in the project's .kicad_pro; lists every value that would change, "
            "every loosening and every incoherence; writes nothing and returns a "
            "revision_token. Lengths are mm. A key absent from the project counts as KiCad's "
            "built-in default, never as unset. A project with a value KiCad is not shown to apply as written gives "
            "incomplete, a request that would make one an error; both name it and give no token. netclasses: [{name, clearance?, track_width?, "
            "via_diameter?, via_drill?, priority?, nets?: [exact net names]}]. "
            "pair_clearances: [{a, b, clearance}] holds nets of net class a at least clearance mm from nets of net class "
            "b (order of a and b irrelevant; a = b is allowed): each becomes a rule in a managed block at the end of the "
            "board's .kicad_dru (created when missing, hand-written rules are never touched). A rule REPLACES the class "
            "clearance and the board minimum for the pairs it matches, so a value below what the classes demand is a "
            "loosening. Every pair of nets is compared before and after, from all classes, clearance rules and the board minimum: "
            "one proven to get smaller is in loosened (kind net_pair) whatever the cause, one that may get smaller but cannot "
            "be worked out is in not_worked_out with the reason (both need allow_loosen), one held below a clearance this "
            "request asks for is in below_requested with what wins (certain: false where not proven). Only rules on "
            "NetClass, NetName and hasNetclass are evaluated. The pair gap of a differential pair counts; follows_from of an entry names the lowered value it only follows; except_pairs of an entry "
            "names the pairs it does not speak of. "
            "Clearance settings of single pads, footprints and zones are not part of it. "
            "remove_pair_clearances: [{a, b}] drops managed pairs. testpoint_probe_mm (0.5 suggested) writes one rule at the head of the same file: a pad of a test point (reference TP<digit> or a library id naming TestPoint, as check_testpoint_distances finds them) keeps at least this distance to pads of other nets or without a net, pads without copper (NPTH, mask only) included, so DRC and verify_board check it from then on. It replaces no class clearance or board minimum, and it does not hold vias, tracks, zones or pads of the same net away. 0 removes it; that or a smaller value is a loosening. testpoint_probe in the answer names the rule and the test points found. KiCad silently ignores a whole rules file "
            "that has one defect: the confirm runs kicad-cli on the written file and refuses (the source stays untouched) "
            "when it is not loaded. report_clearance_coverage (verification toolset) lists the rule that applies to every "
            "net pair. Freerouting does not read the .kicad_dru itself (measured with Freerouting 2.5.0: the routing "
            "result is byte-identical with and without the rule), but the freerouting backend of propose_route and "
            "propose_route_with_retry adds a copy to the exported DSN: the plain two-class pair rules of the managed block "
            "are passed to Freerouting as class_class rules (applied_pair_rules and pairs_not_applied in the route result; "
            "measured on one 5-net board with Freerouting 2.5.0: the copper the router laid then kept the pair clearance, except "
            "pad-to-pad at fixed input geometry, at the price of more unrouted nets, so unrouted nets may follow); the kicad_routing_tools backend and hand-written "
            "rules never reach a router, so copper can still lie closer than the rule demands, and kicad-cli DRC flags "
            "that copper afterwards; DRC and verify_board are the measure, never the router's own report. Net class track clearances do reach it (measured on one board; pad-to-pad spacing within a part is not covered). "
            "allow_loosen: lowering a rule is refused unless this is true; " + _FLAG_RULE + ". "
            "allow_incoherent: a class value below a board minimum is refused unless this is "
            "true; " + _FLAG_RULE + ". " + _LAYOUT_ORDER
        ),
    )
    def propose_board_rules(
        pcb_path: str,
        min_clearance: float | None = None,
        min_track_width: float | None = None,
        via_diameter: float | None = None,
        min_via_annular_width: float | None = None,
        min_through_hole_diameter: float | None = None,
        netclasses: list[dict] | None = None,
        pair_clearances: list[dict] | None = None,
        remove_pair_clearances: list[dict] | None = None,
        testpoint_probe_mm: float | None = None,
        allow_loosen: bool = False,
        allow_incoherent: bool = False,
        output_dir: str | None = None,
    ) -> dict:
        from boardproof import board_rules

        return board_rules.propose_board_rules(
            pcb_path,
            min_clearance=min_clearance,
            min_track_width=min_track_width,
            via_diameter=via_diameter,
            min_via_annular_width=min_via_annular_width,
            min_through_hole_diameter=min_through_hole_diameter,
            netclasses=netclasses,
            pair_clearances=pair_clearances,
            remove_pair_clearances=remove_pair_clearances,
            testpoint_probe_mm=testpoint_probe_mm,
            allow_loosen=allow_loosen,
            allow_incoherent=allow_incoherent,
            output_dir=output_dir,
        )

    @mcp.tool(
        annotations=_DESTRUCTIVE,
        description=(
            "Apply a propose_board_rules proposal: writes a NEW project revision with the rules (pair clearances and the "
            "test point rule in the .kicad_dru included), verified by a fresh reload, then pins the rule baseline of that revision and grades "
            "it (the `grading` field is not a verdict). Any rule change makes every earlier "
            "baseline pin and verdict void (verify_board gives no PASS against an older pin): use the returned `baseline` or pin again, and re-run verify_board "
            "on output_pcb. The revision_token is single use. parity: \"required\" or "
            "\"not_applicable\" (give parity_reason), passed to the gate unchanged. "
            + _LAYOUT_ORDER
            + " "
            + write_layer.LOCK_SENTENCE
        ),
    )
    def confirm_board_rules(
        pcb_path: str,
        revision_token: str,
        parity: Literal["required", "not_applicable"],
        parity_reason: str | None = None,
    ) -> dict:
        from boardproof import board_rules

        result = board_rules.confirm_board_rules(
            pcb_path, revision_token, parity=parity, parity_reason=parity_reason
        )
        return _as_revision(result, pcb_path)

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Dry run of replacing the board outline (one rectangle, optional rounded corners) "
            "and adding mounting holes with copper keepouts; lists what would be replaced, "
            "which footprints would fall outside the new outline (reported, never moved) and "
            "any hole that touches existing items; writes nothing and returns a revision_token. "
            "outline: {x, y, width, height, corner_radius?} in mm. mounting_holes: "
            "[{reference, x, y, keepout_radius_mm, footprint?}] (default footprint "
            "MountingHole:MountingHole_3.2mm_M3); an unknown key is refused by name, and so is a hole whose footprint "
            "holds a dimension, an image or another item whose form on a board is not proven. origin: \"page\" (file "
            "coordinates, default) or \"aux_axis\" (relative to the board's aux axis origin). "
            "allow_overlap: a hole whose keepout touches footprints, tracks, vias, zones or "
            "another hole is refused unless this is true; " + _FLAG_RULE + ". "
            "detail (default false): outside_outline, overlaps and zone_overlaps list their first 20 "
            "items with the whole count in outside_outline_count, overlaps_count and zone_overlaps_count "
            "(*_truncated is true when items were cut); true lists every item. "
            + _LAYOUT_ORDER
        ),
    )
    def propose_board_outline(
        pcb_path: str,
        outline: dict,
        mounting_holes: list[dict] | None = None,
        origin: Literal["page", "aux_axis"] = "page",
        output_dir: str | None = None,
        allow_overlap: bool = False,
        detail: bool = False,
    ) -> dict:
        from boardproof import board_outline

        return board_outline.propose_board_outline(
            pcb_path,
            outline,
            mounting_holes=mounting_holes,
            origin=origin,
            output_dir=output_dir,
            allow_overlap=allow_overlap,
            detail=detail,
        )

    @mcp.tool(
        annotations=_DESTRUCTIVE,
        description=(
            "Apply a propose_board_outline proposal: writes a NEW board revision with the "
            "outline and mounting holes, verified by a fresh reload and a kicad-cli outline "
            "check; copper pours under a new keepout need refilling before any pour or DRC "
            "figure means anything. The revision_token is single use. detail (default false): "
            "outside_outline, overlaps and zone_overlaps list their first 20 items with the whole count "
            "in *_count (*_truncated is true when cut); true lists every item. " + _LAYOUT_ORDER
            + " "
            + write_layer.LOCK_SENTENCE
        ),
    )
    def confirm_board_outline(pcb_path: str, revision_token: str, detail: bool = False) -> dict:
        from boardproof import board_outline

        result = board_outline.confirm_board_outline(pcb_path, revision_token, detail=detail)
        return _as_revision(result, pcb_path)

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Dry run of adding or removing keepout zones (rule areas that forbid tracks, vias, pads, "
            "footprints or copper pour per copper layer) and slots (closed cut-outs inside the board "
            "outline in Edge.Cuts, for example a milled isolation slot between a mains side and a "
            "low-voltage side) in one batch; lists what would change and every existing item a slot or "
            "keepout would hit, and writes nothing; returns a revision_token. keepouts: [{name, rect: "
            "{x, y, width, height} | polygon: [[x, y], ...], layers: \"all\" or [copper layer names], "
            "rules?: {tracks, vias, pads, copperpour, footprints: \"allowed\" | \"not_allowed\"}}] "
            "(default rules: tracks, vias and copperpour not_allowed). slots: [{x1, y1, x2, y2, "
            "width_mm, ends: \"round\" | \"square\"}], a centre line and a width; round ends are "
            "semicircles centred on both end points, square ends make the rectangle between them. "
            "remove_keepouts: names; remove_slots: slot ids as listed by this tool. Coordinates are "
            "page mm. A slot must lie inside the outline (edge_margin_mm, default 0.5, from it and from "
            "other slots) and keep copper_margin_mm (default 0.5) from every track, via, pad, "
            "courtyard, copper drawing and copper text (a text is taken as a box round it; while "
            "something on copper cannot be read, a slot is incomplete): kicad-cli DRC does not report items that lie wholly inside a slot, so any such "
            "item refuses the whole proposal and is named; a keepout over items its own rules forbid is "
            "refused the same way. A slot that lies over, around or on an item is a conflict at any "
            "margin (0 included), every margin also holds a 0.005 mm sampling tolerance for arcs and "
            "circles, and negative margins are refused. There is no override. Copper pours under a slot or a copperpour "
            "keepout are listed as zone_overlaps and need a refill. For the router, a slot and a keepout are obstacles "
            "(Freerouting honours both per layer; DRC does not see copper inside a slot, so the router's keepout is the only "
            "protection and verify_board would not catch a router that ignored it), and Freerouting routes around a "
            "copperpour-only keepout as a full keepout (measured: the routing result is the same as for a full keepout), so tracks and vias stay out of it too. With nothing asked it lists the "
            "board's keepouts and slots (nothing_to_do). " + _LAYOUT_ORDER
        ),
    )
    def propose_keepouts_and_slots(
        pcb_path: str,
        keepouts: list[dict] | None = None,
        slots: list[dict] | None = None,
        remove_keepouts: list[str] | None = None,
        remove_slots: list[str] | None = None,
        output_dir: str | None = None,
        edge_margin_mm: float = 0.5,
        copper_margin_mm: float = 0.5,
    ) -> dict:
        from boardproof import isolation

        return isolation.propose_keepouts_and_slots(
            pcb_path,
            keepouts=keepouts,
            slots=slots,
            remove_keepouts=remove_keepouts,
            remove_slots=remove_slots,
            output_dir=output_dir,
            edge_margin_mm=edge_margin_mm,
            copper_margin_mm=copper_margin_mm,
        )

    @mcp.tool(
        annotations=_DESTRUCTIVE,
        description=(
            "Apply a propose_keepouts_and_slots proposal: writes a NEW board revision with the keepout "
            "zones and slots, verified by a fresh reload that compares the whole file and by kicad-cli "
            "DRC, which must report no new outline, board-edge or keepout error; the revision is not "
            "produced otherwise. Removing a keepout or a slot is a loosening of the board's protection: "
            "it is applied only because the proposal named it. The revision_token is single use. "
            + kicad_cli.PRL_SENTENCE + " "
            + _LAYOUT_ORDER
            + " "
            + write_layer.LOCK_SENTENCE
        ),
    )
    def confirm_keepouts_and_slots(pcb_path: str, revision_token: str) -> dict:
        from boardproof import isolation

        result = isolation.confirm_keepouts_and_slots(pcb_path, revision_token)
        return _as_revision(result, pcb_path)

    @mcp.tool(
        annotations=_READ_ONLY,
        description=(
            "Dry run of raising every silkscreen text below the fab minimums (height and "
            "stroke) on a NEW revision; lists each text with its before and after size, and "
            "any text it cannot handle under `unhandled`; writes nothing and returns a "
            "revision_token (none when there is nothing to raise). It never moves, hides or "
            "re-layers text: overlaps the larger text may create are for verify_board to "
            "report. min_height_mm default 1.0, min_thickness_mm default 0.15. "
            + _LAYOUT_ORDER
        ),
    )
    def propose_silkscreen_minimums(
        pcb_path: str,
        output_dir: str | None = None,
        min_height_mm: float = 1.0,
        min_thickness_mm: float = 0.15,
    ) -> dict:
        from boardproof import silk_minimums

        return silk_minimums.propose_silkscreen_minimums(
            pcb_path, output_dir, min_height_mm, min_thickness_mm
        )

    @mcp.tool(
        annotations=_DESTRUCTIVE,
        description=(
            "Apply a propose_silkscreen_minimums proposal: writes a NEW board revision with the "
            "raised text, verified by a fresh reload against the plan. The revision_token is "
            "single use. " + _LAYOUT_ORDER
            + " "
            + write_layer.LOCK_SENTENCE
        ),
    )
    def confirm_silkscreen_minimums(pcb_path: str, revision_token: str) -> dict:
        from boardproof import silk_minimums

        result = silk_minimums.confirm_silkscreen_minimums(pcb_path, revision_token)
        return _as_revision(result, pcb_path)


def _gate_every_toolset_tool(mcp: MCPServer, state: GateState) -> None:
    """Make every tool a toolset registers carry the ``gate`` field.

    Toolsets register through ``mcp.add_tool``; the instance's ``add_tool`` is
    wrapped so each tool is registered through ``attach_gate_field`` without
    any toolset knowing about it. The gate tools themselves are registered
    before this runs and so are never wrapped.
    """
    original = mcp.add_tool

    def add_tool(fn, *args, **kwargs):
        annotations = kwargs.get("annotations")
        return original(attach_gate_field(fn, annotations, state), *args, **kwargs)

    mcp.add_tool = add_tool  # type: ignore[method-assign]


def _register_all_toolsets(registry: ToolsetRegistry) -> None:
    from boardproof.toolsets import project as project_toolset

    registry.register("project", "Project scaffolding: create/open KiCad projects", project_toolset.build)

    try:
        from boardproof.toolsets import verification as verification_toolset
    except ImportError:
        pass
    else:
        registry.register(
            "verification",
            "Real kicad-cli DRC/ERC runs (single runs, NOT the acceptance gate: only verify_board gives a verdict) plus fast placement-geometry/collision checks (kicad-tools-backed) -- structured output, no image rendering required; also one writing pair, the checkpointed stitching vias (propose_stitching_vias / confirm_stitching_vias)",
            verification_toolset.build,
        )

    try:
        from boardproof.toolsets import sourcing as sourcing_toolset
    except ImportError:
        pass
    else:
        registry.register(
            "sourcing",
            "Component search across Nexar/Digi-Key/LCSC providers, merged and deduped into one paginated list",
            sourcing_toolset.build,
        )

    try:
        from boardproof.toolsets import diagnostics as diagnostics_toolset
    except ImportError:
        pass
    else:
        registry.register(
            "diagnostics",
            "Non-authoritative visual rendering of a board/schematic for human-style sanity checks -- use 'verification' to list problems and verify_board for the verdict",
            diagnostics_toolset.build,
        )

    try:
        from boardproof.toolsets import library as library_toolset
    except ImportError:
        pass
    else:
        registry.register(
            "library",
            "Register fetched/generated symbols and footprints into a project's local library tables (portable, project-relative paths only), dedup, minimal KLC checks, and gated adoption of parts (symbol, footprint, 3D model) into a project-local library (propose_adopt_parts/confirm_adopt_parts)",
            library_toolset.build,
        )

    try:
        from boardproof.toolsets import schematic as schematic_toolset
    except ImportError:
        pass
    else:
        registry.register(
            "schematic",
            "Symbol placement, wiring, labels, footprint assignment, annotation fixing, and connectivity checking on a schematic",
            schematic_toolset.build,
        )

    try:
        from boardproof.toolsets import placement as placement_toolset
    except ImportError:
        pass
    else:
        registry.register(
            "placement",
            "PCB footprint placement: batch place/move and lock, silkscreen texts, test points, and checkpointed placement proposals",
            placement_toolset.build,
        )

    try:
        from boardproof.toolsets import manufacturing as manufacturing_toolset
    except ImportError:
        pass
    else:
        registry.register(
            "manufacturing",
            "Manufacturing file export (gerbers, drill, BOM, CPL) for a target manufacturer, e.g. JLCPCB's BOM/CPL format with LCSC part numbers -- exporting checks nothing: only verify_board gives a verdict; run_pre_order_check bundles the checks before an order in one call",
            manufacturing_toolset.build,
        )

    try:
        from boardproof.toolsets import routing as routing_toolset
    except ImportError:
        pass
    else:
        registry.register(
            "routing",
            "Tracks and vias: a checkpointed autorouting proposal for the bulk (real local subprocess, review required before applying), then finishing by hand (add_traces, area by area; look with render_board_routing of the diagnostics toolset) -- no routing tool gives a verdict: only verify_board does; load_toolset says which router can run here",
            routing_toolset.build,
            status=lambda: {"how_to_route": HOW_TO_ROUTE, "routers": routing_toolset.router_state()},
        )

    try:
        from boardproof.toolsets import copilot as copilot_toolset
    except ImportError:
        pass
    else:
        registry.register(
            "copilot",
            "Live copilot mode: connect to a running KiCad GUI over its IPC API, read live board/schematic state and the human's current selection, and apply small reviewed changes into their session -- fails closed rather than editing files behind an open editor",
            copilot_toolset.build,
        )


def _reads_utf8() -> bool:
    """Whether a file opened without an encoding is read as UTF-8 in this process."""
    with open(os.devnull) as probe:
        return codecs.lookup(probe.encoding).name == "utf-8"


def main() -> None:
    """Run the supervisor, which starts this module again with ``--worker`` as the server itself."""
    if "--worker" in sys.argv[1:]:
        if not _reads_utf8():  # a supervisor from before issue 627 is still running, or the worker was started by hand
            sys.exit("this process would read KiCad files in the system code page and misread them. Restart the server "
                     "(reconnect it in the client); a worker started by hand needs PYTHONUTF8=1")
        build_server().run()
    else:
        sys.exit(Supervisor().run())


if __name__ == "__main__":
    main()
