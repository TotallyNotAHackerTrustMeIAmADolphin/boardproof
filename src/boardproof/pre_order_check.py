"""run_pre_order_check: the checks before a board is ordered, bundled in one call (issue 518).

It calls the existing checks and has no second version of any of them:

* ``board_gate``: ``verify_board`` with the caller's parity and baseline. Only its PASS counts.
* ``schematic_check``: ``check_project`` (connectivity and KiCad's ERC of the whole sheet tree; issue 782).
* ``vias_in_pads``: ``pad_vias.check_vias_in_pads`` with the manufacturer profile.
* ``bom_fields``: ``bom_lcsc.check_bom`` plus the export's list of parts without any part number.
* ``fab_limits``: ``manufacturing_profiles.fab_measure`` (board size, drills, via holes, mask bridge, via kinds).
* ``silkscreen_minimums``: ``silk_minimums.below_minimums`` with the manufacturer profile's figures.
* ``decoupling_distance``: ``decoupling_check.check_decoupling_placement``.
* ``polarity``: ``polarity_check.item`` (polarised parts the wrong way round or with no visible direction; issue 913).
* ``copper_to_edge``: ``copper_edge.find_copper_outside_edge``, the ``copper_edge_clearance`` findings of the
  gate run, and the edge row of ``compare_to_profile`` (is the board's own rule as strict as the fab's figure).
* ``order_files``: ``export_manufacturing_package`` into ``output_dir``.

* ``part_review``: ``part_review.review`` (a value that stands out, parts marked not to be placed,
  parts without a 3D model; issues 912, 934).

New here are ``revision_marking`` (the title block revision against the silkscreen and the file names) and
``order_files_match`` (the fresh order files against existing ones).

``order`` names only what stands against an order (``owner_report.side``, issue 847): a fault shown in what would be made or
assembled, or a place such a fault could hide that was not looked at. Anything not recognised stands.

Every item has its own state; ``STATES`` orders them from best to worst and the whole answer is the worst item. An
item that raised, got an unknown answer or lacked an input is ``incomplete``. The project is only read: its KiCad
files are hashed before and after the run, and a change that shows there, or in the bytes of the tree the items share,
leaves no item clear: each is ``incomplete``, or ``findings`` where it has some, because the items may then describe
different boards.

Order files are compared by file name, zip members included, line by line. Left out of the comparison: dates, and
the name and GUID of the Gerber project id. The revision in the project id stays in. A pair that differs only in
the KiCad version that wrote it is a warning. Files whose coordinates all lie one offset apart match only as a whole set
(``_origin``, ``order_file_shift``). An existing BOM or placement file with another name is compared only under the name the
caller gives (``order_file_names``), a table of another writer is compared part by part (``order_tables``), and subtracted soldermask is an option of the fresh export, never a tolerance (issue 705).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from typing import Any

from boardproof import (
    bom_lcsc, checkpoint, copper_edge, decoupling_check, gate_state, kicad_cli, muted_checks, order_file_shift, order_report, order_tables, own_warnings, owner_report, pad_vias, part_review, polarity_check, raw_geometry, silk_minimums, title_block, write_layer,
)
from boardproof import verify_board as gate
from boardproof.manufacturing_profiles import fab_measure
from boardproof.manufacturing_profiles.compare import CopperWeight, compare_to_profile, copper_weight
from boardproof.manufacturing_profiles.registry import get_profile
from boardproof import output_detail
from boardproof.output_detail import listing
from boardproof.owner_report import Said

STATES = ("not_applicable", "no_findings", "warnings", "incomplete", "findings")  # best to worst
ITEMS = ("board_gate", "schematic_check", "vias_in_pads", "bom_fields", "silkscreen_minimums", "decoupling_distance", "copper_to_edge", "fab_limits",
         "revision_marking", "order_files", "order_files_match", "part_review", "polarity")
MAY_NOT_APPLY = ("schematic_check", "vias_in_pads", "decoupling_distance", "order_files_match")
RENAMED = ("bom", "placement")  # the keys of order_file_names, as the export's result names the files

NOT_RUN = "not yet: the check did not run"
NOT_CHECKED = (
    Said("the board's other rules against the fab's limits: pcb_check_manufacturability",
         owner="the board's other rules against the fab's limits"),
    Said("against the fab's limits, by no check: the distance of solder mask openings to tracks, narrow places of the mask inside one "
         "opening, slots and pad sizes",
         owner="whether the fab can make the gaps between solder mask openings and tracks, the slots and the smallest pads"),
    Said("silkscreen line widths; revisions drawn as graphics or off the board",
         owner="the line width of silkscreen graphics, and revisions drawn as graphics or placed outside the board outline"),
    Said("copper to a V-cut edge (the milled-edge figure is used)",
         owner="copper to a V-cut edge: the fab's figure for a milled edge is used"),
    Said("part stock, prices, and rotations in the fab's preview",
         owner="stock and prices of the parts, and part rotations against the fab's placement preview"),
    Said("order options: stackup, impedance, finish, panel, fiducials, assembly",
         owner="what is ordered beside the files: stackup, impedance, surface finish, panel, fiducials and assembly options"),
    Said("circuit function (no simulation, no spec_check) and mechanical fit",
         owner="whether the circuit does what it is meant to do (no simulation), and how the parts fit mechanically"),
    Said("findings and settings ERC and DRC do not report: see lowered_checks and excluded_count", owner="the findings and settings that ERC and DRC do not report"),
    Said("the circuit direction of polarised parts is told only where both nets name their order; a diode between signal nets is "
         "not looked at", owner="whether a polarised part lies the right way round in the circuit, except where both of its nets name "
         "their order: a diode between signal nets is not looked at"),
    Said("a polarised part that no pin name, drawn + or footprint or part name shows as one, whether a difference between the two "
         "ends of a silkscreen is a mark, and the rotation a fab needs for a part", owner="whether every polarised part was recognised "
         "as one and its mark can be understood"),
    "file names in subfolders, except the order files compared, and some version letters in file names",
    # the further warnings of verify_board that no item here says (issue 848)
    Said("ground paths, cut-off zones, Default-class power nets, test points, passives: verify_board(detail=true)",
         owner="further warnings on ground paths, cut-off pour areas, power nets in the Default class, test points and passive parts"),
)


def _tag(state: str, reason: str) -> Said:
    """``reason`` with the state it was made with, which says where it goes (``owner_report.side``)."""
    said = reason if isinstance(reason, Said) else Said(reason)
    if said.level:
        return said
    return Said(str(said), owner=said.owner, kind=said.kind, level=state, where=said.where)


def _item(state: str, reasons: list[str], **details: Any) -> dict[str, Any]:
    return {"state": state, "reasons": [_tag(state, r) for r in reasons], **details}


def worst(states: list[str]) -> str:
    """The worst of ``states``; an unknown state counts as incomplete, and so does an empty list."""
    known = [s if s in STATES else "incomplete" for s in states]
    return max(known, key=STATES.index) if known else "incomplete"


def _judged(parts: list[tuple[str, str]], **details: Any) -> dict[str, Any]:
    """An item from its (state, reason) parts: the worst state, every reason, worst first."""
    ordered = sorted(((s, _tag(s, r)) for s, r in parts), key=lambda p: -STATES.index(p[0]))
    return _item(worst([s for s, _ in parts]) if parts else "no_findings", [r for _, r in ordered], **details)


_GAPS = {"nothing_checked": "nothing was checked", "openings_not_read": "the openings could not be read",
         "skipped": "some parts were skipped", "unclassified_shared_nets": "some shared nets could not be classed",
         "unrecognised_voltage_nets": "some voltage nets were not recognised", "incomplete_rows": "some capacitors could not be decided",
         "excluded_footprints_on_supply_nets": "some parts on supply nets were left out"}


def _gaps(gaps: Any) -> str:
    """The keys of a check's ``coverage_gaps`` as words; an unknown key loses only its underscores."""
    return ", ".join(_GAPS.get(g, str(g).replace("_", " ")) for g in gaps or [])


_POINTS_PER_ITEM = 5
_POINT = 300


def _point(reason: str) -> str:
    """A reason as the line on the order says it: plain words and places."""
    places = getattr(reason, "where", None)
    return owner_report.owner_form(reason).rstrip(".") + (f" ({places})" if places else "")


def _listed_once(items: dict[str, dict]) -> dict[str, dict]:
    """``items`` for the standard answer: without the reasons that ``order``, ``small_or_to_judge`` or ``not_known`` hold, so that
    each point is said once. A reason that is no point stays, and so does a standing one where the line had to cut."""
    out = {}
    for name, item in items.items():
        if "reasons" not in item:  # the size guard kept only the states
            out[name] = item
            continue
        placed = [(r, owner_report.side(name, r, item["state"])) for r in item["reasons"]]
        standing = {_point(r) for r, where in placed if where in (owner_report.STANDS, owner_report.ASSEMBLY_SIDE)}
        cut = len(standing) > _POINTS_PER_ITEM or any(len(t) > _POINT for t in standing)
        kept = [r for r, where in placed if getattr(r, "kind", None) != owner_report.HEADER and (
            where is None or (cut and where in (owner_report.STANDS, owner_report.ASSEMBLY_SIDE)))]
        out[name] = {k: v for k, v in {**item, "reasons": kept}.items() if k != "reasons" or v}
    return out


def _order(items: dict[str, dict], verdict: Any) -> tuple[str, list[str], list[str]]:
    """``(order, small_or_to_judge, not_known)``: what stands against ordering the board in one line, each point in plain
    words and never a plain yes (issues 842, 847), and every other point in one of the two lists."""
    points: dict[str, dict[str, list[str]]] = {w: {} for w in (owner_report.STANDS, owner_report.ASSEMBLY_SIDE,
                                                               owner_report.SMALL, owner_report.UNKNOWN_SIDE)}
    for name, item in items.items():
        state, reasons = item["state"], item["reasons"]
        if not reasons and state not in ("no_findings", "not_applicable"):
            reasons = [Said("it gave no reason", level=state)]
        title = "Main board check" if name == "board_gate" else owner_report._ITEMS.get(name, (name, ""))[0]
        for reason in reasons:
            if getattr(reason, "kind", None) == owner_report.HEADER:
                continue
            if where := owner_report.side(name, reason, state):
                if where in (owner_report.STANDS, owner_report.ASSEMBLY_SIDE):
                    text = _point(reason)
                else:  # the lists keep the full text, with the tool names that say what to do
                    places = getattr(reason, "where", None)
                    text = str(reason) + (f" ({places})" if places else "")
                points[where].setdefault(title, []).append(text)
    stands, assembly, small, unknown = points.values()
    if verdict != "PASS":
        gate_stands = stands.pop("Main board check", [])
        missing = f"no verify_board PASS ({verdict or 'none'})"
        if gate_stands:
            stands = {missing: gate_stands, **stands}
        elif owner_report.gate_standing(items.get("board_gate", {"state": "no_findings", "reasons": []}), verdict)[0]:
            stands = {missing: [], **stands}

    def said(found: dict[str, list[str]]) -> list[str]:
        out, same = [], {}
        for title, texts in found.items():  # what several items say alike is said once, under all their titles
            same.setdefault(tuple(dict.fromkeys(texts)), []).append(title)
        for texts, titles in same.items():
            title, texts = ", ".join(titles), list(texts)
            shown = [t if len(t) <= _POINT else f"{t[:_POINT].rsplit(' ', 1)[0]} [cut]" for t in texts[:_POINTS_PER_ITEM]]
            if len(texts) > len(shown):
                shown.append(f"and {len(texts) - len(shown)} more reason(s) of this item")
            out.append(f"{title}: {'; '.join(shown)}" if shown else title)
        return out

    every = {w: [f"{title}: {t}" for title, texts in found.items() for t in dict.fromkeys(texts)]
             for w, found in ((owner_report.SMALL, small), (owner_report.UNKNOWN_SIDE, unknown))}
    less, not_known = every[owner_report.SMALL], every[owner_report.UNKNOWN_SIDE]
    tail = [f"for assembly, change needed: {' | '.join(said(assembly))}"] if assembly else []
    if verdict != "PASS" and not stands:
        tail.append(f"no verify_board PASS ({verdict}), so the board is not routed or done")
    if not_known:
        tail.append(f"not known: {len(not_known)} (not_known)")
    if less:
        tail.append(f"small or to judge: {len(less)} (small_or_to_judge)")
    if stands:
        return "; ".join([f"not yet: {' | '.join(said(stands))}", *tail]), less, not_known
    head = ("no blocker found in what was checked" if not_known
            else "nothing found against ordering the bare board" if assembly
            else "no blocker found" if tail else "nothing found against it")
    return "; ".join([head, *tail]) + " (no yes: see not_checked)", less, not_known


def _guarded(call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 - a check that raised did not run: incomplete, never clear
        owner = str(exc) if isinstance(exc, CopperWeight) else f"the check raised {type(exc).__name__}"
        return _item("incomplete", [Said(f"the check raised {type(exc).__name__}: {exc}", owner=owner, kind=owner_report.RAISED)])


# --------------------------------------------------------------------------- the existing checks


def _parity_part(pcb: Path, root: Path, parity: str, reason: str | None) -> list[tuple[str, str]]:
    """What the gate run did not compare: verify_board knows only the schematic beside the board."""
    beside = pcb.with_suffix(".kicad_sch")
    if root.is_file() and (parity != "required" or not beside.is_file() or not root.samefile(beside)):
        return [("incomplete", Said(f"verify_board did not compare the board with {root.name}: it compares only with a schematic beside "
                               "the board that has the board's name, and with parity required", owner=f"The main board check did not compare the board with {root.name}: it compares only with a schematic "
                               "beside the board that has the board's name"))]
    if parity != "required":
        return [("warnings", Said(f"the board was not compared with a schematic (parity {parity}: {reason})", owner=f"the board was not compared with a schematic ({reason})", kind=owner_report.NOT_KNOWN))]
    return []


def _with(item: dict[str, Any], parts: list[tuple[str, str]]) -> dict[str, Any]:
    """``item`` with further (state, reason) parts."""
    return {**item, "state": worst([item["state"], *(s for s, _ in parts)]), "reasons": [*item["reasons"], *(_tag(s, r) for s, r in parts)]}


def _fail_places(result: dict[str, Any]) -> str:
    """Where a FAIL lies, for the line on the order: nets of the open connections, kinds and places of the errors."""
    out = []
    if found := result.get("unconnected"):
        nets = dict.fromkeys(str(u.get("net") or "a net that could not be named") for u in found)
        out.append(f"missing connections on {owner_report._listed(nets, 3)}")
    if found := result.get("violations"):
        out.append("errors: " + owner_report._listed((f"{v.get('type')} at {owner_report._finding_place(v)}" for v in found), 3))
    if found := result.get("net_differences"):
        out.append("nets the file states wrongly: " + owner_report._listed((f"{d.get('kind', 'item')} {d.get('uuid', '?')}" for d in found), 3))
    if found := (result.get("stored_fill") or {}).get("findings"):
        out.append("stored copper pour: " + owner_report._listed(map(str, found), 2))
    return "; ".join(out)


def _zone_parts(result: dict[str, Any]) -> list[tuple[str, str]]:
    """What ``verify_board``'s own warnings say of the footprints' zones (issue 939): a warning, never a blocker."""
    section = result.get(own_warnings.KEY)
    if section is None:  # the owner's report already says that the own checks did not run
        return []
    row = next((r for r in section.get("kinds") or [] if r.get("kind") == own_warnings.MISPLACED_ZONE), None)
    if row is None or row.get("status") == "not_read":
        why = "it did not run" if row is None else row.get("reason")
        return [("warnings", Said(f"whether the footprints' keepouts and zones lie where their library footprints put them was not "
                                  f"checked ({why})", owner="whether the parts' keepouts and zones lie where they belong was not checked",
                                  kind=owner_report.NOT_KNOWN))]
    parts = []
    if places := row.get("places"):
        named = owner_report._listed((p["where"] for p in places), 3)
        parts.append(("warnings", Said(f"{len(places)} part(s) with a keepout or zone that differs from the library footprint: {named}",
                                       owner=f"{len(places)} part(s) have a keepout or zone that is not where the library puts it: {named}",
                                       kind=owner_report.OPEN)))
    if unproven := row.get("unproven"):
        named = owner_report._listed((p["reference"] for p in unproven), 5)
        parts.append(("warnings", Said(f"keepouts and zones not checked for {len(unproven)} part(s): {named} ({unproven[0]['reason']})",
                                       owner=f"the keepouts and zones of {named} were not checked", kind=owner_report.NOT_KNOWN)))
    return parts


def _board_gate(result: dict[str, Any], detail: bool) -> dict[str, Any]:
    verdict = result.get("verdict")
    shown = {"verdict": verdict, "verify_board": gate.shape_for_display(result, detail=detail)}
    if verdict == "PASS":
        parts = []
        if result.get("warnings"):
            parts.append(("warnings", Said(f"verify_board verdict PASS with {len(result['warnings'])} DRC warning(s)", owner=f"the main board check passed with {len(result['warnings'])} warning(s)", kind=owner_report.MINOR)))
        if result.get("lowered_checks"):
            parts.append(("warnings", Said(f"{len(result['lowered_checks'])} check(s) below KiCad's default severity (lowered_checks)", owner=f"{len(result['lowered_checks'])} check(s) below KiCad's default severity", kind=owner_report.MINOR)))
        loosening = (result.get("rule_loosening") or {}).get("status")
        if loosening != "none_found":
            parts.append(("warnings", Said(f"rule loosening since the baseline: {loosening} (rule_loosening)", owner=f"whether the rules were loosened: {loosening}", kind=owner_report.MINOR if loosening == "loosened" else owner_report.NOT_KNOWN)))
        return _judged(parts + _zone_parts(result), **shown)
    if verdict == "FAIL":
        counts = {"unconnected item(s)": len(result.get("unconnected") or []), "violation(s)": len(result.get("violations") or []),
                  "net difference(s)": len(result.get("net_differences") or []),
                  "stored fill finding(s)": len((result.get("stored_fill") or {}).get("findings") or [])}
        named = ", ".join(f"{n} {what}" for what, n in counts.items() if n)
        return _item("findings", [Said(f"verify_board verdict FAIL: {named or 'see its lists'}", owner=f"the main board check failed: {named or 'see the answer'}", where=_fail_places(result)),
                                  *(_tag("incomplete", r) for r in result.get("incomplete_reasons", [])),
                                  *(_tag(s, r) for s, r in _zone_parts(result))], **shown)
    if verdict == "INCOMPLETE":
        causes = result.get("incomplete_reasons") or []
        header = Said("verify_board verdict INCOMPLETE", owner="the main board check could not finish", kind=owner_report.HEADER if causes else None)
        return _item("incomplete", [header, *causes, *(_tag(s, r) for s, r in _zone_parts(result))], **shown)
    return _item("incomplete", [Said(f"verify_board gave no known verdict ({verdict!r})", owner=f"the main board check gave no known result ({verdict!r})")], **shown)


_SHORT = "_short_items"  # the items as detail=False formats them, for tool_answer; never a part of the answer
# What the checks of this run returned, when its items are formatted twice (issue 792): each check runs once.
_RAN: ContextVar[dict | None] = ContextVar("boardproof_pre_order_ran", default=None)


def _once(name: str, check: Callable[[], Any]) -> Any:
    """``check()``, run once while ``_RAN`` holds a record; a check that raised raises the same again."""
    ran = _RAN.get()
    if ran is None:
        return check()
    if name not in ran:
        try:
            ran[name] = (True, check())
        except Exception as exc:  # noqa: BLE001 - raised again below, for _guarded
            ran[name] = (False, exc)
    ok, value = ran[name]
    if ok:
        return value
    raise value


def _check_project(root: Path, shared: tuple[Path, Any] | None = None) -> dict[str, Any]:
    """``check_project`` of the tree at ``root``, with the schematic toolset's connectivity engine. ``shared``: the board
    and its tree already read."""
    from boardproof import project_check
    from boardproof.toolsets import schematic

    return project_check.check_project(str(root), str(root), None, schematic._connectivity_of, board=shared)


def _schematic_check(root: Path, declared: str | None, detail: bool, shared: tuple[Path, Any] | None = None) -> dict[str, Any]:
    if not root.is_file():
        if declared:
            return _item("not_applicable", [f"declared by the caller: {declared}"])
        return _item("incomplete", [Said(f"no schematic at {root}: name it in schematic_path, or declare schematic_check in not_applicable", owner=f"no schematic {root.name} was found beside the board")])
    result = _once("check_project", lambda: _check_project(root, shared))
    if "totals" not in result:
        return _item("incomplete", [Said(f"check_project did not run: {result.get('reason') or result.get('status')}", owner=f"the schematic check did not run: {result.get('reason') or result.get('status')}")])
    parts: list[tuple[str, str]] = []
    if declared:
        parts.append(("warnings", Said(f"declared not applicable ({declared}), but there is a schematic, so it was checked", kind=owner_report.MINOR)))
    if result.get("status") != "ok":
        parts.append(("incomplete", Said(f"check_project is incomplete: {result.get('reason')}", owner=f"the schematic check is incomplete: {result.get('reason')}")))
    violations = [v for s in result["sheets"] for v in (s.get("erc") or {}).get("violations", [])]
    violations += [v for u in result["erc_unmapped"] for v in u["violations"]]
    errors = [v for v in violations if v.get("severity") == "error" and v.get("excluded") is not True]
    if errors:
        places = owner_report._listed((f"{v.get('description') or v.get('type')}: {owner_report._finding_place(v)}" for v in errors), 3)
        parts.append(("findings", Said(f"{len(errors)} ERC error(s): {', '.join(sorted({str(v.get('type')) for v in errors}))}", where=places)))
    if excluded := result["totals"].get("excluded_count"):
        parts.append(("warnings", Said(f"{excluded} ERC finding(s) are excluded in the project", kind=owner_report.MINOR)))
    lowered = result.get("lowered_checks") or []
    # ignoring pin_to_pin also drops the errors of the pin conflict map (KiCad's ERC skips the whole test)
    errors_gone = [e["kicad_default"] not in ("warning", "ignore")
                   or (e["check"] == "pin_to_pin" and e["severity"] == "ignore" and e["set_by"] == "project") for e in lowered]
    if gone := sorted({e["check"] for e, lost in zip(lowered, errors_gone, strict=True) if lost}):
        parts.append(("incomplete", f"ERC check(s) that report errors are switched off or lowered: {', '.join(gone)}"))
    if weak := sorted({e["check"] for e, lost in zip(lowered, errors_gone, strict=True) if not lost}):
        parts.append(("warnings", Said(f"ERC check(s) below KiCad's default: {', '.join(weak)}", kind=owner_report.MINOR)))
    if not result.get("no_findings") and not parts:
        parts.append(("warnings", Said("check_project has other findings, none of them an ERC error: see its totals (ERC warnings, connectivity, sheets, model paths)", owner="the schematic check has other findings (warnings, connections, sheets or 3D model paths), none of them an ERC error", kind=owner_report.MINOR)))
    return _judged(parts, totals=result["totals"], lowered_checks=lowered, off_by_default=result.get("off_by_default", []),
                   **listing("erc_errors", errors, detail))


def _vias_in_pads(pcb: Path, manufacturer: str, choice: Callable[[], tuple], detail: bool, board: Any = None,
                  declared: str | None = None) -> dict[str, Any]:
    layers, copper, config = choice()
    every = detail or _RAN.get() is not None  # formatted twice: run with every item, cut here as the check cuts them
    result = _once("vias_in_pads", lambda: pad_vias.check_vias_in_pads(
        pcb, manufacturer=manufacturer, layer_count=layers, copper_weight_oz=copper, config_id=config, detail=every, board_root=board))
    status, summary = result.get("status"), result.get("summary") or {}
    findings = result.get("findings", [])
    shown = {"summary": summary, "findings": findings if detail else findings[:output_detail.FINDINGS_LIMIT]}
    states = {"none_found": "no_findings", "findings_accepted": "warnings", "findings": "findings"}
    if status == "incomplete" and summary.get("no_smd_pad") is True and summary.get("coverage_gaps") == ["nothing_checked"] and not findings:
        return _item("not_applicable", ["the board has no SMD pad to judge"], **shown)
    if declared and status == "incomplete" and summary.get("coverage_gaps") == ["nothing_checked"] and not findings:
        names = summary.get("pads_not_judged") or []
        pads = ", ".join(names[:20]) + (f" and {len(names) - 20} more" if len(names) > 20 else "") or "none that could be named"
        return _item("warnings", [Said(f"declared not applicable by the caller ({declared}), a declaration and not a measurement; "
                                  f"no pad was judged for holes, among them: {pads}", kind=owner_report.NOT_KNOWN)], **shown)
    if status not in states:
        why = result.get("reason") or ", ".join(summary.get("coverage_gaps") or []) or f"status {status!r}"
        said = result.get("reason") or _gaps(summary.get("coverage_gaps")) or "no result"
        return _item("incomplete", [Said(f"holes in solder pads could not be judged: {why}", owner=f"holes in solder pads could not be judged: {said}")], **shown)
    parts = []
    if status == "findings":
        pads = owner_report._listed(dict.fromkeys(f"{f.get('pad')} ({f.get('side')})" for f in findings if not f.get("accepted")), 5)
        parts.append(("findings", Said(f"{summary.get('findings')} finding(s) on holes in solder pads (check_vias_in_pads)", owner=f"{summary.get('findings')} finding(s) on holes in solder pads", where=f"at pads {pads}" if pads else None)))
    elif status == "findings_accepted":
        parts.append(("warnings", Said(f"{summary.get('accepted')} finding(s) on holes in solder pads that were accepted before", kind=owner_report.MINOR)))
    if summary.get("coverage_complete") is not True:
        parts.append(("incomplete", Said(f"not every hole was judged: {', '.join(summary.get('coverage_gaps') or [])}", owner=f"not every hole was judged: {_gaps(summary.get('coverage_gaps'))}")))
    return _judged(parts, **shown)


def _bom_fields(pcb: Path, root: Path, export: dict[str, Any], detail: bool, board: Any = None) -> dict[str, Any]:
    result = _once("bom", lambda: bom_lcsc.check_bom(str(root), root_sch=str(root), pcb_path=str(pcb), board_root=board))
    if "lines" not in result:
        return _item("incomplete", [f"the BOM check did not run: {result.get('reason')}"])
    parts: list[tuple[str, str]] = []
    if result.get("ok") is not True:
        parts.append(("incomplete", str(result.get("reason"))))
    if result["sheet_problems"]:
        parts.append(("incomplete", "the sheet tree is incomplete: " + "; ".join(result["sheet_problems"])))
    if not result["line_count"]:
        parts.append(("incomplete", "no placed part was checked"))
    if result["error_count"]:
        parts.append(("findings", f"{result['error_count']} error(s) on {', '.join(result['error_references'])}"))
    for found in result["value_findings"]:  # both named in full: the list of lines may be cut
        parts.append(("findings" if found["code"] == "lcsc_on_different_values" else "incomplete", found["message"]))
    if result["warning_count"]:
        parts.append(("warnings", Said(f"{result['warning_count']} warning(s), for example an empty LCSC field", kind=owner_report.MINOR)))
    if result["skipped_counts"].get("no_lib_id"):
        parts.append(("warnings", Said(f"{result['skipped_counts']['no_lib_id']} symbol(s) without a library id were not checked", kind=owner_report.OPEN)))
    unknown = result["fit_summary"]["unknown"]
    if unknown:
        parts.append(("warnings", Said(f"package against footprint is unknown for {unknown} line(s): no data, not a match", kind=owner_report.NOT_KNOWN)))
    without = export.get("parts_without_part_number") if export.get("bom") else None
    if without is None:
        parts.append(("incomplete", "empty MPN fields were not checked: the export wrote no BOM"))
    elif without:
        parts.append(("warnings", Said(f"neither an LCSC number nor an MPN: {', '.join(without)}", kind=owner_report.ASSEMBLY)))
    no_mpn = [ln["reference"] for ln in result["lines"] if ln["lcsc"] and ln.get("name_check", {}).get("status") == "no_name_field"]
    if no_mpn:
        parts.append(("warnings", Said(f"an LCSC number but no MPN field: {', '.join(no_mpn)}", kind=owner_report.MINOR)))
    lines = [{"reference": ln["reference"], "lcsc": ln["lcsc"], "placed_footprint": ln["placed_footprint"], "findings": found}
             for ln in result["lines"] if (found := [f for f in ln["findings"] if f["severity"] in ("error", "warning")])]
    lines.sort(key=lambda ln: all(f["severity"] != "error" for f in ln["findings"]))
    return _judged(parts, line_count=result["line_count"], fit_summary=result["fit_summary"],
                   parts_without_part_number=without, parts_with_lcsc_without_mpn=no_mpn, **listing("lines", lines, detail))


def _fab_choice(root: Any, layer_count: int | None, copper_weight_oz: float | None, config_id: str | None,
                manufacturer: str = "jlcpcb") -> tuple:
    """(layer_count, copper_weight_oz, config_id) for the profile: the board's own layer count and copper weight unless
    ``config_id`` names the rules."""
    layers = raw_geometry.board_copper_layers(root)
    if not layers:
        raise ValueError("the board's copper layers could not be read")
    if layer_count is not None and layer_count != len(layers):
        raise ValueError(f"layer_count is {layer_count}, but the board has {len(layers)} copper layers")
    if config_id is None:
        layer_count = len(layers)
    weight, _ = copper_weight(root, manufacturer, layer_count, copper_weight_oz, config_id)
    return layer_count, weight, config_id


def _copper_said(root: Callable[[], Any], manufacturer: str, layer_count: int | None, copper_weight_oz: float | None,
                 config_id: str | None) -> str:
    """The answer's ``copper_weight``: which weight the fab's figures are taken for, and where it is from."""
    try:
        board = root()
        layers = len(raw_geometry.board_copper_layers(board) or ()) if config_id is None else layer_count
        return copper_weight(board, manufacturer, layers, copper_weight_oz, config_id)[1]
    except Exception as exc:  # noqa: BLE001 - said; the items that need it are incomplete
        return f"not known: {exc}"


def _silkscreen(pcb: Path, manufacturer: str, choice: Callable[[], tuple], detail: bool, board: Any = None) -> dict[str, Any]:
    floor = get_profile(manufacturer).canonical_floor(*choice())
    height, stroke = floor.get("text_height_mm"), floor.get("text_thickness_mm")
    if height is None or stroke is None:
        return _item("incomplete", [f"{manufacturer} publishes no silkscreen text height or stroke in this profile"])
    result = _once("silkscreen", lambda: silk_minimums.below_minimums(pcb, height, stroke, root=board))
    minimums = {"height_mm": height, "thickness_mm": stroke, "source": manufacturer}
    if result["status"] != "complete":
        return _item("incomplete", [str(result.get("reason"))], minimums=minimums)
    small = [c for c in result["changes"] if not c["hidden"]]
    unread = [u for u in result["unhandled"] if not u.get("hidden")]
    parts = []
    if small:
        parts.append(("findings", f"{len(small)} silkscreen text(s) below {height} mm height or {stroke} mm stroke"))
    if unread:
        parts.append(("incomplete", f"{len(unread)} silkscreen text(s) could not be measured"))
    rows = [{k: c[k] for k in ("text", "owner", "field", "layer", "at", "before")} for c in small]
    return _judged(parts, minimums=minimums, hidden_texts_not_counted=len(result["changes"]) - len(small),
                   **listing("texts", rows, detail),
                   **listing("not_measured", [{k: u.get(k) for k in ("text", "owner", "field", "layer", "reason")} for u in unread], detail))


MEASURED_WHY = ("each capacitor is measured to the nearest pad that a U<digits> part has on the capacitor's supply net, on its own board side if there "
                "is one there. The board file does not say which part a capacitor serves, and a transistor or connector on the net is never measured to: "
                "name a capacitor that belongs to such a part in not_decoupling")


CALLERS_WORD = "the caller's statement: nothing here checked that the capacitor belongs there"


def _capacitor_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    listed = result["capacitors"]
    return listed["items"] if "items" in listed else listed["worst"]


def _measured(row: dict[str, Any]) -> dict[str, Any]:
    near = row["nearest"]
    return {"net": row["net"], "capacitor": row["capacitor"], "capacitor_pad": row["supply_pad"], "ic": near["ic"], "ic_pin": near["pin"],
            "gap_mm": near["gap_mm"], "status": row["status"], "supply_pins_on_net": row["pairs_total"]}


def _bulk_said(result: dict[str, Any], named: dict[str, str]) -> list[tuple[str, str]]:
    """The bulk capacitors of another part, which the check did not judge: counted, each with why (issue 914)."""
    bulk = [s for s in result["skipped"] if isinstance(s, dict) and s.get("reason") == decoupling_check.BULK and s["reference"] not in named]
    if not bulk:
        return []
    return [("warnings", Said(
        f"{len(bulk)} capacitor supply pad(s) taken as bulk capacitors of another part and not held to the IC bound: "
        + ", ".join(f"{s['reference']} ({s['value']}, {s['gap_mm']:g} mm from {s['ic']}, {s['nearer_gap_mm']:g} mm from {s['nearer']})"
                    for s in bulk), kind=owner_report.MINOR))]


def _pins_without_capacitor(rows: list[dict[str, Any]], named: dict[str, str]) -> list[dict[str, str]]:
    """The IC supply pins on the nets of the ``named`` capacitors that no other capacitor is near to."""
    nets = {r["net"] for r in rows if r["capacitor"] in named}
    pins = {(p["net"], p["ic"], p["pin"]) for r in rows if r["net"] in nets for p in r["pairs"]}
    served = {(p["net"], p["ic"], p["pin"]) for r in rows if r["capacitor"] not in named for p in r["pairs"]
              if p["same_side"] and not p["over_threshold"] and not p.get("outline_not_exact")}
    return [{"net": net, "ic": ic, "ic_pin": pin} for net, ic, pin in sorted(pins - served)]


def _decoupling(pcb: Path, power_nets: list[str] | None, declared: str | None, not_decoupling: dict[str, str] | None = None,
                detail: bool = False, board: Any = None) -> dict[str, Any]:
    named = not_decoupling or {}
    if _RAN.get() is not None:  # formatted twice: one run gives both reports
        def both() -> tuple[dict, dict]:
            every: dict = {}
            short = decoupling_check.check_decoupling_placement(pcb, power_nets=power_nets, board_root=board, every=every)
            return short, every or short

        short, every = _once("decoupling", both)
        result = every if detail else short
    else:
        asked = {"detail": True, "limit": decoupling_check.MAX_LIMIT} if detail else {}
        every = None
        result = decoupling_check.check_decoupling_placement(pcb, power_nets=power_nets, board_root=board, **asked)
    if result.get("status") not in ("ok", "nothing_checked"):
        return _item("incomplete", [str(result.get("reason"))])
    summary = result["summary"]
    shown = {"threshold_mm": result["threshold_mm"], "summary": summary, "skipped": result["skipped"],
             "not_judged_on_supply_nets": result["classification"]["excluded_by_reference_rule_on_supply_nets"],
             "unclassified_shared_nets": result["classification"]["unclassified_shared_nets"],
             "unrecognised_voltage_nets": result["classification"]["unrecognised_voltage_nets"], "capacitors": result["capacitors"]}
    not_there = sorted(set(named) - set(result["classification"]["capacitors"]))
    if not_there:
        return _item("incomplete", [f"not_decoupling names {', '.join(not_there)}: no capacitor (C<digits>, one footprint of that reference) of this board"], **shown)
    if named:  # their measured rows are added below, when anything was measured
        shown["left_out_by_caller"] = [{"capacitor": ref, "belongs_to": named[ref], "basis": CALLERS_WORD, "measured": []} for ref in sorted(named)]
    if result["status"] == "nothing_checked":
        if said := _bulk_said(result, named):
            gaps = _gaps(summary["coverage_gaps"])
            if unrecognised := shown["unrecognised_voltage_nets"]:
                gaps += f" ({', '.join(unrecognised)})"
            return _judged([*said, ("warnings", Said(f"not every part on a supply net was judged: {gaps}", kind=owner_report.NOT_KNOWN))], **shown)
        if declared and not result["skipped"] and not shown["unrecognised_voltage_nets"]:
            doubts = []  # what a declaration cannot settle by measuring: it then stays a warning (issue 842)
            if unclassed := shown["unclassified_shared_nets"]:
                doubts.append("these shared nets could not be classed and no distance was measured: "
                              + ", ".join(str(n["net"]) for n in unclassed))
            if shown["not_judged_on_supply_nets"]:
                doubts.append("parts on supply nets that are neither U<digits> nor C<digits> were not judged: "
                              + ", ".join(shown["not_judged_on_supply_nets"]))
            if doubts:
                return _item("warnings", [Said(f"declared not applicable by the caller ({declared}), a declaration and not a measurement; "
                                          + "; ".join(doubts), kind=owner_report.NOT_KNOWN)], **shown)
            return _item("not_applicable", [f"declared by the caller: {declared}"], **shown)
        if unrecognised := shown["unrecognised_voltage_nets"]:
            found_none = ("no capacitor on a supply net shared with an IC was found, and these voltage nets are not recognised "
                          f"as a supply: {', '.join(unrecognised)}.")
            return _item("incomplete", [Said(f"{found_none} Name the rails among them in power_nets; a not_applicable declaration "
                                             "does not cover them", owner=f"{found_none} The supply nets among them have to be named")],
                         **shown)
        return _item("incomplete", [Said("no capacitor on a supply net shared with an IC was found: name the nets in power_nets, or "
                                         "declare decoupling_distance in not_applicable when the board has none",
                                         owner="no capacitor on a supply net shared with an IC was found, so none was judged; the "
                                         "supply nets have to be named, or it has to be said that the board has none")], **shown)
    parts = []
    undecided, flagged, checked = summary["counts_by_status"]["incomplete"], summary["flagged"], summary["checked"]
    if named or result["capacitors"].get("truncated"):
        result = every or decoupling_check.check_decoupling_placement(
            pcb, power_nets=power_nets, detail=True, limit=decoupling_check.MAX_LIMIT, board_root=board)
        if result.get("status") != "ok" or len(_capacitor_rows(result)) != checked:
            return _item("incomplete", ["not every measured capacitor could be listed"], **shown)
    rows = _capacitor_rows(result)
    if detail and len(rows) != checked:
        return _item("incomplete", ["not every measured capacitor could be listed"], **shown)
    if named:
        kept = [r for r in rows if r["capacitor"] not in named]
        undecided = sum(r["status"] == "incomplete" for r in kept)
        flagged, checked = sum(r["status"] != "ok" for r in kept), len(kept)
        bare = _pins_without_capacitor(rows, named)
        shown["left_out_by_caller"] = [{"capacitor": ref, "belongs_to": named[ref], "basis": CALLERS_WORD, "measured": [_measured(r) for r in rows if r["capacitor"] == ref]}
                                       for ref in sorted(named)]
        shown["supply_pins_without_near_capacitor"] = bare
        if bare:
            parts.append(("warnings", Said(f"without the capacitors left out by the caller, {len(bare)} IC supply pin(s) have no capacitor near them on their side: "
                                      + ", ".join(f"{b['ic']}.{b['ic_pin']} ({b['net']})" for b in bare), kind=owner_report.MINOR)))
        said = f"{len(named)} capacitor(s) left out on the caller's word, not judged: {', '.join(sorted(named))}"
        parts.append(("no_findings", said))
    far = {r["net"] for r in rows if r["status"] != "ok" and r["capacitor"] not in named}
    on_net = [_measured(r) for r in sorted(rows, key=lambda r: r["net"]) if r["net"] in far]
    crowded = [m for m in on_net if len({o["capacitor"] for o in on_net if o["net"] == m["net"]}) > 1]
    if crowded:
        shown |= {"measured_why": MEASURED_WHY, **listing("measured_against", crowded, detail)}
    if undecided:
        parts.append(("incomplete", f"{undecided} of {checked} capacitor supply pad(s) could not be decided: the copper or outline of a pad is not known"))
    if flagged > undecided:
        parts.append(("warnings", Said(f"{flagged - undecided} of {checked} capacitor supply pad(s) too far from an IC supply pin or on the other side", kind=owner_report.MINOR)))
    parts += _bulk_said(result, named)
    if not summary["coverage_complete"]:
        parts.append(("warnings", Said(f"not every part on a supply net was judged: {', '.join(summary['coverage_gaps'])}", owner=f"not every part on a supply net was judged: {_gaps(summary['coverage_gaps'])}", kind=owner_report.NOT_KNOWN)))
    return _judged(parts, **shown)


def _copper_places(rows: list[dict]) -> str:
    def place(f: dict) -> str:
        what = f"pad of {f['footprint']}" if f.get("footprint") else f"{f.get('kind', 'copper')} of net {f.get('net') or '(none)'}"
        at = f.get("position_mm")
        return what + (f" on {f['layer']}" if f.get("layer") else "") + (f" at ({at[0]:g}, {at[1]:g})" if at else "")

    return owner_report._listed(dict.fromkeys(map(place, rows)), 3)


def _copper_to_edge(pcb: Path, manufacturer: str, choice: Callable[[], tuple], graded: dict[str, Any], detail: bool,
                    board: Any = None) -> dict[str, Any]:
    parts: list[tuple[str, str]] = []
    outside = _once("copper_edge", lambda: copper_edge.find_copper_outside_edge(pcb, root=board))
    if outside["status"] != "complete":
        parts.append(("incomplete", str(outside.get("reason"))))
    if outside["findings"]:
        parts.append(("findings", Said(f"{len(outside['findings'])} copper item(s) reach past the board outline", where=_copper_places(outside["findings"]))))
    near = [v for v in graded.get("violations") or [] if v.get("type") == "copper_edge_clearance"]
    if near:
        parts.append(("findings", Said(f"{len(near)} copper_edge_clearance finding(s) in the verify_board run", owner=f"{len(near)} finding(s) of copper too close to the board edge in the main board check",
                                       where=owner_report._listed(map(owner_report._finding_place, near), 3))))
    elif graded.get("verdict") not in ("PASS", "FAIL") or graded.get("incomplete_reasons"):
        causes = graded.get("incomplete_reasons") or []
        only_unpinned = bool(causes) and graded.get("verdict") == "INCOMPLETE" and all(getattr(r, "kind", None) == owner_report.UNPINNED for r in causes)
        parts.append(("incomplete", Said("the verify_board run is missing or has incomplete_reasons: that it lists no copper_edge_clearance finding shows nothing", owner="the main board check is missing or not complete, so that it found no copper at the edge shows nothing",
                                         kind=owner_report.NOT_KNOWN if only_unpinned else None)))
    layers, copper, config = choice()
    compared = compare_to_profile(pcb, manufacturer, layers, copper, config_id=config, root=board, measure=False)
    close: list[dict] = []
    row = next((f for f in compared.get("findings") or [] if f["rule"] == "edge_clearance_mm"), None)
    rule = {k: row[k] for k in ("verdict", "board_value_mm", "board_value_source", "fab_floor_mm", "fab_floor_source")} if row else None
    measured = None
    if rule and rule["fab_floor_mm"] is not None:  # issue 803: measured on the file's own copper, whatever the board's rule says
        measured = _once("copper_near", lambda: copper_edge.find_copper_near_edge(pcb, rule["fab_floor_mm"], root=board))
    # issue 847: where all copper was measured against the fab's figure, what the board's own rule says is a small point
    settled = measured is not None and measured["status"] == "complete" and measured.get("not_measured") == 0
    minor = owner_report.MINOR if settled else None
    error = copper_edge.curve_error(pcb)
    # a rule that falls short by no more than KiCad's own error for curves is a small point, and so is what it lets by
    barely = bool(rule and rule["verdict"] == "below_fab_floor" and copper_edge.within_curve_error(rule["board_value_mm"], rule["fab_floor_mm"], error))
    if rule is None:
        parts.append(("incomplete", f"the board's edge rule was not compared with the fab's figure: {compared.get('reason')}"))
    elif rule["verdict"] == "below_fab_floor":
        parts.append(("findings", Said(f"the board's copper to edge rule is {rule['board_value_mm']} mm, below the fab's {rule['fab_floor_mm']} mm: "
                                       "KiCad does not report copper between the two", kind=owner_report.MINOR if barely else minor)))
    elif rule["verdict"] != "ok":
        parts.append(("incomplete", Said(f"the board's edge rule could not be compared with the fab's figure: {rule['verdict']}", owner=f"the board's edge rule could not be compared with the fab's figure: {rule['verdict'].replace('_', ' ')}",
                                         kind=minor)))
    elif compared["board_rules_status"] != "complete":
        parts.append(("incomplete", Said(f"not all of the board's own rules are known: {'; '.join(compared['board_rules_warnings'])}", kind=minor)))
    if rule and not barely and rule["verdict"] in ("below_fab_floor", "board_rule_zero") and measured and measured.get("not_measured"):
        parts.append(("incomplete", f"{measured['not_measured']} copper drawing(s) or text(s) were not measured against the board edge, "
                                    "and the board's own rule does not cover them"))
    if measured is not None:
        close = measured["findings"]
        sure, unsure = copper_edge.split_items(close)  # the reasons count items, not their rows per layer
        if measured["status"] != "complete":
            parts.append(("incomplete", str(measured.get("reason"))))
        close_by = [f for f in sure if copper_edge.within_curve_error(f["distance_mm"], rule["fab_floor_mm"], error)]
        sure = [f for f in sure if f not in close_by]
        if close_by:
            parts.append(("findings", Said(f"{len(close_by)} copper item(s) lie closer to the board edge than the fab's {rule['fab_floor_mm']} mm "
                                      f"by no more than KiCad's error for curves ({error:g} mm), the closest {close_by[0]['distance_mm']} mm "
                                      "(copper_near_edge)", kind=owner_report.MINOR, where=_copper_places(close_by))))
        if sure:
            parts.append(("findings", Said(f"{len(sure)} copper item(s) lie closer to the board edge than the fab's {rule['fab_floor_mm']} mm, "
                                      f"the closest {sure[0]['distance_mm']} mm (copper_near_edge)", owner=f"{len(sure)} copper item(s) lie closer to the board edge than the fab's {rule['fab_floor_mm']} mm, "
                                      f"the closest {sure[0]['distance_mm']} mm", where=_copper_places(sure))))
        if unsure:
            parts.append(("incomplete", Said(f"{len(unsure)} pad(s) or via(s) may be closer to the board edge than the fab's "
                                        f"{rule['fab_floor_mm']} mm: their exact outline is not measured (copper_near_edge)", owner=f"{len(unsure)} pad(s) or via(s) may be closer to the board edge than the fab's "
                                        f"{rule['fab_floor_mm']} mm: their exact outline is not measured", where=_copper_places(unsure))))
    return _judged(parts, rule_against_fab=rule, edge_clearance_violation_count=len(near), **listing("copper_outside", outside["findings"], detail),
                   **listing("copper_near_edge", [{k: v for k, v in row.items() if k != "physical"} for row in close], detail))


def _fab_limits(pcb: Path, manufacturer: str, choice: Callable[[], tuple], board: Any = None) -> dict[str, Any]:
    """The fab's limits that no board rule stands for, measured on the board (issue 864). A limit the fab does not publish
    is named as not known. A thin mask strip is a small point: a fab leaves it out and makes the board."""
    layers, copper, config = choice()
    rules = get_profile(manufacturer).get_rules(layers, copper, config)
    measured = fab_measure.measure(pcb, write_layer.load(pcb) if board is None else board, rules)
    parts: list[tuple[str, str]] = []
    for check, (verdict, detail) in measured.items():
        words = owner_report.CHECK_WORDS.get(check, check)
        if verdict == fab_measure.OUTSIDE and check == "mask_dam":  # a fab leaves such a strip out; it does not refuse the board
            parts.append(("warnings", Said(f"{words}: {detail}", kind=owner_report.MINOR)))
        elif verdict == fab_measure.OUTSIDE:
            parts.append(("findings", Said(f"{words}: {detail}")))
        elif verdict == fab_measure.UNPUBLISHED:
            parts.append(("warnings", Said(f"{words}: not checked, as the fab publishes no figure in this profile",
                                           kind=owner_report.NOT_KNOWN)))
        elif verdict == fab_measure.NOT_PROVEN:
            parts.append(("incomplete", Said(f"{words}: {detail}", kind=owner_report.NOT_KNOWN)))
    return _judged(parts, measured_limits={check: verdict for check, (verdict, _) in measured.items()})


# --------------------------------------------------------------------------- the revision

_MARK = r"(?:revision|version|rev|ver)"
_PART = r"\d{1,3}[a-z]?(?:(?P<sep>[._-])\d{1,3}[a-z]?(?:(?P=sep)\d{1,3}[a-z]?)*)?"
# "rev A", "Rev. 1.4", "ver-2", "v1.4", "MPPTv1.4": what a file name or a text calls a version
_NAMED = re.compile(rf"(?<![a-z0-9]){_MARK}[\s.:_-]*(?P<a>{_PART}|[a-z]\d{{0,3}})(?![a-z0-9])", re.IGNORECASE)
_V_NUMBER = re.compile(rf"(?:(?<![a-z0-9])v[\s._-]?|(?<=[a-z])v(?=\d+[._]\d))(?P<a>{_PART})(?![a-z0-9])", re.IGNORECASE)
# What a file name says plainly. Whatever digits or markers these leave over are reported as undecided, not passed over.
_WHOLE = r"(?(sep)|(?![._-]\d))"  # "1" of "1_3rc1" is no version of its own
_FILE_RULES = (
    re.compile(rf"(?<![a-z0-9]){_MARK}[\s.:_-]*(?P<a>{_PART}|[a-z]\d{{0,3}})(?![a-z0-9]){_WHOLE}", re.IGNORECASE),
    re.compile(rf"(?:(?<![a-z0-9])v[\s._-]?|(?<=[a-z])v)(?P<a>{_PART})(?![a-z0-9]){_WHOLE}", re.IGNORECASE),
    re.compile(rf"rev[\s._-]?(?P<a>{_PART}|[a-z]\d{{0,3}})(?![a-z0-9]){_WHOLE}", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])(?<!\d[._-])(?P<a>\d{1,2}(?P<sep>[._-])\d{1,2}(?:(?P=sep)\d{1,2})*)(?![a-z0-9]|(?P=sep)\d)", re.IGNORECASE),
)
# not behind a marker: "v2026-12-01" is a version
_DATE = re.compile(r"(?<!\d)(?<!v)(?<!v[\s._-])(?<!ver)(?<!ver[\s._-])(?<!version)(?<!version[\s._-])20\d\d(?P<s>[._-]?)(?:0[1-9]|1[0-2])(?:(?P=s)(?:0[1-9]|[12]\d|3[01]))?(?:[T_-]\d{4}(?:\d\d)?)?(?!\d)", re.IGNORECASE)
_LAYER_NAME = re.compile(r"(?<![A-Za-z0-9])(?:In\d{1,2}_Cu|User_\d{1,2}|Eco[12]_User)(?![A-Za-z0-9])")
_LEFT_OVER = re.compile(r"\d+(?:[._-]\d+)*(?:[A-Za-z]+\d*)?|(?:[Rr]ev|REV)(?:ision|ISION)?(?![a-z])|(?<![A-Za-z])(?:[Vv]er|VER)(?:sion|SION)?(?![a-z])"
                        r"|(?:Version|VERSION)(?![a-z])|Ver(?=[A-Z](?![A-Za-z]))")
# "V3.3" on a board is as likely a supply as a version
_SUPPLIES = frozenset({"1.8", "2.5", "2.8", "3.0", "3.3", "3.6", "3.7", "4.2", "5.0", "6.0", "7.4", "9.0", "12.0", "15.0", "24.0", "48.0"})
_VARIABLE = re.compile(r"\$\{([^}]*)\}")
_NOT_A_REVISION = ("Reference", "Value", "reference", "value")  # fields of a part


def normal_revision(text: str) -> str:
    """A revision without its marker and case, separators as dots: "Rev. 1_4", "v1.4" and "1.4" are one."""
    bare = re.sub(rf"^\s*(?:{_MARK}|v(?=[\s._-]*\d))[\s.:_-]*", "", text, flags=re.IGNORECASE).strip()
    return re.sub(r"[_-]", ".", bare).casefold()


def file_versions(name: str, revision: str) -> tuple[list[str], list[str]]:
    """(versions, undecided) of a file name beside ``revision`` (normalised): the other versions it plainly carries, and every
    remaining number or rev/ver marker, which may be one. Left out as proven: the revision itself, KiCad's numbered layer
    names, and dates that follow no marker, unless the revision is one. A letter alone is not reported (``NOT_CHECKED``)."""
    suffix = re.search(r"\.(?:7z|[A-Za-z]\w*)$", name)
    stem = name[:suffix.start()] if suffix and not re.match(r"\.(?:v|rev|ver)\w*\d", suffix.group(), re.IGNORECASE) else name
    stem = re.sub(r"([\s._-])[\s._-]+", r"\1", _LAYER_NAME.sub(" ", stem))  # "v__2026-12" is "v_2026-12"
    if not _DATE.search(revision):
        stem = _DATE.sub(" ", stem)
    versions: list[str] = []
    for rule in _FILE_RULES:
        def read(m: re.Match) -> str:
            versions.append(normal_revision(m.group("a")))
            return " "
        stem = rule.sub(read, stem)
    undecided = [t for t in _LEFT_OVER.findall(stem) if normal_revision(t) != revision]
    return [v for v in dict.fromkeys(versions) if v != revision], list(dict.fromkeys(undecided))


def strong_versions(text: str) -> list[str]:
    """The versions a silkscreen text names; a "V1" or "V3.3" is as likely a net, a pin or a supply and is left out."""
    by_v = [v for m in _V_NUMBER.finditer(text) if not _weak(v := normal_revision(m.group("a")))]
    return list(dict.fromkeys([*(normal_revision(m.group("a")) for m in _NAMED.finditer(text)), *by_v]))


def _weak(version: str) -> bool:
    return version.isdigit() or version in _SUPPLIES


def _silk_verdict(texts: list[str], revision: str) -> str:
    """"named" when a text calls ``revision`` a revision, "bare" when it only stands there, else "absent"."""
    spelled = re.escape(revision).replace(re.escape("."), "[._-]")
    bare = re.compile(rf"(?:(?<![a-z0-9.])|(?<=^v)|(?<=[^0-9]v)){spelled}(?![a-z0-9]|\.\d)", re.IGNORECASE)
    marked = re.compile(rf"(?<![a-z0-9]){_MARK}[\s.:_-]*{spelled}(?![a-z0-9]|\.\d)", re.IGNORECASE)
    seen = "absent"
    for text in texts:
        if revision in strong_versions(text) or marked.search(text):
            return "named"
        if bare.search(text):
            seen = "bare"
    return seen


def _expand(text: str, variables: dict[str, Any]) -> str:
    for _ in range(5):  # a variable may name another
        expanded = muted_checks._expanded(text, variables)
        if expanded == text:
            break
        text = expanded
    return text


def _revision(pcb: Path, board: Any, root: Path, names: list[str], detail: bool) -> dict[str, Any]:
    fields = title_block.read_fields(board, pcb.name)
    project = gate._text_variables(pcb)
    block = {"REVISION": "rev", "TITLE": "title", "ISSUE_DATE": "date", "COMPANY": "company", **{f"COMMENT{n}": f"comment{n}" for n in range(1, 10)}}
    # a name both the title block and the project define is left unresolved: which one wins is not known here
    variables = {**{k: v for k, v in project.items() if k not in block}, **{k: fields.get(f, "") for k, f in block.items() if k not in project}}
    stated = _expand(fields.get("rev", ""), {k: v for k, v in variables.items() if k != "REVISION"}).strip()
    if not stated:
        missing = "" if board.find_children("title_block") else (
            "; the board has no title block: propose_board_title_block and confirm_board_title_block (placement toolset) set one")
        return _item("incomplete", [Said("the board's title block states no revision, so neither the silkscreen nor a file name can be compared with it" + missing, owner="the board's title block states no revision, so neither the silkscreen nor a file name can be compared with it",
                                  kind=owner_report.JUDGE if root.is_file() and title_block.read_fields(write_layer.load(root), root.name).get("rev", "").strip()
                                  else owner_report.NOT_GIVEN)],
                     revision=None)
    if _VARIABLE.search(stated):
        return _item("incomplete", [f"the title block revision {stated!r} holds a text variable the project does not set"], revision=stated)
    revision = normal_revision(stated)
    if not revision:
        return _item("incomplete", [f"the title block revision {stated!r} names no revision"], revision=stated)
    if "REVISION" in variables:
        variables["REVISION"] = f"rev {revision}"  # the variable itself says what the text is
    parts: list[tuple[str, str]] = []

    texts, unresolved = [], []
    records = _once("silk_texts", lambda: [*silk_minimums.scan_silk_texts(pcb, root=board), *silk_minimums._collect_unhandled_kinds(board)])
    for record in records:
        if record.get("hidden") or record["field"] in _NOT_A_REVISION:
            continue
        text = _expand(re.sub(r"\$\{(?:REFERENCE|VALUE)\}", "", record["text"]).replace("\\n", "\n"), variables)
        texts.append(text)
        if _VARIABLE.search(text):
            unresolved.append(text)
    on_silk = _silk_verdict(texts, revision)
    if on_silk == "absent" and unresolved:
        parts.append(("incomplete", f"revision {stated} was not found on the silkscreen, but {len(unresolved)} text(s) hold variables that could not be resolved"))
    elif on_silk == "absent":
        parts.append(("warnings", Said(f"revision {stated} of the title block appears nowhere in the silkscreen texts", kind=owner_report.MINOR)))
    elif on_silk == "bare":
        parts.append(("warnings", Said(f"{stated} stands on the silkscreen, but no text calls it a revision (rev, ver, v): it may be a value or a pin number", kind=owner_report.MINOR)))

    if root.is_file():
        sheet = _expand(title_block.read_fields(write_layer.load(root), root.name).get("rev", ""), variables).strip()
        if normal_revision(sheet) != revision:
            parts.append(("warnings", Said(f"the root sheet's title block says {sheet or 'no revision'}, the board's says {stated}",
                                           kind=owner_report.OPEN if sheet else owner_report.MINOR)))

    other: dict[str, list[str]] = {}
    undecided: dict[str, list[str]] = {}
    for name in dict.fromkeys(names):
        versions, rest = file_versions(name, revision)
        for found, where in ((versions, other), (rest, undecided)):
            for version in found:
                where.setdefault(version, []).append(name)
    if undecided:
        parts.append(("warnings", Said("file names carry numbers or markers that may be another version: "
                                  + ", ".join(f"{token} ({files[0]})" for token, files in sorted(undecided.items())[:5]), kind=owner_report.MINOR)))
    for version, files in sorted(other.items()):
        parts.append(("warnings", Said(f"{len(files)} file name(s) carry version {version}, the title block says {stated}: for example {files[0]}", kind=owner_report.MINOR)))
    weak = sorted({v for t in texts for m in _V_NUMBER.finditer(t) if _weak(v := normal_revision(m.group("a")))} - {revision})
    silk_versions = sorted({v for t in texts for v in strong_versions(t)} - {revision})
    if silk_versions:
        parts.append(("warnings", Said(f"silkscreen text(s) read as another version: {', '.join(silk_versions)}", kind=owner_report.MINOR)))
    return _judged(parts, revision=stated, on_silkscreen=on_silk, other_versions_on_silkscreen=silk_versions, v_numbers_on_silkscreen_not_judged=weak,
                   file_names_with_another_version={v: files if detail else files[:5] for v, files in sorted(other.items())},
                   file_names_undecided={t: files if detail else files[:5] for t, files in sorted(undecided.items())})


# --------------------------------------------------------------------------- the order files

_MAX_FILE = 256 * 1024 * 1024
_MAX_FILES = 5000
_ORDER_SUFFIX = re.compile(r"\.(?:zip|csv|drl|xln|exc|nc|txt|gbr|ger|pho|gbrjob|g[a-z0-9]{1,3})$", re.IGNORECASE)
_TABLE_NAME = re.compile(r"bom|cpl|pnp|centroid|placement|(?<![a-z])(?:pos|xy|pick|place|positions?)(?![a-z])", re.IGNORECASE)
# What is known to be no order file. Everything else that is not compared is named and makes the item incomplete.
_NEVER_ONE = re.compile(r"\.(?:kicad_[\w-]+|rule_baseline\.json|png|jpe?g|gif|webp|bmp|step|stp|wrl|stl|igs|iges)$", re.IGNORECASE)
_NO_ORDER_FILE = re.compile(r"\.(?:lck|net|dsn|ses|cir|spice|lib|dcm|mod|md|rst|pdf|svg|toml|ya?ml|ini|cfg|py|sh|c|h|cpp|hpp|ino"
                            r"|log)$|^(?:fp-lib-table|sym-lib-table|fp-info-cache|licen[sc]e|readme|makefile|\.[a-z]\w*)(?:\.txt)?$", re.IGNORECASE)
_ID_LINE = re.compile(r"^(.*\bTF\.ProjectId,)[^,]*,[^,]*,", re.MULTILINE)
_DATE_LINE = re.compile(r"^.*\bTF\.CreationDate,.*\n?", re.MULTILINE)
_MADE_LINE = re.compile(r"^((?:G04 Created by KiCad|; DRILL file) .*?)\s+date .*$", re.MULTILINE)
_VERSION_LINE = re.compile(r"^(?:.*\bTF\.GenerationSoftware,|G04 Created by KiCad |; DRILL file ).*\n?", re.MULTILINE)


def _kind(name: str, data: bytes) -> str:
    """gerber, drill, job, table, or other: by content, only a job file and a table by name."""
    if name.lower().endswith(".gbrjob"):
        return "job"
    head = data[:4096]
    if head.lstrip().startswith(b"M48"):
        return "drill"
    if re.search(rb"^%(?:FS|MO|TF\.)", head, re.MULTILINE):
        return "gerber"
    return "table" if name.lower().endswith(".csv") else "other"


def comparable(data: bytes, kind: str, *, version: bool) -> str:
    """The text of an order file without dates and project ids, and without the KiCad version unless ``version``."""
    text = data.decode("latin-1").replace("\r\n", "\n")  # latin-1 keeps every byte apart
    if kind == "job":
        try:
            job = json.loads(data)
            job["Header"].pop("CreationDate", None)
            for key in ("Name", "GUID"):
                job["GeneralSpecs"]["ProjectId"].pop(key, None)
            if not version:
                job["Header"].pop("GenerationSoftware", None)
            return json.dumps(job, indent=1)
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return text  # not the job file KiCad writes: compared as it is
    if kind in ("gerber", "drill"):
        text = _MADE_LINE.sub(r"\1", _ID_LINE.sub(r"\1", _DATE_LINE.sub("", text)))
        if not version:
            text = _VERSION_LINE.sub("", text)
    return text


def _undecided(places: list[str]) -> list[str]:
    """Those of ``places`` (``other`` of ``collect``) that may be order files in a form this module does not read."""
    names = [(where, PurePosixPath(where.rsplit(":", 1)[-1].replace("\\", "/")).name) for where in places]
    return [where for where, name in names if not _NEVER_ONE.search(name)
            and (_TABLE_NAME.search(name) or not _NO_ORDER_FILE.search(name))]


def collect(folder: Path, backups_of: str | None = None) -> dict[str, Any]:
    """The order files under ``folder``, zip members included: ``files`` {name: [(where, kind, bytes)]}, ``names`` (every
    file and member name), ``other`` (files not read as order files) and ``problems`` (what could not be read). Passed over:
    git's own store, and with ``backups_of`` (a board's name) the ``<board>-backups`` folder KiCad keeps right in ``folder``."""
    files: dict[str, list[tuple[str, str, bytes]]] = {}
    out: dict[str, Any] = {"files": files, "names": [], "other": [], "problems": []}

    def add(name: str, where: str, data: bytes) -> None:
        kind = _kind(name, data)
        if kind == "other":
            out["other"].append(where)
        else:
            files.setdefault(name, []).append((where, kind, data))
            out["names"].append(name)

    def failed(exc: OSError) -> None:
        out["problems"].append(Said(f"a folder could not be read: {exc.strerror}", owner="a folder could not be read"))

    seen = 0
    for directory, dirs, names in os.walk(folder, onerror=failed):
        here = Path(directory)
        dirs[:] = sorted(d for d in dirs if not (d == ".git" and (here / d / "HEAD").is_file())
                         and not (here == folder and backups_of is not None and d == f"{backups_of}-backups"))
        out["problems"] += [f"the linked folder {(Path(directory) / d).relative_to(folder).as_posix()} was not read"
                            for d in dirs if (Path(directory) / d).is_symlink()]
        for name in sorted(names):
            path = Path(directory) / name
            where = path.relative_to(folder).as_posix()
            if name == order_report.NAME:  # Boardproof's own report beside order files (issue 810): no order file
                continue
            if not _ORDER_SUFFIX.search(name):
                out["other"].append(where)
                continue
            seen += 1
            if seen > _MAX_FILES:
                out["problems"].append(f"more than {_MAX_FILES} possible order files: the rest was not read")
                return out
            try:
                if path.stat().st_size > _MAX_FILE:
                    raise ValueError("too large to compare")
                if not name.lower().endswith(".zip"):
                    add(name, where, path.read_bytes())
                    continue
                with zipfile.ZipFile(path) as archive:
                    members = [m for m in archive.infolist() if not m.is_dir()]
                    if sum(m.file_size for m in members) > _MAX_FILE or len(members) > _MAX_FILES:
                        raise ValueError("too large to compare")
                    before = len(out["names"])
                    for member in members:
                        base = PurePosixPath(member.filename.replace("\\", "/")).name
                        add(base, f"{where}:{member.filename}", archive.read(member))
                    if len(out["names"]) > before:
                        out["names"].append(name)
            except Exception as exc:  # noqa: BLE001 - a file that cannot be read is named, never skipped
                out["problems"].append(Said(f"{where} could not be read: {type(exc).__name__}: {exc}",
                                            owner=f"{where} could not be read ({type(exc).__name__})"))
    return out


def _order_file_places(found: dict[str, Any]) -> list[str]:
    """Where ``collect`` saw Gerber, drill, job or table files."""
    return sorted({where.split(":", 1)[0] for copies in found["files"].values() for where, _, _ in copies})


def _first_differences(old: str, new: str) -> list[dict[str, Any]]:
    a, b = old.split("\n"), new.split("\n")
    rows = [{"line": i + 1, "existing": a[i][:160] if i < len(a) else None, "fresh": b[i][:160] if i < len(b) else None}
            for i in range(max(len(a), len(b))) if a[i:i + 1] != b[i:i + 1]]
    return rows[:3]


def _origin(pairs: list[tuple[str, str, bytes, str, bytes]], unproven: list[str], by_part: bool = False) -> tuple[dict[str, Any], list[tuple[str, str]], bool]:
    """Whether the existing files are the fresh ones from another coordinate origin.

    ``pairs``: (name, where, existing bytes, fresh kind, fresh bytes) of every compared file; ``unproven``: what
    already keeps the set from being compared in full. Returns the offset of every file that has one ({where: (offset in mm,
    other KiCad version)}), the (state, reason) parts, and whether the shifted files count as a match: only when every Gerber,
    drill and placement file is read in full and has the same offset."""
    found: dict[str, tuple[order_file_shift.Offset, bool]] = {}
    unread: list[str] = []
    kinds: set[str] = set()
    empty: dict[str, bool] = {}  # Gerbers without a coordinate: where, and whether another KiCad version wrote them
    keys: dict[tuple[str | None, str | None], str] = {}  # the pairs of origin keys, and the first file with each
    for name, where, old, kind, new in pairs:
        if kind == "gerber":
            before, after = (order_file_shift.origin_key(comparable(data, kind, version=False)) for data in (old, new))
            keys.setdefault((before, after), where)
        if kind == "job" or (kind == "table" and re.search("bom", name, re.IGNORECASE)
                             and not any(order_file_shift.has_positions(data.decode("latin-1")) for data in (old, new))):
            continue  # they hold no coordinates and are compared as they are
        kinds.add(kind)
        try:
            offset = order_file_shift.offset_between(*(comparable(data, kind, version=False) for data in (old, new)), kind)
            versions = [_VERSION_LINE.findall(comparable(data, kind, version=True)) if kind != "table" else [] for data in (old, new)]
            if offset is not None:
                found[where] = (offset, versions[0] != versions[1])
            elif kind == "gerber":
                empty[where] = versions[0] != versions[1]
        except order_file_shift.NotRead as exc:
            unread.append(f"{where}: {exc}")
    if len(keys) > 1 and any(before != after for before, after in keys):
        unread.append(f"the headers of the Gerbers do not all hold the same pair of origin keys: for example {' and '.join(list(keys.values())[:2])}")
    groups, without = order_file_shift.origins({where: offset for where, (offset, _) in found.items()})
    unread += [f"{where}: its coordinates do not all differ by one offset" for where in without]
    offsets = {where: (order_file_shift.mm(own), found[where][1]) for own, places in groups for where in places}
    if not any(own != (0, 0) for own, _ in groups):
        return {}, [], False

    def named(own: tuple[int, int]) -> str:
        return "(" + ", ".join(f"{v:.6f}".rstrip("0").rstrip(".") for v in order_file_shift.mm(own).values()) + ") mm"

    if len(groups) > 1:
        listed = "; ".join(f"{named(own)} in {len(places)} file(s), for example {places[0]}" for own, places in sorted(groups, key=lambda g: len(g[1])))
        return offsets, [("findings", f"the existing order files do not share one origin: against the fresh files their coordinates are shifted by {listed}. "
                                      "Used together, holes or parts would lie beside the pads")], False
    [(own, places)] = groups
    why = [*unproven, *unread, *(f"no {what} file was compared" for kind, what in (("gerber", "Gerber"), ("drill", "drill"), ("table", "placement"))
                                 if kind not in kinds and not (by_part and kind == "table"))]
    if not any(found[where][0].unit_nm == 1 for where in places):
        why.append("no Gerber coordinate was compared")
    if why:
        return offsets, [("findings", f"{len(places)} existing order file(s) are shifted by {named(own)} against the fresh ones, but that is not proven "
                                      f"for every file, so they count as different: {why[0]}")], False
    offsets |= {where: (order_file_shift.mm(own), other) for where, other in empty.items()}  # equal but for the origin key
    rounded = " to the last digit of the drill and placement files" if any(o % found[w][0].unit_nm for w in places for o in own) else ""
    header = " but the origin key in the Gerber headers (TF.SameCoordinates)" if any(before != after for before, after in keys) else ""
    return offsets, [("no_findings", f"the existing order files hold the same data from another origin: every coordinate of the Gerber{' and drill' if by_part else ', drill and placement'} "
                                     f"files is shifted by {named(own)}{rounded} (fresh minus existing, Y up) and nothing else differs in them{header}. Each set is complete in itself and the two must not be mixed: "
                                     "a fresh drill file with the existing Gerbers puts the holes beside the pads")], True


def _other_names(names: dict[str, str], existing: dict[str, Any], fresh: dict[str, Any]) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """``(used, parts)``: the pairs of ``names`` ({fresh name: existing name}) that can be compared, and what to say of all of them."""
    used: dict[str, str] = {}
    parts: list[tuple[str, str]] = []
    unread = {PurePosixPath(where.rsplit(":", 1)[-1].replace("\\", "/")).name for where in existing["other"]}
    for new, old in names.items():
        if new not in fresh["files"]:
            why = f"there is no fresh {new}"
        elif old != new and old in fresh["files"]:
            why = "that is the name of another fresh file"
        elif old not in existing["files"]:
            why = "that file is not read as an order file" if old in unread else (
                "it was not found, and not everything in the folder could be read" if existing["problems"] else "no such file is in the folder")
        else:
            used[new] = old
            continue
        parts.append(("incomplete", f"order_file_names gives {old} for {new}, but {why}"))
    if used:
        parts.append(("no_findings", "compared under the names given in order_file_names: " + ", ".join(f"{old} as {new}" for new, old in used.items())))
    return used, parts


def _is_silkscreen(kind: str, data: bytes) -> bool:
    return kind == "gerber" and re.search(rb"^%TF\.FileFunction,Legend,", data, re.MULTILINE) is not None


def compare_order_files(existing: dict[str, Any], fresh: dict[str, Any], detail: bool = True, names: dict[str, str] | None = None,
                        subtracted: bool | None = None) -> dict[str, Any]:
    """The item ``order_files_match`` for two ``collect`` results. ``names``: {fresh file name: other name of the existing one}.
    ``subtracted``: whether the fresh Gerbers were exported with subtracted soldermask; it is only named, never allowed for."""
    parts: list[tuple[str, str]] = [("incomplete", p) for p in (*existing["problems"], *fresh["problems"])]
    used, said_of_names = _other_names(names or {}, existing, fresh)
    parts += said_of_names
    if subtracted:
        parts.append(("no_findings", "the fresh Gerbers were exported with subtract_soldermask"))
    matched = {*fresh["files"], *used.values()}
    if not fresh["files"]:
        parts.append(("incomplete", "there are no fresh order files to compare with"))
    if not existing["files"]:
        parts.append(("incomplete", "the folder holds no Gerber, drill, BOM or placement file"))
    unmatched = [(name, where, kind) for name, copies in existing["files"].items() if name not in matched for where, kind, _ in copies]
    loose = sorted(where for name, where, kind in unmatched if kind == "table" and not _TABLE_NAME.search(name))
    not_compared = [*existing["other"], *loose]
    unknown = [*_undecided(existing["other"]), *loose]
    if unknown:
        parts.append(("incomplete", f"{len(unknown)} file(s) were not compared and may be order files: for example {unknown[0]}"))
    same, version_only, different, pairs = [], [], [], []
    for name, copies in sorted(fresh["files"].items()):
        new, kind = copies[0][2], copies[0][1]
        # a file that has the usual name counts beside the one the caller names: neither is passed over
        for where, old_kind, old in [c for n in dict.fromkeys((name, used.get(name, name))) for c in existing["files"].get(n, [])]:
            pairs.append((name, where, old, kind, new))
            if comparable(old, old_kind, version=True) == comparable(new, kind, version=True):
                same.append(where)
            elif comparable(old, old_kind, version=False) == comparable(new, kind, version=False):
                version_only.append(where)
            else:
                different.append({"file": where, "first_differences": _first_differences(
                    comparable(old, old_kind, version=False), comparable(new, kind, version=False))})
    missing = sorted(set(fresh["files"]) - set(existing["files"]) - set(used)) if existing["files"] else []
    extra = sorted(where for _, where, _ in unmatched if where not in loose) if fresh["files"] else []
    shifted: list[str] = []
    offset = None
    # issue 914: a table of another writer is compared part by part, and the offset is then proven by Gerber and drill alone
    tables = order_tables.foreign(pairs, {d["file"] for d in different})
    by_part = {d["file"]: d for d in different if d["file"] in tables}
    different = [d for d in different if d["file"] not in tables]
    geometry_same = {"gerber", "drill"} <= {kind for *_, kind, _ in pairs} and not any(
        where == d["file"] for d in different for _, where, _, kind, _ in pairs if kind in ("gerber", "drill"))
    if different:
        unproven = [f"{n} {what}" for n, what in ((len(missing), "fresh file(s) have no existing one"), (len(extra), "existing file(s) have no fresh one"),
                                                  (len(unknown), "file(s) were not compared"),
                                                  (len(existing["problems"]) + len(fresh["problems"]), "file(s) or folder(s) could not be read")) if n]
        offsets, said, match = _origin([p for p in pairs if p[1] not in tables], unproven, any(old.placement for old, _ in tables.values()))
        parts += said
        if match:
            shifted = [d["file"] for d in different if d["file"] in offsets]
            version_only += [where for where in shifted if offsets[where][1]]
            offset = offsets[shifted[0]][0]
            different = [d for d in different if d["file"] not in offsets]
        else:
            different = [{**d, "offset_mm": offsets[d["file"]][0]} if d["file"] in offsets else d for d in different]
    proven = offset if offset is not None else {"x": 0.0, "y": 0.0} if geometry_same else None
    said, compared, not_judged = order_tables.judge(tables, proven)
    parts += said
    different += [by_part[where] for where in not_judged]
    if different:
        unexplained = {d["file"] for d in different if "offset_mm" not in d}
        content = [_is_silkscreen(kind, new) for _, where, old, kind, new in pairs if where in unexplained and not (kind == "gerber" and len(
            {order_file_shift.without_origin_key(comparable(data, kind, version=False)) for data in (old, new)}) == 1)]
        if not content and len(unexplained) == len(different):
            parts.append(("findings", "apart from dates and the KiCad version, which are not compared here, the differing files are Gerbers that "
                                      "differ only in KiCad's origin key (TF.SameCoordinates), which follows the board's "
                                      "stored plot settings; their coordinates are equal"))
        if content and all(content):
            parts.append(("findings", "only silkscreen files differ in their content. One possible cause, not checked here: the existing Gerbers were exported "
                                      f"{'without' if subtracted else 'with'} subtracted soldermask. If so, run again with subtract_soldermask={'false' if subtracted else 'true'}"))
        parts.append(("findings", f"{len(different)} existing order file(s) differ from the fresh ones: for example {different[0]['file']}"))
    if missing:
        parts.append(("findings", f"{len(missing)} fresh order file(s) have no existing one of the same name: for example {missing[0]}"))
    if extra:
        parts.append(("findings", f"{len(extra)} existing order file(s) have no fresh one of the same name: for example {extra[0]}"))
    if version_only:
        parts.append(("warnings", Said(f"{len(version_only)} existing order file(s) {'differ' if offset is None else 'differ, the origin aside,'} only in the KiCad version that wrote them", kind=owner_report.MINOR)))
    origin = {} if offset is None else {"origin_offset_mm": offset, **listing("shifted", shifted, detail)}
    return _judged(parts, same_count=len(same), subtract_soldermask=subtracted, order_file_names=used, **origin, **({"compared_by_part": compared} if compared else {}), **listing("different", different, detail), **listing("only_fresh", missing, detail),
                   **listing("only_existing", extra, detail), **listing("other_kicad_version", version_only, detail),
                   **listing("not_compared", not_compared, detail),
                   ignored="dates, and the name and GUID of the Gerber project id")


# Issue 799: these are named, not only counted.
_NAMED_KEYS = (("lcsc_from_overrides", "part number(s) from lcsc_overrides, not from the schematic"),
               ("bom_not_in_cpl", "in the BOM but not in the placement file"), ("cpl_not_in_bom", "in the placement file but not in the BOM"))


def _named_parts(export: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    for key, what in _NAMED_KEYS:
        if rows := export.get(key):
            names = ", ".join((row["reference"] if isinstance(row, dict) else row) or "(none)" for row in rows)
            plain_what = what.replace("from lcsc_overrides", "from the numbers given to the export")
            out.append(("warnings", Said(f"{len(rows)} {what} ({key}): {names}", owner=f"{len(rows)} {plain_what}: {names}", kind=owner_report.MINOR)))
    return out


def _order_files(export: dict[str, Any], fresh: dict[str, Any]) -> dict[str, Any]:
    status = export.get("status")
    if status != "ok":
        failed = f"the export answered {status}: {export.get('reason') or '; '.join(export.get('errors') or []) or 'no reason given'}"
        if export.get("stale_zones"):
            why = (f"the stored copper pour is out of date in {len(export['stale_zones'])} zone(s); it has to be filled again "
                   "before order files can be written")
        else:
            why = "; ".join(map(owner_report.owner_form, export.get("errors") or [])) or export.get("reason") or "no reason given"
        failed = Said(failed, owner=f"the order files are not complete: {why}")
        return _judged([("incomplete", failed), *_named_parts(export)], export=export)
    parts: list[tuple[str, str]] = [("incomplete", p) for p in fresh["problems"]]
    kinds = {kind for copies in fresh["files"].values() for _, kind, _ in copies}
    for kind, what in (("gerber", "Gerber"), ("drill", "drill")):
        if kind not in kinds:
            parts.append(("incomplete", f"the export wrote no {what} file"))
    for key, what in (("gerbers", "Gerber zip"), ("bom", "BOM"), ("placement", "placement file")):
        if not export.get(key) or not Path(export[key]).is_file():
            parts.append(("incomplete", f"the export wrote no {what}"))
    parts += _named_parts(export)
    for key, what in (("part_number_conflicts", "part number conflict(s)"), ("lcsc_overrides_unmatched", "lcsc_overrides without a part"),
                      ("spreadsheet_formula_values", "value(s) a spreadsheet reads as a formula")):
        if export.get(key):
            parts.append(("warnings", Said(f"{len(export[key])} {what} ({key})",
                                           owner=f"{len(export[key])} {what.replace('lcsc_overrides', 'given part number(s)')}",
                                           kind=owner_report.CHANGE if key == "lcsc_overrides_unmatched" else owner_report.MINOR,
                                           where=", ".join(str(n) for n in export[key][:10]) if key == "lcsc_overrides_unmatched" else None)))
    if unused := (export.get("rotation") or {}).get("unused_keys"):
        parts.append(("warnings", Said(f"rotation_corrections without a part, so no rotation was changed by them: {', '.join(unused)} "
                                       "(a key is an LCSC number, MPN or footprint-name pattern, not a reference)",
                                       owner=f"given rotation corrections without a part, so they changed nothing: {', '.join(unused)}",
                                       kind=owner_report.CHANGE)))
    if unused := (export.get("position") or {}).get("unused_keys"):
        parts.append(("warnings", Said(f"position_offsets without a part: {', '.join(unused)}", owner=f"given positions without a part: {', '.join(unused)}", kind=owner_report.CHANGE)))
    return _judged(parts, export=export)


def _collected(export: dict[str, Any]) -> dict[str, Any]:
    """``collect`` over copies of the files ``export`` names, and only them."""
    with tempfile.TemporaryDirectory(prefix="boardproof-exported-") as scratch:
        for key in ("gerbers", "bom", "placement"):
            if export.get(key):
                shutil.copy2(export[key], Path(scratch) / Path(export[key]).name)
        return collect(Path(scratch))


def _part_review(board: Any, export: dict[str, Any], detail: bool) -> dict[str, Any]:
    parts, rows = part_review.review(board, export)
    return _judged(parts, **{k: v for name, found in rows.items() for k, v in listing(name, found, detail).items()})


def _just_written(pcb: Path, out: Path) -> dict[str, Any]:
    """The order files of the export that runs this check were written from this board; other order files in the project
    were compared with nothing."""
    found = collect(pcb.parent, pcb.stem)
    places = [p for p in sorted({*_order_file_places(found), *_undecided(found["other"])})
              if not _inside(pcb.parent / p, out)]
    if places or found["problems"]:
        return _item("incomplete", ["files that are or may be order files were found in the project and were not compared "
                                    f"with the board (for example {(places or found['problems'])[0]})"])
    return _item("no_findings", ["the order files were written from this board in this call"])


def _order_files_match(folder: str | None, pcb: Path, export_item: dict[str, Any], fresh: dict[str, Any], declared: str | None,
                       detail: bool, names: dict[str, str] | None = None) -> dict[str, Any]:
    if folder is None:
        found = collect(pcb.parent, pcb.stem)
        places = sorted({*_order_file_places(found), *_undecided(found["other"])})
        if declared and not places and not found["problems"]:
            return _item("not_applicable", [f"declared by the caller: {declared}"])
        if places:
            why = Said(f"files that are or may be order files were found in the project: name their folder in order_files_dir (for example {places[0]})",
                       owner=f"files that are or may be order files were found in the project and were not compared (for example {places[0]})")
        else:
            why = Said("no order_files_dir was given: name the folder of the existing order files, or declare order_files_match in not_applicable when there are none",
                       owner="it is not known where existing order files are, or whether there are any", kind=None if found["problems"] else owner_report.NOT_GIVEN)
        return _item("incomplete", [why, *found["problems"]], **listing("found", places, detail))
    path = Path(folder)
    if not path.is_dir():
        return _item("incomplete", [Said(f"order_files_dir is not a folder: {folder}", owner=f"the folder of existing order files is not a folder: {Path(folder).name}")])
    export = export_item.get("export") or {}
    # a file the export did not write keeps its key as the name, which is then named as missing
    renamed = {Path(export[key]).name if export.get(key) else f"{key} file": old for key, old in (names or {}).items()}
    item = compare_order_files(_once("existing_order_files", lambda: collect(path)), fresh, detail, renamed, export.get("subtract_soldermask"))
    if export_item["state"] == "incomplete":
        item["state"] = worst([item["state"], "incomplete"])
        item["reasons"].append(Said("the fresh order files are not complete (item order_files)", owner="the fresh order files are not complete", level="incomplete"))
    return item


# --------------------------------------------------------------------------- the call


def _inside(path: Path, folder: Path) -> bool:
    """Whether ``path`` is ``folder`` or lies below it, by file identity, so links and letter case do not hide it."""
    resolved = path.resolve()
    return any(p.exists() and p.samefile(folder) for p in (resolved, *resolved.parents)) if folder.exists() else False


def _refusal(pcb: Path, root: Path, out: Path, order_files_dir: str | None, not_applicable: Any, not_decoupling: Any = None,
             order_file_names: Any = None) -> str | None:
    if not pcb.is_file():
        return f"file not found: {pcb}"
    if order_file_names is not None:
        if not (isinstance(order_file_names, dict) and all(
                k in RENAMED and isinstance(v, str) and v.strip() and not re.search(r"[/\\]", v) for k, v in order_file_names.items())):
            return f"order_file_names maps {' or '.join(RENAMED)} to the name of the existing file, without a folder; no other file can be renamed"
        if len(set(order_file_names.values())) != len(order_file_names):
            return "order_file_names gives one file for both the BOM and the placement file"
        if order_file_names and order_files_dir is None:
            return "order_file_names needs order_files_dir, the folder of the existing order files"
    if not_decoupling is not None and not (isinstance(not_decoupling, dict) and all(
            isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in not_decoupling.items())):
        return "not_decoupling maps the reference of a capacitor to what it belongs to, a non-empty text"
    if not_applicable is not None and not (isinstance(not_applicable, dict) and all(
            k in MAY_NOT_APPLY and isinstance(v, str) and v.strip() for k, v in not_applicable.items())):
        return f"not_applicable maps {' or '.join(MAY_NOT_APPLY)} to a non-empty reason; no other item can be left out"
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        return "output_dir must be a new or empty folder: files of an earlier run could be taken for fresh ones"
    for folder in {pcb.parent, pcb.resolve().parent, root.parent, root.resolve().parent}:
        if _inside(out, folder):
            return "output_dir must lie outside the project folder: this check only reads the project"
    if order_files_dir is not None and _inside(out, Path(order_files_dir)):
        return "output_dir must lie outside order_files_dir: the fresh files would be compared with themselves"
    return None


def _shared_tree(pcb: Path, sha: str | None) -> tuple[Any, bool]:
    """``(tree, changed)``: the raw tree the read-only items share (issue 687), and whether the file changed since the call took its
    hash ``sha`` before the first item: true until the bytes read here have that hash, so also when the file cannot be read any more.
    The tree is None then, and when the board cannot be parsed or is newer than the measured versions: each item reads the file
    itself. Without a ``sha`` nothing can be compared, and the call says so."""
    changed = sha is not None
    try:
        data = pcb.read_bytes()
        if hashlib.sha256(data).hexdigest() != sha:
            return None, changed
        changed = False
        tree = write_layer.parse_string(data.decode("utf-8"))
        write_layer.check_file_version(tree, pcb)
        return tree, False
    except Exception:  # noqa: BLE001 - reported by every item that needs the board
        return None, changed


def _snapshot(pcb: Path, root: Path) -> list[tuple[str | None, str | None, str | None, set[str]]]:
    """Of the board's project and, when it lies elsewhere, of the schematic's: the file's hash, the project's hash, the
    project's hash without ``.kicad_prl`` and the names of its ``.kicad_prl`` files."""
    state = gate_state.GateState()
    paths = [pcb] if root.parent.resolve() == pcb.parent.resolve() or not root.is_file() else [pcb, root]
    found = []
    for path in paths:
        taken = state.begin_grading(path)
        views = {name for name, _, _ in gate_state._scan(path.parent).inputs if name.lower().endswith(".kicad_prl")}
        found.append((taken.sha, taken.project_sha, checkpoint._design_hash(path), views))
    return found


def _same_design(before: list[tuple], after: list[tuple]) -> bool:
    """Whether nothing but the content of ``.kicad_prl`` files (KiCad's local view settings, which ``kicad-cli`` creates and
    rewrites) differs between two ``_snapshot`` results. One that is gone counts as a change."""
    return len(before) == len(after) and all(b[0] == a[0] and b[2] == a[2] and b[3] <= a[3] for b, a in zip(before, after, strict=True))


def run_pre_order_check(
    pcb_path: str | Path,
    output_dir: str | Path,
    *,
    parity: str,
    parity_reason: str | None = None,
    baseline_path: str | None = None,
    manufacturer: str = "jlcpcb",
    layer_count: int | None = None,
    copper_weight_oz: float | None = None,
    config_id: str | None = None,
    schematic_path: str | None = None,
    order_files_dir: str | None = None,
    lcsc_overrides: dict[str, str] | None = None,
    rotation_corrections: dict[str, float] | None = None,
    position_offsets: dict[str, list[float]] | None = None,
    subtract_soldermask: bool = False,
    order_file_names: dict[str, str] | None = None,
    power_nets: list[str] | None = None,
    not_applicable: dict[str, str] | None = None,
    not_decoupling: dict[str, str] | None = None,
    time_limit_s: int | None = None,
    detail: bool = False,
    progress: Callable[[str], None] | None = None,
    also_short: bool = False,
    exported: dict[str, Any] | None = None,
    on_step: Callable[[str, Any], None] | None = None,
) -> dict[str, Any]:
    """Run every item once and return them with the worst state on top (see the module docstring). ``also_short`` (the MCP
    tool, with ``detail=True``): the result also holds, under ``_SHORT``, the items formatted with ``detail=False``. The
    checks run once for both (``_once``); comparing the order files and reading file names happens once for each.

    ``exported`` (issue 810, the export's own checks, never a tool parameter): the answer of the export that has just written
    the order files into ``output_dir``. They are the files checked, nothing is exported again, and the folder may be any.
    ``on_step`` receives each finished check, by item name, and the gate's result as ``graded``."""
    from boardproof.toolsets import manufacturing

    if why := kicad_cli.unsupported_in_use():  # issue 875: said first, and nothing is run or written
        return {"order": f"not yet: {why}", "status": "incomplete", "reason": why, "written": False}
    pcb, out = Path(pcb_path), Path(output_dir)
    root = Path(schematic_path) if schematic_path else pcb.with_suffix(".kicad_sch")
    problem = _refusal(pcb, root, out, order_files_dir, not_applicable, not_decoupling, order_file_names) if exported is None else (
        None if pcb.is_file() else f"file not found: {pcb}")
    if problem:
        return {"order": NOT_RUN, "status": "refused", "reason": problem, "written": False}
    declared = not_applicable or {}
    before = _snapshot(pcb, root)

    def step(name: str, value: Any) -> Any:
        if on_step is not None:
            on_step(name, value)
        return value

    graded: dict[str, Any] = {}

    def grade(detail: bool) -> dict[str, Any]:
        graded.update(_once("gate", lambda: gate.verify_board(
            pcb, parity=parity, parity_reason=parity_reason, baseline_path=baseline_path, progress=progress, time_limit_s=time_limit_s)))
        return _with(_board_gate(graded, detail), _once("parity", lambda: _parity_part(pcb, root, parity, parity_reason)))

    record = _RAN.set({} if also_short else None)
    try:
        board_gate = _guarded(lambda: grade(detail))  # first: a change during it is caught by what is read after it
        step("graded", graded)
        step("board_gate", board_gate)
        export: dict[str, Any] = {}

        def build() -> dict[str, Any]:
            export.update(manufacturing.export_manufacturing_package(
                pcb, out, schematic_path=root if schematic_path else None, manufacturer=manufacturer,
                lcsc_overrides=lcsc_overrides, rotation_corrections=rotation_corrections,
                position_offsets=position_offsets, subtract_soldermask=subtract_soldermask))
            return _order_files(export, collect(out))

        def take() -> dict[str, Any]:  # the files of the export that called, and no other file of its folder
            export.update(exported or {})
            return _order_files(export, _collected(export))

        order_files = step("order_files", _guarded(build if exported is None else take))
        fresh = collect(out) if exported is None else _collected(export)

        # Read after the gate and the export, which read the file themselves, and only shared when it holds the bytes hashed in ``before``.
        # The items only read it. Anything else is a change during the run, also when the file is put back before ``after``.
        board, changed = _shared_tree(pcb, before[0][0])

        def own_board() -> Any:
            return write_layer.load(pcb) if board is None else board

        def choice() -> tuple:
            return _fab_choice(own_board(), layer_count, copper_weight_oz, config_id, manufacturer=manufacturer)

        def revision(detail: bool) -> dict[str, Any]:
            names = sorted(p.name for p in pcb.parent.iterdir() if p.is_file())
            names += fresh["names"] + (collect(Path(order_files_dir))["names"] if order_files_dir else [])
            return _revision(pcb, own_board(), root, names, detail)

        def build_items(detail: bool, gate_item: dict[str, Any]) -> dict[str, Any]:
            return {
                "board_gate": gate_item,
                "schematic_check": step("schematic_check", _guarded(lambda: _schematic_check(root, declared.get("schematic_check"), detail, (pcb, board)))),
                "vias_in_pads": step("vias_in_pads", _guarded(lambda: _vias_in_pads(pcb, manufacturer, choice, detail, board, declared.get("vias_in_pads")))),
                "bom_fields": step("bom_fields", _guarded(lambda: _bom_fields(pcb, root, export, detail, board))),
                "silkscreen_minimums": step("silkscreen_minimums", _guarded(lambda: _silkscreen(pcb, manufacturer, choice, detail, board))),
                "decoupling_distance": step("decoupling_distance", _guarded(lambda: _decoupling(pcb, power_nets, declared.get("decoupling_distance"), not_decoupling, detail, board))),
                "copper_to_edge": step("copper_to_edge", _guarded(lambda: _copper_to_edge(pcb, manufacturer, choice, graded, detail, board))),
                "fab_limits": step("fab_limits", _guarded(lambda: _fab_limits(pcb, manufacturer, choice, board))),
                "revision_marking": step("revision_marking", _guarded(lambda: revision(detail))),
                "order_files": order_files,
                "order_files_match": step("order_files_match", _guarded(lambda: _order_files_match(
                    order_files_dir, pcb, order_files, fresh, declared.get("order_files_match"), detail, order_file_names)
                    if exported is None else _just_written(pcb, out))),
                "part_review": step("part_review", _guarded(lambda: _part_review(own_board(), export, detail))),
                "polarity": step("polarity", _guarded(lambda: _judged(**polarity_check.item(own_board(), detail)))),
            }

        short = build_items(False, _guarded(lambda: grade(False))) if also_short else {}
        items = build_items(detail, board_gate)
    finally:
        _RAN.reset(record)
    after = _snapshot(pcb, root)
    same = _same_design(before, after)
    unchanged = not changed and same and all(None not in taken for taken in [*before, *after])
    if not unchanged:
        why = ("the project's files changed during the run: the items may describe different boards, run it again" if changed or not same
               else "the project's files could not be hashed, so a change during the run would go unseen")
        for item in {id(i): i for i in [*items.values(), *short.values()]}.values():  # order_files is one dict in both
            item["state"] = worst([item["state"], "incomplete"])
            item["reasons"].insert(0, Said(why, kind=owner_report.OPEN))
    states = {name: item["state"] for name, item in items.items()}
    order, less, not_known = _order(items, graded.get("verdict"))
    result: dict[str, Any] = {
        "order": order,
        "small_or_to_judge": less,
        "not_known": not_known,
        "status": worst(list(states.values())),
        owner_report.KEY: _guarded_owner(graded, items, pcb, manufacturer, layer_count, copper_weight_oz, config_id, board),
        "states": states,
        "copper_weight": _copper_said(own_board, manufacturer, layer_count, copper_weight_oz, config_id),
        "output_dir": str(out),
        "items": items,
        "not_checked": list(NOT_CHECKED),
    }
    if also_short:
        result[_SHORT] = short
    if unchanged and graded.get("verdict"):  # popped by gate_state.attach_gate_field, which records the run
        result[gate_state.GRADED_KEY] = {"pcb_path": str(pcb_path), "verdict": graded["verdict"], "sha": after[0][0], "project_sha": after[0][1]}
    return result


def _guarded_owner(graded: dict, items: dict, pcb: Path, manufacturer: str, layer_count: int | None,
                   copper_weight_oz: float | None, config_id: str | None, board: Any) -> dict[str, Any]:
    try:
        return owner_report.for_pre_order(
            graded, items, pcb, manufacturer, lambda root: _fab_choice(root, layer_count, copper_weight_oz, config_id, manufacturer=manufacturer), board)
    except Exception as exc:  # noqa: BLE001 - said, never at the cost of the items
        return owner_report.pre_order_section([f"The list of what the owner has to be told could not be made ({type(exc).__name__}): "
                                               "read the items before the board is ordered."])


def tool_answer(complete: dict[str, Any], *, detail: bool, project: Path) -> dict[str, Any]:
    """The answer of the MCP tool, from the result of ``run_pre_order_check(detail=True, also_short=True)`` with every field
    of the tool layer on it, within the size limit (``output_detail.limited``, issue 792)."""
    if "items" not in complete:  # a refusal
        return complete
    short = complete.get(_SHORT)
    complete = {k: v for k, v in complete.items() if k != _SHORT}
    view = complete if short is None else {**complete, "items": short}
    answer = output_detail.limited(complete, view, detail=detail, project=project)
    if not detail:  # after the size guard, which would take the reasons left out here for a cut; its file keeps them all
        answer = {**answer, "items": _listed_once(answer["items"])}
    return answer
