"""The standard answer of pcb_run_drc (issue 852): short, with complete counts.

An answer within BUDGET is returned as it is. A longer one goes to the file of ``output_detail`` (issue 792), and the
answer holds the counts by severity and type of every finding, the open connections by net, and as many findings as
fit, the most serious first. The lists keep other names than in the complete answer, so a cut list never poses as one.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from boardproof import output_detail
from boardproof.drc_limits import truncated_codes

# The client gets gate, read_from and rules_warning beside this, so it stays well under the 8000 of the ticket.
BUDGET = 7000
# Errors that mean copper that touches or misses, or a board that cannot be made; other types follow in name order.
_FIRST_TYPES = ("shorting_items", "tracks_crossing", "clearance", "hole_clearance", "copper_edge_clearance",
                "hole_to_hole", "zones_intersect", "track_dangling", "via_dangling")
_SECTIONS = (("violations", "violation"), ("schematic_parity", "schematic_parity"))
_NET = re.compile(r"\[(.*)\]")  # "Pad 1 [GND] of C21 on B.Cu"; greedy, for a net name that holds brackets
# Only full_lists speaks of the file: it holds the path or why there is none, and how to get everything.
_HOW = "call again with detail=true: every finding and open connection, when they fit one answer or there is no file"
# Sentences and names that a cut would turn into half a statement.
_UNCUT = frozenset({"status", "not_the_gate", "design_rules_not_known", "rules_digest", "project_file",
                    "custom_rules_file", "kicad_version", "manufacturer", "fab_config_id", "net_warning"})
# Characters kept free for the nets and the findings: the other fields are cut until they leave this much.
_ROOM = 2600
_SQUEEZES = ((None, 600), (12, 300), (5, 200), (2, 120), (1, 80), (0, 60))  # items of a list, characters of a text


def _severity(entry: Any) -> str:
    if not isinstance(entry, dict):
        return "unreadable"
    if entry.get("excluded") is True:
        return "excluded"
    value = entry.get("severity")
    return value if isinstance(value, str) else "unreadable"


def _type(entry: Any) -> str:
    value = entry.get("type") if isinstance(entry, dict) else None
    return value if isinstance(value, str) else "unreadable"


def _rank(entry: Any) -> tuple:
    severity, kind = _severity(entry), _type(entry)
    order = {"unreadable": 0, "error": 1, "warning": 2, "excluded": 4}
    first = _FIRST_TYPES.index(kind) if kind in _FIRST_TYPES else len(_FIRST_TYPES)
    return order.get(severity, 3), first, kind


def _counts(entries: list) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for entry in sorted(entries, key=_rank):
        kinds = out.setdefault(_severity(entry), {})
        kinds[_type(entry)] = kinds.get(_type(entry), 0) + 1
    return out


def _cut(text: str, keep: int) -> str:
    return text if len(text) <= keep else text[:keep - 6] + " [cut]"


def _squeeze(node: Any, items: int | None, text: int) -> Any:
    """``node`` with every list cut to ``items`` entries, the last one saying how many more there are, and every long
    text marked and cut. Numbers, keys and the fields of ``_UNCUT`` stay."""
    if isinstance(node, str):
        return _cut(node, text)
    if isinstance(node, list):
        kept = [_squeeze(item, items, text) for item in node[:items]]
        return kept if len(kept) == len(node) else [*kept, f"and {len(node) - len(kept)} more"]
    if isinstance(node, dict):
        return {k: v if k in _UNCUT else _squeeze(v, items, text) for k, v in node.items()}
    return node


def _line(entry: Any) -> str:
    """One finding with its places: ``severity type | (x, y) item | (x, y) item | words``."""
    try:
        places = [f"({i['pos']['x']}, {i['pos']['y']}) {i['description']}" for i in entry["items"]]
        words = entry["description"]
        labels = sorted({str(label.get("label")) if isinstance(label, dict) else str(label) for label in entry.get("labels") or []} - {"unknown"})
    except (KeyError, TypeError):
        return _cut(f"{_severity(entry)} {_type(entry)} | not read: {json.dumps(entry, default=str)}", 400)
    said = [f"{_severity(entry)} {_type(entry)}", *places, words, *([f"labels: {', '.join(labels)}"] if labels else [])]
    return _cut(" | ".join(said), 600)


def _net(entry: Any) -> str | None:
    """The net of an open connection: what both of its items name, else None."""
    try:
        found = [_NET.search(item["description"]) for item in entry["items"]]
    except (KeyError, TypeError):
        return None
    names = {match.group(1) if match else None for match in found}
    return names.pop() if len(names) == 1 else None


def _fab(audit: Any, tight: bool) -> Any:
    """The manufacturability audit without its texts and sources: every verdict and count, one short row per rule
    (``tight``: per rule that is not met or not known)."""
    if not isinstance(audit, dict) or "findings" not in audit:
        return audit
    short = "{rule}: {verdict} (board {board_value_mm}, fab {fab_floor_mm} mm)"
    drop = ("precedence", "verdict_meanings", "board_value_method", "findings", "below_fab_floor", "pcb_path",
            "source_url", "source_fetched_date", "manufacturer_display_name")
    rows = [{k: row.get(k) for k in ("rule", "verdict", "board_value_mm", "fab_floor_mm")} for row in audit["findings"]
            if not (tight and row.get("verdict") in ("ok", "not_published_by_fab"))]
    if tight:
        rows = [short.format(**row) for row in rows]
    return {**{k: v for k, v in audit.items() if k not in drop}, "findings": rows,
            "findings_hold": ("the rules not met or not known" if tight else "every rule") + "; sources and notes are left out"}


_LISTS = ("violations", "unconnected_items", "schematic_parity")


def _fixed(complete: dict, tight: bool = False) -> dict:
    """Every field that is no list of findings, the long fixed texts shortened; ``tight`` leaves out more, to make
    room for the findings."""
    out = {k: v for k, v in complete.items() if k not in (*_LISTS, "labels_note", "checked_against", "rule_precedence")}
    out["off_by_default"] = [c.get("check") if isinstance(c, dict) else c for c in complete.get("off_by_default") or []]
    if tight and isinstance(complete.get("lowered_checks"), list):
        out["lowered_checks"] = [f"{c.get('check')}: {c.get('severity')}" if isinstance(c, dict) and "check" in c else c
                                 for c in complete["lowered_checks"]]
    rules = complete.get("design_rules")
    if isinstance(rules, dict):
        out["design_rules"] = {k: rules[k] for k in ("status", "project_file", "custom_rules_file", "netclass_count",
                                                     "custom_rule_count", "warnings", "rules_digest") if k in rules}
        if "effective_rules" in rules and not tight:  # the values KiCad's run used; their sources' other candidates are in full_lists
            held = rules["effective_rules"]
            out["design_rules"]["effective_rules"] = {
                name: {k: rule[k] for k in ("value_mm", "source") if k in rule} if isinstance(rule, dict) else rule
                for name, rule in held.items()} if isinstance(held, dict) else held
    if "manufacturability" in complete:
        out["manufacturability"] = _fab(complete["manufacturability"], tight)
    progress = complete.get("progress")
    if isinstance(progress, dict):
        out["progress"] = {**progress, "plan": str(progress.get("plan", "")).split(";")[0]}
    return out


def answer(complete: dict, *, project: Path, detail: bool) -> dict:
    """``complete`` if it fits, else the short answer. ``detail=True`` returns ``complete`` when it fits one answer
    (output_detail.ANSWER_LIMIT) or when there is no file for it."""
    if "violations" not in complete or output_detail.size(complete) <= (output_detail.ANSWER_LIMIT if detail else BUDGET):
        return complete
    full_lists = {**output_detail.keep_complete(complete, project), "how_to_see": _HOW}
    if detail:
        if "path" not in full_lists:
            return {**complete, "full_lists": {**full_lists, "note": "nothing is cut here"}}
        full_lists["why"] = f"detail=true is over {output_detail.ANSWER_LIMIT} characters, so this is the short answer"

    findings = [e for section, _ in _SECTIONS for e in complete.get(section) or []]
    findings.sort(key=_rank)
    open_links = complete.get("unconnected_items") or []
    nets: Counter = Counter()
    unread = 0
    for entry in open_links:
        if (net := _net(entry)) is None:
            unread += 1
        else:
            nets[net] += 1
    by_count = sorted(nets.items(), key=lambda kv: (-kv[1], kv[0]))
    at_limit = truncated_codes(complete)

    counts = {name: _counts(complete.get(name) or []) for name in _LISTS}
    warned = {"net_warning": complete["net_warning"]} if "net_warning" in complete else {}
    head = {**warned, "status": complete.get("status"), "counts": counts, "full_lists": full_lists}
    if at_limit:
        head["kicad_list_limit_reached"] = {"types": sorted(at_limit),
                                            "meaning": "KiCad stops listing there: these counts mean at least"}
    # Few findings and no open connection: the lists stay as they are, only the fixed texts around them are shortened.
    whole = {**head, **{k: complete[k] for k in _LISTS if k in complete},
             **{k: v for k, v in _fixed(complete).items() if k not in head}}
    if not complete.get("unconnected_items") and output_detail.size(whole) <= BUDGET:
        return whole

    lines = [_line(e) for e in findings]
    fixed = {k: v for k, v in _fixed(complete, tight=True).items() if k not in head}

    def build(shown: int, shown_nets: int) -> dict:
        left = Counter(_type(e) for e in findings[shown:])
        rest = by_count[shown_nets:]
        return {
            **head,
            "serious_findings": {"of": len(findings), "shown": shown, "truncated": shown < len(findings),
                                 "lines": lines[:shown]},
            "open_connections_by_net": {
                "connections": len(open_links), "nets": len(by_count), "truncated": bool(rest),
                **({"kicad_list_limit_reached": True} if "unconnected_items" in at_limit else {}),
                **({"net_not_read": unread} if unread else {}), "by_net": dict(by_count[:shown_nets])},
            "left_out": {"violations_by_type": dict(sorted(left.items())),
                         "open_connections": {"nets": len(rest), "connections": sum(n for _, n in rest)}},
            **fixed,
        }

    def most(upper: int, fits) -> int:
        """The largest n up to ``upper`` that fits (0 when none does)."""
        low, high = 0, upper
        while low < high:
            middle = (low + high + 1) // 2
            low, high = (middle, high) if fits(middle) else (low, middle - 1)
        return low

    whole_fixed = fixed
    for items, text in _SQUEEZES:
        fixed = _squeeze(whole_fixed, items, text)
        if output_detail.size(build(0, 0)) <= BUDGET - _ROOM:
            break

    # Open connections are errors too: the nets get up to half of the room, the findings the rest, the nets what is left.
    room = BUDGET - output_detail.size(build(0, 0))
    half = output_detail.size(build(0, 0)) + room // 2
    shown_nets = most(len(by_count), lambda n: output_detail.size(build(0, n)) <= half)
    shown = most(len(lines), lambda n: output_detail.size(build(n, shown_nets)) <= BUDGET)
    shown_nets = most(len(by_count), lambda n: n <= shown_nets or output_detail.size(build(shown, n)) <= BUDGET)
    return build(shown, shown_nets)


def complete_of(result: Any) -> tuple[Any, str | None]:
    """``(complete result, None)`` for a short answer of pcb_run_drc, read from its file; ``result`` itself when it is
    none. ``(result, why)`` when the file is not the one the answer names."""
    if not isinstance(result, dict) or "serious_findings" not in result or "violations" in result:
        return result, None
    named = result.get("full_lists")
    path = Path(str(named.get("path"))) if isinstance(named, dict) and named.get("path") else None
    if path is None or path.parent != output_detail.answers_dir() or not path.name.startswith("answer-"):
        return result, "it is a short answer that names no answer file: run the DRC again"
    try:
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != named.get("sha256"):
            return result, f"its answer file {path.name} has changed since that run: run the DRC again"
        return json.loads(data), None
    except (OSError, ValueError) as exc:
        return result, f"its answer file {path.name} cannot be read ({type(exc).__name__}): run the DRC again"
