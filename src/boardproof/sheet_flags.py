"""set_symbol_flags: the real flags in_bom, dnp and on_board of placed symbols, batch (GitHub issue 273).

``set_properties`` only sets fields: a field named ``dnp`` or ``in_bom`` becomes a netlist field and leaves the symbol's
own flag alone. These flags are the ``(in_bom yes|no)``, ``(dnp yes|no)`` and ``(on_board yes|no)`` nodes of a placed
symbol, and a hand edit is forbidden, so this module is the only way to set them. It runs on the shared pipeline of
``sheet_editing.run`` (dry run, staged check, netlist comparison, write layer save with reload check, lock and drift
guard) and reuses the part and project helpers of ``set_properties``.

Measured with kicad-cli 10.0.7 (tests/test_set_symbol_flags.py): the netlist lists ``(property (name "exclude_from_bom"))``
for ``in_bom no`` and ``(property (name "dnp"))`` for ``dnp yes`` on the component; ``on_board no`` drops the component and
its pins from the netlist altogether. ``exclude_from_sim`` shows in no netlist field, so it cannot be read back and is not
offered (refused as ``invalid_spec``).
"""

from __future__ import annotations

from typing import Any

from kicad_tools.sexp import SExp

from boardproof import sheet_editing as se
from boardproof import write_layer
from boardproof.sheet_authoring import SheetAuthoringError

FLAGS = ("in_bom", "dnp", "on_board")
_DEFAULT = {"in_bom": True, "dnp": False, "on_board": True}  # what KiCad reads when the node is absent
_ITEM_KEYS = {"reference", "uuid", *FLAGS}


def _check_items(items: Any) -> list[dict]:
    """Validate every item before anything is selected; returns ``[{selector, flags}]``."""
    if not isinstance(items, list) or not items:
        raise SheetAuthoringError("invalid_spec", "items must be a non-empty list of {reference | uuid, in_bom?, dnp?, on_board?}")
    checked = []
    for i, item in enumerate(items):
        where = f"items[{i}]"
        if not isinstance(item, dict):
            raise SheetAuthoringError("invalid_spec", f"{where} must be an object, got {item!r}")
        if "exclude_from_sim" in item:
            raise SheetAuthoringError(
                "invalid_spec", f"{where}: exclude_from_sim is not offered: no kicad-cli netlist field shows it, so the write could not be read back")
        if set(item) - _ITEM_KEYS:
            raise SheetAuthoringError("invalid_spec", f"{where} must be an object with keys from {sorted(_ITEM_KEYS)}, got {item!r}")
        if ("reference" in item) == ("uuid" in item):
            raise SheetAuthoringError("invalid_spec", f"{where} needs exactly one of 'reference' and 'uuid'")
        key = "reference" if "reference" in item else "uuid"
        if not isinstance(item[key], str) or not item[key]:
            raise SheetAuthoringError("invalid_spec", f"{where}.{key} must be a non-empty string")
        flags = {name: item[name] for name in FLAGS if name in item}
        if not flags:
            raise SheetAuthoringError("invalid_spec", f"{where} needs at least one of in_bom, dnp and on_board")
        for name, value in flags.items():
            if not isinstance(value, bool):
                raise SheetAuthoringError("invalid_spec", f"{where}.{name} must be true or false, got {value!r}")
        checked.append({"selector": {"references" if key == "reference" else "uuids": [item[key]]}, "flags": flags})
    return checked


def _flag_node(node: SExp, name: str) -> SExp | None:
    found = node.find_children(name)
    if len(found) > 1:
        raise SheetAuthoringError("flag_unreadable", f"{se._ref(node)} (uuid {se._uuid(node)}) has {len(found)} ({name} ..) nodes; nothing was written")
    return found[0] if found else None


def read_flag(node: SExp, name: str) -> bool:
    flag = _flag_node(node, name)
    if flag is None:
        return _DEFAULT[name]
    text = flag.get_string(0)
    if text not in ("yes", "no") or len(flag.children) != 1:
        raise SheetAuthoringError(
            "flag_unreadable", f"{se._ref(node)} (uuid {se._uuid(node)}): ({name} ..) holds {write_layer.serialise(flag, compact=True)}, "
            "not yes or no; nothing was written")
    return text == "yes"


def _netlist_follows(expected: list[dict], records: dict[str, list[dict]]):
    """The staged-netlist check: kicad-cli's netlist of the edited project must show each asked flag per sheet use.

    ``in_bom`` as ``exclude_from_bom`` among the component's properties, ``dnp`` as ``dnp``, ``on_board no`` as no
    component at all (an off-board symbol is not in the netlist); the instance reference of each sheet use is the key."""
    def check(components: list[dict]) -> None:
        by_ref: dict[str, list[dict]] = {}
        for comp in components:
            by_ref.setdefault(comp["ref"], []).append(comp)
        problems: list[str] = []
        for item in expected:
            if not records.get(item["uuid"]):  # no instance path of the symbol resolves: no netlist component can be read back
                problems.append(f"{item['uuid']}: no instance of this symbol on the sheet tree (its instance path matches no sheet use), nothing to read back")
                continue
            guessed = [r for r in records[item["uuid"]] if r.get("stale_only") == "yes" or r.get("unproven_paths")]
            if guessed:  # a stale path makes the record's reference the Reference text, a guess; an unproven path leaves the instance data unclear
                problems.append(f"{item['uuid']}: it has an instance path that matches no sheet use (stale or unproven), so the read-back "
                                "of its netlist component is not proven")
                continue
            for record in records[item["uuid"]]:
                ref = record["ref"]
                comps = by_ref.get(ref, [])
                if not item["on_board"]:
                    if comps:
                        problems.append(f"{ref}: on_board no, but the netlist still has the component")
                    continue
                if len(comps) != 1:
                    problems.append(f"{ref}: {len(comps)} components in the netlist, expected one")
                    continue
                props = set(comps[0].get("properties", []))
                if "in_bom" in item["asked"] and ("exclude_from_bom" in props) == item["in_bom"]:
                    problems.append(f"{ref}: in_bom {'yes' if item['in_bom'] else 'no'} asked, the netlist "
                                    f"{'has' if 'exclude_from_bom' in props else 'lacks'} exclude_from_bom")
                if "dnp" in item["asked"] and ("dnp" in props) != item["dnp"]:
                    problems.append(f"{ref}: dnp {'yes' if item['dnp'] else 'no'} asked, the netlist "
                                    f"{'has' if 'dnp' in props else 'lacks'} dnp")
        if problems:
            raise SheetAuthoringError(
                "write_not_verified",
                "check netlist_follows_flags: kicad-cli's netlist of the edited project does not show what was asked ("
                + "; ".join(problems[:10]) + "); KiCad may read the part from a copy elsewhere (another sheet or another unit); nothing was written",
                check="netlist_follows_flags", problems=problems[: se.MAX_LISTED])

    return check


def set_symbol_flags(path: str, items: list[dict], root_sch: str | None, *, allow_connectivity_change: bool, dry_run: bool,
                     standalone: bool = False) -> dict[str, Any]:
    """Set in_bom, dnp and on_board of placed symbols (GitHub issue 273)."""

    def mutate(sheet: se.Sheet, root: SExp) -> se.Outcome:
        checked = _check_items(items)
        if not isinstance(standalone, bool):
            raise SheetAuthoringError("invalid_spec", "standalone must be true or false")
        part_index, standalone_note = se._part_index(path, root_sch, standalone)
        records = se._instance_records(sheet, path)
        outcome = se.Outcome()
        notes: list[str] = [standalone_note] if standalone_note else []
        taken: set[int] = set()
        parts = []
        # select and check everything first: a missing, ambiguous or unsupported symbol refuses the whole call before any edit
        for i, item in enumerate(checked):
            by_uuid = "uuids" in item["selector"]
            part = se._part_of(sheet, se.select(sheet, "symbol", [item["selector"]]), by_uuid, f"items[{i}]")
            se._check_part_on_one_sheet(part_index, part, records, f"items[{i}]")
            if any(id(n) in taken for n in part):
                raise SheetAuthoringError("invalid_spec", f"items[{i}] selects {se._ref(part[0])} again; put all its flags in one item")
            taken.update(id(n) for n in part)
            for node in part:
                if se._ref(node).startswith("#"):
                    raise SheetAuthoringError(
                        "power_symbol_flags",
                        f"items[{i}]: {se._ref(node)} is a power symbol, which is not in the netlist, so its flags cannot be read back; nothing was written")
                final_on_board = item["flags"].get("on_board", read_flag(node, "on_board"))
                for name in ("in_bom", "dnp"):
                    if name in item["flags"] and not final_on_board and read_flag(node, name) != item["flags"][name]:
                        raise SheetAuthoringError(
                            "flag_not_verifiable",
                            f"items[{i}]: {se._ref(node)} ends off-board, and the netlist then holds no component to show {name}; "
                            f"set {name} in a call while the symbol is on the board; nothing was written")
                for name, value in item["flags"].items():
                    if _flag_node(node, name) is None and _DEFAULT[name] != value:
                        raise SheetAuthoringError(
                            "flag_node_missing",
                            f"items[{i}]: {se._ref(node)} has no ({name} ..) node (an older sheet format) and this call would have to add one; nothing was written")
            parts.append(part)
        listed, expected, any_change = [], [], False
        for item, part in zip(checked, parts, strict=True):
            for node in part:
                rows = {}
                for name, value in item["flags"].items():
                    previous = read_flag(node, name)
                    if previous != value:
                        write_layer.set_symbol(_flag_node(node, name), 0, "yes" if value else "no")
                        any_change = True
                    rows[name] = {"previous": previous, "value": value, "action": "changed" if previous != value else "unchanged"}
                outcome.changed.add(se._uuid(node))
                expected.append({"uuid": se._uuid(node), "asked": set(item["flags"]), "in_bom": read_flag(node, "in_bom"),
                                 "dnp": read_flag(node, "dnp"), "on_board": read_flag(node, "on_board")})
                listed.append({"reference": se._ref(node), "uuid": se._uuid(node), "unit": se._unit(node), "flags": rows})
        outcome.report = {"updated": listed, "count": len(listed)}
        outcome.post_netlist = _netlist_follows(expected, records)
        if len(listed) > len(parts):
            notes.append("A reference shared by the units of one part is edited in every unit, because KiCad reads the flags "
                         "from one unit's copy; the units are listed with their unit numbers.")
        if not any_change:
            outcome.no_change = True
            outcome.check_nets = False
            notes.append("every flag already had the asked value; nothing was written")
        if any(n.startswith("part_checked_standalone") for n in notes):
            outcome.report["part_checked_standalone"] = True
        if notes:
            outcome.report["note"] = " ".join(dict.fromkeys(notes))
        return outcome

    result = se.run(path, root_sch, mutate, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)
    if result.get("ok") and dry_run:
        result["would_update"] = result.pop("updated")
    return result
