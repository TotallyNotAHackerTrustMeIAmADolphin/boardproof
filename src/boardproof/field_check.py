"""check_symbol_fields and get_properties: read-only readers of the fields of placed symbols (issues 163 and 122).

get_properties (issue 122, bottom of this module) reads chosen properties of selected or all symbols over the same
hierarchy walk (``_walk``) and the same property reading (``_props``) as check_symbol_fields.

Original docstring of check_symbol_fields: a read-only census of the fields of placed symbols (issue 163).

Neither ``check_connectivity`` nor ERC reports an empty Footprint, a missing LCSC or a Datasheet of
"~", so a schematic can look finished and still produce an incomplete BOM. This module reads every
sheet of the project's tree (from the root sheet, never a directory glob) and lists, per sheet file,
each placed symbol that has a gap in one of the required fields.

It reads and writes nothing else: no scratch copy, no kicad-cli, no write lock. The only reads are
the parses of the sheet files (``sheet_tree.walk``).

A field is a gap when the symbol has no such property (``missing``), its value is empty (``empty``),
only white space (``blank``) or the KiCad placeholder ``~`` (``placeholder``). Names match exactly
(KiCad field names are case sensitive); a property that differs from the asked name only in case is
named in ``case_variant`` of the gap, because it is the usual reason a field looks missing.

Not checked, listed apart under ``skipped`` (complete, by reference and uuid), with the first
matching reason: ``power`` (the library symbol carries the ``(power)`` flag, or the reference starts
with ``#``), ``off_board`` (``(on_board no)``), ``dnp`` (``(dnp yes)``) and ``no_lib_id`` (a symbol node
with no ``lib_id``). ``placed_symbols`` is ``checked`` plus every skipped symbol.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from collections.abc import Iterator
from typing import Any, NamedTuple

from boardproof import connectivity_check, output_detail, sheet_authoring, sheet_editing, sheet_tree, whole_sheets, write_layer
from boardproof.sheet_authoring import SheetAuthoringError

DEFAULT_FIELDS = ("Footprint", "LCSC", "Datasheet")
PLACEHOLDER = "~"
_SKIP_ORDER = ("power", "off_board", "dnp", "no_lib_id")


def _fields(required: Any) -> list[str]:
    if required is None:
        return list(DEFAULT_FIELDS)
    if not isinstance(required, list) or not required:
        raise SheetAuthoringError("invalid_spec", "required_fields must be a non-empty list of field names, or omitted for " + ", ".join(DEFAULT_FIELDS))
    names = [sheet_editing._property_name(name, "required_fields") for name in required]
    if len(set(names)) != len(names):
        raise SheetAuthoringError("invalid_spec", "required_fields names a field twice")
    return names


def _problem(value: str | None) -> str | None:
    """Why ``value`` (None: no such property) is a gap, or None when it is a real value."""
    if value is None:
        return "missing"
    if value == "":
        return "empty"
    if value.strip() == "":
        return "blank"
    if value.strip() == PLACEHOLDER:
        return "placeholder"
    return None


def _reasons(root: Any, symbol: Any, refs: list[str]) -> list[str]:
    """Every reason the symbol is not checked by default, in ``_SKIP_ORDER`` (no_lib_id is decided by the caller)."""
    return [why for why, on in (
        ("power", connectivity_check.is_power(root, symbol) or any(r.startswith("#") for r in refs)),
        ("off_board", any(sheet_tree._atom(n, 0) == "no" for n in symbol.find_children("on_board"))),
        ("dnp", connectivity_check._dnp(symbol))) if on]


def _skip_reason(root: Any, symbol: Any, refs: list[str]) -> str | None:
    return next(iter(_reasons(root, symbol, refs)), None)


_INCLUDABLE = ("off_board", "dnp")  # power symbols are never components with fields to check
PLACEHOLDER_MEANING = {
    "old": "KiCad reads ~ as empty (file version below 20250318)",
    "new": "KiCad keeps ~ as literal text (file version 20250318 or later)",
}
_MEASURED_PLACEHOLDER = ("Footprint", "Datasheet")  # the fields measured in tests/test_kicad_field_rules.py
_MULTI_UNIT_NOTE = ("a part with several units on one sheet is checked per placed unit; the netlist of KiCad reads the Footprint or Datasheet of one "
                    "unit copy when the units hold different values, and unit 1 is not preferred: which copy wins depends on the order of the "
                    "symbols in the file and on the number of units placed (measured: unit 1's value wins in some orders and loses in others, "
                    "also when every unit is filled, when unit 1 is empty, and when unit 1 is not placed at all); so a gap on one unit may or may "
                    "not show in the netlist; fill the field with the same value on every unit")


def _include(value: Any) -> set[str]:
    if value is None:
        return set()
    if not isinstance(value, list) or not value or any(v not in _INCLUDABLE for v in value) or len(set(value)) != len(value):
        raise SheetAuthoringError("invalid_spec", "include must be a non-empty list of distinct names from " + ", ".join(_INCLUDABLE) + ", or omitted")
    return set(value)


def _file_version(parsed: Any) -> int | None:
    return sheet_editing._root_version(parsed)


class Placed(NamedTuple):
    """One symbol node of a sheet file, with what the project's sheet tree says about it (shared by the readers of this module)."""

    node: Any
    parsed: Any
    uuid: str
    lib_id: str  # "" when the node has no lib_id
    own: str  # the Reference text
    refs: list[str]  # instance references of every use of the sheet (else the Reference text)
    unit: str
    uses: int


def _resolve(sch_path: str, root_sch: str | None) -> tuple[Path, Any]:
    """The root sheet file and the readable tree for ``sch_path``; refuses a sheet the tree does not reach."""
    file = Path(sch_path)
    if not file.is_file():
        raise SheetAuthoringError("file_not_found", f"sheet not found: {file}")
    root_file = sheet_authoring.find_root(file, root_sch)
    tree = sheet_authoring._require_tree(root_file)
    if file.resolve() not in {f.resolve() for f in tree.files}:
        raise SheetAuthoringError("parent_not_in_tree", f"{file.name} is not reached from the root sheet {root_file.name}", **tree.report())
    return root_file, tree


def _resolve_project(sch_path: str, root_sch: str | None) -> tuple[Path, whole_sheets.Project]:
    """``_resolve`` for a tool whose answer is about the project: its further top-level sheets are read too (issue 837)."""
    file = Path(sch_path)
    if not file.is_file():
        raise SheetAuthoringError("file_not_found", f"sheet not found: {file}")
    root_file = sheet_authoring.find_root(file, root_sch)
    project = whole_sheets.read_project(sheet_authoring._require_tree(root_file))
    if file.resolve() not in {f.resolve() for f in project.tree.files}:
        raise SheetAuthoringError("parent_not_in_tree", f"{file.name} is not reached from the root sheet {root_file.name}", **project.tree.report())
    return root_file, project


def _walk(tree: Any) -> Iterator[tuple[str, list[Placed]]]:
    """Per sheet file of the tree (each once): its relative name and every symbol node on it."""
    by_symbol: dict[tuple[str, str], list[dict[str, str]]] = {}
    for rec in sheet_tree.placed_instances(tree):
        by_symbol.setdefault((rec["sheet"], rec["uuid"]), []).append(rec)
    for path in tree.files:
        rel = tree.rel(path)
        parsed = sheet_tree.parsed_sheet(tree, path)
        rows: list[Placed] = []
        for symbol in parsed.find_children("symbol"):
            uuid = sheet_tree._uuid(symbol)
            records = by_symbol.get((rel, uuid), [])
            own = sheet_tree._property(symbol, "Reference")
            lib = symbol.find_children("lib_id")
            rows.append(Placed(symbol, parsed, uuid, sheet_tree._atom(lib[0], 0) if lib else "", own, [r["ref"] for r in records] or [own],
                               records[0]["unit"] if records else "1", len(records) or 1))
        yield rel, rows


def _props(symbol: Any) -> dict[str, str]:
    """The properties of a symbol node by name, the first node of a name winning."""
    return {n: v for n, v, _ in map(sheet_tree.property_parts, reversed(symbol.find_children("property")))}


# The names of the LCSC part number field, the project's own first (issues 407 and 460 item 16). One list: the alias finder
# below and the BOM check (bom_lcsc.LCSC_FIELDS) both read it.
LCSC_ALIASES = ("LCSC", "LCSC Part", "LCSC Part #", "LCSC#", "JLCPCB Part", "JLCPCB Part #", "LCSC_PN", "JLC", "JLCPCB")

# The names of the manufacturer part number field; bom_lcsc.MPN_FIELDS reads them too (issue 548).
MPN_ALIASES = ("MPN", "Mfr. Part #", "Manufacturer_Part_Number", "Manufacturer Part Number", "MFR_PN", "Manufacturer_PN", "PN")

ALIAS_GROUPS = (  # issue 407: names that mean one field; the first is the one the project uses
    LCSC_ALIASES,
    MPN_ALIASES,
    ("Manufacturer", "MFR"),
)


# Issue 930: the fields a part is ordered by. Two of one group with different values name two parts, and nothing may pick one.
# "Supplier Part" is generic: it counts only with a C<digits> value or with Supplier = LCSC, else it is another supplier's number.
ORDER_NUMBER, MAKER_NUMBER = "order number", "maker number"
ORDER_GROUPS = ((ORDER_NUMBER, (*LCSC_ALIASES, "Supplier Part")), (MAKER_NUMBER, MPN_ALIASES))
_LCSC_NUMBER = re.compile(r"C[0-9]+")


def compare_value(value: Any) -> str:
    """A field value as two of them are compared: without case and spaces; KiCad's placeholder ~ is empty."""
    text = "".join(str(value or "").split()).casefold()
    return "" if text == PLACEHOLDER else text


def _held(props: dict[str, str], names: tuple[str, ...]) -> list[tuple[str, str]]:
    """(property name, value) of every non-empty field of one of ``names`` (any case), in the order of ``names``."""
    order = [n.casefold() for n in names]
    rows = sorted((order.index(p.casefold()), p) for p in props if p.casefold() in order)
    return [(p, props[p]) for _, p in rows if compare_value(props[p])]


def order_value(props: dict[str, str], names: tuple[str, ...]) -> str:
    """The value of the first filled field of ``names``; of several spellings of one number the exact C<digits> one."""
    held = [v for _, v in _held(props, names)]
    return next((v for v in held if _LCSC_NUMBER.fullmatch(v)), held[0] if held else "")


def disagreements(units: list[dict[str, str]]) -> list[dict[str, Any]]:
    """The groups of one part whose fields carry different values. ``units``: the properties of every unit of the part.
    ``fields``: name -> value, the values joined with " | " where the units differ under one name."""
    found = []
    for group, names in ORDER_GROUPS:
        seen: dict[str, dict[str, None]] = {}
        for props in units:
            lcsc_supplier = any(k.casefold() == "supplier" and compare_value(v) == "lcsc" for k, v in props.items())
            for name, value in _held(props, names):
                if name.casefold() == "supplier part" and not (lcsc_supplier or _LCSC_NUMBER.fullmatch(value.strip().upper())):
                    continue
                seen.setdefault(name, {})[value] = None
        if len({compare_value(v) for values in seen.values() for v in values}) > 1:
            row = {"group": group, "fields": {name: " | ".join(values) for name, values in seen.items()}}
            if any("${" in v for values in seen.values() for v in values):
                row.update(variable_not_resolved=True, note="a value holds a text variable that was not resolved here, so "
                                                            "whether these name one part is not known")
            found.append(row)
    return found


def disagreement_rows(parts: dict[str, list[dict[str, str]]]) -> list[dict[str, Any]]:
    """One row per reference and group that disagrees. ``parts``: reference -> the properties of each of its units."""
    return [{"reference": ref, **row} for ref in sorted(parts) for row in disagreements(parts[ref])]


def selector(reference: str) -> dict[str, str]:
    """The set_properties selector of a part as ``parts_by_reference`` names it: an unannotated one by its uuid."""
    name, _, uuid = reference.partition(" (")
    return {"uuid": uuid.rstrip(")")} if name.endswith("?") and uuid else {"reference": reference}


def _settle(row: dict[str, Any], written: dict[str, str]) -> str:
    """The set_properties call that ends this disagreement. ``written``: the fields the calling tool has just written."""
    fields = row["fields"]
    new = order_value(written, tuple(fields))
    if new:
        change = {n: new for n, v in fields.items() if compare_value(v) != compare_value(new)}
        why = "if the value just written is the right one; else set every field to the right one"
    else:
        change = dict.fromkeys(fields, f"<the right {row['group']}>")
        why = "with the number of the part you mean in every field (or remove the stale field with remove)"
    items = json.dumps([{**selector(row["reference"]), "set": change}])
    return f"set_properties(items={items}) on the sheet that holds {row['reference']}, {why}"


def order_notice(parts: dict[str, list[dict[str, str]]], written: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    """The keys a writing tool puts first in its answer: {} when no part of ``parts`` disagrees."""
    rows = disagreement_rows(parts)
    if not rows:
        return {}
    for row in rows:
        row["settle"] = _settle(row, (written or {}).get(row["reference"], {}))
    said = "; ".join(f"{r['reference']} ({r['group']}): " + ", ".join(f"{n}={v}" for n, v in r["fields"].items()) for r in rows[:10])
    more = f"; and {len(rows) - 10} more" if len(rows) > 10 else ""
    return {"order_field_warning": f"fields of one part name different parts: {said}{more}",
            "order_field_disagreements": rows}


def _orders(names: Any) -> bool:
    # Supplier = LCSC turns a Supplier Part into an order number
    known = {n.casefold() for _, group in ORDER_GROUPS for n in group} | {"supplier"}
    return any(str(n).casefold() in known for n in names)


def parts_on_sheet(sch_path: str) -> tuple[list[tuple[str, str, dict[str, str]]], str]:
    """``parts_of_project``'s rows of one sheet file, under every reference its symbols have; for a write that refuses a
    part with units on two sheets."""
    rows: list[tuple[str, str, dict[str, str]]] = []
    try:
        for node in write_layer.load(sch_path).find_children("symbol"):
            if node.find_children("lib_id"):
                refs = [sheet_editing._ref(node)] + [r.get_string(0) for i in node.find_children("instances")
                                                     for p in i.find_children("project") for u in p.find_children("path")
                                                     for r in u.find_children("reference")]
                rows += [(ref, sheet_editing._uuid(node), _props(node)) for ref in dict.fromkeys(refs)]
    except Exception as exc:  # noqa: BLE001 -- after a write: a read that fails is said, never read as agreement
        return rows, f"the sheet could not be read: {sheet_authoring.why_of(exc)}"
    return rows, ""


def parts_of_project(sch_path: str, root_sch: str | None = None) -> tuple[list[tuple[str, str, dict[str, str]]], str]:
    """(reference, uuid, properties) of every symbol node of the project, and why not all of them were read ("" when all were).
    A sheet that no project holds is read by itself."""
    rows: list[tuple[str, str, dict[str, str]]] = []
    try:
        try:
            _, project = _resolve_project(sch_path, root_sch)
        except SheetAuthoringError as exc:
            for node in write_layer.load(sch_path).find_children("symbol"):
                if node.find_children("lib_id"):
                    rows.append((sheet_editing._ref(node), sheet_editing._uuid(node), _props(node)))
            return rows, f"only this sheet was read: {sheet_authoring.why_of(exc)}"
        for _rel, placed in _walk(project.tree):
            for sym in placed:
                if sym.node.find_children("lib_id"):
                    rows += [(ref, sym.uuid, _props(sym.node)) for ref in dict.fromkeys(sym.refs)]
        why = project.unread_reason if project.not_read else "; ".join(project.tree.problems)
        return rows, why
    except Exception as exc:  # noqa: BLE001 -- after a write: a read that fails is said, never read as agreement
        return rows, f"the sheets could not be read: {exc}"


def parts_by_reference(rows: list[tuple[str, str, dict[str, str]]]) -> dict[str, list[dict[str, str]]]:
    """reference -> the properties of its units. An unannotated reference names no part: each symbol stands alone."""
    parts: dict[str, list[dict[str, str]]] = {}
    for ref, uuid, props in rows:
        if not ref.startswith("#"):
            parts.setdefault(f"{ref} ({uuid})" if ref.endswith("?") else ref, []).append(props)
    return parts


def notice_after_write(result: dict[str, Any], sch_path: str, root_sch: str | None = None,
                       touched: dict[str, dict[str, Any]] | None = None, one_sheet: bool = False) -> dict[str, Any]:
    """``result`` of a tool that wrote symbol fields, led by the disagreements of the parts it wrote (issue 930). ``touched``:
    reference or uuid -> the fields the call set on it ({} when it does not say); None: every part. ``one_sheet``: the parts
    have all their units on ``sch_path``, so no project is looked for again. Nothing is changed."""
    if not result.get("ok", result.get("status") == "ok") or result.get("written") is False or result.get("dry_run"):
        return result
    rows, unread = parts_on_sheet(sch_path) if one_sheet else parts_of_project(sch_path, root_sch)
    written: dict[str, dict[str, str]] = {}
    chosen = set()
    for ref, uuid, _ in rows:
        if touched is None:
            chosen.add(ref)
            continue
        for key, fields in touched.items():
            if key in (ref, uuid):
                chosen.add(ref)
                written.setdefault(ref, {}).update(
                    {n: str(v.get("value", "") if isinstance(v, dict) else v) for n, v in (fields or {}).items()})
    parts = parts_by_reference([row for row in rows if row[0] in chosen])
    notice = order_notice(parts, written)
    if unread:
        notice["order_field_check_incomplete"] = f"not every order-number field was compared: {unread}"
    return {**notice, **result}


def order_counts(result: dict[str, Any], sch_path: str, root_sch: str | None = None) -> dict[str, Any]:
    """``result`` of a project check with the number of parts whose order-number or maker-number fields disagree (issue 930),
    and which. null, never 0, with the reason when none was found and not every sheet was read."""
    rows, unread = parts_of_project(sch_path, root_sch)
    found = disagreement_rows(parts_by_reference(rows))
    out: dict[str, Any] = {"parts_with_disagreeing_order_numbers": len({r["reference"] for r in found}) if found or not unread else None}
    if found:
        out["order_field_disagreements"] = found
    if "no_findings" in result and (found or unread):
        out["no_findings"] = False
    if unread:
        out["order_field_check_incomplete"] = f"not every order-number field was compared: {unread}"
    return {**result, **out}


def board_notice(result: dict[str, Any], pcb_path: str) -> dict[str, Any]:
    """``result`` of a tool that wrote footprint fields into ``pcb_path``, led by the parts of that board whose fields disagree."""
    try:
        parts: dict[str, list[dict[str, str]]] = {}
        for node in write_layer.load(pcb_path).find_children("footprint"):
            props = _props(node)
            parts.setdefault(props.get("Reference") or f"? ({len(parts)})", []).append(props)
        notice = order_notice(parts)
    except Exception as exc:  # noqa: BLE001 -- after a write: a read that fails is said, never read as agreement
        notice = {"order_field_check_incomplete": f"the order-number fields of the written board were not compared: {exc}"}
    for row in notice.get("order_field_disagreements", []):
        row["settle"] = (f"set the fields of {row['reference']} to one value with set_properties on the schematic, then import again with "
                         "update_fields=true (and remove_extra_fields=true for a field only the footprint has)")
    return {**notice, **result}


def variant_notice(result: dict[str, Any], variants: list[dict], scan: dict[str, list[tuple]], variant_rows: Any) -> dict[str, Any]:
    """``result`` of confirm_assembly_variants led by the parts whose fields disagree in a variant it wrote. ``scan``: the
    written trees, reference -> (file, root, symbol, instance path) per unit; ``variant_rows``: its reader of an instance path."""
    rows: list[dict[str, Any]] = []
    for variant in variants:
        parts = {s["reference"]: [{**_props(symbol), **variant_rows(path).get(variant["name"], {}).get("fields", {})}
                                  for _file, _root, symbol, path in scan[s["reference"]]]
                 for s in variant["symbols"] if _orders(s["fields"])}
        for row in disagreement_rows(parts):
            settle = (f"propose_assembly_variants with fields for {row['reference']} in variant {variant['name']!r} that give every "
                      f"{row['group']} field the right value, then confirm_assembly_variants")
            rows.append({"variant": variant["name"], **row, "settle": settle})
    if not rows:
        return result
    said = "; ".join(f"{r['reference']} in variant {r['variant']}: " + ", ".join(f"{n}={v}" for n, v in r["fields"].items()) for r in rows[:10])
    return {"order_field_warning": f"fields of one part name different parts: {said}", "order_field_disagreements": rows, **result}


def _alias_variants(used: list[tuple[str, dict[str, str]]]) -> list[dict[str, Any]]:
    """One finding per known alias group in which some part uses a name other than the group's first or holds two values.
    The parts whose values differ are listed first, and the groups that have such parts (issue 930)."""
    # unannotated symbols are no units of one part: each stands alone, under its own "R?"
    used = [(f"{ref} #{i}" if ref.endswith("?") else ref, props) for i, (ref, props) in enumerate(used)]
    parts: dict[str, list[dict[str, str]]] = {}
    for ref, props in used:
        parts.setdefault(ref, []).append(props)
    rows = disagreement_rows(parts)
    found = []
    for group in ALIAS_GROUPS:
        folded = {n.casefold(): n for n in group}
        held: dict[str, set[str]] = {}
        for ref, props in used:
            for name in props:
                if name.casefold() in folded:
                    held.setdefault(folded.get(name.casefold()) if name in group else name, set()).add(ref)
        kind = ORDER_NUMBER if group is LCSC_ALIASES else MAKER_NUMBER if group is MPN_ALIASES else None
        differ = [{"reference": r["reference"].partition(" #")[0], "fields": r["fields"]} for r in rows if r["group"] == kind]
        if not differ:  # as before issue 930: the group's own spellings only
            held = {name: refs for name, refs in held.items() if name in group}
            if all(name == group[0] for name in held):
                continue
        bad = {r["reference"] for r in rows if r["group"] == kind}
        order = [n.casefold() for n in group]
        names = {name: list(dict.fromkeys(r.partition(" #")[0] for r in sorted(held[name], key=lambda r: (r not in bad, r))))
                 for name in sorted(held, key=lambda n: order.index(n.casefold()))}
        agree = {} if kind is None else {"values_agree": not differ, "disagreeing": differ}
        found.append({**agree, "group": list(group), "names": names,
                      "fix": {"tool": "set_properties" if differ else "propose_rename_property", "new_name": group[0],
                              "old_names": [n for n in names if n != group[0]]}})
    found.sort(key=lambda g: g.get("values_agree", True))
    return found


def check_symbol_fields(sch_path: str, required_fields: Any = None, root_sch: str | None = None, include: Any = None,
                        detail: bool = False) -> dict[str, Any]:
    """Read-only: every placed symbol of the project with a gap in ``required_fields``, per sheet file.

    ``include`` (issue 166 item 3): ``dnp`` and ``off_board`` symbols are checked too and carry ``flags``. A dnp symbol is in the netlist, an off_board symbol is not in the netlist
    (kicad-cli leaves out parts marked off board), so an off_board symbol is checked on request only.

    Without ``detail`` the rows that are no finding (``folded``, and ``skipped`` except ``no_lib_id``) are given as counts (issue 608)."""
    try:
        required = _fields(required_fields)
        included = _include(include)
        root_file, project = _resolve_project(sch_path, root_sch)
        tree = project.tree
        sheets: list[dict[str, Any]] = []
        skipped: dict[str, list[dict[str, Any]]] = {reason: [] for reason in _SKIP_ORDER}
        placed = 0
        library_only: list[dict[str, Any]] = []
        used: list[tuple[str, dict[str, str]]] = []
        per_sheet: dict[str, Counter] = {}  # per sheet: how many symbol nodes, with a gap or not, carry each reference
        for rel, rows in _walk(tree):
            per_sheet[rel] = Counter(sym.refs[0] for sym in rows)
            version = _file_version(rows[0].parsed) if rows else None
            entry: dict[str, Any] = {"sheet": rel, "file_version": version, "checked": 0, "symbols_with_gaps": 0, "symbols": [], "folded": []}
            units: dict[tuple[str, str], set[str]] = {}
            for sym in rows:
                units.setdefault((sym.refs[0], sym.lib_id), set()).add(sym.unit)
            for sym in rows:
                placed += 1
                symbol, parsed, uuid = sym.node, sym.parsed, sym.uuid
                if not symbol.find_children("lib_id"):  # not a placed part KiCad can read fields of: counted, never silently dropped
                    skipped["no_lib_id"].append({"reference": sym.own, "uuid": uuid, "unit": "", "lib_id": "", "sheet": rel})
                    continue
                refs = sym.refs
                head = {"reference": refs[0], "uuid": uuid, "unit": sym.unit, "lib_id": sym.lib_id, "sheet": rel}
                reasons = _reasons(parsed, symbol, [*refs, sym.own])
                if (why := next((r for r in reasons if r not in included), None)) is not None:
                    skipped[why].append(head)
                    continue
                props = _props(symbol)
                used.append((refs[0], props))
                if "ki_fp_filters" in props:  # issue 342: exported into the netlist, a parity finding no board can satisfy
                    library_only.append({**head, "field": "ki_fp_filters",
                                         "fix": {"tool": "set_properties", "items": [{"reference": refs[0], "remove": ["ki_fp_filters"]}]}})
                entry["checked"] += 1
                gaps = []
                for name in required:
                    # KiCad reads a property named "footprint" as the Footprint field (measured; other names are not folded)
                    held = "footprint" if name == "Footprint" and name not in props and "footprint" in props else name
                    if (problem := _problem(props.get(held))) is None:
                        if held != name:
                            entry["folded"].append({"reference": refs[0], "uuid": uuid, "unit": sym.unit, "field": name, "property": held, "value": props[held]})
                        continue
                    gap: dict[str, Any] = {"field": name, "problem": problem, "value": props.get(held)}
                    if held != name:
                        gap["property"] = held
                    if problem == "placeholder" and name in _MEASURED_PLACEHOLDER and version is not None:
                        gap["meaning"] = PLACEHOLDER_MEANING["old" if version < 20250318 else "new"]
                    if problem == "missing" and (variants := sorted(p for p in props if p != name and p.lower() == name.lower())):
                        gap["case_variant"] = variants
                    gaps.append(gap)
                if gaps:
                    entry["symbols_with_gaps"] += 1
                    row = {**{k: v for k, v in head.items() if k != "sheet"}, "uses": sym.uses, "gaps": gaps}
                    if len(sym.refs) > 1:
                        row["use_references"] = sym.refs
                    if len(part := units[(refs[0], sym.lib_id)]) > 1:
                        row["part_units"] = sorted(part, key=lambda u: (len(u), u))
                    if included:
                        row["flags"] = reasons
                    entry["symbols"].append(row)
            entry["symbols"].sort(key=lambda s: (s["reference"], s["unit"], s["uuid"]))
            sheets.append(entry)
        checked = sum(e["checked"] for e in sheets)
        with_gaps = sum(e["symbols_with_gaps"] for e in sheets)
        for rows in skipped.values():
            rows.sort(key=lambda s: (s["sheet"], s["reference"], s["unit"], s["uuid"]))
        result = {
            "status": "ok", "ok": True, "written": False, "root": tree.rel(root_file), "required_fields": required,
            "placed_symbols": placed, "checked": checked, "symbols_with_gaps": with_gaps, "no_gaps": with_gaps == 0,
            "folded_count": sum(len(e["folded"]) for e in sheets), "multi_unit_note": _MULTI_UNIT_NOTE, "included": sorted(included),
            "gap_count": sum(len(s["gaps"]) for e in sheets for s in e["symbols"]),
            "sheets": sheets,
            "alias_variants": _alias_variants(used),
            "library_only_fields": library_only, "library_only_fields_count": len(library_only),
            "skipped": skipped, "skipped_counts": {reason: len(rows) for reason, rows in skipped.items()},
            "skipped_note": "power symbols, off-board symbols and DNP symbols are not checked; each is counted in skipped_counts by its first matching reason (power, off_board, dnp), detail=true lists them under skipped, and a symbol node with no lib_id is always listed under skipped, no_lib_id",
            **{k: v for k, v in tree.report().items() if k != "sheets"},
        }
        result.update(project.keys())
        if project.not_read:
            result.update(status="incomplete", ok=False, no_gaps=False, reason=project.unread_reason)
        return result if detail else _sum_up(result, per_sheet)
    except SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)


def _grouped(symbols: list[dict[str, Any]], seen: Counter) -> list[dict[str, Any]]:
    """The gaps of one sheet's symbol rows as one row per finding that differs only in the symbol (field, problem, value and
    whatever else the gap and the symbol's ``flags`` say), with every reference. A symbol whose reference another symbol of
    the sheet has too (``seen`` counts them all, also those without a gap), or that has ``use_references``, is named with what
    tells it apart."""
    rows: dict[str, dict[str, Any]] = {}
    for symbol in symbols:
        name: Any = symbol["reference"]
        if seen[name] > 1 or "use_references" in symbol:
            name = {k: symbol[k] for k in ("reference", "uuid", "unit", "use_references") if k in symbol}
        for gap in symbol["gaps"]:
            shared = {**gap, **({"flags": symbol["flags"]} if "flags" in symbol else {})}
            row = rows.setdefault(json.dumps(shared, sort_keys=True), {**shared, "count": 0, "references": []})
            row["count"] += 1
            row["references"].append(name)
    return list(rows.values())


def _sum_up(result: dict[str, Any], per_sheet: dict[str, Counter]) -> dict[str, Any]:
    """``result`` with the findings grouped per sheet (``findings`` in the place of ``symbols``, none dropped) and the rows
    that are no finding replaced by counts; a ``no_lib_id`` node stays listed."""
    by_field: dict[str, int] = {}
    for entry in result["sheets"]:
        entry["findings"] = _grouped(entry.pop("symbols"), per_sheet[entry["sheet"]])
        for row in entry.pop("folded"):
            by_field[row["field"]] = by_field.get(row["field"], 0) + 1
    result["folded_by_field"] = by_field
    skipped = result["skipped"]
    cut = {"folded": sum(by_field.values()), "skipped": sum(len(rows) for why, rows in skipped.items() if why != "no_lib_id")}
    result["skipped"] = {"no_lib_id": skipped["no_lib_id"]}
    notes = []
    if result["gap_count"]:
        notes.append(f"{result['gap_count']} findings are grouped (findings, with count and references); detail=true gives a row per symbol with "
                     "uuid, unit and lib_id")
    if any(cut.values()):
        result["rows_summed_up"] = cut
        notes.append(f"{cut['folded']} folded rows and {cut['skipped']} skipped rows are given as counts only (folded_by_field, skipped_counts)")
    if notes:
        result["detail_note"] = "; ".join(notes) + "; every finding is listed; pass detail=true for every row"
    return result


DEFAULT_READ = ("Value", "Footprint", "Datasheet", "Description", "LCSC")


def _names(value: Any, what: str) -> list[str] | None:
    """A non-empty list of distinct strings (property names are validated like set_properties does), or None when omitted."""
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise SheetAuthoringError("invalid_spec", f"{what} must be a non-empty list of strings, or omitted")
    if what == "properties":
        names = [sheet_editing._property_name(n, what) for n in value]
    else:
        names = []
        for n in value:
            if not isinstance(n, str) or not n or n != n.strip():
                raise SheetAuthoringError("invalid_spec", f"{what} holds {n!r}: each entry must be a non-empty string without white space at the ends")
            names.append(n)
    if len(set(names)) != len(names):
        raise SheetAuthoringError("invalid_spec", f"{what} names an entry twice")
    return names


def get_properties(sch_path: str, references: Any = None, uuids: Any = None, properties: Any = None, root_sch: str | None = None,
                   detail: bool = False) -> dict[str, Any]:
    """Read-only: the requested properties of the selected (default: all) placed symbols of the project, per sheet file (issue 122)."""
    try:
        refs_wanted = _names(references, "references")
        uuids_wanted = _names(uuids, "uuids")
        asked = _names(properties, "properties") or list(DEFAULT_READ)
        root_file, project = _resolve_project(sch_path, root_sch)
        tree = project.tree
        selecting = refs_wanted is not None or uuids_wanted is not None
        want_refs, want_uuids = set(refs_wanted or ()), {u.lower() for u in uuids_wanted or ()}
        found_refs: set[str] = set()
        found_uuids: set[str] = set()
        sheets: list[dict[str, Any]] = []
        placed = returned = 0
        absent_total = 0
        used: list[tuple[str, dict[str, str]]] = []
        for rel, rows in _walk(tree):
            entry: dict[str, Any] = {"sheet": rel, "symbols": []}
            for sym in rows:
                placed += 1
                symbol = sym.node
                names = {*sym.refs, sym.own}
                if selecting:
                    hit_refs = want_refs & names
                    hit_uuid = sym.uuid.lower() in want_uuids
                    if not hit_refs and not hit_uuid:
                        continue
                    found_refs |= hit_refs
                    if hit_uuid:
                        found_uuids.add(sym.uuid.lower())
                props = _props(symbol)
                used.append((sym.refs[0], props))
                values = {name: props[name] for name in asked if name in props}
                absent = []
                for name in asked:
                    if name in props:
                        continue
                    row: dict[str, Any] = {"name": name}
                    if variants := sorted(p for p in props if p.lower() == name.lower()):
                        row["case_variant"] = variants
                    absent.append(row)
                flags = [flag for flag, on in (
                    ("power", connectivity_check.is_power(sym.parsed, symbol) or any(r.startswith("#") for r in names)),
                    ("off_board", any(sheet_tree._atom(n, 0) == "no" for n in symbol.find_children("on_board"))),
                    ("dnp", connectivity_check._dnp(symbol)), ("no_lib_id", not sym.lib_id)) if on]
                out: dict[str, Any] = {"reference": sym.refs[0], "uuid": sym.uuid, "unit": sym.unit, "lib_id": sym.lib_id,
                                       "properties": values, "absent": absent, "flags": flags, "uses": sym.uses}
                if sym.refs[0] != sym.own:
                    out["reference_text"] = sym.own
                if len(sym.refs) > 1:
                    out["use_references"] = sym.refs
                entry["symbols"].append(out)
                returned += 1
                absent_total += len(absent)
            entry["symbols"].sort(key=lambda s: (s["reference"], s["unit"], s["uuid"]))
            sheets.append(entry)
        not_found = {"references": sorted(want_refs - found_refs), "uuids": sorted(u for u in (uuids_wanted or ()) if u.lower() not in found_uuids)}
        cut: dict[str, Any] = {}
        if not detail and returned > output_detail.LIMIT:
            room = output_detail.LIMIT
            for entry in sheets:
                entry["symbols_count"] = len(entry["symbols"])
                entry["symbols"] = entry["symbols"][:room]
                room -= len(entry["symbols"])
            cut = {"symbols_truncated": True, "symbols_listed": output_detail.LIMIT,
                   "detail_note": f"{output_detail.LIMIT} of {returned} symbols are listed (symbols_count per sheet); pass detail=true for every symbol, "
                                  "or select with references or uuids"}
        out = {
            **cut,
            "status": "ok", "ok": True, "written": False, "root": tree.rel(root_file), "properties_asked": asked,
            "placed_symbols": placed, "returned": returned, "absent_count": absent_total,
            "selected_by": "references and uuids" if refs_wanted is not None and uuids_wanted is not None else
                           "references" if refs_wanted is not None else "uuids" if uuids_wanted is not None else "all",
            "alias_variants": _alias_variants(used),
            "not_found": not_found, "all_found": not (not_found["references"] or not_found["uuids"]),
            "sheets": sheets,
            "note": "properties holds the requested names that exist (an empty value is present, as \"\"); absent lists the requested names the "
                    "symbol has no property of, with case_variant when one exists under a name that differs only in case; flags marks power, "
                    "off_board, dnp and no_lib_id symbols, which are returned too",
            **{k: v for k, v in tree.report().items() if k != "sheets"},
            **project.keys(),
        }
        if project.not_read:
            out.update(status="incomplete", ok=False, all_found=False, reason=project.unread_reason)
        return out
    except SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)
