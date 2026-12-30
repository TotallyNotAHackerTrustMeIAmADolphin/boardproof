"""The value of the power symbols ``add_labels`` places and the net it gives (GitHub issue 701).

KiCad (source at tag 10.0.7): a power symbol names its net by its Value: ``SCH_PIN::GetDefaultNetName`` (``eeschema/sch_pin.cpp``)
returns the symbol's value for a power input pin of a power symbol. A stronger driver of the same net (a global label,
``CONNECTION_SUBGRAPH::PRIORITY`` in ``eeschema/connection_graph.h``) can still name it, so the net is read from kicad-cli's netlist and
never predicted.

The place of the texts is ``sheet_editing.place_library_texts``, which ``add_symbols`` uses too.
"""

from __future__ import annotations

import copy
import os
import tempfile
import uuid
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import sheet_authoring, sheet_editing as se, sheet_tree, whole_sheets, write_layer
from boardproof.sheet_authoring import SheetAuthoringError

MAX_VALUES = 10  # other values of one library symbol that are listed


def value_fault(value: str) -> str | None:
    """Why ``value`` cannot be the value of a power symbol, or None."""
    if not value:
        return "must not be empty"
    if value != value.strip() or sheet_authoring.has_label_break(value):
        return "must be one line without control characters, format characters or outer spaces (KiCad trims a value)"
    if "${" in value:
        return "holds a text variable, which KiCad replaces, so the net would not have the name given"
    if value == "~":
        return "is '~', which older sheets read as empty"
    return None


class PowerValues:
    """The power symbols of one ``add_labels`` call. ``wanted`` holds ``(index of the spec, lib_id, value or None)`` in spec order,
    None for the value the symbol has without one. ``name_sheets(root, further top-level sheets)`` words sheets as the answer's
    ``compared`` does."""

    def __init__(self, path: Path, old_uuids: set[str], wanted: list[tuple[int, str, str | None]],
                 name_sheets: Callable[[Path, tuple[str, ...]], str]) -> None:
        self.path, self.old, self.wanted, self.name_sheets = path, set(old_uuids), wanted, name_sheets
        self.report: list[dict[str, Any]] = []

    def _nodes(self, root: SExp) -> list[SExp]:
        """The new symbols, one per spec, in spec order (add_labels places no other symbol)."""
        nodes = [n for n in se._kids(root, "symbol") if n.find_children("lib_id") and se._uuid(n) not in self.old]
        found = [n.find_children("lib_id")[0].get_string(0) for n in nodes]
        if found != [lib_id for _i, lib_id, _v in self.wanted]:
            raise SheetAuthoringError("write_not_verified", f"check power_values: the text holds the new symbols {found}, not one per power spec; nothing was written",
                                      check="power_values")
        return nodes

    def apply(self, root: SExp) -> None:
        """Set the asked values and put the texts where the library symbol has them."""
        for (_i, _lib_id, value), node in zip(self.wanted, self._nodes(root), strict=True):
            if value is not None:
                write_layer.set_string(se._property(node, "Value"), 1, value)
            se.place_library_texts(root, node)

    def check(self, content: str) -> None:
        """Self-check of the text about to be written: every new symbol has the asked value, and its texts are where its library symbol has them."""
        root = write_layer.parse_string(content)
        wrong = []
        for (i, _lib_id, value), node in zip(self.wanted, self._nodes(root), strict=True):
            prop = se._property(node, "Value")
            if value is not None and prop.get_string(1) != value:
                wrong.append(f"specs[{i}]: the value is {prop.get_string(1)!r}, not {value!r}")
            wrong += [f"specs[{i}]: {fault}" for fault in se.library_text_faults(root, node)]
        if wrong:
            raise SheetAuthoringError("write_not_verified", f"check power_values: {'; '.join(wrong[:5])}; nothing was written", check="power_values", problems=wrong[:se.MAX_LISTED])

    # ----------------------------------------------------------------------- what the result says

    def tell(self, content: str, compared: str | None) -> None:
        """Fill ``report``: one entry per library symbol, value and net, from kicad-cli's netlist of a scratch copy that has a test
        pin on each new power pin (a power symbol alone is in no netlist) and from the symbols of the sheets that netlist is read from.
        ``compared``: the sheets the answer names; a row says its own only where they are others (issue 832)."""
        root = write_layer.parse_string(content)
        nodes = self._nodes(root)
        tree, _why = se._tree_for(self.path, None)  # add_labels refuses a power spec in a tree that does not read whole
        named = [self._power_pin(root, node) for node in nodes]
        nets = self._nets(root, nodes, named, tree)
        read = self._read_alone(root, nodes, named, nets)
        files, further, unread = self._sheet_files(tree)
        values = self._values(root, tree, files)
        sheets_read = self.name_sheets(tree.root, further) + unread
        if tree.root.name == self.path.name and tree.root.resolve() != self.path.resolve():  # two files of one name
            sheets_read = sheets_read.replace(tree.root.name, Path(os.path.relpath(tree.root.resolve(), self.path.resolve().parent)).as_posix(), 1)
        groups: dict[str, dict[str, Any]] = {}
        for (i, lib_id, asked), node, pin in zip(self.wanted, nodes, named, strict=True):
            value = se._property(node, "Value").get_string(1) or ""
            row: dict[str, Any] = {"lib_id": lib_id, "value": value, "nets": nets.get(i, []), "specs": []}
            if pin is not None and not row["nets"]:
                row.update(nets=None, note="the net is not known: kicad-cli's netlist leaves this sheet out (a sheet excluded from the board, for example)")
            elif pin is None:
                row["note"] = "this symbol names no net: it is no power symbol with a power input pin (a power flag, for example)"
            elif i in read:
                row["note"] = f"KiCad reads this value as {read[i]!r} (an expression or an escape word in it)"
            elif any(net not in (value, _in_net(value)) for net in row["nets"]):
                row["note"] = "the net has another name than the value: a stronger or other name is on it, or the symbol names a net of its sheet only"
            entry = se._lib_symbol(root, node)
            library = se._property(entry, "Value") if entry is not None else None
            if asked is None and library is not None and (library.get_string(1) or "") not in ("", value):
                row["library_value"] = library.get_string(1)
            others = Counter({v: n for v, n in values.get(lib_id, {}).items() if v != value})
            if others:
                row["other_values"] = dict(others.most_common(MAX_VALUES))
                if len(others) > MAX_VALUES:
                    row["other_values_count"] = len(others)
            # ``compared`` starts at this sheet; a root above it reads others, and it can leave further top-level sheets out
            if sheets_read != compared:
                row["sheets_read"] = sheets_read
            groups.setdefault(repr(row), row)["specs"].append(i)
        self.report = list(groups.values())

    def _read_alone(self, root: SExp, nodes: list[SExp], points: list[tuple[float, float] | None], nets: dict[int, list[str]]) -> dict[int, str]:
        """Index of the spec -> what KiCad reads its value as, where that is not the value. KiCad evaluates expressions and escape words
        in a value; no rule of our own tells which. Each symbol whose net has another name than its value is put alone on an empty
        sheet, where no stronger name can be the reason, and kicad-cli's netlist says the name. A given value of that kind is refused."""
        def typed(node: SExp) -> str:
            return _in_net(se._property(node, "Value").get_string(1) or "")

        asked = [(i, node) for (i, _l, _v), node, point in zip(self.wanted, nodes, points, strict=True) if point is not None and nets.get(i) != [typed(node)]]
        if not asked:
            return {}
        sheet = copy.deepcopy(root)
        sheet.children[:] = [c for c in sheet.children if c.is_atom or c.name in ("version", "generator", "generator_version", "uuid", "paper", "lib_symbols")]
        path = "/" + (sheet.find_children("uuid")[0].get_string(0) or "")
        spots = {}
        for n, (i, node) in enumerate(asked):
            twin = copy.deepcopy(node)
            for project in [p for block in se._kids(twin, "instances") for p in se._kids(block, "project")]:
                project.children[:] = [c for c in project.children if c.is_atom] + se._kids(project, "path")[:1]
                for use in se._kids(project, "path"):
                    write_layer.set_string(use, 0, path)
            se._set_at(twin, 25.4 * (n + 1), 25.4)
            sheet.children.append(twin)
            spots[i] = self._power_pin(sheet, twin)
        library, placed = _test_part(se._kids(sheet, "symbol")[0], "PROBE1", spots)
        se._kids(sheet, "lib_symbols")[0].children.append(library)
        sheet.children.append(placed)
        with tempfile.TemporaryDirectory(prefix="boardproof-power-value-") as tmp:
            file = Path(tmp) / "alone.kicad_sch"
            sheet_authoring._save(sheet, file)
            found = {pin: name for name, pins in se.nets_from(file).items() for _ref, pin in pins}
        out = {}
        for i, node in asked:
            name = found.get(str(i))
            if name is None:
                raise SheetAuthoringError("write_not_verified", f"check power_value_read: kicad-cli's netlist does not list the power symbol of specs[{i}] on a sheet of its own; nothing was written",
                                          check="power_value_read")
            if name not in (typed(node), "/" + typed(node)):  # a symbol of its sheet only has the sheet path before the value
                out[i] = name
        given = {i: value for i, _l, value in self.wanted if value is not None}
        if wrong := [f"specs[{i}].value {given[i]!r} is read by KiCad as {name!r}" for i, name in out.items() if i in given]:
            raise SheetAuthoringError("invalid_spec", f"{'; '.join(wrong[:5])}: the net would not have the name given (KiCad evaluates expressions and escape words in a value); nothing was written")
        return out

    @staticmethod
    def _power_pin(root: SExp, node: SExp) -> tuple[float, float] | None:
        lib = se._lib_symbol(root, node)
        if lib is None or not lib.find_children("power"):
            return None
        return next(((p["x"], p["y"]) for p in se.pin_positions(root, node, with_type=True) if p["type"] == "power_in"), None)

    @staticmethod
    def _sheet_files(tree: sheet_tree.SheetTree) -> tuple[set[Path], tuple[str, ...], str]:
        """The sheet files to count values in: those of ``tree`` and of the further top-level sheets its project file names, which
        the netlist of ``_nets`` holds too (issue 832). With them the names of those sheets, and what to say about any not read.
        Not the list of a project copy (``_sheets_to_copy``): that one refuses what a call without a netlist accepts."""
        files, read, unread = {f.resolve() for f in tree.files}, [], []
        try:
            tops = whole_sheets.further_top_sheets(tree.root)
        except ValueError:
            return files, (), "; further top-level sheets not known"
        for top in tops:
            try:
                other = sheet_tree.walk(top, tree.parsed)
                missing = {f[0] for f in other.fileless}  # a sheet symbol without a file holds nothing to read
                if any(p not in missing for p in other.problems):
                    raise ValueError(top.name)
            except Exception:  # noqa: BLE001 - whatever could not be read is said to be unread
                unread.append(top.name)
                continue
            files.update(f.resolve() for f in other.files)
            read.append(top.name)
        return files, tuple(read), f"; not read: {', '.join(unread)}" if unread else ""

    def _values(self, root: SExp, tree: sheet_tree.SheetTree, files: set[Path]) -> dict[str, Counter]:
        """lib_id -> how many placed symbols carry each value, in ``files`` with ``root`` for this sheet."""
        here = self.path.resolve()
        out: dict[str, Counter] = {}
        for sheet in (root, *(sheet_tree.parsed_sheet(tree, f) for f in sorted(files - {here}))):
            for node in se._kids(sheet, "symbol"):
                prop = se._property(node, "Value")
                if node.find_children("lib_id") and prop is not None:
                    out.setdefault(node.find_children("lib_id")[0].get_string(0), Counter())[prop.get_string(1) or ""] += 1
        return out

    def _nets(self, root: SExp, nodes: list[SExp], points: list[tuple[float, float] | None], tree: sheet_tree.SheetTree) -> dict[int, list[str]]:
        """Index of the spec -> the nets its power pin is on, one per use of the sheet at most."""
        asked = [(i, node, point) for (i, _l, _v), node, point in zip(self.wanted, nodes, points, strict=True) if point is not None]
        if not asked:
            return {}
        ref = f"PROBE{uuid.uuid4().int % 10**8 + 1}"
        scratch = copy.deepcopy(root)
        library, placed = _test_part(asked[0][1], ref, {i: point for i, _n, point in asked})
        se._kids(scratch, "lib_symbols")[0].children.append(library)
        scratch.children.append(placed)
        found = se.read_nets(tree, self.path, scratch)
        return {i: sorted(net for net, pins in found.items() if (ref, str(i)) in pins) for i, _n, _p in asked}


def _in_net(value: str) -> str:
    """``value`` as KiCad spells it in a net name (EscapeString, CTX_NETNAME)."""
    return value.replace("/", "{slash}")


def _test_part(like: SExp, ref: str, points: dict[int, tuple[float, float]]) -> tuple[SExp, SExp]:
    """For a scratch copy: a library symbol and a symbol ``ref`` at the origin with one passive pin, numbered by its key, on each point."""
    text, word, num, node = write_layer.string, write_layer.symbol, write_layer.number, SExp.list
    pins = [node("pin", word("passive"), word("line"), node("at", num(x), num(-y), num(0)), node("length", num(0)), node("name", text(f"P{i}")), node("number", text(str(i))))
            for i, (x, y) in points.items()]
    library = node("symbol", text("boardproof:probe"), node("in_bom", word("yes")), node("on_board", word("yes")),
                   node("property", text("Reference"), text("U"), node("at", num(0), num(0), num(0))), node("symbol", text("probe_1_1"), *pins))
    placed = node("symbol", node("lib_id", text("boardproof:probe")), node("at", num(0), num(0), num(0)), node("unit", num(1)), node("in_bom", word("yes")),
                  node("on_board", word("yes")), node("dnp", word("no")), sheet_authoring._uuid(), node("property", text("Reference"), text(ref), node("at", num(0), num(0), num(0))),
                  *(copy.deepcopy(n) for n in se._kids(like, "instances")))
    for path in [p for n in se._kids(placed, "instances") for project in se._kids(n, "project") for p in se._kids(project, "path")]:
        write_layer.set_string(path.find_children("reference")[0], 0, ref)
        write_layer.set_number(path.find_children("unit")[0], 0, 1)
    return library, placed
