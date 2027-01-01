"""Verification toolset: DRC/ERC and geometric collision checks.

This is the core "geometry over vision" feedback surface described in
docs/ARCHITECTURE.md — structured, JSON-serializable results an agent can
reason over directly, never a rendered image the agent has to interpret.

Two distinct engines, used for different purposes -- kept explicit after
a mislabeling bug (archived backlog P1-14, independent review, 2026-09-02) where
a placement-only checker was exposed as `pcb_run_drc`, letting a clean
result be misread as a full DRC pass:
- ``pcb_run_drc``/``sch_run_erc`` — single runs of KiCad's own checks, via
  real ``kicad-cli`` (``boardproof.kicad_cli``). Use these to list what is
  wrong; they are not the acceptance gate. Only ``verify_board`` decides
  whether a board passes.
- ``pcb_check_placement``/``pcb_check_collisions``/
  ``pcb_validate_proposed_placements`` — a fast placement-geometry check on the
  project's own readers (``placement_conflicts``, ``placement_edge``). Useful as a quick check right after
  moving/placing footprints, NOT a substitute for `pcb_run_drc`.

Every tool here follows the "evidence-gated verdicts" principle: a check
that could not run to completion reports ``{"status": "incomplete", ...}``
rather than raising past the tool boundary or looking like a clean pass.

Design-rule sourcing (archived backlog P1-18 + P1-21, 2026-09-04)
-----------------------------------------------------------
The placement-geometry tools used to check against hardcoded literals
(``clearance_mm=0.2`` ...), so a clean result was clean against numbers
nobody involved in the design had chosen. They now resolve every rule with
an explicit, reported precedence:

    explicit argument > the board's own rules > manufacturer capability
    floor > this project's built-in fallback

and every returned number carries a ``source`` label. The precedence is not
arbitrary: **the board's own rules are authoritative for what KiCad checks**
(DRC measures the design against its netclasses / project constraints /
``.kicad_dru``), while **a manufacturer profile is a capability floor** —
what the fab can physically build. A design can be perfectly DRC-clean
against its own rules and still be unmanufacturable at a given fab, so the
two are reported side by side and never merged into one verdict. Passing
``manufacturer=`` also runs that floor comparison, surfaced as
``manufacturability`` alongside the check's own result.
"""

from __future__ import annotations

import dataclasses
import enum
import functools
import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context, MCPServer

from kicad_tools.placement import DesignRules, DRCViolation, PlacementCollision
from kicad_tools.placement.conflict import ConflictSeverity, ConflictType

from boardproof import board_frame, board_rules, dru, rule_files, write_layer
from boardproof import drc_summary, list_answer, muted_checks, passive_distance, placement_conflicts, placement_edge, placement_quality, progress
from boardproof import copper_edge, erc_groups, erc_sheets, kicad_cli, net_propagation, placement_anchor, raw_geometry, sense_pairs, sheet_tree, silk_overlap
from boardproof.manufacturing_profiles.compare import check_config_layers, copper_weight
from boardproof.manufacturing_profiles.eurocircuits import COPPER_OZ
from boardproof.manufacturing_profiles.eurocircuits_class import derive_eurocircuits_class
from boardproof.manufacturing_profiles import (
    UnknownManufacturerError,
    UnsupportedConfigurationError,
    compare_to_profile,
    get_profile,
    list_profiles,
    read_board_design_rules,
    read_board_project_rules,
    resolve_check_rules,
)

# The findings of pcb_check_collisions: two things meet, on each other or at the board edge. The edge connector rule is a
# hint about one footprint, not a collision.
_COLLISION_TYPES = {
    "pad_clearance",
    "courtyard_overlap",
    "edge_clearance",
    "hole_to_hole",
    "off_board",
}

# The DRC checks whose findings these tools answer in their own way; one that the project ignores is named.
_KICAD_RULES = ("clearance", "shorting_items", "hole_clearance", "hole_to_hole", "courtyards_overlap", "pth_inside_courtyard",
                "npth_inside_courtyard", "copper_edge_clearance", "silk_over_copper", "silk_overlap", "silk_edge_clearance")


def _kicad_ignores(path: Path) -> dict:
    """``kicad_ignores``: which of ``_KICAD_RULES`` the project sets to ignore, so KiCad's DRC does not report them."""
    try:
        data = muted_checks._project_json(path.with_suffix(".kicad_pro"))
        severities = muted_checks._section(data, "board", "design_settings", "rule_severities")
    except Exception as exc:  # noqa: BLE001 - unknown, never assumed
        return {"kicad_ignores": [], "kicad_ignores_note": f"the .kicad_pro could not be read: {exc}"}
    return {"kicad_ignores": [k for k in _KICAD_RULES if severities.get(k) == "ignore"]}


def _verdict(doubt: str | None, unread: list[str], result: dict, full: bool = True, parts: list[str] | None = None) -> dict:
    """``result`` as it is where everything was checked; else incomplete, with the reasons (issues 838, 893). A verdict
    field (``passed``, ``is_valid``) stays false where the checks found something, null where they did not. ``unread``:
    what the pair rules could not prove; ``parts``: the parts of the answer that are not complete."""
    out = {**result, "not_read_count": len(unread), "not_read": unread[: None if full else FINDINGS_CAP]}
    if doubt is None and not unread and not parts:
        return out
    reasons = []
    out["status"] = "incomplete"
    if doubt is not None:
        out["not_checked"] = [t.value for t in placement_edge.EDGE_TYPES]
        reasons.append(f"the board edge was not checked: {doubt}")
    if unread:
        reasons.append(f"{len(unread)} item(s) could not be checked, named in not_read, the first: {unread[0]}")
    if parts:
        reasons.append(f"not complete: {', '.join(parts)} (each says why)")
    if doubt is not None or unread:
        out.update({k: None if result[k] else False for k in ("passed", "is_valid") if k in result})
    out["reason"] = ". ".join(reasons) + ". The results of the other checks stand."
    return out


def _origin(board: Any, root: Any) -> tuple:
    """The page point of board-local (0, 0): the raw outline's where it is proven (``frame`` then says so), else the
    loaded board's, the frame these tools have always answered in."""
    return tuple(board_frame.fields(root, board_frame.LOCATION)["origin_mm"] or board.board_origin)


def _conflicts(board: Any, root: Any, resolved: dict) -> tuple[list, list, str | None, list[str]]:
    """``(conflicts, hints, edge_doubt, unread)`` of the board's raw tree ``root`` at the resolved rules."""
    rules = resolved["rules"]
    names = placement_anchor.namesakes(root)

    def name_of(node: Any, reference: str) -> str:
        if (which := names.get(id(node))) is None:
            return reference
        named = _Named(reference)
        named.which = which
        return named

    origin = _origin(board, root)
    found, doubt, unread = placement_edge.conflicts(root, DesignRules(
        min_pad_clearance=rules["clearance_mm"], courtyard_margin=rules["courtyard_margin_mm"],
        min_edge_clearance=rules["edge_clearance_mm"], min_hole_to_hole=rules["hole_to_hole_mm"]),
        origin, distances=resolved["distances"], name_of=name_of)
    distances = resolved["distances"]  # the classes matter where pads are held to them or a rule may read them
    if (distances.data is not None and (distances.classes or distances.pending)
            and any(not c.is_atom and c.name == "net_class" for c in root.children)):
        unread.append("the board file carries its own net class, which KiCad applies in place of the project's: its "
                      "clearances are not read")
    hint = [c for c in found if c.severity == ConflictSeverity.INFO]
    return [c for c in found if c.severity != ConflictSeverity.INFO], hint, doubt, unread


def _not_used(resolved: dict) -> dict:
    return {k: v for k, v in resolved.items() if k == "board_clearances_not_used"}


def _hints(hints: list) -> list[dict]:
    return [_with_which(_to_jsonable(DRCViolation.from_conflict(c))) for c in hints]


def _run_checks(board: Any, resolved: dict) -> tuple[dict, str | None, list[str]]:
    """What ``PCB.run_drc`` answers, from ``placement_edge``, the edge doubt and what could not be read."""
    found, hints, doubt, unread = _conflicts(board, board._sexp, resolved)
    kinds = [c.type for c in found]
    return {
        "passed": not found,
        "violation_count": len(found),
        "clearance_count": kinds.count(ConflictType.PAD_CLEARANCE),
        "courtyard_count": kinds.count(ConflictType.COURTYARD_OVERLAP),
        "edge_clearance_count": kinds.count(ConflictType.EDGE_CLEARANCE),
        "hole_to_hole_count": kinds.count(ConflictType.HOLE_TO_HOLE),
        "violations": [_to_jsonable(DRCViolation.from_conflict(c)) for c in found],
        "hints": _hints(hints),
    }, doubt, unread


# Issue 354: listed findings and groups per call unless detail=true (one 233-footprint board gave
# 2079 findings and about 735,000 characters).
FINDINGS_CAP = 50


class _Named(str):
    """The reference of one of several footprints that share it, with what ``which`` says of that footprint (issue 612).
    kicad_tools copies a footprint's reference into its findings, and as text this is the reference itself, so the check
    runs as before and each finding still knows its footprints."""

    which: dict


def _name_namesakes(board: Any) -> None:
    """Give every footprint of the loaded ``board`` that shares its reference a ``_Named`` one (in memory only). The raw node
    of each comes from the file order (``align_raw``): of two footprints that share a uuid kicad_tools links only the last to its node."""
    if not (namesakes := placement_anchor.namesakes(board._sexp)):
        return
    raws = [n for n in board._sexp.children if not n.is_atom and n.name == "footprint"]
    for fp, node in zip(board.footprints, raw_geometry.align_raw(list(board.footprints), raws, "footprint"), strict=True):
        if (which := namesakes.get(id(node))) is not None:
            fp.reference = _Named(fp.reference)
            fp.reference.which = which


def _key(reference: Any) -> tuple[str, int]:
    """The footprint a finding names: its reference and its number among those that share it."""
    return (str(reference), reference.which["copy"]) if isinstance(reference, _Named) else (reference, 1)


def _which(references: Any) -> dict:
    found = [r.which for r in references if isinstance(r, _Named)]
    return {"which": found} if found else {}


def _with_which(finding: dict) -> dict:
    """The finding with plain references, and ``which`` for those that several footprints share."""
    plain = {k: [str(r) if isinstance(r, _Named) else r for r in v] if k == "components" else str(v) if isinstance(v, _Named) else v
             for k, v in finding.items()}
    return plain | _which([*(finding.get("components") or []), finding.get("ref1"), finding.get("ref2")])


def _bounded_findings(findings: list[dict], key: str, detail: bool) -> dict:
    """Counts by kind, groups by kind and footprint pair (largest first), then the findings,
    each list capped at FINDINGS_CAP unless ``detail``. Footprints that share a reference are separate pairs."""
    by_kind: dict[str, int] = {}
    pairs: dict[tuple, int] = {}
    named: dict[tuple, list] = {}
    for f in findings:
        by_kind[f["type"]] = by_kind.get(f["type"], 0) + 1
        names = sorted(f.get("components") or [], key=_key)
        k = (f["type"], tuple(_key(r) for r in names))
        pairs[k] = pairs.get(k, 0) + 1
        named[k] = names
    groups = [{"type": k[0], "components": [str(r) for r in named[k]], "count": n, **_which(named[k])}
              for k, n in sorted(pairs.items(), key=lambda kv: -kv[1])]
    cap = None if detail else FINDINGS_CAP
    return {
        "counts_by_kind": by_kind,
        "group_count": len(groups),
        "listed_count": len(findings[:cap]),
        "truncated": len(findings[:cap]) < len(findings) or len(groups[:cap]) < len(groups),
        "groups": groups[:cap],
        key: [_with_which(f) for f in findings[:cap]],
    }


def _check_board_rules(board: dict) -> dict:
    """The board rules a whole-board check may use (issue 354): the board setup, the Default net
    class and custom rules without a condition or layer. A conditioned custom rule applies only
    where its condition matches, so its value never becomes the board-wide limit."""
    from boardproof.manufacturing_profiles.board_rules import _NETCLASS_KEYS, resolve_effective_rules

    default = [
        {raw: nc[canon] for raw, canon in _NETCLASS_KEYS.items() if canon in nc} | {"name": "Default"}
        for nc in board.get("netclasses") or [] if nc.get("name") == "Default"
    ]
    custom = [r for r in board.get("custom_rules") or [] if not r.get("condition") and not r.get("layer")]
    effective = resolve_effective_rules(board.get("project_rules_raw") or {}, default, custom)
    default_clear = (default[0].get("clearance") if default else None) or 0.0
    not_applied = [
        {"source": "board_custom_rule", "name": r.get("name"), "kind": r.get("constraint_type"),
         "value_mm": r.get("min_mm"), **{k: r[k] for k in ("condition", "condition_not_read") if r.get(k)},
         "reason": "condition or layer limits it; not checked board-wide"}
        for r in board.get("custom_rules") or [] if r.get("condition") or r.get("layer")
    ] + [
        {"source": "board_netclass", "name": nc.get("name"), "kind": "clearance",
         "value_mm": nc["clearance_mm"], "reason": "larger than Default; its nets are checked at the board-wide value"}
        for nc in board.get("netclasses") or []
        if nc.get("name") != "Default" and (nc.get("clearance_mm") or 0.0) > default_clear
    ]
    return {"effective_rules": {name: r.to_dict() for name, r in effective.items()}, "not_applied": not_applied}


def _footprint_nets(board: Any, pcb_path: Path) -> dict[tuple[str, int], set[dru.NetCtx]]:
    """Per footprint (``_key``), the nets of its pads as a rule condition sees them. Empty when the project's net classes cannot be read or KiCad is not shown to apply them as written, so every finding counts as unknown."""
    try:
        data, why = rule_files.load_clearances(pcb_path.with_suffix(".kicad_pro"))
        if data is None:
            raise ValueError(why)
        # kicad_tools names the board edge "board_outline" or "<side>_edge" in a finding; edge items have no net
        edge = {dru.NetCtx("", tuple(board_rules._netclass_chain(data, "")))}
        out: dict[tuple[str, int], set[dru.NetCtx]] = {(n, 1): set(edge) for n in ("board_outline", "top_edge", "bottom_edge", "left_edge", "right_edge")}
        for fp in board.footprints:
            out.setdefault(_key(fp.reference), set()).update(
                # a pad with no net is net "" to a condition; an item-type condition still reads None
                dru.NetCtx(p.net_name or "", tuple(board_rules._netclass_chain(data, p.net_name or "")))
                for p in fp.pads
            )
        return out
    except Exception:  # noqa: BLE001 - unknown nets fail closed
        return {}


def _may_touch(condition: str | None, refs: list, nets: dict[tuple[str, int], set[dru.NetCtx]]) -> bool:
    """Whether a conditioned rule may apply to a finding between the footprints ``refs`` (issue 376).
    Findings name footprints, not items, so every pad net pair of the two footprints is tried."""
    sides = [nets.get(_key(ref)) for ref in refs]
    if len(sides) != 2 or any(not s for s in sides):
        return True  # nets unknown (no such footprint, the board edge, unreadable project) or no pads: fail closed
    return any(dru.matches(condition, a, b) is not False for a in sides[0] for b in sides[1])


# Issue 387: the custom-rule constraint types that can change a finding of each kind. A kind not
# listed here (off_board, anything new) and a rule without a known type are touched by every rule.
_CHANGED_BY = {
    "pad_clearance": {"clearance", "hole_clearance"},
    "courtyard_overlap": {"courtyard_clearance"},
    "edge_clearance": {"edge_clearance"},
    "hole_to_hole": {"hole_to_hole"},
}
# KiCad tests a courtyard rule on footprints: their net fields are undefined (libeval reads both == and
# != on an undefined value as false) and hasNetclass gives 0, so the pad nets tried here are not what
# KiCad sees; such a rule is listed as may-change (an over-approximation).
_NET_FIELD = re.compile(r"\b[AB]\.(?:Net|hasNetclass\b)", re.IGNORECASE)


def _rule_may_change(rule: dict, finding: dict, refs: list, nets: dict[tuple[str, int], set[dru.NetCtx]]) -> bool:
    kinds = _CHANGED_BY.get(finding.get("type"))
    ctype = rule.get("constraint_type")
    if kinds is not None and ctype and ctype not in kinds:
        return False
    if rule.get("layer"):
        return True
    if ctype == "courtyard_clearance" and _NET_FIELD.search(rule.get("condition") or ""):
        return True  # undefined net fields or hasNetclass: fail closed
    return _may_touch(rule.get("condition"), refs, nets)


def _split_rule_dependent(
    findings: list[dict], refs_of: Any, conditioned: list[dict], board: Any, pcb_path: Path
) -> tuple[list[dict], list[dict]]:
    """Split findings into plain ones and those a conditioned or layer custom rule the check did not
    apply may change; each of the latter names those rules in ``may_be_overridden_by``."""
    if not conditioned or not findings:
        return findings, []
    nets = _footprint_nets(board, pcb_path)
    plain: list[dict] = []
    dependent: list[dict] = []
    for f in findings:
        names = list(dict.fromkeys(
            r.get("name") for r in conditioned if _rule_may_change(r, f, refs_of(f), nets)
        ))
        (dependent.append({**f, "may_be_overridden_by": names}) if names else plain.append(f))
    return plain, dependent


def _to_jsonable(value: Any) -> Any:
    """Recursively convert kicad_tools result objects into JSON-safe values.

    Handles dataclasses, enums, and simple x/y point-like objects
    generically rather than hardcoding every kicad_tools result shape,
    since that shape isn't part of any stable public contract.
    """
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, (list, tuple, set)):
        return [_to_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    if hasattr(value, "x") and hasattr(value, "y") and not isinstance(value, (str, bytes)):
        return {"x": value.x, "y": value.y}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _erc_sheet_check(path: Path, raw: Any, listed: list[dict]) -> tuple[dict, dict | None]:
    """Issue 460: which sheet holds each finding's item (``erc_sheets``). Returns the tool-level summary and the
    resolution, or None for the resolution when the check could not run: the list is then left as kicad-cli
    reported it and the summary says why. Never raises, never hides the flat list."""
    findings, reason = erc_groups.misalignment(raw, listed)
    if findings is None:
        return {"status": "unavailable", "reason": reason}, None
    try:
        resolution = erc_sheets.resolve(sheet_tree.walk(path), raw)
    except Exception as exc:  # noqa: BLE001 - a failed check leaves kicad-cli's sheets, stated as unavailable
        return {"status": "unavailable", "reason": f"the sheet check failed: {exc}"}, None
    return erc_sheets.summary(resolution), (resolution if resolution["status"] == "ok" else None)


def _erc_grouping(raw: Any, listed: list[dict], sheets: list[str] | None = None) -> dict:
    try:
        return erc_groups.grouping_for(raw, listed, sheets)
    except Exception as exc:  # noqa: BLE001 - a grouping failure never hides the flat list
        return erc_groups.unavailable(f"grouping failed: {exc}", len(listed))


def _silk_overlaps(path: Path, root: Any = None) -> dict:
    """Silk-to-silk pre-check at the board setup ``min_silk_clearance`` (KiCad's default 0 when unset)."""
    out = _at_silk_clearance(path, functools.partial(silk_overlap.find_overlaps, root=root), "overlaps")
    if "clearance_source" in out:
        out["kicad_severity"], out["kicad_severity_note"] = _silk_severity(path)
    return out


def _silk_edge(path: Path, root: Any = None) -> dict:
    """Silk-to-edge pre-check (issue 416): KiCad's silk_edge_clearance uses the same silk clearance constraint."""
    return _at_silk_clearance(path, functools.partial(silk_overlap.find_edge_clearance, root=root), "findings")


def _at_silk_clearance(path: Path, check: Any, listed: str) -> dict:
    try:
        board = read_board_project_rules(path)
        if board["status"] == "incomplete":
            raise ValueError(board["reason"])
        raw = board.get("project_rules_raw") or {}
        value = raw.get("min_silk_clearance")
        clearance = 0.0 if value is None else float(value)
    except Exception as exc:  # noqa: BLE001 - an unknown limit means no result, never clear
        return {"status": "incomplete", "reason": f"min_silk_clearance could not be read: {exc}",
                listed: [], "not_checked": []}
    out = check(path, clearance)
    out["clearance_source"] = "board setup min_silk_clearance" if value is not None else "KiCad default 0 (not set)"
    return out


def _silk_severity(path: Path) -> tuple[str | None, str]:
    """The project's ``rule_severities.silk_overlap``; None with a note when it is not known."""
    project = path.with_suffix(".kicad_pro")
    if not project.is_file():
        return None, "no .kicad_pro next to the board: the severity KiCad applies is not known"
    try:
        design = json.loads(project.read_text(encoding="utf-8"))["board"]["design_settings"]
        value = design.get("rule_severities", {}).get("silk_overlap")
    except Exception as exc:  # noqa: BLE001 - unknown, never assumed
        return None, f"the .kicad_pro could not be read ({exc}): the severity KiCad applies is not known"
    if value is None:
        # KiCad 10.0 pcbnew/board_design_settings.cpp: m_DRCSeverities[ DRCE_SILK_CLEARANCE ] = RPT_SEVERITY_WARNING
        # (DRCE_SILK_CLEARANCE is the code behind "silk_overlap"; there is no DRCE_OVERLAPPING_SILK in 10.0).
        return None, ("silk_overlap is not set in the .kicad_pro's rule_severities: KiCad's built-in default "
                      "applies, which is warning in KiCad 10.0")
    note = ("KiCad's DRC does not report these" if value == "ignore" else
            f"KiCad's DRC reports these as {value} (except silk outside the board outline, which KiCad skips)")
    return str(value), note


def _silk_over_pads(path: Path, root: Any = None, pending: tuple = ()) -> dict:
    """Silk over a pad's mask opening, at the same clearance as the other silk pre-checks."""
    def check(pcb: Path, clearance: float) -> dict:
        try:
            tree = write_layer.load(pcb) if root is None else root
        except Exception as exc:  # noqa: BLE001 - unreadable means incomplete, never clear
            return {"status": "incomplete", "reason": f"the board could not be read: {exc}", "findings": [], "not_checked": []}
        out = placement_conflicts.silk_over_pads(tree, clearance)
        rules = [r for r in pending if r.kind == "silk_clearance" and r.min_mm is not None and r.min_mm > clearance]
        if not rules or out["status"] == "incomplete":
            return out
        # a silk rule is not applied: the pairs within its distance that are not listed are not checked
        widest = max(rules, key=lambda r: r.min_mm)
        def key(f: dict) -> tuple:
            return f["item"], f["footprint"], f["pad_footprint"], f["pad"]

        listed = {key(f) for f in (*out["findings"], *out["possible"])}
        far = placement_conflicts.silk_over_pads(tree, widest.min_mm)
        near = [{"footprint": f["footprint"], "kind": "silk near a pad", "layer": f["layer"],
                 "reason": f"the custom rule {widest.name!r} (silk_clearance {widest.min_mm:g} mm) may apply to the pad "
                           f"{f['pad'] or '?'} of {f['pad_footprint']}"}
                for f in (*far["findings"], *far["possible"]) if key(f) not in listed]
        return {**out, "not_checked": out["not_checked"] + near, "status": "partial" if near or out["not_checked"] else "complete"}

    return _at_silk_clearance(path, check, "findings")


def _incomplete(reason: str, **extra: Any) -> dict:
    return {"status": "incomplete", "reason": reason, **extra}


_PRECEDENCE_NOTE = (
    "explicit argument > board's own rules (.kicad_pro netclasses/constraints, "
    ".kicad_dru) > manufacturer capability floor > built-in default. The board's "
    "own rules are authoritative for what KiCad's DRC checks; the manufacturer "
    "profile is only a capability floor -- a design can be DRC-clean against its "
    "own rules and still be unmanufacturable at that fab."
)


def _board_rules_summary(board: dict) -> dict:
    """Compact view of a board-rules read, for embedding in a check result."""
    return {
        "status": board.get("status"),
        "project_file": board.get("project_file"),
        "custom_rules_file": board.get("custom_rules_file"),
        "netclass_count": board.get("netclass_count"),
        "custom_rule_count": board.get("custom_rule_count"),
        "effective_rules": board.get("effective_rules"),
        "warnings": board.get("warnings", []),
    }


def _resolve_rules(
    pcb_path: Path,
    explicit: dict[str, float | None],
    manufacturer: str | None,
    layer_count: int | None,
    copper_weight_oz: float | None,
    use_board_rules: bool,
    config_id: str | None = None,
) -> dict:
    """Resolve the rule values a geometry check should run with, with sources.

    Returns either ``{"error": ...}`` (unknown manufacturer / unsupported
    configuration / board rules that are not known -- evidence-gated, never a silent fallback) or a dict with
    ``rules``, ``rules_applied``, ``board_design_rules`` and
    ``manufacturer_profile``.
    """
    board: dict = {}
    if use_board_rules:
        board = read_board_design_rules(pcb_path)
        if board["status"] == "incomplete":
            return {"error": f"the board's own rules are not known: {board['reason']}. use_board_rules=false checks "
                             "against the given, fab and built-in values instead; the board's own minimums, net classes and "
                             "custom rules are then not checked"}

    fab_floor = None
    profile_info = None
    label = None
    if config_id is None:  # the pre-config_id defaults, as before
        layer_count = 2 if layer_count is None else layer_count
        copper_weight_oz = 1.0 if copper_weight_oz is None else copper_weight_oz
    if manufacturer:
        try:
            profile = get_profile(manufacturer)
            if config_id is not None and Path(pcb_path).is_file():
                check_config_layers(write_layer.load(Path(pcb_path)), manufacturer, config_id)
            fab_floor = profile.canonical_floor(layer_count, copper_weight_oz, config_id)
            if config_id is not None:  # echo the chosen config's values, not null (as compare_to_profile)
                chosen = profile.get_rules(layer_count, copper_weight_oz, config_id)
                if layer_count is None:
                    layer_count = profile.config_layer_count(chosen.config_id)
                if copper_weight_oz is None:
                    copper_weight_oz = chosen.copper_weight_oz
        except (UnknownManufacturerError, UnsupportedConfigurationError) as exc:
            return {"error": str(exc)}
        label = profile.id
        profile_info = {
            "manufacturer": profile.id,
            "display_name": profile.display_name,
            "layer_count": layer_count,
            "copper_weight_oz": copper_weight_oz,
            "config_id": config_id,
            "source_url": profile.source_url,
            "source_fetched_date": profile.source_fetched_date,
        }

    check_rules = _check_board_rules(board) if board else None
    for row in check_rules["not_applied"] if check_rules else []:
        if row["source"] == "board_netclass":  # not a board-wide value: the pair rules read each net's class (issue 893)
            row["reason"] = ("larger than Default: not used, clearance_mm is the value for the whole board"
                             if explicit.get("clearance_mm") is not None else
                             "larger than Default: applied to the pads of its nets, not board-wide")
    distances, note = _distances(pcb_path, board, applied_clearance=explicit.get("clearance_mm"), use=use_board_rules)
    applied = resolve_check_rules(explicit, check_rules, fab_floor, manufacturer_label=label)
    return {
        "distances": dataclasses.replace(distances, clearance=applied["clearance_mm"]["value_mm"]),
        **({"board_clearances_not_used": note} if note else {}),
        "rules": {name: entry["value_mm"] for name, entry in applied.items()},
        "rules_applied": applied,
        "not_applied": check_rules["not_applied"] if check_rules else [],
        "conditioned_rules": [r for r in board.get("custom_rules") or [] if r.get("condition") or r.get("layer")],
        "rule_precedence": _PRECEDENCE_NOTE,
        "board_design_rules": _board_rules_summary(board) if board else None,
        "manufacturer_profile": profile_info,
    }


def _distances(pcb_path: Path, board: dict, applied_clearance: float | None, use: bool) -> tuple[Any, str | None]:
    """The distances between two footprints beyond the board-wide values, and why the board's own are not used. A custom
    rule without condition and layer is applied where the check knows its type; every other distance of a rule is pending:
    a pair closer than it, which the rule may match, makes the answer incomplete (issue 893)."""
    if not use:
        return placement_conflicts.Distances(0.0, 0.25, local=False), "use_board_rules=false: no net class, local clearance or custom rule of the board is used"
    data, why = rule_files.load_clearances(pcb_path.with_suffix(".kicad_pro"))
    custom, problem = rule_files.load_custom(pcb_path.with_suffix(dru.DRU_SUFFIX), unread_conditions=True)
    if problem or (data is None and pcb_path.with_suffix(".kicad_pro").exists()):
        raise ValueError(f"the board's distances are not known: {problem or why}")
    hole = (board.get("project_rules_raw") or {}).get("min_hole_clearance")
    applied: dict[str, list[float]] = {}
    pending = []
    for rule, constraint in custom:
        kind = constraint.kind
        if not (kind.endswith("clearance") or kind in ("creepage", "hole_to_hole")):
            continue
        plain = not rule.condition and not rule.layer and constraint.min_mm is not None
        if plain and kind in ("clearance", "hole_clearance", "courtyard_clearance", "hole_to_hole", "edge_clearance"):
            applied.setdefault(kind, []).append(float(constraint.min_mm))
        elif constraint.min_mm is not None or constraint.unread:
            pending.append(placement_conflicts.Pending(rule.name, kind, constraint.min_mm, rule.condition, rule.layer))
    note = None
    if applied_clearance is not None:
        note = ("clearance_mm is the pad clearance for the whole board: no net class, local clearance or custom copper clearance "
                "rule of the board is used (hole, courtyard, edge and hole-to-hole values of the board still apply)")
        pending = [r for r in pending if r.kind not in placement_conflicts._COPPER_KINDS]
    hole = 0.25 if hole is None else float(hole)
    return placement_conflicts.Distances(
        0.0, max([hole, *applied.get("hole_clearance", [])]), max([0.0, *applied.get("courtyard_clearance", [])]),
        data, "clearance" in applied and applied_clearance is None, tuple(pending), applied_clearance is None,
        applied_clearance is None), note


def _manufacturability(
    pcb_path: Path,
    manufacturer: str | None,
    layer_count: int | None,
    copper_weight_oz: float | None,
    config_id: str | None = None,
) -> dict | None:
    """Fab capability-floor audit for a board, or ``None`` when not requested."""
    if not manufacturer:
        return None
    try:
        basis = None
        if Path(pcb_path).is_file():
            root = write_layer.load(Path(pcb_path))
            layers = raw_geometry.board_copper_layers(root)
            if layers and layer_count is not None and layer_count > len(layers):  # more layers, looser limits (audit 860)
                return {"status": "incomplete", "pcb_path": str(pcb_path),
                        "reason": f"layer_count is {layer_count}, but the board has {len(layers)} copper layers"}
            if layers and layer_count is None and config_id is None:  # the board's own, not an assumed 2 (audit 860)
                layer_count = len(layers)
            copper_weight_oz, basis = copper_weight(root, manufacturer, layer_count, copper_weight_oz, config_id)
        result = compare_to_profile(
            pcb_path, manufacturer, layer_count, copper_weight_oz, config_id=config_id
        )
        return result if basis is None else {**result, "copper_weight_basis": basis}
    except (UnknownManufacturerError, UnsupportedConfigurationError) as exc:
        return {"status": "incomplete", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
        return {"status": "incomplete", "reason": f"manufacturability check failed: {exc}"}


# Measured for pin_rule_baseline (issue 326), the same kind of kicad-cli DRC run, on one machine.
DRC_RUN_MEASURED = (
    "one kicad-cli DRC run without zone refill was measured (for pin_rule_baseline, issue 326, on one machine) "
    "at about 2 s on boards up to 2 MB, 5 to 7 s at 2.5 to 4.7 MB and 65 to 105 s on the 88.7 MB jetson demo "
    "(105 s under load); one 233-footprint, 6-zone board was reported at over 2 minutes, cause not measured; "
    "footprint count alone does not predict it"
)


def board_size(pcb_path: str) -> str:
    """``a 1.2 MB board``, or no size for a path that is not a file (issue 412 review)."""
    path = Path(pcb_path)
    return f"a {path.stat().st_size / 1e6:.1f} MB board" if path.is_file() else "a board of unknown size (not a file)"


def announced_and_timed(ctx: Context | None, plan: str, call: Callable[[], dict]) -> dict:
    """Send ``plan`` once as an MCP progress notification (as verify_board does, issue 323), run ``call``
    and add its measured ``wall_time_s``. A failing notification is recorded, never raised (issue 412)."""
    started = time.monotonic()
    error = None
    if ctx is not None:
        try:
            progress.sender(ctx)(plan)
        except Exception as exc:  # noqa: BLE001 - the notification only reports
            error = f"{type(exc).__name__}: {exc}"
    result = call()
    return {**result, "wall_time_s": round(time.monotonic() - started, 2), "progress": {"plan": plan, "callback_error": error}}


def _eurocircuits_board_class(
    manufacturer: str,
    layer_count: int | None,
    copper_weight_oz: float | None,
    config_id: str | None,
    pcb_path: str,
) -> dict:
    """``get_manufacturer_design_rules`` with a board: the class the board reaches, or why none is given."""
    try:
        profile = get_profile(manufacturer)
    except UnknownManufacturerError as exc:
        return _incomplete(str(exc), available=[p.id for p in list_profiles()])
    if profile.id != "eurocircuits":
        return _incomplete(f"pcb_path derives a class for eurocircuits only, not for {profile.id}")
    if config_id is not None:
        return _incomplete("give pcb_path or config_id, not both: with pcb_path the class comes from the board")
    if layer_count not in (None, 2):
        return _incomplete("only 2-layer boards get a class")
    copper = next((name for name, oz in COPPER_OZ.items() if oz == copper_weight_oz), None)
    if copper is None:
        return _incomplete("with pcb_path, copper_weight_oz is required: 0.5, 1 or 2 (18, 35 or 70 um)")
    found = derive_eurocircuits_class(pcb_path, copper)
    if found["status"] != "complete":
        return _incomplete(found.pop("reason"), **{k: v for k, v in found.items() if k != "status"})
    found.pop("status")
    rules = profile.get_rules(2, copper_weight_oz, found["config_id"]) if found["config_id"] in profile.configs else None
    if rules is None:
        return _incomplete(f"Eurocircuits does not make {found['config_id']}", causes=found["causes"])
    return {
        "status": "complete",
        "id": profile.id,
        "source_url": profile.source_url,
        "source_fetched_date": profile.source_fetched_date,
        "board_class": found,
        "design_rules": rules.to_dict(),
    }


def _listed(tool: str, form: Callable[[bool], dict], pcb_path: Path, detail: bool) -> dict:
    """The answer of a check whose result ``form`` builds with every item (True) or as its short lists (False)."""
    return list_answer.answer(tool, form(True), project=pcb_path.parent, detail=detail is True,
                              view=None if detail is True else form(False))


def _shortened(tool: str, result: dict, pcb_path: str, detail: bool) -> dict:
    """The answer of a check whose function returned ``result`` with every item."""
    return list_answer.answer(tool, result, project=Path(pcb_path).resolve().parent, detail=detail is True)


def build(mcp: MCPServer) -> list[str]:
    """Register the verification toolset. See toolsets/registry.py for the contract."""

    def pcb_run_drc(
        pcb_path: str,
        severity_all: bool = True,
        manufacturer: str | None = None,
        layer_count: int = 2,
        copper_weight_oz: float | None = None,
        config_id: str | None = None,
        detail: bool = False,
        ctx: Context | None = None,
    ) -> dict:
        plan = (
            f"plan: one kicad-cli DRC run without zone refill, and one with it on a scratch copy for the net comparison, on {board_size(pcb_path)}; "
            f"expected duration: not measured for this tool; {DRC_RUN_MEASURED}"
        )
        result = announced_and_timed(ctx, plan, lambda: _pcb_run_drc(
            pcb_path, severity_all, manufacturer, layer_count, copper_weight_oz, config_id,
        ))
        return drc_summary.answer(result, project=Path(pcb_path).parent, detail=detail)

    def _pcb_run_drc(
        pcb_path: str,
        severity_all: bool = True,
        manufacturer: str | None = None,
        layer_count: int = 2,
        copper_weight_oz: float | None = None,
        config_id: str | None = None,
    ) -> dict:
        """Run KiCad's real design rule check on a PCB (via `kicad-cli pcb drc`)
        once and return every violation it reports as structured data.

        A single DRC run: prefer this over asking a human/vision-model to
        look at a rendered image. It runs KiCad's own DRC engine (track
        width, annular ring, unconnected items, shorts, silk-over-pad,
        solder-mask bridge, differential-pair skew, impedance, ...), not
        just placement/courtyard geometry (for a narrower, faster
        placement-only check, see `pcb_check_placement`). It returns the
        unconnected items, but it is NOT the acceptance gate: one run, no
        zone refill, no stability check, no rule pinning, and a count of
        zero here proves nothing. Only `verify_board` may say a board
        passes; the `gate` field on this output shows its last verdict for
        this exact file.

        Fixed 2026-09-02 per archived backlog P1-14 (independent review): this
        tool used to call kicad_tools' PCB.run_drc(), which is actually a
        4-rule placement checker (pad clearance, courtyard, edge,
        hole-to-hole) despite the name — an agent reading a clean result
        from it would reasonably believe the board passed full DRC when
        only placement geometry had been checked. That checker is now
        `pcb_check_placement`; this tool wraps the real `kicad-cli pcb drc`.

        Design rules (archived backlog P1-18): KiCad runs this DRC against the
        BOARD'S OWN rules — its `.kicad_pro` netclasses and constraints plus
        any `.kicad_dru` — which this tool does not and must not change.
        Those rules are reported back under `design_rules` so a caller can
        see exactly what "clean" was clean against, instead of having to
        assume.

        `manufacturer` does NOT alter what KiCad checks. It adds a separate
        `manufacturability` audit comparing the board's effective rules
        against that fab's published capability floor, because the two are
        different claims: a board can be fully DRC-clean against its own
        rules and still be below a fab's process minimums. Relaxing or
        tightening the board's actual rules would mean rewriting its
        `.kicad_pro`, which is a mutation and deliberately out of scope for
        a verification tool that changes no design file. `config_id` picks the fab's rule set
        by name as in `get_manufacturer_design_rules` (required for
        eurocircuits; without it copper_weight_oz defaults to 1.0, in the
        manufacturability part to the heaviest outer copper the board's stackup
        states, or the next heavier weight the fab has figures for, and a given
        weight below the stated one makes that part incomplete).

        Each violation carries `labels`, candidate explanations read by item
        uuid from the raw board, never from the description: `net_tie_bridge`
        (`tied_net`, or `foreign_net`: the other net is not
        proven to be a tied net),
        `undeclared_bridge`, `netless_pad`, or `unknown`. Labels never
        remove, waive or recount a finding.

        Duration: wall_time_s is the measured seconds of this call. Before the
        DRC run one progress notification states the board size and what the
        expected duration is based on; the same line is progress.plan.

        Settings: `lowered_checks` names every check the project or its .kicad_dru puts below KiCad's default
        (KiCad lists no finding of an ignored one), `off_by_default` the checks KiCad leaves off itself,
        `shorts_not_ruled_out` a clearance that can hide a short (only verify_board looks past it). A report or
        settings that cannot be read make status incomplete, with `incomplete_reasons`. `excluded_count` counts the
        findings the user excluded, which are listed and marked excluded; with severity_all=false KiCad leaves
        them out and `excluded_not_listed` is the number of exclusions the project holds (null: not readable).

        Length of the answer: a short result is returned whole. A longer one is shortened and `full_lists.path` names a
        file outside the project that holds the full answer (only the newest 20 are kept); detail=true returns it when it
        fits one answer. Shortened means: long fixed texts and details of the rules and of the fab audit are left out.
        With few findings and no open connection, `violations` stays as it is. Else `violations` and `unconnected_items`
        are not in the answer, which holds `counts` by severity and type of every finding, `serious_findings` (one line
        per finding with its places, errors first, as many as fit), `open_connections_by_net` (the number of open
        connections of each net) and `left_out`, what is not shown; a list of another field that is cut ends with the
        number left out. When the file cannot be written, `full_lists` says why and detail=true returns everything.
        `kicad_list_limit_reached` names the types at which KiCad stops listing, so their counts mean
        at least.

        The DRC judges the nets KiCad gives the copper, not the ones in the file: a pad lying on a via of another
        net shorts them in the file and is not listed. `net_comparison` is the comparison `verify_board` makes (one more
        kicad-cli run, with a zone refill, on a scratch copy): the count and first items whose net differs, each with
        the net in the file, KiCad's net, its place and the copper of another net that meets it. With a difference, or
        when the comparison did not run, the first field is `net_warning` and status is incomplete.

        kicad-cli runs on the project's own file, so it can write <name>.kicad_prl (KiCad's local view settings) beside it.
        """
        path = Path(pcb_path)
        if not path.is_file():
            return _incomplete(f"file not found: {pcb_path}")
        try:
            all_track_errors = True  # recorded below; compare_drc_results checks it (issue 369)
            report = kicad_cli.run_drc(path, severity_all=severity_all, all_track_errors=all_track_errors)
        except Exception as exc:  # noqa: BLE001 - deliberately broad: evidence-gated verdict
            return _incomplete(f"DRC could not complete: {exc}")
        violations = report.get("violations", [])
        unconnected = report.get("unconnected_items", [])

        board = read_board_design_rules(path)
        manufacturability = _manufacturability(path, manufacturer, layer_count, copper_weight_oz, config_id)
        from boardproof import drc_compare, drc_labels, muted_checks

        settings = muted_checks.drc_settings(path, report, path.read_text(encoding="utf-8", errors="replace"))
        excluded = muted_checks.excluded_findings(path, "pcb", report, severity_all)
        labelled, labels_error = drc_labels.label_findings(path, violations)
        design_rules = _board_rules_summary(board)
        design_rules["rules_digest"] = drc_compare.rules_digest(path, report)
        comparison = net_propagation.board_check(path)
        unproven = net_propagation.warning_fields(comparison, "0 violations")
        result = {
            **({"net_warning": unproven["net_warning"]} if unproven else {}),
            "status": "incomplete" if unproven or "incomplete_reasons" in settings else "complete",
            "net_comparison": comparison,
            **settings,
            **excluded,
            "severity_all": severity_all,
            "all_track_errors": all_track_errors,
            "kicad_version": report.get("kicad_version"),
            "violation_count": len(violations),
            "violations": labelled,
            "labels_error": labels_error,
            "labels_note": drc_labels.NOTE,
            "unconnected_count": len(unconnected),
            "unconnected_items": unconnected,
            "schematic_parity": report.get("schematic_parity", []),
            "checked_against": (
                "the board's own rules, as loaded by kicad-cli from the sibling "
                ".kicad_pro / .kicad_dru -- see design_rules for what those are"
            ),
            "design_rules": design_rules,
            **({"design_rules_not_known": f"{board['reason']}. The findings are KiCad's own and all listed; which rules it "
                                          "applied is not known, so a rule may be missing from this run"}
               if board["status"] == "incomplete" else {}),
            "rule_precedence": _PRECEDENCE_NOTE,
            "not_the_gate": (
                "This is a single DRC run and is not the acceptance gate. "
                "Call verify_board for the verdict; only its PASS certifies the board."
            ),
        }
        if manufacturability is not None:
            result["manufacturability"] = manufacturability
        return result

    def pcb_check_placement(
        pcb_path: str,
        clearance_mm: float | None = None,
        courtyard_margin_mm: float | None = None,
        edge_clearance_mm: float | None = None,
        hole_to_hole_mm: float | None = None,
        manufacturer: str | None = None,
        layer_count: int | None = None,
        copper_weight_oz: float | None = None,
        use_board_rules: bool = True,
        config_id: str | None = None,
        detail: bool = False,
    ) -> dict:
        """Check footprint placement geometry only (pad clearance, courtyard
        overlap, edge clearance, hole-to-hole) — NOT a full DRC.

        Compared between footprints, from the file's own shapes: pads with
        their turn and custom outline against pads of another net (and against
        holes without copper); courtyard outlines, front against front and back
        against back; a drilled hole inside another footprint's courtyard on
        either side (`courtyard_overlap`); drill holes against each other. A
        footprint without courtyard artwork, which KiCad's courtyard rules skip,
        counts as the box of its pads on its side, grown by the courtyard margin.
        Distances between two footprints: two pads keep the larger of the
        board-wide clearance, their nets' class clearances and their local
        clearance; the two nets of a differential pair keep the class's pair gap
        where KiCad takes it; an unconditioned `clearance` rule replaces the
        other net classes' values and the pair gaps, and never lowers the
        board-wide value. Every drilled hole keeps the hole clearance
        (`min_hole_clearance` and unconditioned `hole_clearance` rules, 0.25 mm
        where unset or with `use_board_rules=False`) from copper of another net. An explicit `clearance_mm`, or
        `use_board_rules=False`, leaves classes and local clearances out, and
        `board_clearances_not_used` says so. A custom distance rule with a
        condition or layer (or of a type not applied here, such as
        physical_clearance, which KiCad also reads as mechanical_clearance, or
        creepage) is not applied: a pair closer than its
        distance that it may match is listed in `not_read` with the rule.

        Not compared: tracks, vias, zones, board-level drawings. What cannot be
        read or is not proven (an open courtyard, a pad outline known only as a
        box, a net class that is not resolved, anything else a footprint has on
        copper, unless its outline is clear of every other footprint's pads and
        holes) is listed in `not_read`: `status` is then `incomplete` and
        `passed` never true.
        `kicad_ignores` names the DRC checks of these kinds that the project
        sets to ignore, so `pcb_run_drc` does not report them.

        `placement_quality` is a warning that changes no verdict: supply pins
        without a capacitor within 3 mm (worst three capacitors), passives over
        10 mm from the pin they serve (worst three), what was not checked, and
        the tools with the full lists. Its `status` `incomplete` means that
        something was not checked.

        Narrower and faster than `pcb_run_drc`: useful as a quick check
        immediately after moving/placing footprints, before routing exists
        to check. Does not catch routing, connectivity, or manufacturing
        rule violations (unconnected nets, track width, annular ring,
        etc.) — use `pcb_run_drc` to list those. A clean result here says
        nothing about whether the board is finished: that verdict belongs
        to `verify_board` alone (see the `gate` field on this output).

        Rule sourcing (archived backlog P1-18): the four dimensions default to
        `None`, meaning "resolve them". Precedence is explicit argument >
        the board's own rules (`.kicad_pro` netclasses/constraints and
        `.kicad_dru`) > the `manufacturer` profile's capability floor >
        this project's built-in fallback. The value AND its source for
        every dimension come back in `rules_applied`, so an agent can
        always tell whether `0.2` was the designer's netclass, a fab
        minimum, or a fallback literal. A board value of `0.0` counts as
        unspecified (KiCad writes that for constraints never set), not as
        "no limit". The board's own value comes from the board setup, the
        Default net class and `.kicad_dru` rules without a condition or
        layer; a conditioned custom rule never sets the board-wide limit.

        The edge connector rule guesses from the reference letter: its rows are
        in `hints`, not in `violations`, and change neither `passed` nor a count.

        The edge rules (edge_clearance, off_board, edge_connector_placement)
        are judged against the board's area read from Edge.Cuts (arcs,
        cut-outs, several pieces), comparing each footprint's courtyard and
        pad boxes; a footprint with neither is not measured. Where there is
        no such area (no outline, one that does not close or crosses itself,
        a bezier curve) `status` is
        `incomplete` with `reason` and `not_checked`, no edge finding is
        listed, and `passed` is never true (false with another finding,
        else null); the other checks' results stand.

        Output: `violation_count` and `counts_by_kind` count every finding outside `rule_dependent`;
        `groups` (by kind and footprint pair, largest first) and `violations`
        hold every finding of a short result (see Length of the answer). Where several footprints share a reference (or have none),
        `which` tells the ones meant apart: `copy` (number among them in file
        order), `copies`, `uuid` and `at_page_mm`; each pair of footprints is
        a group of its own. `not_applied` names the conditioned or layer custom rules
        and the net classes with a larger clearance than Default that the
        board-wide limits leave out. A finding such a custom rule may change
        (its condition may hold for the nets of the two footprints' pads, it
        names an item type or layer this check cannot read, the nets are
        unknown, the rule has a layer, or it is a courtyard rule whose condition
        reads a net field or calls hasNetclass, which KiCad cannot evaluate on a
        footprint, so it is treated as may-change though KiCad may never apply
        it to footprints), and
        whose constraint type can change that kind (pad_clearance: clearance,
        hole_clearance; courtyard_overlap: courtyard_clearance; edge_clearance:
        edge_clearance; hole_to_hole: hole_to_hole; other kinds: any type)
        is not counted as a violation: it is
        counted in `rule_dependent_count` and listed in `rule_dependent`
        with the rule names in `may_be_overridden_by`. `passed`, `clearance_count`,
        `courtyard_count`, `edge_clearance_count` and `hole_to_hole_count`
        still count every finding, rule-dependent ones included.

        Set `use_board_rules=False` to check against fab/built-in values
        only, ignoring what the design declares. Without it the check is
        `incomplete`, with the reason, when the `.kicad_pro` cannot be read or
        states a value KiCad is not shown to apply as written, or a value or
        the structure of the `.kicad_dru` is not read. A rule with
        `condition_not_read` stops nothing: it is in `not_applied`, and
        `design_rules` is `partial`.

        `config_id` picks the fab's rule set by name, as in
        `get_manufacturer_design_rules` (required for eurocircuits; without
        it layer_count and copper_weight_oz default to 2 and 1.0, in the
        manufacturability part to the board's own, where a given weight that
        is below the stackup's makes that part incomplete).
        """
        path = Path(pcb_path)
        if not path.is_file():
            return _incomplete(f"file not found: {pcb_path}")
        resolved = _resolve_rules(
            path,
            {
                "clearance_mm": clearance_mm,
                "courtyard_margin_mm": courtyard_margin_mm,
                "edge_clearance_mm": edge_clearance_mm,
                "hole_to_hole_mm": hole_to_hole_mm,
            },
            manufacturer,
            layer_count,
            copper_weight_oz,
            use_board_rules,
            config_id,
        )
        if "error" in resolved:
            return _incomplete(resolved["error"])
        try:

            board = write_layer.load_pcb(path)
            raw_geometry.board_copper_layers(board._sexp)  # raises where a copper layer cannot be told by its name
            _name_namesakes(board)
            found, doubt, unread = _run_checks(board, resolved)
        except Exception as exc:  # noqa: BLE001 - deliberately broad: evidence-gated verdict
            return _incomplete(f"placement check could not complete: {exc}")
        violations, dependent = _split_rule_dependent(
            found.pop("violations"), lambda f: f.get("components") or [], resolved["conditioned_rules"], board, path
        )
        manufacturability = _manufacturability(path, manufacturer, layer_count, copper_weight_oz)
        located = board_frame.fields(board._sexp, board_frame.LOCATION)
        quality = placement_quality.block(path, board._sexp)

        def form(full: bool) -> dict:
            out = {
                "status": "complete",
                **located,
                **found,
                "violation_count": len(violations),
                **_bounded_findings(violations, "violations", full),
                "rule_dependent_count": len(dependent),
                "rule_dependent": [_with_which(f) for f in dependent[: None if full else FINDINGS_CAP]],
                "rules_applied": resolved["rules_applied"],
                "not_applied_count": len(resolved["not_applied"]),
                "not_applied": resolved["not_applied"][: None if full else FINDINGS_CAP],
                "rule_precedence": resolved["rule_precedence"],
                **_not_used(resolved),
                "design_rules": resolved["board_design_rules"],
                "manufacturer_profile": resolved["manufacturer_profile"],
                "placement_quality": quality,
            }
            if manufacturability is not None:
                out["manufacturability"] = manufacturability
            return _verdict(doubt, unread, {**out, **_kicad_ignores(path)}, full)

        return _listed("pcb_check_placement", form, path, detail)

    def sch_run_erc(sch_path: str, detail: bool = False) -> dict:
        """Run KiCad's electrical rule check (`kicad-cli sch erc`, all severities) on a
        schematic once and return every violation it reports as structured data.

        A single ERC run, NOT the acceptance gate: zero violations here says
        nothing about the board (the gate does not run ERC). Only
        `verify_board` gives a verdict, and only its PASS may be reported as
        routed or done. For a whole hierarchical project, `check_project` (schematic toolset) runs one
        ERC on the root sheet and groups the violations per sheet.

        Grouping (issue 127): `violations` stays the flat list of every finding, unchanged (of a long answer: in its file). `groups` adds related
        findings together, each {rule, key, count, severity, type, types, sheets, violation_indexes, note}
        with violation_indexes pointing into `violations`; `grouping` gives status, the rules,
        grouped_count, ungrouped_count and ungrouped_indexes, and grouped_count + ungrouped_count always
        equals the number of violations (a finding is in at most one group, one that matches no rule stays
        ungrouped and is never dropped). Rules, in this order, each finding taken by the first that fits:
        same_item (findings that name the same item uuid, for example two labels on one net give a
        multiple_net_names and two isolated_pin_label findings), same_label_text (isolated_pin_label or
        label_dangling findings with the same quoted label text, also on different sheets, where local
        labels never join), same_symbol_pins (pin_not_connected findings of one symbol reference on one
        sheet, read from the item text "<word> <reference> <word> <pin> [type, style]"). A group says what
        the findings share, not that fixing one fixes the others. If the raw report does not line up with
        the list, grouping.status is "unavailable" with a reason, `groups` is empty and every finding is listed in ungrouped_indexes.

        Sheet of a finding (issue 460): kicad-cli files the findings of several checks (library symbol, footprint link and
        filter, off-grid and others, and the label findings of the connection graph) under the root sheet whatever sheet holds
        the item. Each finding's `sheet` is therefore checked against the sheet files of the project: where the item is in a sheet
        file used once, `sheet` is that sheet and `sheet_reported` keeps kicad-cli's; where the file is used more than once,
        `sheet` stays as reported and `sheet_candidates` lists the uses (none is picked); where the item is not found, `sheet`
        stays as reported. A corrected or doubtful finding carries `sheet_status` (remapped, ambiguous, unresolved) and
        `sheet_note`; `sheet_check` gives status and the counts (unavailable with a reason when it could not run). The groups
        use the corrected sheet.

        Settings: `lowered_checks` names every ERC check the project puts below KiCad's default, the pin conflict
        map's weakened cells included (KiCad lists no finding of an ignored one), `off_by_default` the checks KiCad
        leaves off itself. A report or project file that cannot be read makes status incomplete, with
        `incomplete_reasons`. `excluded_count` counts the findings the user excluded, listed and marked excluded.

        parts_with_disagreeing_order_numbers counts the parts of the project whose order-number or maker-number fields
        differ or hold a brace (order_field_disagreements lists them).

        readability: a warning beside the ERC result, never part of it, on whether a person can read this sheet and those below
        it: verdict (findings, no_findings, incomplete), counts per finding and the worst places, from check_schematic_readability
        (schematic toolset). Findings there stand whatever ERC counts.

        kicad-cli runs on the project's own file, so it can write <name>.kicad_prl (KiCad's local view settings) beside it.
        """
        from boardproof import field_check

        path = Path(sch_path)
        if not path.is_file():
            return _incomplete(f"file not found: {sch_path}")
        from boardproof import schematic_readability

        try:
            from kicad_tools.erc.report import parse_json_report

            raw = kicad_cli.run_erc(path)
            report = parse_json_report(json.dumps(raw))
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            return _incomplete(f"ERC could not complete: {exc}")
        settings = muted_checks.erc_settings(path, raw)
        out = {"status": "incomplete" if "incomplete_reasons" in settings else "complete", **_to_jsonable(report), **settings,
               **muted_checks.excluded_findings(path, "sch", raw, True)}
        check, resolution = _erc_sheet_check(path, raw, out["violations"])
        corrected = None
        if resolution is not None:
            corrected = [r["sheet"] if r else v.get("sheet", "") for (_s, _f, r), v in zip(resolution["entries"], out["violations"], strict=True)]
        grouping = _erc_grouping(raw, out["violations"], corrected)
        if resolution is not None:
            erc_sheets.annotate(out["violations"], resolution)
        out["sheet_check"] = check
        out["groups"] = grouping.pop("groups")
        out["grouping"] = grouping
        out["readability"] = schematic_readability.readability_note(path)
        out = field_check.order_counts(out, str(path))
        return list_answer.answer("sch_run_erc", out, project=path.resolve().parent, detail=detail is True)

    def pcb_check_collisions(
        pcb_path: str,
        clearance_mm: float | None = None,
        courtyard_margin_mm: float | None = None,
        manufacturer: str | None = None,
        layer_count: int | None = None,
        copper_weight_oz: float | None = None,
        use_board_rules: bool = True,
        config_id: str | None = None,
        edge_clearance_mm: float | None = None,
        detail: bool = False,
    ) -> dict:
        """Check every placed footprint for geometric overlap/clearance conflicts with its neighbors.

        A filtered view of `pcb_check_placement` (the placement-only
        geometry checker, NOT `pcb_run_drc`'s full DRC, and never a statement
        that the board passes: only `verify_board` says that) scoped to
        component-vs-component collision types (courtyard overlap, pad
        clearance, edge clearance, hole-to-hole, off-board; read and compared
        as `pcb_check_placement` says, `not_read` and `kicad_ignores`
        included; silk over a pad is in `silk_over_pads`) — the direct answer to "did I just place two footprints
        on top of each other," returned as data (component pair, actual
        vs. required distance) instead of requiring image inspection.

        Clearance, courtyard, edge clearance and hole-to-hole are resolved
        exactly as in `pcb_check_placement` (explicit > board's own rules,
        never a conditioned custom rule > `manufacturer` capability floor >
        built-in default) and reported with their source in `rules_applied`.
        Without `edge_clearance_mm`, the board's `min_copper_edge_clearance`
        applies. The edge rules are judged as in `pcb_check_placement`: where
        the board has no area to judge them against, `status` is `incomplete`
        with `reason` and `not_checked`, and a `collision_count` of 0 says
        nothing about the edge.

        Output: `collision_count` and `counts_by_kind` count every finding outside `rule_dependent`;
        `groups` (by kind and footprint pair, largest first) and `collisions`
        hold every finding of a short result (see Length of the answer). Where several footprints share a reference (or have none),
        `which` tells the ones meant apart: `copy` (number among them in file
        order), `copies`, `uuid` and `at_page_mm`; each pair of footprints is
        a group of its own. `not_applied` names the conditioned or layer custom rules
        and the net classes with a larger clearance than Default that the
        board-wide limits leave out. A finding such a custom rule may change
        (its condition may hold for the nets of the two footprints' pads, it
        names an item type or layer this check cannot read, the nets are
        unknown, the rule has a layer, or it is a courtyard rule whose condition
        reads a net field or calls hasNetclass, which KiCad cannot evaluate on a
        footprint, so it is treated as may-change though KiCad may never apply
        it to footprints), and
        whose constraint type can change that kind (pad_clearance: clearance,
        hole_clearance; courtyard_overlap: courtyard_clearance; edge_clearance:
        edge_clearance; hole_to_hole: hole_to_hole; other kinds: any type)
        is not counted as a collision: it is
        counted in `rule_dependent_count` and listed in `rule_dependent`
        with the rule names in `may_be_overridden_by`.

        The rows of `silk_overlaps`, `silk_edge`, `silk_over_pads` and
        `copper_edge` carry `which` too.

        `silk_over_pads` is a pre-check of footprint silk against the solder
        mask openings of footprint pads (KiCad's `silk_over_copper`) at the
        same clearance, not counted in `collision_count`. `findings` are silk
        shapes on a pad of known outline. `possible` are pairs that are not
        proven (`over_approximated: true`): a silk text is known only as a box
        larger than its glyphs, so a pad the box reaches may or may not be
        covered. An item that cannot be read is in `not_checked` (status
        `partial`).
        Vias, drawings on mask layers and board-level silk are not measured.

        `status` is `incomplete`, with the part named in `reason`, as soon as
        one of the parts (`silk_overlaps`, `silk_edge`, `silk_over_pads`,
        `copper_edge`) reports partial or incomplete.

        `silk_overlaps` is a pre-check of silk against silk between two
        different footprints (KiCad's `silk_overlap`), read from the raw
        silk shapes with their stroke widths, at the board setup
        `min_silk_clearance` (0 when unset): each overlap names the two
        footprints, the silk layer and the two item uuids. Footprint silk
        text is measured as a box larger than its glyphs, so a pair with
        text (`over_approximated: true`) may be one KiCad does not report.
        Text it cannot measure (variables other than ${REFERENCE}, TrueType
        faces, no thickness), board-level silk, bezier curves and shapes it
        cannot read are listed
        in `not_checked` (status `partial`), never counted as clear. A pair
        with an arc or circle is reported only when its gap is short of the
        limit by more than 0.5 um (the arc is compared as a polyline).
        `kicad_severity` is the project's `silk_overlap` severity (null with
        a note when unknown); with `ignore`, KiCad's DRC does not report
        these. The KiCad DRC (`pcb_run_drc`) stays the verdict.

        `silk_edge` is a pre-check of footprint silk against Edge.Cuts
        (KiCad's `silk_edge_clearance`) at the same clearance: one finding
        per silk item that crosses the edge (`crosses_edge`) or lies closer
        than the clearance, with its footprint, layer, item uuid, `gap_mm`
        and `position_mm` (the silk point nearest the edge, placed from the
        raw tokens). An arc or circle (silk or edge) is compared as a
        polyline, so a silk arc is reported only when its gap is short of the
        limit by more than 0.5 um, and an edge arc may place the edge up to
        0.5 um off the true arc, on the arc's centre side; the two errors can
        add up (silk arc against edge arc: up to about 1 um). Silk it cannot measure is listed in `not_checked`
        (status `partial`); an Edge.Cuts shape it cannot read (a bezier
        curve) makes it `incomplete`, never clear.

        `copper_edge` lists every copper item (track, via, pad, zone fill,
        copper drawing) that reaches past the Edge.Cuts outline, one finding per item with
        `kind`, `item` uuid, `layer`, `footprint` (pads), `wholly_outside`,
        `outside_area_mm2` and `position_mm`. KiCad 10.0.7's DRC does not
        report a via wholly outside the board, so read this list too. A pad
        is measured per copper layer as its padstack size rectangle (round
        corners may be over-reported); a via at its largest padstack size.
        Copper texts and text boxes are measured as a box round them: one
        whose box reaches past is no finding but is listed in `not_decided`.
        That, a drawing or text that cannot be read (named in `reason`), or a
        missing, open or unreadable outline makes it `incomplete`, never
        clear.

        `config_id` picks the fab's rule set by name, as in
        `get_manufacturer_design_rules` (required for eurocircuits; without
        it layer_count and copper_weight_oz default to 2 and 1.0).

        `placement_quality` is a warning that changes no verdict: supply pins
        without a capacitor within 3 mm (worst three capacitors), passives over
        10 mm from the pin they serve (worst three), what was not checked, and
        the tools with the full lists. Its `status` `incomplete` means that
        something was not checked.
        """
        path = Path(pcb_path)
        if not path.is_file():
            return _incomplete(f"file not found: {pcb_path}")
        resolved = _resolve_rules(
            path,
            {
                "clearance_mm": clearance_mm,
                "courtyard_margin_mm": courtyard_margin_mm,
                "edge_clearance_mm": edge_clearance_mm,
                "hole_to_hole_mm": None,
            },
            manufacturer,
            layer_count,
            copper_weight_oz,
            use_board_rules,
            config_id,
        )
        if "error" in resolved:
            return _incomplete(resolved["error"])
        try:

            board = write_layer.load_pcb(path)
            raw_geometry.board_copper_layers(board._sexp)  # raises where a copper layer cannot be told by its name
            _name_namesakes(board)
            found, doubt, unread = _run_checks(board, resolved)
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            return _incomplete(f"collision check could not complete: {exc}")

        all_violations = found["violations"]
        collisions, dependent = _split_rule_dependent(
            [v for v in all_violations if v["type"] in _COLLISION_TYPES],
            lambda f: f.get("components") or [], resolved["conditioned_rules"], board, path,
        )
        try:  # one tree for the three raw-token checks below (issue 877); they only read it
            root = write_layer.load(path)
        except Exception:  # noqa: BLE001 - then each of them reads for itself and gives its own reason
            root = None
        silk = {"silk_overlaps": _silk_overlaps(path, root), "silk_edge": _silk_edge(path, root),
                "copper_edge": copper_edge.find_copper_outside_edge(path, root=root),
                "silk_over_pads": _silk_over_pads(path, root, resolved["distances"].pending)}
        partial = [name for name, part in silk.items() if part["status"] != "complete"]
        located = board_frame.fields(board._sexp, board_frame.LOCATION)
        quality = placement_quality.block(path, root)

        def form(full: bool) -> dict:
            return _verdict(doubt, unread, {
                "status": "complete",
                **located,
                "collision_count": len(collisions),
                **_bounded_findings(collisions, "collisions", full),
                "rule_dependent_count": len(dependent),
                "rule_dependent": [_with_which(f) for f in dependent[: None if full else FINDINGS_CAP]],
                **silk,
                "rules_applied": resolved["rules_applied"],
                "not_applied_count": len(resolved["not_applied"]),
                "not_applied": resolved["not_applied"][: None if full else FINDINGS_CAP],
                "rule_precedence": resolved["rule_precedence"],
                **_not_used(resolved),
                **_kicad_ignores(path),
                "placement_quality": quality,
            }, full, partial)

        return _listed("pcb_check_collisions", form, path, detail)

    def pcb_validate_proposed_placements(
        pcb_path: str,
        placements: dict[str, list[float]],
        clearance_mm: float | None = None,
        courtyard_margin_mm: float | None = None,
        manufacturer: str | None = None,
        layer_count: int | None = None,
        copper_weight_oz: float | None = None,
        use_board_rules: bool = True,
        config_id: str | None = None,
    ) -> dict:
        """Check a batch of proposed footprint placements for collisions before committing them.

        `placements` maps reference designator to [x_mm, y_mm, rotation_deg].
        x_mm/y_mm are board-local, the frame of place_footprints (page minus its origin_mm), and so is
        each `location` answered where `origin_mm` is not null (see `frame`); the `at_local_mm` of copilot_get_board_state
        is in this frame.
        A reference that several footprints share is refused (`ambiguous_reference`,
        `which` lists them), and so is one the board does not have
        (`unknown_reference`); nothing is checked then. In a collision with such a
        footprint `which` names the one meant.
        Batch-oriented by design (docs/ARCHITECTURE.md: avoid one-item-per-call
        tools) — validate an entire placement plan in one call rather than
        looping a single-footprint collision check per component.

        Clearance/courtyard values are resolved exactly as in
        `pcb_check_placement` (explicit > board's own rules > `manufacturer`
        capability floor > built-in default) and reported with their source
        in `rules_applied`. A collision a conditioned or layer custom rule
        may change is counted in `rule_dependent_count`, not in
        `collision_count`, and listed in `rule_dependent` with the rule names
        in `may_be_overridden_by`, as in `pcb_check_placement`. `is_valid`
        still counts every collision, rule-dependent ones included. What is
        compared, `not_read`, `kicad_ignores` and `hints` (the edge connector
        rule, which does not change `is_valid`) are as in `pcb_check_placement`. Edge
        clearance and hole-to-hole are the board's own too, and the edge rules
        are judged as in `pcb_check_placement`: where the board has no area to
        judge them against, `status` is `incomplete` with `reason` and
        `not_checked`, and `is_valid` is never true (false with a collision,
        else null).

        `config_id` picks the fab's rule set by name, as in
        `get_manufacturer_design_rules` (required for eurocircuits; without
        it layer_count and copper_weight_oz default to 2 and 1.0).

        A placement-geometry pre-check, never a statement that the board
        passes: only `verify_board` gives that verdict.
        """
        path = Path(pcb_path)
        if not path.is_file():
            return _incomplete(f"file not found: {pcb_path}")
        resolved = _resolve_rules(
            path,
            {"clearance_mm": clearance_mm, "courtyard_margin_mm": courtyard_margin_mm,
             "edge_clearance_mm": None, "hole_to_hole_mm": None},
            manufacturer,
            layer_count,
            copper_weight_oz,
            use_board_rules,
            config_id,
        )
        if "error" in resolved:
            return _incomplete(resolved["error"])
        try:

            board = write_layer.load_pcb(path)
            raw_geometry.board_copper_layers(board._sexp)  # raises where a copper layer cannot be told by its name
            if unknown := sorted(set(placements) - {fp.reference for fp in board.footprints}):
                return {"status": "error", "code": "unknown_reference", "reason": f"no footprint with the reference(s) {unknown}: nothing was checked"}
            ids = placement_anchor.namesakes(board._sexp)
            if shared := [w for w in ids.values() if w["reference"] in placements]:
                return {"status": "error", "code": "ambiguous_reference",
                        "reason": f"several footprints carry the reference(s) {sorted({w['reference'] for w in shared})}, so it is not known which one the "
                                  "placement is for: nothing was checked", "which": sorted(shared, key=lambda w: (w["reference"], w["copy"]))}
            _name_namesakes(board)
            origin = _origin(board, board._sexp)
            targets = {ref: (x + origin[0], y + origin[1], rotation) for ref, (x, y, rotation) in placements.items()}
            placement_anchor.pose_in_memory(board._sexp, targets)  # this copy of the board is only checked
            conflicts, hints, doubt, unread = _conflicts(board, board._sexp, resolved)
        except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
            return _incomplete(f"placement validation could not complete: {exc}")
        found = {"is_valid": not conflicts, "total_placements": len(placements),
                 "collisions": [_to_jsonable(PlacementCollision.from_conflict(c)) for c in conflicts]}
        collisions, dependent = _split_rule_dependent(
            found.pop("collisions"), lambda c: [c.get("ref1"), c.get("ref2")], resolved["conditioned_rules"], board, path
        )
        return _verdict(doubt, unread, {
            "status": "complete",
            **board_frame.fields(board._sexp, board_frame.LOCATION),
            **found,
            "collision_count": len(collisions),
            "collisions": [_with_which(c) for c in collisions],
            "rule_dependent_count": len(dependent),
            "rule_dependent": [_with_which(c) for c in dependent],
            "rules_applied": resolved["rules_applied"],
            "rule_precedence": resolved["rule_precedence"],
            "hints": _hints(hints),
            **_not_used(resolved),
            **_kicad_ignores(path),
        })

    def get_manufacturer_design_rules(
        manufacturer: str,
        layer_count: int | None = None,
        copper_weight_oz: float | None = None,
        config_id: str | None = None,
        pcb_path: str | None = None,
    ) -> dict:
        """Look up a PCB fab's published manufacturing capability limits.

        Answers "what is the smallest trace / via / annular ring / silkscreen
        this fab can actually make at this layer count?" — the numbers a
        design has to clear to be orderable, as opposed to the numbers the
        design happens to check itself against.

        Served from a local static snapshot of the fab's own published
        capabilities page (never fetched per call — these are stable specs,
        not live pricing), and every result carries `source_url` plus the
        date that page was actually read, so staleness is visible. Values
        the fab does not publish come back as `null` and are listed in
        `unconfirmed_fields` — an honest gap, never a plausible guess.

        Evidence-gated: an unrecognised manufacturer is an error naming
        every profile that IS available. There is no generic/default
        profile to silently fall back to.

        `config_id` picks a rule set by name (a layer_count or
        copper_weight_oz also given must agree with it; without config_id
        they default to 2 and 1.0); eurocircuits always needs one
        (`available_configs` in `list_manufacturer_profiles`), and an
        unknown or not-made one is refused with the accepted names.

        With `pcb_path` (eurocircuits only; `copper_weight_oz` 0.5, 1 or 2
        required, no `config_id`) the answer also derives `board_class`:
        the pattern and drill class that 2-layer board reaches, measured
        from its copper, holes and outline, naming the governing items.
        A pad's smaller side counts as a copper width.
        Zone fills count, measured as stored and as refilled; a fill a
        kicad-cli refill does not confirm is `incomplete`. Width and
        spacing are measured on the merged copper of each layer.
        Copper drawings and texts are read from KiCad's own plot. An oval
        drill is a slot, at least 0.5 mm wide. Declared DRC rules are not
        read. Any item not proven read (footprint zones, padstacks, custom
        pads, local clearances, an outline in a footprint and others)
        makes it `incomplete`, names the item and
        gives no class.
        """
        if pcb_path is not None:
            return _eurocircuits_board_class(manufacturer, layer_count, copper_weight_oz, config_id, pcb_path)
        if config_id is None:  # the pre-config_id defaults, echoed as before
            layer_count = 2 if layer_count is None else layer_count
            copper_weight_oz = 1.0 if copper_weight_oz is None else copper_weight_oz
        try:
            profile = get_profile(manufacturer)
            rules = profile.get_rules(layer_count, copper_weight_oz, config_id)
        except (UnknownManufacturerError, UnsupportedConfigurationError) as exc:
            return _incomplete(str(exc), available=[p.id for p in list_profiles()])
        return {
            "status": "complete",
            **profile.to_dict(),
            "requested_layer_count": layer_count,
            "requested_copper_weight_oz": copper_weight_oz,
            "requested_config_id": config_id,
            "design_rules": rules.to_dict(),
            "canonical_floor_mm": profile.canonical_floor(layer_count, copper_weight_oz, config_id),
            "meaning": (
                "capability floor: the fab's published minimum. A design value BELOW "
                "one of these is not manufacturable here, even if the board's own DRC "
                "is clean. These are not the rules KiCad checks against -- see "
                "pcb_get_design_rules for those."
            ),
        }

    def list_manufacturer_profiles() -> dict:
        """List every PCB fab this server has a local design-rule profile for.

        Use before `get_manufacturer_design_rules` when the fab name is
        uncertain; the result includes accepted aliases and, for each
        profile, the source page and the date it was verified.
        """
        profiles = list_profiles()
        return {
            "status": "complete",
            "count": len(profiles),
            "manufacturers": [p.to_dict() for p in profiles],
        }

    def pcb_get_design_rules(pcb_paths: list[str]) -> dict:
        """Read the design rules each board ACTUALLY declares — netclasses,
        project constraints, and `.kicad_dru` custom rules.

        This is what KiCad's DRC measures a design against, so it is the
        answer to "clean according to whose numbers?". Batch: pass every
        board at once rather than looping a per-board call.

        Reports each rule's resolved value, the source it came from, and
        every competing candidate. Resolution is most-restrictive-wins
        across the three sources, matching KiCad's own behaviour; `0.0` or
        absent means unspecified, never "no limit". A board with no
        `.kicad_pro` and no `.kicad_dru` reports `partial`, so "nothing was
        configured" can never be misread as "checked and fine"; so does one
        with a custom rule whose condition is not read (`condition_not_read`). A board whose
        `.kicad_pro` cannot be read, has no net classes or states a value KiCad
        is not shown to apply as written, or a value or the structure of whose
        `.kicad_dru` is not read, is `incomplete`: the reason names the file and
        what is wrong, and no rule is listed.
        """
        if not pcb_paths:
            return _incomplete("no pcb_paths given")
        boards = []
        for pcb_path in pcb_paths:
            try:
                boards.append(read_board_design_rules(pcb_path))
            except Exception as exc:  # noqa: BLE001 - evidence-gated verdict
                boards.append(
                    {
                        "status": "incomplete",
                        "reason": f"could not read design rules: {exc}",
                        "pcb_path": pcb_path,
                    }
                )
        statuses = {b.get("status") for b in boards}
        return {
            "status": "complete" if statuses == {"complete"} else "partial",
            "count": len(boards),
            "boards": boards,
        }

    def pcb_check_manufacturability(
        pcb_paths: list[str],
        manufacturer: str,
        layer_count: int | None = None,
        copper_weight_oz: float | None = None,
        config_id: str | None = None,
    ) -> dict:
        """Check whether boards are below a fab's published capability floor.

        The question `pcb_run_drc` cannot answer: DRC only proves a design
        satisfies ITS OWN rules. If those rules were looser than the fab's
        process, a fully DRC-clean board is still unbuildable. This compares
        each board's effective rules against the fab's published minimums
        and reports, per rule, which side each number came from. The board
        value is the SMALLEST any source allows (board setup, tightest
        netclass, custom rules, the smallest placed track, via and PTH pad
        drill and ring), never the largest: a mains clearance rule does not
        hide a thin track. A custom rule with a condition lowers the value but
        never establishes it; a hole rule is mapped by hole type (via, PTH
        pad, NPTH pad), and one whose condition cannot be mapped is
        `board_rule_ambiguous`. PTH pad rings are measured for a centred hole
        in a circle, rect, roundrect or oval pad (oval hole: rect pad only);
        a pad with an offset drill, a chamfered, custom or trapezoid shape or
        an unreadable drill or padstack makes its row `board_rule_ambiguous`.
        Measured on the board itself (`measured_limits`, one verdict per check;
        `measured_findings` says what and where): board size, the smallest
        non-plated drill, the largest plated drill, the distance between via
        holes, the solder mask bridge between two openings, and vias that do not
        go through the whole board (`not_proven`: no profile says the fab makes
        them). `outside_fab_limits` makes `meets_fab_floor` false, `not_proven`
        (also whatever could not be read) keeps it from being true;
        `limits_not_checked` names the rest.

        Batch: pass every board at once. Evidence-gated per rule —
        `below_fab_floor` (a real problem), `ok`, `board_rule_unspecified`
        (the board declares nothing, so it could NOT be checked — an
        unverified gap, not a pass), `board_rule_zero` (the board declares 0,
        KiCad's "no constraint", or a .kicad_dru rule with min 0 or less,
        conditioned or not, may apply after the others; named in
        `board_zero_rules`), `not_compared` (no board rule means the same
        constraint, e.g. KiCad's min_silk_clearance is silk to silk, the fab's
        figure silk to pad), `board_rule_ambiguous` (all three likewise) and `not_published_by_fab` (the fab
        publishes no such number) are distinct verdicts, and any unverified
        rule downgrades the board's overall result to `partial` with
        `meets_fab_floor: null` rather than claiming a pass. A board whose
        `.kicad_pro` cannot be read, has no net classes or states a value KiCad
        is not shown to apply as written, or a value or the structure of whose
        `.kicad_dru` is not read, is `incomplete` with the reason, and no rule of
        it is compared. Without a `config_id`: left out, `layer_count` is the board's own, and
        `copper_weight_oz` the heaviest outer copper its stackup states, or the
        next heavier weight the fab has figures for, else 1 oz
        (`copper_weight_basis` says which). `incomplete`: a `copper_weight_oz` or
        `config_id` below the stated weight (an 18 um `config_id` still takes
        1 oz), a thickness that cannot be read, without a `config_id` a weight
        above all the fab's figures, `layer_count` above the board's, or a `config_id`
        for another number of copper layers than the board has. With a custom rule that `pcb_get_design_rules` lists
        with `condition_not_read`, `board_rules_status` is `partial` and
        `meets_fab_floor` never true.

        Meeting the fab floor compares rules only and says nothing about the
        board's copper: only a `verify_board` PASS may be reported as routed
        or done.

        `config_id` picks the fab's rule set by name, as in
        `get_manufacturer_design_rules` (required for eurocircuits).
        """
        if not pcb_paths:
            return _incomplete("no pcb_paths given")
        given_layers, given_copper = layer_count, copper_weight_oz
        if config_id is None:  # the pre-config_id defaults, echoed as before
            layer_count = 2 if layer_count is None else layer_count
            copper_weight_oz = 1.0 if copper_weight_oz is None else copper_weight_oz
        try:
            profile = get_profile(manufacturer)
            chosen = profile.get_rules(layer_count, copper_weight_oz, config_id)
        except (UnknownManufacturerError, UnsupportedConfigurationError) as exc:
            return _incomplete(str(exc), available=[p.id for p in list_profiles()])

        if layer_count is None:  # echo the chosen config's values, not null
            layer_count = profile.config_layer_count(chosen.config_id)
        if copper_weight_oz is None:
            copper_weight_oz = chosen.copper_weight_oz
        boards = [
            _manufacturability(Path(p), manufacturer, given_layers, given_copper, config_id) or {}
            for p in pcb_paths
        ]
        if config_id is None:  # echo what the boards were judged with; None where they differ
            judged_layers = {b.get("layer_count") for b in boards if "layer_count" in b}
            judged_copper = {b.get("copper_weight_oz") for b in boards if "copper_weight_oz" in b}
            read = any(Path(p).is_file() for p in pcb_paths)  # without a board file the defaults are echoed, as before
            if given_layers is None and read:
                layer_count = judged_layers.pop() if len(judged_layers) == 1 else None
            if given_copper is None and read:
                copper_weight_oz = judged_copper.pop() if len(judged_copper) == 1 else None
        statuses = {b.get("status") for b in boards}
        failing = [b for b in boards if b.get("meets_fab_floor") is False]
        return {
            "status": "complete" if statuses == {"complete"} else "partial",
            "manufacturer": manufacturer,
            "layer_count": layer_count,
            "copper_weight_oz": copper_weight_oz,
            "config_id": config_id,
            "count": len(boards),
            "boards_below_fab_floor": len(failing),
            "boards": boards,
        }

    # Every tool here only ever reads a file (.load()/.run_drc()/.run_erc()/
    # .validate_placements(), or kicad_cli.run_drc's own read-only subprocess
    # invocation) -- never .save() -- so all six are read-only, non-
    # destructive, and idempotent (same file + same params -> same result).
    # None of them make a network call or otherwise reach outside the local
    # filesystem/kicad-cli subprocess, so openWorldHint is False for all six
    # too, despite pcb_run_drc/sch_run_erc shelling out to kicad-cli --
    # that's a local process, not an external/open-world entity.
    def compare_spice_netlist(
        sch_path: str, spice_netlist: str, root_sch: str | None = None, mapping: dict | None = None, compare_values: bool = False
    ) -> dict:
        """Read-only, topology only, never a verdict on the circuit: does a SPICE netlist (an LTspice .net or .cir export, read as
        text; no simulator is run) connect the same pins as the schematic project? Use it before trusting a simulation of a design: a
        simulation can still hold a part or a connection the schematic does not have, or lack one it has.

        sch_path: any sheet of the project (root_sch as in check_project); spice_netlist: the netlist text file. An LTspice .asc is
        not read (export its netlist from LTspice). The schematic side is kicad-cli's netlist of the project. Net names differ between
        the tools (VCC against N001), so nodes and nets are matched by a consistent pairing (the pairing that most pins agree with), never by
        name; ground 0 (and GND) is an ordinary node in it.

        mapping (optional): names {simulation name: schematic reference} (default: the same name, case-insensitive: R1 is R1);
        ignore [names]: simulation-only helpers (a discharger, a probe) AND schematic references without a simulation role (a
        connector, a test point), each dropped from extra_parts or missing_parts; pin_map {simulation name: {pin index (1-based, the
        order of the nodes on the SPICE line): schematic pin number, or null for a pin with no counterpart}}. R, C and L need no pin_map (pins 1 and 2, in the node order of the SPICE line: it follows how the part was drawn, so a swapped R, C or L shows as a mismatch with a hint, which can appear on a neighbouring part; give a pin_map to say which pin is which); any
        other element, and any subcircuit instance X, needs one or it is listed in uncompared_parts and not guessed.
        compare_values: also compare the values of R, C and L (SI suffixes read; a value that is not a plain number is listed, not called a difference).

        Ignored parts also drop their pins from net membership. Three cases keep topology_matches false: a connected pin the simulation lacks (schematic_pins_not_in_simulation), a pin number the schematic part lacks, and an element line this reader cannot read (U, A, O, N, P, K, malformed: uncompared_parts with reason element_not_read). Result: topology_matches (true only when every element was compared and nothing is missing, extra, uncompared or differently connected), parts
        (per compared part: connections_match and per pin the simulation node, the schematic net, matches), mismatched_parts, missing_parts
        (in the schematic, not in the simulation), extra_parts (in the simulation, not in the schematic), uncompared_parts, uncompared_pins, ignored,
        ignore_unmatched, mapping_unused (an entry for a part the simulation does not have), node_map, node_map_ambiguous (equal support: the mismatch may sit on another part than the one named), value_differences
        (with compare_values) and not_compared. What is not compared, always: models and .subckt bodies, element parameters, source definitions,
        analysis directives, the contents of .include and .lib files, element lines after .end (listed, not read; other lines after .end are ignored) and values (unless asked); KiCad's simulation fields. A true topology says nothing about whether the circuit works.
        Refusals: file_not_found, root_not_found, sheet_tree_incomplete, unsupported_input (.asc), invalid_netlist, invalid_spec,
        ambiguous_reference, duplicate_sim_name, netlist_not_trustworthy.
        """
        from boardproof import spice_compare

        return spice_compare.compare_spice_netlist(sch_path, spice_netlist, root_sch, mapping, compare_values)

    def check_symbol_pins_vs_pads(sch_path: str, pcb_path: str) -> dict:
        """Read-only batch check over the whole project: every placed symbol with a footprint (sch_path is the root sheet, sub-sheets
        included; power symbols and on_board no are skipped) against the board footprint of the same reference in pcb_path.

        Lists per part ref, footprint, unmapped_pads (copper pads whose number no symbol pin has: KiCad gives them no net, e.g. a
        5-pin MOSFET symbol on an 8-pad package with an exposed pad) and pins_without_pad (pin numbers with no pad). Pins come from
        the schematic's lib_symbols, pads from the raw board pad tokens. np_thru_hole pads and pads with no copper layer are
        skipped; a pad sharing its number with a pin counts as mapped. summary counts parts and pads.
        Status: findings, none_found, incomplete (a lib symbol missing, a reference not on the board or on it twice, a reference
        on two lib symbols in the schematic, no part checked, a sheet
        problem; listed under incomplete, never none_found) or error (an unreadable file). Writes nothing. Not verify_board.
        """
        from boardproof import pin_pad_check

        return pin_pad_check.check(sch_path, pcb_path)

    def find_floating_connections(sch_path: str) -> dict:
        """Batch check of the whole schematic (sch_path is the root sheet) from kicad-cli's netlist export.

        Lists, one list per rule, with counts in summary: single_node_nets (a net whose pins belong to one part only,
        stacked pads of one pin included: net, ref, pins, pintypes; all-no_connect nets are left out), floating_two_pin_parts
        (a part with two pins, stacked pins sharing a function name counted once and a multi-pad pin counted per pad, or prefix R, C, L, D, F, FB with a pin on such a net) and unfed_power_inputs (a power_in pin whose net has no power_out, output,
        bidirectional, passive or tri_state pin on another part; a passive pin, e.g. a decoupling cap, counts as a driver, so
        the rule only fires on nets with no passive or driving pin; power symbols and PWR_FLAG are not netlist pins and do
        not drive). rules states each rule. Status: findings, none_found or incomplete (export failed, no nets, a pin
        without pintype, an unannotated reference; never none_found). Writes no design file. Not ERC, not verify_board.
        kicad-cli runs on the project's own file, so it can write <name>.kicad_prl (KiCad's local view settings) beside it.
        """
        from boardproof import floating_connections

        return floating_connections.check(sch_path)

    def check_net_voltage_limits(
        sch_path: str, nets: list[dict], limits: list[dict] | None = None, differences: list[dict] | None = None, root_sch: str | None = None,
        offset: int = 0, max_pins: int = 100,
    ) -> dict:
        """Read-only: lists every pin on the named nets with the voltage limits YOU give for it and compares them with the voltages YOU
        expect. It reads no datasheet, guesses no number and does not say that a circuit is safe. Use it before the layout, and again
        when a part on such a net changes. First call it without limits: the pin list says what to look up in the datasheets.

        sch_path: any sheet of the project (root_sch as in check_project). The pins come from kicad-cli's netlist of the whole project.
        nets: [{"net": "/SW", "max_v": 100, "min_v": -2}], names as in the netlist (a label SW on the root sheet is "/SW"), volts against
        your 0 V, peaks and ringing included. Without min_v the low side is unknown and no pin of the net can be ok. voltage_only true: the
        net only supplies a voltage for a limit against another pin, and its pins are not listed.
        limits: [{"order_number": "C123", "pins": ["8"], "max_v": 100, "min_v": -1, "against": "ground", "kind": "continuous", "source":
        "document, page"}]. reference ("U1") or order_number: every part with that value in one of the fields LCSC, LCSC Part, LCSC Part #, LCSC#, JLCPCB Part,
        JLCPCB Part #, LCSC_PN, JLC, JLCPCB, Supplier Part, MPN, Mfr. Part #, Manufacturer_Part_Number, Manufacturer Part Number, MFR_PN, Manufacturer_PN, PN or Part (any case); order_number_parts lists
        the parts it matched with value, footprint and every such field, so look there for one that is another part. pins are numbers, not names; max_v, min_v or both. against: "ground" is your 0 V, not the part's ground pin; else the number of the pin of the same part that the
        datasheet measures against (a bootstrap supply against the switch node). kind: continuous (an absolute maximum without a time) or
        pulse (allowed for a stated time only). Give every limit of a pin: one that is missing beside another is not noticed.
        differences: [{"net": "/BOOT", "against_net": "/SW", "max_v": 12, "min_v": 0}], for two nets that move together. Without it a limit
        against another pin is judged from the two ranges, which often gives unknown.

        Per pin: reference, value, order_numbers, pin, name, type, not_fitted (when marked so; judged all the same), limits (given, against,
        highest_v and lowest_v of the voltage they are compared with, source), result and reasons. ok: within every given limit. exceeded: beyond one.
        unknown: no limit, a voltage missing, a side of the reference the voltage goes to without a limit, a peak above a continuous limit and
        within a pulse limit (pulse length is not compared), or two nets whose timing decides.
        Per net: result, ok only when every pin on it is ok, with counts, reasons (min_v missing, parts not in the netlist) and the power symbols whose Value is the net's name (they have no pins in the
        netlist; other_power_symbols names the rest). parts_not_in_netlist (excluded from the board, a # reference without the power mark,
        a unit whose pins do not all match
        the netlist; a pin that a damaged library symbol has lost is not noticed in every case) names parts whose pins cannot all be listed, with the reason; while there is one, no net is ok. pins: {count, offset, listed, items}, exceeded first, then unknown.
        Status: findings (a net is exceeded), incomplete (none is, one is unknown) or none_found. Refusals (ok false): invalid_spec, not_found (net, part or order number),
        pin_not_found, order_number_conflict, file_not_found, root_not_found, sheet_tree_incomplete, netlist_failed, netlist_not_trustworthy
        (a reference on two parts among others). Not verify_board.
        """
        from boardproof import net_voltage_limits

        return net_voltage_limits.check(sch_path, nets, limits, differences, root_sch, offset, max_pins)

    def report_clearance_coverage(pcb_path: str, check_loading: bool = True, offset: int = 0, limit: int = 200, detail: bool = False) -> dict:
        """Read-only: which clearance rule holds EVERY pair of nets apart, and does KiCad load the custom rules file at all?

        Resolves every unordered pair of the board's nets the way KiCad does (measured on kicad-cli 10.0.7): the LAST matching
        clearance rule of the .kicad_dru wins and REPLACES the net class clearance and the board minimum (in either direction); with
        no matching rule the largest of the two net classes' clearances and the board minimum applies. Use it after
        propose_board_rules / confirm_board_rules with pair_clearances, and for any board with a hand-written .kicad_dru: KiCad drops
        EVERY rule of a rules file that has one defect (a length without a unit or in um or MM, an unknown constraint or condition
        function, an unbalanced parenthesis, no (version 1)), silently, with exit code 0, so a rule that never reports a violation proves nothing.
        check_loading (default true) runs one kicad-cli DRC on a scratch copy with two probe rules at the end of the file and reports
        rules_file_loaded_by_kicad true, false or null (the board has no track, via or hole the probe can fire on); when the file is
        not loaded (or has defects this tool can see) the matrix shows what applies WITHOUT the file and status is partial.

        Result: rules (every rule of the file, hand-written and managed, with condition, constraints, layer, severity and text),
        class_pairs (one row per pair of effective net classes with clearance_mm, source rule | netclass | board_minimum, the rule
        name and how many net pairs it covers; no pair is left out), net_pairs (every pair {a, b, a_class, b_class, clearance_mm, source, rule,
        checked, severity}; total, offset, returned, all_listed and next_offset: page with offset and limit up to 2000), classes with
        their nets, and notes. A rule whose condition this tool cannot evaluate (an item type, a layer, a wildcard), or whose clearance it does not read (an expression, value_not_read), is never guessed:
        it is listed as may_be_overridden_by on every pair it could touch and the status is partial. checked false means a matching
        rule has severity ignore: KiCad does not report that pair at all. Only copper-to-copper clearance of two different nets is
        covered; this is not a verdict on the board (verify_board is).
        Status incomplete, with a reason and no matrix: the .kicad_pro is not readable or holds a value of a JSON type KiCad does
        not write there (a clearance as a text), or its clearances are not in a form KiCad applies as written (no class list, no Default
        class or no clearance in it, a class defined twice, a class name that is empty, holds a backslash or equals the joined names of a net's
        classes, a priority outside 32 bits, a class clearance above 500 mm, a board minimum above 25 mm, a negative one, class
        members in a file whose net_settings version is absent, negative or above 6, or is 0 to 2 with members in nets or netclass_patterns).
        The reason names the file and what is wrong.

        Freerouting does not see the .kicad_dru itself (measured with Freerouting 2.5.0: routing is byte-identical with and without a
        pair rule), but the freerouting backend of the route tools adds a copy to the exported DSN: the plain two-class pair rules of the
        managed block are passed to Freerouting as class_class rules (measured on one 5-net board: the copper the router laid then kept the pair
        clearance, except pad-to-pad at fixed input geometry, at the price of more unrouted nets); the kicad_routing_tools backend and hand-written rules never reach a router, so
        a rule listed here is checked afterwards by kicad-cli DRC / verify_board, and copper a router laid closer than the rule demands
        shows up there as a clearance violation; DRC is the measure, never the router's own report. Net class track clearances do reach it (measured on one board; pad-to-pad spacing within a part is not covered).
        """
        from boardproof import clearance_coverage

        result = clearance_coverage.report_clearance_coverage(pcb_path, check_loading=check_loading, offset=offset, limit=limit)
        return _shortened("report_clearance_coverage", result, pcb_path, detail)

    def report_measured_clearances(pcb_path: str, pairs: list[dict], probe_mm: float = 10.0, detail: bool = False) -> dict:
        """Read-only batch: the smallest copper-to-copper distance KiCad's own DRC measures between two net classes, per pair.

        pairs: 1 to 50 of {a, b, expect_mm?} (net class names). A name covers every net that has the class, whatever other classes the net
        has too: Power covers the effective classes Power and Power,Default. The probe measures all of them together; a_classes and b_classes name them per pair, and
        classes gives the nets of each (copper_without_net: copper on no net, if there is any, counts as this class). A whole effective name (Power,Default)
        covers only that one. Names are exact, never a part of a name; an unknown name is refused, and so is one that KiCad would also match to another class
        (it ignores case and reads * and ? as wildcards). Independent of the project's rules file: each pair runs kicad-cli DRC
        on a scratch copy whose rules file holds only one probe clearance rule of probe_mm (raised to expect_mm when that is larger);
        the source project is never written. About 3 s per pair on a small board, about 60 s on an 88 MB board.

        Per pair: status measured (min_mm is exact), at_least (nothing closer than at_least_mm, less KiCad's DRC epsilon; not a minimum) or incomplete with a
        reason. Incomplete, never a pass: KiCad's cap of 499 clearance violations still hit after re-runs (min_mm_upper_bound), a
        failed or timed-out run, a probe violation that does not parse, a clearance violation of any other rule between items that may be of the pair's two classes (an item whose class is not resolved counts; others are counted in unrelated_clearance_violations), a rules file KiCad did not load, a short on the board,
        clearance exclusions or an ignored clearance or short severity in the project, or an unreadable project (one that is not readable
        or for which report_clearance_coverage is incomplete gives status incomplete and a reason for the whole call, without pairs). Also: items (the two closest items: uuid, copper layer, position from the raw tokens; with uuid_shared true several items have the uuid, so layer and position
        are not known and KiCad's own words and position may be those of another one),
        rule_mm (the smallest value report_clearance_coverage resolves for the pair; rule_sources lists each with its two effective classes), below_expected (min_mm < expect_mm; null when unknown).
        detail=true adds up to 50 closest rows. Zones are measured as saved (no refill). Creepage is not measured.
        """
        from boardproof import measured_clearance

        return measured_clearance.report_measured_clearances(pcb_path, pairs, probe_mm=probe_mm, detail=detail)

    def check_changed_copper(pcb_path: str, uuids: list[str] | None = None, confirm_result: dict | None = None) -> dict:
        """Read-only quick copper check, in seconds, of only the items a stage changed. NOT a gate: the full DRC (pcb_run_drc) and verify_board still decide.

        uuids: tracks, arcs, vias, pads, zones or footprints (a footprint stands for its pads and zones); confirm_result: the dict a
        confirm tool returned, of which only string values under keys named "uuid", ending in "_uuid" or ending in "uuids" are read
        (not under keys starting "remov" or "delet"); a confirm_result naming none is an error, so pass uuids then. An unknown uuid is an error.
        KiCad boards can hold items that share a uuid: naming it checks every item that has it, and in a row such an item carries
        at_mm (its position) and items_with_uuid (how many copper items have the uuid).
        Each changed item is measured against all foreign copper (tracks with round caps, vias, pads by shape, the stored zone fill) and
        every hole, from the raw tokens. Required, in KiCad's order: a pad's or footprint's own clearance overrides everything (it can
        lower the class value, never below min_clearance, or min_hole_clearance next to a hole); else custom rules in file order (one
        whose condition holds replaces earlier values, one that may hold adds a candidate, one that can match neither item by
        its type, reference or library link is left out); else the larger net-class clearance of the
        two nets, never below min_clearance, and min_hole_clearance for copper to a hole. Below every candidate is a violation,
        between them rule_dependent (never clear), and so is a too small distance to a pad that is known only by a box round its copper
        (an odd chamfer, a curve, a rounded rectangle primitive): the true distance can be larger.
        Status incomplete (never a pass) when the .kicad_pro or the rules file is unreadable, the .kicad_pro holds a value KiCad is not
        shown to apply as written (reason names it, nothing is measured), a net class cannot be resolved, a zone has no stored fill on a copper layer,
        copper graphics are present (not checked), or the copper of a pad on the board is not measured (reason names it, nothing is measured).
        Not checked: hole-to-hole, edge, courtyard, silk, creepage, net ties; KiCad's DRC epsilon is not applied (it can flag a hair more).
        """
        from boardproof import changed_copper

        return changed_copper.check_changed_copper(pcb_path, uuids=uuids, confirm_result=confirm_result)

    def check_decoupling_placement(
        pcb_path: str,
        max_pad_gap_mm: float = 1.5,
        power_nets: list[str] | None = None,
        use_name_patterns: bool = True,
        capacitors: list[str] | None = None,
        ics: list[str] | None = None,
        offset: int = 0,
        limit: int = 200,
        detail: bool = False,
    ) -> dict:
        """Read-only batch check: does every capacitor on a supply net sit next to an IC supply pin on that net?

        One call covers the whole board. For each capacitor (a footprint C<digits>) with a pad on a supply net and each IC
        (U<digits>) pad on the same net it reports: gap_mm, the distance from the capacitor's supply pad edge to the IC pad
        edge (the measure of the rung-1 placement rule of build ticket 114, read from raw pad (at)/(size)/angle tokens, never
        convenience properties), path_estimate_mm (a 45-degree-bend route over that offset, an estimate that ignores obstacles),
        manhattan_mm, centre_distance_mm and same_side (same board side; a through-hole pad counts for both). A capacitor is
        flagged too_far when its NEAREST same-side supply pin is more than max_pad_gap_mm (default 1.5, the rung-1 bound) away,
        and different_side when no supply pin of its net is on its side. A supply pad that would be
        flagged is not judged, and listed in skipped (reason bulk_capacitor_of_another_part), when the capacitor's Value is 47 uF
        or more, every IC supply pin of the net is more than 10 mm away and an L, Q, D or J pad of the net is nearer. Rows come worst first (with detail=true: offset, limit up to 2000;
        summary counts cover all pages). Each supply pad of a capacitor is judged on its own net (a capacitor between +5V and +3V3
        gives two rows). skipped names, never drops: capacitors with no supply pin on their net, with both pads on one net, a
        duplicate_reference (every footprint sharing it), an empty_reference footprint or an unnumbered pad on a supply net.
        summary has NO pass word: all_checked_within_bound is true only when something was checked and every checked supply pad met
        the bound; coverage_complete is false whenever nothing was checked, anything was skipped, a shared net was left
        unclassified, a voltage net is unrecognised or any footprint on a supply net was left out by the reference rule
        (excluded_footprints_on_supply_nets; test points, connectors and diodes make this common on real boards, by intent:
        true means nothing on a supply net was left unjudged). coverage_gaps says which. Read both, and never report all_checked_within_bound alone.

        How nets are classified (explicit in the result, never guessed): classification.power_nets with a basis per net: a
        net you list in power_nets (basis caller), or, unless use_name_patterns is false, a net whose last path segment looks
        like a voltage (+3V3, +5V, 12V, 1V8) or VCC, VDD, VBUS, VBAT, VIN (basis name_pattern, the regexes are listed).
        GND, AGND, VSS ... are ground and never supply. A net a capacitor pad and an IC pad share that is neither is listed in
        unclassified_shared_nets and NOT checked: name it in power_nets. A supply pin is ANY pad of an IC footprint on a supply net
        (the board file has no pin type, so a GND-like or output pin on a supply net counts too). capacitors and ics replace the
        C<digits> and U<digits> reference rules; unknown_references names a reference that is not on the board, and
        classification.excluded_by_reference_rule_on_supply_nets lists every other footprint with a pad on a supply net (a Q, a
        J, a REF**, or one you left out), so an exclusion is never silent. A voltage name may carry a single domain letter
        (+3V3A, 3V3D) or an underscore plus a rail-domain suffix (+5V_USB, 3V3_ANA); signals such as 3V3_EN, 5V_PGOOD or 5V_DETECT
        are not classified as supply nets. classification.unrecognised_voltage_nets lists every net on any pad that starts with a
        voltage and is neither supply nor ground, 3V3_EN too: whether it is a rail is not known, so coverage is incomplete. Where it
        is a rail, naming it in power_nets settles it (and set use_name_patterns false when a pattern takes a signal for a supply).

        What this is NOT: not a verdict on layout quality (verdict_is_layout_quality is always false), not verify_board, not a
        route, inductance, via or return-path check, not a datasheet rule, and it does not know how many capacitors a pin needs.
        Only rect, trapezoid and custom pads are measured exactly (pad_boxes: exact), roundrect, oval and circle pads by the bounding
        rectangle of their copper (pad_boxes: bounding), which can read a smaller gap than the copper has. Row status incomplete: an odd
        chamfer or a curve whose outline is not known would decide (pad_outline_not_exact), or the copper of a pad is not measured and no
        other pin is near enough (pad_copper_not_measured, also in skipped).
        Size: by default capacitors lists no items, only worst: the rows, worst first (of a long answer: see below),
        each with nearest but no pairs list (pairs_total counts them; pairs_cut says so); summary.counts_by_status counts every row.
        detail=true lists every row as items, paged by offset and limit (refused without detail), each with every pair. Statuses, summary and counts are the
        same either way (one board gave 205,240 characters for 32 rows with every pair).
        Refusals: status error with a reason (file not found, bad parameter, unreadable board).
        """
        from boardproof import decoupling_check

        every: dict = {}
        view = decoupling_check.check_decoupling_placement(
            pcb_path,
            max_pad_gap_mm=max_pad_gap_mm,
            power_nets=power_nets,
            use_name_patterns=use_name_patterns,
            capacitors=capacitors,
            ics=ics,
            offset=offset,
            limit=limit,
            detail=detail,
            every=None if detail else every,
        )
        if not every:  # detail=true (the page asked for), or a refusal
            return _shortened("check_decoupling_placement", view, pcb_path, detail)
        return list_answer.answer("check_decoupling_placement", every, project=Path(pcb_path).resolve().parent, detail=False, view=view)

    def check_passive_distance(
        pcb_path: str,
        passives: list[str] | None = None,
        parts: list[str] | None = None,
        max_distance_mm: float = passive_distance.DEFAULT_MAX_DISTANCE_MM,
        power_nets: list[str] | None = None,
        use_name_patterns: bool = True,
        detail: bool = False,
    ) -> dict:
        """Read-only batch check: how far does each passive sit from the pin it serves? One call covers the whole board.

        Use it to find resistors, capacitors and inductors placed far from their part (filter or divider resistors across
        the board). For decoupling capacitors use check_decoupling_placement, which measures pad edges to IC supply pins.

        A passive is a footprint R, RN, RV, RT, C, L or FB<digits>; passives (references or patterns such as "R*") replaces
        that rule. A part is any other footprint except test points, fiducials, holes, logos and net ties; parts (patterns
        such as "U*") replaces that, to stop a connector or diode next to a resistor from counting. The figure is
        distance_mm, a straight line from pad centre to pin centre (raw tokens) to the nearest part pin on the same net.
        Pads on nets named like ground (GND, AGND, VSS, 0V ...) are never measured; a ground with another name is read as a
        signal. A row's distance_mm is its nearest signal end; only a passive with no signal end (basis supply) takes it
        from a supply end, where the nearest rail pin may belong to any part. Every other connected end is compared too,
        supply ends included, for the lists ends_disagree and partly_measured below. Supply nets are found
        by name or given in power_nets (use_name_patterns false: only those). A rail with another name is read as a signal
        and can make a far passive look near: check classification.signal_nets_with_many_part_pins. References such as R?,
        RS1 or CP1 are not passives by the rule and count as parts (parts_with_passive_like_references): name them in passives.
        max_distance_mm (default 10) is a screening figure, not a design rule.

        Result: summary first (counts per kind), then passives worst first, the first 50 unless detail=true, which also
        lists every compared pad's pairing. not_measured lists the referenced passives with no distance_mm, by reason (no_net,
        only_ground_nets, no_part_pin_on_signal_net or _supply_net, duplicate_reference): nothing is known about their
        place. A footprint without a reference with two or more pad numbers and a net is in unreferenced_footprints. The
        tool cannot know which end matters, so a row whose distance_mm is within the bound while another compared end is
        over it carries farther and is listed in ends_disagree (a series resistor between two distant parts does this too),
        and a row with a compared end on a net without a part pin is listed in partly_measured (an unconnected pad is not
        such an end). Status findings (at least one over max_distance_mm), none_found (every passive measured on every
        compared end, all within), incomplete (none over, but something was not or only partly measured, ends disagree,
        nothing was checked, unreferenced_footprints is not empty, or a pattern or power_nets name matched nothing: status
        incomplete is never a clean result), error with a reason. With findings, read summary.coverage_complete too.

        The pairing is by net: it names the nearest pin, which need not be the pin the part was meant for. Not a verdict on
        layout quality, not a route check and not verify_board.
        """
        return passive_distance.check_passive_distance(
            pcb_path,
            passives=passives,
            parts=parts,
            max_distance_mm=max_distance_mm,
            power_nets=power_nets,
            use_name_patterns=use_name_patterns,
            detail=detail,
        )

    def check_vias_in_pads(
        pcb_path: str,
        references: list[str] | None = None,
        manufacturer: str | None = None,
        layer_count: int | None = None,
        copper_weight_oz: float | None = None,
        config_id: str | None = None,
        min_pad_area_mm2: float = 4.0,
        stencil_mm: float = 0.12,
        metal_fraction: float = 0.5,
        plating_mm: float = 0.02,
        detail: bool = False,
    ) -> dict:
        """Read-only batch check: open holes in soldered SMD pads (via-in-pad, thermal vias under an exposed pad) that drain solder.

        verify_board and DRC do not look at this: a board with 0.3 mm holes open under the paste gets no violation. One call
        covers every SMD pad (references: patterns such as "U*" narrow it). Holes are free board vias and the plated or
        non-plated holes of footprints, from raw tokens. Openings come from the mask and paste plots kicad-cli makes of this
        board, so tenting, margins and mask or paste graphics count as KiCad plots them.

        pads: one row per piece of pad copper with holes in it: holes, free_vias, under_paste, mask_state per side (open,
        partly_open, covered, not_reached), smallest pitch, hole-to-pad-edge distance, gap from a covered hole to the next
        opening, barrel_copper_mm2, hole_volume_mm3 against solder_volume_mm3 (paste opening x stencil_mm x metal_fraction,
        an estimate; the assumptions are in the result). Every hole and every finding is in the result with detail=true, or in the
        file of a long answer.
        findings, by kind: open_hole_under_paste; open_hole_in_solder_opening (open, beside the paste);
        open_hole_in_bare_opening (pad without paste); covered_on_far_side_only (open on the solder side, closed on the other:
        a known cause of voids); hole_volume_exceeds_solder; hole_crosses_pad_edge; hole_beside_pad_in_opening;
        thin_mask_beside_hole (covered, but under 0.05 mm of mask to an opening); free_via_in_pad (the footprint does not know the
        via); plugged_hole_open; fab_limit:<figure> (needs manufacturer), one per figure below the fab's.
        large_pads_without_holes lists soldered pads of at least min_pad_area_mm2 with no hole, for information.

        A hole marked filled or capped in the board file is not judged as open. The mark is not in the plots, so the fab order
        must state it; without a manufacturer, or with a fab whose profile does not hold that process, the status is
        incomplete. Tell the user which process the order needs.

        A finding the user accepts stays listed with accepted_reason. Decisions are read from the JSON file named in
        accepted_file: {"accepted": [{"pad": "U1.21", "side": "front", "kinds": ["hole_volume_exceeds_solder"], "holes": 63,
        "max_drill_mm": 0.2, "reason": "..."}]}. Add an entry only for a decision the user made, in their words. More holes on that
        pad number and side than accepted, a larger drill or a reference used twice reopens it (accepted_but_changed).

        Status: findings; incomplete (none open, but something was not read or not proven: summary.coverage_gaps, unmeasured);
        findings_accepted (only accepted ones); none_found; error. With findings, read coverage_gaps too. Incomplete is
        never a good result. Writes nothing. Not verify_board.
        """
        from boardproof import pad_vias

        result = pad_vias.check_vias_in_pads(
            pcb_path, references=references, manufacturer=manufacturer, layer_count=layer_count, copper_weight_oz=copper_weight_oz,
            config_id=config_id, min_pad_area_mm2=min_pad_area_mm2, stencil_mm=stencil_mm, metal_fraction=metal_fraction,
            plating_mm=plating_mm, detail=True if isinstance(detail, bool) else detail,
        )
        return _shortened("check_vias_in_pads", result, pcb_path, detail)

    def check_ground_copper_paths(
        pcb_path: str,
        grid_mm: float = 0.1,
        max_detour_ratio: float = 3.0,
        min_excess_mm: float = 5.0,
        ground_nets: list[str] | None = None,
        power_nets: list[str] | None = None,
        use_name_patterns: bool = True,
        ics: list[str] | None = None,
        capacitors: list[str] | None = None,
        detail: bool = False,
    ) -> dict:
        """Read-only batch check: how far apart are the ground pads of each IC through COPPER, against the straight gap?

        DRC and verify_board count a ground pad as joined when any copper reaches it. A pour split by one track, a thin web or a
        long detour shows no DRC violation while two ground pins of an MCU are tens of mm of copper apart (one real board: about 100 mm).
        This check puts the stored fill (filled_polygon), tracks, arcs, vias and pads of each ground net on a grid (grid_mm,
        default 0.1) per copper layer, lets vias and through-hole pads link layers, and finds the shortest path pad edge to pad
        edge. One call covers the whole board: every IC (U<digits>) with two or more ground pads on one ground net gets a row
        (ics: pads, status, worst pair), and every capacitor (C<digits>) with a ground pad and a supply pad gets a row for the
        path from its ground pad to the ground pads of the IC on its supply net with the nearest supply pad (capacitors).
        Each pair carries path_mm (grid path, approximate), straight_mm (gap between the two pad edges), centre_distance_mm
        and excess_mm. Row status: ok; long_path (path - straight > min_excess_mm and path > max_detour_ratio * straight; the
        defaults 5 mm and 3 are this tool's, not a datasheet or fab rule); no_copper_path (no path on the grid: a true split,
        or a web narrower than grid_mm: lower grid_mm to tell); incomplete (the net could not be put on the grid: a zone with
        no stored fill, a net over the cell cap (raise grid_mm), a pad with no readable copper), shown instead of
        long_path or no_copper_path when the reading was incomplete, never as ok. A fine path stays ok: it runs over less copper
        than the board has, so it is an upper bound. Rows come worst first. A capacitor row is judged by the capacitor's own path (the nearest ground pad of its IC, shown as
        nearest); the IC's split between its own pads stays in the IC row. The top-level status is findings when any row is not ok
        (not a pass word), nothing_checked when there is no row, else ok: read the rows.

        Honest limits: the figures are approximate (octile grid steps read up to about 8 percent long on a diagonal; a pad is
        drawn as the copper that is surely there, and one with more or unmeasured copper turns a bad path incomplete); the stored fill is read as it is in the file, a stale fill is not detected
        here (verify_board's stored_fill and refilled copy are the check for that, so refill and verify first); not a verdict on layout
        quality (verdict_is_layout_quality is always false), not DRC and not verify_board. summary has no pass word:
        all_checked_paths_ok is true only when something was checked and every row is ok; coverage_complete is false whenever
        nothing was checked, something was skipped (skipped names an IC with one ground pad on a net, a capacitor with no
        supply pad or no IC on its supply net, an unnumbered ground pad), a row is incomplete or a named reference is unknown;
        read both, and never report all_checked_paths_ok alone. Ground nets are found by name (GND, AGND, VSS ...) or named in
        ground_nets; supply nets as in check_decoupling_placement (power_nets, use_name_patterns); ics and capacitors replace the
        reference rules. More than 12 ground pads on one IC: only the pairs with the first pad are measured
        (pairs_scope says so, and coverage_gaps names partial_pair_scope). By default a row has worst (or nearest) and pairs_total; detail=true adds every pair.
        Needs numpy, Pillow and scipy (the krt extra); a missing one is an error naming it.
        Refusals: status error with a reason (file not found, bad parameter, unreadable board).
        """
        from boardproof import copper_path_check

        result = copper_path_check.check_ground_copper_paths(
            pcb_path,
            grid_mm=grid_mm,
            max_detour_ratio=max_detour_ratio,
            min_excess_mm=min_excess_mm,
            ground_nets=ground_nets,
            power_nets=power_nets,
            use_name_patterns=use_name_patterns,
            ics=ics,
            capacitors=capacitors,
            detail=True if isinstance(detail, bool) else detail,
        )
        return _shortened("check_ground_copper_paths", result, pcb_path, detail)

    def find_cut_off_zone_areas(
        pcb_path: str,
        nets: list[str] | None = None,
        min_area_mm2: float = 1.0,
        grid_mm: float = 0.25,
        margin_mm: float = 0.25,
        via_size_mm: float = 0.6,
        via_drill_mm: float = 0.3,
        detail: bool = False,
    ) -> dict:
        """Read-only batch check: copper areas that a zone fill dropped because tracks enclose them with no connection (island removal), each with a proposed stitching via.

        Zone fill removes islands, and DRC says nothing about copper that is simply missing: a stretch of a ground pour enclosed by
        tracks of other nets is left empty and was found by eye. This check works per copper layer on a grid (grid_mm, default 0.25): a
        cell counts when it is inside the net's zone outline and the board outline, further than the zone clearance plus margin_mm
        from any copper of another net (tracks, arcs, vias, pads, holes, the stored fill of other nets), outside any rule area that
        forbids copper pour, and not covered by the stored fill or by copper of the same net. Connected cells above min_area_mm2 are
        listed in areas (net, layer, area_mm2, centre, bbox), largest area first. Each has proposed_via, a point where a through via
        (via_size_mm, via_drill_mm) keeps the clearance on every copper layer and the stored fill or copper of the same net on another
        layer lies under it (connects_to_layer), or null with a reason. nets omitted: every zone net. One call covers the board.

        Honest limits: approximate (the figures are good to about one cell; an area or a gap narrower than 3 grid cells, 0.75 mm by default, is dropped by a 3x3 opening); it reads the STORED fill, so refill the zones first (a
        stale fill is not detected here); clearance is the zone's own (connect_pads clearance, default 0.5 mm), not a net class or a
        custom rule; cells at the board edge are not looked at; board-level copper text (an estimated box) and copper lines, arcs, rectangles, circles and polygons are read as foreign copper, a text box, a curve or a footprint item on a copper layer makes coverage incomplete (unreadable); zones inside footprints are not read; a proposed
        via is not a DRC result and nothing here places it (propose_stitching_vias and confirm_stitching_vias do). Status: findings (areas listed),
        none_found (every net and layer was read and nothing was found; read it with summary.coverage_complete), incomplete (a zone with
        no stored fill, an outline with an arc, a grid over the cell cap: never none_found), nothing_checked (no zone of the named nets).
        Not a verdict on the board and not verify_board. Needs numpy, Pillow and scipy (the krt extra). Refusals: status error with a
        reason (file not found, bad parameter, an Edge.Cuts that is not one closed outline, unreadable board).
        """
        from boardproof import zone_islands

        result = zone_islands.find_cut_off_zone_areas(
            pcb_path, nets, min_area_mm2, grid_mm=grid_mm, margin_mm=margin_mm, via_size_mm=via_size_mm, via_drill_mm=via_drill_mm
        )
        return _shortened("find_cut_off_zone_areas", result, pcb_path, detail)

    def find_track_jogs(
        pcb_path: str,
        nets: list[str] | None = None,
        jog_max_mm: float = 1.0,
        angle_tol_deg: float = 0.5,
        detail: bool = False,
    ) -> dict:
        """Read-only batch check: per net and layer, every small sideways step (jog), small U-turn (hook) and segment off the 45 degree grid, as a sorted text list for diffing two board stages.

        Metrics such as via count and length can improve while the routing still looks worse by eye; this lists what the eye
        sees. From the raw (segment) tokens: a jog is three consecutive segments of one net and layer where the first and third
        are parallel and point the same way, the middle one is not parallel, and the sideways offset is below jog_max_mm (default
        1.0); a hook is the same with the third pointing back; off_angle is a segment not at a multiple of 45 degrees within
        angle_tol_deg (default 0.5); zero_length is a segment under 1 micrometre. A joint with a via, a pad, a third segment or an
        arc ends the run. A pad is on a joint when its copper on that layer covers it (the pad's layers and its exact circle, oval,
        rect or roundrect outline, rotated); a pad of another shape near a joint also ends the run and makes the result incomplete. Each finding has net, layer, kind, from and to (the middle or the off-angle segment's ends, page frame mm), uuids and
        offset_mm or angle_deg. Each jog also has straight_piece: the straight replacement on the first or the third
        segment's line (same width and layer; the better of the two), its smallest copper-edge distance_mm to copper of other
        nets on that layer (tracks, vias, pads, saved zone fill), nearest, required_mm (the larger net-class clearance of the
        two nets, or the board minimum) and status free, blocked (distance 0 or below required_mm), or unknown (only stored
        fills of other nets stand against the piece, listed in refill_nets: a refill would draw them back, and nothing here refills; an arc, a pad
        outline not proven, an unreadable item, a .kicad_dru rule, no project file or one with clearances KiCad is not shown
        to apply as written; reasons says which), never free when unknown. Only the piece is measured, not the joints it moves; keepout rule areas are not read, so a free piece may
        cross a track keepout; copper farther than the largest clearance plus 1 mm is not looked at (distance_mm null).
        Each jog also has in_bundle: true when a track of another net beside straight_piece, at or beyond the pair's
        clearance edge to edge (above 0 when the clearance is unknown), meets report_track_bundles' neighbour test at its
        defaults (parallel within 1 degree, overlapping, centre distance at most 1.0 mm), listed in
        bundle_neighbours (net, distance_mm); null with in_bundle_reason when none is found but an unreadable track or a
        foreign arc may hide one; else false. summary.jogs_in_bundle counts the true ones.
        Run time: under 1 s (pic_programmer), 5 to 10 s (coldfire, 214 jogs), 30 to 50 s (video demo, 1136 jogs). nets omitted: every net.
        Size: a summary by default, at most 12000 bytes: counts_by_kind and findings_count over every finding, then findings with the worst of each kind first (largest offset or angle off the grid), at most 10, fewer when the cap needs it; every shortened list x has x_left_out. detail=true lists every one, sorted by line. Each finding is listed once, with line: one tab-separated text line, sorted, with no uuid and no file order in it, so two stages diff.

        Honest limits: only the three-segment form is read (a step of two diagonals, or one with a via, pad or arc on a joint, is
        not); arcs are not analysed, they end a run and are counted in summary.arcs_not_checked; the offset is between the two
        lines, not track edges. Status: findings (listed; read summary.coverage_complete, and incomplete_reasons when it is false),
        none_found (every segment was read, no arc, nothing found), incomplete (an unreadable track item, an arc beside no finding, or a
        net that is not on the board: never none_found), nothing_checked (no segment of the named nets). Not a verdict on the board
        and not verify_board. Refusals: status error with a reason (file not found, bad parameter, unreadable board).
        """
        from boardproof import finder_summary, track_jogs

        found = track_jogs.find_track_jogs(pcb_path, nets, jog_max_mm, angle_tol_deg, detail=True)
        return finder_summary.view("find_track_jogs", found, detail)

    def find_track_width_changes(
        pcb_path: str,
        nets: list[str] | None = None,
        straight_tol_mm: float = 0.001,
        detail: bool = False,
        all_joints: bool = False,
    ) -> dict:
        """Read-only batch check: per net and layer, every joint on a straight run where the track width changes, as a sorted text list for diffing two board stages.

        Routers leave pieces of odd width that DRC does not report. From the raw (segment) tokens: a width change is a joint where
        exactly two segments of one net and layer meet end to end with nothing else there (no third segment end or segment passing
        through it, no via of the net, no pad, no arc end), the joint lies between the two outer ends and at most straight_tol_mm
        (default 0.001, at most 0.5) off the line through them, and the widths differ. A pad is at the joint when its copper on
        that layer covers it (its layers and exact circle, oval, rect or roundrect outline, rotated); a pad of another shape there
        also cuts the joint and makes the result incomplete. Each finding has net, layer, joint (page frame
        mm), widths_mm and lengths_mm (both pieces, ordered from the outer end with the smaller coordinates) and offset_mm. nets omitted:
        every net. Size: a summary by default, at most 12000 bytes: findings_count over every finding, then findings with the worst of each kind first (largest width step), at most 10, fewer when the cap needs it; every shortened list x has x_left_out. detail=true lists every one, sorted by line. Each finding is listed once, with line: one tab-separated text line, sorted, with no uuid and no file order in it, so two stages diff.

        all_joints=true adds the field all_joints and changes nothing else. changes: every other joint, via and pad where pieces of different width meet
        (counts_by_kind, changes_count, the first 50; detail: all), kind bend, branch (three or more ends, or an end on the body of another
        piece), via, pad (every piece of the net on that via or pad, whatever its layer), arc (a joint with an arc end), doubled (one piece on top of the other) or straight (one findings leaves out); each with net,
        layers, at, widths_mm, line. nets: per net the segments, arcs and length_mm_by_width (arcs included, doubled pieces counted twice), most widths
        first (20; detail: all). Pieces that cross without an end there are not listed. not_read, incomplete_reasons and not_counted say what is missing there. status and summary do not speak of it.

        Honest limits of findings: arcs are not analysed, an arc end cuts a joint and arcs are counted in summary.arcs_not_checked; whether a
        width is allowed is not judged. Status: findings (listed; read summary.coverage_complete, and incomplete_reasons when it is
        false), none_found (every segment was read, no arc, nothing found), incomplete (an unreadable track item, a layer the board
        lacks, an arc beside no finding, or a net that is not on the board: never none_found), nothing_checked (no segment of the
        named nets). Not a verdict on the board and not verify_board. Refusals: status error with a reason (file not found, bad
        parameter, unreadable board).
        """
        from boardproof import finder_summary, track_width_changes

        found = track_width_changes.find_track_width_changes(pcb_path, nets, straight_tol_mm, True, all_joints)
        return finder_summary.view("find_track_width_changes", found, detail)

    def report_critical_nets(
        pcb_path: str,
        nets: list[str],
        neighbour_max_mm: float = 1.0,
        parallel_tol_deg: float = 1.0,
        opposite_margin_mm: float = 0.0,
        detail: bool = False,
    ) -> dict:
        """Read-only batch report for named critical nets (sense lines, differential pairs): per net its track length, via count, same-layer neighbour nets and opposite-layer copper, as text lines for diffing two board stages.

        From the raw (segment), (arc) and (via) tokens, page frame mm. Per net: length_mm (centreline length of its segments and
        arcs, in total and per layer), vias (its via count), neighbours (per layer and other net: parallel_mm, the length of the
        net's segments that run alongside that net's segments, parallel within parallel_tol_deg (default 1.0) and counted once, and
        min_gap_mm, the smallest centreline distance minus both half widths over all segment pairs, negative when the copper
        overlaps; only pairs within neighbour_max_mm (default 1.0) are listed) and opposite (for a net track on F.Cu or B.Cu:
        per other net on the other outer layer, overlap_mm, the length of the net's centreline lying over that net's segment
        copper, widened by opposite_margin_mm (default 0), counted once). lines is the same as one text line per row, tab separated,
        with no uuid and no file order in it, so the lines of two stages diff: lines[0] is a header naming the scope
        (neighbour_scope tracks_only, also a field of the result) and the rows after it are sorted. nets is required (a list of net names).

        Honest limits: neighbours and opposite copper come from tracks only, so pads, vias, zones and arcs of other nets are not measured
        and a smaller gap to one of them can exist;
        the gap is a centreline figure, not a DRC clearance; the opposite layer is the other outer layer (a track on an inner layer
        has none and makes the result incomplete); length is copper centreline length, not a delay or an impedance. Status: listed
        (every named net was read, with no arc on the board, no inner-layer track and nothing unreadable; summary.rows_complete says
        so; it says nothing about neighbours beyond tracks_only), incomplete (an arc anywhere on the board, an inner-layer track, an
        unreadable item, a net that is not on the board or has no track or via: the rows found stay listed, read incomplete_reasons;
        unreadable items make the result incomplete, never listed),
        nothing_checked (no named net has a track or via). Not a verdict on the board and not verify_board. Refusals: status error
        with a reason (file not found, bad parameter, empty nets, unreadable board).
        """
        from boardproof import critical_nets

        result = critical_nets.report_critical_nets(pcb_path, nets, neighbour_max_mm, parallel_tol_deg, opposite_margin_mm)
        return _shortened("report_critical_nets", result, pcb_path, detail)

    def find_alignment_offsets(
        pcb_path: str,
        tol_mm: float = 0.15,
        floor_mm: float = 0.001,
        neighbour_max_mm: float = 3.0,
        detail: bool = False,
    ) -> dict:
        """Read-only batch check: every via and test-point pad that sits just off a line, as a sorted text list for diffing two board stages.

        A line is the same x (axis x, a column) or the same y (axis y, a row) as a neighbour of the same kind (via with via,
        test-point pad with test-point pad, centres within neighbour_max_mm, default 3.0), or the axis of a horizontal or
        vertical segment of the item's own net that ends on the item (a via by its size; a test-point pad by its copper on the
        segment's layer: its layers and exact circle, oval, rect or roundrect outline, rotated; another pad shape makes the result
        incomplete). An item is listed when its offset from that line is above
        floor_mm (default 0.001; below it the item counts as aligned) and at most tol_mm (default 0.15). From the raw via, segment
        and pad tokens; pad positions use the footprint's raw (at) and rotation. A test point is a footprint with reference TP
        followed by a digit, or a library id naming TestPoint. Each finding has kind (neighbour or track), axis, offset_mm, item and
        other (labels with net and page-frame mm position) and item_at and other_at.
        Size: a summary by default, at most 12000 bytes: counts_by_kind and findings_count over every finding, then findings with the worst of each kind first (largest offset), at most 10, fewer when the cap needs it; every shortened list x has x_left_out. detail=true lists every one, sorted by line. Each finding is listed once, with line: one tab-separated text line, sorted, with no uuid and no file order in it, so two stages diff.

        Honest limits: other pads are not read; a via is not compared with a test point; diagonal segments and arcs are not axes.
        Status: findings (listed; read summary.coverage_complete), none_found (every via and test point was read and nothing
        found), incomplete (an unreadable via, segment, test-point footprint or pad and no finding: never none_found),
        nothing_checked (no via and no test point). Not a verdict on the board and not verify_board. Refusals: status error with
        a reason (file not found, bad parameter, unreadable board).
        """
        from boardproof import alignment_offsets, finder_summary

        found = alignment_offsets.find_alignment_offsets(pcb_path, tol_mm, floor_mm, neighbour_max_mm, detail=True)
        return finder_summary.view("find_alignment_offsets", found, detail, takes_nets=False)
    def check_testpoint_distances(
        pcb_path: str,
        testpoints: list[str] | None = None,
        probe_mm: float = 0.5,
        solder_mm: float = 0.2,
        detail: bool = False,
    ) -> dict:
        """Read-only batch check: every test point against the copper a slipping probe or flowing solder can reach.

        verify_board and DRC do not look at this: KiCad checks no clearance between pads of one net, and the clearance of two
        nets is far below what a probe needs. One call covers every test point (testpoints: references narrow it). A test
        point is a footprint with reference TP followed by a digit, or a library id naming TestPoint; testpoints_found counts
        them by either.

        rows: one per test point pad, worst first. result: finding (copper of another net is closer than probe_mm, default
        0.5), unknown (copper that could be that close is not measured: not_measured says what), clear. nearest_pad: the
        nearest pad of another net on a side the test point has copper on, with part, pad, net, distance_mm between the
        copper outlines and exposed (no mask over it). under_probe_mm: everything closer than probe_mm, pads and also a via,
        track or zone fill of another net where no mask covers it. Exposed copper that is none of these (a graphic, a text) has
        no known net here, so within probe_mm it gives unknown, never clear. distance_is at_least: the
        exact shape or the net is not known. exposed_on: the sides on which the mask is open over the test point itself.
        solder_notes: pads of the same net on other footprints whose mask opening is closer than solder_mm (default 0.2) to
        that of the test point: mask_between_mm (0: no mask between them) and copper_gap_mm. Solder can flow across. Notes, not
        findings; they do not change result or status. solder_judged false: the notes can lack some.

        Pad shapes come from the raw tokens, mask openings and exposed copper from the plots kicad-cli makes, so margins,
        tenting, graphics and text count as KiCad plots them. Zone fill is the stored fill: refill first.
        Size: counts come first; rows and solder_notes and the lists in a row are whole, in the result or in the file of a long answer.
        Status: findings (read counts_by_kind for unknown rows as well); incomplete (no finding, but a test point is unknown or
        a name in testpoints was refused); none_found (every test point checked is clear); nothing_checked (no test
        point). Not a verdict on the board and not verify_board.
        """
        from boardproof import testpoint_distance

        result = testpoint_distance.check_testpoint_distances(
            pcb_path, testpoints, probe_mm, solder_mm, True if isinstance(detail, bool) else detail)
        return _shortened("check_testpoint_distances", result, pcb_path, detail)

    def report_mask_opening_distances(pcb_path: str, min_mm: float | None = None, detail: bool = False) -> dict:
        """Read-only: how close tracks, vias and zone fills of other nets come to each solder mask opening, on both sides.

        Openings: pads, untented vias, tracks with a mask layer, and mask drawings (graphics, texts, tables, mask zones;
        a drawing is on no net). One row per opening for the nearest track, arc, via or zone fill of another net, and one
        for each that lies inside the opening (bare=true: it is exposed), bare rows first, then smallest distance.
        distance_to_opening_mm and distance_to_copper_mm (to the opening's own copper, null where it has none); with
        min_mm each row has below_min. One call covers the board. KiCad's solder_mask_bridge DRC gives no distance and
        does not report a drawing's opening near copper of one net.

        Status: findings (a bare or below_min row), none_found (min_mm given, no row below it), measured (no min_mm, no
        bare row), incomplete (something was not read, or what was read and KiCad's own plot of the openings differ;
        unread names it, never read this as none found), error (bad input). Zone copper is the stored fill and what a
        refill of a scratch copy adds to it (a row says so), so a stale fill of a board zone hides
        nothing; a zone inside a footprint counts with its stored fill alone.
        rows holds the first 50 unless detail=true. Pads and copper graphics or texts are not compared (not_checked).
        Needs kicad-cli. Not a DRC run and not verify_board.
        """
        from boardproof import mask_opening_distance

        return mask_opening_distance.report_mask_opening_distances(pcb_path, min_mm=min_mm, detail=detail)

    def report_track_bundles(
        pcb_path: str,
        max_pitch_mm: float = 1.0,
        parallel_tol_deg: float = 1.0,
        outlier_max_mm: float = 3.0,
        pitch_spread_tol_mm: float = 0.05,
        detail: bool = False,
    ) -> dict:
        """Read-only batch report of track bundles: per copper layer, groups of parallel tracks of different nets laid close together, with their pitch, overlap and outliers, as sorted text lines for diffing two board stages.

        From the raw (segment) tokens, page frame mm. Two segments of different nets on one layer are neighbours when they are
        parallel within parallel_tol_deg (default 1.0), overlap along their direction and their centrelines are at most
        max_pitch_mm (default 1.0) apart; a bundle is a connected group of neighbours. Per bundle: layer, direction_deg (0 to 180
        from +x, y down), nets, pitch_median_mm, pitch_min_mm and pitch_max_mm (centre-to-centre spacing of neighbour pairs with
        no other member between them), overlap_mm (the length along the direction where a neighbour pair overlaps), members (net,
        from, to) and outliers (per other net: a segment that runs the same way and overlaps a member but lies further than
        max_pitch_mm and at most outlier_max_mm (default 3.0) away, a candidate to join; distance_mm, overlap_mm). uneven_pitch is
        true for a bundle of three or more tracks whose largest and smallest pitch differ by more than pitch_spread_tol_mm
        (default 0.05; pitch_spread_mm); a pair is never uneven. target_pitch_mm is the members' common width plus the clearance
        of their nets from the project's net classes (at least the board minimum), or null when the widths differ or a width,
        the project, a net's clearance or a custom rules file would be needed: it is never guessed. lines is the
        same as one text line per bundle, per uneven_pitch and per outlier, tab separated, sorted, with no uuid and no file order in it.
        Size: a summary by default, at most 12000 bytes: counts_by_kind (uneven_pitch True or False) and bundles_count over every bundle,
        then bundles with uneven ones first, largest spread first, at most 10, fewer when the cap needs it; lines are left out
        and every shortened list x (a bundle's members and outliers too) has x_left_out. detail=true returns every bundle, member and line.

        Honest limits: arcs are not analysed (summary.arcs_not_checked); the pitch is a centreline figure, not a copper gap; a
        bundle that bends is one bundle per straight direction; pads, vias and zones are not read. Status: findings (bundles
        listed; read summary.coverage_complete and incomplete_reasons), none_found (every segment was read, no arc, no bundle),
        incomplete (an arc, an unreadable segment, a missing or non-copper layer or a missing net, with no bundle: never
        none_found), nothing_checked (no segment). Not a verdict on the board and not verify_board. Refusals: status error with a
        reason (file not found, bad parameter, unreadable board).
        """
        from boardproof import finder_summary, track_bundles

        found = track_bundles.report_track_bundles(pcb_path, max_pitch_mm, parallel_tol_deg, outlier_max_mm, pitch_spread_tol_mm)
        return finder_summary.view("report_track_bundles", found, detail, takes_nets=False)

    def find_zone_fill_pieces(pcb_path: str, nets: list[str] | None = None, detail: bool = False) -> dict:
        """Read-only batch report: per zone net and copper layer, every separate piece of the stored zone fill, with its area, vias, pads and an island flag.

        The fill is the stored (filled_polygon) one, so the figures are as of the last fill. Pieces of one net and layer that
        touch are one piece. Each piece has net, layer, area_mm2, vias (vias of the net whose disc touches the piece on a layer
        they span), pads (pads of the net whose copper on that layer touches it), box (page frame mm) and island:
        no_via_no_pad, pads_no_via (pads but no via and no through-hole pad linking it to another layer) or null. totals give
        the area and piece count per net and layer, to compare two fills. nets omitted: every net with a zone.
        Size: a summary by default, at most 12000 bytes: counts_by_kind by island and pieces_count over every piece, then pieces with the worst of each kind first (islands first, then the largest), at most 10, fewer when the cap needs it; every shortened list x has x_left_out. detail=true lists every one, sorted by line. Each piece is listed once, with line: one tab-separated text line, sorted, with no uuid and no file order in it, so two stages diff.

        Honest limits: tracks are not counted (a piece reached only by a track reads as no via and no pad); a pad counts where
        copper that is surely there touches. Status: listed (every zone of the nets was read and has a stored fill),
        incomplete (a zone with no stored fill on a layer, an unreadable polygon, via or pad, a pad whose outline is not known and may touch, a named net with no zone, or a zone inside a footprint (not read):
        never listed), nothing_checked (no filled zone). Not a verdict on the board and not verify_board. Refusals: status
        error with a reason (file not found, bad parameter, unreadable board).
        """
        from boardproof import finder_summary, zone_fill_pieces

        found = zone_fill_pieces.find_zone_fill_pieces(pcb_path, nets, detail=True)
        return finder_summary.view("find_zone_fill_pieces", found, detail)

    async def report_copper_width(
        pcb_path: str,
        nets: list[str],
        pads: list[str] | None = None,
        resolution_mm: float = 0.005,
        detail: bool = False,
        cuts: list[dict] | None = None,
        ctx: Context | None = None,
    ) -> dict:
        """Read-only batch report: the narrowest copper width between pads of a net, over tracks, vias, pads and the stored zone fill, with where it is.

        For every pair of pads of each net in nets (or of the pads named in pads as "REF.number"; a net holding none of
        them is listed in nets_without_named_pads; at most 100 pairs per call): width_mm is the narrowest point of the widest single path, the largest disc that can travel from pad to
        pad through the copper with every drill cut out; bottleneck gives the layer, the two items of the path it lies between, x_mm, y_mm and what copper is there (on);
        x_mm and y_mm are one spot on one way between those items where the copper is within 4 resolution_mm of that
        width (with several such spots, one of them), null when none is found;
        per_layer is the narrowest part of the reported path on each layer it uses; single_layer is the figure staying on
        one layer (only for layers both pads are on; null: no drawn copper joins them there, or "below_resolution");
        a path uses no via twice, and drills that overlap count as one. Pads of one footprint with the same number are
        one pad (reaching any counts). Board-edge cutouts and slots are not cut out of the copper.
        via_transitions lists the vias and plated pads the reported path changes layer through, with barrel circumference.
        It is NOT proof that a power path is good: paths do not add up parallel copper, via barrels are not widths, and it
        says nothing about resistance, current density, heating or length (a wide path can still crowd the current).
        The figure never exceeds the drawn copper and is at most resolution_mm (default 0.005) and 0.2 percent under it.
        A net with a zone needs kicad-cli: one refill of a scratch copy confirms the stored fill; nothing is saved.
        cuts: 1 to 10 objects {"net": "VBUS", "source": ["J1.1", "J1.2"], "sink": ["U3.5"]} (net one of nets; the pads of a side
        are one terminal over their whole copper). Adds cuts to the result: total_width_mm, the minimum cut between the two
        sides, which is the copper width added over all parallel routes and layers; per_layer_mm and barrels_mm split it (they
        add up to it); neck says where the cut lies (layer, x_mm, y_mm, width_mm; the 10 widest of neck_places parts);
        barrels_in_cut lists the vias and plated pads it goes through, each counted with at most its drill circumference.
        total_width_mm is a lower bound: never over the real cut of the drawn copper; it can be under it (see cuts_accuracy
        and cuts_not_checked), no bound is stated. It is NOT an equal share of current per route and no current rating. A cut on a
        large ground net can take minutes. A cut row without a figure (total_width_mm null) has status no_path (no drawn
        copper joins the sides) or incomplete (the reasons above, pads that touch, copper joining them narrower than about
        0.01 mm, more than 40000 triangles, a solver time limit, no scipy). pads selects only the single-path pairs, not cuts.
        Size: counts come first (counts_by_kind by path status); paths holds the 50 narrowest, detail=true all.

        Status: measured (paths are measured or no_path: no drawn copper joins the two pads; footprint copper graphics
        and copper graphics without a net are not drawn), incomplete (arc tracks, custom, trapezoid, chamfered or
        padstack pads, via padstacks, vias with rings on the end layers only, backdrilled or post-machined holes on the net or over its copper, footprint zones or netted copper graphics, an unreadable drill, a stale, unfilled or
        unconfirmed zone fill, copper narrower than resolution_mm, an unsettled via search or an unknown net: the
        affected paths have width_mm null),
        nothing_checked (no pad pair). Not DRC, not a verdict on the board and not verify_board. Refusals: status error
        with a reason (file not found, bad parameter, unknown pad, more than 100 pairs, unreadable board, a bad cut or one with a pad its net has not).
        """
        from boardproof import _cancellable_child, copper_width

        return await _cancellable_child.run_cancellable(
            lambda cancel, progress: copper_width.report_copper_width(
                pcb_path, nets, pads, resolution_mm, detail, cuts, cancel=cancel, progress=progress),
            ctx,
        )

    async def compare_copper_width(
        before_pcb_path: str,
        after_pcb_path: str,
        nets: list[str],
        pads: list[str] | None = None,
        tolerance_mm: float = 0.05,
        resolution_mm: float = 0.005,
        detail: bool = False,
        time_limit_s: float = 120.0,
        ctx: Context | None = None,
    ) -> dict:
        """Read-only batch report: which paths between pads got narrower copper from one state of a board to another, where, and what stands there now.

        For a change that breaks no rule and can still take copper from a power path: a moved part or test point, a new or
        edited zone. Both boards are measured as report_copper_width does it (its limits hold here
        too); nets and pads are its arguments: every pair of the pads of each net, or of the pads named as "REF.number",
        at most 100 pairs. Pads are matched by that name. before_pcb_path is a copy kept from before the change, with its
        .kicad_pro and .kicad_dru beside it, because a net with a zone needs one kicad-cli refill of a scratch copy per
        board. Nothing is saved.
        Per path: change, before_mm, after_mm, difference_mm. change is narrower or wider (by more than tolerance_mm),
        lost (joined before, no drawn copper joins the pads now), joined (the reverse), not_calculated (the time limit was
        reached before this path was measured, or the worker ended early), unknown (one side is not measured:
        not_measured_on; never counted as unchanged), within_tolerance, or no_path (on both boards).
        time_limit_s (5 to 3600, default 120) counts for the whole call, the refills included. When it is reached, the paths
        measured so far are returned and every other one has change not_calculated with null widths and is named in incomplete_reasons
        (reached before the pad pairs are known: paths is empty and incomplete_reasons says so).
        place is the narrowest spot of the path on the board named in place_of: after, or before for a lost path (the
        break itself is not located); on lists the net's own copper there. The way can have moved: place need not be where
        copper was taken. near lists what lies within 2 mm of the disc that just fits there on the after board: pads, vias,
        tracks, zones, rule areas without copper fill and board edges with net and distance_mm from the spot (of the
        path's own net only drilled holes; copper graphics are not listed). same_before is false when the before board
        does not have that item at that distance: look at those first. If all are true, no listed item explains the loss:
        the net's own copper there can have shrunk, or a wider way elsewhere was lost. x_mm and y_mm are null and near is
        empty (near_count null) when the spot is not located. The fill of other nets' zones is the stored one, not confirmed by a refill.
        Only the narrowest place is compared: copper lost where the path is still wider is never seen. For example, a pad joined to its
        zone by thermal spokes is often that place itself and hides a loss in the zone behind it: narrowest_at_end_pad_count
        counts the within_tolerance paths whose narrowest place lies within 1 mm of an end pad or is not located (detail=true marks them).
        For those name other pads of the net, with a solid connection.
        Size: counts_by_kind counts every path; paths holds the changed, not_calculated and unknown ones (first 50) with 5 near items each,
        detail=true every path and item. tolerance_mm must be at least resolution_mm. near_not_read names items that could not be read for near.

        Status: measured, incomplete (at least one path or net is unknown or not_calculated; read incomplete_reasons), nothing_checked. A
        narrower path is not an error by itself: not DRC, not a verdict on the board and not verify_board. Parallel copper, via
        barrels and length are not compared; report_copper_resistance on each board shows them. Refusals: status error with
        a reason (file not found, the same file twice, bad parameter, a pad on neither board, more than 100 pairs,
        unreadable board).
        """
        from boardproof import _cancellable_child, copper_width_compare

        return await _cancellable_child.run_cancellable(
            lambda cancel, progress: copper_width_compare.compare_copper_width(
                before_pcb_path, after_pcb_path, nets, pads, tolerance_mm, resolution_mm, detail, time_limit_s,
                cancel=cancel, progress=progress),
            ctx,
        )

    async def report_copper_resistance(
        pcb_path: str,
        paths: list[dict],
        copper_temp_c: float = 20.0,
        via_plating_um: float = 20.0,
        copper_um: float | dict[str, float] | None = None,
        tolerance_percent: float = 2.0,
        time_limit_s: float = 120.0,
        image_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict:
        """Read-only batch report: DC resistance, voltage drop, loss and where the current crowds, between pads of a net, over tracks, vias, pads and the stored zone fill.

        paths: 1 to 20 objects {"net": "VBUS", "source": ["J1.1", "J1.2"], "sink": ["U3.5"], "current_a": 5}; the pads
        ("REF.number"; all pads of a part with that number) of one side are one terminal. One net per path: ask a path through a shunt or fuse net by net.
        Each measured path has resistance_mohm and resistance_range_mohm (a calculated lower and upper bound of the drawn model, at most
        tolerance_percent apart, 0.1 to 20), voltage_drop_mv, loss_w, loss_by_layer_w, loss_in_barrels_w, busiest_barrels (the 5 vias or
        plated pads with the most current) and tightest_spots: up to 3 places at least 2 mm apart (per layer) with the highest
        sheet current, averaged over the copper within a 0.5 mm disc. equivalent_width_mm is the width of a straight strip that would carry the whole
        current as densely; it can be far below report_copper_width's width_mm where the current crowds, and above it
        where parallel copper shares the current. on and near name the copper there.
        copper_um: copper thickness, one number or {layer: number}; omitted: the board's stackup, and without one the
        path is incomplete, never assumed. Barrel lengths come from the stackup too (two layers without one: the board thickness). via_plating_um is the plating thickness, outside the drill size. copper_temp_c is one
        temperature for all copper. A net with a zone needs kicad-cli: one refill of a scratch copy confirms the stored
        fill; the board is not written.
        time_limit_s (5 to 3600) counts for the whole call, the refill included. When it is reached, the paths calculated so far are returned and each other one has
        status not_calculated without a figure and is named in incomplete_reasons. A large ground net can take a minute per path at 2
        percent; paths of one net in one call share their mesh, so ask them together, with a larger time_limit_s if your client waits that long, or a larger tolerance_percent.
        image_dir: also write one PNG per copper layer for each measured path, with its current density in A/mm2 from the same
        solution, one scale for all its layers, and the current and tolerance in the picture (images per path); and board_map: one PNG per
        copper layer of the whole board with the highest density of all measured paths, each at its own current_a (not added up); copper thinner than a pixel is drawn one pixel wide. Paths
        without a figure are named in it and in missing_paths. For looking, no evidence: use the figures.

        Not included (see not_checked): self-heating and temperature rise, solder, leads and contacts, filled vias, other loads on the
        net, etching and plating spread. Terminals are ideal (one potential over the pad), so a made board can read higher.
        Status: measured (paths are measured or no_path: no drawn copper joins the two sides), incomplete (a path not_calculated at the time limit, a picture that could not be made; what
        report_copper_width cannot draw: arc tracks, custom, trapezoid, chamfered or padstack pads, via padstacks, vias with rings on the end layers only, backdrilled or post-machined holes on the net or over its copper,
        footprint zones, netted copper graphics, an unreadable drill, a stale, unfilled or unconfirmed zone fill; also an unknown copper thickness or
        barrel length, touching terminals, a range that did not close, no scipy: the affected paths have no figure; read
        incomplete_reasons). A calculation, not a rating, not DRC, not a verdict on the board and not verify_board.
        Refusals: status error with a reason (file not found, bad parameter, unknown pad, unreadable board or stackup).
        """
        from boardproof import _cancellable_child, copper_resistance

        return await _cancellable_child.run_cancellable(
            lambda cancel, progress: copper_resistance.report_copper_resistance(
                pcb_path, paths, copper_temp_c, via_plating_um, copper_um, tolerance_percent, time_limit_s, image_dir,
                cancel=cancel, progress=progress),
            ctx,
        )

    def find_track_detours(
        pcb_path: str,
        nets: list[str] | None = None,
        max_ratio: float = 1.5,
        min_excess_mm: float = 2.0,
        detail: bool = False,
    ) -> dict:
        """Read-only batch check: per net, every track-joined pad-to-pad connection whose track path is much longer than the straight line, as a sorted text list.

        From the raw (segment), (arc), (via), (zone) and pad tokens. Per net the track ends form a graph: segments and arcs
        (by their three points) are edges with their centreline length; an end joins another end at the same point, a via
        of the net whose disc holds it (a via links every layer) and a pad of the net whose copper on that layer covers it.
        A connection is the shortest track path from one pad to another pad of the net through no third pad; it is
        compared with the straight distance between the two pad centres and listed when ratio is over max_ratio (default
        1.5) and the excess is over min_excess_mm (default 2.0); the defaults are a coordinator proposal pending owner
        confirmation and are stated in parameters. Each detour has net, pads (REF.number), path_mm, pieces (segments and arcs on
        the path), straight_mm, ratio and excess_mm. nets omitted: every net.
        Size: a summary by default, at most 12000 bytes: detours_count over every detour, then detours with the worst of each kind first (largest excess), at most 10, fewer when the cap needs it; every shortened list x has x_left_out. detail=true lists every one, sorted by line. Each detour is listed once, with line: one tab-separated text line, sorted, with no uuid and no file order in it, so two stages diff.

        T junctions: a track is split where a track end, a via or a pad of its net meets its centreline. A net is not measured when a zone
        of it (outline or stored fill) reaches the box round any of its tracks, vias or pads, when a pad outline or via ring at a track is not proven, or a track has no width. not_measured groups
        these nets by reason with one line per net. Where copper of a net (tracks, vias, pads) touches itself, a connection is left
        out, counted per net, when the way through that place would shorten its listed figure by more than 0.5 mm or take it off the list,
        or when only that place makes it (such places are looked for only at track ends, arc points, crossings, vias and near pads: where
        tracks overlap elsewhere, as in a sharp bend, a figure can be over the copper way by more); incomplete_reasons names them per net with detail=true, per reason by default.
        Honest limits: Status: findings (read
        summary.coverage_complete), none_found (every net measured, nothing over the thresholds), incomplete (an unreadable
        item, a net not measured or a named net that is not on the board: never none_found), nothing_checked (no
        connection). Not a verdict on the board and not verify_board. Refusals: status error with a reason.
        """
        from boardproof import finder_summary, track_detours

        found = track_detours.find_track_detours(pcb_path, nets, max_ratio, min_excess_mm, detail=True)
        return finder_summary.view("find_track_detours", found, detail)

    def find_redundant_copper(
        pcb_path: str,
        nets: list[str] | None = None,
        max_exposed_mm2: float = 0.003,
        min_overlap_mm: float = 1.0,
        parallel_tol_deg: float = 1.0,
        detail: bool = False,
    ) -> dict:
        """Read-only batch report: track pieces that KiCad's dangling checks pass but that add nothing, as a sorted text list, plus T-ends and short pieces at nodes, which are tidiness findings.

        From the raw (segment), (arc), (via) and pad tokens, per net and copper layer. Kinds: dead_end_in_pad (a segment
        with a free end, no other track end, via disc or track interior of the net there, off the pad centre, both ends
        inside the same pad of its own net); fully_covered (the segment's copper less the other segments of the net on
        that layer leaves at most max_exposed_mm2, default 0.003; ends_joined 2 marks a link such as a short chamfer
        piece); parallel_overlap (two segments of the net parallel within parallel_tol_deg, default 1.0, whose copper
        overlaps along more than min_overlap_mm, default 1.0; not repeated for a fully covered piece); t_end (a free segment
        end, no other segment end of the net within 0.002 mm and no via of the net, that lies on the body of another
        segment of the net and layer, with no other segment end of the net and layer there; KiCad still joins it through the
        copper, so it is not a missing connection and the piece must not be removed on this report alone: cross_mm,
        to_hit_end_mm, piece_mm and the own-net pad label REF.n or "", without its offset from the pad centre; a via
        holds an end by any own-net via disc, its layer span is not checked); short_at_node (a segment under 0.6 mm, parameters.short_at_node_mm, with an end at a node of
        three or more segment ends: node, node_ends, length_mm). The defaults are a
        coordinator proposal pending owner confirmation and are stated in parameters. Each finding has kind, net, layer,
        start, end and its figures. nets omitted: every net.
        Size: a summary by default, at most 12000 bytes: counts_by_kind and findings_count over every finding, then findings with the worst of each kind first (longest overlap or piece), at most 10, fewer when the cap needs it; every shortened list x has x_left_out. detail=true lists every one, sorted by line. Each finding is listed once, with line: one tab-separated text line, sorted, with no uuid and no file order in it, so two stages diff. A listed piece is a candidate, not a proven removal. A fully_covered piece with ends_joined above 0 is
        a link: KiCad joins tracks by their end points, so it must not be removed without a pcb_run_drc and a
        verify_board PASS after the removal (only that PASS counts). Exact duplicates and collinear joints are merged
        by the routing toolset's merge (issue 304).

        A candidate that a copper drawing, text or zone of a footprint touches is not a finding: drawing_held lists it
        with the reason. One that only a box or outline of them reaches, or any while such copper cannot be read, is not
        decided, and the coverage is then incomplete.

        Honest limits: zone fill, pads and vias do not count as covering copper; a net with an arc, an unreadable item or
        a pad whose outline at a free end or T-end is not proven is named in incomplete_reasons. Status: findings (read
        summary.coverage_complete), none_found, incomplete (never none_found), nothing_checked (no segment). Not a
        verdict on the board and not verify_board. Refusals: status error with a reason.
        """
        from boardproof import finder_summary, redundant_copper

        found = redundant_copper.find_redundant_copper(pcb_path, nets, max_exposed_mm2, min_overlap_mm, parallel_tol_deg, detail=True)
        return finder_summary.view("find_redundant_copper", found, detail)

    def find_track_end_misses(
        pcb_path: str,
        nets: list[str] | None = None,
        max_miss_mm: float = 0.01,
        short_piece_mm: float = 0.2,
        angle_tol_deg: float = 0.5,
        detail: bool = False,
    ) -> dict:
        """Read-only batch check: per net and layer, every segment end that misses its target by micrometres, and every short piece off the 45 degree grid, as a sorted text list.

        From the raw (segment), (via) and pad tokens. near_miss: a segment end that lies more than 0 and at most max_miss_mm
        (default 0.01) from a target of the same net: another segment end on the same layer, a via centre (a via counts on
        every layer, spans not read) or a pad's (at) point (not its copper centre with the drill offset) where the pad's
        copper on that layer covers the end; a pair of ends is listed once, with target and distance_mm, and two points one
        segment joins are never a miss. short_off_angle: a segment not at a multiple of 45 degrees within angle_tol_deg
        (default 0.5) and shorter than short_piece_mm (default 0.2), with length_mm and off_grid_deg. The defaults are a
        coordinator proposal pending owner confirmation and are stated in parameters. A miss under rounding_mm (0.001 mm)
        is counted in summary.rounding_misses and not listed: KiCad connects copper that touches, and such ends overlap.
        nets omitted: every net.
        collinear_joints: status, count and places (net, layer, at, the two uuids) of every joint that splits a straight track
        on the whole board, whatever nets says. They are no misses: status and findings stay as without them. A collinear joint
        is two track ends of one net, layer and width on one straight line with no via, arc end or third track end there (pad
        copper at the point makes it none). propose_track_cleanup merges them, except a place with not_merged (why: a locked
        track or a group member). collinear_joints.status incomplete: unreadable, or a pad that cannot be judged may cover a
        joint (unproven): a missing list is not "none".
        Size: a summary by default, at most 12000 bytes: counts_by_kind and findings_count over every finding, then findings with the worst of each kind first (largest miss or angle off the grid), at most 10, fewer when the cap needs it; every shortened list x has x_left_out. detail=true lists every one, sorted by line. Each finding is listed once, with line: one tab-separated text line, sorted, with no uuid and no file order in it, so two stages diff. Nothing is written; a snap is not offered.

        Honest limits: arcs are not analysed (an arc makes the result incomplete); an end near a segment's interior is not a
        miss here; targets of other nets are not read. Status: findings (read summary.coverage_complete), none_found, incomplete (an arc, an unreadable item, a pad
        near an end whose copper is not proven, or a named net that is not on the board: never none_found), nothing_checked.
        Not a verdict on the board and not verify_board. Refusals: status error with a reason.
        """
        from boardproof import finder_summary, track_end_misses

        found = track_end_misses.find_track_end_misses(pcb_path, nets, max_miss_mm, short_piece_mm, angle_tol_deg, detail=True)
        return finder_summary.view("find_track_end_misses", found, detail)

    def report_board_tidiness(
        pcb_path: str,
        checks: list[str] | None = None,
        mini_diagonal_max_mm: float = 0.2,
        row_line_tol_mm: float = 0.5,
        row_gap_max_mm: float = 10.0,
        row_pitch_tol_mm: float = 0.05,
        grid_mm: float | None = None,
        detail: bool = False,
        pair_tol_mm: float = 3.0,
        pair_group_max: int = 8,
        pair_patterns: list[str] | None = None,
        net_counts: bool = False,
        short_step_max_mm: float = 1.0,
        overview: bool = False,
    ) -> dict:
        """Esthetic summary of a board in one call: counts and first lines of everything that looks untidy, and by name what could not be measured.
        Start here to inspect or finish a routing; the other finders, in order: skill kicad-route-finishing, or docs/wiki/routing.md, "Inspecting a routing (in order)".
        overview=true is the start of a look at the whole board and runs none of the checks below: see the paragraph on it.
        Writes no design file. With free_ends on a board that has copper, kicad-cli runs on the project's own file, so it can write <name>.kicad_prl (KiCad's local view settings) beside it.

        Runs these checks (checks picks some, omitted: all): bundle_spacing (report_track_bundles' uneven_pitch), stubs
        (find_redundant_copper, every kind), free_ends (track_dangling and via_dangling of a kicad-cli DRC run), jogs
        (find_track_jogs, every kind), detours (find_track_detours), width_changes (find_track_width_changes), via_lines
        (find_alignment_offsets), each at its tool's defaults, and three checks only this tool has. mini_diagonals: straight
        segments not along x or y (beyond 0.5 degrees) and at most mini_diagonal_max_mm (default 0.2) long; one with both ends on
        one pad of its own net is only counted (inside_pad_not_listed). part_rows: three or more parts of one footprint on one side, neighbours at most
        row_gap_max_mm (default 10) apart, each at most row_line_tol_mm (default 0.5) off the line most of them share, along x or
        y; a part's position is the middle of the box round all its pads' size rectangles and custom outlines (holes and paste pads included), not of its body. Its kinds: row_off_line, row_no_common_line, row_uneven_pitch (a
        spacing more than row_pitch_tol_mm, default 0.05, off a multiple of the median spacing), row_rotated, row_rotated_180 (often invisible on a
        two-pad part; a part in a row and a column is listed once, as row_rotated if either turn is no half turn), row_mixed_rotation and, only with grid_mm, row_off_grid (the footprint's (at) off that grid, from the board's grid
        origin; grid_checked says whether that ran). part_pairs: two parts of one footprint and value on one side (or whose references match one
        glob of pair_patterns, such as ["J*"], whatever their value and footprint) that are almost, not exactly, in line or mirrored, at the same position as in part_rows.
        Its kinds: pair_off_line (off a common line along x or y by more than 0.001 mm and at most pair_tol_mm, default 3.0, and a quarter of their distance;
        a larger offset is unrelated and not listed), pair_off_centre (in line or almost, at least half the board apart, their middle at most pair_tol_mm off the middle of the
        board outline's box) and, only with grid_mm, pair_off_grid (a part in line or almost with another one, in no row, off the grid). Each gives offset_mm and, but for the grid,
        nearest_alignment_mm: a measurement, not a proposal. One finding stands for one line of parts almost in line with another, not for each
        combination; pair_off_line and pair_off_grid leave two parts in one row to part_rows, pair_off_centre does not. In a group of more than pair_group_max, default 8, equal parts a near line is often chance: pair_off_line and pair_off_centre there are not listed but
        counted and named in not_measured (pair_group_max above the group's size lists them); pair_off_grid_in_many is listed.
        parameters states the limits of these three checks; the row of each other check states its tool's in limits (free_ends has none: KiCad decides).

        Returns status, findings_count, coverage_complete, checks (per check: status, count, counts_by_kind, first: up to 5
        text lines, full_list: the tool that lists all), not_measured (per check: reason_count and up to 5 reasons) and checks_left_out.
        The answer is kept under 16000 bytes by listing fewer lines and reasons; the counts cover every one. detail=true lists every finding
        and reason of mini_diagonals, part_rows and part_pairs, without that cap; for the other checks call the tool in full_list. detours and bundle_spacing
        list the worst first, part_pairs the smallest group and in it the largest offset first, the others by text. Run time: 5 s (370 segments) to 80 s (7900 segments); free_ends and jogs take most of it.

        overview=true: instead of the checks, the tiles to look at (look_at: tile_mm for render_board_routing, and each tile's name and region) and one tab-separated
        row per net (columns: net, widths_mm, width_change_places incl. bends, branches, vias and pads, sideways_steps, bends_90_or_less as in net_counts). A sideways_step is
        a short step of net_counts whose two neighbours run in the same direction; the other short steps are counted for the board only, in total: short_corners_45
        (45 degrees the same way at both ends) and short_pieces_other (neither, a chord of a curve say). Rows come in the order of row_order: width changes and sideways steps first. Nets with
        at most one width and none of the three have no row and are counted in nets_without_row, unless measured only in part: such a net has a row ending "not fully measured: arc",
        "unproven pad" and/or "unread item" (a serpentine drawn with arcs is marked and is no fault). An unread item without a readable net can belong to any net, and
        nets_without_row.meaning then says the nets there are not proven clear. Only detail and short_step_max_mm go with it. At most 15000 bytes:
        rows that do not fit are counted (rows_count, rows_truncated); detail=true lists all. status: listed, incomplete (incomplete_reasons: unread items,
        arcs, unproven pads, items missing in the tiles) or nothing_checked. It draws and judges
        nothing; not_measured names what it leaves out.

        net_counts=true adds the field net_counts, to compare a board before and after: in total and per net segments, arcs, vias, bends (two segments of one layer
        meet and turn by more than 0.5 degrees, on a via or pad too), bends_90_or_less (the angle between the two pieces; 180 is straight on), short_steps
        (segments shorter than short_step_max_mm, default 1.0, with a bend at both ends), branches (three or more ends, or an end on the body of another
        piece: no bend), arc_joints (joints with an arc end: no bend), doubled_ends (two segments leave a common end in one direction, within 0.5 degrees: one lies on the other, no bend) and zero_length (at most 0.0001 mm), with the places of the sharp bends and short steps. Shortened to fit the size cap (the _count
        fields are whole); detail=true lists every net and place. status, findings_count and coverage_complete speak of the checks, not of net_counts, which
        has its own status (listed, incomplete with not_read, nothing_checked, not_measured). checks=[] with net_counts=true gives the counts alone, in seconds.

        Status: findings (read not_measured too), none_found (every check ran, read everything and found nothing), incomplete
        (nothing found, but a check failed, read only a part or was left out: never none_found), nothing_checked. A finding is a matter of taste, not an error.
        Rows of mixed footprints are not read, nor how the two parts of a pair are turned. Not a verdict on the board and not verify_board. Refusals:
        status error with a reason (file not found, bad parameter, unreadable board, board changed during the run).
        """
        from boardproof import board_tidiness

        return board_tidiness.report_board_tidiness(
            pcb_path, checks=checks, mini_diagonal_max_mm=mini_diagonal_max_mm, row_line_tol_mm=row_line_tol_mm,
            row_gap_max_mm=row_gap_max_mm, row_pitch_tol_mm=row_pitch_tol_mm, grid_mm=grid_mm, detail=detail,
            pair_tol_mm=pair_tol_mm, pair_group_max=pair_group_max, pair_patterns=pair_patterns,
            net_counts=net_counts, short_step_max_mm=short_step_max_mm, overview=overview
        )

    def report_mirror_pairs(
        pcb_path: str,
        axis: str = "x",
        at_mm: float | None = None,
        parts: list[str] | None = None,
        max_offset_mm: float = 3.0,
        detail: bool = False,
    ) -> dict:
        """Read-only mirror table: which part has its partner on the other side of an axis, and how far each pair is off in position and rotation.

        axis "x": the upright line x = at_mm, halves left and right; "y": the level line y = at_mm, halves top and bottom (page frame, mm, y down).
        at_mm omitted: the middle of the board outline's box. parts: references or globs such as ["F*", "J1"], omitted: every part.
        Partners have the same footprint, lie on the same side of the board and at most max_offset_mm (default 3.0) from each other's mirrored
        place. Each group of equal parts gets the one assignment with the smallest sum of offsets (two parts left alone count as one pair
        at max_offset_mm). If another assignment is as good, its parts are in not_unique and no pair is chosen for them. A part's position is that of
        report_board_tidiness' part_rows: the middle of its pads, not of its body.

        Returns status, axis, counts and the lists pairs_off, rotation_not_measured (pairs at their place whose rotation is not known), not_unique (parts per half; with detail the candidates), without_partner (with the
        nearest equal part, and what lies at_the_mirrored_place on the other board side or outside parts), on_axis (its pads reach over both sides of the axis; off_axis_mm, + to the right or bottom)
        and, with detail=true, pairs_mirrored. Each list holds the first 12, not_listed says how many more; detail=true lists all. Each part meant is in one
        count: 2 x pairs + parts_not_unique + parts_without_partner + parts_on_axis + parts_not_compared = parts_meant.
        A pair: parts [left or top, right or bottom]; along_mm (+: the second lies at the larger coordinate along the axis) and across_mm (+: the
        second is farther from the axis); rotation mirrored, turned_180, turned (rotation_off_deg: the second against the mirrored first, + counter-clockwise), any (one round pad) or not_measured; angles_deg as stored; values when
        they differ. The mirrored rotation puts each pad on the mirror image of the pad of its number (rotation_by pad_numbers: two-pin parts,
        single-row connectors), else, as for an IC with equal pads, the pads' shapes and sizes (pad_outlines: a half turn may then go unseen, read
        angles_deg). It is not_measured with a custom, trapezoid or chamfered pad, a pad of another shape or size per layer, or where no angle fits (a DIP whose pad 1
        has another shape). Two resistors left and right of an upright axis, both with pin 1 on the left, are turned_180; pads_look_mirrored true: the pads
        without their numbers are mirrored (drills are not compared).

        Status: findings (a pair is off, a partner is missing or not unique, or a part on the axis is off its line; read incomplete_reasons too),
        none_found, incomplete (nothing listed, but parts without pads or library id, a pattern without a part, a group too large to assign or a rotation not measured),
        nothing_checked. A measurement, not a verdict: a part can be placed or turned so on purpose. Not verify_board.
        Refusals: status error with a reason (bad parameter, unreadable board, an outline whose middle cannot be measured: give at_mm).
        """
        from boardproof import mirror_pairs

        return mirror_pairs.report_mirror_pairs(pcb_path, axis, at_mm, parts, max_offset_mm, detail)

    def find_copper_shorts(pcb_path: str, nets: list[str] | None = None, detail: bool = False) -> dict:
        """Read-only fast short check in seconds, for use after each routing or editing step before the full DRC: every track, arc or via that touches, or comes closer than the clearance KiCad applies to, a pad, track or via of another net. Zones are excluded.

        From the raw (segment), (arc), (via) and pad tokens, page frame mm. kind short: the copper of two nets touches
        (gap_mm 0); kind clearance: the gap is above 0 and short of required_mm by more than the 0.0005 mm KiCad's DRC
        allows; kind clearance_within_curve_error: the same, short by no more than KiCad's error for curves (0.005 mm, or
        the project's smaller max_error). required_mm: for the two nets of a differential pair (names ending +/- or P/N)
        the pair gap of a net class where it is below that class's clearance, else the larger of the two class
        clearances; never below the board minimum. Where two pair gaps differ or a class has a tuning profile, items
        between the possible values are listed in not_decided (between_mm), and the result is incomplete; below both,
        required_mm is the lower value and the kind is judged against the higher one. A custom
        clearance rule, or a net class stored in the board file, is not evaluated: only shorts are listed, incomplete. A
        pad under a local (clearance) on itself or its footprint gets no clearance finding, only shorts, and makes the
        result incomplete. Each finding: a and b (kind, net, uuid, raw-token position; a pad's ref), layer,
        gap_mm, required_mm. nets omitted: every net; named: findings where either side is on a named net.
        Size: a summary by default, at most 12000 bytes: counts_by_kind and findings_count over every finding, then findings with the worst of each kind first (smallest gap), at most 10, fewer when the cap needs it; every shortened list x has x_left_out. detail=true lists every one, sorted by line. Each finding has line: one sorted tab-separated text line so two stages diff.
        unconnected_estimate: pads of a net joined by touching tracks, arcs and vias, per net; zones are not read and
        nets with a zone are left out, and so are nets with a pad or via that does not say which layers it still joins
        (nets_with_unknown_rings_not_counted: counterbored, countersunk, or drilled to a layer the board lacks). A ring that a backdrill takes
        joins nothing there, and still counts for shorts and clearances. It is a fast estimate, not gate evidence.

        Honest limits: zones, pad to pad, graphic copper and hole clearance (KiCad's hole_clearance) are not checked;
        copper farther apart than the larger of 1 mm and the largest net-class clearance is not measured;
        a via counts on every layer of its span. Status: findings (incomplete_reasons says what was not covered), none_found,
        incomplete (an unreadable item such as a via with a per-layer padstack, a pad outline not proven near copper, a
        clearance not resolved, a local pad or footprint clearance, or a named net
        not on the board: never none_found), nothing_checked (no track, arc or via is on the named nets, or on the
        board when nets is omitted; nothing was found and nothing is incomplete; foreign copper is still measured against
        the named nets' pads). This is not a DRC and not a verify_board verdict; only a
        verify_board PASS may call a board routed or done. Refusals: status error with a reason.
        """
        from boardproof import finder_summary, copper_shorts

        found = copper_shorts.find_copper_shorts(pcb_path, nets, detail=True)
        return finder_summary.view("find_copper_shorts", found, detail)

    def report_sense_pairs(
        pcb_path: str,
        pairs: list[list[str]],
        max_spacing_mm: float = sense_pairs.DEFAULT_MAX_SPACING_MM,
        parallel_tol_deg: float = sense_pairs.DEFAULT_PARALLEL_TOL_DEG,
        min_parallel_fraction: float = sense_pairs.DEFAULT_MIN_PARALLEL_FRACTION,
    ) -> dict:
        """Read-only batch report of sense or Kelvin pairs (for example a current-sense shunt's two sense lines): for each named pair of nets, their lengths, length difference, vias, where they run together and whether another net's track runs between them, as sorted text lines for diffing two board stages.

        pairs is a list of [net, net] pairs. From the raw (segment), (arc) and (via) tokens, page frame mm. Per pair: length_mm
        per net (segments and arcs, centreline), length_diff_mm, vias per net (each via is a layer change), and per copper layer
        parallel_mm (the length of the shorter net's segments along which a segment of the other net runs parallel within
        parallel_tol_deg (default 1.0) at a centreline spacing of at most max_spacing_mm (default 1.0), counted once) with
        spacing_min_mm and spacing_max_mm (centreline, not a copper gap); parallel_fraction is parallel_mm over the shorter
        net's length. broadside (issue 365): the same measurement with the two nets on two different copper layers (the pair
        stacked; any two copper layers pair, also non-adjacent ones with a plane between), per layer pair broadside_mm with offset_min_mm and offset_max_mm, the lateral centreline offset, bounded by the
        same max_spacing_mm; broadside_mm and broadside_fraction per pair; parallel_mm stays same-layer only. paired_mm and
        paired_fraction are the union of both along the shorter net, each stretch once; parallel_fraction plus
        broadside_fraction can exceed paired_fraction. foreign_between lists per layer and other net the length of its parallel track lying strictly between the
        two pair tracks inside such a stretch. findings: apart (paired_fraction below min_parallel_fraction, default 0.5) and
        foreign_between. The defaults are a coordinator proposal pending owner confirmation (parameters.note). lines is the same as
        one text line per pair, layer, layer pair, foreign net and apart finding, tab separated, sorted, with no uuid and no file order in it.

        Honest limits: arcs count in a length but are not analysed for parallel runs (an arc anywhere makes the result
        incomplete); only parallel straight segments count; pads, vias and zones of other nets are not read; the length is not
        a delay or a Kelvin connection check at the pads. Status: findings (a pair runs apart or has a foreign track between;
        read summary.coverage_complete and incomplete_reasons), none_found (every item was read, every pair net is on the board
        and has a track, no finding), incomplete (a net not on the board, a pair net with no track, an arc or an unreadable item,
        with no finding: never none_found). Not a verdict on the board and not verify_board. Refusals: status error with a
        reason (file not found, bad pairs or parameter, unreadable board).
        """
        return sense_pairs.report_sense_pairs(pcb_path, pairs, max_spacing_mm, parallel_tol_deg, min_parallel_fraction)

    def compare_drc_results(baseline: dict, current: dict) -> dict:
        """Read-only: mark every finding of a pcb_run_drc result as new or existing against a baseline pcb_run_drc result, so a step's own breakage is visible.

        Pass two results that pcb_run_drc returned (for example before and after one finishing step); of a short result the
        full one is read from the file its full_lists names (a missing or changed file: status incomplete; only the newest 20 files are
        kept, so compare before that many further long answers). A finding is existing
        when the baseline has one in the same section (violations or unconnected_items) with the same type, severity,
        description and items (description and position, rounded to 0.0001 mm; uuids ignored), matched one to one;
        otherwise it is new. A finding whose fields cannot be read counts as new, never as existing. resolved lists baseline
        findings that are gone; a moved or reworded finding reads as new plus resolved. lines is one tab-separated line per
        finding, sorted, for diffing. The runs are comparable only with the same design_rules.rules_digest (a sha256 of the
        .kicad_pro rule severities, exclusions, constraints and net settings with netclasses and their assignments, the
        .kicad_dru bytes, comments included, and the checks the DRC ignored; file paths are not in it), the same severity_all and the same all_track_errors (the DRC mode; a result without it,
        from before that field existed, counts as unknown). Status:
        findings (at least one new; read summary.coverage_complete and incomplete_reasons), none_found (nothing new and every
        finding was read), incomplete (a violations or unconnected_items list missing, or nothing new but: a run has another
        status than the DRC tool's success status, a run names no project file, its design rules were read only partly or it
        has no rules_digest, a run states no all_track_errors, the digests, severity_all or all_track_errors differ, or an entry was unreadable: never none_found). Runs no DRC
        and reads no file. lowered_checks names the checks either run states as below KiCad's default: none_found says nothing about
        their findings. A run that does not state it gives lowered_checks null and is incomplete. Not a verdict on the board and not verify_board. Refusals: status error with a reason.
        """
        from boardproof import drc_compare

        result = drc_compare.compare_drc_results(baseline, current)
        if result.get("lowered_checks", []) is None:  # which checks were off is not known, so "nothing new" proves nothing
            result["incomplete_reasons"] = [*result["incomplete_reasons"], "a run does not state its lowered_checks: take both results from the DRC tool again"]
            result["summary"]["coverage_complete"] = False
            if result["status"] == "none_found":
                result["status"] = "incomplete"
        return result

    def compare_custom_rules(
        dru_path: str,
        other_dru_path: str | None = None,
        git_revision: str | None = None,
        detail: bool = False,
        baseline_path: str | None = None,
    ) -> dict:
        """Read-only: list every change between two states of a .kicad_dru custom rules file, rule by rule, and say of each whether it loosened, did not, or cannot be told.

        dru_path is the new state. The old state is other_dru_path, or dru_path at git_revision (read with git show; the
        file must lie inside its git repository). Each change has rule, constraint, change, old and new (min_mm, opt_mm,
        max_mm) and loosened. true: proven by the changed values (a lower min, a higher max where DRC checks one, a lower severity). false: proven not
        to loosen (a raised min, a lowered max, a raised severity, an opt change). null: the direction is not known, so it can
        have loosened: a removed or added rule or constraint, a changed condition, layer or rule order (a rule replaces the net
        class clearance and the last matching rule wins, so each can go either way), a min or max dropped or newly set, a change
        the reader does not model (rule_text_changed), a severity set where none was, a value of a rule ignored before and after, any change of a rule that also changed in such or an
        opposite way, a rule name used twice, and every change while a state is not fully read.
        The (version N) line is not compared. summary counts first (loosened, direction_unknown); loosened_rules and
        direction_unknown_rules name the rules; changes lists
        loosened first, at most 50 unless detail=true. Status: findings, none_found (both states read in full, no change),
        incomplete (a state was not fully read or git failed: never none_found), error with a reason (bad path, both or
        none or several old states given, a revision that is not a plain name, a file outside the repository). Not a DRC run
        and not verify_board.

        baseline_path (instead of the two above): the file pin_rule_baseline wrote. Lists what has loosened since pinning,
        in the .kicad_dru (which may have been removed; without the .kicad_pcb beside the path: not_compared) and in the .kicad_pro:
        board clearance minimums, netclass clearances, netclass assignments and patterns, component class
        settings, tuning profiles, the design settings version, rule severities and DRC exclusions, each with before, after and assessment: loosened, or unproven (possibly loosened). All nets: mains or
        isolation nets are not identified. loosened means proven from the values; a removal, or a rules file not read with
        certainty, is unproven (null in the other two modes). Status then: loosened, unproven, none_found or not_compared (baseline or
        current files unusable; never none_found). not_compared lists what is outside the comparison (e.g. pad, footprint
        and zone clearance overrides in the board file, net renames).
        """
        from boardproof import dru_diff

        return dru_diff.compare_custom_rules(dru_path, other_dru_path, git_revision, detail, baseline_path)

    def compare_board_revisions(
        before_pcb_path: str,
        after_pcb_path: str,
        pos_tol_mm: float = 0.001,
        nets: list[str] | None = None,
        detail: bool = False,
    ) -> dict:
        """Read-only: compare two revisions of a board, with rows for tracks, arcs, vias and zones.

        Rows: removed, added, moved, net_changed, layer_changed, width_changed, size_changed, drill_changed,
        outline_changed, keepout_changed, other_changed (any other token of the item; changed_tokens names it) and
        modified (several of these), grouped in by_net, with counts and tab-separated lines (first 50 unless
        detail=true). Items match by unique uuid (tstamp on older boards), then by place (same layers, within
        pos_tol_mm and at least 0.001 mm): equal items first, then only neighbours; an item that still has
        a free neighbour is unmatched (ambiguous_position). Items that share a uuid are listed in unmatched, never matched by guess. A left-over item is listed there too, not
        called removed or added, when the other side has an unreadable item of its kind or a shared-uuid item on
        its layers within that distance. Only the two .kicad_pcb files are read, not .kicad_pro or .kicad_dru. nets limits the rows to those net
        names; a name that neither board has is an error.

        not_compared names kinds of difference without a row: other node kinds (footprint, gr_line, setup, ...),
        stored zone fill, changed uuids, differences within pos_tol_mm, changes outside the nets filter. The list may leave a kind
        out; only none_found says that nothing differs.

        Status: findings (rows or unmatched items), incomplete (no rows, but something was unreadable or differs),
        none_found (the two boards are the same node for node; top-level order, track direction and via layer order
        aside), error (missing file, a file that is no board, bad input). summary.coverage_complete is true only when
        nothing was unreadable, unmatched or left to not_compared. Not a DRC run and not verify_board.
        """
        from boardproof import board_diff

        return board_diff.compare_board_revisions(
            before_pcb_path, after_pcb_path, pos_tol_mm=pos_tol_mm, nets=nets, detail=detail
        )

    def find_default_class_power_nets(
        pcb_path: str,
        power_nets: list[str] | None = None,
        ignore_nets: list[str] | None = None,
        driver_refs: list[str] | None = None,
        patterns: dict[str, list[str]] | None = None,
        detail: bool = False,
    ) -> dict:
        """Read-only batch check of every net: power-like nets left in the Default net class, where their tracks get the Default width and DRC reports nothing about it.

        Reads the board (raw tokens), its own .kicad_pro (net classes, patterns, assignments) and .kicad_dru. A net is power-like by
        name (kinds sense, gate_drive, switch, ground, supply; an auto name Net-(U3-SW) is judged by the pin), by a power_in or
        power_out pad (kind power_pin), by a pad of a regulator or driver footprint (driver_part; U/IC/VR/PS/REG by value,
        description or footprint name, listed in driver_parts), or when all its tracks are at or below the Default width while a
        sibling is wider (sibling_width): a net power-like by name, pin or part, with the same whole name except for digits or a
        phase letter; auto-named nets (Net-(Q1-G)) are never siblings. CSN, bare or with a suffix starting with _, a digit, + or - (never _EN), counts as a sense name only beside
        the CSP net of the same suffix, else it reads as a chip select. power_nets adds nets,
        ignore_nets drops nets, driver_refs adds parts, patterns {kind: [regex]} replaces the built-in name patterns of those
        kinds (case-insensitive, searched in the last name segment).

        Result: summary, counts_by_kind, findings (every one, in the result or in the file of a long answer; findings_count):
        net, kind, basis, tracks, track_widths_mm, default_width_mm, zones, wider_sibling {net, width_mm, class},
        track_width_rules of the .kicad_dru that apply or may apply, assigned_undefined_classes, suggested_class (an existing
        class, or null: define one with propose_board_rules; it is a hint, not applied) and a diffable line.
        Status: findings, none_found, incomplete (no .kicad_pro of the board's own, an unreadable project, board or rules file, a
        project value KiCad is not shown to apply as written, no nets, a netted pad without pintype, a track without width, a net whose class cannot be resolved, a power_nets name or a
        driver_refs reference not on the board: see incomplete_reasons and unmeasured; never none_found) or error (file not found, bad parameter). The name and
        part rules are heuristics: a power net with a signal name and no power pin is missed, a listed net may be a signal.
        A net in any named class is not checked further. Writes nothing. Not verify_board.
        """
        from boardproof import default_class_nets

        result = default_class_nets.find_default_class_power_nets(
            pcb_path, power_nets=power_nets, ignore_nets=ignore_nets, driver_refs=driver_refs, patterns=patterns,
            detail=True if isinstance(detail, bool) else detail,
        )
        return _shortened("find_default_class_power_nets", result, pcb_path, detail)

    _READ_ONLY_LOCAL = {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    pcb_run_drc.__doc__ = _pcb_run_drc.__doc__
    tools = [
        pcb_run_drc,
        pcb_check_placement,
        sch_run_erc,
        pcb_check_collisions,
        pcb_validate_proposed_placements,
        # archived backlog P1-18/P1-21: design-rule provenance. All four are
        # read-only too -- the profile lookups touch only local static data
        # (no network, hence openWorldHint stays False), and the board-rule
        # readers only parse the project's own files.
        get_manufacturer_design_rules,
        list_manufacturer_profiles,
        pcb_get_design_rules,
        pcb_check_manufacturability,
        report_clearance_coverage,
        report_measured_clearances,
        check_changed_copper,
        check_decoupling_placement,
        check_passive_distance,
        check_vias_in_pads,
        check_ground_copper_paths,
        find_cut_off_zone_areas,
        find_track_jogs,
        find_track_width_changes,
        report_critical_nets,
        find_alignment_offsets,
        check_testpoint_distances,
        report_mask_opening_distances,
        report_track_bundles,
        find_zone_fill_pieces,
        report_copper_width,
        compare_copper_width,
        report_copper_resistance,
        find_track_detours,
        find_redundant_copper,
        find_track_end_misses,
        report_board_tidiness,
        report_mirror_pairs,
        find_copper_shorts,
        report_sense_pairs,
        compare_drc_results,
        compare_custom_rules,
        compare_board_revisions,
        compare_spice_netlist,
        check_symbol_pins_vs_pads,
        find_floating_connections,
        check_net_voltage_limits,
        find_default_class_power_nets,
    ]
    for tool_fn in tools:
        if tool_fn.__name__ in list_answer.TOOLS:
            tool_fn.__doc__ += list_answer.SIZE_TEXT
        mcp.add_tool(tool_fn, annotations=dict(_READ_ONLY_LOCAL))

    from boardproof import stitching_vias as _stitching

    def propose_stitching_vias(pcb_path: str, nets: list[str] | None = None, min_area_mm2: float = 1.0, output_dir: str | None = None,
                               locked: bool = False) -> dict:
        """Dry run: the stitching vias find_cut_off_zone_areas proposes."""
        return _stitching.propose_stitching_vias(pcb_path, nets, min_area_mm2, output_dir, locked=locked)

    def confirm_stitching_vias(pcb_path: str, revision_token: str) -> dict:
        """Apply a propose_stitching_vias proposal onto a new board revision."""
        result = _stitching.confirm_stitching_vias(pcb_path, revision_token)
        output = result.get("output_pcb")
        return {**result, "pcb_path": output, "source_pcb": pcb_path} if isinstance(output, str) else result

    mcp.add_tool(
        propose_stitching_vias,
        description=(
            "Dry run of stitching vias for cut-off zone areas: runs find_cut_off_zone_areas (its defaults; nets omitted: every "
            "zone net, min_area_mm2 filters) and lists in vias every area's proposed through via (net, x, y, size, drill, layers, "
            "area_layer, area_mm2); areas with no via point are in areas_without_via, the check's summary in coverage. Writes "
            "nothing and returns a revision_token (status nothing_to_do and no token when no area has a via point). One call "
            "covers the board. locked=true has the confirm write them locked. " + _stitching.SIZE_SENTENCE
        ),
        annotations=dict(_READ_ONLY_LOCAL),
    )
    mcp.add_tool(
        confirm_stitching_vias,
        description=(
            "Apply a propose_stitching_vias proposal: writes a NEW board revision with every proposed via, the original is "
            "untouched. " + _stitching.CHECK_SENTENCE + " A board changed since the proposal is refused. The revision_token is "
            "single use. fill_area_gained_mm2 lists the zone layers that had fill before and whose fill grew. This is not a routing or done claim: only "
            "a verify_board PASS on the new revision may be reported as routed or done. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    )
    return [tool_fn.__name__ for tool_fn in tools] + ["propose_stitching_vias", "confirm_stitching_vias"]
