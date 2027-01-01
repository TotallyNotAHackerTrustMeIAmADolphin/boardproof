"""The standard answer of the checks with long lists (issue 868), built as ``bom_summary`` builds its own (issue 865).

A result within BUDGET is returned as it is. A longer one goes to the file of ``output_detail`` (issue 792) and the answer
is short; no text in it is cut. TOOLS says, for each tool, which lists of its result may be shortened and which fields of
their items may stay in the file only. It names what may be LEFT OUT: every other field of every item that holds text, at
any depth, is given as a reason row, so a field a tool gains later is shown until someone lists it. Texts that differ only
in numbers, references or net names share a row. Every field outside the shortened lists stays whole. Always there: those
fields, one row per kind of finding and the reason rows, over LIMIT if need be. Then, each item only whole and only while
it fits: errors, warnings, the names behind the reasons, the other findings, the items of the plain lists and the optional
sections. What does not fit is counted under left_out."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from boardproof import output_detail
from boardproof.bom_summary import BUDGET, LIMIT, Filled

_HOW = "call again with detail=true: the complete answer, when it fits one answer or there is no file"
_SEVERITIES = ("error", "warning")  # then everything else
_NAMES = ("reference", "name", "footprint", "item", "net")  # the field that names what a reason is about
# the fields whose values are references and net names: in a reason text they do not make a different kind of reason
_NAME_FIELDS = frozenset({"reference", "capacitor", "capacitors", "ic", "ics", "testpoint", "part", "footprint", "footprints", "components",
                          "net", "nets", "supply_net", "a", "b", "unrecognised_nets"})
_ITEM = "(item)"  # the field of a list whose items are bare texts
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"  # names one item, as a reference does
SIZE_TEXT = """
        Length of the answer (whatever is said above about lists): a short result is returned as described. One over 7000
        characters is written to the file `full_lists.path` names (JSON, outside the project, the newest 20 are kept) with
        every item of the result (of a paged list: the page asked for), and the answer is short: status, every field
        outside the long lists, `finding_kinds` (every kind of finding by list, severity and kind, with its count),
        `not_checked_by_reason` (every kind of reason: the reason text of the items, texts that differ only in numbers,
        item uuids, references or net names in one row with one of them whole, `count` items and `different_texts`; the
        rest of them is in the file. Any value with a space in it that does not describe the finding itself is given there,
        a sheet note or a name with a space too) and, while they fit, whole items under `listed` (by the list's place in the file), errors before
        warnings. `left_out` counts what is not listed, per list of the file, and names in `fields_only_in_file` the item
        fields that are only there. `of_the_file` holds what a section says about its lists as they are in the file, not
        in this answer. No text is cut: an answer whose fixed part alone is over 8000 characters says
        full_lists.over_size_limit. Report what is left out from the file. detail=true returns the whole result when it is
        at most 40,000 characters, else the short answer and the file.
        """


@dataclass(frozen=True)
class Findings:
    """A list of findings: a row per severity and kind, then the items, errors first."""

    path: str
    kind: Callable[[dict], Any]
    severity: Callable[[dict], Any]
    file_only: str = ""  # fields of an item that are identity, measurement or description: they may stay in the file only
    why: str = ""  # the fields that are known to say why; any field not in file_only is shown, listed here or not


@dataclass(frozen=True)
class Missed:
    """A list of what was not checked: a row per reason, with the names."""

    path: str
    file_only: str = ""
    why: str = ""
    reason: str | None = None  # the reason of every item, for a list that gives none


@dataclass(frozen=True)
class Plain:
    """Any other list: counted; its items are listed while they fit, unless they only make sense with the whole list."""

    path: str
    file_only: str = ""
    why: str = ""
    listed: bool = True


@dataclass(frozen=True)
class Table:
    lists: tuple = ()
    optional: tuple[str, ...] = ()  # sections that are no lists, added whole while they fit
    item_fields_left_out: dict[str, tuple[str, ...]] = field(default_factory=dict)  # per list, fields of a listed item
    view_omits: tuple[str, ...] = ()  # item fields the tool's answer without detail never held


def _under(prefix: str, names: str) -> str:
    return " ".join(f"{prefix}.{name}" for name in names.split())


_WHICH = _under("which", "reference uuid")
_PAIR = "pad_a pad_b status net ic pin pin_function capacitor_pad capacitor_side ic_side pad_boxes"
_CAPACITOR_ROW = ("capacitor uuid ground_pad supply_pad net supply_net ic side status "
                  + _under("nearest", _PAIR) + " " + _under("pairs", _PAIR))
_PAIR_WHY = "reasons nearest.reasons pairs.reasons worst.reasons"
_SKIPPED = Missed("skipped", "reference net nets pad uuid uuids ic unrecognised_nets", "reason details")
_ERC_FINDING = "type type_str severity description sheet items suggestions sheet_status sheet_note sheet_reported sheet_candidates"
_GROUPS = "rule key severity type types sheets note components " + _WHICH
_PLACEMENT_FINDING = "type severity description components " + _WHICH
_NOT_APPLIED = Missed("not_applied", "source name kind condition", "reason condition_not_read")
_SILK_NOT_CHECKED = "footprint kind layer " + _WHICH
_PROBED = "kind part pad net layer distance_is"


def _by_severity(path: str, why: str = "may_be_overridden_by") -> Findings:
    return Findings(path, lambda f: f.get("type"), lambda f: f.get("severity"), _PLACEMENT_FINDING, why)


def _fixed(path: str, kind: str, severity: str, file_only: str, why: str = "") -> Findings:
    return Findings(path, lambda f: kind, lambda f: severity, file_only, why)


def _by_status(path: str, key: str, severities: dict[str, str], file_only: str, why: str) -> Findings:
    # a status that is not in the table counts as an error: it is never pushed behind the good rows
    return Findings(path, lambda f: f.get(key), lambda f: severities.get(f.get(key), "error"), file_only, why)


_ROWS = {"ok": "info", "incomplete": "warning", "bulk": "warning"}

TOOLS: dict[str, Table] = {
    "sch_run_erc": Table(
        lists=(
            Findings("violations", lambda f: f.get("type"), lambda f: "excluded" if f.get("excluded") else f.get("severity"), _ERC_FINDING),
            Plain("groups", _GROUPS, listed=False), Plain("grouping.ungrouped_indexes", listed=False),
        ),
        item_fields_left_out={"violations": ("suggestions", "type_str", "source_position")},
    ),
    "report_critical_nets": Table(
        lists=(
            Missed("incomplete_reasons", why=_ITEM), Missed("unknown_nets", _ITEM, reason="not a net of the board"),
            Missed("unreadable", why=_ITEM),
            Plain("nets", "net layers.layer neighbours.layer neighbours.net opposite.layer opposite.opposite_layer opposite.net"),
            Plain("lines", _ITEM, listed=False),
        ),
        item_fields_left_out={"nets": ("neighbours", "opposite", "layers")},
    ),
    "pcb_check_collisions": Table(
        lists=(
            _by_severity("collisions"),
            _fixed("copper_edge.findings", "copper_outside_edge", "error", "kind item layer footprint " + _WHICH),
            _by_severity("rule_dependent"),
            _fixed("silk_edge.findings", "silk_edge", "warning", "footprint layer item " + _WHICH),
            _fixed("silk_overlaps.overlaps", "silk_overlap", "warning", "footprints layer items " + _WHICH),
            Missed("silk_overlaps.not_checked", _SILK_NOT_CHECKED, "reason"),
            Missed("silk_edge.not_checked", _SILK_NOT_CHECKED, "reason"),
            _fixed("silk_over_pads.findings", "silk_over_pad", "warning", "footprint layer item pad_footprint pad " + _WHICH),
            _fixed("silk_over_pads.possible", "silk_may_cover_pad", "info", "footprint layer item pad_footprint pad " + _WHICH),
            Missed("silk_over_pads.not_checked", _SILK_NOT_CHECKED, "reason"),
            Missed("not_read", why=_ITEM), Plain("kicad_ignores", _ITEM),
            _NOT_APPLIED, Plain("groups", _GROUPS, listed=False),
        ),
    ),
    "check_ground_copper_paths": Table(
        lists=(
            _by_status("ics.items", "status", _ROWS, "ic uuid net ground_pads status " + _under("worst", _PAIR) + " " + _under("pairs", _PAIR),
                       _PAIR_WHY + " pairs_scope"),
            _by_status("capacitors.items", "status", _ROWS, _CAPACITOR_ROW, _PAIR_WHY),
            _SKIPPED, Plain("classification.capacitors", _ITEM), Plain("classification.ics", _ITEM),
        ),
        item_fields_left_out={"ics.items": ("pairs",), "capacitors.items": ("pairs",)},
        view_omits=("pairs",),
    ),
    "check_decoupling_placement": Table(
        lists=(
            _by_status("capacitors.items", "status", _ROWS, _CAPACITOR_ROW, _PAIR_WHY),
            _SKIPPED,
            Missed("classification.excluded_by_reference_rule_on_supply_nets", _ITEM,
                   reason="excluded by the reference rule, on a supply net"),
            Missed("classification.unclassified_shared_nets", "net capacitors ics", reason="shared net not classified as supply"),
            Missed("classification.unrecognised_voltage_nets", _ITEM, reason="voltage net not recognised"),
            Plain("classification.capacitors", _ITEM), Plain("classification.ics", _ITEM),
        ),
        item_fields_left_out={"capacitors.items": ("pairs",)},
    ),
    "report_clearance_coverage": Table(
        lists=(
            Findings(
                "net_pairs.items", lambda p: p.get("source"),
                lambda p: "warning" if p.get("may_be_overridden_by") or p.get("checked") is not True else "info",
                "a b a_class b_class source rule severity", "may_be_overridden_by",
            ),
            Plain("rules", "name condition layer severity text " + _under("constraints", "clearance hole_clearance")),
            Plain("classes", "name nets"),
        ),
        item_fields_left_out={"classes": ("nets",)},
    ),
    "check_vias_in_pads": Table(
        lists=(
            Findings("findings", lambda f: f.get("kind"), lambda f: "accepted" if "accepted_reason" in f else "error",
                     "pad side kind text line", "accepted_reason"),
            Missed("unmeasured", "item reference", "reason"),
            Plain("pads", "pad side footprint net " + _under("mask_state", "front back") + " "
                  + _under("hole_list", "owner front back plugged"), "fab_limits_not_published"),
            Plain("large_pads_without_holes.pads", _ITEM),
        ),
        item_fields_left_out={"pads": ("hole_list",)},
        view_omits=("hole_list",),
    ),
    "pcb_check_placement": Table(
        lists=(_by_severity("violations"), _by_severity("rule_dependent"), _NOT_APPLIED, Plain("groups", _GROUPS, listed=False),
               Missed("not_read", why=_ITEM), Plain("hints", "type severity description components"), Plain("kicad_ignores", _ITEM)),
        optional=("design_rules.effective_rules",),
    ),
    "find_default_class_power_nets": Table(
        lists=(
            _fixed("findings", "power-like net in the Default class", "warning",
                   "net kind basis class assigned_undefined_classes suggested_class suggested_basis line "
                   + _under("track_width_rules", "rule applies") + " " + _under("wider_sibling", "net class")),
            Missed("unmeasured", why=_ITEM), Plain("driver_parts", "ref basis"),
            Plain("ignored_nets", _ITEM),
        ),
        item_fields_left_out={"findings": ("track_width_rules",)},
    ),
    "check_testpoint_distances": Table(
        lists=(
            _by_status("rows", "result", {"clear": "info", "unknown": "warning"},
                       "testpoint uuid found_by pad net layers exposed_on result "
                       + _under("nearest_pad", _PROBED) + " " + _under("under_probe_mm", _PROBED),
                       "not_measured nearest_pad.note under_probe_mm.note"),
            _fixed("solder_notes", "solder_note", "info", "testpoint testpoint_pad part pad net layer copper_gap_is"),
            Missed("refused", "reference code", "reason"),
            Missed("unread", "net layers " + _under("item", _PROBED), "reason item.note"),
        ),
    ),
    "find_cut_off_zone_areas": Table(
        lists=(
            Findings("areas", lambda a: "with a proposed via" if a.get("proposed_via") else "without a via point", lambda a: "warning",
                     "net layer " + _under("proposed_via", "layers net connects_to_layer"), "reason"),
            Missed("unreadable", why=_ITEM), Missed("unknown_nets", _ITEM, reason="not a net of the board"),
            Plain("net_layers", "net layer status", "reasons"),
        ),
    ),
}

_ERC_REPORT = "kicad-cli sch erc, read by kicad_tools.erc.report.parse_json_report"
_CONFLICT = "toolsets/verification._run_checks (kicad_tools DRCViolation.from_conflict, placement_conflicts, placement_edge)"
_VIA_FINDING = "pad_vias.check_vias_in_pads, its add()"
_DEFAULT_ROW = "default_class_nets.find_default_class_power_nets, the findings rows"
# A file_only entry is enough for a code, a name or a number: a value with whitespace is a sentence and is shown as a reason,
# whatever the table says. Excepted are these fields, which describe the finding itself, each with the code that fills it
# (issue 868; tests/test_list_answers.py pins the list).
DESCRIBES: dict[tuple[str, str, str], str] = {
    ("sch_run_erc", "violations", "description"): _ERC_REPORT,
    ("sch_run_erc", "violations", "items"): _ERC_REPORT,
    ("sch_run_erc", "violations", "suggestions"): "kicad_tools.erc, the suggestions of a parsed violation",
    ("sch_run_erc", "groups", "note"): "erc_groups._group",
    ("pcb_check_collisions", "collisions", "description"): _CONFLICT,
    ("pcb_check_collisions", "rule_dependent", "description"): _CONFLICT,
    ("pcb_check_placement", "violations", "description"): _CONFLICT,
    ("pcb_check_placement", "rule_dependent", "description"): _CONFLICT,
    ("check_vias_in_pads", "findings", "text"): _VIA_FINDING,
    ("check_vias_in_pads", "findings", "line"): _VIA_FINDING,
    ("find_default_class_power_nets", "findings", "basis"): _DEFAULT_ROW,
    ("find_default_class_power_nets", "findings", "suggested_basis"): _DEFAULT_ROW,
    ("find_default_class_power_nets", "findings", "line"): _DEFAULT_ROW,
    ("find_default_class_power_nets", "driver_parts", "basis"): "default_class_nets, driver_parts",
    ("report_critical_nets", "lines", _ITEM): "critical_nets.report_critical_nets, one line per row of the report",
}


def texts(item: Any, path: str = "") -> list[tuple[str, str]]:
    """``(field, text)`` for every text of an item, at any depth; a field is named by its keys, lists not counted."""
    if isinstance(item, dict):
        return [found for k, v in item.items() for found in texts(v, f"{path}.{k}" if path else str(k))]
    if isinstance(item, (list, tuple)):
        return [found for v in item for found in texts(v, path)]
    return [(path or _ITEM, item)] if isinstance(item, str) and item else []


def _names(node: Any, under: str = "", out: set[str] | None = None) -> set[str]:
    """The references and net names the result gives as such. A word of letters only is left out unless it is all capitals,
    so that no ordinary word of a sentence is taken for a net."""
    out = set() if out is None else out
    if isinstance(node, dict):
        for k, v in node.items():
            _names(v, str(k), out)
    elif isinstance(node, (list, tuple)):
        for v in node:
            _names(v, under, out)
    elif isinstance(node, str) and under in _NAME_FIELDS | {"unknown_nets"} and len(node) > 1:
        if not node.isalpha() or node.isupper():
            out.add(node)
    return out


def _kind_of_text(names: set[str]) -> Callable[[str], str]:
    """The text without what does not make it another kind: references, net names and numbers."""
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, sorted(names, key=len, reverse=True))) + r")(?!\w)") if names else None
    def kind(text: str) -> str:
        text = re.sub(_UUID, "<name>", text)
        return re.sub(r"\d+(?:\.\d+)?", "#", pattern.sub("<name>", text) if pattern else text)

    return kind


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


_LIST_CLAIMS = ("truncated", "listed_count", "all_listed", "returned", "next_offset", "offset", "pairs_cut")


def _stays(key: str) -> bool:
    """In a section with a shortened list: totals, counts, statuses and reasons."""
    return key in ("total", "count", "status", "reason", "reasons") or key.endswith("_count")


def _claims_moved(rest: dict, paths: list[str]) -> dict:
    """What a section says about its shortened lists is moved under its ``of_the_file``, so that nothing there reads as a
    claim about this answer."""
    for parent in dict.fromkeys(path.rpartition(".")[0] for path in paths):
        section = _get(rest, parent) if parent else rest
        if not isinstance(section, dict):
            continue
        if parent:
            moved = {k: v for k, v in section.items() if not _stays(str(k))}
        else:
            lists = [path for path in paths if "." not in path]
            moved = {k: v for k, v in section.items()
                     if k in _LIST_CLAIMS or any(k in (f"{path}_truncated", f"{path}_listed") for path in lists)}
        if moved:
            kept = {**{k: v for k, v in section.items() if k not in moved}, "of_the_file": moved}
            rest = _replaced(rest, parent, kept) if parent else kept
    return rest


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


def _fields(item: Any, path: str = "") -> set[str]:
    """Every field of an item that has a value, texts, numbers and flags alike, named as in ``texts``."""
    if isinstance(item, dict):
        return {found for k, v in item.items() for found in _fields(v, f"{path}.{k}" if path else str(k))}
    if isinstance(item, (list, tuple)):
        return {found for v in item for found in _fields(v, path)}
    return set() if item is None or item == "" or not path else {path}


def _reason_rows(tool: str, present: list, complete: dict) -> tuple[list[tuple[dict, list[str]]], dict[str, list[str]]]:
    """The rows of ``not_checked_by_reason`` with the names behind them, and per list of what was not checked the fields
    that are only in the file."""
    lists = {spec.path: _get(complete, spec.path) for spec in present}
    kind_of = _kind_of_text(_names({**{p.rpartition(".")[2]: items for p, items in lists.items()}, "nets": complete.get("nets")}))
    rows: list[tuple[dict, list[str]]] = []
    only_in_file: dict[str, list[str]] = {}
    for spec in present:
        allowed = set(spec.file_only.split())
        describing = {where for t, path, where in DESCRIBES if (t, path) == (tool, spec.path)}

        def left(where: str, text: str, describing: set = describing, allowed: set = allowed) -> bool:
            return where in describing or (where in allowed and not any(c.isspace() for c in text))
        found: dict[tuple[str, str], dict] = {}
        left_fields: set[str] = set()

        def add(key: tuple[str, str], text: str, name: str | None, at: int, found: dict = found) -> None:
            row = found.setdefault(key, {"text": text, "items": set(), "texts": set(), "names": {}})
            row["items"].add(at)
            row["texts"].add(text)
            if name is not None:
                row["names"][at] = name

        for at, item in enumerate(lists[spec.path]):
            name = None
            if isinstance(spec, Missed):
                if isinstance(item, dict):
                    name = next((item[k] for k in _NAMES if isinstance(item.get(k), str) and item.get(k)), None)
                elif spec.reason:
                    name = str(item)
                if spec.reason:
                    add(("reason", spec.reason), spec.reason, name, at)
            given = False
            left_fields |= _fields(item) - {where for where, text in texts(item) if not left(where, text)}
            for where, text in texts(item):
                if left(where, text):
                    continue
                given = True
                field_name = "reason" if where in (_ITEM, "reason") else where
                add((field_name, kind_of(text)), text, name, at)
            if isinstance(spec, Missed) and not given and not spec.reason:  # no item goes uncounted
                add(("reason", json.dumps(item, sort_keys=True, default=str)), json.dumps(item, sort_keys=True, default=str), name, at)
        for (where, _), row in found.items():
            out: dict[str, Any] = {"list": spec.path, **({} if where == "reason" else {"field": where}), "reason": row["text"],
                                   "count": len(row["items"])}
            if len(row["texts"]) > 1:
                out["different_texts"] = len(row["texts"])
            names = list(row["names"].values())
            if names:
                out["references_left_out"] = len(names)
            rows.append((out, names))
        if isinstance(spec, Missed) and left_fields:
            only_in_file[spec.path] = sorted(left_fields - {_ITEM})
    return rows, {path: fields for path, fields in only_in_file.items() if fields}


def _short(tool: str, complete: dict, full_lists: dict) -> dict:
    table = TOOLS[tool]
    present = [spec for spec in table.lists if isinstance(_get(complete, spec.path), list)]
    rest = complete
    for path in (*(spec.path for spec in present), *table.optional):
        rest = _without(rest, path)
    rest = _claims_moved(rest, [spec.path for spec in present if _get(complete, spec.path)])

    findings: list[tuple[dict, list, str]] = []  # row, its items, list path
    plain: list[tuple[str, list]] = []
    left: dict[str, Any] = {}
    missed, only_in_file = _reason_rows(tool, present, complete)
    for spec in present:
        items = _get(complete, spec.path)
        if not items:
            continue
        fields = table.item_fields_left_out.get(spec.path, ())
        if fields:
            only_in_file[spec.path] = list(fields)
        left[spec.path] = len(items)
        if isinstance(spec, Findings):
            kinds: dict[tuple[str, str], list] = {}
            for item in items:
                known = isinstance(item, dict)
                key = (str(spec.severity(item)) if known else "error", str(spec.kind(item)) if known else "not read")
                kinds.setdefault(key, []).append(_slim(item, fields))
            for (severity, kind), of_kind in kinds.items():
                findings.append(({"list": spec.path, "severity": severity, "kind": kind, "count": len(of_kind)}, of_kind, spec.path))
        elif isinstance(spec, Plain):
            plain.append((spec.path, [_slim(item, fields) for item in items] if spec.listed else []))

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
    if only_in_file:
        out["left_out"]["fields_only_in_file"] = only_in_file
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
    return _short(tool, complete, full_lists)
