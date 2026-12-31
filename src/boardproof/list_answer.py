"""The standard answer of the checks with long lists (issue 868), built as ``bom_summary`` builds its own (issue 865).

A result within BUDGET is returned as it is. A longer one goes to the file of ``output_detail`` (issue 792) and the answer
is short; no text in it is cut. TOOLS says, for each tool, which lists of its result may be shortened. Every other field
stays whole, so nothing leaves the answer without a count. Always there, whole: those fields, one row per kind of finding
and one row per reason why something was not checked. Then, each item only whole and only while it fits: errors, warnings,
the names behind the reasons, the other findings, the items of the plain lists and the optional sections. What does not
fit is counted under left_out."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from boardproof import output_detail
from boardproof.bom_summary import BUDGET, LIMIT, Filled

_HOW = "call again with detail=true: the complete answer, when it fits one answer or there is no file"
_SEVERITIES = ("error", "warning")  # then everything else
_NAMES = ("reference", "name", "footprint", "item", "net")  # the field that names what a reason is about
SIZE_TEXT = """
        Length of the answer (whatever is said above about lists): a short result is returned as described. One over 7000
        characters is written to the file `full_lists.path` names (JSON, outside the project, the newest 20 are kept) with
        every item of the result (of a paged list: the page asked for), and the answer is short: status, every field that is no list, `finding_kinds` (every kind of finding
        by list, severity and kind, with its count), `not_checked_by_reason` (every reason why something was not checked,
        with its count) and, while they fit, whole items under `listed` (by the list's place in the file), errors before
        warnings. `left_out` counts what is not listed, per list of the file, and the item fields that are only there. No
        text is cut: an answer whose fixed part alone is over 8000 characters says full_lists.over_size_limit. Report what
        is left out from the file. detail=true returns the whole result when it is at most 40,000 characters, else the
        short answer and the file.
        """


@dataclass(frozen=True)
class Findings:
    """A list of findings: a row per severity and kind, then the items, errors first."""

    path: str
    kind: Callable[[dict], Any]
    severity: Callable[[dict], Any]


@dataclass(frozen=True)
class Missed:
    """A list of what was not checked: a row per reason, then the names."""

    path: str
    reason: str | None = None  # the reason of every item, for a list of bare names


@dataclass(frozen=True)
class Plain:
    """Any other list: counted; its items are listed while they fit, unless they only make sense with the whole list."""

    path: str
    listed: bool = True


@dataclass(frozen=True)
class Table:
    lists: tuple = ()
    optional: tuple[str, ...] = ()  # sections that are no lists, added whole while they fit
    item_fields_left_out: dict[str, tuple[str, ...]] = field(default_factory=dict)  # per list, fields of an item
    view_omits: tuple[str, ...] = ()  # item fields the tool's answer without detail never held


def _by_severity(path: str, kind: str = "type") -> Findings:
    return Findings(path, lambda f: f.get(kind), lambda f: f.get("severity"))


def _fixed(path: str, kind: str, severity: str) -> Findings:
    return Findings(path, lambda f: kind, lambda f: severity)


def _by_status(path: str, key: str, severities: dict[str, str]) -> Findings:
    # a status that is not in the table counts as an error: it is never pushed behind the good rows
    return Findings(path, lambda f: f.get(key), lambda f: severities.get(f.get(key), "error"))


_PLACEMENT_RULES = ("design_rules.effective_rules",)

TOOLS: dict[str, Table] = {
    "sch_run_erc": Table(
        lists=(
            Findings("violations", lambda f: f.get("type"), lambda f: "excluded" if f.get("excluded") else f.get("severity")),
            Plain("groups", listed=False), Plain("grouping.ungrouped_indexes", listed=False),
        ),
        item_fields_left_out={"violations": ("suggestions", "type_str", "source_position")},
    ),
    "report_critical_nets": Table(
        lists=(
            Missed("incomplete_reasons"), Missed("unknown_nets", "not a net of the board"), Missed("unreadable"),
            Plain("nets"), Plain("lines", listed=False),
        ),
        item_fields_left_out={"nets": ("neighbours", "opposite", "layers")},
    ),
    "pcb_check_collisions": Table(
        lists=(
            _by_severity("collisions"), _fixed("copper_edge.findings", "copper_outside_edge", "error"),
            _by_severity("rule_dependent"), _fixed("silk_edge.findings", "silk_edge", "warning"),
            _fixed("silk_overlaps.overlaps", "silk_overlap", "warning"),
            Missed("silk_overlaps.not_checked"), Missed("silk_edge.not_checked"), Missed("not_applied"),
            Plain("groups", listed=False),
        ),
    ),
    "check_ground_copper_paths": Table(
        lists=(
            _by_status("ics.items", "status", {"ok": "info", "incomplete": "warning"}),
            _by_status("capacitors.items", "status", {"ok": "info", "incomplete": "warning"}),
            Missed("skipped"), Plain("classification.capacitors"), Plain("classification.ics"),
        ),
        item_fields_left_out={"ics.items": ("pairs",), "capacitors.items": ("pairs",)},
        view_omits=("pairs",),
    ),
    "check_decoupling_placement": Table(
        lists=(
            _by_status("capacitors.items", "status", {"ok": "info", "incomplete": "warning"}),
            Missed("skipped"),
            Missed("classification.excluded_by_reference_rule_on_supply_nets", "excluded by the reference rule, on a supply net"),
            Missed("classification.unclassified_shared_nets", "shared net not classified as supply"),
            Missed("classification.unrecognised_voltage_nets", "voltage net not recognised"),
            Plain("classification.capacitors"), Plain("classification.ics"),
        ),
        item_fields_left_out={"capacitors.items": ("pairs",)},
    ),
    "report_clearance_coverage": Table(
        lists=(
            Findings(
                "net_pairs.items", lambda p: p.get("source"),
                lambda p: "warning" if p.get("may_be_overridden_by") or p.get("checked") is not True else "info",
            ),
            Plain("rules"), Plain("classes"),
        ),
        item_fields_left_out={"classes": ("nets",)},
    ),
    "check_vias_in_pads": Table(
        lists=(
            Findings("findings", lambda f: f.get("kind"), lambda f: "accepted" if "accepted_reason" in f else "error"),
            Missed("unmeasured"), Plain("pads"), Plain("large_pads_without_holes.pads"),
        ),
        item_fields_left_out={"pads": ("hole_list",)},
        view_omits=("hole_list",),
    ),
    "pcb_check_placement": Table(
        lists=(
            _by_severity("violations"), _by_severity("rule_dependent"), Missed("not_applied"), Plain("groups", listed=False),
        ),
        optional=_PLACEMENT_RULES,
    ),
    "find_default_class_power_nets": Table(
        lists=(
            _fixed("findings", "power-like net in the Default class", "warning"),
            Missed("unmeasured"), Plain("driver_parts"), Plain("ignored_nets"),
        ),
        item_fields_left_out={"findings": ("track_width_rules",)},
    ),
    "check_testpoint_distances": Table(
        lists=(
            _by_status("rows", "result", {"clear": "info", "unknown": "warning"}),
            _fixed("solder_notes", "solder_note", "info"), Missed("refused"), Missed("unread"),
        ),
    ),
    "find_cut_off_zone_areas": Table(
        lists=(
            Findings("areas", lambda a: "with a proposed via" if a.get("proposed_via") else "without a via point", lambda a: "warning"),
            Missed("unreadable"), Missed("unknown_nets", "not a net of the board"), Plain("net_layers"),
        ),
    ),
}


def _get(node: Any, path: str) -> Any:
    for key in path.split("."):
        node = node.get(key) if isinstance(node, dict) else None
    return node


def _without(node: dict, path: str) -> dict:
    """``node`` without the value at ``path``; the dicts on the way are copies."""
    key, _, rest = path.partition(".")
    if key not in node:
        return node
    out = dict(node)
    if not rest:
        del out[key]
    elif isinstance(out[key], dict):
        out[key] = _without(out[key], rest)
    return out


def _put(node: dict, path: str, value: Any) -> Callable[[], None]:
    """Sets ``path`` (its parents are there) and returns what takes it back."""
    *parents, key = path.split(".")
    for parent in parents:
        node = node[parent]
    node[key] = value
    return lambda: node.pop(key)


def _no_list_claims(node: Any) -> Any:
    """Takes out what says that a list is whole: in the short answer that is not so."""
    if isinstance(node, dict):
        return {k: _no_list_claims(v) for k, v in node.items()
                if not (v is False and (str(k).endswith("truncated") or k == "pairs_cut")) and k != "listed_count"}
    if isinstance(node, list):
        return [_no_list_claims(v) for v in node]
    return node


def _is_cut(node: Any) -> bool:
    if isinstance(node, dict):
        return any((v is True and str(k).endswith("truncated")) or _is_cut(v) for k, v in node.items())
    return isinstance(node, list) and any(_is_cut(v) for v in node)


def _slim(item: Any, fields: tuple[str, ...]) -> Any:
    if not fields or not isinstance(item, dict):
        return item
    out = {k: v for k, v in item.items() if k not in fields}
    if "pairs" in item and "pairs" in fields and "pairs_cut" in out:
        out["pairs_cut"] = len(item["pairs"]) > 1
    return out


def _view_of(complete: dict, table: Table) -> dict:
    """``complete`` without the item fields the answer without detail never held."""
    out = complete
    for spec in table.lists:
        items = _get(complete, spec.path)
        fields = tuple(f for f in table.item_fields_left_out.get(spec.path, ()) if f in table.view_omits)
        if fields and isinstance(items, list):
            slim = [_slim(item, fields) for item in items]
            out = _replaced(out, spec.path, slim)
            parent = spec.path.rpartition(".")[0]
            if "pairs_cut" in (_get(out, parent) or {}):  # the list's own flag follows its rows
                out = _replaced(out, f"{parent}.pairs_cut", any(row.get("pairs_cut") for row in slim))
    return out


def _replaced(node: dict, path: str, value: Any) -> dict:
    key, _, rest = path.partition(".")
    return {**node, key: _replaced(node.get(key) or {}, rest, value) if rest else value}


def _reason_of(spec: Missed, item: Any, nets: set[str]) -> tuple[str, str | None]:
    if isinstance(item, str):
        if spec.reason:
            return spec.reason, item
        head, found, tail = item.partition(": ")  # "<net>: <why>", the net proven to be one of the result's
        return (tail, head) if found and head in nets else (item, None)
    name = next((item[k] for k in _NAMES if isinstance(item.get(k), str) and item.get(k)), None) if isinstance(item, dict) else None
    reason = item.get("reason") if isinstance(item, dict) else None
    if isinstance(reason, str) and reason:
        return reason, name
    rest = {k: v for k, v in item.items() if k not in _NAMES} if isinstance(item, dict) and name else item
    return spec.reason or json.dumps(rest, sort_keys=True, default=str), name


def _short(complete: dict, table: Table, full_lists: dict) -> dict:
    present = [spec for spec in table.lists if isinstance(_get(complete, spec.path), list)]
    rest = complete
    for path in (*(spec.path for spec in present), *table.optional):
        rest = _without(rest, path)
    rest = _no_list_claims(rest)
    nets = {row["net"] for row in complete.get("nets") or [] if isinstance(row, dict) and isinstance(row.get("net"), str)}

    findings: list[tuple[dict, list, str]] = []  # row, its items, list path
    missed: list[tuple[dict, list[str]]] = []
    plain: list[tuple[str, list]] = []
    left: dict[str, Any] = {}
    fields_left_out: dict[str, list[str]] = {}
    for spec in present:
        items = _get(complete, spec.path)
        if not items:
            continue
        fields = table.item_fields_left_out.get(spec.path, ())
        if fields:
            fields_left_out[spec.path] = list(fields)
        if isinstance(spec, Findings):
            kinds: dict[tuple[str, str], list] = {}
            for item in items:
                known = isinstance(item, dict)
                key = (str(spec.severity(item)) if known else "error", str(spec.kind(item)) if known else "not read")
                kinds.setdefault(key, []).append(_slim(item, fields))
            for (severity, kind), of_kind in kinds.items():
                findings.append(({"list": spec.path, "severity": severity, "kind": kind, "count": len(of_kind)}, of_kind, spec.path))
            left[spec.path] = len(items)
        elif isinstance(spec, Missed):
            reasons: dict[str, list[str | None]] = {}
            for item in items:
                reason, name = _reason_of(spec, item, nets)
                reasons.setdefault(reason, []).append(name)
            for reason, names in reasons.items():
                named = [n for n in names if n is not None]
                row = {"list": spec.path, "reason": reason, "count": len(names)}
                if named:
                    row["references_left_out"] = len(named)
                missed.append((row, named))
        else:
            plain.append((spec.path, [_slim(item, fields) for item in items] if spec.listed else []))
            left[spec.path] = len(items)

    def rank(severity: str) -> int:
        return _SEVERITIES.index(severity) if severity in _SEVERITIES else len(_SEVERITIES)

    findings.sort(key=lambda f: rank(f[0]["severity"]))
    how = (f"the complete answer is in the file {full_lists['path']}" if "path" in full_lists else
           "no file could be written: call again with detail=true for the whole answer")
    out: dict[str, Any] = {k: rest.pop(k) for k in ("status", "ok", "reason") if k in rest}
    out["full_lists"] = full_lists
    out["finding_kinds"] = [row for row, _, _ in findings]
    if missed:
        out["not_checked_by_reason"] = [row for row, _ in missed]
    references = sum(len(named) for _, named in missed)
    out["left_out"] = {**left, "references": references, "how_to_get": how}
    if fields_left_out:
        out["left_out"]["fields_of_listed_items"] = fields_left_out
    out["listed"] = {}
    out.update(rest)
    filled = Filled(out)

    def add_item(path: str, item: Any) -> bool:
        def apply() -> None:
            out["listed"].setdefault(path, []).append(item)
            out["left_out"][path] -= 1

        def undo() -> None:
            out["listed"][path].pop()
            if not out["listed"][path]:
                del out["listed"][path]
            out["left_out"][path] += 1

        return filled.add(apply, undo)

    def in_turn(rows: list[tuple[dict, list, str]]) -> None:
        """One item of each kind in turn, so that no kind takes the room of the others."""
        at = 0
        while rows:
            rows = [(row, items, path) for row, items, path in rows if add_item(path, items[at]) and at + 1 < len(items)]
            at += 1

    for severity in range(len(_SEVERITIES)):
        in_turn([f for f in findings if rank(f[0]["severity"]) == severity])
    filled.references([(row, named) for row, named in missed if named])
    in_turn([f for f in findings if rank(f[0]["severity"]) == len(_SEVERITIES)])
    for path, items in plain:
        for item in items:
            if not add_item(path, item):
                break
    for path in table.optional:
        value = _get(complete, path)
        if value is None:
            continue
        out["left_out"][path] = "not listed"
        taken: list[Callable[[], None]] = []

        def apply(path: str = path, value: Any = value, taken: list = taken) -> None:
            taken.append(_put(out, path, value))
            del out["left_out"][path]

        def undo(path: str = path, taken: list = taken) -> None:
            taken.pop()()
            out["left_out"][path] = "not listed"

        filled.add(apply, undo)

    for key in [k for k, v in out["left_out"].items() if v == 0]:
        del out["left_out"][key]
    if not out["listed"]:
        del out["listed"]
    if output_detail.size(out) > LIMIT:
        full_lists["over_size_limit"] = (f"what is always given (statuses, reasons, counts, kinds and the fields that are no "
                                         f"list) is over {LIMIT} characters by itself and is not cut")
    return out


def answer(tool: str, complete: dict, *, project: Path, detail: bool, view: dict | None = None) -> dict:
    """``view`` (the tool's own default answer) or ``complete`` if it holds everything and fits, else the short answer.
    ``detail=True`` returns ``complete`` when it fits one answer (output_detail.ANSWER_LIMIT) or there is no file for it."""
    table = TOOLS[tool]
    if detail:
        if output_detail.size(complete) <= output_detail.ANSWER_LIMIT:
            return complete
    else:
        brief = view if view is not None else _view_of(complete, table)
        # a list the view shortened without a flag of its own (rule_dependent, not_applied) is as cut as one with it
        shortened = any(isinstance(there := _get(brief, spec.path), list) and len(there) != len(_get(complete, spec.path) or [])
                        for spec in table.lists)
        if not shortened and not _is_cut(brief) and output_detail.size(brief) <= BUDGET:
            return brief
    full_lists = {**output_detail.keep_complete(complete, project), "how_to_see": _HOW}
    if detail:
        if "path" not in full_lists:
            return {**complete, "full_lists": {**full_lists, "note": "nothing is cut here"}}
        full_lists["why"] = f"detail=true is over {output_detail.ANSWER_LIMIT} characters, so this is the short answer"
    return _short(complete, table, full_lists)
