"""set_symbol_flags: the real flags in_bom, dnp, on_board and in_pos_files of placed symbols, batch (GitHub issues 273 and 672).

``set_properties`` only sets fields: a field named ``dnp`` or ``in_bom`` becomes a netlist field and leaves the symbol's
own flag alone. These flags are the ``(in_bom yes|no)``, ``(dnp yes|no)`` and ``(on_board yes|no)`` nodes of a placed
symbol, and a hand edit is forbidden, so this module is the only way to set them. It runs on the shared pipeline of
``sheet_editing.run`` (dry run, staged check, netlist comparison, write layer save with reload check, lock and drift
guard) and reuses the part and project helpers of ``set_properties``.

Measured with kicad-cli 10.0.7 (tests/test_set_symbol_flags.py): the netlist lists ``(property (name "exclude_from_bom"))``
for ``in_bom no`` and ``(property (name "dnp"))`` for ``dnp yes`` on the component; ``on_board no`` drops the component and
its pins from the netlist altogether. ``exclude_from_sim`` shows in no netlist field, so it cannot be read back and is not
offered (refused as ``invalid_spec``).

``(in_pos_files yes|no)`` (issue 672, kicad-cli 10.0.9, tests/test_symbol_position_flag.py): KiCad 10 writes it after
``on_board`` on every placed symbol, from file version 20260101 on (the KiCad commit that added the token raised the version
to it). KiCad 10 reads it in an older file too, but KiCad 9's parser does not know it, so it is never written there. ``no`` is
the netlist property ``exclude_from_pos_files``; an absent token gives the netlist of ``yes``, but the schematic import reads
it as no statement, so here it is no value (``None``) and asking for ``yes`` writes it.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from typing import Any

from kicad_tools.sexp import SExp

from boardproof import sheet_editing as se
from boardproof import sheet_authoring, sheet_tree, spec_check, write_layer
from boardproof.sheet_authoring import SheetAuthoringError

FLAGS = ("in_bom", "dnp", "on_board")
POS_FILES = "in_pos_files"
POS_FILES_SINCE = 20260101  # the first schematic file version whose KiCad knows (in_pos_files ..)
_ASKABLE = (*FLAGS, POS_FILES)
_DEFAULT = {"in_bom": True, "dnp": False, "on_board": True}  # what KiCad reads when the node is absent
_ITEM_KEYS = {"reference", "uuid", *_ASKABLE}
# the children KiCad writes before (in_pos_files ..) in a placed symbol
_BEFORE_POS_FILES = {"lib_name", "lib_id", "at", "mirror", "unit", "body_style", "convert", "exclude_from_sim", "in_bom", "on_board"}


def _check_items(items: Any) -> list[dict]:
    """Validate every item before anything is selected; returns ``[{selector, flags}]``."""
    if not isinstance(items, list) or not items:
        raise SheetAuthoringError("invalid_spec", "items must be a non-empty list of {reference | uuid, in_bom?, dnp?, on_board?, in_pos_files?}")
    checked = []
    for i, item in enumerate(items):
        where = f"items[{i}]"
        if not isinstance(item, dict):
            raise SheetAuthoringError("invalid_spec", f"{where} must be an object, got {item!r}")
        if "exclude_from_sim" in item:
            raise SheetAuthoringError(
                "invalid_spec", f"{where}: exclude_from_sim is not offered: no kicad-cli netlist field shows it, so the write could not be read back")
        if set(item) - _ITEM_KEYS:
            raise SheetAuthoringError("invalid_spec", f"{where} must be an object with keys from {sorted(_ITEM_KEYS)}, got {item!r}{spec_check.hint(item, _ITEM_KEYS)}")
        if ("reference" in item) == ("uuid" in item):
            raise SheetAuthoringError("invalid_spec", f"{where} needs exactly one of 'reference' and 'uuid'")
        key = "reference" if "reference" in item else "uuid"
        if not isinstance(item[key], str) or not item[key]:
            raise SheetAuthoringError("invalid_spec", f"{where}.{key} must be a non-empty string")
        flags = {name: item[name] for name in _ASKABLE if name in item}
        if not flags:
            raise SheetAuthoringError("invalid_spec", f"{where} needs at least one of in_bom, dnp, on_board and in_pos_files")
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
    stated = stated_flag(node, name)
    return _DEFAULT[name] if stated is None else stated


def stated_flag(node: SExp, name: str) -> bool | None:
    """The flag as the node states it, ``None`` when the node has no such token."""
    flag = _flag_node(node, name)
    if flag is None:
        return None
    text = flag.get_string(0)
    if text not in ("yes", "no") or len(flag.children) != 1:
        raise SheetAuthoringError(
            "flag_unreadable", f"{se._ref(node)} (uuid {se._uuid(node)}): ({name} ..) holds {write_layer.serialise(flag, compact=True)}, "
            "not yes or no; nothing was written")
    return text == "yes"


def knows_pos_files(root: SExp) -> bool:
    """Whether the sheet's file version knows ``(in_pos_files ..)``; a version that does not read is not proven to."""
    version = se._root_version(root)
    return version is not None and version >= POS_FILES_SINCE


def state_pos_files(node: SExp, value: bool) -> None:
    """Set the placed symbol's ``(in_pos_files ..)``; an absent one is added where KiCad writes it. The caller has checked
    ``knows_pos_files``."""
    flag = _flag_node(node, POS_FILES)
    if flag is not None:
        write_layer.set_symbol(flag, 0, "yes" if value else "no")
        return
    before = [i for i, c in enumerate(node.children) if not c.is_atom and c.name in _BEFORE_POS_FILES]
    node.children.insert(before[-1] + 1, SExp.list(POS_FILES, write_layer.symbol("yes" if value else "no")))


def tree_statements(path: Path) -> dict[str, set[bool | None]] | None:
    """What the placed units of each reference state in ``in_pos_files`` over the whole sheet tree of the one readable project
    that holds ``path`` (``None`` in the set: a unit without the token). ``None`` when no such project is proven."""
    found = sheet_authoring.discover_projects(path)
    if len(found["contains"]) != 1 or found["unreadable"]:
        return None
    tree = found["contains"][0][1]
    values = {(tree.rel(sheet), se._uuid(n)): stated_flag(n, POS_FILES)
              for sheet in tree.files for n in se._kids(sheet_tree.parsed_sheet(tree, sheet), "symbol")}
    out: dict[str, set[bool | None]] = {}
    for record in sheet_tree.placed_instances(tree):
        out.setdefault(record["ref"], set()).add(values.get((record["sheet"], record["uuid"])))
    return out


def _one_unit(library: SExp | None) -> bool:
    """Whether the library symbol is proven to have a single unit (its blocks are named ``<name>_<unit>_<style>``)."""
    if library is None:
        return False
    units = [(n.get_string(0) or "").rsplit("_", 2)[1:2] for n in se._kids(library, "symbol")]
    return bool(units) and all(u in (["0"], ["1"]) for u in units)


def state_new_symbols(root: SExp, old_uuids: set[str], path: Path) -> tuple[int, list[str]]:
    """Give each placed symbol whose uuid is not in ``old_uuids`` its ``(in_pos_files ..)``, as KiCad 10 does for a new
    symbol: the value of its library symbol, ``yes`` when that has none. KiCad reads one unit's copy, so a unit of a
    multi-unit part whose reference is already placed in the project takes the one value its placed units state; where they
    differ, state nothing or cannot be read (no one readable project holds ``path``), it states nothing, which the import reads
    as no statement. Nothing in a sheet older than the token. Returns how many were stated and the references left out."""
    if not knows_pos_files(root):
        return 0, []
    done, left_out = 0, []
    in_tree: list[dict[str, set[bool | None]] | None] = []  # read once, and only for a multi-unit part
    for node in se._kids(root, "symbol"):
        if se._uuid(node) in old_uuids:
            continue
        ref, library = se._ref(node), se._lib_symbol(root, node)
        value = None if library is None else stated_flag(library, POS_FILES)
        value = True if value is None else value
        if not ref.endswith("?") and not _one_unit(library):
            if not in_tree:
                in_tree.append(tree_statements(path))
            placed = {None} if in_tree[0] is None else in_tree[0].get(ref, {value})
            if len(placed) != 1 or None in placed:
                left_out.append(ref)
                continue
            value = next(iter(placed))
        state_pos_files(node, bool(value))
        done += 1
    return done, sorted(set(left_out))


def _previous(node: SExp, name: str) -> bool | None:
    """The flag before the edit: KiCad's default for an absent node, but ``None`` for an absent in_pos_files (no statement)."""
    return stated_flag(node, name) if name == POS_FILES else read_flag(node, name)


def _netlist_follows(expected: list[dict], records: dict[str, list[dict]]):
    """The staged-netlist check: kicad-cli's netlist of the edited project must show each asked flag per sheet use.

    ``in_bom`` as ``exclude_from_bom`` among the component's properties, ``dnp`` as ``dnp``, ``in_pos_files`` as
    ``exclude_from_pos_files``, ``on_board no`` as no
    component at all (an off-board symbol is not in the netlist); the instance reference of each sheet use is the key."""
    def check(components: list[dict]) -> None:
        by_ref: dict[str, list[dict]] = {}
        for comp in components:
            by_ref.setdefault(comp["ref"], []).append(comp)
        problems: list[str] = []
        for item in expected:
            unproven = se.unreadable_instance_problem(item["uuid"], records)
            if unproven:
                problems.append(unproven)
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
                if POS_FILES in item["asked"] and ("exclude_from_pos_files" in props) == item[POS_FILES]:
                    problems.append(f"{ref}: in_pos_files {'yes' if item[POS_FILES] else 'no'} asked, the netlist "
                                    f"{'has' if 'exclude_from_pos_files' in props else 'lacks'} exclude_from_pos_files")
        if problems:
            raise SheetAuthoringError(
                "write_not_verified",
                "check netlist_follows_flags: kicad-cli's netlist of the edited project does not show what was asked ("
                + "; ".join(problems[:10]) + "); KiCad may read the part from a copy elsewhere (another sheet or another unit); nothing was written",
                check="netlist_follows_flags", problems=problems[: se.MAX_LISTED])

    return check


def set_symbol_flags(path: str, items: list[dict], root_sch: str | None, *, allow_connectivity_change: bool, dry_run: bool,
                     standalone: bool = False, detail: bool = True) -> dict[str, Any]:
    """Set in_bom, dnp, on_board and in_pos_files of placed symbols (GitHub issues 273 and 672)."""

    def mutate(sheet: se.Sheet, root: SExp) -> se.Outcome:
        if not isinstance(detail, bool):
            raise SheetAuthoringError("invalid_spec", "detail must be true or false")
        checked = _check_items(items)
        asks_pos_files = [f"items[{i}]" for i, item in enumerate(checked) if POS_FILES in item["flags"]]
        if asks_pos_files and not knows_pos_files(root):
            version = se._root_version(root)
            raise SheetAuthoringError(
                "file_version_lacks_flag",
                f"{', '.join(asks_pos_files[:10])}: {Path(path).name} has file version {version}, and (in_pos_files ..) exists from {POS_FILES_SINCE} "
                "(KiCad 10) on; KiCad 9 does not load a sheet that holds it. Upgrade the sheet first: kicad-cli sch upgrade <sheet> with KiCad 10 "
                "(KiCad 9 cannot open it afterwards), or save it in KiCad 10; both write in_pos_files yes for every symbol without it. Then "
                "repeat the call; nothing was written",
                version_found=version, version_needed=POS_FILES_SINCE)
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
                for name in ("in_bom", "dnp", POS_FILES):
                    if name in item["flags"] and not final_on_board and _previous(node, name) != item["flags"][name]:
                        raise SheetAuthoringError(
                            "flag_not_verifiable",
                            f"items[{i}]: {se._ref(node)} ends off-board, and the netlist then holds no component to show {name}; "
                            f"set {name} in a call while the symbol is on the board; nothing was written")
                for name, value in item["flags"].items():
                    if name != POS_FILES and _flag_node(node, name) is None and _DEFAULT[name] != value:
                        raise SheetAuthoringError(
                            "flag_node_missing",
                            f"items[{i}]: {se._ref(node)} has no ({name} ..) node (an older sheet format) and this call would have to add one; nothing was written")
            parts.append(part)
        listed, expected, any_change = [], [], False
        for item, part in zip(checked, parts, strict=True):
            for node in part:
                rows = {}
                for name, value in item["flags"].items():
                    previous = _previous(node, name)
                    if previous != value:
                        if name == POS_FILES:
                            state_pos_files(node, value)
                        else:
                            write_layer.set_symbol(_flag_node(node, name), 0, "yes" if value else "no")
                        any_change = True
                    rows[name] = {"previous": previous, "value": value, "action": "changed" if previous != value else "unchanged"}
                outcome.changed.add(se._uuid(node))
                expected.append({"uuid": se._uuid(node), "asked": set(item["flags"]), "in_bom": read_flag(node, "in_bom"),
                                 "dnp": read_flag(node, "dnp"), "on_board": read_flag(node, "on_board"),
                                 POS_FILES: stated_flag(node, POS_FILES)})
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
    if result.get("ok") and not detail:
        se._short_echo(result, ("would_update" if dry_run else "updated", "by_action", lambda rows: Counter(
            v["action"] for row in rows for v in row["flags"].values())))
    return result
